"""一条记录有两道门：记录自己的锁，和它所在库的写权。所有人都先取锁、再要写权，谁也不倒过来。

2026-12-24 压测：领取后台任务的线程先开了这个人的写事务，再去等 claim 的锁；续租的线程正拿着这把锁等写库。
两边互等到三十秒的耐心用完，这个人的库这段时间谁也写不了，公用的线程一个个停在它前面。
"""
import threading
import time

import pytest

from agent_py_agent.agent.conversation import ConversationStore, background_claim
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths

# 正常各写一次只要几毫秒；倒过来取锁时两边要等满三十秒，到这里已经能分清。
_BOTH_DONE_SECONDS = 5.0


@pytest.fixture
def person(tmp_path):
    home = home_paths(tmp_path)
    store = ConversationStore(home.owner_home_dir / "conversations")
    thread = store.threads.create(owner_id="local/main", title="一条会话")
    yield home.owner_home_dir, store, thread
    kept_files.close_connections(home.owner_home_dir, scope="user")


def _side_by_side(*steps):
    errors = []

    def run(step):
        try:
            step()
        except BaseException as error:  # noqa: BLE001 - 线程里的失败要带回断言
            errors.append(error)

    lanes = [threading.Thread(target=run, args=(step,), daemon=True) for step in steps]
    began = time.monotonic()
    for lane in lanes:
        lane.start()
    for lane in lanes:
        lane.join(_BOTH_DONE_SECONDS)
    assert not [lane for lane in lanes if lane.is_alive()], f"两边互等，{time.monotonic() - began:.1f} 秒还没有做完"
    if errors:
        raise errors[0]


# 函数用途: 拿到记录的锁以后先等对方也开始，再写；真实的写者只是没有这么慢。
def _writer_with_the_lock(path, holding, field, value):
    def update(data):
        holding.set()
        time.sleep(0.3)
        return {**data, field: value}

    return lambda: update_json_file_atomic(path, update, require_existing=True)


def test_task_binding_takes_the_conversation_before_the_database(person):
    _root, store, thread = person
    path, holding = store.storage.thread_path(thread.thread_id), threading.Event()

    def bind():
        assert holding.wait(_BOTH_DONE_SECONDS)
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-one", "goal": "干一件事"})

    _side_by_side(_writer_with_the_lock(path, holding, "summary", "别的线程写的"), bind)
    kept = store.threads.require(thread.thread_id)
    assert kept.summary == "别的线程写的"
    assert "task-one" in kept.active_task_ids


def test_background_claim_takes_its_record_before_the_database(person):
    root, store, thread = person
    path, holding = store.storage.background_claim_path(thread.thread_id), threading.Event()
    first = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "earlier", "reason": "test"})
    assert first is not None
    repo, ran, until = RuntimeRepository(kept_files.db_path_for_root(root, "user")), [], time.time() + 600
    dependencies = background_claim.BackgroundClaimDependencies(
        claims=store.claims, claim_scope_id=lambda thread_id, _task: thread_id, child_owns_task=lambda _task: False,
        terminal_task=lambda _kwargs: False, recovery_block=lambda _task: None, source_admission=lambda _source: "",
        retire_source=lambda _kwargs: None, run_once=ran.append, runtime_facts=dict,
        record_policy_failure=lambda _kwargs: None, lease_seconds=60, heartbeat_interval_seconds=30.0,
        recovery_claim_scope=repo.recovery_claim_scope, claim_lane=store.claims.holding,
    )

    def claim():
        assert holding.wait(_BOTH_DONE_SECONDS)
        background_claim.run_claimed(dependencies, {"thread_id": thread.thread_id, "task_id": "later", "reason": "test"})

    _side_by_side(_writer_with_the_lock(path, holding, "expires_at", until), claim)
    kept = store.claims.load(thread.thread_id)
    assert (kept["claim_id"], kept["expires_at"], ran) == (first["claim_id"], until, [])


def test_whoever_owns_the_database_does_not_wait_for_a_record_lock(person):
    root, store, thread = person
    path, holding, busy = store.storage.thread_path(thread.thread_id), threading.Event(), []

    def lock_first():
        try:
            _writer_with_the_lock(path, holding, "title", "先拿锁的")()
        except BlockingIOError as error:
            busy.append(error)

    def database_first():
        assert holding.wait(_BOTH_DONE_SECONDS)
        with kept_files.transaction(root, scope="user"):
            update_json_file_atomic(path, lambda data: {**data, "title": "先开事务的"}, require_existing=True)

    _side_by_side(lock_first, database_first)
    # 先看后写的一方发现记录已变，得到明确的“忙”，不能盖掉别人写好的。
    assert (store.threads.require(thread.thread_id).title, len(busy)) == ("先开事务的", 1)


def test_owning_the_database_counts_only_for_its_own_records(person, tmp_path):
    root, store, thread = person
    path = store.storage.thread_path(thread.thread_id)
    assert not kept_files.owns_write(path)
    with kept_files.transaction(root, scope="user"):
        assert kept_files.owns_write(path)
        assert not kept_files.owns_write(tmp_path / "elsewhere" / "thread.json")
    assert not kept_files.owns_write(path)
