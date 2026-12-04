from __future__ import annotations

import errno
import json
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.capability import skill_learning, skill_learning_store
from agent_py_agent.agent.capability.skill_learning_request import (
    build_learning_request,
    lesson_candidate_request,
)
from agent_py_agent.agent.common import nofollow_fs
from agent_py_agent.agent.memory_store.candidates import CandidateService
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_quota import (
    OwnerQuotaAdmission,
    OwnerQuotaExceeded,
    OwnerQuotaProjection,
)
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)
from agent_py_agent.tests.test_b3_w2_memory_skill import _observe
from agent_py_agent.tests.test_skill_learning import NAME, _ctx, _FakeBackend, _output


@pytest.fixture(params=["local/main", "feishu"])
def learning_owner(tmp_path, request):
    home = ensure_my_agent_home(tmp_path / "home")
    identity = (
        OwnerIdentity.local_main() if request.param == "local/main"
        else OwnerIdentity.provider_user("feishu", "wave-i-owner")
    )
    owner = ensure_owner_home(home.root, identity)
    return home_paths_with_owner(home, owner)


def _service(home, backend):
    store = skill_learning_store.SkillLearningStore.for_home(home)
    return skill_learning.SkillLearningService(
        store, skill_learning.SkillLearningSettings(autonomous_verified=True),
        skill_learning.SkillLearningRuntime(
            backend=backend, snapshot_provider=lambda: SimpleNamespace(entries=()),
        ),
    )


def _lesson(home):
    candidate = _observe(CandidateService(home.owner_memory_candidates_jsonl))
    request = lesson_candidate_request(candidate)
    return request


@pytest.mark.parametrize("overflow", [False, True])
def test_queue_read_error_preserves_draft_and_lets_healthy_entry_run(learning_owner, monkeypatch, overflow):
    backend = _FakeBackend(_output("skip"), _output("skip"))
    service = _service(learning_owner, backend)
    store = service.store
    request = build_learning_request(_ctx("drafted"), 3)
    assert store.enqueue(request) == "queued"
    [head] = store.pending_requests()

    def pause_after_draft(*_args):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(service, "_finish", pause_after_draft)
        with pytest.raises(KeyboardInterrupt):
            service.run_pending()
    assert store.read_request(head)["stage"] == "draft"
    healthy = build_learning_request(_ctx("healthy"), 3)
    assert store.enqueue(healthy) == "queued"
    if overflow:
        store.overflow_requests_dir.mkdir(exist_ok=True)
        buffered = store.overflow_requests_dir / head.name
        head.rename(buffered)
        head = buffered
        # 让溢出记录留在原位，模拟回填时同一记录也暂不可读。
        move = store._transfer_request_locked

        def move_healthy(source, folder):
            if source.name == head.name:
                raise OSError(errno.EIO, "temporary overflow failure")
            return move(source, folder)

        monkeypatch.setattr(store, "_transfer_request_locked", move_healthy)
    before = head.read_bytes()
    inspect = store.inspect_request
    open_file = skill_learning_store._openat_file
    failed = False
    head_opens = 0

    def track_open(parent_fd, name, flags, mode, **kwargs):
        nonlocal head_opens
        if name == head.name:
            head_opens += 1
        return open_file(parent_fd, name, flags, mode, **kwargs)

    monkeypatch.setattr(skill_learning_store, "_openat_file", track_open)
    monkeypatch.setattr(nofollow_fs, "_openat_file", track_open)

    def fail_open(parent_fd, name, flags, mode):
        if name == head.name:
            raise OSError(errno.EIO, "temporary request read failure")
        return open_file(parent_fd, name, flags, mode)

    def fail_consumption_once(path, *, follow_transfer=True):
        nonlocal failed
        if follow_transfer and path.name == head.name and not failed:
            failed = True
            with monkeypatch.context() as patch:
                patch.setattr(skill_learning_store, "_openat_file", fail_open)
                return inspect(path)
        return inspect(path, follow_transfer=follow_transfer)

    now = 30.0
    monkeypatch.setattr(skill_learning, "time", SimpleNamespace(
        monotonic=lambda: now, time=skill_learning.time.time,
    ))
    monkeypatch.setattr(store, "inspect_request", fail_consumption_once)
    result = service.run_pending(expected_request_path=head)
    assert (result.status, result.code, result.source_errno) == (
        "retry", skill_learning_store.CODE_REQUEST_UNREADABLE, errno.EIO,
    )
    assert head.read_bytes() == before and not store.events()
    opens_before_healthy = head_opens
    assert service.run_pending().request_key == healthy["request_key"]
    assert head_opens == opens_before_healthy and head.read_bytes() == before
    # 运行轮次外的只读查询可以核对原稿。
    assert store.read_request(head)["stage"] == "draft"
    assert head_opens > opens_before_healthy
    opens_before_retry = head_opens
    now += 2
    assert service.run_pending().request_key == request["request_key"]
    assert head_opens > opens_before_retry
    assert len(backend.prompts) == 2 and not store.has_requests()


def test_persistent_read_error_allows_progress_at_slow_polling_cadence(learning_owner, monkeypatch):
    service = _service(learning_owner, _FakeBackend(_output("skip"), _output("skip")))
    store = service.store
    blocked = build_learning_request(_ctx("persistent"), 3)
    first = build_learning_request(_ctx("first"), 3)
    second = build_learning_request(_ctx("second"), 3)
    for request in (blocked, first, second):
        assert store.enqueue(request) == "queued"
    head = store.pending_requests()[0]
    before = head.read_bytes()
    open_file = skill_learning_store._openat_file

    def fail_open(parent_fd, name, flags, mode):
        if name == head.name:
            raise OSError(errno.EIO, "persistent request read failure")
        return open_file(parent_fd, name, flags, mode)

    now = 30.0
    monkeypatch.setattr(skill_learning, "time", SimpleNamespace(
        monotonic=lambda: now, time=skill_learning.time.time,
    ))
    monkeypatch.setattr(skill_learning_store, "_openat_file", fail_open)
    assert service.run_pending().request_key == first["request_key"]
    now += 10
    assert service.run_pending().request_key == second["request_key"]
    now += 10
    result = service.run_pending()
    assert (result.status, result.request_key, result.source_errno) == ("retry", blocked["request_key"], errno.EIO)
    assert head.read_bytes() == before and store.pending_requests() == [head]


@pytest.mark.parametrize("damaged_hot", [False, True])
@pytest.mark.parametrize("damage", ["invalid_json", "draft_digest"])
def test_mixed_same_name_copies_quarantine_only_damage(learning_owner, monkeypatch, damaged_hot, damage):
    backend = _FakeBackend(_output("skip"), _output("skip"))
    service = _service(learning_owner, backend)
    store = service.store
    primary = build_learning_request(_ctx("same-name"), 3)
    neighbor = build_learning_request(_ctx("neighbor"), 3)
    for request in (primary, neighbor):
        assert store.enqueue(request) == "queued"
    hot, _ = store.pending_requests()
    damaged_bytes = b"{"
    if damage == "draft_digest":
        def pause_after_draft(*_args):
            raise KeyboardInterrupt

        with monkeypatch.context() as patch:
            patch.setattr(service, "_finish", pause_after_draft)
            with pytest.raises(KeyboardInterrupt):
                service.run_pending()
        draft = store.read_request(hot)
        assert draft["stage"] == "draft"
        damaged_bytes = json.dumps({
            **draft, "verified_draft_digest": "0" * 64,
        }, ensure_ascii=False).encode()
    original = hot.read_bytes()
    store.overflow_requests_dir.mkdir(exist_ok=True)
    overflow = store.overflow_requests_dir / hot.name
    good, bad = (overflow, hot) if damaged_hot else (hot, overflow)
    good.write_bytes(original)
    bad.write_bytes(damaged_bytes)
    result = service.run_pending()
    assert (result.status, result.request_key) == ("dropped", primary["request_key"])
    assert good.read_bytes() == original and not bad.exists()
    [preserved] = list(store.directory.glob("requests_quarantine/*/*.json"))
    assert preserved.read_bytes() == damaged_bytes
    assert service.run_pending().request_key == primary["request_key"]
    assert service.run_pending().request_key == neighbor["request_key"]
    assert len(backend.prompts) == 2 and not store.has_requests()


def test_queue_isolates_only_same_damaged_file(learning_owner, monkeypatch):
    service = _service(learning_owner, _FakeBackend(_output("skip")))
    store = service.store
    request = build_learning_request(_ctx("replace"), 3)
    assert store.enqueue(request) == "queued"
    [head] = store.pending_requests()
    valid = head.read_bytes()
    head.write_bytes(b"{")
    isolate = store.isolate_damaged_request

    def replace_before_lock(observed):
        replacement = head.with_suffix(".tmp")
        replacement.write_bytes(valid)
        replacement.replace(head)
        return isolate(observed)

    with monkeypatch.context() as patch:
        patch.setattr(store, "isolate_damaged_request", replace_before_lock)
        assert service.run_pending().status == "retry"
    assert head.read_bytes() == valid and not store.events()
    head.write_bytes(b"\xff")
    result = _service(learning_owner, _FakeBackend()).run_pending()
    assert (result.status, result.request_key) == ("dropped", request["request_key"])
    [preserved] = list(store.directory.glob("requests_quarantine/*/*.json"))
    assert preserved.read_bytes() == b"\xff" and not head.exists()
    assert store.inspect_request(head).status == "missing"


@pytest.mark.parametrize("legacy_receipt", [False, True])
def test_publication_quota_resumes_same_candidate_and_operation(learning_owner, monkeypatch, legacy_receipt):
    backend = _FakeBackend(_output())
    service = _service(learning_owner, backend)
    store = service.store
    request = _lesson(learning_owner)
    if legacy_receipt:
        historical = skill_learning_store.SkillLearningEvent(
            "rejected", skill_learning_store.CODE_STORAGE_LIMIT, request_key=request["request_key"],
        )
        store.append_event(historical)
        with store.state_lock():
            store._record_lesson_completion_locked(request, historical.to_record())
    assert store.enqueue(request) == "queued"
    [head] = store.pending_requests()
    original = store.read_request(head)
    real_check = store.check_write
    version_path = store.versions_dir / NAME / "v1.md"
    quota_operations = []

    def limit_version(path, text):
        if path == version_path:
            pending = store.load_publish_intent()
            quota_operations.append(pending["operation_id"])
            raise OwnerQuotaExceeded(OwnerQuotaProjection(30, 42, 32))
        return real_check(path, text)

    monkeypatch.setattr(store, "check_write", limit_version)
    for _ in range(skill_learning_store.MAX_REQUEST_ATTEMPT_COUNT + 1):
        result = service.run_pending()
        assert (result.status, result.code) == ("retry", skill_learning_store.CODE_STORAGE_LIMIT)
        assert store.lesson_completion(request) is None
    saved = store.read_request(head)
    assert saved["attempt_id"] == original["attempt_id"]
    assert saved["stage"] == "draft" and saved["merge_target"] == {"candidates": []}
    assert saved["verified_draft_digest"] == skill_learning_store.learning_draft_digest(saved["draft"])
    assert saved.get("attempts", 0) == original.get("attempts", 0)
    assert store.enqueue(request) == "duplicate"
    assert len(store.events(limit=0)) == int(legacy_receipt)
    installed = store.skill_path(NAME).read_bytes()
    assert not version_path.exists()
    [operation_id] = set(quota_operations)
    assert operation_id == skill_learning_store.learning_attempt_token(saved)

    restarted = _service(learning_owner, backend)
    assert restarted.run_pending().status == "published"
    assert version_path.read_bytes() == installed == store.skill_path(NAME).read_bytes()
    assert store.load_registry().skills[NAME].last_operation_id == operation_id
    assert len(backend.prompts) == 1
    assert store.load_registry().skills[NAME].name == NAME
    assert store.lesson_completion(request)["event"] == "published"
    assert store.enqueue(request) == "consumed" and not store.has_requests()


def test_full_quota_legacy_publication_compacts_queue_before_sidecar(learning_owner, monkeypatch):
    backend = _FakeBackend(_output())
    service = _service(learning_owner, backend)
    store = service.store
    request = _lesson(learning_owner)
    assert store.enqueue(request) == "queued"
    [head] = store.pending_requests()
    version = store.versions_dir / NAME / "v1.md"
    check_write = store.check_write

    def deny_version(path, text):
        if path == version:
            raise OwnerQuotaExceeded(OwnerQuotaProjection(30, 42, 32))
        return check_write(path, text)

    with monkeypatch.context() as patch:
        patch.setattr(store, "check_write", deny_version)
        assert service.run_pending().status == "retry"

    saved = store.read_request(head)
    intent = store.load_publish_intent()
    registry = store.load_registry().to_record()
    legacy_request = json.dumps({**saved, "stage": "publish_ready", "merge_target": None}, indent=2).encode()
    head.write_bytes(legacy_request)
    duplicate = store.overflow_requests_dir / head.name
    duplicate.parent.mkdir(exist_ok=True)
    duplicate.write_bytes(legacy_request)
    store.registry_path.write_text(json.dumps({**registry, "pending_operation": intent}, indent=2))
    store.publish_intent_path.unlink()

    def size(path):
        return path.stat().st_size if path.exists() else 0

    tracked = (head, duplicate, store.registry_path, store.publish_intent_path)
    limit = sum(map(size, tracked))

    def check_exact_capacity(_admission, changes):
        used = sum(map(size, tracked))
        growth = sum((change.final_size or 0) - size(change.path) for change in changes)
        if growth > 0 and used + growth > limit:
            raise OwnerQuotaExceeded(OwnerQuotaProjection(used, used + growth, limit))

    real_write = skill_learning_store.write_text_atomic_beneath

    def interrupt_registry(root, parts, text):
        if parts == ("registry.json",):
            raise KeyboardInterrupt
        return real_write(root, parts, text)

    with monkeypatch.context() as patch:
        patch.setattr(OwnerQuotaAdmission, "check", check_exact_capacity)
        with monkeypatch.context() as interruption:
            interruption.setattr(skill_learning_store, "write_text_atomic_beneath", interrupt_registry)
            with store.state_lock(), pytest.raises(KeyboardInterrupt):
                store.load_registry()
        assert not duplicate.exists()
        assert len(head.read_bytes()) < len(legacy_request)
        assert store.read_request(head) == saved
        assert store.load_publish_intent() == intent
        with store.state_lock():
            assert store.load_registry().pending_operation is None
    assert json.loads(store.registry_path.read_bytes()) == registry
    assert service.run_pending().status == "published"
    assert len(backend.prompts) == 1
