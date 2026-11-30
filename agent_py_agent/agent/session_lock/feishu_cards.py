# LLM: 密码动作只由 UnlockService 的结构化结果裁决；卡片标题、颜色和说明是展示，不决定认证或续送。
# 模块用途: 私聊表单收集个人解锁密码并渲染不含密码的回执，不把输入传给模型或聊天历史。
"""会话锁的飞书密码卡:输入框收密码(走 form_value 回调、不进聊天记录),+ 回调分发到 UnlockService。

卡片 JSON 结构与 my-agent 现有
feishu_card 一致(config/header/elements),可用现成 send_interactive_card 发。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .service import UnlockService

# 按钮 value 里标识密码动作的键(与 persona 卡的 token/choice 区分开,回调据此分发)。
PWD_ACTION_FIELD = "session_lock_action"
PASSWORD_MODE_ACTIONS = {
    "set": "pwd_set", "unlock": "pwd_unlock", "change": "pwd_change",
    "set_username": "pwd_set_username", "change_username": "pwd_change_username",
}
PASSWORD_SUBMIT_ACTIONS = frozenset(PASSWORD_MODE_ACTIONS.values())
USERNAME_FIELDS = frozenset({"none", "required", "optional"})
_DEFAULT_USERNAME_FIELDS = {"set": "required", "change": "optional"}


# LLM: 表单提交值走私聊卡片回调，不放入消息正文；模式是显式控制动作，不能从普通聊天文字推断。
# 函数用途: 生成首设、解锁或改密卡，说明认证前暂存消息以及告警仍可接收。
def build_password_card(
    *, mode: str, user_id: str, reference: str = "", username_field: str | None = None,
    login_username: str | None = None,
) -> dict[str, Any]:
    """生成私聊认证输入卡。密码只能通过表单回调交给原密码服务。"""
    titles = {
        "set": "🔒 设置解锁密码", "unlock": "🔑 解锁会话", "change": "🔄 更改解锁密码",
        "set_username": "设置登录账号名", "change_username": "修改登录账号名",
    }
    hints = {
        "set": "设置解锁密码后会继续处理刚才的消息。密码须至少 8 位，包含大小写字母和数字。",
        "unlock": "会话已因闲置锁定。请输入解锁密码以恢复会话。",
        "change": "先输入当前密码，再设置至少 8 位且包含大小写字母和数字的新密码。",
        "set_username": "绑定登录账号名后，可与飞书解锁密码配合登录外部 Web 平台。",
        "change_username": "请输入当前解锁密码以确认改名。改名后需要使用新账号名重新登录外部 Web 平台。",
    }
    action = PASSWORD_MODE_ACTIONS[mode]
    username_field = password_card_username_field(mode, username_field)
    hint = hints[mode]
    if mode != "set_username":
        hint += " 密码只在输入框中提交，不会出现在聊天记录里。"
    if login_username and mode in {"change", "change_username"}:
        hint += f"\n当前登录账号名：`{login_username}`"
    if username_field != "none":
        hint += (
            "\n登录账号名会去除首尾空白并存为小写，用于登录外部 Web 平台。"
            "请输入 2–32 位 ASCII 字母、数字、点、下划线或连字符，以字母或数字开头，例如 `alice`。"
        )
        if username_field == "optional":
            hint += " 留空则保持当前设置。"

    def _pwd_input(name: str, label: str, placeholder: str) -> dict[str, Any]:
        return {"tag": "input", "name": name, "input_type": "password", "show_icon": True,
                "label": {"tag": "plain_text", "content": label},
                "placeholder": {"tag": "plain_text", "content": placeholder}}

    inputs: list[dict[str, Any]] = []
    if username_field != "none":
        required = username_field == "required"
        inputs.append({
            "tag": "input", "name": "login_username", "input_type": "text", "required": required,
            "label": {"tag": "plain_text", "content": "登录账号名" if required else "登录账号名（选填）"},
            "placeholder": {"tag": "plain_text", "content": "个人拼音或常用英文名，例如 alice"},
        })
    if mode in {"change", "change_username"}:
        inputs.append(_pwd_input("old_pwd", "当前密码", "当前解锁密码"))
    if mode == "change":
        inputs.append(_pwd_input("new_pwd", "新密码", "≥8位+大小写+数字"))
    if mode in {"set", "unlock"}:
        inputs.append(_pwd_input("pwd", "密码", "请输入解锁密码"))
    submit = {
        "tag": "button", "text": {"tag": "plain_text", "content": "✅ 提交"}, "type": "primary",
        "action_type": "form_submit", "name": "submit",
        "value": {PWD_ACTION_FIELD: action, "user_id": user_id, "reference": reference},
    }
    return {
        "config": {"wide_screen_mode": True, "update_multi": True},
        "header": {"title": {"tag": "plain_text", "content": titles[mode]}, "template": "blue"},
        "elements": [
            {"tag": "markdown", "content": hint},
            {"tag": "form", "name": "pwd_form", "elements": [*inputs, submit]},
            {"tag":"action","actions":[{"tag":"button","type":"default","text":{"tag":"plain_text","content":"取消"},
                "value":{PWD_ACTION_FIELD:'pwd_cancel','user_id':user_id,'reference':reference}}]},
        ],
    }


def build_password_resolved_card(*, ok: bool, message: str) -> dict[str, Any]:
    """密码操作已决卡:替换原卡(绝不回显密码)。"""
    return {
        "config": {"wide_screen_mode": True},
        "header": {"title": {"tag": "plain_text", "content": "✅ 已处理" if ok else "⚠️ 未通过"},
                   "template": "green" if ok else "grey"},
        "elements": [{"tag": "markdown", "content": message}],
    }


def password_card_username_field(mode: str, username_field: str | None) -> str:
    if username_field is None:
        username_field = _DEFAULT_USERNAME_FIELDS.get(mode, "none")
    if username_field not in USERNAME_FIELDS:
        raise ValueError("密码卡的登录账号名字段配置无效")
    return "required" if mode in {"set_username", "change_username"} else username_field


def is_password_action(value: dict[str, Any]) -> bool:
    """按结构化动作与其它飞书交互卡分流。"""
    if not isinstance(value, dict):
        return False
    action = str(value.get(PWD_ACTION_FIELD) or "")
    return action == "pwd_cancel" or action in PASSWORD_SUBMIT_ACTIONS


# LLM: 只携带密码服务的裁决与无秘密提示；展示模板不能反向变成授权状态。
# 类用途: 将密码动作是否成功与卡片样式分开，供回调决定是否继续消息。
@dataclass(frozen=True)
class PasswordActionOutcome:
    ok: bool
    message: str
    pending: bool = False
    resume_pending: bool = False
    error_code: str = ""


def password_action_outcome(
    service: UnlockService, value: dict[str, Any], form_value: dict[str, Any],
    *, username_field: str = "none", username_revision: int | None = None,
    require_username: bool = False, require_username_if_unbound: bool = False,
) -> PasswordActionOutcome:
    """按签名表单收集凭据，返回明确的重提或续送状态，不记录表单值。"""
    action = str(value.get(PWD_ACTION_FIELD) or "")
    user_id = str(value.get("user_id") or "")
    fv = form_value if isinstance(form_value, dict) else {}
    if not user_id:
        return PasswordActionOutcome(False, "无法识别用户，请重新打开私人卡。")
    # 解锁必填策略与密码更新使用同一个凭据快照，管理员并发清空时不能让旧纯密码卡绕过补设。
    snapshot = service.store.credential_snapshot(user_id) if (
        action == "pwd_unlock" and require_username_if_unbound
    ) else None
    if require_username or (snapshot is not None and snapshot.login_username is None):
        if username_field == "none":
            return PasswordActionOutcome(
                False, "此卡缺少登录账号名输入框，请重新发送一条私聊消息打开密码卡。",
                pending=True, error_code="FEISHU_PASSWORD_CARD_USERNAME_FIELD_STALE",
            )
        username_field = "required"
    raw_name = fv.get("login_username")
    if raw_name is not None and not isinstance(raw_name, str):
        return PasswordActionOutcome(
            False, "登录账号名须为文本，请修改后重新提交。", pending=True, error_code="INVALID_LOGIN_USERNAME",
        )
    login_username = (raw_name.strip() or None) if isinstance(raw_name, str) else None
    if username_field == "required" and login_username is None:
        return PasswordActionOutcome(
            False, "请填写登录账号名后重新提交。", pending=True, error_code="LOGIN_USERNAME_REQUIRED",
        )
    if username_field == "none" and login_username is not None:
        return PasswordActionOutcome(
            False, "此卡没有登录账号名输入框，请通过「/account set」打开账号设置卡。",
            pending=True, error_code="UNEXPECTED_LOGIN_USERNAME",
        )

    def _password(name: str) -> str:
        value = fv.get(name)
        return value if isinstance(value, str) else ""

    if action == "pwd_set":
        ok, msg = service.set_password(user_id, _password("pwd"), login_username=login_username)
    elif action == "pwd_unlock":
        ok, msg = service.unlock_with_login_username(user_id, _password("pwd"), login_username, expected=snapshot)
    elif action == "pwd_change":
        ok, msg = service.change_password(
            user_id, _password("old_pwd"), _password("new_pwd"), login_username=login_username,
        )
    elif action == "pwd_set_username" and login_username is not None:
        ok, msg = service.set_login_username(user_id, login_username, expected_username_revision=username_revision)
    elif action == "pwd_change_username" and login_username is not None:
        ok, msg = service.change_login_username(user_id, _password("old_pwd"), login_username)
    else:
        return PasswordActionOutcome(False, "卡片操作无效，请重新打开私人卡。")
    return PasswordActionOutcome(ok, msg, pending=not ok, resume_pending=ok)


# LLM: 卡片渲染只消费原密码结果，不供运行时读取颜色判定认证；实际密码副作用归 password_action_outcome。
# 函数用途: 为直接卡片调用方生成不含密码的已决展示，保持现有卡片响应格式。
def handle_password_action(
    service: UnlockService, value: dict[str, Any], form_value: dict[str, Any]
) -> dict[str, Any]:
    result = password_action_outcome(service, value, form_value)
    return build_password_resolved_card(ok=result.ok, message=result.message)


__all__ = [
    "PWD_ACTION_FIELD",
    "PasswordActionOutcome",
    "build_password_card",
    "build_password_resolved_card",
    "handle_password_action",
    "is_password_action",
    "password_action_outcome",
]
