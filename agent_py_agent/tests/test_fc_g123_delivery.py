"""g123: 渠道收发账（ingress / pending / sent）及两个小库（ingress/index、pending）并入 gateway_state.sqlite3 与 runtime.db。"""
from __future__ import annotations

import builtins
import hashlib
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.adapter.delivery import (
    GatewayReplyDeliveryStore,
    PendingGatewayReply,
    _maintain_spool_receipt,
    deliver_host_envelope,
    read_shared_host_discard_summary,
)
from agent_py_agent.agent.adapter.ingress import (
    GatewayIngressStore,
    build_gateway_ingress_record,
)
from agent_py_agent.agent.adapter.ingress_index import INGRESS_PENDING_AUTH, open_retired_sqlite
from agent_py_agent.agent.common.json_io import (
    locked_json_path,
    read_json_object_report,
    write_json_file_atomic_unlocked,
)
from agent_py_agent.agent.delivery import (
    ChannelAdapterRegistry,
    ChannelCapabilities,
    DeliveryContext,
    DeliveryService,
    ReplyEnvelope,
)
from agent_py_agent.agent.io.sqlite_scope import sqlite_connection_scope
from agent_py_agent.agent.observability.message_stage_timeline import (
    delivery_times,
    ingress_times,
)
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.cli import prepare_runtime_db_rollback
from agent_py_agent.cli.local_delivery_status import host_discard_status

_HOST_CAPS = ChannelCapabilities(
    text=True,
    proactive=True,
    reply=True,
    component_receipts=True,
    provider_idempotency=True,
    provider_idempotency_window_seconds=3600,
)


class _FakeFeishuAdapter:
    provider_idempotent_delivery = True
    provider_idempotency_window_seconds = 3600

    def __init__(self) -> None:
        self.sends: list[tuple[str, str]] = []

    def send_message(self, target: str, text: str, **_kwargs) -> bool:
        self.sends.append((target, text))
        return True


def _host_service() -> tuple[DeliveryService, _FakeFeishuAdapter]:
    adapter = _FakeFeishuAdapter()
    registry = ChannelAdapterRegistry()
    registry.register_adapter("feishu", adapter, capabilities=_HOST_CAPS)
    return DeliveryService(registry), adapter


def _all_files_under(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(p for p in directory.rglob("*") if p.is_file() or p.is_symlink())


@pytest.fixture(autouse=True)
def _isolate_writable_process_state():
    with kept_files.writable_process_scope(kept_files.is_writable_process()):
        yield


def test_zero_new_files_zero_sidecars_no_small_dbs_and_dedupe_preserved(tmp_path):
    """① 一句话新增文件 0、.lock 0、两个小库不再出现，入站去重与外发防重不减弱。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    gw = tmp_path / "gateway"
    gw.mkdir(parents=True)
    gw_spool = gw / "channel-delivery"
    user_spool = owner / "data" / "channel-delivery"

    try:
        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope():
            ing_store = GatewayIngressStore(gw_spool)
            rep_store = GatewayReplyDeliveryStore(gw_spool)
            user_store = GatewayReplyDeliveryStore(user_spool)

            # 1) 飞书消息入站、重推去重、冲突隔离、认领与完成
            rec = build_gateway_ingress_record(
                channel="feishu",
                user_id="ou_alice",
                conversation_id="oc_room1",
                provider_message_id="om_msg_001",
                content="你好",
                metadata={"owner_id": "local/main"},
                timestamp=1700000000.5,
                now=1700000001.0,
            )
            saved, created, conflict = ing_store.put_if_absent(rec)
            assert created is True and conflict is False and saved == rec

            # 同一条飞书消息重推：只处理一次
            dup, dup_created, dup_conflict = ing_store.put_if_absent(rec)
            assert dup_created is False and dup_conflict is False and dup == rec

            # 同 ID 不同正文重推：进入隔离，不覆盖原记录
            tampered = build_gateway_ingress_record(
                channel="feishu",
                user_id="ou_alice",
                conversation_id="oc_room1",
                provider_message_id="om_msg_001",
                content="篡改正文",
                metadata={"owner_id": "local/main"},
                timestamp=1700000000.5,
                now=1700000002.0,
            )
            kept_orig, t_created, t_conflict = ing_store.put_if_absent(tampered)
            assert t_created is False and t_conflict is True and kept_orig == rec
            assert len(ing_store.quarantine_records()) == 1

            heads = ing_store.due_lane_heads(1700000005.0, urgent=False, limit=8)
            assert [h.ingress_id for h in heads] == [rec.ingress_id]
            claimed = ing_store.claim(rec, owner="adapter-1", now=1700000005.0, ttl=60.0)
            assert claimed is not None and claimed.claim_epoch == 1
            done = ing_store.commit_claim(
                claimed,
                replace(claimed, state="completed", submission={"request_id": "gwreq-1"}, updated_at=1700000006.0),
                owner="adapter-1",
                epoch=claimed.claim_epoch,
            )
            assert done is not None and done.state == "completed"

            # 2) 网关侧回复待发 -> 认领 -> 送达，且同一条回复不发第二次
            pending = PendingGatewayReply(
                request_id="gwreq-1",
                channel="feishu",
                user_id="ou_alice",
                message_id="om_msg_001",
                conversation_id="oc_room1",
                created_at=1700000006.0,
            )
            p_saved, p_created = rep_store.put_if_absent(pending)
            assert p_created is True and p_saved == pending
            assert [r.request_id for r in rep_store.due(1700000007.0)] == ["gwreq-1"]
            p_claimed = rep_store.claim(pending, owner="reply-1", now=1700000007.0, ttl=60.0)
            assert p_claimed is not None
            assert rep_store.mark_terminal_claimed(
                p_claimed, owner="reply-1", epoch=p_claimed.claim_epoch, disposition="sent"
            )
            assert rep_store.was_sent("gwreq-1") is True
            assert rep_store.pending() == []
            assert rep_store.put_if_absent(pending) == (None, False)

            # 只读时间线与管理生命周期诊断从库中正常读取且零触碰磁盘
            assert ingress_times(gw, {"metadata": {"channel": "feishu", "message_id": "om_msg_001"}}) == {
                "provider_created_at": 1700000000.5,
                "adapter_received_at": 1700000001.0,
            }
            d_times = delivery_times(gw, "gwreq-1")
            assert "delivery_sent_at" in d_times
            from agent_py_agent.agent.adapter.lifecycle_records import adapter_lifecycle_records

            lifecycle_page = adapter_lifecycle_records(
                gw_spool, allowed_owners=frozenset({"local/main"}), request_id="gwreq-1"
            )
            assert lifecycle_page["coverage"]["state"] == "complete"
            assert lifecycle_page["matches"][0]["request_id"] == "gwreq-1"
            assert lifecycle_page["matches"][0]["reply_receipt_summaries"][0]["state"] == "sent"

            # 3) 个人侧宿主投递进本人 runtime.db，同一幂等键不重发
            service, adapter = _host_service()
            ctx = DeliveryContext("feishu", "ou_alice", mode="proactive", idempotency_key="idem-user-1")
            env = ReplyEnvelope("主动提醒")
            r1 = deliver_host_envelope(service, user_store, ctx, env)
            r2 = deliver_host_envelope(service, GatewayReplyDeliveryStore(user_spool), ctx, env)
            assert r1.delivery_status == "sent" and r2.delivery_status == "sent"
            assert len(adapter.sends) == 1

            # 核心断言：两个 spool 目录下 0 个文件、0 个 .lock、两个小库均不存在
            assert _all_files_under(gw_spool) == []
            assert _all_files_under(user_spool) == []
            assert not (gw_spool / "ingress" / "index.sqlite3").exists()
            assert not (gw_spool / "pending.sqlite3").exists()
            assert not (user_spool / "pending.sqlite3").exists()
            assert (gw / "gateway_state.sqlite3").is_file()
            assert (owner / "runtime.db").is_file()

            fake_agent = SimpleNamespace(home_paths=home)
            status = host_discard_status(fake_agent, gw)
            assert status["shared"]["state"] == "not_measured"
    finally:
        kept_files.close_connections()


def test_per_message_python_file_call_budget_under_20(tmp_path, monkeypatch):
    """② 这一组每句话两个进程合计（入站 + 回送 + 个人侧投递）Python 层文件调用 <= 20 次。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    gw = tmp_path / "gateway"
    gw.mkdir(parents=True)
    gw_spool = gw / "channel-delivery"
    user_spool = owner / "data" / "channel-delivery"

    try:
        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope(), sqlite_connection_scope(True):
            ing_store = GatewayIngressStore(gw_spool)
            rep_store = GatewayReplyDeliveryStore(gw_spool)
            user_store = GatewayReplyDeliveryStore(user_spool)
            service, _adapter = _host_service()

            # 预热首轮建表与连接池（模拟常驻网关与常驻飞书适配器进程已启动完成）
            warm_rec = build_gateway_ingress_record(
                channel="feishu",
                user_id="ou_warm",
                conversation_id="oc_warm",
                provider_message_id="om_warm",
                content="warm",
                metadata={"owner_id": "local/main"},
                timestamp=10.0,
                now=10.0,
            )
            ing_store.put_if_absent(warm_rec)
            c_warm = ing_store.claim(warm_rec, owner="w", now=10.0, ttl=60.0)
            assert c_warm is not None
            ing_store.commit_claim(
                c_warm, replace(c_warm, state="completed", updated_at=11.0), owner="w", epoch=c_warm.claim_epoch
            )
            warm_rep = PendingGatewayReply("gwreq-warm", "feishu", "ou_warm", "om_warm", conversation_id="oc_warm")
            rep_store.put_if_absent(warm_rep)
            rep_store.mark_sent(warm_rep)
            deliver_host_envelope(
                service,
                user_store,
                DeliveryContext("feishu", "ou_warm", mode="proactive", idempotency_key="warm-k"),
                ReplyEnvelope("warm"),
            )

            calls: list[str] = []
            real_open = builtins.open
            real_os_open = os.open
            real_stat = os.stat
            real_lstat = os.lstat
            real_scandir = os.scandir
            real_replace = os.replace
            real_unlink = os.unlink
            real_mkdir = os.mkdir

            def wrap(name, fn):
                def wrapped(*a, **kw):
                    calls.append(name)
                    return fn(*a, **kw)
                return wrapped

            with monkeypatch.context() as mp:
                mp.setattr(builtins, "open", wrap("open", real_open))
                mp.setattr(os, "open", wrap("os.open", real_os_open))
                mp.setattr(os, "stat", wrap("stat", real_stat))
                mp.setattr(os, "lstat", wrap("lstat", real_lstat))
                mp.setattr(os, "scandir", wrap("scandir", real_scandir))
                mp.setattr(os, "replace", wrap("replace", real_replace))
                mp.setattr(os, "unlink", wrap("unlink", real_unlink))
                mp.setattr(os, "mkdir", wrap("mkdir", real_mkdir))

                # 完整一句话：适配器入站登记 -> 车道取头 -> 认领提交完成 -> 回复入队 -> 到期领取 -> 送达落账
                msg = build_gateway_ingress_record(
                    channel="feishu",
                    user_id="ou_u1",
                    conversation_id="oc_c1",
                    provider_message_id="om_live_1",
                    content="测试一句话调用次数",
                    metadata={"owner_id": "local/main"},
                    timestamp=100.0,
                    now=100.0,
                )
                ing_store.put_if_absent(msg)
                heads = ing_store.due_lane_heads(101.0, urgent=False, limit=4)
                assert len(heads) == 1
                claimed = ing_store.claim(msg, owner="adapter", now=101.0, ttl=60.0)
                assert claimed is not None
                ing_store.commit_claim(
                    claimed,
                    replace(claimed, state="completed", submission={"request_id": "gwreq-live-1"}, updated_at=102.0),
                    owner="adapter",
                    epoch=claimed.claim_epoch,
                )
                reply = PendingGatewayReply(
                    "gwreq-live-1", "feishu", "ou_u1", "om_live_1", conversation_id="oc_c1", created_at=102.0
                )
                rep_store.put_if_absent(reply)
                due = rep_store.due(103.0)
                assert [r.request_id for r in due] == ["gwreq-live-1"]
                r_claimed = rep_store.claim(reply, owner="reply", now=103.0, ttl=60.0)
                assert r_claimed is not None
                assert rep_store.mark_terminal_claimed(
                    r_claimed, owner="reply", epoch=r_claimed.claim_epoch, disposition="sent"
                )

            assert len(calls) <= 20, f"expected <= 20 Python file calls per question, got {len(calls)}: {calls}"
    finally:
        kept_files.close_connections()


@pytest.mark.parametrize("kill_point", ["before_commit", "after_commit"])
def test_hard_kill_before_and_after_commit_no_loss_no_duplicate(tmp_path, kill_point):
    """③ 提交前后各强杀一次（真实子进程 os._exit），不丢不重，旧数据切换与在途对账完整保留。"""
    gw = tmp_path / "gateway"
    gw.mkdir(parents=True)
    gw_spool = gw / "channel-delivery"

    # 先造一份升级前的旧磁盘文件（含待认证消息与已发回执），验证迁移 + 强杀恢复
    legacy_rec_dir = gw_spool / "ingress" / "records"
    legacy_sent_dir = gw_spool / "sent"
    legacy_rec_dir.mkdir(parents=True)
    legacy_sent_dir.mkdir(parents=True)
    now_ts = time.time()
    legacy_rec = build_gateway_ingress_record(
        channel="feishu",
        user_id="ou_legacy",
        conversation_id="oc_legacy",
        provider_message_id="om_legacy_1",
        content="老入站消息",
        metadata={},
        timestamp=now_ts - 10.0,
        now=now_ts - 5.0,
        state=INGRESS_PENDING_AUTH,
    )
    (legacy_rec_dir / f"{legacy_rec.ingress_id}.json").write_text(
        json.dumps(legacy_rec.to_dict(), ensure_ascii=False), encoding="utf-8"
    )
    legacy_sent_key = hashlib.sha256(b"gwreq-legacy").hexdigest()
    (legacy_sent_dir / f"{legacy_sent_key}.json").write_text(
        json.dumps({"schema_version": 8, "request_id": "gwreq-legacy", "disposition": "sent", "sent_at": 55.0}),
        encoding="utf-8",
    )

    sub_script = """
import os, sys
from pathlib import Path
from agent_py_agent.agent.adapter.ingress import GatewayIngressStore, build_gateway_ingress_record
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore, PendingGatewayReply
from agent_py_agent.agent.user_space import kept_files

gw = Path(sys.argv[1])
mode = sys.argv[2]
kept_files.enable_gateway_on_startup(gw)
ing = GatewayIngressStore(gw / "channel-delivery")
rep = GatewayReplyDeliveryStore(gw / "channel-delivery")
rec = build_gateway_ingress_record(
    channel="feishu", user_id="ou_kill", conversation_id="oc_kill",
    provider_message_id="om_kill_1", content="强杀测试", metadata={"owner_id": "local/main"},
    timestamp=200.0, now=200.0,
)
rep_item = PendingGatewayReply("gwreq-kill-1", "feishu", "ou_kill", "om_kill_1", conversation_id="oc_kill", created_at=200.0)
if mode == "before_commit":
    with kept_files.transaction(gw, scope="gateway", durable=True):
        ing.put_if_absent(rec)
        rep.put_if_absent(rep_item)
        os._exit(99)
else:
    ing.put_if_absent(rec)
    rep.put_if_absent(rep_item)
    rep.mark_sent(rep_item)
    os._exit(99)
"""
    repo_root = Path(__file__).resolve().parents[2]
    proc = subprocess.run([sys.executable, "-c", sub_script, str(gw), kill_point], cwd=repo_root, check=False)
    assert proc.returncode == 99

    try:
        kept_files.enable_gateway_on_startup(gw)
        ing = GatewayIngressStore(gw_spool)
        rep = GatewayReplyDeliveryStore(gw_spool)

        # 旧数据无论在哪一阶段强杀都已完整迁入且旧文件已清空
        assert _all_files_under(gw_spool) == []
        assert rep.was_sent("gwreq-legacy") is True
        auth_pending = ing.pending_auth("feishu", "ou_legacy", limit=10)
        assert [r.ingress_id for r in auth_pending] == [legacy_rec.ingress_id]

        if kill_point == "before_commit":
            assert all(r.provider_message_id != "om_kill_1" for r in ing.records())
            assert rep.was_sent("gwreq-kill-1") is False
            assert rep.pending() == []
        else:
            matched = [r for r in ing.records() if r.provider_message_id == "om_kill_1"]
            assert len(matched) == 1
            assert rep.was_sent("gwreq-kill-1") is True
            assert rep.pending() == []
    finally:
        kept_files.close_connections()


def test_rollback_export_readable_by_1208_without_duplicate_execution_or_send(tmp_path):
    """④ 导回后用 1208 的读法读得到（含 /private/tmp/xh/1208src 实读），入站不重做、回复不重发。"""
    home = ensure_my_agent_home(tmp_path / "home")
    owner = home.owner_home_dir
    gw = tmp_path / "gateway"
    gw.mkdir(parents=True)
    gw_spool = gw / "channel-delivery"
    user_spool = owner / "data" / "channel-delivery"

    try:
        kept_files.enable_gateway_on_startup(gw)
        with kept_files.writable_process_scope():
            ing = GatewayIngressStore(gw_spool)
            rep = GatewayReplyDeliveryStore(gw_spool)
            ustore = GatewayReplyDeliveryStore(user_spool)

            rec = build_gateway_ingress_record(
                channel="feishu",
                user_id="ou_1208",
                conversation_id="oc_1208",
                provider_message_id="om_1208_1",
                content="退回1208验证",
                metadata={"owner_id": "local/main"},
                timestamp=300.0,
                now=301.0,
            )
            ing.put_if_absent(rec)
            in_flight = PendingGatewayReply(
                "gwreq-inflight", "feishu", "ou_1208", "om_1208_1", conversation_id="oc_1208", created_at=302.0
            )
            rep.put_if_absent(in_flight)
            finished = PendingGatewayReply(
                "gwreq-done", "feishu", "ou_1208", "om_1208_0", conversation_id="oc_1208", created_at=290.0
            )
            rep.put_if_absent(finished)
            rep.mark_sent(finished)

            service, _adapter = _host_service()
            deliver_host_envelope(
                service,
                ustore,
                DeliveryContext("feishu", "ou_1208", mode="proactive", idempotency_key="u-1208"),
                ReplyEnvelope("个人已发"),
            )
            assert _all_files_under(gw_spool) == []
            assert _all_files_under(user_spool) == []
        kept_files.close_connections()

        rc = prepare_runtime_db_rollback.main(["--owner-home", str(owner), "--gateway-root", str(gw), "--apply"])
        assert rc == 0

        # 原路径文件均已导回磁盘
        assert (gw_spool / "ingress" / "records" / f"{rec.ingress_id}.json").is_file()
        assert (gw_spool / "pending" / f"{hashlib.sha256(b'gwreq-inflight').hexdigest()}.json").is_file()
        assert (gw_spool / "sent" / f"{hashlib.sha256(b'gwreq-done').hexdigest()}.json").is_file()
        assert (user_spool / "sent" / f"{hashlib.sha256(b'host-delivery:u-1208').hexdigest()}.json").is_file()

        src_1208 = Path("/private/tmp/xh/1208src")
        code_root = src_1208 if (src_1208 / "agent_py_agent").is_dir() else Path(__file__).resolve().parents[2]
        verify_1208 = """
import sys
from pathlib import Path
gw_spool = Path(sys.argv[1])
user_spool = Path(sys.argv[2])
from agent_py_agent.agent.adapter.ingress import GatewayIngressStore, build_gateway_ingress_record
from agent_py_agent.agent.adapter.delivery import GatewayReplyDeliveryStore

# 若跑在当前代码树而非 1208src，关闭可写进程开关以完全模拟旧版纯磁盘读取与索引重建
try:
    from agent_py_agent.agent.user_space import kept_files
    ctx = kept_files.writable_process_scope(False)
    ctx.__enter__()
except ImportError:
    ctx = None

ing = GatewayIngressStore(gw_spool)
assert len(ing.records()) == 1
dup_rec = build_gateway_ingress_record(
    channel="feishu", user_id="ou_1208", conversation_id="oc_1208",
    provider_message_id="om_1208_1", content="退回1208验证",
    metadata={"owner_id": "local/main"}, timestamp=300.0, now=305.0,
)
_, created, conflict = ing.put_if_absent(dup_rec)
assert created is False and conflict is False

rep = GatewayReplyDeliveryStore(gw_spool)
assert rep.was_sent("gwreq-done") is True
rep.maintain_pending()
assert [p.request_id for p in rep.pending()] == ["gwreq-inflight"]

urep = GatewayReplyDeliveryStore(user_spool)
assert urep.was_sent("host-delivery:u-1208") is True
"""
        env = dict(os.environ)
        env["PYTHONPATH"] = str(code_root)
        proc = subprocess.run(
            [sys.executable, "-c", verify_1208, str(gw_spool), str(user_spool)],
            cwd=code_root,
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"1208 reader failed:\nSTDOUT:{proc.stdout}\nSTDERR:{proc.stderr}"
    finally:
        kept_files.close_connections()


def test_two_processes_concurrent_modify_and_db_replacement_detected(tmp_path):
    """⑤ 两个进程同时改同一条（revision 冲突抛 BlockingIOError / claim 互斥）且数据库被替换下一拍即识别。"""
    gw = tmp_path / "gateway"
    gw.mkdir(parents=True)
    gw_spool = gw / "channel-delivery"
    repo_root = Path(__file__).resolve().parents[2]

    try:
        kept_files.enable_gateway_on_startup(gw)
        ing = GatewayIngressStore(gw_spool)
        rec = build_gateway_ingress_record(
            channel="feishu",
            user_id="ou_race",
            conversation_id="oc_race",
            provider_message_id="om_race_1",
            content="并发测试",
            metadata={"owner_id": "local/main"},
            timestamp=400.0,
            now=400.0,
        )
        ing.put_if_absent(rec)
        rec_path = ing._record_path(rec.ingress_id)

        # 1) 进程 A 在 locked_json_path 内读出版本后，进程 B（模拟飞书适配器进程）claim 修改该行，进程 A 再写必抛 BlockingIOError
        with locked_json_path(rec_path):
            snap = read_json_object_report(rec_path).payload
            assert snap["claim_epoch"] == 0

            sub_claim = """
import sys
from pathlib import Path
from agent_py_agent.agent.adapter.ingress import GatewayIngressStore
from agent_py_agent.agent.user_space import kept_files

gw = Path(sys.argv[1])
ing_id = sys.argv[2]
kept_files.enable_gateway_on_startup(gw)
store = GatewayIngressStore(gw / "channel-delivery")
cur = [r for r in store.records() if r.ingress_id == ing_id][0]
claimed = store.claim(cur, owner="proc-b", now=401.0, ttl=60.0)
assert claimed is not None and claimed.claim_epoch == 1
kept_files.close_connections()
"""
            proc = subprocess.run([sys.executable, "-c", sub_claim, str(gw), rec.ingress_id], cwd=repo_root, check=False)
            assert proc.returncode == 0

            with pytest.raises(BlockingIOError):
                write_json_file_atomic_unlocked(rec_path, {**snap, "claim_epoch": 99})

        # 进程 A 基于旧快照 claim 也必须失败（互斥）
        assert ing.claim(rec, owner="proc-a", now=401.5, ttl=60.0) is None

        # 2) 备份并在运行中替换 gateway_state.sqlite3（不同 inode），本进程下一句话立即识别新库
        backup_gw = tmp_path / "backup_gw"
        backup_gw.mkdir(parents=True)
        kept_files.enable_gateway_on_startup(backup_gw)
        backup_ing = GatewayIngressStore(backup_gw / "channel-delivery")
        restored_rec = build_gateway_ingress_record(
            channel="feishu",
            user_id="ou_restored",
            conversation_id="oc_restored",
            provider_message_id="om_restored_1",
            content="备份库里的记录",
            metadata={"owner_id": "local/main"},
            timestamp=500.0,
            now=500.0,
        )
        backup_ing.put_if_absent(restored_rec)
        kept_files.close_connections(backup_gw, scope="gateway")

        db_file = gw / "gateway_state.sqlite3"
        for suffix in ("-wal", "-shm", "-journal"):
            side = Path(str(db_file) + suffix)
            if side.exists():
                side.unlink()
        replacement = db_file.with_name("gateway_state.sqlite3.restored")
        replacement.write_bytes((backup_gw / "gateway_state.sqlite3").read_bytes())
        os.replace(replacement, db_file)

        # 未重启本进程，下一次读取立即看到替换后的新库内容
        ids_now = [r.provider_message_id for r in ing.records()]
        assert ids_now == ["om_restored_1"]
    finally:
        kept_files.close_connections()


def _other_thread(work) -> None:
    worker = threading.Thread(target=work)
    worker.start()
    worker.join()


def test_receipt_changed_while_it_is_being_retired_is_kept(tmp_path, monkeypatch):
    """七天前的回执正要清理时，另一边刚写进新结果：保留新回执。"""
    gw = tmp_path / "gateway"
    gw.mkdir()
    kept_files.enable_gateway_on_startup(gw)
    spool = gw / "channel-delivery"
    name = "a" * 64 + ".json"
    sent = spool / "sent" / name
    old = time.time() - 9 * 86400
    with kept_files.writable_process_scope():
        GatewayReplyDeliveryStore(spool)
        kept_files.write(sent, json.dumps({"request_id": "r1", "sent_at": old}).encode())
        with kept_files.transaction(gw) as conn:
            conn.execute("UPDATE kept_files SET mtime_ns=? WHERE key=?", (int(old * 1e9), name))
        fresh = json.dumps({"request_id": "r1", "sent_at": old, "urgent": "delivered"}).encode()
        real_read = kept_files.read_with_stat

        def read_then_changed(path, **options):
            found = real_read(path, **options)
            _other_thread(lambda: kept_files.write(sent, fresh))
            return found

        monkeypatch.setattr(kept_files, "read_with_stat", read_then_changed)
        assert _maintain_spool_receipt(spool, 1 << 20, name, time.time() - 7 * 86400)[0] == "identity_changed"
        monkeypatch.undo()
        assert kept_files.read(sent) == fresh
        with kept_files.transaction(gw) as conn:
            conn.execute("UPDATE kept_files SET mtime_ns=? WHERE key=?", (int(old * 1e9), name))
        assert _maintain_spool_receipt(spool, 1 << 20, name, time.time() - 7 * 86400)[0] == "deleted"
        assert not kept_files.exists(sent)
    kept_files.close_connections(gw)


def test_expired_inbound_message_and_its_index_go_in_one_pass(tmp_path):
    """七天前处理完的消息：正文和索引同一轮清掉，不留空行占着下一轮。"""
    gw = tmp_path / "gateway"
    gw.mkdir()
    kept_files.enable_gateway_on_startup(gw)
    with kept_files.writable_process_scope():
        store = GatewayIngressStore(gw / "channel-delivery")
        old = time.time() - 9 * 86400
        saved, _created, _conflict = store.put_if_absent(build_gateway_ingress_record(
            channel="feishu", user_id="ou_a", conversation_id="oc_a", provider_message_id="om_1",
            content="hi", metadata={"owner_id": "local/main"}, timestamp=1.0, now=old,
        ))
        assert store.compare_and_swap(saved, replace(saved, state="completed", updated_at=old))

        def left() -> tuple[int, int]:
            with kept_files.transaction(gw) as conn:
                return tuple(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                             for table in ("kept_files", "gw_ingress_entries"))

        assert left() == (1, 1)
        store.prune_terminal_records()
        assert left() == (0, 0)
    kept_files.close_connections(gw)


def test_small_database_already_moved_by_the_other_process_is_not_an_error(tmp_path):
    assert open_retired_sqlite(tmp_path / "gone.sqlite3") is None
