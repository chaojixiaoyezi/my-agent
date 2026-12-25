"""K2a 双户故障回放。只操作本测试新造的私有合成库，不接受外部目录或 PID。"""
from __future__ import annotations

import hashlib
import io
import json
import os
import random
import secrets
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import time
from contextlib import closing, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path

# 只允许在专用测试目录内运行，目录由 MY_AGENT_K2A_LAB 给出；没给就整份跳过。换机必须另行核对路径和旧版归档。
LAB = Path(os.environ["MY_AGENT_K2A_LAB"]) if os.environ.get("MY_AGENT_K2A_LAB") else None
OLD = LAB / "rel1215e" if LAB is not None else None
_ISSUED = None
SOURCE = Path(__file__).resolve().parents[2]
OWNERS = ("local/main", "providers/feishu/users/ou_synth_0001")
SHORT = (5000, 1000)
TAKEN = (320, 160)
RECENT = NO_LOCK = 24
LONG = 4
DB = "workspace/runtime/workspaces/ws/local_store/local.db"
POINTS = ("P1", "P2", "P3", "P4", "P5", "P6")


def _pin(directory):
    info = directory.lstat()
    assert directory.resolve(strict=True) == directory
    assert stat.S_ISDIR(info.st_mode) and info.st_uid == os.geteuid() and not info.st_mode & 0o077
    return [info.st_dev, info.st_ino]


def _check_source():
    if not __debug__:
        raise RuntimeError("assertions required")
    assert Path("/private/tmp/wt-next-m1-storage-export-back-rerun") == SOURCE
    assert [_pin(p) for p in (LAB, SOURCE, OLD)] == json.loads((LAB / "matrix-pins.json").read_text())
    root = Path.cwd()
    assert root == Path(os.environ["PYTHONPATH"]) and not sys._is_gil_enabled()
    assert Path(os.environ["TMPDIR"]) == LAB / "tmp" and Path.home() == LAB / "home"
    for name, module in tuple(sys.modules.items()):
        if name.split(".")[0] in {"agent", "agent_py_agent"} and (location := getattr(module, "__file__", None)):
            assert Path(location).resolve().is_relative_to(root), name


def _owner(data, index):
    return data / "owners" / OWNERS[index]


def _body(index, i):
    key = f"k2a-{index}-{i:05d}"
    ident = "rec-" + hashlib.sha256(f"daily_event\0{key}".encode()).hexdigest()[:24]
    raw = f"合成记录 {key}" + ("长" * 12001 if i >= SHORT[index] else "")
    return key, ident, raw.encode()


def _path(data, index, i):
    ident = _body(index, i)[1]
    return (_owner(data, index) / DB).parent / "files" / hashlib.sha256(ident.encode()).hexdigest()[:2] / f"{ident}.txt"


def _with_files(index):
    return (*range(TAKEN[index] + NO_LOCK + RECENT), *range(SHORT[index], SHORT[index] + LONG))


def _snapshot(data):
    # 按实际目录枚举，不按数据库推测存在性；包含旧旁锁、暂名和额外文件。
    found = {}
    for index in range(2):
        files = (_owner(data, index) / DB).parent / "files"
        for directory, folders, leaves in os.walk(files, onerror=_raise):
            parent = Path(directory)
            assert parent == files or (parent.parent == files and not folders)
            assert not any((parent / name).is_symlink() for name in folders)
            for leaf in leaves:
                if not leaf.endswith((".txt", ".lock")) and not leaf.startswith(".export-local-"):
                    continue
                path = parent / leaf
                info = path.lstat()
                assert stat.S_ISREG(info.st_mode) and info.st_size < 100_000
                found[path] = (info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns, info.st_mtime_ns,
                               info.st_nlink, hashlib.sha256(path.read_bytes()).digest())
    return found


def _raise(exc):
    raise exc


def _fingerprint(data):
    total, count = 0, 0
    digest = hashlib.sha256()
    for directory, folders, leaves in os.walk(data, onerror=_raise):
        folders.sort()
        parent = Path(directory)
        assert len(parent.relative_to(data).parts) < 16
        for name in sorted(folders + leaves):
            count += 1
            path = parent / name
            info = path.lstat()
            assert count < 6000 and info.st_uid == os.geteuid() and not info.st_mode & 0o022
            digest.update(str(path.relative_to(data)).encode() + b"\0")
            if stat.S_ISDIR(info.st_mode):
                continue
            assert stat.S_ISREG(info.st_mode) and info.st_nlink == 1
            total += info.st_size
            assert total < 96 * 1024**2
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def template():
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.user_space.owner_resolver import (
        ensure_owner_home,
        owner_identity_from_owner_id,
    )
    from agent_py_agent.tests import test_storage_wiring as wiring

    global _ISSUED
    assert _ISSUED is None
    _check_source()
    started = time.monotonic()
    deadline = started + 75
    end = started + {"1": 600, "10": 2200}[os.environ.get("K2A_MATRIX_RUNS", "1")]
    assert shutil.disk_usage(LAB).free > 80 * 1024**3
    assert Path.cwd() == SOURCE and OLD.resolve(strict=True) == OLD
    assert OWNERS[0] == wiring.LOCAL and OWNERS[1] == wiring.USER
    base = LAB / ("template-" + secrets.token_hex(16))
    base.mkdir(mode=0o700)
    data = base / "data"
    data.mkdir(mode=0o700)
    for index, key in enumerate(OWNERS):
        root = _owner(data, index)
        wiring.seed(data, key, (None, "2")[index])
        assert ensure_owner_home(data, owner_identity_from_owner_id(key)).home_dir == root
        store = LocalStore(root / DB)
        with store.connection_batch():
            for i in range(SHORT[index] + LONG):
                assert time.monotonic() < deadline
                source, ident, raw = _body(index, i)
                row = store.upsert_record(source_type="daily_event", source_id=source, title=source,
                                          content=raw.decode())
                assert row.id == ident
                path = store._content_file(ident)
                if TAKEN[index] <= i < TAKEN[index] + NO_LOCK:
                    path.with_suffix(".txt.lock").unlink()
                elif TAKEN[index] + NO_LOCK + RECENT <= i < SHORT[index]:
                    path.unlink()
                    path.with_suffix(".txt.lock").unlink()
        with store._connection() as conn:
            conn.execute("UPDATE records SET updated_at=? WHERE rowid>? AND rowid<=?",
                         (time.time() + 4 * 86400, TAKEN[index] + NO_LOCK, TAKEN[index] + NO_LOCK + RECENT))
            conn.commit()
            assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == SHORT[index] + LONG
        assert not (root / "owner_state.sqlite3").exists()
    prior = [wiring.markers(_owner(data, n)) for n in range(2)]
    _ISSUED = data, _fingerprint(data), prior, _pin(data), end
    return _ISSUED


def _read(data, index, rows):
    from agent_py_agent.agent.local_storage import LocalStore

    store = LocalStore(_owner(data, index) / DB)
    with store.connection_batch():
        for i in rows:
            _, ident, raw = _body(index, i)
            item = store.get_record(ident)
            assert item and hashlib.sha256(item.content.encode()).digest() == hashlib.sha256(raw).digest()
    return len(rows)


def _wire(base, patch):
    from agent_py_agent.agent.user_space import local_store_short_body as domain
    from agent_py_agent.agent.user_space import storage_activation, storage_control
    from agent_py_agent.cli import storage_export
    from agent_py_agent.tests import test_storage_wiring as wiring

    # 保留导回命令、盘点校验和双库提交；只把安装、停服和进程清单换为本测试自己的替身。
    target = base / "runtime-toy"
    layout = wiring.fence.RuntimeLayout(target, base)
    proc = wiring.fence.RuntimeProcess(os.getpid(), 123, Path(target.name), "target", "exec_path")
    ready = wiring.fence.FenceResult("ready", targets=(proc,))
    domains = wiring.core.DOMAINS + (wiring.state.LOCAL_STORE_SHORT_BODY,)
    patch.setattr(storage_control, "ENABLED", (storage_control.Entry(domains, None, None, None),))
    patch.setattr(storage_activation, "current_layout", lambda prefix=None: layout)
    patch.setattr(wiring.install, "_private_release_marker", lambda: (base, True))
    patch.setattr(wiring.fence, "discover_runtime_processes", lambda *a, **kw: ready)
    patch.setattr(domain, "discover_runtime_processes", lambda *a, **kw: ready)
    patch.setattr(storage_export, "_stop", lambda args, prefix: prefix == base)
    return layout


def _activate(data, index, layout, *, fresh):
    from agent_py_agent.agent.local_storage import LocalStore
    from agent_py_agent.agent.user_space import local_store_short_body as domain
    from agent_py_agent.tests import test_storage_wiring as wiring

    root = _owner(data, index)
    # 票据绑定新副本的 inode，路径投影绑定绝对路径。两者均须在克隆后建立，不能篡改旧票。
    if fresh:
        from agent_py_agent.agent.runtime_db.storage_generation import raise_storage_generation

        assert raise_storage_generation(root / "runtime.db")
        for fixed in wiring.core.DOMAINS:
            wiring.json_io.write_private_json_file_atomic(root / fixed.sources[0].pattern, {"example": OWNERS[index]})
            assert wiring.state.activate(root, fixed, ready=True).state == "imported"
    store = LocalStore(root / DB)
    result = domain.activate_workspace(root, store, layout=layout)
    assert result["state"] == "active", result
    now = datetime.fromtimestamp(time.time() + 8 * 86400, timezone.utc)
    if fresh:
        for _ in range(48):
            step = store.prune_derived_records(now=now, max_scan=512, protected_refs=())
            assert not step["deleted_ids"]
            if not step["partial"]:
                break
        else:
            raise AssertionError("projection incomplete")
    return root, store, now


def _retire(data, index, context):
    from agent_py_agent.agent.user_space import local_store_short_body as domain
    from agent_py_agent.tests.test_short_body_rollback import _cursor

    root, store, now = context
    for _ in range(384):
        status = domain.retire_owner_short_bodies(root, store, now=now)
        assert status["state"] in {"more", "complete", "yielded", "references_pending"}, status
        if status["state"] == "complete":
            break
    else:
        raise AssertionError("retirement incomplete")
    cursor = _cursor(store)
    assert cursor["complete"] and not cursor["pending"] and cursor["entries"] == TAKEN[index], cursor
    with store._connection() as db:
        assert [r[0] for r in db.execute("SELECT rid FROM maintenance_short_bodies ORDER BY rid")] == list(range(1, TAKEN[index] + 1))
    assert all(not _path(data, index, i).exists() for i in range(TAKEN[index]))
    return _read(data, index, range(TAKEN[index]))


def _cli(receipt=None):
    from agent_py_agent.cli.parser import main

    output = io.StringIO()
    with redirect_stdout(output):
        rc = main(["storage", "export-back", "--all", "--json"])
    steps = [json.loads(line) for line in output.getvalue().splitlines()]
    if rc == 0:
        assert [s["step"] for s in steps] == ["fast_stop", "discover", "export", "restore", "handoff"]
        if receipt is not None:
            assert {key: steps[-1][key] for key in receipt} == receipt
    return dict(rc=rc, reason=steps[-1]["reason"], restored=sum(s.get("short_bodies", {}).get("restored", 0) for s in steps))


def _seed(point, index, trial):
    seed = 313000 + 100 * POINTS.index(point) + 10 * index
    # P4 只数本片内确有上一笔待提交退役的发布；P6 每户仅有一次清理提交。
    k = 1 if point == "P6" else random.Random(seed).sample(range(1, 49 if point == "P4" else 129), 10)[trial]
    return seed, k


def _probe(patch, point, data, index, k, stop):
    from agent_py_agent.agent.local_storage import short_body_export as export
    from agent_py_agent.agent.local_storage import short_body_inventory as inventory
    from agent_py_agent.agent.user_space import local_store_short_body as domain
    from agent_py_agent.tests import test_storage_wiring as wiring

    target = _owner(data, index)
    hits = 0

    def matches(fd, name):
        nonlocal hits
        path = _path(data, index, hits)
        if name != path.name or not os.path.samestat(os.fstat(fd), path.parent.stat()):
            return False
        hits += 1
        return hits == k

    if point in ("P1", "P2", "P3"):
        unlink = domain._unlink

        def remove(fd, name):
            lock = name.endswith(".lock")
            selected = lock == (point == "P3") and matches(fd, name.removesuffix(".lock"))
            if selected and point == "P1":
                stop(hits)
            unlink(fd, name)
            if selected:
                stop(hits)

        patch.setattr(domain, "_unlink", remove)
    elif point == "P4":
        publish = domain._publish_pending

        def commit(page, pending):
            nonlocal hits
            if page.store.db_path == target / DB and page.counts["retired"]:
                hits += 1
                if hits == k:
                    last = pending[0] - 1
                    assert page.cursor["entries"] == last == page.cursor["after"]
                    with closing(sqlite3.connect((target / DB).as_uri() + "?mode=ro", uri=True)) as db:
                        assert db.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0] == last - 1
                    publish(page, pending)
                    stop(last)
            return publish(page, pending)

        patch.setattr(domain, "_publish_pending", commit)
    elif point == "P5":
        link = export._link

        def restore(fd, temp, name):
            link(fd, temp, name)
            if matches(fd, name):
                assert os.stat(name, dir_fd=fd).st_nlink == 2
                stop(hits)

        patch.setattr(export, "_link", restore)
    elif point == "P6":
        write = export._write_local_state

        def cleanup(db, key, value):
            write(db, key, value)
            if key == inventory.CLOSED_KEY and Path(db.execute("PRAGMA database_list").fetchone()[2]) == target / DB:
                assert db.in_transaction and wiring.markers(target)[0] != "3"
                assert not db.execute("SELECT 1 FROM sqlite_master WHERE name='maintenance_short_bodies'").fetchone()
                stop(1)

        patch.setattr(export, "_write_local_state", cleanup)
    else:
        raise AssertionError("unknown boundary")


def _check_clone(data):
    for index in range(2):
        root = _owner(data, index)
        assert not (root / "owner_state.sqlite3").exists()
        with closing(sqlite3.connect((root / DB).as_uri() + "?mode=ro", uri=True)) as db:
            rows = db.execute("SELECT id,source_type,source_id,content_hash,content_path FROM records ORDER BY rowid").fetchall()
            assert len(rows) == SHORT[index] + LONG
            for i, row in enumerate(rows):
                key, ident, raw = _body(index, i)
                assert row == (ident, "daily_event", key, hashlib.sha256(raw).hexdigest(),
                               _path(data, index, i).relative_to((root / DB).parent).as_posix())


def _checkpoint(data, index, point, row):
    from agent_py_agent.agent.local_storage import records, short_body_inventory
    from agent_py_agent.agent.local_storage.schema import _read_local_state
    from agent_py_agent.tests import test_storage_wiring as wiring

    root = _owner(data, index)
    with closing(sqlite3.connect((root / DB).as_uri() + "?mode=rw", uri=True)) as db:
        cursor = json.loads(_read_local_state(db, records.SHORT_BODY_CURSOR))
        count = db.execute("SELECT count(*) FROM maintenance_short_bodies").fetchone()[0]
        assert cursor["entries"] == count
        if point in {"P5", "P6"}:
            assert count == TAKEN[index]
            intent = json.loads(_read_local_state(db, short_body_inventory.EXPORT_KEY))
            if point == "P6":
                assert intent["complete"] and wiring.markers(root)[0] != "3"
                assert _read_local_state(db, short_body_inventory.CLOSED_KEY) is None
                return
            path = _path(data, index, row - 1)
            assert intent["first"] <= row and path.stat().st_nlink == 2
            temp, = path.parent.glob(".export-local-*")
            assert temp.samefile(path)
        else:
            path = _path(data, index, row - 1)
            assert cursor["pending"][0] == count + 1 == row + int(point == "P4")
            assert path.exists() == (point == "P1")
            assert path.with_suffix(".txt.lock").exists() == (point in {"P1", "P2"})
            if point == "P4":
                assert _path(data, index, row).is_file()
                assert db.execute("SELECT max(rid) FROM maintenance_short_bodies").fetchone()[0] == row


def _worker():
    # 没有目录、函数名或进程选择器。仅接收新父进程通过私有管道交付的单轮凭据。
    if not __debug__ or __name__ != "__main__" or len(sys.argv) != 1 or not stat.S_ISFIFO(os.fstat(0).st_mode):
        raise RuntimeError("private worker only")
    signal.alarm(60)
    request = json.loads(sys.stdin.buffer.read(2048))
    nonce = request["nonce"]
    assert len(nonce) == 32 and bytes.fromhex(nonce).hex() == nonce
    phase = request["phase"]
    assert phase in {"fault", "recover", "rerun", "old"}
    assert Path.cwd() == (OLD if phase == "old" else SOURCE)
    base = LAB / ("case-" + nonce)
    data = base / "data"
    point, index, trial = request["case"]
    assert point in POINTS and index in (0, 1) and trial in range(10)
    seed, k = _seed(point, index, trial)
    launcher = os.getppid()
    child = os.getpid()

    def owned():
        assert os.getpid() == child and os.getppid() == launcher == request["owner"]
        assert request["pins"] == [_pin(LAB), _pin(base), _pin(data)]
        assert os.path.samestat(base.stat(), os.fstat(request["directory"]))
        assert Path(os.environ["MY_AGENT_HOME"]) == data
        _check_source()

    owned()
    if phase == "old":
        checked = [_read(data, n, random.Random(seed + trial + n).sample(range(TAKEN[n]), 100)) for n in range(2)]
        owned()
        print(json.dumps(dict(checked=checked, pid=child)))
        return

    import pytest

    from agent_py_agent.agent.user_space import storage_control
    from agent_py_agent.tests import test_short_body_cleanup_reopen as checks
    from agent_py_agent.tests import test_storage_wiring as wiring

    taking = (0, 1) if point in {"P5", "P6"} else (index,)
    with pytest.MonkeyPatch.context() as patch:
        layout = _wire(base, patch)
        if phase == "fault":
            assert _fingerprint(data) == request["template"]
            _check_clone(data)
            prepared = [_activate(data, n, layout, fresh=True) for n in range(2)]
            verified = 0
            if len(taking) == 2:
                verified = sum(_retire(data, n, prepared[n]) for n in taking)

            def witnessed(row):
                owned()
                print(json.dumps(dict(phase=phase, pid=child, nonce=nonce, point=point, owner=index,
                                      trial=trial, k=k, seed=seed, row=row, inline=verified)),
                      file=sys.__stdout__, flush=True)
                # 只在此一次性解释器内向自身发信号。父进程永远不接收或使用目标 PID。
                signal.raise_signal(signal.SIGKILL)
                raise AssertionError("unreachable")

            _probe(patch, point, data, index, k, witnessed)
            if len(taking) == 1:
                _retire(data, index, prepared[index])
            else:
                raise AssertionError(("missed boundary", _cli()))
            raise AssertionError("missed boundary")

        verified = 0
        if phase == "recover":
            row = request["row"]
            assert 1 <= row <= TAKEN[index]
            _checkpoint(data, index, point, row)
            if len(taking) == 1:
                verified = _retire(data, index, _activate(data, index, layout, fresh=False))
        if phase == "rerun":
            from agent_py_agent.tests.test_storage_export_rerun import _tree

            # 只量命令自身的影响，后续校验会另外打开库。除正文和锁外，也要核进度库、代际头和目录。
            with storage_control.snapshot(data) as db:
                receipt = storage_control.read(db, "handoff")
                assert receipt.keys() == {"owners", "at", "batch"} and receipt["owners"] == 2
            before = _tree(data)
            result = _cli(receipt)
            assert _tree(data) == before
            result["unchanged_nodes"] = len(before)
        else:
            result = _cli()
        assert not storage_control.pending(data), result
        for n in range(2):
            root = _owner(data, n)
            assert list(wiring.markers(root)) == request["prior"][n]
            checks._assert_closed(root)
        if phase == "recover":
            assert result["rc"] == 0, result
            assert sum(_read(data, n, range(TAKEN[n])) for n in taking) == sum(TAKEN[n] for n in taking)
        owned()
        print(json.dumps(dict(**result, pid=child, inline=verified)))


def _launch(base, phase, request):
    assert _ISSUED is not None and time.monotonic() + 65 < _ISSUED[-1], "worker budget exhausted"
    root = OLD if phase == "old" else SOURCE
    env = dict(os.environ, MY_AGENT_HOME=str(base / "data"), PYTHONPATH=str(root))
    fd = os.open(base, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        payload = json.dumps(dict(request, phase=phase, directory=fd)).encode()
        assert len(payload) < 2048
        with subprocess.Popen([sys.executable, "-X", "gil=0", str(Path(__file__).resolve())],
                              cwd=root, env=env, pass_fds=(fd,),
                              stdin=subprocess.PIPE, stdout=subprocess.PIPE) as proc:
            stdout, _ = proc.communicate(payload)
            rc = proc.wait()
            assert rc == (-signal.SIGKILL if phase == "fault" else 0), (phase, rc)
            event = json.loads(stdout)
            assert event["pid"] == proc.pid
            try:
                os.waitpid(proc.pid, os.WNOHANG)
            except ChildProcessError:
                return event
            raise AssertionError("child not reaped")
    finally:
        os.close(fd)


def _assert_restored(data, taken, before, interrupted, after):
    # a62dcba69（12-16）起，导回给每个导回的正文补回私有空旁锁，文件名集合与收回前一致；
    # 补回的旁锁可以是新的 inode/时间，但必须是普通文件、0600、单链接、内容与原锁相同（空）。
    locks = {path.with_suffix(".txt.lock") for path in taken}
    assert after.keys() == before.keys()
    for path, value in after.items():
        if path in locks:
            assert stat.S_ISREG(value[2]) and stat.S_IMODE(value[2]) == 0o600
            assert value[-2] == 1 and value[-1] == before[path][-1]
        elif path in taken:
            assert value[-2] == 1 and value[-1] == before[path][-1]
            if path in interrupted and interrupted[path][:2] != before[path][:2]:
                # P5 的链接待清暂名，只允许链接数/ctime 随之改变。
                seen = interrupted[path]
                assert seen[:3] == value[:3] and seen[4] == value[4] and seen[-1] == value[-1]
                assert seen[-2] == 2 or seen == value
        else:
            assert value == before[path]


def run_case(prebuilt, point, index, trial):
    from agent_py_agent.tests import test_storage_wiring as wiring

    _check_source()
    assert point in POINTS and index in (0, 1) and trial in range(10)
    assert shutil.disk_usage(LAB).free > 80 * 1024**3
    assert _ISSUED is not None and prebuilt is _ISSUED
    template_home, fingerprint, prior, pin, end = prebuilt
    assert time.monotonic() + 75 < end, "case budget exhausted"
    assert pin == _pin(template_home)
    assert template_home.parent.parent == LAB and template_home.parent.name.startswith("template-")
    assert template_home.name == "data" and template_home.resolve() == template_home
    assert _fingerprint(template_home) == fingerprint
    nonce = secrets.token_hex(16)
    base = LAB / ("case-" + nonce)
    base.mkdir(mode=0o700)
    data = base / "data"
    target = base / "runtime-toy"
    target.mkdir(mode=0o700)
    (target / "my-agent-release.json").write_text("{}")
    assert time.monotonic() + 70 < end, "clone budget exhausted"
    subprocess.run(["/bin/cp", "-cpR", str(template_home), str(data)], check=True)
    assert all(not (_owner(data, n) / DB).samefile(_owner(template_home, n) / DB) for n in range(2))
    request = dict(nonce=nonce, owner=os.getpid(), case=[point, index, trial], template=fingerprint,
                   prior=prior, pins=[_pin(LAB), _pin(base), _pin(data)])
    taking = (0, 1) if point in {"P5", "P6"} else (index,)
    taken = {_path(data, n, i) for n in taking for i in range(TAKEN[n])}
    before = _snapshot(data)
    for n in range(2):
        for i in _with_files(n):
            path = _path(data, n, i)
            assert before[path][-1] == hashlib.sha256(_body(n, i)[2]).digest()
            assert (path.with_suffix(".txt.lock") in before) == (not TAKEN[n] <= i < TAKEN[n] + NO_LOCK)
    event = _launch(base, "fault", request)
    seed, k = _seed(point, index, trial)
    assert (event["phase"], event["nonce"], event["point"], event["owner"], event["trial"],
            event["seed"], event["k"]) == ("fault", nonce, point, index, trial, seed, k)
    request["row"] = event["row"]
    interrupted = _snapshot(data)
    start = time.monotonic()
    result = _launch(base, "recover", request)
    elapsed = time.monotonic() - start
    assert event["inline"] + result["inline"] == len(taken)
    after = _snapshot(data)
    _assert_restored(data, taken, before, interrupted, after)
    extra = _launch(base, "rerun", request)
    assert _snapshot(data) == after
    legacy = _launch(base, "old", request)
    assert legacy["checked"] == [100, 100] and _snapshot(data) == after
    rec = dict(**event, signal_rc=-9, recover=result, rerun=extra, old=legacy, seconds=elapsed,
               taken=len(taken), unchanged=len(before) - 2 * len(taken), reaped=4)
    with (template_home.parent / "results.jsonl").open("a", encoding="utf-8") as stream:
        print(json.dumps(rec), file=stream)
    assert request["pins"] == [_pin(LAB), _pin(base), _pin(data)]
    return rec


if __name__ == "__main__":
    _worker()
