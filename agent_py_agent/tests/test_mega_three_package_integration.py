"""验收矩阵只接受明确的测试目标及已提交的候选。"""
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


def load_script(name):
    path = Path(__file__).resolve().parents[2] / 'scripts' / (name + '.py')
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_focus_matrix_is_deduplicated_and_does_not_accept_non_tests():
    module = load_script('verify_mega_acceptance')
    manifest = {'workstreams': [
        {'id': 'W1', 'tests': ['agent_py_agent/tests/test_a.py'], 'read_only_tests': []},
        {'id': 'W15', 'tests': ['agent_py_agent/tests/test_b.py'],
         'read_only_tests': ['agent_py_agent/tests/test_a.py']}]}
    assert module.focused_matrix(manifest) == [
        'agent_py_agent/tests/test_a.py', 'agent_py_agent/tests/test_b.py']
    manifest['workstreams'][0]['tests'] = ['../other.py']
    try:
        module.focused_matrix(manifest)
    except ValueError:
        pass
    else:
        raise AssertionError('验收矩阵不得从外部manifest执行越界路径')


def test_matrix_runner_refuses_uncommitted_candidate_before_running_tests(tmp_path, monkeypatch):
    module = load_script('verify_mega_acceptance')
    repo = tmp_path / 'repo'
    source = repo / 'agent_py_agent/tests/test_one.py'
    source.parent.mkdir(parents=True)
    source.write_text('def test_one(): pass\n')
    manifest = tmp_path / 'manifest.json'
    manifest.write_text(json.dumps({'workstreams': [{'tests': ['agent_py_agent/tests/test_one.py']}]}))
    executed = []

    def git(command, **_kwargs):
        return 'a' * 40 + '\n' if 'rev-parse' in command else '?? uncommitted.py\n'

    def run(*args, **kwargs):
        executed.append(args)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(module.subprocess, 'check_output', git)
    monkeypatch.setattr(module.subprocess, 'run', run)
    with pytest.raises(SystemExit) as failure:
        module.main(['--repo', str(repo), '--manifest', str(manifest),
            '--output-dir', str(tmp_path / 'output')])
    assert failure.value.code == 2
    assert executed == []


def test_empty_focus_cannot_fall_back_to_the_whole_repository():
    with pytest.raises(ValueError):
        load_script('verify_mega_acceptance').focused_matrix({'workstreams': []})


def test_frozen_helper_and_json_reference_are_not_executable_pytest_targets():
    module = load_script('verify_mega_acceptance')
    manifest = {'workstreams': [{'tests': ['agent_py_agent/tests/test_one.py',
            'agent_py_agent/tests/_sandbox_capabilities.py'],
        'read_only_tests': ['agent_py_agent/tests/fixtures/constants_catalog_pending_fixes.json']}]}
    try:
        result = module.focused_matrix(manifest)
    except ValueError:
        result = None
    assert result == ['agent_py_agent/tests/test_one.py'], '冻结清单中的两份只读资料须另记证据，不可当pytest用例执行'
