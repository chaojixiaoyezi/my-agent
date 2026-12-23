"""103 回答一句话时，同一份记录只读一遍：调用次数硬上限、整目录替换代际检测、空库零打开与并发可见性测试。"""
from __future__ import annotations

import json
import os
import sys
import time
from collections import Counter
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation import observation_index as observation_module
from agent_py_agent.agent.conversation.models import ConversationThread
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.runtime_errors import DataCorruptionError

_TRACKED_AUDIT_EVENTS = {
    "os.stat": "stat",
    "os.lstat": "lstat",
    "open": "open",
    "os.scandir": "scandir",
    "os.mkdir": "mkdir",
    "os.replace": "replace",
    "os.rename": "replace",
    "os.unlink": "unlink",
    "os.remove": "unlink",
    "sqlite3.connect": "sqlite.connect",
}


@contextmanager
def _count_path_calls(root: Path):
    """用 Python 审计钩子确定性统计落在测试目录内的底层文件调用次数（不依赖墙钟时间）。"""
    prefixes = (str(root), str(root.resolve(strict=False)))
    counts: Counter[str] = Counter()
    replaces_by_name: Counter[str] = Counter()
    active = True

    def _matches(arg: object) -> str | None:
        if isinstance(arg, int):
            return None
        text = os.fsdecode(arg) if isinstance(arg, (str, bytes, os.PathLike)) else ""
        if not text:
            return None
        normalized = text[7:] if text.startswith("file://") else text
        for prefix in prefixes:
            if normalized == prefix or normalized.startswith(prefix + os.sep):
                return normalized
        return None

    def _hook(event: str, args: tuple) -> None:
        if not active:
            return
        kind = _TRACKED_AUDIT_EVENTS.get(event)
        if kind is None or not args:
            return
        matched = None
        if kind == "replace" and len(args) >= 2:
            matched = _matches(args[1]) or _matches(args[0])
        else:
            matched = _matches(args[0])
        if matched is None:
            return
        counts[kind] += 1
        if kind == "replace":
            replaces_by_name[Path(matched.split("?", 1)[0]).name] += 1

    sys.addaudithook(_hook)
    try:
        yield counts, replaces_by_name
    finally:
        active = False


def _context_usage_fixture(tokens: int = 42_100) -> dict[str, object]:
    return {
        "schema": "model_visible_context_usage.v1",
        "estimated": True,
        "context_window_tokens": 128_000,
        "compact_trigger_tokens": 115_200,
        "current_tokens": tokens,
        "prompt_tokens": 10_000,
        "messages_tokens": tokens - 20_000,
        "runtime_guidance_tokens": 0,
        "tool_schema_tokens": 10_000,
        "protocol": "native",
    }


def _metrics_fixture(*, sampled_at_ns: int, pending: bool, input_tokens: int, output_tokens: int) -> dict[str, object]:
    return {
        "schema": "model_runtime_metrics.v1",
        "sampled_at_ns": sampled_at_ns,
        "pending": pending,
        "model_rounds": 1,
        "retry_count": 0,
        "tool_count": 0,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "estimated_tokens": 0,
        "totals_known": True,
    }


def _usage_snapshot_calls(*, input_tokens: int = 1200, output_tokens: int = 80) -> dict[str, object]:
    return {
        "schema": "model_call_summary.v1",
        "usage_scope_id": "scope-q1",
        "physical_model_attempt_count": 1,
        "logical_model_turn_count": 1,
        "backends": ["echo"],
        "models": ["fake-model"],
        "backend_attempt_counts": {"echo": 1},
        "model_attempt_counts": {"fake-model": 1},
        "status_counts": {"finished": 1, "failed": 0, "timed_out": 0, "started": 0},
        "usage_by_model": {
            "fake-model": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": 600,
                "cache_write_input_tokens": 0,
                "call_count": 1,
            }
        },
        "usage_breakdown": {
            "schema": "model_usage_breakdown.v1",
            "provider": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": 600,
                "cache_write_input_tokens": 0,
                "call_count": 1,
            },
            "estimated": {
                "input_tokens": 0,
                "output_tokens": 0,
                "call_count": 0,
                "unfinished_input_tokens": 0,
                "unfinished_call_count": 0,
            },
        },
    }


def test_single_question_conversation_path_file_calls_and_write_coalescing(tmp_path: Path) -> None:
    root = tmp_path / "owner" / "workspace" / "conversations"
    workspace_dir = tmp_path / "owner" / "workspace" / "project"
    workspace_dir.mkdir(parents=True)
    store = ConversationStore(root)

    bind_request = {
        "canonical_user_id": "feishu:ou_user_1",
        "owner_id": "feishu:ou_user_1",
        "owner_home": str(tmp_path / "owner"),
        "channel": "feishu",
        "channel_conversation_id": "oc_chat_1",
        "channel_user_id": "ou_user_1",
        "cwd": str(workspace_dir),
        "runtime_workspace_roots": (str(workspace_dir),),
    }
    # 先完成会话首次建档（模拟已有会话上回答新的一句话）
    seeded = store.threads.get_or_create(bind_request)
    store.threads.record_user_activity(seeded.thread_id, request_id="gwreq-seed")
    store.messages.append({"thread_id": seeded.thread_id, "role": "user", "content": "上一句"})
    store.messages.append({"thread_id": seeded.thread_id, "role": "assistant", "content": "上一句回复"})
    thread_filename = store.storage.thread_path(seeded.thread_id).name

    request_id = "gwreq-msg-103"
    guidance_targets = (
        ("request", request_id),
        ("agent_run", f"run-{request_id}"),
        ("task", "task-main"),
        ("thread", seeded.thread_id),
    )

    with _count_path_calls(tmp_path) as (counts, replaces_by_name):
        # 1. HTTP 入口预检
        t_http = store.threads.get_or_create(bind_request)
        t_http = store.threads.record_user_activity(t_http.thread_id, request_id=request_id)
        assert t_http.thread_id == seeded.thread_id

        # 2. 模型调用前执行片（gw-exec continuation advance #1）
        with sqlite_connection_scope(True):
            t_pre = store.threads.get_or_create(bind_request)
            t_pre = store.threads.record_user_activity(t_pre.thread_id, request_id=request_id)
            assert store.threads.load_report(seeded.thread_id)[0] is not None
            t_ctx = store.threads.get_or_create(bind_request)
            t_ctx = store.threads.record_user_activity(t_ctx.thread_id, request_id=request_id)
            assert t_ctx.thread_id == seeded.thread_id
            assert store.threads.load_report(seeded.thread_id)[0] is not None

            store.messages.append(
                {
                    "thread_id": seeded.thread_id,
                    "role": "user",
                    "content": "你好",
                    "channel": "feishu",
                    "request_id": request_id,
                }
            )
            # 同片内后续 5 次线程读取必须直接复用已核验快照，不再重复读盘
            for _ in range(5):
                loaded = store.threads.require(seeded.thread_id)
                assert loaded.metadata.get("last_user_activity_request_id") == request_id

            for target_type, target_id in guidance_targets:
                assert store.guidance.pending_report(target_type, target_id, limit=20) == ([], [])
            assert store.observations.planning_pending_page(limit=16, deadline=time.monotonic() + 1.0) == ([], None)

            # 模型请求前连续两次纯展示更新在返回给调用方前均已各自落盘
            store.model_usage.update_context_usage(
                seeded.thread_id, _context_usage_fixture(45_000), expected_compact_generation=0
            )
            immediate_disk = json.loads(
                store.storage.thread_path(seeded.thread_id).read_text(encoding="utf-8")
            )
            assert immediate_disk["model_context_usage"]["current_tokens"] == 45_000
            store.model_usage.update_metrics(
                seeded.thread_id,
                _metrics_fixture(sampled_at_ns=1_000_000, pending=True, input_tokens=0, output_tokens=0),
            )

        # 作用域退出后两项展示状态均在盘上
        mid_disk = ConversationStore(root, initialize=False).threads.require(seeded.thread_id)
        assert mid_disk.model_context_usage["current_tokens"] == 45_000
        assert mid_disk.model_metrics["pending"] is True

        # 3. 模型返回后执行片（gw-exec continuation advance #2）
        usage_req = {
            "thread_id": seeded.thread_id,
            "request_id": request_id,
            "run_id": f"run-{request_id}",
            "task_id": "",
            "source": "gateway_ask",
            "model_calls": _usage_snapshot_calls(),
        }
        with sqlite_connection_scope(True):
            for target_type, target_id in guidance_targets:
                assert store.guidance.pending_report(target_type, target_id, limit=20) == ([], [])
            first_usage = store.model_usage.append_snapshot_once(usage_req)
            store.model_usage.update_metrics(
                seeded.thread_id,
                _metrics_fixture(sampled_at_ns=2_000_000, pending=False, input_tokens=1200, output_tokens=80),
            )
            store.threads.update_provider_context_observation(
                seeded.thread_id,
                {"input_tokens": 1200, "observed_at": 1234.5},
                expected_compact_generation=0,
            )
            store.model_usage.update_metrics(
                seeded.thread_id,
                _metrics_fixture(sampled_at_ns=2_000_500, pending=False, input_tokens=1200, output_tokens=80),
            )
            assert store.threads.require(seeded.thread_id).provider_context_observation["input_tokens"] == 1200
            store.messages.append(
                {
                    "thread_id": seeded.thread_id,
                    "role": "assistant",
                    "content": "你好！有什么可以帮你？",
                    "channel": "feishu",
                    "request_id": request_id,
                }
            )
            for target_type, target_id in guidance_targets:
                assert store.guidance.pending_report(target_type, target_id, limit=20) == ([], [])
            assert store.observations.planning_pending_page(limit=16, deadline=time.monotonic() + 1.0) == ([], None)
            # 回合收尾的相同累计快照幂等结算只做一次 stat 核对，不重开索引库与双文件锁
            replayed_usage = store.model_usage.append_snapshot_once(usage_req)
            assert replayed_usage == first_usage

    total_calls = sum(counts.values())
    assert total_calls <= 240, f"expected <= 240 file calls for 1 question path, got {total_calls}: {dict(counts)}"
    assert replaces_by_name[thread_filename] <= 8, (
        f"expected thread writes <= 8, got {replaces_by_name[thread_filename]}: {dict(replaces_by_name)}"
    )
    assert replaces_by_name["channel_bindings.json"] == 0
    assert replaces_by_name["user_latest_threads.json"] == 0
    assert not (root / ".guidance-pending.sqlite3").exists()
    assert not (root.parent / f".{root.name}-observations.sqlite3").exists()

    reopened = ConversationStore(root, initialize=False)
    final_thread = reopened.threads.require(seeded.thread_id)
    assert final_thread.model_context_usage["current_tokens"] == 45_000
    assert final_thread.model_metrics["pending"] is False
    assert final_thread.model_metrics["sampled_at_ns"] == 2_000_500
    assert final_thread.provider_context_observation["input_tokens"] == 1200
    assert reopened.model_usage.summary(seeded.thread_id)["provider"]["input_tokens"] == 1200


def test_empty_guidance_and_observations_do_not_open_or_create_sqlite_indexes(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    guidance_index = store.guidance.ledger.pending_index()
    obs_index = store.observations._index

    with _count_path_calls(tmp_path) as (counts, _):
        for target_type, target_id in (
            ("thread", "t-1"),
            ("request", "req-1"),
            ("agent_run", "run-1"),
            ("task", "task-1"),
        ):
            assert store.guidance.pending_report(target_type, target_id, limit=10) == ([], [])
            assert guidance_index.pending_presence(target_type, target_id) is False
            assert guidance_index.has_pending(target_type, target_id) is False
            assert guidance_index.list_pending(target_type, target_id) == []
            assert guidance_index.refresh(target_type, target_id) is True
        assert guidance_index.delivered_many(["g-missing"]) == {}

        assert obs_index.pending(20) == []
        assert obs_index.planning_pending_page(16) == ([], None)
        assert obs_index.handled(["obs-missing"]) == {}
        assert obs_index.maintenance()["coverage"] == "complete"

    assert counts["sqlite.connect"] == 0
    assert not guidance_index.path.exists()
    assert not obs_index.path.exists()

    # 一旦真实写入引导消息与观察事件，立即建库并准确可见
    thread = store.threads.get_or_create({"canonical_user_id": "u1", "now": 10.0})
    g_entry = store.guidance.append(
        {"target_type": "thread", "target_id": thread.thread_id, "message": "补充说明"}
    )
    assert [item.guidance_id for item in store.guidance.pending("thread", thread.thread_id)] == [g_entry.guidance_id]
    guidance_index.mark_delivered([g_entry.guidance_id], 20.0)
    assert store.guidance.pending("thread", thread.thread_id) == []

    o_entry = store.observations.append(
        {"thread_id": thread.thread_id, "requires_main_agent": True, "summary": "后台完成"}
    )
    page, cursor = store.observations.planning_pending_page(limit=16)
    assert cursor is None and [item.observation_id for item in page] == [o_entry.observation_id]
    obs_index.ack([o_entry.observation_id], 30.0)
    assert store.observations.planning_pending_page(limit=16) == ([], None)


def test_directory_whole_replacement_detected_by_generation_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    t_old = store.threads.get_or_create(
        {"canonical_user_id": "u-old", "channel": "chat", "channel_conversation_id": "c1", "channel_user_id": "u-old"}
    )
    listed_before, errors_before = store.threads.list_report(limit=20)
    assert errors_before == [] and [t.thread_id for t in listed_before] == [t_old.thread_id]

    # 1. 验证常规读写不再调用 Path.resolve
    original_resolve = Path.resolve
    resolve_calls: list[Path] = []

    def _spy_resolve(self: Path, *args, **kwargs):
        resolve_calls.append(self)
        return original_resolve(self, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", _spy_resolve)
    store.threads.update_display_atomic(
        t_old.thread_id,
        lambda latest: replace(latest, model_metrics={"schema": "model_runtime_metrics.v1", "sampled_at_ns": 1}),
    )
    store.threads.update_atomic(t_old.thread_id, lambda latest: replace(latest, title="新标题"))
    assert store.threads.list_report(limit=20)[0][0].title == "新标题"
    assert resolve_calls == []
    monkeypatch.setattr(Path, "resolve", original_resolve)

    # 2. 整个 threads 目录被替换成新 inode 目录时，不重建 Store 对象也由代际检查发现并刷新列表投影
    replacement_threads = tmp_path / "threads_replacement"
    replacement_threads.mkdir(mode=0o700)
    t_new = ConversationThread(
        thread_id="thread-replaced001",
        canonical_user_id="u-new",
        owner_id="u-new",
        owner_home=str(tmp_path),
        title="换目录后的会话",
        created_at=500.0,
        updated_at=500.0,
    )
    write_json_file_atomic(replacement_threads / f"{t_new.thread_id}.json", t_new.to_dict())

    retired_threads = tmp_path / "threads_retired"
    store.storage.threads_dir.rename(retired_threads)
    replacement_threads.rename(store.storage.threads_dir)

    listed_after, errors_after = store.threads.list_report(limit=20)
    if any(err.get("error_code") == "THREAD_INDEX_PARTIAL" for err in errors_after):
        store.threads._get_read_index().maintain()
        listed_after, errors_after = store.threads.list_report(limit=20)
    assert errors_after == []
    assert [t.thread_id for t in listed_after] == [t_new.thread_id]

    # 3. 观察目录为空并已建立稳定目录戳后，整个 observations 目录被替换为含观察分片的新目录时立即被发现
    monkeypatch.setattr(observation_module, "cache_entry_trustworthy", lambda _mtime_ns: True)
    obs_index = store.observations._index
    assert obs_index.planning_pending_page(16) == ([], None)
    assert obs_index._empty_dir_stamp is not None

    other_root = tmp_path / "other_conversations"
    other_store = ConversationStore(other_root)
    other_thread = other_store.threads.get_or_create({"canonical_user_id": "u2", "now": 1.0})
    injected_obs = other_store.observations.append(
        {"thread_id": other_thread.thread_id, "requires_main_agent": True, "summary": "整目录换入"}
    )
    retired_obs = tmp_path / "obs_retired"
    store.storage.observations_dir.rename(retired_obs)
    other_store.storage.observations_dir.rename(store.storage.observations_dir)

    events, _ = obs_index.planning_pending_page(16)
    assert [e.observation_id for e in events] == [injected_obs.observation_id]

    # 4. ScanIndex 整目录替换同样递增 _clear_generation 并丢弃旧目录条目
    wakes_dir = store.storage.wake_queue_dir / "normal"
    sig = store.wakes.raise_signal({"thread_id": t_new.thread_id, "reason": "timer", "urgency": "normal"})
    assert [w.wake_signal_id for w in store.wakes.pending()] == [sig.wake_signal_id]
    replacement_wakes = tmp_path / "wakes_replacement"
    replacement_wakes.mkdir(mode=0o700)
    wakes_dir.rename(tmp_path / "wakes_retired")
    replacement_wakes.rename(wakes_dir)
    assert store.wakes.pending() == []


def test_multi_window_cas_and_external_process_visibility_preserved(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    dir_a = tmp_path / "ws_a"
    dir_b = tmp_path / "ws_b"
    dir_a.mkdir()
    dir_b.mkdir()

    window_1 = ConversationStore(root)
    window_2 = ConversationStore(root, initialize=False)
    created = window_1.threads.create(canonical_user_id="u1", workspace_root=str(dir_a), cwd=str(dir_a))

    # 两个窗口交错修改同一会话不同字段，均基于文件锁内最新记录合并，不丢失彼此更新
    with sqlite_connection_scope(True):
        window_1.threads.update_display_atomic(
            created.thread_id,
            lambda t: replace(t, model_metrics={"schema": "model_runtime_metrics.v1", "sampled_at_ns": 10}),
        )
        window_2.threads.update_atomic(
            created.thread_id,
            lambda t: replace(t, metadata={**t.metadata, "window_2_flag": "kept"}),
        )
        window_1.threads.update_atomic(
            created.thread_id,
            lambda t: replace(t, title="窗口一标题"),
        )

    merged = window_2.threads.require(created.thread_id)
    assert merged.title == "窗口一标题"
    assert merged.metadata.get("window_2_flag") == "kept"
    assert merged.model_metrics.get("sampled_at_ns") == 10

    # 既有目录修订 CAS 冲突保护完整保留
    switched = window_1.threads.switch_workspace(created.thread_id, str(dir_b), expected_revision=merged.revision)
    assert switched.revision == merged.revision + 1
    with pytest.raises(RuntimeError, match="WORKSPACE_REVISION_CONFLICT"):
        window_2.threads.switch_workspace(created.thread_id, str(dir_a), expected_revision=merged.revision)

    # 外部进程直接改写会话 JSON 后，下一句话（新的 sqlite_connection_scope）立即可见
    thread_path = window_1.storage.thread_path(created.thread_id)
    raw = json.loads(thread_path.read_text(encoding="utf-8"))
    raw["title"] = "外部进程修改的标题"
    write_json_file_atomic(thread_path, raw)

    with sqlite_connection_scope(True):
        observed = window_1.threads.require(created.thread_id)
        assert observed.title == "外部进程修改的标题"

    # 用量快照同 event_id 异文重放仍严格报 DataCorruptionError
    common = {
        "event_id": "usage-cas-check",
        "thread_id": created.thread_id,
        "request_id": "req-1",
        "run_id": "run-1",
        "task_id": "",
        "source": "gateway_ask",
    }
    window_1.model_usage.append_snapshot_once({**common, "model_calls": _usage_snapshot_calls(input_tokens=500)})
    with pytest.raises(DataCorruptionError, match="event id reused with different input"):
        window_1.model_usage.append_snapshot_once({**common, "model_calls": _usage_snapshot_calls(input_tokens=999)})
