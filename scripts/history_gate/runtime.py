"""在产品运行库中生成执行、恢复事件、工具及模型账本。"""

import hashlib
import json
import uuid
from collections import Counter
from datetime import date

from agent_py_agent.agent.agent_core.model.llm_metrics import _record_database
from agent_py_agent.agent.llm_scale.cost_ledger import local_cost_ledger
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.agent.runtime_db.history_retention import _retire_verdicts
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from scripts.prod_scale_fixture.databases import _join_counts, _table_count, _tables

from .history import Task, digest, spread


def cost_ledger(base, now):
    """沿用产品短连接不做关闭检查点的写法，留下已提交、尚未回填的真实 WAL。"""
    folder = base.system_metrics_dir
    folder.mkdir(parents=True, exist_ok=True)
    ledger = local_cost_ledger(folder)
    day = date.fromtimestamp(now - 86400).isoformat()
    for _ in range(300):
        ledger._persist({(base.owner_id, day): 1.0})
    total = ledger.tenant_cost(base.owner_id)
    size = (folder / "local-model-cost.sqlite3-wal").stat().st_size
    if total != 300 or not 1_100_000 <= size <= 1_400_000:
        raise ValueError(f"{folder} 成本账应为 300 且 WAL 约 1.2 MB，实有 {total}、{size} 字节")
    return size


# 函数用途: 根执行和子执行共享 task_run，子执行另有独立的委派和尝试。
def executions(conn, owner, tasks, count):
    conn.executemany("INSERT INTO tasks(task_id,owner_id,thread_id,conversation_task_id,goal,created_at,updated_at)"
                     " VALUES (?,?,?,?,?,?,?)",
                     ((t.key, owner.owner_id, t.thread, t.key if t.thread else "", "请确认", t.stamp, t.stamp + 1)
                      for t in tasks))
    runs = [t for t in tasks if t.run]
    children = Counter(spread(runs, count - len(runs)))
    attempts = []
    for task in runs:
        at = task.stamp
        conn.execute("INSERT INTO task_runs(task_run_id,task_id,status,created_at,updated_at,closed_at)"
                     " VALUES (?,?,'done',?,?,?)", (task.run, task.key, at, at + 1, at + 1))
        for child in range(1 + children[task]):
            agent = task.name("agentrun", child)
            attempt = task.name("attempt", child)
            parent = task.name("agentrun") if child else ""
            delegation = task.name("delegation", child) if child else ""
            run_id = task.name("subagent", child) if child else task.key
            conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,parent_agent_run_id,delegation_id,run_id,"
                         "role,status,current_attempt_id,current_attempt_generation,created_at,updated_at)"
                         " VALUES (?,?,?,?,?,?,'done',?,1,?,?)",
                         (agent, task.run, parent, delegation, run_id, "worker" if child else "main", attempt, at, at + 1))
            conn.execute("INSERT INTO agent_attempts(attempt_id,agent_run_id,attempt_generation,status,started_at,"
                         "ended_at,metadata_json) VALUES (?,?,1,'done',?,?,?)",
                         (attempt, agent, at, at + 1, json.dumps({"invocation_source": "gateway", "task_id": task.key})))
            if child:
                conn.execute("INSERT INTO delegations(delegation_id,parent_agent_run_id,child_agent_run_id,"
                             "child_attempt_id,created_at) VALUES (?,?,?,?,?)", (delegation, parent, agent, attempt, at))
            attempts.append((task, agent, attempt))
    return attempts


def recoveries(repo, conn, owner, count, now):
    """另建没有会话绑定的旧任务，保留原有会话和执行间的全部链接。"""
    tasks = []
    for i in range(count):
        at = now - (58 - i * 38 / (count - 1)) * 86400 - 1
        key = "gwreq-msg-" + digest("recovery", i, 32)
        tasks.append(Task("", key, at, f"taskrun-{int(at)}-{digest(key, i, 64)}", None))
    attempts = executions(conn, owner, tasks, count)
    # 产品恢复入口只取当前时间。按其事件格式回填历史时间，由原触发器维护待办。
    payload = json.dumps({"status": "recovered", "operator": "foreground-user-turn",
                          "effect_disposition": "abandoned", "reason": "前台恢复后尚未交接",
                          "run_status_before": "unknown", "run_status_after": "created"})
    for task, agent, attempt in attempts:
        conn.execute("UPDATE agent_attempts SET status='recovered' WHERE attempt_id=?", (attempt,))
        conn.execute("INSERT INTO runtime_events(event_id,event_type,attempt_id,agent_run_id,task_run_id,"
                     "payload_json,created_at) VALUES (?,'attempt_recovered',?,?,?,?,?)",
                     (uuid.uuid4().hex, attempt, agent, task.run, payload, task.stamp + 1))
    pending = [r[0] for r in conn.execute("SELECT attempt_id FROM pending_foreground_recoveries")]
    events = repo._foreground_recovery_events_conn(conn, attempt_ids=pending)
    return sum(1 for row in events if not row["thread_id"] and not row["delivered_event_id"])


def operations(conn, attempts, count, protected, now):
    # 一次尝试中有一条待核实，整次尝试都要保留。表头每次单独一条，使可删分界精确。
    per_run, extra = divmod(count - protected, len(attempts) - protected)
    for i, (task, agent, attempt) in enumerate(attempts):
        high = 1 if i < protected else per_run + int(i - protected < extra)
        for gen in range(1, high + 1):
            op = digest(attempt, gen, 32)
            at = task.stamp + gen / (high + 1)
            outcome = {"task_id": task.key, "idempotency_key": "idem:operation:" + op[:24],
                       "result": {"ok": True, "handler_executed": True, "effect_outcome": "committed",
                                  "error_code": "", "output": "history"}}
            if i < protected:
                outcome["result"].update(ok=False, effect_outcome="unknown", error_code="TOOL_TIMEOUT", output="")
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,handler_started_at,settled_at,"
                         "outcome_json,created_at,updated_at) VALUES (?,?,?,1,?,'run_command',?,?,?,?,?,?)",
                         ("tool_operation:" + op, agent, attempt, gen, "FAILED" if i < protected else "SUCCEEDED",
                          at, at, json.dumps(outcome), at, at))
        conn.execute("INSERT INTO attempt_tool_generations(attempt_id,high_water) VALUES (?,?)", (attempt, high))
    if protected:
        rows = conn.execute("SELECT rowid,operation_id,status,settled_at,agent_run_id FROM tool_operations "
                            "ORDER BY rowid LIMIT ?", (protected + 1,)).fetchall()
        verdicts = _retire_verdicts(conn, rows, cutoff=now - 30 * 86400, held=())
        if [verdicts[row[1]] for row in rows] != [("keep", "recovery_pending")] * protected + [("deletable", "")]:
            raise ValueError(f"工具账表头应有 {protected} 条到龄待核实记录，其后第一条应可删除")


# 函数用途: 按任务分配模型调用，满表时只保留最近的调用，记录号由调用号重新计算。
def model_calls(conn, owner, tasks, count):
    per_task = Counter(spread(tasks, count)) if count >= len(tasks) else Counter(tasks[len(tasks) - count:])
    turns = []
    for task in tasks:
        calls = per_task[task]
        for j in range(calls):
            call = digest(task.key + "/model", j, 32) + ":attempt-1:" + digest(task.key, j, 8)
            record = "llm-" + hashlib.sha256(call.encode()).hexdigest()
            at = task.stamp + j / calls
            meta = {"attempt_id": task.name("attempt")} if task.run else {}
            conn.execute("INSERT INTO llm_call_records(record_id,call_id,owner_id,request_id,run_id,task_id,thread_id,"
                         "model,backend,purpose,status,input_tokens,output_tokens,latency_ms,metadata_json,started_at,"
                         "finished_at,created_at) VALUES (?,?,?,?,?,?,?,'echo','echo','main','completed',100,10,1,?,?,?,?)",
                         (record, call, owner.owner_id, task.key, task.key, task.key, task.thread, json.dumps(meta),
                          at, at + .001, at + .001))
        turns.append({"turn_id": task.key, "created_at": str(task.stamp + 1), "input_tokens": max(1, calls) * 100,
                      "output_tokens": max(1, calls) * 10, "tool_tokens": 0, "turn_total": max(1, calls) * 110})
    return turns


# 函数用途: 复用产品的轮次编码、累计器和旧读投影，避免启动时从空账本重新开始。
def token_ledger(home, turns):
    root = "memory_archive/tokens"
    path = home / root / "myagent.json"
    kept_files.active_ref(path)
    tokens._ensure_token_turns_active(home, root, path.parent)
    summary = {"session_id": "myagent", "turn_count": 0, "cumulative_tokens": 0, "created_at": ""}
    with kept_files.transaction(home, scope="user") as conn:
        for turn in turns:
            tokens._insert_runtime_token_turn(conn, root, "myagent", summary, turn)
        tokens._upsert_runtime_token_summary(conn, root, "myagent", summary)
        projection = tokens._token_projection(summary, turns[-1])
        kept_files.write(path, json.dumps(projection).encode(), mtime_ns=int(float(summary["created_at"]) * 1e9))


# 函数用途: 启用原表和全部索引，事务内逐项核验插入数量和跨表关联。
def populate(owner, tasks, plan, now):
    home = owner.home_dir
    repo = RuntimeRepository(home / "runtime.db")
    orphan_count = plan["foreground_recoveries"]
    with _record_database(home) as conn:
        recovered = recoveries(repo, conn, owner, orphan_count, now) if orphan_count else 0
        attempts = executions(conn, owner, tasks, plan["attempts"])
        operations(conn, attempts, plan["tool_operations"], plan["protected_tools"], now)
        turns = model_calls(conn, owner, tasks, plan["model_calls"])
        expected = {"tasks": plan["task_records"], "task_runs": plan["task_runs"], "agent_runs": plan["attempts"],
                    "agent_attempts": plan["attempts"], "tool_operations": plan["tool_operations"],
                    "llm_call_records": plan["model_calls"], "threadlist_entries": plan["conversations"],
                    "delegations": plan["attempts"] - plan["task_runs"]}
        for name in ("tasks", "task_runs", "agent_runs", "agent_attempts"):
            expected[name] += orphan_count
        expected["pending_foreground_recoveries"] = orphan_count
        actual = {name: _table_count(conn, "main", name) for name in expected}
        if expected != actual:
            raise ValueError(f"{home} 运行库计数不匹配，期望 {expected}，实有 {actual}")
        for relation, matched in _join_counts(conn, "main", _tables(conn), "runtime.db").items():
            table = relation.split(".")[0]
            if table in expected and matched != actual[table]:
                raise ValueError(f"{home} 关联缺失 {relation}，仅匹配 {matched} 条")
    token_ledger(home, turns)
    return {"task_runs": actual["task_runs"] - recovered, "attempts": actual["agent_attempts"] - recovered,
            "foreground_recoveries": recovered, "protected_tools": plan["protected_tools"],
            "tool_operations": actual["tool_operations"], "model_calls": actual["llm_call_records"]}
