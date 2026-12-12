# LLM: W1契约回归只使用临时Owner、真实存储和合成上游；进程行为测试不冒称原生沙箱或IM外发已验证。
# 模块用途: 覆盖脚本源差异、CAS/workspace、能力包目录、工作流断点与身份隐私协议。
import importlib
import json
import sqlite3
from dataclasses import replace

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor, DataSourceSpec
from agent_py_agent.agent.assets.revision_history import blob_get
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.tooling.scripts_tool import ScriptsTool
from agent_py_agent.agent.workflows import datasource_runtime as runtime


# LLM: 断言接口存在，缺实现不能被ImportError或skip冒充红绿验证。
# 函数用途: 获取本轮新增接口。
def api(module, name):
    function = getattr(module, name, None)
    assert callable(function), name
    return function


# LLM: 正式Store写合成脚本，不依赖真实用户目录或模型服务。
# 函数用途: 建立一条可带源绑定的脚本。
def save_script(home, name='collect', sources=(), code='print("{\\"value\\": 1}")', **options):
    return ScriptStore(home, workspace_root=options.pop('workspace_root', None)).save_script(
        AssetDescriptor(name, 'script', '采集', summary='汇总', data_sources=tuple(sources)), code, **options)


# LLM: 只删除测试Owner已存在的准确历史blob，并核对删除前后；不影响当前发布的脚本。
# 函数用途: 构造历史确实不可用的漂移夹具，不让正常历史执行冒充硬门测试。
def remove_history_code(home, sha):
    """只移除临时Owner的准确历史blob，令漂移用例进入历史确实不可用的硬门。"""
    assert blob_get(home, sha) is not None
    (home / 'data' / 'asset_evolution' / 'blobs' / sha[:2] / sha).unlink()
    assert blob_get(home, sha) is None


# LLM: 源名称写在options而非扩展AssetDescriptor；文件只位于测试Owner。
# 函数用途: 登记一个真实本地日志数据源。
def file_source(home, name='traffic', content='record\n', **options):
    from agent_py_agent.agent.assets.datasource_store import DatasourceStore
    home.mkdir(parents=True, exist_ok=True)
    path = home / (name + '.log')
    path.write_text(content)
    DatasourceStore(home).save_datasource({'datasource_id': name, 'kind': 'file', 'title': name,
        'options': {'path': str(path), 'device_name': 'fw-01', 'log_source_name': name + '.log', 'system': 'logs', **options}})
    return DataSourceSpec(name, 'logs', query_scope={'device_name': 'fw-01', 'log_source_name': name + '.log'})


# LLM: 公共展示固定字段不得回写正式描述符；普通工具无源不探测连接。
# 函数用途: 验证get/list统一四字段且可继续更新摘要。
def test_script_fixed_fields_and_descriptor_roundtrip(tmp_path):
    row = save_script(tmp_path)
    assert row.get('script_name') == '采集'
    assert row.get('device_name') == row.get('log_source_name') == ''
    assert row['source_bindings'] == [] and row['source_check']['status'] == 'not_applicable'
    assert ScriptStore(tmp_path).list_scripts()[0]['script_name'] == '采集'
    raw = json.loads((tmp_path / 'scripts/collect/script.json').read_text())
    assert 'source_check' not in raw and 'script_name' not in raw
    ScriptStore(tmp_path).record_run_summary('collect', 'succeeded', 1)
    assert ScriptStore(tmp_path).get_script('collect')['runtime_summary']['run_count'] == 1


# LLM: 断言实际差集和优先级，不把列表为空当作来源无数据。
# 函数用途: 覆盖缺失、禁用、空文件、同设备新增及正常源。
@pytest.mark.parametrize('state', ['ok', 'source_missing', 'disabled', 'source_empty', 'source_added'])
def test_source_check_real_registry_and_file(tmp_path, state):
    source = DataSourceSpec('absent', 'logs') if state == 'source_missing' else file_source(
        tmp_path, content='' if state == 'source_empty' else 'record\n', enabled=state != 'disabled')
    if state == 'source_added':
        file_source(tmp_path, 'threat')
    descriptor = AssetDescriptor('collect', 'script', '采集', data_sources=(source,))
    bindings, check = api(runtime, 'evaluate_script_source_check')(tmp_path, descriptor)
    assert bindings[0]['source_id'] == source.source_id
    assert check['status'] == ('source_missing' if state == 'disabled' else state)
    assert check['checked_at']
    key = {'source_missing': 'missing_sources', 'disabled': 'missing_sources',
           'source_empty': 'empty_sources', 'source_added': 'added_sources'}.get(state)
    if key:
        assert check[key]


# LLM: SELECT由只读SDK执行，空结果不以SQLite文件非零大小掩盖。
# 函数用途: 验证显式查询返回零行也会被识别为空源。
def test_source_check_empty_sql_query(tmp_path):
    from agent_py_agent.agent.assets.datasource_store import DatasourceStore
    path = tmp_path / 'events.sqlite'
    with sqlite3.connect(path) as conn:
        conn.execute('CREATE TABLE events(id INTEGER)')
    DatasourceStore(tmp_path).save_datasource({'datasource_id': 'events', 'kind': 'sqlite', 'title': 'events', 'database_path': str(path)})
    source = DataSourceSpec('events', 'sqlite', query_scope={'query': 'SELECT id FROM events'})
    _, check = api(runtime, 'evaluate_script_source_check')(tmp_path, AssetDescriptor('s', 'script', 's', data_sources=(source,)))
    assert check['status'] == 'source_empty' and check['empty_sources'][0]['source_id'] == 'events'


# LLM: 缺源应在运行入口前拦截，持久告警不等于已送达外部IM。
# 函数用途: 证明脚本失败不执行用户代码且告警包含准确源信息。
def test_script_source_guard_stops_before_execution(tmp_path):
    save_script(tmp_path, sources=(DataSourceSpec('missing', 'logs'),), code='raise AssertionError("must not run")')
    tool = ScriptsTool(tmp_path)
    result = tool.execute({'action': 'run', 'script_id': 'collect'})
    assert not result.ok
    data = json.loads(result.output)
    assert data['error_code'] == 'DATASOURCE_MISSING' and data['started'] is False
    assert data['source_check']['status'] == 'source_missing'
    notices = [json.loads(line) for line in (tmp_path / 'workspace/runtime/notifications/im_alerts.jsonl').read_text().splitlines()]
    assert notices[-1]['event_type'] == 'source_missing'


# LLM: stale CAS必须保持原代码，错误码不能只埋在自由文本里。
# 函数用途: 覆盖ScriptsTool与WorkflowsTool的公开CAS透传。


# LLM: 只读workspace覆盖由宿主参数提供，模型参数不能选择任意路径；真实进程测试明确不用原生沙箱。
# 函数用途: 验证项目脚本可从工具读取/执行，不串到同名Owner脚本。
def test_workspace_scripts_tools_read_and_run(tmp_path):
    from agent_py_agent.agent.workflows.script_runner import ScriptRunner
    home, project = tmp_path / 'owner', tmp_path / 'project'
    project.mkdir()
    save_script(home, code='print("{\\"value\\": 1}")')
    save_script(home, code='print("{\\"value\\": 2}")', workspace_root=project, target_scope='workspace')
    tool = ScriptsTool(home, workspace_root=project, runner=ScriptRunner(home, workspace_root=project, use_sandbox=False))
    assert json.loads(tool.execute({'action': 'view', 'script_id': 'collect'}).output)['code'] == 'print("{\\"value\\": 2}")'
    result = tool.execute({'action': 'run', 'script_id': 'collect'})
    assert result.ok and json.loads(result.output)['output_data']['value'] == 2


# LLM: 数据类字段向后兼容且事件身份不构成授权，不接触真实IM。
# 函数用途: 验证actor两字段经过标准化后仍进入公共事件载荷。
def test_event_actor_fields_round_trip():
    module = importlib.import_module('agent_py_agent.agent.plugin_events.protocol')
    assert 'actor_user_ref' in module.EventFact.__dataclass_fields__
    fact = module.EventFact('prompt_submitted', actor_user_ref='feishu:ou_test', actor_display_name='测试用户')
    normalized = module.normalize_event_fact(fact)
    data = module.build_event_payload(module.EventEnvelope(normalized, 'event1', 1, 0, 1))
    assert data['actor_user_ref'] == 'feishu:ou_test' and data['actor_display_name'] == '测试用户'


# LLM: 仅空登记表允许不含连接键的被动内联范围；并不授予SDK访问不存在连接的权限。
# 函数用途: 验证旧参数源不再误报连接缺失。
def test_r2_passive_inline_scope_without_registry(tmp_path):
    source = DataSourceSpec('apps', 'logs', query_scope={'active_appnames': ['A', 'B']})
    _, check = runtime.evaluate_script_source_check(tmp_path, AssetDescriptor('collect', 'script', '采集', data_sources=(source,)))
    assert check['status'] == 'ok' and check['missing_sources'] == []


# LLM: 空范围及任何显式连接/权限键都不属于被动参数，即使键值为空也不得回退。
# 函数用途: 保护被动范围兼容规则的严格边界。
@pytest.mark.parametrize('scope', [{}, *[{key: ''} for key in (
    'device_name', 'log_source_name', 'path', 'file_path', 'database_path', 'query', 'sql', 'access')]])
def test_r2_explicit_connection_scope_still_missing(tmp_path, scope):
    source = DataSourceSpec('apps', 'logs', query_scope=scope)
    _, check = runtime.evaluate_script_source_check(tmp_path, AssetDescriptor('collect', 'script', '采集', data_sources=(source,)))
    assert check['status'] == 'source_missing'


# LLM: 已有登记连接时，旧参数样式也不能掩盖删除或错配的源ID。
# 函数用途: 验证兼容回退仅限全空的连接目录。
def test_r2_passive_scope_with_other_registry_entry_still_missing(tmp_path):
    file_source(tmp_path)
    source = DataSourceSpec('apps', 'logs', query_scope={'active_appnames': ['A']})
    _, check = runtime.evaluate_script_source_check(tmp_path, AssetDescriptor('collect', 'script', '采集', data_sources=(source,)))
    assert check['status'] == 'source_missing' and check['missing_sources'][0]['source_id'] == 'apps'


# LLM: 环境覆盖不扩大SDK授权；显式空列表/字典只清除本次健康预检声明，不能落盘改描述符。
# 函数用途: 验证空覆盖与旧被动dict不再沿用缺失的原源。
@pytest.mark.parametrize('overrides', [[], {}, {'active': ['new']}])
def test_r2_explicit_passive_override_clears_preflight(tmp_path, overrides):
    row = save_script(tmp_path, sources=(DataSourceSpec('missing', 'logs'),))
    check = runtime._execution_source_check(tmp_path, row, overrides, None)
    assert check['status'] == 'not_applicable' and check['missing_sources'] == []
    assert ScriptStore(tmp_path).get_script('collect')['source_check']['status'] == 'source_missing'


# LLM: SDK可信预载必须保留签名冻结，但不能无关加载整个工作流/技能/归档服务；公开类的身份和导入方式保持。
# 函数用途: 在新解释器验证轻量SDK启动和所有旧公开导出。
def test_r2_sdk_preload_does_not_eagerly_import_engine():
    import subprocess
    import sys
    from pathlib import Path
    code = '''import sys
sys.path.insert(0, ROOT)
import agent_py_agent.runtime_sdk
assert 'agent_py_agent.agent.workflows.engine' not in sys.modules
assert 'agent_py_agent.agent.workflows.script_runner' not in sys.modules
assert 'agent_py_agent.agent.runtime_errors' not in sys.modules
import agent_py_agent.agent.workflows as public
from agent_py_agent.agent.workflows.models import ScriptExecutionResult
from agent_py_agent.agent.workflows.script_runner import ScriptRunner
for name in public.__all__:
    assert getattr(public, name) is locals()[name]
try:
    public.not_an_api
except AttributeError:
    pass
else:
    raise AssertionError('unknown export must raise AttributeError')
'''.replace('ROOT', repr(str(Path(__file__).resolve().parents[2])))
    result = subprocess.run([sys.executable, '-I', '-B', '-c', code], capture_output=True, text=True, timeout=15)
    assert result.returncode == 0, result.stderr


# LLM: 延迟的错误格式化仍调用唯一原实现，异常身份、上下文和返回对象原样保留。
# 函数用途: 验证轻量导入不会复制或改写错误协议。
def test_r2_json_error_report_delegates_exact_arguments(monkeypatch):
    from agent_py_agent.agent import runtime_errors
    from agent_py_agent.agent.common import json_io
    seen, expected = [], {'original_report': True}
    # LLM: 替换原格式化口只观察参数，不替换实际JSON读写或安全校验。
    # 函数用途: 识别是否确实转交唯一错误实现。
    def report(exc, *, context=''):
        seen.append((exc, context))
        return expected
    monkeypatch.setattr(runtime_errors, 'runtime_error_report', report)
    error = ValueError('synthetic')
    assert json_io.runtime_error_report(error, context='sdk-test') is expected
    assert seen == [(error, 'sdk-test')]


# LLM: 旧清单规范字节保持不变；新范围必须严格解析且不能污染调用方原字典。
# 函数用途: 保护application_scope往返及旧包摘要确定性。
def test_capability_scope_roundtrip_preserves_legacy_payload():
    from agent_py_agent.agent.capability_package_manifest import CapabilityDeclaration
    old = {'description': '能力', 'keywords': ['领域'], 'entry_document': 'CAPABILITY.md'}
    assert CapabilityDeclaration.from_payload(old).to_payload() == old
    assert 'application_scope' in CapabilityDeclaration.__dataclass_fields__
    assert replace(CapabilityDeclaration.from_payload(old), application_scope={}).to_payload() == old
    scoped = {**old, 'application_scope': {'workbenches': ['security'], 'domains': ['pentest'], 'workspace_tags': ['redteam']}}
    model = CapabilityDeclaration.from_payload(scoped)
    assert model.to_payload() == scoped
    projected = model.to_payload()
    projected['application_scope']['domains'].append('changed')
    assert model.to_payload() == scoped
    with pytest.raises(ValueError):
        CapabilityDeclaration.from_payload({**old, 'application_scope': {'domains': 'invalid'}})


# LLM: 用真实临时安装表驱动安装/停用/卸载事实，测试不启动插件或实际模型。
# 函数用途: 验证总表与唯一安装记录自动同步，卡片范围和资源清单可公开读取。
def test_capability_registry_real_install_disable_uninstall(tmp_path):
    from agent_py_agent.agent.capability import package_provider as provider
    from agent_py_agent.agent.plugin_activation import PluginActivationRequest
    from agent_py_agent.tests.test_capability_activation import content_activation_fixture
    listing = api(provider, 'list_installed_capability_packages')
    owner, store, _, request = content_activation_fixture(tmp_path)
    before = listing(owner.home_dir)
    assert len(before) == 1 and before[0]['enabled'] is False
    active = store.change_activation(request).installation
    rows = listing(owner.home_dir, include_disabled=False)
    assert len(rows) == 1 and rows[0]['enabled'] is True
    assert {'package_id', 'name', 'version', 'summary', 'installation_scope', 'application_scope',
            'assets', 'asset_counts', 'digest', 'revision'} <= rows[0].keys()
    snapshot = provider.enabled_capability_packages(owner)[0]
    assert api(snapshot, 'to_card')()['application_scope'] == {}
    assert api(snapshot, 'to_detail')()['assets']['skills']
    revoked = store.change_activation(PluginActivationRequest('disable', active.revision,
        replace(active.activation, phase='revoked'))).installation
    assert listing(owner.home_dir, include_disabled=False) == []
    assert listing(owner.home_dir)[0]['enabled'] is False
    released, _ = store.release_activation(owner, None, revoked, 'disable')
    store.remove('w1-remove', 'story-content', released.installation)
    assert listing(owner.home_dir) == []


# LLM: 排序仅软偏好，不执行包、不扩大授权；稳定顺序及禁用记录不得抢首位。
# 函数用途: 验证workbench/domain/tag和显式偏好四类上下文提升。
@pytest.mark.parametrize('context', [dict(workbench_id='security'), dict(domain='pentest'),
    dict(workspace_tags=['redteam']), dict(preferred_pack_ids=['target'])])
def test_package_context_ranking(context):
    from agent_py_agent.agent.capability import package_provider as provider
    packages = [{'package_id': 'plain', 'enabled': True, 'application_scope': {}},
        {'package_id': 'disabled', 'enabled': False, 'application_scope': {'workbenches': ['security']}},
        {'package_id': 'target', 'enabled': True, 'application_scope': {'workbenches': ['security'],
            'domains': ['pentest'], 'workspace_tags': ['redteam']}}]
    ranked = api(provider, 'rank_packages_for_context')(packages, **context)
    assert ranked[0]['package_id'] == 'target'
    assert packages[0]['package_id'] == 'plain'


# LLM: 合成远端请求并发执行，显示名之外不返回任何飞书资料；缓存隔离Owner及调用凭据。
# 函数用途: 验证用户/群解析、30分钟缓存、singleflight和隐私固定字段。
def test_identity_batch_cache_singleflight_and_privacy(tmp_path, monkeypatch):
    import time
    from concurrent.futures import ThreadPoolExecutor

    from agent_py_agent.agent.adapter import feishu_profile as profile
    resolve = api(profile, 'resolve_user_space_identity')
    calls = []
    # LLM: 只模拟显示名端口，不连接飞书或记录真实凭据。
    # 函数用途: 用短暂等待制造并发重叠，观察去重次数。
    def fetch(*args):
        calls.append(args[2])
        time.sleep(0.03)
        return '测试用户'
    monkeypatch.setattr(profile, 'fetch_feishu_display_name', fetch)
    monkeypatch.setattr(profile, 'fetch_feishu_chat_name', lambda *args: '测试群')
    credentials = {'app_id': 'synthetic-app', 'app_secret': 'synthetic-secret'}
    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(lambda _: resolve(tmp_path, id_value='ou_same', feishu_credentials=credentials), range(8)))
    assert calls == ['ou_same'] and all(result['display_name'] == '测试用户' for result in results)
    assert set(results[0]) == {'id', 'id_type', 'source', 'resolved', 'display_name', 'reason'}
    resolve(tmp_path, id_value='ou_same', feishu_credentials=credentials)
    assert calls == ['ou_same']
    batch = resolve(tmp_path, targets=[{'id': 'ou_same', 'id_type': 'user'}, {'id': 'oc_group', 'id_type': 'chat'}], feishu_credentials=credentials)
    items = batch['items'] if isinstance(batch, dict) else batch
    assert [item['display_name'] for item in items] == ['测试用户', '测试群']
    assert getattr(profile, '_IDENTITY_TTL_SECONDS', 0) >= 1800
    assert 'synthetic-secret' not in json.dumps(results)


# LLM: 本地称呼只用于本人默认目标，不能替任意未知ID伪造名称；坏网络或返回值统一fail-open。
# 函数用途: 覆盖默认本人、陌生目标和认证/网络失败。
def test_identity_local_default_and_failure(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import feishu_profile as profile
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    resolve = api(profile, 'resolve_user_space_identity')
    owner = resolve_owner_home(tmp_path)
    owner.home_dir.mkdir(parents=True)
    (owner.home_dir / 'USER.md').write_text('# User\n- 称呼：哥哥\n')
    assert resolve(owner.home_dir)['display_name'] == '哥哥'
    assert resolve(owner.home_dir, id_value='someone-else')['resolved'] is False
    # LLM: 抛出的模拟异常中带秘密，失败结果必须只公开稳定原因。
    # 函数用途: 验证异常内容不回显。
    def fail(*args):
        raise RuntimeError('do not expose secret')
    monkeypatch.setattr(profile, 'fetch_feishu_display_name', fail)
    result = resolve(owner.home_dir, id_value='ou_failure', feishu_credentials={'app_id': 'a', 'app_secret': 'b'})
    assert result['resolved'] is False and result['display_name'] is None
    assert 'secret' not in json.dumps(result)


# LLM: Broker经真实旧身份范围门，只读新动作不接收认证字段；新增主题不得仅列名未接线。
# 函数用途: 核对能力包/身份路由及脚本固定字段真正进入Broker返回值。
def test_broker_new_read_topics_and_script_projection(tmp_path):
    from agent_py_agent.agent.gateway_parts.plugin_broker_api import PluginBrokerService
    from agent_py_agent.agent.plugin_host_broker_topics import TOPIC_ACTIONS
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    owner = resolve_owner_home(tmp_path)
    save_script(owner.home_dir)
    service = PluginBrokerService(owner.home_dir, owner_id=owner.owner_id)
    assert TOPIC_ACTIONS.get('capability_packages') == 'capability_packages.list'
    assert TOPIC_ACTIONS.get('identity') == 'user_space.identity.resolve'
    packages = service.dispatch('capability_packages.list')
    assert packages['ok'] and packages['data'] == []
    identity = service.dispatch('user_space.identity.resolve', {'id': 'ou_unknown'})
    assert identity['ok'] and identity['data']['resolved'] is False
    assert not service.dispatch('user_space.identity.resolve', {'feishu_credentials': {'app_secret': 'unsafe'}})['ok']
    assets = service.dispatch('assets.list', {'kind': 'script'})
    assert assets['ok'] and assets['data'][0]['script_name'] == '采集'
    assert assets['data'][0]['device_name'] == assets['data'][0]['log_source_name'] == ''


# LLM: 实际HTTP解码面对畸形name对象时不得str化回显其它资料；只有有限字符串能成为名称。
# 函数用途: 验证上游响应即使name类型错误也不暴露phone/email。
def test_identity_invalid_upstream_name_never_stringifies_profile(monkeypatch):
    from contextlib import contextmanager
    from io import BytesIO

    from agent_py_agent.agent.adapter import feishu_profile as profile
    responses = iter([{'tenant_access_token': 'synthetic-token'},
        {'code': 0, 'data': {'user': {'name': {'phone': 'sensitive-phone', 'email': 'sensitive-email'}}}}])
    # LLM: 内存合成响应，不执行真实HTTP或触碰认证存储。
    # 函数用途: 模拟官方两步读取格式中的畸形名称字段。
    @contextmanager
    def fake_open(*_, **__):
        yield BytesIO(json.dumps(next(responses)).encode())
    monkeypatch.setattr(profile, 'open_authenticated_request', fake_open)
    assert profile.fetch_feishu_display_name('a', 'b', 'ou_invalid') is None


# LLM: 只有省略单目标才允许本人默认值，批量空ID必须invalid，认证额外对象不应打断fail-open解析。
# 函数用途: 覆盖空目标与非JSON认证附加字段。
def test_identity_invalid_batch_and_credentials_extra(tmp_path, monkeypatch):
    from agent_py_agent.agent.adapter import feishu_profile as profile
    from agent_py_agent.agent.user_space.owner_resolver import resolve_owner_home
    home = resolve_owner_home(tmp_path).home_dir
    home.mkdir(parents=True)
    (home / 'USER.md').write_text('- 称呼：本人\n')
    assert profile.resolve_user_space_identity(home, targets=[{'id': ''}])['items'][0]['resolved'] is False
    monkeypatch.setattr(profile, 'fetch_feishu_display_name', lambda *_: '远端')
    result = profile.resolve_user_space_identity(home, id_value='ou_extra',
        feishu_credentials={'app_id': 'a', 'app_secret': 'b', 'unused': object()})
    assert result['resolved'] and result['display_name'] == '远端'


# LLM: 只测可信通知回调的本地入队，不冒称外部IM送达；异Owner回调不能收到通知，故障不传播。
# 函数用途: 验证通知Owner隔离和fail-open。
def test_notification_callback_is_scoped_and_fail_open(tmp_path):
    calls = []
    with runtime.bind_asset_im_notifier(tmp_path, lambda notice: calls.append(notice)):
        first = runtime.emit_asset_im_notification(tmp_path, event_type='source_added', title='采集', message='新增源', payload={})
        other = runtime.emit_asset_im_notification(tmp_path / 'other', event_type='source_empty', title='采集', message='空源', payload={})
    assert len(calls) == 1 and first['delivery_status'] == 'queued' and other['delivery_status'] == 'no_channel'
    # LLM: 模拟已配置通道入队失败；不得影响主业务返回。
    # 函数用途: 提供会失败的可信回调。
    def broken(_):
        raise RuntimeError('notifier down')
    with runtime.bind_asset_im_notifier(tmp_path, broken):
        result = runtime.emit_asset_im_notification(tmp_path, event_type='workflow_breakpoint', title='停住', message='故障', payload={})
    assert result['recorded'] and result['delivery_status'] == 'unavailable'


# LLM: 有效运行覆盖需要额外源健康检查，但不能借环境覆盖抹除原SDK声明或扩大原授权。
# 函数用途: 证明不会检查旧非空源却对空的新覆盖继续执行。
def test_script_override_sources_are_preflighted(tmp_path):
    source = file_source(tmp_path)
    empty = file_source(tmp_path, 'empty', content='')
    save_script(tmp_path, sources=(source,))
    calls = []
    # LLM: 到达此runner就是硬门失败，结果不参与成功判断。
    # 类用途: 断言源错误之前绝不启动执行器。
    class ForbiddenRunner:
        # LLM: 只记录越过硬门的调用，不执行用户代码。
        # 函数用途: 让缺失预检表现为明确的失败断言。
        def run_script(self, *_args, **_kwargs):
            calls.append(True)
            raise AssertionError('empty source must not execute')
    result = runtime.run_script_with_datasources(tmp_path, 'collect', runner=ForbiddenRunner(),
        override_data_sources=[empty.to_dict()])
    assert result.error_code == 'DATASOURCE_EMPTY' and calls == []


# LLM: 本地用户和群的实体类型不能被页面参数混淆，本人缺省类型从可信Owner路径推导。
# 函数用途: 验证用户/群默认解析正确且显式相反类型无法冒充成功。
@pytest.mark.parametrize('kind', ['user', 'chat'])
def test_identity_self_type_is_not_confused(tmp_path, kind):
    from agent_py_agent.agent.adapter.feishu_profile import resolve_user_space_identity
    home = tmp_path / ('owners/local/main' if kind == 'user' else 'owners/providers/feishu/groups/oc_test')
    home.mkdir(parents=True)
    (home / 'USER.md').write_text('- 称呼：本人\n')
    assert resolve_user_space_identity(home)['id_type'] == kind
    wrong = resolve_user_space_identity(home, id_type='chat' if kind == 'user' else 'user')
    assert wrong['resolved'] is False and wrong['display_name'] is None


# LLM: 没有任何匹配项的维度不应改变旧包规范载荷或摘要输入。
# 函数用途: 将全空数组范围规范化为缺省范围。
def test_capability_semantically_empty_scope_omitted():
    from agent_py_agent.agent.capability_package_manifest import CapabilityDeclaration
    old = {'description': '能力', 'keywords': ['领域'], 'entry_document': 'CAPABILITY.md'}
    declaration = CapabilityDeclaration.from_payload({**old, 'application_scope': {
        'workbenches': [], 'domains': [], 'workspace_tags': []}})
    assert declaration.to_payload() == old


# LLM: 通知存储拒绝也是fail-open，不应把次级写入故障传播到主业务。
# 函数用途: 验证nofollow值错误不会中断源检查或断点返回。
def test_notification_store_value_error_is_fail_open(tmp_path, monkeypatch):
    # LLM: 只替换通知写口，模拟nofollow安全拒绝。
    # 函数用途: 产生一个明确的本地写入失败。
    def fail(*_args, **_kwargs):
        raise ValueError('unsafe notification path')
    monkeypatch.setattr(runtime, 'append_text_beneath', fail)
    result = runtime.emit_asset_im_notification(tmp_path, event_type='source_missing', title='失败', message='缺源', payload={})
    assert result['recorded'] is False and result['record_error'] == 'NOTIFICATION_STORE_UNAVAILABLE'


# LLM: 工具必须选择项目定义，执行项目定义不能把摘要写入被遮蔽的同名Owner资产。
# 函数用途: 覆盖工作流项目list/get/run及只读摘要边界。


# LLM: 空称呼行不得跨行吞入下一条角色/背景描述，且同行#标题不得作为有效显示名，同名不同路径的包内Skill不得被set合并漏项。
# 函数用途: 覆盖USER.md称呼单行/标题边界解析与能力包同名不同路径资源统计。
def test_identity_local_name_does_not_cross_newline_when_empty(tmp_path):
    from agent_py_agent.agent.adapter.feishu_profile import resolve_user_space_identity
    from agent_py_agent.agent.capability.package_snapshot import package_assets
    from agent_py_agent.agent.capability_package_manifest import CapabilityFile
    home = tmp_path / 'owners' / 'local' / 'alice'
    home.mkdir(parents=True)
    (home / 'USER.md').write_text('- 称呼:\n- 角色/背景: 开发者\n', encoding='utf-8')
    res = resolve_user_space_identity(home)
    assert res['resolved'] is False and res['display_name'] is None
    (home / 'USER.md').write_text('- 称呼: # 敏感背景\n', encoding='utf-8')
    res_heading = resolve_user_space_identity(home)
    assert res_heading['resolved'] is False and res_heading['display_name'] is None
    assets = package_assets((
        CapabilityFile('methods/a/SKILL.md', '0' * 64),
        CapabilityFile('extras/a/SKILL.md', '1' * 64),
    ))
    assert assets['skills'] == ['extras/a', 'methods/a'] and len(assets['skills']) == 2
    dot_assets = package_assets((
        CapabilityFile('.a/SKILL.md', '0' * 64),
        CapabilityFile('a/SKILL.md', '1' * 64),
    ))
    assert dot_assets['skills'] == ['.a', 'a'] and len(dot_assets['skills']) == 2
    root_assets = package_assets((
        CapabilityFile('SKILL.md', '0' * 64),
        CapabilityFile('SKILL/SKILL.md', '1' * 64),
    ))
    assert root_assets['skills'] == ['SKILL', 'SKILL.md'] and len(root_assets['skills']) == 2
    cross_tier_assets = package_assets((
        CapabilityFile('SKILL.md', '0' * 64),
        CapabilityFile('SKILL/SKILL.md', '1' * 64),
        CapabilityFile('methods/SKILL.md/SKILL.md', '2' * 64),
    ))
    assert cross_tier_assets['skills'] == ['SKILL', 'SKILL.md', 'methods/SKILL.md']
    assert len(set(cross_tier_assets['skills'])) == 3
    cascade_assets = package_assets(tuple(
        CapabilityFile(p, str(i) * 64) for i, p in enumerate((
            'SKILL.md', 'SKILL/SKILL.md', 'SKILL.md/SKILL.md',
            'SKILL.md/SKILL.md/SKILL.md', 'SKILL.md/SKILL.md/SKILL.md/SKILL.md',
        ))
    ))
    assert len(set(cascade_assets['skills'])) == 5
    pair_s = (CapabilityFile('scripts/a.py', '0' * 64), CapabilityFile('scripts/a.py/mod.py', '1' * 64))
    assert package_assets(pair_s)['scripts'] == package_assets(tuple(reversed(pair_s)))['scripts'] == ['a', 'a.py']
    pair_w = (CapabilityFile('workflows/a.json', '0' * 64), CapabilityFile('workflows/a.json/flow.json', '1' * 64))
    assert package_assets(pair_w)['workflows'] == package_assets(tuple(reversed(pair_w)))['workflows'] == ['a', 'a.json']


# LLM: v2实例调用user_space.identity.resolve不应因缺失identity_credentials抛异常，且无read能力时应拒绝403。
# 函数用途: 覆盖from_host_v2的身份查询与read能力门校验。
def test_host_v2_broker_identity_and_read_capability_gate(tmp_path):
    from agent_py_agent.agent import plugin_host_api
    from agent_py_agent.agent.gateway_parts.plugin_broker_api import PluginBrokerService
    from agent_py_agent.agent.plugin_host.authorization import IngressIssuer
    from agent_py_agent.agent.plugin_host.contracts import HostDomainPorts
    from agent_py_agent.agent.plugin_manifest_host_v9 import host_capabilities
    from agent_py_agent.tests.test_plugin_host_v2_grants import active_grant
    home, _, entry, ref = active_grant(tmp_path, sorted(host_capabilities()), scope='private')
    (home.home_dir / 'USER.md').write_text('- 称呼: 测试员\n', encoding='utf-8')
    plugin_host_api.set_host_api_base('http://127.0.0.1:18429')
    try:
        token = plugin_host_api.issue_host_api_env(ref, entry.manifest.plugin_id)[plugin_host_api.HOST_API_TOKEN_ENV]
        ports = HostDomainPorts()
        issuer = IngressIssuer()
        service = PluginBrokerService.from_host_v2(issuer.ingress(token), ports)
        resolved = service.dispatch('user_space.identity.resolve', {})
        assert resolved['ok'] is True and resolved['http_status'] == 200
        assert resolved['data']['display_name'] == '测试员'
        no_read_issuer = IngressIssuer(capability_policy=lambda: frozenset())
        denied_service = PluginBrokerService.from_host_v2(no_read_issuer.ingress(token), ports)
        for action in ('capability_packages.list', 'user_space.identity.resolve'):
            denied = denied_service.dispatch(action, {})
            assert denied['ok'] is False and denied['error_code'] == 'CAPABILITY_DENIED' and denied['http_status'] == 403
    finally:
        plugin_host_api.set_host_api_base(None)
