"""问题8:陈旧账本清理——disabled policy / finished claim 超保留期归档。

真机 2026-08-09:一个线程堆出 182 个 disabled policy 文件(加锁文件 364 个),
disabled 只置 enabled=False 不清理,目录无限累积。归档=移动非删除,可回滚;
归档目录与扫描目录同级,glob 不递归,归档项从 list/due 扫描自然消失。
"""
from __future__ import annotations

from pathlib import Path

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig


def _agent_with_thread(tmp_path: Path):
    agent = SimpleAgent(
        AgentConfig(
            model_backend="echo",
            my_agent_home=str(tmp_path / "home"),
            prompt_files=[],
        ),
        tmp_path,
    )
    from agent_py_agent.agent.gateway_parts.request_context import (
        GatewayConversationLoadRequest,
        gateway_conversation_context,
    )

    conversation = gateway_conversation_context(
        GatewayConversationLoadRequest(
            agent,
            {
                "conversation": {
                    "channel": "chat",
                    "channel_conversation_id": "gc-thread",
                    "channel_user_id": "local-agent",
                }
            },
            "gw-gc",
            "账本清理测试",
        )
    )
    return agent, conversation.thread_id


def _policy_files(store, thread_id: str) -> list[Path]:
    return [
        p
        for p in sorted(store.storage.policies_dir.glob("*.json"))
        if _policy_thread(p) == thread_id
    ]


def _policy_thread(path: Path) -> str:
    import json

    return str(json.loads(path.read_text(encoding="utf-8")).get("thread_id") or "")


# LLM: 冻结八个原目录的次序，仅追加清理会移动或删除记录的八个数据目录；无I/O也不创建路径。
# 函数用途: 钉住侧锁目录的完整路径元组合同。
def test_w4_lock_sidecar_directory_order_and_no_initialization(tmp_path):
    from agent_py_agent.agent.conversation.store_layout import ConversationStorage

    root = tmp_path / "uncreated"
    storage = ConversationStorage(root, initialize=False)
    assert storage.lock_sidecar_dirs() == (
        storage.policies_dir, storage.background_claims_dir,
        storage.wake_queue_dir / "urgent", storage.wake_queue_dir / "normal",
        storage.wake_handled_dir, storage.wake_dedupe_dir,
        storage.wake_attempts_dir, storage.wake_quarantine_dir,
        storage.goals_dir, storage.threads_dir, storage.tasks_dir,
        storage.guidance_dedupe_dir, storage.guidance_turn_index_dir,
        storage.guidance_input_index_dir, storage.model_usage_dir,
        storage.root / "agent_transcript_events",
    )
    assert not root.exists()


# LLM: 复用真实周期入口与try-flock/inode协议；老孤儿锁可回收，存在数据的同龄锁必须保留。
# 函数用途: 验证新登记的threads目录既会清垃圾也不误删活锁。
def test_w4_thread_orphan_lock_reclaimed_live_sidecar_kept(tmp_path):
    import os
    import time

    agent, thread_id = _agent_with_thread(tmp_path)
    store = agent.conversation_store
    current = time.time()
    orphan = store.storage.threads_dir / "t-gone.json.lock"
    live = Path(str(store.storage.thread_path(thread_id)) + ".lock")
    for path in (orphan, live):
        path.write_text("{}", encoding="utf-8")
        os.utime(path, (current - 48 * 3600, current - 48 * 3600))
    from agent_py_agent.tests.kept_helpers import kept_exists

    result = store.gc_stale_ledger_records(now=current)
    assert result["cleaned_orphan_locks"] >= 1
    assert not orphan.exists()
    assert live.exists() and kept_exists(store.storage.thread_path(thread_id))


def test_disabled_policy_archived_after_retention(tmp_path):
    """disabled 超保留期的 policy 归档(含 .lock),enabled 与未超期不动。"""
    agent, thread_id = _agent_with_thread(tmp_path)
    store = agent.conversation_store
    now = 1_800_000_000.0
    old = store.progress.create(
        {
            "thread_id": thread_id,
            "task_id": "task-a",
            "interval_seconds": 120,
            "metadata": {"kind": "subagent_progress_watch", "watch_run_id": ""},
        }
    )
    fresh = store.progress.create(
        {
            "thread_id": thread_id,
            "task_id": "task-b",
            "interval_seconds": 120,
            "metadata": {"kind": "subagent_progress_watch", "watch_run_id": ""},
        }
    )
    store.progress.disable(old.policy_id, now=now - 8 * 24 * 3600)
    store.progress.disable(fresh.policy_id, now=now - 3600)
    # enabled 的不归档(即使超期)
    kept_enabled = store.progress.create(
        {
            "thread_id": thread_id,
            "task_id": "task-c",
            "interval_seconds": 120,
            "metadata": {"kind": "subagent_progress_watch", "watch_run_id": ""},
        }
    )
    lock = Path(f"{store.storage.policy_path(old.policy_id)}.lock")
    lock.write_text("{}", encoding="utf-8")

    summary = store.gc_stale_ledger_records(now=now)

    assert summary["archived_policies"] >= 1
    assert not store.storage.policy_path(old.policy_id).exists(), "超期 disabled 应归档"
    assert not lock.exists(), "归档应带走 .lock"
    assert store.storage.policy_path(fresh.policy_id).exists(), "未超期 disabled 应保留"
    assert store.storage.policy_path(kept_enabled.policy_id).exists(), "enabled 应保留"
    archive_dir = store.storage.policies_dir.parent / ".ledger_archive" / "policies"
    assert (archive_dir / f"{old.policy_id}.json").exists(), "归档目录应能回滚"
    # 归档后扫描不再读到
    policies, _ = store.progress.list_report()
    ids = {p.policy_id for p in policies}
    assert old.policy_id not in ids
    assert fresh.policy_id in ids and kept_enabled.policy_id in ids


def test_finished_claim_archived_after_retention(tmp_path):
    """finished claim 超保留期归档,running 与未超期 finished 不动。"""
    agent, thread_id = _agent_with_thread(tmp_path)
    store = agent.conversation_store
    now = 1_800_000_000.0
    # 老 finished claim
    from agent_py_agent.agent.conversation.store_claims import (
        BackgroundClaimPayload,
        _new_claim,
    )

    old = _new_claim(
        BackgroundClaimPayload(
            thread_id=thread_id,
            reason="old",
            current=now - 10 * 24 * 3600,
            lease=30,
        )
    )
    claim_path = store.storage.background_claim_path(thread_id)
    import json

    claim_path.write_text(json.dumps(old), encoding="utf-8")
    store.claims.finish(
        {
            "thread_id": thread_id,
            "claim_scope_id": thread_id,
            "claim_id": old["claim_id"],
            "status": "finished",
            "now": now - 10 * 24 * 3600 + 60,
        }
    )
    # 新 finished claim(另一个 scope)
    fresh_claim = _new_claim(
        BackgroundClaimPayload(
            thread_id=thread_id,
            reason="fresh",
            current=now - 3600,
            lease=30,
            claim_scope_id="scope-fresh",
        )
    )
    fresh_path = store.storage.background_claim_path("scope-fresh")
    fresh_path.write_text(json.dumps(fresh_claim), encoding="utf-8")
    store.claims.finish(
        {
            "thread_id": thread_id,
            "claim_scope_id": "scope-fresh",
            "claim_id": fresh_claim["claim_id"],
            "status": "finished",
            "now": now - 3600 + 60,
        }
    )
    # running claim(另一个 scope)
    running_claim = _new_claim(
        BackgroundClaimPayload(
            thread_id=thread_id,
            reason="running",
            current=now - 10 * 24 * 3600,
            lease=30,
            claim_scope_id="scope-running",
        )
    )
    store.storage.background_claim_path("scope-running").write_text(
        json.dumps(running_claim), encoding="utf-8"
    )

    summary = store.gc_stale_ledger_records(now=now)

    assert summary["archived_claims"] >= 1
    assert not claim_path.exists(), "超期 finished claim 应归档"
    assert fresh_path.exists(), "未超期 finished claim 应保留"
    assert store.storage.background_claim_path("scope-running").exists(), "running 应保留"
    archive_dir = store.storage.background_claims_dir.parent / ".ledger_archive" / "claims"
    assert (archive_dir / claim_path.name).exists(), "归档目录应能回滚"


def test_ledger_gc_wired_into_scheduler_tick(tmp_path):
    """调度器 tick 低频触发 gc(实例状态控频)。"""
    agent, thread_id = _agent_with_thread(tmp_path)
    store = agent.conversation_store
    from agent_py_agent.agent.conversation import (
        BackgroundMainAgentRuntime,
        BackgroundMainAgentScheduler,
        FakeDeliveryService,
    )

    scheduler = BackgroundMainAgentScheduler(
        {
            "runtime": BackgroundMainAgentRuntime(
                agent=agent, store=store, channels=FakeDeliveryService()
            ),
            "store": store,
            "claim_ttl_seconds": 30,
        }
    )
    now = 1_800_000_000.0
    policy = store.progress.create(
        {
            "thread_id": thread_id,
            "task_id": "task-x",
            "interval_seconds": 120,
            "metadata": {"kind": "subagent_progress_watch", "watch_run_id": ""},
        }
    )
    store.progress.disable(policy.policy_id, now=now - 8 * 24 * 3600)
    # 首拍沿原owner维护写入口推进，周期及partial续作由其持久marker控制，不再另存进程GC时钟。
    for _ in range(128):
        scheduler.tick(now=now)
        if not store.storage.policy_path(policy.policy_id).exists():
            break
    assert not store.storage.policy_path(policy.policy_id).exists(), "正式维护lane应归档过期策略"
    import json

    from agent_py_agent.agent.user_space.owner_maintenance import _maintenance_state_path

    marker = json.loads(_maintenance_state_path(agent.home_paths.owner_home_dir).read_text())
    assert marker['last_attempt_at'] == now
    scheduler.tick(now=now + 1)
    assert not store.storage.policy_path(policy.policy_id).exists()
    assert (store.storage.root / '.ledger_archive' / 'policies' / f'{policy.policy_id}.json').exists()


def test_gc_stale_ledger_records_cleans_orphan_lock_sidecars(tmp_path):
    """gc_stale_ledger_records 同步清理会话唤醒/策略/租约目录下超 24h 的孤儿 .lock 文件。"""
    import os
    import time

    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        agent, _thread_id = _agent_with_thread(tmp_path)
        store = agent.conversation_store
        # 夹具新锁不因固定未来时钟被误判过期；仅显式回拨的两个孤儿锁满24h。
        now = time.time()
        urgent_dir = store.storage.wake_queue_dir / "urgent"
        handled_dir = store.storage.wake_handled_dir
        dedupe_dir = store.storage.wake_dedupe_dir

        old_orphan = urgent_dir / "wake-old.json.lock"
        old_orphan.write_text("", encoding="utf-8")
        os.utime(old_orphan, (now - 48 * 3600, now - 48 * 3600))

        handled_orphan = handled_dir / "wake-handled-old.json.lock"
        handled_orphan.write_text("", encoding="utf-8")
        os.utime(handled_orphan, (now - 48 * 3600, now - 48 * 3600))

        fresh_orphan = dedupe_dir / "wake-fresh.json.lock"
        fresh_orphan.write_text("", encoding="utf-8")
        os.utime(fresh_orphan, (now - 3600, now - 3600))

        paired_json = urgent_dir / "wake-live.json"
        paired_json.write_text("{}", encoding="utf-8")
        paired_lock = urgent_dir / "wake-live.json.lock"
        paired_lock.write_text("", encoding="utf-8")
        os.utime(paired_lock, (now - 48 * 3600, now - 48 * 3600))

        summary = store.gc_stale_ledger_records(now=now)

        assert summary["cleaned_orphan_locks"] == 2
        assert not old_orphan.exists()
        assert not handled_orphan.exists()
        assert fresh_orphan.exists(), "未满 24h 的 .lock 不应删除"
        assert paired_lock.exists(), "原 .json 仍存在的 .lock 不应删除"
