"""同一归档文件写后回读不重新打开，换名不能当作已经交付。"""
import io
import json
import os
from pathlib import Path

import pytest

from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.memory_archive import storage
from agent_py_agent.agent.prompting_parts import thread_persona


@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/users/u"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_plain_question_handles(tmp_path, monkeypatch, scope, n):
    home = tmp_path / scope
    archive = home / "memory_archive/audit/2026-01-01.jsonl"
    archive.parent.mkdir(parents=True)
    archive.write_bytes(b'{"event_id":"old","value":"unchanged"}\n' * n)
    calls = []

    def count(func):
        def wrap(path, *args, **kwargs):
            if isinstance(path, (str, Path)) and Path(path).name == archive.name:
                calls.append((Path(path).name, func.__name__))
            return func(path, *args, **kwargs)
        return wrap

    record = {"event_id": "new", "value": "本次"}
    with monkeypatch.context() as watch:
        for module, name in [(os, "open"), (io, "open"), (os, "lstat")]:
            watch.setattr(module, name, count(getattr(module, name)))
        storage._append_verified_jsonl_records(archive, [record], key="event_id")
    print(scope, n, calls)
    assert calls.count((archive.name, "open")) == 1
    with pytest.raises(storage.MemoryArchiveError):
        storage._verify_records_exist(archive, [{**record, "value": "不同"}], key="event_id")
    write = os.write
    later = {**record, "event_id": "later"}

    def move_after_write(fd, content):
        written = write(fd, content)
        if os.path.samestat(os.fstat(fd), archive.stat()):
            archive.rename(archive.with_suffix(".previous"))
            archive.write_text(json.dumps(later) + "\n")
        return written

    monkeypatch.setattr(os, "write", move_after_write)
    with pytest.raises(storage.MemoryArchiveError) as exc:
        storage._append_verified_jsonl_records(archive, [later], key="event_id")
    assert json.loads(archive.with_suffix(".previous").read_bytes().splitlines()[-1]) == later
    assert isinstance(exc.value.__cause__, nofollow_fs.NoFollowPathError)
    assert all(text in str(exc.value) for text in ("已追加", "未确认", "核对原件", str(archive)))
    archive.unlink()
    assert storage._read_tail_jsonl_text(archive, min_bytes=4096) is None


@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/users/u"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_snapshot_uses_leaf_and_descriptor_metadata(tmp_path, monkeypatch, scope, n):
    snapshot = tmp_path / scope / "persona/thread_prefix/thread.json"
    snapshot.parent.mkdir(parents=True)
    sections = dict(agents="", soul="", user="x" * n, diagnostics="")
    snapshot.write_text(json.dumps(dict(schema_version=1, epoch={}, sections=sections)))
    checked, opened, repeated = [], [], []
    lstat, fstat = os.lstat, os.fstat

    def inspect_leaf(path, *args, **kwargs):
        metadata = lstat(path, *args, **kwargs)
        if path == snapshot:
            checked.append(metadata)
        return metadata

    def observe(path, flags, observed=None):
        fd, info = nofollow_fs.open_private_observed(path, flags, observed)
        opened.append((fd, observed, info))
        return fd, info

    def inspect_fd(fd):
        if opened and fd == opened[0][0]:
            repeated.append(fd)
        return fstat(fd)

    with monkeypatch.context() as watch:
        watch.setattr(os, "lstat", inspect_leaf)
        watch.setattr(os, "fstat", inspect_fd)
        watch.setattr(thread_persona, "open_private_observed", observe, raising=False)
        assert thread_persona._read_snapshot_cached(snapshot)["sections"] == sections
    print(scope, n, len(checked), len(opened), len(repeated))
    assert len(checked) == 2 and len(opened) == 1
    assert opened[0][1] is checked[0] and opened[0][2] is not None
    assert not repeated
    snapshot.unlink()
    assert thread_persona._read_snapshot_cached(snapshot) is None


@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/groups/g"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_compact_syncs_the_descriptor_it_wrote(tmp_path, monkeypatch, scope, n):
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.memory_archive.compact_apply import _append_durable_record_unlocked

    ledger = tmp_path / scope / "memory_archive/compact_applies/ledger.jsonl"
    ledger.parent.mkdir(parents=True)
    ledger.write_bytes(b'{"apply_id":"prior"}\n' * n)
    real_open, real_fsync, real_write = os.open, os.fsync, os.write
    opened, synced = [], []

    def record_open(file, *args, **kwargs):
        fd = real_open(file, *args, **kwargs)
        if str(file).endswith(ledger.name):
            opened.append(fd)
        elif opened and file == f"/proc/self/fd/{opened[-1]}":  # Linux 先只拿名字的句柄，再经它打开同一份内容
            opened[-1] = fd
        return fd

    io_open = io.open

    def record_stream(file, *args, **kwargs):
        stream = io_open(file, *args, **kwargs)
        if str(file).endswith(ledger.name):
            opened.append(stream.fileno())
        return stream

    def record_sync(fd):
        synced.append(fd)
        real_fsync(fd)

    def replace_on_write(fd, data):
        count = real_write(fd, data)
        ledger.rename(ledger.with_suffix(".previous"))
        ledger.touch()
        return count

    with monkeypatch.context() as watch:
        watch.setattr(os, "open", record_open)
        watch.setattr(io, "open", record_stream)
        watch.setattr(os, "fsync", record_sync)
        end = _append_durable_record_unlocked(ledger, {"apply_id": "first"})
        assert end == ledger.stat().st_size
        print(scope, n, len(opened), len(synced))
        assert len(opened) == 1 and synced == opened
        watch.setattr(os, "write", replace_on_write)
        with pytest.raises(NoFollowPathError):
            _append_durable_record_unlocked(ledger, {"apply_id": "second"})


@pytest.mark.parametrize("channel", ["chat", "feishu"])
def test_refused_snapshot_only_skips_the_prefix(tmp_path, channel, caplog):
    from agent_py_agent.agent.backends import get_backend
    from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError
    from agent_py_agent.agent.core import SimpleAgent
    from agent_py_agent.agent.gateway_parts import io as gateway_io
    from agent_py_agent.agent.gateway_parts import request_worker
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
    from agent_py_agent.agent.gateway_parts.request_client import (
        GatewayAskParams,
        submit_gateway_ask,
    )
    from agent_py_agent.agent.settings import AgentConfig
    from agent_py_agent.agent.user_space import kept_files
    from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    cfg = AgentConfig(my_agent_home=str(tmp_path), gateway_port=0, model_backend="echo",
                      enable_plugins=False, gateway_per_user_owner_scoping=True)
    agent = SimpleAgent(cfg, resolve_owner_home(tmp_path, OwnerIdentity.local_main()).home_dir)
    agent.backend = get_backend("echo", agent.config)
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    kept_files.enable_gateway_on_startup(paths.root)
    user = "local-agent" if channel == "chat" else "ou_example"
    params = GatewayAskParams(prompt="确认", chat_session_id="history", channel=channel,
                              channel_user_id=user, canonical_user_id=user, channel_chat_type="p2p",
                              channel_chat_id=user, tui_streaming=channel == "chat")

    def ask():
        rid, request, reply = submit_gateway_ask(paths, params=params)
        scoped = request_worker._resolve_request_agent(agent, gateway_io.read_json_file(request))
        scoped.backend = get_backend("echo", scoped.config)
        assert request_worker._process_gateway_request_path(agent, paths, request, "worker")
        response = gateway_io.read_json_file(reply)
        assert response["id"] == rid and response["ok"] and response["status"] == "done", response
        return scoped.home_paths.owner_home_dir

    home = ask()
    assert home.relative_to(tmp_path).as_posix() == (
        "owners/local/main" if channel == "chat" else "owners/providers/feishu/users/ou_example"
    )
    snapshot, = (home / "persona/thread_prefix").glob("*.json")
    original = snapshot.read_bytes()
    backup = snapshot.with_suffix(".copy")
    os.link(snapshot, backup)
    assert ask() == home
    assert "PERSONA_PREFIX_REFUSED" in caplog.text and snapshot.name in caplog.text
    with pytest.raises(NoFollowPathError):
        thread_persona._read_snapshot_cached(snapshot)
    assert snapshot.samefile(backup) and snapshot.read_bytes() == original
    backup.unlink()
    caplog.clear()
    assert ask() == home
    assert "PERSONA_PREFIX_REFUSED" not in caplog.text


@pytest.mark.parametrize("n", [1000, 10000])
def test_gateway_root_uses_current_directory_identity(tmp_path, monkeypatch, n):
    from agent_py_agent.agent import owner_activity_index as activity
    from agent_py_agent.agent.common import step_looks

    root = activity._default_gateway_root_for_home(tmp_path)
    root.mkdir(parents=True)
    (root / "history.jsonl").write_bytes(b'{"status":"done"}\n' * n)
    calls = []

    def count(func):
        def counted(*args, **kwargs):
            calls.append(func.__name__)
            return func(*args, **kwargs)
        return counted

    with step_looks.one_step():
        assert activity._gateway_root_for_home(tmp_path) == root
        with monkeypatch.context() as watch:
            for name in ("lstat", "stat", "open", "close"):
                watch.setattr(os, name, count(getattr(os, name)))
            assert activity._gateway_root_for_home(tmp_path) == root
            assert activity._gateway_root_for_home(tmp_path) == root
        print(n, "gateway", calls)
        moved = root.with_name("moved")
        root.rename(moved)
        assert activity._gateway_root_for_home(tmp_path) is None
        root.symlink_to(moved, target_is_directory=True)
        assert activity._gateway_root_for_home(tmp_path) == moved
        root.unlink()
        root.mkdir()
        assert activity._gateway_root_for_home(tmp_path) == root
    if hasattr(os, "O_NOFOLLOW_ANY"):
        assert len(calls) <= 6


@pytest.mark.parametrize("scope", ["owners/local/main", "owners/providers/feishu/users/u"])
@pytest.mark.parametrize("n", [1000, 10000])
def test_raw_json_reuses_verified_size(tmp_path, scope, monkeypatch, n):
    from agent_py_agent.agent.common import json_io

    path = tmp_path / scope / "state.json"
    path.parent.mkdir(parents=True)
    raw = json.dumps({"text": "a" * n}).encode()
    path.write_bytes(raw)
    calls = []
    original = os.fstat

    def observed(fd):
        calls.append(fd)
        return original(fd)

    with monkeypatch.context() as watch:
        watch.setattr(os, "fstat", observed)
        assert json_io._read_raw_file_bytes(path) == raw
    print(scope, n, "raw fstat", len(calls))
    assert len(calls) == 1
    path.write_bytes(b"{}")
    assert json_io._read_raw_file_bytes(path) == b"{}"
    os.link(path, path.with_suffix(".copy"))
    with pytest.raises(nofollow_fs.NoFollowPathError):
        json_io._read_raw_file_bytes(path)
