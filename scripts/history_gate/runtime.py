"""在产品创建的运行库中批量填入已经结清的执行、工具和模型账本。"""

import hashlib
import json
from collections import Counter

from agent_py_agent.agent.agent_core.model.llm_metrics import _record_database
from agent_py_agent.agent.memory_archive import tokens
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.user_space import kept_files
from scripts.prod_scale_fixture.databases import _join_counts, _table_count, _tables

from .history import digest, spread


# 函数用途: 根执行和子执行共享 task_run，子执行另有独立的委派和尝试。
def executions(conn, owner, tasks, count):
    conn.executemany("INSERT INTO tasks(task_id,owner_id,thread_id,conversation_task_id,goal,created_at,updated_at)"
                     " VALUES (?,?,?,?,?,?,?)",
                     ((t.key, owner.owner_id, t.thread, t.key, "请确认", t.stamp, t.stamp + 1) for t in tasks))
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


# 函数用途: 每次尝试内代次递增，最后一条与高水位一致，不带执行权或活动租约。
def operations(conn, attempts, count):
    for i, (task, agent, attempt) in enumerate(attempts):
        high = count // len(attempts) + int(i < count % len(attempts))
        for gen in range(1, high + 1):
            op = digest(attempt, gen, 32)
            at = task.stamp + gen / (high + 1)
            outcome = {"task_id": task.key, "idempotency_key": "idem:operation:" + op[:24],
                       "result": {"ok": True, "handler_executed": True, "effect_outcome": "committed",
                                  "error_code": "", "output": "history"}}
            conn.execute("INSERT INTO tool_operations(operation_id,agent_run_id,attempt_id,attempt_generation,"
                         "tool_operation_generation,operation_type,status,handler_started_at,settled_at,"
                         "outcome_json,created_at,updated_at) VALUES (?,?,?,1,?,'run_command','SUCCEEDED',?,?,?,?,?)",
                         ("tool_operation:" + op, agent, attempt, gen, at, at, json.dumps(outcome), at, at))
        conn.execute("INSERT INTO attempt_tool_generations(attempt_id,high_water) VALUES (?,?)", (attempt, high))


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
def populate(owner, tasks, plan):
    home = owner.home_dir
    RuntimeRepository(home / "runtime.db")
    with _record_database(home) as conn:
        attempts = executions(conn, owner, tasks, plan["attempts"])
        operations(conn, attempts, plan["tool_operations"])
        turns = model_calls(conn, owner, tasks, plan["model_calls"])
        expected = {"tasks": plan["task_records"], "task_runs": plan["task_runs"], "agent_runs": plan["attempts"],
                    "agent_attempts": plan["attempts"], "tool_operations": plan["tool_operations"],
                    "llm_call_records": plan["model_calls"], "threadlist_entries": plan["conversations"],
                    "delegations": plan["attempts"] - plan["task_runs"]}
        actual = {name: _table_count(conn, "main", name) for name in expected}
        if expected != actual:
            raise ValueError(f"{home} 运行库计数不匹配，期望 {expected}，实有 {actual}")
        for relation, matched in _join_counts(conn, "main", _tables(conn), "runtime.db").items():
            table = relation.split(".")[0]
            if table in expected and matched != actual[table]:
                raise ValueError(f"{home} 关联缺失 {relation}，仅匹配 {matched} 条")
    token_ledger(home, turns)
    return {"task_runs": actual["task_runs"], "attempts": actual["agent_attempts"],
            "tool_operations": actual["tool_operations"], "model_calls": actual["llm_call_records"]}
