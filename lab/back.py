"""back.py <tree> <home> <feishu user>: writes one person's rows back into the small files of release 1208 (the function the official way back uses)"""
import os, sys, time
from pathlib import Path
tree, data, user = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3]
os.umask(0o077); os.environ.update(MY_AGENT_HOME=str(data), PYTHONDONTWRITEBYTECODE="1"); sys.path.insert(0, str(tree))
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import kept_export
kept_files.declare_writable_process()
home = data / "owners/providers/feishu/users" / user
t0 = time.time(); print("rows, bytes", kept_export.count_person(home), flush=True)
kept_export.export_person(home); kept_export.forget_person_projections(home); kept_files.close_connections()
n = sum(len(f) for _, _, f in os.walk(home)); print(user, "files now", n, "in", round(time.time() - t0, 1), "s")
