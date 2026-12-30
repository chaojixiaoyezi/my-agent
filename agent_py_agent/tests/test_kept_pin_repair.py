"""入库线程引用复查，使用真实归档、会话库、游标和维护通道。"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timezone

import pytest

from agent_py_agent.agent.memory_archive.tool_output_retention import (
    maintain_owner_tool_outputs_lane,
)
from agent_py_agent.agent.memory_store import retention_scan as scan
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.storage_lanes import validate_lane_receipt
from agent_py_agent.tests.test_issues_w9_tool_output_retention import artifact, request
from agent_py_agent.tests.test_kept_thread_pin_progress import _fill, _persist, _thread
from agent_py_agent.tests.test_kept_thread_pin_progress import home as home


def _until(home, reached):
    for _ in range(3000):
        report = _persist(home)
        if reached(report):
            return report
        assert report.scan_partial
    pytest.fail("引用扫描未能完成")


def _first_page(home):
    return _until(home, lambda r: r.scan_cursor.get("pins:projection", {}).get("page_epoch"))


@pytest.mark.parametrize("move", ["resume", "publish", "commit"])
def test_changed_link_keeps_the_new_target_and_retires_its_sibling(home, tmp_path, move):
    _fill(home, 1_000)
    root = home.owner_home_dir
    setup = home, RuntimeRepository(runtime_db_path(root)), datetime.now(timezone.utc)
    target, _ = artifact(setup, "link-kept")
    sibling, _ = artifact(setup, "link-expired")
    old = tmp_path / "old-project"
    old.mkdir()
    alias = old / target.name
    alias.write_text("{}")
    _thread(home, 0, [str(alias)])
    _first_page(home)

    def redirect():
        old.rename(tmp_path / "previous")
        old.symlink_to(target.parent, target_is_directory=True)
        assert alias.samefile(target)

    if move == "resume":
        scan.release_owner_pin_builds(root)
    if move != "commit":
        redirect()
    _until(home, lambda r: not r.scan_partial)
    pins, complete = scan._CURRENT_PIN_BUILDS[root].value
    observed = pins.protects(target, [])
    assert complete

    def commit(operation):
        if move == "commit" and not old.is_symlink():
            redirect()
        return operation()

    rereads = []
    orig_read = kept_files.read_with_stat

    def count_read(path, **kwargs):
        if path.parent.name == "threads":
            rereads.append(path.name)
        return orig_read(path, **kwargs)

    cursor = {}
    deleted = 0
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(kept_files, "read_with_stat", count_read)
        for _ in range(512):
            row = validate_lane_receipt(maintain_owner_tool_outputs_lane(replace(request(setup, cursor=cursor), commit=commit)))
            assert not row.get("errors"), row
            deleted += row.get("deleted_items", 0)
            assert target.is_file(), (move, observed, row)
            if row["complete"]:
                break
            cursor = row["cursor"]
    print(move, observed, deleted, len(rereads), target.exists(), sibling.exists())
    assert row["complete"] and observed == (move != "commit")
    assert len(rereads) == (128 if move == "commit" else 0)
    assert alias.samefile(target) and deleted == 1 and not sibling.exists()
