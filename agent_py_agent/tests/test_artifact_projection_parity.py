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


def test_bounded_registry_refs():
    from types import SimpleNamespace

    from agent_py_agent.agent.subagents.kernel import _artifact_registry_refs
    from agent_py_agent.agent.subagents.services.persistence.service import _registry_records

    def kernel(value, limit):
        task = SimpleNamespace(attributes={"artifact_registry_refs": value})
        return _artifact_registry_refs(task, limit=limit)

    first, second = {"artifact_id": " a ", "path": "b"}, {"path": " b "}
    rows = [None, {}, first, {"path": "a"}, {"artifact_id": "a"}, second, {"path": "c"}]
    for project in kernel, _registry_records:
        assert project(tuple(rows), limit=2) == []
        assert project(rows, limit=0) == [first]
        selected = project(rows, limit=2)
        assert selected == [first, second]
        assert selected[0] is not first and selected[1] is not second
        with pytest.raises(TypeError):
            project(rows, limit=None)


def test_heading_prefixes():
    from agent_py_agent.agent.contracts.artifact_structured_contracts import (
        _normalized_markdown_heading as artifact,
    )
    from agent_py_agent.agent.contracts.gates.document_content import (
        _normalized_markdown_heading as gate,
    )

    for value, expected in (
        (" 第三章：IV、2.3） Straße ", "strasse"),
        ("一、 第一节Ａ B", "ａb"),
        ("１２.３： 标 题", "标题"),
        ("", ""),
        (None, ""),
    ):
        assert artifact(value) == gate(value) == expected

    class InvalidHeading:
        def __str__(self):
            raise ValueError("invalid heading")

    for normalize in artifact, gate:
        with pytest.raises(ValueError):
            normalize(InvalidHeading())
