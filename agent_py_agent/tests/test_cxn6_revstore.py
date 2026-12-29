"""存储审查。用 --runxfail 查看原始失败，只有命中所列落盘差异才计为已知问题。"""
from __future__ import annotations

import json
import os
import time
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import display_archive as display
from agent_py_agent.agent.user_space import (
    local_store_short_body,
    owner_maintenance,
    storage_control,
    task_record_pack,
)
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests import test_fr_monitor_task_record_pack as monitor
from agent_py_agent.tests import test_storage_enabled as enabled
from agent_py_agent.tests import test_storage_wiring as wiring

KEPT_VIEW = False
DAY = 86400


@pytest.fixture(params=monitor.CHANNELS)
def owner(tmp_path, monkeypatch, request):
    # 只隔离安装前缀、进程盘点和停服指令。启用生产域，调度与会话均由真实写者生成。
    entries = storage_control.ENABLED
    ctx = wiring.setup_toy(tmp_path.resolve(), monkeypatch)
    monkeypatch.setattr(storage_control, "ENABLED", entries)
    monkeypatch.setattr(local_store_short_body, "discover_runtime_processes", wiring.fence.discover_runtime_processes)
    home = ensure_my_agent_home(ctx.home)
    identity = (OwnerIdentity.local_main() if request.param == "local_main"
                else OwnerIdentity.provider_user("feishu", "ou_revstore"))
    selected = ensure_owner_home(ctx.home, identity)
    paths = home_paths_with_owner(home, selected)
    for root in {home.owner_home_dir, paths.owner_home_dir}:
        monitor._seed(root)
    env = SimpleNamespace(channel=request.param, main=home.owner_home_dir, base=home, ctx=ctx, owner_id=identity.owner_id)
    return monitor._attach(env, paths, selected, identity, "workspace")


def _activate(env):
    if env.root != env.main:
        owner_maintenance.run_owner_retention_if_due(env.base, now=time.time())
    owner_maintenance.run_owner_retention_if_due(env.home, now=time.time())
    enabled._finish(env.ctx.runner)
    assert wiring.markers(env.main)[0] == wiring.markers(env.root)[0] == "3"


def _export(env):
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 0
    assert wiring.markers(env.root)[0] == "1"


@pytest.mark.xfail(strict=True, raises=pytest.RaisesExc(AssertionError, match="未导回新展示"),
                   reason="按日长输出没有导回 .3 和 1208 唯一会找的展示目录")
def test_display_after_export(owner):
    _activate(owner)
    text = "调度报告原文\n" * 4096
    ref = display.archive_display_rows(SimpleNamespace(conversation_store=owner.store),
                                       thread_id=owner.thread, rows=[{"text": text}])
    pages = [display.read_display_archive_page(owner.store, ref, i)["rows"] for i in range(ref["page_count"])]
    assert len(pages) > 1 and "".join(row["text"] for page in pages for row in page) == text
    _export(owner)
    try:
        folder = display.resolve_display_archive_dir(owner.store.storage.root / "display_archives", ref["archive_id"])
    except display.DisplayArchiveError as exc:
        assert exc.code == "DISPLAY_ARCHIVE_UNAVAILABLE" and isinstance(exc.__cause__, FileNotFoundError)
        raise AssertionError("未导回新展示") from exc
    assert json.loads((folder / "manifest.json").read_bytes()) == ref
    bundle = folder / "pages_bundle.json"
    restored = (json.loads(bundle.read_bytes())["pages"] if bundle.exists() else
                [json.loads((folder / f"{i}.json").read_bytes())["rows"] for i in range(len(pages))])
    assert restored == pages


@pytest.mark.xfail(strict=True, raises=pytest.RaisesExc(AssertionError, match="旧监控缺件"),
                   reason="旧监控静置满 30 天后打包，导回却跳过了没有新标记的任务和历史成员")
def test_old_monitor_after_export(owner):
    now = int(time.time()) + 2 * 3600
    recent, aged = (monitor._run(owner, n) for n in range(2))
    for task, delta in ((recent, 1), (aged, -1)):
        monitor._strip_mark(owner, task)
        stamp = now - 30 * DAY + delta
        for path in monitor._files(owner, [task]):
            if path.exists():
                os.utime(path, (stamp, stamp))
    before = {p: p.read_bytes() for p in monitor._files(owner, [recent, aged]) if not p.name.endswith(".lock")}
    _activate(owner)
    step = {}
    for _ in range(40):
        step = task_record_pack.pack_task_records_slice(owner.home, step, now=now)
        if not step["pending"]:
            break
    assert not step["pending"] and "reason" not in step, step
    assert owner.store.storage.task_path(recent).exists()
    assert owner.store.tasks.load(aged).status == "completed"
    _export(owner)
    missing = [str(path.relative_to(owner.root)) for path in before if not path.is_file()]
    assert not missing, f"旧监控缺件 {missing}"
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("part", ["data", "config", "agent_config.yaml"])
@pytest.mark.xfail(strict=True, raises=pytest.RaisesExc(AssertionError, match="正常链接被拒"),
                   reason="停服前的安装盘点拒绝户根上方指向原目录或原文件的链接")
def test_linked_installation(owner, part, capsys):
    from agent_py_agent.cli.storage_export import package_scope

    prefix = owner.ctx.prefix
    config = owner.ctx.home / "config" / "agent_config.yaml"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    config.write_text("# 使用安装目录下的数据\n", encoding="utf-8")
    config.chmod(0o600)
    assert package_scope(prefix).roots == (owner.ctx.home,)
    _activate(owner)
    path = {"data": owner.ctx.home, "config": config.parent, config.name: config}[part]
    moved = path.rename(prefix / f"moved-{part}")
    path.symlink_to(moved, target_is_directory=moved.is_dir())
    assert path.samefile(moved) and wiring.markers(owner.root)[0] == "3"
    capsys.readouterr()
    code = wiring.main(["storage", "export-back", "--all", "--json"])
    last = json.loads(capsys.readouterr().out.splitlines()[-1])
    if code:
        assert last["reason"] == "install_unverified" and last["gateway"] == "unchanged", last
        raise AssertionError(f"正常链接被拒 {part} {last['code']}")
    assert wiring.markers(owner.root)[0] == "1"
