# LLM: HTTP唯一路由表；remote push独立push_token只入队，不能成为宿主/插件凭据；OAuth与插件仍沿各自原鉴权。
#   portal_token 档（/portal-auth/*）只认管理员签发的门户令牌，由处理器先核传输与令牌，不进入宿主凭据门。
# 模块用途: 声明Gateway路由及有界观察档位，私人交互、本人OAuth与Plugin Host v2由各自处理器验证准确身份。
from __future__ import annotations

from dataclasses import dataclass

from ..common.fast_dataclass import fast_frozen


# LLM: template保留旧exact/prefix/suffix语义；handler_module为空调用handler方法，否则惰性导入原服务。
# 类用途: 保存一条实际分发路由及其观察档位。
@fast_frozen
@dataclass(frozen=True, slots=True)
class GatewayHTTPRoute:
    template: str
    handler_name: str
    access_tier: str
    handler_module: str = ""


# GET/HEAD 共用同两个静态入口，不能把事件流等其它 GET 隐式开放为 HEAD。
_BUSINESS_UI_ROUTES = (
    GatewayHTTPRoute("/client/business/ui", "handle_business_ui", "credential", ".business_ui_http"),
    GatewayHTTPRoute("/client/business/ui/app.js", "handle_business_ui_app_js", "credential", ".business_ui_http"),
)


GATEWAY_HTTP_ROUTES = {
    "GET": (
        GatewayHTTPRoute("/client/requests/*/events", "handle_request_events", "credential", ".request_event_routes"),
        GatewayHTTPRoute("/v1/requests/*/events", "handle_request_events", "credential", ".request_event_routes"),
        *_BUSINESS_UI_ROUTES,
        GatewayHTTPRoute("/client/business/artifacts/*/content", "handle_business_artifact_content", "credential", ".business_artifacts_http"),
        GatewayHTTPRoute("/status", "_handle_status", "public"),
        GatewayHTTPRoute("/client/my-permissions", "handle_client_my_permissions", "credential", ".my_permissions_http"),
        GatewayHTTPRoute("/feishu/oauth/callback*", "handle_feishu_oauth_callback", "public", ".feishu_oauth_service"),
        GatewayHTTPRoute("/result/*", "_handle_result", "credential"),
        GatewayHTTPRoute("/input-status/*", "_handle_input_status", "credential"),
        GatewayHTTPRoute("/control-status/*", "_handle_control_status", "credential"),
        GatewayHTTPRoute("/progress/*", "_handle_progress", "credential"),
        GatewayHTTPRoute("/sessions/*/channels", "_handle_session_channels", "admin"),
        GatewayHTTPRoute("/admin/summary", "_handle_admin_summary", "admin"),
        GatewayHTTPRoute("/admin/network-policies", "handle_network_egress_list", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/admin/network-policies/get", "handle_network_egress_get", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/admin/network-policies/audit", "handle_network_egress_audit", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/admin/network-policies/defaults", "handle_network_defaults_get", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/portal-auth/status", "handle_portal_auth_status", "portal_token", ".portal_auth_http"),
        GatewayHTTPRoute("/metrics", "_handle_metrics", "public"),
    ),
    "HEAD": _BUSINESS_UI_ROUTES,
    "POST": (
        GatewayHTTPRoute("/v1/chat/completions", "handle_openai_chat_completions", "credential", ".openai_compat_routes"),
        GatewayHTTPRoute("/api/llm/test", "handle_llm_gateway_test", "credential", ".openai_compat_routes"),
        GatewayHTTPRoute("/client/business", "handle_client_business", "credential", ".business_api"),
        GatewayHTTPRoute("/client/business/stream", "handle_client_business_stream", "credential", ".business_api"),
        GatewayHTTPRoute("/client/business/artifacts", "handle_business_artifact_upload", "credential", ".business_artifacts_http"),
        GatewayHTTPRoute("/remote-agent/push", "handle_remote_push", "push_token", ".remote_push_service"),
        GatewayHTTPRoute("/ask", "handle_surface_ask", "credential", ".ask_surface"),
        GatewayHTTPRoute("/client/turn-input", "_handle_turn_input", "credential"),
        GatewayHTTPRoute("/channel-observations", "handle_channel_observation", "credential", ".channel_observations"),
        GatewayHTTPRoute("/control", "_handle_control", "credential"),
        GatewayHTTPRoute("/client/memory", "_handle_client_memory", "credential"),
        GatewayHTTPRoute("/client/private-interaction", "handle_private_interaction", "credential", ".private_interaction_service"),
        GatewayHTTPRoute("/client/feishu-oauth-paste", "handle_feishu_oauth_paste", "credential", ".feishu_oauth_service"),
        GatewayHTTPRoute("/client/models", "handle_client_models", "credential", ".model_profile_service"),
        GatewayHTTPRoute("/client/plugins", "handle_client_plugins", "credential", ".plugin_command_service"),
        GatewayHTTPRoute("/plugin-host/query", "handle_plugin_host_query", "plugin_token", "..plugin_host_api"),
        GatewayHTTPRoute("/plugin-host/v2/call", "handle_plugin_host_call", "plugin_token", "..plugin_host.http_transport"),
        GatewayHTTPRoute("/plugin-host/v2/stream", "handle_plugin_host_stream", "plugin_token", "..plugin_host.http_transport"),
        GatewayHTTPRoute("/client/plugin-panels", "handle_client_plugin_panels", "credential", ".plugin_panels_http"),
        GatewayHTTPRoute("/client/agent-approval-view", "handle_background_approval_view", "credential", ".background_approval_view"),
        GatewayHTTPRoute("/client/permissions", "handle_client_approval_mode", "credential", ".approval_mode_service"),
        GatewayHTTPRoute("/client/my-permissions", "handle_client_my_permissions", "credential", ".my_permissions_http"),
        GatewayHTTPRoute("/client/history", "_handle_client_history", "credential"),
        GatewayHTTPRoute("/client/display-page", "handle_client_display_page", "credential", ".display_archive_service"),
        GatewayHTTPRoute("/client/notices", "_handle_client_notices", "credential"),
        GatewayHTTPRoute("/client/agent-view", "_handle_client_agent_view", "credential"),
        GatewayHTTPRoute("/client/goal", "handle_client_goal", "credential", ".http_handlers"),
        GatewayHTTPRoute("/client/agent-guidance", "_handle_client_agent_guidance", "credential"),
        GatewayHTTPRoute("/client/agent-permission", "_handle_client_agent_permission", "credential"),
        GatewayHTTPRoute("/client/agent-stop", "_handle_client_agent_stop", "credential"),
        GatewayHTTPRoute("/client/turn-stop", "handle_client_turn_stop", "credential", ".http_handlers"),
        GatewayHTTPRoute("/admin/network-policies/update", "handle_network_egress_update", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/admin/network-policies/defaults/update", "handle_network_defaults_update", "admin", ".network_egress_admin_http"),
        GatewayHTTPRoute("/admin/skills/shared/refresh", "handle_shared_skills_refresh", "admin", ".shared_skills_admin_http"),
        GatewayHTTPRoute("/portal-auth/verify-password", "handle_portal_auth_verify_password", "portal_token", ".portal_auth_http"),
        GatewayHTTPRoute("/portal-auth/introspect", "handle_portal_auth_introspect", "portal_token", ".portal_auth_http"),
        GatewayHTTPRoute("/stop", "_handle_stop", "admin"),
        GatewayHTTPRoute("/sessions/*/bind", "_handle_session_bind", "admin"),
    ),
}


# LLM: 不做URL归一化以免改变旧路由语义；返回同一个路由对象作为处理器和计数模板的来源。
# 函数用途: 按方法与原请求路径找到实际路由，未知路径返回None。
def match_gateway_http_route(method: str, path: str) -> GatewayHTTPRoute | None:
    # 仅新事件路由匹配时去查询串；handler.path 保持原样供 durable cursor 解析，旧路由不变。
    clean_path = path.split("?", 1)[0]
    if method == "GET" and clean_path.startswith(("/client/requests/", "/v1/requests/")) and clean_path.endswith("/events"):
        path = clean_path
    if clean_path == "/client/my-permissions":
        path = clean_path
    if method == 'GET' and path.startswith('/client/business/artifacts/'):
        from urllib.parse import urlsplit
        path = urlsplit(path).path
    if method in {"GET", "HEAD"} and clean_path in {"/client/business/ui", "/client/business/ui/app.js"}:
        path = clean_path
    if method == "GET" and clean_path in {"/admin/network-policies", "/admin/network-policies/get", "/admin/network-policies/audit",
                                          "/admin/network-policies/defaults"}:
        path = clean_path
    return next((route for route in GATEWAY_HTTP_ROUTES.get(method, ()) if _route_matches(route.template, path)), None)


# LLM: 星号保留原中间/尾段匹配；模板不是原始请求路径，不携带请求编号。
# 函数用途: 复用原exact/prefix/suffix条件匹配路由。
def _route_matches(template: str, path: str) -> bool:
    prefix, wildcard, suffix = template.partition("*")
    return path.startswith(prefix) and path.endswith(suffix) if wildcard else path == template
