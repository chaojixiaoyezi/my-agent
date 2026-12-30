"""命令树、网关登记和退出核销之间的真实进程交错。"""
from __future__ import annotations

import ctypes
import json
import os
import select
import signal
import subprocess
import sys
import time
from contextlib import closing, contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest

from agent_py_agent.agent.gateway_parts import daemon_metadata
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.subagents.process_control import terminate_pid_with_escalation
from agent_py_agent.agent.tooling import process_registry as registry
from agent_py_agent.cli.gateway_start_command import _write_gateway_start_files

pytestmark = pytest.mark.skipif(os.name != "posix", reason="使用独立进程组和管道控制子进程")


@pytest.fixture
def service(tmp_path, monkeypatch):
    paths = gateway_paths_from_root(tmp_path)
    monkeypatch.setenv("MY_AGENT_DAEMON_LOG_PATH", str(paths.log))
    return paths


def _register(service, pid):
    _write_gateway_start_files(service, pid=pid, command=["gateway", "run"], spawned_at=time.time())


def _token(pid):
    token = registry.capture_process_birth_token(pid)
    assert token
    return token


@contextmanager
def _worker(code="", group=0):
    # 每一级从同一管道读到 EOF 就退出，即使错误终止了启动者也能收回孙辈。
    script = f"import os,sys,signal,subprocess;signal.alarm(60);{code}sys.stdin.read()"
    with subprocess.Popen([sys.executable, "-u", "-c", script], process_group=group,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True) as child:
        try:
            yield child
        finally:
            child.stdin.close()
            child.wait(timeout=5)


def _spawn(script):
    return f"subprocess.Popen([sys.executable,'-u','-c',{script!r}],start_new_session=True);"


@pytest.mark.parametrize("target", ["launcher", "gateway"])
def test_signals_do_not_cross_gateway_descendants(service, target):
    task = "import os,sys,signal;signal.alarm(60);print(os.getppid(),os.getpid());sys.stdin.read()"
    gateway = "import subprocess,sys,signal;signal.alarm(60);" + _spawn(task) + "sys.stdin.read()"
    with _worker(_spawn(gateway)) as launcher:
        server, member = map(int, launcher.stdout.readline().split())
        _register(service, server)
        root = launcher.pid if target == "launcher" else server
        with patch.object(os, "kill", wraps=os.kill) as send, patch.object(os, "killpg", wraps=os.killpg) as groups:
            receipt = registry.terminate_process_tree(root, None, expected_birth_token=_token(root))
        assert not [(pid, sig) for (pid, sig), _ in send.call_args_list + groups.call_args_list
                    if sig and pid in {server, member}]
        assert receipt.confirmed == (target == "launcher")
        assert receipt.observed_processes == 1


def test_gateway_registering_before_escalation_preserves_term_receipt(service, monkeypatch):
    with _worker("signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready');") as child:
        assert child.stdout.readline().strip() == "ready"
        wait = registry._wait_process_snapshot_gone

        def register_at_wait(snapshot, proc, grace, terminated):
            _register(service, child.pid)
            return wait(snapshot, proc, grace, terminated)

        monkeypatch.setattr(registry, "_wait_process_snapshot_gone", register_at_wait)
        token = _token(child.pid)
        receipt = registry.terminate_process_tree(child.pid, None, expected_birth_token=token, grace_seconds=0)
        assert child.poll() is None
        assert receipt.method == "SIGTERM" and not receipt.confirmed
        assert receipt.unresolved_instances == ({"pid": child.pid, "birth_token": token},)


def test_live_protected_root_retains_reconcilable_identity(service):
    with _worker() as child:
        _register(service, child.pid)
        token = _token(child.pid)
        receipt = registry.terminate_process_tree(child.pid, None, expected_birth_token=token)
        assert child.poll() is None
        assert receipt.method == "protected_gateway" and not receipt.confirmed
        assert receipt.tree_observation_complete
        assert receipt.unresolved_instances == ({"pid": child.pid, "birth_token": token},)
        assert terminate_pid_with_escalation(child.pid, expected_birth_token=token)["status"] == "protected_gateway"


@pytest.mark.skipif(sys.platform != "darwin", reason="用 kqueue 观察未回收组长")
def test_orphan_group_reaps_only_ordinary_sibling(service):
    with _worker() as leader, _worker(group=leader.pid) as gateway, _worker(group=leader.pid) as orphan:
        _register(service, gateway.pid)
        with closing(select.kqueue()) as events:
            on_exit = select.kevent(leader.pid, filter=select.KQ_FILTER_PROC, flags=select.KQ_EV_ADD,
                                    fflags=select.KQ_NOTE_EXIT)
            events.control([on_exit], 0, 0)
            leader.stdin.close()
            assert events.control(None, 1, 5)
        assert registry.observe_owned_posix_root(leader) is True
        with patch.object(os, "killpg", wraps=os.killpg) as group:
            assert registry.settle_owned_posix_orphan_group(leader, time.monotonic() + 3) == (True, True)
        group.assert_not_called()
        assert orphan.wait(timeout=5) == -signal.SIGKILL and gateway.poll() is None


def test_new_gateway_subtree_on_second_snapshot_never_receives_kill(service, monkeypatch):
    task = "import os,sys,signal;signal.alarm(60);print(os.getppid(),os.getpid());sys.stdin.read()"
    gateway = "import subprocess,sys,signal;signal.alarm(60);" + _spawn(task) + "sys.stdin.read()"
    launcher = "signal.signal(signal.SIGTERM,signal.SIG_IGN);print('ready');sys.stdin.readline();" + _spawn(gateway)
    with _worker(launcher) as child:
        assert child.stdout.readline().strip() == "ready"
        wait = registry._wait_process_snapshot_gone
        protected = set()

        def register_after_term(snapshot, proc, grace, terminated):
            if not protected:
                child.stdin.write("start\n")
                child.stdin.flush()
                root, member = map(int, child.stdout.readline().split())
                _register(service, root)
                protected.update((root, member))
            return wait(snapshot, proc, grace, terminated)

        monkeypatch.setattr(registry, "_wait_process_snapshot_gone", register_after_term)
        with patch.object(os, "kill", wraps=os.kill) as send, patch.object(os, "killpg", wraps=os.killpg) as groups:
            receipt = registry.terminate_process_tree(child.pid, child, expected_birth_token=_token(child.pid),
                                                      grace_seconds=0)
        assert not [(pid, sig) for (pid, sig), _ in send.call_args_list + groups.call_args_list
                    if sig and pid in protected]
        assert receipt.confirmed and receipt.method == "SIGTERM->SIGKILL"
        assert receipt.observed_processes == 1 and child.returncode == -signal.SIGKILL


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin 旧登记为本地化时间")
@pytest.mark.parametrize("legacy", [False, True])
def test_gateway_start_from_different_timezone_never_authorizes_signal(service, legacy):
    with _worker() as child:
        zone = "UTC" if time.localtime().tm_gmtoff else "America/Los_Angeles"
        producer = """
import json,sys,time
from pathlib import Path
from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli.gateway_start_command import _write_gateway_start_files
paths = gateway_paths_from_root(Path(sys.argv[1]))
pid = int(sys.argv[2])
if sys.argv[3] == "old":
    record = dict(kind="my-agent-gateway", **build_process_identity(pid))
    paths.pid.write_text(json.dumps(record))
else:
    _write_gateway_start_files(paths, pid=pid, command=["gateway", "run"], spawned_at=time.time())
"""
        subprocess.run([sys.executable, "-c", producer, str(service.root), str(child.pid), "old" if legacy else "new"],
                       env={**os.environ, "TZ": zone}, check=True, timeout=30)
        token = registry.capture_owned_process_birth(child.pid)
        assert token.startswith("kernel:")
        receipt = registry.terminate_process_tree(child.pid, None, expected_birth_token=token)
        assert child.poll() is None
        assert not receipt.confirmed
        if legacy:
            assert receipt.method == "identity_unavailable"
        else:
            assert receipt.method == "protected_gateway"
            assert token == "kernel:" + json.loads(service.pid.read_bytes())["start_time"]


@pytest.mark.skipif(sys.platform != "darwin", reason="Darwin 内核出生观察")
def test_gateway_birth_reuses_libproc_binding_but_observes_new_instance():
    with _worker() as first, _worker() as second:
        observed = daemon_metadata._darwin_proc_birth_token(first.pid)
        assert observed
        for count in (1, 10):
            with patch.object(ctypes, "CDLL", wraps=ctypes.CDLL) as load:
                for _ in range(count):
                    current = daemon_metadata._darwin_proc_birth_token(second.pid)
                    assert current and current != observed
            assert load.call_count == 0


@pytest.mark.parametrize("relative", [True, False])
def test_no_daemon_log_uses_configured_gateway_workspace(tmp_path, monkeypatch, relative):
    home = Path(os.environ["MY_AGENT_HOME"])
    owner = home / "owners/local/main/workspace"
    workspace = (owner if relative else home) / "gateway-custom"
    workspace.mkdir(parents=True)
    config = tmp_path / "active.yaml"
    config.write_text(f"my_agent_home: {home}\ngateway_workspace: {workspace.name if relative else workspace}\n"
                      "gateway_port: 0\nmodel_backend: echo\n")
    linked_config = tmp_path / "current.yaml"
    linked_config.symlink_to(config)
    monkeypatch.setenv("MY_AGENT_CONFIG", str(linked_config))
    monkeypatch.delenv("MY_AGENT_DAEMON_LOG_PATH", raising=False)
    with _worker() as child:
        _register(gateway_paths_from_root(workspace), child.pid)
        receipt = registry.terminate_process_tree(child.pid, None, expected_birth_token=_token(child.pid))
        assert child.poll() is None
        assert not receipt.confirmed and receipt.method == "protected_gateway"


def test_one_step_reuses_directory_but_checks_new_gateway_each_time(tmp_path, monkeypatch):
    from agent_py_agent.agent import settings
    from agent_py_agent.agent.common.step_looks import one_step

    config = tmp_path / "test.yaml"
    monkeypatch.setenv("MY_AGENT_CONFIG", str(config))
    monkeypatch.delenv("MY_AGENT_DAEMON_LOG_PATH", raising=False)
    with _worker() as child:
        for count in (1, 10):
            root = tmp_path / str(count)
            root.mkdir()
            config.write_text(f"gateway_workspace: {root}\nmodel_backend: echo\n")
            with one_step(), patch.object(settings, "load_config", wraps=settings.load_config) as loaded:
                paths = gateway_paths_from_root(root)
                token = _token(child.pid)
                _register(paths, child.pid)
                for _ in range(count):
                    receipt = registry.terminate_process_tree(child.pid, None, expected_birth_token=token)
                    assert receipt.method == "protected_gateway"
                assert loaded.call_count == 1
                paths.pid.unlink()
                assert child.pid not in registry.gateway_signal_exclusions()[0]


@pytest.mark.parametrize("target", ["launcher", "gateway"])
def test_windows_dispatch_cannot_taskkill_registered_gateway(service, monkeypatch, target):
    script = "import os,signal,sys;signal.alarm(60);print(os.getpid());sys.stdin.read()"
    with _worker(_spawn(script)) as launcher:
        server = int(launcher.stdout.readline())
        _register(service, server)
        root = launcher.pid if target == "launcher" else server
        token = _token(root)
        monkeypatch.setattr(registry, "_IS_WINDOWS", True)
        run = registry.spawn_run
        sent = []

        def observe(argv, **kwargs):
            if argv[0] == "taskkill":
                sent.append(argv)
                return subprocess.CompletedProcess(argv, 0)
            return run(argv, **kwargs)

        monkeypatch.setattr(registry, "spawn_run", observe)
        receipt = registry.terminate_process_tree(root, None, expected_birth_token=token)
        assert not sent and not receipt.confirmed
        assert receipt.method == "protected_gateway"


def test_recheck_gateway_when_taskkill_fails(service, monkeypatch):
    with _worker() as child:
        token = _token(child.pid)
        monkeypatch.setattr(registry, "_IS_WINDOWS", True)

        def taskkill(argv, **kwargs):
            assert argv[:2] == ["taskkill", "/PID"]
            _register(service, child.pid)
            raise OSError("termination was not dispatched")

        monkeypatch.setattr(registry, "spawn_run", taskkill)
        with patch.object(child, "kill", wraps=child.kill) as direct:
            receipt = registry.terminate_process_tree(child.pid, child, expected_birth_token=token)
        direct.assert_not_called()
        assert child.poll() is None
        assert receipt.method == "protected_gateway" and not receipt.confirmed
        assert receipt.unresolved_instances == ({"pid": child.pid, "birth_token": token},)


def test_windows_gateway_reads_verified_creation_time_and_closes_handle(monkeypatch):
    from types import SimpleNamespace
    from unittest.mock import Mock

    from agent_py_agent.agent.common import heartbeat

    kernel = Mock()
    handle = 2**34 + 9
    kernel.OpenProcess.return_value = handle

    def times(h, created, exited, system, user):
        assert h.value == handle
        ctypes.cast(created, ctypes.POINTER(ctypes.c_uint64))[0] = 133000000000000000
        return True

    kernel.GetProcessTimes.side_effect = times
    monkeypatch.setattr(heartbeat, "_windows_process_api", lambda: kernel)
    monkeypatch.setattr(daemon_metadata, "sys", SimpleNamespace(platform="win32"))
    assert daemon_metadata._get_process_start_time(42) == 133000000000000000
    kernel.CloseHandle.assert_called_once_with(handle)
    kernel.GetProcessTimes.side_effect = None
    kernel.GetProcessTimes.return_value = False
    assert daemon_metadata._get_process_start_time(42) is None
    assert kernel.CloseHandle.call_count == 2
    kernel.OpenProcess.return_value = 0
    assert daemon_metadata._get_process_start_time(42) is None
    assert kernel.CloseHandle.call_count == 2


def test_windows_parent_observation_must_be_complete_but_does_not_block_other_trees(service, monkeypatch):
    from types import SimpleNamespace

    with _worker() as server, _worker() as unrelated:
        _register(service, server.pid)
        token = _token(unrelated.pid)
        rows = []
        sent = []

        def dispatch(argv, **kwargs):
            if argv[0] == "taskkill":
                sent.append(argv)
                return subprocess.CompletedProcess(argv, 0)
            assert argv[0] == "powershell.exe"
            return subprocess.CompletedProcess(argv, 0, stdout="".join(rows))

        monkeypatch.setattr(registry, "_IS_WINDOWS", True)
        monkeypatch.setattr(registry, "os", SimpleNamespace(**{**vars(os), "name": "nt"}))
        monkeypatch.setattr(registry, "spawn_run", dispatch)
        result = registry.terminate_process_tree(unrelated.pid, None, expected_birth_token=token)
        assert result.method == "identity_unavailable" and not sent
        rows.extend(f"{child.pid} {os.getpid()}\n" for child in (server, unrelated))
        result = registry.terminate_process_tree(unrelated.pid, None, expected_birth_token=token)
        assert result.method == "taskkill/T/F"
        assert sent == [["taskkill", "/PID", str(unrelated.pid), "/T", "/F"]]
