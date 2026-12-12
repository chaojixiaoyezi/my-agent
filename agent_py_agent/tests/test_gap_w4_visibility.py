"""W4 可见性：工具/技能开关只改原策略列表，含分页、强制限制、owner 隔离与并发。

测试纪律：隔离 HOME/MY_AGENT_HOME，不联网、不启动 Agent；并发用 Event/Barrier 控制交错，
不靠长 sleep。插件启停沿原生生命周期，这里只验证未就绪时的结构化拒绝。
"""
from __future__ import annotations

import json
import os
import threading

import pytest

from agent_py_agent.agent.plugin_host.errors import HostAPIError


def _write_json(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False), encoding='utf-8')


def _skill(home, name):
    directory = home / 'skills' / name
    directory.mkdir(parents=True, exist_ok=True)
    (directory / 'SKILL.md').write_text(
        '---\nname: ' + name + '\ndescription: fixture skill\n---\nbody\n', encoding='utf-8')
    return directory




def _rows(service, env, params, *, owner='main'):
    return service.visibility_item_get(env.call('visibility.item.get', params, owner=owner))






















@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX dir_fd 来控制真实原子替换窗口')
@pytest.mark.parametrize('window', ['before_open', 'after_open'])
def test_policy_digest_retries_real_atomic_replace(tmp_path, monkeypatch, window):
    import hashlib

    from agent_py_agent.agent.common import nofollow_fs
    from agent_py_agent.agent.user_space import owner_policy

    path = tmp_path / 'tool_policy.json'
    _write_json(path, {'disabled_tools': []})
    replacement = tmp_path / 'replacement.json'
    _write_json(replacement, {'disabled_tools': ['web_fetch']})
    expected = hashlib.sha256(replacement.read_bytes()).hexdigest()
    ready, replaced = threading.Event(), threading.Event()
    failures, reads = [], []
    original_open = os.open

    def writer():
        try:
            assert ready.wait(10)
            os.replace(replacement, path)
        except BaseException as error:
            failures.append(error)
        finally:
            replaced.set()

    def interleaved_open(name, flags, *args, **kwargs):
        selected = name == path.name and kwargs.get('dir_fd') is not None
        if selected:
            reads.append(name)
            first = len(reads) == 1
            if first and window == 'before_open':
                ready.set()
                assert replaced.wait(10)
        descriptor = original_open(name, flags, *args, **kwargs)
        if selected and first and window == 'after_open':
            ready.set()
            assert replaced.wait(10)
        return descriptor

    # 保持 dir_fd 能力判断；拦截只针对这条策略叶，临界区中的实际 open/fstat 检查不替换。
    monkeypatch.setattr(os, 'supports_dir_fd', {*os.supports_dir_fd, interleaved_open})
    monkeypatch.setattr(nofollow_fs.os, 'open', interleaved_open)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        assert owner_policy.owner_policy_document_sha256(path) == expected
    finally:
        ready.set()
        thread.join(10)
    assert not thread.is_alive() and not failures
    assert len(reads) == 2



@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX dir_fd 来控制真实原子替换窗口')
@pytest.mark.parametrize('new_leaf', ['regular', 'symlink', 'hardlink', 'missing'])
def test_policy_digest_rejects_detached_stat_then_rechecks_leaf(tmp_path, monkeypatch, new_leaf):
    import hashlib

    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.user_space import owner_policy

    path, replacement = tmp_path / 'tool_policy.json', tmp_path / 'replacement.json'
    _write_json(path, {'disabled_tools': []})
    _write_json(replacement, {'disabled_tools': ['web_fetch']})
    expected = hashlib.sha256(replacement.read_bytes()).hexdigest()
    if new_leaf == 'symlink':
        link = tmp_path / 'replacement-link'
        link.symlink_to(replacement)
    elif new_leaf == 'hardlink':
        os.link(replacement, tmp_path / 'replacement-hardlink')
    ready, replaced = threading.Event(), threading.Event()
    failures, samples, sleeps = [], [], []
    original_stat = os.stat

    def writer():
        try:
            assert ready.wait(10)
            if new_leaf == 'missing':
                path.unlink()
            else:
                os.replace(link if new_leaf == 'symlink' else replacement, path)
        except BaseException as error:
            failures.append(error)
        finally:
            replaced.set()

    def interleaved_stat(name, *args, **kwargs):
        if name == path.name and kwargs.get('dir_fd') is not None:
            samples.append(name)
            if len(samples) == 1:
                # 复现 Linux 已找到旧 inode、但复制 stat 元数据前被替换的窗口。
                descriptor = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=kwargs['dir_fd'])
                try:
                    ready.set()
                    assert replaced.wait(10)
                    detached = os.fstat(descriptor)
                    assert detached.st_nlink == 0
                    return detached
                finally:
                    os.close(descriptor)
        return original_stat(name, *args, **kwargs)

    monkeypatch.setattr(os, 'supports_dir_fd', {*os.supports_dir_fd, interleaved_stat})
    monkeypatch.setattr(os, 'stat', interleaved_stat)
    monkeypatch.setattr(owner_policy.time, 'sleep', sleeps.append)
    thread = threading.Thread(target=writer)
    thread.start()
    try:
        if new_leaf != 'regular':
            with pytest.raises(NoFollowPathError) as caught:
                owner_policy.owner_policy_document_sha256(path)
            assert not caught.value.transient_open_race
            assert sleeps == []
        else:
            assert owner_policy.owner_policy_document_sha256(path) == expected
            assert sleeps == [0.001]
    finally:
        ready.set()
        thread.join(10)
    assert not thread.is_alive() and not failures
    assert len(samples) == (3 if new_leaf == 'regular' else 2)


def test_policy_read_transient_retries_are_bounded(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.user_space import owner_policy

    attempts, pauses = [], []
    error = NoFollowPathError('fixture atomic replace', transient_open_race=True)

    def busy(*args, **kwargs):
        attempts.append(1)
        raise error

    monkeypatch.setattr(owner_policy, 'read_bytes_beneath', busy)
    monkeypatch.setattr(owner_policy.time, 'sleep', pauses.append)
    with pytest.raises(NoFollowPathError) as caught:
        owner_policy.owner_policy_document_sha256(tmp_path / 'tool_policy.json')
    assert caught.value is error
    assert len(attempts) == 5
    assert pauses == [0.001, 0.002, 0.003, 0.004]


@pytest.mark.parametrize('kind', ['unsafe', 'permission'])
def test_policy_read_hard_errors_are_never_retried(tmp_path, monkeypatch, kind):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.user_space import owner_policy

    attempts = []
    # 即使文案和瞬态替换相同，缺少结构化标记的路径错误也必须立即拒绝。
    error = NoFollowPathError('managed file changed during open') if kind == 'unsafe' else PermissionError('fixture')

    def refused(*args, **kwargs):
        attempts.append(1)
        raise error

    monkeypatch.setattr(owner_policy, 'read_bytes_beneath', refused)
    with pytest.raises(type(error)) as caught:
        owner_policy.owner_policy_document_sha256(tmp_path / 'tool_policy.json')
    assert caught.value is error and len(attempts) == 1


@pytest.mark.skipif(os.name != 'posix', reason='需要 POSIX 符号链接')
def test_policy_read_rejects_symlink_on_retry(tmp_path, monkeypatch):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.user_space import owner_policy

    path, protected = tmp_path / 'tool_policy.json', tmp_path / 'protected.json'
    _write_json(path, {'disabled_tools': []})
    protected.write_bytes(b'protected')
    original_read = owner_policy.read_bytes_beneath
    attempts = []

    def replaced_by_link(*args, **kwargs):
        attempts.append(1)
        if len(attempts) == 1:
            path.unlink()
            path.symlink_to(protected)
            raise NoFollowPathError('fixture atomic replace', transient_open_race=True)
        return original_read(*args, **kwargs)

    monkeypatch.setattr(owner_policy, 'read_bytes_beneath', replaced_by_link)
    with pytest.raises(NoFollowPathError) as caught:
        owner_policy.owner_policy_document_sha256(path)
    assert not caught.value.transient_open_race and len(attempts) == 2
    assert protected.read_bytes() == b'protected'












def test_plugin_toggle_real_http_and_native_installation(tmp_path, monkeypatch):
    from agent_py_agent.tests import test_v13_w0_harness as harness
    from agent_py_agent.tests.test_gap_w4_agent_prompts import w4_registry
    from agent_py_agent.tests.test_v13_w11_plugins import _install

    registry = w4_registry.__wrapped__(monkeypatch)
    assert 'visibility.item.toggle' in registry._ACTIONS
    fixture = harness.v13_native.__wrapped__(tmp_path, monkeypatch)
    native = next(fixture)
    try:
        server, agent = native
        agent.config.gateway_per_user_owner_scoping = False
        agent.config.enable_tools = True
        agent.config.enable_plugins = True
        server.auth_middleware.auth_manager.admin_user_id = 'business-alice'
        _install(agent, agent.home_paths.root / 'seeds', plugin_id='w4-content')
        for visible in (True, False):
            status, result = harness.v13_call(native, 'visibility.item.toggle', {
                'kind': 'plugin', 'id': 'w4-content', 'visible': visible,
            }, user='business-alice', idempotency_key='w4-plugin-' + str(visible) + '-abcdefghijk')
            assert status == 200 and result['error'] is None, result
            assert result['data']['item']['visible'] is visible
            status, listed = harness.v13_call(native, 'visibility.item.get', {
                'kind': 'plugin', 'id': 'w4-content'}, user='business-alice')
            assert status == 200 and listed['data']['items'] == [result['data']['item']], listed
    finally:
        with pytest.raises(StopIteration):
            next(fixture)
