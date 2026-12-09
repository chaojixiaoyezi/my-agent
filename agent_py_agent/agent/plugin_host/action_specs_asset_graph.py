# LLM: 资产图动作只声明静态合同；由 action_specs 在原类型定义完成后加载，插件不能动态注册。kind 等取值不在 schema
#   里用 enum 卡死，而在领域层核对，才能按接口文档返回 ASSET_KIND_INVALID / FLOW_ROOT_UNSUPPORTED 这类专用错误码。
# 模块用途: 声明资产图 v2 动作（assets.list/get/topology/flow/usage/save 与 assets.candidates.*）的闭合参数与能力。
from __future__ import annotations

from .action_specs import _spec, id_schema, page_fields
from .schemas import closed, integer, text

# 本模块全部动作名；action_specs 汇总时核对与下方声明一致，组合根按它选域。
ASSET_GRAPH_ACTIONS = frozenset({
    "assets.list", "assets.get", "assets.topology", "assets.flow", "assets.usage", "assets.save",
    "assets.candidates.list", "assets.candidates.approve", "assets.candidates.reject",
})


# LLM: 读动作要 read+assets.read，写动作要 write+assets.write（与 assets.delivery.* 相同）；写动作必须带幂等键。
#   描述上限按字符在领域层核对（超过 4000 字返回 ASSET_DESCRIPTION_INVALID），schema 只给更宽的传输上限。
# 函数用途: 返回资产图全部动作的静态合同。
def asset_graph_action_specs():
    kind = text(16, 1)
    asset = {"kind": kind, "id": id_schema()}
    read, write = "read assets.read", "write assets.write"
    description = text(8000)
    return [
        _spec("assets.list", "read", read, closed({}, {
            "kind": {**kind, "default": "all"},
            "include": {"type": "array", "items": {"enum": ["description", "usage"]}, "maxItems": 2,
                        "uniqueItems": True, "default": ["description"]},
            "query": text(256, 1), "status": text(32, 1), **page_fields()})),
        _spec("assets.get", "read", read, closed(asset, {
            "include": {"type": "array", "items": {"enum": ["description_history", "usage"]}, "maxItems": 2,
                        "uniqueItems": True, "default": []}})),
        _spec("assets.topology", "read", read, closed({}, {"root": text(300, 3)})),
        _spec("assets.flow", "read", read, closed({"root": closed(asset)}, {
            "observed_window_days": {**integer(30, 1), "default": 3},
            "expand_subworkflows": {"type": "boolean", "default": True},
            "include_observed": {"type": "boolean", "default": True}})),
        _spec("assets.usage", "read", read, closed(asset, {"window_days": {**integer(90, 1), "default": 7}})),
        _spec("assets.save", "write", write, closed(asset, {
            "definition": {"type": "object"}, "description": description,
            "draft": {"type": "boolean", "default": False}, "expected_revision": integer(2**63 - 1, 0)})),
        _spec("assets.candidates.list", "read", read, closed({}, {
            "status": {"enum": ["pending", "auto_promoted", "promoted", "rejected", "all"], "default": "all"},
            "kind": kind, "source_monitor": closed(asset), **page_fields()})),
        _spec("assets.candidates.approve", "write", write, closed({"candidate_id": id_schema()}, {
            "name": text(120, 1), "description": description, "rewire": {"type": "boolean", "default": False}})),
        _spec("assets.candidates.reject", "write", write, closed({"candidate_id": id_schema()}, {
            "reason": {**text(500), "default": ""}})),
    ]
