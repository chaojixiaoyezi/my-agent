"""用合成 owner 统计文件门实际调用；不依赖墙钟，也不改权限、缓存或文件返回值。"""
import json
import os
import subprocess
import sys
from contextlib import ExitStack
from functools import wraps
from unittest.mock import patch

import pytest

from agent_py_agent.agent.path_access_policy import PathAccessPolicy

_CALLS = ('lstat', 'stat', 'open', 'scandir', 'listdir')


def _count(fn, *args):
    counts = dict.fromkeys(_CALLS, 0)

    def recorder(name, original):
        @wraps(original)
        def call(*a, **kw):
            counts[name] += 1
            return original(*a, **kw)
        return call

    with ExitStack() as stack:
        for name in _CALLS:
            stack.enter_context(patch.object(os, name, recorder(name, getattr(os, name))))
        result = fn(*args)
    return result, tuple(counts.values())


def _home_fixture(root, count):
    main = root / 'owners/local/main'
    users = root / 'owners/providers/feishu/users'
    (main.parent / 'users').mkdir(parents=True)
    (users.parent / 'groups').mkdir(parents=True)
    owners = [main, *(users / f'person{i:05}' for i in range(count))]
    for home in owners:
        (home / 'persona').mkdir(parents=True)
        (home / 'SOUL.md').write_bytes(b'Synthetic persona\n')
        (home / 'USER.md').touch()
        (home / 'AGENTS.md').touch()
    for home in (main, owners[-1]):
        (home / 'workspace').mkdir()
        (home / 'workspace/existing.txt').write_bytes(b'Ordinary document\n')
    return main, owners[-1]


def _check_sample(policy, path, code):
    first = policy.check_write(path)
    decision, counts = _count(policy.check_write, path)
    assert (first.allowed, first.code) == (decision.allowed, decision.code) == (not code, code)
    return counts


@pytest.fixture(scope='module')
def layouts(tmp_path_factory):
    top = tmp_path_factory.mktemp('persona-write')
    result = {}
    for count in (1, 100, 2000):
        root = top / f'size{count}' / 'store'
        result[count] = (root, *_home_fixture(root, count))
    return result


def test_scoped_cost_and_decisions_do_not_depend_on_other_homes(layouts):
    samples = {}
    for n, (root, _, peer) in layouts.items():
        p = PathAccessPolicy.from_values(mode='full', agent_home_root=root, owner_scope_root=peer)
        samples[n] = (_check_sample(p, peer / 'workspace/existing.txt', ''),
                      _check_sample(p, peer / 'SOUL.md', 'PERSONA_WRITE_REQUIRES_TOOL'))
    assert samples[1] == samples[100] == samples[2000]


def test_full_access_cost_does_not_grow_with_owner_count(layouts):
    """发布条件：每一种目标、每一种文件调用在三种规模的热态计数相等。"""
    full = {}
    for n, (root, main, peer) in layouts.items():
        p = PathAccessPolicy.from_values(mode='full', agent_home_root=root)
        full[n] = {kind: _check_sample(p, target, reason) for kind, target, reason in (
            ('main_new', main / 'workspace/new.txt', ''),
            ('main_present', main / 'workspace/existing.txt', ''),
            ('outside', root.parent / 'ordinary-output.txt', ''),
            ('peer_soul', peer / 'SOUL.md', 'PERSONA_WRITE_REQUIRES_TOOL'),
            ('peer_work', peer / 'workspace/existing.txt', ''),
        )}
    assert full[1] == full[100] == full[2000], json.dumps(full)


@pytest.mark.parametrize('scoped', [True, False])
def test_named_persona_protection_and_business_file_decisions(tmp_path, scoped):
    root = tmp_path / 'store'
    main, peer = _home_fixture(root, 1)
    home = peer if scoped else main
    policy = PathAccessPolicy.from_values(mode='full', agent_home_root=root, owner_scope_root=home if scoped else None)
    for target in ('SOUL.md', 'USER.md', 'AGENTS.md', 'persona/new.txt', '.'):
        decision = policy.check_write(home / target)
        assert not decision.allowed and decision.code == 'PERSONA_WRITE_REQUIRES_TOOL'
    assert policy.check_write(home / 'workspace/existing.txt').allowed


@pytest.mark.parametrize('owner_kind', ['local', 'provider'])
def test_authorized_source_change_updates_ordinary_file_policy(tmp_path, owner_kind):
    from agent_py_agent.agent.capability.agents_source_repository import AgentsSourceRepository
    from agent_py_agent.tests.test_agents_source_repository import choose

    root = tmp_path / 'store'
    main, peer = _home_fixture(root, 1)
    admin = PathAccessPolicy.from_values(mode='full', agent_home_root=root)
    home = main if owner_kind == 'local' else peer
    owner_policy = admin if owner_kind == 'local' else PathAccessPolicy.from_values(
        mode='full', agent_home_root=root, owner_scope_root=peer)
    repo = AgentsSourceRepository(owner=home.relative_to(root / 'owners').as_posix(),
                                  owner_home=home, path_policy=owner_policy)
    folder = (tmp_path if owner_kind == 'local' else home) / 'project-notes'
    folder.mkdir()
    source = folder / 'handbook.md'
    source.write_bytes(b'Ordinary project notes\n')
    assert admin.check_write(source).allowed
    choose(repo, source)
    for path in (source, folder):
        decision = admin.check_write(path)
        assert not decision.allowed and decision.code == 'PERSONA_WRITE_REQUIRES_TOOL'
    assert admin.check_write(folder / 'status.txt').allowed


def test_release_1208_enumerates_and_reads_persona_after_current_check(tmp_path):
    export = os.environ.get('MY_AGENT_RELEASE_1208_EXPORT')
    if not export:
        pytest.skip('read-only 20261208.1 source export not configured')
    root = tmp_path / 'store'
    main, peer = _home_fixture(root, 1)
    policy = PathAccessPolicy.from_values(mode='full', agent_home_root=root)
    assert policy.check_write(main / 'workspace/existing.txt').allowed
    old = '''
import sys
from pathlib import Path
from agent_py_agent.agent.capability.persona_repository import PersonaRepository
from agent_py_agent.agent.path_access_policy import _persona_owner_homes
root = Path(sys.argv[1])
names = sorted(_persona_owner_homes(root))
assert names == sorted([root / 'owners/local/main', root / 'owners/providers/feishu/users/person00000'])
for h in names:
    p = PersonaRepository(owner_home=h, soul_path=h/'SOUL.md', user_path=h/'USER.md', agents_path=h/'AGENTS.md')
    assert p.load('soul').content == 'Synthetic persona\\n'
print('owners=2 persona_contents_match=2')
'''
    result = subprocess.run([sys.executable, '-B', '-X', 'gil=0', '-c', old, str(root)], cwd=export, check=True,
                            env={'PATH': '/usr/bin:/bin', 'HOME': str(tmp_path), 'TMPDIR': str(tmp_path),
                                 'PYTHONPATH': export, 'MY_AGENT_HOME': str(root)},
                            text=True, capture_output=True)
    assert result.stdout.strip() == 'owners=2 persona_contents_match=2'
