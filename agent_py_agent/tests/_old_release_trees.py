"""从本地 Git 取出 20261208.1 和 20261217.1 的原样源码，在子进程里让旧版自己去读新版写下的文件。"""
from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryFile, mkdtemp

import pytest

_REPO = Path(__file__).resolve().parents[2]
_PATHS = ('agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/cli',
          'agent_py_agent/config', 'agent_py_agent/vendor')
_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')
RELEASE_1208 = '155d6e71a514093a82a6c9c988487b53176a606f'
RELEASE_1117 = '3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c'
# 每个测试进程只取一次旧版源码
_SESSION_TREES: dict[str, Path] = {}

OLD_GUARD_READER = """
from agent_py_agent.agent.subagents import coordination as old
workspace, expected = Path(sys.argv[1]), json.loads(sys.argv[2])
assert Path(old.__file__).resolve() == Path.cwd() / 'agent_py_agent/agent/subagents/coordination.py'
for anchor, stamp, exclusive, locked in expected:
    generation = old.creation_generation(workspace, root_id=anchor)
    assert generation[1] == (tuple(stamp) if stamp is not None else None)
    path = old._root_guard_path(workspace, anchor) if anchor else old._guard_path(workspace)
    lock = old._guard_stamp(path.with_suffix('.lock') if anchor else path.with_name(path.name + '.lock'))
    assert (lock[0] if lock is not None else None) == locked
    observed = generation[2] if anchor else old._guard_stamp(path.with_name('.creation-exclusive-generation.lock'))
    assert observed == (tuple(exclusive) if exclusive is not None else None)
    if anchor:
        assert old.creation_root_sidecars_exist(workspace, anchor) == (stamp is not None or locked is not None)
print(json.dumps(len(expected)))
"""


def has_history() -> bool:
    return (_REPO / '.git').exists()


def archive(target, revision):
    target.mkdir(mode=0o700)
    with TemporaryFile() as bundle:
        subprocess.run(['git', '-c', 'protocol.allow=never', 'archive', '--format=tar', revision, *_PATHS],
                       cwd=_REPO, stdout=bundle, check=True, env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'})
        bundle.seek(0)
        with tarfile.open(fileobj=bundle, mode='r:') as tar:
            assert tar.pax_headers.get('comment') == revision
            tar.extractall(target, filter='data')
    assert not (target / '.git').exists()
    return target


def _release(env_name, revision):
    """旧版源码树：先用环境变量里的导出；没有就从本仓库 Git 取原样提交；都没有就跳过并说明原因。"""
    exported = os.environ.get(env_name)
    if exported:
        tree = Path(exported).resolve()
        assert (tree / 'agent_py_agent' / 'agent').is_dir(), f'{env_name}={exported} 下没有 agent_py_agent/agent'
        return tree
    if revision not in _SESSION_TREES:
        found = has_history() and subprocess.run(
            ['git', 'cat-file', '-e', f'{revision}^{{commit}}'], cwd=_REPO, capture_output=True,
            env={**os.environ, 'GIT_NO_LAZY_FETCH': '1'}).returncode == 0
        if not found:
            pytest.skip(f'{env_name} 未设置，本仓库也没有提交 {revision}，取不到旧版源码')
        root = Path(mkdtemp(prefix='old-release-')).resolve()
        atexit.register(_remove_tree, root)
        _SESSION_TREES[revision] = archive(root / revision, revision)
    return _SESSION_TREES[revision]


def _remove_tree(root):
    # 经本模块转一层再删：测试视图包了 shutil.rmtree，要看调用它的那一帧
    shutil.rmtree(root)


def release_1208():
    return _release('MY_AGENT_RELEASE_1208_EXPORT', RELEASE_1208)


def release_1117():
    return _release('MY_AGENT_B2_LEGACY_EXPORT', RELEASE_1117)


def child(tree, driver, *args):
    header = """
import json, sys
from pathlib import Path
import agent_py_agent
assert Path(agent_py_agent.__file__).resolve() == Path.cwd() / 'agent_py_agent/__init__.py'
assert not (Path.cwd() / '.git').exists()
"""
    run = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', header + driver, *map(str, args)],
                         cwd=tree, env={**os.environ, 'PYTHONPATH': str(tree)}, capture_output=True,
                         text=True, timeout=90)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


@pytest.fixture(scope='module')
def old_trees(tmp_path_factory):
    if not has_history():
        pytest.skip('independent exact reader sources need a local Git checkout; run this whole file there too')
    root = tmp_path_factory.mktemp('test-only-pinned-readers')
    return tuple(archive(root / revision, revision) for revision in _RELEASES)
