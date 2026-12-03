"""真实脚本退出、原出生身份及宿主容量的回归。"""
import ctypes
import errno
import os
import subprocess
import sys
import time
from pathlib import Path
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.capacity_profile import gateway_hosted_scope
from agent_py_agent.agent.common.subprocess_admission import (
    SubprocessAdmissionGate,
    SubprocessAdmissionTimeout,
)
from agent_py_agent.agent.tooling import process_registry
from agent_py_agent.agent.tooling.process_launch_scope import ProcessLaunchScope
from agent_py_agent.agent.workflows import script_runner

_HELPER = '''
import os, pathlib, sys, time
folder = pathlib.Path(sys.argv[1])
folder.joinpath('READY').write_text(str(os.getpid()))
deadline = time.monotonic() + 8
while not folder.joinpath('RELEASE').exists() and time.monotonic() < deadline:
    time.sleep(0.005)
folder.joinpath('DONE').touch()
'''
_BRIDGE = '''
import pathlib, subprocess, sys, time
folder = pathlib.Path(sys.argv[1])
subprocess.Popen([sys.executable, '-B', '-S', '-c', sys.argv[2], str(folder)],
                 start_new_session=sys.argv[3] == 'detached', stdin=subprocess.DEVNULL,
                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
deadline = time.monotonic() + 5
while not (folder.joinpath('READY').exists() and folder.joinpath('OBSERVED').exists()) and time.monotonic() < deadline:
    time.sleep(0.005)
'''
_LEADER = '''
import subprocess, sys, time
subprocess.run([sys.executable, '-B', '-S', '-c', sys.argv[2], sys.argv[1], sys.argv[3], sys.argv[5]], check=True)
if sys.argv[4] == 'timeout':
    time.sleep(8)
print('{}')
'''


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要真实 Darwin libproc 启动范围')
def test_darwin_releases_sequential_child_churn_on_first_cleanup(tmp_path, monkeypatch):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    retain = ProcessLaunchScope._retain
    observed = set()

    def witness(scope, pid, birth):
        if pid != scope.process.pid and birth:
            observed.add((pid, birth))
        retain(scope, pid, birth)

    monkeypatch.setattr(ProcessLaunchScope, '_retain', witness)
    command = ['/bin/bash', '-c', 'for ((i=0; i<80; i++)); do /bin/sleep 0.06; done; printf "{}"']
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        exit_code, stdout, _, error, cleanup = script_runner._execute(command, tmp_path, {}, '{}', 15, capture)
        assert len(observed) >= 70
        assert (exit_code, stdout, error, cleanup) == (0, '{}', '', {})
        assert capture['process_cleanup_observation']['admission_scope_state'] == 'closed_empty'
        assert gate.snapshot()['unconfirmed'] == 0
        with gate.slot(owner_key='second-owner', timeout_seconds=0) as lease:
            assert lease.state == 'active'
            lease.exit_confirmed = True


@pytest.mark.skipif(sys.platform != 'linux', reason='需要真实 Linux procfs 和新进程组')
@pytest.mark.parametrize('late_group_probe', [False, True])
def test_linux_one_unrelated_proc_stat_denial_does_not_pin_slot(tmp_path, monkeypatch, late_group_probe):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    read = Path.read_text
    denied = False

    def read_stat(path, *args, **kwargs):
        nonlocal denied
        if path == Path('/proc/1/stat') and not denied:
            denied = True
            raise PermissionError(errno.EACCES, 'controlled unrelated proc read denial')
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, 'read_text', read_stat)
    group_gone = script_runner._script_group_gone
    group_readable = Event()

    def probe_group(pid):
        return group_gone(pid) if not late_group_probe or group_readable.is_set() else None

    monkeypatch.setattr(script_runner, '_script_group_gone', probe_group)
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        try:
            exit_code, stdout, _, error, cleanup = script_runner._execute(
                [sys.executable, '-B', '-S', '-c', 'print("{}")'], tmp_path, {}, '{}', 5, capture,
            )
            assert denied and (exit_code, stdout.strip(), error) == (0, '{}', '')
            assert cleanup['group_gone'] is (None if late_group_probe else True)
            assert cleanup['effect_outcome'] == 'unknown' and not capture['process_tree_reaped']
            assert capture['process_cleanup_observation']['containment_capability'] == 'linux_pgid_and_observed_descendants'
            assert gate.snapshot()['unconfirmed'] == int(late_group_probe)
            monkeypatch.setattr(process_registry, '_fresh_process_tree_snapshot',
                                lambda *a, **kw: pytest.fail('late probe re-enumerated the host process tree'))
            group_readable.set()
            with gate.slot(owner_key='second-owner', timeout_seconds=4) as lease:
                assert lease.state == 'active' and gate.snapshot()['unconfirmed'] == 0
                assert not cleanup['tree_observation_complete'] and not capture['process_tree_reaped']
                lease.exit_confirmed = True
        finally:
            group_readable.set()


@pytest.mark.skipif(sys.platform != 'linux', reason='需要真实 Linux 原启动组')
def test_linux_late_reaper_keeps_slot_while_original_group_is_active(tmp_path, monkeypatch):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    monkeypatch.setattr(process_registry, '_signal_process_snapshot', lambda *a, **kw: False)
    (tmp_path / 'OBSERVED').touch()
    capture = {'admission_owner': 'first-owner'}
    command = [sys.executable, '-B', '-S', '-c', _LEADER, str(tmp_path), _BRIDGE, _HELPER, 'natural', 'same_group']
    with gateway_hosted_scope():
        try:
            exit_code, _, _, _, cleanup = script_runner._execute(command, tmp_path, {}, '{}', 6, capture)
            assert (tmp_path / 'READY').is_file()
            assert exit_code == 0 and cleanup['admission_scope_reason'] == 'original_group_visible'
            with pytest.raises(SubprocessAdmissionTimeout):
                gate.acquire(owner_key='second-owner', timeout_seconds=0)
            assert gate.snapshot()['unconfirmed'] == 1
            (tmp_path / 'RELEASE').touch()
            with gate.slot(owner_key='second-owner', timeout_seconds=4) as lease:
                assert (tmp_path / 'DONE').is_file() and gate.snapshot()['unconfirmed'] == 0
                lease.exit_confirmed = True
        finally:
            (tmp_path / 'RELEASE').touch()


@pytest.mark.skipif(sys.platform != 'linux', reason='需要真实 Linux 原启动组')
def test_linux_missing_launch_birth_cannot_infer_scope(tmp_path, monkeypatch):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    monkeypatch.setattr(gate, '_start_late_exit_reaper', lambda: None)
    monkeypatch.setattr(process_registry, 'capture_owned_process_birth', lambda _pid: '')
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        exit_code, _, _, _, cleanup = script_runner._execute(
            [sys.executable, '-B', '-S', '-c', 'print("{}")'], tmp_path, {}, '{}', 5, capture,
        )
        assert exit_code == 0 and cleanup['group_gone'] is True
        assert cleanup['termination']['method'] == 'identity_unavailable'
        assert 'process_cleanup_observation' not in capture
        lease, = gate._late_exit.values()
        assert not lease.exit_probe() and gate.snapshot()['unconfirmed'] == 1


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要真实 Darwin libproc 启动范围')
@pytest.mark.parametrize(('exit_path', 'sharing'), [('natural', 'detached'), ('timeout', 'detached'),
                                                    ('natural', 'same_group')])
def test_darwin_hosted_scope_keeps_capacity_for_reparented_descendant(tmp_path, monkeypatch, exit_path, sharing):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    sample = ProcessLaunchScope.sample_live

    def sample_and_witness(scope):
        sample(scope)
        ready = tmp_path / 'READY'
        if ready.is_file() and (raw := ready.read_text()).isdigit():
            pid = int(raw)
            birth = process_registry.capture_owned_process_birth(pid)
            if (pid, birth) in scope._members:
                (tmp_path / 'OBSERVED').touch()

    monkeypatch.setattr(ProcessLaunchScope, 'sample_live', sample_and_witness)
    if sharing == 'same_group':
        # 模拟首次终止拒绝，保留真实同组成员，稍后由它自主结束。
        def deny_termination(process, **_facts):
            assert process.wait(timeout=1) == 0
            raise PermissionError(errno.EPERM, 'controlled immediate termination denial')

        monkeypatch.setattr(script_runner, '_terminate', deny_termination)
    command = [sys.executable, '-B', '-S', '-c', _LEADER, str(tmp_path), _BRIDGE, _HELPER, exit_path, sharing]
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        try:
            exit_code, _, _, error, cleanup = script_runner._execute(
                command, tmp_path, dict(os.environ), '{}', 2 if exit_path == 'timeout' else 6, capture,
            )
            assert (tmp_path / 'OBSERVED').is_file() and not (tmp_path / 'DONE').exists()
            assert exit_code is not None and error == ('SCRIPT_TIMEOUT' if exit_path == 'timeout' else '')
            assert cleanup['effect_outcome'] == 'unknown'
            if sharing == 'same_group':
                assert cleanup['exception_type'] == 'PermissionError'
                assert cleanup['admission_scope_reason'] == 'original_group_unreadable'
            else:
                assert cleanup['admission_scope_reason'] == 'observed_descendants_unsettled'
                assert cleanup['group_gone'] is True
            assert capture['process_tree_reaped'] is False
            assert capture['process_cleanup_observation']['tree_observation_complete'] is False
            assert gate.snapshot()['unconfirmed'] == 1
            with pytest.raises(SubprocessAdmissionTimeout):
                gate.acquire(owner_key='second-owner', timeout_seconds=0)

            def only_observe(original):
                def check(pid, signum):
                    assert signum == 0, (pid, signum)
                    return original(pid, signum)
                return check

            with monkeypatch.context() as late:
                late.setattr(os, 'kill', only_observe(os.kill))
                late.setattr(os, 'killpg', only_observe(os.killpg))
                (tmp_path / 'RELEASE').touch()
                with gate.slot(owner_key='second-owner', timeout_seconds=4) as lease:
                    assert lease.state == 'active' and gate.snapshot()['unconfirmed'] == 0
                    assert (tmp_path / 'DONE').is_file()
                    lease.exit_confirmed = True
        finally:
            (tmp_path / 'RELEASE').touch()


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要真实 Darwin 原组退出观察')
def test_darwin_late_probe_recovers_unreadable_group_without_upgrading_earlier_receipt(tmp_path, monkeypatch):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    group_gone = script_runner._script_group_gone
    observed = []

    def group(pid):
        observed.append(pid)
        return None if len(observed) == 1 else group_gone(pid)

    monkeypatch.setattr(script_runner, '_script_group_gone', group)
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        _, _, _, _, cleanup = script_runner._execute(
            [sys.executable, '-B', '-S', '-c', 'print("{}")'], tmp_path, {}, '{}', 4, capture,
        )
        assert cleanup['admission_scope_state'] == 'unknown'
        assert cleanup['admission_scope_reason'] == 'original_group_unreadable'
        assert cleanup['tree_observation_complete'] is False
        with gate.slot(owner_key='second-owner', timeout_seconds=4) as lease:
            assert gate.snapshot()['unconfirmed'] == 0
            lease.exit_confirmed = True
    assert len(observed) >= 2 and len(set(observed)) == 1
    assert capture['process_cleanup_observation']['admission_scope_state'] == 'unknown'
    assert capture['process_tree_reaped'] is False


@pytest.mark.skipif(os.name != 'posix', reason='需要原实例和零信号观察合同')
def test_late_probe_never_rebinds_to_reused_pid_or_guesses_missing_birth(monkeypatch):
    process = SimpleNamespace(pid=101, returncode=0)
    scope = ProcessLaunchScope(process, 'kernel:42:000001')
    scope.retain_termination({'unresolved_pids': [202], 'unresolved_instances': [
        {'pid': 202, 'birth_token': 'host:original#kb=42:000002'},
    ]})
    replacement = SimpleNamespace(pid=101, returncode=None, poll=lambda: pytest.fail('polled an unrelated Popen'))
    assert not script_runner._script_exit_probe(replacement, {}, scope=scope)

    def zero_signal(pid, sig):
        assert (pid, sig) == (202, 0)

    monkeypatch.setattr(os, 'kill', zero_signal)
    monkeypatch.setattr(process_registry, '_process_is_zombie', lambda pid: False)
    monkeypatch.setattr(process_registry, 'capture_process_birth_token', lambda pid: 'host:weak-seconds')
    monkeypatch.setattr(script_runner, '_script_group_gone', lambda pid: True)
    current = ''
    monkeypatch.setattr(process_registry, 'capture_owned_process_birth', lambda pid: current)
    assert not script_runner._script_exit_probe(process, {}, scope=scope)
    current = 'kernel:42:000002'
    assert not script_runner._script_exit_probe(process, {}, scope=scope)
    monkeypatch.setattr(script_runner, '_script_group_gone', lambda pid: pytest.fail('rechecked a settled group'))
    current = 'kernel:42:000003'
    assert script_runner._script_exit_probe(process, {}, scope=scope)
    # 有确证后不再碰可能已复用的原 PID。
    monkeypatch.setattr(os, 'kill', lambda *args: pytest.fail('rechecked a settled instance'))
    assert script_runner._script_exit_probe(process, {}, scope=scope)


@pytest.mark.skipif(os.name != 'posix', reason='需要原组探针')
def test_group_observation_io_failure_is_unknown(monkeypatch):
    def unreadable(pid, signum):
        assert signum == 0
        raise OSError(errno.EIO, 'unreadable group')

    monkeypatch.setattr(os, 'killpg', unreadable)
    process = SimpleNamespace(pid=101, returncode=0)
    scope = ProcessLaunchScope(process, 'kernel:42:000001')
    assert not script_runner._script_exit_probe(process, {}, scope=scope)
    cleanup = script_runner._cleanup_process(process)
    assert cleanup['exception_type'] == 'OSError' and cleanup['errno'] == errno.EIO


def test_original_scope_retains_missing_member_or_changed_leader(monkeypatch):
    process = SimpleNamespace(pid=101, returncode=None)
    scope = ProcessLaunchScope(process, 'kernel:42:000001')
    scope.platform = 'darwin'
    monkeypatch.setattr(process_registry, '_darwin_process_tree_snapshot', lambda pid, **kw: (
        {pid: 'host:reused#kb=42:000002', 202: 'host:unrelated#kb=42:000003'}, True,
    ))
    scope.sample_live()
    assert not scope._members
    process.returncode = 0
    assert scope.observe_exit(lambda: True).reason == 'leader_identity_changed'

    other_scope = ProcessLaunchScope(process, 'kernel:42:000001')
    other_scope.retain_termination({'unresolved_instances': [{'pid': 202, 'birth_token': 'kernel:42:000002'}]})
    # 同号旧成员的出生令牌不能给这次只返回 PID 的观察授权。
    other_scope.retain_termination({'unresolved_pids': [202]})
    error = 0

    def zero_signal(pid, signum):
        assert (pid, signum) == (202, 0)
        if error:
            raise OSError(error, os.strerror(error))

    monkeypatch.setattr(os, 'kill', zero_signal)
    monkeypatch.setattr(process_registry, '_process_instance_terminated', lambda *_args: True)
    for error in (0, errno.EPERM, errno.EIO):
        assert other_scope.observe_exit(lambda: True).reason == 'observed_instance_identity_unavailable'
    error = errno.ESRCH
    assert other_scope.observe_exit(lambda: True).state == 'closed_empty'


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要真实 Darwin 回收和零信号探针')
def test_darwin_late_reaper_settles_observed_pid_without_birth(tmp_path, monkeypatch):
    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(script_runner, 'global_subprocess_admission', lambda: gate)
    (tmp_path / 'OBSERVED').touch()
    command = [sys.executable, '-B', '-S', '-c', _LEADER, str(tmp_path), _BRIDGE, _HELPER, 'natural', 'detached']

    def missing_member_birth(process, **_facts):
        assert process.wait(timeout=2) == 0
        pid = int((tmp_path / 'READY').read_text())
        return False, {'tree_observation_complete': False, 'unresolved_pids': [pid]}

    monkeypatch.setattr(ProcessLaunchScope, 'sample_live', lambda scope: None)
    monkeypatch.setattr(script_runner, '_terminate', missing_member_birth)
    capture = {'admission_owner': 'first-owner'}
    with gateway_hosted_scope():
        try:
            exit_code, _, _, _, cleanup = script_runner._execute(command, tmp_path, {}, '{}', 6, capture)
            assert exit_code == 0 and cleanup['group_gone'] is True
            assert cleanup['admission_scope_reason'] == 'observed_instance_identity_unavailable'
            with pytest.raises(SubprocessAdmissionTimeout):
                gate.acquire(owner_key='second-owner', timeout_seconds=0)
            (tmp_path / 'RELEASE').touch()
            with gate.slot(owner_key='second-owner', timeout_seconds=4) as lease:
                assert (tmp_path / 'DONE').is_file() and gate.snapshot()['unconfirmed'] == 0
                assert cleanup['tree_observation_complete'] is False
                lease.exit_confirmed = True
        finally:
            (tmp_path / 'RELEASE').touch()


def test_final_scope_drain_uses_remaining_cleanup_deadline(monkeypatch):
    process = SimpleNamespace(pid=101, returncode=0)
    scope = ProcessLaunchScope(process, 'kernel:42:000001')
    for pid in range(200, 280):
        scope._retain(pid, 'kernel:42:000001')
    checked = []

    def terminated(pid, birth):
        checked.append((pid, birth))
        return True

    monkeypatch.setattr(process_registry, '_process_instance_terminated', terminated)
    assert scope.observe_exit(lambda: True, deadline=time.monotonic()).state == 'unknown'
    assert not checked
    assert scope.observe_exit(lambda: True, deadline=time.monotonic() + 0.1).state == 'closed_empty'
    assert len(checked) == 80


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要内核 KERN_PROC_PID ABI')
def test_darwin_exiting_leader_birth_and_cross_uid_reuse(monkeypatch):
    from agent_py_agent.agent.common import heartbeat, process_identity
    from agent_py_agent.agent.common.darwin_process_types import KinfoProc

    pid = 101
    row = KinfoProc()
    row.kp_proc.p_pid = row.kp_eproc.e_pgid = pid
    row.kp_proc.p_stat = b'\x02'
    row.kp_proc.p_flag = 0x00002000
    stamp = row.kp_proc.p_un.p_starttime
    stamp.tv_sec, stamp.tv_usec = 42, 123
    observations = []

    def sysctl(mib, count, output, size, *_unused):
        observations.append(tuple(mib))
        assert count == 4 and tuple(mib) == (1, 14, 1, pid)
        ctypes.memmove(output, ctypes.byref(row), ctypes.sizeof(row))
        return 0

    def deny_signal(target, signum):
        assert (target, signum) == (pid, 0)
        raise PermissionError(errno.EPERM, 'controlled cross-UID read')

    monkeypatch.setattr(heartbeat, '_darwin_sysctl', lambda: sysctl)
    monkeypatch.setattr(process_identity, '_darwin_info', lambda _pid: (None, errno.ESRCH))
    monkeypatch.setattr(process_identity, 'process_birth', lambda _pid: None)
    monkeypatch.setattr(subprocess, 'run', lambda *a, **kw: pytest.fail('identity probe spawned ps'))
    assert process_registry.capture_owned_process_birth(pid) == 'kernel:42:000123'
    assert not process_registry._process_is_zombie(pid)
    monkeypatch.setattr(os, 'kill', deny_signal)
    assert not process_registry._process_instance_terminated(pid, 'kernel:42:000123')
    stamp.tv_usec += 1
    row.kp_proc.p_flag = 0
    assert process_registry._process_instance_terminated(pid, 'kernel:42:000123')
    assert process_registry._process_instance_terminated(pid, 'host:old#kb=42:000123')
    row.kp_proc.p_pid += 1
    assert not process_registry._process_instance_terminated(pid, 'kernel:42:000123')
    assert observations


@pytest.mark.skipif(sys.platform != 'linux', reason='需要真实 procfs 出生标识')
def test_linux_permission_denied_probe_compares_only_exact_proc_birth(monkeypatch):
    pid = os.getpid()
    birth = process_registry.capture_owned_process_birth(pid)
    assert birth.startswith('proc:')

    def deny_signal(target, signum):
        assert (target, signum) == (pid, 0)
        raise PermissionError(errno.EPERM, 'controlled cross-UID read')

    monkeypatch.setattr(os, 'kill', deny_signal)
    assert not process_registry._process_instance_terminated(pid, birth)
    assert not process_registry._process_instance_terminated(pid, 'host:weak')
    assert process_registry._process_instance_terminated(pid, f'proc:{int(birth.removeprefix("proc:")) + 1}')
