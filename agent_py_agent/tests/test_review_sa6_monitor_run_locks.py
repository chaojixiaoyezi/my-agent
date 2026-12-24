"""Ordinary post-settlement writers and crash recovery on isolated synthetic monitor runs."""
from __future__ import annotations

import json
import os
import select
import subprocess
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.memory_archive.task_workspace import ensure_subagent_task_workspace
from agent_py_agent.agent.subagents.model_task import SubAgentTask
from agent_py_agent.agent.user_space.run_workspace import (
    FinishRunWorkspaceRequest,
    finish_run_workspace,
)
from agent_py_agent.tests.test_fr_monitor_run_files import BODIES, _page, _run, _snapshot
from agent_py_agent.tests.test_fr_monitor_run_files import (
    owner as owner,  # reuse both synthetic owner fixtures
)

pytestmark = pytest.mark.skipif(os.name != "posix", reason="this sidecar retirement is POSIX-only")


def _settle(home):
    # The rollout watermark is from the preceding day; these runs were born after it.
    return _page(home, since=(datetime.now(UTC) - timedelta(days=1)).date().isoformat())


def _child_env():
    return {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2]), "PYTHONDONTWRITEBYTECODE": "1"}


def _finish_parent(owner, task, work, claim, terminal, link):
    assert finish_run_workspace(FinishRunWorkspaceRequest(root=work.parent, request_id=task, run_id=task,
                                                         task_id=task, status=terminal))
    with owner.store.tasks.transition_guard(task):
        assert owner.store.tasks.update_status({"task_id": task, "status": link, "now": time.time()}).status == link
    assert owner.store.claims.finish({"thread_id": owner.thread, "claim_id": claim["claim_id"], "status": "finished",
                                     "now": time.time()})["status"] == "finished"


@pytest.mark.parametrize(("terminal", "link"), [("CANCELLED", "cancelled"), ("TIMEOUT", "failed")])
def test_parent_closeout_keeps_the_two_live_children_shared_locks(owner, terminal, link):
    task, work = _run(owner, 537, finish=False)
    claim = owner.store.claims.load(owner.thread)
    children = [
        SubAgentTask(id=f"review-child-{i}", root_id=task, parent_id=task, depth=1, goal="Count tiles",
                     thought="", plan=[], status="RUNNING", attributes={"run_workspace": {"task_root": str(work.parent)}})
        for i in (1, 2)
    ]
    for child in children:
        paths = ensure_subagent_task_workspace(workspace=owner.home.owner_home_dir, task=child)
        assert paths.state_json == work / "state.json" and paths.timeline_jsonl == work / "timeline.jsonl"
    _finish_parent(owner, task, work, claim, terminal, link)
    for child in children:
        assert json.loads((work / "agents" / child.id / "state.json").read_text())["status"] == "RUNNING"

    names = ("state.json.lock", "timeline.jsonl.lock")
    original = {name: (work / name).stat().st_ino for name in names}
    _settle(owner.home)  # closed parent, same two outstanding writers; grace has elapsed
    observed = {name: (work / name).stat().st_ino for name in names if (work / name).exists()}
    for child in children:
        child.status = "DONE"
        ensure_subagent_task_workspace(workspace=owner.home.owner_home_dir, task=child)
    state = json.loads((work / "state.json").read_text())
    assert state["status"] == terminal and set(state["child_run_ids"]) == {child.id for child in children}
    assert observed == original, "both running children still own real write paths to the parent's state and timeline"


# The worker uses actual open/flock, publication, and JSONL writes. A profile event merely pauses
# this test-owned process after the real open. It does not substitute filesystem operations.
_WRITER = """
import json, os, sys
from pathlib import Path
from agent_py_agent.agent.agent_core.run_task_workspace_writer import _publish_sandbox_tmp_outputs
from agent_py_agent.agent.common import nofollow_fs as fs
root, task, kind, owner_home = Path(sys.argv[1]), sys.argv[2], sys.argv[3], Path(sys.argv[4])
target = 'state.json.lock' if kind == 'child' else 'timeline.jsonl.lock'
work_ino = (root/'work').stat().st_ino
opens = 0
def is_target(code, names):
    if code is fs._open_regular_directly.__code__:
        return names['target'] == os.path.realpath(root/'work'/target)
    return (code in (fs._openat_file.__code__, fs._open_lock_directly.__code__) and names.get('name') == target
            and os.fstat(names['parent_fd']).st_ino == work_ino)
def pause(frame, event, function):
    global opens
    if event == 'c_return' and function is os.open and is_target(frame.f_code, frame.f_locals):
        opens += 1
        if opens == 1:
            print('opened', flush=True)
            assert sys.stdin.readline() == 'resume\\n'
sys.setprofile(pause)
if kind == 'child':
    from agent_py_agent.agent.subagents.model_task import SubAgentTask
    from agent_py_agent.agent.subagents.services.task_workspace_adapter import sync_task_workspace_fields
    child = SubAgentTask(id='review-late-child', root_id=task, parent_id=task, depth=1, goal='Count tiles',
                         thought='', plan=[], status='DONE', attributes={'run_workspace': {'task_root': str(root)}})
    try:
        sync_task_workspace_fields(owner_home, child)
        published = 'saved'
    except OSError as exc:
        published = type(exc).__name__
else:
    published = _publish_sandbox_tmp_outputs(root, task)
sys.setprofile(None)
print(json.dumps([published, opens]))
"""


def _run_overlapping_writer(owner, task, work, kind):
    args = [sys.executable, "-B", "-c", _WRITER, str(work.parent), task, kind, str(owner.home.owner_home_dir)]
    with subprocess.Popen(args, env=_child_env(), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.PIPE, text=True) as writer:
        try:
            assert select.select([writer.stdout], [], [], 120)[0], "writer did not reach its lock-open boundary"
            assert writer.stdout.readline().strip() == "opened"
            _settle(owner.home)
            out, err = writer.communicate(input="resume\n", timeout=120)
        finally:
            if writer.poll() is None:
                writer.kill()
                writer.wait(timeout=20)
    assert writer.returncode == 0, err[-1000:]
    return json.loads(out)


def test_late_output_is_recorded_once_when_a_single_retirement_overlaps_open(owner):
    task, work = _run(owner, 538)
    source = work / ".sandbox-tmp"
    source.mkdir()
    (source / "tiles.txt").write_bytes(b"seven blue tiles\n")
    published, opens = _run_overlapping_writer(owner, task, work, "output")
    events = [json.loads(row) for row in (work / "timeline.jsonl").read_text().splitlines()]
    recorded = [e["count"] for e in events if e.get("event_type") == "sandbox_tmp_published" and e["run_id"] == task]
    assert (work.parent / "output" / ".sandbox-tmp" / "tiles.txt").read_bytes() == b"seven blue tiles\n"
    assert (published, recorded) == (["tiles.txt"], [1]), f"output exists but publication/ledger disagree; lock opens={opens}"
    assert 1 <= opens <= 2, "one ordinary retirement needs at most one automatic reopen"


def test_late_child_save_reaches_its_state_and_timeline_during_one_retirement(owner):
    from agent_py_agent.agent.subagents.services.task_workspace_adapter import (
        sync_task_workspace_fields,
    )

    task, work = _run(owner, 541, finish=False)
    child = SubAgentTask(id="review-late-child", root_id=task, parent_id=task, depth=1, goal="Count tiles",
                         thought="", plan=[], status="RUNNING", attributes={"run_workspace": {"task_root": str(work.parent)}})
    sync_task_workspace_fields(owner.home.owner_home_dir, child)
    _finish_parent(owner, task, work, owner.store.claims.load(owner.thread), "DONE", "completed")
    outcome, opens = _run_overlapping_writer(owner, task, work, "child")
    state = json.loads((work / "agents" / child.id / "state.json").read_text())
    rows = [json.loads(row) for row in (work / "timeline.jsonl").read_text().splitlines()]
    terminal = sum(r.get("event") == "task_workspace_synced" and r.get("run_id") == child.id and r.get("status") == "DONE"
                   for r in rows)
    assert (outcome, state["status"], terminal) == ("saved", "DONE", 1)
    assert 1 <= opens <= 2


_CRASH = """
import os, sys, time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from agent_py_agent.agent.user_space.owner_maintenance import _run_workspace_lock_page
from agent_py_agent.agent.user_space.run_workspace_locks import _Run
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, home_paths_with_owner, resolve_owner_home
base = home_paths(Path(sys.argv[1]))
ident = OwnerIdentity.local_main() if sys.argv[2] == 'local' else OwnerIdentity.provider_user('feishu', 'ou_run_lock_fixture')
home = home_paths_with_owner(base, resolve_owner_home(base.root, ident))
phase = sys.argv[3]
removed = 0
def stop(frame, event, function):
    global removed
    if frame.f_code is _Run.release.__code__:
        if event == 'call' and phase == 'borrowed':
            os._exit(71)
        if event == 'c_return' and function is os.unlink:
            removed += 1
            if removed == 3 and phase == 'third':
                os._exit(71)
        if event == 'return' and phase == 'released':
            os._exit(71)
sys.setprofile(stop)
cursor = None
for _ in range(64):
    result = _run_workspace_lock_page(home, SimpleNamespace(legal_hold=False, load_errors=()),
                                      time.time()+7200, cursor, {"run_workspace_locks": {
                                          "since": (datetime.now(UTC)-timedelta(days=1)).date().isoformat()}})
    if not result['partial']:
        break
    cursor = result['cursor']
sys.exit(72)
"""


@pytest.mark.parametrize("phase", ["borrowed", "third", "released"])
def test_writer_death_during_cleanup_changes_no_body_or_next_run(owner, phase):
    task, work = _run(owner, 539)
    bodies = [work / name for name in BODIES] + [owner.store.storage.task_path(task)]
    before = _snapshot(bodies)
    result = subprocess.run([sys.executable, "-B", "-c", _CRASH, str(owner.home.root), owner.channel, phase],
                            env=_child_env(), capture_output=True, text=True, timeout=120)
    assert result.returncode == 71, result.stderr[-1000:]
    lost = sum(not (work / (name + ".lock")).exists() for name in BODIES)
    if phase == "released":
        assert lost >= 1
    else:
        assert lost == {"borrowed": 0, "third": 3}[phase]
    assert _snapshot(bodies) == before
    _settle(owner.home)
    assert _settle(owner.home)[0] == 0 and _snapshot(bodies) == before
    assert finish_run_workspace(FinishRunWorkspaceRequest(root=work.parent, request_id=task, run_id=task,
                                                         task_id=task, status="DONE"))
    assert _snapshot(bodies) == before
    _, another = _run(owner, 540)
    assert json.loads((another / "state.json").read_text())["status"] == "DONE"
