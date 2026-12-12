"""模型只提修复，原调度、脚本、审批、飞书投递和 TUI 消息链共同收口。"""
import json
import time
import uuid
from dataclasses import replace

import pytest

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.revision_history import read_script_repair
from agent_py_agent.agent.assets.script_store import ScriptStore, _logic_ref
from agent_py_agent.agent.backends import ModelResponse
from agent_py_agent.agent.backends.base import EchoBackend
from agent_py_agent.agent.conversation import (
    BackgroundMainAgentRuntime,
    BackgroundMainAgentScheduler,
)
from agent_py_agent.agent.conversation.background_delivery import flush_attention
from agent_py_agent.agent.scheduler.execution_policy import resolve_execution_target
from agent_py_agent.agent.scheduler.monitor_state import MonitorAssetChange
from agent_py_agent.agent.scheduler.repository import (
    SchedulerConflictError,
    SchedulerJobCreateRequest,
)
from agent_py_agent.tests import test_space_shared_credential_pool as spaces
from agent_py_agent.tests.test_monitor_pre_script_e2e import _create_monitor, _save_script
from agent_py_agent.tests.test_scheduler_runtime import _RetryDelivery

_BROKEN = 'raise SystemExit(3)\n'
_TRANSIENT = '''
from pathlib import Path
marker = Path("attempt")
if not marker.exists():
    marker.touch()
    raise SystemExit(1)
'''
_FIXED = 'print("", end="")\n'
_LEAK = '''
import json, os, pathlib
with open(os.environ["MY_AGENT_CREDENTIAL_FILE"]) as f:
    pathlib.Path("cursor").write_text(json.load(f)["values"]["secret"])
'''
_LARGE = '''
with open("cursor", "wb") as f:
    f.seek(9 * 1024 * 1024)
    f.write(b"1")
'''


class _Recorder(EchoBackend):
    name = 'repair-test'

    def __init__(self, code, effects):
        self.effects = effects
        self.code = code
        self.prompts = []

    def generate(self, prompt, **kwargs):
        self.prompts.append(str(kwargs.get('messages')) + str(prompt))
        if self.code is None:
            return ModelResponse(text='上游暂时不可用。', backend=self.name)
        text = '已提交修复。'
        if len(self.prompts) == 1:
            payload = {'action': 'save', 'effects': self.effects, 'script_id': 'probe',
                       'description': '修好巡检，只保存进度', 'code': self.code}
            return ModelResponse(text='', backend=self.name, tool_use_blocks=[
                {'id': 'repair', 'name': 'scripts', 'input': payload}])
        return ModelResponse(text=text, backend=self.name)


def _foreground(space):
    if space.kind == 'user':
        spaces._as(space, space.actor)
    else:
        spaces._release(space)
        agent = space.agent
        store = agent.conversation_store
        thread = store.threads.get_or_create({'channel': 'tui', 'canonical_user_id': 'local',
            'channel_conversation_id': 'local', 'owner_id': agent.home_paths.owner_id,
            'owner_home': str(agent.home_paths.owner_home_dir)})
        request = uuid.uuid4().hex
        store.tasks.bind({'thread_id': thread.thread_id, 'task_id': request, 'goal': '巡检', 'status': 'active'})
        store.claims.acquire({'thread_id': thread.thread_id, 'task_id': request, 'reason': 'thread_goal_continue'})
        agent._current_run_params = RunParams(request_id=request, task_id=request, run_id=request, source='gateway',
            task_attributes={'conversation_thread_id': thread.thread_id})
    return space.agent._current_run_params.task_attributes['conversation_thread_id']


@pytest.mark.parametrize(('case', 'kind'), [
    *((case, kind) for case in ('pre', 'fixed', 'quarantine', 'incomplete', 'threshold', 'conflict', 'transient')
      for kind in ('user', 'main')),
    *((case, kind) for case in ('receipt', 'edited') for kind in ('user', 'main')),
    ('pause', 'user'),
])
def test_script_repair_through_scheduler(tmp_path, kind, case, monkeypatch):
    space = spaces._space(tmp_path, kind)
    agent = space.agent
    repo = agent.scheduler_repository
    home = agent.home_paths.owner_home_dir
    targets = []
    if case in ('quarantine', 'incomplete'):
        spaces._submit(space, spaces.PORTAL, secret=spaces._secret(kind, 'repair'))
        targets.append(spaces.PORTAL)
    thread = _foreground(space)
    broken = {'quarantine': _LEAK, 'incomplete': _LARGE, 'transient': _TRANSIENT}.get(case, _BROKEN)
    if case == 'fixed':
        ScriptStore(home).save_script(AssetDescriptor('probe', 'script', '巡检', metadata={'effects': 'read_only'}), broken)
        target, _ = resolve_execution_target(agent, {'kind': 'script', 'asset_id': 'probe'})
        job_id = repo.create_job(SchedulerJobCreateRequest(
            name='固定巡检', prompt='巡检', thread_id=thread, source_thread_id=thread, execution_target=target,
            creator={'local': True} if kind == 'main' else {'channel': 'feishu', 'actor_id': space.actor},
            schedule={'kind': 'every', 'every_seconds': 600, 'anchor_at': time.time(), 'timezone': 'UTC'},
            asset_change=MonitorAssetChange(description='固定脚本巡检')))[0]['job_id']
    else:
        _save_script(space, 'probe', broken)
        job_id = _create_monitor(space, 'probe', targets)
    if case == 'threshold':
        repo.update_job(job_id, patch={'policy': {'failure_pause_after': 1}},
                        expected_version=repo.get_job(job_id)['version'])
    spaces._release(space)
    channels = agent.delivery_service = _RetryDelivery()
    channels.status = 'sent' if kind == 'user' else 'not_applicable'
    agent.scheduler_service.monitor_jitter_window_seconds = 0
    fixed = {'fixed': 'print(\'{"ok":true}\')\n', 'incomplete': 'open("cursor", "w").write("1")\n'}.get(case, _FIXED)
    model = agent.backend = _Recorder(None if case == 'transient' else fixed, "external" if case == "incomplete" else "read_only")
    runtime = BackgroundMainAgentRuntime(agent=agent, store=agent.conversation_store, channels=channels)
    scheduler = BackgroundMainAgentScheduler({'runtime': runtime, 'store': runtime.store,
                                             'scheduler_service': agent.scheduler_service})

    def tick():
        at = repo.get_job(job_id)['next_run_at']
        agent.scheduler_service.enqueue_ready_runs(now=at)
        scheduler.tick(now=at + 1)

    def messages():
        if kind == 'user':
            return [env.content for _, env, _ in channels.attempts]
        return [row.content for row in runtime.store.messages.recent(thread, limit=20) if row.role == 'assistant' and row.content]

    legacy = home / 'data/asset_evolution/drafts/script/probe.json'
    legacy.parent.mkdir(parents=True, exist_ok=True)
    old = b'{"schema_version":"asset_draft.v1","kind":"script","asset_id":"probe"}'
    legacy.write_bytes(old)
    tick()
    assert legacy.read_bytes() == old
    history, errors = repo.history(job_id=job_id)
    job = repo.get_job(job_id)
    assert not errors and len(history) == 1, (errors, len(history), len(model.prompts))
    row = history[0]
    assert row['status'] == 'failed' and job['consecutive_failures'] == 1
    assert row['error_code'] == {'quarantine': 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED',
                                 'incomplete': 'SCRIPT_DRAWER_SCAN_INCOMPLETE'}.get(case, 'SCRIPT_EXIT_NONZERO')
    if case == 'transient':
        assert row['pre_script_observation']['exit_code'] == 1 and len(model.prompts) == 1
        assert not row.get('script_repair') and read_script_repair(home, 'probe') == (None, {})
        assert job['status'] == 'active' and not job.get('script_repair')
        assert job['failure_streak']['count'] == job['attention']['episode']['count'] == 1
        assert len(messages()) == 1 and job['attention']['last_sent']['event'] == 'first_failure'
        tick()
        recovered = repo.get_job(job_id)
        assert recovered['last_run_status'] == 'done' and recovered['consecutive_failures'] == 0
        assert not recovered['attention'].get('episode') and len(model.prompts) == 1
        return
    assert any('ASSET_CHANGE_APPROVAL_REQUIRED' in p for p in model.prompts)
    draft, proposal = read_script_repair(home, 'probe')
    assert draft and draft['code'] == fixed
    assert all(job['script_repair'][key] == draft[key] for key in ('payload_blob', 'code_sha256'))
    prior = ScriptStore(home).get_script('probe')
    assert proposal['base_revision'] == prior['revision'] and proposal['base_logic'] == _logic_ref(prior)
    assert job['status'] == 'paused' and job['paused_reason'] == 'script_repair'
    assert ScriptStore(home).get_script('probe')['code'] == broken
    question, = messages()
    assert all(word in question for word in ('同意修改', '以后自动修', '先暂停'))
    if targets:
        assert '账号密码' in question and 'cursor' not in question
        assert ('已隔离' if case == 'quarantine' else '无法确认') in question
        assert not any(s in question or s in ''.join(model.prompts) for s in space.secrets)
    count = len(model.prompts)
    tick()
    assert len(model.prompts) == count and messages() == [question]
    with pytest.raises(SchedulerConflictError):
        repo.reserve_manual_run(job_id)
    if case == 'conflict':
        from agent_py_agent.agent.tooling import scripts_tool

        # 同一脚本的第二个监控也提出修改。原草稿已经读到，随后辅助视图暂时失读。
        other, _ = repo.create_job(SchedulerJobCreateRequest(
            name='另一巡检', prompt='检查进度', thread_id=thread, source_thread_id=thread, pre_script='probe',
            creator=job['creator'], schedule=job['schedule']))
        model.prompts.clear()
        model.code = 'print(42)\n'
        reads = []
        def read_once(owner_home, ref):
            if ref == 'probe':
                if reads:
                    raise OSError('暂时无法读取草稿')
                reads.append(ref)
            return read_script_repair(owner_home, ref)

        with monkeypatch.context() as patch:
            patch.setattr(scripts_tool, 'read_script_repair', read_once)
            scheduler.tick(now=other['next_run_at'] + 1)
        assert reads and len(model.prompts) == 2
        assert read_script_repair(home, 'probe') == (draft, proposal)
        assert ScriptStore(home).get_script('probe')['code'] == broken
        second = repo.get_job(other['job_id'])
        assert second['status'] == 'active' and second['last_run_status'] == 'failed'
        assert not second.get('script_repair') and repo.get_job(job_id)['script_repair'] == job['script_repair']
        return
    if case == 'pre':
        from agent_py_agent.agent.scheduler.monitor_attention import rearm_notices

        reminder, = repo.get_job(job_id)['attention']['notices']
        assert reminder['reminder']
        # 本人发言或渠道恢复应唤起失败重投，不能把次日的提醒提前到本次会话。
        repo.update_job_attention(job_id, lambda current: rearm_notices(current, force=True))
        for delta in (-1, 0, 86401):
            assert flush_attention(agent, job_id, now=reminder['retry_at'] + delta)
            assert len(messages()) == (1 if delta < 0 else 2)
        assert len(model.prompts) == count
    _foreground(space)

    def scripts(**params):
        result = spaces._tool(space, 'scripts', {'script_id': 'probe', **params})
        assert result.ok, result.output
        return json.loads(result.output)
    repair, = scripts(action='view')['pending_repairs']
    assert repair['job_id'] == job_id and repair['run_id'] == row['run_id']
    choice = {'job_id': job_id, 'run_id': row['run_id'], 'decision': 'approve'}
    if case == 'pause':
        bound = agent._current_run_params
        agent._current_run_params = replace(bound, source='background_main_agent')
        refused = spaces._tool(space, 'scripts', {'action': 'save', 'script_id': 'probe', 'repair': choice})
        assert not refused.ok and refused.error_code == 'ASSET_CHANGE_APPROVAL_REQUIRED'
        agent._current_run_params = bound
        scripts(action='save', effects='read_only', description='用户手动修改', code='print(7)\n')
        stale = spaces._tool(space, 'scripts', {'action': 'save', 'script_id': 'probe', 'repair': choice})
        assert not stale.ok and stale.error_code == 'ASSET_REVISION_CONFLICT'
        scripts(action='save', repair={**choice, 'decision': 'pause'})
        paused = repo.get_job(job_id)
        assert paused['status'] == 'paused' and not paused.get('script_repair') and not paused['attention']['notices']
        assert ScriptStore(home).get_script('probe')['code'] == 'print(7)\n'
        assert not read_script_repair(home, 'probe')[0]
        return
    if case in ('receipt', 'edited'):
        from agent_py_agent.agent.scheduler.monitor_attention import record_notice_results
        from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool

        publish = ScriptsTool._save

        def interleave(tool, params, old):
            saved = publish(tool, params, old)
            current = repo.get_job(job_id)
            if case == 'receipt':
                reminder, = current['attention']['notices']
                repo.update_job_attention(job_id, lambda live: record_notice_results(
                    live, {reminder['notice_id']: 'sent'}, now=reminder['retry_at']))
            else:
                repo.update_job(job_id, patch={'prompt': '调整后的巡检'}, expected_version=current['version'])
            return saved

        monkeypatch.setattr(ScriptsTool, '_save', interleave)
        if case == 'edited':
            result = spaces._tool(space, 'scripts', {'action': 'save', 'script_id': 'probe',
                                                    'repair': {**choice, 'decision': 'auto'}})
            assert not result.ok and result.error_code == 'TOOL_OPERATION_OUTCOME_UNKNOWN'
            assert json.loads(result.output)['reported_error_code'] == 'SCHEDULER_REPAIR_RESUME_FAILED'
            assert ScriptStore(home).get_script('probe')['code'] == fixed
            changed = repo.get_job(job_id)
            assert changed['status'] == 'paused' and changed['prompt'] == '调整后的巡检'
            assert not changed.get('allow_self_repair') and not changed.get('script_repair')
            return
    decision = 'auto' if case == 'fixed' else 'approve'
    scripts(action='save', repair={**choice, 'decision': decision})
    assert not read_script_repair(home, 'probe')[0] and legacy.read_bytes() == old
    if case == 'pre' and kind == 'user':
        replay = spaces._tool(space, 'scripts', {'action': 'save', 'script_id': 'probe',
                                                'repair': {**choice, 'decision': 'auto'}})
        assert not replay.ok and replay.error_code == 'ASSET_REVISION_CONFLICT'
    assert ScriptStore(home).get_script('probe')['code'] == fixed
    assert ScriptStore(home).get_script('probe')['metadata']['effects'] == model.effects
    assert bool(repo.get_job(job_id).get('allow_self_repair')) == (decision == 'auto')
    spaces._release(space)
    tick()
    rows, errors = repo.history(job_id=job_id)
    assert not errors and len(rows) == 2
    assert next(r for r in rows if r['run_id'] != row['run_id'])['status'] == 'done'
    assert repo.get_job(job_id)['consecutive_failures'] == 0 and len(model.prompts) == count
    if case == 'fixed' and kind == 'user':
        # 确认“以后自动修”在下一次真实故障生效，不能仅改投影。
        _foreground(space)
        _save_script(space, 'probe', broken, effects='read_only')
        spaces._release(space)
        model.prompts.clear()
        tick()
        job = repo.get_job(job_id)
        assert job['status'] == 'active' and job['last_run_status'] == 'failed'
        # 提示中仍含第一次拒绝的会话历史，本次结果只认新一轮的发布回执。
        history, errors = repo.history(job_id=job_id)
        assert not errors and len(history) == 3
        published, = [item for item in history if item['run_id'] not in {known['run_id'] for known in rows}]
        assert published['script_repair'] == {'state': 'published', 'script_id': 'probe'}
        assert len(model.prompts) == published['model_call_count'] == 2
        assert not read_script_repair(home, 'probe')[0] and ScriptStore(home).get_script('probe')['code'] == fixed
        tick()
        assert repo.get_job(job_id)['last_run_status'] == 'done'
