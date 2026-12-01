# LLM: 共享技能刷新复用出站管理入口同一授权门与错误信封（G1 宿主凭据、具名管理员、本机或直连 TLS、管理员密码），
#   授权先于任何扫描；普通用户、群聊、审计组、子代理与插件凭据一律 403。成功与失败都写通用 ADMIN_ACCESS 审计。
# 模块用途: 提供 POST /admin/skills/shared/refresh：原子重扫共享/内置技能、递增进程公开技能代次并返回结构化回执。
from __future__ import annotations

from functools import partial

from . import network_egress_admin as service
from .network_egress_admin_http import _dispatch


# LLM: 请求不带参数（路由精确匹配，带查询串即 404；正文不读）；home 根只取授权门核过的宿主根，不接受请求指定路径。
#   存储失败可能已写部分派生文件，effect 记 unknown；刷新幂等，可直接重试。
# 函数用途: 执行一次共享技能刷新并写审计，返回回执；存储失败映射为可重试的结构化错误。
def _refresh(server, root, handler):
    from ..agent_core.audit_dispatch import audit_admin_action
    from ..user_space.home_layout import home_paths, refresh_shared_skill_index

    middleware = handler._auth_middleware
    config = getattr(getattr(server, "agent", None), "config", None)
    actor = {"user_id": handler.headers.get(middleware.HEADER_USER_ID, ""),
             "channel": handler.headers.get(middleware.HEADER_CHANNEL, "")}
    try:
        receipt = refresh_shared_skill_index(home_paths(root))
    except (OSError, ValueError) as exc:
        audit_admin_action(config, **actor, target_type="shared_skills", target_id="refresh", ok=False,
                           details={"error_code": "SHARED_SKILL_REFRESH_FAILED", "exception": type(exc).__name__})
        raise service.NetworkEgressAdminError(
            503, "SHARED_SKILL_REFRESH_FAILED", "共享技能刷新未完成，派生索引可能只更新了一部分；请检查共享目录后重试。",
            effect="unknown", retry=True,
        ) from exc
    details = {key: receipt[key] for key in ("total_skills", "shared_skills", "generation", "fingerprint")}
    details["skipped_invalid"] = len(receipt["skipped_invalid"])
    recorded = audit_admin_action(config, **actor, target_type="shared_skills", target_id="refresh", ok=True,
                                  details=details)
    return {**receipt, "audit_recorded": recorded}


# 函数用途: 处理管理员共享技能刷新请求（授权、执行、统一错误信封都沿出站管理入口的 _dispatch）。
def handle_shared_skills_refresh(handler, server):
    _dispatch(handler, server, partial(_refresh, server), mutating=True)
