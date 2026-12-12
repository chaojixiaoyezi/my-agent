"""Wave Q 子代理进度缓存的文件代次和 owner 隔离回归。"""

from __future__ import annotations

import json
import os
from collections import OrderedDict
from pathlib import Path
from types import SimpleNamespace

import pytest
from agent.agent_core.orchestration import dispatch_progress_seed as dispatch
from agent.agent_core.task_progress_tool import TaskProgressTool
from agent.task_progress import write_task_progress

_OLD_MTIME_NS = 1_500_000_000_000_000_000
_SCOPE_PATHS = ("local/main", "providers/feishu/users/ou-wave-q")


def _publish(path: Path, payload: str) -> None:
    staged = path.with_suffix(".staged")
    staged.write_text(payload, encoding="utf-8")
    os.utime(staged, ns=(_OLD_MTIME_NS, _OLD_MTIME_NS))
    staged.replace(path)


def _canonical_state(child_id: str, status: str) -> str:
    return json.dumps({
        "id": child_id,
        "parent_id": "root-run",
        "status": status,
        "attributes": {"covers": ["req-01"]},
    })


def _tool(owner_root: Path, task_root: Path) -> TaskProgressTool:
    agent = SimpleNamespace(
        home_paths=SimpleNamespace(owner_home_dir=str(owner_root)),
        root=str(owner_root),
        _main_agent_run_id="root-run",
        _current_run_params=SimpleNamespace(
            run_id="root-run",
            task_id="root-run",
            source="cli_run" if owner_root.name == "main" else "feishu",
            context_scope="default",
            task_attributes={"run_workspace": {"task_root": str(task_root)}},
        ),
    )
    return TaskProgressTool(agent)


@pytest.mark.parametrize("scope_path", _SCOPE_PATHS, ids=("tui", "feishu"))
def test_progress_reads_reuse_unchanged_rows_and_refresh_atomic_replace(tmp_path, monkeypatch, scope_path):
    owner_root = tmp_path / "owners" / scope_path
    task_root = owner_root / "tasks" / "2026-12-04" / "wave-q"
    children = task_root / "work" / "agents"
    for index in range(1_000):
        child = children / f"child-{index:04d}" / "canonical_state.json"
        child.parent.mkdir(parents=True)
        _publish(child, _canonical_state(child.parent.name, "RUNNING"))
    changed = children / "child-0000" / "canonical_state.json"
    broken = children / "child-0001" / "canonical_state.json"
    write_task_progress(owner_root, "root-run", {"items": [
        {"id": "req-01", "title": "覆盖项", "status": "pending"},
        {"id": "req-02", "title": "未绑定项", "status": "pending"},
    ]})

    opened: list[Path] = []
    path_open = Path.open

    def count_canonical_open(path, *args, **kwargs):
        if path.name == "canonical_state.json":
            opened.append(path)
        return path_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_canonical_open)
    tool = _tool(owner_root, task_root)

    def read_statuses() -> list[str]:
        result = tool.execute({"action": "read"})
        assert result.ok
        return [item["status"] for item in json.loads(result.output)["items"]]

    assert read_statuses() == ["pending", "pending"]
    assert len(opened) == 1_000
    assert read_statuses() == ["pending", "pending"]
    assert len(opened) == 1_000

    before = changed.stat()
    _publish(changed, _canonical_state(changed.parent.name, "DONE") + "   ")
    after = changed.stat()
    assert (before.st_size, before.st_mtime_ns) == (after.st_size, after.st_mtime_ns)
    assert before.st_ino != after.st_ino
    _publish(broken, "invalid json")

    assert read_statuses() == ["done", "pending"]
    assert opened[1_000:] == [changed, broken, broken]
    opened.clear()
    broken.unlink()
    assert read_statuses() == ["done", "pending"]
    assert opened == []
    _publish(broken, _canonical_state(broken.parent.name, "RUNNING"))
    assert read_statuses() == ["done", "pending"]
    assert opened == [broken]


def test_read_racing_atomic_replace_discards_detached_snapshot(tmp_path, monkeypatch):
    owner_root = tmp_path / "owners" / _SCOPE_PATHS[0]
    row = owner_root / "canonical_state.json"
    row.parent.mkdir(parents=True)
    _publish(row, _canonical_state("child", "DONE"))
    loads = json.loads

    def replace_during_load(raw, *args, **kwargs):
        payload = loads(raw, *args, **kwargs)
        _publish(row, _canonical_state("child", "RUNNING"))
        return payload

    with monkeypatch.context() as patch:
        patch.setattr(dispatch.json, "loads", replace_during_load)
        assert dispatch._read_canonical_progress_row(owner_root, row) is None

    assert dispatch._read_canonical_progress_row(owner_root, row)["status"] == "RUNNING"


def test_owner_uses_separate_cache_entry_even_for_same_file(tmp_path, monkeypatch):
    local, feishu = (tmp_path / "owners" / scope for scope in _SCOPE_PATHS)
    row = tmp_path / "canonical_state.json"
    _publish(row, _canonical_state("child", "RUNNING"))
    original = Path.open
    reads = []

    def count_open(path, *args, **kwargs):
        if path == row:
            reads.append(path)
        return original(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", count_open)
    for owner in (local, feishu, local, feishu):
        assert dispatch._read_canonical_progress_row(owner, row)["status"] == "RUNNING"
    assert reads == [row, row]


def test_many_finished_children_keep_only_capped_wire_bytes(tmp_path, monkeypatch):
    cache = OrderedDict()
    monkeypatch.setattr(dispatch, "_canonical_progress_cache", cache)
    monkeypatch.setattr(dispatch, "_CANONICAL_PROGRESS_CACHE_MAX_COUNT", 8)
    for index in range(32):
        row = tmp_path / f"child-{index}.json"
        data = {"id": index, "attributes": {"covers": [{"text": "合成样例🌿"} for _ in range(24)]}}
        wire = json.dumps(data, ensure_ascii=False)
        _publish(row, wire)
        first = dispatch._read_canonical_progress_row(tmp_path, row)
        first["attributes"]["covers"][0]["text"] = "caller"
        second = dispatch._read_canonical_progress_row(tmp_path, row)
        assert second == data
        assert len(cache) <= 8
    assert len(cache) == 8
    for (_, path), (_, retained) in cache.items():
        assert type(retained) is bytes and retained == path.read_bytes()


def test_canonical_rows_still_require_utf8_without_bom(tmp_path):
    row = tmp_path / "canonical_state.json"
    for encoding, error in (("utf-16", UnicodeDecodeError), ("utf-8-sig", json.JSONDecodeError)):
        row.write_bytes(_canonical_state("child", "DONE").encode(encoding))
        with pytest.raises(error):
            dispatch._read_canonical_progress_row(tmp_path, row)


def test_oversized_progress_row_is_read_but_never_cached(tmp_path, monkeypatch):
    cache = OrderedDict()
    monkeypatch.setattr(dispatch, "_canonical_progress_cache", cache)
    row = tmp_path / "canonical_state.json"
    data = {"id": "child", "value": "大" * (dispatch._CANONICAL_PROGRESS_CACHE_MAX_ITEM_BYTES // 2)}
    _publish(row, json.dumps(data, ensure_ascii=False))
    assert dispatch._read_canonical_progress_row(tmp_path, row) == data
    assert not cache
