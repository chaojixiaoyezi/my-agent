"""Compact tool-catalog and model-visible schema contract tests."""

from __future__ import annotations

from pathlib import Path

from agent_py_agent.agent.contracts.tool_input_schema import validate_tool_input
from agent_py_agent.agent.tooling.registry import ToolRegistry, ToolRegistryParams
from agent_py_agent.tests._tool_runtime_harness import (
    execute_registry_test_call,
    make_test_model_spec,
)


def _registry() -> ToolRegistry:
    return ToolRegistry(
        ToolRegistryParams(
            workspace_root=Path.cwd(),
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            shell_tool_timeout=30,
        )
    )


def test_tool_catalog_and_recommended_sections():
    """LLM: verify that catalog and recommended-tools sections render correctly.

    新手说明:
    native 协议下 web_fetch 已通过原生工具通道暴露，推荐列表对原生已可见工具执行去重，不重复展示。
    """
    registry = _registry()

    catalog = registry.render_catalog_section()
    recommended = registry.render_recommended_tools_section("帮我测试一个 REST API 接口并查看返回")

    # native 协议(EXEC-31b text 已删): 目录不展开条目, Schema 走原生工具通道
    assert "# Tool Catalog" in catalog
    assert "原生工具通道" in catalog
    assert "http_request [api]" not in catalog
    assert "web_extract [web]" not in catalog
    assert "关键参数" not in catalog
    assert "适用场景" not in catalog
    assert "示例：" not in catalog
    recommended_names = [line[2:].split("：", 1)[0] for line in recommended.splitlines() if line.startswith("- ")]
    assert "web_fetch" in {s.name for s in registry.model_visible_specs()}
    assert "web_fetch" not in recommended_names


def test_registry_uses_configured_write_inline_recommendation(tmp_path: Path):
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=tmp_path,
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            shell_tool_timeout=30,
            tool_write_inline_max_chars=512,
            operation_store_required=False,
        )
    )

    result = execute_registry_test_call(
        registry,
        "write_file",
        {"path": "site/app.js", "content": "A" * 513},
    )

    assert result.ok is True
    assert (tmp_path / "site/app.js").read_text(encoding="utf-8") == "A" * 513
    assert "超过推荐值" in result.output
    assert "512" in result.output


def test_registry_uses_configured_shell_timeout(tmp_path: Path):
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=tmp_path,
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            shell_tool_timeout=240,
            shell_tool_output_max_chars=1234,
        )
    )

    tool = registry.tools["run_command"]

    assert tool.default_timeout == 240
    assert tool.max_output_chars == 1234
    assert "240" in tool.model_spec.parameter_descriptions["timeout"]


def test_tool_catalog_format_example_does_not_bias_to_path_param():
    """LLM: Tool call instructions should not teach all tools to pass a fake path parameter."""
    registry = _registry()

    catalog = registry.render_catalog_section()

    # native 协议: 不教模型写 [TOOL_CALL] 文本块, 也不给文本参数示例
    assert '{"tool": "read_file", "path": "README.md"}' not in catalog
    assert "[TOOL_CALL]" not in catalog
    assert '"param_name": "param_value"' not in catalog
    assert "原生工具调用" in catalog


def test_tool_catalog_includes_global_large_content_protocol():
    registry = _registry()

    catalog = registry.render_catalog_section()

    assert "# Tool Content Transport Protocol" in catalog
    assert "不要把完整大文件正文塞进一个 JSON 工具参数" in catalog
    assert "write_file" in catalog
    assert "apply_patch" in catalog
    assert 'mode="append"' in catalog
    assert "WRITE_FILE_RAW" not in catalog


def test_read_only_tool_catalog_omits_irrelevant_write_transport_protocol():
    registry = _registry()

    catalog = registry.render_catalog_section(allowed_tools=["read_file"])

    # native 协议: 条目不展开(工具名不在目录文本), 只读场景不注入写传输协议
    assert "原生工具通道" in catalog
    assert "# Tool Content Transport Protocol" not in catalog
    assert "WRITE_FILE_RAW" not in catalog


def test_tool_catalog_uses_configured_categories_offset_and_notice():
    registry = ToolRegistry(
        ToolRegistryParams(
            workspace_root=Path.cwd(),
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=1,
            catalog_offset=1,
            catalog_categories=["filesystem"],
            catalog_include_examples=False,
            retrieval_limit=3,
            vector_search_enabled=False,
            shell_tool_timeout=30,
        )
    )

    catalog = registry.render_catalog_section()
    catalog_entries = catalog.split("# Tool Catalog", 1)[1]

    # native 协议: 目录不展开条目也不分页(offset 只作用于 text 展开, 已随 text 删除)
    assert "find_files" not in catalog_entries
    assert "list_files" not in catalog_entries
    assert "read_file" not in catalog_entries
    assert "示例：" not in catalog
    assert "next_offset=2" not in catalog
    assert "原生工具通道" in catalog


def test_tool_model_spec_catalog_entry_includes_first_example():
    """LLM: Compact catalog entries should show tool-specific JSON when examples are available."""
    spec = make_test_model_spec(
        "schedule_child_subagents",
        category="orchestration",
        description="create child runs",
        use_cases=("split hierarchy",),
        input_schema={
            "type": "object",
            "properties": {
                "children": {"type": "array", "description": "child specs"},
                "apply": {"type": "boolean", "description": "write"},
            },
            "additionalProperties": False,
        },
        examples=('{"tool":"schedule_child_subagents","dry_run":false,"children":[]}',),
    )

    entry = spec.render_catalog_entry()

    assert "示例" in entry
    assert '"children":[]' in entry
