"""当前固定脚本的真实子进程、重试及 Linux 沙箱边界。"""
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import (
    AccessTarget,
    AssetDescriptor,
    DataSourceSpec,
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
    def run_script(self, script_id, inputs=None, *, timeout_seconds=None, override_data_sources=None,
                   network_access=None, record_summary=True):
        self.calls.append({'record': ScriptStore(self.owner_home).get_script(script_id),
            'record_summary': record_summary})
        value = super().run_script(script_id, inputs, timeout_seconds=timeout_seconds,
            override_data_sources=override_data_sources, network_access=network_access, record_summary=record_summary)
        self.results.append(value)
        return value


def save_transient_version(home, *, idempotent):
    descriptor = AssetDescriptor('probe', 'script', '本地瞬态报告',
        access_targets=(AccessTarget('local', 'file', 'result.json', extra={'read_only': False}),),
        metadata={'retry_policy': {'idempotent': idempotent}})
    # 同一预算覆盖三次实际沙箱进程启动；这里断言的是重试许可和次数。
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
    value = runtime.run_script_with_datasources(owner, 'probe', runner=runner)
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


@pytest.mark.skipif(sys.platform != 'linux', reason='Linux bwrap directory FD contract')
def test_linux_sandbox_sdk_reads_only_current_verified_directory_handles(tmp_path):
    import sqlite3
    from contextlib import closing

    from agent_py_agent.agent.assets.datasource_store import DatasourceStore

    database = tmp_path / 'orders.sqlite'
    with closing(sqlite3.connect(database)) as connection:
        connection.executescript("CREATE TABLE orders(value TEXT); INSERT INTO orders VALUES('real-row');")
    DatasourceStore(tmp_path).save_datasource({'datasource_id': 'orders', 'kind': 'sqlite', 'title': '订单',
        'database_path': str(database), 'allowed_tables': ['orders']})
    descriptor = AssetDescriptor('probe', 'script', '签名授权只读查询',
        access_targets=(AccessTarget('local', 'file', 'input.json', extra={'read_only': True}),),
        data_sources=(DataSourceSpec('orders', 'sqlite', query_scope={'access': 'read'}),))
    code = '''import json, os
from pathlib import Path
from agent_py_agent.runtime_sdk import get_datasource, query_sql

def refuses(operation):
    try:
        operation()
    except OSError:
        return True
    return False

out = {'read_only': get_datasource('orders').read_only,
       'rows': query_sql('orders', 'SELECT value FROM orders')}
if not Path('/proc/self/fd').is_dir():
    directory = Path('test-directory')
    directory.mkdir()
    (directory / 'regular').write_text('old')
    (directory / 'linked').symlink_to('regular')
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    unknown = os.dup(fd)
    try:
        read = lambda item, parent: os.stat(item, dir_fd=parent, follow_symlinks=False)
        assert read('regular', fd).st_size == 3
        assert refuses(lambda: read('regular', unknown))
        assert refuses(lambda: read('../test-directory/regular', fd))
        assert refuses(lambda: os.open('linked', os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd))
        assert refuses(lambda: os.open('regular', os.O_WRONLY | os.O_NOFOLLOW, dir_fd=fd))
        directory.rename('original-directory')
        directory.mkdir()
        (directory / 'regular').write_text('replacement')
        slot = os.open(directory / 'regular', os.O_RDONLY)
        os.close(slot)
        for _ in range(3):
            assert refuses(lambda: read('regular', fd))
        reopened = os.open(directory / 'regular', os.O_RDONLY)
        try:
            assert reopened == slot
        finally:
            os.close(reopened)
    finally:
        os.close(unknown)
        os.close(fd)
print(json.dumps(out))
'''
    ScriptStore(tmp_path).save_script(descriptor, code)
    runner = script_runner.ScriptRunner(tmp_path, use_sandbox=True, restrict_to_roots=True)
    value = runtime.run_script_with_datasources(tmp_path, 'probe', runner=runner)
    assert value.ok, (value.error_code, value.stderr_preview)
    assert value.output_data == {'read_only': True, 'rows': [{'value': 'real-row'}]}
