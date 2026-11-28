# LLM: provider/model 用途、持久目录代次与迁移只有这个事实源；代次不能从凭据推导，decision 不可解析为生成模型。
# 模块用途: 校验原模型目录与不含秘密的版本快照，让聊天和决策共用存储并保持用途、恢复边界。
from __future__ import annotations

import math
import re
from dataclasses import asdict, dataclass
from urllib.parse import urlsplit
from uuid import UUID

from ..backends.provider_headers import validate_headers, validate_session_header
from ..backends.reasoning_control import normalize_reasoning_control, protocol_for_backend
from ..backends.sampling import validate_top_p
from ..backends.structured_output_mode import JSON_OBJECT_BACKENDS, normalize_structured_output

SCHEMA = "owner_model_profiles.v6"
BACKENDS = frozenset({"openai_compatible", "anthropic_compatible", "openai_responses", "typesafe_decision", "echo"})
CAPABILITIES = frozenset({"agentic", "embedding", "decision"})
# 用途标签是开放的小写标识符（不是封闭枚举）；数量与长度只防止滥填撑大决策材料。
_USAGE_TAG = re.compile(r"[a-z][a-z0-9_]{0,39}")
# 模型用途标签最多 16 个：防滥填撑大决策材料。
_MAX_USAGE_TAG_COUNT = 16


# LLM: 此类错误仅使用固定脱敏文案；reason 是解析器提供的结构化原因，不从文案反推，不包含凭据。
# 类用途: 表示用户可以在模型表单中修正的配置错误。
class ModelProfileError(ValueError):
    # LLM: 默认原因用于旧校验分支；用途、停用与缺凭据在唯一连接解析点给出明确原因，调用方不能解析中文。
    # 函数用途: 同时携带可展示说明和机器可读的档案不可用原因。
    def __init__(self, message: str, *, reason: str = "catalog_invalid") -> None:
        super().__init__(message)
        self.reason = reason


# LLM: 持久代次由原保存事务生成 UUID4，不接受秘密摘要或任意展示文本；缺失只在显式旧版迁移中表示未知。
# 函数用途: 严格检查可公开比较的随机目录版本，错误不包含输入值。
def validate_catalog_generation(value: object) -> str:
    if not isinstance(value, str) or len(value) != 32:
        raise ModelProfileError("模型目录代次格式无效。")
    try:
        token = UUID(value)
        if token.hex != value or token.version != 4:
            raise ValueError("generation")
    except ValueError:
        raise ModelProfileError("模型目录代次格式无效。") from None
    return value


# LLM: 这里只存原引用、可信目录位置标识和随机代次，不携带凭据或配置；共享快照必须同时覆盖来源及发布。
# 类用途: 为 pending 建议保存可跨重启核对的模型目录版本，旧未知值不能伪装成有效快照。
@dataclass(frozen=True)
class ModelProfileGeneration:
    profile_id: str
    authority_id: str
    catalog_generation: str
    shared_generation: str | None = None

    # LLM: 直接构造和反序列化共用严格验证；这里只检查结构，不授予 owner/shared 权限。
    # 函数用途: 拒绝伪造格式、默认模型和不完整共享版本，后续仍须读原目录复核。
    def __post_init__(self) -> None:
        try:
            if not isinstance(self.profile_id, str):
                raise ValueError("profile")
            profile = UUID(self.profile_id.removeprefix("shared:"))
            if self.profile_id.startswith("shared:") and self.profile_id != "shared:" + str(profile):
                raise ValueError("shared profile")
        except ValueError:
            raise ModelProfileError("模型目录版本引用无效。") from None
        if not isinstance(self.authority_id, str) or not re.fullmatch(r"[0-9a-f]{64}", self.authority_id):
            raise ModelProfileError("模型目录版本归属无效。")
        validate_catalog_generation(self.catalog_generation)
        if self.profile_id.startswith("shared:"):
            validate_catalog_generation(self.shared_generation)
        elif self.shared_generation is not None:
            raise ModelProfileError("私有模型不能携带共享发布代次。")

    # LLM: 序列化只能输出这个冻结合同的字段，不能从配置补入路径或秘密。
    # 函数用途: 生成 pending 可以保存的原目录版本信封。
    def to_dict(self) -> dict:
        return {"schema": "model_profile_generation.v1", **asdict(self)}

    # LLM: 未知/缺失字段不得被默认填成可采用版本；旧 pending 缺整个信封由调用方保留原模型。
    # 函数用途: 从持久 pending 严格恢复版本快照，不读盘也不初始化目录。
    @classmethod
    def from_dict(cls, value: object) -> ModelProfileGeneration:
        fields = {"profile_id", "authority_id", "catalog_generation", "shared_generation"}
        if (type(value) is not dict or set(value) != fields | {"schema"}
                or value["schema"] != "model_profile_generation.v1"):
            raise ModelProfileError("模型目录版本信封无效。")
        return cls(**{key: value[key] for key in fields})


# LLM: 地址只接受显式 HTTP(S)，不接受内嵌认证/query；不对内网地址做模型名称猜测。
# 函数用途: 检查基础地址并保留用户配置的路径前缀。
def validate_base_url(value: object) -> str:
    if not isinstance(value, str) or not value or len(value) > 4096 or any(ord(c) < 33 for c in value):
        raise ModelProfileError("接口地址不能为空或含有空白/控制字符。")
    try:
        url = urlsplit(value)
        valid = url.scheme in {"http", "https"} and bool(url.hostname) and not (url.username or url.password or url.query or url.fragment)
        _ = url.port
    except ValueError:
        valid = False
    if not valid:
        raise ModelProfileError("地址须为 http(s) 接口基础地址，不要包含密钥、查询参数或片段。")
    return value.rstrip("/")


# LLM: ID 是 owner 文件内稳定键，不是目录；后续编辑必须保持 ID 不变。
# 函数用途: 校验服务商的短编号，避免不可见字符及歧义。
def validate_provider_id(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,95}", value):
        raise ModelProfileError("Provider ID 请使用 1 至 96 个字母、数字、点、横线或下划线。")
    return value


# LLM: 环境引用与历史内联后备同归 provider，不能与 OAuth 混用；引用只由离线迁移建立，普通表单写门在操作层。
# 函数用途: 检查服务商的明确用途和连接配置；允许无密钥保存草稿，发请求前另行检查。
def validate_provider(value: object) -> dict:
    if not isinstance(value, dict):
        raise ModelProfileError("服务商配置须为对象。")
    if value.get("transport") == "offline":
        return _offline_provider(value)
    if value.get("transport") not in (None, "", "http"):
        raise ModelProfileError("服务商传输类型无效。")
    name = value.get("display_name", "")
    key = value.get("api_key", "")
    if any(not isinstance(text, str) or len(text) > 4096 or any(ord(c) < 32 for c in text) for text in (name, key)):
        raise ModelProfileError("展示名或密钥格式不合法。")
    if not name.strip():
        raise ModelProfileError("服务商展示名不能为空。")
    enabled = value.get("enabled", True)
    capabilities = value.get("capabilities", ["agentic"])
    if type(enabled) is not bool or not isinstance(capabilities, list) or not capabilities or any(not isinstance(c, str) or c not in CAPABILITIES for c in capabilities):
        raise ModelProfileError("请明确选择启用状态及 Agentic/Embedding/Decision 能力。")
    try:
        headers = validate_headers(value.get("custom_headers", {}))
        session = validate_session_header(value.get("session_header", ""))
    except ValueError as exc:
        raise ModelProfileError(str(exc)) from exc
    if session and session.lower() in {key.lower() for key in headers}:
        raise ModelProfileError("会话头请使用专门选项，不要同时填写静态值。")
    result = {"display_name": name.strip(), "api_base": validate_base_url(value.get("api_base")),
            "api_key": key.strip(), "enabled": enabled, "capabilities": sorted(set(capabilities)),
            "custom_headers": headers, "session_header": session}
    if value.get("api_key_ref") not in (None, ""):
        from .model_credentials import provider_environment_name

        provider_environment_name(value["api_key_ref"])
        if value.get("auth"):
            raise ModelProfileError("环境凭据引用不能与 OAuth 登录混用。")
        result["api_key_ref"] = value["api_key_ref"]
    if value.get("auth"):
        from .model_oauth_schema import stored_oauth

        if key.strip():
            raise ModelProfileError("同一服务商不能同时保存 API Key 和 OAuth 登录，请分开创建。")
        result["auth"] = stored_oauth(value["auth"], result["api_base"])
    return result


# LLM: 离线 tag 只配 echo/agentic，不能夹带网络地址、认证或请求头，也不会自动成为默认选择。
# 函数用途: 校验原目录内的显式离线服务商分支。
def _offline_provider(value: dict) -> dict:
    if (any(value.get(key) for key in ("api_base", "api_key", "api_key_ref", "auth", "custom_headers", "session_header"))
            or value.get("capabilities", ["agentic"]) != ["agentic"] or type(value.get("enabled", True)) is not bool):
        raise ModelProfileError("离线服务商不能包含网络或凭据配置，且只能用于 Agentic。")
    name = value.get("display_name")
    if not isinstance(name, str) or not name.strip() or len(name) > 4096 or any(ord(c) < 32 for c in name):
        raise ModelProfileError("离线服务商名称无效。")
    return {"transport": "offline", "display_name": name.strip(), "api_base": "", "api_key": "",
            "enabled": value.get("enabled", True), "capabilities": ["agentic"], "custom_headers": {}, "session_header": ""}


# LLM: 共享纯校验在数值转换前拒绝布尔值；离线旧空列表只由迁移解码器归一，不放宽在线结构校验。
# 函数用途: 统一解析0至2的有限温度，空值不发送，非法值抛模型配置错误。
def parse_temperature(value: object) -> float | None:
    if value is None or value == "":
        return None
    try:
        if isinstance(value, bool):
            raise ValueError("boolean temperature")
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        raise ModelProfileError("温度须留空或填写 0 至 2 的数值。") from None
    if not math.isfinite(number) or not 0 <= number <= 2:
        raise ModelProfileError("温度须留空或填写 0 至 2 的数值。")
    return number


# LLM: 模型引用不持有第二份 secret；decision 只走独立决策协议，不能进入生成适配器；同步用途隔离测试。
#   目录读取也经本函数重校验，未登记的字段会被丢弃；可选用途标签、输入模态和思考控制方式在此登记，决策模型都不接受。
# LLM: v6 容量 null 表示未声明，正整数保留真实小窗口；能力开关归当前档案，非法声明不静默丢弃。
# 函数用途: 检查模型协议、用途、容量、采样与能力；型号允许透传，决策模型不接受无效的生成参数。
def validate_model(value: object) -> dict:
    if (not isinstance(value, dict) or not isinstance(value.get("model_backend"), str)
            or value["model_backend"] not in BACKENDS):
        raise ModelProfileError("请选择 OpenAI Chat、OpenAI Responses、Anthropic 或 TypeSafe 决策接口。")
    name = value.get("model_name")
    if not isinstance(name, str) or not name.strip() or len(name) > 4096 or any(ord(c) < 32 for c in name):
        raise ModelProfileError("模型名称不能为空或包含控制字符。")
    window = value.get("model_context_window_tokens")
    if window == "":
        window = None
    if window is not None and (isinstance(window, bool) or not str(window).isascii()
                               or not str(window).isdigit() or not 1 <= int(window) <= 2**31 - 1):
        raise ModelProfileError("上下文窗口须留空或填写 1 至 2147483647 之间的整数 tokens。")
    capability = value.get("capability", "agentic")
    if not isinstance(capability, str) or capability not in CAPABILITIES or type(value.get("enabled", True)) is not bool:
        raise ModelProfileError("模型用途或启用状态不合法。")
    if (capability == "decision") != (value["model_backend"] == "typesafe_decision"):
        raise ModelProfileError("TypeSafe 决策接口必须配合 Decision 用途，不能用于聊天生成。")
    if value["model_backend"] == "echo" and capability != "agentic":
        raise ModelProfileError("Echo 离线模型只能用于 Agentic。")
    if capability == "decision" and any(value.get(key) not in (None, "") for key in ("temperature", "top_p", "model_queue_wait_seconds")):
        raise ModelProfileError("决策模型不使用温度、top_p 或生成排队预算；等待时间由决策设置控制。")
    # 可选扁平列表字段紧挨用途放：用途标签在此；将来的 input_modalities 按同一格式并列放这里。
    result = {"provider_id": validate_provider_id(value.get("provider_id")), "model_name": name.strip(),
            "model_backend": value["model_backend"], "model_context_window_tokens": None if window is None else int(window),
            "capability": capability, "enabled": value.get("enabled", True), **_usage_tags_field(value, capability),
            **_input_modalities_field(value, capability), **_reasoning_control_field(value, capability),
            **_reasoning_levels_field(value, capability), **_thinking_requirement_field(value, capability), **_reasoning_update_items_field(value, capability),
            **_structured_output_field(value, capability)}
    temperature = parse_temperature(value.get("temperature"))
    if temperature is not None:
        result["temperature"] = str(temperature)
    try:
        top_p = validate_top_p(value.get("top_p"))
    except ValueError as exc:
        raise ModelProfileError(str(exc)) from exc
    if top_p is not None:
        result["top_p"] = top_p
    queue = value.get("model_queue_wait_seconds")
    if queue not in (None, ""):
        try:
            seconds = float(queue)
        except (TypeError, ValueError):
            raise ModelProfileError("排队预算须为 0 至 86400 秒。") from None
        if isinstance(queue, bool) or not math.isfinite(seconds) or not 0 <= seconds <= 86400:
            raise ModelProfileError("排队预算须为 0 至 86400 秒。")
        result["model_queue_wait_seconds"] = seconds
    return result


# LLM: 思考控制方式只在显式声明且不是 auto 时写键（缺省即 auto，旧记录逐字节不变）；取值与
#   backends/reasoning_control.REASONING_CONTROLS 一致；决策模型不接受，与它不接受生成采样字段同一口径。
#   chat_template 只在 OpenAI 兼容 Chat 接口上存在，声明在其它协议上会被拒绝而不是静默无效（同结构化输出 json_object）。
# 函数用途: 为模型记录生成可选的思考控制方式字段，供 validate_model 合并。
def _reasoning_control_field(value: dict, capability: str) -> dict:
    raw = value.get("reasoning_control")
    if raw in (None, ""):
        return {}
    control = normalize_reasoning_control(raw)
    if not control:
        raise ModelProfileError("思考控制只接受 auto、effort、budget、chat_template 或 none。")
    if control != "auto" and capability == "decision":
        raise ModelProfileError("决策模型不使用思考控制，由决策设置管理。")
    if control == "chat_template" and protocol_for_backend(value.get("model_backend")) != "openai":
        raise ModelProfileError("聊天模板开关（chat_template）只适用于 OpenAI 兼容 Chat 接口。")
    return {} if control == "auto" else {"reasoning_control": control}


# LLM: 结构化输出方式只在显式声明且不是 auto 时写键（旧记录逐字节不变）；取值与
#   backends/structured_output_mode.STRUCTURED_OUTPUT_MODES 一致；json_object 只适用于 OpenAI 兼容接口，声明在其它协议上
#   会被拒绝而不是静默无效；决策模型不接受。
# 函数用途: 为模型记录生成可选的结构化输出方式字段，供 validate_model 合并。
def _structured_output_field(value: dict, capability: str) -> dict:
    raw = value.get("structured_output")
    if raw in (None, ""):
        return {}
    mode = normalize_structured_output(raw)
    if not mode:
        raise ModelProfileError("结构化输出只接受 auto、native 或 json_object。")
    if mode != "auto" and capability == "decision":
        raise ModelProfileError("决策模型不使用结构化输出设置，由决策设置管理。")
    if mode == "json_object" and value.get("model_backend") not in JSON_OBJECT_BACKENDS:
        raise ModelProfileError("JSON 对象方式只适用于 OpenAI 兼容接口。")
    return {} if mode == "auto" else {"structured_output": mode}


# LLM: 缺省 auto 不增加持久重复值，解析时总显式冻结；bool 或未知值不得被吞成默认。
# 函数用途: 保存只属于当前生成模型的推理更新条目能力开关。
def _reasoning_update_items_field(value: dict, capability: str) -> dict:
    raw = value.get("reasoning_update_items")
    if raw is None or raw == "":
        return {}
    if not isinstance(raw, str) or raw not in {"auto", "on", "off"}:
        raise ModelProfileError("推理更新条目只接受 auto、on 或 off。")
    if capability == "decision" and raw != "auto":
        raise ModelProfileError("决策模型不使用生成侧推理更新条目开关。")
    return {} if raw == "auto" else {"reasoning_update_items": raw}


# LLM: 只在填写了标签时返回字段，缺省不写键；决策模型不接受标签，与它不接受生成采样字段同一口径。
# 函数用途: 为模型记录生成可选的用途标签字段，供 validate_model 合并。
def _usage_tags_field(value: dict, capability: str) -> dict:
    tags = validate_usage_tags(value.get("usage_tags"))
    if tags and capability == "decision":
        raise ModelProfileError("用途标签只用于对话/工具或向量模型，决策模型不填写。")
    return {"usage_tags": tags} if tags else {}


# LLM: 用途标签是用户显式填写的开放小写标识符（如 long_document、vision、low_cost），只作决策模型比较候选时的语义材料，
#   不是能力、容量或授权证明，宿主不据此路由；不维护封闭枚举，未知标签照存。缺省或空返回空列表，调用方不写键。
#   不进 resolved_model：它的结果会整体覆盖 AgentConfig，而运行时没有标签的消费者；决策材料从公开目录行读取。
# 函数用途: 把列表或逗号分隔的文本规范成去重排序的标识符列表，格式不对明确拒绝。
def validate_usage_tags(value: object) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        items = [item for item in re.split(r"[,，\s]+", value) if item]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = [item.strip() for item in value if item.strip()]
    else:
        raise ModelProfileError("用途标签请填写逗号分隔的小写英文标识，例如 long_document, low_cost。")
    tags = sorted(set(items))
    if len(tags) > _MAX_USAGE_TAG_COUNT or any(not _USAGE_TAG.fullmatch(tag) for tag in tags):
        raise ModelProfileError(f"用途标签最多 {_MAX_USAGE_TAG_COUNT} 个，每个以小写英文字母开头，只含小写字母、数字或下划线，长度不超过 40。")
    return tags


# 输入模态是开放的小写标识符列表（text/image/video 是压缩策略认识的值，其它照存不判定）；缺省表示未知。
_INPUT_MODALITY = re.compile(r"[a-z][a-z0-9_]{0,39}")
# 模型输入模态最多 8 种：防滥填撑大决策材料。
_MAX_INPUT_MODALITY_COUNT = 8
# 模型推理档位最多 12 档：防滥填无效档位。
_MAX_REASONING_LEVEL_COUNT = 12


# LLM: 只在填写时返回字段，缺省不写键（未知，由结构化视觉探针判定）；决策模型不接受，与采样字段和用途标签同一口径。
# 函数用途: 为模型记录生成可选的输入模态字段，供 validate_model 合并。
def _input_modalities_field(value: dict, capability: str) -> dict:
    modalities = validate_input_modalities(value.get("input_modalities"))
    if modalities and capability == "decision":
        raise ModelProfileError("输入模态只用于对话/工具或向量模型，决策模型不填写。")
    return {"input_modalities": modalities} if modalities else {}


# LLM: 用户显式声明的模型输入模态是"能否随图摘要"的结构化事实来源之一，不由模型名或模型自述推断；开放世界：
#   只校验格式，解析方只处理认识的值（image/video/text），不认识的保留。缺省或空返回空列表，调用方不写键。
#   经 resolved_model 以 model_input_modalities 进入 AgentConfig，压缩策略在运行时读取。
# 函数用途: 把列表或逗号分隔文本规范成去重排序的小写标识符列表，格式不对明确拒绝。
def validate_input_modalities(value: object) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        items = [item for item in re.split(r"[,，\s]+", value) if item]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = [item.strip() for item in value if item.strip()]
    else:
        raise ModelProfileError("输入模态请填写逗号分隔的小写英文标识，例如 text, image。")
    modalities = sorted(set(items))
    if len(modalities) > _MAX_INPUT_MODALITY_COUNT or any(not _INPUT_MODALITY.fullmatch(item) for item in modalities):
        raise ModelProfileError(f"输入模态最多 {_MAX_INPUT_MODALITY_COUNT} 个，每个以小写英文字母开头，只含小写字母、数字或下划线，长度不超过 40。")
    return modalities


# LLM: 服务商声明的思考档位（如 ChatGPT 订阅目录的 supported_reasoning_levels），只用于 Responses 请求把用户档位
#   对应到服务商真实支持的取值；开放世界，只校验格式、保留原顺序、去重，不按模型名推断。缺省不写键（=未声明，
#   只发通用 low/medium/high）；决策模型不接受。经 resolved_model 以 model_reasoning_levels 进入 AgentConfig。
# 函数用途: 把列表或逗号分隔文本规范成小写标识符列表，格式不对明确拒绝。
def validate_reasoning_levels(value: object) -> list[str]:
    if value in (None, "", []):
        return []
    if isinstance(value, str):
        items = [item for item in re.split(r"[,，\s]+", value) if item]
    elif isinstance(value, list) and all(isinstance(item, str) for item in value):
        items = [item.strip() for item in value if item.strip()]
    else:
        raise ModelProfileError("思考档位请填写逗号分隔的小写英文标识，例如 low, medium, high。")
    levels = list(dict.fromkeys(items))
    if len(levels) > _MAX_REASONING_LEVEL_COUNT or any(not _INPUT_MODALITY.fullmatch(item) for item in levels):
        raise ModelProfileError(f"思考档位最多 {_MAX_REASONING_LEVEL_COUNT} 个，每个以小写英文字母开头，只含小写字母、数字或下划线。")
    return levels


# LLM: 只在填写时返回字段（缺省不写键，旧记录逐字节不变）；决策模型不接受，与思考控制同一口径。
# 函数用途: 为模型记录生成可选的思考档位字段，供 validate_model 合并。
def _reasoning_levels_field(value: dict, capability: str) -> dict:
    levels = validate_reasoning_levels(value.get("reasoning_levels"))
    if levels and capability == "decision":
        raise ModelProfileError("决策模型不使用思考档位，由决策设置管理。")
    return {"reasoning_levels": levels} if levels else {}


# LLM: 扁平输入立即变成 provider 引用；用途必须保留，不能在快捷新增中把 decision 降为 agentic。
#   快捷新增白名单含可选 usage_tags、input_modalities、reasoning_control（只决定智能程度档位怎样发送）与
#   structured_output（只决定后台结构化调用用哪种输出格式）。
# LLM: v6 快捷新增同样经过唯一能力校验，推理更新条目不能在 provider/model 拆分时丢失。
# 函数用途: 校验快捷新增的完整连接信息及用途；秘密仍只保存到服务商，非生成字段不传入 AgentConfig。
def validate_model_profile(value: object) -> dict:
    if not isinstance(value, dict):
        raise ModelProfileError("模型配置须为对象。")
    model = validate_model({**value, "provider_id": "validation"})
    provider = validate_provider({"display_name": model["model_name"], "capabilities": [model["capability"]], **value,
        "custom_headers": value.get("model_custom_headers", {}), "session_header": value.get("model_session_header", "")})
    if not provider["api_key"] and not provider.get("api_key_ref") and provider.get("transport") != "offline":
        raise ModelProfileError("模型名称、地址和密钥不能为空。")
    row = {key: model[key] for key in ("model_name", "model_backend", "model_context_window_tokens", "temperature", "top_p", "model_queue_wait_seconds", "capability", "enabled", "usage_tags", "input_modalities", "reasoning_control", "reasoning_levels", "thinking_requirement", "reasoning_update_items", "structured_output") if key in model}
    row.update(api_base=provider["api_base"], api_key=provider["api_key"])
    if provider.get("api_key_ref"):
        row["api_key_ref"] = provider["api_key_ref"]
    if provider.get("transport") == "offline":
        row["transport"] = "offline"
    if provider["custom_headers"]:
        row["model_custom_headers"] = provider["custom_headers"]
    if provider["session_header"]:
        row["model_session_header"] = provider["session_header"]
    return row


# LLM: 迁移保持 selected/profile UUID、密钥和传输头，不写源文件；同步 v1 完整连接回归。
# 函数用途: 将旧版逐模型连接转换为一对一服务商，保留采样、身份头与已有子代理模型引用。
def migrate_v1(data: dict) -> dict:
    migrated = {**data, "schema": "owner_model_profiles.v3", "providers": {}, "profiles": {}}
    for profile_id, value in data["profiles"].items():
        if value.get("capability") == "decision" or value.get("model_backend") == "typesafe_decision":
            raise ModelProfileError("旧模型目录不能包含决策模型，请使用当前配置入口新增。")
        row = validate_model_profile(value)
        provider_id = "provider-" + profile_id
        migrated["providers"][provider_id] = validate_provider({**row, "display_name": row["model_name"],
            "capabilities": [row["capability"]], "custom_headers": row.get("model_custom_headers", {}),
            "session_header": row.get("model_session_header", "")})
        migrated["profiles"][profile_id] = validate_model({**row, "provider_id": provider_id})
    return migrate_v3(migrated)


# LLM: v2 只拥有 agentic/embedding 用途；迁移只改内存版本，拒绝把未来协议伪装成旧配置。
# 函数用途: 显式升级原模型目录，不改编号、凭据、选择或源文件；下一次修改才写入当前版本。
def migrate_v2(data: dict) -> dict:
    for row in data["profiles"].values():
        if row.get("capability", "agentic") == "decision" or row.get("model_backend") == "typesafe_decision":
            raise ModelProfileError("旧模型目录不能包含决策模型，请使用当前配置入口新增。")
    if any("decision" in row.get("capabilities", []) for row in data["providers"].values()):
        raise ModelProfileError("旧服务商目录不能包含决策用途。")
    return migrate_v3({**data, "schema": "owner_model_profiles.v3"})


# LLM: v3 没有决策覆盖；迁移串到 v4 的显式代次迁移，不允许夹带未来字段后被静默清除。
# 函数用途: 只在内存新增空决策覆盖和未知目录代次，下一次原事务保存才写当前版本。
def migrate_v3(data: dict) -> dict:
    from .decision_settings_schema import empty_decision_settings

    if "decision_settings" in data:
        raise ModelProfileError("旧模型目录不能包含新版本决策覆盖。")
    return migrate_v4({**data, "schema": "owner_model_profiles.v4", "decision_settings": empty_decision_settings()})


# LLM: 旧目录没有持久代次，不能由读取生成历史证明；拒绝旧 schema 夹带未来版本字段。
# 函数用途: 将 v4 在内存归一成未知版本，原保存或已启用准备才初始化随机代次。
def migrate_v4(data: dict) -> dict:
    if "catalog_generation" in data:
        raise ModelProfileError("旧模型目录不能包含新版本目录代次。")
    return {**data, "schema": SCHEMA, "catalog_generation": None}


# LLM: v5 只在内存提升版本，保留选择、记录、凭据和真实代次，不隐式落盘。
# 函数用途: 让原模型目录的只读升级沿同一持久权威进入 v6。
def migrate_v5(data: dict) -> dict:
    validate_catalog_generation(data["catalog_generation"])
    return {**data, "schema": SCHEMA}


# LLM: 唯一解析点校验调用方所需用途，即使跳过启用检查也不能混用；失效原因结构化，OAuth 只返回绑定引用。
#   声明了 input_modalities 时以 model_input_modalities 进入 AgentConfig（压缩策略消费）；思考控制方式总以
#   model_reasoning_control 进入、结构化输出方式总以 model_structured_output 进入（未声明均为 auto）；用途标签仍不进运行时。
# LLM: 缺省采样、模态、队列和推理能力显式给空值；环境只在内存展开并承运擦洗名，不从旧部署继承。
# 函数用途: 获得完整独立的指定用途连接快照；决策消费者须显式请求 decision，不发网络请求。
def resolved_model(data: dict, profile_id: str, *, require_enabled: bool = True, capability: str = "agentic") -> dict:
    from .model_credentials import provider_api_key, provider_environment_name
    from .model_oauth_schema import has_credential, oauth_binding

    model = data["profiles"][profile_id]
    provider = data["providers"][model["provider_id"]]
    if capability not in CAPABILITIES or model["capability"] != capability or capability not in provider["capabilities"]:
        raise ModelProfileError("模型及服务商用途与本次请求不一致。", reason="capability_mismatch")
    if require_enabled and not model["enabled"]:
        raise ModelProfileError("这个模型未启用。", reason="profile_disabled")
    if require_enabled and not provider["enabled"]:
        raise ModelProfileError("这个服务商未启用。", reason="provider_disabled")
    offline = provider.get("transport") == "offline"
    if offline != (model["model_backend"] == "echo"):
        raise ModelProfileError("离线模型与服务商传输类型不一致。", reason="capability_mismatch")
    if require_enabled and not offline and not has_credential(provider):
        raise ModelProfileError("这个服务商缺少密钥或尚未登录。", reason="credential_missing")
    result = {**{key: model[key] for key in ("model_name", "model_backend", "model_context_window_tokens", "temperature", "top_p", "model_queue_wait_seconds") if key in model},
            "api_base": provider["api_base"], "api_key": provider_api_key(provider),
             "api_key_env": provider_environment_name(provider.get("api_key_ref")),
            "model_custom_headers": dict(provider["custom_headers"]), "model_session_header": provider["session_header"],
            # 未声明即 auto，不继承部署配置里为其它模型写的控制方式；思考档位同理，未声明即空（只发通用档位）。
            "model_reasoning_control": model.get("reasoning_control") or "auto",
            "model_reasoning_levels": list(model.get("reasoning_levels") or []),
            "model_thinking_requirement": model.get("thinking_requirement") or "auto",
            "model_reasoning_update_items": model.get("reasoning_update_items") or "auto",
            "temperature": model.get("temperature"), "top_p": model.get("top_p"),
            "model_queue_wait_seconds": model.get("model_queue_wait_seconds"),
            "model_input_modalities": list(model.get("input_modalities") or []),
            "model_structured_output": model.get("structured_output") or "auto"}
    auth = provider.get("auth")
    if auth:
        if auth["mode"] == "chatgpt" and model["model_backend"] != "openai_responses":
            raise ModelProfileError("ChatGPT 订阅登录需要 OpenAI Responses 接口。")
        result["model_auth_ref"] = {"provider_id": model["provider_id"], "mode": auth["mode"],
                                   "generation": auth.get("generation", ""), "binding": oauth_binding(provider)}
    else:
        result["model_auth_ref"] = {}
    return result


def _thinking_requirement_field(value: dict, capability: str) -> dict:
    from ..backends.model_request_capabilities import normalize_thinking_requirement

    requirement = normalize_thinking_requirement(value.get('thinking_requirement'))
    if not requirement:
        raise ModelProfileError('思考能力只接受auto、optional或required_adaptive。')
    if requirement != 'auto' and capability != 'agentic':
        raise ModelProfileError('只有生成模型接受思考能力声明。')
    return {} if requirement == 'auto' else {'thinking_requirement': requirement}
