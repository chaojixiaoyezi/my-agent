# LLM: WS-A1 业务宿主标准端口全链路回归测试。
# 模块用途: 验证原生空间/工作流引用解析拆分、G4动作就绪、BIZ-003包挂载与执行收据、BIZ-005编号归一化、BIZ-011代理步骤与BIZ-012回收引用覆盖。
from __future__ import annotations

import uuid
from pathlib import Path
from types import SimpleNamespace

from agent_py_agent.agent.gateway_parts.business_host_ports import wire_business_host_ports
from agent_py_agent.tests.test_business_v12_background_scheduling import (  # noqa: F401 - pytest fixture
    call,
    native,
    ok,
)
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_call,
    production_host,  # noqa: F401 - pytest fixture
)


# LLM: 验证 G4 原生动作就绪：未接线时不可用，接线后 spaces.archive + interfaces.* + assets.* 完整就绪。
# 函数用途: 测试 G4 原生就绪状态与 allowed_actions / system.capabilities 的同步。
def test_g4_native_host_ports_readiness_and_archive(native):  # noqa: F811
    _, agent = native
    space = ok(native, 'spaces.create', {'name': 'g4-space'}, idempotency_key='g4-space-create-00001')
    sid = space['space_id']

    # 1. 未接线时，interfaces.list 不在 allowed_actions 中且调用 503
    supported_before = set(ok(native, 'system.capabilities')['supported_actions'])
    allowed_before = set(ok(native, 'spaces.get', {'space_id': sid})['allowed_actions'])
    assert 'interfaces.list' not in supported_before
    assert 'interfaces.list' not in allowed_before
    status, payload = call(native, 'interfaces.list', {'space_id': sid})
    assert status == 503 and payload['error']['code'] == 'HOST_NOT_READY'

    # 2. 重新请求时，现有服务必须识别真实接线变化。
    wire_business_host_ports(agent)

    supported_after = set(ok(native, 'system.capabilities')['supported_actions'])
    allowed_after = set(ok(native, 'spaces.get', {'space_id': sid})['allowed_actions'])

    # G4: spaces.archive + interfaces.* (6 actions) + assets.* (7 actions) 全部就绪
    assert 'spaces.archive' in supported_after and 'spaces.archive' in allowed_after
    for iface_action in ('interfaces.list', 'interfaces.get', 'interfaces.bind', 'interfaces.unbind'):
        assert iface_action in supported_after
    for asset_action in ('assets.list', 'assets.get', 'assets.register', 'assets.unlink'):
        assert asset_action in supported_after

    # BIZ-004: 治理端口未配置时，policies.* 动作不公布
    assert 'policies.apply' not in supported_after
    assert 'policies.apply' not in allowed_after

    # 3. interfaces.list 可正常调用
    status, payload = call(native, 'interfaces.list', {'space_id': sid})
    assert status == 200, payload
    assert 'items' in payload['data']

    # 4. spaces.archive 在无活跃引用时成功归档
    archive_res = ok(native, 'spaces.archive', {'space_id': sid}, idempotency_key='g4-space-archive-00001', expected_revision=space['revision'])
    assert archive_res['space']['state'] == 'archived'
    assert archive_res['blockers'] == []


def test_plugin_business_ports_follow_mount_without_borrowing_other_owner(production_host):  # noqa: F811
    from agent_py_agent.agent.plugin_host import composition
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.agent.user_space.owner_resolver import home_paths_with_owner
    from agent_py_agent.tests.test_plugin_host_v2_grants import http_request

    server, token, owner, _ = production_host
    base = SimpleNamespace(config=AgentConfig(business_spaces_enabled=True),
        home_paths=home_paths_with_owner(home_paths(owner.root), owner))
    server.agent = base
    domain = composition.business_port(server.plugin_host.composition.ports)
    space = production_call(production_host, 'business.spaces.create', {'name': '安装者空间'},
        key='ports-projection-space')
    request = {'schema': 'plugin_host_call.v2', 'action': 'business.interfaces.list',
        'payload': {'space_id': space['space_id']}}
    status, payload = http_request(server, token, request)
    assert status == 503 and payload['error']['code'] == 'HOST_NOT_READY'

    wire_business_host_ports(base)
    listed = production_call(production_host, request['action'], request['payload'])
    assert listed['items'] == []

    production_call(production_host, 'users.local.create', {'user_id': 'alice'},
        key='ports-projection-user', status=201)
    alice_space = production_call(production_host, 'business.spaces.create', {'name': '账户空间'},
        user='alice', key='ports-projection-owner-space')
    assert production_call(production_host, request['action'], {'space_id': alice_space['space_id']},
        user='alice')['items'] == []
    [other] = [services.host for services in domain._services.values() if services.owner_id != owner.owner_id]
    assert other._business_host_ports_wired is True
    assert other.business_capabilities.host is other
    assert other.business_space_reference_resolver is not base.business_space_reference_resolver
    assert other.workflow_agent_steps.background_service.host is other
    status, payload = http_request(server, token, {**request, 'as_user': {'user_id': 'alice'}})
    assert status == 404 and payload['error']['code'] == 'SPACE_NOT_FOUND'


# LLM: 验证 BIZ-003 与 V03-06：包引用解析、挂载、以及 spaces.usage.list executed 阶段。
# 函数用途: 测试能力包挂载、预览与运行时执行收据投影。
def test_biz_003_packages_and_v03_executed_phase(native, monkeypatch):  # noqa: F811
    server, agent = native
    wire_business_host_ports(agent)
    if hasattr(server, '_business_services'):
        server._business_services.clear()

    # 安装与激活均走原Owner安装表；挂载只能消费已确认内容，不能靠替换目录投影造权限。
    from agent_py_agent.tests.test_business_installed_package_mount_wire import install_content

    installed = install_content(agent, 'pkg.data.cleaner')
    assert installed.enabled and installed.activation_id

    space = ok(native, 'spaces.create', {'name': 'pkg-space'}, idempotency_key='pkg-space-create-00001')
    sid = space['space_id']

    # 1. 验证 spaces.packages.preview 原生支持包解析 (BIZ-003)
    preview = ok(native, 'spaces.packages.preview', {'space_id': sid, 'mounts': [{'package_ref': 'pkg.data.cleaner', 'enabled': True}]})
    assert preview['unavailable'] == []
    assert len(preview['diff']) == 1

    # 2. 验证 spaces.packages.attach
    attached = ok(native, 'spaces.packages.attach', {'space_id': sid, 'package_refs': ['pkg.data.cleaner']},
                  idempotency_key='pkg-attach-create-00001', expected_revision=space['revision'])
    assert any(m['package_ref'] == 'pkg.data.cleaner' and m['version_ref'] == installed.package_sha256
               for m in attached['mounts'])

    # 3. 验证 spaces.usage.list 包含 executed 阶段 (V03-06) 与 mounted_first 证明 (V03-04)
    # 创建模拟 runtime_db tool operation
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
    from agent_py_agent.agent.runtime_db.schema import runtime_db_path
    db_path = runtime_db_path(Path(agent.home_paths.owner_home_dir).resolve())
    repo = RuntimeRepository(db_path)
    task_id = 'task-usage-test-' + uuid.uuid4().hex[:8]
    repo.create_task(owner_id=agent.home_paths.owner_id, task_id=task_id)
    tr = repo.create_task_run(task_id=task_id)
    ar = repo.create_agent_run(task_run_id=tr['task_run_id'])
    att = repo.create_attempt(ar['agent_run_id'])
    operation = repo.create_tool_operation(
        agent_run_id=ar['agent_run_id'],
        attempt_id=att['attempt_id'],
        operation_type='pkg.data.cleaner.clean',
        canonical_scope='workspace',
    )

    repo.mark_operation_executing(operation['operation_id'])

    # 注入该 task_id 对应的 business_context
    from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext

    context = BusinessExecutionContext(owner_id=agent.home_paths.owner_id, space_id=sid,
        project_ref=None, task_id=task_id, space_revision=attached['revision'], binding_id=None,
        selected_method_refs=(), asset_version_refs=(), schema_version='business-context.v1')
    stask = SimpleNamespace(task_id=task_id, metadata={'business_context': context.to_dict()})
    if agent.conversation_store is not None and hasattr(agent.conversation_store, 'session_tasks'):
        monkeypatch.setattr(agent.conversation_store.session_tasks, 'load', lambda tid: stask if tid == task_id else None)

    usage = ok(native, 'spaces.usage.list', {'space_id': sid, 'task_id': task_id})
    executed_items = [it for it in usage['items'] if it['phase'] == 'executed']
    assert len(executed_items) >= 1
    assert executed_items[0]['method_ref'] == 'pkg.data.cleaner.clean'
    assert 'runtime_execution_receipt' in executed_items[0]['reason_codes']
    assert 'mounted_first' in executed_items[0]['reason_codes']


def test_business_host_ports_wiring_order_and_production_default(native):  # noqa: F811
    """端口可先于会话库显式装配，本地读取按实际挂载结果报告就绪。"""
    _, agent = native

    # 1. 验证 wire_business_host_ports 在 conversation_store 注入前调用：
    # 模拟在 conversation_store 挂载前即完成宿主接线
    unattached_host = SimpleNamespace(
        home_paths=agent.home_paths,
        config=agent.config,
    )
    wire_business_host_ports(unattached_host)
    assert unattached_host._business_host_ports_wired is True
    assert unattached_host.business_workflow_reference_reader is not None

    # 后续挂载 conversation_store 并注入活跃任务
    flow_id = 'dynamic-wf-' + uuid.uuid4().hex[:8]
    dyn_stask = SimpleNamespace(
        task_id='task-delayed-01',
        status='running',
        metadata={'workflow_ref': flow_id}
    )
    unattached_host.conversation_store = SimpleNamespace(
        session_tasks=SimpleNamespace(
            list_page=lambda limit=100: {'items': [dyn_stask], 'next_cursor': None}
        )
    )

    # 读者在调用时动态识别后来挂载的 session_tasks，阻断项归一化为 task
    cov = unattached_host.business_workflow_reference_reader(flow_id)
    assert cov['coverage'] == 'complete'
    assert any(b['kind'] == 'task' and b['ref'] == 'task-delayed-01' for b in cov['blockers'])

    from agent_py_agent.agent.gateway_parts import business_api as api

    host = SimpleNamespace(
        home_paths=agent.home_paths,
        config=SimpleNamespace(business_spaces_enabled=True),
        conversation_store=agent.conversation_store,
    )
    assert not api._local_business_services(host).ready('interfaces.list')
    assert not getattr(host, '_business_host_ports_wired', False)
    wire_business_host_ports(host)
    services = api._local_business_services(host)
    assert services.ready('interfaces.list')
    assert services.capabilities.host is host
    assert host.business_workflow_reference_reader is not None


# LLM: 验证 _start_gateway_http 自动装配业务宿主端口与 G4 工具，且 BIZ-004 治理端口未显式配置时不广播。
# 函数用途: 测试网关进程启动时自动调用 wire_business_host_ports 与 register_business_tools，及治理端口防虚假公布。
def test_gateway_startup_wiring_and_biz_004_governance_guard(native, monkeypatch):  # noqa: F811
    server, agent = native

    # 1. 验证 BIZ-004：wire_business_host_ports 不再自动注入 business_governance，policies.* 动作不公布
    assert getattr(agent, 'business_governance', None) is None
    wire_business_host_ports(agent)
    assert getattr(agent, 'business_governance', None) is None

    if hasattr(server, '_business_services'):
        server._business_services.clear()
    caps = ok(native, 'system.capabilities')
    supported = set(caps['supported_actions'])
    assert 'policies.apply' not in supported
    assert 'policies.get' not in supported
    assert 'policies.preview' not in supported

    # 2. 验证 _start_gateway_http 在 business_spaces_enabled=True 时自动接线并注册工具
    from agent_py_agent.cli import gateway_process

    registered_tools = []
    fake_tools = SimpleNamespace(
        register=lambda tool: registered_tools.append(tool),
        get=lambda name: None,
        __contains__=lambda self, name: any(getattr(t, 'model_spec', None) and t.model_spec.name == name for t in registered_tools),
    )
    fake_agent = SimpleNamespace(
        config=SimpleNamespace(
            business_spaces_enabled=True,
            gateway_bind_host='127.0.0.1',
        ),
        home_paths=agent.home_paths,
        conversation_store=agent.conversation_store,
        tools=fake_tools,
    )

    captured_params = []
    monkeypatch.setattr(gateway_process, 'start_http_server', lambda port, paths, params=None: captured_params.append(params) or 'started')

    res = gateway_process._start_gateway_http(fake_agent, SimpleNamespace(state=Path('/tmp/state.json')), 8888)
    assert res == 'started'
    assert fake_agent._business_host_ports_wired is True
    assert fake_agent.business_space_reference_resolver is not None
    # 验证 G4 工具已注册 (business_space 含 spaces.archive / interfaces.* / assets.*，且独立注册采用确认工具)
    tool_names = [getattr(getattr(t, 'model_spec', None), 'name', '') for t in registered_tools]
    assert 'business_space' in tool_names
    assert 'business_assets_versions_accept' in tool_names
    space_tool = next(t for t in registered_tools if getattr(t, 'model_spec', None) and t.model_spec.name == 'business_space')
    space_actions = set(space_tool.model_spec.input_schema['properties']['action']['enum'])
    assert 'spaces.archive' in space_actions
    assert any(act.startswith('interfaces.') for act in space_actions)
    assert any(act.startswith('assets.') for act in space_actions)

    # 验证 business_spaces_enabled=False 时不装配
    fake_agent_disabled = SimpleNamespace(
        config=SimpleNamespace(
            business_spaces_enabled=False,
            gateway_bind_host='127.0.0.1',
        ),
        home_paths=agent.home_paths,
        conversation_store=agent.conversation_store,
        tools=fake_tools,
    )
    gateway_process._start_gateway_http(fake_agent_disabled, SimpleNamespace(state=Path('/tmp/state.json')), 8888)
    assert getattr(fake_agent_disabled, '_business_host_ports_wired', False) is False
