# LLM: 四类资产共用纯值契约；来源字段仅为展示，真实读写根由存储构造参数决定；统一脱敏且无IO。
# 模块用途: 定义资产描述符、来源投影与CAS版本，并独立校验完整定义输入，保留存量JSON读取兼容性。
from __future__ import annotations

import hashlib
import json
import math
import re
from dataclasses import MISSING, asdict, dataclass, field, fields
from functools import lru_cache
from operator import attrgetter
from sys import intern
from types import UnionType
from typing import get_args, get_origin, get_type_hints

from ..common.fast_dataclass import fast_frozen, slot_setter
from ..common.log_redaction import (
    _field_is_sensitive,
    redact_sensitive_text,
    redact_sensitive_value,
)
from . import safe_asset_id

ASSET_KINDS = ("monitor", "workflow", "script", "skill")
SCHEMA_VERSION = "asset_descriptor.v1"
REQUIRED_DEFINITION_KEYS = frozenset({'name', 'access_targets', 'data_sources', 'credential_refs', 'io_contract'})
_TOKEN_METRICS = frozenset(('tokens', 'max_tokens', 'input_tokens', 'output_tokens', 'total_tokens',
                          'token_count', 'prompt_tokens', 'completion_tokens'))
# 短sk-前缀也可能是locale或引用名；真实密钥形状由公共redactor统一识别。
_RAW_SECRET = re.compile(r'(?i)(?:\bbearer\s+|(?:api_?key|token)\s*=|<redacted[^>]*>|\[redacted\])')
_URL_CREDENTIAL = re.compile(r'(?i)://[^/?#\s]*:[^/?#\s]*@|[?&](?:api_?key|access_token|password|secret|token)=')
_BEARER_VALUE = re.compile(r'''(?i)(\bbearer\s+)[^\s,;"'<>]+''')


def _redacted_bearer_value(match: re.Match[str]) -> str:
    # 保留头部原样，直接生成替换值，避免每次查询正则模板缓存。
    return match.group(1) + "<redacted>"


# LLM: 字段秘密判定沿统一脱敏口；camelCase只规范用于判定，不改公开键名，安全计数不丢失。
# 函数用途: 判断JSON字段能否保留，避免token子串误删普通指标。
def _keep_field(key, value):
    normalized = re.sub(r'(?<=[a-z0-9])(?=[A-Z])', '_', key).strip().lower().replace('-', '_')
    if normalized in _TOKEN_METRICS and type(value) in (int, float):
        return True
    return normalized != 'bearer' and not _field_is_sensitive(normalized)


# LLM: 字符串先走统一脱敏口，再补独立Bearer值遮蔽；JSON类型/有限数仍严格，返回独立容器且不执行正文。
# 函数用途: 过滤秘密字段及说明中的命令、URL、HTTP头和裸Bearer凭据，保留数字预算。
def clean_json(value):
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise ValueError("JSON字段名必须是字符串")
        return {key: clean_json(item) for key, item in value.items() if _keep_field(key, item)}
    if isinstance(value, (list, tuple)):
        return [clean_json(item) for item in value]
    if type(value) is str:
        return _BEARER_VALUE.sub(_redacted_bearer_value, redact_sensitive_text(value))
    if value is None or type(value) in (int, bool):
        # 字段敏感性已在字典分支裁决；这些精确JSON标量没有文本，不再遍历通用容器净化口。
        return value
    if type(value) is float and math.isfinite(value):
        return value
    raise ValueError("资产字段必须是有限JSON值")


class AssetDescriptorValidationError(ValueError):
    """资产纯值校验错误；只报告字段与结构，不回显输入正文。"""

    def __init__(self, path, expected, actual_type, example, *, message=None):
        self.field = path
        self.expected = expected
        self.actual_type = actual_type
        self.example = example
        ValueError.__init__(self, f'ASSET_DESCRIPTOR_INVALID: {message}' if message else
                            f'ASSET_DESCRIPTOR_INVALID: {path} 期望 {expected}，实际 {actual_type}；'
                            f'示例 {example}；此校验不写入资产，请修正此字段后重新调用')


def _annotation_description(annotation):
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is UnionType:
        return ' | '.join(_annotation_description(item) for item in args)
    if origin is tuple:
        return 'array[' + _annotation_description(args[0]) + ']'
    if origin is dict:
        return 'object'
    if annotation is object:
        return 'JSON value'
    return {str: 'string', int: 'integer', float: 'number', bool: 'boolean', type(None): 'null'}.get(
        annotation, getattr(annotation, '__name__', 'object'))


def _descriptor_type_error(path, annotation, value):
    expected = _annotation_description(annotation)
    example = '[]' if get_origin(annotation) is tuple else '{}' if get_origin(annotation) is dict else (
        '"示例"' if annotation is str else 'true' if annotation is bool else '0')
    return AssetDescriptorValidationError(path, expected, type(value).__name__, example)


def _bind_record_value(annotation):
    """绑定声明的值类型，构造时保留原字段路径与首个校验错误。"""
    origin, args = get_origin(annotation), get_args(annotation)
    if origin is UnionType:
        options = tuple(_bind_record_value(option) for option in args)

        def convert_union(value, path):
            for convert in options:
                try:
                    return convert(value, path)
                except (ValueError, TypeError):
                    continue
            raise _descriptor_type_error(path, annotation, value)

        return convert_union
    if origin is tuple:
        converters = tuple(_bind_record_value(item) for item in args[:1])

        def convert_tuple(value, path):
            if not isinstance(value, (list, tuple)):
                raise _descriptor_type_error(path, annotation, value)
            return tuple(converters[0](item, f"{path}[{index}]") for index, item in enumerate(value))

        return convert_tuple
    if annotation is object or origin is dict:
        def convert_json(value, path):
            if origin is dict and not isinstance(value, dict):
                raise _descriptor_type_error(path, annotation, value)
            return clean_json(value)

        return convert_json
    if isinstance(annotation, type) and issubclass(annotation, _Record):
        def convert_record(value, path):
            try:
                return annotation.from_dict(value.to_dict() if isinstance(value, annotation) else value)
            except AssetDescriptorValidationError as error:
                raise AssetDescriptorValidationError(path + error.field.removeprefix('descriptor'),
                    error.expected, error.actual_type, error.example) from None

        return convert_record

    def convert_scalar(value, path):
        if type(value) is annotation or annotation is float and type(value) in (int, float):
            return clean_json(value)
        raise _descriptor_type_error(path, annotation, value)

    return convert_scalar


@lru_cache
def _record_field_readers(record_fields):
    return tuple((item.name, attrgetter(intern(item.name))) for item in record_fields)


# LLM: 字段表、类型与枚举统一在构造和from_dict执行；实例只携带脱敏副本，不进行IO。
# 类用途: 给所有资产值对象提供严格序列化和恢复，避免各存储自行宽松解析。
class _Record:
    __slots__ = ()
    # 报错路径的前缀：工作流定义本身是 definition 层（WorkflowDefinition 覆盖），其余值对象沿用 descriptor。
    _FIELD_PATH = 'descriptor'
    # {这一层常被写错的字段名: 该写到哪}；只读，子类按层覆盖。
    _FIELD_MOVES = {}

    # LLM: dataclass生成构造器调用本钩子；冻结实例只在初始化时归一字段。
    # 函数用途: 校验并复制类型，拒绝负计数、空标识符和未知种类/评估决定。
    def __post_init__(self):
        record_type = type(self)
        layout = _BUILTIN_FIELD_LAYOUTS.get(record_type)
        readers, normalizers = _record_field_layout(record_type) if layout is None else layout
        for name, read, normalize, path, write in normalizers:
            original = read(self)
            value = normalize(original, path)
            if name in {"id", "source_id", "target_id", "candidate_id", "step_id"}:
                safe_asset_id(value)
            if name in {"name", "credential_ref"} and not value.strip():
                raise ValueError("资产名称或凭据引用不能为空")
            if name in {"sample_count", "run_count", "consecutive_failures", "last_duration_ms"} and value is not None and value < 0:
                raise ValueError("运行计数和耗时不能为负")
            if write is None:
                object.__setattr__(self, name, value)
            elif value is not original:
                write(self, value)
        if record_type is not AssetRefs:
            if isinstance(self, AssetDescriptor) and self.kind not in ASSET_KINDS:
                raise ValueError("未知资产kind")
            if isinstance(self, EvaluatedCandidate) and self.decision not in {"active", "ignored", "pending"}:
                raise ValueError("descriptor.data_sources[].evaluated_candidates[].decision 只能是 active、ignored 或 pending")
        if isinstance(self, AssetRefs):
            for name, read in readers:
                for value in (() if name == 'skill_dir' else read(self)):
                    safe_asset_id(value)

    # LLM: 每次投影再次脱敏，以免调用方修改可变metadata后把秘密字段带出。
    # 函数用途: 输出只含JSON值的独立字典，顶层描述符带协议版本。
    def to_dict(self):
        payload = clean_json(asdict(self))
        if isinstance(self, AssetRefs) and not self.skill_dir:
            payload.pop('skill_dir')
        if isinstance(self, AssetDescriptor):
            payload.update(refs=self.refs.to_dict(), used_by=self.used_by.to_dict())
        return {"schema_version": SCHEMA_VERSION, **payload} if isinstance(self, AssetDescriptor) else payload

    # LLM: 未知普通字段拒绝；secret键先过滤，schema_version只属于顶层描述符。
    # 函数用途: 从外部JSON安全重建本类型，不做隐式字段别名或版本迁移。
    @classmethod
    def from_dict(cls, payload):
        if not isinstance(payload, dict):
            raise AssetDescriptorValidationError(cls._FIELD_PATH, "object", type(payload).__name__, "{}")
        values = clean_json(payload)
        if cls is AssetDescriptor and (version := values.pop("schema_version", SCHEMA_VERSION)) != SCHEMA_VERSION:
            raise ValueError(f'{cls._FIELD_PATH}.schema_version 只能是 "{SCHEMA_VERSION}"（资产协议标识，不是内容版本号），'
                             f'也可以不写；收到的是{_json_kind(version)}；此校验不写入资产，请修正后重新调用')
        declared = {item.name: item for item in fields(cls)}
        unknown = values.keys() - declared.keys()
        if unknown:
            name = next(iter(unknown))
            name = name if re.fullmatch(r'[A-Za-z_][A-Za-z0-9_]{0,127}', name) else '<unknown>'
            allowed = ', '.join(list(declared)[:16])
            hint = cls._FIELD_MOVES.get(name) or '删掉它，或按工具说明写到正确的位置'
            raise AssetDescriptorValidationError(cls._FIELD_PATH + '.' + name, 'declared field', 'unknown field',
                '允许字段: ' + allowed, message=f'{cls._FIELD_PATH}.{name} 不是这一层能写的字段；这一层能写: {allowed}；'
                f'{hint}；此校验不写入资产，请修正后重新调用')
        for name, item in declared.items():
            if name not in values and item.default is MISSING and item.default_factory is MISSING:
                raise AssetDescriptorValidationError(cls._FIELD_PATH + '.' + name,
                    _annotation_description(get_type_hints(cls)[name]), 'missing', '按字段类型补齐必填值')
        return cls(**values)


# LLM: endpoint仅为不含认证秘密的访问说明；构造时先硬拒绝原值，避免脱敏后静默当有效配置。
# 类用途: 描述一个资产会访问的目标。
@dataclass(frozen=True)
class AccessTarget(_Record):
    target_id: str
    type: str
    endpoint: str
    method: str = ""
    extra: dict[str, object] = field(default_factory=dict)

    # LLM: 原始URL凭据或统一脱敏命中的秘密一律拒绝；超类仍负责严格字段类型与安全ID。
    # 函数用途: 防止明文认证URL进入访问目标声明。
    def __post_init__(self):
        if isinstance(self.endpoint, str) and (_URL_CREDENTIAL.search(self.endpoint)
                or redact_sensitive_value(self.endpoint) != self.endpoint or _RAW_SECRET.search(self.endpoint)):
            raise ValueError('AccessTarget endpoint must not contain raw credentials')
        super().__post_init__()


# LLM: type为当前字段权威，kind只回退；结果仅描述网络需求，不产生授权。
# 函数用途: 统一分类字典或值对象中的网络目标及协议。
def access_target_requires_network(target) -> bool:
    if isinstance(target, dict):
        kind = target.get('type') or target.get('kind', '')
        endpoint = target.get('endpoint', '')
    else:
        kind = getattr(target, 'type', None) or getattr(target, 'kind', '')
        endpoint = getattr(target, 'endpoint', '')
    kinds = {'http', 'https', 'api', 'web', 'websocket', 'ws', 'wss', 'tcp', 'network'}
    return (isinstance(kind, str) and kind.casefold() in kinds
            or isinstance(endpoint, str) and endpoint.casefold().startswith(
                ('http://', 'https://', 'ws://', 'wss://', 'tcp://')))


# LLM: 评估决定仅为active/ignored/pending，供调用方避免重复试查，不直接执行源切换。
# 类用途: 保留新数据源的评估时间、原因和样本数。
@dataclass(frozen=True)
class EvaluatedCandidate(_Record):
    candidate_id: str
    decision: str
    evaluated_at: str
    reason: str = ""
    sample_count: int = 0


# LLM: query_scope是结构化JSON，候选评估独立于活跃查询范围；不调用目标系统。
# 类用途: 定义查询源、范围和已评估新源。
@dataclass(frozen=True)
class DataSourceSpec(_Record):
    source_id: str
    system: str
    query_scope: dict[str, object] = field(default_factory=dict)
    evaluated_candidates: tuple[EvaluatedCandidate, ...] = ()


# LLM: 仅持有不透明credential_ref及说明状态；所有文本字段先拒绝原始密钥，不加载真实凭据。
# 类用途: 为资产记录宿主凭据引用绑定。
@dataclass(frozen=True)
class CredentialBindingRef(_Record):
    credential_ref: str
    alias: str = ""
    authentication: str = ""
    status: str = "configured"

    # LLM: 适配现行credential_ref/alias/authentication/status，不发明credential_id或target别名；无IO。
    # 函数用途: 拒绝把密钥、授权串或含秘密URL冒充凭据引用和说明。
    def __post_init__(self):
        layout = _BUILTIN_FIELD_LAYOUTS.get(type(self))
        readers = layout[0] if layout is not None else _record_field_readers(fields(self))
        for _, read in readers:
            value = read(self)
            if isinstance(value, str) and (_RAW_SECRET.search(value) or _URL_CREDENTIAL.search(value)
                    or redact_sensitive_value(value) != value):
                raise ValueError('CredentialBindingRef must not contain raw secret values')
        super().__post_init__()


# LLM: IO声明不产生授权；可空和类型字段须随正式资产持久化，不能只在内部parser接受。
# 类用途: 记录资产输入与输出契约。
@dataclass(frozen=True)
class IOContract(_Record):
    inputs: tuple[object, ...] = ()
    outputs: tuple[object, ...] = ()
    nullable_outputs: tuple[str, ...] = ()
    output_types: dict[str, str] = field(default_factory=dict)

    # LLM: 仅允许JSON类型名，不接受Python别名或任意可执行schema；冻结字段仍由父类规范。
    # 函数用途: 在保存之前拒绝无效输出类型合同。
    def __post_init__(self):
        super().__post_init__()
        output_contract_fields(self.to_dict())


# LLM: 构造、旧记录解析和执行预检共用此纯规则；旧expected_output_keys仅作显式旧字段适配，不接受两份冲突声明。
# 函数用途: 规范必选/可空输出及JSON类型，任何不支持的形状都在执行之前拒绝。
def output_contract_fields(contract):
    if not isinstance(contract, dict):
        raise ValueError(f'io_contract 须为对象，例如 {{"outputs": ["stdout"]}}，没有就写 {{}}；收到的是{_json_kind(contract)}')
    expected = contract.get('outputs', contract.get('expected_output_keys', ()))
    if 'expected_output_keys' in contract and 'outputs' in contract and contract['expected_output_keys'] != contract['outputs']:
        raise ValueError('输出合同声明冲突')
    nullable = contract.get('nullable_outputs', ())
    types = contract.get('output_types', {})
    # 拒绝时说清是哪个字段、收到了什么形状、该怎么写；只描述形状，不回显值。
    outputs_name = 'outputs' if 'outputs' in contract or 'expected_output_keys' not in contract else 'expected_output_keys'
    for name, values in ((outputs_name, expected), ('nullable_outputs', nullable)):
        if not isinstance(values, (list, tuple)) or not all(isinstance(key, str) and key.strip() for key in values):
            got = (f'收到的是{_json_kind(values)}' if not isinstance(values, (list, tuple)) else
                   '数组里有不是字符串的项（每项直接写字段名，不要写成对象）'
                   if any(not isinstance(key, str) for key in values) else '数组里有空字符串')
            raise ValueError(f'io_contract.{name} 须为输出字段名组成的数组，例如 ["stdout", "return_code"]，没有就写 []；{got}')
    supported = {'string', 'integer', 'number', 'boolean', 'object', 'array', 'null'}
    if not isinstance(types, dict) or any(not isinstance(key, str) or not key.strip()
            or not isinstance(value, str) or value not in supported for key, value in types.items()):
        raise ValueError('io_contract.output_types 须为对象：键是输出字段名，值是 string/integer/number/boolean/object/array/null '
                         f'之一，例如 {{"return_code": "integer"}}，没有就写 {{}}；收到的是{_json_kind(types)}')
    return expected, nullable, types


# 函数用途: 拒绝说明里用 JSON 类型名描述收到的值的形状（空字符串单独点明），不回显值本身。
def _json_kind(value):
    if isinstance(value, str) and not value.strip():
        return '空字符串'
    return {dict: '对象', list: '数组', tuple: '数组', str: '字符串', bool: '布尔值', int: '整数', float: '数字',
            type(None): 'null'}.get(type(value), type(value).__name__)


WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY = 'workflow_output_contract_version'


def workflow_output_contract_version(metadata):
    """缺省仅表示历史v1；读取/冻结不升级，正式登记边界负责写入新版本。"""
    version = metadata.get(WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY, 1)
    if type(version) is not int or version not in (1, 2):
        # 模型常写成带引号的 "2"：点明收到的形状和正确写法，不替它改。
        got = ('带引号的字符串，要写成不带引号的数字 2 或 1' if isinstance(version, str)
               else '整数但不是 1 或 2' if type(version) is int else _json_kind(version))
        raise ValueError('WORKFLOW_OUTPUT_CONTRACT_VERSION_INVALID: '
            f'descriptor.metadata.workflow_output_contract_version须为整数1或2，收到的是{got}；'
            '未产生写入，请修正该字段或省略后重新登记')
    return version


def execution_target_label(target):
    """将结构化脚本或工作流目标显示为资产引用。"""
    if not isinstance(target, dict):
        return ''
    identifier = target.get('asset_id') or target.get('id')
    kind = target.get('kind')
    return f'{kind}:{identifier}' if kind in ('workflow', 'script') and identifier else ''


# LLM: CAS、统计、展示、来源路径及候选观察不决定执行语义；代码与权威IO/访问/执行参数/依赖必须全部进入规范hash。
# 函数用途: 为脚本和工作流生成与存储修订分离的执行内容身份，不读取文件或使用调用者提供的旧指纹。
def execution_definition_ref(value, *, kind=None):
    descriptor = value.get('descriptor', value)
    selected = {key: descriptor[key] for key in
        ('id', 'kind', 'owner_id', 'access_targets', 'credential_refs', 'io_contract', 'enabled') if key in descriptor}
    sources = descriptor.get('data_sources', ())
    selected['data_sources'] = (sources if isinstance(sources, dict) else
        [{key: item for key, item in source.items() if key != 'evaluated_candidates'} for source in sources])
    selected['kind'] = kind or descriptor.get('kind')
    if selected['kind'] == 'script':
        selected.update({key: value[key] for key in
            ('code', 'entrypoint', 'interpreter', 'timeout_seconds', 'access_contract') if key in value})
    elif selected['kind'] == 'workflow':
        selected['steps'] = [{key: item for key, item in step.items() if key != 'name'} for step in value.get('steps', ())]
        selected['enabled'] = value.get('enabled', descriptor.get('enabled', True))
        version = workflow_output_contract_version(descriptor.get('metadata', {}))
        if version != 1:
            selected[WORKFLOW_OUTPUT_CONTRACT_VERSION_KEY] = version
    else:
        raise ValueError('执行内容身份只适用于脚本与工作流')
    raw = json.dumps(selected, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(',', ':'))
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


# LLM: 依赖引用仅为各kind安全ID；可选skill_dir只保存原目录名作展示，不能授路径权限，空值不输出。
# 类用途: 按四类资产组织正向或反向引用。
@fast_frozen
@dataclass(frozen=True, slots=True)
class AssetRefs(_Record):
    workflows: tuple[str, ...] = ()
    scripts: tuple[str, ...] = ()
    skills: tuple[str, ...] = ()
    monitors: tuple[str, ...] = ()
    skill_dir: str = ''

# LLM: 摘要只表示累计观察，不替代运行账本；计数和耗时非负，错误自动脱敏，旧JSON缺省空错误。
# 类用途: 显示资产最近运行、连续失败和安全错误摘要。
@dataclass(frozen=True)
class RuntimeSummary(_Record):
    last_run_at: str | None = None
    last_status: str = ""
    last_duration_ms: float | None = None
    run_count: int = 0
    consecutive_failures: int = 0
    last_error: str = ""


# LLM: 来源字段不授写权；enabled是Owner运行闸且旧记录缺省True，投递出处只放metadata；序列化沿严格_Record。
# 类用途: 统一描述名称、来源层、版本、访问源、凭据引用、IO、依赖与运行摘要。
@dataclass(frozen=True)
class AssetDescriptor(_Record):
    _FIELD_MOVES = dict.fromkeys(('inputs', 'outputs', 'input', 'output'),
                                 '输入输出写在 descriptor.io_contract 里（inputs、outputs 都是字段名数组）')
    id: str
    kind: str
    name: str
    summary: str = ""
    version: str = "1.0.0"
    owner_id: str = ""
    access_targets: tuple[AccessTarget, ...] = ()
    data_sources: tuple[DataSourceSpec, ...] = ()
    credential_refs: tuple[CredentialBindingRef, ...] = ()
    io_contract: IOContract = field(default_factory=IOContract)
    refs: AssetRefs = field(default_factory=AssetRefs)
    used_by: AssetRefs = field(default_factory=AssetRefs)
    runtime_summary: RuntimeSummary = field(default_factory=RuntimeSummary)
    tags: tuple[str, ...] = ()
    metadata: dict[str, object] = field(default_factory=dict)
    scope_layer: str = 'owner'
    source_scope: str = 'owner'
    workspace_root: str = ''
    revision: int = 0
    enabled: bool = True

    # LLM: 仅适配监控公开列表引用；合并原metadata资产引用后仍走严格codec，不改变输入、授权或持久化。
    # 函数用途: 让推荐、依赖和拓扑恢复同一监控描述符时保留全部依赖。
    @classmethod
    def from_dict(cls, payload):
        if isinstance(payload, dict) and isinstance(payload.get('refs'), list):
            metadata = payload.get('metadata')
            saved = metadata.get('asset_refs') if isinstance(metadata, dict) else None
            refs = AssetRefs.from_dict(saved if isinstance(saved, dict) else {}).to_dict()
            additions = {}
            for ref in payload['refs']:
                if (not isinstance(ref, dict) or ref.keys() != {'kind', 'id'}
                        or ref['kind'] not in ASSET_KINDS):
                    raise ValueError('资产引用必须包含有效kind和id')
                safe_asset_id(ref['id'])
                additions.setdefault(ref['kind'] + 's', []).append(ref['id'])
            for key, identifiers in additions.items():
                refs[key] = list(dict.fromkeys([*refs.get(key, []), *identifiers]))
            payload = {**payload, 'refs': refs}
        return super().from_dict(payload)

    # LLM: 展示来源只做值域校验，路径授权属于宿主；严格整数版本不能用bool或语义版本字符串冒充。
    # 函数用途: 在构造和JSON恢复时校验来源字段与非负CAS版本。
    def __post_init__(self):
        super().__post_init__()
        scopes = {'workspace', 'owner', 'global', 'builtin'}
        if self.scope_layer not in scopes or self.source_scope not in scopes:
            raise ValueError('资产来源层无效')
        if self.revision < 0:
            raise ValueError('资产revision必须是非负整数')


# LLM: 完整定义显式校验标准Key及目标id/kind，沿唯一AssetDescriptor.from_dict处理类型；不收紧旧JSON读口。
# 函数用途: 为脚本与工作流从完整输入构造既有资产值对象，不写入或执行资产。
def asset_descriptor_from_definition(data, asset_id, kind) -> AssetDescriptor:
    if not isinstance(data, dict):
        raise AssetDescriptorValidationError('descriptor', 'object', type(data).__name__, '{}')
    data = {'id': asset_id, 'kind': kind, **data}
    for name in sorted(REQUIRED_DEFINITION_KEYS):
        if name not in data:
            expected = 'string' if name == 'name' else 'object' if name == 'io_contract' else 'array'
            example = '"示例资产"' if name == 'name' else '{}' if name == 'io_contract' else '[]'
            raise AssetDescriptorValidationError('descriptor.' + name, expected, 'missing', example)
    for name, target in (('id', asset_id), ('kind', kind)):
        if data[name] != target:
            raise AssetDescriptorValidationError('descriptor.' + name, 'same as target ' + name,
                                                 type(data[name]).__name__, '使用当前目标的 ' + name)
    if not isinstance(data['name'], str) or not data['name'].strip():
        raise AssetDescriptorValidationError('descriptor.name', 'non-empty string', type(data['name']).__name__, '"示例资产"')
    if not isinstance(data['io_contract'], dict):
        raise AssetDescriptorValidationError('descriptor.io_contract', 'object', type(data['io_contract']).__name__, '{}')
    for name in ('access_targets', 'data_sources', 'credential_refs'):
        if not isinstance(data[name], list):
            raise AssetDescriptorValidationError('descriptor.' + name, 'array', type(data[name]).__name__, '[]')
    return AssetDescriptor.from_dict(data)



def _record_field_layout(cls):
    hints = get_type_hints(cls)
    if cls is AssetRefs:
        readers = tuple((item.name, cls.__dict__[item.name].__get__) for item in fields(cls))
    else:
        readers = _record_field_readers(fields(cls))
    normalizers = tuple(
        (name, read, _bind_record_value(hints[name]), "descriptor." + name,
         slot_setter(cls, name) if cls is AssetRefs else None)
        for name, read in readers
    )
    return readers, normalizers


# 内置记录的校验和读取器在导入时一次绑定，插件子类仍按自身字段定义校验。
_BUILTIN_FIELD_LAYOUTS = {
    cls: _record_field_layout(cls)
    for cls in _Record.__subclasses__()
    if cls.__module__ == __name__ and globals().get(cls.__name__) is cls
}
