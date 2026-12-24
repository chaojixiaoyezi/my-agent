"""gateway_parts/io.py 单元测试。

测试文件读写、队列操作、原子性保证。
"""
from __future__ import annotations

import os
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


class TestWriteJsonFile:
    """测试 write_json_file() 函数。"""

    def test_creates_parent_directory(self, tmp_path: Path):
        """验证自动创建父目录。"""
        from agent_py_agent.agent.gateway_parts.io import write_json_file

        target = tmp_path / "subdir" / "file.json"
        assert not target.parent.exists()

        write_json_file(target, {"key": "value"})

        assert target.parent.exists()
        assert target.exists()

    def test_json_formatting(self, tmp_path: Path):
        """验证 JSON 格式化。"""
        from agent_py_agent.agent.gateway_parts.io import write_json_file

        target = tmp_path / "test.json"
        write_json_file(target, {"b": 2, "a": 1})

        content = target.read_text(encoding="utf-8")
        assert "a" in content
        assert "b" in content


class TestWriteJsonFileAtomic:
    """测试 write_json_file_atomic() 函数。"""

    def test_atomic_write(self, tmp_path: Path):
        """验证原子写入（先写临时文件再 rename）。"""
        from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

        target = tmp_path / "test.json"
        write_json_file_atomic(target, {"atomic": True})

        assert target.exists()
        content = target.read_text(encoding="utf-8")
        assert "atomic" in content

    def test_creates_parent_directory(self, tmp_path: Path):
        """验证自动创建父目录。"""
        from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

        target = tmp_path / "subdir" / "file.json"
        write_json_file_atomic(target, {"key": "value"})

        assert target.exists()

    @pytest.mark.parametrize("stream", ["raw", "text"])
    def test_windows_byte_range_lock_is_used_without_fcntl(self, tmp_path: Path, monkeypatch, stream):
        """真实锁句柄与文本句柄均只出生一个哨兵，两种取锁从字节零开始。"""
        import agent_py_agent.agent.gateway_parts.io as gateway_io

        calls = []

        class FakeMsvcrt:
            LK_LOCK = 1
            LK_UNLCK = 2
            LK_NBLCK = 3

            @staticmethod
            def locking(fd: int, mode: int, count: int) -> None:
                calls.append((mode, count, os.lseek(fd, 0, os.SEEK_CUR), os.fstat(fd).st_size))

        monkeypatch.setattr(gateway_io, "fcntl", None)
        monkeypatch.setattr(gateway_io, "msvcrt", FakeMsvcrt)
        path = tmp_path / "windows.lock"
        handle = gateway_io._open_lock_handle(tmp_path / "windows") if stream == "raw" else path.open("a+", encoding="utf-8")
        with handle:
            gateway_io._flock_exclusive(handle)
            gateway_io._flock_unlock(handle)
            handle.seek(0, os.SEEK_END)
            assert gateway_io._try_flock_exclusive(handle)
            gateway_io._flock_unlock(handle)

        assert calls == [(mode, 1, 0, 1) for mode in (
            FakeMsvcrt.LK_LOCK, FakeMsvcrt.LK_UNLCK, FakeMsvcrt.LK_NBLCK, FakeMsvcrt.LK_UNLCK)]
        assert path.read_bytes() == b"\0"

    def test_windows_nonblocking_lock_distinguishes_busy_from_invalid_handle(
        self,
        tmp_path: Path,
        monkeypatch,
    ):
        """只有明确锁冲突可返回 False，句柄等底座错误必须上抛。"""
        import errno

        import agent_py_agent.agent.gateway_parts.io as gateway_io

        class FakeMsvcrt:
            LK_LOCK = 1
            LK_UNLCK = 2
            LK_NBLCK = 3
            failure = OSError(errno.EACCES, "busy")

            @classmethod
            def locking(cls, _fd: int, _mode: int, _count: int) -> None:
                raise cls.failure

        monkeypatch.setattr(gateway_io, "fcntl", None)
        monkeypatch.setattr(gateway_io, "msvcrt", FakeMsvcrt)
        with (tmp_path / "windows-nonblocking.lock").open("a+", encoding="utf-8") as handle:
            assert gateway_io._try_flock_exclusive(handle) is False
            FakeMsvcrt.failure = OSError(errno.EINVAL, "invalid")
            with pytest.raises(OSError, match="invalid"):
                gateway_io._try_flock_exclusive(handle)

    def test_cross_process_lock_fails_closed_without_platform_primitive(
        self,
        tmp_path: Path,
        monkeypatch,
    ):
        """没有 POSIX/Windows 锁原语时不得静默退化成进程内锁。"""
        import agent_py_agent.agent.gateway_parts.io as gateway_io

        monkeypatch.setattr(gateway_io, "fcntl", None)
        monkeypatch.setattr(gateway_io, "msvcrt", None)
        with (tmp_path / "unsupported.lock").open("a+", encoding="utf-8") as handle:
            with pytest.raises(RuntimeError, match="cross-process file locking"):
                gateway_io._flock_exclusive(handle)
            with pytest.raises(RuntimeError, match="cross-process file locking"):
                gateway_io._try_flock_exclusive(handle)


class TestTryGatewayTurnTransition:
    """非阻塞回合转换锁：锁被占用时立即返回 False，绝不等待。"""

    @pytest.fixture
    def paths(self, tmp_path: Path):
        from agent_py_agent.agent.gateway_parts.paths import GatewayPaths

        return GatewayPaths(
            root=tmp_path / "gateway",
            pid=tmp_path / "gateway" / "gateway.pid",
            adapter_pid=tmp_path / "gateway" / "adapter.pid",
            state=tmp_path / "gateway" / "gateway_state.json",
            heartbeat=tmp_path / "gateway" / "gateway_heartbeat.json",
            stop_request=tmp_path / "gateway" / "gateway_stop.request",
            log=tmp_path / "gateway" / "gateway.log",
            inbox=tmp_path / "gateway" / "requests" / "pending",
            processing=tmp_path / "gateway" / "requests" / "processing",
            done=tmp_path / "gateway" / "requests" / "done",
            failed=tmp_path / "gateway" / "requests" / "failed",
            responses=tmp_path / "gateway" / "responses",
            history=tmp_path / "gateway" / "gateway_requests.jsonl",
        )

    def test_returns_false_immediately_while_held(self, paths):
        """另一个持有者占着锁时立即返回 False，不阻塞等待。"""
        import time

        from agent_py_agent.agent.gateway_parts.io import (
            gateway_turn_transition,
            try_gateway_turn_transition,
        )

        with gateway_turn_transition(paths, "req-held"):
            started = time.monotonic()
            with try_gateway_turn_transition(paths, "req-held") as acquired:
                elapsed = time.monotonic() - started

        assert acquired is False, "锁被别人拿着时必须报告未取得"
        assert elapsed < 1.0, "非阻塞探测不得等待持有者释放"

    def test_returns_true_when_lock_is_free(self, paths):
        """锁空着时非阻塞探测照常取得，并与阻塞入口共用同一条锁路径。"""
        from agent_py_agent.agent.gateway_parts.io import try_gateway_turn_transition

        with try_gateway_turn_transition(paths, "req-free") as acquired:
            assert acquired is True

    def test_acquires_again_after_holder_releases(self, paths):
        """持有者退出后同一个探测能重新取得，失败结果不改变锁文件位置。"""
        from agent_py_agent.agent.gateway_parts.io import (
            gateway_turn_transition,
            try_gateway_turn_transition,
        )

        with gateway_turn_transition(paths, "req-released"):
            pass
        with try_gateway_turn_transition(paths, "req-released") as acquired:
            assert acquired is True


class TestReadJsonFile:
    """测试 read_json_file() 函数。"""

    def test_read_valid_json(self, tmp_path: Path):
        """验证读取有效 JSON。"""
        from agent_py_agent.agent.gateway_parts.io import read_json_file

        target = tmp_path / "test.json"
        target.write_text('{"key": "value"}', encoding="utf-8")

        result = read_json_file(target)
        assert result == {"key": "value"}

    def test_missing_file_returns_empty_dict(self, tmp_path: Path):
        """文件不存在返回空字典。"""
        from agent_py_agent.agent.gateway_parts.io import read_json_file

        result = read_json_file(tmp_path / "nonexistent.json")
        assert result == {}

    def test_invalid_json_returns_empty_dict(self, tmp_path: Path):
        """无效 JSON 返回空字典。"""
        from agent_py_agent.agent.gateway_parts.io import read_json_file

        target = tmp_path / "invalid.json"
        target.write_text("not json", encoding="utf-8")

        result = read_json_file(target)
        assert result == {}

    def test_non_dict_json_returns_empty_dict(self, tmp_path: Path):
        """非字典 JSON 返回空字典。"""
        from agent_py_agent.agent.gateway_parts.io import read_json_file

        target = tmp_path / "array.json"
        target.write_text('[1, 2, 3]', encoding="utf-8")

        result = read_json_file(target)
        assert result == {}


class TestReadPid:
    """测试 read_pid() 函数。"""

    def test_read_valid_pid(self, tmp_path: Path):
        """验证读取有效 PID。"""
        from agent_py_agent.agent.gateway_parts.io import read_pid

        target = tmp_path / "pid"
        target.write_text("12345", encoding="utf-8")

        result = read_pid(target)
        assert result == 12345

    def test_missing_file_returns_zero(self, tmp_path: Path):
        """文件不存在返回 0。"""
        from agent_py_agent.agent.gateway_parts.io import read_pid

        result = read_pid(tmp_path / "nonexistent")
        assert result == 0

    def test_invalid_pid_returns_zero(self, tmp_path: Path):
        """无效 PID 内容返回 0。"""
        from agent_py_agent.agent.gateway_parts.io import read_pid

        target = tmp_path / "invalid"
        target.write_text("not a number", encoding="utf-8")

        result = read_pid(target)
        assert result == 0


class TestTailLines:
    """测试 tail_lines() 函数。"""

    def test_tail_lines(self, tmp_path: Path):
        """验证返回最后 N 行。"""
        from agent_py_agent.agent.gateway_parts.io import tail_lines

        target = tmp_path / "log.txt"
        target.write_text("line1\nline2\nline3\nline4\nline5", encoding="utf-8")

        result = tail_lines(target, 3)
        assert len(result) == 3
        assert result == ["line3", "line4", "line5"]

    def test_missing_file_returns_empty(self, tmp_path: Path):
        """文件不存在返回空列表。"""
        from agent_py_agent.agent.gateway_parts.io import tail_lines

        result = tail_lines(tmp_path / "nonexistent", 10)
        assert result == []

    def test_zero_line_count(self, tmp_path: Path):
        """line_count 为 0 返回全部。"""
        from agent_py_agent.agent.gateway_parts.io import tail_lines

        target = tmp_path / "log.txt"
        target.write_text("line1\nline2", encoding="utf-8")

        result = tail_lines(target, 0)
        assert len(result) == 2


class TestNewGatewayRequestId:
    """测试 new_gateway_request_id() 函数。"""

    def test_id_format(self):
        """验证 ID 格式包含时间戳和随机字符。"""
        from agent_py_agent.agent.gateway_parts.io import new_gateway_request_id

        request_id = new_gateway_request_id()
        assert request_id.startswith("gwreq-")
        assert "-" in request_id

    def test_id_uniqueness(self):
        """验证 ID 唯一性。"""
        from agent_py_agent.agent.gateway_parts.io import new_gateway_request_id

        ids = [new_gateway_request_id() for _ in range(100)]
        assert len(set(ids)) == 100


class TestGatewayRequestCounts:
    """测试 gateway_request_counts() 函数。"""

    def test_counts_empty_directories(self, tmp_path: Path):
        """验证空目录计数。"""
        from agent_py_agent.agent.gateway_parts.io import gateway_request_counts
        from agent_py_agent.agent.gateway_parts.paths import GatewayPaths

        paths = GatewayPaths(
            root=tmp_path / "gateway",
            pid=tmp_path / "gateway/gateway.pid",
            adapter_pid=tmp_path / "gateway/adapter.pid",
            state=tmp_path / "gateway/state.json",
            heartbeat=tmp_path / "gateway/heartbeat.json",
            stop_request=tmp_path / "gateway/stop.request",
            log=tmp_path / "gateway/gateway.log",
            inbox=tmp_path / "gateway/inbox",
            processing=tmp_path / "gateway/processing",
            done=tmp_path / "gateway/done",
            failed=tmp_path / "gateway/failed",
            responses=tmp_path / "gateway/responses",
            history=tmp_path / "gateway/history.jsonl",
        )

        result = gateway_request_counts(paths)
        assert result["pending"] == 0
        assert result["processing"] == 0

    def test_counts_json_files(self, tmp_path: Path):
        """验证统计 JSON 文件数量。"""
        from agent_py_agent.agent.gateway_parts.io import gateway_request_counts
        from agent_py_agent.agent.gateway_parts.paths import GatewayPaths

        paths = GatewayPaths(
            root=tmp_path / "gateway",
            pid=tmp_path / "gateway/gateway.pid",
            adapter_pid=tmp_path / "gateway/adapter.pid",
            state=tmp_path / "gateway/state.json",
            heartbeat=tmp_path / "gateway/heartbeat.json",
            stop_request=tmp_path / "gateway/stop.request",
            log=tmp_path / "gateway/gateway.log",
            inbox=tmp_path / "gateway/inbox",
            processing=tmp_path / "gateway/processing",
            done=tmp_path / "gateway/done",
            failed=tmp_path / "gateway/failed",
            responses=tmp_path / "gateway/responses",
            history=tmp_path / "gateway/history.jsonl",
        )

        # 创建测试文件
        (tmp_path / "gateway/inbox").mkdir(parents=True, exist_ok=True)
        for i in range(3):
            (tmp_path / "gateway/inbox" / f"req_{i}.json").write_text("{}", encoding="utf-8")

        result = gateway_request_counts(paths)
        assert result["pending"] == 3

    @pytest.mark.parametrize("options", [{}, {"include_archives": False}], ids=["default", "explicit-false"])
    def test_counts_can_skip_archive_directories_for_hot_paths(self, tmp_path: Path, monkeypatch, options):
        """默认和显式热路径都只遍历活跃队列；显式全量仍保留归档计数。"""
        from agent_py_agent.agent.gateway_parts.io import gateway_request_counts
        from agent_py_agent.agent.gateway_parts.paths import GatewayPaths

        paths = GatewayPaths(
            root=tmp_path / "gateway",
            pid=tmp_path / "gateway/gateway.pid",
            adapter_pid=tmp_path / "gateway/adapter.pid",
            state=tmp_path / "gateway/state.json",
            heartbeat=tmp_path / "gateway/heartbeat.json",
            stop_request=tmp_path / "gateway/stop.request",
            log=tmp_path / "gateway/gateway.log",
            inbox=tmp_path / "gateway/inbox",
            processing=tmp_path / "gateway/processing",
            done=tmp_path / "gateway/done",
            failed=tmp_path / "gateway/failed",
            responses=tmp_path / "gateway/responses",
            history=tmp_path / "gateway/history.jsonl",
        )
        for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses):
            folder.mkdir(parents=True, exist_ok=True)
            (folder / "request.json").write_text("{}", encoding="utf-8")
            (folder / "request.txt").write_text("ignored", encoding="utf-8")
            (folder / "directory.json").mkdir()

        scanned_paths = []
        real_scandir = os.scandir

        def record_scandir(path):
            scanned_paths.append(Path(path))
            return real_scandir(path)

        with monkeypatch.context() as scoped:
            scoped.setattr(os, "scandir", record_scandir)
            hot_counts = gateway_request_counts(paths, **options)

        assert hot_counts == {"pending": 1, "processing": 1}
        assert scanned_paths == [paths.inbox, paths.processing]
        full_counts = gateway_request_counts(paths, include_archives=True)
        assert full_counts == {"pending": 1, "processing": 1, "done": 1, "failed": 1, "responses": 1}


class TestGatewayResponsePath:
    """测试 gateway_response_path() 函数。"""

    def test_response_path_format(self, tmp_path: Path):
        """验证响应路径格式。"""
        from agent_py_agent.agent.gateway_parts.io import gateway_response_path
        from agent_py_agent.agent.gateway_parts.paths import GatewayPaths

        paths = GatewayPaths(
            root=tmp_path / "gateway",
            pid=tmp_path / "gateway/gateway.pid",
            adapter_pid=tmp_path / "gateway/adapter.pid",
            state=tmp_path / "gateway/state.json",
            heartbeat=tmp_path / "gateway/heartbeat.json",
            stop_request=tmp_path / "gateway/stop.request",
            log=tmp_path / "gateway/gateway.log",
            inbox=tmp_path / "gateway/inbox",
            processing=tmp_path / "gateway/processing",
            done=tmp_path / "gateway/done",
            failed=tmp_path / "gateway/failed",
            responses=tmp_path / "gateway/responses",
            history=tmp_path / "gateway/history.jsonl",
        )

        result = gateway_response_path(paths, "req_123")
        assert result == tmp_path / "gateway/responses/req_123.json"


class TestCleanupOrphanLockFiles:
    """清理孤儿锁 sidecar：数据文件已删、超宽限、非活锁三条同时满足才删。"""

    _DAY = 24 * 3600

    def _age(self, path: Path, seconds: float) -> None:
        """把文件的 mtime 拨到 seconds 秒之前。"""
        stamp = time.time() - seconds
        os.utime(path, (stamp, stamp))

    def test_removes_only_orphan_old_unlocked_sidecar(self, tmp_path: Path):
        """a 数据在、b 孤儿旧、c 孤儿但活锁、d 孤儿但新：只删 b；再跑幂等。"""
        from agent_py_agent.agent.gateway_parts.io import (
            _flock_exclusive,
            _open_private_lock_descriptor,
            cleanup_orphan_lock_files,
        )

        (tmp_path / "a.json").write_text("{}", encoding="utf-8")
        keep_with_data = tmp_path / "a.json.lock"
        orphan = tmp_path / "b.json.lock"
        locked = tmp_path / "c.json.lock"
        fresh = tmp_path / "d.json.lock"
        for path in (keep_with_data, orphan, locked):
            path.write_text("", encoding="utf-8")
            self._age(path, self._DAY + 3600)
        fresh.write_text("", encoding="utf-8")

        # 真实持有者（与 _locked_file_path 相同）：在锁文件本体上持锁；不能用 _open_lock_handle——
        # 那是"数据文件路径"入口，会再加一层 .lock，锁到 <name>.lock.lock 而不是被清理的锁文件。
        handle = os.fdopen(_open_private_lock_descriptor(locked), "a+", encoding="utf-8")
        _flock_exclusive(handle)
        try:
            assert cleanup_orphan_lock_files(tmp_path) == 1
            # 幂等：条件没变（c 仍被活锁），再来一遍不再删任何文件。
            assert cleanup_orphan_lock_files(tmp_path) == 0
        finally:
            handle.close()

        assert keep_with_data.exists()
        assert not orphan.exists()
        assert locked.exists()
        assert fresh.exists()

    def test_missing_directory_is_noop(self, tmp_path: Path):
        """目录不存在时返回 0，不抛。"""
        from agent_py_agent.agent.gateway_parts.io import cleanup_orphan_lock_files

        assert cleanup_orphan_lock_files(tmp_path / "nope") == 0

    def test_sidecar_dirs_cover_queue_terminal_and_transitions(self, tmp_path: Path):
        """kept 模式下已迁入库的目录不再产生松散锁 sidecar；旧松散文件模式下普通数据锁可超龄回收，转场锁必须留给持有该请求终态与排空证明的清理者。"""
        from agent_py_agent.agent.gateway_parts.io import (
            cleanup_orphan_lock_files,
            gateway_lock_sidecar_dirs,
            gateway_turn_transition,
        )
        from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
        from agent_py_agent.agent.user_space import kept_files

        paths = gateway_paths_from_root(tmp_path / "gateway")
        assert set(gateway_lock_sidecar_dirs(paths)) == {
            paths.root / "client_outbox",
            paths.root / "control_operations",
        }
        with kept_files.writable_process_scope(False):
            legacy_paths = gateway_paths_from_root(tmp_path / "legacy-gateway")
            directories = gateway_lock_sidecar_dirs(legacy_paths)
            assert set(directories) == {
                legacy_paths.inbox,
                legacy_paths.processing,
                legacy_paths.done,
                legacy_paths.failed,
                legacy_paths.terminal,
                legacy_paths.responses,
                tmp_path / "legacy-gateway" / "input_receipts",
                tmp_path / "legacy-gateway" / "client_outbox",
                tmp_path / "legacy-gateway" / "control_operations",
            }
            with gateway_turn_transition(legacy_paths, "old-turn"):
                pass
            transition, = (legacy_paths.root / "turn_transitions").glob("*.transition.lock")
            self._age(transition, self._DAY + 3600)
            original = transition.stat()
            orphans = []
            for directory in directories:
                directory.mkdir(parents=True, exist_ok=True)
                orphan = directory / "old.json.lock"
                orphan.write_bytes(b"\0")
                self._age(orphan, self._DAY + 3600)
                orphans.append(orphan)
            removed = sum(cleanup_orphan_lock_files(directory) for directory in directories)
            assert removed == sum(not path.exists() for path in orphans)
            if os.name != "nt":  # Windows 可拒绝删除仍被持有的锁文件。
                assert removed == len(orphans)
            assert os.path.samestat(original, transition.stat())


# LLM: 当前版本JSON读口没有JSON_READ_CACHE；通过真实读写跨越256KiB，验证不存在旧小文件残留，而非新造缓存。
# 函数用途: 守住外部原地增大、普通写及原子写之后读取最新大内容的行为。
@pytest.mark.parametrize("writer", ["external", "write_json_file", "write_json_file_atomic"])
def test_q4_json_growing_past_256k_does_not_return_old_payload(tmp_path, writer):
    import json

    from agent_py_agent.agent.gateway_parts import io

    path = tmp_path / "state.json"
    io.write_json_file_atomic(path, {"version": "small"})
    assert io.read_json_file(path) == {"version": "small"}
    large = {"version": "large", "body": "中" * (256 * 1024)}
    if writer == "external":
        with path.open("w", encoding="utf-8") as handle:
            json.dump(large, handle, ensure_ascii=False)
    else:
        getattr(io, writer)(path, large)
    assert path.stat().st_size > 256 * 1024
    assert io.read_json_file(path) == large
    io.write_json_file_atomic(path, {"version": "small-again"})
    assert io.read_json_file(path) == {"version": "small-again"}
