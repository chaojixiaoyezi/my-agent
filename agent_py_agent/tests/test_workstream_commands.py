"""workstream_commands CLI 命令测试。

测试 workstream 命令（暂无专门的 workstream_commands.py，测试 local_commands 中的本地状态命令）。

注意：经过检查，my-agent 项目中没有单独的 workstream_commands.py 文件。
workstream 功能可能通过其他命令实现，这里测试 local_commands 中相关的本地状态功能。
"""
from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch


# 由于没有独立的 workstream_commands.py，测试 local_commands 中的相关功能
class TestLocalStoreCommandsForWorkstream:
    """测试本地状态相关的命令（workstream 依赖这些基础命令）。"""

    def test_local_store_status_for_workstream(self, tmp_path: Path):
        """工作流状态检查依赖本地存储状态。"""
        from agent_py_agent.cli.local_commands import cmd_local_store_status

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")

        mock_agent = MagicMock()
        mock_agent.local_store.stats.return_value = {
            "record_count": 100,
            "event_count": 50,
            "fts5_enabled": True,
            "db_path": str(tmp_path / "store.db")
        }

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_local_store_status(args)
            assert result == 0


class TestStatusCommandsForWorkstream:
    def test_status_shows_work_coverage(self, tmp_path, capsys):
        from agent_py_agent.tests.test_status_commands import _status_body, _status_fixture

        args, _, _ = _status_fixture(tmp_path)
        output = _status_body(args, capsys)
        assert "进行中任务\n- 状态不可用" in output
        assert "STATUS_ACTIVE_WORK_SNAPSHOT_UNAVAILABLE" in output

    def test_status_json_output(self, tmp_path, capsys):
        from agent_py_agent.tests.test_status_commands import _status_body, _status_fixture

        args, _, _ = _status_fixture(tmp_path, json_mode=True)
        payload = _status_body(args, capsys)
        assert "active_work" in payload and payload["active_work"] is None
        assert payload["coverage"]["active_work"]["effect_outcome"] == "not_started"


class TestLocalDoctorForWorkstream:
    """测试本地诊断命令（workstream 需要健康检查）。"""

    def test_local_doctor_ok(self, tmp_path: Path):
        """本地诊断正常状态。"""
        from agent_py_agent.cli.local_commands import cmd_local_doctor

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.limit = 20
        args.repair = False
        args.json = False
        args.workspace_root = ""

        mock_agent = MagicMock()
        mock_agent.local_store.stats.return_value = {"record_count": 100}
        mock_agent.config.gateway_request_max_attempts = 3
        mock_agent.config.gateway_processing_timeout_seconds = 300

        mock_report = {
            "ok": True,
            "stats": {"record_count": 100},
            "source_counts": {"memory": 50, "gateway": 30},
            "workspace_scope": {"workspace_root": str(tmp_path), "mode": "implicit_cwd"},
            "checks": [],
            "suggestions": []
        }

        with patch("agent_py_agent.cli.local_repair_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_repair_commands.build_local_doctor_report", return_value=mock_report):
            result = cmd_local_doctor(args)
            assert result == 0

    def test_local_doctor_with_issues(self, tmp_path: Path):
        """本地诊断发现问题。"""
        from agent_py_agent.cli.local_commands import cmd_local_doctor

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.limit = 20
        args.repair = False
        args.json = False
        args.workspace_root = ""

        mock_agent = MagicMock()
        mock_agent.local_store.stats.return_value = {"record_count": 100}
        mock_agent.config.gateway_request_max_attempts = 3
        mock_agent.config.gateway_processing_timeout_seconds = 300

        mock_report = {
            "ok": False,
            "stats": {"record_count": 100},
            "source_counts": {"memory": 50},
            "workspace_scope": {"workspace_root": str(tmp_path), "mode": "implicit_cwd"},
            "checks": [
                {"name": "test_check", "ok": False, "severity": "warning", "message": "发现问题"}
            ],
            "suggestions": ["建议执行修复"]
        }

        with patch("agent_py_agent.cli.local_repair_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_repair_commands.build_local_doctor_report", return_value=mock_report):
            result = cmd_local_doctor(args)
            assert result == 1


class TestLocalSearchForWorkstream:
    """测试本地搜索（workstream 需要搜索任务）。"""

    def test_local_search_returns_results(self, tmp_path: Path):
        """搜索返回结果。"""
        from agent_py_agent.cli.local_commands import cmd_local_search

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.query = "测试"
        args.limit = 10
        args.source_type = None
        args.visibility = None
        args.preview_chars = 500

        mock_hit = MagicMock()
        mock_hit.__dict__ = {"id": "hit_001", "content": "测试内容", "source_type": "memory"}

        mock_agent = MagicMock()
        mock_agent.local_store.search.return_value = [mock_hit]

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_local_search(args)
            assert result == 0

    def test_local_search_no_results(self, tmp_path: Path):
        """搜索无结果。"""
        from agent_py_agent.cli.local_commands import cmd_local_search

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.query = "完全不存在的查询"
        args.limit = 10
        args.source_type = None
        args.visibility = None
        args.preview_chars = 500

        mock_agent = MagicMock()
        mock_agent.local_store.search.return_value = []

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_local_search(args)
            assert result == 0


class TestMemoryCommandsForWorkstream:
    """测试记忆命令（workstream 需要持久化上下文）。"""

    def test_memory_search_for_workstream(self, tmp_path: Path):
        """搜索记忆用于上下文恢复。"""
        from agent_py_agent.cli.local_commands import cmd_memory_search

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.query = "测试"
        args.limit = 5

        mock_agent = MagicMock()
        mock_agent.recall.return_value = []

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_memory_search(args)
            assert result == 0


class TestLocalRebuildForWorkstream:
    """测试重建命令（workstream 需要重建索引）。"""

    def test_local_rebuild_memory(self, tmp_path: Path):
        """重建 memory 索引。"""
        from agent_py_agent.cli.parser import build_parser

        args = build_parser().parse_args([
            "--config", str(tmp_path / "config.yaml"), "local-store", "rebuild", "--source", "memory",
        ])

        mock_agent = MagicMock()

        with patch("agent_py_agent.cli.local_repair_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_repair_commands.rebuild_local_store", return_value={"memory": 50}) as rebuild:
            assert args.func(args) == 0
        rebuild.assert_called_once_with(mock_agent, sources={"memory"}, reset=False)

    def test_local_rebuild_all(self, tmp_path: Path):
        """重建所有索引。"""
        from agent_py_agent.cli.parser import build_parser

        args = build_parser().parse_args([
            "--config", str(tmp_path / "config.yaml"), "local-store", "rebuild", "--source", "all", "--reset",
        ])

        mock_agent = MagicMock()

        with patch("agent_py_agent.cli.local_repair_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_repair_commands.rebuild_local_store", return_value={"memory": 50}) as rebuild:
            assert args.func(args) == 0
        rebuild.assert_called_once_with(mock_agent, sources={"memory", "gateway", "subagent", "fts"}, reset=True)
