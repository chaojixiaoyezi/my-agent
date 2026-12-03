"""真实脚本退出、原出生身份及宿主容量的回归。"""
import errno
import os
import sys
import time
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
while not folder.joinpath('OBSERVED').exists() and time.monotonic() < deadline:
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
    assert other_scope.observe_exit(lambda: True).reason == 'observed_instance_identity_unavailable'
