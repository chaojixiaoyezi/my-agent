"""审计 #16(part E,medium/稳定)真测:append-only 台账有界化(background_jobs 登记)。

shell._record_background_job 原裸 open('a') 纯 append,后台任务越登记越多永不回收 → 长跑
workspace 该 registry.jsonl 无界涨。改走 append_private_jsonl_capped:读-改-写持同一把锁,追加后只留
最近 N 条。真写远超上限条数 + 并发写 + 损坏行,断言封顶/留最近/丢最旧/不撕行/容错。
"""

from __future__ import annotations

import threading
from pathlib import Path

from agent_py_agent.agent.common.json_io import append_private_jsonl_capped, read_jsonl_objects


def test_capped_append_keeps_last_n(tmp_path: Path) -> None:
    p = tmp_path / "registry.jsonl"
    for i in range(1500):
        append_private_jsonl_capped(p, {"pid": i}, max_records=1000)
    recs = read_jsonl_objects(p)
    assert len(recs) == 1000  # 封顶,不随登记次数无界增长
    assert recs[0]["pid"] == 500  # 最旧 500 条被丢
    assert recs[-1]["pid"] == 1499  # 最近的保留


def test_capped_append_missing_file_and_dirs(tmp_path: Path) -> None:
    p = tmp_path / "sub" / "deep" / "r.jsonl"  # 父目录都不存在
    append_private_jsonl_capped(p, {"a": 1}, max_records=10)
    assert read_jsonl_objects(p) == [{"a": 1}]  # 自建目录,首条落盘


def test_capped_append_skips_corrupt_lines(tmp_path: Path) -> None:
    p = tmp_path / "r.jsonl"
    p.write_text('{"pid": 1}\n!!not json!!\n{"pid": 2}\n', encoding="utf-8")  # 含损坏行的旧台账
    append_private_jsonl_capped(p, {"pid": 3}, max_records=10)
    pids = [r["pid"] for r in read_jsonl_objects(p)]
    assert pids == [1, 2, 3]  # 损坏行被跳过,有效记录保留 + 新增


def test_capped_append_concurrent_no_torn_lines(tmp_path: Path) -> None:
    p = tmp_path / "r.jsonl"

    def writer(base: int) -> None:
        for i in range(100):
            append_private_jsonl_capped(p, {"w": base, "i": i}, max_records=5000)

    threads = [threading.Thread(target=writer, args=(b,)) for b in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    recs = read_jsonl_objects(p)  # 若读-改-写竞态会丢记录或撕行
    assert len(recs) == 800  # 8*100 全部完整落盘,无撕行无丢失(< 5000 上限不裁剪)


def test_record_background_job_caps_registry(tmp_path: Path) -> None:
    from agent_py_agent.agent.tooling import shell

    jobs = tmp_path / ".background_jobs"
    jobs.mkdir()
    n = shell._MAX_BACKGROUND_JOB_RECORD_COUNT + 200
    for i in range(n):
        shell._record_background_job(jobs, pid=1000 + i, command=f"cmd {i}", log_path=tmp_path / f"{i}.log")
    recs = read_jsonl_objects(jobs / "registry.jsonl")
    assert len(recs) == shell._MAX_BACKGROUND_JOB_RECORD_COUNT  # 登记台账封顶
    assert recs[-1]["pid"] == 1000 + n - 1  # 最近的后台任务在册


def test_segmented_capped_append_writes_constant_bytes_at_capacity(tmp_path, monkeypatch):
    from agent_py_agent.agent.common import json_io

    real_fdopen = json_io.os.fdopen
    bytes_written = 0

    class CountedFile:
        def __init__(self, handle):
            self.handle = handle

        def __enter__(self):
            self.handle.__enter__()
            return self

        def __exit__(self, *exc):
            return self.handle.__exit__(*exc)

        def __getattr__(self, name):
            return getattr(self.handle, name)

        def write(self, data):
            nonlocal bytes_written
            result = self.handle.write(data)
            bytes_written += result
            return result

    def counted_fdopen(fd, *args, **kwargs):
        return CountedFile(real_fdopen(fd, *args, **kwargs))

    monkeypatch.setattr(json_io.os, "fdopen", counted_fdopen)
    for size in (10, 100, 1000, 4096):
        path = tmp_path / f"events-{size}.jsonl"
        path.write_text("".join(f'{{"n": {index}}}\n' for index in range(size)), encoding="utf-8")
        path.chmod(0o644)
        bytes_written = 0
        json_io.append_private_jsonl_capped(path, {"n": size}, max_records=size, segmented=True)
        assert 0 < bytes_written < 256
        assert [row["n"] for row in read_jsonl_objects(path)] == list(range(1, size + 1))
        assert path.read_text(encoding="utf-8") == f'{{"n": {size}}}\n'
        if json_io.os.name != "nt":
            assert path.stat().st_mode & 0o777 == 0o600
        bytes_written = 0
        json_io.append_private_jsonl_capped(path, {"n": size + 1}, max_records=size, segmented=True)
        assert 0 < bytes_written < 256
        assert [row["n"] for row in read_jsonl_objects(path)] == list(range(2, size + 2))


def test_segmented_capped_append_recovers_unpublished_append_and_rotation(tmp_path, monkeypatch):
    import pytest

    from agent_py_agent.agent.common import json_io

    path = tmp_path / "events.jsonl"
    append = json_io.append_private_jsonl_capped
    append(path, {"n": 0}, max_records=2, segmented=True)
    publish_state = json_io._publish_capped_state

    def fail_state(*args):
        raise OSError("injected after data sync")

    with monkeypatch.context() as context:
        context.setattr(json_io, "_publish_capped_state", fail_state)
        with pytest.raises(OSError, match="injected"):
            append(path, {"n": -1}, max_records=2, segmented=True)
    assert read_jsonl_objects(path) == [{"n": 0}]
    append(path, {"n": 1}, max_records=2, segmented=True)
    assert read_jsonl_objects(path) == [{"n": 0}, {"n": 1}]

    replace = json_io._replace_with_retry

    def fail_active(temporary, destination, **kwargs):
        if destination == path:
            raise OSError("injected after prior publication")
        return replace(temporary, destination, **kwargs)

    with monkeypatch.context() as context:
        context.setattr(json_io, "_replace_with_retry", fail_active)
        with pytest.raises(OSError, match="injected"):
            append(path, {"n": -2}, max_records=2, segmented=True)
    assert json_io._publish_capped_state is publish_state
    assert read_jsonl_objects(path) == [{"n": 0}, {"n": 1}]
    append(path, {"n": 2}, max_records=2, segmented=True)
    assert read_jsonl_objects(path) == [{"n": 1}, {"n": 2}]
    path.unlink()
    assert read_jsonl_objects(path) == []
    append(path, {"n": 3}, max_records=2, segmented=True)
    assert read_jsonl_objects(path) == [{"n": 3}]


def test_segmented_capped_restarts_after_exit_during_rotation(tmp_path):
    import subprocess
    import sys

    from agent_py_agent.agent.common.json_io import append_private_jsonl_capped

    path = tmp_path / "events.jsonl"
    for n in range(3):
        append_private_jsonl_capped(path, {"n": n}, max_records=3, segmented=True)
    child = """
import os
import sys
from pathlib import Path
from agent_py_agent.agent.common import json_io

path = Path(sys.argv[1])
replace = json_io._replace_with_retry
def exit_before_active(temporary, destination, **kwargs):
    if destination == path:
        os._exit(61)
    return replace(temporary, destination, **kwargs)
json_io._replace_with_retry = exit_before_active
json_io.append_private_jsonl_capped(path, {"n": -1}, max_records=3, segmented=True)
"""
    result = subprocess.run([sys.executable, "-B", "-c", child, str(path)], check=False, timeout=60)
    assert result.returncode == 61
    assert read_jsonl_objects(path) == [{"n": 0}, {"n": 1}, {"n": 2}]
    append_private_jsonl_capped(path, {"n": 3}, max_records=3, segmented=True)
    assert read_jsonl_objects(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_segmented_rotation_reserves_exact_physical_peak_and_settles_all_paths(tmp_path, monkeypatch):
    import pytest

    from agent_py_agent.agent.common import json_io
    from agent_py_agent.agent.user_space.owner_quota import (
        OwnerQuotaChange,
        OwnerQuotaEnforcer,
        OwnerQuotaExceeded,
        owner_logical_usage_bytes,
    )

    path = tmp_path / "ops.jsonl"
    raw = b'{"n": 0}\n{"n": 1}\n{"n": 2}\n'
    path.write_bytes(raw)
    expected = None

    class BeforeWrite(Exception):
        pass

    def capture(changes):
        nonlocal expected
        expected = sum(size or 0 for size in changes.values())
        raise BeforeWrite

    kwargs = {"max_records": 3, "segmented": True}
    with pytest.raises(BeforeWrite):
        json_io.append_private_jsonl_capped(path, {"n": 3}, admit=capture, **kwargs)
    assert expected is not None
    assert path.read_bytes() == raw
    assert not tuple(path.parent.glob(f".*{path.name}.capped-*"))

    enforcer = OwnerQuotaEnforcer(tmp_path, max_bytes=expected - 1)
    with enforcer.admission() as admission, pytest.raises(OwnerQuotaExceeded):
        json_io.append_private_jsonl_capped(path, {"n": 3}, **kwargs, admit=lambda changes: admission.check(
            OwnerQuotaChange(target, size) for target, size in changes.items()
        ))
    assert path.read_bytes() == raw
    assert not tuple(path.parent.glob(f".*{path.name}.capped-*"))

    usage = []
    stage = json_io._stage_capped_file

    def trace_stage(target, data):
        stage(target, data)
        usage.append(owner_logical_usage_bytes(tmp_path, exact=True))

    monkeypatch.setattr(json_io, "_stage_capped_file", trace_stage)
    enforcer.max_bytes = expected
    with enforcer.admission() as admission:
        json_io.append_private_jsonl_capped(path, {"n": 3}, **kwargs, admit=lambda changes: admission.check(
            OwnerQuotaChange(target, size) for target, size in changes.items()
        ))
    assert max(usage) == expected
    assert owner_logical_usage_bytes(tmp_path, exact=True) < expected
    assert read_jsonl_objects(path) == [{"n": 1}, {"n": 2}, {"n": 3}]


def test_shell_registry_rotates_from_legacy_and_reads_exact_recent_rows(tmp_path, monkeypatch):
    from agent_py_agent.agent.tooling import shell

    monkeypatch.setattr(shell, "_MAX_BACKGROUND_JOB_RECORD_COUNT", 3)
    jobs = tmp_path / ".background_jobs"
    jobs.mkdir()
    registry = jobs / "registry.jsonl"
    registry.write_text('{"pid":1,"command":"legacy"}\n', encoding="utf-8")

    for pid in range(2, 8):
        shell._record_background_job(jobs, pid, f"command {pid}", tmp_path / f"{pid}.log",
                                     session_id=f"session-{pid}", process_pid=pid + 100)
        expected = list(range(max(1, pid - 2), pid + 1))
        rows = read_jsonl_objects(registry)
        assert [row["pid"] for row in rows] == expected
        assert rows[-1]["session_id"] == f"session-{pid}"
        assert rows[-1]["process_pid"] == pid + 100

    assert (jobs / ".registry.jsonl.capped-state").is_file()
    assert (jobs / ".registry.jsonl.capped-previous").is_file()
    assert len(registry.read_text(encoding="utf-8").splitlines()) < len(rows)
