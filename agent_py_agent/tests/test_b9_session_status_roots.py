import threading
import time
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.gateway_parts import session_status_roots
from agent_py_agent.tests import test_conveyor_m21_turn_stop as m21

m21_gateway = m21.gateway

SCOPE = SimpleNamespace(channel="feishu", user_id="actor", conversation_id="session")
BINDING = ["feishu", "actor", "session"]
HOME = SimpleNamespace(owner_id="local/main", owner_home_dir="/test/owner")


def _thread(name, *, predecessor=None, successor=None):
    binding = SimpleNamespace(channel=SCOPE.channel, channel_user_id=SCOPE.user_id,
                              channel_conversation_id=SCOPE.conversation_id)
    metadata = {}
    if successor:
        metadata.update(succession_binding=BINDING, successor_thread_id=successor)
    if predecessor:
        metadata.update(predecessor_binding=BINDING, predecessor_thread_id=predecessor)
    return SimpleNamespace(thread_id=name, owner_id=HOME.owner_id, owner_home=HOME.owner_home_dir,
                           channel_bindings=(binding,), metadata=metadata)


class _Threads:
    def __init__(self):
        self.head = _thread("head", predecessor="middle")
        self.middle = _thread("middle", predecessor="old", successor="head")
        self.old = _thread("old", successor="middle")
        self.rows = {"head": self.head, "middle": self.middle, "old": self.old}
        self.binding_head = "head"
        self.reads = []

    def _read_binding_report(self, key):
        return self.binding_head, None

    def load_report(self, thread_id):
        self.reads.append(thread_id)
        return self.rows.get(thread_id), None


@pytest.mark.parametrize("field", ["owner_id", "owner_home", "channel", "channel_user_id",
                                   "channel_conversation_id", "published_edge"])
def test_corrupt_middle_rejects_history(field):
    threads = _Threads()
    if field.startswith("owner_"):
        setattr(threads.middle, field, "foreign")
    elif field == "published_edge":
        threads.middle.metadata["successor_thread_id"] = "elsewhere"
    else:
        setattr(threads.middle.channel_bindings[0], field, "foreign")
    rows, gap = session_status_roots.status_lineage(threads, SCOPE, HOME)
    assert rows == (threads.head,) and gap in {"STATUS_ROOTS_SCOPE_CONFLICT", "STATUS_ROOTS_LINEAGE_CONFLICT"}
    assert threads.reads == ["head", "middle"]


def test_missing_middle_leaves_only_verified_head():
    threads = _Threads()
    del threads.rows["middle"]
    assert session_status_roots.status_lineage(threads, SCOPE, HOME) == (
        (threads.head,), "STATUS_ROOTS_PREDECESSOR_MISSING",
    )
    assert threads.reads == ["head", "middle"]


def test_lineage_budget_keeps_only_verified_prefix(monkeypatch):
    threads = _Threads()
    monkeypatch.setattr(session_status_roots, "STORAGE_LANE_SLICE_ENTRIES", 2)
    assert session_status_roots.status_lineage(threads, SCOPE, HOME) == (
        (threads.head, threads.middle), "STATUS_ROOTS_LINEAGE_BUDGET",
    )
    assert threads.reads == ["head", "middle"]


def test_old_binding_index_resolves_same_chain():
    threads = _Threads()
    threads.binding_head = "old"
    assert session_status_roots.status_lineage(threads, SCOPE, HOME) == (
        (threads.head, threads.middle, threads.old), "",
    )
    assert threads.reads == ["old", "middle", "head"]


def test_elapsed_lineage_budget_never_follows_unverified_successor(monkeypatch):
    threads = _Threads()
    threads.binding_head = "old"
    ticks = iter((0, (session_status_roots.STORAGE_LANE_SLICE_MS + 1) / 1_000))
    monkeypatch.setattr(session_status_roots, "time", SimpleNamespace(monotonic=lambda: next(ticks)))
    assert session_status_roots.status_lineage(threads, SCOPE, HOME) == ((), "STATUS_ROOTS_LINEAGE_BUDGET")
    assert threads.reads == ["old"]


def test_roots_match_only_proven_threads_and_typed_claims(monkeypatch):
    threads = _Threads()
    for thread in threads.rows.values():
        thread.title = thread.thread_id
        thread.active_task_ids = ()
    threads.middle.active_task_ids = ("task-main", "task-child")
    process_reads = []

    def claim(thread_id):
        task = f"task-{thread_id}"
        authority = {
            "schema_version": "conversation_claim_execution.v1", "claim_id": f"claim-{thread_id}",
            "task_id": task, "invocation_run_id": f"turn-{thread_id}", "run_id": f"run-{thread_id}",
            "agent_run_id": "agent-run", "attempt_id": "attempt",
        }
        return {"claim_id": authority["claim_id"], "task_id": task,
                "runtime_authority": authority, "started_at": 1}, None

    def link(thread, task):
        if thread != "middle" or task not in ("task-main", "task-child"):
            return None, None
        return SimpleNamespace(task_id=task, status="active", created_at=1, metadata={}), None

    def process_view(home, threads, _deadline):
        process_reads.append((home.owner_home_dir, tuple(threads), home.owner_id))
        return [SimpleNamespace(thread_id="middle", alive=True, started_at=1,
                                run_id="process-middle", session_id="session-middle")], ""

    dispatch = SimpleNamespace(task_id="task-middle", target_thread_id="middle",
                               status="accepted", conversation_request_id="turn-middle")
    store = SimpleNamespace(threads=threads, claims=SimpleNamespace(load_report=claim),
                            session_tasks=SimpleNamespace(load=lambda task: dispatch if task == "task-middle" else None),
                            tasks=SimpleNamespace(link_report=link))
    monkeypatch.setattr(session_status_roots, "_claim_is_current", lambda *_: True)
    monkeypatch.setattr(session_status_roots, "runtime_paths_for_agent", lambda *_: {"subagent_workspace": "/test/runs"})
    monkeypatch.setattr(session_status_roots, "conversation_task_parent_id",
                        lambda _, task: "task-main" if task == "task-child" else "")
    monkeypatch.setattr(session_status_roots, "_status_processes", process_view)
    lineage, gap = session_status_roots.status_lineage(threads, SCOPE, HOME)
    assert not gap
    rows, gap = session_status_roots.collect_status_roots(
        store, SCOPE, HOME, None, lineage, lineage_gap="", max_task_links=32,
    )
    assert not gap and process_reads == [(HOME.owner_home_dir, ("middle", "old"), HOME.owner_id)]
    assert [(row["thread_id"], row["kind"], row["run_ids"]) for row in rows] == [
        ("middle", "main", ["task-main"]), ("middle", "dispatch", ["run-middle"]),
        ("old", "wake", ["run-old"]), ("middle", "process", ["process-middle"]),
    ]

    del threads.rows["middle"]
    assert session_status_roots.collect_status_roots(
        store, SCOPE, HOME, None, lineage, lineage_gap="", max_task_links=32,
    ) == ([], "STATUS_ROOTS_LINEAGE_CHANGED")


def test_process_budget_counts_directory_entries_before_record_reads(tmp_path, monkeypatch):
    owner_home = tmp_path / "owners/local/main"
    root = tmp_path / "sessions"
    root.mkdir()
    for i in range(8):
        (root / f"bg-{i}.json").touch()
    reads = []
    monkeypatch.setattr(session_status_roots, "process_session_store_root", lambda *_: root)
    monkeypatch.setattr(session_status_roots, "STORAGE_LANE_SLICE_ENTRIES", 2)
    monkeypatch.setattr(session_status_roots, "_file_snapshot", lambda _root, session, _home:
                        (reads.append(session), SimpleNamespace(error="", payload={"thread_id": "outside"}))[1])
    home = SimpleNamespace(owner_home_dir=owner_home, owner_id="local/main")
    rows, gap = session_status_roots._status_processes(home, {"inside": None}, float("inf"))
    assert rows == [] and gap == "STATUS_ROOTS_SOURCE_BUDGET"
    assert len(reads) == 2


def test_process_sources_include_fixed_legacy_directories_with_unindexed_gap(tmp_path, monkeypatch):
    owner_home = tmp_path / "owners/local/main"
    normal = tmp_path / "normal"
    roots = [normal, owner_home / "workspace/runtime/processes/sessions",
             owner_home / ".background_jobs/process_sessions"]
    for i, root in enumerate(roots):
        root.mkdir(parents=True)
        (root / f"bg-{i}.json").touch()

    monkeypatch.setattr(session_status_roots, "process_session_store_root", lambda *_: normal)
    monkeypatch.setattr(session_status_roots, "_file_snapshot", lambda _root, session, _home:
                        SimpleNamespace(error="", payload={"thread_id": "inside", "session_id": session}))
    monkeypatch.setattr(session_status_roots, "_summary", lambda _root, payload:
                        SimpleNamespace(alive=True, session_id=payload["session_id"]))
    home = SimpleNamespace(owner_home_dir=owner_home, owner_id="local/main")
    rows, gap = session_status_roots._status_processes(home, {"inside": None}, float("inf"))
    assert [row.session_id for row in rows] == ["bg-0", "bg-1", "bg-2"]
    assert gap == "STATUS_ROOTS_PROCESS_DYNAMIC_SCOPE_UNINDEXED"


def test_process_owner_mismatch_closes_before_opening_source(tmp_path, monkeypatch):
    home = SimpleNamespace(owner_home_dir=tmp_path / "owners/local/main", owner_id="local/foreign")
    monkeypatch.setattr(session_status_roots, "_directory_stat_key",
                        lambda *_: pytest.fail("owner mismatch opened a process directory"))
    assert session_status_roots._status_processes(home, {"inside": None}, float("inf")) == (
        [], "STATUS_ROOTS_PROCESS_OWNER_MISMATCH",
    )


def test_status_current_head_survives_bad_predecessor(m21_gateway):
    earlier = m21._thread(m21_gateway)
    assert m21._control(m21_gateway, "/new", "status-scope-successor")[0] == 200
    current = m21._thread(m21_gateway)
    threads = m21_gateway[0].conversation_store.threads
    threads.update_atomic(current.thread_id, lambda row: replace(row, compact_generation=17))
    threads.update_atomic(earlier.thread_id, lambda row: replace(row, channel_bindings=()))
    code, result = m21._control(m21_gateway, "/status", "status-bad-predecessor")
    assert code == 200 and result["ok"], result
    status = result["task_status"]
    assert status["compact_generation"] == 17
    assert status["background_roots"] == []
    assert status["background_roots_coverage"] == "partial"
    assert status["background_roots_gap"] == "STATUS_ROOTS_SCOPE_CONFLICT"


@pytest.mark.parametrize("scope_conflict", [False, True])
def test_post_stop_status_checks_bound_head_after_lineage_deadline(m21_gateway, monkeypatch, scope_conflict):
    from agent_py_agent.agent.conversation.store_threads import ThreadStore
    from agent_py_agent.agent.gateway_parts import control_service

    agent, paths, _ = m21_gateway
    thread = m21._thread(m21_gateway)
    m21._queued(m21_gateway, thread, "lineage-deadline")
    code, stopped = m21._post(m21_gateway, "/client/turn-stop", {
        "scope": "session", "message_id": "lineage-deadline-stop",
    })
    m21._assert_settled_stop(code, stopped)
    assert (paths.terminal / "lineage-deadline.json").is_file()
    if scope_conflict:
        agent.conversation_store.threads.update_atomic(
            thread.thread_id, lambda row: replace(row, channel_bindings=()),
        )

    clock = threading.local()
    read_binding = ThreadStore._read_binding_report
    read_lineage = control_service.status_lineage
    reasons = []

    def binding(store, key):
        result = read_binding(store, key)
        if result == (thread.thread_id, None):
            clock.skew = (session_status_roots.STORAGE_LANE_SLICE_MS + 1) / 1_000
        return result

    def lineage(store, request_scope, home):
        clock.skew = 0
        rows, reason = read_lineage(store, request_scope, home)
        reasons.append(reason)
        return rows, reason

    monkeypatch.setattr(ThreadStore, "_read_binding_report", binding)
    monkeypatch.setattr(control_service, "status_lineage", lineage)
    monkeypatch.setattr(session_status_roots, "time", SimpleNamespace(
        monotonic=lambda: time.monotonic() + getattr(clock, "skew", 0), time=time.time,
    ))
    code, result = m21._control(m21_gateway, "/status", "lineage-deadline-status")
    assert code == 200
    if scope_conflict:
        assert reasons == ["STATUS_ROOTS_SCOPE_CONFLICT"]
        assert result["error_code"] == "CONVERSATION_STATUS_COVERAGE_UNKNOWN"
        assert result["coverage_gaps"] == ["STATUS_THREAD_UNRESOLVED"]
    else:
        assert reasons == [""]
        assert result["ok"] and result["task_status"]["state"] == "idle", result
        assert result["task_status"]["background_roots_coverage"] == "known"
        assert result["read_view"]["coverage"] == "partial"
