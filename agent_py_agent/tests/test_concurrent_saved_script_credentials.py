"""同一个合成账号、50 个已保存脚本，只向各自绑定的模拟服务发一次 GET。"""
from __future__ import annotations

import json
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from urllib.parse import urlsplit

from agent_py_agent.agent.agent_core.runtime.loop_models import RunParams
from agent_py_agent.agent.conversation.host_actor import actor_from_scope
from agent_py_agent.agent.conversation.run_claim import (
    ConversationRunLaneRequest,
    claim_heartbeat_interval_seconds,
    conversation_run_lane,
)
from agent_py_agent.agent.tooling.web_fetch_runtime import RawResponseParts
from agent_py_agent.tests import test_space_shared_credential_pool as fixtures
from agent_py_agent.tests.test_thread_churn_judge_credential import _held_script_space


def test_fifty_active_turns_run_their_own_saved_scripts(tmp_path, monkeypatch):
    with _held_script_space(tmp_path) as space:
        agent = space.agent
        store = agent.conversation_store
        ttl = agent.config.background_claim_ttl_seconds
        secrets, received = {}, []
        turns = []

        def fetch(request, **_):
            port = urlsplit(request.url).port
            if request.headers.get('Authorization') != 'Bearer ' + secrets[port]:
                raise AssertionError('自身目标的凭据不匹配')
            received.append(port)
            return RawResponseParts(200, {}, b'example', request.url)

        monkeypatch.setattr('agent_py_agent.agent.tooling.web_fetch_tools.fetch_raw_response', fetch)
        for index in range(50):
            alias, port = f'reports-{index}', 10000 + index
            secrets[port] = fixtures._secret('user', 'separate-script')
            fixtures._submit(space, f'https://203.0.113.10:{port}', secret=secrets[port], alias=alias)
            script_id = f'report_{index}'
            code = ('from agent_py_agent.runtime_sdk import credential_request\n'
                    f'assert credential_request({alias!r}, "GET", "/status")["body"] == b"example"\n'
                    'print("own-request-finished")\n')
            saved = fixtures._tool(space, 'scripts', {'action': 'save', 'script_id': script_id,
                'description': '合成只读报表', 'effects': 'read_only', 'interpreter': 'python3', 'code': code})
            assert saved.ok, saved.error_code
            # 先准备独立任务；并发执行时不替同一 run 反复生成 attempt，不把别的运行写入这个线程。
            conversation = f'oc_private_fixture_{index}'
            task = f'gwreq-fixture-{index}'
            thread = store.threads.get_or_create({'channel': 'feishu', 'channel_conversation_id': conversation,
                'channel_user_id': space.actor, 'canonical_user_id': space.actor, 'owner_id': agent.home_paths.owner_id,
                'owner_home': str(agent.home_paths.owner_home_dir)})
            actor = actor_from_scope(agent, SimpleNamespace(channel='feishu', channel_user_id=space.actor,
                channel_conversation_id=conversation), thread.thread_id, task)
            store.tasks.bind({'thread_id': thread.thread_id, 'task_id': task, 'goal': '合成只读脚本', 'status': 'active'},
                             host_channel_actor=actor)
            turns.append((thread.thread_id, task, actor, script_id, alias))

    from agent_py_agent.agent.io.sqlite_scope import current_connection_scope, owns_connection_scope
    from agent_py_agent.agent.workflows import script_runner

    spawn = script_runner.spawn_popen
    idle_at_spawn = []

    def observe_child_start(*args, **kwargs):
        scope = current_connection_scope() if owns_connection_scope() else None
        idle_at_spawn.append(sum(not entry.in_use for entry in scope.entries.values()) if scope else 0)
        return spawn(*args, **kwargs)

    monkeypatch.setattr(script_runner, 'spawn_popen', observe_child_start)

    def run(turn):
        tid, task, actor, script_id, alias = turn
        request = ConversationRunLaneRequest(store, tid, task, 'thread_goal_continue', ttl,
            claim_heartbeat_interval_seconds(ttl_seconds=ttl), lambda: False)
        with conversation_run_lane(request):
            agent._current_run_params = RunParams(request_id=task, task_id=task, run_id=task,
                task_attributes={'conversation_thread_id': tid}, host_channel_actor=actor)
            try:
                result = fixtures._tool(space, 'scripts', {'action': 'run', 'script_id': script_id,
                                                          'credentials': [alias], 'inputs': {}})
            finally:
                del agent._current_run_params
        if result.ok and 'own-request-finished' in result.output:
            return 'ok'
        data = json.loads(result.output) if result.output.startswith('{') else {}
        return data.get('reported_error_code') or result.error_code

    with ThreadPoolExecutor(max_workers=len(turns)) as pool:
        outcomes = Counter(pool.map(run, turns))
    assert outcomes == {'ok': len(turns)}, outcomes
    assert Counter(idle_at_spawn) == {0: len(turns)}, Counter(idle_at_spawn)
    assert len(received) == len(set(received)) == len(secrets)


def test_own_saved_script_receives_the_database_capacity_reason(tmp_path, monkeypatch):
    from agent_py_agent.agent.runtime_db.recovery_guard import RuntimeDatabaseDeferred

    with _held_script_space(tmp_path) as space:
        secret = fixtures._secret('user', 'capacity-reason')
        fixtures._submit(space, fixtures.LOG_PORTAL, secret=secret, alias='reports')
        received = []

        def busy(request, **_):
            if request.headers.get('Authorization') != 'Bearer ' + secret:
                raise AssertionError('自身目标的凭据不匹配')
            received.append(True)
            raise RuntimeDatabaseDeferred('sqlite_connection_capacity_database',
                                          effect_scope='database_connection_admission', effect_outcome='not_started')

        monkeypatch.setattr('agent_py_agent.agent.tooling.web_fetch_tools.fetch_raw_response', busy)
        code = ('from agent_py_agent.runtime_sdk import credential_request\n'
                'try:\n credential_request("reports", "GET", "/status")\n'
                'except RuntimeError as exc:\n'
                ' code, _, detail = str(exc).partition("：")\n'
                ' if code == "RUNTIME_DB_RECOVERY_DEFERRED" and "sqlite_connection_capacity_database" in detail:\n'
                '  print("expected-db-reason")\n')
        saved = fixtures._tool(space, 'scripts', {'action': 'save', 'script_id': 'capacity_status',
            'description': '合成只读状态', 'effects': 'read_only', 'interpreter': 'python3', 'code': code})
        assert saved.ok, saved.error_code
        result = fixtures._tool(space, 'scripts', {'action': 'run', 'script_id': 'capacity_status',
                                                   'credentials': ['reports'], 'inputs': {}})
        assert result.ok, result.error_code
        assert len(received) == 1
        assert json.loads(result.output)['stdout'].strip() == 'expected-db-reason'
