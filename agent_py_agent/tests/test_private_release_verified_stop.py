"""只用合成发行、进程表和 pidfd；不启动安装器、服务或进程，不发送真实信号。"""

from __future__ import annotations

import errno
import json
import os
import select
import signal
import subprocess
import time
from contextlib import nullcontext
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import gateway_parts
from agent_py_agent.agent.common import nofollow_fs, process_identity
from agent_py_agent.agent.gateway_parts import daemon_control, daemon_metadata
from scripts.private_release import installer


class _Clock:
    CLOCK_BOOTTIME = 1

    def __init__(self):
        self.elapsed = 0
        self.on_sleep = lambda: None

    def monotonic(self):
        return self.elapsed

    def time_ns(self):
        return time.time_ns()

    def time(self):
        return self.time_ns() / 10**9

    def clock_gettime_ns(self, clock):
        assert clock == self.CLOCK_BOOTTIME
        return int((1000 + self.elapsed) * 10**9)

    def sleep(self, delay):
        assert 0 < delay <= 20
        self.elapsed += delay
        assert self.elapsed < 100
        self.on_sleep()


class _Poll:
    def __init__(self, case):
        self.case = case

    def register(self, fd, mask):
        assert mask == select.POLLIN and fd in self.case.handles
        self.fd = fd

    def poll(self, milliseconds):
        assert 0 <= milliseconds <= 10_000
        handle = self.case.handles[self.fd]
        if handle not in self.case.ended and milliseconds:
            self.case.clock.sleep(milliseconds / 1000)
        return [(self.fd, select.POLLIN)] if handle in self.case.ended else []


class _Services:
    def __init__(self, prefix):
        self.prefix = prefix
        self.root = prefix / 'service'
        self.root.mkdir()
        self.exe = prefix / 'releases' / 'test' / 'runtime' / 'bin' / 'python3'
        self.exe.parent.mkdir(parents=True)
        self.exe.touch()
        (prefix / 'current').symlink_to('releases/test', target_is_directory=True)
        (prefix / 'current/release.json').write_text('{}')
        self.paths = SimpleNamespace(root=self.root, pid=self.root / 'gateway.pid',
                                     adapter_pid=self.root / 'adapter.pid', supervisor_pid=self.root / 'supervisor.pid',
                                     stop_request=self.root / 'stop.request')
        self.uid = self.root.stat().st_uid
        self.clock = _Clock()
        self.kernel, self.handles = {}, {}
        self.ended, self.zombies, self.unknown = set(), set(), set()
        self.commands, self.sent, self.opened = [], [], []
        self.systemd = False
        self.stop_code, self.start_code = None, 0
        self.stop_codes = {}
        self.summary = ''
        self.on_stop = lambda: None
        self.on_start = lambda: None
        self.on_term = self.exit

    def spawn_fake(self, pid, birth, *, executable=None):
        self.kernel[pid] = (self.uid, str(executable or self.exe), str(birth), 0)

    def register(self, role, pid, birth=50000):
        self.spawn_fake(pid, birth)
        record = {'kind': 'my-agent-supervisor' if role == 'supervisor' else 'my-agent-gateway',
                  'pid': pid, 'host_id': 'test-host', 'start_time': birth}
        if role == 'gateway':
            record['argv'] = ['agent', 'gateway', 'run']
        if role == 'adapter':
            state = {'kind': 'my-agent-adapter', 'pid': pid, 'start_time': birth,
                     'state': 'running', 'channels': [{'name': 'feishu'}]}
            (self.root / 'adapter_state.json').write_text(json.dumps(state))
        path = self.root / f'{role}.pid'
        path.write_text(json.dumps(record))
        return path

    def alive(self, pid):
        return pid in self.kernel and (pid, self.kernel[pid]) not in self.ended

    def birth(self, pid, _registered):
        return int(self.kernel[pid][2]) if self.alive(pid) else None

    def probe(self, pid, sig):
        assert sig == 0
        if not self.alive(pid):
            raise ProcessLookupError(errno.ESRCH, 'synthetic process absent')

    def kernel_identity(self, pid):
        return self.kernel[pid] if self.alive(pid) and pid not in self.zombies else None

    def live(self, identity):
        pid = identity['pid']
        if pid in self.unknown or identity['host_id'] != 'test-host':
            return None
        return self.kernel_identity(pid) is not None and self.birth(pid, None) == identity['start_time']

    def exit(self, pid):
        self.ended.add((pid, self.kernel[pid]))

    def open_pidfd(self, pid):
        assert self.kernel_identity(pid) is not None
        fd = len(self.opened) + 200
        self.opened.append(pid)
        self.handles[fd] = pid, self.kernel[pid]
        return fd

    def send(self, fd, sig):
        pid, bound = self.handles[fd]
        assert self.kernel_identity(pid) == bound
        self.sent.append((pid, sig, self.clock.monotonic(), fd))
        if sig == signal.SIGTERM:
            self.on_term(pid)
        else:
            assert sig == signal.SIGKILL
            self.exit(pid)

    def run(self, command, **kwargs):
        assert command[0] == str(self.prefix / 'bin/my-agent-preview')
        operation = ' '.join(command[1:3])
        self.commands.append(operation)
        if command[2] in ('stop', 'supervisor-stop'):
            assert kwargs['timeout'] == 15
            self.on_stop()
            code = self.stop_codes.get(operation, self.stop_code)
            if code is None:
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return subprocess.CompletedProcess(command, code)
        if command[2] == 'supervisor-start':
            self.on_start()
            return subprocess.CompletedProcess(command, self.start_code)
        return subprocess.CompletedProcess(command, 0)


_CLEANUP = installer.cleanup_orphan_background_processes


@pytest.fixture
def svc(tmp_path, monkeypatch):
    case = _Services(tmp_path)
    monkeypatch.setattr(installer, '_update_service_paths', lambda _: case.paths)
    monkeypatch.setattr(installer, '_supervisor_unit_state', lambda _: (case.systemd, 'test.service'))
    monkeypatch.setattr(installer, '_control_supervisor_unit', lambda action, _: case.commands.append('unit ' + action))
    monkeypatch.setattr(installer, '_update_blocking_sessions', lambda _: case.summary)

    def cleanup(prefix, **_):
        assert prefix == case.prefix
        case.commands.append('cleanup')

    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', cleanup)
    monkeypatch.setattr(installer, '_process_identity', case.kernel_identity)
    case.argv = [b'python3', b'-m', b'agent_py_agent']
    monkeypatch.setattr(installer, '_process_parent_tty', lambda pid: (1, case.kernel_identity(pid)[3]), raising=False)
    monkeypatch.setattr(installer, '_process_argv', lambda pid: case.argv, raising=False)
    monkeypatch.setattr(installer, '_open_pidfd', case.open_pidfd)
    monkeypatch.setattr(installer, '_send_pidfd_signal', case.send)
    monkeypatch.setattr(installer, 'time', case.clock)
    monkeypatch.setattr(installer, 'select', SimpleNamespace(poll=lambda: _Poll(case), POLLIN=select.POLLIN, POLLHUP=select.POLLHUP),
                        raising=False)
    monkeypatch.setattr(installer, 'sys', SimpleNamespace(platform='linux'))
    monkeypatch.setattr(installer, 'os', SimpleNamespace(getpid=lambda: 811, getppid=lambda: 810,
                        getuid=lambda: case.uid, geteuid=lambda: case.uid, close=case.handles.pop, replace=os.replace,
                        sysconf=lambda _: 100, path=os.path))
    monkeypatch.setattr(installer, 'subprocess', SimpleNamespace(run=case.run, TimeoutExpired=subprocess.TimeoutExpired,
                        SubprocessError=subprocess.SubprocessError))
    monkeypatch.setattr(gateway_parts, 'is_pid_alive', case.alive)
    monkeypatch.setattr(daemon_control, '_is_pid_alive', case.alive)
    monkeypatch.setattr(daemon_control, 'process_host_id', lambda: 'test-host')
    monkeypatch.setattr(daemon_control, '_process_start_observation', case.birth)
    monkeypatch.setattr(daemon_control, 'os', SimpleNamespace(name='posix', kill=case.probe))
    monkeypatch.setattr(daemon_control, '_flocked_sidecar', lambda _: nullcontext())
    monkeypatch.setattr(daemon_control, 'linux_process_exited', case.zombies.__contains__)
    monkeypatch.setattr(daemon_metadata, 'process_identity_is_live', case.live)
    monkeypatch.setattr(process_identity, 'linux_process_exited', case.zombies.__contains__)
    yield case
    assert not case.handles


def _use_fake_orphan_discovery(svc, monkeypatch):
    """Run the real legacy selector with no process-table access or actual signal."""
    def details(pid):
        identity = svc.kernel_identity(pid)
        return None if identity is None else {'pid': pid, 'ppid': 1, 'tty_nr': identity[3],
                                              'interactive': identity[3] != 0, 'cmdline': 'synthetic'}

    def inspect(prefix):
        assert prefix == svc.prefix
        return [row for pid in svc.kernel if (row := details(pid)) is not None]

    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', _CLEANUP)
    monkeypatch.setattr(installer, 'inspect_active_processes', inspect)
    monkeypatch.setattr(installer, '_process_details', details)
    monkeypatch.setattr(installer, '_installer_ancestors', lambda: {810, 811})
    monkeypatch.setattr(installer, '_wrapper_identity', lambda *_: None)
    monkeypatch.setattr(installer, '_sleeping_wrapper_targets', lambda *_: {})


def test_adapter_timeout_stops_original_and_restores_channel(svc):
    svc.register('adapter', 701)
    state = installer.update_services(svc.prefix)
    assert state == (False, True, 'feishu')
    assert [(pid, sig) for pid, sig, *_ in svc.sent] == [(701, signal.SIGTERM)]
    assert not svc.paths.adapter_pid.exists()
    assert installer.update_services(svc.prefix, restore=state) == state
    assert svc.commands == ['adapter stop', 'gateway stop', 'cleanup', 'adapter start']


def test_adapter_ignores_term_kill_reuses_bound_handle_only_after_deadline(svc):
    svc.register('adapter', 701)
    svc.on_term = lambda _: None
    assert installer.update_services(svc.prefix) == (False, True, 'feishu')
    term, kill = svc.sent
    assert term[:2] == (701, signal.SIGTERM) and kill[:2] == (701, signal.SIGKILL)
    assert term[3] == kill[3] and kill[2] - term[2] == pytest.approx(10)


def test_failed_commands_stop_watchdog_before_adapter_and_gateway(svc):
    svc.systemd, svc.stop_code = True, 2
    for index, role in enumerate(('supervisor', 'adapter', 'gateway')):
        svc.register(role, 701 + index)
    assert installer.update_services(svc.prefix) == (True, True, 'feishu', True, True, 'test.service')
    assert svc.commands == ['unit stop', 'gateway supervisor-stop', 'adapter stop', 'gateway stop', 'cleanup']
    assert [(pid, sig) for pid, sig, *_ in svc.sent] == [(pid, signal.SIGTERM) for pid in (701, 702, 703)]


@pytest.mark.parametrize('reason', ['state_birth', 'state_kind', 'state_pid', 'other_kind',
                                    'unknown', 'outside_release', 'no_handle'])
def test_unverified_adapter_runs_old_stop_and_keeps_its_legacy_result(svc, reason, monkeypatch):
    path = svc.register('adapter', 701)
    state = svc.root / 'adapter_state.json'
    if reason.startswith('state_'):
        field, bad = {'state_birth': ('start_time', 50001), 'state_kind': ('kind', 'other'),
                      'state_pid': ('pid', 702)}[reason]
        state.write_text(json.dumps({**json.loads(state.read_text()), field: bad}))
    elif reason == 'other_kind':
        path.write_text(json.dumps({**json.loads(path.read_text()), 'kind': 'other'}))
    elif reason == 'unknown':
        svc.unknown.add(701)
    elif reason == 'outside_release':
        svc.spawn_fake(701, 50000, executable=svc.prefix / 'other' / 'python')
    else:
        def unsupported(_):
            raise ValueError('pidfd unavailable')

        monkeypatch.setattr(installer, '_open_pidfd', unsupported)
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop.*遗留进程清理后仍在运行'):
        installer.update_services(svc.prefix)
    assert not svc.sent and svc.commands == ['adapter stop', 'gateway stop', 'cleanup', 'adapter start']
    assert path.exists() and not (svc.root / 'maintenance_lock.json').exists()


def test_old_success_is_not_refused_if_the_advisory_handle_close_fails(svc, monkeypatch):
    svc.stop_code = 0
    svc.register('gateway', 701)
    svc.on_stop = lambda: svc.exit(701)

    def close(descriptor):
        svc.handles.pop(descriptor)
        raise OSError('synthetic close error')

    monkeypatch.setattr(installer.os, 'close', close)
    assert installer.update_services(svc.prefix) == (True, False, 'all')
    assert svc.commands == ['gateway stop', 'cleanup'] and not svc.sent


def test_non_linux_stop_neither_reads_for_fallback_nor_uses_linux_zombie_probe(svc, monkeypatch):
    svc.register('gateway', 701)
    svc.stop_code = 0

    def invalid(*args, **kwargs):
        pytest.fail('non-Linux must not perform a Linux-only observation')

    monkeypatch.setattr(installer, 'sys', SimpleNamespace(platform='darwin'))
    monkeypatch.setattr(nofollow_fs, 'read_bytes_snapshot_beneath', invalid)
    monkeypatch.setattr(process_identity, 'linux_process_exited', invalid)
    assert installer.update_services(svc.prefix) == (True, False, 'all')
    assert svc.commands == ['gateway stop', 'cleanup'] and not svc.opened and not svc.sent


def test_unverified_live_reaches_its_successful_old_stop(svc):
    svc.stop_code = 0
    svc.register('gateway', 701)
    svc.spawn_fake(701, 50000, executable=svc.prefix / 'outside-release')
    svc.on_stop = lambda: svc.exit(701)
    assert installer.update_services(svc.prefix) == (True, False, 'all')
    assert svc.commands == ['gateway stop', 'cleanup'] and not svc.opened and not svc.sent


def test_stale_record_for_unrelated_live_process_does_not_block_update(svc, monkeypatch):
    path = svc.register('gateway', 701)
    svc.spawn_fake(701, 50001, executable=svc.prefix / 'unrelated-program')
    _use_fake_orphan_discovery(svc, monkeypatch)
    assert installer.update_services(svc.prefix) == (False, False, 'all')
    assert svc.alive(701) and not path.exists() and not svc.opened and not svc.sent
    assert svc.commands == ['gateway stop']


@pytest.mark.parametrize('platform', ['linux', 'darwin'])
@pytest.mark.parametrize('stop_code', [2, None], ids=['nonzero', 'timeout'])
@pytest.mark.parametrize('exits_after_cleanup', [False, True])
def test_legacy_gateway_failure_decides_after_cleanup(svc, monkeypatch, capsys, platform,
                                                      stop_code, exits_after_cleanup):
    svc.register('gateway', 701)
    svc.spawn_fake(701, 50000, executable=svc.prefix / 'outside-release')
    svc.stop_code = stop_code
    svc.paths.stop_request.write_text('{}')
    monkeypatch.setattr(installer, 'sys', SimpleNamespace(platform=platform))

    def cleanup(prefix):
        assert prefix == svc.prefix and svc.commands == ['gateway stop']
        svc.commands.append('cleanup')
        if exits_after_cleanup:
            svc.exit(701)

    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', cleanup)
    if exits_after_cleanup:
        assert installer.update_services(svc.prefix) == (True, False, 'all')
        assert '已确认原进程已退出，继续离线更新' in capsys.readouterr().out
        assert svc.commands == ['gateway stop', 'cleanup']
        assert not svc.paths.pid.exists() and not svc.paths.stop_request.exists()
        assert (svc.root / 'maintenance_lock.json').is_file()
    else:
        with pytest.raises(ValueError, match='原实例服务控制未完成：gateway stop.*遗留进程清理后仍在运行') as error:
            installer.update_services(svc.prefix)
        assert ('15 秒未返回' if stop_code is None else '退出码 2') in str(error.value)
        assert svc.commands == ['gateway stop', 'cleanup', 'gateway start']
        assert svc.paths.pid.exists() and svc.paths.stop_request.exists()
        assert not (svc.root / 'maintenance_lock.json').exists()
    assert not svc.sent and not svc.opened


@pytest.mark.parametrize('exits_after_cleanup', [False, True])
def test_legacy_gateway_failure_retains_background_summary(svc, monkeypatch, capsys, exits_after_cleanup):
    svc.register('gateway', 701)
    svc.unknown.add(701)
    svc.stop_code = 2
    svc.summary = '；仍未结束的后台会话 2 个：synthetic-local、synthetic-feishu'

    def cleanup(prefix):
        assert prefix == svc.prefix
        if exits_after_cleanup:
            svc.exit(701)

    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', cleanup)
    if exits_after_cleanup:
        installer.update_services(svc.prefix)
        result = capsys.readouterr().out
        assert '已确认原进程已退出，继续离线更新' in result
    else:
        with pytest.raises(ValueError, match='遗留进程清理后仍在运行') as error:
            installer.update_services(svc.prefix)
        result = str(error.value)
    assert svc.summary in result and not svc.sent


@pytest.mark.parametrize('verified', [False, True])
def test_adapter_grace_exit_keeps_old_quiet_success(svc, capsys, verified):
    path = svc.register('adapter', 701)
    request = svc.root / 'adapter_stop.request'
    request.write_text('{}')
    if not verified:
        svc.unknown.add(701)
    svc.stop_codes = {'gateway stop': 0}
    svc.clock.on_sleep = lambda: svc.exit(701) if svc.clock.elapsed >= 0.4 else None
    assert installer.update_services(svc.prefix) == (False, True, 'feishu')
    assert svc.commands == ['adapter stop', 'gateway stop', 'cleanup'] and not svc.sent
    assert 0.4 <= svc.clock.elapsed <= 2
    assert not path.exists() and not request.exists()
    assert '旧版停止命令未正常完成' not in capsys.readouterr().out


def test_borrowers_never_receive_old_stop_or_restart(svc, monkeypatch):
    for pid, role in enumerate(('adapter', 'gateway', 'supervisor'), 701):
        svc.register(role, pid)
    svc.argv, svc.stop_code, svc.systemd = [bytes(svc.exe)], 0, True
    monkeypatch.setattr(installer, '_feishu_configured', lambda _: True)
    monkeypatch.setattr(installer, '_installed_supervisor_unit', lambda *_: 'test.service')
    original = installer.update_services(svc.prefix)
    installer.update_services(svc.prefix, restore=installer.CompletedUpdateRestore(original))
    assert svc.commands == ['cleanup'] and not svc.sent and not any(original[:2])


@pytest.mark.parametrize('change', ['unknown', 'reused', 'missing', 'rewritten', 'changed_state', 'exec', 'tty', 'stat'])
def test_no_kill_without_an_unchanged_live_registration_and_no_exit_from_a_missing_file(svc, change, monkeypatch):
    path = svc.register('adapter', 701)

    def mutate(pid):
        if change == 'unknown':
            svc.unknown.add(pid)
        elif change == 'reused':
            svc.register('adapter', pid, 50001)
        elif change in ('exec', 'tty', 'stat'):
            svc.argv = [str(svc.exe).encode()]
            monkeypatch.setattr(installer, '_process_parent_tty', lambda _: {'tty': (1, 42), 'exec': (1, 0)}.get(change))
        elif change == 'missing':
            path.unlink()
        elif change == 'rewritten':
            path.unlink()
            svc.register('adapter', pid)
        else:
            (svc.root / 'adapter_state.json').write_text('{}')

    svc.on_term = mutate
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop.*遗留进程清理后仍在运行'):
        installer.update_services(svc.prefix)
    assert [sig for _, sig, *_ in svc.sent] == [signal.SIGTERM]
    assert 'cleanup' not in svc.commands


@pytest.mark.parametrize('role', ['gateway', 'adapter'])
def test_zombie_cannot_block_or_be_restored(svc, role):
    path = svc.register(role, 701)
    svc.zombies.add(701)
    assert installer.update_services(svc.prefix) == (False, False, 'all')
    assert not path.exists() and not svc.sent


def test_unverified_supervisor_stop_keeps_old_optional_stop_semantics(svc, capsys):
    svc.register('supervisor', 701)
    svc.unknown.add(701)
    svc.stop_codes = {'gateway stop': 0}
    assert installer.update_services(svc.prefix) == (False, False, 'all', True, False, 'test.service')
    assert not svc.sent and svc.commands == ['gateway supervisor-stop', 'gateway stop', 'cleanup']
    assert 'Supervisor停止命令未成功，继续原服务停止与遗留进程核验' in capsys.readouterr().out


def test_descriptor_exit_survives_unlink_but_not_a_live_replacement(svc):
    path = svc.register('adapter', 701)

    def replace(pid):
        svc.exit(pid)
        path.unlink()
        svc.register('adapter', 702)

    svc.on_term = replace
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert [item[0] for item in svc.sent] == [701]
    assert json.loads(path.read_text())['pid'] == 702 and svc.alive(702)


def test_removed_record_requires_a_readable_descriptor(svc):
    path = svc.register('adapter', 701)

    def shutdown(pid):
        path.unlink()
        svc.exit(pid)

    svc.on_term = shutdown
    assert installer.update_services(svc.prefix) == (False, True, 'feishu')
    assert [sig for _, sig, *_ in svc.sent] == [signal.SIGTERM]


def test_unit_may_already_have_stopped_the_bound_watchdog(svc, monkeypatch):
    svc.systemd = True
    path = svc.register('supervisor', 701)

    def control(action, _):
        svc.commands.append('unit ' + action)
        svc.exit(701)
        path.unlink()

    monkeypatch.setattr(installer, '_control_supervisor_unit', control)
    state = installer.update_services(svc.prefix)
    assert state[3:5] == (True, True)
    assert svc.commands == ['unit stop', 'gateway supervisor-stop', 'gateway stop', 'cleanup']
    assert not svc.sent


def test_new_watchdog_is_not_a_fallback_target_after_unit_stop(svc, monkeypatch):
    svc.systemd = True
    svc.register('supervisor', 701)

    def control(action, _):
        svc.commands.append('unit ' + action)
        if action == 'stop':
            svc.exit(701)
            svc.register('supervisor', 702)

    monkeypatch.setattr(installer, '_control_supervisor_unit', control)
    with pytest.raises(ValueError, match='原实例服务控制未完成：gateway supervisor-stop'):
        installer.update_services(svc.prefix)
    assert 'gateway supervisor-stop' in svc.commands and svc.alive(702) and not svc.sent


@pytest.mark.parametrize('phase', ['unit', 'cli', 'initially_absent'])
def test_new_observation_does_not_gate_a_successful_legacy_command(svc, monkeypatch, phase):
    svc.stop_code, svc.systemd = 0, phase == 'unit'
    if phase != 'initially_absent':
        svc.register('gateway', 701)
    lock = installer._maintenance_lock

    def changed(root, *, remove=False):
        lock(root, remove=remove)
        if not remove:
            svc.register('gateway', 702)

    monkeypatch.setattr(installer, '_maintenance_lock', changed)
    installer.update_services(svc.prefix)
    assert ('unit stop' in svc.commands) == svc.systemd
    assert svc.commands[-2:] == ['gateway stop', 'cleanup']
    assert not svc.sent


@pytest.mark.parametrize('event', [select.POLLERR, select.POLLNVAL, select.POLLHUP, select.POLLIN | select.POLLERR])
def test_invalid_poll_event_neither_confirms_exit_nor_permits_escalation(svc, event, monkeypatch):
    svc.register('adapter', 701)
    svc.on_term = lambda _: None
    real_poll = _Poll.poll

    def poll(self, milliseconds):
        if svc.sent:
            return [(self.fd, event)]
        return real_poll(self, milliseconds)

    monkeypatch.setattr(_Poll, 'poll', poll)
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert [sig for _, sig, *_ in svc.sent] == [signal.SIGTERM]
    assert 'cleanup' not in svc.commands


def test_deadline_after_kill_is_not_exit_evidence(svc, monkeypatch):
    svc.register('adapter', 701)
    sent = []
    monkeypatch.setattr(installer, '_send_pidfd_signal', lambda fd, sig: sent.append((fd, sig)))
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert sent == [(200, signal.SIGTERM), (200, signal.SIGKILL)]
    assert svc.clock.elapsed == pytest.approx(22) and 'cleanup' not in svc.commands


@pytest.mark.parametrize('failure', ['denied', 'foreign_owner', 'undated', 'malformed'])
def test_untrusted_fallback_snapshot_cannot_refuse_old_cli_success(svc, monkeypatch, failure):
    path = svc.register('gateway', 701)
    original = nofollow_fs.read_bytes_snapshot_beneath

    def snapshot(root, parts, **kwargs):
        if parts != (path.name,):
            return original(root, parts, **kwargs)
        if failure == 'denied':
            raise nofollow_fs.NoFollowPathError('fixture')
        actual = original(root, parts, **kwargs)
        info = SimpleNamespace(st_uid=svc.uid + (failure == 'foreign_owner'), st_mode=0o600,
                               st_mtime_ns=0 if failure == 'undated' else actual.stat.st_mtime_ns)
        return SimpleNamespace(content=actual.content, parents=actual.parents, stat=info)

    svc.stop_code = 0
    if failure == 'malformed':
        path.write_text('{')
    else:
        monkeypatch.setattr(nofollow_fs, 'read_bytes_snapshot_beneath', snapshot)
    installer.update_services(svc.prefix)
    assert svc.commands == ['gateway stop', 'cleanup'] and not svc.opened and not svc.sent


@pytest.mark.parametrize('bound', [False, True])
def test_reused_pid_excluded_from_old_cleanup_but_owned_orphan_still_cleaned(svc, monkeypatch, bound):
    svc.register('gateway', 701)
    svc.spawn_fake(799, 50002)

    def exited_then_reused(pid):
        svc.exit(pid)
        if pid == 701:
            svc.spawn_fake(pid, 50001)

    if bound:
        svc.on_term = exited_then_reused
    else:
        svc.spawn_fake(701, 50001)
    _use_fake_orphan_discovery(svc, monkeypatch)
    with pytest.raises(ValueError, match='遗留后台进程清理未完成，活动 PID: .701.'):
        installer.update_services(svc.prefix)
    expected = [(701, signal.SIGTERM)] if bound else []
    assert [(pid, sig) for pid, sig, *_ in svc.sent] == [*expected, (799, signal.SIGTERM)]
    assert svc.alive(701) and not svc.alive(799)

    # The exception cannot leak a prior generation's exclusion into unrelated legacy work.
    assert installer.cleanup_orphan_background_processes(svc.prefix, timeout=0)[0]['pid'] == 701
    assert not svc.alive(701)


def test_new_slot_pid_is_not_a_cleanup_target_without_original_binding(svc, monkeypatch):
    svc.register('gateway', 701)
    svc.unknown.add(701)
    svc.spawn_fake(799, 50002)

    def new_service():
        svc.exit(701)
        svc.register('gateway', 702, 50001)

    svc.on_stop = new_service
    _use_fake_orphan_discovery(svc, monkeypatch)
    with pytest.raises(ValueError, match='遗留后台进程清理未完成，活动 PID: .702.'):
        installer.update_services(svc.prefix)
    assert [(pid, sig) for pid, sig, *_ in svc.sent] == [(799, signal.SIGTERM)]
    assert svc.alive(702) and not svc.alive(799)


def test_successful_legacy_cleanup_context_does_not_leak(svc, monkeypatch):
    svc.stop_code = 0
    svc.register('gateway', 701)
    svc.on_stop = lambda: svc.exit(701)
    _use_fake_orphan_discovery(svc, monkeypatch)
    assert installer.update_services(svc.prefix) == (True, False, 'all')
    assert not svc.sent
    svc.spawn_fake(701, 50001)
    assert installer.cleanup_orphan_background_processes(svc.prefix, timeout=0)[0]['pid'] == 701
    assert not svc.alive(701)


def test_unit_stop_keeps_original_registered_unit_selection(svc, monkeypatch):
    svc.systemd, svc.stop_code = True, 0
    lock = installer._maintenance_lock
    observed = []

    def replace(root, *, remove=False):
        lock(root, remove=remove)
        if not remove:
            (root / 'supervisor_service.json').write_text('{"unit_name":"other.service"}')

    monkeypatch.setattr(installer, '_maintenance_lock', replace)
    monkeypatch.setattr(installer, '_control_supervisor_unit', lambda action, unit: observed.append((action, unit)))
    assert installer.update_services(svc.prefix) == (False, False, 'all', False, True, 'test.service')
    assert observed == [('stop', 'test.service')] and not svc.sent


def test_old_cli_success_does_not_request_a_fallback(svc):
    svc.stop_code = 0
    svc.register('adapter', 701)
    installer.update_services(svc.prefix)
    assert not svc.sent


@pytest.mark.parametrize('outcome', ['late', 'stale', 'wrong_role', 'different_release', 'unknown', 'unit',
                                     'preexisting', 'too_new', 'no_record', 'other_code'])
def test_only_new_confirmed_watchdog_rescues_cli_rc2(svc, outcome):
    state = (False, False, 'all', True, False, 'test.service')
    svc.start_code = 1 if outcome == 'other_code' else 2
    if outcome == 'unit':
        (svc.root / 'supervisor_service.json').write_text('{}')
    if outcome == 'preexisting':
        svc.register('supervisor', 701, 50000)

    def publish():
        if svc.clock.elapsed < 12 or outcome == 'no_record' or svc.paths.supervisor_pid.exists():
            return
        birth = {'stale': 50000, 'too_new': 101100}.get(outcome, 100100)
        svc.register('supervisor', 702, birth)
        if outcome == 'wrong_role':
            path = svc.paths.supervisor_pid
            path.write_text(json.dumps({**json.loads(path.read_text()), 'kind': 'my-agent-gateway'}))
        if outcome == 'different_release':
            svc.kernel[702] = (svc.uid, str(svc.prefix / 'other/runtime/bin/python3'), str(birth), 0)
        if outcome == 'unknown':
            svc.unknown.add(702)

    svc.on_start = lambda: svc.clock.sleep(10)
    svc.clock.on_sleep = publish
    if outcome == 'late':
        assert installer.update_services(svc.prefix, restore=state) == state
        assert 12 <= svc.clock.elapsed < 31
    else:
        with pytest.raises(ValueError, match=f'gateway supervisor-start（等待命令完成；退出码 {svc.start_code}'):
            installer.update_services(svc.prefix, restore=state)
        assert svc.clock.elapsed <= 30.1
    assert not svc.sent and svc.commands == ['gateway supervisor-start']
