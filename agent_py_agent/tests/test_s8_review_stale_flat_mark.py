"""T8-03：旧布局退役标记发表后又出现的平铺归档（旧版本写入或从备份恢复）由维护撤销标记，读者重新看得见；处理完后再次标记。"""
from __future__ import annotations

import pytest

from agent_py_agent.agent.common import sharded_dir_routing as routing
from agent_py_agent.agent.conversation import display_archive as archive
from agent_py_agent.agent.conversation import display_archive_maintenance as maintenance
from agent_py_agent.tests.test_s8_5_sharded_directories import _publish, display_store  # noqa: F401


# 函数用途: 跑一轮会走完整个根的合页维护，返回回执。
def _full_scan(store):
    result = maintenance.compact_display_archives(store)
    assert result["errors"] == 0, result
    return result


# 函数用途: 标记之后出现的平铺归档先被标记挡住；维护撤销标记后可读，挪回分桶后再次标记，此后无平铺项不再撤销。
def test_flat_archive_after_the_empty_mark_reopens_legacy_routing(display_store):  # noqa: F811
    store, root = display_store
    _publish(store, root, "bucketed")
    _full_scan(store)
    assert not routing.legacy_fallback_enabled(root)
    restored, restored_dir = _publish(store, root, "restored flat")
    flat = root / restored["archive_id"]
    restored_dir.rename(flat)
    with pytest.raises(archive.DisplayArchiveError):
        archive.resolve_display_archive_dir(root, restored["archive_id"])
    _full_scan(store)
    assert routing.legacy_fallback_enabled(root)
    assert archive.resolve_display_archive_dir(root, restored["archive_id"]) == flat
    assert archive.read_display_archive_page(store, restored, 0)["rows"][0]["text"] == "restored flat"
    flat.rename(restored_dir)
    _full_scan(store)
    assert not routing.legacy_fallback_enabled(root)
    _full_scan(store)
    assert not routing.legacy_fallback_enabled(root)


# 函数用途: 已标记的根里只剩平铺归档时，通道预检仍报有活，维护器才有机会撤销失真的标记。
def test_lane_preflight_sees_flat_archives_behind_a_stale_mark(display_store):  # noqa: F811
    store, root = display_store
    reference, bucketed = _publish(store, root, "only flat")
    _full_scan(store)
    assert not routing.legacy_fallback_enabled(root)
    bucketed.rename(root / reference["archive_id"])
    assert maintenance._display_archive_lane_nonempty(root.parent)
