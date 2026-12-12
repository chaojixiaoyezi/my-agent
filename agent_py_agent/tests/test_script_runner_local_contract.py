"""当前固定脚本的真实子进程与 Linux 沙箱边界。"""
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.assets.descriptor import (
    AssetDescriptor,
)
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.workflows import datasource_runtime as runtime
from agent_py_agent.agent.workflows import script_runner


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
