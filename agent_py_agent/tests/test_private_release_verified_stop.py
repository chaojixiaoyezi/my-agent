"""只用合成发行、进程表和 pidfd；不启动安装器、服务或进程，不发送真实信号。"""

from __future__ import annotations

import json
import os
import select
import signal
import subprocess
import time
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
        if self.case.handles[self.fd] in self.case.exited:
            return [(self.fd, select.POLLIN)]
        if milliseconds:
            self.case.clock.sleep(milliseconds / 1000)
        return []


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
        self.exited, self.zombies, self.unknown = set(), set(), set()
        self.commands, self.sent, self.opened = [], [], []
        self.systemd = False
        self.stop_code, self.start_code = None, 0
        self.on_stop = lambda: None
        self.on_start = lambda: None
        self.on_term = self.exited.add

    def register(self, role, pid, birth=50000):
        self.kernel[pid] = (self.uid, str(self.exe), str(birth), 0)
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

    def running_pid(self, path, **_):
        if path.is_file():
            pid = json.loads(path.read_text())['pid']
            if pid not in self.exited:
                return pid
        return None

    def running_report(self, record):
        pid = record['pid']
        if record.get('host_id') != 'test-host':
            return daemon_control.RunningPidReport(None, {'reason': 'foreign_host'})
        return daemon_control.RunningPidReport(None if pid in self.exited else pid)

    def live(self, identity):
        pid = identity['pid']
        if pid in self.unknown or identity['host_id'] != 'test-host':
            return None
        return (pid not in self.exited | self.zombies and pid in self.kernel
                and self.kernel[pid][2] == str(identity['start_time']))

    def open_pidfd(self, pid):
        fd = len(self.opened) + 200
        self.opened.append(pid)
        self.handles[fd] = pid
        return fd

    def send(self, fd, sig):
        pid = self.handles[fd]
        self.sent.append((pid, sig, self.clock.monotonic(), fd))
        if sig == signal.SIGTERM:
            self.on_term(pid)
        else:
            assert sig == signal.SIGKILL
            self.exited.add(pid)

    def run(self, command, **kwargs):
        assert command[0] == str(self.prefix / 'bin/my-agent-preview')
        operation = ' '.join(command[1:3])
        self.commands.append(operation)
        if command[2] in ('stop', 'supervisor-stop'):
            self.on_stop()
            if self.stop_code is None:
                raise subprocess.TimeoutExpired(command, kwargs['timeout'])
            return subprocess.CompletedProcess(command, self.stop_code)
        if command[2] == 'supervisor-start':
            self.on_start()
            return subprocess.CompletedProcess(command, self.start_code)
        return subprocess.CompletedProcess(command, 0)


@pytest.fixture
def svc(tmp_path, monkeypatch):
    case = _Services(tmp_path)
    monkeypatch.setattr(installer, '_update_service_paths', lambda _: case.paths)
    monkeypatch.setattr(installer, '_supervisor_unit_state', lambda _: (case.systemd, 'test.service'))
    monkeypatch.setattr(installer, '_control_supervisor_unit', lambda action, _: case.commands.append('unit ' + action))
    monkeypatch.setattr(installer, '_update_blocking_sessions', lambda _: '')
    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', lambda *a, **kw: case.commands.append('cleanup'))
    monkeypatch.setattr(installer, '_process_identity', case.kernel.get)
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
    monkeypatch.setattr(gateway_parts, 'is_pid_alive', lambda pid: pid in case.kernel and pid not in case.exited)
    monkeypatch.setattr(daemon_control, 'get_running_pid', case.running_pid)
    monkeypatch.setattr(daemon_control, 'check_running_pid_record', case.running_report)
    monkeypatch.setattr(daemon_metadata, 'process_identity_is_live', case.live)
    monkeypatch.setattr(process_identity, 'linux_process_exited', case.zombies.__contains__)
    yield case
    assert not case.handles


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


@pytest.mark.parametrize('reason', ['state_birth', 'state_kind', 'state_pid', 'other_host', 'other_kind',
                                    'unknown', 'not_owned', 'no_handle', 'new_generation'])
def test_unverified_adapter_still_refuses_without_signalling(svc, reason, monkeypatch):
    path = svc.register('adapter', 701)
    state = svc.root / 'adapter_state.json'
    if reason.startswith('state_'):
        field, bad = {'state_birth': ('start_time', 50001), 'state_kind': ('kind', 'other'),
                      'state_pid': ('pid', 702)}[reason]
        state.write_text(json.dumps({**json.loads(state.read_text()), field: bad}))
    elif reason in ('other_host', 'other_kind'):
        key = 'host_id' if reason == 'other_host' else 'kind'
        path.write_text(json.dumps({**json.loads(path.read_text()), key: 'other'}))
    elif reason == 'unknown':
        svc.unknown.add(701)
    elif reason == 'not_owned':
        svc.kernel[701] = (svc.uid + 1, *svc.kernel[701][1:])
    elif reason == 'no_handle':
        def unsupported(_):
            raise ValueError('pidfd unavailable')

        monkeypatch.setattr(installer, '_open_pidfd', unsupported)
    else:
        svc.on_stop = lambda: svc.register('adapter', 702, 50010)
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert not svc.sent and 'cleanup' not in svc.commands
    assert path.exists() and not (svc.root / 'maintenance_lock.json').exists()


@pytest.mark.parametrize('change', ['unknown', 'reused', 'missing', 'rewritten', 'changed_state'])
def test_no_kill_without_an_unchanged_live_registration_and_no_exit_from_a_missing_file(svc, change):
    path = svc.register('adapter', 701)

    def mutate(pid):
        if change == 'unknown':
            svc.unknown.add(pid)
        elif change == 'reused':
            svc.register('adapter', pid, 50001)
        elif change == 'missing':
            path.unlink()
        elif change == 'rewritten':
            path.unlink()
            svc.register('adapter', pid)
        else:
            (svc.root / 'adapter_state.json').write_text('{}')

    svc.on_term = mutate
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert [sig for _, sig, *_ in svc.sent] == [signal.SIGTERM]
    assert 'cleanup' not in svc.commands


@pytest.mark.parametrize('role', ['gateway', 'adapter'])
def test_zombie_cannot_block_or_be_restored(svc, role):
    path = svc.register(role, 701)
    svc.zombies.add(701)
    assert installer.update_services(svc.prefix) == (False, False, 'all')
    assert not path.exists() and not svc.sent


def test_failed_supervisor_stop_is_not_a_gateway_exit(svc):
    svc.register('supervisor', 701)
    svc.unknown.add(701)
    with pytest.raises(ValueError, match='原实例服务控制未完成：gateway supervisor-stop'):
        installer.update_services(svc.prefix)
    assert not svc.sent and 'cleanup' not in svc.commands


def test_descriptor_exit_survives_unlink_but_not_a_live_replacement(svc):
    path = svc.register('adapter', 701)

    def replace(pid):
        svc.exited.add(pid)
        path.unlink()
        svc.register('adapter', 702)

    svc.on_term = replace
    with pytest.raises(ValueError, match='原实例服务控制未完成：adapter stop'):
        installer.update_services(svc.prefix)
    assert [item[0] for item in svc.sent] == [701]
    assert 'cleanup' not in svc.commands and svc.running_pid(path) == 702


def test_removed_record_requires_a_readable_descriptor(svc):
    path = svc.register('adapter', 701)

    def shutdown(pid):
        path.unlink()
        svc.exited.add(pid)

    svc.on_term = shutdown
    assert installer.update_services(svc.prefix) == (False, True, 'feishu')
    assert [sig for _, sig, *_ in svc.sent] == [signal.SIGTERM]


def test_unit_may_already_have_stopped_the_bound_watchdog(svc, monkeypatch):
    svc.systemd = True
    path = svc.register('supervisor', 701)

    def control(action, _):
        svc.commands.append('unit ' + action)
        svc.exited.add(701)
        path.unlink()

    monkeypatch.setattr(installer, '_control_supervisor_unit', control)
    state = installer.update_services(svc.prefix)
    assert state[3:5] == (True, True)
    assert svc.commands == ['unit stop', 'gateway stop', 'cleanup']
    assert not svc.sent


@pytest.mark.parametrize('replacement', [False, True])
def test_exited_original_may_leave_its_record_but_may_not_authorize_a_new_watchdog(svc, monkeypatch, replacement):
    svc.systemd = True
    path = svc.register('supervisor', 701)

    def control(action, _):
        if action == 'stop':
            svc.exited.add(701)
            if replacement:
                svc.register('supervisor', 702)

    monkeypatch.setattr(installer, '_control_supervisor_unit', control)
    if replacement:
        with pytest.raises(ValueError, match='原实例服务控制未完成：gateway supervisor-stop'):
            installer.update_services(svc.prefix)
        assert svc.running_pid(path) == 702 and 'cleanup' not in svc.commands
    else:
        assert installer.update_services(svc.prefix)[3:5] == (True, True)
        assert not path.exists()
    assert 'gateway supervisor-stop' not in svc.commands and not svc.sent


@pytest.mark.parametrize('phase', ['unit', 'cli', 'initially_absent'])
def test_changed_or_new_registration_before_command_cannot_be_targeted(svc, monkeypatch, phase):
    svc.stop_code, svc.systemd = 0, phase == 'unit'
    if phase != 'initially_absent':
        svc.register('gateway', 701)
    lock = installer._maintenance_lock

    def changed(root, *, remove=False):
        lock(root, remove=remove)
        if not remove:
            svc.register('gateway', 702)

    monkeypatch.setattr(installer, '_maintenance_lock', changed)
    with pytest.raises(ValueError, match='原实例服务控制未完成：gateway stop'):
        installer.update_services(svc.prefix)
    assert not set(svc.commands).intersection(('unit stop', 'gateway stop', 'cleanup'))
    assert not svc.sent and svc.running_pid(svc.paths.pid) == 702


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


@pytest.mark.parametrize('failure', ['denied', 'foreign_owner', 'undated'])
def test_untrusted_record_is_not_an_empty_service_slot(svc, monkeypatch, failure):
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

    monkeypatch.setattr(nofollow_fs, 'read_bytes_snapshot_beneath', snapshot)
    with pytest.raises(ValueError, match='gateway.pid'):
        installer.update_services(svc.prefix)
    assert not svc.commands and not svc.sent and path.exists()


def test_reused_number_in_orphan_selection_fails_before_cleanup(svc, monkeypatch):
    svc.register('gateway', 701)

    def cleanup(_, *, stopped):
        installer._recheck_stopped_services(stopped, {701: ('new',)})
        pytest.fail('新占用者不能进入清理')

    monkeypatch.setattr(installer, 'cleanup_orphan_background_processes', cleanup)
    with pytest.raises(ValueError, match='原实例服务控制未完成：gateway stop'):
        installer.update_services(svc.prefix)
    assert [(pid, sig) for pid, sig, *_ in svc.sent] == [(701, signal.SIGTERM)]


@pytest.mark.parametrize('role', ['supervisor', 'gateway', 'adapter'])
def test_new_metadata_after_success_never_enters_cleanup(svc, role):
    svc.stop_code = 0
    svc.on_stop = lambda: svc.register(role, 701)
    with pytest.raises(ValueError, match='原实例服务控制未完成'):
        installer.update_services(svc.prefix)
    assert not svc.sent and 'cleanup' not in svc.commands


def test_changed_unit_registration_does_not_stop_a_different_unit(svc, monkeypatch):
    svc.systemd = True
    lock = installer._maintenance_lock

    def replace(root, *, remove=False):
        lock(root, remove=remove)
        if not remove:
            (root / 'supervisor_service.json').write_text('{"unit_name":"other.service"}')

    monkeypatch.setattr(installer, '_maintenance_lock', replace)
    with pytest.raises(ValueError, match='Supervisor 用户服务登记已变'):
        installer.update_services(svc.prefix)
    assert not svc.sent and 'unit stop' not in svc.commands and 'cleanup' not in svc.commands


def test_wrong_kernel_birth_does_not_route_through_the_old_cli(svc):
    svc.register('gateway', 701)
    svc.kernel[701] = (svc.uid, str(svc.exe), '50001', 0)
    with pytest.raises(ValueError, match='原实例服务控制未完成：gateway stop'):
        installer.update_services(svc.prefix)
    assert not svc.commands and not svc.sent and svc.paths.pid.exists()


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
