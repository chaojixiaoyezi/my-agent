"""新旧两版的保留清理对账（Gemini 172 的 26 类对比）留下来的用例。

1. 已处理的唤醒和去重键：一条就超过一片时间的慢机器上，每片也至少办完一条，不会一直停在第一条。
2. 上下文包：过期的一天只留当天最新的一份，相当于旧版每天留着的 latest_context_bundle.json。
3. 已经进库的输入回执：没有终态的（插话）过了七天由每小时一轮的归档收走，归档里仍读得到。
4. 该留的都留着：在用的会话、没处理的唤醒、没过期的上下文包。
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import time
from pathlib import Path

from agent_py_agent.agent.common.home_paths import home_paths
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.conversation.store_ledger_retention import (
    maintain_conversation_ledgers_lane,
)
from agent_py_agent.agent.gateway_parts import input_delivery_service as delivery
from agent_py_agent.agent.gateway_parts.input_turn_retention import (
    retire_turn_refs_slice,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.runtime_file_retention import (
    compact_legacy_gateway_terminal_slice,
)
from agent_py_agent.agent.settings.config import AgentConfig
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
from agent_py_agent.agent.user_space.owner_maintenance import (
    run_owner_retention_if_due,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    home_paths_with_owner,
    resolve_owner_home,
)
from agent_py_agent.agent.user_space.storage_lanes import (
    StorageLaneBudget,
    StorageLaneRequest,
)

DAY = 86400.0
T0 = 1_760_000_000.0  # 2025-10-09 10:13:20 UTC


def _date_str(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts, tz=dt.timezone.utc).strftime("%Y-%m-%d")


def _make_owner_home(base: Path, identity: OwnerIdentity):
    ensure_my_agent_home(base)
    base_home = home_paths(base)
    owner_home = home_paths_with_owner(base_home, resolve_owner_home(base, identity))
    Path(owner_home.owner_home_dir).mkdir(parents=True, exist_ok=True)
    return owner_home


def _exists_logical(path: Path) -> bool:
    if kept_files.active_ref(path) is not None:
        return kept_files.exists(path)
    return path.exists()


def _drain_owner_retention(home, now: float, *, config: AgentConfig) -> None:
    for _ in range(64):
        res = run_owner_retention_if_due(
            home,
            now=now,
            include_global_indexes=True,
            config=config,
        )
        if not res.ran:
            break


def test_handled_wake_retention_makes_forward_progress_under_slice_budget(
    tmp_path: Path, monkeypatch
) -> None:
    home = _make_owner_home(tmp_path / "home", OwnerIdentity.local_main())
    owner_home = Path(home.owner_home_dir)
    store = ConversationStore(owner_home / "conversations")

    t_active = T0 - 1 * DAY
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "local_user",
            "channel": "local",
            "channel_conversation_id": "chat_active",
            "channel_user_id": "local_user",
            "now": t_active,
        }
    )
    tid = thread.thread_id

    # Seed 2 expired handled wakes (100d, 31d), 1 fresh handled wake (1d), 1 pending wake (100d)
    expired_handled = []
    for age_d in (100, 31):
        ts = T0 - age_d * DAY
        sig = store.wakes.raise_signal(
            {
                "thread_id": tid,
                "urgency": "normal",
                "reason": "scheduled_job_due",
                "dedupe_key": f"wake_handled_{age_d}",
                "retain_handled": False,
                "now": ts,
            }
        )
        store.wakes.mark_handled(sig.wake_signal_id, now=ts)
        expired_handled.append((sig.wake_signal_id, f"wake_handled_{age_d}"))

    fresh_sig = store.wakes.raise_signal(
        {
            "thread_id": tid,
            "urgency": "normal",
            "reason": "scheduled_job_due",
            "dedupe_key": "wake_handled_1",
            "retain_handled": False,
            "now": T0 - 1 * DAY,
        }
    )
    store.wakes.mark_handled(fresh_sig.wake_signal_id, now=T0 - 1 * DAY)

    pending_sig = store.wakes.raise_signal(
        {
            "thread_id": tid,
            "urgency": "normal",
            "reason": "scheduled_job_due",
            "dedupe_key": "wake_pending_100",
            "retain_handled": False,
            "now": T0 - 100 * DAY,
        }
    )

    # 每看一眼就超过一片的 20 毫秒
    orig_peek = kept_files.peek

    def _slow_peek(*args, **kwargs):
        time.sleep(0.025)
        return orig_peek(*args, **kwargs)

    monkeypatch.setattr(kept_files, "peek", _slow_peek)

    now = T0 + 10 * DAY
    cursor: dict = {}
    for _ in range(16):
        req = StorageLaneRequest(
            "conversation_ledgers",
            home,
            now,
            cursor,
            StorageLaneBudget(128, None, None),
            False,
            False,
            None,
            None,
        )
        rep = maintain_conversation_ledgers_lane(req)
        cursor = rep["cursor"]
        if rep.get("complete"):
            break

    for wid, dkey in expired_handled:
        hp = store.storage.wake_handled_dir / f"{wid}.json"
        dp = store.storage.wake_dedupe_path(tid, dkey)
        assert not _exists_logical(hp), f"expired handled wake {wid} was not pruned"
        assert not _exists_logical(dp), f"expired dedupe key {dkey} was not pruned"

    assert _exists_logical(store.storage.wake_handled_dir / f"{fresh_sig.wake_signal_id}.json")
    assert store.wakes.pending_one(pending_sig.wake_signal_id) is not None


def test_expired_context_bundle_day_keeps_only_its_newest_bundle(
    tmp_path: Path,
) -> None:
    """旧版每天另写一份 latest_context_bundle.json，过期也不删；新版不再另写，由当天最新的那一条代表。"""
    home = _make_owner_home(tmp_path / "home", OwnerIdentity.local_main())
    owner_home = Path(home.owner_home_dir)
    cb_root = owner_home / "memory_archive" / "snapshots" / "context_bundles"

    ts_old = T0 - 100 * DAY
    old_day = cb_root / _date_str(ts_old)
    old_day.mkdir(parents=True, exist_ok=True)
    old_a = old_day / "bundle_100_a.json"
    old_b = old_day / "bundle_100_b.json"
    old_a.write_text(json.dumps({"id": "a", "created_at": ts_old}), encoding="utf-8")
    old_b.write_text(json.dumps({"id": "b", "created_at": ts_old + 1}), encoding="utf-8")
    os.utime(old_a, (ts_old, ts_old))
    os.utime(old_b, (ts_old + 1, ts_old + 1))

    ts_fresh = T0 - 1 * DAY
    fresh_day = cb_root / _date_str(ts_fresh)
    fresh_day.mkdir(parents=True, exist_ok=True)
    fresh_a = fresh_day / "bundle_1_a.json"
    fresh_a.write_text(json.dumps({"id": "fresh", "created_at": ts_fresh}), encoding="utf-8")
    os.utime(fresh_a, (ts_fresh, ts_fresh))

    # Adopt legacy context_bundles into runtime.db just as new version does on boot
    kept_files.switch_family(owner_home, FAMILIES["user_context_bundle"])

    config = AgentConfig()
    for step in (1, 2):
        _drain_owner_retention(home, T0 + step * DAY, config=config)

    assert not _exists_logical(old_a)
    assert _exists_logical(old_b)
    assert _exists_logical(fresh_a)


def test_adopted_input_receipt_without_a_final_record_is_archived_after_seven_days(
    tmp_path: Path,
) -> None:
    paths = gateway_paths_from_root(tmp_path / "home" / "gateway")
    for d in (paths.root, paths.inbox, paths.processing, paths.done, paths.failed, paths.responses, paths.terminal):
        d.mkdir(parents=True, exist_ok=True)

    ts_seed = T0 - 1 * DAY
    in_id = "gwin_001"
    turn_id = "gwreq_001"
    prepared = {
        "id": in_id,
        "kind": "ask",
        "goal": "input 1d",
        "metadata": {"client_input_digest": "dig_1"},
    }
    receipt = delivery.GatewayInputReceipt(
        request_id=in_id,
        client_input_digest=delivery._prepared_request_digest(prepared),
        client_message_id=in_id,
        state="consumed",
        prepared_request=prepared,
        prepared_payload_digest=delivery._prepared_payload_digest(prepared),
        guidance_dedupe_key=in_id,
        target_turn_id=turn_id,
        updated_at=ts_seed,
    )
    # Seed legacy disk file (simulating old layout 8b2cd7dc5 before boot adoption)
    in_p = delivery.gateway_input_receipt_path(paths, in_id)
    in_p.parent.mkdir(parents=True, exist_ok=True)
    in_p.write_text(json.dumps(receipt.to_dict()), encoding="utf-8")
    os.utime(in_p, (ts_seed, ts_seed))

    # Boot adoption moves the 1d-old receipt into gateway_state.sqlite3 and unlinks disk
    kept_files.switch_family(paths.root, FAMILIES["gateway_input_receipt"])
    assert not in_p.exists(), "legacy disk file should be retired after adoption"
    assert _exists_logical(in_p), "1d old receipt should still exist in gateway_state.sqlite3"

    # 这个请求没有终态（插话就是这样），靠每天一次单独收留下来的记录那一遍；机器睡过了那一刻，就由醒来后的下一轮补上
    gone = {}
    for hours in (5 * 24, 10 * 24, 10 * 24 + 1):
        now = T0 + hours * 3600
        while not compact_legacy_gateway_terminal_slice(paths, max_ms=500, unlink_grace_seconds=0.0, now=now)["complete"]:
            pass
        gone[hours] = not _exists_logical(in_p)
    assert not gone[5 * 24] and gone[10 * 24 + 1]
    with kept_files.read_connection(paths.root, scope="gateway") as conn:
        assert conn.execute("SELECT 1 FROM gw_seg_files WHERE directory='input_receipts' AND name=?", (in_p.name,)).fetchone()


def test_active_thread_and_pending_wake_preserved_across_retention(
    tmp_path: Path,
) -> None:
    home = _make_owner_home(tmp_path / "home", OwnerIdentity.provider_user("feishu", "u_feishu_1"))
    owner_home = Path(home.owner_home_dir)
    store = ConversationStore(owner_home / "conversations")

    t_active = T0 - 1 * DAY
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "feishu_user",
            "channel": "feishu",
            "channel_conversation_id": "chat_active_feishu",
            "channel_user_id": "feishu_user",
            "now": t_active,
        }
    )
    pending_sig = store.wakes.raise_signal(
        {
            "thread_id": thread.thread_id,
            "urgency": "normal",
            "reason": "scheduled_job_due",
            "dedupe_key": "feishu_pending_100",
            "retain_handled": False,
            "now": T0 - 100 * DAY,
        }
    )
    cb_day = owner_home / "memory_archive" / "snapshots" / "context_bundles" / _date_str(t_active)
    cb_day.mkdir(parents=True, exist_ok=True)
    fresh_bundle = cb_day / "bundle_feishu_1_a.json"
    fresh_bundle.write_text(json.dumps({"id": "fresh", "created_at": t_active}), encoding="utf-8")
    os.utime(fresh_bundle, (t_active, t_active))
    kept_files.switch_family(owner_home, FAMILIES["user_context_bundle"])

    config = AgentConfig()
    _drain_owner_retention(home, T0 + 10 * DAY, config=config)

    assert store.threads.load(thread.thread_id) is not None
    assert store.wakes.pending_one(pending_sig.wake_signal_id) is not None
    assert _exists_logical(fresh_bundle)
