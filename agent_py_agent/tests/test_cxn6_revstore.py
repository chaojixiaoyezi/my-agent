"""存储审查。用 --runxfail 查看原始失败，只有命中所列落盘差异才计为已知问题。"""
from __future__ import annotations

import json
import os
import sys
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


def _pack_tasks(owner, now):
    _activate(owner)
    step = {}
    for _ in range(40):
        step = task_record_pack.pack_task_records_slice(owner.home, step, now=now)
        if not step["pending"]:
            break
    assert not step["pending"] and "reason" not in step, step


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
    _pack_tasks(owner, now)
    assert owner.store.storage.task_path(recent).exists()
    assert not owner.store.storage.task_path(aged).exists()
    assert owner.store.tasks.load(aged).status == "completed"
    _export(owner)
    missing = [str(path.relative_to(owner.root)) for path in before if not path.is_file()]
    assert not missing, f"旧监控缺件 {missing}"
    assert {p: p.read_bytes() for p in before} == before


@pytest.mark.parametrize("different_thread", [False, True])
def test_late_stop_and_packed_member_after_export(owner, capsys, different_thread):
    task = monitor._run(owner, 1)
    monitor._strip_mark(owner, task, days=31)
    record, _, member = monitor._files(owner, [task])
    original_member = member.read_bytes()
    _pack_tasks(owner, time.time() + 7200)
    assert not record.exists() and not member.exists()
    stopped = owner.store.tasks.update_status({"task_id": task, "status": "cancelled"})
    assert stopped.status == "cancelled" and not member.exists()
    if different_thread:
        record.write_text(json.dumps({**stopped.to_dict(), "thread_id": owner.thread + "-other"}))
        changed = record.read_bytes()
        capsys.readouterr()
        assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
        last = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert last["code"] == "EXPORT_DOMAIN_CONFLICT" and last["domain"] == "run_task"
        assert record.read_bytes() == changed and not member.exists()
        return
    latest = record.read_bytes()
    _export(owner)
    assert record.read_bytes() == latest and member.read_bytes() == original_member


@pytest.mark.parametrize("part", ["data", "config", "agent_config.yaml"])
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


def test_linked_config_is_rechecked_before_stopping(owner, monkeypatch):
    from agent_py_agent.cli import storage_export

    prefix = owner.ctx.prefix
    alias = prefix / "home-alias"
    alias.symlink_to(owner.ctx.home, target_is_directory=True)
    config = owner.ctx.home / "config" / "agent_config.yaml"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    for name in ("first.yaml", "second.yaml"):
        (prefix / name).write_text(f'my_agent_home: "{alias}"\n', encoding="utf-8")
    config.symlink_to(prefix / "first.yaml")
    _activate(owner)
    expected = storage_export.package_scope(prefix)
    assert expected.roots == (owner.ctx.home,)
    check = storage_export._capacity_check

    def replace_after_inventory(scope, **options):
        result = check(scope, **options)
        config.unlink()
        config.symlink_to(prefix / "second.yaml")
        return result

    monkeypatch.setattr(storage_export, "_capacity_check", replace_after_inventory)
    assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
    assert storage_export.package_scope(prefix) != expected
    assert "fast_stop" not in owner.ctx.events and wiring.markers(owner.root)[0] == "3"


@pytest.mark.parametrize("same_mtime", [False, True])
def test_claim_finished_while_taking_over(owner, same_mtime):
    import subprocess
    import sys

    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.cli.kept_export import export_person

    claims = owner.store.claims
    active = claims.acquire({"thread_id": owner.thread, "task_id": "report", "reason": "scheduled_job_due"})
    assert active["status"] == "running"
    path = owner.store.storage.background_claim_path(owner.thread)
    assert path in export_person(owner.root)
    assert json.loads(path.read_bytes())["status"] == "running"
    original_time = path.stat().st_mtime_ns
    family = kept_files.resolve_kept_path(path).family

    def old_writer(stage):
        if stage == "after_import":
            # 另一进程在提交前仍只看得到旧布局，沿真实原锁完成收尾。
            subprocess.run([sys.executable, "-B", "-c", """
import sys
from pathlib import Path
from agent_py_agent.agent.conversation.store import ConversationStore
store = ConversationStore(Path(sys.argv[1]), initialize=False)
result = store.claims.finish(dict(thread_id=sys.argv[2], claim_id=sys.argv[3], status="finished"))
assert result["status"] == "finished"
""", str(owner.store.storage.root), owner.thread, active["claim_id"]], check=True, timeout=30)
            if same_mtime:
                # 时间精度不足时，新、旧文件可以落在同一刻。
                os.utime(path, ns=(original_time, original_time))

    switched = kept_files.switch_family(owner.root, family, _crash_hook=old_writer)
    assert switched == {"imported": 1, "removed": 0}
    assert json.loads(path.read_bytes())["status"] == "finished"
    kept_files.close_connections(owner.root, scope="user")
    kept_files.take_over_family(owner.root, family)
    result = claims.load(owner.thread)
    assert result["claim_id"] == active["claim_id"]
    assert result["status"] == "finished" or path.exists(), "已确认的收尾被回滚且原件被删除"
    if path.exists():
        assert same_mtime and json.loads(path.read_bytes())["status"] == "finished"
    assert claims.renew(dict(thread_id=owner.thread, claim_id=active["claim_id"])) is None
    kept_files.close_connections(owner.root, scope="user")
    kept_files.take_over_family(owner.root, family)
    assert claims.load(owner.thread)["status"] == "finished"


@pytest.mark.parametrize("preserve_metadata", [False, True])
def test_run_changed_before_retirement(owner, monkeypatch, preserve_metadata):
    from agent_py_agent.agent.user_space import run_dir_pack as pack
    from agent_py_agent.tests import test_fr_monitor_run_pack as runs

    _activate(owner)
    task = monitor._run(owner, 1, workspace=True)
    work = owner.works[task]
    target = work / "task.yaml"
    original = target.read_bytes()
    modified = target.stat().st_mtime_ns
    latest = original.replace(b"blue", b"gold") if preserve_metadata else original + b"\n# additional note\n"
    assert latest != original
    moved = []
    rename = os.rename

    def before_move(source, dest, **options):
        if source == work.parent.name:
            # 读写者已经打开运行里的文件，恰在目录身份复核后保存。
            with target.open("r+b" if preserve_metadata else "ab") as writer:
                writer.write(latest if preserve_metadata else latest[len(original):])
                writer.flush()
                if preserve_metadata:
                    os.utime(writer.fileno(), ns=(modified, modified))
                os.fsync(writer.fileno())
            rename(source, dest, **options)
            staged = owner.root.joinpath(*pack._STAGING, dest, "work", target.name)
            assert staged.read_bytes() == latest
            moved.append(staged)
            return None
        return rename(source, dest, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "rename", before_move)
        runs._page(owner)
    assert len(moved) == 1
    staged, = moved
    if staged.exists():
        runs._page(owner)
    assert (any(p.is_file() and p.read_bytes() == latest for p in (target, staged))
            or pack.read_packed_run_file(target) == latest), "清扫丢失了新正文"


@pytest.mark.parametrize("size", [45_000, 450_000])
@pytest.mark.xfail(strict=True, raises=pytest.RaisesExc(AssertionError, match="枚举量随历史增长"),
                   reason="1117 平铺展示目录每续一页都被 nsmallest 全部重新枚举")
def test_legacy_display_page_cost(owner, monkeypatch, size):
    from contextlib import closing

    from agent_py_agent.agent.conversation.display_archive_maintenance import (
        maintain_display_archives_lane,
    )
    from agent_py_agent.agent.user_space.storage_lanes import StorageLaneBudget, StorageLaneRequest

    # 只计目录流消费的名字数。实际检查的页在磁盘上，其余名字惰性提供，不在共享盘建几十万目录。
    base = owner.store.storage.root / "display_archives"
    base.mkdir(exist_ok=True)
    identity = base.stat()
    scan = os.scandir
    counts = []

    def name(n):
        return f"{n:012x}40008000000000000000"

    for n in range(2):
        folder = base / name(n)
        folder.mkdir()
        manifest = dict(schema=display.DISPLAY_ARCHIVE_SCHEMA, archive_id=folder.name,
                        thread_id=owner.thread, page_count=1, row_count=1, char_count=1)
        line = dict(kind="text", text=str(n), row_index=0, part_index=0, part_count=1)
        (folder / "manifest.json").write_text(json.dumps(manifest))
        (folder / "0.json").write_text(json.dumps({"rows": [line]}))

    def entries():
        for index in range(size):
            counts[-1] += 1
            yield SimpleNamespace(name=name(index))

    def counted(directory):
        if isinstance(directory, int) and os.path.samestat(identity, os.fstat(directory)):
            return closing(entries())
        return scan(directory)

    monkeypatch.setattr(os, "scandir", counted)
    cursor = {}
    for _ in range(2):
        counts.append(0)
        receipt = maintain_display_archives_lane(StorageLaneRequest(
            kind="display_archives", home=owner.home, now=time.time(), cursor=cursor,
            budget=StorageLaneBudget(1, None, None), legal_hold=False,
            include_global_indexes=False, pressure=None, commit=None,
        ))
        cursor = receipt["cursor"]
    print(owner.channel, size, counts)
    assert counts[0] > 0
    assert max(counts) < size, f"枚举量随历史增长 {counts}"


@pytest.mark.parametrize("when", ["same_time", "retire"])
def test_claim_finish_survives_renew_and_second_takeover(owner, monkeypatch, when):
    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.user_space import kept_files as kept
    from agent_py_agent.cli.kept_export import export_person

    claims = owner.store.claims
    active = claims.acquire(dict(thread_id=owner.thread, task_id="scheduled", reason="scheduled_job_due"))
    path = owner.store.storage.background_claim_path(owner.thread)
    assert path in export_person(owner.root)
    family = kept.resolve_kept_path(path).family
    original = path.stat().st_mtime_ns
    request = dict(thread_id=owner.thread, claim_id=active["claim_id"])
    gone = kept._gone_from
    attempted = []

    def finish():
        # 沿用原件写者的文件锁。此时库内的切换标记不能改变旧写者选取的路径。
        with json_io._locked_file_path(path, blocking=False):
            row = json.loads(path.read_bytes())
            assert row["claim_id"] == request["claim_id"]
            row.update(status="finished", finished_at=time.time())
            replacement = path.with_suffix(".writing")
            replacement.write_bytes(json.dumps(row).encode())
            replacement.chmod(0o600)
            replacement.replace(path)
            if when == "same_time":
                os.utime(path, ns=(original, original))

    def at_unlink(place, target):
        if target == path and not attempted:
            attempted.append(True)
            try:
                finish()
            except BlockingIOError:
                attempted.append(False)
        return gone(place, target)

    monkeypatch.setattr(kept, "_gone_from", at_unlink)
    kept.switch_family(owner.root, family, _crash_hook=lambda stage:
                       finish() if stage == "after_import" and when == "same_time" else None)
    if when == "retire":
        assert attempted
        if attempted == [True, False]:
            assert claims.finish({**request, "status": "finished"})["status"] == "finished"
    kept.close_connections(owner.root, scope="user")
    kept.take_over_family(owner.root, family)
    first = claims.load(owner.thread)
    renewed = claims.renew(request)
    kept.close_connections(owner.root, scope="user")
    kept.take_over_family(owner.root, family)
    second = claims.load(owner.thread)
    assert [first["status"], renewed, second["status"]] == ["finished", None, "finished"]
    assert second["claim_id"] == request["claim_id"]


def test_waiting_1208_writer_cannot_erase_claim(owner, releases):
    import subprocess

    from agent_py_agent.agent.user_space import kept_files as kept
    from agent_py_agent.cli.kept_export import export_person

    claims = owner.store.claims
    active = claims.acquire(dict(thread_id=owner.thread, task_id="scheduled", reason="scheduled_job_due"))
    path = owner.store.storage.background_claim_path(owner.thread)
    assert path in export_person(owner.root)
    family = kept.resolve_kept_path(path).family
    # 让真实旧写者在确认原件存在之后才遇到移交，收尾没有匹配到领取时会写回空对象。
    script = """
import sys
from pathlib import Path
from agent_py_agent.agent.conversation import store_claims
from agent_py_agent.agent.conversation.store import ConversationStore
assert Path(store_claims.__file__).resolve().is_relative_to(Path.cwd())
store = ConversationStore(Path(sys.argv[1]), initialize=False)
update = store_claims.update_json_file_atomic
def after_stat(*args, **kw):
    print('checked', flush=True)
    assert sys.stdin.read(1) == 'x'
    return update(*args, **kw)
store_claims.update_json_file_atomic = after_stat
assert store.claims.finish(dict(thread_id=sys.argv[2], claim_id=sys.argv[3], status='finished')) is None
"""
    tree, env = releases["1208"]
    cmd = [sys.executable, "-B", "-c", script, str(owner.store.storage.root), owner.thread, active["claim_id"]]
    with subprocess.Popen(cmd, cwd=tree, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as writer:
        assert writer.stdout.readline().strip() == "checked"
        kept.switch_family(owner.root, family)
        assert not path.exists()
        writer.communicate("x")
        assert writer.returncode == 0
    assert json.loads(path.read_bytes()) == {}
    kept.close_connections(owner.root, scope="user")
    kept.take_over_family(owner.root, family)
    current = claims.load(owner.thread)
    assert current and current["claim_id"] == active["claim_id"] and current["status"] == "running"
    assert not path.exists()
    request = dict(thread_id=owner.thread, claim_id=active["claim_id"])
    assert claims.finish({**request, "status": "finished"})["status"] == "finished"
    kept.close_connections(owner.root, scope="user")
    kept.take_over_family(owner.root, family)
    assert claims.load(owner.thread)["status"] == "finished" and claims.renew(request) is None


def _packed_monitor(env, *, legacy=True):
    run = monitor._run(env, 1)
    if legacy:
        monitor._strip_mark(env, run, days=31)
    task, _, member = monitor._files(env, [run])
    saved = task.read_bytes(), member.read_bytes()
    _pack_tasks(env, time.time() + 7200)
    assert not task.exists() and not member.exists()
    return run, task, member, saved


def test_resume_between_task_link_and_unlink(owner):
    import subprocess
    import sys

    from agent_py_agent.agent.user_space import kept_files

    _, task, member, saved = _packed_monitor(owner)
    kept_files.close_connections()
    # 子进程要按同一个安装前缀重新建立自己的进程盘点替身。
    (owner.ctx.prefix / "runtime-toy").rename(owner.ctx.prefix / "first-runtime")
    child = subprocess.run([sys.executable, "-B", "-c", """
from pathlib import Path
import os, sys
import pytest
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_cxn6_revstore import local_store_short_body, storage_control, wiring
with pytest.MonkeyPatch.context() as patch, kept_files.writable_process_scope():
    entries = storage_control.ENABLED
    wiring.setup_toy(Path(sys.argv[1]), patch)
    patch.setattr(storage_control, "ENABLED", entries)
    patch.setattr(local_store_short_body, "discover_runtime_processes", wiring.fence.discover_runtime_processes)
    patch.setattr(nofollow_fs, "_exclusive_rename", lambda: None)
    link = os.link
    def publish(source, target, **kw):
        link(source, target, **kw)
        if target == sys.argv[2]:
            os._exit(72)
    patch.setattr(os, "link", publish)
    wiring.main(["storage", "export-back", "--all", "--json"])
""", str(owner.ctx.prefix), task.name], capture_output=True, text=True, timeout=150)
    assert child.returncode == 72, (child.stdout[-600:], child.stderr[-600:])
    temp, = [p for p in task.parent.glob(".export-*") if p.samefile(task)]
    assert task.stat().st_nlink == 2 and task.read_bytes() == saved[0]
    _export(owner)
    assert not temp.exists() and task.stat().st_nlink == 1
    assert (task.read_bytes(), member.read_bytes()) == saved


def _cancel(owner, run):
    link = owner.store.tasks.update_status({"task_id": run, "status": "cancelled"})
    assert link.status == "cancelled"


def test_unreadable_loose_task_stops_before_shutdown(owner, capsys):
    run, task, member, _ = _packed_monitor(owner)
    _cancel(owner, run)
    task.write_text(json.dumps({**json.loads(task.read_bytes()), "duration_seconds": "invalid"}))
    before = task.read_bytes()
    assert owner.store.tasks.load_report(run)[1]
    capsys.readouterr()
    code = wiring.main(["storage", "export-back", "--all", "--json"])
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert code == 1 and "fast_stop" not in owner.ctx.events, result
    assert result["domain"] == "run_task" and result["code"] == "EXPORT_DOMAIN_RUN_SOURCE_UNREADABLE"
    assert str(task.relative_to(owner.root)) in json.dumps(result)
    assert task.read_bytes() == before and not member.exists()


releases = monitor.releases


def _reactivate(owner):
    from agent_py_agent.agent.user_space import storage_activation
    owner.ctx.runner = storage_activation.Activation(owner.ctx.home)
    _activate(owner)


def test_promoted_task_cancelled_on_1208(owner, releases):
    from agent_py_agent.tests.test_turn_pack_rollback import _promote

    _activate(owner)
    task = "promoted-task"
    _promote(owner, owner.store, owner.thread, task)
    with owner.store.tasks.transition_guard(task):
        owner.store.tasks.update_status({"task_id": task, "status": "completed"})
    _pack_tasks(owner, time.time() + 7200)
    path = owner.store.storage.task_path(task)
    assert not path.exists()
    _export(owner)
    owner.kept = False
    result = monitor._old(releases["1208"], owner, "stop", ids=[task], now=time.time())
    assert result["late"] == "cancelled"
    saved = path.read_bytes()
    assert "pack_origin" not in json.loads(saved)
    _reactivate(owner)
    assert owner.store.tasks.load(task).status == "cancelled"
    _export(owner)
    assert path.read_bytes() == saved


def test_cancelled_marked_schedule_lists_on_1208(owner, releases):
    _activate(owner)
    run, task, member, saved = _packed_monitor(owner, legacy=False)
    _cancel(owner, run)
    loose = task.read_bytes()
    assert json.loads(loose)["pack_origin"] and not member.exists()
    _export(owner)
    owner.kept = False
    old = monitor._old(releases["1208"], owner, "read", ids=[run])
    assert old["rows"][run]["status"] == "cancelled"
    assert old["list"] == old["page"] == old["context"] == [run]
    assert (task.read_bytes(), member.read_bytes()) == (loose, saved[1])


@pytest.mark.parametrize("wrong_position", [False, True])
def test_1208_delete_survives_second_export(owner, releases, wrong_position, capsys):
    run, task, member, _ = _packed_monitor(owner)
    _export(owner)
    owner.kept = False
    old = releases["1208"]
    assert monitor._old(old, owner, "read", ids=[run])["page"] == [run]
    task.unlink()
    assert monitor._old(old, owner, "heal", ids=[run])["pruned"] == 1
    assert monitor._old(old, owner, "read", ids=[run])["page"] == []
    removed = json.loads(member.read_bytes())
    assert removed["removed"] is True
    if wrong_position:
        member.write_text(json.dumps({**removed, "position": removed["position"] + 1}))
    saved = member.read_bytes()
    _reactivate(owner)
    if wrong_position:
        owner.ctx.events.clear()
        capsys.readouterr()
        assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
        last = json.loads(capsys.readouterr().out.splitlines()[-1])
        assert "fast_stop" not in owner.ctx.events and last["code"] == "EXPORT_DOMAIN_CONFLICT", last
    else:
        assert owner.store.tasks.load(run) is None
        _export(owner)
        assert monitor._old(old, owner, "read", ids=[run])["page"] == []
    assert not task.exists() and member.read_bytes() == saved


@pytest.mark.skipif(sys.platform != "darwin", reason="此项核对 Darwin 的 AT_NODELETEBUSY 原子删除语义")
@pytest.mark.parametrize("interrupted", [False, True])
def test_open_run_writer_keeps_staged_bytes(owner, monkeypatch, interrupted):
    from agent_py_agent.agent.user_space import run_dir_pack as pack
    from agent_py_agent.tests import test_fr_monitor_run_pack as runs

    _activate(owner)
    task = monitor._run(owner, 1, workspace=True)
    target = owner.works[task] / "task.yaml"
    original = target.read_bytes()
    note = b"\n# second change\n"
    remove, observe = pack._remove_tree, os.stat
    written = []

    def at_retirement(parent, name, dirs, leaves):
        def save_after_observation(path, *args, **kw):
            info = observe(path, *args, **kw)
            if path == target.name and kw.get("dir_fd") == dirs["work"][0] and not written:
                writer.write(note)
                writer.flush()
                os.fsync(writer.fileno())
                assert os.fstat(writer.fileno()).st_size > info.st_size
                written.append(owner.root.joinpath(*pack._STAGING, name, "work", target.name))
            return info
        with monkeypatch.context() as patch:
            patch.setattr(os, "stat", save_after_observation)
            return remove(parent, name, dirs, leaves)

    def crash(*args):
        raise runs._Crash

    with target.open("ab") as writer:
        if interrupted:
            with monkeypatch.context() as patch, pytest.raises(runs._Crash):
                patch.setattr(pack, "_remove_tree", crash)
                runs._page(owner)
        with monkeypatch.context() as patch:
            patch.setattr(pack, "_remove_tree", at_retirement)
            runs._page(owner)
    staged, = written
    runs._page(owner)
    assert staged.read_bytes() == original + note


def test_staging_cursor_passes_eight_conflicts(owner, monkeypatch):
    from agent_py_agent.agent.user_space import run_dir_pack as pack
    from agent_py_agent.tests import test_fr_monitor_run_pack as runs

    _activate(owner)
    for n in range(9):
        monitor._run(owner, n, workspace=True)
    base = owner.root.joinpath(*pack._STAGING)
    with monkeypatch.context() as patch:
        # 留下已提交清单且完成搬移的原件，模拟回收在删除前中断。
        patch.setattr(pack, "_remove_tree", lambda *args: 0)
        runs._page(owner)
    folders = sorted(base.iterdir())
    assert len(folders) == 9
    for folder in folders[:-1]:
        with (folder / "work/task.yaml").open("ab") as f:
            f.write(b"\n# changed\n")
    now = runs.NOW.timestamp()
    cursor, pages = {}, []
    for _ in range(3):
        result = owner_maintenance._run_workspace_lock_page(
            owner.home, SimpleNamespace(legal_hold=False, load_errors=()), now, cursor, {})
        pages.append(result["kept"].get("staging_unverified", 0))
        cursor = json.loads(json.dumps(result["cursor"]))
        if not result["partial"] and not folders[-1].exists():
            break
    assert not folders[-1].exists(), pages
    assert sum(pages) >= 8
    assert all((p / "work/task.yaml").read_bytes().endswith(b"# changed\n") for p in folders[:-1])


@pytest.mark.parametrize("count", [9, 90])
def test_staging_page_name_budget(owner, monkeypatch, count):
    from agent_py_agent.agent.user_space import directory_paging
    from agent_py_agent.agent.user_space import run_dir_pack as pack

    _activate(owner)
    base = owner.root.joinpath(*pack._STAGING)
    base.mkdir(parents=True, exist_ok=True)
    for n in range(count):
        (base / f"unrelated-{n}").touch()
    page, listing = directory_paging.directory_page, os.listdir
    reads = []

    def listed(path):
        names = listing(path)
        if path == base:
            reads.append(len(names))
        return names

    def paged(root, parts, *args, **kwargs):
        result = page(root, parts, *args, **kwargs)
        if root.joinpath(*parts) == base:
            reads.append(len(result[0]))
        return result

    monkeypatch.setattr(os, "listdir", listed)
    monkeypatch.setattr(directory_paging, "directory_page", paged)
    with pack.RunPackSession(owner.root, time.time() + 7200) as session:
        assert pack.sweep_run_pack_staging(owner.root, session) == (0, 0)
    print(count, reads)
    assert reads == [pack._STAGING_SWEEP_MAX_DIRS]
    assert len(listing(base)) == count


@pytest.mark.parametrize("change", [False, True])
def test_empty_task_placeholder_export(owner, monkeypatch, change):
    from agent_py_agent.agent.user_space import fr_export

    run, task, member, saved = _packed_monitor(owner)
    task.touch(mode=0o600)
    assert owner.store.tasks.load(run).status == "completed"
    if change:
        stage = fr_export._export_stage

        def replace_before_install(source, index, stage_name, pages, fence):
            if source.watermark.domain == "run_task" and any(row[3] for row in pages):
                task.write_bytes(b"broken")
            return stage(source, index, stage_name, pages, fence)

        monkeypatch.setattr(fr_export, "_export_stage", replace_before_install)
        assert wiring.main(["storage", "export-back", "--all", "--json"]) == 1
        assert task.read_bytes() == b"broken"
        return
    _export(owner)
    assert (task.read_bytes(), member.read_bytes()) == saved


def test_two_spellings_of_one_installation_root(owner):
    from agent_py_agent.cli.storage_export import package_scope

    _activate(owner)
    prefix = owner.ctx.prefix
    alternate = prefix / "DATA"
    if not alternate.exists():
        pytest.skip("这个卷区分大小写，不存在同目录的两种大小写拼法")
    assert alternate.samefile(owner.ctx.home)
    alias = prefix / "other-name"
    alias.symlink_to(alternate, target_is_directory=True)
    config = owner.ctx.home / "config" / "agent_config.yaml"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    config.write_text(f'my_agent_home: "{alias}"\n')
    config.chmod(0o600)
    scope = package_scope(prefix)
    assert scope.roots == (owner.ctx.home,)
    other = prefix / "other-data"
    other.mkdir(mode=0o700)
    alias.unlink()
    alias.symlink_to(other, target_is_directory=True)
    assert package_scope(prefix).roots == (owner.ctx.home, other)
    alias.unlink()
    alias.symlink_to(alternate, target_is_directory=True)
    _export(owner)


def test_relocated_data_with_packed_workspace(owner):
    from agent_py_agent.agent.user_space import kept_files, run_dir_pack
    from agent_py_agent.tests import test_fr_monitor_run_pack as runs

    _activate(owner)
    task = monitor._run(owner, 1, workspace=True)
    work = owner.works[task]
    path = work / "run_workspace.json"
    before = path.read_bytes()
    runs._page(owner)
    assert not path.exists() and run_dir_pack.read_packed_run_file(path) == before
    kept_files.close_connections()
    moved = owner.ctx.home.rename(owner.ctx.prefix / "relocated")
    owner.ctx.home.symlink_to(moved, target_is_directory=True)
    _export(owner)
    assert path.read_bytes() == before

@pytest.mark.parametrize("move", ["project", "runtime", "external"])
def test_relocated_private_release(tmp_path, monkeypatch, move):
    from agent_py_agent.agent.common import installation_maintenance as install
    from agent_py_agent.agent.user_space import storage_activation as activation

    prefix = tmp_path.resolve() / "project"
    release = prefix / "releases" / "20261229.1"
    runtime = release / "runtime"
    (runtime / "bin").mkdir(parents=True)
    executable = runtime / "bin" / "python"
    executable.touch(mode=0o700)
    (runtime / "my-agent-release.json").write_text("{}")
    (prefix / "current").symlink_to(release.relative_to(prefix), target_is_directory=True)
    marker = prefix / ".my-agent-private-install.json"
    data = {"schema": "my-agent.private-release.v1", "prefix": str(prefix), "owner_uid": os.getuid()}
    marker.write_text(json.dumps(data))
    process = SimpleNamespace(prefix=str(runtime), executable=str(executable))
    monkeypatch.setattr(activation, "sys", process)
    monkeypatch.setattr(install, "sys", process)
    assert install._private_release_marker() == (prefix, True)
    stamp = activation.current_layout(prefix).stamp()
    path = prefix if move == "project" else runtime
    moved = path.rename(prefix / "other-runtime" if move == "runtime" else prefix.parent / "moved")
    path.symlink_to(moved, target_is_directory=True)
    physical = prefix.resolve()
    assert install._private_release_marker() == (physical, True)
    layout = activation.current_layout(physical)
    assert layout.target == release.resolve() and layout.stamp() == stamp
    assert layout.evidence(executable.resolve(), "exec_path").kind == "target"
    process.prefix = str(runtime.resolve())
    assert activation.current_layout().target == release.resolve()
    assert install._private_release_marker() == (physical, True)
    process.prefix, process.executable = str(runtime.resolve()), str(executable.resolve())
    assert activation.current_layout(physical).target == release.resolve()
    alias = physical / "via-link"
    alias.symlink_to(runtime.resolve(), target_is_directory=True)
    process.prefix = str(alias)
    assert activation.current_layout(physical).target == release.resolve()
    if move == "external":
        process.executable = str(executable)
    marker.write_text(json.dumps({**data, "owner_uid": os.getuid() + 1}))
    assert install._private_release_marker() == (physical, False)
    if move != "project":
        other = prefix / "another-runtime"
        other.mkdir()
        (other / "my-agent-release.json").write_text("{}")
        path.unlink()
        path.symlink_to(other, target_is_directory=True)
        with pytest.raises(ValueError):
            layout.stamp()


@pytest.mark.parametrize("count", [1, 10])
def test_late_task_inventory_reads_each_frame_once(owner, monkeypatch, count):
    from agent_py_agent.agent.user_space import fr_export, fr_export_state
    from agent_py_agent.cli import storage_export

    ids = [monitor._run(owner, n) for n in range(count)]
    for task in ids:
        monitor._strip_mark(owner, task, days=31)
    _pack_tasks(owner, time.time() + 7200)
    for task in ids:
        assert not owner.store.storage.task_path(task).exists()
        _cancel(owner, task)

    inventory, segment, pread = fr_export.inventory, fr_export_state.read_segment, os.pread
    measured = []

    def measure(source, *args, **kwargs):
        if source.watermark.domain != "run_task":
            return inventory(source, *args, **kwargs)
        calls = []
        measured.append(calls)

        def count_frame(store, key, revision, **options):
            if store.stream != task_record_pack.TASK_RECORD_STREAM:
                return segment(store, key, revision, **options)
            def read(*values):
                calls.append((key, "plan" in options))
                return pread(*values)
            with monkeypatch.context() as patch:
                patch.setattr(os, "pread", read)
                return segment(store, key, revision, **options)

        with monkeypatch.context() as patch:
            patch.setattr(fr_export_state, "read_segment", count_frame)
            return inventory(source, *args, **kwargs)

    monkeypatch.setattr(fr_export, "inventory", measure)
    scope = storage_export.package_scope(owner.ctx.prefix)
    reason, _, _ = storage_export._capacity_check(scope, domain_errors=True)
    assert not reason and measured
    for calls in measured:
        print(count, len(calls))
        assert len({key for key, _ in calls}) == count
        assert sum(not planning for _, planning in calls) == count
        assert len(calls) == count * 3


@pytest.mark.parametrize("count", [1, 10])
def test_default_package_scope_single_resolution(owner, count, monkeypatch):
    from agent_py_agent.cli.storage_export import package_scope

    config = owner.ctx.home / "config" / "agent_config.yaml"
    config.parent.mkdir(mode=0o700, exist_ok=True)
    config.write_text("# default\n")
    config.chmod(0o600)
    prefix = owner.ctx.prefix
    calls = []
    expected = package_scope(prefix)

    def count_call(name, fn):
        def wrapped(*args, **kwargs):
            calls.append(name)
            return fn(*args, **kwargs)
        return wrapped

    with monkeypatch.context() as patch:
        for name in ("lstat", "open", "close", "fstat", "stat", "readlink"):
            patch.setattr(os, name, count_call(name, getattr(os, name)))
        for _ in range(count):
            assert package_scope(prefix) == expected
    print(count, len(prefix.parts) - 1, calls.count("lstat"), len(calls))
    assert calls.count("lstat") <= count * len(prefix.parts)
    moved = config.rename(prefix / "moved-config")
    config.symlink_to(moved)
    assert package_scope(prefix) != expected
