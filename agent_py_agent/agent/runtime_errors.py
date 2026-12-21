# LLM: 统一运行错误报告供主子代理及持久事实消费；typed 请求拒绝不是配置错误，文案不能扩展恢复权限。
# 模块用途: 把异常转成模型和运维能理解的分类，不把一次拒绝说成此前工作未执行。

from __future__ import annotations

import re
import sqlite3
import sys
from dataclasses import dataclass
from typing import Any

from .backends.errors import (
    ModelNotConfiguredError,
    ProviderConfigurationError,
    ProviderRecoverableError,
    ProviderRequestRejectedError,
    ProviderRequestShapeInvalidError,
    ProviderResponseError,
    is_provider_timeout_error,
    is_provider_transient_error,
    provider_error_http_status,
)
from .contracts.background_public_receipt import BackgroundPublicReceiptError
from .contracts.diagnostics import DiagnosticEnvelope, redact_diagnostic_text
from .contracts.error_taxonomy import error_contract
from .contracts.model_call_ledger import (
    ModelCallAdmissionClosedError,
    find_model_call_admission_error,
)
from .runtime_db.operations import RuntimeConflictError, RuntimeExecutionBusyError
from .runtime_db.run_cancellation import RuntimeCancellationConflict

# 错误文本最多回 300 字符：超长截断，防错误信息撑爆回执。
_MAX_ERROR_TEXT_CHARS = 300
# 结构化错误码的唯一形状：大写字母开头，只含大写字母、数字和下划线。
STRUCTURED_ERROR_CODE_PATTERN = re.compile(r"[A-Z][A-Z0-9_]+")

_SUBAGENT_LEDGER_CONTEXTS = frozenset({
    "background_dispatch.agent_tree",
    "cancel_subagents.load",
    "subagents.load",
    "subagents.list_runs",
    "create_subagents.nested_load",
})
_SUBAGENT_LEDGER_CONTEXT_SUFFIXES = (
    ".subagents.load",
    ".subagents.save",
    ".subagents.list_runs",
    ".child_status.load",
)
_GUIDANCE_CONTEXT_PREFIXES = (
    "conversation.guidance.",
    "runtime_guidance.",
    "agent_tree.guidance.",
    "send_guidance.",
    "dispatch.guidance.",
)


# LLM: 判定只看形状，不看码是否登记过（开放世界）；空白、小写、带空格或明细的字符串都不算结构化码。
#   SkillSnapshotError 构造和唤醒毒丸的原因码都用这一条规则，改动时联查 test_skill_snapshot_error_codes 与 test_wake_poison。
# 函数用途: 判断一个值是不是合规的结构化错误码。
def is_structured_error_code(value: object) -> bool:
    return isinstance(value, str) and STRUCTURED_ERROR_CODE_PATTERN.fullmatch(value) is not None


# LLM: 无码异常的兜底码必须落在 contracts/error_taxonomy 的登记码里：把异常类名大写直接当码
#   （PROVIDERTRANSIENTERROR 等）没有文案、没有恢复语义，还会污染请求账本。映射只按异常类型、
#   不解析文本；异常自带 error_code 属性时一律原样保留（那才是权威）——ProviderQuotaExhaustedError
#   自带 PROVIDER_QUOTA_EXHAUSTED，走的就是这条原样保留分支，不需要再按类型映射。Gateway 请求失败
#   （gateway_parts/request_execution.py）与后台 wake 收口（conversation/runtime.py）两处共用这一份，
#   禁止各写一份；改动时联查 test_error_code_fallback.py。
# 函数用途: 给没有 error_code 的异常选一个已登记的错误码。
def fallback_error_code(exc: BaseException) -> str:
    code = str(getattr(exc, "error_code", "") or "")
    if code:
        return code
    from .settings.model_provider_schema import ModelProfileError

    if isinstance(exc, ModelProfileError):
        return "MODEL_PROFILE_UNAVAILABLE"
    if is_provider_timeout_error(exc):
        return "PROVIDER_TIMEOUT"
    if is_provider_transient_error(exc):
        return "TRANSIENT_ERROR"
    if isinstance(exc, (RuntimeConflictError, RuntimeCancellationConflict)):
        return "RUNTIME_CONFLICT"
    return "UNKNOWN_ERROR"


class RecoverableRuntimeError(RuntimeError):
    """A runtime failure that should be reported to the model or parent agent."""

    category = "recoverable_runtime"


class DataCorruptionError(RecoverableRuntimeError):
    """A persisted ledger/state file is unreadable or internally inconsistent."""

    category = "data_corruption"

    # LLM: 结构化明细只收宿主写定的记录族、被核对的不变量与不透明记录键，不收正文、路径或密钥；只传文案的旧调用三项为空，
    #   报告仍由 data_corruption_detail 给出抛出位置。异常类、文案与错误码不变。改动联查 test_b2w2b_s207_*。
    #   文案只收一个仅位置参数（全部调用点与子类都只传一条文案；产品接口不收可变位置参数，见 test_architecture_guardrails）。
    # 函数用途: 保留原异常文案，同时可选地携带受损记录族、不变量与记录键，供回执与运行收口精确复盘。
    def __init__(self, message: object = "", /, *, record_family: str = "", invariant: str = "",
                 record_key: str = "") -> None:
        super().__init__(message)
        self.record_family = str(record_family or "")
        self.invariant = str(invariant or "")
        self.record_key = str(record_key or "")


class WakeLocatorSourceUnreadableError(DataCorruptionError):
    """An original wake locator source could not be read."""

    error_code = "WAKE_LOCATOR_SOURCE_UNREADABLE"


# 包名前缀：抛出位置只报包内相对模块名，不带安装目录或绝对路径。
_PACKAGE_MODULE_PREFIX = "agent_py_agent."


# LLM: 只读已结束异常自带的 traceback 链（最内层就是 raise 所在帧），不遍历活动线程帧；只取模块名与限定函数名，
#   无正文、参数或绝对路径。未抛出的异常（无 traceback）返回空串。
# 函数用途: 给出 DataCorruptionError 的包内抛出位置“模块.函数”，让笼统的类名收口也能定位到具体校验点。
def _corruption_raise_site(exc: BaseException) -> str:
    tb = exc.__traceback__
    if tb is None:
        return ""
    while tb.tb_next is not None:
        tb = tb.tb_next
    module = str(tb.tb_frame.f_globals.get("__name__") or "")
    if module.startswith(_PACKAGE_MODULE_PREFIX):
        module = module[len(_PACKAGE_MODULE_PREFIX):]
    return f"{module}.{tb.tb_frame.f_code.co_qualname}" if module else ""


# LLM: 回执、运行事实与 agent_run.completed 共用这一份脱敏明细：显式字段经诊断脱敏并按错误文本上限截断，抛出位置只含模块与函数名；
#   非 DataCorruptionError 返回空字典，调用方据此不写该字段。不读取或修改任何持久记录。
# 函数用途: 生成 DataCorruptionError 的结构化脱敏明细（记录族、不变量、记录键、抛出位置）。
def data_corruption_detail(exc: BaseException) -> dict[str, str]:
    if not isinstance(exc, DataCorruptionError):
        return {}
    detail: dict[str, str] = {}
    for key in ("record_family", "invariant", "record_key"):
        value = getattr(exc, key, "")
        if isinstance(value, str) and value:
            detail[key] = redact_diagnostic_text(value)[:_MAX_ERROR_TEXT_CHARS]
    site = _corruption_raise_site(exc)
    if site:
        detail["raise_site"] = site
    return detail


class ProgrammerBug(RuntimeError):
    """A non-recoverable code bug that should not be hidden as empty state."""


@dataclass(frozen=True)
class RuntimeErrorReport:
    category: str
    error_type: str
    message: str
    recoverable: bool
    model_message: str
    operator_message: str
    context: str = ""

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "category": self.category,
            "error_type": self.error_type,
            "message": self.message,
            "recoverable": self.recoverable,
            "model_message": self.model_message,
            "operator_message": self.operator_message,
        }
        if self.context:
            payload["context"] = self.context
        return payload


@dataclass(frozen=True)
class RuntimeErrorTemplate:
    category: str
    recoverable: bool
    model_message: str
    operator_message: str


# LLM: 分类优先遵循异常类型；请求拒绝必须在配置父类前处理，本地形状错误（请求拒绝的子类）又在请求拒绝之前；
#   宿主停机准入拒绝（异常本身或显式原因链里）最先判，报 host_stopping，不能掉进 programmer_bug 兜底；
#   类型化运输拒绝使用唯一错误合同，不签发恢复权；同错误码普通异常不得冒充原来源。
#   调用方不得从 model_message 推断重试或执行结果，改动时联查 runtime_error_reports 与 recovery_committed_report。
# 函数用途: 生成主子代理共用的小型错误报告，保留已执行与未结事实，不推测服务端未返回的原因。
def runtime_error_report(exc: BaseException, *, context: str = "") -> dict[str, Any]:
    """Return the canonical small report for model-visible recoverable errors."""
    transport = _execution_transport_report(exc, context=context)
    if transport is not None:
        return transport
    admission = find_model_call_admission_error(exc)
    if admission is not None:
        return _host_stopping_report(exc, admission, context=context)
    if isinstance(exc, RuntimeError):
        from .gateway_parts.standalone_sources import StandaloneSourceUnproven

        if isinstance(exc, StandaloneSourceUnproven):
            contract = error_contract(exc.error_code)
            report = _report(
                exc, _template(contract.category, str(exc), contract.recovery_hint, recoverable=contract.retryable),
                context=context,
            )
            report.update(error_code=contract.code, effect_outcome="not_started",
                          recommended_action=contract.recommended_action, next_action=contract.recovery_hint)
            return report
    if isinstance(exc, DataCorruptionError):
        report = _report(
            exc,
            _template(
                "data_corruption",
                _context_model_message(
                    context,
                    default="账本或状态文件读取失败；请先刷新状态或重建索引，不要把它当成没有数据。",
                ),
                "persistent agent ledger/state is corrupted or unreadable",
            ),
            context=context,
        )
        detail = data_corruption_detail(exc)
        if detail:
            report["corruption"] = detail
        if isinstance(exc, WakeLocatorSourceUnreadableError):
            report["error_code"] = exc.error_code
        return report
    if isinstance(exc, RecoverableRuntimeError):
        return _report(
            exc,
            _template(
                getattr(exc, "category", "recoverable_runtime"),
                "运行时读取失败；请根据错误类型刷新状态、重试读取或请求上级接管。",
                "recoverable runtime failure",
            ),
            context=context,
        )
    if isinstance(exc, RuntimeExecutionBusyError):
        return _report(
            exc,
            _template(
                "runtime_busy",
                "当前任务已有存活执行者持有执行权；系统会保留待办并稍后重试，不要把它当成任务失败。",
                "live execution owner holds the run lock; retry after it yields",
            ),
            context=context,
        )
    if isinstance(exc, ProviderRecoverableError):
        return _report(exc, _provider_supply_template(exc), context=context)
    if isinstance(exc, ProviderRequestRejectedError):
        return _request_rejected_report(exc, context=context)
    if isinstance(exc, ModelNotConfiguredError):
        return _report(
            exc,
            _template(
                "model_not_configured", str(exc), "model has not been configured", recoverable=False
            ),
            context=context,
        )
    if isinstance(exc, ProviderConfigurationError):
        return _report(
            exc,
            _template(
                "provider_configuration",
                "模型服务配置不可用；请检查接口地址、模型名称和密钥组合后重试。",
                "provider endpoint/model/credential configuration rejected",
                recoverable=False,
            ),
            context=context,
        )
    from .io.readonly_sqlite import ProjectionReadUnavailableError

    if isinstance(exc, ProjectionReadUnavailableError):
        return _sqlite_operational_report(exc, context=context)
    if isinstance(exc, PermissionError):
        from .subagents.authorization_gate import AuthorizationError

        if isinstance(exc, AuthorizationError):
            return _report(
                exc,
                _template(
                    "authorization",
                    "当前请求未获目标操作授权；请核对 owner、父子关系及原执行权记录。",
                    "subagent authorization refused",
                    recoverable=False,
                ),
                context=context,
            ) | {"error_code": "PERMISSION_DENIED"}
    if isinstance(exc, (RuntimeConflictError, RuntimeCancellationConflict)):
        report = _report(
            exc,
            _template(
                "state_conflict",
                "原执行身份或状态已变化；请核对原 run 与 attempt 的当前状态后再处理。",
                "runtime state changed or could not be confirmed",
                recoverable=False,
            ),
            context=context,
        ) | {"error_code": "RUNTIME_CONFLICT"}
        if isinstance(exc, RuntimeCancellationConflict):
            report["reason_code"] = exc.reason
        return report
    if isinstance(exc, (OSError, UnicodeError, ValueError)):
        return _report(
            exc,
            _template(
                _builtin_category(exc),
                _local_failure_model_message(context),
                "local read/parse failure",
            ),
            context=context,
        )
    if isinstance(exc, BackgroundPublicReceiptError):
        # 已登记的后台完成合同拒绝：模型收口没满足冻结的公开回执合同，不是代码异常；提示取自错误合同表。
        report = _report(
            exc,
            _template(
                "background_receipt_contract",
                error_contract(exc.error_code).recovery_hint,
                "scheduled/background public receipt contract refused delivery",
                recoverable=False,
            ),
            context=context,
        )
        report["error_code"] = exc.error_code
        return report
    if isinstance(exc, sqlite3.OperationalError) or type(exc) is sqlite3.DatabaseError:
        return _sqlite_operational_report(exc, context=context)
    if isinstance(exc, RuntimeError) and getattr(exc, "error_code", None) == "BACKGROUND_HISTORY_UNAVAILABLE":
        return _background_history_unavailable_report(exc, context=context)
    report = _report(
        exc,
        RuntimeErrorTemplate(
            category="programmer_bug",
            recoverable=False,
            model_message="系统代码异常；不要把它解释成任务完成或子代理没有结果。",
            operator_message="unexpected code exception",
        ),
        context=context,
    )
    # 包装异常（如 SchedulerDueIndexError）的显式原因链里若是环境错误，只补归因字段，不改 category：
    # category 参与控制流（取消工具等），环境归因只给循环错误打印与账本看。
    report.update(environment_cause_fields(exc))
    return report


# LLM: 宿主停机关闭模型调用准入后，新调用登记时被拒：请求没有发出，不是代码错误也不是供应商失败。
#   原因码只取结构化属性：error_code=MODEL_CALL_ADMISSION_CLOSED（异常的固定码），reason_code=关门原因的错误码
#   （Gateway 停机是 MODEL_CALL_INTERRUPTED_HOST_SHUTDOWN）；不读异常文本。本进程内不可重试（recoverable=False）。
# 函数用途: 生成“宿主正在停机、模型调用没有发出”的错误报告，并带上结构化原因码。
def _host_stopping_report(
    exc: BaseException,
    admission: ModelCallAdmissionClosedError,
    *,
    context: str,
) -> dict[str, Any]:
    report = _report(
        exc,
        _template(
            "host_stopping",
            "宿主正在停机，本进程已不再接新的模型调用，这次请求没有发出；此前已执行的工作不会因此撤销。"
            "不要在本进程里重试。Gateway 前台用户回合不写失败终态，重启后和随进程消失的回合一样自动续跑；"
            "子代理 run 不自动重跑，由父级按恢复决定续派。",
            "host is shutting down; model call admission closed, nothing was sent",
            recoverable=False,
        ),
        context=context,
    )
    report["error_code"] = admission.error_code
    report["reason_code"] = admission.closure.error_code
    return report


def _sqlite_operational_report(exc: BaseException, *, context: str) -> dict[str, Any]:
    from .io.readonly_sqlite import ProjectionReadUnavailableError
    from .runtime_db.recovery_guard import (
        RuntimeDatabaseDeferred,
        classify_sqlite_operational_error,
    )

    classification = classify_sqlite_operational_error(exc)
    templates = {
        "integrity_review": _template(
            "data_corruption", "请先核对数据库完整性，再决定是否恢复原操作。",
            "SQLite integrity review required", recoverable=False,
        ),
        "bounded_backoff": _template(
            "runtime_busy", "数据库暂忙；请保留现有状态，短暂退避后重试查询或重新读取操作版本。",
            "SQLite contention; retry after bounded backoff",
        ),
        "uncertain": _template(
            "sqlite_uncertain", "SQLite 结果码不足以确认原因；请核对数据库状态与本次操作的原始回执。",
            "SQLite operational cause uncertain", recoverable=False,
        ),
    }
    typed = isinstance(exc, (ProjectionReadUnavailableError, RuntimeDatabaseDeferred))
    retryable = typed and exc.retryable and classification != "integrity_review"
    template = templates[classification]
    if retryable:
        template = templates["bounded_backoff"]
    elif typed and classification != "integrity_review":
        template = templates["uncertain"]
    report = _report(exc, template, context=context)
    report["sqlite_operational_classification"] = classification
    if typed:
        action = template.model_message
        if retryable and exc.effect_scope == "projection_read":
            action = "保留已有请求和工具回执，短暂退避后只重试同一投影读取。"
        report.update(reason=redact_diagnostic_text(exc.reason), retryable=retryable,
                      effect_scope=exc.effect_scope, effect_outcome=exc.effect_outcome, next_action=action)
    recovery = getattr(exc, "runtime_db_recovery", None)
    native_code, native_name = getattr(exc, "sqlite_errorcode", None), getattr(exc, "sqlite_errorname", None)
    if isinstance(recovery, dict):
        report["runtime_db_recovery_status"] = recovery.get("status")
        if isinstance(diagnostics := recovery.get("error"), dict):
            native_code, native_name = diagnostics.get("sqlite_errorcode"), diagnostics.get("sqlite_errorname")
    report.update({key: value for key, value in (
        ("sqlite_error_code", native_code), ("sqlite_error_name", native_name),
        ("error_code", getattr(exc, "error_code", None)),
    ) if value is not None})
    return report


# 环境类原因：进程外部条件导致的失败（磁盘满、权限、IO、SQLite 运行期错误如 disk full/locked/unable to open），
# 不是代码逻辑错误。只看异常类型，不看消息文本，也不特判某个 errno。
_ENVIRONMENT_CAUSE_TYPES: tuple[type[BaseException], ...] = (OSError, sqlite3.Error)


# LLM: 本地形状错误（出站协议合同在发送前拦下，请求根本没发出）是请求拒绝的子类，必须先判，不能套"模型服务拒绝了本次请求"
#   的文案；服务端拒绝才带合法的 HTTP 状态码。只读异常类型和结构化状态码，不读正文。
# 函数用途: 生成请求拒绝与发送前形状错误两类报告，供 runtime_error_report 调用。
def _request_rejected_report(exc: ProviderRequestRejectedError, *, context: str) -> dict[str, Any]:
    if isinstance(exc, ProviderRequestShapeInvalidError):
        return _report(
            exc,
            _template(
                "provider_request_shape_invalid",
                "发送前的协议检查发现本次请求的消息结构不合规，请求没有发出；此前已执行的工作不会因此撤销。"
                "这是请求组装的缺陷，不要原样重试。",
                "request blocked locally by the outbound wire contract; nothing was sent",
                recoverable=False,
            ),
            context=context,
        )
    report = _report(
        exc,
        _template(
            "provider_request_rejected",
            "模型服务拒绝了本次请求；具体原因尚未确定，请查看请求诊断。此前已执行的工作不会因此撤销。",
            "provider rejected this request; cause is not established",
            recoverable=False,
        ),
        context=context,
    )
    status = provider_error_http_status(exc)
    if status is not None:
        report["http_status"] = status
    return report


# LLM: 只沿显式 __cause__（raise ... from）往里走，不沿 __context__：except/finally 里顺带发生的程序错误（KeyError、
#   AttributeError）会带着前一个 OSError 的 __context__，沿它走会把程序错误误归成环境。有环 seen 防护。
# 函数用途: 从包装异常的显式原因链里找出环境类根因，没有就返回 None。
def _environment_cause(exc: BaseException) -> BaseException | None:
    seen: set[int] = set()
    current: BaseException | None = exc.__cause__
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, _ENVIRONMENT_CAUSE_TYPES):
            return current
        current = current.__cause__
    return None


# LLM: 报告与账本共用的环境归因字段：cause_type 是根因类型名，cause_category 是它按 _builtin_category 的类别（OSError/
#   sqlite3.OperationalError 都是 io）。不改外层 category；没有环境根因返回空字典，调用方 update 即可保持 schema 稳定。
# 函数用途: 投影显式原因链的原生类型和 SQLite 数值码，不解析异常文案，也不改变外层分类。
def environment_cause_fields(exc: BaseException) -> dict[str, str | int]:
    cause = _environment_cause(exc)
    if cause is None:
        return {}
    result: dict[str, str | int] = {"cause_type": cause.__class__.__name__, "cause_category": _builtin_category(cause)}
    if isinstance(cause, sqlite3.Error):
        code = getattr(cause, 'sqlite_errorcode', None)
        name = getattr(cause, 'sqlite_errorname', None)
        if type(code) is int:
            result['sqlite_error_code'] = code
        if isinstance(name, str) and name:
            result['sqlite_error_name'] = name
    return result


def compact_error_message(exc: BaseException, *, max_chars: int = _MAX_ERROR_TEXT_CHARS) -> str:
    """将异常浓缩为有界、脱敏的可读摘要，保留类型与 errno（若有）。"""
    raw = str(exc or "").strip()
    exc_name = exc.__class__.__name__
    if not raw:
        text = exc_name
    elif exc_name not in raw and (isinstance(exc, OSError) or not isinstance(exc, (ValueError, RuntimeError))):
        text = f"{exc_name}: {raw}"
    else:
        text = raw
    if isinstance(exc, OSError) and exc.errno is not None and f"errno={exc.errno}" not in text and f"[Errno {exc.errno}]" not in text:
        text = f"{text} (errno={exc.errno})"
    redacted = redact_diagnostic_text(text)
    if len(redacted) <= max_chars:
        return redacted
    return redacted[:max_chars] + "\n... 已截断"


def structured_exception_summary(
    exc: BaseException,
    *,
    stage: str = "",
    max_chars: int = _MAX_ERROR_TEXT_CHARS,
) -> dict[str, Any]:
    """抽取有界、脱敏的结构化异常摘要字典，供错误信封与日志统一复用。"""
    details: dict[str, Any] = {
        "exception_type": exc.__class__.__name__,
        "summary": compact_error_message(exc, max_chars=max_chars),
    }
    if stage:
        details["stage"] = str(stage).strip()
    if isinstance(exc, OSError) and exc.errno is not None:
        details["errno"] = exc.errno
    cause = str(getattr(exc, "error_code", "") or getattr(exc, "code", "") or "").strip()
    if cause and is_structured_error_code(cause):
        details["reported_cause"] = cause
    return details


def _report(
    exc: BaseException,
    template: RuntimeErrorTemplate,
    *,
    context: str,
) -> dict[str, Any]:
    report = RuntimeErrorReport(
        category=template.category,
        error_type=exc.__class__.__name__,
        message=compact_error_message(exc),
        recoverable=template.recoverable,
        model_message=template.model_message,
        operator_message=template.operator_message,
        context=str(context or "").strip(),
    ).to_dict()
    report.update(_provider_diagnostic_fields(exc, template.category))
    compact = _compact_diagnostic_fields(exc)
    report.update(compact)
    if compact:
        report["message"] = redact_diagnostic_text(report["message"])
        report["model_message"] = report["message"]
    return report


def _compact_diagnostic_fields(exc: BaseException) -> dict[str, Any]:
    """只投影本次压缩已经确认的typed标量；不遍历异常正文或重新估算另一套容量。"""
    # 压缩异常的类只在 compact_guard 已加载时存在；未加载就不可能是它，不为一次报错拉起记忆归档与子代理整套模块。
    guard = sys.modules.get(f"{__name__.rpartition('.')[0]}.conversation.compact_guard")
    if guard is None or not isinstance(exc, guard.ConversationCompactError):
        return {}
    from dataclasses import fields

    from .conversation.compact_guard import (
        CompactCapacityFacts,
        CompactRecoveryFacts,
        ConversationCompactError,
        public_compact_attempt_facts,
    )

    if not isinstance(exc, ConversationCompactError):
        return {}
    output: dict[str, Any] = {}
    boolean_fields = {"pressure_forced", "compact_committed", "next_request_sent", "prior_tools_replayed"}
    for name, value, schema in (("compact_capacity", exc.capacity, CompactCapacityFacts),
                                ("compact_recovery", exc.recovery_facts, CompactRecoveryFacts)):
        if not isinstance(value, schema):
            continue
        safe = {}
        for item in fields(schema):
            raw = getattr(value, item.name)
            if item.name in boolean_fields:
                if type(raw) is bool:
                    safe[item.name] = raw
            elif type(raw) is int and raw >= 0:
                safe[item.name] = raw
        output[name] = safe
    cause = exc.__cause__
    has_attempt = getattr(exc, "attempt_facts", None) is not None or (
        isinstance(cause, ConversationCompactError) and getattr(cause, "attempt_facts", None) is not None
    )
    if has_attempt:
        attempt = public_compact_attempt_facts(exc)
        if attempt:
            output.update(
                compact_attempt=attempt,
                error_code=exc.error_code,
                reason=attempt["exhausted_cause"],
                next_action=error_contract(exc.error_code).recovery_hint,
            )
    return output


def _provider_diagnostic_fields(exc: BaseException, category: str) -> dict[str, Any]:
    """只投影 typed 供应商的固定标量；Envelope 守控制合同，原字段保留可定位细因。"""
    if not isinstance(exc, (ProviderRecoverableError, ProviderRequestRejectedError)):
        return {}
    details = getattr(exc, 'details', None)
    raw = details.get('provider_error') if type(details) is dict else None
    if type(raw) is not dict or not raw:
        return {}
    safe, changed = {}, details.get('details_truncated') is True
    limits = {'code': 64, 'type': 64, 'param': 128, 'message': 500, 'request_id': 128}
    for key, limit in limits.items():
        value = raw.get(key)
        if type(value) is str:
            text = redact_diagnostic_text(value).encode('utf-8', errors='replace')[:limit].decode('utf-8', errors='ignore')
            safe[key] = text
            changed = changed or text != value
        elif key in raw:
            changed = True
    changed = changed or len(safe) != len(raw)
    from .contracts.error_taxonomy import error_contract

    code = fallback_error_code(exc)
    envelope = DiagnosticEnvelope(
        code=code, category=category, retryable=error_contract(code).retryable,
        provider_error={key: safe[source] for key, source in (
            ('provider_code', 'code'), ('request_id', 'request_id')) if source in safe},
        details_truncated=changed,
    ).to_dict()
    # 冻结 DTO 的 provider_error 仅含 code/id；细因沿原报告同一授权出口传输，不改共享 DTO。
    return {'provider_error': safe, 'diagnostic': envelope, 'details_truncated': changed}


# LLM: Error templates carry an explicit recoverability bit so permanent provider/configuration facts cannot inherit the recoverable default by accident.
# 函数用途: 构造统一错误报告模板；只有调用方明确传入时才把错误标为不可恢复。
# LLM: RF-W7（20-TUI P2-1）：后台权威历史不可读按错误合同报 state、可重试，只改报告不改控制流（唤醒是否确认、是否计入
#   毒丸次数仍由 wake_poison 按结构化 error_code 判定）。按 error_code 鸭子类型识别，避免与 conversation 层互相导入；
#   来源只取异常构造时已净化的 load_error_sources（白名单键、ASCII 安全值），最多 16 条，不读正文或路径。
# 函数用途: 为后台历史不可用错误生成带错误码、恢复提示与有界来源的报告。
def _background_history_unavailable_report(exc: BaseException, *, context: str) -> dict[str, Any]:
    contract = error_contract("BACKGROUND_HISTORY_UNAVAILABLE")
    report = _report(
        exc,
        _template(
            contract.category,
            contract.recovery_hint,
            "background authoritative history unreadable; wake kept pending for retry",
        ),
        context=context,
    )
    report["error_code"] = contract.code
    sources = getattr(exc, "load_error_sources", ())
    sources = sources if isinstance(sources, (list, tuple)) else ()
    report["load_error_sources"] = [dict(item) for item in sources[:16] if type(item) is dict]
    return report


def _template(
    category: str,
    model_message: str,
    operator_message: str,
    *,
    recoverable: bool = True,
) -> RuntimeErrorTemplate:
    return RuntimeErrorTemplate(
        category=category,
        recoverable=recoverable,
        model_message=model_message,
        operator_message=operator_message,
    )


# 模型供应侧临时错(429 限流/断供/超时/坏响应)是【可恢复】的环境故障:额度会刷新、服务会
# 回来。此前它既不是 RecoverableRuntimeError 也不是 OSError,掉进 programmer_bug 兜底被判
# recoverable=False → 后台循环当致命错放弃,额度恢复也无人续跑(真机实锤)。判据只用异常
# 类型(backends/errors 的 typed 家族),不做任何文本匹配。
# 唯一例外是"回合层自动重试已到总时长上限"(结构化 error_code 判定,不读文本):那种情况不会
# 再有自动退避重试,文案不能再说"系统会自动退避重试";分类与 recoverable 不变。
def _provider_supply_template(exc: BaseException) -> RuntimeErrorTemplate:
    from .agent_core.provider_transient_auto_resume import (
        PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED,
    )

    if getattr(exc, "error_code", "") == PROVIDER_TRANSIENT_RETRY_TIME_BUDGET_EXCEEDED:
        return _template(
            _provider_category(exc),
            "模型接口持续不可用，已到本轮自动重试的总时长上限；系统已停止自动重试，"
            "不要把它当成任务失败、任务完成或没有数据。",
            "model-provider outage reached the total retry time budget; automatic retries stopped",
        )
    return _template(
        _provider_category(exc),
        "模型接口临时不可用（限流/断供/超时）；这是外部供应临时故障，系统会自动退避重试，"
        "不要把它当成任务失败、任务完成或没有数据。",
        "temporary model-provider failure; retry with backoff, not a code bug",
    )


def _provider_category(exc: BaseException) -> str:
    if is_provider_timeout_error(exc):
        return "provider_timeout"
    if is_provider_transient_error(exc):
        return "provider_transient"
    if isinstance(exc, ProviderResponseError):
        return "provider_response"
    return "provider_recoverable"


def _builtin_category(exc: BaseException) -> str:
    if isinstance(exc, ValueError):
        return "data_parse"
    if isinstance(exc, UnicodeError):
        return "data_encoding"
    return "io"


def _local_failure_model_message(context: str) -> str:
    return _context_model_message(
        context,
        default="本地状态或路径读取失败；请检查路径、权限、编码或刷新状态后继续。",
    )


def _context_model_message(context: str, *, default: str) -> str:
    normalized = str(context or "").strip()
    if _is_subagent_ledger_context(normalized):
        return "子代理账本读取失败；请刷新代理树或重建索引，不要把它当成子代理没产物。"
    if _is_guidance_context(normalized):
        return "运行中补充提示读取失败；请刷新会话或提示账本，不要把它当成没有用户补充提示。"
    return default


def _is_subagent_ledger_context(context: str) -> bool:
    return context in _SUBAGENT_LEDGER_CONTEXTS or any(
        context.endswith(suffix) for suffix in _SUBAGENT_LEDGER_CONTEXT_SUFFIXES
    )


def _is_guidance_context(context: str) -> bool:
    return any(context.startswith(prefix) for prefix in _GUIDANCE_CONTEXT_PREFIXES)


# 函数用途: 报告原请求/工具短门拒绝和物理退出未知，普通同码异常保持原分类。
def _execution_transport_report(exc: BaseException, *, context: str) -> dict[str, Any] | None:
    from .backends.bounded_call import BoundedCallExitUnconfirmedError
    from .common.owner_write_errors import ToolWriteContextUnavailable
    from .contracts.error_taxonomy import error_contract

    if isinstance(exc, BoundedCallExitUnconfirmedError):
        code = BoundedCallExitUnconfirmedError.error_code
        details = {"call_id": exc.call_id, "reason": exc.reason}
    elif isinstance(exc, ToolWriteContextUnavailable):
        code = ToolWriteContextUnavailable.error_code
        details = {}
    else:
        return None
    contract = error_contract(code)
    report = _report(
        exc,
        _template(contract.category, contract.recovery_hint, contract.code, recoverable=False),
        context=context,
    )
    report.update(error_code=contract.code, recommended_action=contract.recommended_action)
    report.update(details)
    return report
