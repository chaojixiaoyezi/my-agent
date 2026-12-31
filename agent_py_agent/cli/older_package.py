# LLM: 退回旧版时才用。旧版的监控认得哪些设置，由旧包自带的解释器回答，不在这里记版本对照表，哪一个旧包都适用。
#   包的完整性由它自己的启动头在安装时校验；这里只拆出运行时问两句，它的代码在安装时本来就要运行。
# 模块用途: 认出要装的包是不是旧版，问清楚它读得懂什么，把停写后的监控改成它读得懂的样子。

from __future__ import annotations

import json
import os
import subprocess
import tarfile
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from pathlib import Path
from typing import NamedTuple

_PAYLOAD_MARK = b"\n__MY_AGENT_PAYLOAD__\n"
# 启动头只有十几行脚本，标记一定在最前面这一段里。
_PACKAGE_HEAD_SIZE_BYTES = 64 * 1024  # measured: 12-25 三个正式包（1117、1208、新版）的标记都在第 878 字节
_MANIFEST = "bundle/release.json"
_ASK = """
import importlib.util, json
from agent_py_agent.agent.scheduler.policy import POLICY_DEFAULTS
blobs = importlib.util.find_spec("agent_py_agent.agent.runtime_db.tool_result_blobs")
print(json.dumps({"monitor_settings": sorted(POLICY_DEFAULTS), "external_results": blobs is not None}))
"""


class OlderPackage(NamedTuple):
    """要退回去的旧版，和它的监控认得的设置。"""

    version: str
    monitor_settings: frozenset[str]


class PackageUnusable(RuntimeError):
    """包拆不开，或者它读不懂现在的数据：还没停服务就说清楚，不让人装上一个起不来的旧版。"""


# 函数用途: 发行号的先后只看日期和当天第几次，例如 0.3.0-tui-preview.20261208.1 是 (20261208, 1)。
def _built(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.rsplit(".", 2)[-2:])


@contextmanager
def _payload(package: Path) -> Iterator[object]:
    with package.open("rb", buffering=0) as stream:
        start = stream.read(_PACKAGE_HEAD_SIZE_BYTES).find(_PAYLOAD_MARK)
        if start < 0:
            raise ValueError("没有安装内容")
        stream.seek(start + len(_PAYLOAD_MARK))
        yield stream


def _version_of(package: Path) -> str:
    with _payload(package) as stream, tarfile.open(fileobj=stream, mode="r|gz") as payload:
        for member in payload:
            if member.name == _MANIFEST:
                return str(json.load(payload.extractfile(member))["version"])
    raise ValueError("没有发行清单")


# LLM: 解释器带 -I：不读环境变量、不从当前目录加载；家目录指到空的临时目录，问话不会碰到真的数据。
def _asked(package: Path) -> dict:
    with tempfile.TemporaryDirectory(prefix="my-agent-older-") as folder:
        with _payload(package) as stream:
            subprocess.run(["tar", "-xzf", "-", "--no-same-owner", "-C", folder, "bundle/runtime"], stdin=stream, check=True,
                           stderr=subprocess.PIPE, text=True, errors="replace")
        answer = subprocess.run([f"{folder}/bundle/runtime/bin/python3", "-I", "-B", "-X", "utf8", "-c", _ASK], cwd=folder,
                                env={"PATH": os.environ.get("PATH", os.defpath), "HOME": folder, "MY_AGENT_HOME": folder},
                                capture_output=True, text=True, errors="replace", check=True)
        return json.loads(answer.stdout.splitlines()[-1])


# 函数用途: 拆包命令自己说的第一句才是管理员能照着办的原因，例如盘满了；没说话的只报错误的种类。
def _said(error: Exception) -> str:
    lines = str(error.stderr if isinstance(error, subprocess.CalledProcessError) else error).strip().splitlines()
    return f"{type(error).__name__}：{lines[0]}" if lines else type(error).__name__


def older_than_installed(package: Path, prefix: Path) -> OlderPackage | None:
    """包比装着的版本旧时，返回它认得什么；同一版或更新的包返回 None，它认得现在的数据。"""
    package = package.expanduser()  # 路径写在引号里时，波浪号由程序自己展开
    try:
        version = _version_of(package)
        installed = json.loads((prefix / "current" / "release.json").read_text(encoding="utf-8"))["version"]
        if _built(version) >= _built(str(installed)):
            return None
        answer = _asked(package)
    except (OSError, ValueError, KeyError, EOFError, tarfile.TarError, subprocess.SubprocessError) as error:
        raise PackageUnusable(f"这个安装包拆不开，或它的程序跑不起来（{_said(error)}）。") from error
    if not answer["external_results"]:
        raise PackageUnusable(f"{version} 太早，读不懂现在的数据，装上以后网关起不来；最早能退回 20261208.1。")
    return OlderPackage(version, frozenset(answer["monitor_settings"]))


# LLM: 旧版遇到不认识的监控设置会把整条监控停用，也不提醒；去掉设置以后监控照常按时跑。数据别的部分由导回那一步负责。
#   改完一个人就说一个人：中途停下，已经改掉的那些管理员手里都有原值。
# 函数用途: 停写以后去掉每个人的监控里旧版不认识的设置，逐条交出要告诉管理员的话；没有这样的监控就什么也不说。
def fit_monitors(older: OlderPackage, roots: Sequence[Path]) -> Iterator[str]:
    from ..agent.runtime_db.offline_generation_adoption import discover_runtime_db_targets
    from .prepare_runtime_db_rollback import drop_foreign_settings

    homes = dict.fromkeys((target.owner_home, target.owner) for root in roots for target in discover_runtime_db_targets(root)
                          if target.scope in ("primary", "owner"))
    for home, person in homes:
        losing, problem = drop_foreign_settings(home, older.monitor_settings)
        for job in losing:
            yield f"{person} 的监控“{job['name']}”去掉了 {older.version} 没有的设置 {_told(job['settings'])}，原来的定时不变。"
        if problem:
            yield f"{person} 的监控账本读不出来（{problem}），原样留着没有动，请退回后看看这个人的监控还在不在跑。"


# 这里只收到有变化的规则；其余规则没列出，不代表这项设置属于整条监控。
def _told(settings: list[dict]) -> str:
    return "、".join(f"{key}={value}" + (f"（规则 {row['rule_id']}）" if row["rule_id"] else "")
                    for row in settings for key, value in row.items() if key != "rule_id")
