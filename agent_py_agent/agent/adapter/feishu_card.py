# LLM: 飞书交互卡片——长期人设确认与共用事件归一；私人审批使用独立控制入口，不能由 persona 处理器批准。
# 模块用途: 通过不可重定向认证接口构造长期设定确认卡，规范 SDK/webhook 的真实点击身份；USER/AGENTS 仍由 owner Agent 自主维护。
#   (全程不阻塞主代理)。build_ 造卡片 JSON;send_ 发卡片(自取 tenant token,fail-open);
#   extract_card_action / extract_webhook_card_action 把长连接对象或 webhook JSON 归一成同一结构;
#   apply_card_action 是核心回调
#   逻辑(纯函数、可单测):confirm→pop 待确认记录+append 进对应人格文件,decline/找不到→丢弃不写。
#   幂等靠 persona_pending.pop 的原子领取(并发/重复回调只有一个能拿到记录→只写一次)。改动同步测试。
from __future__ import annotations

import json
import logging
import urllib.request
from pathlib import Path
from typing import Any

from ..common.authenticated_http import open_authenticated_request

logger = logging.getLogger(__name__)

_API_BASE = "https://open.feishu.cn/open-apis"
# 飞书卡片接口请求超时 10 秒：卡片交互要快，超时过长会让用户感觉卡顿。
_FEISHU_CARD_TIMEOUT_SECONDS = 10.0
_TARGET_LABEL = {"soul": "长期人设(SOUL)"}
_TARGET_FIELD = {"soul": "soul_md"}


# LLM: 按钮只携原pending token/明确choice，独立cancel不替确认、不扩大写权限。
# 函数用途: 构造人设确认、不写与取消三项卡，真正状态由原pending CAS决定。
def build_persona_confirm_card(
    token: str,
    target: str,
    content: str,
    *,
    action: str = "add",
) -> dict[str, Any]:
    """构造『确认写入长期设定』交互卡片:一句话说明 + 【✅ 确认写入】【❌ 不写】两个按钮。
    按钮 value 带 {token, choice}(confirm/decline),回调据此定位待确认记录并落写/取消。"""
    label = _TARGET_LABEL.get(target, "长期设定")
    verb = {"add": "写入", "replace": "替换", "remove": "删除"}.get(action, "修改")
    subject = content or "所选条目"
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": "blue",
            "title": {"tag": "plain_text", "content": f"确认{verb}长期设定"},
        },
        "elements": [
            {
                "tag": "div",
                "text": {
                    "tag": "lark_md",
                    "content": f"要在你的{label}中{verb} **{subject}** 吗?\n(长期设定每轮都生效,点了确认我才改。)",
                },
            },
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": f"✅ 确认{verb}"},
                        "type": "primary",
                        "value": {"token": token, "choice": "confirm"},
                    },
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "❌ 不写"},
                        "type": "default",
                        "value": {"token": token, "choice": "decline"},
                    },
                    {"tag":"button","type":"default","text":{"tag":"plain_text","content":"取消"},
                     "value":{"token":token,"choice":"cancel"}},
                ],
            },
        ],
    }


# LLM: 原卡片数据与宿主认证只发固定接口，失败仅类型日志，不影响未确认人格的权限门。
# 函数用途: 沿原认证运输发送确认卡，失败依旧不写长期人格。
def send_interactive_card(app_id: str, app_secret: str, open_id: str, card: dict[str, Any]) -> bool:
    """发交互卡片到 open_id(自取 tenant token,纯 urllib)。任何失败(缺凭据/网络/飞书报错)返回
    False 且不抛(fail-open):发不出去 → 上层回落"就地不写 + 提示用户"。"""
    if not (app_id and app_secret and open_id):
        return False
    try:
        token = _tenant_access_token(app_id, app_secret)
        if not token:
            return False
        body = {
            "receive_id": open_id,
            "msg_type": "interactive",
            "content": json.dumps(card, ensure_ascii=False),
        }
        resp = _post_json(
            f"{_API_BASE}/im/v1/messages?receive_id_type=open_id",
            body,
            headers={"Authorization": f"Bearer {token}"},
        )
        return resp.get("code") == 0
    except Exception as exc:
        logger.warning('飞书确认卡片发送失败(fail-open,不写不阻塞) error_type=%s', type(exc).__name__)
        return False


# LLM: actor/message/chat 只从 SDK 已验证事件读取，value 内自称身份不能覆盖；秘密表单留原密码分支，不当聊天。
# 函数用途: 将长连接卡片事件规范化，保留实际私人卡身份供防转发和准确决定核对。
def extract_card_action(data: Any) -> dict[str, Any] | None:
    """lark 卡片回调对象 → 归一化 {value: dict, operator_open_id: str, form_value: dict}。防御式 getattr
    (兼容真 lark 对象与测试假对象);取不到 action.value(dict)视为无效返回 None。value 若为 JSON 串则解析。
    form_value 是表单提交(密码卡)的输入框值 {name: 值},普通按钮卡为空 dict。
    (lark 回调结构:data.event.action.value / .form_value / data.event.operator.open_id。)"""
    try:
        event = getattr(data, "event", None)
        if event is None:
            return None
        action = getattr(event, "action", None)
        value = _coerce_action_value(getattr(action, "value", None) if action is not None else None)
        if value is None:
            return None
        operator = getattr(event, "operator", None)
        operator_open_id = (
            str(getattr(operator, "open_id", "") or "") if operator is not None else ""
        )
        raw_form = getattr(action, "form_value", None) if action is not None else None
        form_value = raw_form if isinstance(raw_form, dict) else {}
        context = getattr(event, "context", None)
        identity = {"message_id": str(getattr(context, "open_message_id", "") or ""),
                    "chat_id": str(getattr(context, "open_chat_id", "") or "")}
        option_str = str(getattr(action, "option", "") or "") if action is not None else ""
        header = getattr(data, "header", None)
        event_id = str(getattr(header, "event_id", "") or "") if header is not None else ""
        observed_at = getattr(header, "create_time", None)
        return {
            "value": value,
            "operator_open_id": operator_open_id,
            "form_value": form_value,
            **({"operator_name_observed_at": observed_at} if observed_at else {}),
            **(identity if any(identity.values()) else {}),
            **({"option": option_str} if option_str else {}),
            **({"event_id": event_id} if event_id and value.get("kind") == "my_agent_panel_action" else {}),
        }
    except Exception:
        return None


# LLM: 上层已完成 webhook 真实性校验；与 SDK 走同一 actor/message/chat 字段，缺少身份不可用于新控制卡。
# 函数用途: 将已认证 webhook 卡片事件规范化，不从按钮 value 推导点击者或聊天身份。
def extract_webhook_card_action(payload: object) -> dict[str, Any] | None:
    """飞书 webhook 卡片回调 JSON → 与长连接相同的归一化结构。"""
    if not isinstance(payload, dict):
        return None
    event = payload.get("event") if isinstance(payload.get("event"), dict) else payload
    action = event.get("action") if isinstance(event.get("action"), dict) else None
    if action is None:
        return None
    value = _coerce_action_value(action.get("value"))
    if value is None:
        return None
    operator = event.get("operator") if isinstance(event.get("operator"), dict) else {}
    operator_id = (
        operator.get("operator_id") if isinstance(operator.get("operator_id"), dict) else {}
    )
    operator_open_id = str(
        operator.get("open_id") or operator_id.get("open_id") or event.get("open_id") or ""
    )
    form_value = action.get("form_value") if isinstance(action.get("form_value"), dict) else {}
    context = event.get("context") if isinstance(event.get("context"), dict) else {}
    identity = {"message_id": str(context.get("open_message_id") or ""), "chat_id": str(context.get("open_chat_id") or "")}
    option_str = str(action.get("option") or "")
    header = payload.get("header") if isinstance(payload.get("header"), dict) else {}
    event_id = str(header.get("event_id") or "")
    observed_at = header.get("create_time")
    display_name = None
    if operator.get("open_id") or operator_id.get("open_id"):
        from ..user_space.identity_store import feishu_actor_display_name

        display_name = feishu_actor_display_name(operator)
    return {
        "value": value,
        "operator_open_id": operator_open_id,
        "form_value": form_value,
        **({"operator_display_name": display_name} if display_name else {}),
        **({"operator_name_observed_at": observed_at} if observed_at else {}),
        **(identity if any(identity.values()) else {}),
        **({"option": option_str} if option_str else {}),
        **({"event_id": event_id} if event_id and value.get("kind") == "my_agent_panel_action" else {}),
    }


def _coerce_action_value(value: Any) -> dict[str, Any] | None:
    """action.value 归一成 dict:已是 dict 原样;JSON 串则解析;其余(含解析失败)→ None。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except json.JSONDecodeError:
            return None
    return value if isinstance(value, dict) else None


# LLM: 原actor/token先核对，confirm与cancel同记录锁；展示姓名不参与身份，审计不收设定正文。
# 函数用途: 将人设卡明确动作交原待确认记录，取消不修改已有SOUL。
def apply_card_action(
    value: dict[str, Any],
    my_agent_home: str | Path,
    operator_open_id: str = "",
) -> dict[str, Any]:
    """核心回调逻辑(纯函数、可单测):按 {token, choice} 落写或取消。
      - choice=confirm 且 token 有效 → 原子 pop 待确认记录 → 写入 owner 的 SOUL.md;
      - choice=decline / token 找不到(过期/已处理/重复回调) → 丢弃、不写。
    返回 {"wrote": bool, "owner_id": str|None, "reply_text": str}。幂等靠 pop 的原子领取(重复回调
    第二次 pop 拿不到记录→不重复写)。全程 fail-open,不抛。"""
    from ..capability import persona_pending

    token = str((value or {}).get("token") or "").strip()
    choice = str((value or {}).get("choice") or "").strip().lower()
    if not token:
        return {"wrote": False, "owner_id": None, "reply_text": ""}
    if choice=='cancel':
        return persona_pending.cancel(my_agent_home,token,str(operator_open_id or '').strip())
    pending = persona_pending.load(my_agent_home, token)
    if pending is None:
        return {
            "wrote": False,
            "owner_id": None,
            "reply_text": "这条确认已经失效了(可能超时或已处理过),没有改动。",
        }
    operator = str(operator_open_id or "").strip()
    if not operator or operator != pending.owner_id:
        return {
            "wrote": False,
            "owner_id": None,
            "reply_text": "只有这条长期设定的发起人可以确认或取消；待确认内容没有改动。",
        }
    if choice == "decline":
        return persona_pending.cancel(my_agent_home,token,operator)
    if choice != 'confirm':
        return {'wrote':False,'owner_id':None,'reply_text':'卡片动作无效，待确认内容没有改动。'}
    record = persona_pending.pop(my_agent_home, token)  # 原子领取(幂等基石)
    if record is None:
        return {
            "wrote": False,
            "owner_id": None,
            "reply_text": "这条确认已经失效了(可能超时或已处理过),没有改动。",
        }
    from ..user_space.interaction_actor_audit import (
        interaction_actor_text,
        interaction_audit_host,
        record_interaction_actor,
    )
    owner={'provider':record.owner_provider,'owner_kind':record.owner_kind,'owner_id':record.owner_id}
    facts=record_interaction_actor(interaction_audit_host(my_agent_home,owner),
        {'kind':'persona','channel':'feishu','owner':owner,'input_id':record.token},decision='confirm',actor=operator)
    if not _write_confirmed_persona(record, my_agent_home):
        return {
            "wrote": False,
            "owner_id": record.owner_id,
            "reply_text": "写入的时候出了点问题,没能保存,你可以再让我改一次。",
        }
    label = _TARGET_LABEL.get(record.target, "长期设定")
    return {
        "wrote": True,
        "owner_id": record.owner_id,
        "clicked_by":facts,
        "reply_text": f"{interaction_actor_text(facts)} ✅ 已写进你的{label}:{record.content}",
    }


def _write_confirmed_persona(record: Any, my_agent_home: str | Path) -> bool:
    """Resolve the token-bound owner and commit through the Persona repository."""
    from ..capability.persona_repository import PersonaMutationRequest, PersonaRepository
    from ..user_space.owner_resolver import OwnerIdentity, resolve_owner_home

    if record.target not in _TARGET_FIELD:
        return False
    identity = _identity_from_record(record, OwnerIdentity)
    owner = resolve_owner_home(my_agent_home, identity)
    try:
        repository = PersonaRepository.from_owner_result(owner)
        repository.mutate(
            PersonaMutationRequest(
                target=str(record.target),
                action=str(getattr(record, "action", "add") or "add"),
                content=str(record.content or ""),
                entry_id=str(getattr(record, "entry_id", "") or ""),
                confirmed=True,
                expected_sha256=str(getattr(record, "expected_sha256", "") or ""),
                rollback_version=getattr(record, "rollback_version", None),
                source="feishu_confirmation",
            )
        )
    except (OSError, RuntimeError, ValueError):
        return False
    return True


def _identity_from_record(record: Any, identity_cls: Any) -> Any:
    if record.owner_kind == "group":
        return identity_cls.provider_group(record.owner_provider, record.owner_id)
    return identity_cls.provider_user(record.owner_provider, record.owner_id)


def _tenant_access_token(app_id: str, app_secret: str) -> str | None:
    resp = _post_json(
        f"{_API_BASE}/auth/v3/tenant_access_token/internal",
        {"app_id": app_id, "app_secret": app_secret},
    )
    token = resp.get("tenant_access_token")
    return str(token) if token else None


# LLM: 固定卡片与认证接口拒绝HTTP跳转，返回原响应只供caller，不输出秘密或正文。
# 函数用途: 发一次卡片/认证POST，响应生命周期和原超时不变。
def _post_json(
    url: str, body: dict[str, Any], headers: dict[str, str] | None = None
) -> dict[str, Any]:
    data = json.dumps(body).encode("utf-8")
    hdrs = {"Content-Type": "application/json; charset=utf-8"}
    if headers:
        hdrs.update(headers)
    req = urllib.request.Request(url, data=data, headers=hdrs, method="POST")
    with open_authenticated_request(req, timeout=_FEISHU_CARD_TIMEOUT_SECONDS) as resp:
        return json.loads(resp.read().decode("utf-8", "replace"))


__all__ = [
    "apply_card_action",
    "build_persona_confirm_card",
    "extract_card_action",
    "extract_webhook_card_action",
    "send_interactive_card",
]
