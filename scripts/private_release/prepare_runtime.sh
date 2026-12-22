#!/usr/bin/env bash
# LLM: 仅在隔离 Ubuntu 20.04 构建根中运行；网络只用于构建期解析依赖，交付物安装不联网。
# 模块用途: 从原 production wheel 安装完整 headless 依赖；编译与封装由 build.py 单独执行。
set -euo pipefail
source "$(dirname -- "${BASH_SOURCE[0]}")/../sync_local_runtime.sh"
root="${1:?传入构建目录}"
source_dir="${2:?传入冻结源码目录}"
# 只接受自由线程基座：编译标志 Py_GIL_DISABLED=1，且 -I 启动时 GIL 关闭；否则在复制运行时和 pip 之前拒绝。
"$root/bin/python3" -I -c 'import sys, sysconfig; sys.exit("离线发行需要 Python ≥3.14，请选择 Python 3.14t（自由线程）运行时。") if sys.version_info < (3, 14) else None; sys.exit("RELEASE_FREE_THREADING_REQUIRED：基座 Python 不是自由线程构建（Py_GIL_DISABLED 不为 1）或 -I 启动时 GIL 已开启。尚未复制运行时，请改用 Python 3.14t 基座。") if sysconfig.get_config_var("Py_GIL_DISABLED") != 1 or getattr(sys, "_is_gil_enabled", lambda: True)() else None'
mkdir -p "$root/bundle/runtime" "$root/wheels"
for item in bin lib include share; do cp -a "$root/$item" "$root/bundle/runtime/"; done
# 这是新复制的发行运行时，不再由构建机的 uv 管理；不修改宿主 Python。
rm -f "$root/bundle/runtime/lib"/python3.*/EXTERNALLY-MANAGED
python_bin="$root/bundle/runtime/bin/python3"
export PYTHONDONTWRITEBYTECODE=1 PIP_DISABLE_PIP_VERSION_CHECK=1
"$python_bin" -m pip wheel --no-deps --no-build-isolation "$source_dir" --wheel-dir "$root/wheels"
wheel="$root/wheels/my_agent-0.3.0-py3-none-any.whl"
# 复用同版本运行时也要安装本次生成的 wheel，依赖仍按原 extra 增量解析。
reinstall_runtime_wheel "$python_bin" "$wheel"
# 基座自带的 SQLite 关文件时会丢锁，_json 在别的线程改对象时段错误：同时装上 scripts/build_sqlite_module.py 用这份基座编好、放在 wheels 里的修复模块。
"$python_bin" -m pip install --no-compile "$root"/wheels/my_agent_sqlite-*.whl "$wheel[scale,secrets]"
"$python_bin" -m pip check
# 两个 ABI 都验证纯 Python 驱动可加载系统 libpq。
PSYCOPG_IMPL=python "$python_bin" -c 'import psycopg; print("psycopg", psycopg.__version__, psycopg.pq.__impl__)'
"$python_bin" -c 'import agent_py_agent, ssl, sqlite3; print("runtime", agent_py_agent.__version__, ssl.OPENSSL_VERSION, sqlite3.sqlite_version)'
# S0-1：实际加载的 SQLite 必须已含 WAL-reset（≥3.51.3，或 3.44.6+/3.50.7+ 同线回移植）与关文件丢锁两处修复，JSON 编码器也必须是修复过的；否则拒绝产出运行时。
"$python_bin" -c 'import sys; from agent_py_agent.agent.common.runtime_manifest import runtime_manifest; m = runtime_manifest(); print("runtime_manifest", m["python"]["version"], m["sqlite"]["version"], m["sqlite"]["source_id"], ",".join(m["warnings"]) or "ok"); sys.exit(1 if {"sqlite_wal_reset_affected", "sqlite_close_race_affected", "json_dumps_race_affected"} & set(m["warnings"]) else 0)'
# 装完依赖后在 -I 下逐个导入生产入口（CLI、Gateway、飞书适配器、Supervisor）及原生依赖；任一导入重新打开 GIL 就拒绝产出运行时，
#   报出触发的模块与解释器给出的扩展名，提示改装 cp314t 自由线程 wheel。
PSYCOPG_IMPL=python "$python_bin" -I -c '
import importlib, sys, warnings
names = ("agent_py_agent", "agent_py_agent.__main__", "agent_py_agent.cli.gateway_process", "agent_py_agent.cli.adapter", "agent_py_agent.cli.supervisor", "lark_oapi", "mcp", "PIL.Image", "cryptography.hazmat.bindings._rust", "psycopg", "psycopg.pq")
with warnings.catch_warnings(record=True) as caught:
    warnings.simplefilter("always")
    for name in names:
        importlib.import_module(name)
        if getattr(sys, "_is_gil_enabled", lambda: True)():
            hints = "；".join(str(item.message) for item in caught if "GIL" in str(item.message)) or "解释器未给出扩展名"
            sys.exit(f"RELEASE_FREE_THREADING_REQUIRED：导入 {name} 后 GIL 被重新打开（{hints}）。请改装该依赖的 cp314t 自由线程 wheel 后重新准备运行时。")
print("free_threading gil_enabled=False modules=%d" % len(names))
'
