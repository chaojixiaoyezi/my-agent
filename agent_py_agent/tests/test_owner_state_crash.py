"""仅用自建的临时户。测试子进程自行退出，另一新进程不带断点重开；不是断电测试。"""
from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common import json_io
from agent_py_agent.agent.user_space import owner_state as state
from agent_py_agent.tests.test_owner_state_import import (
    RUNTIME,
    STATE,
    A,
    _marks,
    _query,
    _rows,
)
from agent_py_agent.tests.test_owner_state_retire import (
    KINDS,
    MOVED,
    _make,
    _physical,
    _proof,
    _run,
)

_ROWS = (("alpha", 1, b"value1"), ("beta", 4, b"value4"), ("gamma", 9, b"value9"))
# (中断的步骤，是否在步骤完成后退出，重开前的清单阶段，本轮尚须删除的文件数)
_POINTS = {
    "before_commit": ("_apply", True, "retained", 2),
    "before_witness": ("_publish", False, "retained", 2),
    "after_witness": ("_publish", True, "retained", 2),
    "before_lock": ("_existing_sidecar", False, "retained", 2),
    "before_rename": ("_rename_aside", False, "retiring", 2),
    "after_rename": ("_rename_aside", True, "retiring", 2),
    "after_verify": ("_retire_step", False, "retiring", 2),
    "after_source_unlink": ("_unlink_aside", True, "verified", 1),
    "after_sidecar_unlink": ("unlink", True, "verified", 0),
    "before_retired": ("_retire_step", False, "verified", 0),
}


def _code(point):
    return 80 + tuple(_POINTS).index(point)


def _interrupt(root, point):
    step, after, _, _ = _POINTS[point]
    importing = step in ("_apply", "_publish")
    if not importing:
        assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1, True, 1)
        proof = _proof(root)

    def stop(epoch):
        # 仅通过管道带回本轮代次；不抛异常、不跑 Python 清理、不刷新文件。
        os.write(1, epoch.encode("ascii"))
        os._exit(_code(point))

    original = getattr(os if step == "unlink" else state, step)

    def boundary(*args, **kwargs):
        if step == "_retire_step":
            expected = ("retiring", "verified") if point == "after_verify" else ("verified", "retired")
            if args[-2:] != expected:
                return original(*args, **kwargs)
        if step == "unlink":
            # 仅在这个测试解释器的 owner_state 中观察原始调用，不替换全局 os。
            if args[0] != Path(A).name + ".lock":
                return original(*args, **kwargs)
            info = os.fstat(kwargs["dir_fd"])
            assert (info.st_dev, info.st_ino) == proof.parents[-1]
        if after:
            result = original(*args, **kwargs)
            if step == "_apply":
                assert args[0].in_transaction and result == state.Result("imported", 1, True, 1)
                stop(args[2].epoch)
        stop(args[1].epoch if importing else proof.epoch)

    if step == "unlink":
        state.os = SimpleNamespace(**(vars(os) | {"unlink": boundary}))
    else:
        setattr(state, step, boundary)
    if importing:
        state.activate(root, MOVED, ready=True)
    else:
        _run(proof)
    raise AssertionError(f"未到达断点 {point}")


def _check_rows(proof, phase):
    root, epoch = proof.root, proof.epoch
    assert _marks(root) == {"owner_state_epoch": epoch}
    assert _query(root / STATE, "SELECT id,epoch,committed_rev FROM owner_header") == [(1, epoch, 1)]
    assert _query(root / STATE, "SELECT domain,layout_version,state,epoch,rev FROM meta") == [
        (MOVED.name, MOVED.layout_version, "imported", epoch, 1)
    ]
    count, digest = state.canonical_digest(state.Row(*row) for row in _ROWS)
    assert _query(root / STATE, """SELECT domain,source,dev,ino,size,mtime_ns,sha256,row_count,digest,phase
        FROM domain_sources""") == [(MOVED.name, A, *proof.stamp, count, digest, phase)]
    assert _rows(root) == list(_ROWS)


def _recover(proof, point):
    # 首次重开必须由产品接管，不能先通过辅助查询打开库或恢复 WAL。
    root = proof.root
    _, _, phase, remaining = _POINTS[point]
    assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1, point == "before_commit", 1)
    _check_rows(proof, phase)
    assert _run(proof) == state.RetireResult("retired", remaining)
    _check_rows(proof, "retired")
    assert state.activate(root, MOVED, ready=True) == state.Result("imported", 1)
    assert _run(proof) == state.RetireResult("retired")
    assert state.domain_moved(root, MOVED)
    _check_rows(proof, "retired")
    assert _query(root / STATE, "SELECT domain,source,proof FROM retire_intents") == [(MOVED.name, A, proof.binding())]
    for db in (STATE, RUNTIME):
        assert _query(root / db, "PRAGMA integrity_check") == [("ok",)]


def _child():
    # 只接受父进程私有管道中的固定夹具编号；无命令、任意根路径或外部域参数。
    name, kind, point, saved = json.load(sys.stdin)
    assert kind in KINDS and point in _POINTS and re.fullmatch(r"toy-replay-[a-z0-9_]+", name)
    base = Path(tempfile.gettempdir()).resolve() / name
    root = base / "owners" / kind
    assert root.resolve(strict=True) == root and base.stat().st_uid == os.geteuid()
    if saved is None:
        _interrupt(root, point)
    else:
        epoch, parents, stamp, sidecar = saved
        proof = state.RetireProof(root, MOVED.name, MOVED.layout_version, epoch, A,
                                  tuple(tuple(p) for p in parents), tuple(stamp), tuple(sidecar))
        _recover(proof, point)


def _launch(name, kind, point, saved=None):
    command = [sys.executable, "-X", "gil=0", "-m", "agent_py_agent.tests.test_owner_state_crash"]
    with subprocess.Popen(command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        output, _ = child.communicate(json.dumps([name, kind, point, saved]), timeout=60)
        assert child.returncode == (_code(point) if saved is None else 0), (point, kind, child.returncode)
        return output


def _trial(kind, point):
    with tempfile.TemporaryDirectory(prefix="toy-replay-") as directory:
        base = Path(directory).resolve()
        root = _make(base / "owners" / kind)
        source, lock = root / A, root / (A + ".lock")
        with json_io.locked_json_path(source):
            assert not state.domain_moved(root, MOVED)
            json_io.write_private_json_file_atomic_unlocked(source, [[k, n, v.decode()] for k, n, v in _ROWS])
        # 保存原始凭据；退源后禁止从残件推断一张新授权。
        parents = (_physical(root)[:2], _physical(source.parent)[:2])
        stamp = (*_physical(source), hashlib.sha256(source.read_bytes()).hexdigest())
        sidecar = _physical(lock)
        epoch = _launch(base.name, kind, point)
        info = (root / STATE).stat()
        assert re.fullmatch(r"[a-f0-9]{64}:[a-f0-9]{32}", epoch.rsplit(":", 2)[0])
        assert epoch.endswith(f":{info.st_dev}:{info.st_ino}")
        _, _, _, remaining = _POINTS[point]
        expected = set()
        if remaining:
            expected.add(lock)
            assert _physical(lock) == sidecar
        if remaining == 2:
            leaf = root / f"{A}.retiring-{epoch}" if point in ("after_rename", "after_verify") else source
            expected.add(leaf)
            assert (*_physical(leaf), hashlib.sha256(leaf.read_bytes()).hexdigest()) == stamp
        assert set(source.parent.iterdir()) == expected
        _launch(base.name, kind, point, [epoch, parents, stamp, sidecar])
        assert not list(source.parent.iterdir())
        allowed = {"old", RUNTIME + ".generation.lock"}
        allowed.update(db + suffix for db in (STATE, RUNTIME) for suffix in ("", "-wal", "-shm"))
        assert {item.name for item in root.iterdir()} <= allowed


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize("point", _POINTS)
def test_restart_in_fresh_interpreter(kind, point):
    _trial(kind, point)


@pytest.mark.parametrize("kind", KINDS)
@pytest.mark.parametrize(("writer", "code"), [("none", "RETIRE_LOCKLESS_WRITER"), (None, "RETIRE_WRITER_UNPROVEN")])
def test_unconfirmed_writer_keeps_source(tmp_path, kind, writer, code):
    root = _make(tmp_path.resolve() / "owners" / kind)
    domain = replace(MOVED, sources=(state.Source(A, writer_lock=writer),))
    assert state.activate(root, domain, ready=True) == state.Result("imported", 1, True, 1)
    proof = _proof(root)
    assert _run(proof, domain) == state.RetireResult(code)
    assert _proof(root) == proof
    assert _query(root / STATE, "SELECT phase FROM domain_sources") == [("retained",)]
    assert _rows(root) == [("alpha", 1, b"value1")]


if __name__ == "__main__":
    _child()
