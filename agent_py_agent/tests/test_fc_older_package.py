"""退回旧版的一条命令：先认出包是不是旧版、读不读得懂现在的数据，再把旧版不认识的监控设置去掉。

2026-12-25 用真的安装包演练：退回 1117 时屏幕上是“安装完成”，网关却起不来；退回 1208 时，限了每轮时长的监控会悄悄停掉。
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tarfile
from pathlib import Path

import pytest

from agent_py_agent.cli import older_package
from agent_py_agent.tests.test_fc_wayback_run_limit import read_by_1208, records

_INSTALLED = "0.3.0-tui-preview.20261225.1"
_1208 = "0.3.0-tui-preview.20261208.1"


def _tree(name: str) -> str:
    folder = os.environ.get(name, "").strip()
    if not folder:
        pytest.fail(f"需要环境变量 {name} 指向旧版的源码目录")
    return folder


# 函数用途: 按正式包的样子拼一个 .run：启动头、标记、压缩的 bundle；里面的解释器是真的，只是去旧源码目录找程序。
def _package(folder: Path, version: str, *, tree: str = "") -> Path:
    files = {"bundle/release.json": json.dumps({"version": version}).encode()}
    if tree:
        files["bundle/runtime/bin/python3"] = (
            f'#!/bin/sh\nexec "{sys.executable}" -I -B -X utf8 -c "import sys; sys.path.insert(0, \'{tree}\'); exec(sys.argv[1])" "$6"\n').encode()
    body = io.BytesIO()
    with tarfile.open(fileobj=body, mode="w:gz") as packed:
        for name, data in files.items():
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755
            packed.addfile(info, io.BytesIO(data))
    package = folder / f"{version}.run"
    package.write_bytes(b"#!/bin/sh\nexit 0\n__MY_AGENT_PAYLOAD__\n" + body.getvalue())
    return package


@pytest.fixture
def prefix(tmp_path):
    (tmp_path / "current").mkdir()
    (tmp_path / "current" / "release.json").write_text(json.dumps({"version": _INSTALLED}), encoding="utf-8")
    return tmp_path


def test_1208_says_itself_which_monitor_settings_it_knows(prefix):
    older = older_package.older_than_installed(_package(prefix, _1208, tree=_tree("MY_AGENT_RELEASE_1208_EXPORT")), prefix)
    assert older.version == _1208
    assert "on_failure" in older.monitor_settings and "run_timeout_seconds" not in older.monitor_settings


def test_a_version_that_cannot_read_todays_data_is_refused_by_name(prefix):
    package = _package(prefix, "0.3.0-tui-preview.20261117.1", tree=_tree("MY_AGENT_B2_LEGACY_EXPORT"))
    with pytest.raises(older_package.PackageUnusable, match="20261117.1 太早.*最早能退回 20261208.1"):
        older_package.older_than_installed(package, prefix)


# 同一版重装、更新的包都不用问，也不拆它的运行时（这里的包里就没有）。
@pytest.mark.parametrize("version", [_INSTALLED, "0.3.0-tui-preview.20261225.2", "0.4.0.20270103.1"])
def test_the_same_or_a_newer_package_is_not_an_older_one(prefix, version):
    assert older_package.older_than_installed(_package(prefix, version), prefix) is None


def test_a_file_that_is_no_package_is_refused(prefix):
    shell, broken = prefix / "shell.run", prefix / "broken.run"
    shell.write_bytes(b"#!/bin/sh\nexit 0\n")
    broken.write_bytes(b"#!/bin/sh\nexit 0\n__MY_AGENT_PAYLOAD__\nnot a tar")
    for package in (shell, broken, _package(prefix, _1208)):
        with pytest.raises(older_package.PackageUnusable, match="拆不开，或它的程序跑不起来"):
            older_package.older_than_installed(package, prefix)


def test_monitors_lose_only_what_the_older_version_does_not_know(prefix, tmp_path):
    home, scheduler, _plain = records(tmp_path, timed=True)
    older = older_package.older_than_installed(_package(prefix, _1208, tree=_tree("MY_AGENT_RELEASE_1208_EXPORT")), prefix)
    before = json.loads(scheduler.store_path.read_bytes())
    told = list(older_package.fit_monitors(older, [home.parent.parent.parent]))
    assert sorted(told) == [
        f"local/main 的监控“作业时限”去掉了 {_1208} 没有的设置 run_timeout_seconds=22，原来的定时不变。",
        f"local/main 的监控“双规则”去掉了 {_1208} 没有的设置 run_timeout_seconds=43（规则 first），原来的定时不变。"]
    after = scheduler.store_path.read_bytes()
    assert {name: row[0] for name, row in read_by_1208(after).items()} == {"无时限": "", "作业时限": "", "双规则": ""}
    for job in before["jobs"].values():
        for holder in (job, *(job.get("rules") or ())):
            (holder.get("policy") or {}).pop("run_timeout_seconds", None)
    assert json.loads(after) == before
    assert list(older_package.fit_monitors(older, [home.parent.parent.parent])) == []
    assert scheduler.store_path.read_bytes() == after


def test_each_value_names_its_rule_when_a_monitor_has_several():
    one = [{"rule_id": "rule1", "run_timeout_seconds": 22}]
    two = [*one, {"rule_id": "rule2", "run_timeout_seconds": 43}]
    assert older_package._told(one) == "run_timeout_seconds=22（规则 rule1）"
    assert older_package._told(two) == "run_timeout_seconds=22（规则 rule1）、run_timeout_seconds=43（规则 rule2）"


def test_a_quoted_path_with_a_tilde_is_the_same_package(prefix, monkeypatch):
    package = _package(prefix, _INSTALLED)
    monkeypatch.setenv("HOME", str(prefix))
    assert older_package.older_than_installed(Path("~") / package.name, prefix) is None


def test_a_ledger_nobody_can_read_is_named_and_left_alone(prefix, tmp_path):
    home, scheduler, _plain = records(tmp_path, timed=True)
    scheduler.store_path.write_bytes(b'{"jobs": ')
    older = older_package.OlderPackage(_1208, frozenset({"on_failure"}))
    told = list(older_package.fit_monitors(older, [home.parent.parent.parent]))
    assert len(told) == 1 and told[0].startswith("local/main 的监控账本读不出来（JSONDecodeError）")
    assert scheduler.store_path.read_bytes() == b'{"jobs": '


_UPDATE = """
import sys
from pathlib import Path
from agent_py_agent.agent.common import installation_maintenance as maintenance
from agent_py_agent.cli import older_package

package, prefix, swap = Path(sys.argv[1]), Path(sys.argv[2]), sys.argv[3] == "swap"
maintenance._private_release_marker = lambda: (prefix, True)

def look(_prefix):
    assert older_package.older_than_installed(package, prefix) is None
    if swap:
        package.write_bytes(package.read_bytes() + b"x")
    print("监控去掉了设置")
    return "ready"

print("结果", maintenance.apply_offline_update(package, storage_check=look))
"""


# LLM: Linux 默认挂载下，刚拷来的包第一次读一定会改它的读取时间；真的用一个进程走到换程序那一步，输出接在管道上。
#   以前这时停服、导回都做完了，却报“包不对”；而且换程序前打印的话（去掉了哪些监控设置）一句也到不了日志里。
# 函数用途: 盘点时读一遍包不算换了包，前面说的话都留在日志里；真的被换过的包仍然拒绝。
@pytest.mark.parametrize(("swap", "told"), [("keep", "监控去掉了设置\n安装器开始\n"), ("swap", "监控去掉了设置\n结果 invalid_package\n")])
def test_reading_the_package_while_checking_it_does_not_make_it_another_one(prefix, swap, told):
    package = _package(prefix, _INSTALLED)
    package.write_bytes(package.read_bytes().replace(b"exit 0", "echo 安装器开始; exit 0".encode(), 1))
    os.utime(package, (0, package.stat().st_mtime))
    done = subprocess.run([sys.executable, "-c", _UPDATE, str(package), str(prefix), swap], capture_output=True, text=True,
                          timeout=60, check=True)
    assert done.stdout == told
