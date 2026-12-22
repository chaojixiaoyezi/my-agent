"""通知目标的公开形状和严重程度顺序，供门户声明与调度校验共用。"""

SEVERITY_RANK = {"debug": 0, "info": 1, "informational": 1, "normal": 1, "notice": 2, "low": 2,
    "warn": 3, "warning": 3, "medium": 3, "error": 4, "high": 4, "critical": 5, "fatal": 5, "urgent": 6, "emergency": 6}

# 加急和另行通知在工具里写进 delivery，落盘时放在它旁边的 delivery_extras：旧版本的 delivery 拒绝未知字段，会把整个监控判坏。
DELIVERY_EXTRA_FIELDS = ("urgent", "urgent_on_failure", "notify")

_URGENT_SCHEMA = {"type": "array", "maxItems": 3, "items": {"type": "string", "enum": ["app", "sms", "phone"]},
    "description": "加急：app 应用内、sms 短信、phone 电话；[] 表示不加急。"}

DELIVERY_SCHEMA = {"type": "object", "properties": {
    "mode": {"type": "string", "enum": ["origin", "local", "none", "bound", "multi", "primary_only", "dual_deliver", "fallback_on_failure", "severity_routed"],
             "description": "origin 跟随同通道/new；local/none 仅内部留档；bound/multi只向delivery_targets返回的已认证绑定投递。"},
    "targets": {"type": "array", "maxItems": 16, "items": {"type": "object", "properties": {
        "target_kind": {"enum": ["origin", "local", "channel_binding"]}, "binding_id": {"type": "string"},
        "channel": {"type": "string"}, "chat_id": {"type": "string"}, "account_id": {"type": "string"},
        "severities": {"type": "array", "minItems": 1, "maxItems": 16, "items": {"type": "string"}},
        "min_severity": {"type": "string", "enum": sorted(SEVERITY_RANK)}},
        "required": ["target_kind"], "additionalProperties": False}},
    "include_origin": {"type": "boolean"},
    "follow_latest_channel_session": {"type": "boolean", "default": True},
    "reply_policy": {"type": "string", "enum": ["always", "explicit"],
                     "description": "缺省always保留逐轮回执；origin+explicit使用受管完成协议，只有明确公开意图才通知，无对外事项可内部成功。"},
    # 读到的通知设置带着这三项，页面改完原样写回要能通过；不写表示不变。
    "urgent": _URGENT_SCHEMA,
    "urgent_on_failure": {"type": "boolean", "description": "监控自己失败的提醒也加急，默认不加急。"},
    "notify": {"type": ["object", "null"], "properties": {
        "people": {"type": "array", "maxItems": 16, "items": {"type": "string"},
                   "description": "姓名、手机号、邮箱，或读到的称呼；[] 表示不再通知别人。"},
        "urgent": _URGENT_SCHEMA}, "additionalProperties": False,
        "description": "同一条通知另用通知机器人发给这些人。"}},
    "required": ["mode"], "additionalProperties": False}
