"""当前固定脚本的真实子进程、单次执行及 Linux 沙箱边界。"""
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import (
    AccessTarget,
    AssetDescriptor,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.workflows import datasource_runtime as runtime
from agent_py_agent.agent.workflows import script_runner

TRANSIENT_CODE = '''import json,os
print(json.dumps({"value":1,"stage":os.getcwd(),"source_report":{
    "stage":"probe+fetch","discovered_sources":["local-observation"],"sources":[{
        "source_id":"local-observation","status":"transient_error","hit_count":0,
        "http_status":None,"error_code":"ECONNRESET"}]}}))
'''


class CountingLocalRunner(script_runner.ScriptRunner):
    """每次计数都委托原 runner 执行真实、受沙箱隔离的本地进程。"""

    # LLM: 临时Owner内使用原准备、Python守卫、进程执行及清理链，不接外部服务。
    # 函数用途: 保存每次实际执行的合同和原结果。
    def __init__(self, home):
        super().__init__(home, use_sandbox=True, restrict_to_roots=True)
        self.calls, self.results = [], []

    # LLM: 观察已绑定的真实Store快照，所有调用仍原样交给父类，无结果字典替身。
    # 函数用途: 计数并记录真实子进程使用的版本及重试许可。
    def run_script(self, script_id, inputs=None, *, timeout_seconds=None,
                   network_access=None, record_summary=True):
        self.calls.append({'record': ScriptStore(self.owner_home).get_script(script_id),
            'record_summary': record_summary})
        value = super().run_script(script_id, inputs, timeout_seconds=timeout_seconds,
            network_access=network_access, record_summary=record_summary)
        self.results.append(value)
        return value


def save_transient_version(home, *, idempotent):
    descriptor = AssetDescriptor('probe', 'script', '本地瞬态报告',
        access_targets=(AccessTarget('local', 'file', 'result.json', extra={'read_only': False}),),
        metadata={'retry_policy': {'idempotent': idempotent}})
    # 脚本输出的瞬态报告不能触发重放。
    return ScriptStore(home).save_script(descriptor, TRANSIENT_CODE, timeout_seconds=30)


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux bwrap loader contract')
def test_linux_sandbox_uses_only_approved_python_loader_directory(tmp_path, monkeypatch):
    import sysconfig

    from agent_py_agent.agent.tooling.sandbox import _proc_mount_args

    outside = tmp_path / 'outside'
    outside.mkdir()
    sentinel = outside / 'sentinel.txt'
    sentinel.write_text('outside-owner', encoding='utf-8')
    monkeypatch.setenv('LD_LIBRARY_PATH', str(outside))
    owner = tmp_path / 'owner'
    owner.mkdir()
    code = f'''import json, os
from pathlib import Path
try:
    Path({str(sentinel)!r}).read_text()
    denied = False
except (PermissionError, FileNotFoundError):
    denied = True
print(json.dumps({{'loader': os.environ.get('LD_LIBRARY_PATH'), 'outside_denied': denied}}))
'''
    ScriptStore(owner).save_script(AssetDescriptor('probe', 'script', '加载器隔离'), code)
    runner = script_runner.ScriptRunner(owner, use_sandbox=True, restrict_to_roots=True)
    value = runtime.run_bound_script(owner, 'probe', runner=runner)
    assert value.ok, (value.error_code, value.stderr_preview)
    assert value.output_data['outside_denied'] is True
    assert sentinel.read_text(encoding='utf-8') == 'outside-owner'
    libdir = Path(sysconfig.get_config_var('LIBDIR') or sys.base_prefix).resolve()
    soname = sysconfig.get_config_var('INSTSONAME') or sysconfig.get_config_var('LDLIBRARY')
    loader = value.output_data['loader']
    if _proc_mount_args()[0] == '--proc':
        assert loader == str(outside)
    else:
        assert loader != str(outside)
        if soname and '.so' in soname and libdir.is_relative_to(Path(sys.base_prefix).resolve()):
            if (libdir / soname).is_file():
                assert loader == str(libdir)
