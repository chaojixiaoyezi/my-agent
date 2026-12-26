#!/bin/bash
# run.sh <heavy> <ordinary> <share>: the first minutes after the upgrade with several very old accounts, everything invented
T=$PWD; W=$1; H=$2; L=$3; share=$4; S=$W/seed; R=$W/run; J=$(nproc); export MONITOR=120
python3 -m compileall -q -j 0 agent_py_agent/agent agent_py_agent/cli scripts > /dev/null 2>&1; nproc; free -m | sed -n 1,2p; df -h "$W" | tail -1
python3 -I -B lab/mkseed.py "$T" "$S" | tail -1; mkdir -p "$R"
(for i in $(seq -f '%02g' 1 "$L"); do echo "ou_light_$i 200"; done; for i in $(seq -f '%02g' 1 "$H"); do echo "ou_heavy_$i 1"; done) | while read -r u s; do
  python3 -I -B lab/mkheavy.py "$T" "$S" "$R/home" "$u" 200 "$s" 2>/dev/null < /dev/null | tail -1 | cut -c1-70; python3 -I -B lab/back.py "$T" "$R/home" "$u" 2>&1 < /dev/null | tail -1; done
seq -f 'ou_heavy_%02g' 1 "$H" | xargs -P "$J" -I{} python3 -I -B lab/mkold.py "$T" "$S" "$R/home" {} "$share" | cut -c1-110
for u in $(ls "$R/home/owners/providers/feishu/users" | head -30 | grep -E 'heavy_01|light_01'); do echo "$u files $(find "$R/home/owners/providers/feishu/users/$u" -type f | wc -l)"; done; df -h "$W" | tail -1
sync; echo 3 | sudo tee /proc/sys/vm/drop_caches > /dev/null
(vmstat -t 10 > "$W/vmstat.txt" &) 2>/dev/null
[ "$H" -le 3 ] && touch "$R/want-stacks"
echo "=== everybody asks at once: $H heavy, $L ordinary"; date +%T
TAIL=200 python3 -I -B lab/askone.py "$T" "$R" "$W/out.json" $(seq -f 'ou_heavy_%02g' 1 "$H") $(seq -f 'ou_light_%02g' 1 "$L"); date +%T
python3 -I lab/watch.py "$R" "$W/out.json"
echo "tracebacks $(grep -c Traceback "$R/gateway.log")"; grep -vE "INFO|WAKE_LOCATOR_SOURCE|SQLITE_SCHEMA" "$R/gateway.log" | grep -E "ERROR|WARN|FAILED|DEFERRED|locked|Error" | sed -E 's/[0-9]{4}-[0-9-]+T?[ 0-9:,.]+//; s/ou_[a-z]+_[0-9]+/ou/g; s/[0-9a-f]{12,}/#/g' | cut -c1-170 | sort | uniq -c | sort -rn | head -25
awk 'NR>2 && $1 ~ /^[0-9]+$/ {n++; r+=$1; b+=$2; bi+=$9; bo+=$10; us+=$13; sy+=$14; id+=$15; wa+=$16} END {if (n) printf "machine: running %.1f blocked %.1f read %.0f KB/s write %.0f KB/s user %.0f%% system %.0f%% idle %.0f%% waiting for disk %.0f%%\n", r/n, b/n, bi/n, bo/n, us/n, sy/n, id/n, wa/n}' "$W/vmstat.txt"
for u in heavy_01 light_01; do echo "$u files at the end $(find "$R/home/owners/providers/feishu/users/ou_$u" -type f | wc -l)"; done
echo "=== tracebacks"; grep -n -A40 Traceback "$R/gateway.log" | sed -E 's/ou_[0-9a-zA-Z_]+/ou/g; s/[0-9a-f]{10,}/#/g' | cut -c1-230 | grep -vE '^[0-9]+-\s+[~^]+$' | head -120
[ -f "$R/stacks.txt" ] && for t in gw-exec_0 gw-exec_1 gw-exec_2; do echo "=== phases $t"; python3 -I lab/phasesline.py "$R/stacks.txt" "$t" | grep -v "None$" | cut -c1-230 | head -70; done
true
