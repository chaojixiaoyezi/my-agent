"""S4-5e：派发空闲拍不再每拍补建 Gateway 目录。

空载诊断里派发线程（事件中心关闭，0.2 s 轮询）每拍先跑 ensure_gateway_folders：3 次 is_dir + 3 次 mkdir(EEXIST) + 3 次
is_dir，约 28 次 Python 文件系统调用/s（另 14 次 mkdir/s），即使本拍扫描门判定不扫。

锁定：
- 扫描门判定不扫的空闲拍不补建目录，只按 30 s 有界复查补建；扫描拍每次照旧先补建（认领搬运依赖 processing/）；
- 待派发目录被删：should_scan 取不到样本必扫，同一拍补建（与原来一致）；
- 其它目录被删：下一次扫描（任何入队都会改待派发目录戳）或有界复查时补建；
- 重启排空拍与无扫描门的调用方行为不变。
"""
from __future__ import annotations

import json
import shutil
import time

import pytest

from agent_py_agent.agent.gateway_parts import request_worker
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture(autouse=True)
def _legacy_disk_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture
def paths(tmp_path, monkeypatch):
    monkeypatch.setattr(request_worker, "admission", request_worker.GatewayAdmission())
    result = gateway_paths_from_root((tmp_path / "gateway").resolve())
    request_worker.ensure_gateway_folders(result)
    return result


@pytest.fixture
def ensured(monkeypatch):
    calls = []
    real = request_worker.ensure_gateway_folders

    def counting(paths):
        calls.append(time.monotonic())
        return real(paths)

    monkeypatch.setattr(request_worker, "ensure_gateway_folders", counting)
    return calls


def _poll(paths, gate=None, *, submitted=None, hold_reason=""):
    return request_worker.dispatch_pending_requests(
        paths, request_worker.AdmissionLimits(8, 32),
        lambda claim, _owner, _key: (submitted if submitted is not None else []).append(claim.request_id),
        scan_gate=gate, hold_reason=hold_reason,
    )


def _enqueue(paths, name):
    (paths.inbox / f"{name}.json").write_text(json.dumps({
        "id": name, "kind": "ask", "status": "pending", "user_id": name, "created_at": 1.0, "not_before_at": 0,
    }), encoding="utf-8")


def _quiet(paths, gate):
    # 新门首轮必扫；扫到空目录后 record_scan 记下基线，之后目录不变即不扫（粗粒度保护窗口过后）。
    for _ in range(3):
        _poll(paths, gate)
    gate._last_mtime_ns = gate._scan_started_mtime_ns = paths.inbox.stat().st_mtime_ns
    gate._scan_required = False
    gate._next_due = None
    gate._COARSE_MTIME_GUARD_SECONDS = 0.0


def test_idle_polls_do_not_touch_gateway_folders(paths, ensured):
    gate = request_worker.GatewayInboxScanGate()
    _quiet(paths, gate)
    before = len(ensured)
    for _ in range(25):
        assert _poll(paths, gate) == 0
    assert len(ensured) == before, "空闲拍不补建目录"
    gate._folders_checked_at -= request_worker.GatewayInboxScanGate._FOLDER_RECHECK_SECONDS + 1
    _poll(paths, gate)
    assert len(ensured) == before + 1, "30 s 有界复查到期补建一次"
    _poll(paths, gate)
    assert len(ensured) == before + 1


def test_deleted_inbox_is_recreated_on_the_next_poll(paths, ensured):
    gate = request_worker.GatewayInboxScanGate()
    _quiet(paths, gate)
    shutil.rmtree(paths.inbox)
    _poll(paths, gate)
    assert paths.inbox.is_dir(), "待派发目录缺失：同一拍必扫并补建"


def test_other_deleted_folders_come_back_on_next_scan_or_bounded_recheck(paths, ensured):
    gate = request_worker.GatewayInboxScanGate()
    _quiet(paths, gate)
    shutil.rmtree(paths.done)
    shutil.rmtree(paths.processing)
    _poll(paths, gate)
    assert not paths.done.exists(), "空闲拍不补建（文档化的取舍：最迟 30 s）"
    submitted = []
    _enqueue(paths, "fresh")
    deadline = time.monotonic() + 5
    while "fresh" not in submitted and time.monotonic() < deadline:
        _poll(paths, gate, submitted=submitted)
    assert submitted == ["fresh"], "扫描拍先补建目录，认领搬运进 processing/ 照常"
    assert paths.done.is_dir() and (paths.processing / "fresh.json").is_file()
    _quiet(paths, gate)
    shutil.rmtree(paths.failed)
    _poll(paths, gate)
    assert not paths.failed.exists()
    gate._folders_checked_at -= request_worker.GatewayInboxScanGate._FOLDER_RECHECK_SECONDS + 1
    _poll(paths, gate)
    assert paths.failed.is_dir(), "有界复查补建"


def test_hold_path_and_gateless_callers_still_ensure_every_call(paths, ensured):
    gate = request_worker.GatewayInboxScanGate()
    _quiet(paths, gate)
    before = len(ensured)
    _poll(paths, gate, hold_reason="gateway_safe_restart")
    assert len(ensured) == before + 1, "重启排空拍照旧先补建"
    _poll(paths)
    _poll(paths)
    assert len(ensured) == before + 3, "无扫描门的调用方每次都补建"


def test_recheck_clock_starts_due_and_restarts_after_a_scan():
    gate = request_worker.GatewayInboxScanGate()
    assert gate.folders_recheck_due() is True, "新门首个空闲拍即复查"
    assert gate.folders_recheck_due() is False
    gate._folders_checked_at -= gate._FOLDER_RECHECK_SECONDS + 1
    gate.note_folders_ensured()
    assert gate.folders_recheck_due() is False, "扫描拍补建过：重新计时"
