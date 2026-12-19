"""Old releases recover new quota receipts on a fully readable, ordinary offline owner."""
import errno
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest

from agent_py_agent.agent.scheduler.repository import (
    SchedulerJobCreateRequest,
    SchedulerRepository,
    SchedulerRunFinish,
)
from agent_py_agent.agent.user_space import owner_quota as quota
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import (
    OwnerIdentity,
    ensure_owner_home,
    home_paths_with_owner,
)


def _completed_local_delivery(home, channel, tmp_path):
    # One real repository run; the only transport is an in-process fixture that appends to a local file.
    provider, kind, owner_id = ("feishu", "user", "ou_compat") if channel == "feishu" else ("local", "main", "main")
    repo = SchedulerRepository(home.owner_scheduler_dir, owner_provider=provider, owner_kind=kind,
                               owner_id=owner_id, default_timezone="UTC")
    due = int(time.time()) - 60
    job, _ = repo.create_job(SchedulerJobCreateRequest(
        name="one offline run", prompt="local fixture", thread_id="fixture",
        schedule={"kind": "at", "at": datetime.fromtimestamp(due, timezone.utc).isoformat(), "timezone": "UTC"},
        now=due - 60,
    ))
    queued, = repo.reserve_due_runs(now=due)
    run_id = queued["run_id"]
    claimed = repo.claim_run(run_id, lease_seconds=30, now=due)
    assert claimed is not None
    with (tmp_path / "local-delivery.log").open("a", encoding="utf-8") as local_sink:
        local_sink.write("delivered once\n")
    repo.record_delivery_receipt(run_id, "origin", {
        "state": "committed", "external_sent": False, "specs": ["origin"], "planned_specs": ["origin"],
    })
    finished = repo.finish_run(run_id, claimed["claim_id"], SchedulerRunFinish("done", delivery_status="local_only", now=due + 1))
    assert finished["status"] == "done"
    return job["job_id"], run_id


def _write_receipt(home, phase, patch):
    root = Path(home.owner_home_dir)
    workspace = Path(home.owner_workspace_dir)
    # Empty on both sides of the rollback: no hidden usage and no legacy admission while access is denied.
    directory = root / "00-empty"
    directory.mkdir()
    witness = workspace / "note"
    witness.write_bytes(b"unchanged")
    quota_path = Path(home.owner_quota_json)
    policy = json.loads(quota_path.read_bytes())
    quota_path.write_text(json.dumps({**policy, "max_disk_mb": 64}))
    rel = directory.relative_to(root).as_posix()
    first = quota.reconcile_owner_quota_slice(root, max_entries=2048, max_ms=5000)
    assert first["complete"] and quota._read_quota_ledger(root)["usage_authoritative"]
    if phase == "complete_drift":
        source = quota._quota_stamp_unchanged

        def unavailable(fd, path, row):
            if path == rel:
                raise OSError(errno.EIO, "temporary directory metadata read failure")
            return source(fd, path, row)

        with patch.context() as scope:
            scope.setattr(quota, "_quota_stamp_unchanged", unavailable)
            step = quota.reconcile_owner_quota_slice(root, max_entries=2048, max_ms=5000)
        assert step["complete"] and step["cursor"]["drift"] == {"path": rel, "reason": "quota_drift:EIO"}
        return
    # In the 16-entry trial the first reported error was also the last slice; one entry exposes the mid-pass row.
    directory.chmod(0)
    try:
        try:
            list(directory.iterdir())
        except PermissionError:
            while True:
                step = quota.reconcile_owner_quota_slice(
                    root, max_entries=1 if phase == "mid_unlistable" else 2048, max_ms=5000,
                )
                if step["cursor"].get("unlistable") or step["complete"]:
                    break
        else:
            pytest.skip("this runner can read a mode-000 fixture")
    finally:
        directory.chmod(0o700)
    assert step["complete"] is (phase == "complete_unlistable")
    assert step["cursor"]["unlistable"] == [{"path": rel, "reason": "quota_unlistable:EACCES"}]


# A real export is the only product on this subprocess's import path. Direct quota reconciliation
# after maintenance must complete a NEW full epoch before we request any positive growth.
_OLD = """import json, sys, time
from pathlib import Path
from agent_py_agent.agent.scheduler.repository import SchedulerRepository
from agent_py_agent.agent.user_space import owner_maintenance, owner_quota as q
from agent_py_agent.agent.user_space.home_layout import home_paths
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, resolve_owner_home, home_paths_with_owner
base, root, channel = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3]
paths = home_paths(base)
if channel == 'feishu':
    paths = home_paths_with_owner(paths, resolve_owner_home(base, OwnerIdentity.provider_user('feishu', 'ou_compat')))
assert Path(paths.owner_home_dir) == root
assert Path(q.__file__).resolve().is_relative_to(Path.cwd().resolve())
before = q._read_quota_ledger(root)
assert before['dirty_since'] is not None and before['usage_authoritative'] is False
assert q.owner_quota_reconcile_pending(root)
old_epoch = before['reconcile_cursor']['epoch']
tick = owner_maintenance.run_owner_retention_if_due(
    paths, now=time.time() + 60, include_global_indexes=False, quota_max_entries=2048, quota_max_ms=5000)
assert tick.ran, tick
while True:
    progress = q.reconcile_owner_quota_slice(root, max_entries=2048, max_ms=5000)
    if progress['complete'] and progress['cursor']['epoch'] != old_epoch:
        break
row = q._read_quota_ledger(root)
assert row['usage_authoritative'] and row['dirty_since'] is None
workspace = Path(paths.owner_workspace_dir)
assert (workspace / 'note').read_bytes() == b'unchanged'
enforcer = q.owner_quota_enforcer_from_policy(root)
normal = workspace / 'ordinary'
with enforcer.reserve([q.OwnerQuotaChange(normal, 2)]):
    normal.write_bytes(b'ok')
assert normal.read_bytes() == b'ok'
# A request larger than the *entire* policy limit requires no inference about the starting count.
refused = workspace / 'over-policy'
try:
    with enforcer.admission() as admission:
        admission.check([q.OwnerQuotaChange(refused, enforcer.max_bytes + 1)])
except q.OwnerQuotaExceeded as exc:
    assert exc.projection.projected_bytes > exc.projection.max_bytes == enforcer.max_bytes
    reason = type(exc).__name__
else:
    raise AssertionError('expected policy-size refusal')
assert not refused.exists() and (workspace / 'note').read_bytes() == b'unchanged'
provider, kind, oid = ('feishu', 'user', 'ou_compat') if channel == 'feishu' else ('local', 'main', 'main')
old_scheduler = SchedulerRepository(paths.owner_scheduler_dir, owner_provider=provider, owner_kind=kind,
                                   owner_id=oid, default_timezone='UTC')
job_id, run_id = sys.argv[5:7]
assert old_scheduler.reserve_due_runs(now=time.time()+60) == []
history, errors = old_scheduler.history(job_id=job_id)
assert not errors and [(item['run_id'], item['status']) for item in history] == [(run_id, 'done')]
recorded = old_scheduler.delivery_receipts(run_id)
assert list(recorded) == ['origin'] and recorded['origin']['state'] == 'committed'
assert recorded['origin']['run_delivery_complete'] and not recorded['origin']['external_sent']
print(json.dumps({'maintenance':tick.status, 'initially_dirty':True, 'fresh_epoch':True,
                  'verified_clean':True, 'ordinary_bytes':normal.stat().st_size, 'oversize':reason,
                  'export':Path.cwd().name, 'channel':channel, 'state':sys.argv[4],
                  'repeat_due':0, 'terminal_rows':len(history), 'local_receipts':len(recorded)}))
"""


@pytest.mark.parametrize("release", ["MY_AGENT_RELEASE_1208_EXPORT", "MY_AGENT_B2_LEGACY_EXPORT"])
@pytest.mark.parametrize("channel", ["local/main", "feishu"])
@pytest.mark.parametrize("phase", ["mid_unlistable", "complete_unlistable", "complete_drift"])
def test_old_maintenance_then_clean_admission(tmp_path, monkeypatch, phase, channel, release):
    value = os.getenv(release)
    if value is None:
        pytest.skip(f"configure {release} for real release interoperability")
    export = Path(value).resolve(strict=True)
    home = ensure_my_agent_home(tmp_path / "home")
    if channel == "feishu":
        home = home_paths_with_owner(home, ensure_owner_home(home.root, OwnerIdentity.provider_user("feishu", "ou_compat")))
    job_id, run_id = _completed_local_delivery(home, channel, tmp_path)
    _write_receipt(home, phase, monkeypatch)
    root = Path(home.owner_home_dir)
    receipt = tmp_path / "release-quota-recovery.json"
    with receipt.open("w", encoding="utf-8") as output:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "gil=0", "-c", _OLD, str(home.root), str(root), channel, phase, job_id, run_id],
            cwd=export, env={**os.environ, "PYTHONPATH": str(export), "MY_AGENT_HOME": str(home.root)},
            stdout=output, stderr=subprocess.PIPE, text=True,
        )
    assert result.returncode == 0, result.stderr
    observed = json.loads(receipt.read_text(encoding="utf-8"))
    assert observed == {"maintenance": "success", "initially_dirty": True, "fresh_epoch": True, "verified_clean": True,
                        "ordinary_bytes": 2, "oversize": "OwnerQuotaExceeded", "export": export.name,
                        "channel": channel, "state": phase, "repeat_due": 0, "terminal_rows": 1, "local_receipts": 1}
    assert (tmp_path / "local-delivery.log").read_text(encoding="utf-8") == "delivered once\n"

    # The new reader can also resume the old writer's clean, settled account unchanged.
    checked = quota.reconcile_owner_quota_slice(root, max_entries=2048, max_ms=5000)
    assert checked["complete"] and quota._read_quota_ledger(root)["usage_authoritative"]
    assert (Path(home.owner_workspace_dir) / "ordinary").read_bytes() == b"ok"
