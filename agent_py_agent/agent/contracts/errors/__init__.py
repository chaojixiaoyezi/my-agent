"""登记各域的公开错误码、恢复动作和提示。"""

from __future__ import annotations

import re
from collections.abc import Iterable
from enum import StrEnum

from . import control, execution, identity, integrations, memory, storage, tools, workflow
from .models import ErrorContract

_DOMAIN_CONTRACTS = (
    control.CONTRACTS,
    execution.CONTRACTS,
    identity.CONTRACTS,
    integrations.CONTRACTS,
    memory.CONTRACTS,
    storage.CONTRACTS,
    tools.CONTRACTS,
    workflow.CONTRACTS,
)


def _build_error_contracts(domains: Iterable[Iterable[ErrorContract]]) -> dict[str, ErrorContract]:
    """公布前检查所有声明，域内的重复项也保留到此处供核验。"""
    registry: dict[str, ErrorContract] = {}
    for domain in domains:
        for contract in domain:
            if contract.code in registry:
                raise ValueError(f"错误码重复登记：{contract.code}")
            registry[contract.code] = contract
    return registry


ERROR_CONTRACTS = _build_error_contracts(_DOMAIN_CONTRACTS)
ErrorCode = StrEnum("ErrorCode", {code: code for code in ERROR_CONTRACTS})


def error_contract(code: str) -> ErrorContract:
    """查找公开错误码。未登记的外部错误继续使用保守的未知合同。"""
    return ERROR_CONTRACTS.get(str(code or "").strip().upper(), ERROR_CONTRACTS["UNKNOWN_ERROR"])


def error_summary_for_display(code: str, *, fallback_detail: str = "") -> str:
    """将结构化错误码翻译为可读中文说明，并在需要时附带原始参考码。"""
    normalized = str(code or "").strip().upper()
    detail = str(fallback_detail or "").strip()
    if normalized and normalized in ERROR_CONTRACTS:
        hint = ERROR_CONTRACTS[normalized].recovery_hint
        if detail and detail.upper() != normalized:
            return f"{detail}；{hint}（{normalized}）"
        return f"{hint}（{normalized}）"
    if detail:
        return f"{detail}（{normalized}）" if normalized else detail
    if normalized:
        return f"发生未分类故障（{normalized}）"
    return "发生未分类故障（UNKNOWN_ERROR）"


# LLM: 仅匹配文本中显式标注的结构化错误码键（如error_code=...或行首错误码），不解析普通描述句子。
# 函数用途: 从带显式错误码标记的消息文本中提取错误合同，无显式码时返回UNKNOWN_ERROR。
def classify_error(message: str) -> ErrorContract:
    """只识别文本中明确标注的错误码。"""
    matches = _explicit_error_code_matches(str(message or ""), ERROR_CONTRACTS.keys())
    if matches:
        _, code = sorted(matches, key=lambda item: (-item[0], item[1]))[0]
        return error_contract(code)
    return error_contract("UNKNOWN_ERROR")


# LLM: 扫描已知错误码集合在文本中的显式键值或行首匹配，不模糊匹配自然语言子串。
# 函数用途: 收集文本中命中显式错误码格式的候选列表。
def _explicit_error_code_matches(text: str, contract_codes: object) -> list[tuple[int, str]]:
    matches: list[tuple[int, str]] = []
    for code in contract_codes:
        if any(_has_explicit_error_code(text, variant) for variant in _code_variants(code)):
            matches.append((1000, str(code)))
    return matches


# LLM: 同时兼容下划线与连字符大写形式，不扩充其它别名。
# 函数用途: 生成错误码的标准大写形式与连字符变体。
def _code_variants(code: object) -> tuple[str, str]:
    upper = str(code or "").upper()
    return (upper, upper.replace("_", "-"))


# LLM: 正则只认行首码或error_code/error_type/code/finding键值位置，防止误把普通正文词汇当成错误码。
# 函数用途: 检查文本是否以显式结构化位置包含指定错误码变体。
def _has_explicit_error_code(text: str, variant: str) -> bool:
    escaped = re.escape(variant)
    return bool(
        re.search(rf"(?im)^\s*{escaped}\s*(?::|=|-|\b)", text)
        or re.search(
            rf"(?i)(?<![A-Z0-9_-])(?:error_code|error_type|code|finding|findings)\s*[:=]\s*"
            rf"(?:\[?\s*)?[\"']?{escaped}(?![A-Z0-9_-])",
            text,
        )
    )


# LLM: 返回有序完整错误码清单供合同测试与自检核对，不产生运行时副作用。
# 函数用途: 列出当前已登记的全部工具与合同错误码名称。
def tool_failure_taxonomy() -> list[str]:
    """返回按代码排序的公开目录。"""
    return sorted(ERROR_CONTRACTS)
