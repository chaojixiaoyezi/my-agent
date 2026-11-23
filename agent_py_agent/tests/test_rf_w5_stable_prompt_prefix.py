"""RF-W5：稳定提示前缀逐 run 冻结、展示目录不随 5 秒复核翻转、逐组件缓存诊断（只有摘要）。"""

from __future__ import annotations

import hashlib
import json
import logging
import random
import time
from dataclasses import replace
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from agent_py_agent.agent.agent_core._runtime_params import ToolLoopExecuteParams
from agent_py_agent.agent.agent_core.compact_request_recovery import _summary_surface
from agent_py_agent.agent.agent_core.runtime import loop_support
from agent_py_agent.agent.agent_core.tool_model_generation import _prompt_system_components
from agent_py_agent.agent.agent_core.tool_request_projection import tool_loop_prompt_request
from agent_py_agent.agent.assets import workspace_assets as wa
from agent_py_agent.agent.assets.descriptor import AssetDescriptor
from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.backends import gateway_helpers
from agent_py_agent.agent.backends import responses_websocket as ws
from agent_py_agent.agent.backends.cache_diagnostics import (
    SYSTEM_COMPONENT_NAMES,
    change_codes,
    compare_request_surfaces,
    request_surface,
)
from agent_py_agent.agent.backends.gateway_helpers import (
    GatewayRequest,
    current_observer_system_components,
    provider_attempt_observer,
)
from agent_py_agent.agent.backends.openai_chat import _openai_messages_from_native
from agent_py_agent.agent.capability import decision_candidates
from agent_py_agent.agent.capability.method_tree import build_method_tree, render_method_catalog
from agent_py_agent.agent.capability.router import (
    _APPROX_BYTES_PER_TOKEN,
    _SKILL_METADATA_HEADER,
    _SKILL_USAGE_INSTRUCTIONS,
)
from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallLedger,
    ModelCallProviderAttemptParams,
    ModelCallStartedParams,
)
from agent_py_agent.agent.conversation.model_metrics import (
    _add_cache_change_counts,
    public_cache_change_counts,
)
from agent_py_agent.agent.prompting_parts.builder import (
    _OWNER_WORKSPACE_ENVELOPE_MAX_CHARS,
    PromptBuilder,
    PromptBuildRequest,
    ToolSections,
    _bounded_owner_workspace_sections,
    render_prepared_prompt,
)
from agent_py_agent.agent.prompting_parts.cache_layout import prompt_cache_layout
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.tooling.runtime_contracts import (
    ProviderToolCapability,
    ToolProtocolSnapshot,
)

_EXPECTED_COMPONENTS = ["system_prompt", "owner_scope", "dynamic.prompt_files", "dynamic.persona",
                        "dynamic.skill_index", "tool_catalog"]


def _await_refresh_idle(timeout=15.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        with wa._CATALOG_LOCK:
            if not wa._CATALOG_REFRESH_PENDING and wa._CATALOG_REFRESH_WORKER is None:
                return
        time.sleep(0.01)
    pytest.fail("后台目录刷新没有在期限内收尾")


def _clear_catalogs():
    with wa._CATALOG_LOCK:
        wa._CATALOG_SNAPSHOTS.clear()


@pytest.fixture(autouse=True)
def _fresh_catalogs():
    _await_refresh_idle()
    _clear_catalogs()
    yield
    _await_refresh_idle()
    _clear_catalogs()


def _home(tmp_path):
    home = tmp_path / "owner"
    home.mkdir()
    ScriptStore(home).save_script(AssetDescriptor("collect", "script", "collect"), "print('x')\n")
    return home


def _age(kind="script", seconds=10.0):
    """把已提交条目的核验时刻推回 seconds 秒，模拟超过 5 秒复核窗口。"""
    with wa._CATALOG_LOCK:
        for key, entry in list(wa._CATALOG_SNAPSHOTS.items()):
            if key[1] == kind:
                wa._CATALOG_SNAPSHOTS[key] = (entry[0], entry[1], entry[2] - seconds, entry[3])


def _head_stored_method_descriptors(home):
    """279a7b9 的读法（对照）：严格 catalog_assets，超龄/待提交/冷态时整类跳过。"""
    overlay = wa.WorkspaceAssetOverlay(None, owner_home=home)
    rows = []
    for kind in ("script", "workflow"):
        try:
            rows.extend(overlay.catalog_assets(kind))
        except (wa.AssetCatalogInitializing, wa.AssetCatalogPending):
            continue
    return rows


class _CatalogRouter:
    """真实方法描述符 + 真实方法目录渲染；head=True 时换成 279a7b9 的严格读法作对照。"""

    def __init__(self, home, *, head=False):
        self.home, self.head = home, head

    def render_skill_metadata_index(self, **_options):
        rows = (_head_stored_method_descriptors(self.home) if self.head
                else decision_candidates._stored_method_descriptors(self.home))
        tree = build_method_tree(rows)
        if not any(node["kind"] in {"workflow", "script"} for node in tree["nodes"].values()):
            return ""
        return render_method_catalog(rows, skill_usage_instructions=_SKILL_USAGE_INSTRUCTIONS,
                                     skill_header=_SKILL_METADATA_HEADER,
                                     bytes_per_token=_APPROX_BYTES_PER_TOKEN)["text"]


def _builder(root, router, config=None):
    builder = PromptBuilder(config or AgentConfig(prompt_files=[]), root)
    builder.capability_router = router
    return builder


def _request(**changes):
    fields = dict(user_prompt="整理今天的数据", memories=[], context_scope="default",
                  workspace_context_override="cwd: /work",
                  tools=ToolSections(native_tool_use=True, tool_catalog_section="# Tools\n- scripts: 运行已保存脚本"))
    fields.update(changes)
    return PromptBuildRequest(**fields)


def _stable_prefix(builder, request):
    layout = prompt_cache_layout(builder.build(request=request))
    assert layout is not None
    return layout.stable_prefix


def _sha(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ---- T5.1 复现翻转 -----------------------------------------------------------------


def test_t51_stable_prefix_identical_while_catalog_ages_pends_and_refreshes(tmp_path):
    home = _home(tmp_path)
    live = _builder(tmp_path, _CatalogRouter(home))
    head = _builder(tmp_path, _CatalogRouter(home, head=True))
    batch = home / wa._BATCH_FILE
    rounds = []

    def observe(label):
        # 先跑对照：严格读在超龄/待提交时当场抛错，结果不受后台刷新竞速影响。
        rounds.append((label, _sha(_stable_prefix(head, _request())), _sha(_stable_prefix(live, _request()))))

    observe("fresh")
    for cycle in range(3):
        _age()
        observe(f"aged-{cycle}")
        # 每次改来源前先等后台刷新收尾：在途刷新若跨阶段落地，会在下一次 _age() 之后重新核验条目，
        # 让对照读法的预期轮次随调度抖动（机器繁忙时偶发）。被测的新读法不依赖这一步。
        _await_refresh_idle()
        batch.write_text("{}", encoding="utf-8")
        observe(f"pending-{cycle}")
        batch.unlink()
        _await_refresh_idle()
        _age()
        observe(f"aged-again-{cycle}")
        _await_refresh_idle()
        observe(f"refreshed-{cycle}")

    assert len({live_digest for _label, _head, live_digest in rounds}) == 1, rounds
    assert "collect" in _stable_prefix(live, _request())
    fresh_head = rounds[0][1]
    flipped = [label for label, head_digest, _live in rounds if head_digest != fresh_head]
    # 对照：279a7b9 读法在超龄与待提交轮次丢掉方法目录，system[1] 摘要随之翻转。
    assert flipped == [label for label, _h, _l in rounds if label.startswith(("aged", "pending"))], rounds


def test_t51_cold_catalog_gets_fixed_placeholder_and_execution_stays_strict(tmp_path, monkeypatch):
    home = _home(tmp_path)
    _clear_catalogs()  # 进程内冷态：脚本集合目录存在，但还没有提交条目
    real_refresh = wa._request_catalog_refresh
    monkeypatch.setattr(wa, "_request_catalog_refresh", lambda root, kind: None)  # 冷态断言期间不让后台抢先发布
    cold = decision_candidates._stored_method_descriptors(home)
    assert [row["id"] for row in cold] == ["script-catalog-warming"]
    assert cold[0]["metadata"] == {"catalog_placeholder": True}
    assert "collect" not in json.dumps(cold, ensure_ascii=False)
    with pytest.raises(wa.AssetCatalogInitializing):
        wa.WorkspaceAssetOverlay(None, owner_home=home).catalog_assets("script")
    monkeypatch.setattr(wa, "_request_catalog_refresh", real_refresh)
    wa.WorkspaceAssetOverlay(None, owner_home=home).committed_catalog_view("script")  # 冷读照常请求后台初始化
    _await_refresh_idle()
    warm = decision_candidates._stored_method_descriptors(home)
    assert [row["id"] for row in warm] == ["collect"]
    for rows in (cold, warm):  # has_methods 不因冷热翻转
        assert any(node["kind"] == "script" for node in build_method_tree(rows)["nodes"].values())


def test_t51_pending_batch_without_collection_is_empty_not_cold(tmp_path):
    home = _home(tmp_path)  # 只有 scripts 集合，没有 workflows 目录
    (home / wa._BATCH_FILE).write_text("{}", encoding="utf-8")
    view = wa.WorkspaceAssetOverlay(None, owner_home=home).committed_catalog_view("workflow")
    assert view == ([], True)
    rows, complete = wa.WorkspaceAssetOverlay(None, owner_home=home).committed_catalog_view("script")
    assert [row["id"] for row in rows] == ["collect"] and complete is True


def test_t51_monitor_badges_keep_last_committed_rows(tmp_path, monkeypatch):
    refreshes = []
    monkeypatch.setattr(wa, "_request_catalog_refresh", lambda root, kind: refreshes.append(kind))
    home = tmp_path / "owner"
    (home / "data" / "monitors").mkdir(parents=True)
    root = home.absolute()
    row = {"id": "price-watch", "kind": "monitor", "name": "price-watch", "summary": "盯价", "enabled": True}
    wa._remember_catalog(root, "monitor", wa._monitor_catalog_stamp(root), (row,))
    assert wa.committed_monitor_badges(root) == [row] == wa.committed_monitor_badges(root, allow_stale=True)
    _age("monitor")
    with pytest.raises(wa.AssetCatalogStale):
        wa.committed_monitor_badges(root)
    assert wa.committed_monitor_badges(root, allow_stale=True) == [row]
    assert refreshes == ["monitor", "monitor"], "展示读沿用旧行时仍须照常请求后台刷新"
    (home / wa._BATCH_FILE).write_text("{}", encoding="utf-8")
    with pytest.raises(wa.AssetCatalogPending):
        wa.committed_monitor_badges(root)
    assert wa.committed_monitor_badges(root, allow_stale=True) == [row]


# ---- T5.2 逐 run 冻结 ------------------------------------------------------------------


def test_t52_frozen_sections_ignore_midrun_changes_and_next_run_adopts_them(tmp_path):
    home = _home(tmp_path)
    prompt_file = tmp_path / "TEAM.md"
    prompt_file.write_text("团队约定 v1", encoding="utf-8")
    config = AgentConfig(prompt_files=[str(prompt_file)])
    builder = _builder(tmp_path, _CatalogRouter(home), config)
    request = _request()
    frozen = builder.prepare_stable_sections(request)
    first = _stable_prefix(builder, replace(request, stable_sections=frozen))
    assert _stable_prefix(builder, request) == first, "冻结段与逐轮旧路径在输入不变时逐字节一致"
    assert "团队约定 v1" in first and "collect" in first

    prompt_file.write_text("团队约定 v2（运行中修改）", encoding="utf-8")
    config.system_prompt = (config.system_prompt or "") + "\n\n运行中追加的系统指令"
    ScriptStore(home).save_script(AssetDescriptor("report", "script", "report"), "print('y')\n")
    for _ in range(3):
        assert _stable_prefix(builder, replace(request, stable_sections=frozen)) == first

    later = _stable_prefix(builder, replace(request, stable_sections=builder.prepare_stable_sections(request)))
    assert "团队约定 v2（运行中修改）" in later and "运行中追加的系统指令" in later and "report" in later
    assert _stable_prefix(builder, request) == later


def _loop_params(**changes):
    params = ToolLoopExecuteParams(
        user_prompt="整理今天的数据", memories=[], runtime_injections=[], prompt_files=[],
        tool_catalog_section="# Tools\n- scripts: 运行已保存脚本", tool_recommendations_section="",
        tool_context=[], effective_on_chunk=None, allowed_tools=["scripts"], write_boundary=None,
        task_attributes=None, request_id="req-w5", run_id="run-w5", task_id="run-w5",
        one_shot_tool_calls=set(), executed_tools=[], archive_tool_calls=[], attempt_id="att-w5",
        tool_protocol_snapshot=ToolProtocolSnapshot(
            "run-w5", "native", ProviderToolCapability("test", "local://w5", "test", False, True, "test")),
    )
    return replace(params, **changes)


def test_t52_seed_freezes_once_and_custom_or_failing_builders_keep_per_round_path(tmp_path, caplog):
    home = _home(tmp_path)
    builder = _builder(tmp_path, _CatalogRouter(home))
    agent = SimpleNamespace(prompts=builder, conversation_store=None, config=builder.config)
    params = _loop_params()
    frozen = loop_support._with_stable_prompt_sections(agent, params)
    assert params.stable_prompt_sections is None
    expected = builder.prepare_stable_sections(
        tool_loop_prompt_request(params, runtime_injections=(), workspace_context=None, execution_facts=""))
    assert frozen.stable_prompt_sections == expected
    assert tool_loop_prompt_request(frozen, runtime_injections=(), workspace_context=None,
                                    execution_facts="").stable_sections is frozen.stable_prompt_sections

    class _CustomBuilder(PromptBuilder):
        def build(self, *args, **kwargs):
            return super().build(*args, **kwargs)

    custom = SimpleNamespace(prompts=_CustomBuilder(AgentConfig(prompt_files=[]), tmp_path), conversation_store=None)
    assert loop_support._with_stable_prompt_sections(custom, params) is params

    def _vanished(request):
        raise OSError("提示文件在准备时消失")

    builder.prepare_stable_sections = _vanished
    with caplog.at_level(logging.WARNING, logger=loop_support.__name__):
        assert loop_support._with_stable_prompt_sections(agent, params) is params
    assert "PROMPT_STABLE_SECTIONS_UNAVAILABLE fallback=per_round" in caplog.text


# ---- T5.3 Compact 投影与实时请求 ------------------------------------------------------------


def test_t53_compact_summary_surface_matches_live_request_bytes(tmp_path):
    home = _home(tmp_path)
    builder = _builder(tmp_path, _CatalogRouter(home))
    request = _request()
    frozen = builder.prepare_stable_sections(request)
    live_first = _stable_prefix(builder, replace(request, stable_sections=frozen))
    # run 之外的会话级 Compact 投影走旧路径：输入不变时与冻结前缀逐字节一致。
    assert _stable_prefix(builder, request) == live_first
    ScriptStore(home).save_script(AssetDescriptor("report", "script", "report"), "print('y')\n")
    _age()
    prepared = builder.prepare_render_input(replace(request, stable_sections=frozen,
                                                    clock_context_override="current_local_time: 2026-11-22T10:07"))
    live = prompt_cache_layout(render_prepared_prompt(prepared)).stable_prefix
    surface = _summary_surface(SimpleNamespace(prompt_input=prepared, native_tools=None, system_instruction=""))
    assert surface.stable_prompt_prefix == live == live_first
    assert prepared.stable_components == tuple(
        (name, digest) for name, digest in _prompt_system_components(render_prepared_prompt(prepared)))


# ---- T5.4 request_surface.v3 -----------------------------------------------------------


def _components(**overrides):
    base = {name: hashlib.sha256(name.encode()).hexdigest()[:16] for name in SYSTEM_COMPONENT_NAMES}
    base.update(overrides)
    return tuple(base.items())


def _payload(system_text="稳定前缀正文 SECRET-BODY", *, marker=True):
    block = {"type": "text", "text": system_text}
    if marker:
        block["cache_control"] = {"type": "ephemeral"}
    return {"model": "m", "system": [{"type": "text", "text": "provider"}, block],
            "messages": [{"role": "user", "content": "hi"}], "tools": []}


def test_t54_request_surface_v3_carries_whitelisted_digests_only():
    noisy = (*_components(), ("bogus", "0123456789abcdef"), ("owner_scope", "NOT-A-HEX-DIGEST"),
             ("tool_catalog", "abc"), "junk", ("a", "b", "c"))
    surface = request_surface(_payload(), "https://endpoint.invalid", system_components=noisy)
    plain = request_surface(_payload(), "https://endpoint.invalid")
    assert surface["schema"] == "request_surface.v3" and plain["schema"] == "request_surface.v2"
    assert list(surface["system_components"]) == list(SYSTEM_COMPONENT_NAMES)
    assert surface["system_components"] == dict(_components()) and len(surface["system_components"]) <= 8
    assert "SECRET-BODY" not in json.dumps(surface, ensure_ascii=False)
    # S1-6（V2-W10）：v2 请求面另记组件不可比的白名单原因码，其余字段与 v3 的 v2 部分逐项一致。
    assert {key: value for key, value in surface.items()
            if key not in {"schema", "system_components", "system_text_digest"}} == {
        key: value for key, value in plain.items() if key not in {"schema", "components_unavailable_reason"}}
    assert plain["components_unavailable_reason"] == "components_not_provided"
    assert "system_components" not in plain and "system_text_digest" not in plain


def test_t54_compare_names_changed_component_counts_it_and_v2_v3_components_not_comparable():
    old = request_surface(_payload(), "e", system_components=_components())
    new = request_surface(_payload("稳定前缀正文 changed"), "e",
                          system_components=_components(owner_scope="fedcba9876543210"))
    diag = compare_request_surfaces(old, new)
    assert diag["comparable"] is True and diag["system_components_comparable"] is True
    assert diag["system_component_changes"] == ["owner_scope"] and diag["changes"] == ["system_changed"]
    assert diag["cache_control_only_system_changed"] is False

    moved = compare_request_surfaces(old, request_surface(_payload(marker=False), "e", system_components=_components()))
    assert moved["changes"] == ["system_changed"] and moved["system_component_changes"] == []
    assert moved["cache_control_only_system_changed"] is True

    v2 = request_surface(_payload(), "e")
    for previous, current in ((v2, old), (old, v2)):
        mixed = compare_request_surfaces(previous, current)
        assert mixed["comparable"] is True and mixed["changes"] == []
        assert mixed["system_components_comparable"] is False and "system_component_changes" not in mixed
    # S1-6（V2-W10）：两边都是 v2 时也一律给出可比位与原因，不再省略。
    both_v2 = compare_request_surfaces(v2, v2)
    assert both_v2["system_components_comparable"] is False
    assert both_v2["components_unavailable_reason"] == "components_not_provided"

    counts = _add_cache_change_counts({"system_component:owner_scope": 2}, diag)
    assert counts == {"system_component:owner_scope": 3, "system_changed": 1, "system_components_comparable_calls": 1}
    assert public_cache_change_counts(counts) == counts
    assert {f"system_component:{name}" for name in SYSTEM_COMPONENT_NAMES} <= set(change_codes())
    assert _add_cache_change_counts({}, {"changes": [], "system_component_changes": ["bogus", 3, None]}) == {}


def test_t54_ledger_baseline_matches_thread_and_purpose_with_legacy_fallback():
    ledger = ModelCallLedger()

    def call(call_id, surface, **metadata):
        ledger.started(ModelCallStartedParams(call_id, "fixture", "m", 100, run_id="run-1",
                                              metadata={"thread_id": "thread-1", **metadata}))
        record = ledger.provider_attempt(ModelCallProviderAttemptParams(
            call_id, f"att-{call_id}", "started", request_surface=surface))
        return record.metadata["cache_diagnostic"]

    main = request_surface(_payload("主对话前缀"), "e", system_components=_components())
    compact = request_surface(_payload("压缩摘要前缀"), "e",
                              system_components=_components(system_prompt="1111111111111111"))
    assert call("main-1", main, purpose="main")["baseline_available"] is False
    assert call("aux-1", compact, purpose="compact", auxiliary=True)["baseline_available"] is False
    second = call("main-2", main, purpose="main")
    assert second["baseline_available"] is True and second["changes"] == []
    assert second["system_component_changes"] == []
    assert call("aux-2", compact, purpose="compact", auxiliary=True)["changes"] == []
    legacy = call("legacy-1", main)  # 当前记录没登记用途：沿用旧规则，取同线程最近一条（aux-2）
    assert legacy["changes"] == ["system_changed"] and legacy["system_component_changes"] == ["system_prompt"]


def test_t54_observer_carries_components_to_http_and_websocket_attempts():
    comps = _components()
    assert current_observer_system_components() == ()
    events = []

    class _FakeResp(BytesIO):
        status = 200
        headers = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            self.close()

    request = GatewayRequest(api_base="https://api.example.invalid", api_key="synthetic-key", path="/v1/messages",
                             payload=_payload(), headers={"Content-Type": "application/json"}, timeout=10.0)
    ws_request = GatewayRequest(api_base="https://api.example.invalid", api_key="synthetic-key",
                                path="/v1/responses", payload={"model": "m", "stream": True, "input": []},
                                headers={"Content-Type": "application/json"}, timeout=10.0)
    with patch("agent_py_agent.agent.backends.gateway_helpers._gateway_urlopen",
               return_value=_FakeResp(b'{"ok": true}')):
        with provider_attempt_observer(events.append, cache_diagnostics=True, system_components=comps):
            assert current_observer_system_components() == comps
            with provider_attempt_observer(lambda _event: None, cache_diagnostics=True):
                assert current_observer_system_components() == ()
            assert current_observer_system_components() == comps
            gateway_helpers.post_json(request)
            ws_event = ws._attempt_event(ws_request, 1)
    assert current_observer_system_components() == ()
    started = next(event for event in events if event.get("status") == "started")
    for surface in (started["request_surface"], ws_event["request_surface"]):
        assert surface["schema"] == "request_surface.v3" and surface["system_components"] == dict(comps)


def test_t54_prompt_components_come_from_layout_and_follow_real_content(tmp_path):
    home = _home(tmp_path)
    builder = _builder(tmp_path, _CatalogRouter(home))
    before = _prompt_system_components(builder.build(request=_request()))
    assert [name for name, _digest in before] == _EXPECTED_COMPONENTS
    assert set(_EXPECTED_COMPONENTS) == set(SYSTEM_COMPONENT_NAMES)
    assert _prompt_system_components("纯文本提示") == ()
    ScriptStore(home).save_script(AssetDescriptor("report", "script", "report"), "print('y')\n")
    after = dict(_prompt_system_components(builder.build(request=_request())))
    assert sorted(name for name, digest in before if after[name] != digest) == ["dynamic.skill_index"]


# ---- T5.5 openai_chat（DeepSeek）布局 ---------------------------------------------------------


def test_t55_openai_chat_first_message_and_history_prefix_stable_over_20_rounds(tmp_path):
    home = _home(tmp_path)
    builder = _builder(tmp_path, _CatalogRouter(home))
    request = _request()
    frozen = builder.prepare_stable_sections(request)
    batch = home / wa._BATCH_FILE
    history, previous = [], None
    for round_no in range(20):
        if round_no in {4, 11}:
            _age()
        if round_no == 8:
            batch.write_text("{}", encoding="utf-8")
        if round_no == 10:
            batch.unlink()
        if round_no == 15:
            ScriptStore(home).save_script(AssetDescriptor("later", "script", "later"), "print(1)\n")
        prompt = builder.build(request=replace(
            request, stable_sections=frozen,
            clock_context_override=f"current_local_time: 2026-11-22T10:{round_no:02d}"))
        messages = _openai_messages_from_native(history, initial_user_prompt=prompt,
                                                system_instruction="provider instruction")
        assert messages[0]["role"] == "system"
        if previous is not None:
            assert messages[0] == previous[0], round_no
            assert messages[:len(previous) - 1] == previous[:len(previous) - 1], round_no
        previous = messages
        history = [*history, {"role": "assistant", "content": [{"type": "text", "text": f"第 {round_no} 轮答复"}]},
                   {"role": "user", "content": [{"type": "text", "text": f"第 {round_no} 轮补充"}]}]


# ---- T5.6 信封性质 ----------------------------------------------------------------------


@pytest.mark.parametrize("seed", range(6))
def test_t56_owner_truncation_never_depends_on_workspace_length(seed):
    rng = random.Random(seed)
    owner = "".join(rng.choice("所有者规则ABCxyz\n") for _ in range(rng.randint(2_000, 9_000)))
    budget = _OWNER_WORKSPACE_ENVELOPE_MAX_CHARS - len("# Owner Scope\n\n\n# Workspace Context\n\n\n")
    owners = set()
    for ws_len in (1, 10, 500, 1_499, 1_500, 3_000, 4_500, 6_000, 12_000, rng.randint(1, 20_000)):
        workspace = "cwd: /work\n" + "w" * ws_len
        bounded_owner, bounded_workspace = _bounded_owner_workspace_sections(owner, workspace)
        owners.add(bounded_owner)
        assert len(bounded_owner) + len(bounded_workspace) <= budget
        assert bounded_workspace.startswith("cwd: /work")
    assert len(owners) == 1
