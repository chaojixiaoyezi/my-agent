"""用原消息写入、检查点和轮转验证插件线程删除。"""

import json
import os
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation.message_scan import transcript_manifest
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.plugin_host.contracts import OwnerReadContext
from agent_py_agent.agent.plugin_host.errors import HostAPIError
from agent_py_agent.agent.plugin_host.thread_settings_v2 import ThreadSettingsV2Handlers
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.tests.test_cat3_transcript_safe_prefix_rotation import _append_rows, _commit
from agent_py_agent.tests.test_compact_scoped_checkpoint import compact_case as _compact_case
from agent_py_agent.tests.test_plugin_host_w6_r2 import r2_case as _r2_case

compact_case = _compact_case
r2_case = _r2_case


def _owner_store(compact_case, channel):
    identity = (OwnerIdentity.local_main() if channel == "local"
                else OwnerIdentity.provider_user("feishu", "app-test-ou-test"))
    home = resolve_owner_home(compact_case.root, identity)
    home.home_dir.mkdir(parents=True, exist_ok=True)
    store = ConversationStore(home.data_dir / "conversations")
    thread = store.threads.create(owner_id=home.owner_id, owner_home=str(home.home_dir))
    compact_case.store = store
    compact_case.thread_id = thread.thread_id
    compact_case.agent.home_paths.owner_compact_dir = store.storage.resolve_compact_root()
    hot = store.storage.message_path(thread.thread_id)
    archive = hot.parent / "archive" / thread.thread_id
    scope = {"scope": "owner_all"}
    binding = SimpleNamespace(installation_ref="rotation-test", grant={"threads": scope})
    authorized = SimpleNamespace(binding=binding, resource_scope={"threads": scope})
    context = OwnerReadContext(identity, home, binding)
    return store, context, authorized, hot, archive


@pytest.fixture(params=["local", "feishu"])
def rotated(request, compact_case):
    result = _owner_store(compact_case, request.param)
    store, _, _, hot, archive = result
    _commit(compact_case, _append_rows(compact_case, 136))
    assert transcript_manifest(hot, root=store.storage.root)["cold_message_count"] == 134
    assert tuple(archive.glob("seg-*.jsonl"))
    assert tuple((archive / "index").glob("*"))
    return result


def test_delete_rotated_thread_cleans_owned_members(rotated):
    store, context, authorized, hot, archive = rotated
    other = archive.parent / "unrelated"
    other.mkdir()
    keep = other / "seg-00000000000000000001.jsonl"
    keep.write_text("unrelated", encoding="utf-8")
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    result = handler.delete_thread({"thread_id": hot.stem})
    assert result == {"thread_id": hot.stem, "deleted": True}
    assert not hot.exists()
    assert not hot.with_suffix(".manifest.json").exists()
    assert not tuple(archive.glob("seg-*.jsonl"))
    assert not tuple((archive / "index").rglob("*.json"))
    assert keep.read_text(encoding="utf-8") == "unrelated"


def test_delete_retries_after_metadata_removal_and_rechecks_scope(rotated, monkeypatch):
    from agent_py_agent.agent.plugin_host import conversations

    store, context, authorized, hot, archive = rotated
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    target = {"thread_id": hot.stem}
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 1)
    first = handler.delete_thread(target)
    assert first["deleted"] is False and first["cleanup_pending"] is True
    assert store.threads.load(hot.stem) is None
    authorized.resource_scope = {"threads": {"explicit_ids": ["different"]}}
    with pytest.raises(HostAPIError) as denied:
        handler.delete_thread(target)
    assert denied.value.code == "RESOURCE_NOT_FOUND"
    authorized.resource_scope = {"threads": {"scope": "owner_all"}}
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 4096)
    assert handler.delete_thread(target)["deleted"] is True
    assert not tuple(archive.glob("seg-*.jsonl"))


def test_delete_does_not_follow_replaced_segment(rotated):
    store, context, authorized, hot, archive = rotated
    original = next(archive.glob("seg-*.jsonl"))
    external = archive.parent / "other.jsonl"
    original.rename(external)
    original.symlink_to(external)
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    result = handler.delete_thread({"thread_id": hot.stem})
    assert result["deleted"] is False and result["cleanup_pending"] is True
    assert original.is_symlink() and external.stat().st_size > 0


def test_gateway_delete_same_key_resumes_and_replays(r2_case, compact_case, monkeypatch):
    from agent_py_agent.agent.gateway_parts import control_operation_service as controls
    from agent_py_agent.agent.plugin_host import composition, conversations
    from agent_py_agent.tests.test_plugin_host_requests_and_streams_v2 import authorized_call

    host, _, store, *_ = r2_case
    action = "conversations.threads.delete"
    key = "fixture-delete-key-0001"
    create = authorized_call(r2_case, "conversations.threads.create", {}, "fixture-create-key-0001")
    thread_id = composition.dispatch_call(create, host.ports).data["thread_id"]
    compact_case.store = store
    compact_case.thread_id = thread_id
    compact_case.agent.home_paths.owner_compact_dir = store.storage.resolve_compact_root()
    rows = _append_rows(compact_case, 136)
    _commit(compact_case, rows)
    hot = store.storage.message_path(thread_id)
    assert transcript_manifest(hot, root=store.storage.root)["segment_count"] > 0

    call = authorized_call(r2_case, action, {"thread_id": thread_id}, key)
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 1)
    pending = composition.dispatch_call(call, host.ports)
    assert pending.http_status == 202 and pending.data["cleanup_pending"] is True
    assert store.threads.load(thread_id) is None

    changed = authorized_call(r2_case, action, {"thread_id": thread_id, "expected_revision": 1}, key)
    with pytest.raises(HostAPIError) as error:
        composition.dispatch_call(changed, host.ports)
    assert error.value.code == "IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_PAYLOAD"

    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 4096)
    original_read = controls.read_gateway_control_operation
    completed = []

    def read_while_other_request_completes(paths, operation_id, *, read_only=False):
        result = original_read(paths, operation_id, read_only=read_only)
        if read_only and result is not None and result.state == "executing" and not completed:
            with monkeypatch.context() as nested:
                nested.setattr(controls, "read_gateway_control_operation", original_read)
                completed.append(composition.dispatch_call(call, host.ports))
        return result

    with monkeypatch.context() as inject:
        inject.setattr(controls, "read_gateway_control_operation", read_while_other_request_completes)
        replay = composition.dispatch_call(call, host.ports)
    complete, = completed
    assert complete.http_status == 200 and complete.data["deleted"] is True
    assert replay == complete
    assert composition.dispatch_call(call, host.ports) == complete


def test_delete_rejects_replaced_archive_on_resume(rotated, monkeypatch):
    from agent_py_agent.agent.plugin_host import conversations

    store, context, authorized, hot, archive = rotated
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    params = {"thread_id": hot.stem}
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 1)
    assert handler.delete_thread(params)["cleanup_pending"] is True
    saved = archive.with_name("original-archive")
    archive.rename(saved)
    archive.mkdir()
    replacement = archive / "seg-00000000000000000001.jsonl"
    replacement.write_text("replacement", encoding="utf-8")
    assert handler.delete_thread(params)["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
    assert replacement.read_text(encoding="utf-8") == "replacement"
    replacement.unlink()
    archive.rmdir()
    saved.rename(archive)
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 4096)
    assert handler.delete_thread(params)["deleted"] is True


@pytest.mark.parametrize("channel", ["local", "feishu"])
def test_delete_cleans_prepared_rotation_before_hot_publish(channel, compact_case, monkeypatch):
    store, context, authorized, hot, archive = _owner_store(compact_case, channel)
    rows = _append_rows(compact_case, 136)
    original_replace = os.replace

    def stop_before_hot_replace(source, target, *args, **kwargs):
        if isinstance(source, str) and source.startswith(f".{hot.name}.rotation-") and target == hot.name:
            raise OSError("controlled interruption before publishing the hot tail")
        return original_replace(source, target, *args, **kwargs)

    with monkeypatch.context() as inject:
        inject.setattr(os, "replace", stop_before_hot_replace)
        _commit(compact_case, rows)
    manifest = hot.with_suffix(".manifest.json")
    raw = json.loads(manifest.read_bytes())
    assert raw["phase"] == "prepared" and raw["before"] is None
    assert transcript_manifest(hot, root=store.storage.root) is None
    stage = hot.with_name(f'.{hot.name}.rotation-{raw["after"]["segment_count"]}.stage')
    assert stage.exists() and tuple(archive.glob("seg-*.jsonl"))
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    saved = stage.with_name(stage.name + ".save")
    stage.rename(saved)
    stage.write_text("replacement", encoding="utf-8")
    assert handler.delete_thread({"thread_id": hot.stem})["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
    assert stage.read_text(encoding="utf-8") == "replacement"
    saved.replace(stage)
    assert handler.delete_thread({"thread_id": hot.stem})["deleted"] is True
    assert not stage.exists() and not manifest.exists() and not archive.exists()


def _legacy_node(index, key):
    """轮转现在只写节点库。用原散件写口留下一份旧节点，覆盖两种存量并存的删除。"""
    from agent_py_agent.agent.conversation.store_io import ImmutableJsonIndex

    writer = ImmutableJsonIndex(index.parent, (index.name,))
    name = writer._save({"entries": {key: True}})["ref"]["ref"]
    return index / name


@pytest.mark.parametrize("member_kind", ["segment", "index", "hot"])
def test_delete_rejects_regular_file_replacement_between_pages(member_kind, compact_case, monkeypatch):
    from agent_py_agent.agent.plugin_host import conversations

    store, context, authorized, hot, archive = _owner_store(compact_case, "local")
    _commit(compact_case, _append_rows(compact_case, 136, body_chars=6000))
    segments = sorted(archive.glob("seg-*.jsonl"))
    assert len(segments) > 1
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    params = {"thread_id": hot.stem}
    if member_kind == "segment":
        target = segments[-1]
    elif member_kind == "index":
        target = _legacy_node(archive / "index", "previous")
    else:
        target = hot
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 1)
    assert handler.delete_thread(params)["cleanup_pending"] is True
    assert not segments[0].exists() and store.threads.load(hot.stem) is None
    saved = target.with_name(target.name + ".save")
    if member_kind == "hot":
        assert not target.exists()
    else:
        target.rename(saved)
    target.write_text("replacement", encoding="utf-8")

    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 4096)
    assert handler.delete_thread(params)["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
    assert target.read_text(encoding="utf-8") == "replacement"
    if member_kind == "hot":
        target.unlink()
    else:
        saved.replace(target)
    assert handler.delete_thread(params)["deleted"] is True


def test_delete_waits_for_unpublished_rotation(compact_case, monkeypatch):
    from agent_py_agent.agent.common import nofollow_fs

    store, context, authorized, hot, archive = _owner_store(compact_case, "local")
    rows = _append_rows(compact_case, 136)
    manifest = hot.with_suffix(".manifest.json")
    original_write = nofollow_fs.write_text_atomic_beneath

    def interrupt(root, parts, *args, **kwargs):
        if root == hot.parent and parts == (manifest.name,):
            raise OSError("controlled interruption before publishing the rotation manifest")
        return original_write(root, parts, *args, **kwargs)

    with monkeypatch.context() as inject:
        inject.setattr(nofollow_fs, "write_text_atomic_beneath", interrupt)
        _commit(compact_case, rows)
    assert not manifest.exists() and tuple(archive.glob("seg-*.jsonl"))
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    result = handler.delete_thread({"thread_id": hot.stem})
    assert result["cleanup_code"] == "THREAD_DELETE_ROTATION_UNPUBLISHED"
    assert store.threads.load(hot.stem) is not None and hot.exists()
    assert tuple(archive.glob("seg-*.jsonl"))


def test_delete_ungranted_corrupt_thread_does_not_create_locks(rotated):
    store, context, authorized, hot, _ = rotated
    thread = store.threads.create(owner_id=context.owner_home.owner_id,
                                  owner_home=str(context.owner_home.home_dir))
    metadata = store.storage.thread_path(thread.thread_id)
    target_hot = store.storage.message_path(thread.thread_id)
    metadata.write_text("{ broken", encoding="utf-8")
    before = tuple(sorted(path.name for path in target_hot.parent.iterdir()))
    authorized.resource_scope = {"threads": {"explicit_ids": [hot.stem]}}
    handler = ThreadSettingsV2Handlers(store, context, authorized=authorized)
    with pytest.raises(HostAPIError) as error:
        handler.delete_thread({"thread_id": thread.thread_id})
    assert error.value.code == "RESOURCE_NOT_FOUND"
    assert tuple(sorted(path.name for path in target_hot.parent.iterdir())) == before
    assert not (target_hot.parent / ".thread-delete").exists()


@pytest.fixture(params=["local/main", "feishu"])
def gc_swept_thread(request, compact_case):
    from agent_py_agent.agent import plugin_host_api
    from agent_py_agent.agent.conversation.hamt_reachability import HAMT_SWEEP_GRACE_SECONDS
    from agent_py_agent.agent.conversation.transcript_index_gc import maintain_transcript_index_lane
    from agent_py_agent.agent.plugin_host.composition import dispatch_call
    from agent_py_agent.agent.plugin_host.contracts import decode_call
    from agent_py_agent.agent.plugin_host.gateway_composition import build_gateway_host_composition
    from agent_py_agent.agent.user_space.owner_resolver import ensure_owner_home
    from agent_py_agent.tests.test_issues_w3_compact_reachability import aged, request_for
    from agent_py_agent.tests.test_plugin_host_v2_grants import active_grant

    root = compact_case.root
    installer, _, entry, ref = active_grant(root, ["read", "write", "chat", "threads.manage"])
    caller = OwnerIdentity.provider_user("feishu", "ou_thread_delete") if request.param == "feishu" else None
    home = ensure_owner_home(root, caller or installer.identity)
    server = SimpleNamespace(agent=SimpleNamespace(config=SimpleNamespace(my_agent_home=str(root))))
    host = build_gateway_host_composition(server, None)
    plugin_host_api.set_host_api_base("http://127.0.0.1:18429")
    try:
        token = plugin_host_api.issue_host_api_env(ref, entry.manifest.plugin_id)[plugin_host_api.HOST_API_TOKEN_ENV]
        source = host.issuer.ingress(token, caller_owner=caller)

        def call(action, payload):
            decoded = decode_call(json.dumps({"schema": "plugin_host_call.v2", "action": f"conversations.threads.{action}",
                                              "idempotency_key": f"fixture-gc-{action}-0001", "payload": payload}).encode())
            return dispatch_call(host.issuer.authorize(source, decoded), host.ports)

        created = call("create", {})
        assert created.http_status == 201
        thread_id = created.data["thread_id"]
        store = host.ports.observations.services.resources.store_for(SimpleNamespace(owner_home=home))
        compact_case.store, compact_case.thread_id = store, thread_id
        compact_case.agent.home_paths.owner_compact_dir = store.storage.resolve_compact_root()
        hot = store.storage.message_path(thread_id)
        # 走真实轮转的字节阈值，索引节点仍足够少，便于逐个验证删除预算。
        _commit(compact_case, _append_rows(compact_case, 4, body_chars=100_000))
        assert transcript_manifest(hot, root=store.storage.root)["segment_count"] >= 2

        index = hot.parent / "archive" / thread_id / "index"
        aged(_legacy_node(index, "obsolete"))
        gc_home = SimpleNamespace(owner_home_dir=home.home_dir, owner_workspace_dir=home.workspace_dir,
                                  owner_data_dir=home.data_dir, owner_compact_dir=home.compact_dir)
        maintenance = request_for(gc_home, kind="conversation_messages")
        for _ in range(32):
            receipt = maintain_transcript_index_lane(maintenance)
            if any(row["tid"] == thread_id for row in receipt["cursor"].get("pending", ())):
                break
            maintenance = replace(maintenance, cursor=receipt["cursor"])
        else:
            pytest.fail("真实 GC 未登记已过宽限期的索引节点")
        maintenance = replace(maintenance, cursor=receipt["cursor"], now=maintenance.now + HAMT_SWEEP_GRACE_SECONDS)
        quarantine = index / ".gc-quarantine"
        for _ in range(32):
            receipt = maintain_transcript_index_lane(maintenance)
            if receipt["deleted_items"]:
                break
            maintenance = replace(maintenance, cursor=receipt["cursor"])
        else:
            pytest.fail("真实 GC 未产生 .gc-quarantine")
        assert quarantine.is_dir() and not tuple(quarantine.iterdir())

        yield SimpleNamespace(
            delete=lambda: call("delete", {"thread_id": thread_id}), hot=hot, index=index, quarantine=quarantine,
            marker=hot.parent / ".thread-delete" / f"{thread_id}.json",
        )
    finally:
        host.close()
        plugin_host_api.set_host_api_base(None)


@pytest.mark.parametrize("retained", [False, True], ids=["empty", "interrupted-gc"])
def test_delete_reclaims_gc_quarantine(gc_swept_thread, retained, monkeypatch):
    from agent_py_agent.agent.plugin_host import conversations

    case = gc_swept_thread
    if retained:
        for number in range(2):
            node = _legacy_node(case.index, f"interrupted-{number}")
            # 模拟 GC 已重命名、尚未 unlink 就退出。
            node.rename(case.quarantine / node.name)
    monkeypatch.setattr(conversations, "DELETE_BATCH_SIZE", 1)

    def remaining_members():
        return sum(1 for path in (case.index.parent, case.index, case.quarantine) for _ in path.glob("*.json*"))

    for _ in range(32):
        before = remaining_members()
        result = case.delete()
        assert before - remaining_members() <= 1
        if result.http_status == 200:
            break
        assert result.http_status == 202 and result.data["cleanup_code"] == "THREAD_DELETE_BATCH_PENDING"
        assert case.marker.exists()
    else:
        pytest.fail("已隔离的线程索引未在有界重试内删除")

    assert result.data["deleted"] is True
    assert case.delete() == result
    for path in (case.hot, case.hot.with_suffix(".manifest.json"), case.index.parent,
                 case.index, case.quarantine, case.marker):
        assert not path.exists()


@pytest.mark.parametrize("kind", ["foreign", "symlink", "hardlink", "quarantine-symlink", "digest-mismatch"])
def test_delete_rejects_unsafe_gc_quarantine_members(gc_swept_thread, tmp_path, kind):
    case = gc_swept_thread
    outside = tmp_path / "outside-index"
    outside.mkdir()
    # 名字本身合法，另行核对链接目标仍在且内容完整。
    leaf = "0" * 64 + ".json"
    target = outside / leaf
    target.write_bytes(b"outside-content")
    member = case.quarantine / leaf
    if kind == "quarantine-symlink":
        member = case.quarantine
        member.rmdir()
        member.symlink_to(outside, target_is_directory=True)
    elif kind == "symlink":
        member.symlink_to(target)
    elif kind == "hardlink":
        os.link(target, member)
    else:
        if kind == "foreign":
            member = case.quarantine / "foreign.txt"
        member.write_bytes(b"unverified-content")

    result = case.delete()
    assert result.http_status == 202 and result.data["cleanup_code"] == "THREAD_DELETE_STORAGE_BLOCKED"
    assert case.marker.exists() and os.path.lexists(member)
    assert target.read_bytes() == b"outside-content"
    member.unlink()
    assert case.delete().http_status == 200
    assert not case.marker.exists()
