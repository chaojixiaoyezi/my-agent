# LLM: 私聊里粘贴的本人授权回调地址在会话锁、暂存与派发之前截下：带授权码的正文不进模型、会话、暂存队列或日志。
#   只处理私聊；交给 Gateway 同一回调路径完成（核验签名、原授权人与有效期），回复使用 Gateway 的固定文案。
# 模块用途: 识别并处理飞书私聊中的本人授权回调地址（浏览器打不开内网回调页时的兜底）。
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from .protocol import FeishuEventDisposition

logger = logging.getLogger(__name__)

# 只要出现 回调路径+查询串 就截下（可能带授权码）；地址必须完整才会提交给 Gateway。
_CALLBACK_URL = re.compile(r"https?://[^\s<>\"'()\[\]]+/feishu/oauth/callback\?[^\s<>\"'()\[\]]+", re.IGNORECASE)
_GATEWAY_REPLY_CODES = frozenset({"FEISHU_OAUTH_PASTE_INVALID", "FEISHU_OAUTH_PASTE_STATE_STALE",
                                  "FEISHU_OAUTH_PASTE_ACTOR_MISMATCH", "FEISHU_USER_AUTH_REQUIRED"})
_UNAVAILABLE_TEXT = "本机暂时无法处理授权地址，请稍后把同一地址再发一次；若已过去好几分钟，请重新点授权卡后再发新的地址。"
_MULTIPLE_TEXT = "一条消息里只能有一条授权地址；请只发送最近一次授权后浏览器地址栏里的完整地址。"


# 函数用途: 返回正文中不重复的回调地址；没有则为空列表。
def callback_urls(text: object) -> list[str]:
    if not isinstance(text, str) or "/feishu/oauth/callback?" not in text.casefold():
        return []
    return list(dict.fromkeys(_CALLBACK_URL.findall(text)))


# LLM: 群聊永不处理；Gateway 已明确答复（成功或拒绝）即受理本事件，回复发送失败只记日志，避免重投后重复兑换。
#   Gateway 不可达且回复也没发出时返回 retryable，让供应商重投；全程不记录正文或地址。
#   call_gateway 由适配器传入原 Gateway 回环调用（feishu_agent_panel._call_gateway_api），本模块不反向依赖适配器。
# 函数用途: 截下私聊中的授权回调地址并完成授权，返回运输回执；不是回调地址时返回 None 继续原流程。
def oauth_paste_disposition(adapter: Any, msg: Any, reply: Callable[[str], bool],
                            call_gateway: Callable[..., tuple[int, Any]]) -> FeishuEventDisposition | None:
    metadata = getattr(msg, "metadata", None) or {}
    if metadata.get("feishu_chat_type") != "p2p":
        return None
    urls = callback_urls(getattr(msg, "content", ""))
    if not urls:
        return None
    status, payload, error_code = 0, None, ""
    if len(urls) != 1:
        text, error_code = _MULTIPLE_TEXT, "FEISHU_OAUTH_PASTE_INVALID"
    else:
        status, payload = call_gateway(adapter, "/client/feishu-oauth-paste", {"callback_url": urls[0]},
                                       str(msg.user_id), "p2p", timeout=45)
        answered = isinstance(payload, dict) and isinstance(payload.get("message"), str) and (
            (status == 200 and payload.get("ok") is True) or payload.get("error_code") in _GATEWAY_REPLY_CODES)
        if answered:
            text, error_code = payload["message"], "" if status == 200 else str(payload.get("error_code") or "")
        else:
            text, error_code = _UNAVAILABLE_TEXT, "GATEWAY_UNAVAILABLE"
    try:
        sent = bool(reply(text))
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("本人授权地址回复发送异常 error_type=%s", type(exc).__name__)
        sent = False
    logger.info("feishu_oauth_paste %s", json.dumps({"gateway_status": status, "error_code": error_code,
                                                     "reply_sent": sent}, separators=(",", ":")))
    if not sent and error_code == "GATEWAY_UNAVAILABLE":
        return FeishuEventDisposition("retryable", "FEISHU_OAUTH_PASTE_UNAVAILABLE", "not_started")
    return FeishuEventDisposition("accepted", "FEISHU_OAUTH_PASTE_HANDLED")
