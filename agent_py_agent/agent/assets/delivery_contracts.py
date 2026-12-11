# LLM: 投递错误与协议值是公开服务、工具及命令共同合同；身份必须由可信调用方绑定，不从资产正文授权。
# 模块用途: 定义跨用户投递协议版本、配额及不携带秘密的结构化错误。
from __future__ import annotations

from dataclasses import dataclass, fields

ENVELOPE_SCHEMA = 'asset_delivery_envelope.v1'
RECEIPT_SCHEMA = 'asset_delivery_receipt.v1'
BLOCKLIST_SCHEMA = 'asset_delivery_blocklist.v1'
# 单个接收方收件箱允许暂存的最大待处理投递包数量上限。
MAX_PENDING_DELIVERY_COUNT = 50
# 单次跨用户资产投递包裹允许的最大总字节数（10 MiB）。
MAX_BUNDLE_BYTES = 10 * 1024 * 1024


# LLM: 按原六个可选参数的顺序/默认值冻结，重复及未知参数拒绝；这不是管理员身份授权来源。
# 类用途: 将发送宽参数归并为值对象，保持原位置及命名调用的行为合同。
@dataclass(frozen=True)
class DeliverySendOptions:
    note: str = ''
    include_dependencies: bool = True
    allow_secret_placeholder_replace: bool = False
    auto_accept: bool = False
    auto_enable: bool = False
    sender_role: str = 'user'

    # LLM: 纯参数绑定，不读写目录或根据角色文本授予权限。
    # 函数用途: 验证旧尾随位置参数及命名选项并构造发送值对象。
    @classmethod
    def from_call(cls, positional, options):
        names = [field.name for field in fields(cls)]
        if len(positional) > len(names) or set(options) - set(names):
            raise TypeError('未知或过多的发送参数')
        values = dict(zip(names, positional, strict=False))
        if values.keys() & options.keys():
            raise TypeError('发送参数重复赋值')
        return cls(**values, **options)

    # LLM: 汇合显式命名参数与可选options字典/序列，不隐式放宽管理员预置与布尔校验。
    # 函数用途: 为send_bundle显式参数签名构造冻结发送选项。
    @classmethod
    def resolve(cls, note='', *, include_dependencies=True, allow_secret_placeholder_replace=False,
                auto_accept=False, auto_enable=False, sender_role='user', options=None):
        call_opts = {'note': note, 'include_dependencies': include_dependencies,
                     'allow_secret_placeholder_replace': allow_secret_placeholder_replace,
                     'auto_accept': auto_accept, 'auto_enable': auto_enable, 'sender_role': sender_role}
        if options is not None:
            call_opts.update(options if isinstance(options, dict) else cls.from_call(options, {}).__dict__)
        return cls.from_call((), call_opts)


# LLM: error_code及details是唯一机器读口；调用方只传已脱敏说明或安全ID，不得放入原始文件、令牌或异常正文。
# 类用途: 给投递和运行禁用门提供可统一转换成工具回执的错误。
class AssetDeliveryError(ValueError):
    # LLM: 不读写文件、不根据文案分类；缺依赖诊断同时保留属性及details，工具必须完整传递安全字段。
    # 函数用途: 保存机器错误码和结构化诊断，避免缺依赖引用在跨层转换时丢失。
    def __init__(
        self,
        error_code: str,
        message: str = '资产操作未完成',
        *,
        missing_refs: object = None,
        redacted_matches: object = None,
        asset_kind: str | None = None,
        asset_id: str | None = None,
        options: dict | None = None,
    ):
        self.error_code = error_code
        self.details = dict(options or {})
        for key, val in (
            ('missing_refs', missing_refs),
            ('redacted_matches', redacted_matches),
            ('asset_kind', asset_kind),
            ('asset_id', asset_id),
        ):
            if val is not None:
                self.details[key] = list(val) if key == 'missing_refs' else val
        if 'missing_refs' in self.details:
            self.missing_refs = self.details['missing_refs'] = list(self.details['missing_refs'])
        super().__init__(message)

    # LLM: 仅返回显式错误字段，不包含异常链或调用栈中的秘密。
    # 函数用途: 生成服务调用方可直接使用的失败JSON。
    def to_dict(self):
        return {'ok': False, 'error_code': self.error_code, 'message': str(self), **self.details}


# LLM: 仅表示Owner明确关闭的资产，不允许执行器将其降成可跳过、可分析兜底的脚本故障。
# 类用途: 统一工作流、脚本及Skill的真实运行禁用码。
class AssetDisabledError(AssetDeliveryError):
    # LLM: 只保存资产逻辑身份，不携带正文或宿主路径。
    # 函数用途: 构造接收后尚未开启资产的硬拒绝。
    def __init__(self, asset_kind: str, asset_id: str, *, scope_layer: str = 'owner'):
        if scope_layer == 'workspace':
            hint = f'项目脚本 {asset_id} 已停用。请本人在该项目中确认并启用，再读回项目脚本状态。'
        else:
            hint = (f'资产已停用（{asset_kind}，{asset_id}）。请把类型和 ID 告诉本人，确认是否启用。'
                    '本人同意后，核对本人名下同一资产的描述符 id，按现有审批调用 '
                    f'asset_delivery(action="toggle", asset_kind="{asset_kind}", asset_id=描述符中的 id, enabled=true)，'
                    '读回启用状态后再继续原任务。')
        super().__init__('ASSET_DISABLED_BY_OWNER', hint, asset_kind=asset_kind, asset_id=asset_id,
                         options={'next_action': hint, 'effect_outcome': 'not_started'})
