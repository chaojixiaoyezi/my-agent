"""网络关闭时，脚本启动须由宿主系统沙箱约束。"""

import shlex
import socket
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.workflows import script_runner


@pytest.mark.parametrize('use_sandbox', [False, True], ids=['no-sandbox', 'nested-seatbelt'])
def test_disabled_network_without_system_boundary_never_starts(tmp_path, monkeypatch, use_sandbox):
    ScriptStore(tmp_path).save_script(AssetDescriptor('sample', 'script', 'sample'), 'print("{}")\n')
    calls = []
    monkeypatch.setattr(script_runner, '_execute', lambda *args: calls.append(args) or (0, '{}', '', '', {}))
    monkeypatch.setattr(script_runner, '_outer_seatbelt_active', lambda: True)

    runner = script_runner.ScriptRunner(tmp_path, use_sandbox=use_sandbox, network_enabled=False)
    with pytest.raises(script_runner.SandboxUnavailableError) as caught:
        runner.run_script('sample')

    assert caught.value.effect_outcome == 'not_started'
    assert caught.value.stage == 'sandbox_prepare'
    assert caught.value.next_action
    assert not calls


@pytest.mark.skipif(sys.platform != 'linux', reason='需要真实 Linux bwrap 网络命名空间')
def test_native_linux_disabled_network_runs_in_private_namespace(tmp_path):
    descriptor = AssetDescriptor('sample', 'script', 'sample')
    # Linux UAPI SO_NETNS_COOKIE。只读取 Unix socket 的命名空间身份，不连接任何地址。
    netns_cookie = getattr(socket, 'SO_NETNS_COOKIE', 71)
    python_code = f"""
import json
import socket
import zlib

with socket.socket(socket.AF_UNIX) as endpoint:
    cookie = endpoint.getsockopt(socket.SOL_SOCKET, {netns_cookie}, 8).hex()
print(json.dumps({{"namespace": cookie, "checksum": zlib.crc32(b"offline")}}))
"""
    runtime = Path(sys.base_prefix).resolve()
    executable = Path(sys.executable).resolve()
    code = 'exec ' + shlex.join([
        '/usr/bin/env', f'LD_LIBRARY_PATH={runtime / "lib"}', str(executable), '-I', '-B', '-c', python_code,
    ])
    ScriptStore(tmp_path).save_script(descriptor, code + '\n', interpreter='sh', entrypoint='main.sh')
    runner = script_runner.ScriptRunner(tmp_path, network_enabled=False, public_read_roots=(runtime,))

    result = runner.run_script('sample')

    assert result.ok, (result.error_code, result.stderr_preview)
    with socket.socket(socket.AF_UNIX) as endpoint:
        host_cookie = endpoint.getsockopt(socket.SOL_SOCKET, netns_cookie, 8).hex()
    assert len(result.output_data['namespace']) == len(host_cookie)
    assert result.output_data['namespace'] != host_cookie
    assert result.output_data['checksum'] == 3625838130


@pytest.mark.skipif(sys.platform != 'darwin', reason='需要真实 macOS Seatbelt')
def test_native_macos_disabled_network_runs_under_seatbelt(tmp_path, monkeypatch):
    descriptor = AssetDescriptor('sample', 'script', 'sample')
    ScriptStore(tmp_path).save_script(descriptor, 'printf \'{"total":%s}\\n\' "$((7 * 9))"\n',
                                     interpreter='sh', entrypoint='main.sh')
    execute = script_runner._execute
    seen = []

    def observe(argv, *args):
        seen.append(argv[:3])
        return execute(argv, *args)

    monkeypatch.setattr(script_runner, '_execute', observe)
    result = script_runner.ScriptRunner(tmp_path, network_enabled=False).run_script('sample')

    assert result.ok, (result.error_code, result.stderr_preview)
    assert result.output_data == {'total': 63}
    assert len(seen) == 1
    assert Path(seen[0][0]).name == 'sandbox-exec'
    assert seen[0][1] == '-p'
    assert '(deny network*)' in seen[0][2]
