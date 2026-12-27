"""退回 1208 时，写回旧文件的是另起的一个命令：它没有声明自己会写。刚升级、旧文件只接到一半时退回，也不能少东西、不能拒绝。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import ExitStack
from pathlib import Path

import pytest

from agent_py_agent.agent.conversation.store_usage import ModelUsageStore
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.tests._old_release_trees import child, release_1208

KEPT_VIEW = False
_ROOT = Path(__file__).resolve().parents[2]

# 和退回命令一样：新开一个进程，什么都没声明，把这个人的内容写回旧文件。
_WAY_BACK = """
import json, sys
from pathlib import Path
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli.kept_export import count_person, export_person
home = Path(sys.argv[1])
assert not kept_files.is_writable_process()
try:
    export_person(home)
    print(json.dumps({"refused": "", "left": list(count_person(home))}))
except ValueError as exc:
    print(json.dumps({"refused": str(exc), "left": []}))
assert not kept_files.is_writable_process()
"""

_OLD_ROUNDS = """
from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector
home, action = Path(sys.argv[1]), sys.argv[2]
inspector = TaskCallInspector(home, owner_id="o1")
if action == "write":
    for task, data in json.loads(sys.argv[3]):
        inspector.append_round(task, data, create_if_missing=True)
print(json.dumps({task: [row["round_id"] for row in inspector.get_task_call_page(task)["rounds"]] for task in ("old", "asked")}))
"""

_OLD_USAGE = """
from agent_py_agent.agent.conversation.store_usage import ModelUsageStore
folder, requests, threads = Path(sys.argv[1]), json.loads(sys.argv[2]), json.loads(sys.argv[3])
store = ModelUsageStore(folder, require_thread=lambda tid: tid, update_thread_atomic=None)
for request in requests:
    store.append_once(request)
store.wait_window_sources()
for _step in range(20):
    if store.prepare_window_sources(limit=16)["coverage"] == "complete":
        break
print(json.dumps({"events": {tid: [event.event_id for event in store.events_report(tid)[0]] for tid in threads},
                  "errors": [error for tid in threads for error in store.events_report(tid)[1]],
                  "window": sorted(tid for tid, _ in store.window_source_plan().rows())}))
"""


def _way_back(home: Path) -> dict:
    kept_files.close_connections(home, scope="user")
    env = {name: os.environ[name] for name in ("PATH", "HOME", "TMPDIR") if name in os.environ}
    done = subprocess.run([sys.executable, "-B", "-c", _WAY_BACK, str(home)], cwd=home, capture_output=True, text=True,
                          env={**env, "PYTHONPATH": str(_ROOT)}, timeout=60, check=False)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


def _round(task: str, number: int) -> dict:
    return {"round_id": f"{task}-{number}", "run_id": f"run-{task}", "root_run_id": f"run-{task}", "thread_id": "t1",
            "model": "m", "backend": "echo", "status": "finished", "started_at": 1000.0 + number, "duration_ms": 5.0,
            "prompt_tokens": 100 + number, "completion_tokens": 7, "cached_tokens": 40}


def _request(thread: str, ordinal: int) -> dict:
    return {"thread_id": thread, "event_id": f"{thread}-e{ordinal}", "request_id": "r", "source": "main",
            "now": float(ordinal + 1), "model_calls": {"schema": "model_call_summary.v1", "physical_model_attempt_count": 1}}


@pytest.fixture
def home(tmp_path):
    folder = tmp_path / "home" / "owners" / "local" / "main"
    folder.mkdir(parents=True, mode=0o700)
    yield folder
    kept_files.close_connections(folder, scope="user")


@pytest.mark.parametrize("taken_over", [False, True])
def test_the_last_rounds_come_back_and_the_old_index_keeps_what_it_had(home, taken_over):
    old = release_1208()
    assert child(old, _OLD_ROUNDS, home, "write", json.dumps([["old", _round("old", n)] for n in (1, 2)]))["old"] == ["old-1", "old-2"]
    kept_files.write(home / "conversations" / "threads" / "x.json", b"{}")  # 升级后这个人已经用上库了
    inspector = TaskCallInspector(home, owner_id="o1")
    if taken_over:
        assert len(inspector.get_task_call_page("old")["rounds"]) == 2
    for number in (1, 2, 3):
        inspector.note_round("asked", _round("asked", number))
    with kept_files.read_connection(home, scope="user") as conn:
        assert conn.execute("SELECT count(*) FROM telemetry_rounds_waiting").fetchone()[0] == 3

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    assert child(old, _OLD_ROUNDS, home, "read") == {"old": ["old-1", "old-2"], "asked": ["asked-1", "asked-2", "asked-3"]}
    assert len(inspector.get_task_call_page("asked")["rounds"]) == 3, "再升级回来也还在"


@pytest.fixture
def usage(home):
    return ModelUsageStore(home / "conversations" / "model_usage", require_thread=lambda tid: tid, update_thread_atomic=None)


def test_usage_that_is_only_partly_taken_over_does_not_stop_the_way_back(home, usage):
    threads = [f"t{number}" for number in range(6)]
    requests = [_request(tid, ordinal) for tid in threads for ordinal in (1, 2)]
    folder = home / "conversations" / "model_usage"
    before = child(release_1208(), _OLD_USAGE, folder, json.dumps(requests), json.dumps(threads))
    assert before["window"] == threads and before["errors"] == []
    (folder / "strange.jsonl").symlink_to("nowhere")  # 一份永远接不进来的，也只是留在原处

    step = usage.prepare_window_sources(limit=4)
    assert step["coverage"] == "partial" and "pending_adoption" in {error["code"] for error in step["errors"]}
    assert sorted(path.name for path in folder.glob("t*.jsonl")) and not (folder / "t0.jsonl").exists()

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    (folder / "strange.jsonl").unlink()
    assert child(release_1208(), _OLD_USAGE, folder, "[]", json.dumps(threads)) == before
    assert [usage.summary(tid)["event_count"] for tid in threads] == [2] * 6, "再升级回来，一条不少、不重"


def test_a_conversation_with_two_accounts_keeps_the_other_one_beside_it(home, usage):
    usage.append_once(_request("both", 1))
    folder = home / "conversations" / "model_usage"
    kept_files.close_connections(home, scope="user")
    kept_files._CHECKED_LEGACY_FAMILIES.clear()  # 换了一个进程
    child(release_1208(), _OLD_USAGE, folder, json.dumps([_request("another", 1), _request("both", 9)]), '["both"]')
    assert usage.prepare_window_sources(limit=1)["errors"][0]["code"] == "pending_adoption"
    old = (folder / "both.jsonl").read_bytes()

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    (aside,) = folder.glob("both.jsonl.older-*")
    assert aside.read_bytes() == old
    answer = child(release_1208(), _OLD_USAGE, folder, "[]", '["another", "both"]')
    assert answer["window"] == ["another", "both"] and answer["errors"] == []
    assert b'"both-e1"' in (folder / "both.jsonl").read_bytes()
    assert runtime_db_path(home).exists()


_OLD_EVENTS = """
from agent_py_agent.agent.conversation.store_usage import ModelUsageStore, _thread_model_usage_event
store = ModelUsageStore(Path(sys.argv[1]), require_thread=lambda tid: tid, update_thread_atomic=None)
for request in json.loads(sys.argv[2]):
    store.append_once(request)
for request in json.loads(sys.argv[3]):  # 账本大到要封存
    store._append_indexed(_thread_model_usage_event(request), max_bytes=1)
events, errors = store.events_report("t0")
print(json.dumps([[event.event_id for event in events], errors, store.summary("t0")["event_count"]]))
"""


@pytest.mark.parametrize("gone", [(), ("t0.jsonl",), ("archive/t0/manifest.json",),
                                  ("archive/t0/manifest.json", "archive/t0/seg-000001.jsonl")])
def test_going_back_before_the_originals_are_gone_counts_every_call_once(home, usage, monkeypatch, gone):
    """刚升级、原件还没收完（或者正收到一半），他又说了话，这时退回：旧版读到的每一笔都只有一次。"""
    folder, old = home / "conversations" / "model_usage", release_1208()
    child(old, _OLD_EVENTS, folder, json.dumps([_request("t0", 1)]), json.dumps([_request("t0", 2)]))
    child(old, _OLD_EVENTS, folder, json.dumps([_request("t0", 3)]), "[]")
    assert (folder / "archive/t0/manifest.json").is_file() and (folder / "archive/t0/seg-000001.jsonl").is_file()
    with monkeypatch.context() as patch:
        patch.setattr(kept_files.OlderFiles, "retire", lambda _older: True)  # 收原件的那一步还没轮到
        assert usage.summary("t0")["event_count"] == 3
        usage.append_once(_request("t0", 4))
    for name in gone:
        (folder / name).unlink()

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    assert child(old, _OLD_EVENTS, folder, "[]", "[]") == [[f"t0-e{n}" for n in (1, 2, 3, 4)], [], 4]
    assert not list(folder.rglob("*.older-*"))
    assert usage.summary("t0")["event_count"] == 4, "再升级回来，一条不少、不重"


def test_upgrading_again_right_after_the_way_back_finds_the_whole_sealed_ledger(home, usage, monkeypatch):
    """封存段都收走了、空架子还在时退回，旧版一次都没打开那个会话就再升级：不能当成一份丢了清单的封存账。"""
    folder, old = home / "conversations" / "model_usage", release_1208()
    child(old, _OLD_EVENTS, folder, json.dumps([_request("t0", 1)]), json.dumps([_request("t0", 2)]))
    with monkeypatch.context() as patch:
        patch.setattr(kept_files.OlderFiles, "retire", lambda _older: True)
        assert usage.summary("t0")["event_count"] == 2
    archive = folder / "archive/t0"
    for path in archive.iterdir():
        path.unlink()
    (archive / "manifest.json.lock").touch()

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    assert not archive.exists() and usage.summary("t0")["event_count"] == 2


_OLD_TOKENS = """
from agent_py_agent.agent.memory_archive import tokens
home, turns = Path(sys.argv[1]), json.loads(sys.argv[2])
for turn in turns:
    tokens.append_session_token_usage(home, usage=tokens.TurnTokenUsage("s1", turn, 2, 3, 0, "2026-01-01"))
whole = tokens.materialize_session_token_ledger_json(home, "s1")
print(json.dumps([[turn["turn_id"] for turn in whole["turns"]], whole["cumulative_tokens"]]))
"""


@pytest.mark.parametrize("broken", [False, True])
def test_a_session_ledger_whose_original_is_still_there_does_not_stop_the_way_back(home, monkeypatch, broken):
    """原件还没收走就又说了话，或者原件当年就是坏的、一直没接：都退得回去，坏的那份原样留着。"""
    from agent_py_agent.agent.memory_archive import tokens

    old, original = release_1208(), home / "memory_archive" / "tokens" / "s1.sqlite3"
    assert child(old, _OLD_TOKENS, home, '["r1", "r2"]') == [["r1", "r2"], 10]
    if broken:
        original.write_bytes(b"not a database at all")
    with kept_files.writable_process_scope(True), monkeypatch.context() as patch, ExitStack() as refused:
        patch.setattr(kept_files.OlderFiles, "retire", lambda _older: True)
        if broken:
            refused.enter_context(pytest.raises(ValueError, match="TOKEN_LEDGER_SQLITE_REQUIRED"))
        tokens.append_session_token_usage(home, usage=tokens.TurnTokenUsage("s1", "r3", 2, 3, 0, "2026-01-02"))

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    assert not list(original.parent.glob("*.sqlite3.older-*"))
    if broken:
        assert original.read_bytes() == b"not a database at all"
    else:
        assert child(old, _OLD_TOKENS, home, "[]") == [["r1", "r2", "r3"], 15]


def test_a_view_that_cannot_be_read_does_not_stop_the_way_back(home):
    """会话账旁边那份给人看的 JSON 读不了：改名留在旁边，写上库里这一份，别人照样退得回去。"""
    from agent_py_agent.agent.memory_archive import tokens

    with kept_files.writable_process_scope(True):
        tokens.append_session_token_usage(home, usage=tokens.TurnTokenUsage("s1", "r1", 2, 3, 0, "2026-01-02"))
    view = home / "memory_archive" / "tokens" / "s1.json"
    view.parent.mkdir(parents=True, exist_ok=True)
    view.write_text("someone else's")
    view.chmod(0)

    assert _way_back(home) == {"refused": "", "left": [0, 0]}

    (aside,) = view.parent.glob("s1.json.older-*")
    aside.chmod(0o600)
    assert aside.read_text() == "someone else's"
    assert child(release_1208(), _OLD_TOKENS, home, "[]") == [["r1"], 5]
