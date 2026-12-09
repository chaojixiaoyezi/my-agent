"""R3 存量描述回填：请求队列、车道只选择、后台生成（模型桩/模板兜底）、CAS 跳过、两类 owner、每遍上限。"""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets import description_backfill as queue
from agent_py_agent.agent.assets import description_backfill_pass as backfill
from agent_py_agent.agent.assets.asset_description import description_view
from agent_py_agent.agent.assets.asset_descriptions import set_asset_description
from agent_py_agent.agent.assets.description_scope import (
    read_description_block,
    skill_description_fields,
)
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.assets.skill_adapter import get_owner_skill_descriptor
from agent_py_agent.agent.assets.workflow_store import (
    WorkflowDefinition,
    WorkflowStepSpec,
    WorkflowStore,
)
from agent_py_agent.agent.scheduler.monitor_state import monitor_description_block
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.scheduler.tool import ScheduleTool
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_asset_graph_s1_monitor import _EVERY, _turn
from agent_py_agent.tests.test_scheduler_tool import _Snapshot

BASE = 1_800_000_000.0


@pytest.fixture(autouse=True)
def _fresh_state(monkeypatch):
    for name in ('_NEXT_CHECK', '_NEXT_SCAN', '_INFLIGHT', '_NO_MODEL_SINCE'):
        monkeypatch.setattr(backfill, name, {})


# LLM: 本进程第一次见到 owner 只登记到期戳（预热，不选资产、不提交），一个间隔后才检查；用例先预热到 BASE。
# 函数用途: 预热一个 owner 的回填到期戳并断言预热不提交任何作业。
def _warm(agent, home, submit):
    result = backfill.run_owner_description_backfill(
        agent, home, now=BASE - backfill.DESCRIPTION_BACKFILL_INTERVAL_SECONDS, submit=submit)
    assert result == {'executed': False, 'reason': 'warming_up'}


# LLM: 两类真实 owner 布局：本机 main 与飞书作用域 owner；调度仓库 owner 身份与线上 store.json 同形。
# 函数用途: 建立一个 owner 并返回 (根目录, 调度 owner 三元组)。
def _owner(tmp_path, kind):
    if kind == 'main':
        return ensure_owner_home(tmp_path).home_dir, ('local', 'main', 'local/main')
    home = ensure_owner_home(tmp_path, OwnerIdentity.provider_user('feishu', 'ou_bob')).home_dir
    return home, ('feishu', 'user', 'providers/feishu/users/ou_bob')


# LLM: 工作流、脚本直接走原存储保存（不进描述作用域 = 存量无描述）；skill 只写没有 description 的 SKILL.md。
# 函数用途: 种下一批没有描述的资产。
def _seed(home, *, workflows=2, scripts=2, skills=1):
    for index in range(scripts):
        ScriptStore(home).save_script(AssetDescriptor(f'script_{index}', 'script', f'脚本{index}'), f"print({index})\n")
    for index in range(workflows):
        steps = (WorkflowStepSpec('run', '跑一轮', 'deterministic_script', script_id='script_0'),)
        WorkflowStore(home).save_workflow(WorkflowDefinition(AssetDescriptor(f'flow_{index}', 'workflow', f'流程{index}'), steps))
    for index in range(skills):
        directory = home / 'skills' / f'skill_{index}'
        directory.mkdir(parents=True)
        (directory / 'SKILL.md').write_text(f'---\nname: 技能{index}\n---\n\n# 方法\n先查再判。\n', encoding='utf-8')


# LLM: 经 S1 调度工具新建（必须带描述），再删掉描述旁路文件，模拟升级前或回退期间建的无描述监控。
# 函数用途: 种一个没有描述的调度监控，返回 job_id。
def _monitor(home, owner, *, keep=False):
    from agent_py_agent.agent.conversation.models import ConversationThread
    from agent_py_agent.agent.conversation.store import ConversationStore

    store = ConversationStore(home / 'conversation')
    store.threads.write(ConversationThread(thread_id='thread-1', canonical_user_id='user-1'))
    repository = SchedulerRepository(home / 'data' / 'scheduler', owner_provider=owner[0], owner_kind=owner[1],
                                     owner_id=owner[2], default_timezone='Asia/Shanghai')
    agent = SimpleNamespace(scheduler_repository=repository, config=SimpleNamespace(timezone='Asia/Shanghai'),
                            conversation_store=store, current_skill_snapshot=lambda: _Snapshot())
    _turn(agent)
    result = ScheduleTool(agent).execute({'action': 'create', 'name': '邮箱巡检', 'prompt': '检查邮箱并删除广告',
                                          'description': '临时描述', **_EVERY, '__tool_call_id': 'c1'})
    assert result.ok, result.output
    job_id = json.loads(result.output)['job']['job_id']
    if not keep:
        (repository.root / 'descriptions' / f'{job_id}.json').unlink()
    return job_id


def _agent(home):
    return SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=home))


# LLM: 模型桩挂在 W1 调用的辅助模型入口上；fail=True 时抛错，验证模板兜底。
# 函数用途: 替换辅助模型调用并记录收到的提示词。
def _model(monkeypatch, *, fail=False):
    from agent_py_agent.agent.conversation import auxiliary_model_call

    prompts = []

    def fake(request):
        prompts.append(request.prompt)
        if fail:
            raise RuntimeError('model down')
        return SimpleNamespace(text='【用途】按定义完成巡检。\n【步骤】先跑脚本再判定。', truncated=False, tool_use_blocks=None,
                               runtime_status='ok')

    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', fake)
    return prompts


def _jobs():
    jobs = []
    return jobs, jobs.append


def _sources(home):
    from agent_py_agent.agent.assets.asset_graph_reads import description_states

    return {(row['kind'], row['id']): row['source'] for row in description_states(home)}


def test_request_queue_is_idempotent_bounded_and_validated(tmp_path):
    home, _ = _owner(tmp_path, 'main')
    queue.request_description(home, 'script', 'run_round', reason='自动固化')
    first = queue.pending_requests(home)
    queue.request_description(home, 'script', 'run_round', reason='自动固化')
    assert queue.pending_requests(home) == first and first[0]['purpose'] == 'promotion'
    queue.request_description(home, 'script', 'run_round', purpose='switch')
    assert [row['purpose'] for row in queue.pending_requests(home)] == ['switch']
    for index in range(queue.DESCRIPTION_REQUEST_MAX_FILES + 5):
        queue.request_description(home, 'skill', f'技能-{index}')
    assert len(queue.pending_requests(home)) == queue.DESCRIPTION_REQUEST_MAX_FILES
    with pytest.raises(ValueError, match='ASSET_KIND_INVALID'):
        queue.request_description(home, 'tool', 'x')
    with pytest.raises(ValueError, match='INVALID_SCHEMA'):
        queue.request_description(home, 'script', '../x')
    with pytest.raises(ValueError, match='INVALID_SCHEMA'):
        queue.request_description(home, 'script', 'x', purpose='other')
    request = queue.pending_requests(home)[0]
    for _ in range(queue.DESCRIPTION_REQUEST_ATTEMPTS_COUNT - 1):
        queue.finish_request(home, request, done=False)
        request = next(row for row in queue.pending_requests(home) if row['id'] == request['id'])
    queue.finish_request(home, request, done=False)
    assert all(row['id'] != request['id'] for row in queue.pending_requests(home))


def test_main_owner_pass_selects_on_lane_and_writes_model_text_in_background(tmp_path, monkeypatch):
    home, owner = _owner(tmp_path, 'main')
    _seed(home)
    job_id = _monitor(home, owner)
    prompts = _model(monkeypatch)
    submitted, submit = _jobs()
    _warm(_agent(home), home, submit)
    assert submitted == []
    result = backfill.run_owner_description_backfill(_agent(home), home, now=BASE, submit=submit)
    assert result == {'executed': True, 'selected': 5, 'model': True, 'scanned': True}
    assert prompts == [] and all(source == 'none' for source in _sources(home).values())
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 1, submit=submit)['reason'] == 'not_due'
    submitted[0]()
    assert len(prompts) == 5 and not backfill._INFLIGHT
    block = monitor_description_block(home, job_id)
    assert description_view(block)['source'] == 'agent' and block['history'][-1]['summary'].startswith('R3 回填：agent')
    assert read_description_block(home, 'workflow', 'flow_0')['text'].startswith('【用途】按定义完成巡检')
    sources = _sources(home)
    assert list(sources.values()).count('none') == 1
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 901, submit=submit)['selected'] == 1
    submitted[1]()
    assert 'none' not in _sources(home).values()
    assert backfill._NEXT_SCAN[str(home.absolute())] == BASE + 901 + backfill.DESCRIPTION_BACKFILL_IDLE_SECONDS
    idle = backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 1802, submit=submit)
    assert idle == {'executed': False, 'reason': 'idle', 'scanned': False}


# 飞书作用域 owner：Gateway 传入的是本机 main 的 agent，不能借它的模型和账；池里没有该 owner 常驻的 agent 时先不回填，
#   等满 DESCRIPTION_BACKFILL_MODEL_WAIT_SECONDS 才按模板写；模型调用失败同样回落模板。
def test_feishu_owner_waits_for_its_own_agent_then_uses_template_and_model_failure_falls_back(tmp_path, monkeypatch):
    main, _ = _owner(tmp_path, 'main')
    home, owner = _owner(tmp_path, 'feishu')
    _seed(home, workflows=1, scripts=1, skills=1)
    job_id = _monitor(home, owner)
    prompts = _model(monkeypatch, fail=True)
    submitted, submit = _jobs()
    _warm(_agent(main), home, submit)
    deferred = backfill.run_owner_description_backfill(_agent(main), home, now=BASE, submit=submit)
    assert deferred == {'executed': False, 'reason': 'model_deferred'} and submitted == []
    assert all(source == 'none' for source in _sources(home).values())
    late = BASE + backfill.DESCRIPTION_BACKFILL_MODEL_WAIT_SECONDS
    result = backfill.run_owner_description_backfill(_agent(main), home, now=late, submit=submit)
    assert result['model'] is False and result['selected'] == 4
    submitted[0]()
    assert prompts == []
    assert 'none' not in _sources(home).values()
    block = monitor_description_block(home, job_id)
    assert '（这段说明由系统按定义自动生成。）' in block['text'] and '模板' in block['history'][-1]['summary']
    other, _ = _owner(tmp_path / 'other', 'main')
    _seed(other, workflows=1, scripts=0, skills=0)
    _warm(_agent(other), other, submit)
    backfill.run_owner_description_backfill(_agent(other), other, now=BASE, submit=submit)
    submitted[1]()
    assert len(prompts) == 1
    assert '模板' in read_description_block(other, 'workflow', 'flow_0')['history'][-1]['summary']


# 飞书作用域 owner 自己的 agent 在 Gateway owner 池里常驻时，用它（不是本机 main 的 agent）写模型描述。
def test_feishu_owner_uses_its_resident_pool_agent_for_model_text(tmp_path, monkeypatch):
    main, _ = _owner(tmp_path, 'main')
    home, owner = _owner(tmp_path, 'feishu')
    _seed(home, workflows=1, scripts=0, skills=0)
    prompts = _model(monkeypatch)
    submitted, submit = _jobs()
    resident = _agent(home)
    base = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=main),
                           _owner_pool=SimpleNamespace(active_agents=lambda: [_agent(main / 'x'), resident]))
    _warm(base, home, submit)
    result = backfill.run_owner_description_backfill(base, home, now=BASE, submit=submit)
    assert result['model'] is True and result['selected'] == 1
    submitted[0]()
    assert len(prompts) == 1
    block = read_description_block(home, 'workflow', 'flow_0')
    assert block['text'].startswith('【用途】按定义完成巡检') and 'agent' in block['history'][-1]['summary']


# 后台作业在本线程上下文里绑定 owner 当前选中的模型档案（后台只给 workspace-write：inherited=True），生成完解除；
#   档案解析不了时不绑，照常调用（模型失败回落模板）。
def test_background_job_binds_the_owner_selected_model_around_generation(tmp_path, monkeypatch):
    from contextlib import contextmanager

    from agent_py_agent.agent.conversation import auxiliary_model_call
    from agent_py_agent.agent.settings import model_profiles, model_scope

    home, _ = _owner(tmp_path, 'main')
    _seed(home, workflows=1, scripts=0, skills=0)
    agent, bound, seen = _agent(home), [], []
    monkeypatch.setattr(model_profiles, 'selected_model_config', lambda owner_agent, profile_id=None: ('selected', owner_agent))
    monkeypatch.setattr(model_scope, 'prepare_model_dependencies',
                        lambda owner_agent, config, inherited=False: ('dependencies', config, inherited))

    @contextmanager
    def scope(owner_agent, dependencies):
        bound.append(dependencies)
        yield
        bound.append('released')

    def fake(request):
        seen.append(list(bound))
        return SimpleNamespace(text='【用途】按定义完成巡检。', truncated=False, tool_use_blocks=None, runtime_status='ok')

    monkeypatch.setattr(model_scope, 'model_dependencies_scope', scope)
    monkeypatch.setattr(auxiliary_model_call, 'generate_auxiliary_model_response', fake)
    submitted, submit = _jobs()
    _warm(agent, home, submit)
    assert backfill.run_owner_description_backfill(agent, home, now=BASE, submit=submit)['model'] is True
    submitted[0]()
    assert seen == [[('dependencies', ('selected', agent), True)]] and bound[-1] == 'released'
    monkeypatch.setattr(model_profiles, 'selected_model_config', lambda *args, **kwargs: (_ for _ in ()).throw(
        model_profiles.ModelProfileError('未选模型', reason='profile_not_found')))
    other, _ = _owner(tmp_path / 'other', 'main')
    _seed(other, workflows=1, scripts=0, skills=0)
    _warm(_agent(other), other, submit)
    backfill.run_owner_description_backfill(_agent(other), other, now=BASE, submit=submit)
    submitted[1]()
    assert len(seen) == 2 and seen[1] == [('dependencies', ('selected', agent), True), 'released']


def test_cas_skip_never_replaces_user_text_and_skips_changed_assets(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path, 'main')
    _seed(home, workflows=2, scripts=1, skills=0)
    _model(monkeypatch)
    submitted, submit = _jobs()
    _warm(_agent(home), home, submit)
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE, submit=submit)['selected'] == 3
    set_asset_description(home, 'workflow', 'flow_0', '用户写的描述', by_kind='user')
    current = WorkflowStore(home).get_workflow('flow_1')
    WorkflowStore(home).save_workflow(current, expected_revision=current.descriptor.revision)
    submitted[0]()
    assert read_description_block(home, 'workflow', 'flow_0')['text'] == '用户写的描述'
    assert read_description_block(home, 'workflow', 'flow_1') is None
    assert read_description_block(home, 'script', 'script_0')['source'] == 'agent'
    item = backfill.select_backfill_work(home.absolute(), limit=5, scan=True)[0][0]
    assert item['id'] == 'flow_1' and item['description_revision'] == 0
    set_asset_description(home, 'workflow', 'flow_1', '用户后写', by_kind='user')
    assert backfill._write(home.absolute(), item, '模板', 'R3') == 'skipped_changed'
    assert read_description_block(home, 'workflow', 'flow_1')['text'] == '用户后写'


def test_requests_rewrite_agent_text_drop_user_and_missing(tmp_path, monkeypatch):
    home, _ = _owner(tmp_path, 'main')
    _seed(home, workflows=1, scripts=2, skills=1)
    set_asset_description(home, 'script', 'script_0', '自动固化时的模板描述', by_kind='agent')
    set_asset_description(home, 'script', 'script_1', '用户的描述', by_kind='user')
    set_asset_description(home, 'workflow', 'flow_0', 'agent 描述', by_kind='agent')
    set_asset_description(home, 'skill', 'skill_0', 'agent 描述', by_kind='agent')
    queue.request_description(home, 'script', 'script_0', reason='固化')
    queue.request_description(home, 'script', 'script_1')
    queue.request_description(home, 'workflow', 'missing_flow')
    _model(monkeypatch)
    submitted, submit = _jobs()
    _warm(_agent(home), home, submit)
    result = backfill.run_owner_description_backfill(_agent(home), home, now=BASE, submit=submit)
    assert result['selected'] == 1
    submitted[0]()
    block = read_description_block(home, 'script', 'script_0')
    assert block['source'] == 'agent' and block['history'][-1]['summary'].startswith('自动固化后重写描述')
    assert read_description_block(home, 'script', 'script_1')['text'] == '用户的描述'
    assert queue.pending_requests(home) == []
    descriptor = get_owner_skill_descriptor(home, 'skill_0')
    assert skill_description_fields(descriptor)['description_source'] == 'agent'


def test_per_pass_bound_disabled_switch_and_capacity(tmp_path, monkeypatch):
    from agent_py_agent.agent.capability import runtime_config_reload

    home, _ = _owner(tmp_path, 'main')
    _seed(home, workflows=4, scripts=4, skills=0)
    settings = SimpleNamespace(asset_description_backfill_enabled=True, asset_description_backfill_max_assets=3)
    monkeypatch.setattr(runtime_config_reload, 'capability_config_for_agent', lambda agent: settings)
    submitted, submit = _jobs()
    _warm(_agent(home), home, submit)
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE, submit=submit)['selected'] == 3
    backfill._INFLIGHT.clear()
    settings.asset_description_backfill_enabled = False
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 901, submit=submit)['reason'] == 'disabled'
    settings.asset_description_backfill_enabled = True
    for index in range(backfill.DESCRIPTION_BACKFILL_INFLIGHT_COUNT):
        backfill._INFLIGHT[f'other-{index}'] = object()
    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 1802, submit=submit)['reason'] == 'capacity'
    backfill._INFLIGHT.clear()

    def broken(job):
        raise RuntimeError('pool closed')

    assert backfill.run_owner_description_backfill(_agent(home), home, now=BASE + 1802, submit=broken)['reason'] == 'failed'
    assert not backfill._INFLIGHT
