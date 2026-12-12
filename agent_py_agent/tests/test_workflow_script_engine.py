# LLM: 工作流引擎公开入口回归；使用真实临时脚本与隔离账本，不访问模型或外部服务。
# 模块用途: 验证零模型快跑、异常恢复、技能分析与重启后的断点续跑。
import json
import os
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.workflows import ScriptRunner


# LLM: 测试资产协议与资产存储任务保持同形；只写 pytest 临时目录。
# 函数用途: 注册可真实执行的脚本及其数据源和输出合同。
def script(home, code='print(\'{"value": 1}\')', **options):
    folder = home / 'scripts' / options.pop('script_id', 'collect')
    folder.mkdir(parents=True, exist_ok=True)
    metadata = {'id': folder.name, 'kind': 'script', 'name': '测试采集', 'owner_id': 'alice',
                'data_sources': [{'source_id': 'apps', 'system': 'logs', 'query_scope': {'active_appnames': ['A', 'B']}}],
                'io_contract': {'outputs': ['value']}, 'entrypoint': 'main.py',
                'interpreter': 'python3', 'timeout_seconds': 2}
    metadata.update(options)
    (folder / 'script.json').write_text(json.dumps(metadata))
    (folder / metadata['entrypoint']).write_text(code)
    return folder


# LLM: 成功fixture必须具有真实可读Skill，不能以任意ID自证存在。
# 函数用途: 为旧升级与解析回归创建Owner技能。
def readable_skill(home, name):
    folder = home / 'skills' / name
    folder.mkdir(parents=True, exist_ok=True)
    (folder / 'SKILL.md').write_text(f'---\nname: {name}\ndescription: fixture\n---\n核对来源。\n')


# LLM: 输入是正式资产JSON合同，不绕过统一定义校验。
# 函数用途: 构造一个与 WorkflowDefinition 序列化后同形的工作流。
def workflow(*steps):
    return {'descriptor': {'id': 'daily', 'kind': 'workflow', 'name': 'daily', 'owner_id': 'alice'}, 'steps': list(steps)}


# LLM: 不在helper执行脚本，纯分析步骤不携带虚构的脚本引用。
# 函数用途: 减少案例中重复的步骤字段。
def step(step_id='collect', **options):
    return {'step_id': step_id, 'name': step_id, 'mode': 'deterministic_script',
            'script_id': '' if options.get('mode') == 'llm_skill_analysis' else 'collect', **options}


# LLM: 测试真实 stdin、环境数据源与输出合同，防止数据源被写死。
# 函数用途: 验证正常脚本没有任何模型依赖，且输入和配置确实传到子进程。
def test_script_inputs_sources_and_timing(tmp_path, monkeypatch):
    monkeypatch.setenv('HOST_API_SECRET', 'must-not-inherit')
    script(tmp_path, '''import json, os, sys
inputs = json.load(sys.stdin)
assert inputs == json.loads(os.environ['MY_AGENT_SCRIPT_INPUT_JSON'])
assert 'HOST_API_SECRET' not in os.environ
print(json.dumps({'value': inputs['number'], 'sources': json.loads(os.environ['MY_AGENT_DATA_SOURCES_JSON'])}))
''')
    result = ScriptRunner(tmp_path).run_script('collect', {'number': 7})
    assert result is not None
    assert result.ok and not result.needs_repair
    assert result.output_data['value'] == 7
    assert result.output_data['sources'][0]['query_scope'] == {'active_appnames': ['A', 'B']}
    assert result.exit_code == 0 and result.error_code == ''
    assert result.started_at <= result.ended_at and result.duration_ms >= 0


# LLM: 错误签名逐项锁住；不得把错误进程或无效输出当成功。
# 函数用途: 验证非零退出、解析错误、非对象和缺字段都会产生结构化修复上下文。
@pytest.mark.parametrize(('code', 'error'), [
    ('import sys; print("broken", file=sys.stderr); sys.exit(4)', 'SCRIPT_EXIT_NONZERO'),
    ('print("not json")', 'SCRIPT_INVALID_JSON'),
    ('print("[]")', 'SCRIPT_INVALID_JSON'),
    ('print("{}")', 'SCRIPT_MISSING_OUTPUT_KEYS'),
    ('import time; time.sleep(5)', 'SCRIPT_TIMEOUT'),
])
def test_script_failures_are_repairable(tmp_path, code, error):
    script(tmp_path, code, timeout_seconds=0.1 if error == 'SCRIPT_TIMEOUT' else 5.0)
    result = ScriptRunner(tmp_path).run_script('collect', {'task': 'sample'})
    assert result is not None
    assert result.ok is False and result.needs_repair is True
    assert result.error_code == error
    assert result.escalation_context['script_id'] == 'collect'
    assert result.escalation_context['inputs'] == {'task': 'sample'}
    assert result.escalation_context['data_sources'][0]['query_scope']['active_appnames'] == ['A', 'B']
    assert result.escalation_context['error_code'] == error
    assert result.escalation_context['exit_code'] == result.exit_code
    assert result.escalation_context['stderr_preview'] == result.stderr_preview


# LLM: 使用真实 sh 和 bash，不把解释器名称作为 shell 命令拼接。
# 函数用途: 验证两种 shell 固化脚本均能产生合同 JSON。
@pytest.mark.parametrize('interpreter', ['sh', 'bash'])
def test_shell_scripts(tmp_path, interpreter):
    script(tmp_path, 'printf \'{"value": 8}\\n\'\n', interpreter=interpreter, entrypoint='run.sh')
    assert ScriptRunner(tmp_path).run_script('collect').output_data == {'value': 8}


# LLM: 单次源覆盖只改变子进程输入，不得改写 script.json。
# 函数用途: 验证覆盖与数据源热更新独立于脚本代码。
def test_source_override_is_ephemeral_and_nested_descriptor_supported(tmp_path, monkeypatch):
    folder = script(tmp_path, 'import os,json; print(json.dumps({"value": json.loads(os.environ["MY_AGENT_DATA_SOURCES_JSON"])}))')
    original = json.loads((folder / 'script.json').read_text())
    runtime = {key: original.pop(key) for key in ('entrypoint', 'interpreter', 'timeout_seconds')}
    from agent_py_agent.agent.assets.script_store import ScriptStore
    (folder / 'meta.json').write_text(json.dumps({'descriptor': original, **runtime}))
    monkeypatch.setattr(ScriptStore, 'get_script', lambda *args: None)
    before = (folder / 'meta.json').read_bytes()
    runner = ScriptRunner(tmp_path)
    assert runner.run_script('collect', override_data_sources={'active_appnames': ['C']}).output_data['value'] == {'active_appnames': ['C']}
    assert runner.run_script('collect').output_data['value'][0]['query_scope'] == {'active_appnames': ['A', 'B']}
    assert (folder / 'meta.json').read_bytes() == before


# LLM: 坏配置、目录穿越和静态符号链接不应启动脚本。
# 函数用途: 验证受限解释器、超时和入口路径检查。
@pytest.mark.parametrize('options', [
    {'interpreter': 'python3 -c "pass"'}, {'timeout_seconds': 0},
    {'timeout_seconds': -1}, {'timeout_seconds': float('inf')},
])
def test_script_rejects_bad_configuration(tmp_path, options):
    script(tmp_path, 'print(\'{"value": 1}\')', **options)
    result = ScriptRunner(tmp_path).run_script('collect')
    assert not result.ok and result.error_code == 'SCRIPT_CONFIGURATION_ERROR'
    assert result.exit_code is None


# LLM: 大量输出不能进入 JSON 解析或作为成功结果，预览长度固定受限。
# 函数用途: 验证输出超限时明确失败并清理进程。
def test_output_limit_and_bounded_previews(tmp_path):
    script(tmp_path, 'print("x" * (2*1024*1024))')
    result = ScriptRunner(tmp_path).run_script('collect')
    assert result.error_code == 'SCRIPT_OUTPUT_LIMIT' and result.needs_repair
    assert len(result.stdout_preview) <= 4096 and len(result.stderr_preview) <= 4096


# LLM: 超时后的同组后代必须停止，不能在父脚本返回后继续写文件。
# 函数用途: 从文件系统观察真实进程树超时清理。
def test_timeout_kills_child_process_group(tmp_path, monkeypatch):
    from agent_py_agent.agent.workflows import script_runner as module
    original = module._execute
    # LLM: 临时执行目录删除之前观察同组子进程的延迟写，避免目录已删除造成假阴性。
    # 函数用途: 在真实执行清理后保留短观察窗口验证后代没有继续写入。
    def observe(command, folder, environment, inputs, timeout, capture):
        result = original(command, folder, environment, inputs, timeout, capture)
        time.sleep(.5)  # 子进程自身延迟为.4秒，观察窗口覆盖该写入时刻。
        assert not (Path(folder) / 'late').exists()
        return result
    monkeypatch.setattr(module, '_execute', observe)
    script(tmp_path, '''import subprocess, sys, time
subprocess.Popen([sys.executable, '-c', "import time; from pathlib import Path; time.sleep(.4); Path('late').write_text('leaked')"])
time.sleep(10)
''', timeout_seconds=0.1)
    assert ScriptRunner(tmp_path).run_script('collect').error_code == 'SCRIPT_TIMEOUT'


# LLM: 预览截断不能导致完整 JSON 被错误截断后再解析；字符串里的括号不增加结构深度。
# 函数用途: 验证较大的合法输出仍完整解析，词法深度检查不会误伤普通文本。
def test_full_json_parsed_before_preview_truncation(tmp_path):
    script(tmp_path, '''import json
print(json.dumps({'value': 'x' * 6000, 'text': '[' * 200 + '"'}))
''')
    result = ScriptRunner(tmp_path).run_script('collect')
    assert result.ok and result.output_data['value'] == 'x' * 6000
    assert result.output_data['text'] == '[' * 200 + '"'
    assert len(result.stdout_preview) == 4096


@pytest.mark.skipif(os.name != 'posix', reason='需要原生 POSIX 进程树')
@pytest.mark.parametrize('natural_exit', [False, True])
@pytest.mark.parametrize('complete', [False, True])
def test_script_tree_coverage_controls_admission_and_credential_receipt(tmp_path, monkeypatch, natural_exit, complete):
    import sys
    from contextlib import contextmanager
    from types import SimpleNamespace

    from agent_py_agent.agent.common import capacity_profile
    from agent_py_agent.agent.common.subprocess_admission import (
        SubprocessAdmissionGate,
        SubprocessAdmissionTimeout,
    )
    from agent_py_agent.agent.tooling import process_registry as registry
    from agent_py_agent.agent.workflows import script_runner as module

    gate = SubprocessAdmissionGate(capacity=1)
    monkeypatch.setattr(capacity_profile, 'is_gateway_hosted', lambda: True)
    monkeypatch.setattr(module, 'global_subprocess_admission', lambda: gate)
    # 由测试触发迟到探针，避免等待后台线程或留下永久轮询。
    monkeypatch.setattr(gate, '_start_late_exit_reaper', lambda: None)
    observe_tree = registry._fresh_process_tree_snapshot
    observed = []

    def tree_coverage(pid):
        snapshot, verified = observe_tree(pid)
        assert verified and snapshot.get(pid)
        observed.append(pid)
        return snapshot, complete

    monkeypatch.setattr(registry, '_fresh_process_tree_snapshot', tree_coverage)
    code = 'print(\'{"value": 7}\')' if natural_exit else 'import time; time.sleep(10)'

    @contextmanager
    def prepare(script_id, inputs, timeout, sources, network, *, capture):
        yield {'io_contract': {}}, {}, ([sys.executable, '-B', '-S', '-c', code], tmp_path, {}, '{}', 5 if natural_exit else .1)

    runner = ScriptRunner(tmp_path)
    # 只替代凭据签发，进程执行、底层退出回执与凭据遥测都走真实入口。
    runner._credential_lease = SimpleNamespace(credential_ref='', credential_use=None,
                                               verify_before_attempt=lambda definition, material: None)
    monkeypatch.setattr(runner, '_prepare', prepare)
    result = runner.run_script('coverage', record_summary=False)
    assert len(observed) >= 1 and module._script_group_gone(observed[0]) is True
    assert result.exit_code is not None
    telemetry = runner._last_credential_telemetry
    darwin = sys.platform == 'darwin'
    assert telemetry['process_tree_reaped'] is (complete and not darwin)
    assert telemetry['cleanup_confirmed'] is (complete and not darwin)
    if darwin:
        assert result.process_cleanup_observation['tree_coverage'] == 'unverified'
        assert result.process_cleanup_observation['admission_scope_state'] == 'closed_empty'
    if complete:
        assert result.ok is natural_exit
        assert result.error_code == ('' if natural_exit else 'SCRIPT_TIMEOUT')
        assert 'cleanup_error' not in result.escalation_context
        assert gate.snapshot()['unconfirmed'] == 0
        with gate.slot(owner_key='next', timeout_seconds=0) as lease:
            assert lease.state == 'active'
            lease.exit_confirmed = True
        return

    assert result.ok is False and result.effect_outcome == 'unknown'
    assert result.error_code == ('SCRIPT_CLEANUP_ERROR' if natural_exit else 'SCRIPT_TIMEOUT')
    cleanup = result.escalation_context['cleanup_error']
    assert cleanup['error_code'] == 'SCRIPT_CLEANUP_ERROR' and cleanup['effect_outcome'] == 'unknown'
    assert cleanup['leader_exited'] is True and cleanup['group_gone'] is True
    assert cleanup['tree_observation_complete'] is False
    receipt = cleanup['termination']
    assert receipt['confirmed'] is False and receipt['unresolved_pids'] == []
    assert receipt['tree_observation_complete'] is False
    if sys.platform in {'darwin', 'linux'}:
        assert result.process_cleanup_observation['containment_capability'] == f'{sys.platform}_pgid_and_observed_descendants'
        assert gate.snapshot()['unconfirmed'] == 0
        with gate.slot(owner_key='next', timeout_seconds=0) as lease:
            assert lease.state == 'active'
            lease.exit_confirmed = True
        return
    assert gate.snapshot()['unconfirmed'] == 1
    lease, = gate._late_exit.values()
    assert lease.exit_probe() is False
    with pytest.raises(SubprocessAdmissionTimeout):
        gate.acquire(owner_key='next', timeout_seconds=0)


@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX 组与实例退出证据')
@pytest.mark.parametrize('coverage', [True, False, None])
def test_script_late_probe_needs_complete_coverage_and_original_instances(monkeypatch, coverage):
    from types import SimpleNamespace

    from agent_py_agent.agent.tooling import process_registry as registry
    from agent_py_agent.agent.workflows import script_runner as module

    process = SimpleNamespace(pid=70, returncode=None, poll=lambda: None)
    lease = SimpleNamespace(exit_confirmed=True, exit_probe=None)
    retained = []
    group_gone = False
    descendant_gone = False
    monkeypatch.setattr(registry.process_registry, 'retain_child_reap', retained.append)
    monkeypatch.setattr(module, '_script_group_gone', lambda pid: group_gone)
    monkeypatch.setattr(registry, '_process_instance_terminated',
                        lambda pid, birth: (pid, birth) == (71, 'original-birth') and descendant_gone)
    receipt = {'unresolved_pids': [71], 'unresolved_instances': [{'pid': 71, 'birth_token': 'original-birth'}]}
    if coverage is not None:
        receipt['tree_observation_complete'] = coverage
    cleanup = {'tree_observation_complete': coverage, 'termination': receipt}
    module._record_script_lease_exit(lease, process, cleanup)
    assert retained == [process]
    assert lease.exit_confirmed is False and lease.exit_probe() is False
    process.returncode = -9
    descendant_gone = True
    assert lease.exit_probe() is False
    group_gone = True
    descendant_gone = False
    assert lease.exit_probe() is False
    descendant_gone = True
    assert lease.exit_probe() is (coverage is True)


@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX 原组号观察')
@pytest.mark.parametrize('group_gone', [True, False, None])
def test_reaped_group_scope_observes_original_group_without_signalling(monkeypatch, group_gone):
    from types import SimpleNamespace

    from agent_py_agent.agent.workflows import script_runner as module

    process = SimpleNamespace(pid=70, returncode=0)
    probes = []

    def observe(pgid, signal):
        probes.append((pgid, signal))
        if group_gone is True:
            raise ProcessLookupError
        if group_gone is None:
            raise PermissionError

    def reject_termination(process, **_facts):
        pytest.fail('不能向已回收组长的进程组发送终止信号')

    monkeypatch.setattr(module.os, 'killpg', observe)
    monkeypatch.setattr(module, '_terminate', reject_termination)
    cleanup = module._cleanup_process(process)
    assert probes == [(70, 0)]
    if group_gone is True:
        assert cleanup == {}
    else:
        assert cleanup['effect_outcome'] == 'unknown' and cleanup['leader_exited'] is True
        assert cleanup['group_gone'] is group_gone and cleanup['tree_observation_complete'] is False


@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX 原组号观察')
@pytest.mark.parametrize('birth', [None, ''])
def test_script_tree_scope_does_not_recapture_identity_after_leader_reap(monkeypatch, birth):
    import subprocess
    import sys

    from agent_py_agent.agent.tooling import process_registry as registry
    from agent_py_agent.agent.workflows import script_runner as module

    def reject_new_birth(pid):
        pytest.fail('已回收 Popen 的 PID 不能重新绑定出生身份')

    monkeypatch.setattr(registry, 'capture_owned_process_birth', reject_new_birth)
    with subprocess.Popen([sys.executable, '-B', '-S', '-c', 'pass'], start_new_session=True) as process:
        assert process.wait(timeout=5) == 0
        cleanup = module._cleanup_process(process, birth=birth, require_tree_coverage=True)

    assert cleanup['group_gone'] is True and cleanup['tree_observation_complete'] is False
    assert cleanup['termination']['method'] == 'identity_unavailable'
    assert cleanup['error_code'] == 'SCRIPT_CLEANUP_ERROR' and cleanup['effect_outcome'] == 'unknown'
