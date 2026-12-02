from __future__ import annotations

import json

from agent_py_agent.agent.assets.script_store_support import (
    apply_scheduler_batch,
    scheduler_batch_repository,
)
from agent_py_agent.agent.scheduler import monitor_state
from agent_py_agent.agent.scheduler.history_archive import STORE_PREIMAGE_NAME
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest


# LLM: 资产批量应用/撤销是 store.json 的第二个写者：必须与调度仓库写同一旧版本可解析形态，并在本版本首次写之前留原像。
# 函数用途: 覆盖批量写者的落盘编码与升级前原像。
def test_asset_batch_writes_the_rollback_safe_store_shape_and_keeps_the_preimage(tmp_path):
    owner_root = tmp_path / "home" / "owners" / "local" / "alice"
    owner_root.mkdir(parents=True, mode=0o700)
    repo = scheduler_batch_repository(owner_root)
    job = repo.create_job(SchedulerJobCreateRequest(
        name="m", prompt="x", thread_id="thread-m", source_task_id="task-m",
        schedule={"kind": "every", "every_seconds": 60, "anchor_at": 1000.0, "timezone": "UTC"},
        skill_refs=[], source_request_id="req:m", now=900.0))[0]
    job_id = str(job["job_id"])
    store_path = owner_root / "data" / "scheduler" / "store.json"
    preimage = store_path.with_name(STORE_PREIMAGE_NAME)
    preimage.unlink(missing_ok=True)  # the bytes on disk now stand for the store an older release wrote
    before = store_path.read_bytes()
    current = repo.get_job(job_id)
    monitor = monitor_state.update_monitor(dict(current), {}, 950.0)
    streak = {"count": 2, "investigation_status": "none"}
    monitor["rules"][0]["failure_streak"] = streak
    apply_scheduler_batch(owner_root, {job_id: {"before": current, "after": monitor}}, {})
    persisted = json.loads(store_path.read_text(encoding="utf-8"))["jobs"][job_id]
    assert all("failure_streak" not in rule for rule in persisted["rules"])
    assert persisted["rule_failure_streaks"] == {"rule1": streak}
    assert preimage.read_bytes() == before
    assert repo.get_job(job_id)["rules"][0]["failure_streak"] == streak
