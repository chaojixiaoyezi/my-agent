"""管理员绑定的原生失效通知、旧写者和独立 CLI 共用一份磁盘权威。"""

import builtins
import json
import os
import select
import sqlite3
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

import pytest

from agent_py_agent.agent.user_space import admin_binding_publication as publication
from agent_py_agent.agent.user_space.admin_channel_identity import (
    admin_channel_identities_path,
    bind_admin_channel_identity,
    read_admin_channel_identity_snapshot,
)

native = pytest.mark.skipif(sys.platform != "darwin" or not hasattr(select, "kqueue"), reason="此平台没有 Darwin 本地卷见证")


@pytest.fixture
def binding(tmp_path):
    home = tmp_path / "home"
    bind_admin_channel_identity(home, "feishu", "ou_original", now=1)
    store = publication.AdminBindingPublication(home)
    try:
        yield store, home, admin_channel_identities_path(home)
    finally:
        store.close()


def _publish(store, home):
    expected = read_admin_channel_identity_snapshot(home)
    issued = store.refresh()
    assert issued is not None and issued.identities == expected.identities
    generation, separator, digest = issued.version.partition(":")
    assert generation and separator and digest == expected.version
    assert store.current() is issued
    return issued


def _revoked_bytes(path):
    data = json.loads(path.read_bytes())
    data["identities"] = []
    return json.dumps(data).encode()


def _child(*argv):
    return subprocess.run(
        [sys.executable, "-B", *map(str, argv)], check=True, capture_output=True, text=True, timeout=40,
    )


@native
def test_cli_unbind_invalidates_published_identity_before_next_hot_read(binding, tmp_path):
    store, home, path = binding
    config = tmp_path / "cli.yaml"
    config.write_text(
        f"my_agent_home: {home}\nmy_agent_owner_provider: local\nmy_agent_owner_kind: main\n",
        encoding="utf-8",
    )
    before = _publish(store, home)
    command = _child("-m", "agent_py_agent", "--config", config, "admin", "identities", "remove", "feishu:ou_original")
    assert "已解除 feishu:ou_original 的管理员身份" in command.stdout
    assert store.current() is None
    assert json.loads(path.read_bytes())["identities"] == []
    after = _publish(store, home)
    assert after.identities == () and after.version != before.version


@native
@pytest.mark.parametrize("restore_original", [False, True], ids=["replace", "same-inode-aba"])
def test_unnotified_old_writer_invalidates_even_after_exact_inode_is_restored(binding, tmp_path, restore_original):
    store, home, path = binding
    replacement = tmp_path / "new.json"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    backup = tmp_path / "original.json"
    original = path.stat()
    before = _publish(store, home)
    # 对方没有导入绑定代码；ABA 连续两次 replace，接收者在中间没有机会查询。
    _child(
        "-c",
        "import os,sys; os.replace(sys.argv[1],sys.argv[3]); os.replace(sys.argv[2],sys.argv[1]); "
        "os.replace(sys.argv[3],sys.argv[1]) if sys.argv[4]=='True' else None",
        path, replacement, backup, restore_original,
    )
    assert store.current() is None
    after = _publish(store, home)
    if restore_original:
        assert os.path.samestat(original, path.stat())
        assert after.identities == before.identities and after.version != before.version
        assert store.delivery_check(before.version) is None
    else:
        assert after.identities == () and after.version != before.version


@native
@pytest.mark.parametrize("mutation", ["bad-json", "symlink", "config-directory"])
def test_invalid_leaf_and_replaced_config_directory_retire_snapshot(binding, tmp_path, mutation):
    store, home, path = binding
    staged = tmp_path / "staged"
    saved = tmp_path / "saved"
    if mutation == "config-directory":
        staged.mkdir(mode=0o700)
    elif mutation == "symlink":
        saved.write_bytes(path.read_bytes())
        saved.chmod(0o600)
        staged.symlink_to(saved)
    else:
        staged.write_bytes(b"{")
    before = _publish(store, home)
    if mutation == "config-directory":
        os.replace(path.parent, saved)
        original = (saved / path.name).stat()
        os.replace(saved / path.name, staged / path.name)
        os.replace(staged, path.parent)
        assert os.path.samestat(path.stat(), original)
    else:
        os.replace(staged, path)
    assert store.current() is None
    if mutation == "config-directory":
        after = _publish(store, home)
        assert after.identities == before.identities and after.version != before.version
        assert store.delivery_check(before.version) is None
    else:
        assert store.refresh() is None
        assert store.current() is None
        if mutation == "symlink":
            os.replace(saved, path)
            after = _publish(store, home)
            assert store.supports_hot_reads and after.identities == before.identities
            assert store.delivery_check(before.version) is None


@native
def test_renaming_home_detaches_old_config_and_untouched_binding(binding, tmp_path):
    store, home, path = binding
    replacement = tmp_path / "other-home"
    replacement_leaf = admin_channel_identities_path(replacement)
    replacement_leaf.parent.mkdir(parents=True, mode=0o700)
    replacement_leaf.write_bytes(_revoked_bytes(path))
    replacement_leaf.chmod(0o600)
    old_file = path.stat()
    old_config = path.parent.stat()
    _publish(store, home)
    saved = tmp_path / "old-home"
    os.replace(home, saved)
    os.replace(replacement, home)
    assert store.current() is None
    saved_leaf = admin_channel_identities_path(saved)
    assert os.path.samestat(saved_leaf.stat(), old_file)
    assert os.path.samestat(saved_leaf.parent.stat(), old_config)
    assert _publish(store, home).identities == ()


@native
def test_first_publication_rechecks_changes_during_authoritative_read(binding, tmp_path, monkeypatch):
    store, home, path = binding
    replacement = tmp_path / "replacement"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    before = read_admin_channel_identity_snapshot(home)
    read_finished = threading.Event()
    release = threading.Event()

    def paused_read(root):
        snapshot = read_admin_channel_identity_snapshot(root)
        if not read_finished.is_set():
            read_finished.set()
            assert release.wait(15), "写者未完成确定性交错"
        return snapshot

    monkeypatch.setattr(publication, "read_admin_channel_identity_snapshot", paused_read)
    with ThreadPoolExecutor(1) as executor:
        first = executor.submit(store.refresh)
        try:
            assert read_finished.wait(15)
            os.replace(replacement, path)
        finally:
            release.set()
        result = first.result(timeout=15)
    after = read_admin_channel_identity_snapshot(home)
    assert after.identities == () and after.version != before.version
    for issued in (result, store.current()):
        if issued is not None:
            assert issued.identities == after.identities
            assert issued.version.endswith(":" + after.version)
    assert _publish(store, home).identities == after.identities


@native
def test_current_with_stable_binding_uses_no_authority_file_or_sqlite_and_close_withdraws_it(binding, monkeypatch):
    store, home, _ = binding
    expected = _publish(store, home)

    def unexpected(*args, **kwargs):
        raise AssertionError("稳定热读重新访问了文件系统或 SQLite")

    with monkeypatch.context() as spy:
        spy.setattr(publication, "read_admin_channel_identity_snapshot", unexpected)
        for module, name in ((builtins, "open"), (os, "open"), (os, "stat"), (os, "lstat"), (sqlite3, "connect")):
            spy.setattr(module, name, unexpected)
        for _ in range(20):
            assert store.current() is expected
    store.close()
    assert store.current() is None


def test_without_native_notifications_each_request_reads_authority_and_drop_revoked_delivery(tmp_path, monkeypatch):
    home = tmp_path / "home"
    bind_admin_channel_identity(home, "feishu", "ou_original", now=1)
    path = admin_channel_identities_path(home)
    replacement = tmp_path / "new.json"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    monkeypatch.setattr(publication.sys, "platform", "linux")
    store = publication.AdminBindingPublication(home)
    try:
        before = store.refresh()
        assert before is not None and [row.key for row in before.identities] == ["feishu:ou_original"]
        assert store.current() is None
        _child("-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])", replacement, path)
        with ThreadPoolExecutor(1) as executor:
            with store._refresh_lock:
                assert executor.submit(store.delivery_check, before.version).result(timeout=5) is None
        after = store.refresh()
        assert after is not None and after.identities == () and after.version != before.version
        assert store.current() is None
    finally:
        store.close()


@native
def test_busy_publication_lock_declines_within_the_existing_lock_hold(binding):
    store, home, _ = binding
    expected = _publish(store, home)
    entered = threading.Event()

    def read_during_publication():
        entered.set()
        return store.current(), store.supports_hot_reads

    with ThreadPoolExecutor(1) as executor:
        with store._lock:
            request = executor.submit(read_during_publication)
            assert entered.wait(5)
            assert request.result(timeout=5) == (None, True)
    assert store.current() is expected


@native
def test_all_parallel_readers_see_stable_snapshot_and_each_observes_external_revocation(binding, tmp_path):
    store, home, path = binding
    replacement = tmp_path / "revoked"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    expected = _publish(store, home)
    readers = 16
    start = threading.Barrier(readers)

    def check(expected_result):
        start.wait(10)
        for _ in range(50):
            assert store.current() is expected_result

    with ThreadPoolExecutor(readers) as executor:
        running = [executor.submit(check, expected) for _ in range(readers)]
        for future in running:
            future.result(timeout=15)
        _child("-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])", replacement, path)
        readers_after_revoke = [executor.submit(check, None) for _ in range(readers)]
        for future in readers_after_revoke:
            future.result(timeout=15)
    assert _publish(store, home).identities == ()


@native
def test_reader_with_retired_frame_and_recycled_queue_fd_cannot_deliver_old_binding(binding, tmp_path, monkeypatch):
    from contextlib import ExitStack

    store, home, path = binding
    replacement = tmp_path / "revoked"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    before = _publish(store, home)
    old_watch, _ = store._frame
    old_fd = old_watch._queue.fileno()
    release = threading.Event()
    clean_poll = threading.Event()
    native_dirty = old_watch.dirty
    native_close = old_watch.close
    reused = []

    def pause_after_poll():
        observed = native_dirty()
        if not observed and not clean_poll.is_set():
            clean_poll.set()
            assert release.wait(15)
        return observed

    with ExitStack() as resources, ThreadPoolExecutor(1) as executor:
        def recycle_closed_fd():
            native_close()
            # F_DUPFD 只占闲置描述符；不会像 dup2 那样关闭别的线程的描述符。
            import fcntl

            fd = os.open(os.devnull, os.O_RDONLY)
            resources.callback(os.close, fd)
            if fd < old_fd:
                fd = fcntl.fcntl(fd, fcntl.F_DUPFD, old_fd)
                resources.callback(os.close, fd)
            reused.append(fd)

        monkeypatch.setattr(old_watch, "dirty", pause_after_poll)
        monkeypatch.setattr(old_watch, "close", recycle_closed_fd)
        pending = executor.submit(store.current)
        try:
            assert clean_poll.wait(15)
            _child("-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])", replacement, path)
            after = _publish(store, home)
            assert after.identities == () and after.version != before.version
            assert reused == [old_fd]
            assert store._frame[0]._queue.fileno() != old_fd
        finally:
            release.set()
        assert pending.result(timeout=15) is None
        assert store.delivery_check(before.version) is None


@native
def test_hot_read_observes_revocation_through_high_numbered_kernel_queue(binding, tmp_path):
    import fcntl
    import resource
    from contextlib import closing

    store, home, path = binding
    replacement = tmp_path / "revoked"
    replacement.write_bytes(_revoked_bytes(path))
    replacement.chmod(0o600)
    original = _publish(store, home)
    watch, _ = store._frame
    queue = watch._queue
    limit, _ = resource.getrlimit(resource.RLIMIT_NOFILE)
    # 本机通常可远超 FD_SETSIZE，小上限主机使用原进程容许的最高区间。
    target = 1088 if limit == resource.RLIM_INFINITY else min(1088, limit - 1)
    with closing(select.kqueue.fromfd(fcntl.fcntl(queue.fileno(), fcntl.F_DUPFD, target))) as high_queue:
        watch._queue = high_queue
        try:
            assert high_queue.fileno() >= target
            assert store.current() is original
            _child("-c", "import os,sys; os.replace(sys.argv[1],sys.argv[2])", replacement, path)
            assert store.current() is None
        finally:
            watch._queue = queue
