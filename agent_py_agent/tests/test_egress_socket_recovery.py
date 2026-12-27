"""同一台机器上的代理只收自己的孤儿目录。"""
import os
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.attempt import egress_broker as broker
from agent_py_agent.agent.common.cleanup_calendar import DAY_SECONDS
from agent_py_agent.agent.common.heartbeat import process_start_time

pytestmark = pytest.mark.skipif(os.name != 'posix', reason='仅 Unix socket 使用私有目录')


@pytest.fixture
def runtime(tmp_path, monkeypatch):
    # 仅在本测试的目录内建真实监听，短相对名避开系统的 Unix socket 地址长度限制。
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv('XDG_RUNTIME_DIR', '.')
    access = os.access
    monkeypatch.setattr(os, 'access', lambda path, mode: path != Path('/dev/shm') and access(path, mode))
    create = broker._default_socket_root
    monkeypatch.setattr(broker, '_default_socket_root', lambda: create().relative_to(tmp_path))
    return tmp_path


def _age(*paths):
    old = time.time() - DAY_SECONDS - 1
    for path in paths:
        os.utime(path, (old, old))


def test_hard_exit_and_two_live_brokers(runtime):
    source = """
import os
from pathlib import Path
from agent_py_agent.agent.attempt import egress_broker as broker
access = os.access
os.access = lambda path, mode: path != Path('/dev/shm') and access(path, mode)
os.chdir(os.environ['XDG_RUNTIME_DIR'])
print(broker._default_socket_root().name, flush=True)
os._exit(1)
"""
    child = subprocess.run([sys.executable, '-c', source], cwd=Path(__file__).resolve().parents[2],
                           env={**os.environ, 'XDG_RUNTIME_DIR': str(runtime)}, text=True, capture_output=True)
    assert child.returncode == 1 and child.stdout.strip(), child.stderr
    orphan = Path(child.stdout.strip())
    assert orphan.is_dir()
    first, second = broker.EgressBroker(), broker.EgressBroker()
    try:
        root = first._socket_directory()
        assert not orphan.exists()
        _age(*root.iterdir(), root)
        second._socket_directory()
        assert root.is_dir()
        policy = broker.NetworkEgressPolicy('public_only')
        routes = [item.route_for(policy, kind='uds') for item in (first, second)]
        for route in routes:
            with socket.socket(socket.AF_UNIX) as client:
                client.connect(route.socket_path)
    finally:
        first.close()
        second.close()


def test_reused_pid_and_foreign_owner(runtime, monkeypatch):
    root = broker._default_socket_root()
    token = process_start_time(os.getpid())
    assert token
    marker, = root.iterdir()
    assert str(os.getpid()) in marker.name and token in marker.name
    marker.rename(root / marker.name.replace(token, '1'))
    with monkeypatch.context() as patch:
        patch.setattr(os, 'geteuid', lambda: root.stat().st_uid + 1)
        broker._default_socket_root()
        assert root.is_dir()
    broker._default_socket_root()
    assert not root.exists()


def test_dead_local_pid_does_not_outweigh_a_listening_socket(runtime):
    root = broker._default_socket_root()
    marker, = root.iterdir()
    marker.rename(root / '.holder-2147483647-1')
    assert not broker.holder_is_alive(2147483647, '1')
    for name in ('closed', 'listening'):
        (root / name).mkdir()
    with socket.socket(socket.AF_UNIX) as stale:
        stale.bind(str(root / 'closed' / 'egress.sock'))
    path = root / 'listening' / 'egress.sock'
    with socket.socket(socket.AF_UNIX) as listener:
        listener.bind(str(path))
        listener.listen()
        listener.settimeout(5)
        broker._default_socket_root()
        assert path.is_socket()
        with listener.accept()[0] as probe:
            assert probe.recv(1) == b''
        with socket.socket(socket.AF_UNIX) as client:
            client.connect(str(path))
            with listener.accept()[0] as peer:
                peer.sendall(b'ok')
                assert client.recv(2) == b'ok'
    broker._default_socket_root()
    assert not root.exists()


def test_legacy_checks_every_socket_and_change_without_following_links(runtime):
    def legacy(name):
        root = Path('my-agent-egress-' + name)
        root.mkdir(mode=0o700)
        return root

    stale, live, recent, linked, empty = map(legacy, ('stale', 'live', 'recent', 'linked', 'empty'))
    target = Path('kept')
    target.mkdir()
    alias = Path('my-agent-egress-alias')
    alias.symlink_to(target)
    (linked / 'route').symlink_to(target.absolute())
    (recent / 'route').mkdir()
    with socket.socket(socket.AF_UNIX) as sock:
        sock.bind(str(recent / 'route' / 'egress.sock'))
    _age(target, linked, recent / 'route', recent, empty)
    with socket.socket(socket.AF_UNIX) as listener:
        for root in (stale, live):
            route = root / 'route'
            route.mkdir()
            path = route / 'egress.sock'
            if root == live:
                listener.bind(str(path))
                listener.listen()
            else:
                with socket.socket(socket.AF_UNIX) as sock:
                    sock.bind(str(path))
            _age(path, route, root)
        broker._default_socket_root()
        assert not stale.exists() and not empty.exists()
        assert all(item.is_dir() for item in (live, recent, linked, alias, target))
        assert alias.is_symlink() and (linked / 'route').is_symlink()
    _age(recent / 'route' / 'egress.sock')
    broker._default_socket_root()
    assert not live.exists() and not recent.exists()


def test_runtime_directory_reached_through_a_link(tmp_path, monkeypatch):
    # 旧系统的 /dev/shm 是指向 /run/shm 的链接，联网工具仍须可用，孤儿目录也照样收走。
    real = tmp_path / 'run-shm'
    real.mkdir()
    (tmp_path / 'shm').symlink_to(real)
    monkeypatch.setenv('XDG_RUNTIME_DIR', str(tmp_path / 'shm'))
    access = os.access
    monkeypatch.setattr(os, 'access', lambda path, mode: path != Path('/dev/shm') and access(path, mode))
    orphan = real / 'my-agent-egress-orphan'
    orphan.mkdir(mode=0o700)
    (orphan / '.holder-2147483646-1.5').touch()
    root = broker._default_socket_root()
    assert root.is_dir() and root.parent == tmp_path / 'shm'
    assert not orphan.exists()
