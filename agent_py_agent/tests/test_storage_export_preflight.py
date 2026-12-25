"""只测合成离线安装拒绝及断点缺证；所有程序入口都是记录替身。"""
from __future__ import annotations

KEPT_VIEW = False

from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import installation_maintenance as install
from agent_py_agent.agent.common import process_spawn
from agent_py_agent.agent.io import readonly_sqlite
from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation
from agent_py_agent.agent.user_space import local_store_short_body as bodies
from agent_py_agent.agent.user_space import storage_activation as activation
from agent_py_agent.agent.user_space import storage_control as control
from agent_py_agent.cli import update
from agent_py_agent.tests import test_storage_export_rerun as rerun
from agent_py_agent.tests import test_storage_generation_restore as generation
from agent_py_agent.tests import test_storage_wiring as wiring
from agent_py_agent.tests.test_storage_export_recovery import (
    _DB,
    _advance,
    _check_rewrite,
    _stop_files,
    _three,
)


@pytest.mark.parametrize("selected", [*generation._OWNERS, "."])
def test_required_export_needs_the_installed_version(tmp_path, selected, monkeypatch, capsys):
    # 代际检查同原合同。明确模拟当前安装身份未获核实，不查机器上实际安装或服务。
    prefix = tmp_path.resolve() / "install"
    home = prefix / "data"
    for owner in dict.fromkeys((*generation._OWNERS, selected)):
        generation._seed(home / owner / "runtime.db", "2", True)
    path = home / selected / "runtime.db"
    assert raise_storage_generation(path)
    before = generation._metadata(path)
    package = tmp_path / "older.run"
    package.write_bytes(b"inert")
    wiring.take_shells_for_older_packages(monkeypatch)

    def unavailable(*args):
        raise ValueError("synthetic detail")

    monkeypatch.setattr(activation, "current_layout", unavailable)
    monkeypatch.setattr(install, "_private_release_marker", lambda: (prefix, True))
    monkeypatch.setattr(process_spawn, "spawn_run", lambda *a, **kw: pytest.fail("no service control"))
    monkeypatch.setattr(install.os, "execvp", lambda *a: pytest.fail("no installer"))
    assert update.cmd_update(SimpleNamespace(package=package, check=False)) == 1
    text = capsys.readouterr().out
    assert "未核实安装身份" in text and "使用已安装新版的固定入口" in text and "不要直接运行旧包" in text
    assert "synthetic detail" not in text
    assert generation._metadata(path) == before


def test_missing_evidence_does_not_authorize_old_checkpoint(tmp_path, monkeypatch, capsys):
    ctx = _three(tmp_path, monkeypatch)
    publish = bodies._publish_pending

    def legacy(page, pending):
        if page.store.db_path == ctx.subject / _DB:
            page.cursor.pop("pending_version", None)
        publish(page, pending)

    monkeypatch.setattr(bodies, "_publish_pending", legacy)
    _advance(ctx, monkeypatch, pause=True)
    _check_rewrite(ctx, capsys, "same", resume=False, missing=True)


def test_unavailable_ledger_is_not_an_empty_batch(tmp_path, monkeypatch, capsys):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch)
    _stop_files(control._path(ctx.home), "wal_only")
    ctx.result = wiring.fence.FenceResult("inventory_gap")
    before = rerun._tree(ctx.home)
    rc, result = rerun._json(capsys)
    last = result[-1]
    assert rc == 1 and last["gateway"] == "unchanged" and last["pending"] is None
    assert last["reason"] == "discover_failed" and ctx.events == ["discover"]
    assert "未能确认" in last["message"] and rerun._tree(ctx.home) == before


def test_update_refuses_unknown_projection_without_stopping(tmp_path, monkeypatch, capsys):
    ctx = _three(tmp_path, monkeypatch)
    _advance(ctx, monkeypatch)
    assert rerun._json(capsys)[0] == 0
    package = ctx.prefix / "inert.run"
    package.write_bytes(b"inert")
    ctx.events.clear()
    before = rerun._tree(ctx.home)

    def busy(*args, **kwargs):
        raise readonly_sqlite.ProjectionReadUnavailableError(
            "synthetic detail", reason="projection_generation_changed", retryable=True,
        ) from BlockingIOError()

    monkeypatch.setattr(control, "pending", busy)
    assert update._check_package_storage(ctx.prefix) == "storage_inventory_unknown"
    assert update.cmd_update(SimpleNamespace(package=package, check=False)) == 1
    assert not ctx.events and rerun._tree(ctx.home) == before
