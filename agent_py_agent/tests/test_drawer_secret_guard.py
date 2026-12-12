"""真实凭据卡、固定脚本沙箱和监控池共用的抽屉隔离回归。"""
import json
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.tool_runtime_ledger import write_boundary_with_runtime_ledger
from agent_py_agent.agent.common.cancellation import CancellationToken, bind_cancellation_token
from agent_py_agent.agent.tooling.host_output_redaction import (
    credential_echo_variants,
    turn_credential_redaction,
)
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
@pytest.mark.parametrize('case', (
    'plain', 'encoded', 'timeout', 'deadline', 'cancel', 'monitor', 'large', 'blocked',
    'url', 'echo',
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
    if case == 'blocked':
        quarantine.parent.mkdir(parents=True, exist_ok=True)
        quarantine.touch()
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
                params.update(inputs={'wait': True}, timeout_seconds=1)
            elif case != 'plain':
                params['inputs'] = {case: True}
            result = pool._tool(space, 'scripts', params)
        receipt = json.loads(result.output)
        assert receipt['started'] is True
        if case == 'echo':
            assert result.ok
            masked = receipt['stdout'].split() == ['[REDACTED]', '[REDACTED]']
            assert masked
            assert not quarantine.exists()
            return
        if case == 'large':
            assert result.ok and 'SCRIPT_DRAWER_SCAN_INCOMPLETE' in receipt['stderr_tail']
            assert '8388608' in receipt['stderr_tail'] and 'history' in receipt['stderr_tail']
            assert not quarantine.exists()
            return
        assert not result.ok
        if case == 'blocked':
            assert receipt['error_code'] == 'SCRIPT_DRAWER_QUARANTINE_FAILED'
            assert 'cursor' in receipt['error_message'] and '隔离未确认' in receipt['error_message']
            assert '已隔离' not in result.output and (drawer / 'cursor').is_file()
            assert not any(value in result.output for value in credential_echo_variants(space.secrets))
            return
        assert receipt['error_code'] == ('CANCELLED' if case == 'cancel' else 'SCRIPT_DRAWER_CREDENTIAL_QUARANTINED')
        if case == 'encoded':
            assert receipt['exit_code'] == 9
            for name in ('standard', 'urlsafe', 'quoted', 'escaped'):
                assert 'cache/' + name in receipt['error_message']
            assert '[已隐藏]' in receipt['error_message']
            assert not list((drawer / 'cache').iterdir())
        else:
            if case == 'url':
                assert all(name in receipt['error_message'] for name in ('cursor', 'lower'))
            else:
                assert message in receipt['stderr_tail']
            if case == 'timeout':
                assert 'SCRIPT_TIMEOUT' in receipt['stderr_tail'] and receipt['exit_code'] != 0
            if case == 'deadline':
                assert 'SCRIPT_TIMEOUT' in receipt['stderr_tail'] and receipt['exit_code'] == 0
            if case == 'plain':
                assert receipt['exit_code'] == 0 and message in receipt['error_message']
                assert receipt['effect_outcome'] == 'failed'
        assert receipt['credential_execution']['effect_outcome'] == ('failed' if case in ('plain', 'url') else 'unknown')
        public = [result.output, getattr(result, 'metadata', {})]
    assert not (drawer / 'cursor').exists()
    assert stat.S_IMODE(quarantine.stat().st_mode) == 0o700
    moved = list(quarantine.glob('*/*'))
    assert len(moved) == {'encoded': 5, 'url': 2}.get(case, 1)
    assert all(stat.S_IMODE(path.stat().st_mode) == 0o600 for path in moved)
    if case in ('plain', 'url'):
        later = pool._tool(space, 'scripts', {'action': 'run', 'script_id': 'sync', 'inputs': {'inspect': str(quarantine)}})
        assert later.ok
    visible = json.dumps([*public, space.texts, caplog.text], ensure_ascii=False, default=str)
    assert not any(value in visible for value in credential_echo_variants(space.secrets))
