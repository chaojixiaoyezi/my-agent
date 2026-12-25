"""S5-1c: scoped-owner capability closeout routing, parked retries and projection catch-up."""
from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from uuid import uuid4

import pytest

from agent_py_agent.agent.backends import http as backends_http
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.gateway_parts import recovery, request_worker
from agent_py_agent.agent.gateway_parts.io import (
    read_json_file,
    write_json_file,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths, gateway_paths_from_root
from agent_py_agent.agent.gateway_parts.queue_service import ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.recovery import repair_gateway_terminal_projections
from agent_py_agent.agent.gateway_parts.recovery_pending_index import RecoveryPendingIndex
from agent_py_agent.agent.gateway_parts.request_client import GatewayAskParams, submit_gateway_ask
from agent_py_agent.agent.gateway_parts.request_worker import _process_gateway_requests
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import execute_model_profile_operation
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import gateway_loops
from agent_py_agent.cli.gateway_loop_backoff import LoopErrorBackoff
from agent_py_agent.tests.kept_helpers import drop_kept, kept_bytes, kept_exists, kept_paths
from agent_py_agent.tests.test_session_task_real_chain import ScriptedWire

_SCOPED_USER = "s51c-user"
_SCOPED_OWNER = f"providers/web/users/{_SCOPED_USER}"


# LLM: 真实单进程宿主 + 按用户隔离 owner；脚本化假模型，不接外部服务。
# 函数用途: 组一个开启按用户隔离的真实网关宿主及其目录。
def _gateway(tmp_path, monkeypatch, *, scoped=True):
    agent = SimpleAgent(AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo",
                                    stream_enabled=False, gateway_per_user_owner_scoping=scoped),
                        tmp_path / "workspace")
    profile = str(uuid4())
    assert execute_model_profile_operation(agent, "add", {"profile_id": profile, "profile": {
        "model_backend": "openai_compatible", "model_name": "s51c-stub",
        "api_base": "http://127.0.0.1:9/v1", "api_key": "synthetic-test-credential",
    }})["ok"]
    assert execute_model_profile_operation(agent, "set_initial", {"profile_id": profile})["ok"]
    monkeypatch.setattr(backends_http, "post_json", ScriptedWire())
    paths = gateway_paths(agent)
    ensure_gateway_folders(paths)
    return agent, paths


# LLM: 请求走真实提交与真实 worker；只在这一回合的收口窗口注入一次普通 IO 失败，复现负载下“终态已提交、能力收口未确认”。
#   fail="snapshot"：边界已冻结（children={}），快照还原两次失败（生产 19 条中的 1 条）；
#   fail="boundary"：库存读不到，边界为 None（生产 19 条中的 18 条）。
# 函数用途: 跑完一个 web 渠道用户请求，返回请求编号。
def _finish_request(agent, paths, monkeypatch, *, fail=None, user=_SCOPED_USER, session="s51c"):
    from agent_py_agent.agent.conversation import agent_activity

    # 文件队列只在带会话编号时沿用调用方通道；web 通道 + 用户编号即按用户隔离的 owner。
    request_id, _, _ = submit_gateway_ask(paths, params=GatewayAskParams(
        prompt="hello", save=False, chat_session_id=session, channel="web", channel_user_id=user,
        canonical_user_id=user))
    with monkeypatch.context() as patch:
        if fail == "boundary":
            def unavailable(*_args, **_kwargs):
                raise OSError("capability inventory temporarily unreadable")

            patch.setattr(agent_activity, "parent_capability_request_boundary", unavailable)
        elif fail == "snapshot":
            from agent_py_agent.agent.subagents.models import (
                CapabilityRequest,
                FailureType,
                TaskStatus,
            )

            original_boundary = agent_activity.parent_capability_request_boundary
            seeded = False

            def boundary_with_open_child(scoped_agent, parent_task_id, owner_id, **kwargs):
                nonlocal seeded
                if not seeded:
                    seeded = True
                    manager = scoped_agent.subagents
                    child = manager.create_run(
                        goal="s51c child",
                        thought="pending capability",
                        plan=["wait"],
                        role="worker",
                    )
                    child.owner = owner_id
                    child.parent_id = parent_task_id
                    child.root_id = parent_task_id
                    child.depth = 1
                    child.status = TaskStatus.BLOCKED.value
                    child.failure_type = FailureType.CAPABILITY_REQUEST.value
                    child.runner_active_attempt_id = ""
                    child.capability_requests = [
                        CapabilityRequest(
                            id="cap-s51c",
                            from_run_id=child.id,
                            problem="need tool",
                            needed_capability="tool",
                        )
                    ]
                    manager.save(child)
                return original_boundary(scoped_agent, parent_task_id, owner_id, **kwargs)

            def unavailable(*_args, **_kwargs):
                raise OSError("capability inventory temporarily unreadable")

            patch.setattr(agent_activity, "parent_capability_request_boundary", boundary_with_open_child)
            patch.setattr(agent_activity, "parent_capability_request_snapshot", unavailable)
        assert _process_gateway_requests(agent, paths, worker_id="s51c") == 1
    assert kept_exists(paths.terminal / f"{request_id}.json")
    return request_id


# LLM: 包一层真实 _recover_committed_terminal_processing，只记请求编号，不改结算行为。
# 函数用途: 记录每次对已提交终态的恢复重结算。
def _count_settles(monkeypatch):
    calls = []
    original = recovery._recover_committed_terminal_processing

    # LLM: 原样转调真实重结算，只追加请求编号。
    # 函数用途: 计数重结算调用。
    def counting(paths, request_path, request_id, **kwargs):
        calls.append(request_id)
        return original(paths, request_path, request_id, **kwargs)

    monkeypatch.setattr(recovery, "_recover_committed_terminal_processing", counting)
    return calls


# LLM: 只统计 read_only=False 的写入式收口，只读确认不计；参数原样转发给真实实现。
# 函数用途: 记录能力收口对孩子元数据的写入式调用（read_only=False）。
def _count_reconcile_writes(monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity

    writes = []
    original = agent_activity.reconcile_parent_capability_requests

    # LLM: 写入式调用记下父任务编号后原样转调。
    # 函数用途: 计数写入式能力收口。
    def counting(workspace, parent_task_id, reason, request_ids, *, read_only=False, selection_metadata=None):
        if not read_only:
            writes.append(parent_task_id)
        return original(workspace, parent_task_id, reason, request_ids, read_only=read_only,
                        selection_metadata=selection_metadata)

    monkeypatch.setattr(agent_activity, "reconcile_parent_capability_requests", counting)
    return writes


# 类用途: 只把 recovery 模块看到的墙钟往后拨，其它 time 属性原样转发。
class _ShiftedClock:
    # LLM: 偏移秒数在构造时固定。
    # 函数用途: 记下墙钟偏移。
    def __init__(self, offset):
        self.offset = offset

    # LLM: 除 time() 外的属性（monotonic、perf_counter 等）原样取自 time 模块。
    # 函数用途: 转发其它 time 属性。
    def __getattr__(self, name):
        return getattr(time, name)

    # LLM: 只拨墙钟，单调钟不动。
    # 函数用途: 返回拨后的墙钟秒数。
    def time(self):
        return time.time() + self.offset


# LLM: 直接读投影 marker 文件，测试只看字段。
# 函数用途: 读一条终态的投影 marker。
def _marker(paths, request_id):
    return read_json_file(paths.root / "projection_state" / "terminal_complete" / f"{request_id}.json")


# LLM: 用真实恢复投影库的 pending 页（至多 128 行）判断是否还有待核行。
# 函数用途: 列出终态待核行。
def _pending_rows(paths):
    return RecoveryPendingIndex(paths.root).page("terminal", limit=128)


_CLAIM_FIELDS = ("execution_attempt_id", "lease_epoch", "lease_owner", "request_fingerprint", "conversation_claim",
                 "terminal_response", "status", "completed_at")


# LLM: 复现：按用户隔离 owner 的终态带未确认收口，宿主车道必须路由给原 owner 确认一次，身份与认领字段不变，随后车道空闲。
# 函数用途: 锁定作用域 owner 的收口由原 owner 恰好确认一次。
def test_scoped_owner_pending_closeout_is_reconciled_once_then_lane_idles(tmp_path, monkeypatch):
    agent, paths = _gateway(tmp_path, monkeypatch)
    request_id = _finish_request(agent, paths, monkeypatch, fail="snapshot")
    canonical = paths.terminal / f"{request_id}.json"
    before = read_json_file(canonical)
    proof = before["capability_closeout"]
    assert proof["owner_id"] == _SCOPED_OWNER != agent.home_paths.owner_id
    assert proof["acknowledged"] is False and proof["snapshot_pending"] is True
    assert proof["selection_boundary"]["children"]
    assert _marker(paths, request_id)["capability_closeout_pending"] is True

    settles, writes = _count_settles(monkeypatch), _count_reconcile_writes(monkeypatch)
    for _ in range(6):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)

    after = read_json_file(canonical)
    closeout = after["capability_closeout"]
    assert closeout["acknowledged"] is True, "Standalone projector must route the scoped proof to its owner"
    assert closeout["snapshot_pending"] is False and closeout["requests"]
    assert {key: closeout[key] for key in ("owner_id", "parent_task_id", "request_id", "execution_attempt_id",
                                           "lease_epoch", "lease_owner", "reason", "terminal_response",
                                           "selection_boundary")} == {
        key: proof[key] for key in ("owner_id", "parent_task_id", "request_id", "execution_attempt_id",
                                    "lease_epoch", "lease_owner", "reason", "terminal_response",
                                    "selection_boundary")}
    assert {key: after.get(key) for key in _CLAIM_FIELDS} == {key: before.get(key) for key in _CLAIM_FIELDS}
    assert writes == [proof["parent_task_id"]], writes
    assert settles == [request_id], settles
    marker = _marker(paths, request_id)
    assert marker["capability_closeout_pending"] is False
    assert "capability_closeout_retry_at" not in marker and "capability_closeout_attempts" not in marker
    assert recovery._terminal_projection_marker_matches(paths, canonical)
    assert _pending_rows(paths) == ()


# LLM: 确认后重新登记（重启形态）并清空进程内缓存，完整重扫也不能再写收口、改原文件或重跑请求。
# 函数用途: 锁定收口恰好一次、不重跑模型。
def test_reconciled_closeout_is_never_redone_or_rerun(tmp_path, monkeypatch):
    agent, paths = _gateway(tmp_path, monkeypatch)
    request_id = _finish_request(agent, paths, monkeypatch, fail="snapshot")
    for _ in range(3):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    canonical = paths.terminal / f"{request_id}.json"
    settled_bytes = kept_bytes(canonical)
    assert read_json_file(canonical)["capability_closeout"]["acknowledged"] is True

    # LLM: 任何重跑原请求的路径都直接判失败。
    # 函数用途: 拦截对已提交终态的再次执行。
    def rerun(*_args, **_kwargs):
        raise AssertionError("a committed terminal must never be executed again")

    monkeypatch.setattr(request_worker, "_process_claimed_gateway_request_path", rerun)
    writes = _count_reconcile_writes(monkeypatch)
    # 重启后的重新登记（写前版本变化）与清空的进程内缓存都不能让收口再做一遍。
    kept_files.set_pending_cas(canonical, 1)
    recovery._TERMINAL_MARKER_AUDIT_CACHE.clear()
    for _ in range(3):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16, full_scan=True)
    assert writes == []
    assert kept_bytes(canonical) == settled_bytes
    assert kept_paths(paths.inbox, "*.json") == [] and kept_paths(paths.processing, "*.json") == []
    assert _pending_rows(paths) == ()


# LLM: owner 池里查不到（冷 owner）或解析到别的 owner 时只停放欠账，不借宿主或别人的孩子目录收口。
# 函数用途: 锁定冷 owner 与外来 owner 都不收口。
def test_cold_or_foreign_owner_never_borrows_the_bootstrap_agent(tmp_path, monkeypatch):
    agent, paths = _gateway(tmp_path, monkeypatch)
    request_id = _finish_request(agent, paths, monkeypatch, fail="snapshot")
    canonical = paths.terminal / f"{request_id}.json"
    before = kept_bytes(canonical)
    writes = _count_reconcile_writes(monkeypatch)
    monkeypatch.setattr(request_worker, "_resolve_loaded_request_agent_for_owner", lambda *_args: None)
    for _ in range(3):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert writes == [] and kept_bytes(canonical) == before
    marker = _marker(paths, request_id)
    assert marker["capability_closeout_pending"] is True and marker["capability_closeout_attempts"] == 1
    assert _pending_rows(paths) == ()

    # 解析到别的 owner（这里是宿主自己）也只能保留欠账，不能拿别人的孩子目录收口。
    monkeypatch.setattr(request_worker, "_resolve_loaded_request_agent_for_owner", lambda base, _owner: base)
    monkeypatch.setattr(recovery, "time", _ShiftedClock(61.0))
    for _ in range(3):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert writes == [] and kept_bytes(canonical) == before
    assert _marker(paths, request_id)["capability_closeout_attempts"] == 2


# LLM: 生产 19 条中 18 条的形态：边界为 None 不可证；车道重结算一次后停放，严格口径仍未追平，到期按原 owner 再试并倍增停放。
# 函数用途: 锁定不可证的收口被停放而不是每拍重结算。
def test_unknown_boundary_closeout_is_parked_not_resettled_every_step(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import agent_activity

    agent, paths = _gateway(tmp_path, monkeypatch)
    request_id = _finish_request(agent, paths, monkeypatch, fail="boundary")
    canonical = paths.terminal / f"{request_id}.json"
    original = kept_bytes(canonical)
    proof = read_json_file(canonical)["capability_closeout"]
    assert proof["owner_id"] == _SCOPED_OWNER
    assert proof["selection_boundary"] is None and proof["snapshot_pending"] is True and proof["acknowledged"] is False

    monkeypatch.setattr(agent_activity, "parent_capability_request_boundary",
                        lambda *a, **k: pytest.fail("recovery must never invent a selection boundary"))
    settles, writes = _count_settles(monkeypatch), _count_reconcile_writes(monkeypatch)
    started = time.time()
    for _ in range(10):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert settles == [request_id], f"unconfirmable closeout re-settled {len(settles)} times in 10 steps"
    marker = _marker(paths, request_id)
    assert marker["capability_closeout_pending"] is True and marker["capability_closeout_attempts"] == 1
    assert started + 50 < marker["capability_closeout_retry_at"] < time.time() + 70
    # 停放只对投影车道生效：严格口径（封存、失败观察）仍看到未确认的收口。
    assert not recovery._terminal_projection_marker_matches(paths, canonical)
    assert writes == [] and kept_bytes(canonical) == original
    assert _pending_rows(paths) == ()

    # 停放到期：已知键审计唤醒、按原 owner 再试一次，仍不可证就倍增停放，不改证明。
    monkeypatch.setattr(recovery, "time", _ShiftedClock(61.0))
    for _ in range(5):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert settles == [request_id, request_id]
    marker = _marker(paths, request_id)
    assert marker["capability_closeout_attempts"] == 2
    assert started + 61 + 110 < marker["capability_closeout_retry_at"] < time.time() + 61 + 130
    assert writes == [] and kept_bytes(canonical) == original


# LLM: 与 S4-5f 车道测试同一种最小派发者：只保留终态投影段用到的字段，恢复投影库是真实 SQLite。
# 函数用途: 组一个只跑终态投影车道步的真实派发者。
def _dispatcher(root):
    paths = gateway_paths_from_root(root)
    ensure_gateway_folders(paths)
    dispatcher = object.__new__(gateway_loops._RequestDispatcher)
    dispatcher._future_gate, dispatcher._request_futures = threading.Lock(), {}
    dispatcher._admission_gate = dispatcher._drain_runtime = dispatcher._drain_group = None
    dispatcher.paths = paths
    dispatcher._terminal_projection_startup = False
    dispatcher.bootstrap_agent = SimpleNamespace(config=SimpleNamespace())
    dispatcher._projection_backoff = LoopErrorBackoff()
    return dispatcher, paths.terminal


# LLM: P2：160 行只需确认的积压，车道每拍保持 0.75 秒直到追平，不因处理数为 0 而退避。
# 函数用途: 锁定只需确认的积压按平常节拍追平。
def test_ack_only_backlog_drains_at_full_cadence(tmp_path, monkeypatch):
    dispatcher, terminal = _dispatcher(tmp_path)
    paths = dispatcher.paths
    with kept_files.one_commit(paths.root):
        for index in range(160):
            rid = f"gwreq-ackonly-{index:03d}"
            response = {"id": rid, "ok": True, "status": "completed", "answer": "done"}
            payload = {"id": rid, "status": "completed", "ok": True, "terminal_response": response}
            write_json_file(terminal / f"{rid}.json", payload)
            write_json_file(paths.done / f"{rid}.json", payload)
            display = recovery.gateway_terminal_response_projection(paths, rid, response)
            recovery.publish_terminal_response_projection(paths, rid, display)
            recovery.mark_gateway_terminal_projection_complete(paths, rid, response)
            kept_files.set_pending_cas(terminal / f"{rid}.json", 1)
    # 标记全部一致：每行只需确认（重启克隆后重新登记的形态），没有一行需要重结算。
    monkeypatch.setattr(recovery, "_recover_committed_terminal_processing",
                        lambda *_a, **_k: pytest.fail("ack-only rows must not be re-settled"))
    assert len(_pending_rows(dispatcher.paths)) == 128
    # 精确拍数验证分页和退避，隔离宿主调度及 SQLite 同步耗时。
    now = time.monotonic()
    monkeypatch.setattr(time, "monotonic", lambda: now)
    waits = []
    for _ in range(40):
        if not _pending_rows(dispatcher.paths):
            break
        waits.append(float(dispatcher._projection_lane_step()))
    assert _pending_rows(dispatcher.paths) == ()
    assert len(waits) <= 11, waits
    assert waits == [0.75] * len(waits), f"lane backed off while ack-only rows remained: {waits}"


# LLM: P3/P4：空载拍不重读 marker、不重写游标；派生文件变化下一拍即发现，一小时后每行完整复核一次。
# 函数用途: 锁定空载拍的文件系统工作为常数。
def test_idle_projection_step_does_constant_fs_work(tmp_path, monkeypatch):
    agent, paths = _gateway(tmp_path, monkeypatch, scoped=False)
    request_ids = [_finish_request(agent, paths, monkeypatch, session=f"s51c-idle-{index}") for index in range(3)]
    for _ in range(4):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert _pending_rows(paths) == ()

    marker_reads, cursor_writes = [], []
    original_read, original_write = recovery.read_json_snapshot, recovery._write_terminal_projection_cursor

    # LLM: 只统计 terminal_complete 下 marker 的读取，原样转调。
    # 函数用途: 计数 marker 读取。
    def counting_read(path, *args, **kwargs):
        if "terminal_complete" in str(path):
            marker_reads.append(path)
        return original_read(path, *args, **kwargs)

    # LLM: 记录游标写入路径后原样转调。
    # 函数用途: 计数游标写入。
    def counting_write(*args, **kwargs):
        cursor_writes.append(args[0])
        return original_write(*args, **kwargs)

    monkeypatch.setattr(recovery, "read_json_snapshot", counting_read)
    monkeypatch.setattr(recovery, "_write_terminal_projection_cursor", counting_write)
    for _ in range(6):
        page = {}
        assert repair_gateway_terminal_projections(paths, agent=agent, limit=16, page_report=page) == (0, [])
        assert page["selected"] == 0
    assert marker_reads == [], f"idle steps re-read {len(marker_reads)} markers"
    assert cursor_writes == [], f"unchanged cursor rewritten {len(cursor_writes)} times"

    # 派生文件一变，下一拍的已知键审计就发现并补齐（stat 指纹，不等一小时）。
    damaged = request_ids[1]
    drop_kept(paths.responses / f"{damaged}.json")
    assert repair_gateway_terminal_projections(paths, agent=agent, limit=16) == (1, [])
    assert kept_exists(paths.responses / f"{damaged}.json")

    # 每小时完整复核：一小时后每条已确认行的 marker 至少完整重读一次。
    marker_reads.clear()
    monkeypatch.setattr(recovery, "time", _ShiftedClock(3601.0))
    for _ in range(3):
        repair_gateway_terminal_projections(paths, agent=agent, limit=16)
    assert {path.stem for path in marker_reads} >= set(request_ids)
    assert _pending_rows(paths) == ()
