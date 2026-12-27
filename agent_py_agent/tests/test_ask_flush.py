"""一次真实网关问答中，只有对外承诺和不可重做的动作需要等磁盘。"""
from __future__ import annotations

import json
import os
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from pathlib import Path

import pytest

from agent_py_agent.agent.agent_core import runtime_mixin
from agent_py_agent.agent.agent_core.orchestration.pending_inbox import _child_ids
from agent_py_agent.agent.gateway_parts import (
    queue_service,
    read_json_file,
    recovery,
    request_worker,
)
from agent_py_agent.agent.gateway_parts.paths import gateway_paths
from agent_py_agent.agent.gateway_parts.queue_service import claim_request, ensure_gateway_folders
from agent_py_agent.agent.gateway_parts.request_binding import GatewayTaskBindingWriter
from agent_py_agent.agent.gateway_parts.request_continuation import GatewayRequestContinuations
from agent_py_agent.agent.llm_scale.cost_ledger import CostLedger
from agent_py_agent.agent.runtime_db.schema import RuntimeWriteFence
from agent_py_agent.agent.subagents.services.persistence import owner_capacity, run_index
from agent_py_agent.agent.tooling._filesystem_write import WriteFileTool
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests.test_decisive_gateway_stop_restart import _ask, _owner_agent, _Wire, http
from agent_py_agent.tests.test_gateway_restart_resume import _drive
from agent_py_agent.tests.test_gateway_restart_writes import _Append


# 函数用途: 模拟断电只留下最后一次同步时的 WAL 前缀。调用前所有连接均已关闭。
def _cut_wal(path, length):
    os.truncate(path.with_name(path.name + "-wal"), length)
    path.with_name(path.name + "-shm").unlink(missing_ok=True)


# 函数用途: 上一批日账、租户账和总数一同保留，断电最多丢尾批，不会因为关短连接每次都写回主库。
def test_cost_wal_survives_reopen_and_losing_its_tail(tmp_path):
    path = tmp_path / "metrics" / "cost.sqlite3"
    ledger = CostLedger(database=path)
    with ledger._connect() as db:
        assert db.execute("PRAGMA synchronous").fetchone() == (1,)
        assert db.getconfig(sqlite3.SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE)
        db.execute("PRAGMA synchronous=FULL")
        with db:
            db.execute("INSERT INTO cost_totals VALUES ('', '', 12)")
    wal = path.with_name(path.name + "-wal")
    length = wal.stat().st_size
    ledger._persist({("one", "2026-12-26"): 5.5})
    assert wal.stat().st_size > length
    _cut_wal(path, length)
    later = CostLedger(database=path)
    later._persist({("two", "2026-12-26"): 3.0})
    assert later.tenant_cost("one") == 0
    assert later.tenant_cost("two") == 3
    assert later.total_cost() == 15


@pytest.mark.parametrize("index", [run_index.SubagentRunIndex, owner_capacity._CapacityIndex])
# 函数用途: 表和代次刚建完但还没通过池的校验时退出，不能留下已单独提交的半套表。
def test_birth_is_one_transaction(tmp_path, monkeypatch, index):
    folder = tmp_path / "store"
    initialize = run_index._RunIndexPool._initialize
    commits = []

    # 函数用途: 在最后一次身份复核之前让建库失败。
    def interrupted(pool, db):
        db.set_trace_callback(lambda sql: commits.append(sql) if sql == "COMMIT" else None)
        assert initialize(pool, db)
        raise InterruptedError("模拟初始化中止")

    with monkeypatch.context() as patch:
        patch.setattr(run_index._RunIndexPool, "_initialize", interrupted)
        with pytest.raises(InterruptedError):
            index(folder)
    with closing(sqlite3.connect(folder / index.filename)) as db:
        assert db.execute("SELECT count(*) FROM sqlite_master").fetchone() == (0,)
    assert commits == []
    with index(folder).committed() as db:
        assert index.schema_current(db)
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)


# 函数用途: 父任务查看子项不能创建两套库，真正首写的待办在下一次打开后仍可见。
def test_child_read_does_not_install_stores(tmp_path):
    agent = _owner_agent(tmp_path, "tui")
    index = agent.subagents.persistence.run_index
    assert _child_ids(agent, "parent", "", False, 10) == []
    assert not index.path.exists()
    assert not (index.capacity_directory / owner_capacity._CapacityIndex.filename).exists()
    index.mark_pending("child")
    assert run_index.SubagentRunIndex(index.workspace, read_only=True).pending_record("child")


# 函数用途: 只看本线程写入者，记录实测的 synchronous 等级和 SQLite 实际提交，不把回滚和保存点释放算成提交。
def _observe_commits(monkeypatch, commits):
    apply = RuntimeWriteFence._apply_commit_durability
    begin = kept_files._begin_write

    # 函数用途: 写事务开始时认出调用方；只记名字，不保留栈帧、语句或正文。
    def observe(conn, store):
        frame = sys._getframe(2)
        stack = []
        while frame:
            stack.append(frame.f_code.co_name)
            frame = frame.f_back
        level = conn.execute("PRAGMA synchronous").fetchone()[0]
        count = conn.total_changes

        # 函数用途: 只记录实际改行的提交。
        def trace(sql):
            if sql in {"COMMIT", "ROLLBACK"}:
                conn.set_trace_callback(None)
                if sql == "COMMIT" and conn.total_changes != count:
                    commits.append((store, level, stack))

        conn.set_trace_callback(trace)

    # 函数用途: 在个人库按声明调整等级后读回。
    def runtime(fence):
        apply(fence)
        observe(fence._connection, "runtime")

    # 函数用途: 只跟踪最外层网关写入，个人库归上面的写栅栏。
    def gateway(conn, db_path, wait_ms, *, observe_wait=False, deadline=None):
        begin(conn, db_path, wait_ms, observe_wait=observe_wait, deadline=deadline)
        if observe_wait:
            observe(conn, "gateway")

    monkeypatch.setattr(RuntimeWriteFence, "_apply_commit_durability", runtime)
    monkeypatch.setattr(kept_files, "_begin_write", gateway)


# 函数用途: 供应商只派一次工具，第二轮用真实工具回执收尾。
class _Model(_Wire):
    # 函数用途: 探针不占用真实问答次数。
    def __call__(self, request):
        response = super().__call__(request)
        if self.main_calls:
            self.hold = None
        return response


# 函数用途: 从收件、领取、执行直到终态投递经过真实请求调度。
def _question(agent, paths, owner, pool, prompt):
    rid, pending, _ = _ask(paths, agent, owner, prompt)
    claim = claim_request(paths, pending)
    _drive(agent, paths, claim, GatewayRequestContinuations(pool))
    terminal = read_json_file(paths.terminal / pending.name)
    assert terminal["id"] == rid
    assert terminal["terminal_response"]["ok"], terminal["terminal_response"]
    return rid


@pytest.mark.parametrize("owner", ["tui", "feishu"])
# 函数用途: 两个渠道同样走真实网关和个人库，读工具不需要不可逆的操作凭证。
def test_waits_in_order(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.conversation import task_history

    agent = _owner_agent(tmp_path, owner)
    agent.config.llm_call_records_enabled = True
    paths = gateway_paths(agent)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        model = _Model(None)
        monkeypatch.setattr(http, "post_json", model)
        _question(agent, paths, owner, pool, "准备就绪")
        commits = []
        _observe_commits(monkeypatch, commits)
        results = []
        members = []
        write = task_history.write_private_json_file_atomic_unlocked

        # 函数用途: 统计本轮真正落到独立文件的分页历史，避免只验证没有打包标记的直接调用。
        def count_member(path, value):
            members.append(path.name)
            write(path, value)

        monkeypatch.setattr(task_history, "write_private_json_file_atomic_unlocked", count_member)
        for model, prompt in [(_Model(None), "普通问题"), (_Model("tool"), "查看目录"),
                              (_Append(["一行"]), "在工作区 fixture.txt 追加一行")]:
            monkeypatch.setattr(http, "post_json", model)
            commits.clear()
            _question(agent, paths, owner, pool, prompt)
            assert model.main_calls == (2 if results else 1)
            assert all(level in {1, 2} for _, level, _ in commits)
            results.append([(store, stack) for store, level, stack in commits if level == 2])
        # 领取和首次执行登记是跨库依赖。少任何一笔，都能从这里的重启试验复现重答或绑定丢失。
        expected = [("gateway", "reserve_gateway_inbox"), ("gateway", "claim_request"),
                    ("runtime", "record_run_creation"), ("runtime", "settle_run_and_task_together"),
                    ("gateway", "_commit_gateway_terminal_request")]
        for number, waiting in enumerate(results):
            if number == 1:
                expected.insert(3, ("gateway", "persist_gateway_request_task_binding"))
            if number == 2:
                expected.insert(4, ("runtime", "claim_tool_operation"))
                # 原子发布后另存文件身份。缺少这份证明时，原子追加不能自动确认成功。
                expected.insert(5, ("runtime", "record_publication"))
            assert len(waiting) == len(expected), [(store, stack[:12]) for store, stack in waiting]
            for (db, stack), (store, caller) in zip(waiting, expected, strict=True):
                assert db == store and caller in stack
        assert not members


# 函数用途: 独立进程执行完整问答，在各提交后只记 WAL 长度，退出不走最后连接的检查点。
def _capture_run(root, owner, tool, stop):
    agent = _owner_agent(root, owner)
    paths = gateway_paths(agent)
    model = _Model(None)
    with (kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool,
          pytest.MonkeyPatch.context() as patch, ExitStack() as held):
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        patch.setattr(http, "post_json", model)
        _question(agent, paths, owner, pool, "准备就绪")
        rid, pending, _ = _ask(paths, agent, owner, "测试断电")
        person = request_worker._resolve_request_agent(agent, read_json_file(pending))
        gateway = kept_files.db_path_for_root(paths.root, "gateway")
        runtime = person.subagents.runtime_db.db_path
        snapshots = {}
        for path in (gateway, runtime):
            db = held.enter_context(closing(sqlite3.connect(path)))
            assert db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone() == (0, 0, 0)

        # 函数用途: 两库分别留长度，后面可单独重现一个库回退的情况。
        def mark(label):
            snapshots[label] = [Path(f"{path}-wal").stat().st_size for path in (gateway, runtime)]
            if label == stop:
                (root / "cuts.json").write_text(json.dumps([rid, str(gateway), str(runtime), snapshots]))
                os._exit(71)

        mark("accepted")
        claim = claim_request(paths, pending)
        mark("claimed")
        promote = GatewayTaskBindingWriter.__call__

        # 函数用途: 记录任务目录和原执行代次都已挂回网关的时刻。
        def promoted(writer, link):
            result = promote(writer, link)
            assert result
            mark("promoted")
            return result

        patch.setattr(GatewayTaskBindingWriter, "__call__", promoted)
        if tool == "append":
            model = _Append(["A"])
            execute = WriteFileTool.execute

            # 函数用途: 文件和原子发布凭据都已生效，工具还没交回结果。
            def written(writer, params):
                result = execute(writer, params)
                assert result.ok
                target = writer.resolve_write_path("fixture.txt")
                (root / "destination").write_text(str(target.relative_to(root)))
                mark("published")
                return result

            patch.setattr(WriteFileTool, "execute", written)
        else:
            model.hold = tool
        model.main_calls = 0

        bind = GatewayTaskBindingWriter.bind_runtime_authority

        # 函数用途: 实际执行身份已提交，下一步才会回填网关。
        def before_binding(writer, binding):
            mark("created")
            return bind(writer, binding)

        patch.setattr(GatewayTaskBindingWriter, "bind_runtime_authority", before_binding)

        # 函数用途: 第一个模型请求发出前已经有真实的运行绑定。
        def on_model(request):
            if not model.main_calls:
                mark("bound")
            return model(request)

        patch.setattr(http, "post_json", on_model)
        settle = runtime_mixin.settle_run_and_task_together

        # 函数用途: 在个人库真正提交后计长，不能把投递时才写出的后续页算进去。
        def settled(settle_run, repo, store, *, run_id, task_id):
            result = settle(settle_run, repo, store, run_id=run_id, task_id=task_id)
            assert result
            mark("settled")
            return result

        patch.setattr(runtime_mixin, "settle_run_and_task_together", settled)
        publish = request_worker._publish_claimed_terminal_projections

        # 函数用途: 终态已发布而投影尚未写入的时刻。
        def projections(paths, request_id, response, *, settlement_pending=None, conversation_store=None):
            mark("delivered")
            publish(paths, request_id, response, settlement_pending=settlement_pending,
                    conversation_store=conversation_store)

        patch.setattr(request_worker, "_publish_claimed_terminal_projections", projections)
        _drive(agent, paths, claim, GatewayRequestContinuations(pool))
        assert read_json_file(paths.terminal / pending.name)["terminal_response"]["ok"]
        mark("end")


@pytest.mark.parametrize(("owner", "gw_cut", "user_cut"), [
    ("tui", "claimed", "accepted"), ("tui", "bound", "created"), ("feishu", "claimed", "created"),
    ("tui", "claimed", "settled"), ("feishu", "delivered", "settled"), ("tui", "promoted", "settled"),
    ("tui", "promoted", "created"), ("feishu", "promoted", "created"),
    ("tui", "promoted", "published"), ("feishu", "promoted", "published"),
    ("tui", "published", "published"), ("feishu", "published", "published"),
])
# 函数用途: 切掉断电丢失的尾巴，新进程按原请求号恢复，只能有一份成功终答。
def test_restart_after_cut(tmp_path, monkeypatch, owner, gw_cut, user_cut):
    cmd = ("from pathlib import Path; from agent_py_agent.tests.test_ask_flush import _capture_run; "
           "import sys; _capture_run(Path(sys.argv[1]), sys.argv[2], sys.argv[3], sys.argv[4])")
    append = user_cut == "published"
    stop = "published" if append else "end" if user_cut == "settled" else "bound"
    if gw_cut == "promoted" and user_cut == "created":
        stop = "promoted"
    tool = "append" if append or stop == "promoted" else "tool"
    child = subprocess.run([sys.executable, "-c", cmd, str(tmp_path), owner, tool, stop],
                           timeout=45)
    assert child.returncode == 71
    rid, gateway, runtime, cuts = json.loads((tmp_path / "cuts.json").read_text())
    _cut_wal(Path(gateway), cuts[gw_cut][0])
    _cut_wal(Path(runtime), cuts[user_cut][1])
    if user_cut == "settled":
        # 只损坏本进程刚生成的公开副本，恢复不能依赖其存在，也不能补跑工具。
        page, = Path(runtime).parent.glob("workspace/runtime/workspaces/*/conversations/display_archives/*/*/0.json")
        page.unlink()
        if owner == "feishu":
            page.with_name("manifest.json").write_bytes(b'{"schema":')
    model = _Append(["A"], offset=100) if append else _Model(None)
    monkeypatch.setattr(http, "post_json", model)
    successor = _owner_agent(tmp_path, owner)
    paths = gateway_paths(successor)
    with kept_files.writable_process_scope(True), ThreadPoolExecutor(max_workers=4) as pool:
        kept_files.enable_gateway_on_startup(paths.root)
        ensure_gateway_folders(paths)
        if gw_cut in {"bound", "promoted"}:
            row = read_json_file(paths.processing / f"{rid}.json")
            assert row["runtime_authority"]["request_id"] == rid
        report = recovery.recover_gateway_processing_requests(paths, startup=True, agent=successor)
        pending = paths.inbox / f"{rid}.json"
        if report["requeued"]:
            eligible = read_json_file(pending)["not_before_at"]
            monkeypatch.setattr(queue_service, "_claim_wall_now", lambda now=None: eligible if now is None else now)
        if kept_files.exists(pending):
            _drive(successor, paths, claim_request(paths, pending), GatewayRequestContinuations(pool))
        terminal = read_json_file(paths.terminal / pending.name)
        assert terminal["terminal_response"]["ok"], terminal["terminal_response"]
        assert "RESUMED" in terminal["terminal_response"]["response"], terminal["terminal_response"]
        if append:
            target = tmp_path / (tmp_path / "destination").read_text()
            assert target.is_relative_to(tmp_path) and target.read_text() == "A\n"
            assert model.main_calls == 2
        else:
            assert model.main_calls == int(user_cut != "settled")
        assert not kept_files.exists(pending)
        assert not kept_files.exists(paths.processing / pending.name)
        assert recovery.repair_gateway_terminal_projections(paths, agent=successor, full_scan=True)[1] == []
        assert read_json_file(paths.terminal / pending.name) == terminal


# 函数用途: 计数时仍然同步真实文件和目录，不替换写入行为。
def _sync_count(monkeypatch):
    calls = []
    sync = os.fsync

    # 函数用途: 只保留描述符编号。
    def counted(fd):
        calls.append(fd)
        return sync(fd)

    monkeypatch.setattr(os, "fsync", counted)
    return calls


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
# 函数用途: 断电后标记可能缺失、空白或截短，每次新扫描都能发现扫描中的下一次发布。
def test_pin_witness_does_not_outlive_its_scan(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.common import json_io

    home = tmp_path / "owners" / owner
    state = home / "runs/2026-12-26/task/work/state.json"
    marker = home / "data/retention_workspace_pin_revision"
    calls = _sync_count(monkeypatch)
    for data in (None, b"", b"cafe"):
        if data is not None:
            marker.write_bytes(data)
        before = json_io.workspace_pin_revision(home)
        assert before == data
        with json_io.workspace_pin_publication(state):
            assert marker.read_bytes() != before
        with json_io.workspace_pin_commit(home, before) as unchanged:
            assert not unchanged
        fresh = json_io.workspace_pin_revision(home)
        assert len(fresh) == 32
        with json_io.workspace_pin_commit(home, fresh) as unchanged:
            assert unchanged
    assert not calls
    formal = home / "memory/long_term/memory.jsonl"
    with json_io.formal_pin_publication(formal, formal, formal):
        assert marker.read_bytes() != fresh
    assert calls


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
# 函数用途: 身份和交付合同单独落盘，删掉空白件重新激活，破损的非空证据按缺失处理并保留原字节。
def test_workspace_cut_preserves_contract_and_recovers_seeds(tmp_path, monkeypatch, owner):
    from dataclasses import replace

    from agent_py_agent.agent.user_space import run_workspace as workspace

    home = tmp_path / "owners" / owner
    root = home / "runs/2026-12-26/initial"
    contract = {"task_workspace": {"output_dir": str(home / "first")}}
    request = workspace.EnsureRunWorkspaceRequest(
        home=home, template="runs/{date}/{task_name}", task_name="initial", user_prompt="重新打开",
        request_id="request", task_id="task", run_id="run", owner_id=owner, owner_home=str(home),
        delivery_contract=contract,
    )
    calls = _sync_count(monkeypatch)
    paths = workspace.activate_run_workspace(root, request)
    # 只有冻结身份需要同步文件和目录，零字节状态可从本次运行重建。
    assert 0 < len(calls) <= 2
    updated = replace(request, delivery_contract={"task_workspace": {"output_dir": str(home / "changed")}})
    old = paths.workspace_json.read_bytes()
    seeds = [paths.state_json, paths.artifact_manifest_json, paths.task_yaml]
    paths.state_json.unlink()
    paths.task_yaml.unlink()
    paths.artifact_manifest_json.parent.mkdir(parents=True)
    paths.artifact_manifest_json.write_bytes(b"")
    restored = workspace.activate_run_workspace(root, updated)
    assert restored.delivery_contract == contract
    assert all(path.is_file() for path in seeds)
    assert not paths.collab_dir.exists()
    assert workspace._read_json_object(paths.state_json)["primary_run_id"] == request.run_id
    assert workspace._read_json_object(paths.artifact_manifest_json)["artifacts"] == []
    for broken in (b"", b'{"task_id":', b'{"task_id":"\xe4'):
        for path in seeds[:3]:
            path.write_bytes(broken)
        assert workspace.activate_run_workspace(root, updated).delivery_contract == contract
        # 空的产物清单里没有要保住的记录，当作没建过重写；有内容却读不出来的留着供排查。
        for path in seeds[:2] if broken else ():
            assert not workspace._read_json_object(path)
            assert path.read_bytes() == broken
        if not broken:
            assert workspace._read_json_object(paths.state_json)["primary_run_id"] == request.run_id
            assert workspace._read_json_object(paths.artifact_manifest_json)["artifacts"] == []
        assert "task_id" in paths.task_yaml.read_text()
    assert paths.workspace_json.read_bytes() == old
    assert len(paths.timeline_jsonl.read_text().splitlines()) == 1


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
# 函数用途: 库内单页按旧的完整列表表达；历史迁移或要求打包时先发表独立成员，此后不再降回列表。
def test_short_history_and_pack_boundary(tmp_path, monkeypatch, owner):
    from dataclasses import replace

    from agent_py_agent.agent.conversation import ConversationStore, task_history
    from agent_py_agent.agent.conversation.models import TASK_LINK_PACK_ORIGIN
    from agent_py_agent.agent.user_space.home_layout import home_paths

    home = home_paths(tmp_path)
    root = home.root / "owners" / owner
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(home.root)
        store = ConversationStore(root / "conversations")
        thread = store.threads.create(owner_id=owner, owner_home=str(root), title="任务历史")
        path = store.storage.thread_path(thread.thread_id)
        assert kept_files.active_ref(path)
        calls = _sync_count(monkeypatch)
        request = {"thread_id": thread.thread_id, "task_id": "first", "goal": "核对历史"}
        store.tasks.bind(request)
        # 两笔独立任务各同步一次文件和目录，状态更新与短历史都不额外同步。
        assert len(calls) == 2
        calls.clear()
        store.tasks.update_status({"task_id": "first", "status": "completed"})
        assert not calls
        store.tasks.bind(dict(request, task_id="second"))
        assert len(calls) == 2
        calls.clear()
        reopened = ConversationStore(root / "conversations")
        latest = reopened.threads.require(thread.thread_id)
        assert latest.task_history_version == 0
        assert not task_history.history_root(path).exists()
        assert task_history.selected_members(path, latest, {"first", "second"}) == ("first", "second")
        reopened.tasks.bind(dict(request, task_id="packed"), pack_origin=TASK_LINK_PACK_ORIGIN)
        assert calls
        after = store.threads.require(thread.thread_id)
        assert after.task_history_version == 1
        assert task_history.page(path, after) == (("first", "second", "packed"), None)
        task_history.remove(path, after, "first")
        store.tasks.bind(dict(request, task_id="last"))
        assert tuple(task_history.iter_all(path, after)) == ("second", "packed", "last")
        assert not task_history.selected_members(path, after, {"first"})

        current = store.threads.create(owner_id=owner, owner_home=str(root), title="随消息晋升")
        store.threads.write(replace(current, last_user_message_id="message", last_user_request_id="current"))
        store.tasks.bind(dict(request, thread_id=current.thread_id, task_id="current"), pack_origin=TASK_LINK_PACK_ORIGIN)
        store.tasks.update_status({"task_id": "current", "status": "completed"})
        saved = reopened.threads.require(current.thread_id)
        assert saved.task_history_version == 0 and saved.task_ids == ("current",)
        assert reopened.tasks.heal_broken_links(saved)["complete"]
        migrated = store.threads.require(current.thread_id)
        assert migrated.task_history_version == 1
        target = store.storage.thread_path(current.thread_id)
        assert task_history.selected_members(target, migrated, {"current"}) == ("current",)
        assert task_history.history_root(target).joinpath(*task_history._member_parts("current")).is_file()


# 函数用途: 旧分页的追加与总量无关。清单发表前中断，旧成员都可读，再写时覆盖未发表的位置。
def test_paged_history_work_and_unpublished_tail(tmp_path, monkeypatch):
    from dataclasses import replace

    from agent_py_agent.agent.conversation import task_history
    from agent_py_agent.agent.conversation.models import ConversationThread

    reads = []
    totals = []
    read = task_history.read_bytes_beneath
    write = task_history.write_private_json_file_atomic_unlocked

    # 函数用途: 计真实页和成员读取次数。
    def counted(root, parts):
        reads.append(parts)
        return read(root, parts)

    # 函数用途: 只在发表新清单前中断。
    def interrupt(path, value):
        if path.name == "index.json":
            raise InterruptedError("索引未发表")
        write(path, value)

    syncs = _sync_count(monkeypatch)
    monkeypatch.setattr(task_history, "read_bytes_beneath", counted)
    for size in (1024, 10240):
        path = tmp_path / "threads" / f"thread-{size}.json"
        ids = tuple(f"done-{n}" for n in range(size))
        thread = ConversationThread(thread_id=path.stem, canonical_user_id="user", task_ids=ids)
        task_history.initialize(path, thread)
        current = replace(thread, task_ids=ids[-task_history.PAGE_SIZE:], task_history_version=1)
        with monkeypatch.context() as patch:
            patch.setattr(task_history, "write_private_json_file_atomic_unlocked", interrupt)
            with pytest.raises(InterruptedError):
                task_history.add(path, current, "aborted")
        assert not task_history.contains(path, current, "aborted")
        assert task_history.page(path, current, cursor=size - 1) == ((ids[-1],), None)
        reads.clear()
        syncs.clear()
        task_history.add(path, current, "open")
        totals.append((len(reads), len(syncs)))
        assert task_history.selected_members(path, current, (ids[0], ids[-1], "open")) == (ids[0], ids[-1], "open")
        assert task_history.page(path, current, cursor=size - 1) == ((ids[-1], "open"), None)
    assert totals[0] == totals[1]
    assert totals[0][0] <= 3 and 0 < totals[0][1] <= 6

    fresh = ConversationThread(thread_id="empty", canonical_user_id="user")
    syncs.clear()
    task_history.add(tmp_path / "threads/empty.json", fresh, "new")
    assert 0 < len(syncs) <= 6


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
# 函数用途: 首写与真实封卷边界同步，普通追加不等。掉电残尾照原协议保全，首批和新批都能读。
def test_telemetry_append_tail_and_volume(tmp_path, monkeypatch, owner):
    from agent_py_agent.agent.observability import telemetry_ledger as ledger

    home = tmp_path / "owners" / owner
    home.mkdir(parents=True)
    book = ledger.ToolTelemetryLedger(home, owner_id=owner)
    source = home.joinpath(*ledger.PARTS, "tool_calls.jsonl")
    calls = _sync_count(monkeypatch)
    book.record_tool_call(dict(call_id="first", tool_name="read", started_at=1, ended_at=2))
    assert calls
    prefix = source.read_bytes()
    calls.clear()
    book.record_tool_call(dict(call_id="tail", tool_name="read", started_at=2, ended_at=3))
    assert not calls
    tail = source.read_bytes()[len(prefix):][:12]
    os.truncate(source, len(prefix) + len(tail))
    fresh = ledger.ToolTelemetryLedger(home, owner_id=owner)
    fresh.record_tool_call(dict(call_id="next", tool_name="read", started_at=3, ended_at=4))
    assert source.read_bytes().startswith(prefix)
    assert [json.loads(row)["call_id"] for row in source.read_bytes().splitlines()] == ["first", "next"]
    assert [path.read_bytes() for path in source.parent.glob(".tool_calls.jsonl.torn-*")] == [tail]
    row = source.read_bytes().splitlines(keepends=True)[-1]
    capacity = ledger.TELEMETRY_VOLUME_MAX_BYTES
    with source.open("ab") as file:
        file.write(row * ((capacity - source.stat().st_size - 1) // len(row)))
    assert source.stat().st_size < capacity
    calls.clear()
    fresh.record_tool_call(dict(call_id="closing", tool_name="read", started_at=4, ended_at=5))
    assert calls and source.read_bytes() == b""
    sealed, = source.parent.glob("tool_calls.*.jsonl")
    assert sealed.stat().st_size >= capacity
    with sealed.open("rb") as file:
        file.seek(-len(row) * 2, os.SEEK_END)
        assert json.loads(file.read().splitlines()[-1])["call_id"] == "closing"


# 函数用途: 未启用库内记录时没有后续同库提交，独立校准文件仍同步且能修复损坏的旧值。
def test_standalone_calibration_still_waits(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core.model import context_calibration_carry as calibration

    path = tmp_path / "data/context/calibration.json"
    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_context_calibration_json=path))
    calls = _sync_count(monkeypatch)
    assert calibration.record_owner_ratio(agent, "tokenizer", 8192, 4100)
    assert calls
    path.write_bytes(b'{"entries":')
    assert calibration.read_owner_ratio(agent, "tokenizer") == {}
    assert calibration.record_owner_ratio(agent, "tokenizer", 8192, 5200)
    assert calibration.read_owner_ratio(agent, "tokenizer")["provider_input_tokens"] == 5200


# 函数用途: 两档历史都已有真实分页、费用、展示目录和活动统计卷，再各追加同一个新任务。
def _step_with_history(root, owner, size, calls):
    from dataclasses import replace
    from types import SimpleNamespace

    from agent_py_agent.agent.conversation import ConversationStore, display_archive, task_history
    from agent_py_agent.agent.conversation.models import ThreadTaskLink
    from agent_py_agent.agent.observability import telemetry_ledger as telemetry
    from agent_py_agent.agent.user_space import run_workspace
    from agent_py_agent.agent.user_space.home_layout import home_paths
    from agent_py_agent.tests.test_fc_owner_idle_calls import _count_owner_fs_calls

    home = home_paths(root)
    kept_files.enable_gateway_on_startup(home.root)
    person = home.root / "owners" / owner
    store = ConversationStore(person / "conversations")
    agent = SimpleNamespace(conversation_store=store)
    thread = store.threads.create(owner_id=owner, owner_home=str(person), title="已有分页的会话")
    path = store.storage.thread_path(thread.thread_id)
    ids = tuple(f"done-{n}" for n in range(size))
    book = telemetry.ToolTelemetryLedger(person, owner_id=owner)
    book.record_tool_call(dict(call_id="seed", tool_name="read"))
    source = person.joinpath(*telemetry.PARTS, "tool_calls.jsonl")
    with source.open("a") as stream:
        for key in ids:
            link = ThreadTaskLink(thread.thread_id, key, "已完成", status="completed")
            store.storage.task_path(key).write_text(json.dumps(link.to_dict()))
            row = telemetry.ToolCallRecord(call_id=key, task_id=key, tool_name="read", owner_id=owner)
            stream.write(telemetry._encode(row.to_dict()))
    assert source.stat().st_size < telemetry.TELEMETRY_VOLUME_MAX_BYTES
    task_history.initialize(path, replace(thread, task_ids=ids))
    store.threads.write(replace(thread, task_ids=ids[-task_history.PAGE_SIZE:], task_history_version=1))
    cost = CostLedger(database=person / "metrics/cost.db")
    cost._persist({(key, "2026-12-26"): 1.0 for key in ids})
    display_archive.archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "先前展示"}])
    request = run_workspace.EnsureRunWorkspaceRequest(
        home=person, template="runs/{date}/{task_name}", task_name="open", user_prompt="追加新任务",
        task_id="open", run_id="run", request_id="request", owner_id=owner, owner_home=str(person),
    )
    calls.clear()
    with _count_owner_fs_calls(person) as events:
        store.tasks.bind({"thread_id": thread.thread_id, "task_id": "open", "goal": "当前任务"})
        with _count_owner_fs_calls(person) as activation:
            workspace = run_workspace.activate_run_workspace(person / "runs/2026-12-26/open", request)
        assert not any("/collab/" in event or "/refs/" in event or "/output/" in event for event in activation)
        book.record_tool_call(dict(call_id="open", task_id="open", tool_name="read"))
        cost._persist({("open", "2026-12-26"): 1.0})
        ref = display_archive.archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "本次展示"}])
    totals = len(events), len(calls), len(activation), len(list(workspace.root.rglob("*")))
    reopened = ConversationStore(person / "conversations")
    assert task_history.page(path, reopened.threads.require(thread.thread_id), cursor=size) == (("open",), None)
    assert reopened.tasks.load("open").status == "active"
    assert cost.total_cost() == size + 1
    assert display_archive.read_display_archive_page(reopened, ref, 0)["rows"][0]["text"] == "本次展示"
    return totals


@pytest.mark.parametrize("owner", ["local/main", "providers/feishu/users/synthetic"])
# 函数用途: 对照 1024 和 10240 个已结束任务，本次绑定和记录不应随历史增加文件访问与同步。
def test_history_step_cost(tmp_path, monkeypatch, owner):
    calls = _sync_count(monkeypatch)
    with kept_files.writable_process_scope(True):
        small, large = (_step_with_history(tmp_path / str(size), owner, size, calls) for size in (200, 2000))
    print(owner, "文件事件和文件同步", small, large)
    assert large[0] <= small[0] + 2
    assert large[1] == small[1] <= 10
    assert large[2:] == small[2:]
    assert large[3] == 9  # 原来根内 26 项，现在只有 work 和四份记录及锁。


# 函数用途: 独立展示只看有界原页，缺页与截断的清单都返回明确的预览提示，并保留其它归档。
def test_missing_public_copy_is_not_a_replay_request(tmp_path, monkeypatch):
    from agent_py_agent.agent.conversation import display_archive
    from agent_py_agent.tests.test_display_archive import _owner

    agent, thread = _owner(tmp_path)
    store = agent.conversation_store
    prior = display_archive.archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "旧页"}])
    calls = _sync_count(monkeypatch)
    ref = display_archive.archive_display_rows(agent, thread_id=thread.thread_id, rows=[{"text": "新页"}])
    assert not calls
    root = display_archive.display_archive_dir(store.storage.root / "display_archives", ref["archive_id"])
    for path, data in (("0.json", b""), ("0.json", None), ("manifest.json", b'{"schema":')):
        if data is None:
            (root / path).unlink()
        else:
            (root / path).write_bytes(data)
        with pytest.raises(display_archive.DisplayArchiveError) as error:
            display_archive.read_display_archive_page(store, ref, 0)
        assert error.value.code == "DISPLAY_ARCHIVE_UNAVAILABLE"
        assert display_archive.read_display_archive_page(store, prior, 0)["rows"][0]["text"] == "旧页"


# 函数用途: 个人库已经存在也可能仍有未接管的散件，收尾是否单独同步以这一条事实的实际去向为准。
def test_final_fact_waits_outside_managed_rows(tmp_path, monkeypatch):
    from agent_py_agent.agent.memory_archive.runtime_fact_source import (
        RuntimeFactSourceRequest,
        write_runtime_fact_source,
    )

    calls = _sync_count(monkeypatch)
    for phase in ("tool_loop", "final"):
        calls.clear()
        root = write_runtime_fact_source(RuntimeFactSourceRequest(
            root=tmp_path, request_id="original", run_id="run", task_id="task", phase=phase,
            response_text="独立终答", durable=False,
        ))
        assert bool(calls) == (phase == "final")
        assert json.loads((Path(root) / "task.json").read_bytes())["runtime_progress"]["phase"] == phase
