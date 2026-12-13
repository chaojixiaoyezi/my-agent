"""固定脚本执行协议及共享路径、序列化与脱敏工具。"""
import json
import re
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, is_dataclass
from pathlib import Path, PureWindowsPath
from types import MappingProxyType
from typing import Any

_BEARER_VALUE = re.compile(r'''(?i)(\bbearer\s+)(?!<redacted\b|\[redacted\])[^\s,;"'<>]+''')
SCRIPT_WORK_CONTEXT_SCHEMA_VERSION = 'script-work-context.v1'
SCRIPT_OUTPUT_PROTOCOL_VERSION = 'script-output.v1'


class ScriptWorkContextError(ValueError):
    """SDK 的结构化拒绝；不在错误消息中回显宿主环境或上下文正文。"""

    def __init__(self, error_code: str):
        self.error_code = error_code
        super().__init__(error_code)


@dataclass(frozen=True)
class ScriptWorkContext:
    """宿主冻结的只读工作视图，不包含凭证、来源环境名或投递目标。"""

    workspace_root: Path
    scratch_dir: Path
    run_id: str = ''
    task_id: str = ''
    effective_path_scope: Mapping[str, tuple[Path, ...]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        try:
            workspace, scratch = Path(self.workspace_root), Path(self.scratch_dir)
            if not workspace.is_absolute() or not scratch.is_absolute():
                raise ValueError('absolute paths required')
            scope = self.effective_path_scope
            if not isinstance(scope, Mapping) or set(scope) != {'read_roots', 'write_roots'}:
                raise ValueError('explicit scope required')
            normalized = {}
            for key in ('read_roots', 'write_roots'):
                roots = scope[key]
                if not isinstance(roots, (tuple, list)) or any(not isinstance(p, (str, Path)) or not Path(p).is_absolute() for p in roots):
                    raise ValueError('absolute roots required')
                normalized[key] = tuple(Path(p).resolve(strict=False) for p in roots)
            if not isinstance(self.run_id, str) or not isinstance(self.task_id, str):
                raise ValueError('invalid run/task binding')
            object.__setattr__(self, 'workspace_root', workspace.resolve(strict=False))
            object.__setattr__(self, 'scratch_dir', scratch.resolve(strict=False))
            object.__setattr__(self, 'effective_path_scope', MappingProxyType(normalized))
        except (OSError, RuntimeError, TypeError, ValueError):
            raise ScriptWorkContextError('SCRIPT_WORK_CONTEXT_INVALID') from None

    def to_dict(self) -> dict[str, Any]:
        """独立 JSON 投影给宿主启动器冻结；不序列化 MappingProxy 或进程对象。"""
        return {'schema_version': SCRIPT_WORK_CONTEXT_SCHEMA_VERSION,
                'workspace_root': str(self.workspace_root), 'scratch_dir': str(self.scratch_dir),
                'run_id': self.run_id, 'task_id': self.task_id,
                'effective_path_scope': {key: [str(path) for path in roots]
                                         for key, roots in self.effective_path_scope.items()}}


@dataclass(frozen=True)
class DeliveryIntent:
    """仅本地声明 requested；宿主退出校验和原投递账提交后才可能 accepted。"""

    request_key: str
    message: str = ''
    output_refs: tuple[str, ...] = ()
    status: str = field(default='requested', kw_only=True)

    def __post_init__(self) -> None:
        if (not isinstance(self.request_key, str) or not self.request_key.strip()
                or self.request_key != self.request_key.strip() or len(self.request_key) > 256
                or any(ord(c) < 32 for c in self.request_key) or not isinstance(self.message, str)
                or not isinstance(self.output_refs, tuple) or self.status != 'requested'):
            raise ScriptWorkContextError('SCRIPT_DELIVERY_REQUEST_INVALID')
        for ref in self.output_refs:
            if (not isinstance(ref, str) or not ref or ref != ref.strip() or any(ord(c) < 32 for c in ref)
                    or Path(ref).is_absolute() or PureWindowsPath(ref).drive or ref.startswith(('~', '\\'))
                    or '..' in ref.replace('\\', '/').split('/') or '://' in ref):
                raise ScriptWorkContextError('SCRIPT_DELIVERY_REQUEST_INVALID')


# LLM: 数据容器无执行副作用；归档引用为可选keyword-only字段，空值不进入旧JSON合同。
# 类用途: 保存一次真实脚本调用的结果与错误上下文。
@dataclass
class ScriptExecutionResult:
    script_id: str
    ok: bool
    exit_code: int | None
    duration_ms: float
    started_at: float
    ended_at: float
    output_data: dict[str, Any]
    stdout_preview: str
    stderr_preview: str
    error_code: str = ''
    needs_repair: bool = False
    escalation_context: dict[str, Any] = field(default_factory=dict)
    source_check: dict[str, Any] = field(default_factory=dict)
    execution_definition_ref: str = field(default='', kw_only=True)
    workflow_run_id: str = field(default='', kw_only=True)
    phase: str = field(default='', kw_only=True)
    effect_outcome: str = field(default='', kw_only=True)
    breakpoint: dict[str, Any] | None = field(default=None, kw_only=True)
    confirmed_step_refs: tuple[str, ...] = field(default=(), kw_only=True)
    output_dir: str = field(default='', kw_only=True)
    output_artifacts: tuple[dict[str, Any], ...] = field(default=(), kw_only=True)
    # D08.7 启动身份：只由 ScriptRunner 每次启动尝试生成；未进入 runner 的结果与旧记录为空串，空值不进入旧 JSON。
    launch_id: str = field(default='', kw_only=True)
    process_cleanup_observation: dict[str, Any] = field(default_factory=dict, kw_only=True)

    # LLM: 动态运行事实仍由原工具投影补齐；空归档字段不改变旧脚本回执。
    # 函数用途: 返回独立脚本结果JSON。
    def to_dict(self):
        return payload(self)

    # LLM: 未知字段保持TypeError，旧记录缺产物字段按空值读取。
    # 函数用途: 从JSON恢复脚本结果及不可变产物列表。
    @classmethod
    def from_dict(cls, value):
        return cls(**{**payload(value), 'confirmed_step_refs': tuple(value.get('confirmed_step_refs', ())),
                      'output_artifacts': tuple(value.get('output_artifacts', ()))})


# LLM: 所有JSON边界均复制；仅dataclass归档空字段与空启动身份省略，业务dict的同名键原样保留，嵌套步骤同样兼容。
# 函数用途: 将 dataclass 或 JSON 配置转成独立的普通数据。
def payload(value):
    projected = asdict(value, dict_factory=lambda pairs: {
        key: item for key, item in pairs if key not in ('output_dir', 'output_artifacts', 'launch_id', 'process_cleanup_observation') or item
    }) if is_dataclass(value) else value
    return json.loads(json.dumps(projected, allow_nan=False))


# LLM: 在通用脱敏后补齐裸Bearer值遮蔽，保持字典键和数值类型不变。
# 函数用途: 递归遮蔽对象或字符串中的独立Bearer凭据片段。
def redact_bearer_values(value):
    # SDK 预载只需工作上下文和投递类型；通用脱敏留到实际处理输出时加载。
    from ..common.log_redaction import redact_sensitive_value

    return _redact_bearer_values(value, redact_sensitive_value)


def _redact_bearer_values(value, redact):
    value = redact(value)
    if isinstance(value, str):
        return _BEARER_VALUE.sub(r'\1<redacted>', value)
    if isinstance(value, dict):
        return {k: _redact_bearer_values(v, redact) for k, v in value.items()}
    if isinstance(value, tuple):
        return tuple(_redact_bearer_values(v, redact) for v in value)
    if isinstance(value, list):
        return [_redact_bearer_values(v, redact) for v in value]
    return value


# LLM: 资产和账本路径只接受最多三段稳定标识，不跟随 Owner 根以下的符号链接。
# 函数用途: 校验编号并生成受限路径；不创建目录。
def safe_path_part(value):
    """运行、资产和步骤的路径段共用纯语法校验，不为名称筛选访问文件系统。"""
    if not isinstance(value, str) or not re.fullmatch(r'[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}', value):
        raise ValueError('无效的资产或步骤编号')
    return value


def safe_path(root, part, part2=None, part3=None):
    path = Path(root).absolute()
    if path.is_symlink():
        raise ValueError('Owner 根不能是符号链接')
    parts = (part, *(item for item in (part2, part3) if item is not None))
    for seg in parts:
        path /= safe_path_part(seg)
        if path.is_symlink():
            raise ValueError('资产路径不能包含符号链接')
    return path
