"""Per-command timing from the fake provider wire log: dur = product-reported duration_ms; gap = reply->next request;
shell = reply -> moment the python T command started (only T rows). usage: wire_split.py <wire.jsonl> [mark]"""
import json, re, sys
rows = [json.loads(l) for l in open(sys.argv[1]) if l.strip()]
want = sys.argv[2] if len(sys.argv) > 2 else None
cur, prev, out = None, None, {}
for r in rows:
    if 'mark' in r:
        cur, prev = r['mark'], None
        continue
    if want and cur != want:
        continue
    lt = r.get('last_tool') or ''
    d = re.search(r'duration_ms=(\d+)', lt); T = re.search(r'T (\d+\.\d+)', lt)
    st = re.search(r'status=(\w+)', lt)
    if prev is not None and r['kind'] in ('shell', 'business') and d:
        out.setdefault(cur, []).append({'cmd': prev[1], 'dur': int(d.group(1)) / 1000, 'gap': round(r['t'] - prev[0], 2),
            'shell': round(float(T.group(1)) - prev[0], 2) if T else None, 'status': st.group(1) if st else '?'})
    prev = (r['t'], json.loads(r['cmd'])['command'] if r.get('cmd') else '') if r['kind'] == 'shell' else None
q = lambda v, f: sorted(v)[min(len(v) - 1, int(len(v) * f))]
for mark, rs in out.items():
    print('==', mark, 'n', len(rs))
    for x in rs:
        print('  ', json.dumps(x, ensure_ascii=False))
    for k in ('gap', 'dur'):
        v = [x[k] for x in rs]
        print(f"   {k}: p50={q(v, .5):.2f}s p90={q(v, .9):.2f}s max={max(v):.2f}s")
    s = [x['shell'] for x in rs if x['shell'] is not None]
    if s:
        print(f"   reply->shell start: p50={q(s, .5):.2f}s max={max(s):.2f}s")
