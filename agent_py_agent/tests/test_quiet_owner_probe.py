"""Synthetic local/main and Feishu owners: looking again at an owner whose sources did not change is cheap and hides nothing."""
from __future__ import annotations

import json
import math
import os
import shutil
import sqlite3
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from datetime import datetime, timedelta
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import owner_activity_index as activity
from agent_py_agent.agent import owner_wake_discovery as discovery
from agent_py_agent.agent.common import json_io, step_looks
from agent_py_agent.agent.conversation.wake_poison import WAKE_VERDICT_FAILURE, WakeAttemptVerdict
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.io.sqlite_scope import sqlite_request_scope
from agent_py_agent.agent.memory_store import promotion
from agent_py_agent.agent.memory_store.curator_due import next_local_boundary
from agent_py_agent.agent.memory_store.curator_models import MemoryCuratorConfig, MemoryCuratorState
from agent_py_agent.agent.memory_store.curator_state import (
    MemoryCuratorStateStore,
    curator_source_revision,
)
from agent_py_agent.agent.memory_store.read_index import MemoryReadIndex
from agent_py_agent.agent.runtime_db.repository import RuntimeRepository
from agent_py_agent.agent.runtime_db.schema import runtime_db_path
from agent_py_agent.agent.scheduler import SchedulerDueIndex, SchedulerJobCreateRequest
from agent_py_agent.agent.scheduler.source_owner_index import (
    SourceOwnerIndexError,
    create_source_owner_schema,
)
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.process_session_store import (
    ProcessSessionStore,
    process_session_store_root,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity
from agent_py_agent.cli import gateway_loops as loops
from agent_py_agent.tests.test_process_session_active_history_split import _ended, _target

KEPT_VIEW = False  # the files of the database are the subject here: the view of the old files would open it
LAP = 61.0  # one freshness interval


class _Rig:
    """One owner with past turns, seen through the gateway's own discovery binding; only the discovery clock is moved."""

    def __init__(self, tmp_path, kind, monkeypatch):
        self.shift, self.reader = 0.0, None
        clock = SimpleNamespace(time=lambda: time.time() + self.shift, monotonic=lambda: time.monotonic() + self.shift,
                                perf_counter=time.perf_counter, time_ns=lambda: time.time_ns() + int(self.shift * 1e9))
        for module in (discovery, activity):
            monkeypatch.setattr(module, "time", clock)
        self.identity = OwnerIdentity.local_main() if kind == "main" else OwnerIdentity.provider_user("feishu", "ou_quiet")
        config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False,
                             my_agent_owner_provider=self.identity.provider, my_agent_owner_kind=self.identity.owner_kind,
                             my_agent_owner_id=self.identity.owner_id)
        self.agent = SimpleAgent(config, tmp_path)
        self.home = self.agent.home_paths.owner_home_dir
        self.store = self.agent.conversation_store
        self.thread = self.store.threads.get_or_create({
            "channel": "tui" if kind == "main" else "feishu", "channel_conversation_id": "quiet",
            "canonical_user_id": self.identity.owner_id, "channel_user_id": self.identity.owner_id,
            "owner_id": self.agent.home_paths.owner_id, "owner_home": str(self.home)}).thread_id
        self.say("earlier question")
        self.repository = RuntimeRepository(runtime_db_path(self.home))
        self.hints = loops._OwnerWakeHints(SimpleNamespace(agent=self.agent))
        self.key = activity.owner_key(self.identity)
        self.target = discovery.OwnerHomeDiscoveryTarget(self.identity, self.home)
        self.hints.note_owner(self.key, self.home)  # registered in the due index, before a test writes a ledger by hand

    def say(self, text):
        self.store.messages.append({"thread_id": self.thread, "role": "user", "content": text})

    def look(self, after=LAP):
        """What one discovery page does for this owner: only a glance at its sources while the proof holds, else the full probe."""
        self.shift += after
        probe = self.hints.discovery
        proven = [self.key] if probe._proven(self.key) else []
        looks = discovery._QuietLooks(proven, self.key, activity.next_hint_revision())
        with step_looks.one_step(), sqlite_request_scope():
            kind = probe._look(self.key, self.target, looks)
            probe._note_quiet_facts(looks)
        return kind, self.key in looks.rows

    def lap(self):
        """Every owner once, through the public page of the gateway (it leaves local/main to the base loop)."""
        self.shift += LAP
        return self.sweep()

    def sweep(self):
        cursor, hard, soft, pages = None, [], [], 0
        while True:
            page = self.hints.discovery.page(self.hints.home.owners_dir, limit=16, after_cursor=cursor)
            hard += [owner.owner_id for owner in page.hard_owners]
            soft += [owner.owner_id for owner in page.soft_owners]
            cursor, pages = page.next_cursor, pages + 1
            if cursor is None:
                return SimpleNamespace(hard=hard, soft=soft, pages=pages)

    def settle(self, expected):
        assert self.look() == (expected, False)
        assert self.look() == (expected, False)  # the same signature must first outlive every snapshot a full read may use
        assert self.look() == (expected, True)

    def curated(self, **changes):
        """Curation succeeded after every message so far, and today is closed: nothing is left to do."""
        now = time.time()
        stamp = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(now + 1))
        # Local dates of today and of the next days are closed, so no daily boundary falls into the test window.
        state = MemoryCuratorState(last_success_at=stamp, last_run_at=stamp, compact_scan_stamp=str(2 ** 62),
                                   last_daily_finalize_date=time.strftime("%Y-%m-%d", time.localtime(now + 86400)))
        path = self.home / "memory" / "curator" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({**state.to_dict(), **changes}), encoding="utf-8")
        self.shift += 4 * 3600  # the curator interval has passed, only new input can make it due


@pytest.fixture
def rig(tmp_path, monkeypatch, request):
    made = _Rig(tmp_path, request.param, monkeypatch)
    yield made
    made.hints.close()
    if made.reader is not None:
        made.reader.close()


RIG = pytest.mark.parametrize("rig", ("main", "user"), ids=("local-main", "feishu"), indirect=True)


def _file_operations(monkeypatch, action):
    totals = Counter()
    with monkeypatch.context() as patch:
        for module, name in ((os, "stat"), (os, "lstat"), (os, "fstat"), (os, "open"), (os, "scandir"), (sqlite3, "connect")):
            real = getattr(module, name)

            def observed(*args, _real=real, _name=name, **kwargs):
                totals[_name] += 1
                return _real(*args, **kwargs)

            patch.setattr(module, name, observed)
        result = action()
    return result, totals


@RIG
@pytest.mark.parametrize("curated", (False, True), ids=("soft", "none"))
def test_repeat_probe_of_an_unchanged_owner_costs_a_fraction(rig, curated, monkeypatch):
    if curated:
        rig.curated()
    first, full = _file_operations(monkeypatch, rig.look)
    rig.look()
    signed, compared = _file_operations(monkeypatch, rig.look)
    repeat, cheap = _file_operations(monkeypatch, rig.look)
    print("full", dict(full), "signed", dict(compared), "repeat", dict(cheap))
    assert first[0] == signed[0] == repeat[0] == ("none" if curated else "soft")
    assert repeat[1] and sum(cheap.values()) * 5 <= sum(full.values())
    # The page opens the shared scheduler index and the activity index once; the owner's own database is not opened.
    assert cheap["connect"] <= 2 and cheap["open"] * 5 <= full["open"] and not cheap["scandir"]


def _only_glanced(rig, monkeypatch):
    signed, real = [], discovery._owner_fact_signature_or_none
    with monkeypatch.context() as patch:
        patch.setattr(discovery, "_owner_fact_signature_or_none", lambda *args: signed.append(args[0]) or real(*args))
        assert rig.look()[1], "the proof does not hold any more"
    return not signed


@RIG
def test_a_new_neighbour_does_not_make_an_owner_be_signed_again(rig, monkeypatch):
    rig.settle("soft")
    assert _only_glanced(rig, monkeypatch)
    (rig.home.parent / "somebody-else").mkdir()
    assert _only_glanced(rig, monkeypatch)
    store = process_session_store_root(rig.home, rig.home)
    store.parent.mkdir(parents=True)  # the first background process of anybody in this bucket
    assert not _only_glanced(rig, monkeypatch) and _only_glanced(rig, monkeypatch)
    (store.parent / "of-somebody-else").mkdir()
    assert _only_glanced(rig, monkeypatch)


def _as_a_link(rig, _monkeypatch):
    folder = rig.home / "audit"
    folder.rename(rig.home / "audit-moved")
    folder.symlink_to(rig.home / "audit-moved")


OBSTACLES = {"link": _as_a_link, "too-many": lambda _rig, patch: patch.setattr(discovery, "_WATCHED_PATH_MAX_COUNT", 5)}


@RIG
@pytest.mark.parametrize("obstacle", OBSTACLES.values(), ids=OBSTACLES)
def test_owner_whose_paths_do_not_tell_everything_is_signed_every_time(rig, obstacle, monkeypatch):
    obstacle(rig, monkeypatch)
    rig.settle("soft")
    assert not any(_only_glanced(rig, monkeypatch) for _ in range(3))
    _pending_input(rig)
    assert rig.look() == ("hard", False)


def _stats_below(monkeypatch, folder, action):
    seen = []
    with monkeypatch.context() as patch:
        for name in ("stat", "lstat"):
            real = getattr(os, name)

            def observed(path, *args, _real=real, **kwargs):
                if not isinstance(path, int) and os.path.dirname(os.fspath(path)) == str(folder):
                    seen.append(path)
                return _real(path, *args, **kwargs)

            patch.setattr(os, name, observed)
        result = action()
    return result, len(seen)


@RIG
def test_message_history_is_not_walked_to_look_at_an_owner(rig, monkeypatch):
    folder = rig.store.storage.root / "messages"
    for number in range(300):
        (folder / f"history-{number}.jsonl").write_text("{}\n", encoding="utf-8")
    rig.settle("soft")
    assert _stats_below(monkeypatch, folder, rig.look) == (("soft", True), 0)
    _pending_input(rig)
    assert _stats_below(monkeypatch, folder, rig.look) == (("hard", False), 0)


@RIG
def test_owner_with_waiting_work_is_not_signed(rig, monkeypatch):
    _pending_input(rig)
    signed = []
    real = discovery._owner_fact_signature_or_none
    monkeypatch.setattr(discovery, "_owner_fact_signature_or_none", lambda *args: signed.append(args[0]) or real(*args))
    assert [rig.look() for _ in range(3)] == [("hard", False)] * 3
    assert not signed


@RIG
def test_signature_that_does_not_fit_into_one_slice_is_given_up(rig, monkeypatch):
    for number in range(100):
        rig.store.tasks.bind({"thread_id": rig.thread, "task_id": f"task-{number}", "status": "completed"})
    stamped, real = [], discovery._file_stamp

    def slow(path):
        stamped.append(path)
        rig.shift += 0.002
        return real(path)

    monkeypatch.setattr(discovery, "_file_stamp", slow)
    monkeypatch.setattr(json_io, "time", discovery.time)  # the deadline is checked there
    for _ in range(4):
        stamped.clear()
        assert rig.look() == ("soft", False)
        assert len(stamped) <= 40  # 75 ms of 2 ms each, not the whole flat directory


@RIG
def test_owner_with_more_records_than_one_look_may_check_keeps_the_full_probe(rig, monkeypatch):
    monkeypatch.setattr(discovery, "_PROOF_DIRECTORY_MAX_COUNT", 2)
    for number in range(3):
        rig.store.tasks.bind({"thread_id": rig.thread, "task_id": f"task-{number}", "status": "completed"})
    assert [rig.look() for _ in range(4)] == [("soft", False)] * 4
    _pending_input(rig)
    assert rig.look() == ("hard", False)


def _runtime_wake(rig):
    RuntimeRepository(runtime_db_path(rig.home)).upsert_wake(root_task_id="task-1", next_due_at=time.time() - 1)


def _pending_input(rig, urgency="normal"):
    rig.store.wakes.raise_signal({"thread_id": rig.thread, "root_task_id": "input-1", "reason": "session_message",
                                  "urgency": urgency, "dedupe_key": "new-input", "metadata": {}})


def _urgent_input(rig):
    _pending_input(rig, "urgent")


def _job(rig, due):
    return rig.agent.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="watch", prompt="look", thread_id=rig.thread, source_task_id="",
        schedule={"kind": "every", "every_seconds": 600, "anchor_at": due - 600, "timezone": "UTC"},
        misfire_grace_seconds=60, skill_refs=[], source_request_id="watch", now=due - 1))[0]


def _due_job(rig):
    _job(rig, time.time() - 1)


def _progress_report(rig):
    rig.store.progress.create({"thread_id": rig.thread, "task_id": "task-1", "interval_seconds": 1, "now": time.time() - 5})


def _subagent_result(rig):
    path = rig.home / "agents" / "run-1" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": "run-1", "status": "DONE", "runtime_closeout_pending": True}), encoding="utf-8")


def _background_reply(rig):
    store = ProcessSessionStore(process_session_store_root(rig.home, rig.home))
    store.write(_ended("bg-reply", completion_target=_target()))


def _resumed_task(rig):
    rig.store.tasks.bind({"thread_id": rig.thread, "task_id": "task-9", "status": "active"})
    ledger = rig.home / "tasks" / "2026-12-21" / "task-9" / "work" / "state.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text(json.dumps({"task_id": "task-9", "status": "RUNNING"}), encoding="utf-8")


def _hold_database_open(rig):
    """While anybody holds it open, a commit stays in the write-ahead log."""
    rig.reader = sqlite3.connect(runtime_db_path(rig.home))
    rig.reader.execute("SELECT count(*) FROM agent_runs").fetchone()


def _logged_runtime_wake(rig):
    path = runtime_db_path(rig.home)
    _hold_database_open(rig)
    before = path.stat()
    _runtime_wake(rig)
    assert path.stat() == before


HARD = {"runtime-wake": _runtime_wake, "logged-runtime-wake": _logged_runtime_wake,
        "pending-input": _pending_input, "urgent-input": _urgent_input, "due-job": _due_job, "progress-report": _progress_report,
        "subagent-result": _subagent_result, "background-reply": _background_reply, "resumed-task": _resumed_task}


@RIG
@pytest.mark.parametrize("curated", (False, True), ids=("soft", "none"))
@pytest.mark.parametrize("change", HARD.values(), ids=HARD)
def test_next_probe_finds_new_work_after_a_cheap_one(rig, change, curated):
    if curated:
        rig.curated()
    rig.settle("none" if curated else "soft")
    change(rig)
    assert rig.look() == ("hard", False)


def _replace(path):
    copy = path.with_suffix(".fixture")
    copy.write_bytes(path.read_bytes())
    copy.replace(path)


def _recreate(path):
    contents = path.read_bytes()
    path.unlink()
    path.write_bytes(contents)


LEDGER = {"touch": lambda path: path.touch(), "replace": _replace, "recreate": _recreate}


@RIG
@pytest.mark.parametrize("rewrite", LEDGER.values(), ids=LEDGER)
def test_owner_with_only_deleted_monitors_settles_until_its_ledger_is_written(rig, rewrite):
    job = _job(rig, time.time() + 86400)
    rig.agent.scheduler_repository.delete_job(job["job_id"], expected_version=job["version"])
    rig.settle("soft")
    rewrite(rig.home / "data" / "scheduler" / "store.json")
    rig.settle("soft")
    _due_job(rig)
    assert rig.look() == ("hard", False)


@RIG
def test_waiting_round_is_found_when_its_task_ends(rig):
    path = rig.home / "data" / "scheduler" / "store.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "scheduler_store.v1", "jobs": {},
                                "runs": {"srun-1": {"run_id": "srun-1", "status": "waiting"}}}), encoding="utf-8")
    rig.settle("soft")
    rig.store.tasks.bind({"thread_id": rig.thread, "task_id": "srun-1", "status": "completed"})
    assert rig.look() == ("hard", False)


@RIG
def test_leftover_run_directory_settles_until_its_state_appears(rig):
    (rig.home / "agents" / "run-1").mkdir(parents=True)
    rig.settle("soft")
    _subagent_result(rig)
    assert rig.look() == ("hard", False)


@RIG
def test_finished_subagent_that_gains_a_result_is_found(rig):
    path = rig.home / "agents" / "run-1" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"run_id": "run-1", "status": "DONE"}), encoding="utf-8")
    rig.settle("soft")
    _subagent_result(rig)  # the directory listing is unchanged, only the state file inside the run is
    assert rig.look() == ("hard", False)


def _new_message(rig):
    rig.say("new question")
    for path in (rig.store.storage.root / "messages").glob("*.jsonl"):
        os.utime(path, (time.time() + 60, time.time() + 60))


def _new_audit(rig):
    path = rig.home / "audit" / "2026-12-21.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text("{}\n", encoding="utf-8")
    os.utime(path, (time.time() + 60, time.time() + 60))


def _compaction(rig):
    (rig.home / "compact" / "archive").mkdir(parents=True)


def _curator_request(rig):
    path = rig.home / "memory" / "curator" / "state.json"
    path.write_text(json.dumps({**json.loads(path.read_text()), "pending_reasons": ["turn_threshold"]}), encoding="utf-8")


SOFT = {"message": _new_message, "audit": _new_audit, "compaction": _compaction, "curator-request": _curator_request}


@RIG
@pytest.mark.parametrize("change", SOFT.values(), ids=SOFT)
def test_next_probe_finds_new_curation_after_a_cheap_one(rig, change):
    rig.curated(compact_scan_stamp="1")
    rig.settle("none")
    change(rig)
    assert rig.look() == ("soft", False)


@RIG
def test_curation_request_is_found_in_an_owner_with_many_workspaces(rig):
    for number in range(17):  # more than the revision of the curator inputs covers, so it gives none
        (rig.home / "workspace" / "runtime" / "workspaces" / f"extra-{number}").mkdir()
    rig.curated()
    assert not discovery._soft_revision(rig.home)
    rig.settle("none")
    _curator_request(rig)
    assert rig.look() == ("soft", False)


def _refuse(*args, **kwargs):
    raise OSError("synthetic read failure")


def _hidden_wake(rig, patch):
    _pending_input(rig)
    patch.setattr(discovery, "_wake_source_json", _refuse)


def _hidden_policy(rig, patch):
    _progress_report(rig)
    patch.setattr(discovery, "_wake_source_json", _refuse)


def _hidden_recovery_state(rig, patch):
    _progress_report(rig)
    patch.setattr(discovery, "_source_recovery_blocked", _refuse)


def _hidden_runtime(rig, patch):
    _runtime_wake(rig)
    patch.setattr(RuntimeRepository, "runtime_wake_deadline_for_discovery", _refuse)


def _hidden_subagent(rig, patch):
    _subagent_result(rig)
    patch.setattr(discovery, "_read_wake_state", _refuse)


def _hidden_feedback(rig, patch):
    rig.curated()
    patch.setattr(promotion, "has_pending_memory_feedback_reviews", _refuse)


def _unproven_feedback(rig, patch):
    rig.curated()
    patch.setattr(discovery, "_quiescent_probe_connection", contextmanager(lambda *args, **kwargs: iter([None])))


def _hidden_read_index(rig, patch):
    rig.curated()
    patch.setattr(MemoryReadIndex, "coverage", _refuse)


def _unavailable_read_index(rig, patch):
    rig.curated()
    patch.setattr(MemoryReadIndex, "coverage", lambda self: {"status": "unavailable"})


def _blocked_read_index(rig, patch):
    rig.curated()
    patch.setattr(discovery, "memory_read_index_blocked", lambda home: True)


def _hidden_curator_state(rig, patch):
    rig.curated(pending_reasons=["turn_threshold"])
    patch.setattr(discovery._curator_models, "MemoryCuratorState", SimpleNamespace(from_dict=_refuse))


# Work that is there but cannot be read, and what the later answer of the same reader is once it can.
UNREADABLE = {
    "wake-record": (_hidden_wake, None, "hard"), "progress-policy": (_hidden_policy, None, "hard"),
    "progress-policy-recovery": (_hidden_recovery_state, None, "hard"),
    "runtime-wake": (_hidden_runtime, None, "hard"), "subagent-state": (_hidden_subagent, None, "hard"),
    "curator-state": (_hidden_curator_state, None, "soft"),
    "feedback-review": (_hidden_feedback, (promotion, "has_pending_memory_feedback_reviews", lambda conn: True), "soft"),
    "feedback-review-unproven": (_unproven_feedback, (promotion, "has_pending_memory_feedback_reviews", lambda conn: True), "soft"),
    "read-index": (_hidden_read_index, (MemoryReadIndex, "coverage", lambda self: {"status": "missing"}), "soft"),
    "read-index-unavailable": (_unavailable_read_index, (MemoryReadIndex, "coverage", lambda self: {"status": "missing"}), "soft"),
    "read-index-blocked": (_blocked_read_index, (MemoryReadIndex, "coverage", lambda self: {"status": "missing"}), "soft"),
}


@RIG
@pytest.mark.parametrize("hide, later, found", UNREADABLE.values(), ids=UNREADABLE)
def test_source_that_could_not_be_read_is_read_again_at_the_next_look(rig, hide, later, found, monkeypatch):
    with monkeypatch.context() as patch:
        hide(rig, patch)
        for _ in range(3):
            kind, quiet = rig.look()
            assert kind != found and not quiet  # no answer from an unread source may be reused, however often it fails
    if later is not None:
        monkeypatch.setattr(*later)
    assert rig.look() == (found, False)


@RIG
def test_curator_settings_apply_at_the_next_look(rig):
    settings = discovery._DISCOVERY_CURATOR_CONFIG
    token = settings.set(MemoryCuratorConfig(enabled=False))
    try:
        rig.settle("none")
        settings.set(MemoryCuratorConfig(enabled=True))
        assert rig.look() == ("soft", False)
    finally:
        settings.reset(token)


@RIG
def test_unfinished_commit_of_background_replies_is_found(rig):
    """Another process stopped after writing its commit log and before installing the records."""
    _background_reply(rig)
    root = process_session_store_root(rig.home, rig.home)
    (root / "bg-reply.json").unlink()
    rig.settle("soft")
    (root / ".process-sessions.redo.json").write_text("{}", encoding="utf-8")
    assert rig.look() == ("hard", False)


@RIG
def test_model_settings_end_the_backoff_of_curation(rig):
    """Curation waits up to an hour after a failed start, but not once the owner's models have changed."""
    settings = discovery._DISCOVERY_CURATOR_CONFIG
    token = settings.set(MemoryCuratorConfig())
    try:
        rig.curated(pending_reasons=["turn_threshold"])
        store = MemoryCuratorStateStore(rig.home / "memory" / "curator" / "state.json")
        state = store.load()
        assert store.defer_dispatch(state, revision=curator_source_revision(rig.home, state), config=settings.get(),
                                    now=discovery.time.time())
        rig.settle("none")
        catalog = rig.agent.home_paths.config_dir / "shared-model-profiles.json"
        catalog.parent.mkdir(parents=True, exist_ok=True)
        catalog.write_text("{}", encoding="utf-8")
        assert rig.look() == ("soft", False)
    finally:
        settings.reset(token)


@RIG
def test_every_single_file_of_a_full_probe_leads_to_a_new_registration(rig, monkeypatch):
    noted = []
    real, rig.hints.discovery.note_owner = rig.hints.discovery.note_owner, lambda *args: noted.append(args) or real(*args)
    for relative in ("memory_policy.json", "memory/candidates.jsonl", "memory/long_term/memory.jsonl.manifest.json",
                     "memory/long_term/memory_read_index.sqlite3", "data/runtime.db", "data/runtime.db-wal",
                     "data/maintenance.json", "data/retired_business/v1/receipt.json", "retention.json", "quota.json",
                     ".owner-quota-ledger.json", "owner_state.sqlite3", "owner_state.sqlite3-wal", "data/local_store.sqlite3",
                     "data/local_store/local.db", "local_store/local.db"):
        rig.settle("soft")
        noted.clear()
        path = rig.home / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        before = path.read_bytes() if path.exists() else None
        path.write_bytes((before or b"") + b" ")
        assert rig.look() == ("soft", False), relative
        assert noted == [(rig.key, rig.home)], relative
        if before is None:
            path.unlink()
        else:
            path.write_bytes(before)


@RIG
def test_opening_and_closing_the_database_is_not_a_change(rig):
    """An empty write-ahead log comes and goes with the connections of other lanes; a commit makes it longer."""
    rig.settle("soft")
    log = rig.home / "runtime.db-wal"
    for _ in range(2):  # the look itself may be the last to close that database, and then the empty log is gone
        log.write_bytes(b"")
        assert rig.look() == ("soft", True)
    log.unlink(missing_ok=True)
    assert rig.look() == ("soft", True)
    _logged_runtime_wake(rig)
    assert log.stat().st_size and rig.look() == ("hard", False)


@RIG
def test_owner_with_commits_in_the_write_ahead_log_settles(rig):
    """Our own reads open that log. As root (as in many containers) SQLite then renews its owner and with it the change time."""
    _hold_database_open(rig)
    with closing(sqlite3.connect(runtime_db_path(rig.home))) as conn:
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        conn.execute(f"PRAGMA user_version={version}")
    assert (rig.home / "runtime.db-wal").stat().st_size
    rig.settle("soft")


@RIG
def test_soft_owner_reports_a_new_revision_for_a_new_message(rig):
    rig.settle("soft")
    before = discovery._soft_revision(rig.home)
    assert rig.look() == ("soft", True)
    rig.say("another question")
    assert rig.look() == ("soft", False)
    assert discovery._soft_revision(rig.home) != before


@RIG
def test_due_time_ends_the_cheap_path_without_any_file_change(rig):
    _job(rig, time.time() + 3 * LAP + 30)
    assert rig.look() == ("soft", False)
    assert rig.look() == ("soft", False)
    assert rig.look() == ("soft", True)
    assert rig.look() == ("hard", False)  # nothing was written: only the clock passed the due time


@RIG
def test_work_that_becomes_due_while_the_page_is_read_is_found_by_that_page(rig, monkeypatch):
    _job(rig, time.time() + 4 * LAP + 2.5)
    rig.settle("soft")
    real = discovery._sources_unchanged

    def slow(*args):
        rig.shift += 5
        return real(*args)

    monkeypatch.setattr(discovery, "_sources_unchanged", slow)
    assert rig.look() == ("hard", False)


@RIG
@pytest.mark.parametrize("hour", (0, 23))
def test_daily_close_is_found_as_soon_as_its_hour_begins(rig, hour):
    settings = discovery._DISCOVERY_CURATOR_CONFIG
    token = settings.set(MemoryCuratorConfig(daily_finalize_hour=hour))
    try:
        close = next_local_boundary(datetime.now().astimezone() + timedelta(hours=1), "", hour)
        closed = datetime.fromtimestamp(close).date() - timedelta(days=1)
        rig.curated(last_daily_finalize_date=closed.isoformat())
        rig.shift = close - time.time() - 3 * LAP - 30
        rig.settle("none")
        assert rig.look() == ("soft", False)  # nothing was written: the hour of the daily close has come
    finally:
        settings.reset(token)


@RIG
def test_future_runtime_wake_is_registered_every_time(rig):
    RuntimeRepository(runtime_db_path(rig.home)).upsert_wake(root_task_id="task-1", next_due_at=time.time() + 86400)
    for _ in range(4):
        rig.hints._runtime_discovered.clear()
        rig.hints._runtime_notices.clear()
        assert rig.look() == ("soft", False)
        assert rig.key in rig.hints._runtime_discovered


@RIG
def test_active_task_link_never_settles(rig):
    rig.store.tasks.bind({"thread_id": rig.thread, "task_id": "task-9", "status": "active"})
    for _ in range(4):
        assert rig.look() == ("soft", False)
    ledger = rig.home / "tasks" / "2026-12-21" / "task-9" / "work" / "state.json"
    ledger.parent.mkdir(parents=True)
    ledger.write_text(json.dumps({"task_id": "task-9", "status": "RUNNING"}), encoding="utf-8")
    assert rig.look() == ("hard", False)


def _restore_in_place(path, contents):
    """What a backup tool does that writes through the existing file and puts the old time back."""
    before = path.stat()
    path.write_bytes(contents)
    os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
    after = path.stat()
    assert (after.st_size, after.st_ino, after.st_mtime_ns) == (before.st_size, before.st_ino, before.st_mtime_ns)


def _paused_ledger(rig):
    path = rig.home / "data" / "scheduler" / "store.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"schema_version": "scheduler_store.v1", "runs": {},
                                "jobs": {"job-1": {"status": "paused", "next_run_at": 1}}}), encoding="utf-8")
    return path, path.read_bytes().replace(b'"status": "paused"', b'"status": "active"')


def _finished_run(rig):
    path = rig.home / "agents" / "run-1" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"run_id": "run-1", "status": "DONE", "runtime_closeout_pending": false}', encoding="utf-8")
    return path, path.read_bytes().replace(b"false", b"true ")


def _empty_database(rig):
    path = runtime_db_path(rig.home)
    empty = path.read_bytes()
    _runtime_wake(rig)
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    waiting = path.read_bytes()
    path.write_bytes(empty)
    return path, waiting


def _postponed_wake(rig):
    _pending_input(rig)
    signal = rig.store.wakes.pending()[0]
    failed = rig.store.wakes.attempts.record(signal, WakeAttemptVerdict(WAKE_VERDICT_FAILURE, "error:SYNTHETIC"), now=time.time())
    path = rig.store.storage.root / "wake_queue" / "attempts" / f"{signal.wake_signal_id}.json"
    ledger = json.loads(path.read_text())
    assert ledger["state"]["next_attempt_at"] == failed.state.next_attempt_at

    def next_attempt(at):
        return json.dumps({**ledger, "state": {**ledger["state"], "next_attempt_at": float(int(at))}}).encode()

    path.write_bytes(next_attempt(time.time() + 86400))
    return path, next_attempt(time.time() - 1)


def _finished_task(rig):
    _resumed_task(rig)
    path = rig.store.storage.root / "tasks" / "task-9.json"
    active = path.read_bytes()
    assert active.count(b'"active"') == 1
    path.write_bytes(active.replace(b'"active"', b'"completed"'))
    return path, active.replace(b'"active"', b'"active"   ')


RESTORED = {"ledger": _paused_ledger, "subagent-state": _finished_run, "runtime-db": _empty_database,
            "wake-attempt": _postponed_wake, "task-link": _finished_task}


@RIG
@pytest.mark.parametrize("source", RESTORED.values(), ids=RESTORED)
def test_file_restored_in_place_with_the_old_size_and_time_is_found(rig, source):
    path, contents = source(rig)
    rig.settle("soft")
    _restore_in_place(path, contents)
    assert rig.look() == ("hard", False)


@RIG
def test_restore_hidden_by_a_snapshot_of_the_planner_is_found_when_the_snapshot_ends(rig):
    path, contents = _postponed_wake(rig)
    root, owner_id = rig.store.storage.root, discovery._pending_owner_id(rig.home)
    assert discovery.owner_wake_schedule(rig.home, owner_id, root)[:2] == (True, False)
    _restore_in_place(path, contents)
    # The gateway's two discovery lanes may look within the same minute: both still read the planner's older snapshot.
    with ThreadPoolExecutor(1) as lane:
        assert lane.submit(rig.look, 3).result() == ("soft", False)
    assert rig.look(after=3) == ("soft", False)
    assert rig.look() == ("hard", False)


@RIG
def test_signature_seen_only_once_is_not_trusted(rig, monkeypatch):
    path, contents = _paused_ledger(rig)
    # A write inside the same timestamp tick as the first look: no signature can show it.
    monkeypatch.setattr(discovery, "_owner_fact_signature_or_none", lambda home, sign=None: "same")
    assert rig.look() == ("soft", False)
    _restore_in_place(path, contents)
    assert rig.look() == ("hard", False)


@RIG
@pytest.mark.parametrize("covered", (True, False))
def test_half_hour_check_keeps_maintenance_and_reopens_only_uncovered_sources(rig, monkeypatch, covered):
    if not covered:
        _as_a_link(rig, monkeypatch)
    rig.settle("soft")
    probe = rig.hints.discovery
    renewed = []
    original = probe.renew_maintenance

    # 函数用途: 轮到定期检查时，观察是否单独处理了维护期限。
    def renew(key, home):
        renewed.append(key)
        original(key, home)

    monkeypatch.setattr(probe, "renew_maintenance", renew)
    # The last full read was one lap before the third look of settle(), so its half hour ends one lap earlier from here.
    quiet = math.ceil(discovery._SETTLED_RECHECK_SECONDS / LAP) - 2
    assert [rig.look() for _ in range(quiet)] == [("soft", True)] * quiet and not renewed
    assert rig.look() == ("soft", covered)
    assert renewed == ([rig.key] if covered else [])


def _neighbours(rig, count):
    homes = [rig.home, *(rig.home.parent / f"ou_quiet{number}" for number in range(2, count + 2))]
    for home in homes[1:]:
        shutil.copytree(rig.home, home)
    return homes


def test_waiting_work_is_served_before_quiet_owners_are_checked(tmp_path, monkeypatch):
    """Every glance and signature takes 30 ms of the page's 75: the page starts with the due owner, stops in time and goes on next time."""
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        _neighbours(rig, 7)
        assert [len(rig.lap().soft) for _ in range(3)] == [8, 8, 8]
        assert len(rig.lap().soft) == 8  # from now on a quiet owner is only glanced at
        order, read = [], discovery._owner_fact_kind

        def slow(name, real):
            def taking_30_ms(*args):
                order.append(name)
                rig.shift += 0.03
                return real(*args)
            return taking_30_ms

        monkeypatch.setattr(discovery, "_owner_fact_signature_or_none", slow("signature", discovery._owner_fact_signature_or_none))
        monkeypatch.setattr(discovery, "_sources_unchanged", slow("glance", discovery._sources_unchanged))
        monkeypatch.setattr(discovery, "_owner_fact_kind", lambda home: order.append(home.name) or read(home))
        _due_job(rig)
        rig.hints.note_owner(rig.key, rig.home)
        rig.shift += LAP
        page = rig.hints.discovery.page(rig.hints.home.owners_dir, limit=16, after_cursor=None)
        assert [owner.owner_id for owner in page.hard_owners] == ["ou_quiet"]
        assert order[:3] == ["glance", "signature", "ou_quiet"]  # both show the new ledger, then its facts are read
        assert len(order) <= 5 and page.next_cursor is not None
        following = rig.sweep()
        assert len(page.soft_owners) + len(following.soft) == 7
        assert [step for step in order if step not in ("glance", "signature")] == ["ou_quiet"]
        assert order.count("signature") == 1
    finally:
        rig.hints.close()


def test_full_table_keeps_the_proofs_it_has_and_reuses_a_released_place(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        monkeypatch.setattr(discovery, "_SETTLED_OWNER_MAX_COUNT", 3)
        _neighbours(rig, 3)
        evaluated = []
        real = discovery._evaluate_owner_fact_kind
        monkeypatch.setattr(discovery, "_evaluate_owner_fact_kind", lambda *args: evaluated.append(args[0]) or real(*args))

        def lap():
            evaluated.clear()
            return len(rig.lap().soft), list(evaluated)

        lap(), lap()
        outside = lap()[1]
        assert len(outside) == 1
        assert lap() == lap() == (4, outside)  # three owners stay cheap, only the fourth is read
        busy = next(home for home in rig.home.parent.iterdir() if home not in outside)
        ledger = busy / "data" / "scheduler" / "store.json"
        ledger.parent.mkdir(parents=True, exist_ok=True)
        ledger.write_text("{}x", encoding="utf-8")  # an unreadable ledger is work for the owner
        lap(), lap(), lap()
        assert lap() == lap() == (3, [busy])
    finally:
        rig.hints.close()


def test_periodic_full_reads_take_turns_and_nobody_waits_for_them(tmp_path, monkeypatch):
    """Four owners become due for the periodic read at once: each page reads one of them and still checks the others."""
    rig = _Rig(tmp_path, "user", monkeypatch)
    # 路径不完全覆盖时仍需轮流完整核对，不能因其他户有可复用依据而被饿死。
    monkeypatch.setattr(discovery, "_WATCHED_PATH_MAX_COUNT", 5)
    monkeypatch.setattr(discovery, "STORAGE_LANE_SLICE_MS", 60_000)  # one page per lap, however slow the machine is
    try:
        homes = set(_neighbours(rig, 3))
        evaluated = []
        real = discovery._evaluate_owner_fact_kind
        monkeypatch.setattr(discovery, "_evaluate_owner_fact_kind", lambda *args: evaluated.append(args[0]) or real(*args))

        def lap():
            evaluated.clear()
            return len(rig.lap().soft), list(evaluated)

        while lap()[1]:
            pass
        rig.shift += discovery._SETTLED_RECHECK_SECONDS
        read = []
        for _ in homes:
            soft, full = lap()
            assert soft == 4 and len(full) == 1
            read += full
        assert set(read) == homes and lap() == (4, [])
        # Even when the first owners are due again before the last ones had their turn, nobody is skipped.
        rig.shift += discovery._SETTLED_RECHECK_SECONDS
        monkeypatch.setattr(discovery, "_SETTLED_RECHECK_SECONDS", 1.5 * LAP)
        turns = [lap()[1] for _ in range(12)]
        assert Counter(home for turn in turns for home in turn) == dict.fromkeys(homes, 3)
    finally:
        rig.hints.close()


@RIG
def test_due_row_written_elsewhere_still_arms_the_timer(rig):
    rig.settle("soft")
    due = time.time() + 7200
    provider, kind, identity = rig.key
    SchedulerDueIndex(rig.hints.due_index.path).publish_due({"provider": provider, "kind": kind, "id": identity}, due, now=time.time())
    assert rig.look() == ("soft", True)
    assert rig.hints._armed[rig.key, "scheduler_due"] == due
    assert rig.hints.index.row(rig.key)["next_job_due_at"] == due


@RIG
def test_owner_in_partial_maintenance_needs_the_full_probe(rig):
    rig.settle("soft")
    rig.hints._continuation_seen[rig.key] = (1, {}, None)
    assert rig.look() == ("soft", False)


@RIG
def test_owner_created_after_a_complete_sweep_settles(rig):
    """Such an owner never gets a mark of its own, the signature of the whole sweep covers it."""
    rig.hints.due_index.mark_source_discovery_complete()
    with closing(sqlite3.connect(rig.hints.due_index.path)) as conn, conn:
        conn.execute("DELETE FROM scheduler_due_meta WHERE key LIKE 'event_sources_v1:%'")
    rig.settle("soft")


@RIG
@pytest.mark.parametrize("state", ("renewed", "unreadable"))
def test_owner_missing_from_a_new_due_index_needs_the_full_probe(rig, state, monkeypatch):
    # One busy owner is enough to leave a whole sweep unsigned, so the cheap look must not wait for that signature.
    assert not rig.hints.due_index.source_discovery_ready()
    rig.settle("soft")
    noted = []
    real, rig.hints.discovery.note_owner = rig.hints.discovery.note_owner, lambda *args: noted.append(args) or real(*args)
    with monkeypatch.context() as patch:
        if state == "unreadable":
            patch.setattr(rig.hints.due_index, "quiet_due_page", lambda owners: (_ for _ in ()).throw(SourceOwnerIndexError("synthetic")))
        else:
            with closing(sqlite3.connect(rig.hints.due_index.path)) as conn, conn:
                conn.execute("DELETE FROM scheduler_due_meta WHERE key='event_source_epoch_v1'")
                create_source_owner_schema(conn)
        assert rig.look() == ("soft", False)
    assert noted == [(rig.key, rig.home)]
    assert rig.look() == ("soft", True)


@RIG
@pytest.mark.parametrize("curated", (False, True), ids=("soft", "none"))
def test_incomplete_repeat_keeps_the_earlier_proof_and_a_failure_drops_it(rig, curated, monkeypatch):
    if curated:
        rig.curated()
    kind = "none" if curated else "soft"
    rig.settle(kind)
    probe = rig.hints.discovery
    assert probe._probe(rig.key, rig.target) == kind
    proof = probe._settled[rig.key]
    # Now the task ledger scan answers "not again within a minute": nothing new is known, nothing old is lost.
    assert probe._probe(rig.key, rig.target) == ("unknown" if curated else "soft")
    assert probe._settled[rig.key] is proof
    assert rig.look() == (kind, True)
    monkeypatch.setattr(probe, "note_owner", lambda *args: (_ for _ in ()).throw(OSError("synthetic")))
    probe._probe(rig.key, rig.target)
    assert rig.key not in probe._settled and probe._sweep_failed


@RIG
def test_unwritable_activity_index_keeps_the_answer_and_refuses_the_sweep(rig, monkeypatch):
    rig.settle("soft")

    def refuse(*args, **kwargs):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(rig.hints.index, "note_facts_page", refuse)
    assert rig.look() == ("soft", True)
    assert rig.hints.discovery._sweep_failed


# 函数用途: 每轮仍返回安静用户，只有完整探测才推进库里最后核对的时间。
def test_page_reports_quiet_owners_and_keeps_the_full_probe_time(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        page = lambda: discovery.discover_wake_pending_owner_page(rig.hints.home.owners_dir, limit=16)  # noqa: E731
        evaluated = []
        real = discovery._evaluate_owner_fact_kind
        monkeypatch.setattr(discovery, "_evaluate_owner_fact_kind", lambda *args: evaluated.append(1) or real(*args))
        for lap, expected in enumerate((1, 2, 2, 2)):
            rig.shift += LAP
            result = page()
            assert [owner.owner_id for owner in result.soft_owners] == ["ou_quiet"] and result.scanned == 1
            assert len(result.soft_revisions) == 1 and result.soft_revisions[0]
            assert len(evaluated) == expected
            row = rig.hints.index.row(rig.key)
            assert (row["hard_facts"], row["soft_facts"]) == (0, 1)
            if lap < 2:
                assert abs(row["facts_checked_at"] - discovery.time.time()) < 5
                checked = row["facts_checked_at"]
            else:
                assert row["facts_checked_at"] == checked
        _pending_input(rig)
        rig.shift += LAP
        assert [owner.owner_id for owner in page().hard_owners] == ["ou_quiet"]
    finally:
        rig.hints.close()


def test_owner_without_directory_notices_keeps_its_minute_cadence(tmp_path, monkeypatch):
    """The vnode feed of macOS: what it cannot watch goes back to its retry queue after a cheap look as well."""

    class Unwatchable(discovery.QuietOwnerRevisions):
        def begin(self, key, home, *, local_volume):
            self.discard(key)
            return False

    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        probe = rig.hints.discovery
        probe.source_current = rig.hints._source_current
        probe.revisions = feed = Unwatchable(rig.hints.home.owners_dir, 0,
                                             queue=SimpleNamespace(close=lambda: None, control=lambda *args: []))
        evaluated = []
        real = discovery._evaluate_owner_fact_kind
        monkeypatch.setattr(discovery, "_evaluate_owner_fact_kind", lambda *args: evaluated.append(args[0]) or real(*args))
        for expected in (1, 2, 2, 2):
            rig.shift += LAP
            result = discovery.discover_wake_pending_owner_page(rig.hints.home.owners_dir, limit=16)
            assert [owner.owner_id for owner in result.soft_owners] == ["ou_quiet"]
            assert probe.revisions is feed and list(feed.retry) == [rig.key] and rig.key in feed.storage
            assert 0 < feed.retry[rig.key] - discovery.time.monotonic() <= probe.freshness_seconds
            assert evaluated.count(rig.home) == expected
        # A new owner starts a disk sweep, which looks earlier than the queue asks: the old owner then goes to its end.
        feed.retry["other"] = feed.retry[rig.key] + 1
        rig.shift += 2
        (rig.home.parent / "ou_new").mkdir()
        assert discovery.discover_wake_pending_owner_page(rig.hints.home.owners_dir, limit=16).scanned == 2
        assert next(iter(feed.retry)) == "other" and evaluated.count(rig.home) == expected
    finally:
        rig.hints.close()


def test_directory_notice_always_leads_to_a_new_subscription(tmp_path, monkeypatch):
    """A watched owner is only looked at because something happened: the layout must be read again even if no source changed."""
    begun = []

    class Watching(discovery.QuietOwnerRevisions):
        def begin(self, key, home, *, local_volume):
            self.discard(key)
            begun.append(key)
            self.watched[key] = []
            return True

    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        rig.curated()
        probe = rig.hints.discovery
        probe.source_current = rig.hints._source_current
        probe.revisions = feed = Watching(rig.hints.home.owners_dir, 0,
                                          queue=SimpleNamespace(close=lambda: None, control=lambda *args: []))
        probe._probe(rig.key, rig.target)
        for expected in (2, 3, 4):
            rig.shift += LAP
            feed.watched.setdefault(rig.key, [])
            feed.dirty[rig.key] = None
            discovery.discover_wake_pending_owner_page(rig.hints.home.owners_dir, limit=16)
            assert len(begun) == expected
    finally:
        rig.hints.close()


def test_vanished_owner_leaves_no_proof(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        rig.settle("soft")
        rig.home.rename(tmp_path / "gone")
        rig.shift += LAP
        # Called directly: the public entry answers from its fallback scan when the page itself fails.
        page = rig.hints.discovery.page(rig.hints.home.owners_dir, limit=16, after_cursor=None)
        assert page.scanned == 0 and rig.key not in rig.hints.discovery._settled
        assert rig.hints.index.row(rig.key) is None
    finally:
        rig.hints.close()


def test_entry_listed_before_its_owner_vanished_is_probed_in_full(tmp_path, monkeypatch):
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        rig.settle("soft")
        probe = rig.hints.discovery
        monkeypatch.setattr(probe, "_priority_target", lambda *args: None)
        probe.next_sweep_at = 0.0
        rig.shift += LAP
        page = probe.page(rig.hints.home.owners_dir, limit=16, after_cursor=None)
        assert [owner.owner_id for owner in page.soft_owners] == ["ou_quiet"]
        assert probe._settled[rig.key].until == 0.0  # only a candidate again
    finally:
        rig.hints.close()


def test_windows_keeps_the_full_probe(tmp_path, monkeypatch):
    """Its st_ctime is the creation time and a write time may show up late: no signature proves that nothing was written."""

    class Windows:
        name = "nt"

        def __getattr__(self, attribute):
            return getattr(os, attribute)

    monkeypatch.setattr(loops, "os", Windows())
    rig = _Rig(tmp_path, "user", monkeypatch)
    try:
        assert [rig.look() for _ in range(4)] == [("soft", False)] * 4
        assert not rig.hints.discovery._settled
    finally:
        rig.hints.close()
