"""仅在准确车道和原有可读写作用域内核实未回执的原子发布。"""
from __future__ import annotations

import os
from pathlib import Path

from ..common.nofollow_fs import open_readonly_file_beneath
from ..tooling.registry_workspace import read_workspace_ref


def publication_checker(agent, binding, publication_stamp):
    workspace = read_workspace_ref(binding.get("workspace_ref"))
    if not workspace or not workspace.is_current():
        return None
    snapshot = agent.tools.runtime_snapshot(wait_for_mcp=False)
    required = {"read_file", "write_file"}
    if (not required.issubset(snapshot.available_tool_names)
            or snapshot.allowed_tools is not None and not required.issubset(snapshot.allowed_tools)):
        return None
    reader = snapshot.runtime("read_file").handler
    writer = snapshot.runtime("write_file").handler

    def check(publication):
        # 只读描述符元数据，不向模型传送文件名或正文。不允许根外、旧根、链接或修改过的文件代替原发布。
        try:
            path = Path(publication["path"])
            parts = path.relative_to(workspace.root).parts
            if (not workspace.is_current() or not reader.check_path_access(path).allowed
                    or not writer.check_path_access(path).allowed or workspace.includes_replaced_root(path)):
                return False
            observations = []
            descriptor = open_readonly_file_beneath(workspace.root, parts, directory_observations=observations)
            try:
                return (observations[0] == workspace.root_identity
                        and publication_stamp(os.fstat(descriptor)) == publication["stamp"]
                        and publication_stamp(path.lstat()) == publication["stamp"])
            finally:
                os.close(descriptor)
        except (OSError, ValueError, KeyError, IndexError, TypeError):
            return False

    return check
