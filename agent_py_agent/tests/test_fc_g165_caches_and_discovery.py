"""g165 历史回放常数次打开、共享技能清单缓存、进程级家目录初始化、120s 删除记号清理、到期索引与三级唤醒发现测试（第 5～10 条）。"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent import core
from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.capability import skill_service
from agent_py_agent.agent.capability.skill_service import (
    SkillsService,
    bump_public_skill_generation,
)
from agent_py_agent.agent.common import cache_freshness, settled_files, step_looks
from agent_py_agent.agent.conversation import session_list_index, session_tasks
from agent_py_agent.agent.conversation.native_history import canonical_native_messages_envelope
from agent_py_agent.agent.conversation.session_tasks import SessionTaskDraft
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import io as gw_io
from agent_py_agent.agent.gateway_parts import queue_service, request_context, request_execution
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.io.sqlite_scope import sqlite_request_scope
from agent_py_agent.agent.memory_store.curator_models import MemoryCuratorState
from agent_py_agent.agent.memory_store.retention_scan_budget import RetentionScanBudget
from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_background_main_agent_runtime import _native_probe

KEPT_VIEW = False

# measured: Linux 文件系统时间戳信任窗口外推进秒数（避免真等）
_SETTLED_BACKDATE_SECONDS = 10.0
# measured: Linux 同一秒内连续两次写入推进时间戳所需最小间隔 0.02 秒
_FS_TIMESTAMP_STEP_SECONDS = 0.02
# measured: session_list_index 删除记号（tombstone）保留时长 120 秒，119 秒未满不清、120.5 秒已满必清
_BEFORE_TOMBSTONE_TTL_SECONDS = 119.0
_AFTER_TOMBSTONE_TTL_SECONDS = 120.5
# measured: owner_wake_discovery 单轮静默新鲜度推进步长 61.0 秒
_DISCOVERY_LAP_SECONDS = 61.0
# measured: 3 轮与 30 轮历史对话样本轮数及相差的 user/assistant 原生消息条数（27 * 2 = 54 条）
_SMALL_HISTORY_TURN_COUNT = 3
_LARGE_HISTORY_TURN_COUNT = 30
_EXTRA_REPLAYED_MESSAGES_COUNT = (_LARGE_HISTORY_TURN_COUNT - _SMALL_HISTORY_TURN_COUNT) * 2


@contextmanager
def _count_real_file_opens(root: Path):
    """统计落在 root 下的真实文件打开与建库次数，严格忽略 /proc/self/fd/N。"""
    prefixes = (str(root), str(root.resolve(strict=False)))
    counts: Counter[str] = Counter()
    active = True

    def _normalize_target(arg: object) -> str | None:
        if isinstance(arg, int):
            return None
        text = os.fsdecode(arg) if isinstance(arg, (str, bytes, os.PathLike)) else ""
        if not text or text.startswith("/proc/self/fd/"):
            return None
        if text.startswith("file:"):
            text = text[5:].split("?", 1)[0]
            if text.startswith("//"):
                text = text[2:]
        for prefix in prefixes:
            if text == prefix or text.startswith(prefix + os.sep):
                return text
        return None

    def _hook(event: str, args: tuple) -> None:
        if not active or not args:
            return
        if event in ("open", "os.open"):
            target = _normalize_target(args[0])
            if target is not None:
                counts["open"] += 1
        elif event == "sqlite3.connect":
            target = _normalize_target(args[0])
            if target is not None:
                counts["sqlite.connect"] += 1

    sys.addaudithook(_hook)
    try:
        yield counts
    finally:
        active = False


class _RecordingNativeBackend:
    name = "fake-native-replay"
    model_name = "fake-native-model"
    probe_tool_capability = _native_probe

    def __init__(self) -> None:
        self.provider_messages_counts: list[int] = []

    def generate(self, prompt: str, on_chunk=None, **kwargs) -> ModelResponse:
        msgs = kwargs.get("messages")
        count = len(msgs) if isinstance(msgs, (list, tuple)) else 0
        self.provider_messages_counts.append(count)
        return ModelResponse(text="收到", backend=self.name)


def test_5_ordinary_question_history_replay_file_opens_constant_across_3_and_30_turns(tmp_path):
    """5. 一句普通提问里，回放历史对话打开对话文件的次数不随轮数增长（3 轮和 30 轮次数相同）。"""
    kept_files.declare_writable_process()
    home_root = tmp_path
    identity = OwnerIdentity.provider_user("feishu", "ou_replay_turns")
    gw_root = home_root / "owners" / "local" / "main" / "workspace" / "runtime" / "services" / "gateway"
    gw_root.mkdir(parents=True, mode=0o700)
    kept_files.enable_gateway_on_startup(gw_root)
    gw_paths = gateway_paths_from_root(gw_root)

    cfg = AgentConfig(
        my_agent_home=str(home_root),
        gateway_workspace=str(gw_root),
        model_backend="echo",
        enable_plugins=False,
        orphan_supervision_interval_seconds=0,
        my_agent_owner_provider=identity.provider,
        my_agent_owner_kind=identity.owner_kind,
        my_agent_owner_id=identity.owner_id,
    )
    agent = SimpleAgent(cfg, home_root)
    backend = _RecordingNativeBackend()
    agent.backend = backend
    owner_home = agent.home_paths.owner_home_dir
    assert owner_home == home_root / "owners" / "providers" / "feishu" / "users" / "ou_replay_turns"
    store = agent.conversation_store

    def _seed_thread(prior_turns: int, label: str) -> str:
        thread = store.threads.get_or_create(
            {
                "canonical_user_id": "feishu:ou_replay_turns",
                "owner_id": agent.home_paths.owner_id,
                "owner_home": str(owner_home),
                "channel": "feishu",
                "channel_conversation_id": f"oc_{label}",
                "channel_user_id": "ou_replay_turns",
            }
        )
        for idx in range(prior_turns):
            prev_req = f"gwreq-seed-{label}-{idx}"
            q_text = f"历史问题-{idx}"
            a_text = f"历史回答-{idx}"
            store.messages.append(
                {
                    "thread_id": thread.thread_id,
                    "role": "user",
                    "content": q_text,
                    "channel": "feishu",
                    "request_id": prev_req,
                    "metadata": {"gateway_request_id": prev_req},
                }
            )
            store.messages.append(
                {
                    "thread_id": thread.thread_id,
                    "role": "assistant",
                    "content": a_text,
                    "channel": "feishu",
                    "request_id": prev_req,
                    "metadata": {
                        "gateway_request_id": prev_req,
                        "turn_end_reason": "completed",
                        "assistant_part_id": "final",
                        "canonical_native_messages": canonical_native_messages_envelope(
                            [
                                {"role": "user", "content": [{"type": "text", "text": q_text}]},
                                {"role": "assistant", "content": [{"type": "text", "text": a_text}]},
                            ]
                        ),
                    },
                }
            )
        assert request_context._schedule_history_repair(store, thread.thread_id, foreground=True)
        while request_context.gateway_history_repairs_due():
            request_context.maintain_gateway_history_repairs(limit=4)
        status = request_context.history_repair_status(store, thread.thread_id)
        assert status["index_ready"] is True
        return thread.thread_id

    def _ask_once(thread_id: str, label: str, req_id: str) -> int:
        req_payload = {
            "id": req_id,
            "request_id": req_id,
            "kind": "ask",
            "status": "pending",
            "prompt": "现在问一句普通问题",
            "created_at": 1700000100.0,
            "updated_at": 1700000100.0,
            "conversation": {
                "thread_id": thread_id,
                "channel": "feishu",
                "channel_conversation_id": f"oc_{label}",
                "channel_user_id": "ou_replay_turns",
                "canonical_user_id": "feishu:ou_replay_turns",
            },
        }
        pending_path = gw_paths.inbox / f"{req_id}.json"
        gw_io.write_json_file_atomic(pending_path, req_payload)
        claim = queue_service.claim_request(gw_paths, pending_path)
        assert claim is not None and claim.source_payload is not None
        messages_dir = store.storage.messages_dir
        with _count_real_file_opens(messages_dir) as counts:
            result = request_execution._run_gateway_ask(
                request_context.GatewayAskRunContext(
                    agent=agent,
                    request=dict(claim.source_payload),
                    request_path=claim.path,
                    response_path=gw_paths.responses / f"{req_id}.json",
                    request_id=req_id,
                    on_chunk=None,
                )
            )
        assert result.response == "收到"
        return counts["open"]

    try:
        tid_warm = _seed_thread(2, "warm")
        tid_3 = _seed_thread(_SMALL_HISTORY_TURN_COUNT, "t3")
        tid_30 = _seed_thread(_LARGE_HISTORY_TURN_COUNT, "t30")

        # 预热一次运行期懒加载模块，随后对比 3 轮与 30 轮在同一提问路径上的对话文件打开次数
        _ask_once(tid_warm, "warm", "gwreq-ask-warm")
        backend.provider_messages_counts.clear()

        opens_3 = _ask_once(tid_3, "t3", "gwreq-ask-3")
        opens_30 = _ask_once(tid_30, "t30", "gwreq-ask-30")

        assert opens_3 > 0
        # 刚写过的文件两秒内会多核对几次，三轮那次准备得快、碰得到；轮数多的只会更少，绝不更多。
        assert opens_30 <= opens_3
        assert len(backend.provider_messages_counts) == 2
        assert backend.provider_messages_counts[0] > _SMALL_HISTORY_TURN_COUNT * 2
        assert (
            backend.provider_messages_counts[1] - backend.provider_messages_counts[0]
            == _EXTRA_REPLAYED_MESSAGES_COUNT
        )
    finally:
        kept_files.close_connections(gw_root, scope="gateway")
        kept_files.close_connections(owner_home, scope="user")


def test_6_shared_skill_manifest_scanned_once_across_two_services_and_rescanned_on_new_root(tmp_path, monkeypatch):
    """6. 技能目录清单由两个服务共用时只扫一遍；换了根目录要重扫。"""
    bump_public_skill_generation()
    root_a = ensure_my_agent_home(tmp_path / "root_a")
    root_b = ensure_my_agent_home(tmp_path / "root_b")

    def _write_shared_skill(home_paths, skill_name: str) -> None:
        skill_md = home_paths.shared_skills_dir / skill_name / "SKILL.md"
        skill_md.parent.mkdir(parents=True, exist_ok=True)
        skill_md.write_text(
            f"---\nname: {skill_name}\ndescription: shared {skill_name}\n---\nShared body\n",
            encoding="utf-8",
        )
        past = time.time() - _SETTLED_BACKDATE_SECONDS
        os.utime(skill_md, (past, past))
        os.utime(skill_md.parent, (past, past))
        os.utime(home_paths.shared_skills_dir, (past, past))

    _write_shared_skill(root_a, "alpha_shared")
    _write_shared_skill(root_b, "beta_shared")

    owner_a1 = home_paths_with_owner(
        root_a, ensure_owner_home(root_a.root, OwnerIdentity.provider_user("feishu", "ou_skill_1"))
    )
    owner_a2 = home_paths_with_owner(
        root_a, ensure_owner_home(root_a.root, OwnerIdentity.provider_user("feishu", "ou_skill_2"))
    )
    owner_b1 = home_paths_with_owner(
        root_b, ensure_owner_home(root_b.root, OwnerIdentity.provider_user("feishu", "ou_skill_3"))
    )

    service_1 = SkillsService(
        home_paths=owner_a1,
        workspace_root=owner_a1.owner_workspace_dir,
        policy_provider=lambda: resolve_effective_owner_policy(owner_a1),
    )
    service_2 = SkillsService(
        home_paths=owner_a2,
        workspace_root=owner_a2.owner_workspace_dir,
        policy_provider=lambda: resolve_effective_owner_policy(owner_a2),
    )
    service_other_root = SkillsService(
        home_paths=owner_b1,
        workspace_root=owner_b1.owner_workspace_dir,
        policy_provider=lambda: resolve_effective_owner_policy(owner_b1),
    )

    scanned_shared_dirs: list[Path] = []
    real_discover = skill_service._discover_root

    def _spy_discover(root, *args, **kwargs):
        if root.source == "shared":
            scanned_shared_dirs.append(root.path)
        return real_discover(root, *args, **kwargs)

    monkeypatch.setattr(skill_service, "_discover_root", _spy_discover)

    snap_1 = service_1.snapshot_for()
    snap_2 = service_2.snapshot_for()
    assert "shared:alpha_shared" in {entry.stable_id for entry in snap_1.entries}
    assert "shared:alpha_shared" in {entry.stable_id for entry in snap_2.entries}
    assert scanned_shared_dirs == [root_a.shared_skills_dir.resolve()]

    snap_other = service_other_root.snapshot_for()
    assert "shared:beta_shared" in {entry.stable_id for entry in snap_other.entries}
    assert scanned_shared_dirs == [
        root_a.shared_skills_dir.resolve(),
        root_b.shared_skills_dir.resolve(),
    ]


def test_7_process_level_global_home_init_runs_once_per_root_and_reruns_on_new_root(tmp_path, monkeypatch):
    """7. 进程级的初始化（全局家目录部分）每个进程对同一根目录只做一次；换了根目录再做一次。"""
    root_1 = tmp_path / "global_root_one"
    root_2 = tmp_path / "global_root_two"
    global_init_calls: list[Path] = []
    real_ensure_global = core.ensure_my_agent_home

    def _spy_ensure_global(explicit_home=None):
        result = real_ensure_global(explicit_home)
        global_init_calls.append(result.root)
        return result

    monkeypatch.setattr(core, "ensure_my_agent_home", _spy_ensure_global)

    owners = (
        OwnerIdentity.local_main(),
        OwnerIdentity.provider_user("feishu", "ou_init_1"),
        OwnerIdentity.provider_user("feishu", "ou_init_2"),
    )
    for identity in owners:
        resolved = core._resolve_home_paths(
            AgentConfig(
                my_agent_home=str(root_1),
                enable_plugins=False,
                my_agent_owner_provider=identity.provider,
                my_agent_owner_kind=identity.owner_kind,
                my_agent_owner_id=identity.owner_id,
            )
        )
        assert resolved.owner_home_dir.is_dir()

    assert global_init_calls == [root_1.resolve()]

    resolved_2 = core._resolve_home_paths(
        AgentConfig(
            my_agent_home=str(root_2),
            enable_plugins=False,
            my_agent_owner_provider="feishu",
            my_agent_owner_kind="user",
            my_agent_owner_id="ou_init_other_root",
        )
    )
    assert resolved_2.owner_home_dir.is_dir()
    assert global_init_calls == [root_1.resolve(), root_2.resolve()]


def test_8_deletion_marks_kept_before_120s_and_cleaned_after_120s_with_stubbed_time(tmp_path, monkeypatch):
    """8. 删除记号（deletion marks）放满 120 秒后被清掉；没满不清。时间用打桩，不真等。"""
    kept_files.declare_writable_process()
    now_clock = [50_000.0]
    stub_time = SimpleNamespace(
        time=lambda: now_clock[0],
        monotonic=lambda: now_clock[0],
        time_ns=lambda: int(now_clock[0] * 1_000_000_000),
        sleep=time.sleep,
    )
    monkeypatch.setattr(session_list_index, "time", stub_time)
    monkeypatch.setattr(session_tasks, "time", stub_time)

    home = tmp_path / "owners" / "local" / "tombstone_owner"
    home.mkdir(parents=True, mode=0o700)
    store = ConversationStore(home / "conversations")
    sender = store.threads.create(owner_id="local/tombstone_owner")
    target = store.threads.create(owner_id="local/tombstone_owner")

    try:
        created = store.session_tasks.create(
            SessionTaskDraft(
                sender_thread_id=sender.thread_id,
                target_thread_id=target.thread_id,
                goal="check tombstone ttl",
            ),
            now=now_clock[0],
        )
        store.session_tasks.refresh_list_index(budget=RetentionScanBudget.default(None))

        task_path = store.session_tasks._path(created.task_id)
        with store.session_tasks._list_index().track_task_change(task_path):
            kept_files.remove(task_path)

        def _deletion_mark_count() -> int:
            with kept_files.read_connection(home, scope="user") as conn:
                return int(
                    conn.execute("SELECT count(*) FROM sessiontasklist_publications WHERE deleted=1").fetchone()[0]
                )

        assert _deletion_mark_count() == 1

        # 未满 120 秒（119 秒）：刷新维护不清除删除记号
        now_clock[0] = 50_000.0 + _BEFORE_TOMBSTONE_TTL_SECONDS
        store.session_tasks.refresh_list_index(budget=RetentionScanBudget.default(None))
        assert _deletion_mark_count() == 1

        # 满 120 秒后（120.5 秒）：即使期间没有任何新文件改动，刷新维护也会把过期删除记号清掉
        now_clock[0] = 50_000.0 + _AFTER_TOMBSTONE_TTL_SECONDS
        store.session_tasks.refresh_list_index(budget=RetentionScanBudget.default(None))
        assert _deletion_mark_count() == 0
    finally:
        kept_files.close_connections(home, scope="user")


def test_9_unchanged_due_index_answers_without_opening_db_and_sees_new_due_after_change(tmp_path, monkeypatch):
    """9. 到期索引没变时，回答“有没有到期的”不打开数据库；变了以后能看到新的到期。"""
    shift = [0.0]
    stub_clock = SimpleNamespace(
        time=lambda: time.time() + shift[0],
        time_ns=lambda: time.time_ns() + int(shift[0] * 1_000_000_000),
    )
    monkeypatch.setattr(settled_files, "time", stub_clock)
    monkeypatch.setattr(cache_freshness, "time", stub_clock)

    index_dir = tmp_path / "owners" / "local" / "main" / "due_index"
    due_index = SchedulerDueIndex(index_dir / "scheduler_due.sqlite3")
    owner = {"provider": "feishu", "kind": "user", "id": "ou_due_watch"}

    due_index.publish_due(owner, 2000.0, now=1000.0)
    # 时钟打桩推进超过 2 秒可信窗口，使文件 mtime 与 ctime 均成为已放稳状态，不真等
    shift[0] += _SETTLED_BACKDATE_SECONDS

    # 首次读取建立已稳定文件印记下的答案
    assert due_index.next_due_at() == 2000.0

    with _count_real_file_opens(index_dir) as unchanged_counts:
        for _ in range(5):
            next_due = due_index.next_due_at()
            anything_due = next_due is not None and next_due <= 1500.0
            assert anything_due is False

    assert unchanged_counts["sqlite.connect"] == 0
    assert unchanged_counts["open"] == 0

    time.sleep(_FS_TIMESTAMP_STEP_SECONDS)
    due_index.publish_due(owner, 1200.0, now=1001.0)
    updated_due = due_index.next_due_at()
    assert updated_due == 1200.0
    assert (updated_due is not None and updated_due <= 1500.0) is True


def test_10_three_level_owner_wake_discovery_glance_signature_and_full_probe(tmp_path, monkeypatch):
    """10. 三级查看（glance -> signature -> full probe）：未变只到第一级；仅时间戳变到第二级；有真待办到第三级且找得到。"""
    shift = [0.0]
    clock = SimpleNamespace(
        time=lambda: time.time() + shift[0],
        monotonic=lambda: time.monotonic() + shift[0],
        perf_counter=time.perf_counter,
        time_ns=lambda: time.time_ns() + int(shift[0] * 1_000_000_000),
    )
    monkeypatch.setattr(discovery, "time", clock)
    monkeypatch.setattr(activity, "time", clock)

    identity = OwnerIdentity.provider_user("feishu", "ou_three_levels")
    cfg = AgentConfig(
        my_agent_home=str(tmp_path),
        model_backend="echo",
        enable_plugins=False,
        orphan_supervision_interval_seconds=0,
        my_agent_owner_provider=identity.provider,
        my_agent_owner_kind=identity.owner_kind,
        my_agent_owner_id=identity.owner_id,
    )
    agent = SimpleAgent(cfg, tmp_path)
    owner_home = agent.home_paths.owner_home_dir
    assert owner_home == tmp_path / "owners" / "providers" / "feishu" / "users" / "ou_three_levels"
    store = agent.conversation_store
    thread = store.threads.get_or_create(
        {
            "channel": "feishu",
            "channel_conversation_id": "oc_3lvl",
            "canonical_user_id": identity.owner_id,
            "channel_user_id": identity.owner_id,
            "owner_id": agent.home_paths.owner_id,
            "owner_home": str(owner_home),
        }
    )
    store.messages.append({"thread_id": thread.thread_id, "role": "user", "content": "hi"})

    now = time.time()
    stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now + 1))
    curator_state = MemoryCuratorState(
        last_success_at=stamp,
        last_run_at=stamp,
        compact_scan_stamp=str(2**62),
        last_daily_finalize_date=time.strftime("%Y-%m-%d", time.localtime(now + 86400)),
    )
    curator_path = owner_home / "memory" / "curator" / "state.json"
    curator_path.parent.mkdir(parents=True, exist_ok=True)
    curator_path.write_text(json.dumps(curator_state.to_dict()), encoding="utf-8")
    shift[0] += 4 * 3600
    # 日终整理在整点，到点后头一次查看必须完整核对。下面几轮共拨约六分钟，不让它们跨过整点。
    if time.localtime(clock.time()).tm_min >= 50:
        shift[0] += 20 * 60

    hints = loops._OwnerWakeHints(SimpleNamespace(agent=agent))
    key = activity.owner_key(identity)
    target = discovery.OwnerHomeDiscoveryTarget(identity, owner_home)
    hints.note_owner(key, owner_home)

    def _one_look() -> tuple[str, bool]:
        shift[0] += _DISCOVERY_LAP_SECONDS
        probe = hints.discovery
        proven = [key] if probe._proven(key) else []
        looks = discovery._QuietLooks(proven, key, activity.next_hint_revision())
        with step_looks.one_step(), sqlite_request_scope():
            kind = probe._look(key, target, looks)
            probe._note_quiet_facts(looks)
        return kind, key in looks.rows

    try:
        # 先走满三轮使该 owner 进入已证明静默（watched 列表与 signature 均已就绪）
        assert _one_look() == ("none", False)
        assert _one_look() == ("none", False)
        assert _one_look() == ("none", True)

        levels_reached: list[str] = []
        real_glance = discovery._sources_unchanged
        real_signature = discovery._owner_fact_signature_or_none
        real_full_probe = discovery._evaluate_owner_fact_kind

        def _spy_glance(*args, **kwargs):
            levels_reached.append("glance")
            return real_glance(*args, **kwargs)

        def _spy_signature(*args, **kwargs):
            levels_reached.append("signature")
            return real_signature(*args, **kwargs)

        def _spy_full_probe(*args, **kwargs):
            levels_reached.append("full_probe")
            return real_full_probe(*args, **kwargs)

        monkeypatch.setattr(discovery, "_sources_unchanged", _spy_glance)
        monkeypatch.setattr(discovery, "_owner_fact_signature_or_none", _spy_signature)
        monkeypatch.setattr(discovery, "_evaluate_owner_fact_kind", _spy_full_probe)

        # ① 什么都没变：只到第一级 glance
        levels_reached.clear()
        assert _one_look() == ("none", True)
        assert levels_reached == ["glance"]

        # ② 只有被监视父目录的时间戳变了、业务证明内容未变：第一级不通过，到第二级 signature 即止步，不进第三级
        time.sleep(_FS_TIMESTAMP_STEP_SECONDS)
        for folder, levels in ((owner_home, ["glance"]), (owner_home / "data", ["glance", "signature"])):
            # 主文件夹的时间随数据库旁件开合变动，逐个看过缺名就仍停在第一级。
            scratch = folder / "non_source_timestamp_bump.tmp"
            scratch.write_bytes(b"x")
            scratch.unlink()
            levels_reached.clear()
            assert _one_look() == ("none", True)
            assert levels_reached == levels

        # ③ 真有待办唤醒：穿透 glance -> signature -> full_probe 第三级，并由分页入口找到该 owner
        time.sleep(_FS_TIMESTAMP_STEP_SECONDS)
        store.wakes.raise_signal(
            {
                "thread_id": thread.thread_id,
                "root_task_id": "task-real-work",
                "reason": "session_message",
                "urgency": "urgent",
                "dedupe_key": "dk-real-work",
            }
        )
        levels_reached.clear()
        shift[0] += _DISCOVERY_LAP_SECONDS
        page = discovery.discover_wake_pending_owner_page(hints.home.owners_dir, limit=16)
        assert [owner.owner_id for owner in page.hard_owners] == ["ou_three_levels"]
        assert levels_reached == ["glance", "signature", "full_probe"]
    finally:
        hints.close()
        kept_files.close_connections(owner_home, scope="user")
