"""真实 catalog/线程提交串行新增订阅义务和闲置退役。"""
import json
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from threading import Event
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.conversation import ConversationStore, business_bindings, business_spaces
from agent_py_agent.agent.conversation.background_agents import BackgroundAgentService
from agent_py_agent.agent.conversation.background_team_lifecycle import (
    background_identity,
    background_identity_admission_held,
    retire_idle_background_identity,
)
from agent_py_agent.agent.conversation.business_access import BusinessActor, BusinessError
from agent_py_agent.agent.conversation.host_actor import HostChannelActor
from agent_py_agent.agent.conversation.managed_subscriptions import ManagedSubscriptionService
from agent_py_agent.agent.gateway_parts.business_host_ports import (
    build_default_business_space_reference_resolver,
)
from agent_py_agent.tests.test_mega_background_lifecycle_controls import ready_index


@pytest.fixture
def catalog_host(tmp_path, monkeypatch):
    from agent_py_agent.agent.settings import model_profiles, thread_model_selection

    store = ConversationStore(tmp_path / "conversations")
    source = store.threads.create(owner_id="owner", canonical_user_id="local-agent", cwd=str(tmp_path))
    home = SimpleNamespace(owner_id="owner", owner_home_dir=tmp_path, owner_kind="main", owner_provider="local",
                           owner_scheduler_dir=tmp_path / "scheduler")
    config = SimpleNamespace(background_agent_idle_retire_hours=48, max_background_agents=2,
                             business_spaces_enabled=True)
    host = SimpleNamespace(conversation_store=store, home_paths=home, config=config,
                           idle_subagent_workspace=tmp_path / "subagents")
    monkeypatch.setattr(thread_model_selection, "default_model_profile_id", lambda host: "model-A")
    monkeypatch.setattr(model_profiles, "selected_model_config", lambda *args, **kwargs: SimpleNamespace(model_name="fake"))
    monkeypatch.setattr(thread_model_selection, "selected_model_config", model_profiles.selected_model_config)
    catalog = business_spaces.BusinessSpaceService(
        tmp_path, owner_id="owner", enabled=True, conversation_store=store,
        reference_resolver=build_default_business_space_reference_resolver(host),
    )
    host.business_spaces_catalog = catalog
    actor = BusinessActor("owner", "subject", catalog, lambda action, scope: True)
    space = catalog.create({"name": "real scope"}, actor=actor, idempotency_key="create-space")["space_id"]
    host_actor = HostChannelActor("owner", source.thread_id, "entry", "local", "local", "user")
    worker = BackgroundAgentService(host).create({"name": "worker", "space_id": space}, actor=host_actor,
                                                  idempotency_key="create-worker")["agent"]["agent_id"]
    ready_index(store)
    subscriptions = ManagedSubscriptionService(catalog, source_resolver=lambda ref, actor: {
        "source_ref": ref, "owner_id": "owner", "connection_state": "connected",
    })
    return host, catalog, subscriptions, actor, space, worker


def _second_controller(host, space, worker):
    first = background_identity(host.conversation_store.threads.require(worker))
    host_actor = HostChannelActor("owner", first.managed_by_thread_id, "entry", "local", "local", "user")
    return BackgroundAgentService(host).create({"name": "previous controller", "space_id": space}, actor=host_actor,
                                                idempotency_key="second-controller")["agent"]["agent_id"]


def _scenario(case, operation):
    host, catalog, subscriptions, actor, space, worker = case
    controller = {"mode": "agent", "agent_id": worker}
    original = _second_controller(host, space, worker) if operation == "redirect" else worker
    binding = catalog.call("interfaces.bind", {
        "surface_ref": "cli", "name": "test interface", "space_ids": [space], "default_space_id": space,
        "controller": {"mode": "agent", "agent_id": original},
    }, actor=actor, idempotency_key="bind-interface")["binding_id"]

    def create():
        return subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": binding},
                                     actor=actor, idempotency_key="create-subscription")

    if operation == "create":
        return binding, create
    created = create()["subscription"]["subscription_id"]
    if operation == "redirect":
        return binding, lambda: catalog.call("interfaces.update", {"binding_id": binding, "controller": controller},
            actor=actor, expected_revision=0, idempotency_key="redirect-binding")
    subscriptions.execute("subscriptions.pause", {"subscription_id": created}, actor=actor,
                          expected_revision=0, idempotency_key="pause-subscription")
    return binding, lambda: subscriptions.execute("subscriptions.resume", {"subscription_id": created}, actor=actor,
                                                   expected_revision=1, idempotency_key="resume-subscription")


@pytest.mark.parametrize("operation", ["create", "resume", "redirect"])
def test_obligation_writer_holds_identity_until_catalog_journal_is_committed(catalog_host, monkeypatch, operation):
    host, catalog, _, _, _, worker = catalog_host
    _, write = _scenario(catalog_host, operation)
    in_journal, release = Event(), Event()
    original = business_spaces.write_bytes_atomic_beneath
    journal = business_spaces.ReceiptRows(catalog).journal

    def hold(root, path, payload, *args, **kwargs):
        if path == journal:
            assert background_identity_admission_held(host.conversation_store, worker)
            in_journal.set()
            assert release.wait(5)
        return original(root, path, payload, *args, **kwargs)

    monkeypatch.setattr(business_spaces, "write_bytes_atomic_beneath", hold)
    now = time.time() + 49 * 3600
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(write)
        try:
            assert in_journal.wait(5)
            assert not retire_idle_background_identity(host, worker, now=now)
        finally:
            release.set()
        assert future.result(timeout=5) == write()
    assert background_identity(host.conversation_store.threads.require(worker)).identity_state == "available"
    assert not retire_idle_background_identity(host, worker, now=now)


@pytest.mark.parametrize("operation", ["create", "resume", "redirect"])
def test_idle_retirement_winner_rejects_new_catalog_obligation(catalog_host, monkeypatch, operation):
    host, catalog, _, _, _, worker = catalog_host
    _, write = _scenario(catalog_host, operation)
    baseline = catalog._read()
    store = host.conversation_store
    before_cas, release, gate_attempt = Event(), Event(), Event()
    update = store.threads.update_atomic
    transition = business_bindings.background_identity_transition

    def hold(thread_id, fn, **kwargs):
        assert thread_id == worker
        before_cas.set()
        assert release.wait(5)
        return update(thread_id, fn, **kwargs)

    @contextmanager
    def observe(current, thread_id):
        gate_attempt.set()
        with transition(current, thread_id):
            yield

    monkeypatch.setattr(store.threads, "update_atomic", hold)
    monkeypatch.setattr(business_bindings, "background_identity_transition", observe)
    with ThreadPoolExecutor(2) as pool:
        retire = pool.submit(retire_idle_background_identity, host, worker, now=time.time() + 49 * 3600)
        try:
            assert before_cas.wait(5)
            future = pool.submit(write)
            assert gate_attempt.wait(5)
            assert not future.done()
        finally:
            release.set()
        assert retire.result(timeout=5)
        with pytest.raises(BusinessError, match="AGENT_NOT_AVAILABLE|REFERENCE_NOT_FOUND") as error:
            future.result(timeout=5)
    assert error.value.effect_outcome == "not_started"
    assert catalog._read() == baseline


def test_catalog_target_change_rechecks_new_identity_and_never_publishes_to_retired(catalog_host, monkeypatch):
    host, catalog, _, actor, space, first = catalog_host
    second = _second_controller(host, space, first)
    binding, write = _scenario(catalog_host, "create")
    original = business_bindings.background_identity_transition
    observing_first, release = Event(), Event()
    attempts = []

    @contextmanager
    def hold_first(store, thread_id):
        attempts.append(thread_id)
        if thread_id == first:
            observing_first.set()
            assert release.wait(5)
        with original(store, thread_id):
            yield

    monkeypatch.setattr(business_bindings, "background_identity_transition", hold_first)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(write)
        try:
            assert observing_first.wait(5)
            catalog.call("interfaces.update", {"binding_id": binding, "controller": {"mode": "agent", "agent_id": second}},
                         actor=actor, expected_revision=0, idempotency_key="retarget-before-subscribe")
            assert retire_idle_background_identity(host, second, now=time.time() + 49 * 3600)
            state = catalog._read()
        finally:
            release.set()
        with pytest.raises(BusinessError, match="AGENT_NOT_AVAILABLE"):
            future.result(timeout=5)
    assert attempts == [first, second]
    assert catalog._read() == state


def test_pausing_opens_retirement_and_committed_create_receipt_still_replays(catalog_host):
    host, _, subscriptions, actor, _, worker = catalog_host
    _, write = _scenario(catalog_host, "create")
    receipt = write()
    subscriptions.execute("subscriptions.pause", {"subscription_id": receipt["subscription"]["subscription_id"]},
                          actor=actor, expected_revision=0, idempotency_key="pause-committed")
    assert retire_idle_background_identity(host, worker, now=time.time() + 49 * 3600)
    assert write() == receipt


def test_managed_alias_persists_exact_background_reference_without_changing_label(catalog_host):
    host, catalog, subscriptions, actor, space, worker = catalog_host
    thread = host.conversation_store.threads.require(worker)
    label = thread.title
    binding = catalog.call("interfaces.bind", {
        "surface_ref": "cli", "name": "alias surface", "space_ids": [space], "default_space_id": space,
        "controller": {"mode": "agent", "agent_id": label},
    }, actor=actor, idempotency_key="bind-alias")
    binding_id = binding["binding_id"]
    assert binding["binding"]["controller"]["agent_id"] == label
    assert catalog._read()["bindings"][binding_id]["controller_thread_id"] == worker
    subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": binding_id},
                          actor=actor, idempotency_key="alias-subscription")
    assert not retire_idle_background_identity(host, worker, now=time.time() + 49 * 3600)


def test_legacy_alias_new_obligation_uses_one_bounded_page_and_canonical_lock(catalog_host, monkeypatch):
    from agent_py_agent.agent.gateway_parts import business_host_ports

    host, catalog, subscriptions, actor, space, worker = catalog_host
    label = host.conversation_store.threads.require(worker).title
    binding = catalog.call("interfaces.bind", {
        "surface_ref": "cli", "name": "legacy alias", "space_ids": [space], "default_space_id": space,
        "controller": {"mode": "agent", "agent_id": label},
    }, actor=actor, idempotency_key="bind-legacy-alias")["binding_id"]
    legacy = catalog._read()
    legacy["bindings"][binding].pop("controller_thread_id")
    business_spaces.write_bytes_atomic_beneath(catalog.owner_root, catalog.state_parts, json.dumps(legacy).encode())
    page = business_host_ports._thread_reference_page
    pages = []
    original = business_spaces.write_bytes_atomic_beneath
    journal = business_spaces.ReceiptRows(catalog).journal

    def count(*args, **kwargs):
        pages.append(kwargs)
        return page(*args, **kwargs)

    def inspect(root, path, payload, *args, **kwargs):
        if path == journal:
            assert background_identity_admission_held(host.conversation_store, worker)
        return original(root, path, payload, *args, **kwargs)

    monkeypatch.setattr(business_host_ports, "_thread_reference_page", count)
    monkeypatch.setattr(business_spaces, "write_bytes_atomic_beneath", inspect)
    subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": binding},
                          actor=actor, idempotency_key="legacy-alias-subscription")
    assert pages == [{"limit": 100, "cursor": None}]


def test_managed_source_cannot_activate_through_catalog_without_canonical_store(catalog_host):
    host, catalog, _, original_actor, space, worker = catalog_host
    binding, _ = _scenario(catalog_host, "create")
    detached = business_spaces.BusinessSpaceService(catalog.owner_root, owner_id=catalog.owner_id, enabled=True)
    actor = BusinessActor(catalog.owner_id, original_actor.subject_id, detached, lambda action, scope: True)
    subscriptions = ManagedSubscriptionService(detached, source_resolver=lambda ref, actor: {
        "source_ref": ref, "owner_id": "owner", "connection_state": "connected",
    })
    baseline = catalog._read()
    with pytest.raises(BusinessError, match="HOST_NOT_READY"):
        subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": binding},
                              actor=actor, idempotency_key="detached-managed")
    assert catalog._read() == baseline
    assert retire_idle_background_identity(host, worker, now=time.time() + 49 * 3600)


def test_unresolved_legacy_alias_on_partial_page_never_publishes(catalog_host, monkeypatch):
    from agent_py_agent.agent.gateway_parts import business_host_ports

    host, catalog, subscriptions, actor, space, worker = catalog_host
    label = host.conversation_store.threads.require(worker).title
    binding = catalog.call("interfaces.bind", {
        "surface_ref": "cli", "name": "legacy alias", "space_ids": [space], "default_space_id": space,
        "controller": {"mode": "agent", "agent_id": label},
    }, actor=actor, idempotency_key="bind-partial-alias")["binding_id"]
    legacy = catalog._read()
    legacy["bindings"][binding].pop("controller_thread_id")
    business_spaces.write_bytes_atomic_beneath(catalog.owner_root, catalog.state_parts, json.dumps(legacy).encode())
    pages = []

    def incomplete(_store, *, limit, cursor):
        pages.append((limit, cursor))
        return [], "further", 100

    monkeypatch.setattr(business_host_ports, "_thread_reference_page", incomplete)
    with pytest.raises(BusinessError, match="HOST_NOT_READY") as error:
        subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": binding},
                              actor=actor, idempotency_key="partial-alias-subscription")
    assert error.value.details["reason"] == "BACKGROUND_CONTROLLER_ALIAS_UNRESOLVED"
    assert catalog._read() == legacy
    assert pages == [(100, None)]


def test_unbound_ordinary_subscription_never_opens_background_admission(catalog_host, monkeypatch):
    _, catalog, subscriptions, actor, space, _ = catalog_host
    monkeypatch.setattr(business_bindings, "background_identity_transition",
                        lambda *args: pytest.fail("unbound source has no background controller"))
    receipt = subscriptions.execute("subscriptions.create", {"space_id": space, "source_ref": "ordinary-source"},
                                    actor=actor, idempotency_key="ordinary-subscription")
    identifier = receipt["subscription"]["subscription_id"]
    result = subscriptions.execute("subscriptions.pause", {"subscription_id": identifier}, actor=actor,
                                   expected_revision=0, idempotency_key="ordinary-subscription-pause")
    assert result["state"] == "paused"
    assert catalog._read()["subscriptions"][identifier]["source_ref"] == "ordinary-source"
