# LLM: 浏览器回调无宿主凭据但必须先验证MAC/state，再交换token并验证真实本人open_id；不记录query或正文。
#   私聊粘贴回调地址走同一核验与兑换路径，另要求适配器凭据、私聊和发送者就是原授权人；授权码不进模型、会话或日志。
# 模块用途: 处理准确部署路径的飞书本人登录回调（浏览器或私聊粘贴），恢复原输入任务。
from __future__ import annotations

import base64
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from ..user_space.feishu_oauth import (
    OAUTH_CALLBACK_PATH,
    FeishuOAuthError,
    _assert_actor,
    complete_oauth,
)
from ..user_space.interaction_refs import verify_interaction_reference
from ..user_space.owner_resolver import OwnerIdentity
from .request_worker import _resolve_request_agent_for_owner

_SAVED_MESSAGE = "本人授权已安全保存，原任务将恢复。"
_FAILED_MESSAGE = "授权未保存；请在私人助手会话重新发起本人授权。"
_STALE_MESSAGE = ("这条授权地址已过期、已被新的授权卡替换，或不是这个机器人发出的，未处理。"
                  "请回到私聊点最新授权卡上的「授权我的飞书账号」，授权后把新的地址栏地址发给我。")


# LLM: 未验证payload只提供MAC核对actor，不能初始化owner或发HTTP；完整验签先于所有副作用。
# 函数用途: 从浏览器state核验原本人授权请求。
def oauth_callback_payload(base_agent, state):
    if not isinstance(state, str) or len(state) > 8192:
        raise ValueError("授权引用无效")
    prefix, encoded, _ = state.split(".")
    if prefix != "ir1":
        raise ValueError("授权引用无效")
    raw = base64.b64decode(encoded + "=" * (-len(encoded) % 4), altchars=b"-_", validate=True)
    hint = json.loads(raw)
    actor = hint.get("actor_id") if isinstance(hint, dict) else None
    if not isinstance(actor, str) or not actor:
        raise ValueError("授权身份无效")
    payload = verify_interaction_reference(Path(base_agent.home_paths.root), state, channel="feishu", actor_id=actor)
    if payload.get("kind") != "feishu_oauth":
        raise ValueError("授权引用类型无效")
    return payload


# LLM: 回调地址只认固定路径与恰好一组 state/code；浏览器请求目标和粘贴的完整地址共用这一条解析。
# 函数用途: 取出 state 与授权码，形状不对时抛 ValueError，不回显内容。
def callback_state_and_code(target: str) -> tuple[str, str]:
    if not isinstance(target, str) or len(target) > 16384:
        raise ValueError("回调地址无效")
    parts = urlsplit(target)
    if parts.path != OAUTH_CALLBACK_PATH:
        raise ValueError("回调路径无效")
    values = parse_qs(parts.query, keep_blank_values=True)
    if set(values) != {"state", "code"} or any(len(v) != 1 for v in values.values()):
        raise ValueError("回调参数无效")
    state, code = values["state"][0], values["code"][0]
    if not code or len(code) > 8192:
        raise ValueError("授权码无效")
    return state, code


# LLM: 签名中的 owner/actor 仍需当前绑定复核；群 owner 永远不能保存本人授权。
# 函数用途: 在原 owner 的 Agent 上完成兑换并恢复原任务。
def _complete_verified(server, payload, state, code):
    owner = OwnerIdentity(**payload["owner"])
    if owner.owner_kind == "group":
        raise ValueError("群不能保存本人授权")
    agent = _resolve_request_agent_for_owner(server.agent, owner)
    _assert_actor(agent, payload["actor_id"])
    return complete_oauth(agent, payload, state, code)


# LLM: callback精确匹配固定路径，参数只消费state/code；供应商错误和授权材料不进入错误日志。
# 函数用途: 验证签名与当前本人/管理员绑定后交给原 OAuth 状态机，浏览器只获固定回执，不泄露 token 或供应商正文。
def handle_feishu_oauth_callback(handler, server):
    try:
        if server is None or server.agent is None:
            raise ValueError("服务不可用")
        state, code = callback_state_and_code(handler.path)
        payload = oauth_callback_payload(server.agent, state)
        result = _complete_verified(server, payload, state, code)
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        handler._send_json(403, {"ok": False, "error_code": "FEISHU_USER_AUTH_REQUIRED", "message": _FAILED_MESSAGE})
        return
    handler._send_json(200, {**result, "message": _SAVED_MESSAGE})


# LLM: 只接受适配器凭据+私聊+已认证发送者；发送者必须就是签名里的原授权人，群聊一律拒绝。
#   正文只含粘贴的回调地址，处理过程不记录它；回执文案固定，可直接回复给用户。
# 函数用途: 用户在浏览器打不开回调页时，把地址栏地址私聊发给机器人，由同一路径完成本人授权。
def handle_feishu_oauth_paste(handler, server):
    middleware = getattr(handler, "_auth_middleware", None)
    if middleware is None or not middleware.has_gateway_credential(dict(handler.headers)):
        handler._send_json(403, {"ok": False, "error_code": "LOCAL_CREDENTIAL_REQUIRED"})
        return
    actor = str(handler.headers.get("X-User-Id") or "")
    if (handler.headers.get("X-Channel") != "feishu" or handler.headers.get("X-Channel-Chat-Type") != "p2p"
            or not actor or server is None or server.agent is None):
        handler._send_json(403, {"ok": False, "error_code": "FEISHU_OAUTH_PASTE_INVALID",
                                 "message": "授权地址只能在与机器人的私聊里发送。"})
        return
    try:
        body = handler._read_json()
        if not isinstance(body, dict) or set(body) != {"callback_url"}:
            raise ValueError("请求字段无效")
        state, code = callback_state_and_code(body["callback_url"])
    except (ValueError, TypeError, KeyError):
        handler._send_json(400, {"ok": False, "error_code": "FEISHU_OAUTH_PASTE_INVALID",
                                 "message": "授权地址不完整：请复制浏览器地址栏里的完整地址（包含 code= 和 state=）后单独发送。"})
        return
    try:
        payload = oauth_callback_payload(server.agent, state)
    except (OSError, ValueError, TypeError, KeyError):
        handler._send_json(409, {"ok": False, "error_code": "FEISHU_OAUTH_PASTE_STATE_STALE", "message": _STALE_MESSAGE})
        return
    if payload.get("actor_id") != actor:
        handler._send_json(403, {"ok": False, "error_code": "FEISHU_OAUTH_PASTE_ACTOR_MISMATCH",
                                 "message": "这条授权地址属于另一位用户发起的授权，未处理。请在你自己的私聊里点你自己的授权卡。"})
        return
    try:
        result = _complete_verified(server, payload, state, code)
    except FeishuOAuthError as exc:
        if exc.reason_code == "OAUTH_STATE_STALE":
            handler._send_json(409, {"ok": False, "error_code": "FEISHU_OAUTH_PASTE_STATE_STALE", "message": _STALE_MESSAGE})
        else:
            handler._send_json(403, {"ok": False, "error_code": "FEISHU_USER_AUTH_REQUIRED", "message": _FAILED_MESSAGE})
        return
    except (OSError, ValueError, TypeError, KeyError, RuntimeError):
        handler._send_json(403, {"ok": False, "error_code": "FEISHU_USER_AUTH_REQUIRED", "message": _FAILED_MESSAGE})
        return
    handler._send_json(200, {**result, "message": _SAVED_MESSAGE})
