"""RF-W4：LocalStore 存量宽权限收敛、只读门类型化原因、TUI 可执行提示与有界原子子代理看板。"""

from __future__ import annotations

import json
import logging
import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError, tighten_private_dir
from agent_py_agent.agent.conversation import agent_activity
from agent_py_agent.agent.gateway_parts.http_handlers import _notice_view_errors
from agent_py_agent.agent.io.readonly_sqlite import (
    ProjectionPermissionRepairRequired,
    ProjectionReadUnavailableError,
    readonly_sqlite_connection,
)
from agent_py_agent.agent.local_storage import schema as local_schema
from agent_py_agent.agent.memory_store.owner_resources import build_owner_local_store
from agent_py_agent.agent.subagents.reports import SubAgentBoard, SubAgentBoardItem
from agent_py_agent.agent.subagents.services.board import service as board_service
from agent_py_agent.agent.user_space.runtime_paths import resolve_runtime_paths_for_agent
from agent_py_agent.cli import local_status_snapshot
from agent_py_agent.cli.chat_parts.tui_block_renderer import _background_sync_warning
from agent_py_agent.cli.chat_parts.tui_threading import (
    _BackgroundPollReport,
    _first_notice_view_error,
)

pytestmark = pytest.mark.skipif(os.name == "nt", reason="POSIX 权限位语义")

_SCHEMA_LOGGER = local_schema.__name__


def _mode(path: Path) -> int:
    return stat.S_IMODE(path.lstat().st_mode)


def _wide_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o755)
    return path


@pytest.fixture
def managed_local_store(tmp_path):
    owner = tmp_path / "owner"
    config = SimpleNamespace()
    resolution = resolve_runtime_paths_for_agent(config, tmp_path, SimpleNamespace(owner_home_dir=owner))
    return resolution.paths["local_store_path"].parent, lambda: build_owner_local_store(
        config, resolution, owner_home_dir=owner,
    )


def test_t4_1_tighten_converges_owned_wide_directory_and_never_loosens(tmp_path):
    wide = _wide_dir(tmp_path / "local_store")
    assert tighten_private_dir(wide) == 0o755
    assert _mode(wide) == 0o700
    assert tighten_private_dir(wide) is None
    stricter = tmp_path / "stricter"
    stricter.mkdir(mode=0o500)
    try:
        assert tighten_private_dir(stricter) is None
        assert _mode(stricter) == 0o500
    finally:
        os.chmod(stricter, 0o700)


def test_t4_1_tighten_refuses_symlinked_directory_without_touching_target(tmp_path):
    target = _wide_dir(tmp_path / "real")
    link = tmp_path / "local_store"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        tighten_private_dir(link)
    assert _mode(target) == 0o755


def test_t4_1_tighten_foreign_owner_is_typed_permission_error(tmp_path, monkeypatch):
    wide = _wide_dir(tmp_path / "local_store")
    monkeypatch.setattr(nofollow_fs.os, "geteuid", lambda: os.getuid() + 4242)
    with pytest.raises(PermissionError):
        tighten_private_dir(wide)
    monkeypatch.undo()
    assert _mode(wide) == 0o755


def test_t4_1_tighten_without_dir_fd_support_uses_portable_no_follow_branch(tmp_path, monkeypatch):
    monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    wide = _wide_dir(tmp_path / "local_store")
    assert tighten_private_dir(wide) == 0o755
    assert _mode(wide) == 0o700
    target = _wide_dir(tmp_path / "real")
    link = tmp_path / "linked"
    link.symlink_to(target, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        tighten_private_dir(link)
    assert _mode(target) == 0o755


@pytest.mark.parametrize("portable", [False, True])
def test_t4_1_tighten_canonical_root_rejects_linked_intermediate(tmp_path, monkeypatch, portable):
    if portable:
        monkeypatch.setattr(nofollow_fs, "_supports_dir_fd", lambda: False)
    owner = tmp_path / "owner"
    owner.mkdir()
    external = _wide_dir(tmp_path / "external" / "local_store")
    linked_parent = owner / "workspace"
    linked_parent.symlink_to(external.parent, target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        tighten_private_dir(linked_parent / "local_store", canonical_root=owner)
    assert _mode(external) == 0o755


def test_t4_1_local_store_open_converges_legacy_root_and_logs(managed_local_store, caplog):
    root, open_store = managed_local_store
    _wide_dir(root)
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        open_store()
    assert _mode(root) == 0o700
    assert any("LOCAL_STORE_PERMISSION_CONVERGED old_mode=0o755" in record.getMessage() for record in caplog.records)


def test_t4_1_local_store_open_survives_unconvergeable_root(managed_local_store, caplog, monkeypatch):
    root, open_store = managed_local_store
    root.mkdir(parents=True, mode=0o700)

    def refuse(_directory, *, canonical_root):
        assert canonical_root in root.parents
        raise PermissionError("private directory belongs to another identity")

    monkeypatch.setattr(local_schema, "tighten_private_dir", refuse)
    with caplog.at_level(logging.WARNING, logger=_SCHEMA_LOGGER):
        store = open_store()
    assert store.db_path.exists()
    assert any("LOCAL_STORE_PERMISSION_UNCONVERGED error_type=PermissionError" in record.getMessage()
               for record in caplog.records)


def test_t4_2_passive_read_on_wide_root_reports_typed_repair_reason(managed_local_store):
    _, open_store = managed_local_store
    store = open_store()
    os.chmod(store.root, 0o755)
    with pytest.raises(ProjectionPermissionRepairRequired):
        store.list_agent_tree("task-1")
    with pytest.raises(ProjectionReadUnavailableError) as caught:
        with readonly_sqlite_connection(store.db_path, blocking=False):
            pass
    assert caught.value.reason == "projection_permission_repair_required"
    assert caught.value.retryable is False
    assert str(store.root) not in str(caught.value)
    assert "repair the default directory" in str(caught.value)
    assert "dedicated directory with mode 0700" in str(caught.value)
    # 写端再次打开后被动读恢复。
    open_store()
    assert store.list_agent_tree("task-1") is not None


def test_t4_2_activity_warning_carries_typed_reason_only_for_repair_errors():
    def reader_raising(error):
        def list_agent_tree(_task_id):
            raise error
        manager = SimpleNamespace(
            local_store=SimpleNamespace(list_agent_tree=list_agent_tree),
            list_runs_by_ids_report=lambda ids: SimpleNamespace(runs=[], load_errors=[]),
        )
        return SimpleNamespace(subagents=manager)

    options = {"root_task_ids": {"root-1"}, "parent_run_ids": set(), "depth": 1}
    tasks, warnings = agent_activity._related_subagent_tasks(
        reader_raising(ProjectionPermissionRepairRequired("projection directory requires permission repair")), **options,
    )
    assert tasks is None
    assert warnings == ["subagent_runs_unavailable", "projection_permission_repair_required"]
    _tasks, warnings = agent_activity._related_subagent_tasks(reader_raising(PermissionError("denied")), **options)
    assert warnings == ["subagent_runs_unavailable"]


def test_t4_2_gateway_view_error_round_trips_to_actionable_tui_footer():
    activity = {"subagent_projection_ok": False,
                "subagent_projection_warnings": ["subagent_runs_unavailable", "projection_permission_repair_required"]}
    errors = _notice_view_errors(True, activity)
    assert errors == [{
        "view": "subagents",
        "error_code": "PROJECTION_PERMISSION_REPAIR_REQUIRED",
        "effect_outcome": "not_started",
        "next_action": errors[0]["next_action"],
    }]
    assert "默认目录可重启 Gateway" in errors[0]["next_action"]
    assert "自定义路径请使用权限为 0700 的专用目录" in errors[0]["next_action"]
    payload = {"ok": False, "view_errors": errors}
    error = _first_notice_view_error(payload)
    report = _BackgroundPollReport(context=("", None, "session", 0))
    report.observe({**payload, "error_code": error["error_code"]}, view=error["view"])
    footer = _background_sync_warning(report.observation())
    assert "子代理列表读取被拒" in footer and "自定义路径请使用 0700 专用目录" in footer
    assert "正在重试" not in footer
    # 普通视图失败保持原通用回执与重试提示。
    generic = _notice_view_errors(True, {"subagent_projection_ok": False,
                                         "subagent_projection_warnings": ["subagent_runs_unavailable"]})
    assert generic[0]["error_code"] == "NOTICE_VIEW_UNAVAILABLE"


def _board_item(index: int, *, goal_chars: int, risky: bool) -> SubAgentBoardItem:
    values = {
        "id": f"subagent-{index:05d}", "root_id": "root", "parent_id": "root", "depth": 1, "status": "BLOCKED",
        "verification_status": "unverified", "channel_status": "ok", "owner": "main", "supervisor": "main",
        "final_owner": "main", "goal": "目标" * goal_chars, "updated_at": 1_000.0 + index, "heartbeat_at": 0.0,
        "evidence_count": 0, "open_request_count": 1, "open_gap_count": 0, "child_count": 0, "takeover_by": "",
        "locked_file_count": 0, "risk_flags": ["blocked"] if risky else [], "task_root": "", "final_report_ref": "",
    }
    return SubAgentBoardItem(**values)


def _large_board(count: int, *, goal_chars: int) -> SubAgentBoard:
    items = [_board_item(index, goal_chars=goal_chars, risky=index % 5 == 0) for index in range(count)]
    hot = [item for item in items if item.risk_flags]
    return SubAgentBoard(generated_at=1_000.0, summary={"total": count}, hot_list=hot, recent=items[:20], items=items)


def test_t4_3_board_snapshot_is_bounded_and_keeps_reader_shape():
    board = _large_board(467, goal_chars=600)
    text = board_service._board_snapshot_text(board, max_bytes=local_status_snapshot._STATUS_FILE_BYTES)
    assert len(text.encode("utf-8")) <= local_status_snapshot._STATUS_FILE_BYTES
    payload = json.loads(text)
    assert payload["items"] == [] and payload["items_total"] == 467 and payload["items_truncated"] is True
    assert payload["hot_list_total"] == len(board.hot_list) and payload["hot_list_truncated"] is False
    assert all(len(row["goal"]) <= 100 for row in [*payload["hot_list"], *payload["recent"]])
    assert [row["id"] for row in payload["hot_list"]] == [item.id for item in board.hot_list]


def test_t4_3_board_snapshot_trims_lowest_risk_tail_to_fit_cap():
    board = _large_board(400, goal_chars=60)
    full = board_service._board_snapshot_text(board, max_bytes=None)
    cap = len(full.encode("utf-8")) // 2
    payload = json.loads(board_service._board_snapshot_text(board, max_bytes=cap))
    assert payload["hot_list_truncated"] is True
    assert 0 < len(payload["hot_list"]) < len(board.hot_list)
    assert [row["id"] for row in payload["hot_list"]] == [item.id for item in board.hot_list[:len(payload["hot_list"])]]
    assert payload["hot_list_total"] == len(board.hot_list)
    assert len(json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8")) + 1 <= cap


def test_t4_3_write_board_is_atomic_private_and_never_torn(tmp_path):
    manager = SimpleNamespace(workspace=tmp_path)
    service = board_service.SubAgentBoardService(manager)
    boards = [_large_board(200, goal_chars=40 + index) for index in range(12)]
    target = tmp_path / "subagent_board.json"
    torn: list[str] = []
    stop = threading.Event()

    def reader():
        while not stop.is_set():
            try:
                raw = target.read_bytes()
            except FileNotFoundError:
                continue
            try:
                json.loads(raw)
            except ValueError as exc:
                torn.append(str(exc))

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for board in boards:
            service.build_board = lambda *, options=None, _board=board, **_kwargs: _board
            returned = service.write_board(max_bytes=local_status_snapshot._STATUS_FILE_BYTES)
            assert returned is board
    finally:
        stop.set()
        thread.join()
    assert torn == []
    assert _mode(target) == 0o600 and _mode(tmp_path / "SUBAGENT_BOARD.md") == 0o600


def test_t4_3_status_reader_reports_oversized_legacy_board_and_snapshot_age(tmp_path):
    agent = SimpleNamespace(runtime_paths={"subagent_workspace": str(tmp_path)})
    (tmp_path / "subagent_board.json").write_bytes(b"{" + b" " * (local_status_snapshot._STATUS_FILE_BYTES + 16) + b"}")
    coverage: dict = {}
    board = local_status_snapshot._subagent_board(agent, 5, coverage)
    issue = coverage["subagents"]
    assert issue["error_code"] == "STATUS_SUBAGENT_BOARD_OVERSIZED"
    assert issue["observed_bytes"] > issue["max_bytes"] == local_status_snapshot._STATUS_FILE_BYTES
    assert "my-agent subagents-board" in issue["next_action"]
    assert board.hot_list == [] and board.recent == []
    text = board_service._board_snapshot_text(_large_board(30, goal_chars=10), max_bytes=None)
    (tmp_path / "subagent_board.json").write_text(text, encoding="utf-8")
    coverage = {}
    board = local_status_snapshot._subagent_board(agent, 5, coverage)
    assert coverage["subagents"]["error_code"] == "STATUS_SUBAGENT_BOARD_HISTORICAL"
    assert coverage["subagents"]["age_seconds"] >= 0
    assert len(board.recent) == 5
