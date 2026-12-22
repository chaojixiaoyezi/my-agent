"""Lab only: which earlier file in the same pytest process turns the target red? Prints the smallest list found."""
import os, re, shutil, subprocess, sys, tempfile, time
from pathlib import Path
target, *files = Path('.github/lab-bisect.txt').read_text().split()
tfile = target.split('::')[0]; before = files[:files.index(tfile)]
def red(prefix):
    root = Path(tempfile.mkdtemp(prefix='bis_')); [(root / d).mkdir() for d in 'ht']
    env = dict(os.environ, HOME=str(root / 'h'), MY_AGENT_HOME=str(root / 'h/.my-agent'), TMPDIR=str(root / 't'))
    t = time.monotonic()
    out = subprocess.run([sys.executable, '-m', 'pytest', '-q', '-m', 'not slow', '--tb=short', '--timeout=120', f'--basetemp={root}/s', *prefix, tfile],
                         capture_output=True, text=True, env=env).stdout
    shutil.rmtree(root, ignore_errors=True)
    hit = [x for x in out.splitlines() if x.startswith(('FAILED ', 'ERROR ')) and target in x]
    last = next((x for x in reversed(out.splitlines()) if re.search(r' in [\d.]+s', x)), 'no summary')
    print(f'STEP prefix={len(prefix)} red={bool(hit)} {time.monotonic() - t:.0f}s | {last} | {hit[:1]}', flush=True)
    return bool(hit)
print('TARGET', target, 'predecessors', len(before), flush=True)
if red([]): print('RESULT red alone', flush=True); sys.exit(0)
if not red(before): print('RESULT not reproduced with the original order', flush=True); sys.exit(0)
cur = before
while len(cur) > 1:
    a, b = cur[:len(cur) // 2], cur[len(cur) // 2:]
    if red(b): cur = b
    elif red(a): cur = a
    else: break
print('RESULT smallest prefix:', *cur, sep='\n  ', flush=True)
