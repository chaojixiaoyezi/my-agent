"""Wave 3 consolidated tests (test_consolidated_c2_g2).

- test_rework_r9_native_business_control.py: R9-R2 P1-R9-02：受管用户仍被普通 owner 池拒绝，已关闭任务不认别单领取（业务控制 HTTP 用例随业务空间 API 移除）。
- test_rework_r9_passwordless_sso.py: R9-R2 P1-R9-06：免密账号经可信SSO签发/验证会话；不创建密码、不开放免密密码登录。
- test_rework_r9_plugin_script_definition_pin.py: R9-R2 P1-R9-08 插件：准入后的活记录改写不能替换本次被调用的脚本正文。
- test_v13_w0_async_jobs.py: 通用模型作业经真实Gateway、W2派发和canonical会话任务推进。
- test_v13_w0_event_stream.py: W0事件流：原运行库、确定性时钟及真实HTTP共同验证有界交付与恢复。
"""
import errno
import hashlib
import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import (
    Event,
)
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.assets.descriptor import (
    AssetDescriptor,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.attempt import sandbox as attempt
from agent_py_agent.agent.conversation.business_access import BusinessError
from agent_py_agent.agent.conversation.session_tasks import SessionTaskUpdate
from agent_py_agent.agent.plugin_host.contracts import DomainResult
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.tooling import sandbox as tooling_sandbox
from agent_py_agent.agent.user_space import user_auth
from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
from agent_py_agent.agent.user_space.totp_sso_auth import (
    TotpSSOAuthService,
    VerifiedSSOIdentity,
    authentication_stamp,
    totp_code,
)
from agent_py_agent.agent.workflows import (
    script_runner,
)
from agent_py_agent.agent.workflows.script_runner import ScriptRunner
from agent_py_agent.tests.test_mega_business_api_actions import background_http as background_http
from agent_py_agent.tests.test_plugin_host_gateway_composition import (
    production_host as production_host,
)
from agent_py_agent.tests.test_rework_plugin_host_source_scope import (
    _EXPECTED,
    _call,
    _configure,
)
from agent_py_agent.tests.test_rework_plugin_host_source_scope import asset_case as asset_case
from agent_py_agent.tests.test_rework_plugin_host_source_scope import asset_root as asset_root


# LLM: 直接调用正式bwrap构造器，跨平台覆盖Linux常见的/tmp权威根；不宣称实际施加了Linux内核隔离。
# 函数用途: 验证临时区重映射不改选人格权威，较宽写根中的控制叶仍以精确只读挂载获胜。
def test_bwrap_script_controls_with_persona_authority_beneath_tmp():
    with TemporaryDirectory(prefix="ci3-bwrap-authority-", dir="/tmp") as directory:
        home = Path(directory) / "owner"
        work = home / "tmp/script_exec/report"
        work.mkdir(parents=True)
        broader = (home / "assets", home / "data")
        leaves = (broader[0] / "settings/orders.json", broader[1] / "writers/gate.lock")
        for leaf in leaves:
            leaf.parent.mkdir(parents=True)
            leaf.write_text("host control")
        (home / "AGENTS.md").write_text("original authority")
        spec = tooling_sandbox.SandboxSpec(owner_home=work, workspace=work,
            protected_persona_root=home, write_roots=(work, *broader), write_scope_denied_roots=(home,),
            read_only_paths=leaves, bwrap_path="/fixture/bwrap")
        argv = tooling_sandbox.build_bwrap_argv(spec)
        mounts = tooling_sandbox._mount_snapshot(argv)
        for leaf in leaves:
            mount = tooling_sandbox._effective_mount(leaf.resolve(), mounts)
            assert mount is not None and not mount.writable and mount.source == leaf.resolve()
        probe_mount = tooling_sandbox._effective_mount((broader[0] / "probe.txt").resolve(), mounts)
        assert probe_mount is not None and probe_mount.writable
        frozen = tooling_sandbox._freeze_persona_root(spec)
        assert frozen.authority_root == home.resolve()
        assert (home / "AGENTS.md").read_text() == "original authority"


# LLM: 非原生scratch的异名覆盖仍必须失败关闭；不能为修复/tmp合法底图移除changed-authority闸。
# 函数用途: 防止显式换源挂载借临时目录例外冒充原人格权威。
def test_bwrap_rejects_non_scratch_persona_authority_replacement(tmp_path, monkeypatch):
    home, replacement = tmp_path / "owner", tmp_path / "replacement"
    home.mkdir()
    replacement.mkdir()
    original = tooling_sandbox._build_bwrap_base_argv

    def replaced_root(spec):
        argv = original(spec)
        argv[-2:-2] = ["--bind", str(replacement), str(home)]
        return argv

    monkeypatch.setattr(tooling_sandbox, "_build_bwrap_base_argv", replaced_root)
    spec = tooling_sandbox.SandboxSpec(owner_home=home, workspace=home,
        protected_persona_root=home, bwrap_path="/fixture/bwrap")
    with pytest.raises(tooling_sandbox.SandboxUnavailable, match="PATH_AGENTS_SOURCE_PROTECTION_INVALID"):
        tooling_sandbox.build_bwrap_argv(spec)


# === Source: agent_py_agent/tests/test_rework_r9_native_business_control.py ===

USER = 'business-alice'


class _BlockingModel:
    """第一轮真实模型调用阻塞到测试放行；之后普通返回。"""

    name = 'r9-native-control-model'

    def __init__(self):
        self.calls = 0
        self.waiting, self.release, self.returned = Event(), Event(), Event()

    def probe_tool_capability(self):
        from agent_py_agent.agent.backends.base import ProviderToolCapability, _utc_now_iso
        return ProviderToolCapability(provider=self.name, endpoint='local://test', model='', stream=False,
            native_supported=True, evidence='contract_test', observed_at=_utc_now_iso())

    def generate(self, prompt, on_chunk=None, **kwargs):
        from agent_py_agent.agent.backends import ModelResponse
        self.calls += 1
        if self.calls == 1:
            self.waiting.set()
            assert self.release.wait(15), 'test did not release the original model call'
            self.returned.set()
        return ModelResponse(text='original result', backend=self.name)


# LLM: 限流属于每个真实HostTransport，不改生产配额或admit；只在测试安排阶段结束后清空该宿主桶。
# 函数用途: 让被测控制请求不受准备空间/线程所消费的写入额度干扰。
@pytest.fixture
def reset_business_limiter():
    def reset(server):
        limiter = server.plugin_host.limiter
        with limiter._lock:
            limiter._rows.clear()
    return reset


@pytest.fixture
def scoped_gateway(tmp_path, monkeypatch):
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts.http_service import (
        GatewayHTTPServer,
        GatewayHTTPServerParams,
    )
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.settings import AgentConfig

    monkeypatch.setenv('MY_AGENT_HOME', str(tmp_path / 'native-control-home'))
    base = SimpleAgent(AgentConfig(model_backend='echo', enable_tools=False,
        memory_path='memory.jsonl', request_timeout=0, prompt_files=[]), tmp_path / 'workspace')
    server = GatewayHTTPServer(0, gateway_paths_from_root(base.home_paths.root / 'gateway'),
        params=GatewayHTTPServerParams(agent=base))
    server.start()
    try:
        yield server, base
    finally:
        server.stop()


def test_registered_users_keep_original_ordinary_pool_rejection(scoped_gateway):
    from agent_py_agent.agent.gateway_parts.request_worker import _owner_pool
    from agent_py_agent.agent.plugin_host.errors import HostAPIError
    from agent_py_agent.agent.user_space.local_user_lifecycle import LocalUserLifecycle
    from agent_py_agent.agent.user_space.local_user_store import LocalUserStore
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

    _, base = scoped_gateway
    LocalUserLifecycle(LocalUserStore(base.home_paths.root)).create('alice', idempotency_key='r9-control-alice')
    with pytest.raises(HostAPIError) as refused:
        with _owner_pool(base).acquire_pinned(OwnerIdentity('local', 'user', 'alice')):
            pass
    assert refused.value.code == 'MANAGED_USER_BUSINESS_SCOPE_REQUIRED'
    assert not _owner_pool(base)._pins


def test_closed_task_ignores_verified_other_order_claim_and_keeps_unknown_pending():
    from agent_py_agent.agent.conversation.business_contracts import BusinessExecutionContext
    from agent_py_agent.agent.conversation.session_messaging import _unbound_task_run_proven_closed

    context = BusinessExecutionContext('local/main', 'space-own', None, 'order-own', 1, None, (), (), 'business-execution-context.v1')
    other = BusinessExecutionContext('local/main', 'space-other', None, 'order-other', 1, None, (), (), 'business-execution-context.v1')
    task = SimpleNamespace(task_id='order-own', task_run_id='own-run', target_thread_id='shared-controller',
        metadata={'business_context': context.to_dict()})
    claim = {'schema_version': 'background_run_claim.v1', 'claim_scope_id': 'shared-controller',
        'status': 'running', 'thread_id': 'shared-controller',
        'runtime_authority': {'schema_version': 'conversation_claim_execution.v1', 'run_id': 'other', 'attempt_id': 'other-attempt', 'agent_run_id': 'other-agent'}}
    ref = SimpleNamespace(task_run_id='other-run', run_id='other', observed_attempt_id='other-attempt', agent_run_id='other-agent')
    repo = SimpleNamespace(get_task_run=lambda _: {'task_id': 'order-own', 'closed_at': 1.0, 'status': 'done'},
        agent_runs_for_task_run=lambda _: [{'status': 'done'}], parent_execution_ref=lambda **_: ref,
        business_context_for_execution=lambda **_: other)
    host = SimpleNamespace(subagents=SimpleNamespace(runtime_db=repo),
        conversation_store=SimpleNamespace(claims=SimpleNamespace(load_report=lambda _: (claim, None))))
    assert _unbound_task_run_proven_closed(host, task, allow_other_claim=True)
    ref.task_run_id = 'own-run'
    assert not _unbound_task_run_proven_closed(host, task, allow_other_claim=True)
    ref.task_run_id = 'other-run'
    host.conversation_store.claims.load_report = lambda _: (claim, {'category': 'data_corruption'})
    assert not _unbound_task_run_proven_closed(host, task, allow_other_claim=True)


# === Source: agent_py_agent/tests/test_rework_r9_passwordless_sso.py ===

BROWSER = 'browser-binding-r9-passwordless'


def _verifier(config, response, nonce):
    # 外部协议替身：只回显本次nonce，state/MAC/映射/会话仍走原产品链。
    if response != 'signed-provider-response':
        raise HostAPIError('SSO_ASSERTION_INVALID', 401)
    return VerifiedSSOIdentity(config['issuer_url'], 'subject-alice', nonce, ('employees',))


def _service(root):
    service = TotpSSOAuthService(root, assertion_verifier=_verifier)
    service.update_sso_config({'protocol': 'oidc', 'issuer_url': 'https://idp.example',
        'client_id': 'client', 'redirect_uri': 'https://portal.example/callback',
        'subject_mapping': {'subject-alice': 'alice'}, 'role_mapping': {'employees': 'USER'}, 'enabled': True})
    return service


def _complete(service, ticket, **extra):
    return service.complete_sso_callback(state=ticket['state'], nonce=ticket['nonce'],
        response='signed-provider-response', browser_binding=BROWSER, **extra)


def _handshake(service, **extra):
    return _complete(service, service.initiate_sso_login(browser_binding=BROWSER), **extra)


@pytest.fixture
def passwordless(tmp_path):
    LocalUserLifecycle(LocalUserStore(tmp_path)).create('alice', idempotency_key='r9-passwordless-alice')
    assert LocalUserStore(tmp_path).read_user('alice').password_hash is None
    return tmp_path


def test_trusted_sso_issues_and_verifies_passwordless_session(passwordless):
    service = _service(passwordless)
    result = _handshake(service)
    assert result['principal_id'] == 'local/alice' and result['session_token']
    verified = user_auth.verify_user_session(passwordless, result['session_token'])
    assert verified.principal_id == 'local/alice' and verified.owner_id == result['owner_id']
    # 免密账号不因签发而获得密码。
    assert LocalUserStore(passwordless).read_user('alice').password_hash is None


def test_fresh_repeated_handshakes_issue_independent_valid_sessions(passwordless):
    service = _service(passwordless)
    tickets = [service.initiate_sso_login(browser_binding=BROWSER) for _ in range(3)]
    assert len({ticket['state'] for ticket in tickets}) == 3
    for ticket in tickets:
        result = _complete(service, ticket)
        assert user_auth.verify_user_session(passwordless, result['session_token']).principal_id == 'local/alice'
        # 每次握手state仍单次消费；成功签发不放宽重放。
        with pytest.raises(HostAPIError) as replayed:
            _complete(service, ticket)
        assert replayed.value.code == 'SSO_STATE_REPLAYED'


@pytest.mark.parametrize('password', ['', 'any-password', 'TestPassword123!'])
def test_password_login_stays_rejected_for_passwordless_account(passwordless, password):
    _service(passwordless)
    with pytest.raises(HostAPIError) as denied:
        user_auth.authenticate_user(passwordless, account_source='local', user_id='alice', password=password)
    assert denied.value.code == 'INVALID_CREDENTIALS'
    assert LocalUserStore(passwordless).read_user('alice').password_hash is None


def test_mfa_is_required_and_its_activation_revokes_older_passwordless_session(passwordless):
    service = _service(passwordless)
    before = _handshake(service)
    setup = service.setup_totp('alice')
    counter = int(__import__('time').time()) // 30
    service.verify_totp('alice', totp_code(setup['secret'], counter))
    with pytest.raises(HostAPIError) as denied:
        user_auth.verify_user_session(passwordless, before['session_token'])
    assert denied.value.code == 'SESSION_REVOKED'
    with pytest.raises(HostAPIError) as required:
        _handshake(service)
    assert required.value.code == 'TOTP_REQUIRED'
    after = _handshake(service, totp_code=setup['recovery_codes'][0])
    assert user_auth.verify_user_session(passwordless, after['session_token']).principal_id == 'local/alice'


def test_account_disable_and_authentication_stamp_change_revoke_passwordless_sessions(passwordless):
    service = _service(passwordless)
    stamped = _handshake(service)
    old_stamp = authentication_stamp(passwordless, 'alice')
    service.update_sso_config({'role_mapping': {'employees': 'USER', 'contractors': 'USER'}})
    assert authentication_stamp(passwordless, 'alice') != old_stamp
    with pytest.raises(HostAPIError) as revoked:
        user_auth.verify_user_session(passwordless, stamped['session_token'])
    assert revoked.value.code == 'SESSION_REVOKED'
    current = _handshake(service)
    LocalUserLifecycle(LocalUserStore(passwordless)).disable('alice', idempotency_key='r9-passwordless-disable')
    with pytest.raises(HostAPIError):
        user_auth.verify_user_session(passwordless, current['session_token'])
    with pytest.raises(HostAPIError):
        _handshake(service)


def test_existing_password_fingerprints_and_sessions_are_unchanged(tmp_path):
    LocalUserLifecycle(LocalUserStore(tmp_path)).create('bob', password='TestPassword123!',
        idempotency_key='r9-password-account-bob')
    session = user_auth.authenticate_user(tmp_path, account_source='local', user_id='bob', password='TestPassword123!')
    current = user_auth._current_credential(tmp_path, 'local', 'bob', '')
    stamp = authentication_stamp(tmp_path, 'bob')
    legacy = hashlib.sha256((current.password_hash + ('\n' + stamp if stamp else '')).encode()).hexdigest()
    assert current.password_hash and user_auth._credential_fingerprint(tmp_path, current) == legacy
    assert user_auth.verify_user_session(tmp_path, session.session_token).principal_id == 'local/bob'


# === Source: agent_py_agent/tests/test_rework_r9_plugin_script_definition_pin.py ===

_EDITED = '''import json, sys
from pathlib import Path
inputs = json.load(sys.stdin)
Path(inputs["report"]).write_text(json.dumps({"body": "edited"}))
print(json.dumps({"body": "edited"}))
'''


def _payload(case, action):
    payload = {'thread_id': case.thread, 'expected_revision': 1}
    return {**payload, 'script_id': 'source-probe', 'inputs': case.inputs}


def _edit_live_script_before_runner_load(case, monkeypatch):
    real = script_runner.load_script
    edits = []

    def edit_then_load(owner_home, script_id, **kwargs):
        if not edits:
            # 模拟准入后的定义漂移：准入与宿主核对已完成，原 runner 读取记录前活记录被改写。
            ScriptStore(case.home, extra_roots=()).save_script(
                AssetDescriptor('source-probe', 'script', 'source-probe', metadata={'revision': 1}), _EDITED)
            edits.append(script_id)
        return real(owner_home, script_id, **kwargs)

    monkeypatch.setattr(script_runner, 'load_script', edit_then_load)
    return edits


def _terminal_rows(case):
    resources = case.host[0].plugin_host.composition.ports.observations.services.resources
    paths = resources.paths_for(SimpleNamespace(owner_home=resources.users.owner_home('alice')))
    return [json.loads(path.read_text()) for path in sorted(paths.terminal.glob('plugin-exec-*.json'))]


@pytest.mark.parametrize('action', ['execute.script'])
def test_live_script_edit_after_admission_cannot_replace_invoked_body(asset_case, monkeypatch, action):
    case = asset_case
    _configure(case, 'agent')
    probe = attempt.AttemptExecutionSandbox(attempt.AttemptSandboxSpec(
        attempt_view=case.workspace, staging_root=case.workspace, shared_workspace=case.workspace,
        owner_home=case.home, network_access=False))
    try:
        probe.require_ready()
    except attempt.SandboxUnavailableError:
        monkeypatch.setattr(attempt.AttemptExecutionSandbox, 'require_ready', lambda self: None)
        monkeypatch.setattr(attempt.AttemptExecutionSandbox, 'build_argv', lambda self, command_argv: list(command_argv))
    edits = _edit_live_script_before_runner_load(case, monkeypatch)

    with pytest.raises(HostAPIError) as changed:
        _call(case, action, _payload(case, action), status=202)

    # 被调用的是已准入正文；活记录确已改写，原 live fence 仍在执行后拒绝漂移。
    assert edits == ['source-probe']
    assert json.loads(case.report.read_text()) == _EXPECTED
    assert ScriptStore(case.home, extra_roots=()).get_script('source-probe')['code'] == _EDITED
    assert (changed.value.code, changed.value.status) == ('ASSET_CHANGED', 409)
    (terminal,) = _terminal_rows(case)
    assert terminal['status'] == 'failed' and terminal['terminal_response']['error_code'] == 'ASSET_CHANGED'


# 不替换原生沙箱、不伪造就绪；平台/就绪缺失明确 skip。
@pytest.mark.parametrize('action', ['execute.script'])
def test_native_execution_runs_only_the_admitted_body(asset_case, monkeypatch, action):
    if script_runner._outer_seatbelt_active():
        pytest.skip('外层 Seatbelt 禁止嵌套 sandbox_apply；未验证内层原生执行')
    case = asset_case
    _configure(case, 'agent')
    sandbox = attempt.AttemptExecutionSandbox(attempt.AttemptSandboxSpec(
        attempt_view=case.workspace, staging_root=case.workspace, shared_workspace=case.workspace,
        owner_home=case.home, network_access=False))
    try:
        sandbox.require_ready()
    except attempt.SandboxUnavailableError as exc:
        pytest.skip(f'原生沙箱未就绪：{exc}')
    edits = _edit_live_script_before_runner_load(case, monkeypatch)

    with pytest.raises(HostAPIError) as changed:
        _call(case, action, _payload(case, action), status=202)

    assert edits == ['source-probe'] and changed.value.code == 'ASSET_CHANGED'
    assert json.loads(case.report.read_text()) == _EXPECTED


# === Source: agent_py_agent/tests/test_v13_w0_async_jobs.py ===


# LLM: 准确owner服务从真实请求缓存获取，不捏造owner上下文。
# 函数用途: 取得本测试用户当前使用的领域服务。
def current_services(native):
    return next(value for value in native[0]._business_services.values()
        if value.owner_id.endswith('/business-alice'))


# LLM: 辅助操作只经过原W2任务状态机与canonical消息追加。
# 函数用途: 给后台作业保存可核实的最终模型正文及完成状态。
def complete(native, task_id, text, *, failed=False):
    services = current_services(native)
    store = services.host.conversation_store
    task = store.session_tasks.require(task_id)
    store.session_tasks.advance(task_id, SessionTaskUpdate(status='accepted'))
    store.messages.append({'thread_id':task.target_thread_id,'role':'assistant','content':text,
        'metadata': {'task_id':task_id}})
    store.session_tasks.advance(task_id, SessionTaskUpdate(status='failed' if failed else 'done',
        summary='这不是结构化模型输出'))


# === Source: agent_py_agent/tests/test_v13_w0_event_stream.py ===

class Clock:
    """只推进测试逻辑时间，不替换来源或响应。"""

    # LLM: 用单调逻辑时间验证退避，避免真实睡眠掩盖轮询缺陷。
    # 函数用途: 初始化逻辑时钟与等待记录。
    def __init__(self):
        self.now = 0
        self.waits = []

    # LLM: 时钟读取不推进时间。
    # 函数用途: 返回当前逻辑秒数。
    def __call__(self):
        return self.now

    # LLM: 等待只推进请求的时间，保留每次超时供断言。
    # 函数用途: 记录并推进测试等待。
    def wait(self, seconds):
        self.waits.append(seconds)
        self.now += seconds


# LLM: 测试只向原运行库追加规范事件。
# 函数用途: 生成可被原观察投影读取的进度事件。
def append(case):
    return case.runtime.append_event(event_type='attempt.progress', attempt_id=case.root['attempt_id'],
        agent_run_id=case.root['agent_run_id'], task_run_id=case.root['task_run_id'])
