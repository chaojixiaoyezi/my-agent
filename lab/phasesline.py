"""phasesline.py <stacks.txt> <thread name part>: what that thread did, dump by dump, as a line of phases"""
import re, sys
text = open(sys.argv[1], errors="replace").read(); want = sys.argv[2]; deep = int(sys.argv[3]) if len(sys.argv) > 3 else 40
dumps = text.split("Timeout (")[1:]; last = None; n = 0; first = 0
skip = ("sqlite_lease", "sqlite_scope", "sqlite_connection", "recovery_guard", "schema.py", "contextlib", "registry.py", "threading", "concurrent/")
def label(b):
    fr = [f"{f.split('agent_py_agent/')[-1].replace('agent/','',1)}:{fn}" for f, l, fn in re.findall(r'File "([^"]+)", line (\d+) in (\S+)', b) if "/python3.14t/" not in f]
    fr = [x for x in fr if not any(s in x for s in skip)]
    keep = [x for x in fr if any(w in x for w in ("switch_family", "adopt_tables", "install", "session_list_index", "store_wake_publication", "message_scan", "observation_index", "guidance_pending", "usage_index", "run_intent", "task_call_retention", "tokens", "history_ledger", "locator", "hygiene", "curator"))]
    return " < ".join((keep or fr)[:5])
for i, d in enumerate(dumps):
    lab = None
    for b in re.split(r"\n(?=(?:Current thread|Thread) 0x)", d):
        if want in b.split("\n", 1)[0]: lab = label(b); break
    if lab != last:
        if last: print(f"{first*0.5:6.1f}-{i*0.5:6.1f} s  {last[:230]}")
        last, first = lab, i
print(f"{first*0.5:6.1f}-{len(dumps)*0.5:6.1f} s  {str(last)[:230]}")
