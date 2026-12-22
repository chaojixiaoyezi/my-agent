set -eu
command -v lsof >/dev/null || sudo apt-get install -y lsof >/dev/null; [ -x /usr/sbin/lsof ] || sudo ln -s "$(command -v lsof)" /usr/sbin/lsof
S=$RUNNER_TEMP/seed; mkdir -p $S/home $S/app $S/tmp; export PYTHONPATH=$PWD
HOME=$S/home MY_AGENT_HOME=$S/app TMPDIR=$S/tmp python -m scripts.bench.seed_gateway_heap_runtime $S --bytes 402653184
nproc; free -g | sed -n 2p
python -m scripts.bench.purge_delay_pair $RUNNER_TEMP/pp1 $S/seed-runtime.db 8 240 60 $1 $2 || { tail -c 1500 $RUNNER_TEMP/pp1/*/cli-private.log; exit 1; }
