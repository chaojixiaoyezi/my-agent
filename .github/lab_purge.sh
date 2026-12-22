set -eu
command -v lsof >/dev/null || sudo apt-get install -y lsof >/dev/null; [ -x /usr/sbin/lsof ] || sudo ln -s "$(command -v lsof)" /usr/sbin/lsof
S=$RUNNER_TEMP/seed; mkdir -p $S/home $S/app $S/tmp; export PYTHONPATH=$PWD
HOME=$S/home MY_AGENT_HOME=$S/app TMPDIR=$S/tmp python -m scripts.bench.seed_gateway_heap_runtime $S --bytes 402653184
nproc; free -g | sed -n 2p
python -m scripts.bench.purge_delay_pair $RUNNER_TEMP/pp1 $S/seed-runtime.db 4 90 5 0 || true
id -un; command -v bwrap || echo no-bwrap; env | grep -iE '_proxy=' | cut -c1-60 || true
for f in $RUNNER_TEMP/pp1/*/cli-private.log; do wc -l $f; cut -c1-260 $f | sort | uniq -c | sort -rn | head -40; done
