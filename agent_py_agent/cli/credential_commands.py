"""my-agent credentials {list,status,revoke}: manage stored task credentials without a task context."""
# 模块用途: 宿主 CLI 冷读规范 owner home，列出、查询或撤销私人凭据记录；只输出公开元数据，从不解密或打印秘密。
from __future__ import annotations

import argparse
import json
from pathlib import Path


# LLM: 只注册参数与处理器，解析阶段不读任何凭据。
# 函数用途: 添加 credentials 子命令组。
def add_credential_subcommands(sub: argparse._SubParsersAction) -> None:
    credentials = sub.add_parser("credentials", help="管理私人凭据记录、飞书登录账号名及门户凭据（只显示公开元数据）")
    actions = credentials.add_subparsers(dest="credentials_action", required=True)
    for name, text in (("list", "列出 owner 的全部凭据记录元数据"), ("status", "查询一条凭据记录"),
                       ("revoke", "撤销一条凭据：删除全部密文并标记 revoked")):
        action = actions.add_parser(name, help=text)
        if name != "list":
            action.add_argument("credential_ref", help="宿主返回的 cred_ 引用")
        action.add_argument("--owner", default="", help="目标 owner（默认 local/main），如 providers/feishu/users/<id>")
        action.add_argument("--json", action="store_true", help="输出 JSON")
        action.set_defaults(func=cmd_credentials)
    for name, text in (
        ("feishu-info", "查看飞书登录账号名"),
        ("feishu-bind", "绑定或修改飞书登录账号名"),
        ("feishu-clear", "清除飞书登录账号名"),
    ):
        action = actions.add_parser(name, help=text)
        action.add_argument("target", help="规范 owner_id、open_id、登录账号名或唯一显示名，含空格时加引号")
        if name == "feishu-bind":
            action.add_argument("login_username", help="新的登录账号名")
        action.add_argument("--json", action="store_true", help="输出 JSON")
        action.set_defaults(func=cmd_feishu_login_username)
    for name, text in (
        ("portal-list", "列出受信任门户凭据（只显示编号、修订与时间）"),
        ("portal-create", "为门户签发 /portal-auth/* 凭据；令牌只在本次输出中显示一次"),
        ("portal-rotate", "轮换门户凭据；旧令牌立即失效，新令牌只显示一次"),
        ("portal-revoke", "吊销门户凭据"),
    ):
        action = actions.add_parser(name, help=text)
        if name != "portal-list":
            action.add_argument("portal_id", help="门户编号：2–32 位小写字母、数字、下划线或连字符")
        action.add_argument("--json", action="store_true", help="输出 JSON")
        action.set_defaults(func=cmd_portal_credentials)


def cmd_feishu_login_username(args) -> int:
    from ..agent.gateway_parts.users_control_service import (
        FEISHU_LOGIN_USERNAME_OPERATIONS,
        manage_feishu_login_username,
        render_feishu_login_username,
    )
    from ..agent.plugin_host.errors import HostAPIError
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.owner_resolver import (
        OwnerIdentity,
        home_paths_with_owner,
        resolve_owner_home,
    )

    action = FEISHU_LOGIN_USERNAME_OPERATIONS[args.credentials_action]
    params = {"owner_id": args.target}
    if args.credentials_action == "feishu-bind":
        params["login_username"] = args.login_username
    root_home = home_paths()
    admin_home = home_paths_with_owner(root_home, resolve_owner_home(root_home.root, OwnerIdentity.local_main()))
    try:
        report = manage_feishu_login_username(admin_home, action, params)
    except HostAPIError as error:
        report = {"ok": False, "error_code": error.code, "message": error.message, "effect_outcome": error.outcome,
                  **getattr(error, "details", {})}
    if args.json:
        print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    elif report["ok"]:
        print(render_feishu_login_username(report))
    else:
        print(f"{report['error_code']} · {report['effect_outcome']} · {report['message']}")
        if "next_action" in report:
            print(report["next_action"])
        for candidate in report.get("candidates", ()):
            print(f"- {candidate['owner_id']} · {candidate.get('login_username') or '未绑定'}")
    return 0 if report["ok"] else 1


# LLM: 只在本机主用户配置下管理宿主根 config/portal-credentials.json；令牌只在 create/rotate 的这一次输出里出现，
#   管理员据此交给门户的密钥存储，宿主只留 scrypt 散列，之后任何命令或接口都不能再取回明文。
# 函数用途: 执行 credentials portal-list/portal-create/portal-rotate/portal-revoke。
def cmd_portal_credentials(args) -> int:
    from ..agent.user_space.portal_credentials import (
        PortalCredentialError,
        issue_portal_credential,
        list_portal_credentials,
        revoke_portal_credential,
    )
    from .admin_identity_commands import _local_admin_home

    home_root = _local_admin_home(args)
    if home_root is None:
        return 2
    action = args.credentials_action
    token = None
    try:
        if action == "portal-list":
            report = {"ok": True, "portals": list_portal_credentials(home_root)}
        elif action == "portal-revoke":
            revoked = revoke_portal_credential(home_root, args.portal_id)
            report = {"ok": revoked, "portal_id": args.portal_id, "revoked": revoked}
            if not revoked:
                report["error_code"] = "PORTAL_CREDENTIAL_NOT_FOUND"
        else:
            token, portal = issue_portal_credential(home_root, args.portal_id, rotate=action == "portal-rotate")
            report = {"ok": True, "portal": portal}
    except PortalCredentialError as error:
        report = {"ok": False, "error_code": error.code, "message": str(error)}
    except OSError as error:
        report = {"ok": False, "error_code": "PORTAL_CREDENTIAL_STORE_INVALID", "error_type": type(error).__name__}
    if args.json:
        print(json.dumps({**report, "token": token} if token else report, ensure_ascii=False, sort_keys=True))
    elif not report["ok"]:
        print(f"credentials {action} error={report['error_code']} {report.get('message', '')}".rstrip())
    elif action == "portal-list":
        print(f"credentials portal-list count={len(report['portals'])}")
        for row in report["portals"]:
            print(f"- {row['portal_id']} revision={row['revision']} rotated_at={row['rotated_at']}")
    elif action == "portal-revoke":
        print(f"credentials portal-revoke portal_id={args.portal_id} revoked=true")
    else:
        print(f"credentials {action} portal_id={report['portal']['portal_id']} revision={report['portal']['revision']}")
        print("门户令牌（只显示这一次，请立即存入门户的密钥存储，并在 X-My-Agent-Portal-Token 头中携带）：")
        print(token)
    return 0 if report["ok"] else 1


# LLM: owner 只经原 resolver 解析且必须已存在，不新建目录；错误只输出固定码与异常类型，不回显路径或秘密。
# 函数用途: 执行 credentials list/status/revoke。
def cmd_credentials(args) -> int:
    from ..agent.user_space.home_layout import home_paths
    from ..agent.user_space.owner_resolver import (
        home_paths_with_owner,
        owner_identity_from_owner_id,
        resolve_owner_home,
    )
    from ..agent.user_space.task_credentials import (
        list_credentials_for_owner,
        manage_credential_for_owner,
    )

    action = args.credentials_action
    owner_id = str(getattr(args, "owner", "") or "local/main")
    try:
        root = home_paths()
        try:
            identity = owner_identity_from_owner_id(owner_id)
        except ValueError:
            # --owner 写法不合法同样是找不到这个 owner，不报成凭据管理失败。
            raise LookupError("owner id format invalid") from None
        scoped = home_paths_with_owner(root, resolve_owner_home(root.root, identity))
        if str(scoped.owner_id) != owner_id or not Path(scoped.owner_home_dir).is_dir():
            raise LookupError("owner not found")
        if action == "list":
            result = {"ok": True, "owner_id": owner_id, **list_credentials_for_owner(scoped)}
        else:
            result = {"ok": True, "owner_id": owner_id,
                      **manage_credential_for_owner(scoped, args.credential_ref, operation=action)}
    except LookupError:
        result = {"ok": False, "owner_id": owner_id, "error_code": "OWNER_NOT_FOUND"}
    except (OSError, RuntimeError, ValueError) as error:
        result = {"ok": False, "owner_id": owner_id, "error_code": getattr(error, "code", "") or "CREDENTIAL_MANAGEMENT_FAILED",
                  "error_type": type(error).__name__}
    if getattr(args, "json", False):
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    else:
        print(_render(action, result))
    return 0 if result.get("ok") else 1


# LLM: 纯渲染，只打印公开元数据字段；失败行带异常类型，找不到 owner 时给出 --owner 写法示例。
# 函数用途: 把 credentials 结果渲染为人读文本。
def _render(action: str, result: dict) -> str:
    if not result.get("ok"):
        line = f"credentials {action} owner={result.get('owner_id')} error={result.get('error_code')}"
        if result.get("error_type"):
            line += f" error_type={result['error_type']}"
        if result.get("error_code") == "OWNER_NOT_FOUND":
            line += ("\n找不到这个 owner：--owner 写法如 local/main（本机主用户）、local/<用户ID> 或 "
                     "providers/<平台>/users/<用户ID>，且该 owner 已在本机建立过目录。")
        return line
    rows = result.get("credentials") if action == "list" else [result]
    lines = [f"credentials {action} owner={result.get('owner_id')} count={len(rows)}"
             + (f" unreadable={result['unreadable']}" if result.get("unreadable") else "")]
    for row in rows:
        flags = " revoked=true deleted=true" if row.get("revoked") else ""
        lines.append(f"- {row.get('credential_ref')} scope={row.get('access_scope')} status={row.get('status')} "
                     f"origin={row.get('origin')} task={row.get('origin_task_id') or '-'} expires_at={row.get('expires_at')} "
                     f"secret_present={str(row.get('secret_present')).lower()}{flags}")
        if action == "list":
            consumers = ",".join(_consumer_label(item) for item in row.get("recent_consumers") or ()) or "-"
            lines.append(f"  alias={row.get('alias') or '-'} submitter={row.get('submitter') or '-'} "
                         f"submitted_at={row.get('submitted_at')} last_verified_at={row.get('last_verified_at')} "
                         f"verification_status={row.get('verification_status') or '-'} "
                         f"effective_status={row.get('effective_status') or '-'} "
                         f"replaced_by={row.get('replaced_by') or '-'} usage_count={row.get('usage_count', 0)} "
                         f"consumers={consumers}")
    if action == "list":
        ledger = result.get("ledger") if isinstance(result.get("ledger"), dict) else {}
        for job_id, targets in sorted((ledger.get("job_targets") or {}).items()):
            lines.append(f"job {job_id} credential_targets={','.join(targets)}")
    return "\n".join(lines)


# LLM: 只拼接账内opaque任务/监控编号、时间与分类结果，不读凭据记录。
# 函数用途: 把一条最近消费者账目渲染成紧凑标签。
def _consumer_label(item) -> str:
    if not isinstance(item, dict):
        return "-"
    who = item.get("job_id") and f"job:{item['job_id']}" or item.get("task_id") and f"task:{item['task_id']}" or "-"
    return f"{who}@{item.get('consumer') or '-'}/{item.get('outcome') or '-'}"



__all__ = ["add_credential_subcommands", "cmd_credentials", "cmd_portal_credentials"]
