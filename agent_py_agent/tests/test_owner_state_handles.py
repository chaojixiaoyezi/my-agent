"""种子、唤醒、压缩和人格读回的本地文件合同。"""
import os

import pytest

from agent_py_agent.agent import owner_wake_discovery, plugin_package
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
from agent_py_agent.agent.memory_archive import compact_runtime_handoff, storage
from agent_py_agent.agent.memory_archive.compact_resume.io import _read_text_artifact
from agent_py_agent.agent.memory_archive.compact_work_state.archive import _read_json_dict_report
from agent_py_agent.agent.prompting_parts import thread_persona
from agent_py_agent.agent.user_space.home_layout_v2 import publish_owner_seed


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/groups/g"])
def home(tmp_path, request):
    folder = tmp_path / request.param
    folder.mkdir(parents=True)
    return folder


def shared_name(path):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"epoch":1}', encoding="utf-8")
    os.link(path, path.with_suffix(".copy"))
    return path


def test_publish_only_once_from_owner_directory(home, tmp_path):
    folder = home / "memory"
    seed = folder / "navigation.md"
    folder.symlink_to(tmp_path / "absent", target_is_directory=True)
    with pytest.raises(NoFollowPathError):
        publish_owner_seed(seed, b"one")
    folder.unlink()
    folder.mkdir()
    assert publish_owner_seed(seed, b"one")
    assert not publish_owner_seed(seed, b"two")
    assert seed.read_bytes() == b"one"
    assert list(folder.iterdir()) == [seed] and seed.stat().st_nlink == 1


def test_wake_rejects_shared_state(home):
    path = shared_name(home / "tasks/day/work/state.json")
    with pytest.raises(NoFollowPathError):
        owner_wake_discovery._read_wake_state(path)


def test_resume_quarantines_one_bad_reference(home):
    path = shared_name(home / "tasks/day/work/state.json")
    text, error = _read_text_artifact(path, "state")
    assert not text and error
    assert compact_runtime_handoff._read_json_dict(path) == {}
    data, report = _read_json_dict_report(path, context="state")
    assert data == {} and report
    path.with_suffix(".copy").unlink()
    assert compact_runtime_handoff._read_json_dict(path) == {"epoch": 1}


def test_package_source_may_have_a_second_name_but_stays_in_the_home(home, tmp_path):
    source = shared_name(home / "work/package.zip")
    assert plugin_package._read_source(source, 256) == source.read_bytes()
    outside = tmp_path / "elsewhere.zip"
    outside.write_bytes(b"somebody else's")
    # 本人目录里的别名照常读到内容（内容不是压缩包，才报归档无效）；指到外面的不读。
    for name, target, code in (("latest.zip", source, "invalid_archive"), ("linked.zip", outside, "invalid_source")):
        (home / "work" / name).symlink_to(target)
        with pytest.raises(plugin_package.PluginPackageError) as refused:
            plugin_package.read_plugin_package(home / "work" / name)
        assert refused.value.reason == code


def test_persona_generation_not_loaded_from_shared_file(home):
    shared_name(thread_persona._persona_epoch_path(home))
    with pytest.raises(NoFollowPathError):
        thread_persona._read_persona_epoch_state(home)


def test_archive_readback_requires_private_file(home):
    path = shared_name(home / "memory_archive/raw/log.jsonl")
    assert storage._read_tail_jsonl_text(path, min_bytes=256) is None


@pytest.mark.parametrize("provider", ["local", "feishu"])
def test_seed_batch_uses_one_open_parent(tmp_path, monkeypatch, provider):
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home

    identity = OwnerIdentity.local_main() if provider == "local" else OwnerIdentity.provider_user(provider, "u")
    open_file, close_file = os.open, os.close
    parents, releases = [], []

    def record(name, flags, *args, **kwargs):
        fd = open_file(name, flags, *args, **kwargs)
        if str(name).endswith(".seed"):
            parents.append(kwargs.get("dir_fd"))
        return fd

    def release(fd):
        if parents and parents[-1] == fd:
            releases.append(len(parents))
        close_file(fd)

    with monkeypatch.context() as watch:
        watch.setattr(os, "open", record)
        watch.setattr(os, "close", release)
        owner = ensure_owner_home(tmp_path, identity)
    assert len(parents) > 1 and None not in parents
    assert set(releases) == {len(parents)}
    assert len(set(parents)) == 1
    assert owner.permissions_json.stat().st_nlink == 1
    before = owner.permissions_json.stat()
    ensure_owner_home(tmp_path, identity)
    assert os.path.samestat(before, owner.permissions_json.stat())


@pytest.mark.parametrize("n", [1000, 10000])
def test_status_scan_reuses_stat_but_rechecks_after_read(home, n, monkeypatch):
    import io

    path = home / "tasks/d/task/work/state.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"task_id":"tid","status":"running","payload":"' + "x" * n + '"}')
    before = path.lstat()
    calls = []

    def count(function, label):
        def counted(*args, **kwargs):
            calls.append(label)
            return function(*args, **kwargs)
        return counted

    read = owner_wake_discovery._read_task_status_fields_verified
    with monkeypatch.context() as watch:
        for name in ("lstat", "stat", "open", "fstat"):
            watch.setattr(os, name, count(getattr(os, name), name))
        watch.setattr(io, "open", count(io.open, "stream"))
        assert read(path, stat_result=before, cache_active=False) == (("tid", "running"), True)
    print(home.name, n, calls)
    assert calls.count("lstat") + calls.count("stat") == 1
    assert "open" in calls and "fstat" in calls
    path.write_text('{"task_id":"tid","status":"done"}')
    assert read(path, stat_result=before) == (("tid", "done"), False)
    assert read(path) == (("tid", "done"), True)
    os.link(path, path.with_suffix(".copy"))
    assert read(path, stat_result=path.lstat()) == (None, False)
