"""Feishu message-create receipt facts only; no credential, SDK or transport initialization."""

# 飞书原生消息去重窗；运输和只读取证用同一声明。
FEISHU_NATIVE_WINDOW_SECONDS = 3600.0
# 同一投递键只在首发后的 50 分钟内重发，比飞书的一小时早停十分钟，留给网络和时钟误差。
# measured: 飞书文档给出的去重窗是 3600 秒；负责人 2026-12-22 定下 50 分钟（3000 秒）为重发上限。
FEISHU_REPLAY_WINDOW_SECONDS = 3000.0
# 仅用于消息创建，不能把回复、卡片内容、鉴权或其它接口中的同号错误当作收件人拒绝。
# https://open.feishu.cn/document/uAjLw4CM/ukTMukTMukTM/reference/im-v1/message/create?lang=en-US
# 原四码、跨租户单聊、用户屏蔽机器人及下表的跨企业禁发 10010。单聊也可用 chat_id。230035 可能是租户策略。
_RECIPIENT_REJECTIONS = frozenset({230002, 230013, 230029, 230034, 230038, 230053, 10010})
# https://open.feishu.cn/document/server-docs/api-call-guide/generic-error-code
# 通用码只认对应路由：用户不存在、标识非法、不可见、离职或跨应用/租户。99992364 两义均指错误用户。
_USER_REJECTIONS = frozenset({
    10004, 11101, 11105, 11225, 11236, 20008, 20010, 20021, 20023, 40007, 40051, 41012, 42006,
    99991675, 99992351, 99992352, 99992353, 99992359, 99992360, 99992361, 99992363, 99992364, 99992381,
})
# 会话不存在、已解散、禁止发言、机器人不在群或会话租户不匹配。230018 与 232009 来自创建接口。
_CHAT_REJECTIONS = frozenset({
    10002, 10029, 10030, 10034, 11213, 11231, 11237, 11242, 12011, 40010, 230018, 232009, 99992355, 99992356,
})


def recipient_rejection(target: str, code: int | None) -> bool:
    return type(code) is int and (
        code in _RECIPIENT_REJECTIONS
        or target.startswith(('ou_', 'on_')) and code in _USER_REJECTIONS
        or target.startswith('oc_') and code in _CHAT_REJECTIONS
    )
