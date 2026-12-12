"""旧工作流只供脚本查找和监控详情展示。不创建目录、恢复事务或更新运行摘要。"""
from dataclasses import dataclass
from pathlib import Path

from . import _AssetStore, _global_roots
from .descriptor import AssetDescriptor, clean_json


def normalize_workflow_asset_id(ref):
    return ref.strip().removeprefix("workflow:").strip() if isinstance(ref, str) else ref


def _definition(row):
    fields = dict(row)
    steps = fields.pop("steps", None)
    edges = fields.pop("edges", [])
    for key in ("schedule_ids", "datasource_ids", "body_markdown"):
        fields.pop(key, None)
    if fields.get("kind") != "workflow" or not isinstance(steps, list) or not isinstance(edges, list):
        raise ValueError("旧工作流定义格式不完整，未执行。请用固定脚本重建监控。")
    if not all(isinstance(item, dict) for item in steps + edges):
        raise ValueError("旧工作流的步骤或连线格式无效，未执行。请用固定脚本重建监控。")
    return _LegacyDefinition(AssetDescriptor.from_dict(fields), clean_json(steps), clean_json(edges))


@dataclass(frozen=True)
class _LegacyDefinition:
    descriptor: AssetDescriptor
    steps: list[dict]
    edges: list[dict]


class _LegacyView(_AssetStore):
    """仅由覆盖目录的只读视图构造，沿用原有 nofollow、批量事务检查和坏项隔离。"""

    def __init__(self):
        raise TypeError("旧工作流只能通过只读资产目录查看。")

    def _get(self, asset_id):
        row = self._read(asset_id)
        if row is None:
            return None
        definition = _definition(row)
        return {**definition.descriptor.to_dict(), "steps": definition.steps, "edges": definition.edges}


class WorkflowStore:
    def __init__(self, owner_home, *, workspace_root=None):
        from .workspace_assets import WorkspaceAssetOverlay

        home = Path(owner_home).absolute()
        self._overlay = WorkspaceAssetOverlay(workspace_root, owner_home=home, builtin_roots=_global_roots(home, ()))

    def get_workflow(self, workflow_id):
        row = self._overlay.get_asset("workflow", normalize_workflow_asset_id(workflow_id))
        return _definition(row) if row is not None else None

    def list_workflows(self, *, errors=None):
        return [_definition(row) for row in self._overlay.list_assets("workflow", errors=errors)]
