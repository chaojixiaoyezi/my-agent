"""S5-3：请求事件 SSE 建流时完整授权一次，之后每帧只比对进程级撤销代次、满心跳周期复核；尝试号只在 EOF 后复核。

锁定：
- 一页 40 条公开进度只做建流那一次完整授权，不再每帧读请求记录；流池写者的逐帧检查走同一缓存。
- 进程内撤权：递增撤销代次后的下一帧立即完整复核，被拒就停流，之后不再吐出任何帧。
- 带外撤权（代次不变）：心跳周期未满时缓存的授权仍成立；周期一满，下一帧就完整复核并停流。
- 代次来源：
  - 热配置快照代次前进或失败状态翻转时递增，仅刷新检查时刻的重发布不递增；
  - 进程内参数写入同步发布并递增；
  - 宿主凭据变化递增，同值重设不递增；
  - 旧接口改认证开关递增，构造不递增。
- 读满的连续页沿用已知尝试号，不读原队列/终态记录；读到 EOF 并等过一次后才复核，尝试号变化照旧发 reset。
"""
from __future__ import annotations

import json
import os
import threading
import time
from dataclasses import replace
from types import MappingProxyType, SimpleNamespace

import pytest

from agent_py_agent.agent.auth.epoch import auth_epoch, bump_auth_epoch
from agent_py_agent.agent.auth.manager import AuthManager
from agent_py_agent.agent.auth.middleware import AuthMiddleware
from agent_py_agent.agent.common.cache_freshness import CACHE_TRUST_AGE_SECONDS
from agent_py_agent.agent.gateway_parts import request_event_routes as routes
from agent_py_agent.agent.gateway_parts.paths import gateway_chunk_path, gateway_paths_from_root
from agent_py_agent.agent.settings import live_switches as live
from agent_py_agent.agent.settings import parameter_changes as changes
from agent_py_agent.agent.settings.config import load_config

DENIED = routes._FinishedRequestAccess.DENIED


# LLM: 全部状态在 tmp_path 下；请求记录带固定尝试号，进度文件由各用例写入。
# 函数用途: 准备一个独立请求的真实队列目录。
@pytest.fixture
def request_files(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (paths.inbox, paths.processing, paths.done, paths.failed, paths.responses, paths.terminal):
        folder.mkdir(parents=True, exist_ok=True)
    _write_record(paths, "attempt-a")
    return paths


# 函数用途: 写入原队列记录（决定尝试号）。
def _write_record(paths, attempt):
    record = {"id": "r", "execution_attempt_id": attempt, "user_id": "alice", "channel": "chat"}
    (paths.processing / "r.json").write_text(json.dumps(record))


# 函数用途: 把 count 条公开进度整体写入进度文件。
def _write_rows(paths, count, *, prefix="第"):
    rows = [json.dumps({"kind": "assistant_commentary", "text": f"{prefix}{index}行"}, ensure_ascii=False)
            for index in range(count)]
    gateway_chunk_path(paths, "r").write_text("\n".join(rows) + "\n", encoding="utf-8")


# LLM: 包装原归属判定计数完整授权次数，判定本身原样委托。
# 函数用途: 统计完整授权（读请求记录）的次数。
def _count_full_checks(monkeypatch):
    calls = []
    real = routes._can_read_finished_request

    def counted(*args):
        calls.append(1)
        return real(*args)

    monkeypatch.setattr(routes, "_can_read_finished_request", counted)
    return calls


# LLM: 无中间件即单机管理员身份；access 由测试直接构造，复核周期可控。
# 函数用途: 建立一条请求事件流，返回 (access, 帧生成器)。
def _stream(paths, *, recheck_seconds):
    server = SimpleNamespace(paths=paths)
    handler = SimpleNamespace(headers={}, _auth_middleware=None)
    access = routes._StreamAccess(handler, server, "r", recheck_seconds=recheck_seconds)
    return access, routes.request_event_frames(handler, server, "r", access=access)


def test_a_page_of_frames_costs_one_full_check(request_files, monkeypatch):
    _write_rows(request_files, 40)
    calls = _count_full_checks(monkeypatch)
    access, stream = _stream(request_files, recheck_seconds=3600)
    kinds = [next(stream)[0] for _ in range(41)]
    assert kinds == ["heartbeat"] + ["progress"] * 40
    assert len(calls) == 1, "只有建流那一次完整授权"
    # 流池写者的逐帧检查签名接收帧本身，同样只看代次。
    assert access.check(("progress", {}, "")) is access.permission
    assert len(calls) == 1
    stream.close()


def test_in_process_revocation_stops_at_the_next_frame(request_files, monkeypatch):
    _write_rows(request_files, 40)
    _, stream = _stream(request_files, recheck_seconds=3600)
    assert [next(stream)[0] for _ in range(2)] == ["heartbeat", "progress"]
    monkeypatch.setattr(routes, "_can_read_finished_request", lambda *args: DENIED)
    assert next(stream)[0] == "progress", "代次未变、周期未满：建流时的授权仍成立"
    bump_auth_epoch()
    with pytest.raises(PermissionError):
        next(stream)
    with pytest.raises(StopIteration):
        next(stream)


def test_unchanged_epoch_rechecks_once_per_heartbeat(request_files, monkeypatch):
    _write_rows(request_files, 40)
    calls = _count_full_checks(monkeypatch)
    access, stream = _stream(request_files, recheck_seconds=30)
    assert [next(stream)[0] for _ in range(3)] == ["heartbeat", "progress", "progress"]
    assert len(calls) == 1
    # 满一个心跳周期：下一帧完整复核一次，之后又回到只比代次。
    access._checked_at -= 30
    assert [next(stream)[0] for _ in range(3)] == ["progress"] * 3
    assert len(calls) == 2
    monkeypatch.setattr(routes, "_can_read_finished_request", lambda *args: DENIED)
    access._checked_at -= 30
    with pytest.raises(PermissionError):
        next(stream)


def test_attempt_is_rechecked_only_after_eof(request_files, monkeypatch):
    monkeypatch.setattr(routes, "STREAM_CHUNK_READ_MAX_BYTES", 128)
    _write_rows(request_files, 40)
    reads = []
    real = routes.RequestReplayReader._attempt

    def counted(self):
        reads.append(1)
        return real(self)

    monkeypatch.setattr(routes.RequestReplayReader, "_attempt", counted)
    _, stream = _stream(request_files, recheck_seconds=3600)
    kinds = [next(stream)[0] for _ in range(41)]
    assert kinds == ["heartbeat"] + ["progress"] * 40
    assert len(reads) == 1, "读满的连续页沿用建流时读到的尝试号"
    # 读到 EOF、未见终态：等过一个心跳后再读，这一页复核尝试号。尝试号变了照旧重置。
    assert next(stream)[0] == "heartbeat"
    _write_record(request_files, "attempt-b")
    _write_rows(request_files, 2, prefix="新尝试第")
    assert next(stream)[0] == "reset"
    assert len(reads) == 2
    frames = [next(stream) for _ in range(2)]
    assert [frame[2].split(":")[2] for frame in frames] == ["attempt-b", "attempt-b"]
    assert [frame[1]["event"]["text"] for frame in frames] == ["新尝试第0行", "新尝试第1行"]
    stream.close()


def _snapshot(**overrides):
    base = live._LiveSnapshot(generation=3, version=(), fresh=None, file_sources=(), guards=MappingProxyType({}),
                              covered=frozenset(), untrusted=frozenset(), checked_at=0.0)
    return replace(base, **overrides)


# LLM: 只用内存快照调用发布点，不读文件。守卫失败按路径分作用域后，“仍在失败”取同一作用域（主 YAML）换一个失败对象；
#   守卫路径间的翻转由 test_t4_r5_live_switch_review 覆盖。
# 函数用途: 锁定发布点只在内容或失败状态变化时递增撤销代次。
def test_publish_bumps_only_on_content_or_failure_change(tmp_path):
    source = live._FileConfigs(path=tmp_path / "agent.yaml", snapshot=_snapshot())
    start = auth_epoch()
    live._publish(source, _snapshot(checked_at=5.0))
    assert auth_epoch() == start, "只刷新检查时刻不递增"
    live._publish(source, _snapshot(generation=4))
    assert auth_epoch() == start + 1
    live._publish(source, _snapshot(generation=4, yaml_failure=OSError("broken")))
    assert auth_epoch() == start + 2, "失败出现：配置绑定的认证改为拒绝"
    live._publish(source, _snapshot(generation=4, yaml_failure=ValueError("still broken")))
    assert auth_epoch() == start + 2, "仍在失败，不重复递增"
    live._publish(source, _snapshot(generation=4))
    assert auth_epoch() == start + 3, "失败恢复"


def _write_yaml(path, text):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text, encoding="utf-8")
    os.replace(temporary, path)
    timestamp = time.time() - CACHE_TRUST_AGE_SECONDS - 1
    os.utime(path, (timestamp, timestamp))


def test_live_config_write_and_out_of_band_edit_bump_the_epoch(tmp_path, monkeypatch):
    home = tmp_path / "host"
    home.mkdir(mode=0o700)
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    path = tmp_path / "agent.yaml"
    _write_yaml(path, "auth_enabled: true\nmemory_hook_enabled: true\nstream_enabled: true\n")
    config = load_config(path)
    live.register_live_config(config)
    live.refresh_live_switches(config)
    start = auth_epoch()
    live.refresh_live_switches(config)
    assert auth_epoch() == start, "内容未变的重读不递增"
    report = changes.set_parameter("memory_hook_enabled", False, paths=changes.WritePaths(path),
                                   origin=changes.ChangeOrigin("model"))
    assert report["ok"], report
    assert auth_epoch() > start, "进程内写入同步发布即递增"
    middle = auth_epoch()
    # 带外编辑改一个非认证的热开关：代次递增不区分键（关掉多 owner 认证会被配置校验拒绝，不适合作带外样例）。
    _write_yaml(path, "auth_enabled: true\nmemory_hook_enabled: false\nstream_enabled: false\n")
    monkeypatch.setattr(live, "LIVE_CONFIG_MAX_STALENESS_SECONDS", 0.0)
    live.refresh_live_switches(config)
    assert config.stream_enabled is False, "带外编辑已被刷新器应用"
    assert auth_epoch() > middle, "带外编辑在刷新器重读时递增"


def test_credential_and_legacy_switch_changes_bump_the_epoch(monkeypatch):
    # 构造 AuthManager 会登记进程内认证流水线；换成本用例私有的事件，不把登记留给后续用例。
    monkeypatch.setattr(live, "_AUTH_PIPELINE_PRESENT", threading.Event())
    manager = AuthManager(admin_user_id="admin")
    middleware = AuthMiddleware(manager)
    start = auth_epoch()
    middleware.set_local_client_credential("token-a")
    assert auth_epoch() == start + 1
    middleware.set_local_client_credential("token-a")
    assert auth_epoch() == start + 1, "同值重设不递增"
    middleware.set_local_client_credential("")
    assert auth_epoch() == start + 2, "清空凭据是撤权"
    manager.auth_enabled = True
    assert auth_epoch() == start + 2
    manager.auth_enabled = False
    assert auth_epoch() == start + 3
    assert AuthManager(admin_user_id="admin", auth_enabled=False).auth_enabled is False
    assert auth_epoch() == start + 3, "构造不递增"
