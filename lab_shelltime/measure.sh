#!/usr/bin/env bash
# lead 12-19 lab: run_command timing on native x86_64 Linux (GitHub runner), product source of this commit.
# Synthetic users only, fake loopback model (no LLM), no secrets. Levels of Feishu users; measure a Feishu user and local/main.
set -uo pipefail
L=$(cd "$(dirname "$0")" && pwd)
export MY_AGENT_HOME=$RUNNER_TEMP/mahome/data PYTHONUTF8=1
D=$MY_AGENT_HOME; O=$RUNNER_TEMP/out; mkdir -p $D/config $D/tmp $D/cache $O
step() { printf '%s %s\n' "$(date '+%H:%M:%S')" "$*"; }
cp $L/agent_config.x86.yaml $D/config/agent_config.yaml; chmod 600 $D/config/agent_config.yaml
cfg=$D/config/agent_config.yaml
python3 $L/fakeprov_shell.py $O/port $O/wire.jsonl 24 18080 > $O/fake.err 2>&1 &
for i in $(seq 1 50); do [ -s $O/port ] && break; sleep 0.2; done
step "setup model: $(python3 $L/setup_model.py $D http://127.0.0.1:18080/v1 2>&1 | tail -1)"
runas() {
  local n=$1 msg=$2 tag=$3 c=$cfg s
  if [ "$n" != 0 ]; then
    c=$RUNNER_TEMP/fs_${n}.yaml
    [ -f $c ] || { sed -e 's/^my_agent_owner_provider: .*/my_agent_owner_provider: "feishu"/' -e 's/^my_agent_owner_kind: .*/my_agent_owner_kind: "user"/' \
        -e "s/^my_agent_owner_id: .*/my_agent_owner_id: \"ou_synthshell$(printf %04d $n)\"/" $cfg > $c; chmod 600 $c; }
  fi
  s=$(date +%s)
  env MY_AGENT_CONFIG=$c TMPDIR=$D/tmp XDG_CACHE_HOME=$D/cache python3 -B -X utf8 -m agent_py_agent run "$msg" --save < /dev/null > $O/run_${tag}.log 2>&1
  echo "run n=$n tag=$tag rc=$? secs=$(( $(date +%s) - s ))"
}
tooltimes() { python3 - "$1" <<'PY'
import re, sys
xs = [float(m.group(2)) for line in open(sys.argv[1], errors='replace')
      for m in [re.search(r'\[工具\] round=(\d+) #\d+ run_command \S+ ([\d.]+)s:', line)] if m]
st = [m.group(1) for line in open(sys.argv[1], errors='replace') for m in [re.search(r'run_command (\S+) [\d.]+s:', line)] if m]
v = sorted(xs)
q = lambda f: v[min(len(v) - 1, int(len(v) * f))]
print(f"   tool totals n={len(v)} p50={q(.5)} p90={q(.9)} max={v[-1]} first={xs[0]} ok={sum(s.startswith('完成') for s in st)}" if v else "   no tool lines")
PY
}
have=0
for level in ${LEVELS:-1 10 100}; do
  step "seed users $((have + 1))..$level"
  for n in $(seq $((have + 1)) $level); do runas $n "SEED 合成用户 $n" seed$n > /dev/null; done
  have=$level
  step "owners now: $(ls $D/owners/providers/feishu/users 2>/dev/null | wc -l) feishu"
  for who in 1 0; do
    echo "{\"mark\": \"X${level}-u${who}\", \"t\": $(date +%s.%N)}" >> $O/wire.jsonl
    step "measure level=$level user=$who: $(runas $who "SHELL 计时 X$level" X${level}u${who})"
    tooltimes $O/run_X${level}u${who}.log
  done
done
python3 $L/wire_split.py $O/wire.jsonl > $O/wire_split.txt; grep -E '^==|gap:|dur:|reply->' $O/wire_split.txt
step DONE
