"""SA-9/10/11 storage composition. No gateway, scheduler, sender, release ticket or retirement.

Adjacent disk snapshots retain every loose source. Only the three read-only lookup ports use the
separate test catalog; no production activation, writer, transition guard or cleanup is replaced.
"""
from __future__ import annotations

import hashlib
import itertools
import json
import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent import user_space
from agent_py_agent.agent.common.json_io import locked_json_path
from agent_py_agent.agent.conversation import store_wake_publication as receipt
from agent_py_agent.agent.conversation import task_history
from agent_py_agent.agent.conversation.execution_threads import IM_TASK_EXECUTION_KEY
from agent_py_agent.agent.conversation.models import (
    TASK_LINK_PACK_ORIGIN,
    ConversationThread,
    ThreadTaskLink,
    WakeSignal,
)
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.conversation.store_ledger_retention import HANDLED_WAKE_RETENTION_DAYS
from agent_py_agent.agent.local_storage.segment_store import SegmentStore, initialize_segments
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space import run_dir_pack as work
from agent_py_agent.agent.user_space import task_record_pack as task
from agent_py_agent.agent.user_space import wake_ledger_pack as wake
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home
from agent_py_agent.cli.kept_export import export_person

CHANNELS = ("local", "feishu")
THREAD, OLD, NEW = "thread-graphite", "run-older", "run-newer"
DAY, WHEN = "2025-01-02", 1735812000.0
V1208, V1117 = "155d6e71a514093a82a6c9c988487b53176a606f", "3db9d1300851c18e5ef0d3d45e9e5d9f801b3d1c"


def _raw(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def _save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(value if isinstance(value, bytes) else _raw(value))
    path.chmod(0o600)
    return path


def _digest(value):
    return hashlib.sha256(value).hexdigest()


class RunUnits:
    # Use the real unit selection, membership and per-body digest procedures with a component DB.
    # This is NOT an owner_state snapshot or an activation ticket.
    unit = work._Snapshot.unit
    member = work._Snapshot.member

    def __init__(self, root, db, scope):
        self.db, self.scope, self.units = db, scope, {}
        self.store = SegmentStore(root / "archive", db, scope=scope, stream=work.RUN_DIR_STREAM)


class Image:
    """One old and one new settled run. All four streams belong to one physical owner month catalog."""

    def __init__(self, directory, channel):
        self.base = directory.resolve()
        identity = OwnerIdentity.local_main() if channel == "local" else OwnerIdentity.provider_user("feishu", "ou_review")
        home = resolve_owner_home(self.base / "home", identity)
        self.root, self.scope = Path(home.home_dir), home.owner_id
        self.root.mkdir(parents=True)
        (self.root / "archive").mkdir()
        self.catalog = self.base / "component.sqlite"  # Never the installed owner_state database.
        self.store = ConversationStore(self.root / "conversations", initialize=False)
        storage = self.store.storage
        thread = ConversationThread(THREAD, "reader", owner_id=self.scope, owner_home=str(self.root),
                                    metadata={IM_TASK_EXECUTION_KEY: {"root_task_id": NEW}}, task_ids=(OLD, NEW))
        path = _save(storage.thread_path(THREAD), replace(thread, task_history_version=1).to_dict())
        with locked_json_path(path):
            task_history.initialize(path, thread)
        self.loose = {}
        self.archive_plan = {}
        self.controls = []
        for name in (OLD, NEW):
            run = self.root / "runs" / DAY / name
            rw_origin = {work.RUN_PACK_ORIGIN_KEY: work.RUN_PACK_ORIGIN} if name == NEW else {}
            record = ThreadTaskLink(THREAD, name, "count tiles", status="completed", task_path=str(run),
                                    pack_origin=TASK_LINK_PACK_ORIGIN if name == NEW else "")
            record_path = _save(storage.task_path(name), record.to_dict())
            member = task_history.history_root(path).joinpath(*task_history._member_parts(name))
            assert member.is_file()
            signal = WakeSignal("wake-" + name, THREAD, root_task_id=name, reason="scheduled_job_due", urgency="normal",
                                dedupe_key="scheduler-run:" + name, created_at=WHEN - 4800,
                                metadata={"scheduler_job_id": "job-" + name, "scheduler_run_id": name,
                                          **({"wake_ledger_pack_origin": "scheduler_run.v1"} if name == NEW else {})})
            dedupe = _save(storage.wake_dedupe_path(THREAD, signal.dedupe_key),
                           {**receipt._prepare(signal, None, False), "phase": "published"})
            handled = _save(storage.wake_handled_dir / (signal.wake_signal_id + ".json"),
                            replace(signal, status="handled", handled_at=WHEN - 4000).to_dict())
            run_bodies = {"work/state.json": {"status": "DONE", "task_id": name, "terminal_run_id": name},
                          "work/run_workspace.json": {"schema_version": "run_workspace.v1", "task_id": name,
                                                      "run_id": name, "owner_id": self.scope, **rw_origin},
                          "work/task.yaml": f"task_id: {json.dumps(name)}\n".encode(),
                          "work/refs/artifacts/manifest.json": {"artifacts": []},
                          "work/timeline.jsonl": _raw({"event": "done", "task_id": name}) + b"\n",
                          "work/collab/messages.jsonl": b"", "work/collab/findings.jsonl": b"",
                          "work/collab/blackboard.md": b"# Notes\n"}
            assert set(run_bodies) == set(work._FILES)
            bodies = {rel: _save(run / rel, payload) for rel, payload in run_bodies.items()}
            if name == OLD:
                self.controls = [record_path, member, dedupe, handled, *bodies.values()]
                continue
            self.run, self.record, self.member = run, record_path, member
            # Assign identical, aged source metadata to all copies; no ticket or maintenance marker is written.
            for p in (record_path, member, dedupe, handled, *bodies.values()):
                os.utime(p, (WHEN - 4000, WHEN - 4000))
            self.loose = {"R": [run], "W": [dedupe, handled], "T": [member, record_path]}

            def frame(stream, p):
                data = p.read_bytes()
                return (stream, p.relative_to(self.root).as_posix(), task._revision(p.stat(), data), data)

            rframes = [frame(work.RUN_DIR_STREAM, p) for p in bodies.values()]
            relative = run.relative_to(self.root).as_posix()
            rdirs = {parent for p in bodies.values() for parent in p.parents if parent == run or run in parent.parents}
            unit = _raw({"schema": work._UNIT_SCHEMA, "root": relative,
                         "files": {rel: fr[2] for rel, fr in zip(bodies, rframes, strict=True)},
                         "dirs": {p.relative_to(run).as_posix().removeprefix("."): f"{p.stat().st_mode & 0o777:04o}"
                                  for p in rdirs}, "locks": []})
            unitrev = f"v1-{bodies['work/state.json'].stat().st_mtime_ns}-0700-{_digest(unit)}"
            self.archive_plan = {
                "R": [*rframes, (work.RUN_DIR_STREAM, work._UNIT_PREFIX + relative, unitrev, unit)],
                "W": [frame(wake.WAKE_LEDGER_STREAM, p) for p in (dedupe, handled)],
                "T": [frame(task.TASK_MEMBER_STREAM, member), frame(task.TASK_RECORD_STREAM, record_path)]}
        with closing(sqlite3.connect(self.catalog)) as db:
            initialize_segments(db)

    def publish(self, family):
        with closing(sqlite3.connect(self.catalog)) as db:
            for stream, key, rev, raw in self.archive_plan[family]:
                retention = HANDLED_WAKE_RETENTION_DAYS * 86400 if stream == wake.WAKE_LEDGER_STREAM else 0
                writer = SegmentStore(self.root / "archive", db, scope=self.scope, stream=stream, retention_seconds=retention)
                writer.append(SegmentRecord(key, rev, WHEN, raw), source_stamp=rev)
                assert writer.read(key, rev).payload == raw

    def retain(self, source):
        target = self.base / "retained" / source.relative_to(self.root)
        target.parent.mkdir(parents=True, exist_ok=True)
        source.rename(target)  # fixture view change; original content and inode are kept

    def read_db(self):
        return sqlite3.connect(self.catalog.as_uri() + "?mode=ro", uri=True)

    def task_files(self, paths):
        result = {}
        with closing(self.read_db()) as db:
            for p in paths:
                located = task._locate(p)
                if not located or located[1] != self.root:
                    continue
                stream, _, key = located
                reader = SegmentStore(self.root / "archive", db, scope=self.scope, stream=stream)
                revision = task._latest_revisions(db, self.scope, stream, [key]).get(key)
                if revision:
                    stamp, mode, digest = task.parse_revision(revision)
                    raw = reader.read(key, revision).payload
                    assert _digest(raw) == digest
                    result[p] = task.TurnFile(p, raw, stamp, mode, True)
        return result

    def wake_record(self, p):
        located = wake._locate(p)
        if not located or located[0] != self.root:
            return None
        with closing(self.read_db()) as db:
            return wake._packed(db, self.root, self.scope, located[1])

    def run_files(self, paths):
        found = {}
        with closing(self.read_db()) as db:
            reader = RunUnits(self.root, db, self.scope)
            for p in paths:
                located = work._locate(p)
                if located and located[0] == self.root and located[2] and (row := reader.member(*located[1:])):
                    found[p] = row[0]
        return found

    def attach_read_ports(self, monkeypatch):
        monkeypatch.setattr(user_space, "read_packed_task_files", self.task_files)
        monkeypatch.setattr(user_space, "read_packed_wake_record", self.wake_record)
        monkeypatch.setattr(user_space, "read_packed_run_file", lambda p: self.run_files([p]).get(p))

    def check_db(self, families):
        facts = {}
        with closing(self.read_db()) as db:
            for family in families:
                for stream, key, revision, raw in self.archive_plan[family]:
                    reader = SegmentStore(self.root / "archive", db, scope=self.scope, stream=stream)
                    actual = reader.read(key, revision).payload
                    assert actual == raw
                    facts[stream, key] = _digest(actual)
            # Lookup uniqueness alone could mask duplicate append-only frames; check both counts.
            assert db.execute("SELECT count(*) FROM segment_lookup").fetchone()[0] == len(facts)
            assert db.execute("SELECT coalesce(sum(count),0) FROM segment_catalog").fetchone()[0] == len(facts)
            assert db.execute("PRAGMA quick_check").fetchone() == ("ok",)
        return facts

    def answers(self, *, goal="count tiles"):
        from agent_py_agent.agent.conversation.im_task_status import _waiting_input_runs
        from agent_py_agent.agent.conversation.task_locator import validate_task_location
        from agent_py_agent.agent.owner_wake_discovery import _task_run_link_snapshot
        from agent_py_agent.agent.scheduler.service import scheduler_terminal_status_for_task
        from agent_py_agent.agent.user_space.home_runtime_query import _task_workspace_payload
        from agent_py_agent.agent.user_space.owner_maintenance import _run_task_unsettled

        store = self.store
        assert store.tasks.task_ids_page(THREAD, limit=1) == ((OLD,), 1)
        assert store.tasks.task_ids_page(THREAD, cursor=1, limit=1) == ((NEW,), None)
        assert store.tasks.contains_task(THREAD, OLD) and store.tasks.contains_task(THREAD, NEW)
        row, error = store.tasks.link_report(THREAD, NEW)
        assert not error and row.task_id == NEW and row.task_path == str(self.run) and row.goal == goal
        assert _task_run_link_snapshot([store], NEW)[0] == {row.status}
        assert scheduler_terminal_status_for_task(row.status) == "done"
        assert validate_task_location(self.root, row.task_path, NEW) == self.run
        target = SimpleNamespace(target_thread_id=THREAD)
        assert _waiting_input_runs(store, None, None, target) == (NEW, set())
        source = self.run / "work/state.json"
        packed = self.run_files([source, source.with_name("run_workspace.json")])
        ws = _task_workspace_payload(source, packed)
        assert ws["exists"] and not ws["state_load_error"] and not ws["workspace_load_error"]
        assert ws["workspace"]["task_id"] == ws["state"]["terminal_run_id"] == NEW
        event = receipt.published_signal(store.storage, THREAD, "scheduler-run:" + NEW)
        assert (event.status, event.root_task_id, event.thread_id) == ("handled", NEW, THREAD)
        assert receipt.publication_receipt(store.storage, THREAD, "scheduler-run:" + OLD) == "handled"
        # The real read-only settle proof rejects a cutoff before the source mtime. A fresh competing
        # loose edit must also prevent settle; neither invocation performs any retirement.
        assert _run_task_unsettled(store, NEW, WHEN - 4001) == "recent_or_changed"
        reason = _run_task_unsettled(store, NEW, WHEN)
        assert reason == ("" if goal == "count tiles" else "recent_or_changed")
        return row.to_dict(), ws["state"], ws["workspace"], event.to_dict()

    def control_image(self):
        return {p: (p.stat().st_ino, p.stat().st_mtime_ns, _digest(p.read_bytes())) for p in self.controls}


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("order", ["".join(p) for p in itertools.permutations("RWT")])
def test_reader_composition_at_each_adjacent_snapshot(tmp_path, monkeypatch, channel, order):
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        x = Image(tmp_path, channel)
        controls = x.control_image()
        x.attach_read_ports(monkeypatch)
        original = x.answers()
        done = ""
        for family in order:
            x.publish(family)
            assert x.answers() == original  # Published and loose: original wins.
            for p in x.loose[family]:       # R moves in one piece; W dedupe first; T member first.
                x.retain(p)
                assert x.answers() == original
            done += family
            x.check_db(done)
        assert x.control_image() == controls


@pytest.mark.parametrize("channel", CHANNELS)
def test_late_loose_task_edit_does_not_change_its_archived_peers(tmp_path, monkeypatch, channel):
    x = Image(tmp_path, channel)
    for family in "RWT":
        x.publish(family)
        for p in x.loose[family]:
            x.retain(p)
    x.attach_read_ports(monkeypatch)
    baseline = x.answers()
    archive, controls = x.check_db("RWT"), x.control_image()
    # This image is immediately AFTER the record is restored; do not pretend to test K0 approval.
    _save(x.record, x.task_files([x.record])[x.record].data)
    assert x.store.tasks.update_goal({"task_id": NEW, "goal": "count green tiles"}) is not None
    after = x.answers(goal="count green tiles")
    assert after[1:] == baseline[1:]
    assert x.check_db("RWT") == archive and x.control_image() == controls and not x.run.exists()


_WRITER = """
import json, os, sqlite3, sys
from pathlib import Path
from agent_py_agent.agent.local_storage.segment_store import SegmentStore
from agent_py_agent.agent.local_storage.stream_frames import SegmentRecord
from agent_py_agent.agent.user_space import wake_ledger_pack as wake
from agent_py_agent.agent.conversation.store_ledger_retention import HANDLED_WAKE_RETENTION_DAYS
root, catalog, scope, when, frames, cut = json.load(sys.stdin)
db = sqlite3.connect(catalog)
for stream, key, rev, payload in frames:
    raw = bytes.fromhex(payload)
    ttl = HANDLED_WAKE_RETENTION_DAYS * 86400 if stream == wake.WAKE_LEDGER_STREAM else 0
    write = SegmentStore(Path(root)/'archive', db, scope=scope, stream=stream, retention_seconds=ttl)
    write.append(SegmentRecord(key, rev, when, raw), source_stamp=rev)
    assert write.read(key, rev).payload == raw
if cut:
    os._exit(73)  # Only this storage-component child's committed state survives.
db.close()
"""


def _child(source, program, data, *, env=None):
    child_env = {key: os.environ[key] for key in ("HOME", "TMPDIR", "MY_AGENT_HOME") if key in os.environ}
    child_env.update(PATH=os.defpath, PYTHONPATH=str(source), PYTHONDONTWRITEBYTECODE="1")
    if env:
        child_env.update(env)
    return subprocess.run([sys.executable, "-B", "-X", "gil=0", "-c", program], cwd=source, env=child_env,
                          input=json.dumps(data), capture_output=True, text=True, timeout=120)


@pytest.mark.parametrize("channel", CHANNELS)
@pytest.mark.parametrize("cut", [1, 2, 3])
def test_component_restart_at_every_completed_family_boundary(tmp_path, channel, cut):
    x = Image(tmp_path, channel)
    order = "RWT"  # Daily workspace page -> storage wake page -> storage task page.
    source = Path(__file__).resolve().parents[2]
    controls = x.control_image()
    for number, stop in ((cut, True), (3, False), (3, False)):
        end = order[:number]
        frames = [[stream, k, r, b.hex()] for f in end for stream, k, r, b in x.archive_plan[f]]
        p = _child(source, _WRITER, [str(x.root), str(x.catalog), x.scope, WHEN, frames, stop])
        assert p.returncode == (73 if stop else 0), p.stderr[-1200:]
        x.check_db(end)
    assert all(path.exists() for leaves in x.loose.values() for path in leaves) and x.control_image() == controls


_LEGACY = """
import hashlib, json, sys
from pathlib import Path
from agent_py_agent.agent.conversation import store_wake_publication as receipt
from agent_py_agent.agent.conversation.store import ConversationStore
from agent_py_agent.agent.scheduler.repository import _ready_job_runs
from agent_py_agent.agent.user_space.home_runtime_query import _task_state_files_under, _task_workspace_payload
root, thread, old, new, day, at = json.load(sys.stdin)
root = Path(root)
s = ConversationStore(root/'conversations', initialize=False)
links, errs, receipts = {}, [], {}
for task in (old, new):
    link, error = s.tasks.link_report(thread, task)
    links[task] = [link.status, link.goal] if link else None
    if error: errs.append(task)
    receipts[task] = receipt.publication_receipt(s.storage, thread, 'scheduler-run:' + task)
states = {}
for path in _task_state_files_under(root/'runs', day):
    ws = _task_workspace_payload(path)
    assert not ws['state_load_error'] and not ws['workspace_load_error']
    states[ws['state']['task_id']] = ws['state']['status']
rows = [dict(run_id=new, job_id='done-new', status='done', scheduled_for=at-4000),
        dict(run_id=old, job_id='done-old', status='done', scheduled_for=at-4000),
        dict(run_id='ready', job_id='independent', status='queued', scheduled_for=at-1),
        dict(run_id='later', job_id='future', status='queued', scheduled_for=at-1, dispatch_after=at+3600)]
modules, cwd = {}, Path.cwd().resolve()
for name, module in tuple(sys.modules.items()):
    if name == 'agent_py_agent' or name.startswith('agent_py_agent.'):
        if getattr(module, '__file__', None):
            path = Path(module.__file__).resolve()
            assert path.suffix == '.py' and path.is_relative_to(cwd)
            modules[str(path.relative_to(cwd))] = hashlib.sha256(path.read_bytes()).hexdigest()
print(json.dumps(dict(links=links, errs=errs, receipts=receipts, states=states,
                      page=s.tasks.task_ids_page(thread), ready=[r['run_id'] for r in _ready_job_runs(rows, at)],
                      modules=modules)))
"""


@pytest.fixture(scope="module")
def releases():
    from agent_py_agent.agent.user_space.fr_export_old import FrozenReaders

    if not (Path(__file__).resolve().parents[2] / ".git").exists():
        pytest.skip("the two authenticated release readers need local git objects")
    with FrozenReaders() as archive:
        source12, _ = archive._tree(V1208)
        canon11, _ = archive._tree(V1117)
        export = os.environ.get("MY_AGENT_B2_LEGACY_EXPORT")
        source11 = Path(export).resolve(strict=True) if export else canon11
        # Before loading any older product code, compare the supplied export to the authenticated
        # git archive in its Python package. Never run setup or write a cache into either old release.
        if source11 != canon11:
            for original in (canon11 / "agent_py_agent").rglob("*.py"):
                other = source11 / original.relative_to(canon11)
                assert other.is_file() and not other.is_symlink() and other.read_bytes() == original.read_bytes()
        yield {"1208": (source12, source12), "1117": (source11, canon11)}


@pytest.mark.parametrize("release", ["1208", "1117"])
@pytest.mark.parametrize("channel", CHANNELS)
def test_authentic_old_readers_on_the_same_composed_owner(tmp_path, monkeypatch, releases, channel, release):
    x = Image(tmp_path, channel)
    x.attach_read_ports(monkeypatch)
    current = x.answers()

    # 库里的记录没有 inode，导回旧文件后 inode 必然是新的；时间和内容必须一字不差。
    def controls():
        return {p: facts[1:] for p, facts in x.control_image().items()}

    before = controls()
    source, canonical = releases[release]
    for packed in (False, True):
        if packed:
            for family in "RWT":
                x.publish(family)
                for p in x.loose[family]:
                    x.retain(p)
            archive = x.check_db("RWT")
        inp = [str(x.root), THREAD, OLD, NEW, DAY, WHEN]
        # 退回旧版：先把库里的记录写回旧文件，旧版自己读完后再让新版从文件接手。
        export_person(x.root)
        proc = _child(source, _LEGACY, inp)
        kept_files.close_connections(x.root, scope="user")
        assert proc.returncode == 0, proc.stderr[-1500:]
        data = json.loads(proc.stdout)
        modules = data.pop("modules")
        assert modules and all(_digest((canonical / rel).read_bytes()) == stamp for rel, stamp in modules.items())
        assert data == {"links": {OLD: ["completed", "count tiles"], NEW: None if packed else ["completed", "count tiles"]},
                        "errs": [], "receipts": {OLD: "handled", NEW: "" if packed else "handled"},
                        "states": {OLD: "DONE"} if packed else {OLD: "DONE", NEW: "DONE"},
                        "page": [[OLD] if packed else [OLD, NEW], None], "ready": ["ready"]}
        assert controls() == before
        if packed:
            assert x.check_db("RWT") == archive and not any(p.exists() for parts in x.loose.values() for p in parts)
        assert x.answers() == current


@pytest.mark.parametrize("channel", CHANNELS)
def test_late_workspace_and_receipt_views_keep_other_packed_facts(tmp_path, monkeypatch, channel):
    """Restore the run tree component and read a later loose receipt; no actual reschedule/publication."""
    from agent_py_agent.agent.user_space import kept_files

    with kept_files.writable_process_scope(False):
        x = Image(tmp_path, channel)
        for family in "RWT":
            x.publish(family)
            for p in x.loose[family]:
                x.retain(p)
        x.attach_read_ports(monkeypatch)
        initial, controls, archive = x.answers(), x.control_image(), x.check_db("RWT")
        with closing(x.read_db()) as db:
            reader = RunUnits(x.root, db, x.scope)
            relative = x.run.relative_to(x.root).as_posix()
            unit = reader.unit(relative)
            members = {name: reader.member(relative, name) for name in unit["files"]}
            assert set(members) == set(work._FILES)
            # Real, non-authorizing staging helper only. Never call the release-fence/writer entry point.
            staged = x.base / "component-restored"
            work._write_tree(x.base, (staged.name,), unit, members, work._write_member)
            assert not x.run.exists()
            for name, (raw, stamp, mode) in members.items():
                p = staged / name
                assert (p.read_bytes(), p.stat().st_mtime_ns, p.stat().st_mode & 0o777) == (raw, stamp, mode)
            staged.rename(x.run)
            assert x.answers() == initial and not x.record.exists()
            # A normal post-restore append is newer only in this loose view, not in any archived stream.
            timeline = x.run / "work/timeline.jsonl"
            previous = work.RunFileSource(timeline, x.run_files((timeline,))).read_bytes()
            with timeline.open("ab") as out:
                out.write(b'{"event":"observed"}\n')
            assert work.RunFileSource(timeline, x.run_files((timeline,))).read_bytes() == previous + b'{"event":"observed"}\n'
            assert reader.member(relative, "work/timeline.jsonl")[0] == previous
            # Real SA-11 expiry selection on the shared catalog. Do not actually retire anything.
            ttl = HANDLED_WAKE_RETENTION_DAYS * 86400
            args = (x.scope, wake.WAKE_LEDGER_STREAM, ttl)
            assert db.execute(wake._EXPIRED, (*args, WHEN + ttl - 1)).fetchone() is None
            eligible = db.execute(wake._EXPIRED, (*args, WHEN + ttl)).fetchall()
            assert len(eligible) == 1
            assert db.execute("SELECT stream FROM segment_catalog WHERE segment=?", eligible[0]).fetchone() == (wake.WAKE_LEDGER_STREAM,)
        old_signal = receipt.published_signal(x.store.storage, THREAD, "scheduler-run:" + NEW)
        later = replace(old_signal, wake_signal_id="wake-later-receipt", created_at=WHEN+60, handled_at=WHEN+61)
        dedupe = x.loose["W"][0]
        handled = x.store.storage.wake_handled_dir / (later.wake_signal_id + ".json")
        # An independent disk snapshot of a later, already-handled generation: NEVER invoke a sender.
        _save(dedupe, {**receipt._prepare(later, None, False), "phase": "published"})
        _save(handled, later.to_dict())
        assert receipt.published_signal(x.store.storage, THREAD, later.dedupe_key) == later
        assert x.answers()[:3] == initial[:3]
        assert x.control_image() == controls and x.check_db("RWT") == archive


def test_closed_compact_contract_does_not_hide_other_monitor_streams(tmp_path):
    """The release disallows fresh compact packing; historic compact stock must still block handoff."""
    from agent_py_agent.agent.contracts.pack_handoff import PENDING_PACK_HANDOFF
    from agent_py_agent.agent.conversation.store_io import COMPACT_PACK_STREAM
    from agent_py_agent.agent.user_space.fr_export_state import (
        Refusal,
        require_supported_pack_files,
    )

    x = Image(tmp_path, "local")
    for family in "RWT":
        x.publish(family)
    baseline = x.check_db("RWT"), x.control_image()
    assert COMPACT_PACK_STREAM in PENDING_PACK_HANDOFF
    require_supported_pack_files(x.root)
    domain, parts = PENDING_PACK_HANDOFF[COMPACT_PACK_STREAM]
    leaf = _save(x.root.joinpath(*parts, "fixture-stock.jsonl"), b"synthetic pre-existing stock\n")
    stamps = leaf.stat().st_ino, leaf.stat().st_mtime_ns, leaf.read_bytes()
    with pytest.raises(Refusal) as refusal:
        require_supported_pack_files(x.root)
    assert refusal.value.domain == domain
    assert stamps == (leaf.stat().st_ino, leaf.stat().st_mtime_ns, leaf.read_bytes())
    assert (x.check_db("RWT"), x.control_image()) == baseline
