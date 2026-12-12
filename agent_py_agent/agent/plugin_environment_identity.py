"""安装与激活共用的不可变计划和操作标识校验，读取记录不探测运行环境。"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import asdict, dataclass

_OPERATION = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}\Z")


# LLM: operation_id 来自宿主原操作入口，expected_revision 来自明确读取；本验证不授予任何管理权限。
# 函数用途: 检查安装请求及回执使用的身份和版本格式。
def validate_install_identity(operation_id: str, expected_revision: int) -> None:
    if not isinstance(operation_id, str) or not _OPERATION.fullmatch(operation_id):
        raise ValueError("安装操作标识无效")
    if type(expected_revision) is not int or expected_revision < 0:
        raise ValueError("安装期望版本无效")


# LLM: 所有字段都是宿主结构化身份，不能含配置正文或个人路径；scope 是完整计划的规范身份，不能只保存不可逆摘要。
# 类用途: 将同一次启用准备的版本和最终环境引用写进原工具资源声明。
@dataclass(frozen=True)
class PluginEnvironmentPlan:
    operation_id: str
    plugin_id: str
    package_sha256: str
    installation_revision: int
    settings_revision: int
    interpreter_fingerprint: str

    # LLM: 标识与版本严格校验，不将布尔值当版本；解释器指纹只用于同一计划核对，不替代执行权限。
    # 函数用途: 在进入操作账前拒绝不完整的环境计划。
    def __post_init__(self) -> None:
        validate_install_identity(self.operation_id, self.installation_revision)
        if not isinstance(self.plugin_id, str) or re.fullmatch(r"[A-Za-z][A-Za-z0-9._-]{0,63}", self.plugin_id) is None:
            raise ValueError("环境计划插件身份无效")
        if (self.installation_revision < 1 or type(self.settings_revision) is not int
                or not 0 <= self.settings_revision <= self.installation_revision):
            raise ValueError("环境计划版本无效")
        for value in (self.package_sha256, self.interpreter_fingerprint):
            if not isinstance(value, str) or re.fullmatch(r"[0-9a-f]{64}", value) is None:
                raise ValueError("环境计划摘要无效")

    # LLM: 同操作/包/解释器对应固定地址，重试不得换新地址掩盖旧候选；地址不含用户可控路径片段。
    # 函数用途: 计算 owner 插件目录下的唯一候选名。
    @property
    def environment_ref(self) -> str:
        return hashlib.sha256(json.dumps([
            self.operation_id, self.package_sha256, self.interpreter_fingerprint,
        ]).encode()).hexdigest()

    # LLM: 复用既有 logical resource scope 的持久机制；完整有版本结构作为身份，读回可以恢复计划且不引入新表。
    # 函数用途: 给原 ToolRuntimePolicy 提供可在 claim 前冻结的资源声明。
    @property
    def resource_scope(self) -> str:
        return "logical:plugin_environment:" + json.dumps({
            "schema": "plugin_environment_plan.v1", **asdict(self), "environment_ref": self.environment_ref,
        }, ensure_ascii=True, sort_keys=True, separators=(",", ":"))
