"""公开状态页的轻量模型摘要；只读目录，不启动 Agent、后端或网络探针。"""

from __future__ import annotations

from ..settings.model_profiles import (
    _model_selection_projection,
    model_profiles_path,
    read_model_profiles,
)
from ..settings.shared_model_catalog import public_status_model_menu
from .status_publication import public_status_payload


def status_model_summary(server, *, trusted: bool = False) -> dict:
    """复用模型菜单的 available 判定；匿名请求只能看到配置是否可用。"""
    summary = {"model_configured": False, "default_model": ""}
    try:
        host = getattr(server, "agent", None)
        if host is None:
            return {**summary, "model_summary_error": "MODEL_SUMMARY_SOURCE_UNAVAILABLE"}
        data = read_model_profiles(model_profiles_path(host.home_paths))
        # 空线程编号不会物化会话选择；共享/初始默认和凭据可用性仍由原公开投影决定。
        # FC_CUT_PLACES_loops：同一状态帧为标签重读共享目录；只让此展示帧用同一发布快照。
        view = _model_selection_projection(host, data, "", menu_sources=public_status_model_menu)
        if view["inventory_status"]["shared"] != "complete":
            return {**summary, "model_summary_error": "MODEL_SUMMARY_CATALOG_UNAVAILABLE"}
        selected = next((row for row in view["profiles"] if row["id"] == view["selected"]), None)
        if selected is not None:
            name = str(selected.get("model_name") or "")
            summary["model_configured"] = bool(name and selected.get("available", False))
            summary["default_model"] = name
        return summary if trusted else public_status_payload(summary)
    except Exception:  # noqa: BLE001 状态读取失败不能泄露凭据、路径或让公开入口返回500
        return {**summary, "model_configured": False, "default_model": "",
                "model_summary_error": "MODEL_SUMMARY_READ_FAILED"}
