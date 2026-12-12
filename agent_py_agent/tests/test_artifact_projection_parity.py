"""主交付索引和各投影入口的读失败、去重与归一化合同。"""

import pytest


def test_artifact_stats(tmp_path):
    from agent_py_agent.agent.agent_core.orchestration.child_result_index import (
        _artifact_stats as child,
    )
    from agent_py_agent.agent.tooling._filesystem_helpers import _artifact_stats as tool

    text, binary = tmp_path / "text", tmp_path / "binary"
    text.write_bytes("甲\r\nβ\u2028".encode())
    binary.write_bytes(b"\xff")
    paths = list(map(str, [tmp_path / "missing", binary, tmp_path, text, text]))
    row = {"path": str(text), "size_bytes": 10, "line_count": 2, "char_count": 4}
    expected = [
        {"path": str(binary), "size_bytes": 1},
        {"path": str(tmp_path), "size_bytes": tmp_path.stat().st_size},
        row,
        row,
    ]
    assert child(paths) == tool(paths) == expected
    for project in child, tool:
        with pytest.raises(TypeError):
            project([None])
