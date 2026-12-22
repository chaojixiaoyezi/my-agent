# LLM: 只用配置与fake进程边界核拓扑来源，不启动Agent、服务、模型或工具。
# 模块用途: 防止worker count回落、private Namespace覆盖及服务选错配置。
import json
from argparse import Namespace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from agent_py_agent.agent.settings import AgentConfig, load_config
from agent_py_agent.agent.settings.parameter_registry import parameter_registry
from agent_py_agent.cli import common, gateway_process, gateway_service


def _config(tmp_path, count=None):
    path = tmp_path / "chosen.yaml"
    lines = ["model_backend: echo", f'my_agent_home: "{tmp_path / "home"}"']
    if count is not None:
        lines.append(f"gateway_worker_process_count: {count}")
    path.write_text("\n".join(lines) + "\n")
    return path


@pytest.mark.parametrize("value", [0, 1, 2, 17])
def test_retired_yaml_key_does_not_change_the_public_config(tmp_path, value):
    config = load_config(_config(tmp_path, value))
    assert Path(config.my_agent_home) == tmp_path / "home"
    assert not hasattr(config, "gateway_worker_process_count")


@pytest.mark.parametrize("value", [True, False, -1, 1.0, "2", None, []])
def test_invalid_programmatic_config_is_rejected(value):
    with pytest.raises(TypeError, match="gateway_worker_process_count"):
        AgentConfig(gateway_worker_process_count=value)


def test_default_and_parameter_registry_are_host_boundary(tmp_path):
    assert not hasattr(load_config(_config(tmp_path)), "gateway_worker_process_count")
    assert "gateway_worker_process_count" not in parameter_registry()


def test_public_freeze_ignores_injected_count_and_config(tmp_path):
    path = _config(tmp_path, 2)
    forgery = AgentConfig(my_agent_home=str(tmp_path / "forged"))
    args = Namespace(config=path, workspace_root="", _gateway_frozen_config=forgery)
    frozen = common.frozen_gateway_arguments(args)
    assert Path(frozen._gateway_frozen_config.my_agent_home) == tmp_path / "home"
    assert args._gateway_frozen_config is forgery


def test_public_run_ignores_retired_yaml_count_and_enters_under_lifecycle_lock(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    path = _config(tmp_path, 2)
    seen = []
    monkeypatch.setattr(gateway_process, "mark_hosting_gateway_process", lambda: None)
    monkeypatch.setattr(gateway_process, "wait_for_predecessor_exit", lambda _: True)
    monkeypatch.setattr(common, "cold_gateway_paths", lambda _: gateway_paths_from_root(tmp_path / "gateway"))

    def observe(args, lifecycle):
        lifecycle.require_held()
        seen.append(Path(args._gateway_frozen_config.my_agent_home))
        return 19

    monkeypatch.setattr(gateway_process, "_run_standalone_gateway", observe)
    monkeypatch.setattr(gateway_process, "make_agent", Mock(side_effect=AssertionError("no Agent")))
    result = gateway_process.cmd_gateway_run(Namespace(config=path, workspace_root="", _gateway_worker_count=9))
    assert result == 19 and seen == [tmp_path / "home"]
    assert not (tmp_path / "gateway" / "single_process_migration.json").exists()


def test_service_formats_keep_selected_config_without_worker_flag(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    path = _config(tmp_path, 2)
    monkeypatch.setattr(gateway_service, "_service_working_directory", lambda *args, **kwargs: tmp_path)
    monkeypatch.setattr(gateway_service, "_detect_venv_dir", lambda: None)
    monkeypatch.setattr(gateway_service, "_resolve_node_path", lambda: None)
    unit = gateway_service._render_systemd_unit(False, *gateway_service._service_runtime_paths(path))
    plist = gateway_service._render_launchd_plist(*gateway_service._service_runtime_paths(path))
    ET.fromstring(plist)
    assert str(path) in unit and str(path) in plist
    assert "--worker" not in unit and "--worker" not in plist


def test_install_passes_selected_config_before_effects(tmp_path, monkeypatch):
    path = _config(tmp_path, 2)
    install = Mock(return_value=True)
    monkeypatch.setattr(gateway_process, "install_service", install)
    assert gateway_process.cmd_gateway_install(Namespace(config=path, force=False)) == 0
    install.assert_called_once_with(force=False, config_path=Path(path))
    path.write_text("model_retry_backoff_seconds: [-1]\n")
    with pytest.raises(ValueError, match="model_retry_backoff_seconds"):
        gateway_process.cmd_gateway_install(Namespace(config=path, force=True))
    assert install.call_count == 1


def test_selected_config_argv_survives_spaces_and_xml_characters(tmp_path, monkeypatch):
    import xml.etree.ElementTree as ET

    path = tmp_path / "chosen & special % cfg.yaml"
    path.write_text("gateway_worker_process_count: 2\n")
    monkeypatch.setattr(gateway_service, "_service_working_directory", lambda *args, **kwargs: tmp_path)
    unit = gateway_service._render_systemd_unit(False, *gateway_service._service_runtime_paths(path))
    assert json.dumps(str(path), ensure_ascii=False).replace("%", "%%") in unit
    document = ET.fromstring(gateway_service._render_launchd_plist(*gateway_service._service_runtime_paths(path)))
    assert str(path) in [node.text for node in document.findall(".//array/string")]


# LLM: 故意保留真实活W身份，使自动退役不能证明死亡；原Agent/凭据/恢复副作用拒绝断言不放宽。
# 函数用途: 验证Count0仍在所有业务副作用前拒绝不可退役的MP事实。
def test_count0_mp_source_refuses_before_agent_credentials_or_recovery(tmp_path, monkeypatch, capsys):
    import os

    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    path = _config(tmp_path, 0)
    frozen = common.frozen_gateway_arguments(Namespace(config=path))
    paths = common.cold_gateway_paths(frozen)
    paths.root.mkdir(parents=True)
    paths.state.write_text(json.dumps({"pid": 123, "status": "stopped", "worker_count": 2, "c_run_id": "old-c"}))
    (paths.root / "workers").mkdir()
    (paths.root / "workers/w0.json").write_text(json.dumps({
        "schema_version": "multiprocess_worker_heartbeat.v1", "worker": 0, "of": 2,
        "pid": os.getpid(), "process_identity": build_process_identity(os.getpid()),
        "c_run_id": "old-c", "instance_id": "live-worker", "ready": False,
        "loop_health": "stopped", "inflight": 0, "updated_at": 1.0,
        "readiness": {"ready": False, "reason": "stopped"},
    }))
    monkeypatch.setattr(gateway_process, "mark_hosting_gateway_process", lambda: None)
    monkeypatch.setattr(gateway_process, "wait_for_predecessor_exit", lambda _: True)
    effects = Mock(side_effect=AssertionError("来源拒绝必须在业务副作用前"))
    monkeypatch.setattr(gateway_process, "make_agent", effects)
    monkeypatch.setattr(gateway_process, "_preflight_required_local_credential", effects)
    monkeypatch.setattr(gateway_process, "_cmd_gateway_run_setup", effects)
    assert gateway_process.cmd_gateway_run(Namespace(config=path)) == 2
    assert "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED" in capsys.readouterr().err
    effects.assert_not_called()

@pytest.mark.parametrize("operation", ["force_start", "restart", "force_restart"])
@pytest.mark.parametrize("raw,code", [
    ('{"pid":12345,"status":"running","c_run_id":"old-c","worker_count":2}', "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED"),
    ('{"worker_count":2,"worker_count":0}', "GATEWAY_STANDALONE_SOURCE_UNPROVEN"),
    (None, "GATEWAY_REVERSE_MIGRATION_UNSUPPORTED"),
])
def test_public_cli_never_stops_a_retired_or_unknown_gateway(tmp_path, monkeypatch, capsys, operation, raw, code):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard

    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    source = paths.state
    if raw is None:
        source = paths.root / "workers" / "registry.json"
        source.parent.mkdir()
        source.write_text(json.dumps({"schema_version": "multiprocess_worker_registry.v1", "workers": ["w0"]}))
    else:
        source.write_text(raw)
    before = source.read_bytes()
    path = _config(tmp_path, 0)
    monkeypatch.setattr(gateway_process, "make_lightweight_cli_agent_context", lambda *a, **kw: object())
    monkeypatch.setattr(gateway_process, "gateway_paths", lambda _: paths)
    effects = Mock(side_effect=AssertionError("旧服务不得收到停机、恢复或接班操作"))
    for name in ("_write_gateway_stop_request", "terminate_pid", "safe_restart_from_cli", "cmd_gateway_stop", "_spawn_gateway_process"):
        monkeypatch.setattr(gateway_process, name, effects)
    cli = gateway_process.cmd_gateway_start if operation == "force_start" else gateway_process.cmd_gateway_restart
    # 读不出的状态只有在确有服务持锁运行时才必须拒绝；锁空闲即证明没有服务，见 test_gateway_start_after_damaged_records。
    with standalone_lifecycle_guard(paths.root):
        assert cli(Namespace(config=path, force=operation != "restart", timeout=1)) == 2
    assert code in capsys.readouterr().err
    assert source.read_bytes() == before and paths.state.exists() is (raw is not None)
    effects.assert_not_called()


def test_live_heartbeat_can_advance_during_replacement_preflight(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import standalone_sources as sources
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.standalone_lifecycle import standalone_lifecycle_guard

    paths = gateway_paths_from_root(tmp_path)
    write_json_file_atomic(paths.state, {"pid": 1234, "status": "running", "tick": 1})
    check_state = sources._state

    def checked(raw):
        check_state(raw)
        state = json.loads(raw)
        state["tick"] += 1
        write_json_file_atomic(paths.state, state)

    monkeypatch.setattr(sources, "_state", checked)
    sources.check_standalone_sources(paths)
    assert json.loads(paths.state.read_text())["tick"] == 2
    with standalone_lifecycle_guard(tmp_path) as held, pytest.raises(sources.StandaloneSourceUnproven, match="读取期间变化"):
        sources.require_standalone_sources(paths, held)


@pytest.mark.parametrize("portable", [False, True])
def test_preflight_reads_one_historical_name_and_preserves_all_records(tmp_path, monkeypatch, portable):
    import os
    from contextlib import contextmanager

    from agent_py_agent.agent.common import nofollow_fs as fs
    from agent_py_agent.agent.gateway_parts import standalone_sources as sources
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root

    paths = gateway_paths_from_root(tmp_path / "fresh")
    sources.check_standalone_sources(paths)
    assert not paths.root.exists()
    reservations = paths.root / "admission" / "reservations"
    reservations.mkdir(parents=True)
    expected = {}
    for index in range(512):
        key = f"request-{index}"
        raw = json.dumps({"schema_version": "multiprocess_admission_reservation.v1", "request_id": key})
        expected[key + ".json"] = raw
        (reservations / (key + ".json")).write_text(raw)
    consumed = []
    scandir = os.scandir

    @contextmanager
    def counted(directory):
        with scandir(directory) as entries:
            def observed():
                for entry in entries:
                    consumed.append(entry.name)
                    yield entry
            yield observed()

    with monkeypatch.context() as patch:
        if portable:
            patch.setattr(fs, "_supports_dir_fd", lambda: False)
            patch.setattr(sources, "_supports_dir_fd", lambda: False)
        with monkeypatch.context() as count_entries:
            count_entries.setattr(os, "scandir", counted)
            with pytest.raises(sources.ReverseMigrationUnsupported):
                sources.check_standalone_sources(paths)
        assert fs.list_names_beneath(paths.root, ("admission", "reservations")) == sorted(expected)
        assert fs.list_names_beneath(paths.root, ("admission", "reservations"), limit=0) == []
    assert len(consumed) == 1 and consumed[0] in expected
    assert {file.name: file.read_text() for file in reservations.iterdir()} == expected
