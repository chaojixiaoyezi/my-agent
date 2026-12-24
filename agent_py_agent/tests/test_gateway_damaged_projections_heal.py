"""网关自己的投影库写坏后，请求目录仍是正本：坏库留存、下一次打开就重建，不能让所有用户一直得不到回答。"""
import random
import sqlite3
from dataclasses import asdict

import pytest

from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.gateway_parts import (
    inbox_fairness,
    queue_service,
    recovery_pending_index,
    request_ready_index,
)
from agent_py_agent.agent.gateway_parts.io import write_gateway_request
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_owner_binding import REQUEST_OWNER_KEY
from agent_py_agent.agent.io.sqlite_pool import discard_budgeted_writer
from agent_py_agent.agent.runtime_db.recovery_guard import (
    request_runtime_db_recovery,
    runtime_db_recovery_pending,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity

DAMAGE = pytest.mark.parametrize("damage", [
    lambda content: content[: len(content) // 2],
    lambda content: content[:100] + random.Random(2).randbytes(3996) + content[4096:],
    lambda content: random.Random(1).randbytes(len(content)),
], ids=["cut_in_half", "schema_page", "random_bytes"])


@pytest.fixture(autouse=True)
def _legacy_projection_layout():
    with kept_files.writable_process_scope(False):
        yield


@pytest.fixture
def paths(tmp_path):
    paths = gateway_paths_from_root(tmp_path / "gateway", inbox_policy=inbox_fairness.GatewayInboxPolicy(9, 9, 0, 0))
    queue_service.ensure_gateway_folders(paths)
    return paths


def _ask(paths, request_id, owner):
    return write_gateway_request(paths, {"id": request_id, "kind": "ask", "channel": owner.provider, "user_id": owner.owner_id,
                                         REQUEST_OWNER_KEY: asdict(owner), "prompt": "合成请求"})


def _break(path, damage):
    """上一代进程已退出：连接都关了，WAL 已并回主库，留下的主库写坏了。"""
    discard_budgeted_writer(path)
    with sqlite3.connect(path) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    conn.close()
    content = damage(path.read_bytes())
    path.write_bytes(content)
    return content


def _assert_kept(path, content, log):
    kept = [file for file in path.parent.glob(path.name + ".damaged-*") if not file.name.endswith(("-wal", "-shm", "-journal"))]
    assert [file.read_bytes() for file in kept] == [content]
    assert f"GATEWAY_PROJECTION_SET_ASIDE path={path} kept_as={kept[0].name}" in log


@DAMAGE
def test_waiting_questions_of_all_users_are_found_again(paths, caplog, damage):
    waiting = {_ask(paths, "ask-main", OwnerIdentity.local_main()), _ask(paths, "ask-feishu", OwnerIdentity.provider_user("feishu", "ou_a"))}
    index = paths.root / "request-ready.sqlite3"
    content = _break(index, damage)

    with pytest.raises(sqlite3.DatabaseError):
        request_ready_index.reconcile_ready_slice(paths.inbox)
    for _ in range(20):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break

    found = request_ready_index.select_ready_requests(paths.inbox)
    assert {path for path, _ in found.candidates} == waiting
    _assert_kept(index, content, caplog.text)


@DAMAGE
def test_new_questions_are_accepted_again(paths, caplog, damage):
    _ask(paths, "ask-1", OwnerIdentity.local_main())
    ledger = inbox_fairness._ledger(paths)
    content = _break(ledger, damage)

    with pytest.raises(inbox_fairness.GatewayInboxRefused, match="GATEWAY_INBOX_ADMISSION_UNAVAILABLE"):
        _ask(paths, "ask-2", OwnerIdentity.provider_user("feishu", "ou_a"))

    assert _ask(paths, "ask-2", OwnerIdentity.provider_user("feishu", "ou_a")).is_file()
    _assert_kept(ledger, content, caplog.text)


def test_waiting_questions_are_found_again_after_a_conflict_left_by_an_earlier_process(paths, caplog):
    waiting = _ask(paths, "ask-main", OwnerIdentity.local_main())
    index = paths.root / "request-ready.sqlite3"
    content = _break(index, lambda content: content)
    request_runtime_db_recovery(index, reason="connection_generation_conflict")

    # 启动后第一个碰到它的是读口：这一次拒绝并收尾，之后照常重建。
    with pytest.raises(OSError):
        request_ready_index.reconcile_ready_slice(paths.inbox)
    for _ in range(20):
        if not request_ready_index.reconcile_ready_slice(paths.inbox):
            break

    assert [path for path, _ in request_ready_index.select_ready_requests(paths.inbox).candidates] == [waiting]
    _assert_kept(index, content, caplog.text)


def test_healthy_index_is_not_touched_after_a_false_alarm_of_a_reader(paths, monkeypatch):
    _ask(paths, "ask-main", OwnerIdentity.local_main())
    index = paths.root / "request-ready.sqlite3"

    def false_alarm(*_args, **_kwargs):
        error = sqlite3.DatabaseError("database disk image is malformed")
        error.sqlite_errorcode = sqlite3.SQLITE_CORRUPT
        raise error

    monkeypatch.setattr(recovery_pending_index, "readonly_sqlite_connection", false_alarm)
    with pytest.raises(sqlite3.DatabaseError):
        request_ready_index.select_ready_requests(paths.inbox)
    monkeypatch.undo()

    assert not list(index.parent.glob(index.name + ".damaged-*"))
    assert [path.stem for path, _ in request_ready_index.select_ready_requests(paths.inbox).candidates] == ["ask-main"]


@DAMAGE
def test_recovery_bookkeeping_starts_again(paths, caplog, damage):
    index = RecoveryPendingIndex(paths.root)
    index.begin("receipt", "ask-1")
    content = _break(index.path, damage)

    with pytest.raises(sqlite3.DatabaseError):
        RecoveryPendingIndex(paths.root).begin("receipt", "ask-2")

    RecoveryPendingIndex(paths.root).begin("receipt", "ask-2")
    assert [key for key, _ in RecoveryPendingIndex(paths.root).page("receipt")] == ["ask-2"]
    _assert_kept(index.path, content, caplog.text)


def test_running_delivery_finds_every_reply_again_after_a_conflict(tmp_path):
    store = GatewayReplyDeliveryStore(tmp_path / "channel-delivery")
    before, during, after = (PendingGatewayReply(name, "feishu", "ou_a", name) for name in ("before", "during", "after"))
    store.put_if_absent(before)
    request_runtime_db_recovery(tmp_path / "channel-delivery" / "pending.sqlite3", reason="connection_generation_conflict")

    with pytest.raises(sqlite3.DatabaseError):
        store.put_if_absent(during)
    store.put_if_absent(after)
    for _ in range(3):
        store.maintain_pending()

    assert {reply.request_id for reply in store.pending()} == {"before", "after"}


def test_inbox_ledger_is_checked_again_after_a_conflict(paths):
    _ask(paths, "ask-1", OwnerIdentity.local_main())
    ledger = inbox_fairness._ledger(paths)
    request_runtime_db_recovery(ledger, reason="connection_generation_conflict")

    assert inbox_fairness.reconcile_gateway_inbox(paths, limit=8, slice_ms=50) is None
    assert not runtime_db_recovery_pending(ledger)

    assert _ask(paths, "ask-2", OwnerIdentity.provider_user("feishu", "ou_a")).is_file()
    assert inbox_fairness.reconcile_gateway_inbox(paths, limit=8, slice_ms=50) > 0
