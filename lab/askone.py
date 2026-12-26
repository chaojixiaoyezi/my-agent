"""askone.py <tree> <root with home/> <out.json> <user>...: start the gateway from the tree on this home, everybody given asks one question at once, then a second one; memory every second"""
import ctypes, json, os, sys, threading, time
from pathlib import Path
tree, root, out, users = Path(sys.argv[1]).resolve(), Path(sys.argv[2]), sys.argv[3], sys.argv[4:]
os.umask(0o077); os.environ.clear()
(root / "tmp").mkdir(exist_ok=True)
os.environ.update(HOME=str(root), MY_AGENT_HOME=str(root / "home"), TMPDIR=str(root / "tmp"), PATH="/usr/bin:/bin", PYTHONPATH=str(tree), PYTHONDONTWRITEBYTECODE="1", PYTHONNOUSERSITE="1")
sys.path.insert(0, str(tree)); os.chdir(root)
from scripts.history_gate import gateway as g
if "WATCH-" not in Path(g.__file__).read_text(): sys.exit("gateway.py has no monitor notes")
from agent_py_agent.agent.gateway_parts import request_worker
real_wait = request_worker.wait_for_gateway_response
request_worker.wait_for_gateway_response = lambda paths, rid, limit: real_wait(paths, rid, 1500)
if sys.platform == "darwin":
    import struct
    lib = ctypes.CDLL("/usr/lib/libproc.dylib")
    def memory(pid):
        c = ctypes.create_string_buffer(512); assert lib.proc_pid_rusage(pid, 4, c) == 0
        return struct.unpack_from("<%dQ" % 32, c, 16)[7] / 1e6  # phys_footprint
else:
    def memory(pid): return int([l for l in open(f"/proc/{pid}/status") if l.startswith("VmRSS")][0].split()[1]) / 1e3
start = time.time()
with g.gateway(root) as client:
    client.peer.settimeout(900); pid = json.loads(client.paths.state.read_bytes())["pid"]; up = time.time() - start
    seen, stop = [], threading.Event()
    def watch():
        while not stop.wait(1): seen.append((round(time.time() - start, 1), round(memory(pid))))
    threading.Thread(target=watch, daemon=True).start()
    time.sleep(3); base = memory(pid); rows = []; lock = threading.Lock(); post_lock = threading.Lock(); real_post = client.post
    def post(body, tools=()):
        with post_lock: return real_post(body, tools)  # one local socket for all
    client.post = post
    def one(u):
        for n in (1, 2):
            t = time.time(); r = client.ask(user=u); 
            with lock: rows.append((u, n, round(time.time() - t, 2), r["ok"]))
    over = threading.Event()
    def many(u):  # an ordinary person: one question every 5 s while the heavy ones convert
        n = 0
        while not over.is_set():
            n += 1; t = time.time(); r = client.ask(user=u)
            with lock: rows.append((u, n, round(time.time() - t, 2), r["ok"]))
            over.wait(5)
    ls = [threading.Thread(target=many, args=(u,)) for u in users if "light" in u]; ts = [threading.Thread(target=one, args=(u,)) for u in users if "light" not in u]
    [t.start() for t in ts + ls]; [t.join() for t in ts]; over.set(); [t.join() for t in ls]
    answered = time.time() - start
    tail = float(os.environ.get("TAIL", "0")) or 60; time.sleep(tail); stop.set()
json.dump({"start": start, "end": time.time(), "users": users, "up": up, "base": base, "rows": rows, "memory": seen}, open(out, "w"))
print("gateway up after", round(up, 1), "s; memory before", round(base), "MB; peak", max(m for _, m in seen), "MB; at the end", seen[-1][1], "MB")
for r in sorted(r for r in rows if "light" not in r[0]): print(r)
l = sorted(r[2] for r in rows if "light" in r[0])
if l: print("ordinary people:", len(l), "questions, half", l[len(l) // 2], "95 %", l[int(len(l) * .95)], "longest", l[-1], "not ok", sum(not r[3] for r in rows if "light" in r[0]))
