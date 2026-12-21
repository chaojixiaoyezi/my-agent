"""合成基线的角色、历史和物理统计合同；不碰产品用户空间。"""

from __future__ import annotations

import json
import sqlite3
from types import SimpleNamespace

from scripts.bench.gateway_heap_shape import Shape, native_sse
from scripts.bench.gateway_heap_shape_metrics import sqlite_status, structured_sizes
from scripts.bench.seed_gateway_heap_runtime import make


def test_shape_history_is_written_in_product_transcript(tmp_path):
    from agent_py_agent.agent.conversation.store import ConversationStore

    fixture = Shape("history", 2, tmp_path)
    owner = SimpleNamespace(owner_id="local/main", owner_home_dir=tmp_path)
    fixture.seed_histories(tmp_path / "conv", owner)
    store = ConversationStore(tmp_path / "conv")
    assert len(fixture.ids) == 2
    for lane, thread_id in fixture.ids.items():
        assert store.threads.require(thread_id).workspace_root == str(tmp_path)
        rows = list(store.storage.message_path(thread_id).open())
        assert len(rows) == 16
        assert f"heap743-historical-note:{lane:02}:00" in rows[0]
    prompt = fixture.make_order(0, 1)
    assert len(prompt) < 200
    thread = store.threads.get_or_create(
        {
            "canonical_user_id": "admin",
            "channel_user_id": "admin",
            "channel": "chat",
            "channel_conversation_id": fixture.conversation(1),
        }
    )
    assert thread.thread_id == fixture.ids[1]


def as_tool_message(call, note):
    return {"role": "tool", "tool_call_id": call["id"], "content": note}


def out_calls(fixture, names, messages):
    return fixture.dispatch(names, messages)["tool_calls"]


def test_parent_counted_only_for_related_files_and_child_goal_is_read_only(tmp_path):
    f = Shape("children", 7, tmp_path)
    names = {"read_file", "create_subagents"}
    for wave in range(3):
        user = {"role": "user", "content": f.make_order(wave, 0)}
        calls = out_calls(f, names, [user])
        assert len(calls) == wave + 1 and all(x["function"]["name"] == "read_file" for x in calls)
        messages = [user]
        for call in calls:
            dest = json.loads(call["function"]["arguments"])["path"]
            with open(dest) as fh:
                messages.append(as_tool_message(call, fh.read()))
        if wave < 2:
            assert "bench743-complete" in f.dispatch(names, messages)["content"]
    (launch,) = out_calls(f, names, messages)
    assert launch["function"]["name"] == "create_subagents"
    items = json.loads(launch["function"]["arguments"])["items"]
    assert len(items) == 4
    assert items[0] == {
        "goal": "heap743-child=2/0/0; verify two local synthetic notes and report the result.",
        "delegation_constraints": {"permitted_tools": ["read_file"]},
    }
    kid = {"role": "user", "content": items[0]["goal"]}
    history = [kid]
    for _ in range(2):
        (call,) = out_calls(f, names, history)
        with open(json.loads(call["function"]["arguments"])["path"]) as fp:
            history.append(as_tool_message(call, fp.read()))
    assert "finished" in f.dispatch(names, history)["content"]
    assert f.summary()["shape_counts"]["child_3_turns_with_tools"] == 1


def test_multiple_native_sse_tools_preserve_argument_bytes_and_finish_marker():
    entry = {
        "tool_calls": [
            {"id": "a", "function": {"name": "read_file", "arguments": json.dumps({"path": "x" * 130})}},
            {"id": "b", "function": {"name": "read_file", "arguments": json.dumps({"path": "y" * 130})}},
        ]
    }
    sse = list(native_sse(entry, "tool_calls"))
    assert sse[-1]["choices"][0]["finish_reason"] == "tool_calls"
    assert all(x["choices"][0]["finish_reason"] is None for x in sse[:-1])
    for i, call in enumerate(entry["tool_calls"]):
        frames = [x["choices"][0]["delta"]["tool_calls"][0] for x in sse[:-1]]
        frames = [f for f in frames if f["index"] == i]
        assert len(frames) >= 3
        assert frames[0]["id"] == call["id"]
        assert "".join(x["function"]["arguments"] for x in frames) == call["function"]["arguments"]


def test_native_sqlite_seed_has_joinable_terminal_facts(tmp_path):
    (tmp_path / "app").mkdir()
    make(tmp_path, 256 * 1024)
    path = tmp_path / "seed-runtime.db"
    with sqlite3.connect(path) as conn:
        runs = conn.execute(
            "select count(*) from agent_runs a join task_runs r using(task_run_id) "
            "join agent_attempts b using (agent_run_id) where a.status=b.status and b.status='done'"
        ).fetchone()[0]
        assert runs == 4096
        assert conn.execute("select count(*) from llm_call_records").fetchone()[0] == 2 * runs
        assert conn.execute("pragma integrity_check").fetchone()[0] == "ok"


def test_process_sqlite_and_reachable_container_counts_are_distinct():
    small = b"ours" * 35
    roots = ([small, small],)
    selected = structured_sizes(roots)
    assert selected["objects"] == 2
    assert [x[-1] for x in selected["top_types"] if x[0] == "bytes"] == [1]
    amounts = sqlite_status()
    if amounts["status"] == "SQLITE_ALLOCATOR_SYMBOL_UNEXPORTED":
        assert amounts["version"] == sqlite3.sqlite_version
        assert "allocator_bytes" not in amounts
    else:
        assert amounts["status"] == "ok"
        assert amounts["allocator_bytes"][1] >= amounts["allocator_bytes"][0] >= 0
