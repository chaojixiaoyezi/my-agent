"""真实stage/store/history上的依赖回放；执行器使用受控内存样本，不声称OS沙箱端到端。"""
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import AccessTarget, AssetDescriptor, IOContract
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.capability.asset_evolution_replay import (
    evolution_contract_matches,
    replay_evolution_candidate,
)
from agent_py_agent.agent.capability.asset_promotion import bind_promotion_host
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_policy import resolve_effective_owner_policy
from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home, home_paths_with_owner
from agent_py_agent.agent.workflows.models import StepExecutionRecord


# LLM: 只执行测试内自建代码；真实staging权限/清理和store协议仍照常运行。
# 类用途: 在进程内验证候选行为，避免测试依赖本机sandbox后端。
class InProcessReplayRunner:
    # LLM: staging与sandbox配置必须由产品传入，不接受关闭隔离的测试捷径。
    # 函数用途: 绑定临时store。
    def __init__(self, home, *, use_sandbox, restrict_to_roots):
        assert use_sandbox and restrict_to_roots
        self.store = ScriptStore(home)

    # LLM: 代码仅为本测试fixture；不载入宿主文件、凭据或网络。
    # 函数用途: 执行测试函数main并保留真实返回值。
    def run_script(self, script_id, inputs):
        namespace = {'__name__': 'test_module'}
        try:
            exec(compile(self.store.get_script(script_id)['code'], '<fixture>', 'exec'), namespace)
            return SimpleNamespace(ok=True, output_data=namespace['main'](inputs), error_code='')
        except ValueError:
            return SimpleNamespace(ok=False, output_data={}, error_code='SCRIPT_OUTPUT_INVALID')


@pytest.fixture
def bound_replay_owner(tmp_path):
    owner = ensure_owner_home(tmp_path)
    paths = home_paths_with_owner(home_paths(tmp_path), owner)
    with bind_promotion_host(SimpleNamespace(home_paths=paths, owner_policy=resolve_effective_owner_policy(paths))):
        yield owner.home_dir


# LLM: input/output来自同一StepExecutionRecord，含敏感样本仅留临时工作区。
# 函数用途: 构造可回放成功记录。
def replay_sample(value=3):
    return StepExecutionRecord('step1', 'check', 'deterministic_script', 'succeeded', 1, 2, 1, False,
                               script_id='sample', input_snapshot={'x': value, 'private_input': 'sample-input-only'},
                               output_snapshot={'result': value + 1})


# LLM: 非网络脚本必须精确等价，不能只核存在某个输出键。
# 函数用途: 验证通过与输出变化的失败结论。
@pytest.mark.parametrize('offset,expected', [(1, 'passed'), (2, 'failed')])
def test_exact_replay(bound_replay_owner, offset, expected):
    descriptor = AssetDescriptor('sample', 'script', 'sample', io_contract=IOContract(outputs=('result',), output_types={'result': 'integer'}))
    code = f'def main(inputs):\n    return {{"result": inputs["x"] + {offset}}}\n'
    verdict = replay_evolution_candidate(bound_replay_owner, 'sample', code, descriptor, samples=[replay_sample()],
                                         has_dependents=True, runner_factory=InProcessReplayRunner)
    assert verdict['verdict'] == expected and verdict['replayed'] == 1
    assert 'sample-input-only' not in json.dumps(verdict)
    assert not list((bound_replay_owner / 'data' / 'skill_learning').glob('_stage_*'))


# LLM: 网络依赖只做合同检查且保持inconclusive，不能用一份样本签兼容。
# 函数用途: 验证网络降为提案的硬门。
def test_network_contract_only(tmp_path):
    descriptor = AssetDescriptor('sample', 'script', 'sample',
        access_targets=(AccessTarget('local', 'http', 'https://example.invalid'),),
        io_contract=IOContract(outputs=('result',), output_types={'result': 'integer'}))
    verdict = replay_evolution_candidate(tmp_path, 'sample', 'pass\n', descriptor,
                                         samples=[replay_sample()], has_dependents=True)
    assert verdict['verdict'] == 'inconclusive' and verdict['replayed'] == 0
    assert evolution_contract_matches({'result': True}, descriptor.io_contract.to_dict()) is False
