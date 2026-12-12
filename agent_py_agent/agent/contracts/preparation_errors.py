"""模型配置与委托准备共用的异常类型；工具预设无需加载模型后端和委托执行逻辑。"""
from __future__ import annotations


# LLM: 此类错误仅使用固定脱敏文案；reason 是解析器提供的结构化原因，不从文案反推，不包含凭据。
# 类用途: 表示用户可以在模型表单中修正的配置错误。
class ModelProfileError(ValueError):
    # LLM: 默认原因用于旧校验分支；用途、停用与缺凭据在唯一连接解析点给出明确原因，调用方不能解析中文。
    # 函数用途: 同时携带可展示说明和机器可读的档案不可用原因。
    def __init__(self, message: str, *, reason: str = "catalog_invalid") -> None:
        super().__init__(message)
        self.reason = reason


# LLM: 委托约束校验失败基类，继承 ModelProfileError 确保可被准备流程捕获并转换为 not_started 回执。
# 类用途: 结构化委托约束异常基类。
class DelegationConstraintError(ModelProfileError):
    def __init__(self, message: str, error_code: str = "DELEGATION_SCOPE_EXCEEDS_PARENT") -> None:
        super().__init__(message)
        self.error_code = error_code
