"""停服导回的计数和中断验收。按真实已结算目录的文件、目录和时间造同代月段。"""
import collections
import hashlib
import json
import multiprocessing
import os
import re
import signal
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.local_storage.stream_frames import part_parts
from agent_py_agent.agent.user_space import fr_export, fr_export_files, fr_export_old, run_dir_pack
from agent_py_agent.agent.user_space import storage_handoff as handoff
from agent_py_agent.tests import test_fr_monitor_run_pack as runs
from agent_py_agent.tests.test_fr_export_nontool_pack import _packed_nontool


def _packed(tmp_path, patch, channel, count, split=True):
    ctx, env, wiring = runs._toy_env(tmp_path, patch, channel)
    wiring.finish(ctx)
    task, root = runs._run(env, 0)
    original = runs._bodies(root)
    assert runs._maintain(env)["packed_runs"] == 1 and not root.exists()
    relative = root.relative_to(env.root).as_posix()
    with run_dir_pack.RunPackSession(env.root, time.time() if split else runs.NOW.timestamp()) as session:
        assert session.ready(), session.reason
        key = run_dir_pack._UNIT_PREFIX + relative
        unit = json.loads(session.store.read(key, session.store.latest_revision(key)).payload)
        expected = {root / k: v for k, v in original.items()}
        for i in range(1, count):
            other = f"srun_{i:032x}"
            name = hashlib.sha256(other.encode()).hexdigest()[:24]
            unit["root"] = str(Path(relative).with_name(name))
            for member, (data, stamp, mode) in original.items():
                data = data.replace(task.encode(), other.encode()).replace(root.name.encode(), name.encode())
                rev = f"v1-{stamp}-{mode:04o}-{hashlib.sha256(data).hexdigest()}"
                unit["files"][member] = rev
                session.put(unit["root"] + "/" + member, rev, data)
                expected[root.with_name(name) / member] = data, stamp, mode
            data = json.dumps(unit, sort_keys=True, separators=(",", ":")).encode()
            rev = f"v1-{max(v[1] for v in original.values())}-0700-{hashlib.sha256(data).hexdigest()}"
            session.put(run_dir_pack._UNIT_PREFIX + unit["root"], rev, data)
    patch.setattr(fr_export_old, "_CHECKOUT", tmp_path / "installed")
    return ctx, env, wiring, expected


def _meter(patch):
    calls = collections.Counter()

    def measure(module, name):
        method = getattr(module, name)

        def measured(*args, **kwargs):
            if name != "session" or args[0].db is None:
                calls[name] += 1
            return method(*args, **kwargs)

        patch.setattr(module, name, measured)

    for name in ["open", "read", "pread", "write", "stat", "lstat", "readlink", "access",
                 "mkdir", "listdir", "scandir", "link", "unlink", "rename", "replace"]:
        measure(os, name)
    measure(fr_export.journal, "session")
    measure(fr_export.journal, "open_readonly_file_beneath")
    return calls


@pytest.mark.parametrize("split", [False, True], ids=["single", "rollover"])
@pytest.mark.parametrize("count", [100, 1000, 2000])
@pytest.mark.parametrize("channel", runs.CHANNELS)
def test_calls(tmp_path, monkeypatch, channel, count, split):
    _, _, wiring, expected = _packed(tmp_path, monkeypatch, channel, count, split)
    with monkeypatch.context() as patch:
        calls = _meter(patch)
        start = time.monotonic()
        result = wiring.main(["storage", "export-back", "--all", "--json"])
        elapsed = time.monotonic() - start
    total = sum(calls.values()) - calls["session"] - calls["open_readonly_file_beneath"]
    print(channel, count, len(expected), elapsed, total, total / count, calls, flush=True)
    assert result == 0
    assert all((p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode & 0o777) == v for p, v in expected.items())
    assert 0 < calls["session"] <= 8
    assert 0 < calls["open_readonly_file_beneath"] <= (13 * 3 if split else 10)  # 时钟回拨另开片，每轮最多切片两次。
    assert calls["read"] <= len(expected) + 100
    assert calls["pread"] <= 45 * count + 100
    assert total <= 400 * count + 20000


@pytest.mark.parametrize("channel", runs.CHANNELS)
@pytest.mark.parametrize(("change", "code"), [
    ("segment", "EXPORT_DOMAIN_SOURCE_UNKNOWN"), ("file", "EXPORT_DOMAIN_CONFLICT"),
    ("symlink", "EXPORT_DOMAIN_RUN_SOURCE_UNREADABLE"), ("space", "capacity_insufficient"),
    ("late", "EXPORT_DOMAIN_SOURCE_UNKNOWN"), ("source", "EXPORT_DOMAIN_WATERMARK_CHANGED"), ("disk", "EXPORT_DOMAIN_CONFLICT"),
])
def test_refusal(tmp_path, monkeypatch, capsys, channel, change, code):
    _, env, wiring, _, root, before = _packed_nontool(tmp_path, monkeypatch, channel)
    path = root / "work/task.yaml"
    monkeypatch.setattr(fr_export_old, "_CHECKOUT", tmp_path / "installed")
    if change in ("segment", "late"):
        with run_dir_pack.RunPackSession(env.root, time.time()) as session:
            assert session.ready()
            name = path.relative_to(env.root).as_posix()
            row = session.store._lookup(name, session.store.latest_revision(name))
            part = session.store.root.joinpath(*part_parts(row))

        def damage():
            with part.open("r+b") as handle:
                handle.seek(row["offset"] + row["length"] - 12)
                handle.write(b"!")
        if change == "segment":
            damage()
    if change == "file":
        path.parent.mkdir(parents=True, mode=0o700)
        path.write_bytes(b'original')
        path.chmod(0o600)
    if change == "symlink":
        root.mkdir(mode=0o700)
        (root / "work").symlink_to(tmp_path)
    if change == "space":
        monkeypatch.setattr(handoff, "_capacity_statvfs",
                            lambda p: SimpleNamespace(f_bsize=4096, f_frsize=4096, f_bavail=0, f_favail=0))
    if change == "source":
        freeze = fr_export.journal.freeze

        def changed(source, check):
            freeze(source, check)
            with fr_export.journal.session(source, write=True) as db:
                db.execute("UPDATE fr_watermark SET witness=cast(replace(cast(witness as text),?,?) as blob)",
                           (source.plan, "0" * 64))

        monkeypatch.setattr(fr_export.journal, "freeze", changed)
    if change in ("late", "disk"):
        verify = fr_export._verify

        def drift(*args):
            if change == "late":
                damage()
                return verify(*args)
            result = verify(*args)
            data, mtime, _ = before["work/task.yaml"]
            path.write_bytes(b"X" * len(data))
            os.utime(path, ns=(mtime, mtime))
            return result

        monkeypatch.setattr(fr_export, "_verify", drift)
    result = wiring.main(["storage", "export-back", "--all", "--json"])
    receipt = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result == 1 and receipt["code"] == code
    assert wiring.markers(env.root)[0] == "3"
    if change == "space":
        assert re.fullmatch(r"数据盘的空间或可建文件数不足：需要约 [0-9.]+ GB / [0-9]+ 个文件，现有 0 GB / 0 个；"
                            r"本次未停服、未导回、未安装。管理员可暂缓回退，等容量充足后再决定是否继续。"
                            r"（capacity_insufficient）没有已冻结的导回批次。", receipt["message"])
        return
    causes = {
        "EXPORT_DOMAIN_SOURCE_UNKNOWN": "系统无法确认哪些记录已正式保存，不会把有疑问的数据当作空数据；请保留当前版本。",
        "EXPORT_DOMAIN_WATERMARK_CHANGED": "数据或导回记录与本批开始时不同，系统不会沿用旧的检查结果；请保留当前版本。",
        "EXPORT_DOMAIN_RUN_SOURCE_UNREADABLE": "已恢复运行的散件无法核实，原件未改写；请保留当前版本，核对该文件的可读性和内容后再回退。",
        "conflict": "已有文件与本批内容不同，系统不覆盖原件；请保留当前版本，待两份内容核实后再决定是否回退。",
    }
    early = change in ("symlink", "segment")
    reason = "导回前的数据核对未通过。" if early else "用户数据未能全部导回。"
    status = "本次未停止任何服务，当前版本保持原状态。没有已冻结的导回批次。" if early else "网关已停服。有已冻结的导回批次。"
    message = f"{code} run_workspace：{reason}{causes.get(code, causes['conflict'])}（{code}）{status}"
    if change in ("file", "symlink"):
        affected = path if change == "file" else path.with_name("run_workspace.json")
        message += f'受影响文件（户内相对路径）："{affected.relative_to(env.root)}"。'
    assert receipt["message"] == message
    if change == "file":
        assert path.read_bytes() == b'original'
    if change == "symlink":
        assert not (tmp_path / path.name).exists()


def _kill_at(ctx, wiring, stage_id, point):
    proc, = ctx.result.targets
    ctx.result = replace(ctx.result, targets=(replace(proc, pid=os.getpid()),))
    original, publish = fr_export._export_stage, fr_export_files.publish_exclusive

    def crash():
        os.kill(os.getpid(), 9)
        signal.pause()

    def stage(source, index, stage, pages, fence):
        if index != stage_id:
            return original(source, index, stage, pages, fence)
        commit = type(source.db).commit
        published = commits = 0

        def at_commit(db):
            nonlocal commits
            commit(db)
            if db is source.db:
                commits += 1
                if commits == point:
                    crash()

        def middle(*args, **kwargs):
            nonlocal published
            publish(*args, **kwargs)
            published += 1
            if not point and published == 8:
                crash()

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(type(source.db), "commit", at_commit)
            patch.setattr(fr_export_files, "publish_exclusive", middle)
            original(source, index, stage, pages, fence)

    fr_export._export_stage = stage
    wiring.main(["storage", "export-back", "--all"])


@pytest.mark.parametrize("channel", runs.CHANNELS)
def test_batch_kills(tmp_path, monkeypatch, channel):
    ctx, _, wiring, expected = _packed(tmp_path, monkeypatch, channel, 17)
    published = {}
    for stage in range(3):
        # 第一批登记后、发表一半、回执落盘后，及尾批的两次提交。全程从同一份停服进度接着做。
        for point in (1, 0, 2, 3, 4):
            child = multiprocessing.get_context("fork").Process(target=_kill_at, args=(ctx, wiring, stage, point))
            child.start()
            child.join()
            assert child.exitcode == -signal.SIGKILL, (stage, point, child.exitcode)
            child.close()
            for path, (data, _, _) in expected.items():
                if path.exists():
                    assert path.read_bytes() == data
                    assert path.stat().st_ino == published.setdefault(path, path.stat().st_ino)
    assert wiring.main(["storage", "export-back", "--all"]) == 0
    assert set(published) == set(expected)
    for path, (data, stamp, mode) in expected.items():
        info = path.stat()
        assert (info.st_ino, path.read_bytes(), info.st_mtime_ns, info.st_mode & 0o777) == (published[path], data, stamp, mode)
    assert not list(next(iter(expected)).parents[2].rglob(".export-*"))
