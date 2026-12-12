"""R2 权威操作测试（3.txt §5 测试 4-13 + F/G/H 不变量）。

覆盖：三层 fence（F.6/F.7，测试 9）、ToolOperation 状态机（G.1-G.5）、
资源锁（G.6-G.9，测试 11/12）、mutation 账（G.12-G.14）、root claim 规范化（测试 5/6）、binding 复用
（D.6，测试 4）、epoch 联动（F.1）。
"""

from __future__ import annotations

import json
import sys

import pytest

from agent_py_agent.agent.runtime_db.operations import (
    OpaqueIdError,
    directory_id_for_opaque,
)
from agent_py_agent.agent.runtime_db.repository import (
    ROOT_CLAIM_CONFLICT,
    RuntimeConflictError,
    RuntimeRepository,
)

OWNER = "local/main"


@pytest.fixture
def repo(tmp_path):
    return RuntimeRepository(tmp_path / "home" / "runtime.db")


@pytest.fixture
def ctx(repo):
    chain = repo.record_run_creation(owner_id=OWNER, run_id="run-main", goal="g")
    return chain, repo


# ------------------------------------------------------------------ 三层 fence
def test_fence_clean_pass(ctx):
    chain, repo = ctx
    attempt = repo.verify_fence(
        agent_run_id=chain["agent_run_id"], attempt_id=chain["attempt_id"]
    )
    assert attempt["attempt_id"] == chain["attempt_id"]


def test_fence_stale_attempt_rejected(ctx):
    chain, repo = ctx
    new = repo.create_attempt(chain["agent_run_id"])  # 接管：新 current
    with pytest.raises(RuntimeConflictError, match="已不是 current pointer"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"], attempt_id=chain["attempt_id"]
        )
    # 新 attempt 放行。
    repo.verify_fence(agent_run_id=chain["agent_run_id"], attempt_id=new["attempt_id"])


def test_fence_epoch_mismatch_rejected(ctx, tmp_path):
    chain, repo = ctx
    binding = repo.create_binding(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        owner_id=OWNER,
        root_path=str(tmp_path / "work"),
    )
    repo.supersede_binding(binding_id=binding["binding_id"], expected_epoch=1)
    with pytest.raises(RuntimeConflictError, match="workspace_epoch"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            workspace_epoch=1,
        )


def test_fence_operation_generation_invalid(ctx):
    chain, repo = ctx
    with pytest.raises(RuntimeConflictError, match="tool_operation_generation"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_generation=0,
        )


def test_fence_operation_generation_must_match_own_row(ctx):
    """F.6：tool_operation_generation 必须等于操作行自己的 generation。"""
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    row = repo.get_operation(op["operation_id"])
    own = int(row["tool_operation_generation"])
    assert own == 1
    # 代数 = 行自身值 → 放行。
    repo.verify_fence(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        tool_operation_id=op["operation_id"],
        tool_operation_generation=own,
    )
    # 代数 ≠ 行自身值 → 拒绝（拿错代数防不了旧操作重放）。
    with pytest.raises(RuntimeConflictError, match="≠ 行自身"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_id=op["operation_id"],
            tool_operation_generation=own + 1,
        )


def test_fence_operation_generation_requires_operation_id(ctx):
    """F.6：只有代数没有操作行 → 无从对照自身代数，拒绝凭空代数。"""
    chain, repo = ctx
    with pytest.raises(RuntimeConflictError, match="必须配 tool_operation_id"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_generation=3,
        )


def test_fence_unknown_operation_id_rejected(ctx):
    chain, repo = ctx
    with pytest.raises(RuntimeConflictError, match="tool_operation 不存在"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_id="tool_call:nope",
        )


def test_fence_operation_from_other_run_rejected(ctx):
    """F.6：操作行属于其它 run → 拒绝（跨 run 重放）。"""
    chain, repo = ctx
    other = repo.record_run_creation(owner_id=OWNER, run_id="run-other", goal="g2")
    op = repo.create_tool_operation(
        agent_run_id=other["agent_run_id"],
        attempt_id=other["attempt_id"],
        operation_type="write",
    )
    with pytest.raises(RuntimeConflictError, match="属于其它 run"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_id=op["operation_id"],
            tool_operation_generation=1,
        )


def test_fence_operation_stale_attempt_rejected(ctx):
    """F.6：操作行挂在旧 attempt（已接管）→ 拒绝（旧行不获权）。"""
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    new = repo.create_attempt(chain["agent_run_id"])  # 接管：旧 attempt 下线
    with pytest.raises(RuntimeConflictError, match="已不是 current pointer"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_id=op["operation_id"],
            tool_operation_generation=1,
        )
    # 新 attempt 下同一操作行也不获权（行挂旧 attempt）。
    with pytest.raises(RuntimeConflictError, match="属于其它 attempt"):
        repo.verify_fence(
            agent_run_id=chain["agent_run_id"],
            attempt_id=new["attempt_id"],
            tool_operation_id=op["operation_id"],
            tool_operation_generation=1,
        )


# ----------------------------------------------------------------- ToolOperation
def test_operation_generation_increments(ctx):
    chain, repo = ctx
    for expected in (1, 2, 3):
        op = repo.create_tool_operation(
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            operation_type="run_command",
        )
        assert op["tool_operation_generation"] == expected
        assert op["status"] == "CLAIMED"


def test_operation_requires_current_attempt(ctx):
    chain, repo = ctx
    old = repo.create_attempt(chain["agent_run_id"])  # 制造旧 attempt
    repo.create_attempt(chain["agent_run_id"])        # 新 current
    with pytest.raises(RuntimeConflictError, match="已不是 current pointer"):
        repo.create_tool_operation(
            agent_run_id=chain["agent_run_id"],
            attempt_id=old["attempt_id"],
            operation_type="write",
        )


def test_operation_executing_cas(ctx):
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    executing = repo.mark_operation_executing(op["operation_id"])
    assert executing["status"] == "EXECUTING"
    assert executing["handler_started_at"] > 0
    with pytest.raises(RuntimeConflictError, match="无法进入 EXECUTING"):
        repo.mark_operation_executing(op["operation_id"])


def test_operation_settle_once(ctx):
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    repo.mark_operation_executing(op["operation_id"])
    done = repo.settle_operation(op["operation_id"], "SUCCEEDED", {"ok": True})
    assert done["status"] == "SUCCEEDED" and done["settled_at"] > 0
    with pytest.raises(RuntimeConflictError, match="禁止二次 settle"):
        repo.settle_operation(op["operation_id"], "FAILED")


def test_settle_stale_attempt_rejected(ctx):
    """G4（用户 takeover 复现）：takeover 后旧 attempt 的操作不得结算。

    修复前：settle_operation 只查状态机（合法 outcome/未 settle），不重
    校验 current attempt/epoch/generation —— 旧 attempt 的操作可被结算
    SUCCEEDED（副作用无法归因到 current pointer）。现在 settle 前按操作
    行自身权威字段重验 fence（F.6 基准），失配 fail-closed。
    """
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    repo.mark_operation_executing(op["operation_id"])
    repo.create_attempt(chain["agent_run_id"])  # takeover：推进 current pointer

    with pytest.raises(RuntimeConflictError, match="不是 current pointer"):
        repo.settle_operation(op["operation_id"], "SUCCEEDED")
    # G4 补 4：create_attempt 事务内 takeover 收尾已把旧 attempt 的非终态
    # 操作统一转 UNKNOWN（outcome_json.reason=takeover_recovery）——不留给
    # 事后 recovery 补标，旧 attempt 的操作在接管瞬间就是「结果不可知」。
    row = repo.get_operation(op["operation_id"])
    assert row["status"] == "UNKNOWN"
    assert json.loads(row["outcome_json"])["reason"] == "takeover_recovery"


def test_settle_rejected_after_epoch_advance(ctx):
    """G4：epoch 联动换代后旧操作同样不得结算（attempt generation 失配）。"""
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    repo.mark_operation_executing(op["operation_id"])
    # 换代：新 attempt + epoch +1（F.1 联动）→ 旧操作结算被拒。
    new_attempt = repo.create_attempt(chain["agent_run_id"])
    assert int(new_attempt["attempt_generation"]) > 1
    with pytest.raises(RuntimeConflictError):
        repo.settle_operation(op["operation_id"], "FAILED")


def test_operation_cancelled_requires_not_started(ctx):
    chain, repo = ctx
    # 已启动的 handler 无法证明零副作用 → CANCELLED 拒绝（G.5）。
    started = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="run_command",
    )
    repo.mark_operation_executing(started["operation_id"])
    with pytest.raises(RuntimeConflictError, match="禁止 CANCELLED"):
        repo.settle_operation(started["operation_id"], "CANCELLED")
    # 未启动（仅 CLAIMED）→ 可 CANCELLED。
    idle = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="run_command",
    )
    cancelled = repo.settle_operation(idle["operation_id"], "CANCELLED", {"reason": "cancel"})
    assert cancelled["status"] == "CANCELLED"


def test_operation_unknown(ctx):
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="run_command",
    )
    repo.mark_operation_executing(op["operation_id"])
    unknown = repo.mark_operation_unknown(op["operation_id"], "owner 消失")
    assert unknown["status"] == "UNKNOWN"


def test_operation_reopen_only_claimed(ctx):
    chain, repo = ctx
    idle = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    assert repo.can_reopen_operation(idle["operation_id"])
    repo.mark_operation_executing(idle["operation_id"])
    assert not repo.can_reopen_operation(idle["operation_id"])


# ------------------------------------------------- G4 补（3.txt G4-2/3/4）
def test_g4_mark_operation_atomic_start_gate(ctx):
    """G4 补 3：原子 start 门——create 与 mark 之间发生 takeover 也无法把
    旧 attempt 的操作置 EXECUTING。修复前 verify_fence 与 mark 是两步，
    两步之间被推进 pointer 则 verify 已过、mark 却落进死 attempt。现在
    current-pointer 条件并入同一 UPDATE，零窗口。
    """
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    repo.create_attempt(chain["agent_run_id"])  # 接管：旧 attempt 失去执行权
    with pytest.raises(RuntimeConflictError, match="无法进入 EXECUTING"):
        repo.mark_operation_executing(
            op["operation_id"],
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            tool_operation_generation=int(op["tool_operation_generation"]),
        )
    # 原子门拒绝 → 操作行停留在接管收尾状态（UNKNOWN，见 G4 补 4）。
    assert repo.get_operation(op["operation_id"])["status"] == "UNKNOWN"


def test_g4_mark_atomic_gate_passes_on_current_attempt(ctx):
    """G4 补 3 正向：带 fence 参数在主链 current attempt 上正常置 EXECUTING。"""
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    executing = repo.mark_operation_executing(
        op["operation_id"],
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        tool_operation_generation=int(op["tool_operation_generation"]),
    )
    assert executing["status"] == "EXECUTING"
    assert executing["handler_started_at"] > 0


def test_g4_create_attempt_takeover_cleanup(ctx):
    """G4 补 4：takeover 以系统权威统一收尾旧 attempt——非终态操作
    CLAIMED/EXECUTING → UNKNOWN(reason=takeover_recovery)，进行中
    mutation（MUTATING）→ DIRTY(reason=takeover_recovery)，旧 attempt
    生命周期 → cancelled，并留下 superseded 事件。
    同一事务（INSERT attempt + CAS current pointer + 收尾 + commit），
    接管瞬间旧 attempt 的「结果不可知」即落账，不留给事后 recovery。
    """
    chain, repo = ctx
    idle = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="write",
    )
    running = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        operation_type="run_command",
    )
    repo.mark_operation_executing(running["operation_id"])
    repo.begin_mutation(canonical_scope="scope:a", attempt_id=chain["attempt_id"])

    new_attempt = repo.create_attempt(chain["agent_run_id"])  # takeover

    for op_id in (idle["operation_id"], running["operation_id"]):
        row = repo.get_operation(op_id)
        assert row["status"] == "UNKNOWN"
        assert json.loads(row["outcome_json"])["reason"] == "takeover_recovery"
    mutation = repo.mutation_for_scope("scope:a")
    assert mutation["state"] == "DIRTY"
    assert mutation["dirty_reason"] == "takeover_recovery"
    old_attempt = repo.get_attempt(chain["attempt_id"])
    assert old_attempt["status"] == "cancelled"
    assert float(old_attempt["ended_at"]) > 0
    superseded = [
        event
        for event in repo.events_for_attempt(chain["attempt_id"])
        if event["event_type"] == "agent_attempt.superseded"
    ]
    assert superseded[-1]["payload"] == {
        "previous_status": "running",
        "status": "cancelled",
        "reason": "takeover_recovery",
        "superseded_by_attempt_id": new_attempt["attempt_id"],
        "superseded_by_generation": int(new_attempt["attempt_generation"]),
    }
    # 新 attempt 不受接管收尾污染：fence 可过、可正常建操作。
    fresh = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"],
        attempt_id=new_attempt["attempt_id"],
        operation_type="write",
    )
    assert fresh["status"] == "CLAIMED"


def test_g4_create_attempt_repairs_legacy_noncurrent_active_attempts(ctx):
    """换代时一并收口升级前遗留的非 current RUNNING，账本只留一个 active。"""
    chain, repo = ctx
    second = repo.create_attempt(chain["agent_run_id"])
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE agent_attempts SET status = 'running', ended_at = 0 "
            "WHERE attempt_id = ?",
            (chain["attempt_id"],),
        )

    third = repo.create_attempt(chain["agent_run_id"])

    with repo._runtime_connection() as conn:
        active = conn.execute(
            "SELECT attempt_id FROM agent_attempts WHERE agent_run_id = ? "
            "AND status IN ('pending', 'running') AND ended_at = 0",
            (chain["agent_run_id"],),
        ).fetchall()
    assert [str(row["attempt_id"]) for row in active] == [third["attempt_id"]]
    assert repo.get_attempt(chain["attempt_id"])["status"] == "cancelled"
    assert repo.get_attempt(second["attempt_id"])["status"] == "cancelled"


def test_g4_periodic_reconcile_repairs_legacy_noncurrent_active_attempt(ctx):
    """owner 周期巡检无需再挂新一轮，也能迁移升级前的幽灵 RUNNING。"""
    chain, repo = ctx
    current = repo.create_attempt(chain["agent_run_id"])
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE agent_attempts SET status = 'running', ended_at = 0 "
            "WHERE attempt_id = ?",
            (chain["attempt_id"],),
        )

    reconciled = repo.reconcile_superseded_attempts(now=12345.0)

    assert reconciled == [chain["attempt_id"]]
    stale = repo.get_attempt(chain["attempt_id"])
    assert stale["status"] == "cancelled"
    assert float(stale["ended_at"]) == 12345.0
    assert repo.get_attempt(current["attempt_id"])["status"] == "running"
    events = repo.events_for_attempt(chain["attempt_id"])
    assert events[-1]["event_type"] == "agent_attempt.superseded"
    assert events[-1]["payload"]["reason"] == "stale_noncurrent_reconcile"


# LLM: obsfix12 第 2 条——造出"终态 attempt + 残留未结 op"的四种形态：A=current unknown+
#   EXECUTING、B=recovered+EXECUTING、C=cancelled+CLAIMED(handler 已启动)、D=running+EXECUTING
#   （current，应被跳过）。直接 INSERT 是为了绕开换代事务的自动收尾——现实里这些行由崩溃与
#   人工恢复留下。
# 函数用途: 造清扫用例所需的 attempt 与工具操作行，返回 A 的 op 行与各 attempt ID。
def _seed_terminal_attempt_operations(repo, chain):
    run_id = chain["agent_run_id"]
    op_a = repo.create_tool_operation(
        agent_run_id=run_id, attempt_id=chain["attempt_id"], operation_type="run_command",
    )
    repo.mark_operation_executing(op_a["operation_id"])
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE agent_attempts SET status = 'unknown', ended_at = 1.0 WHERE attempt_id = ?",
            (chain["attempt_id"],),
        )
    attempts = {}
    with repo.transaction() as conn:
        for suffix, generation, status, ended in (
            ("b", 2, "recovered", 2.0), ("c", 3, "cancelled", 3.0), ("d", 4, "running", 0.0),
        ):
            attempt_id = f"{chain['attempt_id']}-{suffix}"
            attempts[suffix] = attempt_id
            conn.execute(
                "INSERT INTO agent_attempts(attempt_id, agent_run_id, attempt_generation, "
                "status, started_at, ended_at, metadata_json) "
                "VALUES(?, ?, ?, ?, 1.0, ?, '{}')",
                (attempt_id, run_id, generation, status, ended),
            )
            conn.execute(
                "INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id, "
                "attempt_generation, tool_operation_generation, operation_type, status, "
                "handler_started_at, outcome_json, created_at, updated_at) "
                "VALUES(?, ?, ?, ?, 1, 'run_command', ?, 1.0, '{\"kept\": true}', 1.0, 1.0)",
                (f"op-{suffix}", run_id, attempt_id, generation,
                 "EXECUTING" if suffix != "c" else "CLAIMED"),
            )
        conn.execute(
            "UPDATE agent_runs SET current_attempt_id = ?, current_attempt_generation = 4 "
            "WHERE agent_run_id = ?",
            (attempts["d"], run_id),
        )
    return op_a, attempts


# LLM: obsfix12 第 2 条——终态 attempt 下残留的 CLAIMED/EXECUTING 操作此前没有任何回收
#   路径（EXECUTING→UNKNOWN 只在换代事务里发生），生产有 11 条从 9 月挂到现在。本用例钉住
#   同巡清扫：终态 attempt 的未结 op 翻 UNKNOWN + 审计事件、claim 元数据保留；非终态 attempt
#   的活跃 op 不动；attempt/run/current pointer 不变；重复巡检幂等。
# 函数用途: 验证 reconcile_superseded_attempts 顺带清扫终态 attempt 的孤儿操作。
def test_reconcile_cleans_orphan_operations_under_terminal_attempts(ctx):
    chain, repo = ctx
    op_a, attempts = _seed_terminal_attempt_operations(repo, chain)

    assert repo.reconcile_superseded_attempts(now=12345.0) == []

    for op_id in (op_a["operation_id"], "op-b", "op-c"):
        row = repo.get_operation(op_id)
        assert row["status"] == "UNKNOWN", (op_id, dict(row))
        payload = json.loads(row["outcome_json"])
        assert payload["reason"] == "terminal_attempt_op_cleanup"
        assert payload["unknown_reason"] == "terminal_attempt_op_cleanup"
    # claim 元数据保留：B 行原有的 kept 键不被整段覆盖。
    assert json.loads(repo.get_operation("op-b")["outcome_json"])["kept"] is True
    # 非终态 attempt 的活跃操作不受影响；attempt/run/current pointer 不动。
    assert repo.get_operation("op-d")["status"] == "EXECUTING"
    assert repo.get_attempt(chain["attempt_id"])["status"] == "unknown"
    assert str(repo.agent_run_for_run_id("run-main")["current_attempt_id"]) == attempts["d"]
    cleaned = [
        event for event in repo.events_for_attempt(attempts["b"], limit=100)
        if event["event_type"] == "tool_operation.terminal_attempt_cleanup"
    ]
    assert len(cleaned) == 1, cleaned

    # 幂等：再跑一巡不重复翻、不重复写事件。
    assert repo.reconcile_superseded_attempts(now=12346.0) == []
    for op_id in (op_a["operation_id"], "op-b", "op-c"):
        assert repo.get_operation(op_id)["status"] == "UNKNOWN"
    assert repo.get_operation("op-d")["status"] == "EXECUTING"
    cleaned = [
        event for event in repo.events_for_attempt(attempts["b"], limit=100)
        if event["event_type"] == "tool_operation.terminal_attempt_cleanup"
    ]
    assert len(cleaned) == 1, cleaned


# ------------------------------------------------------------------- 资源锁
def test_acquire_sorted_all_or_nothing(ctx):
    chain, repo = ctx
    holder = "proc-1"
    locks = repo.acquire_locks(
        ["b", "a"],
        holder_instance=holder,
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
    )
    assert [lock["canonical_scope"] for lock in locks] == ["a", "b"]
    # 反向申请同一资源 → 冲突且一个都不取（事务回滚）。
    with pytest.raises(RuntimeConflictError, match="资源锁冲突"):
        repo.acquire_locks(
            ["a", "c"],
            holder_instance="proc-2",
            attempt_id=chain["attempt_id"],
            attempt_generation=1,
            workspace_epoch=1,
        )
    assert repo.lock_for_scope("c") is None


def test_acquire_reverse_order_no_deadlock(ctx):
    """测试 11：多资源反向申请不死锁——排序后路径一致，冲突即明确拒绝。"""
    chain, repo = ctx
    holder = "proc-1"
    repo.acquire_locks(
        ["x", "y"],
        holder_instance=holder,
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
    )
    # 反向顺序申请相同集合：已全部持有者身份一致则直接冲突（无等待，不死锁）。
    with pytest.raises(RuntimeConflictError):
        repo.acquire_locks(
            ["y", "x"],
            holder_instance="proc-2",
            attempt_id=chain["attempt_id"],
            attempt_generation=1,
            workspace_epoch=1,
        )
    # 释放后反向申请成功。
    assert repo.release_locks(["y", "x"], holder_instance=holder) == 2
    locks = repo.acquire_locks(
        ["y", "x"],
        holder_instance="proc-2",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
    )
    assert [lock["canonical_scope"] for lock in locks] == ["x", "y"]


def test_renew_cas(ctx):
    chain, repo = ctx
    repo.acquire_locks(
        ["w"],
        holder_instance="proc-1",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
        lease_seconds=1,
    )
    renewed = repo.renew_lock(
        canonical_scope="w",
        holder_instance="proc-1",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        lease_seconds=60,
    )
    assert renewed["lease_expires_at"] > 0
    with pytest.raises(RuntimeConflictError, match="renew"):
        repo.renew_lock(
            canonical_scope="w",
            holder_instance="proc-2",  # 非持有者
            attempt_id=chain["attempt_id"],
            attempt_generation=1,
        )


def test_renew_after_lost_current_rejected(ctx):
    chain, repo = ctx
    repo.acquire_locks(
        ["w"],
        holder_instance="proc-1",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
    )
    repo.create_attempt(chain["agent_run_id"])  # 旧 attempt 失去 current pointer
    with pytest.raises(RuntimeConflictError, match="失去 current pointer"):
        repo.renew_lock(
            canonical_scope="w",
            holder_instance="proc-1",
            attempt_id=chain["attempt_id"],
            attempt_generation=1,
        )


def test_expired_lock_not_handed_to_second_writer(ctx):
    """测试 12：lease 过期但旧进程可能存活 → 不直接交给第二 writer。"""
    chain, repo = ctx
    repo.acquire_locks(
        ["w"],
        holder_instance="proc-1",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
        lease_seconds=1,
    )
    expired = repo.expired_locks(now=10**18)  # 模拟未来：lease 已过期
    assert [lock["canonical_scope"] for lock in expired] == ["w"]
    # 过期 ≠ 可抢占：第二 writer 仍被 UNIQUE 拒绝，须先对账/终止旧持有者。
    with pytest.raises(RuntimeConflictError, match="资源锁冲突"):
        repo.acquire_locks(
            ["w"],
            holder_instance="proc-2",
            attempt_id=chain["attempt_id"],
            attempt_generation=1,
            workspace_epoch=1,
        )


def test_release_idempotent(ctx):
    chain, repo = ctx
    repo.acquire_locks(
        ["w"],
        holder_instance="proc-1",
        attempt_id=chain["attempt_id"],
        attempt_generation=1,
        workspace_epoch=1,
    )
    assert repo.release_locks(["w"], holder_instance="proc-1") == 1
    assert repo.release_locks(["w"], holder_instance="proc-1") == 0


# ------------------------------------------------------------------- mutation
def test_mutation_cycle(ctx):
    chain, repo = ctx
    repo.begin_mutation(canonical_scope="w", attempt_id=chain["attempt_id"])
    assert repo.mutation_for_scope("w")["state"] == "MUTATING"
    repo.mark_mutation_stable("w")
    assert repo.mutation_for_scope("w")["state"] == "STABLE"


def test_mutation_begin_conflict(ctx):
    chain, repo = ctx
    repo.begin_mutation(canonical_scope="w", attempt_id=chain["attempt_id"])
    with pytest.raises(RuntimeConflictError, match="非 STABLE"):
        repo.begin_mutation(canonical_scope="w", attempt_id=chain["attempt_id"])


def test_unscoped_mutation_is_dirty(ctx):
    """G.14：unknown/unscoped 写置 DIRTY。"""
    chain, repo = ctx
    repo.mark_mutation_dirty(
        canonical_scope="", reason="unscoped shell write", attempt_id=chain["attempt_id"]
    )
    assert [r["canonical_scope"] for r in repo.workspace_dirty()] == [""]
# ------------------------------------------------------------ claim/binding
def test_binding_reuse_same_digest(ctx, tmp_path):
    """测试 4：相同规范化 root set（digest）并发创建只得到一个 ACTIVE binding。"""
    chain, repo = ctx
    first = repo.create_binding(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        owner_id=OWNER,
        root_path=str(tmp_path / "work"),
        writable_roots=["/x/b", "/x/a"],
        roots_digest="digest-1",
    )
    second = repo.create_binding(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        owner_id=OWNER,
        root_path=str(tmp_path / "work"),
        writable_roots=["/x/a", "/x/b"],  # 顺序无关
        roots_digest="digest-1",
    )
    assert second["binding_id"] == first["binding_id"]
    assert second["status"] == "ACTIVE"


def test_claim_parent_child_overlap(ctx, tmp_path):
    """测试 5：父子路径别名冲突拒绝。"""
    chain, repo = ctx
    repo.claim_root(
        binding_id="b1",
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        root_path=str(tmp_path / "work"),
    )
    with pytest.raises(RuntimeConflictError, match=ROOT_CLAIM_CONFLICT):
        repo.claim_root(
            binding_id="b2",
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            root_path=str(tmp_path / "work" / "sub"),
        )


def test_claim_symlink_alias_rejected(ctx, tmp_path):
    """测试 5：symlink 别名指向同一物理路径 → 拒绝。"""
    chain, repo = ctx
    real = tmp_path / "real"
    real.mkdir()
    link = tmp_path / "link"
    link.symlink_to(real)
    repo.claim_root(
        binding_id="b1",
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        root_path=str(real),
    )
    with pytest.raises(RuntimeConflictError, match=ROOT_CLAIM_CONFLICT):
        repo.claim_root(
            binding_id="b2",
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            root_path=str(link),
        )


@pytest.mark.skipif(
    sys.platform != "darwin", reason="normcase 大小写归一仅对 macOS 生效"
)
def test_claim_case_alias_rejected_darwin(ctx, tmp_path):
    """测试 5（macOS）：大小写别名视为同根。"""
    chain, repo = ctx
    repo.claim_root(
        binding_id="b1",
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        root_path=str(tmp_path / "Work"),
    )
    with pytest.raises(RuntimeConflictError, match=ROOT_CLAIM_CONFLICT):
        repo.claim_root(
            binding_id="b2",
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            root_path=str(tmp_path / "work"),
        )


def test_claim_failed_migration_keeps_old_claims(ctx, tmp_path):
    """测试 6：活跃 binding 扩根失败（claims 冲突）→ 旧 claims 不转移不动摇。"""
    chain, repo = ctx
    repo.claim_root(
        binding_id="b1",
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        root_path=str(tmp_path / "work"),
    )
    with pytest.raises(RuntimeConflictError, match=ROOT_CLAIM_CONFLICT):
        repo.claim_root(
            binding_id="b2",
            agent_run_id=chain["agent_run_id"],
            attempt_id=chain["attempt_id"],
            root_path=str(tmp_path / "work" / "extend"),
        )
    assert repo.claim_for_root(str(tmp_path / "work")) is not None
    assert repo.claim_for_root(str(tmp_path / "work" / "extend")) is None


def test_supersede_updates_run_epoch(ctx, tmp_path):
    """F.1：epoch 只随 binding 迁移变，且联动 agent_runs（fence 基准）。"""
    chain, repo = ctx
    binding = repo.create_binding(
        agent_run_id=chain["agent_run_id"],
        attempt_id=chain["attempt_id"],
        owner_id=OWNER,
        root_path=str(tmp_path / "work"),
    )
    new_epoch = repo.supersede_binding(binding_id=binding["binding_id"], expected_epoch=1)
    assert new_epoch == 2
    run = repo.get_agent_run(chain["agent_run_id"])
    assert run["workspace_epoch"] == 2
    assert repo.get_binding(binding["binding_id"])["status"] == "SUPERSEDED"


# ------------------------------------------------------------------ G1 补（B.3）
# opaque ID → 框架目录 ID 映射：ID 不直接成为物理路径权威（3.txt B.3）。
def test_directory_id_for_registers_then_returns_stable(repo):
    """G1：首次查未登记 → 登记并返回 directory_id；重复查幂等返回同一值。"""
    first = repo.directory_id_for("subagent-1780127110-469bfd0e", kind="run_id")
    second = repo.directory_id_for("subagent-1780127110-469bfd0e", kind="run_id")
    assert first == second == "subagent-1780127110-469bfd0e"
    with repo._runtime_connection() as conn:
        rows = conn.execute(
            "SELECT opaque_id, id_kind, directory_id FROM id_path_mapping"
        ).fetchall()
    assert len(rows) == 1
    assert rows[0]["directory_id"] == first
    assert rows[0]["id_kind"] == "run_id"


def test_register_id_path_idempotent(repo):
    """G1：重复登记幂等，不产生第二行、不改首次登记值。"""
    a = repo.register_id_path("subagent-abc123", kind="run_id")
    b = repo.register_id_path("subagent-abc123", kind="run_id")
    assert a == b
    with repo._runtime_connection() as conn:
        count = conn.execute(
            "SELECT COUNT(*) AS n FROM id_path_mapping WHERE opaque_id = ?",
            ("subagent-abc123",),
        ).fetchone()["n"]
    assert count == 1


def test_directory_id_matches_local_validation(repo):
    """G1：DB 登记值 == 模块级拒绝式校验结果（两路接线一致，无库环境不漂移）。"""
    opaque = "subagent-1780127110-deadbeef"
    assert repo.directory_id_for(opaque, kind="run_id") == directory_id_for_opaque(
        opaque, kind="run_id"
    )


def test_invalid_id_rejected_fail_closed(repo):
    """G1：非法 ID（路径形态）→ OpaqueIdError，不落表、不返回路径段。"""
    for bad in ("../etc/passwd", "/abs/path", "a b"):
        with pytest.raises(OpaqueIdError):
            repo.register_id_path(bad, kind="run_id")
        with pytest.raises(OpaqueIdError):
            repo.directory_id_for(bad, kind="run_id")
        with pytest.raises(OpaqueIdError):
            directory_id_for_opaque(bad, kind="run_id")
    with repo._runtime_connection() as conn:
        assert conn.execute("SELECT COUNT(*) AS n FROM id_path_mapping").fetchone()["n"] == 0


def test_legacy_artifact_schema_migrates_pk_and_backfills_digest(tmp_path):
    """G2：存量库（旧 artifact_records：artifact_id 主键存 digest）打开即迁移：
    主键改名 artifact_record_id、补 content_digest 回填旧值、content_path 空
    （旧记录无 store 内容，load 回退 live 兼容）。"""
    import sqlite3

    db = tmp_path / "runtime.db"
    conn = sqlite3.connect(db)
    conn.execute(
        "CREATE TABLE artifact_records (artifact_id TEXT PRIMARY KEY, attempt_id TEXT NOT NULL, "
        "agent_run_id TEXT NOT NULL, publish_id TEXT NOT NULL DEFAULT '', rel_path TEXT NOT NULL, "
        "digest TEXT NOT NULL, size INTEGER NOT NULL DEFAULT 0, created_at REAL NOT NULL, "
        "UNIQUE(artifact_id))"
    )
    conn.execute(
        "INSERT INTO artifact_records(artifact_id, attempt_id, agent_run_id, publish_id, "
        "rel_path, digest, size, created_at) VALUES('abc123digest', 'att1', 'run1', 'pub1', "
        "'a.txt', 'abc123digest', 5, 1.0)"
    )
    conn.commit()
    conn.close()

    repo = RuntimeRepository(db)
    with repo._runtime_connection() as c:
        cols = [r["name"] for r in c.execute("PRAGMA table_info(artifact_records)").fetchall()]
        pk = [r["name"] for r in c.execute("PRAGMA table_info(artifact_records)").fetchall() if r["pk"]]
        row = c.execute(
            "SELECT artifact_record_id, content_digest, content_path FROM artifact_records"
        ).fetchone()
    assert pk == ["artifact_record_id"]  # 主键独立化
    assert "content_digest" in cols and "content_path" in cols
    assert row["artifact_record_id"] == "abc123digest"
    assert row["content_digest"] == "abc123digest"  # 旧值回填
    assert row["content_path"] == ""  # 无 store 内容 → load 回退 live


# LLM: obsfix12b：清扫要求 attempt 已终态且 ended_at>0——状态是终态但 ended_at=0 的行不在清扫
#   范围（ended_at=0 表示结束时间未落账，不能当"终态已确认"的证据；初审判定该条件缺用例）。
# 函数用途: 验证终态状态但 ended_at=0 的 attempt 下 op 不被清扫。
def test_cleanup_skips_terminal_status_with_zero_ended_at(ctx):
    chain, repo = ctx
    op = repo.create_tool_operation(
        agent_run_id=chain["agent_run_id"], attempt_id=chain["attempt_id"],
        operation_type="run_command",
    )
    repo.mark_operation_executing(op["operation_id"])
    with repo.transaction() as conn:
        conn.execute(
            "UPDATE agent_attempts SET status = 'unknown', ended_at = 0 WHERE attempt_id = ?",
            (chain["attempt_id"],),
        )

    assert repo.reconcile_superseded_attempts(now=12345.0) == []
    assert repo.get_operation(op["operation_id"])["status"] == "EXECUTING"
    assert repo.reconcile_superseded_attempts(now=12346.0) == []
    assert repo.get_operation(op["operation_id"])["status"] == "EXECUTING"
