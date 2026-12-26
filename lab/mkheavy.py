"""mkheavy.py <tree> <seed dir> <data dir> <feishu user> <conversations> <share>: made-up history of ONE Feishu person written with the product's own code.
share=1: as much as the administrator of the size table for that number of conversations; share=200: an ordinary person."""
import json, os, sys, time
from collections import Counter
from pathlib import Path
tree, origin, data, user, conv, share = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], int(sys.argv[5]), int(sys.argv[6])
os.umask(0o077)
os.environ.update(MY_AGENT_HOME=str(data), PYTHONDONTWRITEBYTECODE="1")
sys.path.insert(0, str(tree))
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from scripts.history_gate import assets, history, runtime
from scripts.prod_scale_fixture.databases import checkpoint
t0 = time.time()
prototype = origin / "home/owners/local/main"
source = history.Template.read(prototype)
kept_files.declare_writable_process()
base = ensure_my_agent_home(data)
total = history.sizes(conv)
plan = {k: n // share for k, n in total.items()}
plan["control_receipts"] = plan["finished_background_commands"] = 0
plan["model_calls"] = min(plan["model_calls"], 50000 // share)
plan["finished_monitor_rounds"] = max(1, min(plan["finished_monitor_rounds"], 300))
owner = ensure_owner_home(base.root, OwnerIdentity.provider_user("feishu", user))
now = time.time()
tasks = list(history.task_plan(owner, plan, now, source))
store, actual = history.conversations(owner, tasks, source)
print(user, "conversations", round(time.time() - t0, 1), flush=True)
actual.update(runtime.populate(owner, tasks, plan))
print(user, "databases", round(time.time() - t0, 1), flush=True)
actual["finished_monitor_rounds"] = assets.monitors(base, owner, tasks, prototype, plan["finished_monitor_rounds"], now)
every = int(os.environ.get("MONITOR", "0"))
if every:  # one live monitor per person, due again and again
    from agent_py_agent.agent.scheduler.due_index import SchedulerDueIndex
    from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest, SchedulerRepository
    who = owner.identity
    job_source, = json.loads((prototype / "data/scheduler/store.json").read_bytes())["jobs"].values()
    repo = SchedulerRepository(owner.home_dir / "data/scheduler", owner_provider=who.provider, owner_kind=who.owner_kind, owner_id=owner.owner_id,
                               due_owner_id=who.owner_id, due_index=SchedulerDueIndex(base.global_index_dir / "scheduler_due.sqlite3"))
    job, _ = repo.create_job(SchedulerJobCreateRequest(name="看守", prompt=f"WATCH-{user} 请报告检查结果", thread_id=tasks[-1].thread,
                                                       schedule=dict(job_source["schedule"], every_seconds=every, anchor_at=now), now=now))
if share == 1:
    actual["memory_candidates"] = assets.memory(prototype, owner.home_dir, tasks, plan["memory_candidates"])
    actual.update(assets.assets(owner, tasks, plan))
history.finish_curator(owner, tasks, plan["memory_candidates"])
kept_files.close_connections()
checkpoint(owner.home_dir / "runtime.db")
print(json.dumps({"user": user, "secs": round(time.time() - t0, 1), "counts": dict(actual)}), flush=True)
