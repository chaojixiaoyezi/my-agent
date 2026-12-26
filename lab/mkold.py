"""mkold.py <tree> <seed dir> <data dir> <feishu user> <share of the real counts, 1.0 = as our administrator>: adds release 1208's small files of the six numerous kinds,
made from the product's own records of the seed (all invented). Counts = what the administrator's account of this Mac really has."""
import hashlib, json, os, re, sys, time
from datetime import datetime
from pathlib import Path
tree, origin, data, user, share = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), Path(sys.argv[3]), sys.argv[4], float(sys.argv[5])
os.umask(0o077); os.environ.update(PYTHONDONTWRITEBYTECODE="1"); sys.path.insert(0, str(tree))
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.agent.user_space.kept_file_families import FAMILIES
COUNTS = {"user_ws_wake_dedupe": 55299, "user_ws_wake_handled": 55267, "user_runtime_fact_task": 51605, "user_ws_conv_thread": 45529, "user_ws_conv_background_claim": 37497, "user_context_bundle": 18777}
COUNTS = {f: n for f, n in COUNTS.items() if f in os.environ.get('ONLY', f)}
main = origin / "home/owners/local/main"; home = data / "owners/providers/feishu/users" / user
import sqlite3
db = sqlite3.connect(main / "runtime.db"); rows = {f: db.execute("select key from kept_files where family=? order by length(body) desc limit 1", (f,)).fetchone()[0] for f in COUNTS}; db.close()
def place(root, family, key):  # the '*' of the folder is the first part of the key
    star, _, rest = key.partition("/"); return root.joinpath(*(star if p == "*" else p for p in family.relative_dir), rest)
bodies = {f: kept_files.read(place(main, FAMILIES[f], k)).decode() for f, k in rows.items()}
scope = next((home / "workspace/runtime/workspaces").iterdir()).name
def h(kind, i, n): return hashlib.sha256(f"{user}/{kind}/{i}".encode()).hexdigest()[:n]
t0 = time.time(); now = float(int(time.time())); made = 0
for f, n in COUNTS.items():
    n = int(n * share); text = bodies[f].replace(str(main), str(home)).replace('"local/main"', json.dumps("feishu/" + user)); key = rows[f]
    ids = sorted(set(re.findall(r"(?:thread-|wake-|bgclaim-|gateway-attempt-|gwreq-msg-|bg-\d{10}-|taskrun-\d+-|agentrun-\d+-|attempt-\d+-|msg-|main-)[0-9a-f]{12,64}", text + key)), key=len, reverse=True)
    parts = re.split("(" + "|".join(map(re.escape, ids)) + r"|\b1798\d{6}(?:\.\d+)?\b|2026-12-2\dT[\d:.]+)", text) if ids else [text]; dirs = set()
    kpart = re.split("(" + "|".join(map(re.escape, ids)) + "|2026-12-2\\d)", key)
    for i in range(n):
        at = now - 9 * 86400 + i * (9 * 86400 - 7200) / 55300; new = {}  # the same moment for the same number in every kind
        def swap(p):
            if p in new: return new[p]
            if p.startswith("1798"): return f"{at:.6f}"
            if p.startswith("2026-12-2"): return datetime.fromtimestamp(at).isoformat() if "T" in p else datetime.fromtimestamp(at).date().isoformat()
            if p.startswith("main-"): new[p] = scope if p == key.split("/")[0] else p; return new[p]
            m = re.match(r"(.*?)([0-9a-f]{12,64})$", p); new[p] = m[1] + h(m[1].split("-")[0], i, len(m[2])); return new[p]
        body = "".join(swap(p) if j % 2 else p for j, p in enumerate(parts)); name = "".join(swap(p) if j % 2 else p for j, p in enumerate(kpart))
        path = place(home, FAMILIES[f], name)
        if path.parent not in dirs: path.parent.mkdir(parents=True, exist_ok=True); dirs.add(path.parent)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600); os.write(fd, body.encode()); os.close(fd); os.utime(path, (at, at)); made += 1
print(user, "old small files", made, "in", round(time.time() - t0, 1), "s", {f: len(b) for f, b in bodies.items()}, flush=True)
