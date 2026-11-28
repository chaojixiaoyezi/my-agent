"""遗留日志未完成时，保留原现场且拒绝开始业务。"""
from argparse import Namespace
from unittest.mock import Mock

from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.cli import common, gateway_process


def test_count0_start_refuses_incomplete_migration_before_business(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts.io import write_json_file_atomic

    paths = gateway_paths_from_root(tmp_path / 'gateway')
    write_json_file_atomic(paths.root / 'single_process_migration.json', {
        'schema': 'gateway_single_process_migration.v1', 'state': 'running', 'phases': []})
    config = tmp_path / 'agent.yaml'
    config.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n')
    monkeypatch.setattr(common, 'cold_gateway_paths', lambda _: paths)
    monkeypatch.setattr(gateway_process, 'mark_hosting_gateway_process', lambda: None)
    monkeypatch.setattr(gateway_process, 'wait_for_predecessor_exit', lambda _: True)
    business = Mock(return_value=91)
    monkeypatch.setattr(gateway_process, '_run_standalone_gateway', business)
    assert gateway_process.cmd_gateway_run(Namespace(config=config)) == 2
    business.assert_not_called()
