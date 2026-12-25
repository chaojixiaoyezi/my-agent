"""飞书里每问一句，适配器往网关的库里提交几笔、写几页，在这里定下上限；停止命令照样按请求号找得到那条消息。"""

import sqlite3
import struct
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter import delivery
from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    GatewayReplyDeliveryWorker,
    PendingGatewayReply,
)
from agent_py_agent.agent.adapter.ingress import (
    GatewayAdapterDeliveryWorker,
    GatewayIngressAdvance,
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.adapter.ingress_index import settle_index_row
from agent_py_agent.agent.adapter.lifecycle_records import adapter_lifecycle_records
from agent_py_agent.agent.adapter.progress_draft import GatewayProgressBatch
from agent_py_agent.agent.adapter.protocol import provider_message_reference
from agent_py_agent.agent.delivery.progress import ProgressDeliveryReceipt
from agent_py_agent.agent.user_space import kept_files

KEPT_VIEW = False


@pytest.fixture
def gateway(tmp_path):
    root = tmp_path / "gateway"
    root.mkdir()
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(root)
        database = kept_files.db_path_for_root(root, "gateway")
        with closing(sqlite3.connect(database)) as keeper:  # 日志文件一直在，才数得出每笔写了几页
            keeper.execute("SELECT count(*) FROM kept_files").fetchone()
            yield SimpleNamespace(root=root, database=database)
        kept_files.close_connections(root, scope="gateway")


def _written(gateway, work) -> list[int]:
    """这段时间里提交了几笔，每笔往日志里写了几页。"""
    wal = Path(f"{gateway.database}-wal")
    before = wal.stat().st_size
    work()
    raw = wal.read_bytes()
    page, commits, pages = struct.unpack(">I", raw[8:12])[0], [], 0
    for start in range(before, len(raw), 24 + page):
        pages += 1
        if struct.unpack(">I", raw[start + 4:start + 8])[0]:
            commits.append(pages)
            pages = 0
    return commits


class _Line:
    """收消息和发回复的两个工人，接在同一个网关目录上；渠道和网关都是假的。"""

    def __init__(self, root, *, progress=(), shown=lambda text: True):
        self.sent, self.edits, self.waiting, self.shown = [], [], list(progress), shown
        spool = root / "channel-delivery"
        self.replies = GatewayReplyDeliveryWorker(
            GatewayReplyDeliveryStore(spool), poll_response=lambda row: None if self.waiting else "答复",
            deliver_response=lambda row, text: self.sent.append(text) or True,
            poll_progress=self._progress, deliver_progress=self._show)
        self.arrivals = GatewayAdapterDeliveryWorker(
            GatewayIngressStore(spool), reply_worker=self.replies,
            prepare_payload=lambda row: {"goal": row.content},
            submit_payload=lambda row: {"ok": True, "request_id": "request-" + row.provider_message_id},
            advance_submission=lambda row: GatewayIngressAdvance(state="placeholder_ready", progress_handle="card"),
            handoff_reply=self._handoff)

    def _progress(self, row):
        batch = self.waiting.pop(0)
        return batch if isinstance(batch, GatewayProgressBatch) else ([batch], row.progress_cursor + 1)

    def _show(self, row, text):
        self.edits.append(text)
        return self.shown(text)

    def _handoff(self, row):
        self.replies.enqueue(PendingGatewayReply(
            request_id=row.submission["request_id"], channel=row.channel, user_id=row.user_id,
            message_id=row.provider_message_id, conversation_id=row.conversation_id,
            progress_handle=row.progress_handle, created_at=row.created_at))

    def ask(self, name):
        now = time.time()
        self.arrivals.enqueue(build_gateway_ingress_record(
            channel="feishu", user_id="ou_one", conversation_id="room", provider_message_id=name, content="你好",
            metadata={"owner_id": "ou_one", "feishu_chat_type": "p2p"}, timestamp=now, now=now))
        self.arrivals.run_once()  # 收下、交给网关、登记回复；答复已经好了就接着发出去

    def waiting_reply(self):
        row, = self.replies.store.pending()
        return row


def test_one_plain_question_costs_six_commits_and_sixty_pages(gateway):
    line = _Line(gateway.root)
    line.ask("om_0")
    for n in range(1, 4):
        commits = _written(gateway, lambda n=n: line.ask(f"om_{n}"))
        assert len(commits) == 6 and sum(commits) <= 60
    assert line.sent == ["答复"] * 4


def _card(cursor, text):
    return GatewayProgressBatch((text,), cursor, "stream")


def _receipt(_text):
    return ProgressDeliveryReceipt(True, "om_card")


@pytest.mark.parametrize("progress, shown", [
    (["第一段", "第二段", "第三段"], lambda text: True),  # 每段各发一条的渠道
    ([_card(1, "第一段"), _card(2, "第二段"), _card(3, "第三段")], _receipt),  # 改同一张卡片的渠道
], ids=["messages", "card"])
def test_one_visible_piece_of_progress_costs_three_commits(gateway, monkeypatch, progress, shown):
    line = _Line(gateway.root, progress=progress, shown=shown)
    clock = [time.time()]
    monkeypatch.setattr(delivery.time, "time", lambda: clock[0])
    line.ask("om_0")
    for cursor in (2, 3):
        clock[0] += 2  # 两次改卡片至少隔一秒
        commits = _written(gateway, line.replies.run_once)
        row = line.waiting_reply()
        assert len(commits) == 3 and sum(commits) <= 16
        assert (row.progress_cursor, row.claim_owner, row.dispatch) == (cursor, "", {})
    assert len(line.edits) == 3 and line.edits[-1].endswith("第三段")
    assert line.replies.run_once() == 1 and line.sent == ["答复"]


def test_progress_that_shows_nothing_costs_two_commits(gateway):
    line = _Line(gateway.root, progress=[GatewayProgressBatch((), 1, "stream"), GatewayProgressBatch((), 2, "stream")])
    line.ask("om_0")
    assert len(_written(gateway, line.replies.run_once)) == 2
    row = line.waiting_reply()
    assert (row.progress_cursor, row.claim_owner, line.edits) == (2, "", [])


def test_a_stop_finds_the_message_by_the_number_the_gateway_gave_it(gateway):
    line = _Line(gateway.root)
    for name in ("om_1", "om_2"):
        line.ask(name)

    def found(**asked):
        page = adapter_lifecycle_records(gateway.root / "channel-delivery", allowed_owners=None, **asked)
        return [row["request_id"] for row in page["matches"]]

    assert found(request_id="request-om_2") == ["request-om_2"]
    assert found(request_ref=provider_message_reference("request-om_1")) == ["request-om_1"]
    assert found(request_id="request-om_3") == []


def test_a_locator_row_is_only_written_where_it_changed(gateway):
    _Line(gateway.root).ask("om_1")
    with kept_files.read_connection(gateway.root) as db:
        key, *stored = db.execute("SELECT * FROM gw_ingress_entries").fetchone()

    def pages(values):
        def work():
            with kept_files.transaction(gateway.root, durable=False) as conn:
                settle_index_row(conn, "gw_ingress_entries", key, values)
        return _written(gateway, work)

    state, created, due, expires = stored
    assert pages((state, created, due, expires)) == []
    assert pages((state, created, due, expires + 1)) == [2]  # 行本身，和按到期时间排的那条索引
    assert pages(None) != [] and pages(None) == []
    assert pages((state, created, due, expires)) != []
    with kept_files.read_connection(gateway.root) as db:
        assert db.execute("SELECT * FROM gw_ingress_entries").fetchall() == [(key, *stored)]
