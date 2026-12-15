"""只用临时宿主、合成档案和本进程持有的回环 HTTP 服务；重建后端前只清掉 RAM。"""
from __future__ import annotations

import hashlib
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.agent_core.native_tool_protocol import (
    native_schema_presentation,
    select_tool_protocol,
)
from agent_py_agent.agent.backends import get_backend, http
from agent_py_agent.agent.contracts.model_call_ledger import ModelCallLedger
from agent_py_agent.agent.core import SimpleAgent
from agent_py_agent.agent.settings import AgentConfig
from agent_py_agent.agent.settings.model_profiles import (
    execute_model_profile_operation,
    selected_model_config,
)
from agent_py_agent.tests.test_b3_rework_provider_capability import _params, _Provider, _serve

_PROFILE = "63c9e8e7-7140-4e8d-9085-5c30ec3e7b89"
_OTHER = "60df2285-d3de-483d-ab1c-93968375c329"
_TRIPLE = ["native", "shallow", "off_list"]


def _forget_ram():
    # 不是用户撤销：模拟重启时没有实例、单飞和进程内 memo。
    with http._capability_probe_lock:
        http._capability_probe_entries.clear()
        http._capability_probe_miss_reasons.clear()


@contextmanager
def _owner(tmp_path, *, feishu=False, uid="fixture"):
    owner = dict(my_agent_owner_provider="feishu", my_agent_owner_kind="user", my_agent_owner_id=uid) if feishu else {}
    config = AgentConfig(my_agent_home=str(tmp_path / "home"), model_backend="echo", enable_plugins=False, **owner)
    agent = SimpleAgent(config, tmp_path / (uid if feishu else "local"))
    try:
        yield agent
    finally:
        agent.tools.close_mcp_clients()
        _forget_ram()


def _backend(owner, endpoint, *, profile=_PROFILE, model="test-model", token="synthetic-225", route="route-first",
             adapter="openai_compatible"):
    assert endpoint.startswith("http://127.0.0.1:")
    config = replace(owner.config, model_name=model, model_backend=adapter, api_base=endpoint, api_key=token,
                     model_custom_headers={"X-Route": route}, stream_enabled=False,
                     config_sources={"model_name": {"source": "owner_model_profile", "profile_id": profile}})
    return SimpleNamespace(backend=get_backend(adapter, config), config=config, home_paths=owner.home_paths,
                           _model_call_ledger=ModelCallLedger())


def _call(host, snapshot, run="test"):
    return select_tool_protocol(host, run_id=run, request_id=run, runtime_snapshot=snapshot)


def _proof(owner):
    records = list((Path(owner.home_paths.owner_home_dir) / "cache" / "probe-v1").glob("*.proof"))
    assert len(records) == 1
    return records[0]


@pytest.mark.parametrize("adapter", ["openai_compatible", "anthropic_compatible"])
def test_restart_restores_complete_positive_without_probe_or_renewal(tmp_path, adapter):
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        before = _backend(owner, endpoint, adapter=adapter)
        first = _call(before, snapshot, "before")
        assert provider.probes == _TRIPLE
        assert len([r for r in before._model_call_ledger.records() if r.is_probe and r.status == "finished"]) == 3
        _forget_ram()
        after = _backend(owner, endpoint, adapter=adapter)
        snapshot = owner.tools.runtime_snapshot(run_id="after")
        current = _call(after, snapshot, "after")
        assert provider.probes == _TRIPLE and not after._model_call_ledger.records()
        assert current.capability == first.capability and current.run_id == "after"
        assert native_schema_presentation(after, _params(snapshot, current)).pin_inline
        assert after.backend.generate("synthetic request").runtime_status == "ok"
        assert len(provider.business) == 1 and provider.probes == _TRIPLE
        path = _proof(owner)
        raw = path.read_bytes()
        assert path.stat().st_mode & 0o077 == 0 and len(raw) <= 128
        for value in ("synthetic-225", "route-first", endpoint, _PROFILE, http._credential_fingerprint(after.backend),
                      hashlib.sha256(b"synthetic-225").hexdigest()):
            assert value.encode() not in raw and value not in path.name
        stamp = path.stat().st_mtime_ns
        _forget_ram()
        _call(_backend(owner, endpoint, adapter=adapter), snapshot)
        assert path.stat().st_mtime_ns == stamp and provider.probes == _TRIPLE


@pytest.mark.parametrize(("mode", "reused"), [(0o755, True), (0o775, False), (0o757, False)])
def test_legacy_readable_private_dir_still_reuses_but_writable_one_does_not(tmp_path, mode, reused):
    # 真实 TUI owner（local/main）的 data/private_interactions 是早年建的 0755；飞书 owner 是 0700。
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        private = Path(owner.home_paths.owner_home_dir) / "data" / "private_interactions"
        private.mkdir(parents=True, exist_ok=True)
        private.chmod(mode)
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        _call(_backend(owner, endpoint), snapshot, "before")
        assert provider.probes == _TRIPLE
        _forget_ram()
        _call(_backend(owner, endpoint), owner.tools.runtime_snapshot(run_id="after"), "after")
        assert provider.probes == (_TRIPLE if reused else _TRIPLE * 2)


@pytest.mark.parametrize("change", ["profile", "model", "token", "route", "endpoint", "schema", "provider"])
def test_changed_identity_does_not_reuse_ram_or_disk(tmp_path, change):
    provider = _Provider()
    with _serve(provider) as endpoint, _serve(provider) as other, _owner(tmp_path) as owner:
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        _call(_backend(owner, endpoint), snapshot)
        assert provider.probes == _TRIPLE
        options = {"profile": {"profile": _OTHER}, "model": {"model": "another-model"}, "token": {"token": "rotated"},
                   "route": {"route": "changed-route"}, "provider": {"adapter": "anthropic_compatible"}}.get(change, {})
        if change == "schema":
            runtime = next(r for r in snapshot.runtimes if r.model_spec.name != "tool_search")
            schema = runtime.model_spec.input_schema
            changed = replace(runtime.model_spec, input_schema={**schema, "properties": {
                **schema["properties"], "probe_sample_field": {"type": "boolean"}}}, schema_hash="")
            snapshot = replace(snapshot, snapshot_hash="", runtimes=tuple(
                replace(r, model_spec=changed) if r is runtime else r for r in snapshot.runtimes))
        # 既不清现有 memo，也不删持久层；两层都必须区分新身份。
        _call(_backend(owner, other if change == "endpoint" else endpoint, **options), snapshot)
        assert provider.probes == _TRIPLE * 2


def test_private_profiles_are_owner_scoped_even_with_same_uuid_and_same_schema(tmp_path):
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as local, _owner(tmp_path, feishu=True) as other:
        snapshot = local.tools.runtime_snapshot(run_id="test")
        first = _backend(local, endpoint)
        _call(first, snapshot)
        second = _backend(other, endpoint)
        _call(second, snapshot)
        assert provider.probes == _TRIPLE * 2
        assert len(first._model_call_ledger.records()) == len(second._model_call_ledger.records()) == 3
        _forget_ram()
        _call(_backend(other, endpoint), snapshot)
        assert provider.probes == _TRIPLE * 2
        _proof(other).write_bytes(_proof(local).read_bytes())
        _forget_ram()
        _call(_backend(other, endpoint), snapshot)
        assert provider.probes == _TRIPLE * 3


@pytest.mark.parametrize("case", ["short", "tamper", "oversize", "expired", "future", "symlink", "hardlink", "mode"])
def test_untrusted_or_expired_proof_is_a_miss(tmp_path, monkeypatch, case):
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        _call(_backend(owner, endpoint), snapshot)
        path = _proof(owner)
        raw = path.read_bytes()
        if case in {"future", "expired"}:
            from agent_py_agent.agent.backends import probe_attestation
            now = probe_attestation.time()
            monkeypatch.setattr(probe_attestation, "time", lambda: now + (86410 if case == "expired" else -60))
        elif case == "mode":
            path.chmod(0o644)
        elif case in {"symlink", "hardlink"}:
            original = path.rename(tmp_path / "original.proof")
            if case == "symlink":
                path.symlink_to(original)
            else:
                path.hardlink_to(original)
        else:
            path.write_bytes({"short": raw[:3], "tamper": raw[:-1] + bytes([raw[-1] ^ 1]), "oversize": raw * 100}[case])
        _forget_ram()
        _call(_backend(owner, endpoint), snapshot)
        assert provider.probes == _TRIPLE * 2
        if case in {"symlink", "hardlink"}:
            assert original.read_bytes() == raw


def test_revocation_forgets_stored_evidence(tmp_path):
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        first = _backend(owner, endpoint)
        _call(first, snapshot)
        path = _proof(owner)
        raw = path.read_bytes()
        http.invalidate_capability_probe_memo(first.backend, reason="http_400_tool")
        # 迟到的同一份旧证明也不能在下一进程复活。
        path.write_bytes(raw)
        _forget_ram()
        _call(_backend(owner, endpoint), snapshot)
        assert provider.probes == _TRIPLE * 2


def test_incomplete_schema_evidence_is_never_promoted(tmp_path):
    provider = _Provider(off_list="wrong_nonce")
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        snapshot = owner.tools.runtime_snapshot(run_id="before")
        first = _call(_backend(owner, endpoint), snapshot)
        assert first.capability.off_list_calls == "unknown"
        _forget_ram()
        provider.off_list = "allow"
        current = _call(_backend(owner, endpoint), snapshot)
        assert current.capability.off_list_calls == "supported" and provider.probes.count("off_list") == 2


def test_already_published_shared_profile_keeps_one_ram_probe_and_two_ledgers(tmp_path):
    provider = _Provider()
    with (_serve(provider) as endpoint, _owner(tmp_path) as admin,
          _owner(tmp_path, feishu=True, uid="alpha") as alpha, _owner(tmp_path, feishu=True, uid="beta") as beta):
        assert execute_model_profile_operation(admin, "add", {"profile_id": _PROFILE, "profile": {
            "model_backend": "openai_compatible", "model_name": "test-model", "api_base": endpoint,
            "api_key": "fixture-shared", "model_context_window_tokens": 200000}})["ok"]
        assert execute_model_profile_operation(admin, "set_shared", {"profile_id": _PROFILE, "enabled": True})["ok"]

        def recipient(owner):
            config = selected_model_config(owner, profile_id="shared:" + _PROFILE)
            assert config.api_base == endpoint
            config = replace(config, stream_enabled=False)
            return SimpleNamespace(backend=get_backend(config.model_backend, config), config=config,
                                   home_paths=owner.home_paths, _model_call_ledger=ModelCallLedger())

        first, second = recipient(alpha), recipient(beta)
        snapshot = alpha.tools.runtime_snapshot(run_id="first")
        _call(first, snapshot, "first")
        _call(second, snapshot, "second")
        assert provider.probes == _TRIPLE
        assert len(first._model_call_ledger.records()) == 3 and not second._model_call_ledger.records()
        http.invalidate_capability_probe_memo(first.backend, reason="http_400_tool")
        _call(second, snapshot, "revalidate")
        assert provider.probes == _TRIPLE * 2
        assert len(second._model_call_ledger.records()) == 3
        for owner in (admin, alpha, beta):
            assert not (owner.home_paths.owner_home_dir / "cache" / "probe-v1").exists()


def test_native_only_receipt_never_certifies_schema(tmp_path):
    provider = _Provider()
    with _serve(provider) as endpoint, _owner(tmp_path) as owner:
        first = _call(_backend(owner, endpoint), None)
        assert first.capability.native_supported and not first.capability.schema_evidence
        _forget_ram()
        current = _call(_backend(owner, endpoint), None, "another")
        assert provider.probes == ["native"]
        assert current.capability.shallow_schema == current.capability.off_list_calls == "unknown"
        assert not current.capability.schema_evidence
