"""从本地 Git 取出 20261208.1 和 20261217.1 的原样源码，在子进程里让旧版自己去读新版写下的文件。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path
from tempfile import TemporaryFile

import pytest

_REPO = Path(__file__).resolve().parents[2]
_PATHS = ('agent_py_agent/__init__.py', 'agent_py_agent/agent', 'agent_py_agent/cli',
          'agent_py_agent/config', 'agent_py_agent/vendor')
_RELEASES = ('155d6e71a514093a82a6c9c988487b53176a606f', '1c0e8c325dd6332915bf5089c6e300bef8e35d44')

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
