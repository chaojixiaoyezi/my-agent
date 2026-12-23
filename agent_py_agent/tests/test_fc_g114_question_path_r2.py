"""114 会话返工回归测试：同片内跨线程/跨进程提交立即可见、双窗口交替绑定不回退旧会话、展示写返回即落盘、用量重放零凭据。"""
from __future__ import annotations

import json
import subprocess
import sys
import textwrap
import threading
from dataclasses import replace
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.gateway_parts import io as gateway_io
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope


def _usage_calls(*, input_tokens: int = 800, output_tokens: int = 50) -> dict[str, object]:
    return {
        "schema": "model_call_summary.v1",
        "usage_scope_id": "scope-114",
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
                "cache_read_input_tokens": 0,
                "cache_write_input_tokens": 0,
                "call_count": 1,
            }
        },
        "usage_breakdown": {
            "schema": "model_usage_breakdown.v1",
            "provider": {
                "input_tokens": input_tokens,
                "output_tokens": output_tokens,
                "cache_read_input_tokens": 0,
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


def test_in_scope_other_thread_and_other_process_commits_immediately_visible(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    created = store.threads.get_or_create(
        {
            "canonical_user_id": "u-114",
            "owner_id": "u-114",
            "owner_home": str(tmp_path),
            "channel": "feishu",
            "channel_conversation_id": "chat-114",
            "channel_user_id": "u-114",
            "title": "title-v0",
        }
    )

    with sqlite_connection_scope(True):
        # 先在当前执行片内读取一次，建立进程内缓存
        initial = store.threads.require(created.thread_id)
        assert initial.title == "title-v0"
        assert initial.active_task_ids == ()

        # 1) 同一执行片存续期间，另一个线程直接绑定任务并更新会话
        worker_errors: list[BaseException] = []

        def other_thread_commit() -> None:
            try:
                other_store = ConversationStore(root, initialize=False)
                other_store.tasks.bind(
                    {
                        "thread_id": created.thread_id,
                        "task_id": "srun_thread_commit_1",
                        "goal": "scheduled-turn-1",
                    }
                )
                other_store.threads.update_atomic(
                    created.thread_id,
                    lambda latest: replace(latest, title="title-v1"),
                )
            except BaseException as exc:  # noqa: BLE001
                worker_errors.append(exc)

        worker = threading.Thread(target=other_thread_commit)
        worker.start()
        worker.join(timeout=10.0)
        assert not worker.is_alive()
        assert not worker_errors

        # 当前片内的下一次读必须立刻看到新任务与新标题
        after_thread = store.threads.require(created.thread_id)
        assert after_thread.title == "title-v1"
        assert after_thread.active_task_ids == ("srun_thread_commit_1",)
        active_links, active_errors = store.tasks.active_report(created.thread_id)
        assert active_errors == []
        assert [link.task_id for link in active_links] == ["srun_thread_commit_1"]

        # 2) 同一执行片存续期间，另一个独立子进程提交修改（含等长标题连续改写与完成任务）
        script = textwrap.dedent(
            """
            import sys
            from dataclasses import replace
            from pathlib import Path
            from agent_py_agent.agent.conversation.store import ConversationStore

            root = Path(sys.argv[1])
            thread_id = sys.argv[2]
            ext_store = ConversationStore(root, initialize=False)
            ext_store.tasks.update_status({"thread_id": thread_id, "task_id": "srun_thread_commit_1", "status": "completed"})
            ext_store.tasks.bind({"thread_id": thread_id, "task_id": "srun_proc_commit_2", "goal": "scheduled-turn-2"})
            ext_store.threads.update_atomic(thread_id, lambda t: replace(t, title="title-v2"))
            """
        )
        proc = subprocess.run(
            [sys.executable, "-c", script, str(root), created.thread_id],
            capture_output=True,
            text=True,
            timeout=30.0,
            check=False,
        )
        assert proc.returncode == 0, proc.stdout + proc.stderr

        # 当前片内的下一次读必须立刻看到子进程提交的新值
        after_proc = store.threads.require(created.thread_id)
        assert after_proc.title == "title-v2"
        assert after_proc.active_task_ids == ("srun_proc_commit_2",)
        active_links_2, active_errors_2 = store.tasks.active_report(created.thread_id)
        assert active_errors_2 == []
        assert [link.task_id for link in active_links_2] == ["srun_proc_commit_2"]


def test_two_windows_alternating_bindings_never_revert_latest_for_user(tmp_path: Path) -> None:
    root = tmp_path / "conversations"
    ws_a = tmp_path / "ws_a"
    ws_b = tmp_path / "ws_b"
    ws_a.mkdir()
    ws_b.mkdir()

    window_a = ConversationStore(root)
    window_b = ConversationStore(root, initialize=False)
    observer = ConversationStore(root, initialize=False)

    req_a = {
        "canonical_user_id": "user-shared",
        "owner_id": "user-shared",
        "owner_home": str(tmp_path),
        "channel": "feishu",
        "channel_conversation_id": "conv-window-a",
        "channel_user_id": "user-shared",
        "cwd": str(ws_a),
        "runtime_workspace_roots": (str(ws_a),),
    }
    req_b = {
        "canonical_user_id": "user-shared",
        "owner_id": "user-shared",
        "owner_home": str(tmp_path),
        "channel": "feishu",
        "channel_conversation_id": "conv-window-b",
        "channel_user_id": "user-shared",
        "cwd": str(ws_b),
        "runtime_workspace_roots": (str(ws_b),),
    }

    thread_a = window_a.threads.get_or_create(req_a)
    window_a.threads.record_user_activity(thread_a.thread_id, request_id="req-a-0")
    assert observer.threads.latest_for_user_report("user-shared")[0].thread_id == thread_a.thread_id

    thread_b = window_b.threads.get_or_create(req_b)
    window_b.threads.record_user_activity(thread_b.thread_id, request_id="req-b-0")
    assert thread_b.thread_id != thread_a.thread_id
    assert observer.threads.latest_for_user_report("user-shared")[0].thread_id == thread_b.thread_id

    # 两个窗口在各自执行片内快速交替绑定同一用户的不同会话，最近会话始终指向刚绑定的那一个，绝不回退到旧会话
    for step in range(12):
        with sqlite_connection_scope(True):
            bound_a = window_a.threads.get_or_create(req_a)
            assert bound_a.thread_id == thread_a.thread_id
            assert window_a.threads.latest_for_user_report("user-shared")[0].thread_id == thread_a.thread_id
            assert window_b.threads.latest_for_user_report("user-shared")[0].thread_id == thread_a.thread_id
            assert observer.threads.latest_for_user_report("user-shared")[0].thread_id == thread_a.thread_id

        with sqlite_connection_scope(True):
            bound_b = window_b.threads.get_or_create(req_b)
            assert bound_b.thread_id == thread_b.thread_id
            assert window_b.threads.latest_for_user_report("user-shared")[0].thread_id == thread_b.thread_id
            assert window_a.threads.latest_for_user_report("user-shared")[0].thread_id == thread_b.thread_id
            assert observer.threads.latest_for_user_report("user-shared")[0].thread_id == thread_b.thread_id

        assert (
            observer.threads.resolve_report(
                channel="feishu", channel_conversation_id="conv-window-a", channel_user_id="user-shared"
            )[0].thread_id
            == thread_a.thread_id
        )
        assert (
            observer.threads.resolve_report(
                channel="feishu", channel_conversation_id="conv-window-b", channel_user_id="user-shared"
            )[0].thread_id
            == thread_b.thread_id
        )


def test_display_update_persisted_upon_return_and_failure_does_not_claim_success(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    created = store.threads.create(canonical_user_id="u-display")
    thread_path = store.storage.thread_path(created.thread_id)

    with sqlite_connection_scope(True):
        returned = store.threads.update_provider_context_observation(
            created.thread_id,
            {"input_tokens": 2048, "observed_at": 99.0},
            expected_compact_generation=0,
        )
        assert returned.provider_context_observation["input_tokens"] == 2048
        # 调用方在执行片尚未退出、刚拿到返回值的同一刻，磁盘文件必须已经落盘
        on_disk = json.loads(thread_path.read_text(encoding="utf-8"))
        assert on_disk["provider_context_observation"]["input_tokens"] == 2048

        def fail_write(*args, **kwargs):
            raise OSError("simulated disk write failure")

        monkeypatch.setattr(gateway_io, "write_private_json_file_atomic_no_newline_unlocked", fail_write)
        with pytest.raises(OSError, match="simulated disk write failure"):
            store.threads.update_provider_context_observation(
                created.thread_id,
                {"input_tokens": 4096, "observed_at": 100.0},
                expected_compact_generation=0,
            )

    # 写盘失败后不论内存重读还是新开 Store 都保持前一次已落盘的真实值
    assert store.threads.require(created.thread_id).provider_context_observation["input_tokens"] == 2048
    assert (
        ConversationStore(root, initialize=False)
        .threads.require(created.thread_id)
        .provider_context_observation["input_tokens"]
        == 2048
    )


def test_usage_replay_without_new_usage_creates_no_pending_credential(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "conversations"
    store = ConversationStore(root)
    thread = store.threads.create(canonical_user_id="u-usage")

    add_req = {
        "event_id": "evt-add-114",
        "thread_id": thread.thread_id,
        "request_id": "req-114-a",
        "run_id": "run-114-a",
        "task_id": "",
        "source": "gateway_ask",
        "model_calls": _usage_calls(input_tokens=300, output_tokens=20),
    }
    snap_req = {
        "event_id": "evt-snap-114",
        "thread_id": thread.thread_id,
        "request_id": "req-114-b",
        "run_id": "run-114-b",
        "task_id": "",
        "source": "gateway_ask",
        "model_calls": _usage_calls(input_tokens=600, output_tokens=40),
    }

    first_add = store.model_usage.append_once(add_req)
    first_snap = store.model_usage.append_snapshot_once(snap_req)
    assert store.model_usage.wait_window_sources()
    pending_dir = store.model_usage._source_index().pending_directory
    assert list(pending_dir.glob("*.json")) == []

    # 重新打开全新的 Store 实例（清空进程内 _committed_events 快路），重放既有事件不得创建任何待处理凭据
    reopened = ConversationStore(root, initialize=False)

    def forbid_begin_usage_source(_thread_id: str):
        pytest.fail("幂等重放已有用量事件不应创建待处理凭据")

    monkeypatch.setattr(reopened.model_usage, "_begin_usage_source", forbid_begin_usage_source)
    assert reopened.model_usage.append_once(add_req) == first_add
    assert reopened.model_usage.append_snapshot_once(snap_req) == first_snap
    assert list(pending_dir.glob("*.json")) == []

    # 即使删除单线程 UsageIndex 强制走冷前缀/全扫重放分支，重放既有事件同样不创建待处理凭据
    usage_index_path = reopened.model_usage._index(thread.thread_id).path
    for suffix in ("", "-wal", "-shm"):
        Path(str(usage_index_path) + suffix).unlink(missing_ok=True)
    reopened_cold = ConversationStore(root, initialize=False)
    monkeypatch.setattr(reopened_cold.model_usage, "_begin_usage_source", forbid_begin_usage_source)
    assert reopened_cold.model_usage.append_once(add_req) == first_add
    assert reopened_cold.model_usage.append_snapshot_once(snap_req) == first_snap
    assert list(pending_dir.glob("*.json")) == []
