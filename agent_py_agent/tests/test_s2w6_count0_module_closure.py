"""新进程跑真实 count=0 CLI、HTTP 与正常停止，导入集合来自实际包对象。"""
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize('legacy', [False, True])
def test_count0_serves_http_without_offline_migration_modules(tmp_path, legacy):
    home = tmp_path / 'home'
    project = tmp_path / 'project'
    project.mkdir()
    config = tmp_path / 'agent.yaml'
    config.write_text(f'model_backend: echo\nmy_agent_home: "{home}"\n')
    report = tmp_path / 'closure.json'
    script = r'''
import builtins, http.client, json, os, socket, sys
from argparse import Namespace
from pathlib import Path
seen = set()
original_import = builtins.__import__
def trace(name, *args, **kwargs):
    value = original_import(name, *args, **kwargs)
    seen.update(sys.modules)
    return value
builtins.__import__ = trace
from agent_py_agent.agent.gateway_parts import http_service
from agent_py_agent.cli import gateway_process as api
from agent_py_agent.cli import common
config, project, report = map(Path, sys.argv[1:4])
with socket.socket() as reserve:
    reserve.bind(('127.0.0.1', 0))
    port = reserve.getsockname()[1]
with config.open('a') as output:
    output.write(f'gateway_port: {port}\n')
if sys.argv[4] == "True":
    paths = common.cold_gateway_paths(common.frozen_gateway_arguments(Namespace(config=config, workspace_root=str(project))))
    paths.root.mkdir(parents=True, exist_ok=True)
    (paths.root / "single_process_migration.json").write_text(json.dumps({
        "schema": "gateway_single_process_migration.v1", "state": "complete"}))
observed = []
def observe(context, *, memory_tracing=None):
    assert memory_tracing is not None
    server = http_service._server_instance
    connection = http.client.HTTPConnection('127.0.0.1', server.server.server_address[1], timeout=5)
    try:
        connection.request('GET', '/status', headers={'X-Gateway-Token': server._local_client_credential})
        response = connection.getresponse()
        observed.append({'status': response.status, 'body': json.loads(response.read()),
                         'gateway_pid': context.process_identity['pid'], 'pid': os.getpid()})
    finally:
        connection.close()
    api._write_gateway_stop_request(context.paths, reason='closure check', target_pid=os.getpid())
    return {'stop_request': api.read_json_file(context.paths.stop_request)}
api._run_gateway_service_loop = observe
rc = api.cmd_gateway_run(Namespace(config=config, workspace_root=str(project)))
loaded = sorted(name for name in seen if name.startswith(('agent_py_agent.agent.gateway_parts.legacy_mp_migration', 'agent_py_agent.agent.gateway_parts.multiprocess_')))
missing_sources = sorted(name for name, module in tuple(sys.modules.items())
    if name.startswith('agent_py_agent.agent.gateway_parts.multiprocess_')
    and getattr(module, '__file__', None) and not Path(module.__file__).exists())
report.write_text(json.dumps({'rc': rc, 'observed': observed, 'offline_loaded': loaded,
                             'missing_sources': missing_sources, 'imports': sorted(seen)}))
assert rc == 0, rc
assert observed and observed[0]['status'] == 200 and observed[0]['gateway_pid'] == observed[0]['pid'], observed
assert not loaded and not missing_sources, (loaded, missing_sources)
'''
    env = {**os.environ, 'HOME': str(home), 'MY_AGENT_HOME': str(home), 'PYTHONPATH': '.:agent_py_agent'}
    result = subprocess.run([sys.executable, '-c', script, str(config), str(project), str(report),
                             str(legacy)], env=env, capture_output=True, text=True, timeout=55)
    assert result.returncode == 0, (result.stdout, result.stderr, report.read_text() if report.exists() else '')
    row = json.loads(report.read_text())
    assert row['rc'] == 0 and row['offline_loaded'] == [] and row['missing_sources'] == []
    assert row['observed'][0]['status'] == 200
