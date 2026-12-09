# LLM: 私聊里粘贴的本人授权回调地址在会话锁、暂存与派发之前截下：带授权码的正文不进模型、会话、暂存队列或日志。
#   私聊交给 Gateway 同一回调路径完成（核验签名、原授权人与有效期），回复使用 Gateway 的固定文案；
#   群聊里贴出的地址同样截下（也不进群观察记录），但不兑换授权码，只回复请改在与机器人的私聊里发送。
# 模块用途: 识别并处理飞书私聊中的本人授权回调地址（浏览器打不开内网回调页时的兜底）；群聊里的同类地址截下并提示改到私聊。
from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from typing import Any

from .protocol import FeishuEventDisposition

logger = logging.getLogger(__name__)

# 只要出现 回调路径+查询串 就截下（可能带授权码）；地址必须完整才会提交给 Gateway。主机部分允许 IPv6 方括号；
#   查询串只取 ASCII 地址字符（code/state 都是 ASCII），遇到中文或全角标点即止，末尾英文标点不算地址。
_MARKER = "/feishu/oauth/callback?"
_CALLBACK_URL = re.compile(r"https?://[^\s<>\"'()/]+/feishu/oauth/callback\?[A-Za-z0-9\-._~%!$&*+,;=:@/?#]+",
                           re.IGNORECASE)
_TRAILING_PUNCTUATION = ".,;:!?"
_GATEWAY_REPLY_CODES = frozenset({"FEISHU_OAUTH_PASTE_INVALID", "FEISHU_OAUTH_PASTE_STATE_STALE",
                                  "FEISHU_OAUTH_PASTE_ACTOR_MISMATCH", "FEISHU_USER_AUTH_REQUIRED"})
_UNAVAILABLE_TEXT = "本机暂时无法处理授权地址，请稍后把同一地址再发一次；若已过去好几分钟，请重新点授权卡后再发新的地址。"
_INCOMPLETE_TEXT = "授权地址不完整：请复制浏览器地址栏里的完整地址（以 http:// 或 https:// 开头，包含 code= 和 state=）后单独发送。"
_MULTIPLE_TEXT = "一条消息里只能有一条授权地址；请只发送最近一次授权后浏览器地址栏里的完整地址。"
_GROUP_TEXT = ("授权地址只能在与机器人的私聊里发送，这条群消息没有处理，授权码也没有使用。"
               "请撤回这条群消息，再把同一地址私聊发给机器人（或在私聊里重新点授权卡）。")


# 函数用途: 返回正文中不重复的回调地址；没有则为空列表。
def callback_urls(text: object) -> list[str]:
    if not isinstance(text, str) or _MARKER not in text.casefold():
        return []
    return list(dict.fromkeys(url.rstrip(_TRAILING_PUNCTUATION) for url in _CALLBACK_URL.findall(text)))


# LLM: 群聊消息里出现回调路径就截下：不交给模型、不写群观察或会话，也不调用 Gateway（授权码不被使用）；
#   回复只说改到私聊发送，不回显地址。回复失败也受理本事件：重投只会重复回复，截下才是要紧的。
# 函数用途: 截下群聊里贴出的授权回调地址并提示改在私聊发送，返回运输回执；不是回调地址时返回 None。
def group_paste_disposition(msg: Any, reply: Callable[[str], bool]) -> FeishuEventDisposition | None:
    content = getattr(msg, "content", "") if msg is not None else ""
    if not isinstance(content, str) or _MARKER not in content.casefold():
        return None
    try:
        sent = bool(reply(_GROUP_TEXT))
    except (OSError, RuntimeError, ValueError, TypeError) as exc:
        logger.warning("群聊授权地址提示发送异常 error_type=%s", type(exc).__name__)
        sent = False
    logger.info("feishu_oauth_paste %s", json.dumps({"chat_type": "group", "error_code": "FEISHU_OAUTH_PASTE_INVALID",
                                                     "reply_sent": sent}, separators=(",", ":")))
    return FeishuEventDisposition("accepted", "FEISHU_OAUTH_PASTE_GROUP_REFUSED")


# LLM: 群聊由 group_paste_disposition 处理；Gateway 已明确答复（成功或拒绝）即受理本事件，回复发送失败只记日志，避免重投后重复兑换。
#   Gateway 不可达且回复也没发出时返回 retryable，让供应商重投；全程不记录正文或地址。
#   call_gateway 由适配器传入原 Gateway 回环调用（feishu_agent_panel._call_gateway_api），本模块不反向依赖适配器。
# 函数用途: 截下私聊中的授权回调地址并完成授权，返回运输回执；不是回调地址时返回 None 继续原流程。
def oauth_paste_disposition(adapter: Any, msg: Any, reply: Callable[[str], bool],
                            call_gateway: Callable[..., tuple[int, Any]]) -> FeishuEventDisposition | None:
    metadata = getattr(msg, "metadata", None) or {}
    if metadata.get("feishu_chat_type") != "p2p":
        return None
    content = getattr(msg, "content", "")
    if not isinstance(content, str) or _MARKER not in content.casefold():
        return None
    # 出现回调路径就可能带授权码：认不出完整地址也截下并提示，不交给模型。
    urls = callback_urls(content)
    status, payload, error_code = 0, None, ""
    if not urls:
        text, error_code = _INCOMPLETE_TEXT, "FEISHU_OAUTH_PASTE_INVALID"
    elif len(urls) != 1:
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
