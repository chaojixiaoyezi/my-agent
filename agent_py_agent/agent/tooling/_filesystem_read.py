

# LLM: 文件工具逐项复用唯一 PathAccessPolicy；H2/H3 稳定拒绝码沿三写入口保留，不能变成可申请的普通写拒绝。
# 模块用途: 为内置文件工具装配配置、解析路径和检查读写边界，不拥有插件或任务状态。
from __future__ import annotations

import time
from collections.abc import Callable, Mapping
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

from ..common.step_looks import step_real_path
from ..common.step_looks import workspace_roots as _normalized_workspace_roots
from ..io.sqlite_probe import is_sqlite_file
from ..path_access_policy import (
    HOST_FILE_DENIAL_CODES,
    PATH_SCOPE_FULL,
    PATH_SCOPE_NORMAL,
    PATH_SCOPE_OWNER_WALL,
    PathAccessDecision,
    PathAccessPolicy,
    agent_home_root_for_owner,
    opened_where_allowed,
)
from ..path_recovery_hints import suggest_workspace_typo_target
from ..user_space.owner_quota import (
    OwnerQuotaChange,
    OwnerQuotaEnforcer,
    OwnerQuotaExceeded,
    OwnerQuotaUnavailable,
    reconcile_owner_quota_slice,
)
from ._filesystem_helpers import (
    _required_path,
)
from .filesystem_artifact_guard import (
    logical_reference_write_path_error,
    tool_output_artifact_typo_hint,
)
from .filesystem_read_file import TextSnapshotProvider, execute_read_file
from .models import (
    BaseTool,
    ConcurrencyPolicy,
    EffectResolverPolicy,
    OutputPolicy,
    ResourceScopePolicy,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolModelSpec,
    ToolRuntimePolicy,
)

_COMMON_FILE_DISCOVERY_IGNORES = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".venv",
        "venv",
        "runs",
        "compact",
        "memory_archive",
        "blobs",
        ".background_jobs",
        "releases",
    }
)

_READ_FILE_USE_CASES = [
    "查看某个 Python 文件、配置文件或 Markdown 文档",
    "定位报错后，按行阅读相关代码",
    "读取超大单行文本时，用 offset/max_chars 分段继续",
    "大文件已用 search_text 定位章节/锚点后，读取锚点附近源片段作为事实证据",
]
_READ_FILE_PARAMETERS = {
    "path": "要读取的文件路径",
    "start_line": "起始行号，可选",
    "end_line": "结束行号，可选",
    "offset": "字符偏移，可选；用于超大单行或按字符分块读取",
    "max_chars": "本次最多返回多少字符，可选；不会超过系统默认上限",
}
# 无 owner 墙的 normal 模式仍拦危险目录与凭据文件（PathAccessPolicy.check）；读、列两个工具的说明共用这一句。
UNWALLED_NORMAL_EXCEPTIONS_NOTE = "危险目录和凭据文件除外（PATH_DANGEROUS_ROOT_BLOCKED / PATH_CREDENTIAL_FILE_BLOCKED）。"
_READ_FILE_DESCRIPTION_BASE = (
    "默认读普通文本全文，大文件可按行或字符续读。外置工具输出用 read_artifact。"
)
_READ_FILE_FULL_NOTE = "可直接读任意绝对路径（含工作区外），无需 shell 或 capability_request。"
_READ_FILE_SCOPE_NOTES = {
    PATH_SCOPE_OWNER_WALL: (
        "仅读本人目录、shared 和任务授权的外部工作区。遇 PATH_OWNER_SCOPE_BLOCKED 勿重试，如实说明缺哪个文件。"
    ),
    PATH_SCOPE_FULL: _READ_FILE_FULL_NOTE,
    PATH_SCOPE_NORMAL: _READ_FILE_FULL_NOTE + UNWALLED_NORMAL_EXCEPTIONS_NOTE,
}
_READ_FILE_PARAMETER_DETAILS = {
    "path": "文本文件路径",
    "start_line": "起始行，默认 1",
    "end_line": "含末行，默认到文件尾",
    "offset": "字符偏移，续读传 next_offset",
    "max_chars": "本次字符上限",
}
_READ_FILE_EXAMPLES = [
    '{"tool": "read_file", "path": "agent_py_agent/agent/core.py"}',
    '{"tool": "read_file", "path": "agent_py_agent/agent/core.py", "start_line": 1, "end_line": 120}',
    '{"tool": "read_file", "path": "large.log", "offset": 50000, "max_chars": 100000}',
    '{"tool": "read_file", "path": "field_journal.txt", "start_line": 2053, "end_line": 2058}',
]


# LLM: 写工具通常转成 WRITE_FORBIDDEN；只有 access_code 非空的 H2/H3 宿主拒绝时保留原码，
#   让模型和宿主都能区分普通授权与不可绕过的宿主保护。access_code 只由 resolve_write_path 从
#   PathAccessDecision.code 写入。
# 类用途: 表示写目标不在本次结构化写入范围内，或是宿主托管文件。
class WriteScopeError(ValueError):
    """A mutating file target is outside this invocation's structured write roots."""

    # 函数用途: 保存拒绝原因、可选的结构化拒绝码（空表示沿用 WRITE_FORBIDDEN）及越界目标路径。
    def __init__(self, message: str, access_code: str = "", *, target_path: str = "") -> None:
        super().__init__(message)
        self.access_code = str(access_code or "").strip()
        self.target_path = str(target_path or "").strip()


# LLM: Preserve the distinction between an invalid path argument and a policy denial so mutating tools fail closed with WRITE_FORBIDDEN.
# 类用途: 标记路径已成功解析、但被统一访问策略拒绝，供写工具转换成明确的权限错误。
# LLM: 路径被拒时携带 PathAccessDecision.code，供上层区分权限拒绝与参数错误；消息文字不参与判断。
# 类用途: 表示"路径解析成功但被访问策略拒绝"，并把策略给出的稳定错误码带上去。
class PathAccessError(ValueError):
    """A resolved path was rejected by PathAccessPolicy."""

    # LLM: access_code 只由 resolve_path 从 PathAccessDecision.code 写入；读取方不得从消息文字反推。
    # 函数用途: 保存策略给出的错误码（可为空，空表示策略没给码）。
    def __init__(self, message: str, access_code: str = "") -> None:
        super().__init__(message)
        self.access_code = str(access_code or "").strip()


def owner_quota_error_result(tool_name: str, exc: BaseException) -> ToolHandlerOutcome:
    if isinstance(exc, OwnerQuotaExceeded):
        projection = exc.projection
        return ToolHandlerOutcome(
            tool_name,
            False,
            str(exc),
            error_code="OWNER_DISK_QUOTA_EXCEEDED",
            result_envelope={
                "owner_quota": {
                    "used_bytes": projection.used_bytes,
                    "projected_bytes": projection.projected_bytes,
                    "max_bytes": projection.max_bytes,
                }
            },
        )
    if isinstance(exc, OwnerQuotaUnavailable) and exc.reason_code.startswith("quota_unlistable:"):
        return ToolHandlerOutcome(
            tool_name,
            False,
            f"{exc}目录恢复可读且配额核对通过后，写入会自动恢复。",
            error_code="OWNER_QUOTA_UNAVAILABLE",
            result_envelope={"owner_quota": {"reason_code": exc.reason_code}},
        )
    return ToolHandlerOutcome(
        tool_name,
        False,
        "当前无法可靠读取 owner 配额或磁盘使用量；系统已拒绝本次写入。",
        error_code="OWNER_QUOTA_UNAVAILABLE",
    )


# LLM: 与后台维护调用同一个 reconcile_owner_quota_slice；只在原准入锁外调用，总时长约 200 毫秒、每片至多 4096 项。
#   大owner走不完就返回 False，由调用方照旧拒绝，后台维护继续推进同一扫描。
# 函数用途: 前台有界补一次 owner 配额对账，走完返回 True。
def _reconcile_owner_quota_inline(owner_root: Path) -> bool:
    deadline = time.monotonic() + 0.2
    while (remaining_ms := (deadline - time.monotonic()) * 1000) > 0:
        try:
            if reconcile_owner_quota_slice(owner_root, max_entries=4096, max_ms=remaining_ms)["complete"]:
                return True
        except (OwnerQuotaUnavailable, OSError, ValueError):
            return False
    return False


# LLM: 判过可以读，到真正打开，中间这一瞬，名字可能被换成指向别人文件的链接；只看名字的判断管不住这一瞬，所以打开以后再核对一次。
#   不符合时按"读取期间变了"拒绝；再读一次，走正常判断，得到确切的拒绝原因。只管从它直接打开的文件，由它拼出来的路径要重新判。
# 类用途: resolve_path 判过可以读的位置；从它打开的文件保证也在允许读的地方。
class ReadablePath(type(Path())):
    allowed: Callable[[Path], PathAccessDecision] | None = None

    def open(self, mode="r", buffering=-1, encoding=None, errors=None, newline=None):
        handle = super().open(mode, buffering, encoding, errors, newline)
        trusted = False
        try:
            trusted = self.allowed is None or opened_where_allowed(handle.fileno(), self, self.allowed)
        finally:
            if not trusted:
                handle.close()
        if not trusted:
            raise OSError("文件在读取期间发生变化，请重新读取最新版本")
        return handle


# LLM: 工作区和已授权外部根由 registry 注入；路径决定共用 PathAccessPolicy，语法观察只读宿主开关，不从模型参数生成权限。
# 类用途: 为内置读写工具提供路径解析、权限核对、诊断配置和输出路径展示。
class FileSystemTool(BaseTool):

    # 说明前半段与三种读取范围的末句；没有声明的文件工具说明不随范围变化。
    path_scope_description_base: ClassVar[str] = ""
    path_scope_notes: ClassVar[Mapping[str, str] | None] = None
    workspace_ref = None
    # 读和搜在打开一个路径之前先问：宿主可能正连着这个库，普通描述符一关就丢掉它的全部 SQLite 锁。
    is_sqlite_file = staticmethod(is_sqlite_file)

    # LLM: 路径策略仍在构造时固定；诊断保留宿主配置引用，执行时现读，不创建每调用诊断状态。
    # 函数用途: 初始化文件访问策略、配额和诊断配置来源。
    def __init__(
        self,
        workspace_root: Path,
        workspace_roots: list[Path] | None = None,
        access_options: FileSystemAccessOptions | None = None,
    ):
        access = access_options or FileSystemAccessOptions()
        self._access_options = access
        self.workspace_root = step_real_path(workspace_root)
        self.workspace_roots = _normalized_workspace_roots(self.workspace_root, workspace_roots)
        # LLM: 只有宿主从结构化 write_boundary 下发的"墙外已授权根"才允许穿过 owner 墙；
        #   这个字段默认空，普通调用方（含测试里直接改 workspace_roots 的场景）拿不到它，
        #   因此单纯篡改 workspace_roots 不会放宽 owner 隔离。
        # 人类: 这是 owner 墙的逃生口白名单，只能由 registry 逐次调用组装，不要从模型参数或
        #   workspace_roots 反推。
        self.granted_external_roots: tuple[Path, ...] = ()
        # 数据根取宿主解析出的 owner home（H3 二审：不能只看环境变量 MY_AGENT_HOME）。
        self.path_access_policy = PathAccessPolicy.from_values(
            mode=access.path_access_mode,
            dangerous_roots=access.path_dangerous_roots,
            owner_scope_root=access.owner_scope_root,
            agent_home_root=agent_home_root_for_owner(access.owner_scope_root or access.protected_persona_root),
        )
        self.protected_persona_root = (
            step_real_path(Path(access.protected_persona_root).expanduser())
            if str(access.protected_persona_root or "").strip()
            else None
        )
        self.owner_quota = (
            OwnerQuotaEnforcer(
                access.owner_scope_root,
                max_bytes=access.owner_quota_max_bytes,
                policy_available=access.owner_quota_policy_available,
            )
            if str(access.owner_scope_root or "").strip() and access.owner_quota_max_bytes > 0
            else None
        )

    # LLM: 只读取registry的live属性；独立工具无live来源时仍按显式options，诊断不赋予路径权限。
    # 函数用途: 为三写入口和文件工具返回本次调用的语法反馈开关。
    @property
    def enable_file_syntax_diagnostics(self) -> bool:
        access = self._access_options
        return getattr(access.live_config, "enable_file_syntax_diagnostics", access.enable_file_syntax_diagnostics) is True

    # LLM: 由 ToolRegistry 冻结快照时按本 run 的读取范围调用；只换说明末句，input_schema 原样，replace 会复核 schema_hash。
    #   regime 只来自 path_access_policy.path_scope_regime 的结构化结果，不读模型参数或自然语言。
    # 函数用途: 给出与本 run 路径门一致的工具说明；没有声明范围说明的工具原样返回自己的说明。
    def model_spec_for_path_scope(self, regime: str) -> ToolModelSpec:
        if not self.path_scope_notes:
            return self.model_spec
        return replace(self.model_spec, description=self.path_scope_description_base + self.path_scope_notes[regime])

    # LLM: 有限配额owner的任务目录由宿主在准入外建好、shell也会在准入外写文件，逐目录表随即过期，前台准入按
    #   reconciliation_pending 拒绝增长，要等下一拍后台对账（至多一分钟）。2026-11-17 W3 live：普通用户u1的网页任务里
    #   write_file 连拒三次，模型只能改用shell。这里只对该原因，在原准入之外跑一次同一对账入口（有界），走完才重试一次；
    #   对账没走完或重试仍拒绝就照旧抛原错误。配额公式、锁顺序和失败即拒绝都不变，准外写入先被计量才放行。
    # 函数用途: 为三写入口预留配额，对账挂起时就地补一次有界对账再重试。
    @contextmanager
    def quota_changes(self, changes: list[OwnerQuotaChange]):
        if self.owner_quota is None:
            yield None
            return
        stack = ExitStack()
        try:
            projection = stack.enter_context(self.owner_quota.reserve(changes))
        except OwnerQuotaUnavailable as error:
            if error.reason_code != "reconciliation_pending" or not _reconcile_owner_quota_inline(
                    self.owner_quota.owner_root):
                raise
            projection = stack.enter_context(self.owner_quota.reserve(changes))
        with stack:
            yield projection

    # LLM: 原路径拒绝码始终保留；建议只核对存在性和同一策略，不自动访问或授权猜测目标。
    # 函数用途: 解析并裁决原路径，拒绝时最多附带已经核实的拼写候选。
    def resolve_path(self, raw_path: str | Path) -> Path:

        raw_text = _required_path(raw_path)
        frozen = self.workspace_ref
        if frozen is not None and not frozen.is_current():
            raise PathAccessError("本轮受理的工作目录已变化，请重新确认目录后开始新请求。", "PATH_OUTSIDE_WORKSPACE")
        candidate = Path(raw_text).expanduser()
        if not candidate.is_absolute():
            candidate = (frozen.root if frozen is not None else self.workspace_root) / candidate
        if frozen is not None and frozen.includes_replaced_root(candidate):
            raise PathAccessError("本轮受理的附加工作目录已变化，请重新确认目录。", "PATH_OUTSIDE_WORKSPACE")
        try:
            candidate, decision = self.path_access_policy.resolve_for_read(candidate, self.granted_external_roots)
        except (OSError, RuntimeError, ValueError) as exc:
            raise ValueError("路径解析失败，请检查路径是否有效。") from exc
        if decision.allowed:
            readable = ReadablePath(candidate)
            readable.allowed = partial(self.path_access_policy.check_with_external_roots,
                                       granted_external_roots=self.granted_external_roots)
            return readable
        hint = self._verified_typo_hint(raw_text, candidate)
        message = decision.message or "路径访问被拒绝。"
        raise PathAccessError(f"{message} {hint}".strip(), decision.code)

    # LLM: 提示不取代原裁决；仅推导一次，策略先于stat，预期路径异常只放弃提示。
    # 函数用途: 为根外错位路径返回存在且被原策略允许的不同候选，不读取正文。
    def _verified_typo_hint(self, raw_text: str, candidate: Path) -> str:
        if any(_path_is_under(candidate, root) for root in self.workspace_roots):
            return ""
        try:
            suggested = suggest_workspace_typo_target(raw_text, self.workspace_roots)
            if not suggested:
                return ""
            target = Path(suggested).resolve(strict=False)
            if target == candidate or not self.check_path_access(target).allowed or not target.exists():
                return ""
            return _format_workspace_typo_hint(raw_text, self.workspace_root, str(target))
        except (OSError, RuntimeError):
            return ""

    # LLM: 只消费 registry 注入的墙外授权，裁决复用原路径策略；workspace_roots 不能自行产生权限，联测 owner/exact 读取边界。
    # 函数用途: 使用核心与插件共用的路径裁决，检查目标是否获准读取。
    def check_path_access(self, resolved: Path) -> PathAccessDecision:
        return self.path_access_policy.check_with_external_roots(resolved, self.granted_external_roots)

    # LLM: owner-scoped 的写操作只能落在当前结构化 workspace_roots；registry 会把
    #   本轮明确授权的外部输出根临时加入该列表。读操作仍走 resolve_path 的既有策略。
    #   H2/H3：任何模式下宿主托管文件都拒写（拒绝码随 WriteScopeError.access_code 上报），在墙外授权复核之后、
    #   工作区范围之前判定，所以 Full Access 管理员与声明了自家根的隔离 owner 同样被拒。
    #   逻辑引用编号形态的相对路径段（产品编号前缀 + :call_）在任何解析与落盘之前拒绝，access_code=ARTIFACT_REF_AS_WRITE_PATH。
    # 函数用途: 文件写工具（write_file/apply_patch/edit_file）的统一硬门：先拒绝把逻辑引用编号当写路径（零落盘），
    #   再防止模型用绝对路径写进全局 service-cwd，也防止直接改宿主配置和宿主账本。
    def resolve_write_path(self, raw_path: str | Path) -> Path:
        """解析写路径，并在多用户模式下强制命中本轮已授权工作区。"""
        reference_error = logical_reference_write_path_error(raw_path)
        if reference_error:
            raise WriteScopeError(
                reference_error,
                access_code="ARTIFACT_REF_AS_WRITE_PATH",
                target_path=str(raw_path or "").strip(),
            )
        try:
            candidate = self.resolve_path(raw_path)
        except PathAccessError as exc:
            # LLM: GUIDE-01(2026-08-15 轻量运行时 对照真机): 拦截消息必须带具体可用路径——
            # D1 任务被 PATH_OWNER_SCOPE_BLOCKED 拦后模型首次假完成(声称写了但无产物),
            # 同模型在无限制的 轻量运行时 上直接成功; 差异=提示只说"改用工作区路径"没给路径。
            # 现在把 workspace_roots + owner home 直接列出, 模型无需探索即知可写位置。
            allowed = list(self.workspace_roots)
            if self.path_access_policy.owner_scope_root:
                allowed.append(self.path_access_policy.owner_scope_root)
            try:
                raw_candidate = Path(raw_path).expanduser()
                if not raw_candidate.is_absolute():
                    raw_candidate = self.workspace_root / raw_candidate
                resolved_target = str(raw_candidate.resolve(strict=False))
            except (OSError, RuntimeError, TypeError, ValueError):
                resolved_target = str(raw_path or "").strip()
            raise WriteScopeError(
                f"{exc} 可用的写入位置: {'、'.join(str(p) for p in allowed) or '（无）'}",
                access_code=exc.access_code if exc.access_code in HOST_FILE_DENIAL_CODES else "",
                target_path=resolved_target,
            ) from exc
        host_decision = self.path_access_policy.host_write_decision(candidate)
        if not host_decision.allowed:
            raise WriteScopeError(host_decision.message, host_decision.code, target_path=str(candidate))
        if self.path_access_policy.owner_scope_root is None:
            return candidate
        if any(_path_is_under(candidate, root) for root in self.workspace_roots):
            return candidate
        raise WriteScopeError(
            "写入被阻止: 多用户 owner 只能写当前任务工作区或结构化授权的输出目录。"
            f" target={candidate} workspace_roots={','.join(str(root) for root in self.workspace_roots)}",
            target_path=str(candidate),
        )

    def display_path(self, path: Path) -> str:

        for root in self.workspace_roots:
            if root == self.workspace_root:
                continue
            try:
                path.relative_to(root)
            except ValueError:
                continue
            return str(path).replace("\\", "/")
        try:
            return str(path.relative_to(self.workspace_root)).replace("\\", "/")
        except ValueError:
            return str(path).replace("\\", "/")


# LLM: 保留旧内部调用合同，不证明权限或存在性；实际裁决入口使用已经核实的候选格式化叶。
# 函数用途: 为调用方显示可能的工作区前缀误写，不否认原权限拒绝或自动重试。
def _workspace_typo_error(raw_path: str, workspace_root: Path, workspace_roots: list[Path]) -> str:
    suggested = suggest_workspace_typo_target(raw_path, workspace_roots)
    if not suggested:
        return ""
    return _format_workspace_typo_hint(raw_path, workspace_root, suggested)


# LLM: 只消费调用方提供的同一个候选，不重新解析或推导；此函数自身不是授权证据。
# 函数用途: 格式化路径建议并保留原权限拒绝有效的说明。
def _format_workspace_typo_hint(raw_path: str, workspace_root: Path, suggested: str) -> str:
    artifact_hint = tool_output_artifact_typo_hint(raw_path, workspace_root, suggested)
    if artifact_hint:
        return artifact_hint
    return (
        "路径疑似拼写错误，已拒绝访问。"
        f" suspected_path_typo=true target={raw_path} workspace_root={workspace_root}"
        f" suggested_target={suggested}。"
        " 原路径的权限拒绝仍然有效；候选不是自动授权，也未自动重试。"
    )


# LLM: 配置仅由宿主装配；语法观察开关不属于可由模型设置的权限参数，默认关闭须与 AgentConfig 一致。
# 类用途: 传递统一文件访问约束和可选的本地语法反馈配置。
@dataclass(frozen=True)
class FileSystemAccessOptions:
    path_access_mode: str = "normal"
    path_dangerous_roots: list[str] | None = None
    owner_scope_root: str = ""  # 多用户隔离:per-user owner home;空=不隔离
    protected_persona_root: str = ""  # 当前 owner 人格根；不随 admin 文件访问豁免而消失
    owner_quota_max_bytes: int = 0
    owner_quota_policy_available: bool = True
    enable_file_syntax_diagnostics: bool = False
    # 仅由宿主传入，读取语法开关；所有路径和配额约束仍使用上方的冻结字段。
    live_config: object | None = None


def _path_is_under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


# LLM: 归一化宿主文件配置；诊断只认布尔 True，不把字符串或自然语言当作启用授权。
# 函数用途: 构建三种文件修改工具共用的配置，不读写文件。
def filesystem_access_options(
    *,
    path_access_mode: str = "normal",
    path_dangerous_roots: list[str] | None = None,
    owner_scope_root: str = "",
    protected_persona_root: str = "",
    owner_quota_max_bytes: int = 0,
    owner_quota_policy_available: bool = True,
    enable_file_syntax_diagnostics: bool = False,
    live_config: object | None = None,
) -> FileSystemAccessOptions:
    roots = list(path_dangerous_roots) if isinstance(path_dangerous_roots, list) else None
    return FileSystemAccessOptions(
        path_access_mode=str(path_access_mode or "normal"),
        path_dangerous_roots=roots,
        owner_scope_root=str(owner_scope_root or ""),
        protected_persona_root=str(protected_persona_root or ""),
        owner_quota_max_bytes=max(0, int(owner_quota_max_bytes or 0)),
        owner_quota_policy_available=bool(owner_quota_policy_available),
        enable_file_syntax_diagnostics=enable_file_syntax_diagnostics is True,
        live_config=live_config,
    )


# LLM: This surface reads user/workspace text only; registered tool-output wrappers belong to the
# logical read_artifact surface so path rebasing cannot become a second recovery protocol.
# 类用途: 提供普通文本文件读取能力，不直接读取底座保存的工具输出包装文件。
class ReadFileTool(FileSystemTool):

    path_scope_description_base = _READ_FILE_DESCRIPTION_BASE
    path_scope_notes = _READ_FILE_SCOPE_NOTES
    model_spec = ToolModelSpec(
        name="read_file",
        description=_READ_FILE_DESCRIPTION_BASE + _READ_FILE_FULL_NOTE,
        input_schema={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": _READ_FILE_PARAMETER_DETAILS["path"]},
                "start_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": _READ_FILE_PARAMETER_DETAILS["start_line"],
                },
                "end_line": {
                    "type": "integer",
                    "minimum": 1,
                    "description": _READ_FILE_PARAMETER_DETAILS["end_line"],
                },
                "offset": {
                    "type": "integer",
                    "minimum": 0,
                    "description": _READ_FILE_PARAMETER_DETAILS["offset"],
                },
                "max_chars": {
                    "type": "integer",
                    "minimum": 1,
                    "description": _READ_FILE_PARAMETER_DETAILS["max_chars"],
                },
                "checkpoint": {
                    "type": "object",
                    "description": "按行续读原样传 decode_checkpoint，省略 offset 和 start_line",
                    "additionalProperties": True,
                },
            },
            "required": ["path"],
            "additionalProperties": False,
        },
        hints=ToolModelHints(
            category="filesystem",
            use_cases=tuple(_READ_FILE_USE_CASES),
            avoid_when=("只想知道关键字在哪些文件出现过时，先用 search_text 更省",),
            keywords=("读文件", "查看文件", "代码", "配置", "文档", "cat", "open file"),
            examples=tuple(_READ_FILE_EXAMPLES),
        ),
    )
    runtime_policy = ToolRuntimePolicy(
        effect_resolver=EffectResolverPolicy("read_only"),
        concurrency_policy=ConcurrencyPolicy("parallel_safe"),
        resource_scopes=ResourceScopePolicy(parameter_names=("path",)),
        output_policy=OutputPolicy(redaction="source_code"),
        promotes_task=True,
    )

    # LLM: 快照提供者只由宿主构造时传入；execute 的路径和版本门保持原顺序，不从模型参数选实现。
    # 函数用途: 配置只读文本窗口，可选择替换内部文本快照来源。
    def __init__(
        self,
        workspace_root: Path,
        max_chars: int,
        workspace_roots: list[Path] | None = None,
        access_options: FileSystemAccessOptions | None = None,
        *,
        snapshot_provider: TextSnapshotProvider | None = None,
    ):
        super().__init__(
            workspace_root,
            workspace_roots,
            access_options,
        )
        self.max_chars = max_chars
        self.snapshot_provider = snapshot_provider

    def execute(self, params: dict[str, Any]) -> ToolHandlerOutcome:
        return execute_read_file(self, params, self.max_chars)
