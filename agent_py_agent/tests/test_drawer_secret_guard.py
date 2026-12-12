"""真实凭据卡、固定脚本沙箱和监控池共用的抽屉隔离回归。"""
import base64
import json
import os
import stat
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.gateway_parts.private_interaction_service import (
    resolve_private_interaction,
)
from agent_py_agent.agent.tooling.host_output_redaction import (
    credential_echo_variants,
    turn_credential_redaction,
)
from agent_py_agent.agent.user_space.task_credentials import request_credential_card
from agent_py_agent.tests import test_space_shared_credential_pool as pool
from agent_py_agent.tests.test_monitor_pre_script_e2e import _create_monitor, _round, _save_script

_SCRIPT = r'''
import base64, json, os, re, signal, sys
from pathlib import Path
from urllib.parse import quote

opts = json.load(sys.stdin)
cursor = Path("cursor")
if opts.get("watermark"):
    cursor.write_text("2026-12-11")
    sys.exit(0)
if opts.get("inspect"):
    assert "MY_AGENT_CREDENTIAL_FILES" not in os.environ
    assert not cursor.exists()
    assert not os.listdir(".")
    try:
        assert not os.listdir(opts["inspect"])
    except (PermissionError, FileNotFoundError):
        pass
    sys.exit(0)
if opts.get("large"):
    with open("history", "wb") as f:
        f.truncate(8 * 1024 * 1024 + 1)
    sys.exit(0)
files = json.loads(os.environ["MY_AGENT_CREDENTIAL_FILES"])
with open(list(files.values())[-1]) as f:
    value = json.load(f)["values"]["secret"]
if opts.get("directory") or opts.get("populated") or opts.get("blocked_dir") or opts.get("recreated"):
    folder = Path(quote(value, safe=""))
    folder.mkdir()
    if opts.get("populated"):
        (folder / "state").write_text("watermark")
    sys.exit(0)
if opts.get("url") or opts.get("echo"):
    path = quote(value)
    lower = re.sub(r"%[0-9A-F]{2}", lambda m: m[0].lower(), path)
    if opts.get("echo"):
        print(path, lower)
    else:
        cursor.write_text(path)
        Path("lower").write_text(lower)
    sys.exit(0)
if opts.get("encoded"):
    sub = Path("cache")
    sub.mkdir()
    with open(os.environ["MY_AGENT_CREDENTIAL_FILE"]) as f:
        first = json.load(f)["values"]["secret"]
    for name, text in [
        (quote(first, safe=""), "no content"),
        ("standard", base64.b64encode(value.encode()).decode()),
        ("urlsafe", base64.urlsafe_b64encode(value.encode()).decode().rstrip("=")),
        ("quoted", quote(value, safe="")),
        ("escaped", json.dumps(value)),
    ]:
        (sub / name).write_bytes(b"\x00" + text.encode())
        print(text, file=sys.stderr)
    sys.exit(9)
cursor.write_text(value)
if opts.get("wait"):
    Path("ready").touch()
    signal.pause()
'''


@pytest.mark.parametrize('kind', ('main', 'user'))
@pytest.mark.parametrize('username_bytes', (6, 7, 8))
def test_basic_auth_drawer(tmp_path, kind, username_bytes):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    username = 'u' * username_bytes
    secret = pool._secret(kind, 'basic')
    ref, _ = request_credential_card(agent, url=pool.PORTAL, authentication='basic')
    row = pool._row(space, ref)
    body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
    body.update(decision='submit', fields={'username': username, 'secret': secret})
    assert resolve_private_interaction(agent, body, channel='feishu', actor_id=space.actor)['ok']
    _save_script(space, 'basic_cache', '''
import base64, json, os
from pathlib import Path
with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as f:
    values = json.load(f)['values']
pair = (values['username'] + ':' + values['secret']).encode()
Path('header').write_bytes(b'Basic ' + base64.b64encode(pair))
''')
    result = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'basic_cache', 'credentials': [pool.PORTAL]})
    receipt = json.loads(result.output)
    assert receipt['started'] and receipt['exit_code'] == 0
    header = Path(agent.home_paths.owner_home_dir) / 'script_data' / 'basic_cache' / 'header'
    encoded = base64.b64encode(f'{username}:{secret}'.encode())
    survived = header.is_file() and header.read_bytes() == b'Basic ' + encoded
    assert not survived
    assert not result.ok and receipt['error_code'] == 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED'
    assert not header.exists()
    moved, = (agent.home_paths.root / 'secrets' / 'drawer_quarantine').glob('*/*')
    intact = moved.read_bytes() == b'Basic ' + encoded
    assert intact
    visible = json.dumps([result.output, result.metadata, space.texts], default=str)
    assert not any(value in visible for value in (secret, encoded.decode()))


@pytest.mark.parametrize('kind', ('main', 'user'))
@pytest.mark.parametrize('write_secrets', (False, True))
def test_drawer_card_fields(tmp_path, kind, write_secrets):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    username = 'operator'
    # 自定义字段即使名字像账号也使用密码控件。卡片允许只有一个空白字符的密码。
    fields = dict(username=username, password=chr(9), token=chr(167), api_key=chr(182),
                  cookie=chr(164), account=pool._secret(kind, 'custom'))
    options = pool.CredentialCardOptions(fields=[{'name': name, 'label': name} for name in fields])
    ref, _ = request_credential_card(agent, url=pool.PORTAL, authentication='collected', options=options)
    row = pool._row(space, ref)
    body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
    body.update(decision='submit', fields=fields)
    assert resolve_private_interaction(agent, body, channel='feishu', actor_id=space.actor)['ok']
    _save_script(space, 'account_state', '''
import json, os, sys
from pathlib import Path
with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as f:
    values = json.load(f)['values']
username = values.pop('username')
if json.load(sys.stdin)['write_secrets']:
    for name, value in values.items():
        Path(name).write_text(value)
else:
    Path(username + '.state').touch()
    Path('log').write_text('logged in as ' + username)
''')
    result = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'account_state',
                        'credentials': [pool.PORTAL], 'inputs': {'write_secrets': write_secrets}})
    receipt = json.loads(result.output)
    assert receipt['started'] and receipt['exit_code'] == 0
    drawer = Path(agent.home_paths.owner_home_dir) / 'script_data' / 'account_state'
    quarantine = agent.home_paths.root / 'secrets' / 'drawer_quarantine'
    if write_secrets:
        assert not result.ok and receipt['error_code'] == 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED'
        assert not any(drawer.iterdir())
        intact = sorted(p.read_text() for p in quarantine.glob('*/*')) == sorted(
            value for name, value in fields.items() if name != 'username')
        assert intact
    else:
        log = drawer / 'log'
        kept = (drawer / (username + '.state')).is_file()
        intact = log.is_file() and log.read_text() == 'logged in as ' + username
        assert (result.ok, kept, intact, quarantine.exists()) == (True, True, True, False)
        assert receipt['error_code'] == ''


@pytest.mark.parametrize('kind', ('main', 'user'))
@pytest.mark.parametrize('stored', (False, True), ids=('requested', 'stored'))
def test_drawer_signing_key(tmp_path, kind, stored):
    space = pool._space(tmp_path, kind)
    signing = {'authentication': 'signature', 'auth_config': {
        'algorithm': 'hmac-sha256', 'secret_field': 'username', 'parts': [{'request': 'method'}]}}
    request = pool._tool(space, 'request_credentials', {
        'operation': 'request', 'url': pool.PORTAL, 'fields': [{'name': 'username', 'label': '账号'}],
        **({'authentication': 'collected'} if stored else signing)})
    assert request.ok
    ref = json.loads(request.output)['credential_ref']
    row = pool._row(space, ref)
    key = pool._secret(kind, 'signing')
    body = {name: row[name] for name in ('reference', 'message_id', 'chat_id')}
    body.update(decision='submit', fields={'username': key})
    assert resolve_private_interaction(space.agent, body, channel='feishu', actor_id=space.actor)['ok']
    if stored:
        # 旧卡可在收集后绑定签名，换宿主后只能从原有 v2 记录恢复用途。
        configured = pool._tool(space, 'request_credentials', {
            'operation': 'configure', 'credential_ref': ref, **signing})
        assert configured.ok
        pool._release(space)
        space = pool._space(tmp_path, kind)
    row = pool._row(space, ref)
    assert row['schema_version'] == 'task_credential.v2' and row['status'] == 'ready'
    assert row['authentication'] == 'signature' and row['auth_config']['secret_field'] == 'username'
    _save_script(space, 'signature_state', '''
import json, os
from pathlib import Path
with open(os.environ['MY_AGENT_CREDENTIAL_FILE']) as f:
    Path('state').write_text(json.load(f)['values']['username'])
''')
    result = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'signature_state',
                                          'credentials': [pool.PORTAL]})
    receipt = json.loads(result.output)
    assert receipt['started'] and receipt['exit_code'] == 0
    home = space.agent.home_paths
    state = Path(home.owner_home_dir) / 'script_data' / 'signature_state' / 'state'
    moved = list((home.root / 'secrets' / 'drawer_quarantine').glob('*/*'))
    survived = state.is_file() and state.read_text() == key
    intact = len(moved) == 1 and moved[0].read_text() == key
    exposed = key in json.dumps([result.output, result.metadata, space.texts], default=str)
    assert (result.ok, survived, state.exists(), intact, exposed) == (False, False, False, True, False)
    assert receipt['error_code'] == 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED'


def _timeout_after_write(monkeypatch, ready):
    from agent_py_agent.agent.tooling import process_registry
    from agent_py_agent.agent.workflows import script_runner

    # 只控制存活轮询后的期限检查。启动、进程身份及回收仍使用真实时钟。
    observe = process_registry.observe_owned_posix_root
    clock = SimpleNamespace(time=time.time, monotonic=time.monotonic, sleep=time.sleep)
    before = time.monotonic()

    def deadline_tick():
        clock.monotonic = time.monotonic
        return time.monotonic() + 1 if ready.is_file() else before

    def poll(process):
        exited = observe(process)
        if exited is not True:
            clock.monotonic = deadline_tick
        return exited

    monkeypatch.setattr(script_runner, 'time', clock)
    monkeypatch.setattr(process_registry, 'observe_owned_posix_root', poll)


@pytest.mark.parametrize('kind', ('main', 'user'))
def test_existing_cursor_directory(tmp_path, kind):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    drawer = Path(agent.home_paths.owner_home_dir) / 'script_data' / 'sync'
    quarantine = agent.home_paths.root / 'secrets' / 'drawer_quarantine'
    _save_script(space, 'sync', r'''
import json, os, sys
from pathlib import Path

folder = Path("snapshots")
assert (folder / "offset").read_text() == "710223"
if json.load(sys.stdin).get("write"):
    with open(os.environ["MY_AGENT_CREDENTIAL_FILE"]) as f:
        values = json.load(f)["values"]
    Path("pending").rename(folder / (values["secret"] + "-new"))
    (folder / "state").write_text(values["secret"])
''')
    folder = drawer / 'snapshots'
    folder.mkdir(parents=True)
    cursor = folder / 'offset'
    cursor.write_text('710223')
    (folder / 'state').touch()
    (drawer / 'pending').mkdir()
    before = folder.stat()
    reference, _ = pool.request_credential_card(agent, url=pool.PORTAL, authentication='basic',
                                                options=pool.CredentialCardOptions())
    row = pool._row(space, reference)
    body = {key: row[key] for key in ('reference', 'message_id', 'chat_id')}
    fields = {'username': 'operator', 'secret': folder.name[:4]}
    body.update(decision='submit', fields=fields)
    assert pool.resolve_private_interaction(agent, body, channel='feishu', actor_id=space.actor)['ok']
    assert folder.stat().st_ctime_ns == before.st_ctime_ns

    params = {'action': 'run', 'script_id': 'sync', 'credentials': [pool.PORTAL]}
    read = pool._tool(space, 'scripts', params)
    receipt = json.loads(read.output)
    assert receipt['started'] and receipt['exit_code'] == 0
    intact = cursor.is_file() and cursor.read_text() == '710223'
    assert (read.ok, receipt['error_code'], intact, quarantine.exists()) == (True, '', True, False)
    assert folder.stat().st_ctime_ns == before.st_ctime_ns

    # 写入子项会改变父目录时间，但父目录本身没有改名。
    write = pool._tool(space, 'scripts', {**params, 'inputs': {'write': True}})
    receipt = json.loads(write.output)
    assert not write.ok and receipt['exit_code'] == 0
    assert receipt['error_code'] == 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED'
    assert '[已隐藏]/[已隐藏]' in receipt['error_message'] and '[已隐藏]/state' in receipt['error_message']
    assert not any(value in write.output for value in credential_echo_variants(fields.values()))
    assert os.path.samestat(before, folder.stat()) and list(folder.iterdir()) == [cursor]
    assert cursor.read_text() == '710223'
    assert sorted(path.is_dir() for path in quarantine.glob('*/*')) == [False, True]


@pytest.mark.parametrize('kind', ('main', 'user'))
@pytest.mark.parametrize('case', (
    'plain', 'encoded', 'timeout', 'deadline', 'cancel', 'monitor', 'large', 'blocked',
    'url', 'echo', 'directory', 'populated', 'blocked_dir', 'recreated',
))
def test_credential_drawer(tmp_path, kind, case, caplog, monkeypatch):
    space = pool._space(tmp_path, kind)
    agent = space.agent
    drawer = Path(agent.home_paths.owner_home_dir) / 'script_data' / 'sync'
    quarantine = agent.home_paths.root / 'secrets' / 'drawer_quarantine'
    pool._submit(space, pool.PORTAL, secret=pool._secret(kind, 'first'))
    pool._submit(space, pool.LOG_PORTAL, secret='???"中 /' + pool._secret(kind, 'second'), alias=pool.LOG_ALIAS)
    _save_script(space, 'sync', _SCRIPT)
    params = {'action': 'run', 'script_id': 'sync', 'credentials': [pool.PORTAL, pool.LOG_ALIAS]}
    message = '脚本把账号密码写进了抽屉文件 cursor，已隔离；请改脚本只存水位线等状态'
    if case == 'plain':
        clean = pool._tool(space, 'scripts', {**params, 'inputs': {'watermark': True}})
        receipt = json.loads(clean.output)
        assert clean.ok and receipt['started'] and receipt['exit_code'] == 0
        assert receipt['stdout'] == receipt['stderr_tail'] == receipt['error_code'] == receipt['error_message'] == ''
        assert list(drawer.iterdir()) == [drawer / 'cursor']
        assert (drawer / 'cursor').read_text() == '2026-12-11' and not quarantine.exists()

    if case == 'deadline':
        # 真实子进程返回 0，固定超时判定与回收之间的交错，不依赖信号抵达顺序。
        from agent_py_agent.agent.workflows import script_runner

        execute = script_runner._execute

        def timeout_before_reap(command, folder, environment, input_json, timeout, capture):
            code, out, err, reason, cleanup = execute(command, folder, environment, input_json, timeout, capture)
            assert code == 0 and not reason and not cleanup
            capture['error_code'] = 'SCRIPT_TIMEOUT'
            return code, out, err, 'SCRIPT_TIMEOUT', cleanup

        monkeypatch.setattr(script_runner, '_execute', timeout_before_reap)
    if case in ('blocked', 'blocked_dir'):
        quarantine.parent.mkdir(parents=True, exist_ok=True)
        quarantine.touch()
    if case == 'recreated':
        from agent_py_agent.agent.workflows import drawer_secret_guard

        # 只在隔离模块内插入另一个写者，目标 inode 正确时原名也可能再次出现。
        ops = SimpleNamespace(**vars(os))

        def recreate(src, dst, *, src_dir_fd, dst_dir_fd):
            os.rename(src, dst, src_dir_fd=src_dir_fd, dst_dir_fd=dst_dir_fd)
            os.mkdir(src, dir_fd=src_dir_fd)

        ops.rename = recreate
        monkeypatch.setattr(drawer_secret_guard, 'os', ops)
    if case == 'monitor':
        job = _create_monitor(space, 'sync', targets=params['credentials'])
        run = _round(space, job)
        assert len(run.model) == 1
        prompt = run.model[0]['wake_signal']['metadata']['scheduler_prompt']
        record = agent.scheduler_repository.get_active_run(run.run_id)['pre_script_observation']
        assert record['status'] == 'failed' and record['exit_code'] == 0
        assert message in prompt and '脚本出错了' in prompt
        public = [prompt, record]
    else:
        if case == 'cancel':
            token = CancellationToken(_external_check=(drawer / 'ready').exists)
            current = agent._current_run_params
            redaction = write_boundary_with_runtime_ledger(agent, current)['_host_output_redaction']
            use = redaction._credential_use.begin_invocation(redaction)
            try:
                with bind_cancellation_token(token):
                    result = agent.tools.tools['scripts'].execute_scoped(
                        {**params, 'inputs': {'wait': True}, 'timeout_seconds': 5},
                        SimpleNamespace(credential_use=use, execution_authority_check=None))
            finally:
                use.disarm()
                turn_credential_redaction(agent, current).close()
        else:
            if case == 'timeout':
                _timeout_after_write(monkeypatch, drawer / 'ready')
                params.update(inputs={'wait': True}, timeout_seconds=1)
            elif case != 'plain':
                params['inputs'] = {case: True}
            result = pool._tool(space, 'scripts', params)
        receipt = json.loads(result.output)
        if case in ('encoded', 'timeout', 'deadline'):
            # 未结算的操作禁止重放；公开的脚本回执保留在工具结果的结构化字段里。
            details = result.metadata['handler_details']
            assert result.effect_outcome == details['effect_outcome'] == details['credential_execution']['effect_outcome']
            assert receipt['reported_error_code'] == result.metadata['reported_error_code'] == details['error_code']
            assert result.retryable is False
            receipt = details
        assert receipt['started'] is True
        if case == 'echo':
            assert result.ok
            masked = receipt['stdout'].split() == ['[REDACTED]', '[REDACTED]']
            assert masked
            assert not quarantine.exists()
            return
        if case == 'large':
            assert not result.ok and receipt['exit_code'] == 0
            assert receipt['error_code'] == 'SCRIPT_DRAWER_SCAN_INCOMPLETE'
            assert receipt['error_code'] in receipt['stderr_tail']
            assert '8388608' in receipt['stderr_tail'] and 'history' in receipt['stderr_tail']
            assert not quarantine.exists()
            return
        assert not result.ok
        if case in ('blocked', 'blocked_dir', 'recreated'):
            assert receipt['error_code'] == 'SCRIPT_DRAWER_QUARANTINE_FAILED'
            assert '隔离未确认' in receipt['error_message'] and '已隔离' not in result.output
            if case != 'blocked':
                assert '[已隐藏]' in receipt['error_message'] and any(path.is_dir() for path in drawer.iterdir())
            else:
                assert 'cursor' in receipt['error_message'] and (drawer / 'cursor').is_file()
            assert not any(value in result.output for value in credential_echo_variants(space.secrets))
            return
        assert receipt['error_code'] == ('CANCELLED' if case == 'cancel' else 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED')
        if case == 'encoded':
            assert receipt['exit_code'] == 9 and receipt['cleanup_failed'] is False
            for name in ('standard', 'urlsafe', 'quoted', 'escaped'):
                assert 'cache/' + name in receipt['error_message']
            assert '[已隐藏]' in receipt['error_message']
            assert not list((drawer / 'cache').iterdir())
        else:
            if case in ('directory', 'populated'):
                assert '[已隐藏]' in receipt['error_message'] and '已隔离' in receipt['error_message']
                assert not any(drawer.iterdir())
            elif case == 'url':
                assert all(name in receipt['error_message'] for name in ('cursor', 'lower'))
            else:
                assert message in receipt['stderr_tail']
            if case == 'timeout':
                assert (drawer / 'ready').is_file()
                assert 'SCRIPT_TIMEOUT' in receipt['stderr_tail'] and receipt['exit_code'] != 0
            if case == 'deadline':
                assert 'SCRIPT_TIMEOUT' in receipt['stderr_tail'] and receipt['exit_code'] == 0
            if case == 'plain':
                assert receipt['exit_code'] == 0 and message in receipt['error_message']
                assert receipt['effect_outcome'] == 'failed'
        completed = case in ('plain', 'url', 'directory', 'populated')
        assert receipt['credential_execution']['effect_outcome'] == ('failed' if completed else 'unknown')
        public = [result.output, getattr(result, 'metadata', {})]
    assert not (drawer / 'cursor').exists()
    assert stat.S_IMODE(quarantine.stat().st_mode) == 0o700
    moved = list(quarantine.glob('*/*'))
    assert len(moved) == {'encoded': 5, 'url': 2}.get(case, 1)
    if case in ('directory', 'populated'):
        folder, = moved
        assert folder.is_dir() and stat.S_IMODE(folder.stat().st_mode) == 0o700
        assert len(folder.name) == 32 and all(c in '0123456789abcdef' for c in folder.name)
        if case == 'populated':
            assert (folder / 'state').read_text() == 'watermark'
        else:
            assert not any(folder.iterdir())
    else:
        assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in moved)
    if case in ('plain', 'url', 'directory', 'populated'):
        later = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'sync', 'inputs': {'inspect': str(quarantine)}})
        assert later.ok
    visible = json.dumps([*public, space.texts, caplog.text], ensure_ascii=False, default=str)
    assert not any(value in visible for value in credential_echo_variants(space.secrets))
