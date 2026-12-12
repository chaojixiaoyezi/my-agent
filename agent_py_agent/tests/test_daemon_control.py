"""daemon_control 模块测试。

测试 daemon_control.py 中的 PID 管理、进程检测、启停控制功能。
"""

from __future__ import annotations

import json
import os
import signal
import sys
import tempfile
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.agent.gateway_parts import daemon_control as dc

# ── 测试夹具 ──────────────────────────────────────────────────────────────


@pytest.fixture
def tmp_pid_path(tmp_path):
    """创建临时 PID 文件路径。"""
    return tmp_path / "gateway.pid"


# ── PID 文件读写测试 ──────────────────────────────────────────────────────


def test_read_pid_file_nonexistent(tmp_pid_path):
    """测试读取不存在的 PID 文件返回 None。"""
    assert dc.read_pid_file(tmp_pid_path) is None


def test_read_pid_file_plain_text(tmp_pid_path):
    """测试读取纯文本格式的 PID 文件。"""
    tmp_pid_path.write_text("12345", encoding="utf-8")
    assert dc.read_pid_file(tmp_pid_path) == 12345


def test_read_pid_file_json_record(tmp_pid_path):
    """测试读取 JSON 格式的 PID 记录。"""
    record = {"pid": 67890, "kind": "my-agent-gateway"}
    tmp_pid_path.write_text(json.dumps(record), encoding="utf-8")
    assert dc.read_pid_file(tmp_pid_path) == 67890


def test_read_pid_file_empty(tmp_pid_path):
    """测试读取空文件返回 None。"""
    tmp_pid_path.write_text("", encoding="utf-8")
    assert dc.read_pid_file(tmp_pid_path) is None


def test_remove_pid_file(tmp_pid_path):
    """测试删除 PID 文件。"""
    tmp_pid_path.write_text("12345", encoding="utf-8")
    assert tmp_pid_path.exists()
    dc.remove_pid_file(tmp_pid_path)
    assert not tmp_pid_path.exists()


def test_remove_pid_file_nonexistent(tmp_pid_path):
    """测试删除不存在的 PID 文件不抛异常。"""
    dc.remove_pid_file(tmp_pid_path)  # 不应抛异常


# ── 检查重复启动测试 ──────────────────────────────────────────────────────


def test_check_already_running_no_file(tmp_pid_path):
    """测试无 PID 文件时返回未运行。"""
    is_running, existing_pid = dc.check_already_running(tmp_pid_path)
    assert is_running is False
    assert existing_pid is None


@patch.object(dc, "_is_pid_alive", return_value=False)
def test_check_already_running_stale_pid(mock_alive, tmp_pid_path):
    """测试陈旧 PID 文件（进程已死）返回未运行。"""
    tmp_pid_path.write_text("99999", encoding="utf-8")
    is_running, existing_pid = dc.check_already_running(tmp_pid_path)
    assert is_running is False
    mock_alive.assert_called_once_with(99999)


@patch.object(dc, "_is_pid_alive", return_value=True)
def test_check_already_running_alive(mock_alive, tmp_pid_path):
    """测试进程存活时返回已运行。"""
    tmp_pid_path.write_text("12345", encoding="utf-8")
    is_running, existing_pid = dc.check_already_running(tmp_pid_path)
    assert is_running is True
    assert existing_pid == 12345


# ── PID 记录读写测试 ──────────────────────────────────────────────────────


def test_write_pid_record(tmp_pid_path):
    """测试写入 PID 记录。"""
    dc.write_pid_record(tmp_pid_path)
    assert tmp_pid_path.exists()
    record = dc.read_pid_record(tmp_pid_path)
    assert record is not None
    assert record["pid"] == os.getpid()
    assert record["kind"] == "my-agent-gateway"


def test_read_pid_record_nonexistent(tmp_pid_path):
    """测试读取不存在的 PID 记录返回 None。"""
    assert dc.read_pid_record(tmp_pid_path) is None


def test_get_running_pid_valid(tmp_pid_path):
    """测试获取有效的运行中 PID。"""
    dc.write_pid_record(tmp_pid_path)
    pid = dc.get_running_pid(tmp_pid_path)
    assert pid == os.getpid()


def test_get_running_pid_nonexistent(tmp_pid_path):
    """测试获取不存在的运行中 PID 返回 None。"""
    pid = dc.get_running_pid(tmp_pid_path)
    assert pid is None


def test_get_running_pid_report_bad_json_keeps_pid_file(tmp_pid_path):
    """坏 PID record 不能被误判成普通未运行并静默删除。"""
    tmp_pid_path.write_text("{bad pid json", encoding="utf-8")

    report = dc.get_running_pid_report(tmp_pid_path)

    assert report.pid is None
    assert report.load_error is not None
    assert report.load_error["context"] == "gateway.pid_record.read"
    assert report.load_error["path"] == str(tmp_pid_path)
    assert tmp_pid_path.exists()
    assert dc.get_running_pid(tmp_pid_path) is None
    assert tmp_pid_path.exists()


@patch.object(dc, "_is_pid_alive", return_value=False)
def test_get_running_pid_invalid_pid_cleanup(mock_alive, tmp_pid_path):
    """测试无效 PID 会清理文件。"""
    record = {"pid": 99999, "start_time": 12345}
    tmp_pid_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_pid_path.write_text(json.dumps(record), encoding="utf-8")
    pid = dc.get_running_pid(tmp_pid_path)
    assert pid is None


# ── 优雅关闭测试 ──────────────────────────────────────────────────────────


@patch.object(dc, "_is_pid_alive", return_value=False)
def test_request_graceful_shutdown_not_running(mock_alive, tmp_pid_path, tmp_path):
    """测试网关未运行时请求关闭返回 False。"""
    stop_path = tmp_path / "stop.json"
    result = dc.request_graceful_shutdown(tmp_pid_path, stop_path)
    assert result is False


@patch.object(dc, "_is_pid_alive", return_value=True)
@patch.object(dc, "read_pid_file", return_value=12345)
def test_request_graceful_shutdown_success(mock_read, mock_alive, tmp_pid_path, tmp_path):
    """测试成功请求优雅关闭。"""
    stop_path = tmp_path / "stop.json"
    result = dc.request_graceful_shutdown(tmp_pid_path, stop_path)
    assert result is True
    assert stop_path.exists()
    payload = json.loads(stop_path.read_text(encoding="utf-8"))
    assert payload["target_process"]["pid"] == 12345
    assert payload["source"] == "daemon_control"


def test_stop_request_rejects_old_process_generation():
    """同 PID 但 start_time 不同也不能跨代停止。"""
    current = {"host_id": "host-a", "pid": 123, "start_time": 20}
    stale = {
        "requested_at": 200.0,
        "target_process": {"host_id": "host-a", "pid": 123, "start_time": 10},
    }

    assert dc.stop_request_targets_process(stale, current, process_started_at=100.0) is False


def test_stop_request_legacy_timestamp_is_lifecycle_scoped():
    """旧版无目标停止文件只在本次启动之后写入时兼容生效。"""
    identity = {"host_id": "host-a", "pid": 123, "start_time": 20}

    assert dc.stop_request_targets_process(
        {"requested_at": 99.0},
        identity,
        process_started_at=100.0,
    ) is False
    assert dc.stop_request_targets_process(
        {"requested_at": 101.0},
        identity,
        process_started_at=100.0,
    ) is True


def test_old_cleanup_does_not_remove_successor_stop_request(tmp_path):
    """旧 Gateway 清理不能删除刚写给新 Gateway 的停止请求。"""
    stop_path = tmp_path / "gateway.stop"
    old_identity = {"host_id": "host-a", "pid": 111, "start_time": 10}
    new_identity = {"host_id": "host-a", "pid": 222, "start_time": 20}
    stop_path.write_text(
        json.dumps(
            {
                "requested_at": 300.0,
                "reason": "new stop",
                "target_process": new_identity,
            }
        ),
        encoding="utf-8",
    )

    removed = dc.remove_gateway_stop_request_if_owned(
        stop_path,
        old_identity,
        process_started_at=100.0,
    )

    assert removed is False
    assert stop_path.exists()


# ── 移除owned PID文件测试 ─────────────────────────────────────────────────


def test_remove_pid_file_if_owned_not_owned(tmp_path):
    """测试不属于自己的 PID 文件不会被删除。"""
    pid_path = tmp_path / "pid.json"
    pid_path.write_text(json.dumps({"pid": 99999}), encoding="utf-8")
    with patch.object(os, "getpid", return_value=os.getpid() + 1):
        dc.remove_pid_file_if_owned(pid_path)
    assert pid_path.exists()


def test_remove_pid_file_if_owned_owned(tmp_path):
    """测试属于自己的 PID 文件会被删除。"""
    pid_path = tmp_path / "owned_pid.json"
    my_pid = os.getpid()
    pid_path.write_text(
        json.dumps({"pid": my_pid, "start_time": dc._get_process_start_time(my_pid)}),
        encoding="utf-8",
    )
    dc.remove_pid_file_if_owned(pid_path)
    assert not pid_path.exists()


# ── 异常场景测试 ──────────────────────────────────────────────────────────


def test_write_pid_file(tmp_path):
    """测试写入纯文本 PID 文件。"""
    pid_path = tmp_path / "plain.pid"
    dc.write_pid_file(pid_path, 54321)
    assert pid_path.read_text(encoding="utf-8") == "54321"


def test_write_pid_record_creates_directory(tmp_path):
    """测试写入 PID 记录时自动创建父目录。"""
    pid_path = tmp_path / "subdir" / "gateway.pid"
    dc.write_pid_record(pid_path)
    assert pid_path.exists()
