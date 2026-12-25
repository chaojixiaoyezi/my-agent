"""一条记录有两道门：记录自己的锁，和它所在库的写权。所有人都先取锁、再要写权，谁也不倒过来。

2026-12-24 压测：领取后台任务的线程先开了这个人的写事务，再去等 claim 的锁；续租的线程正拿着这把锁等写库。
两边互等到三十秒的耐心用完，这个人的库这段时间谁也写不了，公用的线程一个个停在它前面。
"""
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import asdict
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import ConversationStore, background_claim, runtime
from agent_py_agent.agent.conversation.input_dependencies import InputDependencyAccess
from agent_py_agent.agent.conversation.runtime_wake import consume_runtime_wake
from agent_py_agent.agent.conversation.store_tasks import update_task_link_file
from agent_py_agent.agent.gateway_parts.io import update_json_file_atomic
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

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


# 函数用途: 只认领、不真的跑模型的后台依赖；lane 是任务自己的车道编号，平常的任务没有，是空的。
def _claims_only(root, store, ran, *, lane="", already_done=False):
    repo = RuntimeRepository(kept_files.db_path_for_root(root, "user"))
    return background_claim.BackgroundClaimDependencies(
        claims=store.claims, claim_scope_id=lambda _thread, _task: lane, child_owns_task=lambda _task: False,
        terminal_task=lambda _kwargs: already_done, recovery_block=lambda _task: None, source_admission=lambda _source: "",
        retire_source=lambda _kwargs: None, run_once=ran.append, runtime_facts=dict,
        record_policy_failure=lambda _kwargs: None, lease_seconds=60, heartbeat_interval_seconds=30.0,
        recovery_claim_scope=repo.recovery_claim_scope, claim_lane=store.claims.holding,
    )


def test_background_claim_takes_its_record_before_the_database(person):
    root, store, thread = person
    path, holding = store.storage.background_claim_path(thread.thread_id), threading.Event()
    first = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "earlier", "reason": "test"})
    assert first is not None
    ran, until = [], time.time() + 600
    dependencies = _claims_only(root, store, ran, lane=thread.thread_id)

    def claim():
        assert holding.wait(_BOTH_DONE_SECONDS)
        background_claim.run_claimed(dependencies, {"thread_id": thread.thread_id, "task_id": "later", "reason": "test"})

    _side_by_side(_writer_with_the_lock(path, holding, "expires_at", until), claim)
    kept = store.claims.load(thread.thread_id)
    assert (kept["claim_id"], kept["expires_at"], ran) == (first["claim_id"], until, [])


# 2026-12-25 升级演练：后台任务正要接手一条会话，用户的话同时到了。后台占错了记录（空编号），它的改动插进用户这一边
# “看过、还没写回”的中间，那句话报“库里的版本变了”，用户没有得到回答。线上版大家抢的是同一把锁，后到的排队。
def test_an_ordinary_background_claim_waits_for_whoever_is_changing_the_same_record(person):
    root, store, thread = person
    path, holding = store.storage.background_claim_path(thread.thread_id), threading.Event()
    earlier = store.claims.acquire({"thread_id": thread.thread_id, "task_id": "earlier", "reason": "test"})
    store.claims.finish({"thread_id": thread.thread_id, "claim_id": earlier["claim_id"], "task_id": "earlier",
                         "status": "finished"})
    dependencies = _claims_only(root, store, [], already_done=True)

    def claim():
        assert holding.wait(_BOTH_DONE_SECONDS)
        background_claim.run_claimed(dependencies, {"thread_id": thread.thread_id, "task_id": "later", "reason": "test"})

    _side_by_side(_writer_with_the_lock(path, holding, "reason", "别的线程写的"), claim)
    kept = store.claims.load(thread.thread_id)
    assert (kept["task_id"], kept["previous_claim"]["reason"]) == ("later", "别的线程写的")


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


# 任务关联仍是独立文件，写权管不住它：到期字条在写事务里不碰它，提交、让出写权以后才去等它的锁。
def test_a_due_input_does_not_hold_the_database_while_its_task_is_busy(person):
    root, store, thread = person
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-one", "goal": "等一个输入", "status": "active"})
    repo, owner = RuntimeRepository(kept_files.db_path_for_root(root, "user")), OwnerIdentity("local", "main", "main")
    quota = SimpleNamespace(admission=lambda blocking=True: nullcontext(SimpleNamespace(check=lambda _changes: None)))
    access = InputDependencyAccess(store, owner, quota, None, repo.upsert_wake, runtime_db=repo, owner_home=root)
    access.mutate("card", lambda _row: {
        "schema_version": "task_input.v1", "input_id": "card", "provider": "synthetic", "owner": asdict(owner),
        "scope": {"agent_kind": "main", "run_id": "run-one", "root_task_id": "task-one", "thread_id": thread.thread_id},
        "expires_at": 1.0, "status": "pending", "armed": True, "result_refs": [],
    })
    access.update_refs("task-one", "card")
    row = dict(repo.upsert_wake(root_task_id="task-one", root_thread_id=thread.thread_id, next_due_at=1,
                                kind="task_input_deadline"))
    holding = threading.Event()

    def due():
        assert holding.wait(_BOTH_DONE_SECONDS)
        claim = repo.claim_runtime_wake(dict(repo.read_runtime_wake(row["wake_id"])), now=2.0)
        assert consume_runtime_wake(access, claim, now=2.0, complete=lambda: repo.settle_runtime_wake(claim),
                                    task_link_status=lambda *_: "active")

    def closeout():
        def note(data):
            holding.set()
            time.sleep(0.3)
            store.wakes.raise_signal({"thread_id": thread.thread_id, "root_task_id": "task-one", "reason": "closeout",
                                      "dedupe_key": "closeout"})
            return data

        update_task_link_file(store.storage.task_path("task-one"), note)

    _side_by_side(closeout, due)
    assert sorted(signal.reason for signal in store.wakes.pending()) == ["closeout", "task_input_resolved"]
    assert store.tasks.load("task-one").input_dependency_refs == ()
    assert repo.read_runtime_wake(row["wake_id"]) is None


class _OneAtATimeQuota:
    """和有上限的真配额一样：同一把门不能进两次，拿着它再要一次就永远等自己。"""

    def __init__(self):
        self.gate = threading.Lock()

    @contextmanager
    def admission(self, blocking=True):
        if not self.gate.acquire(blocking=False):
            raise AssertionError("已经拿着配额的门，又去要了一次")
        try:
            yield SimpleNamespace(check=lambda _changes: None)
        finally:
            self.gate.release()


def _two_due_inputs(person, quota, **first):
    root, store, thread = person
    store.tasks.bind({"thread_id": thread.thread_id, "task_id": "task-one", "goal": "等两个输入", "status": "active"})
    repo, owner = RuntimeRepository(kept_files.db_path_for_root(root, "user")), OwnerIdentity("local", "main", "main")
    access = InputDependencyAccess(store, owner, quota, None, repo.upsert_wake, runtime_db=repo, owner_home=root)
    for input_id, extra in (("first", first), ("second", {})):
        access.mutate(input_id, lambda _row, input_id=input_id, extra=extra: {
            "schema_version": "task_input.v1", "input_id": input_id, "provider": "synthetic", "owner": asdict(owner),
            "scope": {"agent_kind": "main", "run_id": "run-one", "root_task_id": "task-one",
                      "thread_id": thread.thread_id},
            "expires_at": 1.0, "status": "pending", "armed": True, "result_refs": [], **extra,
        })
        access.update_refs("task-one", input_id)
    row = dict(repo.upsert_wake(root_task_id="task-one", root_thread_id=thread.thread_id, next_due_at=1,
                                kind="task_input_deadline"))

    def settle(now):
        claim = repo.claim_runtime_wake(dict(repo.read_runtime_wake(row["wake_id"])), now=now)
        return consume_runtime_wake(access, claim, now=now, complete=lambda: repo.settle_runtime_wake(claim),
                                    task_link_status=lambda *_: "active")

    return access, repo, row["wake_id"], settle


# 引用在文件里，通知在库里：第二件碰到锁忙，整笔撤回时，第一件的引用不能已经先删掉，不然再也没人知道它要补通知。
def test_a_batch_that_gives_way_loses_none_of_its_notices(person):
    _root, store, _thread = person
    access, repo, wake_id, settle = _two_due_inputs(person, _OneAtATimeQuota())
    holding, done = threading.Event(), threading.Event()

    def somebody_reads_the_second():
        with locked_json_path(access.path("second")):
            holding.set()
            assert done.wait(_BOTH_DONE_SECONDS)

    reader = threading.Thread(target=somebody_reads_the_second, daemon=True)
    reader.start()
    assert holding.wait(_BOTH_DONE_SECONDS)
    try:
        with pytest.raises(BlockingIOError) as busy:
            settle(now=2.0)
    finally:
        done.set()
        reader.join(_BOTH_DONE_SECONDS)
    assert store.wakes.pending() == []
    assert store.tasks.load("task-one").input_dependency_refs == ("first", "second")
    claim = dict(repo.read_runtime_wake(wake_id))
    runtime._defer_runtime_wake_failure(repo, claim, busy.value, now=2.0)
    assert settle(now=8.0)
    assert sorted(signal.metadata["input_id"] for signal in store.wakes.pending()) == ["first", "second"]
    assert store.tasks.load("task-one").input_dependency_refs == ()
    assert repo.read_runtime_wake(wake_id) is None


# 有磁盘上限的人：到期处理已经拿着配额的门，作废的凭据卡收口时自己也要这道门，放在提交、放门之后做。
def test_a_cancelled_credential_card_does_not_wait_for_its_own_quota(person, monkeypatch):
    _root, store, _thread = person
    access, repo, wake_id, settle = _two_due_inputs(person, _OneAtATimeQuota(), expires_at=time.time() + 3600)
    card = {"credential_ref": "cred_" + "0" * 32, "input_id": "first", "scope": access.read("first")["scope"]}
    monkeypatch.setattr(InputDependencyAccess, "_recover_pending_credential_row",
                        lambda _self, row, _now: ("retire", card, None) if row["input_id"] == "first" else None)
    assert settle(now=2.0)
    assert (access.read("first")["status"], access.read("first")["resolution_delivery"]) == ("cancelled", "retire")
    assert [signal.metadata["input_id"] for signal in store.wakes.pending()] == ["second"]
    assert store.tasks.load("task-one").input_dependency_refs == ()
    assert repo.read_runtime_wake(wake_id) is None


def test_owning_the_database_counts_only_for_its_own_records(person, tmp_path):
    root, store, thread = person
    path = store.storage.thread_path(thread.thread_id)
    assert not kept_files.owns_write(path)
    with kept_files.transaction(root, scope="user"):
        assert kept_files.owns_write(path)
        assert not kept_files.owns_write(tmp_path / "elsewhere" / "thread.json")
    assert not kept_files.owns_write(path)
