# LLM: 环境计划是原 operation 的不可变资源身份，不是第二套安装状态；声明必须先经原执行器 claim，准备器才可写文件。
# 模块用途: 冷读取计划不加载环境执行器；启动前固定包、解释器、配置版本和候选地址，避免扫描目录猜归属。

from __future__ import annotations

import hashlib
import json
import os
import sys

from .plugin_environment_identity import PluginEnvironmentPlan


# LLM: 只读宿主 Python（Python 包）或宿主解析的运行时事实（v6 非 Python 包），不能在生成计划时创建候选或启动进程；
#   调用方已解析运行时事实时传入其指纹，保证确认回执、计划与准备用的是同一份事实。调用方须把返回值写原 operation 后再准备。
# 函数用途: 根据同次安装快照和原管理操作生成固定的环境身份。
def plan_plugin_environment(installation, operation_id: str, *, deadline: float | None = None,
                            runtime_fingerprint: str | None = None) -> PluginEnvironmentPlan:
    if runtime_fingerprint is None:
        if installation.manifest.entry is None:
            runtime_fingerprint = interpreter_fingerprint(deadline)
        else:
            from .plugin_runtime_facts import resolve_plugin_runtime

            runtime_fingerprint = resolve_plugin_runtime(installation.manifest, deadline=deadline).fingerprint
    return PluginEnvironmentPlan(
        operation_id, installation.manifest.plugin_id, installation.package_sha256,
        installation.revision, installation.settings_revision, runtime_fingerprint,
    )


# LLM: 指纹涵盖宿主版本、解释器内容与位置摘要；只有实际计划生成才加载期限检查，冷读计划不加载准备执行器。
# 函数用途: 拒绝计划生成后被替换的 Python，读取期间继续响应取消和准备期限。
def interpreter_fingerprint(deadline: float | None = None) -> str:
    from .plugin_environment_process import check_preparation_deadline

    digest = hashlib.sha256()
    digest.update(json.dumps([sys.version, sys.implementation.cache_tag, os.path.realpath(sys.executable)]).encode())
    with open(sys.executable, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            if deadline is not None:
                check_preparation_deadline(deadline)
            digest.update(chunk)
    return digest.hexdigest()
