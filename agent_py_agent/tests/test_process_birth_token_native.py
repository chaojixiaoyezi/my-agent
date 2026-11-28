"""在 Darwin 上用当前测试进程和本测试创建的子进程验证出生身份。"""

import locale
import os
import select
import subprocess
import sys
import threading
import time
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import multiprocess_native_host_observation as native
from agent_py_agent.agent.tooling import process_registry as registry

pytestmark = pytest.mark.skipif(sys.platform != "darwin", reason="需要 Darwin 原生进程身份")


@pytest.fixture(autouse=True)
def isolated_birth_cache(monkeypatch):
    monkeypatch.setattr(registry, "_PID_BIRTH_TOKEN_CACHE", OrderedDict())
    monkeypatch.setattr(registry, "_PID_BIRTH_TOKEN_FLIGHTS", {})


def _legacy_ps_token(pid):
    completed = subprocess.run(
        ["ps", "-o", "lstart=", "-p", str(pid)],
        stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=5, check=True,
        env={**os.environ, "LC_ALL": "C"},
    )
    assert completed.stdout.strip()
    return "host:" + completed.stdout.strip()


def _reject_ps(*args, **kwargs):
    pytest.fail("取得有效内核出生身份后不应为格式转换启动 ps")


@pytest.mark.parametrize("tz", ["UTC", "Asia/Shanghai"])
def test_native_birth_matches_ps_for_self_live_child_and_zombie(monkeypatch, tz):
    # 环境变量可以和进程正在使用的 C 时间 locale 不同。
    original_locale = locale.setlocale(locale.LC_TIME)
    try:
        with monkeypatch.context() as patch:
            patch.setenv("LANG", "zh_CN.UTF-8")
            patch.setenv("LC_ALL", "zh_CN.UTF-8")
            patch.setenv("TZ", tz)
            time.tzset()
            patch.setattr(registry, "_read_host_birth_token", _reject_ps)
            assert locale.setlocale(locale.LC_TIME) == original_locale == "C"

            own_pid = os.getpid()
            own_birth = native.process_birth(own_pid)
            assert own_birth
            assert registry.capture_process_birth_token(own_pid) == f"{_legacy_ps_token(own_pid)}#kb={own_birth}"

            with subprocess.Popen(
                [sys.executable, "-I", "-c", "import sys; sys.stdin.buffer.read()"],
                stdin=subprocess.PIPE, start_new_session=True,
            ) as child, closing(select.kqueue()) as queue:
                birth = native.process_birth(child.pid)
                assert birth
                token = f"{_legacy_ps_token(child.pid)}#kb={birth}"
                assert registry.capture_process_birth_token(child.pid) == token

                # 先订阅退出，再释放子进程。NOTE_EXIT 不回收僵尸。
                event = select.kevent(
                    child.pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                    fflags=select.KQ_NOTE_EXIT,
                )
                queue.control([event], 0, 0)
                child.stdin.close()
                observed = queue.control(None, 1, 5)
                assert len(observed) == 1 and observed[0].fflags & select.KQ_NOTE_EXIT
                assert registry._darwin_zombie_kernel_identity(child.pid) == (child.pid, birth)

                # 强制僵尸路径重新投影，避免活进程的缓存掩盖回退。
                registry._PID_BIRTH_TOKEN_CACHE.clear()
                assert registry._darwin_zombie_root_info(child.pid) == (child.pid, token)
                registry._PID_BIRTH_TOKEN_CACHE.clear()
                assert registry.capture_process_birth_token(child.pid) == token
                assert token == f"{_legacy_ps_token(child.pid)}#kb={birth}"
                assert child.wait(timeout=5) == 0
    finally:
        time.tzset()


def test_concurrent_native_birth_misses_project_once(monkeypatch):
    pid = os.getpid()
    birth = native.process_birth(pid)
    assert birth
    token = f"{_legacy_ps_token(pid)}#kb={birth}"
    entered = threading.Event()
    follower_waiting = threading.Event()
    release = threading.Event()
    original = native.store_birth
    projections = []

    def project(value):
        projections.append(value)
        entered.set()
        assert release.wait(timeout=5)
        return original(value)

    monkeypatch.setattr(native, "store_birth", project)
    monkeypatch.setattr(registry, "_read_host_birth_token", _reject_ps)
    with ThreadPoolExecutor(max_workers=2) as pool:
        leader = pool.submit(registry.capture_process_birth_token, pid)
        try:
            assert entered.wait(timeout=5), "未进入原生投影"
            with registry._LEGACY_BIRTH_CACHE_LOCK:
                flight = registry._PID_BIRTH_TOKEN_FLIGHTS[(pid, birth)]
                original_wait = flight.wait

                def wait_for_leader(*args, **kwargs):
                    follower_waiting.set()
                    return original_wait(*args, **kwargs)

                monkeypatch.setattr(flight, "wait", wait_for_leader)
            follower = pool.submit(registry.capture_process_birth_token, pid)
            assert follower_waiting.wait(timeout=5), "跟随线程未等待同一键"
        finally:
            release.set()
        assert leader.result(timeout=5) == follower.result(timeout=5) == token
    assert projections == [birth]
    assert not registry._PID_BIRTH_TOKEN_FLIGHTS


@pytest.mark.parametrize("raises", [False, True])
def test_unavailable_projection_falls_back_to_ps(monkeypatch, raises):
    pid = os.getpid()
    birth = native.process_birth(pid)
    assert birth
    expected = f"{_legacy_ps_token(pid)}#kb={birth}"
    projections = []

    def project(value):
        projections.append(value)
        if raises:
            raise OSError("无法格式化出生时间")
        return ""

    monkeypatch.setattr(native, "store_birth", project)
    assert registry.capture_process_birth_token(pid) == expected
    assert projections == [birth]


def test_legacy_ps_token_matches_native_identity(monkeypatch):
    pid = os.getpid()
    legacy = _legacy_ps_token(pid)
    monkeypatch.setattr(registry, "_read_host_birth_token", _reject_ps)
    token = registry.capture_process_birth_token(pid)
    assert token.startswith(legacy + "#kb=")
    assert registry._birth_tokens_match(legacy, token)
    assert registry._birth_token_matches(pid, legacy)


@pytest.mark.parametrize("reused", [False, True])
def test_native_birth_revalidation_never_caches_unconfirmed_identity(monkeypatch, reused):
    pid = os.getpid()
    birth = native.process_birth(pid)
    assert birth
    seconds, micros = birth.split(":")
    different_birth = f"{seconds}:{(int(micros) + 1) % 1_000_000:06d}"
    answers = iter([birth, different_birth if reused else None])
    monkeypatch.setattr(registry, "_observed_kernel_birth", lambda _: next(answers))
    monkeypatch.setattr(registry, "_read_host_birth_token", _reject_ps)
    expected = "" if reused else f"{_legacy_ps_token(pid)}#kb={birth}"
    assert registry.capture_process_birth_token(pid) == expected
    assert not registry._PID_BIRTH_TOKEN_CACHE
    assert not registry._PID_BIRTH_TOKEN_FLIGHTS
