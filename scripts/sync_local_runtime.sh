#!/usr/bin/env bash
# 从精确 Git 提交构建 wheel，更新并核验调用方指定的独立候选运行时。

reinstall_runtime_wheel() {
  local python_bin="$1" wheel="$2"
  shift 2
  "$python_bin" "$@" -m pip install --no-compile --no-deps --force-reinstall "$wheel"
}

sync_local_runtime() (
  set -euo pipefail
  if [[ $# != 2 ]]; then
    printf '用法: %s <候选运行时目录> <Git 检出根目录>\n' "$0" >&2
    exit 2
  fi
  if [[ -L "$1" ]]; then
    printf '候选运行时不能是符号链接。尚未安装，传入独立候选的真实目录。\n' >&2
    exit 2
  fi
  runtime="$(cd -- "$1" && pwd -P)"
  source="$(cd -- "$2" && pwd -P)"
  python_bin="$runtime/bin/python3"
  while IFS= read -r name; do
    unset "$name"
  done < <(compgen -e PYTHON)
  unset __PYVENV_LAUNCHER__
  "$python_bin" -IB -c '
from pathlib import Path
import sys
import sysconfig

runtime = Path(sys.argv[1])
# 本机候选同样只接受自由线程构建，且 -I 启动时 GIL 关闭。
if sysconfig.get_config_var("Py_GIL_DISABLED") != 1 or getattr(sys, "_is_gil_enabled", lambda: True)():
    sys.exit("候选解释器不是自由线程构建（Py_GIL_DISABLED 不为 1）或 -I 启动时 GIL 已开启。尚未安装，请改用 Python 3.14t 候选运行时。")
paths = [Path(sys.prefix), Path(sysconfig.get_path("data"))]
site = Path(sysconfig.get_path("purelib"))
if any(path.resolve() != runtime for path in paths) or not site.resolve().is_relative_to(runtime):
    sys.exit("解释器安装路径与候选运行时不符。尚未安装，请检查候选解释器。")
# 解释器自带的 SQLite 关文件时会丢锁，_json 在别的线程改对象时段错误。这里只看两个修复过的库在不在，在却没生效由网关启动时拒绝。
if not all(list(site.glob(f"my_agent_sqlite/{name}.*")) for name in ("_sqlite3", "_json")):
    sys.exit("候选运行时没有装 SQLite/JSON 修复模块 my_agent_sqlite。尚未安装，请先按 docs/guides/PRIVATE_OFFLINE_RELEASE.md 编译并装好它。")
' "$runtime"

  while IFS= read -r name; do
    unset "$name"
  done < <(compgen -e GIT_)
  if [[ "$(git -C "$source" rev-parse --show-toplevel)" != "$source" ]]; then
    printf '源码必须是 Git 检出根目录。尚未安装，请检查源码路径。\n' >&2
    exit 2
  fi
  commit="$(git -C "$source" rev-parse --verify 'HEAD^{commit}')"
  staging="$(mktemp -d "${TMPDIR:-/tmp}/my-agent-sync.XXXXXXXX")"
  trap 'rm -rf -- "$staging"' EXIT
  mkdir "$staging/source" "$staging/wheels"
  git -C "$source" archive "$commit" | tar -x -C "$staging/source"
  MY_AGENT_GIT_SHA="$commit" "$python_bin" -I -m pip wheel --no-deps "$staging/source" --wheel-dir "$staging/wheels" >&2
  set -- "$staging"/wheels/my_agent-*.whl
  if [[ $# != 1 || ! -f "$1" ]]; then
    printf '本次构建必须产出一个 my-agent wheel。尚未安装，请检查构建输出。\n' >&2
    exit 1
  fi
  # pip 的环境变量和配置文件都能指定候选前缀外的安装目标。
  (
    while IFS= read -r name; do
      unset "$name"
    done < <(compgen -e PIP_)
    export PIP_CONFIG_FILE=/dev/null
    reinstall_runtime_wheel "$python_bin" "$1" -I >&2
  )
  "$python_bin" -IB - "$commit" <<'PY'
import json
import sys
import sysconfig
from importlib.metadata import distributions
from pathlib import Path

commit = sys.argv[1]
expected = {"commit": commit, "git_sha": commit}
site = sysconfig.get_path("purelib")
installed = list(distributions(name="my-agent", path=[site]))
try:
    if len(installed) != 1:
        raise ValueError("候选环境的 my-agent 安装元数据缺失或重复")
    wheel_stamp = installed[0].read_text("my-agent-release.json")
    prefix_stamp = Path(sysconfig.get_path("data"), "my-agent-release.json").read_text(encoding="utf-8")
    if wheel_stamp is None or json.loads(wheel_stamp) != expected or json.loads(prefix_stamp) != expected:
        raise ValueError("wheel 与安装前缀的 SHA 未同时匹配冻结提交")
except (OSError, ValueError) as exc:
    sys.exit(f"候选已执行 wheel 安装，构建身份核验失败，不能激活。请重建候选运行时：{exc}")
print(json.dumps({"git_sha": commit, "runtime_prefix": sys.prefix}))
PY
)

if [[ "${BASH_SOURCE[0]}" == "$0" ]]; then
  sync_local_runtime "$@"
fi
