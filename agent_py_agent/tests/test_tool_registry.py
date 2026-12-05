# LLM: 使用真实 owner 注册表验证发现、Schema 展示和归档合同；不调用外部服务或扩大工具权限。
# 模块用途: 锁住紧凑工具回执、批量加载、弱信号与追加顺序。
import json
from dataclasses import replace
from pathlib import Path, PurePosixPath, PureWindowsPath

import pytest

from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.models import (
    ApprovalPolicy,
    BaseTool,
    FileWritePolicy,
    KeywordToolSearchProvider,
    ToolHandlerOutcome,
    ToolModelHints,
    ToolRuntime,
    ToolSearchHit,
    TrustedParameterBinding,
    _score_keyword_token,
)
from agent_py_agent.agent.tooling.registry import (
    ToolRegistry,
    ToolRegistryParams,
    ToolSearchTool,
    _render_recommended_tools,
)
from agent_py_agent.agent.tooling.registry_invoke import (
    RegistryToolInvokeRequest,
    invoke_registry_tool,
)
from agent_py_agent.agent.tooling.registry_workspace import (
    _workspace_path_key,
    freeze_workspace_ref,
)
from agent_py_agent.tests._tool_runtime_harness import (
    canonical_test_call,
    execute_registry_test_call,
    make_test_model_spec,
    make_test_runtime_policy,
)


# LLM: 每例独立临时 owner，使用产品装配但不发模型或网络请求。
# 函数用途: 准备默认启用工具折叠的真实注册表。
@pytest.fixture
def registry(tmp_path):
    config = AgentConfig(enable_tools=True, enable_subagents=True,
                         memory_path=str(tmp_path / "memory.jsonl"))
    return SimpleAgent(config, str(tmp_path)).tools


# LLM: Schema 与运行期校验必须一致；空批量或类型错误不能偷偷加载工具。
# 函数用途: 验证精确 names 与查询的参数合同。
@pytest.mark.parametrize("params", [{}, {"query": " "}, {"names": []}, {"names": "scripts"},
                                    {"names": [1]}, {"names": [""]}, {"names": ["scripts"] * 17},
                                    {"query": "scripts", "limit": 0},
                                    {"query": "scripts", "limit": True}])
def test_search_rejects_invalid_discovery_arguments(registry, params):
    result = registry.tools["tool_search"].execute(params)
    assert not result.ok and result.error_code == "TOOL_INVALID_ARGUMENTS"


# LLM: 只在指定快照内逐项解析名字；重复名保序去重，未知及不可用名不成为加载事实。
# 函数用途: 验证一次批量请求的成功、不可用和未找到分流。
def test_exact_batch_is_ordered_scoped_and_reports_every_failure(registry):
    snapshot = registry.runtime_snapshot(allowed_tools=["tool_search", "scripts", "workflows", "offline_probe"])
    snapshot = replace(snapshot, unavailable_tools=(("offline_probe", "TOOL_UNAVAILABLE", "not connected"),))
    result = registry.tools["tool_search"]._execute_snapshot(
        {"names": ["workflows", "scripts", "workflows", "offline_probe", "manage_models", "unknown"]}, snapshot)
    assert result.ok
    receipt = json.loads(result.output)
    assert result.result_envelope["tool_search"] == {"loaded_tool_names": ["workflows", "scripts"],
                                                     "schema_delivery": "native_reload"}
    assert receipt["not_found"] == ["manage_models", "unknown"]
    assert receipt["unavailable"][0]["error_code"] == "TOOL_UNAVAILABLE"
    assert receipt["unavailable"][0]["reason"] == "not connected"


# LLM: 原 v3 全定义留档，v4 live 只证明加载；两者 Schema 哈希与 typed 信封一致。
# 函数用途: 防止搜索回执再次复制 input_schema 或丢掉跨 Compact 加载事实。
def test_native_receipt_keeps_full_archive_but_no_live_schema(registry):
    result = registry.tools["tool_search"].execute({"names": ["scripts", "workflows"]})
    assert result.ok
    archive = json.loads(result.output)
    live = json.loads(result.result_envelope["tool_output_policy"]["live_prompt_output"])
    assert archive["schema_version"] == 3 and archive["tools"][0]["input_schema"]
    assert live["schema_name"] == "tool_search_output" and live["schema_version"] == 4
    assert "input_schema" not in json.dumps(live)
    assert live["names"] == ["scripts", "workflows"]
    assert live["loaded_for_next_model_call"] == ["scripts", "workflows"]
    assert live["loading_scope"] == "current_thread"
    assert live["persists_across_compact"] and live["authorization_rechecked_each_run"]
    assert [item["schema_hash"] for item in live["tools"]] == [item["schema_hash"] for item in archive["tools"]]
    assert all(item["status"] == "loaded" for item in live["tools"])
    assert result.result_envelope["tool_output_policy"]["preserve_prompt_output"]


# LLM: 精确名字与 query 可共同使用，默认 query 只加载三项，不截断显式 names。
# 函数用途: 验证参数 Schema 和两种发现方式的合并。
def test_names_schema_and_combined_exact_query(registry):
    schema = ToolSearchTool.model_spec.input_schema
    assert schema["properties"]["names"]["maxItems"] == 16
    assert schema.get("required") != ["query"]
    assert ToolSearchTool._DEFAULT_SEARCH_LIMIT == 3
    result = registry.tools["tool_search"].execute({"names": ["scripts"], "query": "workflows"})
    assert result.ok
    assert result.result_envelope["tool_search"]["loaded_tool_names"] == ["scripts", "workflows"]


# LLM: 低分候选有可见名卡但不成为真正加载；不依赖模型是否选择工具。
# 函数用途: 复现只有用途描述命中的弱信号不得自动装载。
def test_weak_description_match_is_candidate_not_loaded(registry):
    spec = make_test_model_spec("weak_probe", description="用于琥珀能力", category="testing")
    spec = replace(spec, hints=ToolModelHints(category="testing", default_deferred=True, deferred_summary="用途"))
    tool = type("Probe", (BaseTool,), {"model_spec": spec, "runtime_policy": ToolSearchTool.runtime_policy})()
    registry.register(tool)
    result = registry.tools["tool_search"].execute({"query": "琥珀"})
    live = json.loads(result.result_envelope["tool_output_policy"]["live_prompt_output"])
    assert "weak_probe" not in result.result_envelope["tool_search"]["loaded_tool_names"]
    assert any(item["name"] == "weak_probe" for item in live["candidates"])


# LLM: 通用中文二字只在名字、类别或显式 keywords 命中时得分，非通用二字描述权重降低。
# 函数用途: 固定中文弱信号计分，保留显式关键词召回。
def test_chinese_stopwords_do_not_score_prose_but_keywords_still_score():
    haystacks = {"name": "probe", "category": "general", "keywords": "", "description": "你好回复收到创建琥珀", "use_cases": ""}
    assert _score_keyword_token("创建", haystacks)[0] == 0
    assert _score_keyword_token("琥珀", haystacks)[0] == 0.25
    haystacks["keywords"] = "创建"
    assert _score_keyword_token("创建", haystacks)[0] >= 4


# LLM: 使用真实工具元数据检索，不把自然语言请求改写成硬编码路由。
# 函数用途: 验证普通问候和 Skill/Workflow 请求不乱加载管理工具。
@pytest.mark.parametrize("query", ["你好，只回复收到。", "创建一个skill", "创建一个workflow+skill的工作流"])
def test_chinese_requests_do_not_load_unrelated_administration(registry, query):
    result = registry.tools["tool_search"].execute({"query": query})
    loaded = result.result_envelope["tool_search"]["loaded_tool_names"]
    assert not {"restart_gateway", "manage_models"}.intersection(loaded)
    if "skill" in query:
        assert set(loaded).intersection({"skill_search", "workflows", "scripts", "skill_transfer", "skill_summarize"})
        if "workflow" in query:
            assert {"workflows", "scripts"} <= set(loaded)
            assert not {"schedule", "watch_stream"}.intersection(loaded)
    else:
        assert not loaded
    text = registry.render_recommended_tools_section(query)
    if query.startswith("你好"):
        assert text == ""


# LLM: 推荐门槛以 retriever 的分数为准，不因候选存在就生成低置信名卡。
# 函数用途: 验证不足三分的推荐返回空文本。
def test_recommendations_require_minimum_score():
    spec = make_test_model_spec("weak_probe", description="琥珀")
    text = _render_recommended_tools("琥珀", [spec], retriever=KeywordToolSearchProvider(),
                                    retrieval_limit=3, detail_max_chars=0, tool_protocol="native")
    assert text == ""
    assert ToolSearchHit("weak_probe", 2.99, []).score < 3


# LLM: 发现工具只能追加至稳定基础表尾部；每轮仍取当前授权和就绪交集。
# 函数用途: 验证注册位置不影响新发现 Schema 的追加顺序。
def test_discovered_schemas_append_in_discovery_order_and_recheck_permissions(registry):
    snapshot = registry.runtime_snapshot()
    assert hasattr(snapshot, "loaded_tool_names")
    base = registry.specs_for_snapshot(snapshot)
    names = [spec.name for spec in base]
    assert "package_build" not in names and "package_install" not in names
    first = replace(snapshot, loaded_tool_names=("workflows", "scripts"))
    second = replace(snapshot, loaded_tool_names=("workflows", "scripts", "package_build"))
    first_names = [spec.name for spec in registry.specs_for_snapshot(first)]
    assert first_names == [*names, "workflows", "scripts"]
    assert [spec.name for spec in registry.specs_for_snapshot(second)] == [*first_names, "package_build"]
    leaf = registry.runtime_snapshot(allowed_tools=["tool_search", "read_file"])
    leaf = replace(leaf, loaded_tool_names=("workflows", "scripts"))
    assert {spec.name for spec in registry.specs_for_snapshot(leaf)} == {"tool_search", "read_file"}


# LLM: 有搜索入口才折叠；没有搜索入口的受限叶子必须直接拿到全部原授权工具。
# 函数用途: 验证后台 allowlist 与 presentation 相互独立。
def test_allowed_snapshot_can_defer_but_leaf_without_search_stays_direct(registry):
    scoped = registry.runtime_snapshot(allowed_tools=["tool_search", "read_file", "scripts"])
    scoped = replace(scoped, presentation_deferred_names=frozenset({"scripts"}))
    visible = registry.model_visible_specs(runtime_snapshot=scoped, allowed_tools=list(scoped.allowed_tools))
    assert {spec.name for spec in visible} == {"tool_search", "read_file"}
    loaded = registry.model_visible_specs(runtime_snapshot=scoped, loaded_tool_names=("scripts",))
    assert [spec.name for spec in loaded][-1] == "scripts"
    leaf = registry.runtime_snapshot(allowed_tools=["read_file", "scripts"])
    assert {spec.name for spec in registry.model_visible_specs(runtime_snapshot=leaf)} == {"read_file", "scripts"}


# LLM: 调用方再收窄同一快照时，展示与发现入口也必须取实际 Schema 子集，不能藏起唯一授权工具。
# 函数用途: 验证完整快照加窄 allowlist 的叶子仍直接拿到工具。
def test_narrowed_full_snapshot_without_search_does_not_hide_authorized_tools(registry):
    snapshot = registry.runtime_snapshot()
    visible = registry.model_visible_specs(allowed_tools=["scripts"], runtime_snapshot=snapshot)
    assert [spec.name for spec in visible] == ["scripts"]


# LLM: 同一名字既被显式加载又有模糊弱命中时只能有一个最终状态，不重复计数或要求再次加载。
# 函数用途: 验证混合 names/query 不产生重复的待加载候选。
def test_explicit_name_is_not_duplicated_in_weak_candidates(registry):
    spec = make_test_model_spec("weak_probe", description="用于琥珀能力", category="testing")
    spec = replace(spec, hints=ToolModelHints(category="testing", default_deferred=True, deferred_summary="用途"))
    registry.register(type("Probe", (BaseTool,), {"model_spec": spec, "runtime_policy": ToolSearchTool.runtime_policy})())
    result = registry.tools["tool_search"].execute({"query": "琥珀", "names": ["weak_probe"]})
    live = json.loads(result.result_envelope["tool_output_policy"]["live_prompt_output"])
    assert result.result_envelope["tool_search"]["loaded_tool_names"] == ["weak_probe"]
    assert live["matched_count"] == 1
    assert not live["candidates"]


def _dry_run_registry(root: Path, *, owner_scope_root: str = "") -> ToolRegistry:
    return ToolRegistry(
        ToolRegistryParams(
            workspace_root=root,
            max_chars=6000,
            max_entries=200,
            max_matches=50,
            web_max_chars=12000,
            http_timeout=30,
            catalog_limit=20,
            retrieval_limit=3,
            vector_search_enabled=False,
            shell_tool_timeout=30,
            shell_tool_output_max_chars=200,
            owner_scope_root=owner_scope_root,
            operation_store_required=False,
        )
    )


def _controlled_exec_grant(root: Path) -> dict[str, object]:
    return {
        "grant_id": "grant-real-dry-run",
        "request_id": "req-real-dry-run",
        "run_id": "run-real-dry-run",
        "command_allowlist": ["pwd"],
        "path_scope": [str(root)],
        "network_scope": [],
        "output_budget": {"stdout_bytes": 200, "stderr_bytes": 200},
        "risk_level": "low",
    }


def test_tools_where_derives_builtin_facets_without_granting_tools(registry) -> None:
    assert registry.tools_where(lambda policy: policy.writes_files) == {"write_file", "edit_file", "apply_patch"}
    assert registry.tools_where(lambda policy: policy.streams_file_content) == {"write_file"}
    assert registry.tools_where(lambda policy: policy.executes_commands) == {"run_command", "terminal_session"}
    snapshot = registry.runtime_snapshot(allowed_tools=["read_file"])
    assert snapshot.runtime("write_file") is None


class _DeclaredWriter(BaseTool):
    model_spec = make_test_model_spec("extension_writer", input_schema={
        "type": "object",
        "properties": {"destination": {"type": "string"}, "body": {"type": "string"}},
        "required": ["destination", "body"],
        "additionalProperties": False,
    })
    runtime_policy = replace(
        make_test_runtime_policy("mutating"),
        file_write=FileWritePolicy(path_parameter="destination", streamed_content_parameter="body"),
    )

    def __init__(self) -> None:
        self.calls = 0

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        self.calls += 1
        return ToolHandlerOutcome(self.model_spec.name, True, "called")


def test_registered_file_writer_uses_declaration_for_task_write_boundary(tmp_path: Path) -> None:
    registry = _dry_run_registry(tmp_path)
    writer = _DeclaredWriter()
    registry.register(writer)
    assert writer.model_spec.name in registry.tools_where(lambda policy: policy.writes_files)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    for destination, ok in (("outside.txt", False), ("allowed/result.txt", True)):
        result = execute_registry_test_call(
            registry, writer.model_spec.name, {"destination": destination, "body": "payload"},
            allowed_tools=[writer.model_spec.name], write_boundary={"allowed_write_roots": [str(allowed)]},
            call_id=f"call-{ok}",
        )
        assert result.ok is ok
        if not ok:
            assert result.error_code == "WRITE_FORBIDDEN"
            assert result.effect_outcome == "not_started"
            assert writer.calls == 0
    assert writer.calls == 1


def test_declared_file_scope_denies_before_asking_for_approval(tmp_path: Path) -> None:
    registry = _dry_run_registry(tmp_path)
    writer = _DeclaredWriter()
    writer.runtime_policy = replace(writer.runtime_policy, approval_policy=ApprovalPolicy("always"))
    registry.register(writer)
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    for destination, error_code in (("outside.txt", "WRITE_FORBIDDEN"), ("allowed/result.txt", "APPROVAL_REQUIRED")):
        result = execute_registry_test_call(
            registry, writer.model_spec.name, {"destination": destination, "body": "payload"},
            allowed_tools=[writer.model_spec.name], write_boundary={"allowed_write_roots": [str(allowed)]},
            call_id=error_code,
        )
        assert result.ok is False
        assert result.error_code == error_code
        assert result.effect_outcome == "not_started"
    assert writer.calls == 0


class _OptionalFileWriter(BaseTool):
    model_spec = make_test_model_spec("optional_file_writer", input_schema={
        "type": "object",
        "properties": {
            "destination": {"type": "string"},
            "patch": {"type": "string"},
            "action": {"enum": ["write", "inspect"]},
        },
        "additionalProperties": False,
    })

    def __init__(self, root: Path, *, approval_mode: str = "dangerous", target: str = "destination") -> None:
        self.root = root
        file_write = FileWritePolicy(patch_parameter=target) if target == "patch" else FileWritePolicy(path_parameter=target)
        self.runtime_policy = replace(
            make_test_runtime_policy(
                "mutating", effect_by_parameter=(("action", (("inspect", "read_only"),)),),
                approval_mode=approval_mode,
            ),
            file_write=file_write,
        )

    def execute(self, params: dict[str, object]) -> ToolHandlerOutcome:
        if params.get("action") != "inspect":
            output = self.root / (params.get("destination") or "implicit.txt")
            output.write_text("handler ran", encoding="utf-8")
        return ToolHandlerOutcome(self.model_spec.name, True, "called")


@pytest.mark.parametrize("boundary", [None, {"allowed_write_roots": []}])
@pytest.mark.parametrize(("target", "arguments"), [
    ("destination", {}),
    ("destination", {"destination": " "}),
    ("patch", {"patch": "*** Begin Patch\n*** End Patch"}),
])
def test_optional_writer_requires_target_before_pending(tmp_path, boundary, target, arguments) -> None:
    registry = _dry_run_registry(tmp_path)
    writer = _OptionalFileWriter(tmp_path, approval_mode="always", target=target)
    registry.register(writer)
    tool_name = writer.model_spec.name
    snapshot = registry.runtime_snapshot(run_id="test-run")
    call = canonical_test_call(snapshot, tool_name, arguments)

    execution = registry.execute_tool(call, runtime_snapshot=snapshot, write_boundary=boundary)

    assert execution.result.error_code == "TOOL_INVALID_ARGUMENTS"
    assert execution.result.effect_outcome == "not_started"
    assert execution.result.metadata["error_details"]["parameter"] == target
    assert not execution.result.handler_executed
    assert "approval_pending" not in execution.states
    assert execution.decision.approval_request is None
    assert not (tmp_path / "implicit.txt").exists()


@pytest.mark.parametrize("boundary", [None, {"allowed_write_roots": []}])
@pytest.mark.parametrize("arguments", [{}, {"destination": None}, {"destination": 17}, {"destination": " "}])
def test_registry_dispatch_declines_unproved_file_write(tmp_path, boundary, arguments) -> None:
    registry = _dry_run_registry(tmp_path)
    writer = _OptionalFileWriter(tmp_path)
    registry.register(writer)
    name = writer.model_spec.name
    snapshot = registry.runtime_snapshot(run_id="test-run")
    result = invoke_registry_tool(RegistryToolInvokeRequest(
        tool_name=name, arguments=arguments, tools=registry.tools, workspace_root=tmp_path,
        workspace_roots=[tmp_path], allowed_tools=[name], write_boundary=boundary, runtime_snapshot=snapshot,
    ))

    assert result.error_code == "TOOL_INVALID_ARGUMENTS"
    assert result.effect_outcome == "not_started"
    assert not result.handler_executed
    assert not list(tmp_path.glob("*.txt"))


def test_optional_writer_preserves_read_only_action_and_host_target(tmp_path) -> None:
    registry = _dry_run_registry(tmp_path)
    writer = _OptionalFileWriter(tmp_path)
    writer.runtime_policy = replace(
        writer.runtime_policy,
        input_policy=replace(writer.runtime_policy.input_policy, trusted_parameter_bindings=(
            ("destination", TrustedParameterBinding(("write_boundary.host_destination",))),
        )),
    )
    registry.register(writer)
    name = writer.model_spec.name
    destination = tmp_path / "host.txt"
    boundary = {"allowed_write_roots": [], "host_destination": str(destination)}

    read = execute_registry_test_call(registry, name, {"action": "inspect"},
                                      write_boundary={"allowed_write_roots": []}, call_id="inspect")
    denied = execute_registry_test_call(registry, name, {}, write_boundary=boundary, call_id="denied")
    assert read.ok and read.handler_executed
    assert denied.error_code == "WRITE_FORBIDDEN" and not denied.handler_executed
    assert not destination.exists()

    allowed = execute_registry_test_call(
        registry, name, {}, write_boundary={**boundary, "allowed_write_roots": [str(tmp_path)]}, call_id="allowed",
    )
    assert allowed.ok and allowed.handler_executed
    assert destination.read_text(encoding="utf-8") == "handler ran"
    assert not (tmp_path / "implicit.txt").exists()


def test_declared_extension_target_respects_explicit_owner_wall(tmp_path) -> None:
    owner = tmp_path / "owner"
    owner.mkdir()
    registry = _dry_run_registry(owner, owner_scope_root=str(owner))
    writer = _OptionalFileWriter(owner)
    registry.register(writer)
    name = writer.model_spec.name
    target = tmp_path / "outside.txt"
    result = execute_registry_test_call(registry, name, {"destination": str(target)})
    assert result.error_code == "WRITE_FORBIDDEN" and not result.handler_executed
    assert result.effect_outcome == "not_started"
    assert not target.exists()

    snapshot = registry.runtime_snapshot(run_id="test-run")
    direct = invoke_registry_tool(RegistryToolInvokeRequest(
        tool_name=name, arguments={"destination": str(target)}, tools=registry.tools, workspace_root=owner,
        workspace_roots=[owner], allowed_tools=[name], write_boundary=None, runtime_snapshot=snapshot,
        owner_scope_root=str(owner),
    ))
    assert direct.error_code == "WRITE_FORBIDDEN" and not direct.handler_executed
    assert direct.effect_outcome == "not_started"
    assert not target.exists()


@pytest.mark.parametrize("replace_at", ["before_request", "while_pending", "after_policy", "unchanged"])
@pytest.mark.parametrize("target_kind", [
    "primary", "secondary_absolute", "secondary_relative", "secondary_alias", "secondary_traversal",
])
def test_frozen_writer_workspace_checked_before_approval_and_dispatch(tmp_path, replace_at, target_kind) -> None:
    project = tmp_path / "project"
    project.mkdir()
    target_root = project
    if target_kind != "primary":
        target_root = tmp_path / "secondary"
        target_root.mkdir()
    original = tmp_path / "original"
    registry = _dry_run_registry(project)
    writer = _OptionalFileWriter(project, approval_mode="always")
    registry.register(writer)
    name = writer.model_spec.name
    snapshot = registry.runtime_snapshot(run_id="test-run")
    allowed_root = target_root
    if target_kind == "secondary_traversal":
        allowed_root = tmp_path / "external"
        allowed_root.mkdir()
    target = allowed_root / "result.txt"
    if target_kind == "secondary_absolute":
        destination = str(target)
    elif target_kind == "secondary_relative":
        destination = str(Path("..") / target_root.name / target.name)
    elif target_kind == "secondary_traversal":
        destination = str(Path("..") / target_root.name / ".." / allowed_root.name / target.name)
    elif target_kind == "secondary_alias":
        alias = project / "alias"
        try:
            alias.symlink_to(target_root, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"无法创建目录符号链接（{type(exc).__name__}）")
        destination = str(Path(alias.name) / target.name)
    else:
        destination = target.name
    call = canonical_test_call(snapshot, name, {"destination": destination})
    workspace = freeze_workspace_ref(project, roots=(target_root,))
    boundary = {"workspace_ref": workspace.to_record(), "allowed_write_roots": [str(allowed_root)]}
    original_bytes = b"original workspace fixture\x00"
    destination_bytes = b"destination fixture\xff"
    (target_root / target.name).write_bytes(original_bytes)
    if allowed_root != target_root:
        target.write_bytes(destination_bytes)

    def replace_project(_call=None):
        target_root.rename(original)
        target_root.mkdir()
        if allowed_root == target_root:
            target.write_bytes(destination_bytes)

    if replace_at == "before_request":
        replace_project()
    pending = registry.execute_tool(call, runtime_snapshot=snapshot, write_boundary=boundary)
    if replace_at == "before_request":
        rejected = pending
    else:
        assert pending.result.error_code == "APPROVAL_REQUIRED"
        binding = {**pending.decision.approval_request, "approval_id": "test-approval", "status": "APPROVED"}
        if replace_at == "while_pending":
            replace_project()
        rejected = registry.execute_tool(
            call, runtime_snapshot=snapshot, write_boundary={**boundary, "approved_actions": [binding]},
            pre_handler_gate=replace_project if replace_at == "after_policy" else None,
        )
    if replace_at == "unchanged":
        assert rejected.result.ok and target.read_text(encoding="utf-8") == "handler ran"
        return
    if replace_at == "after_policy":
        assert rejected.decision.evidence["approval_applied"] is True
    assert "approval_pending" not in rejected.states
    assert rejected.decision.approval_request is None
    assert rejected.result.error_code == "PATH_OUTSIDE_WORKSPACE"
    assert rejected.result.effect_outcome == "not_started"
    assert not rejected.result.handler_executed
    assert target.read_bytes() == destination_bytes
    assert (original / target.name).read_bytes() == original_bytes


def test_frozen_workspace_accepts_revisiting_a_relative_alias(tmp_path: Path) -> None:
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    alias = tmp_path / "alias"
    intermediate = tmp_path / "intermediate"
    try:
        intermediate.symlink_to(Path(secondary.name), target_is_directory=True)
        alias.symlink_to(Path(intermediate.name), target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"无法创建目录符号链接（{type(exc).__name__}）")
    workspace = freeze_workspace_ref(tmp_path, roots=(secondary,))
    assert workspace is not None

    destination = workspace.root / alias.name / ".." / alias.name / "result.txt"

    assert not workspace.includes_replaced_root(destination)


def test_frozen_workspace_rejects_cyclic_aliases(tmp_path: Path) -> None:
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    first = tmp_path / "first"
    second = tmp_path / "second"
    try:
        first.symlink_to(second, target_is_directory=True)
        second.symlink_to(first, target_is_directory=True)
    except OSError as exc:
        pytest.skip(f"无法创建目录符号链接（{type(exc).__name__}）")
    workspace = freeze_workspace_ref(tmp_path, roots=(secondary,))
    assert workspace is not None

    with pytest.raises(ValueError, match="目标路径解析失败"):
        workspace.includes_replaced_root(workspace.root / first.name / "result.txt")


def test_frozen_workspace_checks_identity_of_intermediate_root(tmp_path: Path, monkeypatch) -> None:
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    result = tmp_path / "result.txt"
    original_bytes = b"identity check fixture"
    result.write_bytes(original_bytes)
    try:
        (tmp_path / "alias").symlink_to(secondary.name, target_is_directory=True)
        (secondary / "entry").symlink_to(Path("..") / result.name)
    except OSError as exc:
        pytest.skip(f"无法创建符号链接（{type(exc).__name__}）")
    workspace = freeze_workspace_ref(tmp_path, roots=(secondary,))
    assert workspace is not None
    device, inode = workspace.root_identities[1]
    stale = replace(workspace, root_identities=(workspace.root_identity, (device, inode + 1)))
    destination = workspace.root / "alias" / "entry"

    assert not workspace.includes_replaced_root(destination)
    assert stale.includes_replaced_root(destination)

    registry = _dry_run_registry(workspace.root)
    writer = _OptionalFileWriter(workspace.root, approval_mode="always")
    monkeypatch.setattr(writer, "execute", lambda _: pytest.fail("身份校验失效时不应执行 handler"))
    registry.register(writer)
    name = writer.model_spec.name
    snapshot = registry.runtime_snapshot(run_id="test-run")
    arguments = {"destination": str(destination.relative_to(workspace.root))}
    boundary = {"workspace_ref": stale.to_record(), "allowed_write_roots": [str(workspace.root)]}
    call = canonical_test_call(snapshot, name, arguments)

    pending = registry.execute_tool(call, runtime_snapshot=snapshot, write_boundary=boundary)
    assert pending.decision.approval_request is None
    assert "approval_pending" not in pending.states
    dispatch = invoke_registry_tool(RegistryToolInvokeRequest(
        tool_name=name, arguments=arguments, tools=registry.tools, workspace_root=workspace.root,
        workspace_roots=[workspace.root], allowed_tools=[name], write_boundary=boundary,
        runtime_snapshot=snapshot,
    ))
    for denied in (pending.result, dispatch):
        assert denied.error_code == "PATH_OUTSIDE_WORKSPACE"
        assert not denied.handler_executed
    assert pending.result.effect_outcome == "not_started"
    assert dispatch.result_envelope["side_effect"] == "not_started"
    assert dispatch.result_envelope["reason"] == "workspace_target_root_changed"
    assert result.read_bytes() == original_bytes


def test_frozen_workspace_limits_acyclic_link_expansion(tmp_path: Path) -> None:
    secondary = tmp_path / "secondary"
    secondary.mkdir()
    destination = secondary
    try:
        for step in range(41):
            alias = tmp_path / f"alias-{step}"
            alias.symlink_to(destination.name, target_is_directory=True)
            destination = alias
    except OSError as exc:
        pytest.skip(f"无法创建目录符号链接（{type(exc).__name__}）")
    workspace = freeze_workspace_ref(tmp_path, roots=(secondary,))
    assert workspace is not None

    with pytest.raises(ValueError, match="目标路径解析失败"):
        workspace.includes_replaced_root(destination / "result.txt")


@pytest.mark.parametrize(
    ("extended", "canonical"),
    [
        (r"\\?\C:\Work\Scope", r"c:\work\scope"),
        (r"\\?\UNC\Host\Share\Scope", r"\\host\share\scope"),
    ],
)
def test_frozen_workspace_matches_windows_namespace_aliases(extended, canonical) -> None:
    assert _workspace_path_key(PureWindowsPath(extended)) == PureWindowsPath(canonical)


def test_frozen_workspace_matches_native_posix_root_spelling() -> None:
    assert _workspace_path_key(PurePosixPath("//work/scope")) == PurePosixPath("/work/scope")


@pytest.mark.parametrize("target_kind", ["direct", "declared_traversal", "replacement_symlink"])
def test_frozen_writer_checks_declared_traversal_to_external_root(tmp_path: Path, target_kind: str) -> None:
    project = tmp_path / "project"
    secondary = tmp_path / "secondary"
    external = tmp_path / "external"
    for root in (project, secondary, external):
        root.mkdir()
    workspace = freeze_workspace_ref(project, roots=(secondary,))
    secondary.rename(tmp_path / "original")
    target = external / "result.txt"
    if target_kind == "replacement_symlink":
        try:
            secondary.symlink_to(external, target_is_directory=True)
        except OSError as exc:
            pytest.skip(f"无法创建目录符号链接（{type(exc).__name__}）")
        destination = Path("..") / secondary.name / target.name
    else:
        secondary.mkdir()
        prefix = secondary if target_kind == "declared_traversal" else Path()
        destination = prefix / ".." / external.name / target.name
    registry = _dry_run_registry(project)
    writer = _OptionalFileWriter(project)
    registry.register(writer)

    result = execute_registry_test_call(
        registry, writer.model_spec.name, {"destination": str(destination)},
        write_boundary={"workspace_ref": workspace.to_record(), "allowed_write_roots": [str(external)]},
    )

    if target_kind == "direct":
        assert result.ok and result.handler_executed
        assert target.read_text(encoding="utf-8") == "handler ran"
    else:
        assert result.error_code == "PATH_OUTSIDE_WORKSPACE"
        assert result.effect_outcome == "not_started" and not result.handler_executed
        assert not target.exists()


def test_runtime_rejects_file_target_absent_from_public_schema() -> None:
    writer = _DeclaredWriter()
    malformed = replace(writer.runtime_policy, file_write=FileWritePolicy(path_parameter="private_destination"))
    with pytest.raises(ValueError, match="extension_writer.private_destination"):
        ToolRuntime(writer.model_spec, malformed, writer)


def test_open_ended_file_writing_policy_controls_stream_and_final_abort(tmp_path: Path) -> None:
    from agent_py_agent.agent.agent_core.tool_stream import (
        LongToolContentStreamAbort,
        ToolBoundaryChunkFilter,
        long_write_response_abort,
    )

    registry = _dry_run_registry(tmp_path)
    writer = _DeclaredWriter()
    registry.register(writer)
    snapshot = registry.runtime_snapshot(allowed_tools=[writer.model_spec.name])
    text = '[TOOL_CALL]\n{"tool":"extension_writer","destination":"result.txt","body":"some content'
    boundary = ToolBoundaryChunkFilter(None, max_inline_content_chars=5, runtime_snapshot=snapshot)
    with pytest.raises(LongToolContentStreamAbort) as caught:
        boundary(text)
    final = long_write_response_abort(text, max_inline_content_chars=5, runtime_snapshot=snapshot)
    assert final is not None
    for abort in (caught.value, final):
        assert (abort.tool, abort.path, abort.content_parameter) == ("extension_writer", "result.txt", "body")
    assert writer.calls == 0


def test_real_tool_dry_run_accepts_actual_read_only_and_dry_run_wrapper_results(tmp_path: Path) -> None:
    (tmp_path / "input.txt").write_text("hello from real read_file wrapper\n", encoding="utf-8")
    test_registry = _dry_run_registry(tmp_path)
    read_result = execute_registry_test_call(
        test_registry,
        "read_file",
        {"path": "input.txt"},
        allowed_tools=["read_file"],
    )
    dry_run_result = execute_registry_test_call(
        test_registry,
        "controlled_exec",
        {"command": "pwd", "apply": False, "cwd": "."},
        allowed_tools=["controlled_exec"],
        write_boundary={
            "controlled_exec_grants": [
                _controlled_exec_grant(tmp_path),
            ]
        },
    )

    assert read_result.ok is True
    assert dry_run_result.ok is True
