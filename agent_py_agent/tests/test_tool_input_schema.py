from __future__ import annotations

"""完整工具输入 Schema 的纯合同回归，不启动模型、网络或真实副作用。"""

import ast
import json
import re
import time
from pathlib import Path

import pytest

from agent_py_agent.agent.common import regex_process
from agent_py_agent.agent.contracts.tool_input_schema import (
    normalize_tool_input,
    validate_tool_input,
)
from agent_py_agent.agent.tooling.input_schema import canonicalize_tool_input_schema
from agent_py_agent.agent.tooling.models import (
    BaseTool,
    ToolHandlerOutcome,
    ToolInputPolicy,
    ToolModelSpec,
    ToolRuntime,
)
from agent_py_agent.tests._tool_runtime_harness import make_test_runtime_policy


def test_normalizer_recurses_and_only_applies_unambiguous_conversions() -> None:
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer"},
            "enabled": {"type": "boolean"},
            "rows": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"score": {"type": "number"}},
                    "required": ["score"],
                    "additionalProperties": False,
                },
            },
            "label": {"type": ["string", "null"]},
        },
        "additionalProperties": False,
    }

    result = normalize_tool_input(
        {
            "count": "42",
            "enabled": "false",
            "rows": '[{"score":"1.5"}]',
            "label": "null",
        },
        schema,
    )

    assert result.value == {
        "count": 42,
        "enabled": False,
        "rows": [{"score": 1.5}],
        "label": "null",
    }
    assert [item.to_dict() for item in result.coercions] == [
        {"path": "$.count", "source_type": "string", "target_type": "integer"},
        {"path": "$.enabled", "source_type": "string", "target_type": "boolean"},
        {"path": "$.rows", "source_type": "string", "target_type": "array"},
        {"path": "$.rows[0].score", "source_type": "string", "target_type": "number"},
    ]


def test_normalizer_does_not_wrap_scalar_or_guess_noncanonical_numbers() -> None:
    schema = {
        "type": "object",
        "properties": {
            "items": {"type": "array", "items": {"type": "string"}},
            "count": {"type": "integer"},
        },
        "additionalProperties": False,
    }

    result = normalize_tool_input({"items": "one", "count": "01"}, schema)

    assert result.value == {"items": "one", "count": "01"}
    assert result.coercions == ()


def test_normalizer_uses_container_limit_for_long_json_collections() -> None:
    schema = {
        "type": "object",
        "properties": {
            "items": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"goal": {"type": "string"}},
                    "required": ["goal"],
                    "additionalProperties": False,
                },
            },
            "metadata": {"type": "object"},
        },
        "additionalProperties": False,
    }
    items = [{"goal": f"完整子任务 {index}：" + ("验收所有边界。" * 80)} for index in range(5)]
    metadata = {"description": "完整批次说明。" * 300}
    items_text = json.dumps(items, ensure_ascii=False)
    metadata_text = json.dumps(metadata, ensure_ascii=False)

    assert len(items_text) > 1_024
    assert len(metadata_text) > 1_024
    result = normalize_tool_input(
        {"items": items_text, "metadata": metadata_text},
        schema,
    )

    assert result.value == {"items": items, "metadata": metadata}
    assert [item.to_dict() for item in result.coercions] == [
        {"path": "$.items", "source_type": "string", "target_type": "array"},
        {"path": "$.metadata", "source_type": "string", "target_type": "object"},
    ]


def test_create_subagents_long_native_items_string_uses_canonical_schema_path() -> None:
    from agent_py_agent.agent.agent_core.orchestration.tool_specs import (
        build_create_subagents_model_spec,
    )

    items = [{"goal": f"独立检查第 {index} 路数据：" + ("保留完整证据。" * 100)} for index in range(5)]
    items_text = json.dumps(items, ensure_ascii=False)

    assert len(items_text) > 1_024
    normalized = normalize_tool_input(
        {"goal": "并行检查五路数据", "items": items_text},
        build_create_subagents_model_spec().input_schema,
    )

    assert normalized.value["items"] == items
    assert [item.to_dict() for item in normalized.coercions] == [
        {"path": "$.items", "source_type": "string", "target_type": "array"}
    ]


def test_numeric_validation_and_coercion_remain_bounded() -> None:
    schema = {
        "type": "object",
        "properties": {
            "count": {"type": "integer", "multipleOf": 1},
        },
        "additionalProperties": False,
    }
    huge_integer = 10**1000
    oversized_text = "9" * 5000

    assert validate_tool_input({"count": huge_integer}, schema).ok is True
    normalized = normalize_tool_input({"count": oversized_text}, schema)
    assert normalized.value == {"count": oversized_text}
    assert normalized.coercions == ()


def test_validator_enforces_nested_rules_refs_and_closed_objects() -> None:
    schema = {
        "type": "object",
        "$defs": {
            "row": {
                "type": "object",
                "properties": {
                    "mode": {"type": "string", "enum": ["fast", "safe"]},
                    "score": {"type": "number", "minimum": 0, "maximum": 1},
                },
                "required": ["mode", "score"],
                "additionalProperties": False,
            }
        },
        "properties": {
            "rows": {
                "type": "array",
                "minItems": 1,
                "maxItems": 2,
                "items": {"$ref": "#/$defs/row"},
            }
        },
        "required": ["rows"],
        "additionalProperties": False,
    }

    result = validate_tool_input(
        {
            "rows": [{"mode": "other", "score": 2, "extra": True}],
            "unknown": "x",
        },
        schema,
    )

    assert result.ok is False
    keywords = {item.keyword for item in result.issues}
    assert {"enum", "maximum", "additionalProperties"} <= keywords
    assert result.primary_error_code == "TOOL_INVALID_ARGUMENTS"


def test_validator_distinguishes_missing_and_type_errors() -> None:
    schema = {
        "type": "object",
        "properties": {"limit": {"type": "integer"}},
        "required": ["limit"],
        "additionalProperties": False,
    }

    missing = validate_tool_input({}, schema)
    wrong = validate_tool_input({"limit": "ten"}, schema)

    assert missing.primary_error_code == "TOOL_PARAMETER_REQUIRED"
    assert wrong.primary_error_code == "TOOL_PARAMETER_TYPE_INVALID"




def test_composed_diagnostic_does_not_choose_ambiguous_or_unmatched_selector():
    branch = {'type': 'object', 'properties': {'kind': {'const': 'read'}, 'value': {'type': 'array'}},
              'required': ['kind', 'value']}
    schema = {'$defs': {'first': branch}, 'oneOf': [{'$ref': '#/$defs/first'}, branch]}
    for value in ({'kind': 'read', 'value': []}, {'kind': 'read', 'value': 'private-sentinel'},
                  {'kind': 'private-sentinel', 'value': []}):
        issues = validate_tool_input(value, schema).issues
        assert [(i.path, i.keyword) for i in issues] == [('$', 'oneOf')]
        assert 'private-sentinel' not in str(issues)


@pytest.mark.parametrize("properties", [None, []])
def test_union_diagnostic_handles_a_branch_without_a_property_mapping(properties) -> None:
    schema = {"oneOf": [
        {"type": "object", "properties": properties, "required": ["item"]},
        {"type": "string"},
    ]}
    issues = validate_tool_input({}, schema).issues
    assert [(issue.path, issue.keyword) for issue in issues] == [("$", "oneOf")]


def test_exclusive_argument_group_declaration_is_canonical_and_validated() -> None:
    schema = {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "data_base64": {"type": "string"},
            "source_ref": {"type": "object"},
        },
        "x-exclusive-argument-groups": [
            ["content", "data_base64", "source_ref"],
        ],
        "additionalProperties": False,
    }

    canonical = canonicalize_tool_input_schema(schema)

    assert canonical["x-exclusive-argument-groups"] == [
        ["content", "data_base64", "source_ref"]
    ]
    schema["x-exclusive-argument-groups"][0].append("later")
    assert canonical["x-exclusive-argument-groups"] == [
        ["content", "data_base64", "source_ref"]
    ]
    with pytest.raises(ValueError, match="x-exclusive-argument-groups"):
        canonicalize_tool_input_schema(
            {
                "type": "object",
                "properties": {"content": {"type": "string"}},
                "x-exclusive-argument-groups": [["content", "missing"]],
            }
        )


def test_exclusive_argument_groups_report_one_or_multiple_structured_conflicts() -> None:
    schema = canonicalize_tool_input_schema(
        {
            "type": "object",
            "properties": {
                "alpha": {"type": "string"},
                "beta": {"type": "string"},
                "gamma": {"type": "string"},
                "delta": {"type": "string"},
            },
            "x-exclusive-argument-groups": [
                ["alpha", "beta", "gamma"],
                ["gamma", "delta"],
            ],
            "additionalProperties": False,
        }
    )

    one = validate_tool_input({"beta": "b", "alpha": "a"}, schema)
    multiple = validate_tool_input(
        {"delta": "d", "gamma": "g", "beta": "b", "alpha": "a"},
        schema,
    )

    assert one.primary_error_code == "TOOL_INVALID_ARGUMENTS"
    assert [issue.to_dict() for issue in one.issues] == [
        {
            "keyword": "exclusiveArguments",
            "path": "$",
            "details": {
                "conflicting_arguments": ["alpha", "beta"],
                "exclusive_group": ["alpha", "beta", "gamma"],
            },
        }
    ]
    assert [issue.to_dict()["details"] for issue in multiple.issues] == [
        {
            "conflicting_arguments": ["alpha", "beta", "gamma"],
            "exclusive_group": ["alpha", "beta", "gamma"],
        },
        {
            "conflicting_arguments": ["gamma", "delta"],
            "exclusive_group": ["gamma", "delta"],
        },
    ]


@pytest.mark.parametrize("arguments", [{}, {"alpha": ""}, {"beta": None}])
def test_exclusive_argument_group_leaves_non_conflicting_input_unchanged(arguments) -> None:
    schema = canonicalize_tool_input_schema(
        {
            "type": "object",
            "properties": {
                "alpha": {},
                "beta": {},
            },
            "x-exclusive-argument-groups": [["alpha", "beta"]],
            "additionalProperties": False,
        }
    )

    normalized = normalize_tool_input(arguments, schema)

    assert normalized.value == arguments
    assert normalized.coercions == ()
    assert validate_tool_input(normalized.value, schema).ok is True


def test_model_schema_and_host_internal_parameters_remain_separate() -> None:
    spec = ToolModelSpec(
        name="demo",
        description="demo",
        input_schema={
            "type": "object",
            "properties": {"value": {"type": "integer", "minimum": 1}},
            "required": ["value"],
            "additionalProperties": False,
        },
    )
    policy = make_test_runtime_policy("read_only")
    policy = type(policy)(
        effect_resolver=policy.effect_resolver,
        approval_policy=policy.approval_policy,
        sandbox_policy=policy.sandbox_policy,
        idempotency_policy=policy.idempotency_policy,
        timeout_policy=policy.timeout_policy,
        concurrency_policy=policy.concurrency_policy,
        resource_scopes=policy.resource_scopes,
        output_policy=policy.output_policy,
        availability_policy=policy.availability_policy,
        input_policy=ToolInputPolicy(internal_parameters=("__scope",)),
        promotes_task=policy.promotes_task,
    )

    class _Tool(BaseTool):
        model_spec = spec
        runtime_policy = policy

        def execute(self, params):
            return ToolHandlerOutcome("demo", True, str(params))

    runtime = ToolRuntime(spec, policy, _Tool())

    assert runtime.model_spec.input_schema["properties"]["value"]["minimum"] == 1
    assert runtime.model_spec.input_schema["additionalProperties"] is False
    assert "__scope" not in runtime.model_spec.input_schema["properties"]
    assert runtime.runtime_policy.input_policy.internal_parameters == ("__scope",)


def test_explicit_schema_rejects_unimplemented_assertions_and_external_refs() -> None:
    with pytest.raises(ValueError, match="unsupported schema rules"):
        canonicalize_tool_input_schema(
            {"type": "object", "properties": {}, "uniqueItems": True}
        )
    with pytest.raises(ValueError, match="local schema reference"):
        canonicalize_tool_input_schema(
            {"type": "object", "$ref": "https://example.com/schema.json"}
        )
    with pytest.raises(ValueError, match="missing or non-schema"):
        canonicalize_tool_input_schema(
            {
                "type": "object",
                "properties": {"value": {"$ref": "#/$defs/missing"}},
            }
        )
    with pytest.raises(ValueError, match="alias cycle"):
        canonicalize_tool_input_schema(
            {
                "type": "object",
                "$defs": {
                    "left": {"$ref": "#/$defs/right"},
                    "right": {"$ref": "#/$defs/left"},
                },
                "properties": {"value": {"$ref": "#/$defs/left"}},
            }
        )
    with pytest.raises(ValueError, match="valid regular expression"):
        canonicalize_tool_input_schema(
            {
                "type": "object",
                "properties": {"value": {"type": "string", "pattern": "("}},
            }
        )


def test_local_reference_alias_chain_is_fully_resolved() -> None:
    schema = {
        "type": "object",
        "$defs": {
            "count": {"type": "integer", "minimum": 2},
            "count_alias": {"$ref": "#/$defs/count"},
        },
        "properties": {"count": {"$ref": "#/$defs/count_alias"}},
        "required": ["count"],
        "additionalProperties": False,
    }
    canonical = ToolModelSpec("demo", "demo", schema).input_schema
    normalized = normalize_tool_input({"count": "2"}, canonical)

    assert normalized.value == {"count": 2}
    assert validate_tool_input(normalized.value, canonical).ok is True
    assert validate_tool_input({"count": 1}, canonical).ok is False


def test_enum_branch_diagnostics_preserve_rejection_and_do_not_guess():
    branch = {"properties": {"action": {"$ref": "#/$defs/read"}}, "required": ["action", "item"]}
    schema = {"$defs": {"read": {"enum": ["read"]}},
              "properties": {"action": {"enum": ["read", "edit", "save"]}},
              "oneOf": [branch, {"properties": {"action": {"enum": ["edit", "save"]}},
                                 "required": ["action", "data"]}]}
    for action, field in (("read", "item"), ("save", "data")):
        result = validate_tool_input({"action": action}, schema)
        issue, = result.issues
        assert result.primary_error_code == "TOOL_INVALID_ARGUMENTS"
        assert (issue.path, issue.keyword) == ("$." + field, "required")
        assert issue.details["schema_selector"] == {"action": action}
        assert validate_tool_input({"action": action, field: 1}, schema).ok
    invalid, = validate_tool_input({"action": "private-sentinel"}, schema).issues
    assert (invalid.path, invalid.keyword) == ("$.action", "enum")
    assert "private-sentinel" not in str(invalid)
    schema["oneOf"].append({"properties": {"action": {"const": "read"}}, "required": ["other"]})
    for value in ({"action": "read"}, {"action": "read", "item": 1, "other": 1}, {}):
        issue, = validate_tool_input(value, schema).issues
        assert (issue.path, issue.keyword) == ("$", "oneOf")


def _pattern_issue(pattern: str, value: str) -> dict | None:
    schema = {"type": "object", "properties": {"title": {"type": "string", "pattern": pattern}}}
    issues = validate_tool_input({"title": value}, schema).issues
    return issues[0].to_dict() if issues else None


def test_a_pattern_that_never_ends_is_refused_in_time_with_its_reason(monkeypatch):
    """插件作者常写的格式遇到对不上的 60 个字符就算不完：不占住本进程，到时限按不符合处理并说明原因。"""
    monkeypatch.setattr(regex_process, "_JUDGE_SECONDS", 1.0)
    before = time.thread_time()

    issue = _pattern_issue(r"^(\w+\s?)+$", "Report for the finance department of the northern region 2026!")

    assert issue["keyword"] == "pattern" and "时限" in issue["details"]["reason"]
    assert time.thread_time() - before < 0.5


@pytest.mark.parametrize("pattern", [
    r"^(\w+\s?)+$", r"^[\w.+-]+@[\w-]+\.[\w.-]+$", r"^(?:https?|ftp)://\S+$", r"\d{4}-\d\d", r"^[a-z_]+(\+[a-z_]+)*$",
    r"^[a-z][a-z0-9_-]{0,7}$", r"^\d{4}-\d{2}$", r"^a.*z$", r"^[^/]+\.txt$", r"^\$\d+$", r"^x{2,3}y?$",
    r"^(\*|[a-z0-9][a-z0-9_-]{1,63})$", r"^\d{4}-\d\d-\d\d(?:\.\d+)?Z$", r"^(x|xx+)y$", r"^(?:a.*|x)?z$", "^(a|x)+$",
])
@pytest.mark.parametrize("value", [
    "", "monthly report", "a@b.example", "https://x/y", "2026-12", "2026-12-22", "red+blue", "abc-1", "abcdefghi", "a\nz",
    "a z", "notes.txt", "a/b.txt", "$42", "xx", "xxy", "中文 abc", "\ud800", "*", "*\n", "2026-12-22Z", "2026-12-22.5Z", "z",
])
def test_a_pattern_means_the_same_wherever_it_is_judged(pattern, value):
    assert (_pattern_issue(pattern, value) is None) == (re.search(pattern, value) is not None)


def _own_formats() -> set[str]:
    """本项目源码里写给参数校验用的全部正则：Schema 的 "pattern" 和接口 Schema 的 text(上限, 下限, 正则)。"""
    found = set()
    for path in Path(regex_process.__file__).parents[1].rglob("*.py"):
        source = path.read_text(encoding="utf-8")
        if not re.search(r"""["']pattern["']\s*:|\btext\([^()]*["']\^""", source):
            continue
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.Dict):
                found.update(ast.unparse(value) for key, value in zip(node.keys, node.values, strict=True)
                             if key is not None and ast.unparse(key) == "'pattern'")
            elif isinstance(node, ast.Call) and ast.unparse(node.func) == "text":
                found.update(map(ast.unparse, node.args[2:3]))
    return {ast.literal_eval(value) for value in found if value.startswith("'^")}


def test_the_formats_of_our_own_code_start_no_process(monkeypatch):
    """插件接口的一次调用会核对几百个值，漏掉一条自己的格式就是几百个进程，调用跟着超时。"""
    monkeypatch.setattr(regex_process, "RegexProcess", lambda regex: pytest.fail(f"自己的格式不需要子进程：{regex.pattern}"))
    formats = _own_formats()
    assert len(formats) > 12 and {r"^(\*|[a-z0-9][a-z0-9_-]{1,63})$", "^[0-9a-f]{64}$", "^cred_[0-9a-f]{32}$"} <= formats
    for pattern in formats:
        assert _pattern_issue(pattern, "!")["keyword"] == "pattern"
