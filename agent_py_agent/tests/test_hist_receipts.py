"""同一操作在两档合成历史上的文件调用数。时钟只用来跨越业务期限。"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from collections import Counter
from dataclasses import replace
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts import control_operation_service as ops
from agent_py_agent.agent.gateway_parts import control_service
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.tests.test_s4_5g_idle_floor import DAY, _fs_calls, _settle_directory

_SIZES = (200, 2000)
_NOW = 1_800_000_000.0
_OWNERS = (OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "ou_history"))


# 函数用途: 交替使用普通终端和飞书身份，按控制入口的身份摘要生成真实格式的回执。
def _receipt(number):
    owner = _OWNERS[number % 2]
    channel = "tui" if owner.provider == "local" else "feishu"
    scope = control_service.GatewayControlScope(
        owner.owner_id, channel, "room", {"message_id": f"history-{number}"}, resolved_owner=owner)
    operation, digest = ops.gateway_control_operation_identity(scope, "/stop")
    receipt = ops._new_control_operation_receipt(scope, "stop", "/stop", operation, digest)
    return replace(receipt, state="completed", updated_at=_NOW - DAY + number,
                   result={"kind": "stop", "ok": True, "message": "已停止"})


# 函数用途: 在隔离根写入合成历史，另一个进程可只凭路径原子替换同一回执。
def _store(paths, receipt):
    path = ops.gateway_control_operation_path(paths, receipt.operation_id)
    path.write_text(json.dumps(receipt.to_dict()), encoding="utf-8")
    return path


# 函数用途: 测到完整一轮结束，不能只量第一小片。
def _pass(paths, now=_NOW, entries=4096):
    removed = 0
    for _ in range(256):
        result = ops.prune_terminal_control_operations(
            paths, now=now, retention_days=7, max_entries=entries, max_ms=5000)
        removed += result["removed"]
        if not result["budget_exhausted"]:
            return removed
    raise AssertionError("回执分片未结束")


# 函数用途: 丢掉保留车道的全部内存证明和目录游标，模拟进程重启。
def _cold(paths):
    with ops._CONTROL_RETENTION_SCAN_LOCK:
        ops._CONTROL_RETENTION_PROOFS.pop(paths.root, None)
        scan = ops._CONTROL_RETENTION_SCANS.pop(paths.root, None)
    if scan is not None:
        scan.close()


# 函数用途: 在报告里保留两档原始计数，同一业务动作只允许常数波动。
def _compare(capsys, label, rows):
    with capsys.disabled():
        print(label, rows, flush=True)
    for key in rows[0]:
        assert rows[1][key] <= rows[0][key] + 8, (key, rows)


# 函数用途: 旧版进程换名、当前版本新增、重启、单条到龄和损坏修复均只读取相关回执。
def test_receipt_changes_restart_and_expiry(tmp_path, monkeypatch, capsys):
    rows = []
    read = ops._control_retention_raw
    reads = Counter()

    # 函数用途: 记录实际读过的回执名，独立于目录列名和日历读写。
    def count(root, name):
        reads[name] += 1
        return read(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", count)
    for size in _SIZES:
        paths = gateway_paths_from_root(tmp_path / str(size))
        (paths.root / "control_operations").mkdir(parents=True)
        for i in range(size):
            _store(paths, _receipt(i))
        oldest = _store(paths, replace(_receipt(size), updated_at=_NOW - 7 * DAY + 4))
        damaged = _store(paths, replace(_receipt(size + 1), updated_at=_NOW - 9 * DAY))
        saved = damaged.read_bytes()
        damaged.write_bytes(b"{")
        _settle_directory(paths)
        assert _pass(paths, entries=61) == 0
        reads.clear()
        changed = _receipt(1)
        target = ops.gateway_control_operation_path(paths, changed.operation_id)
        staged = paths.root / "replacement"
        staged.write_text(json.dumps(replace(changed, updated_at=_NOW - 8 * DAY).to_dict()), encoding="utf-8")
        subprocess.run([sys.executable, "-I", "-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])",
                        staged, target], check=True)
        fresh = replace(_receipt(size + 2), updated_at=_NOW - 9 * DAY)
        ops._write_control_receipt(paths, fresh.operation_id, fresh)
        _settle_directory(paths)
        with _fs_calls() as change:
            assert _pass(paths) == 2
        assert not target.exists() and not ops.gateway_control_operation_path(paths, fresh.operation_id).exists()
        assert damaged.exists() and oldest.exists()
        _cold(paths)
        _settle_directory(paths)
        with _fs_calls() as restart:
            assert _pass(paths, _NOW + 1) == 0
        damaged.write_bytes(saved)
        with _fs_calls() as repair:
            assert _pass(paths, _NOW + 2) == 1
        assert not damaged.exists() and oldest.exists()
        with _fs_calls() as expiry:
            assert _pass(paths, _NOW + 5) == 1
        assert not oldest.exists()
        rows.append(dict(change=sum(change.values()), restart=sum(restart.values()), repair=sum(repair.values()),
                         expiry=sum(expiry.values()), reads=reads.total()))
        _cold(paths)
    _compare(capsys, "receipt", rows)
    assert max(row["reads"] for row in rows) <= 10


# 函数用途: 部分完成时插入新回执再重启，已验证的年轻回执跨分片、重启和原整点审计都不再打开。
def test_resume_changed_directory_without_reopening_young_receipts(tmp_path, monkeypatch, capsys):
    rows = []
    read = ops._control_retention_raw
    reads = Counter()

    # 函数用途: 对照正文读取次数，避免把过期锁内复核计作历史重读。
    def count(root, name):
        reads[name] += 1
        return read(root, name)

    monkeypatch.setattr(ops, "_control_retention_raw", count)
    clock = SimpleNamespace(now=1.0, time=time.time)
    clock.monotonic = lambda: clock.now
    monkeypatch.setattr(ops, "time", clock)
    for size in _SIZES:
        reads.clear()
        paths = gateway_paths_from_root(tmp_path / str(size))
        (paths.root / "control_operations").mkdir(parents=True)
        for i in range(size):
            _store(paths, _receipt(i))
        part = ops.prune_terminal_control_operations(
            paths, now=_NOW, retention_days=7, max_entries=size // 2, max_ms=5000)
        assert part["budget_exhausted"] and reads.total() == size // 2
        _cold(paths)
        new = _store(paths, replace(_receipt(size), updated_at=_NOW - 8 * DAY))
        _settle_directory(paths)
        assert _pass(paths, entries=53) == 1 and not new.exists()
        del reads[new.name]
        duplicate = reads.total() - size
        _settle_directory(paths)
        assert _pass(paths) == 0
        clock.now += ops._CONTROL_FULL_AUDIT_SECONDS + 1
        with _fs_calls() as audit:
            assert _pass(paths, _NOW + ops._CONTROL_FULL_AUDIT_SECONDS + 1) == 0
        # 模拟最后一片还没写完时进程退出。原有整片仍可用，换代和新到期项仍按原片宽核验。
        _cold(paths)
        with (paths.root / "projection_state" / "control_receipt_calendar.bin").open("ab") as handle:
            handle.write(b"partial")
        late = _store(paths, replace(_receipt(size + 1), updated_at=_NOW - 8 * DAY))
        _settle_directory(paths)
        with _fs_calls() as resumed:
            assert _pass(paths, _NOW + ops._CONTROL_FULL_AUDIT_SECONDS + 2, entries=128) == 1
        assert not late.exists()
        del reads[late.name]
        rows.append(dict(repeated=duplicate, audit=sum(audit.values()), rereads=reads.total() - size,
                         recovered=sum(resumed.values())))
        _cold(paths)
    _compare(capsys, "resume", rows)
    assert all(row["rereads"] == 0 for row in rows)
