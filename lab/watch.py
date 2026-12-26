"""watch.py <root> <out.json>: monitors every 120 s: first round after the start and the longest gap, per kind of person"""
import json, sys, collections
root, out = sys.argv[1:]; d = json.load(open(out)); rounds = collections.defaultdict(list)
for line in open(f"{root}/watch.log"): t, u = line.split(); rounds[u].append(float(t))
start = d["start"]; end = d["end"]
for kind in ("heavy", "light"):
    first, gap, count, none = [], [], [], 0
    for u in sorted(set(d["users"])):
        if kind not in u: continue
        r = rounds.get(u, [])
        if not r: none += 1; continue
        first.append(r[0] - start); count.append(len(r)); gap.append(max([b - a for a, b in zip(r, r[1:])] + [end - r[-1], r[0] - start]))
    if first: print(f"monitors of {kind}: people {len(first)} without any round {none}; first round after the start: half {sorted(first)[len(first)//2]:.0f} s, last {max(first):.0f} s; longest gap {max(gap):.0f} s; rounds per person {min(count)}-{max(count)} in {end-start:.0f} s")
    elif none: print(f"monitors of {kind}: nobody of {none} had a round")
