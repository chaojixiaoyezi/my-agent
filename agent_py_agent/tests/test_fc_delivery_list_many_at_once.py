"""好多人的结果同一秒一起发出去：送达清单的目录好好的，就不能因为别人正好提交了一笔而说它过期，让这一份结果晚 30 秒才到。"""
import json
import threading

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.adapter.ingress_index import KeptIngressIndex
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False
PEOPLE, EACH = 16, 12


@pytest.fixture
def spool(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(root)
        yield root / "channel-delivery"
        kept_files.close_connections(root, scope="gateway")


def _pending(name: str) -> PendingGatewayReply:
    return PendingGatewayReply(f"host-delivery:{name}", "feishu", "ou_labsynthetic0001", "", conversation_id="",
                               watch_kind="host_delivery", created_at=1.0, progress_draft={"host_payload_sha256": name})


def _listed(spool) -> int:
    with kept_files.read_connection(spool.parent, scope="gateway") as conn:
        return conn.execute("SELECT count(*) FROM ch_delivery_pending").fetchone()[0]


def test_results_of_many_people_in_the_same_second_are_all_accepted(spool):
    GatewayReplyDeliveryStore(spool).put_if_absent(_pending("first"))
    together, refused = threading.Barrier(PEOPLE), []

    def person(number):
        store = GatewayReplyDeliveryStore(spool)
        together.wait()
        for turn in range(EACH):
            try:
                store.put_if_absent(_pending(f"{number}-{turn}"))
            except Exception as exc:
                refused.append(repr(exc))

    people = [threading.Thread(target=person, args=(number,)) for number in range(PEOPLE)]
    for one in people:
        one.start()
    for one in people:
        one.join()
    assert refused == []
    assert _listed(spool) == PEOPLE * EACH + 1


def test_a_new_result_in_the_middle_of_a_rebuild_does_not_fail_anybody(spool, monkeypatch):
    store = GatewayReplyDeliveryStore(spool)
    for number in range(3):
        store.put_if_absent(_pending(str(number)))
    with kept_files.transaction(spool.parent, scope="gateway") as conn:  # 目录真的过期了：改动号对不上，行也不在了
        conn.execute("UPDATE ch_delivery_meta SET value='0' WHERE key='indexed_pending_v2'")
        conn.execute("DELETE FROM ch_delivery_pending")
    pages, arrived = delivery.projection_pages, []

    def pages_with_a_visitor(directory, *, limit):
        for names in pages(directory, limit=limit):
            if not arrived:
                arrived.append(1)
                visitor = threading.Thread(target=_save_without_looking, args=(spool, "visitor"))
                visitor.start()
                visitor.join()
            yield names

    monkeypatch.setattr(delivery, "projection_pages", pages_with_a_visitor)
    record, created = store.put_if_absent(_pending("mine"))
    assert created and record.stable_id == "host-delivery:mine"
    assert arrived == [1]
    assert _listed(spool) == 5


def _save_without_looking(spool, name):
    """别人那一笔：记录和改动号都落了库，和正在重建的这一遍没有商量。"""
    record = _pending(name)
    path = GatewayReplyDeliveryStore(spool)._pending_path(record.stable_id)
    kept_files.write(path, json.dumps(record.to_dict()).encode())


def test_the_arrival_list_is_never_called_stale_while_somebody_writes(spool):
    index = KeptIngressIndex(spool.parent, spool)
    kept_files.active_dir(spool / "ingress" / "records")
    kept_files.active_dir(spool / "ingress" / "quarantine")
    index.ensure_ready(lambda raw, key: "unreadable")
    done, answers = threading.Event(), []

    def writer():
        try:
            for number in range(300):
                with kept_files.transaction(spool.parent, scope="gateway", durable=False) as conn:
                    kept_files.write(spool / "ingress" / "quarantine" / f"{number}.json", b"{}")
                    index._sync_token_in_tx(conn, "gateway_channel_ingress_quarantine")
        finally:
            done.set()

    thread = threading.Thread(target=writer)
    thread.start()
    with kept_files.read_connection(spool.parent, scope="gateway") as conn:
        while not done.is_set():
            answers.append(index.current_coverage(conn))
    thread.join()
    assert answers and all(answers)
