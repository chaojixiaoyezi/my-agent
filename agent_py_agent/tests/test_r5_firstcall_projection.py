"""First-call projections must preserve prompt and budget bytes, including on invalidation."""
import hashlib
import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core import compact_request_recovery as recovery
from agent_py_agent.agent.agent_core import native_tool_protocol as native
from agent_py_agent.agent.agent_core import tool_model_generation as generation
from agent_py_agent.agent.capability import method_tree, router
from agent_py_agent.agent.capability.persona_repository import (
    PersonaDocumentSnapshot,
    PersonaLoadDiagnostic,
    PersonaRepository,
)
from agent_py_agent.agent.capability.skill_snapshot import SkillSnapshot, SkillSnapshotEntry
from agent_py_agent.agent.prompting_parts import builder
from agent_py_agent.agent.settings import AgentConfig


def _count(monkeypatch, module, name):
    calls = []
    original = getattr(module, name)

    def wrapper(*args, **kwargs):
        calls.append(name)
        return original(*args, **kwargs)

    monkeypatch.setattr(module, name, wrapper)
    return calls


def test_method_tree_reuses_only_identical_visible_skill_and_monitor_snapshot(monkeypatch):
    skill = router.CapabilityCard("skill:s", "skill", "alpha", "first", metadata={"stable_id": "owner:s"})
    script = router.CapabilityCard("script:p", "script", "collect", "collect")
    monitor = router.CapabilityCard("monitor:m", "monitor", "watch", "watch",
                                    metadata={"alias": "early", "refs": {"scripts": ["p"]}})
    catalog = router.CapabilityRouter(extra_cards=[skill, script, monitor])
    builds = _count(monkeypatch, method_tree, "build_method_tree")
    first = catalog.render_skill_metadata_index()
    assert "early" in first and "first" in first
    assert catalog.render_skill_metadata_index().encode() == first.encode()
    skill.description = "second"
    second = catalog.render_skill_metadata_index()
    assert "second" in second and second != first
    monitor.metadata["alias"] = "late"
    third = catalog.render_skill_metadata_index()
    assert "late" in third and third != second
    assert len(builds) == 3


def test_skill_only_revision_and_budget_are_not_aliased(monkeypatch):
    entry = SkillSnapshotEntry("owner:abc", "alpha", "short", "", "owner", "general", "v1")
    snapshot = SkillSnapshot((entry,), (), "a", "local/main", "")
    catalog = router.CapabilityRouter(skill_snapshot_provider=lambda: snapshot)
    calls = _count(monkeypatch, router, "_render_public_skill_metadata")
    first = catalog.render_skill_metadata_index(context_window_tokens=100000)
    assert catalog.render_skill_metadata_index(context_window_tokens=100000) == first
    snapshot = replace(snapshot, fingerprint="b", entries=(replace(entry, description="new", content_sha256="v2"),))
    assert "new" in catalog.render_skill_metadata_index(context_window_tokens=100000)
    catalog.render_skill_metadata_index(context_window_tokens=50000)
    assert len(calls) == 3


def test_persona_round_zero_reuses_only_render_not_permission_or_epoch(monkeypatch, tmp_path):
    repo = PersonaRepository(owner_home=tmp_path, soul_path=tmp_path / "soul", user_path=tmp_path / "user",
                             agents_path=tmp_path / "agents")
    current = PersonaDocumentSnapshot("user", "first", PersonaLoadDiagnostic("user", "ok", sha256="a"))
    monkeypatch.setattr(repo, "snapshot", lambda: {"user": current})
    prompt = builder.PromptBuilder(AgentConfig(prompt_files=[], home_context_enabled=True), tmp_path,
                                   persona_repository=repo)
    request = builder.PromptBuildRequest("hello", [], workspace_context_override="cwd: /fixture",
                                         clock_context_override="frozen", tools=builder.ToolSections(native_tool_use=True),
                                         thread_persona=builder.ThreadPersonaScope("sample", 0, "m", ("p", "native")))
    calls = _count(monkeypatch, builder, "_render_persona_sections")
    freezes = _count(monkeypatch, builder, "freeze_thread_persona")
    sections = prompt.prepare_stable_sections(request)
    saved = replace(request, stable_sections=sections)
    first = prompt.build(request=saved)
    assert "first" in first and prompt.build(request=saved).encode() == first.encode()
    current = replace(current, content="second", diagnostic=replace(current.diagnostic, sha256="b"))
    assert "second" in prompt.build(request=saved)
    assert (len(calls), len(freezes)) == (2, 4)


@pytest.mark.parametrize("changed", [False, True])
def test_recovery_selection_uses_exact_rendered_bytes(tmp_path, monkeypatch, changed):
    prompt = builder.PromptBuilder(AgentConfig(prompt_files=[], home_context_enabled=False), tmp_path)
    agent, params = SimpleNamespace(prompts=prompt), SimpleNamespace()
    request = builder.PromptBuildRequest("hello", [], workspace_context_override="cwd: /fixture",
                                         clock_context_override="frozen", tools=builder.ToolSections(native_tool_use=True))
    subject = recovery.PreparedCompactRecovery(agent, None, None, lambda p: p is params, lambda *args: None)
    calls = _count(monkeypatch, recovery, "render_prepared_prompt")
    text = subject.render(agent, params, request)
    assert text.encode() == prompt.build(request=request).encode()
    with pytest.raises(recovery.ConversationCompactError) as error:
        subject.select(agent, params, text + "!" if changed else text)
    assert error.value.code == ("COMPACT_REQUEST_PROJECTION_UNKNOWN" if changed else "COMPACT_SOURCE_CHANGED")
    assert len(calls) == 1


@pytest.mark.parametrize("tools", [[], [{"name": "α", "schema": {"z": True, "a": ["\n", 1.2]}}]])
def test_budget_reuses_packed_json_exactly(monkeypatch, tools):
    params = SimpleNamespace(_native_tools_memo={})
    request = SimpleNamespace(agent=SimpleNamespace(backend=object()), params=params)
    surface = native.NativeToolSurface(None, tuple(t["name"] for t in tools), (), native._pack_rendered_tools(tools), None)
    monkeypatch.setattr(native, "resolve_native_tool_surface", lambda *args: surface)
    monkeypatch.setattr(generation, "resolve_native_tool_surface", lambda *args: surface)
    monkeypatch.setattr(generation, "logical_model_call_id", lambda req: "call")
    monkeypatch.setattr(generation, "provider_system_instruction", lambda backend: system)
    copies = _count(monkeypatch, native.NativeToolSurface, "materialize")
    digests = []
    real = hashlib.sha256

    def counted(data):
        digests.append(data)
        return real(data)

    monkeypatch.setattr(generation, "hashlib", SimpleNamespace(sha256=counted))
    for system in ('system"金', 'system"金', "changed"):
        original = json.dumps(["call", tools or None, system], ensure_ascii=False, separators=(",", ":")).encode()
        assert generation._request_budget_input_identity(request) == real(original).hexdigest()
    assert (len(copies), len(digests)) == (0, 2)
