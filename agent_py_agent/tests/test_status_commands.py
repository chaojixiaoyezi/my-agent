"""status_commands CLI 命令测试。

测试 status/timeline/memory-list/memory-search/remember 命令。
# LLM: CLI回归使用完整临时owner路径与正式会话库，不能用缺字段替身绕过学习来源或把持久化失败误当预期错误。
# 模块用途: 验证状态及运行命令的输出、返回码和真实调用边界，不读取日常用户空间。
"""
from __future__ import annotations

import json
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from agent_py_agent.tests.support.ci_cli_owner_fixtures import isolated_cli_owner_paths


def _status_fixture(tmp_path, *, json_mode=False):
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths
    from agent_py_agent.cli.common import make_lightweight_cli_agent_context

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    config = tmp_path / "config.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{tmp_path / "home"}"\n'
                      f'workspace_root: "{workspace}"\nagent_name: test_agent\n', encoding="utf-8")
    args = SimpleNamespace(config=str(config), limit=5, recent=False, json=json_mode)
    agent = make_lightweight_cli_agent_context(args)
    return args, agent, gateway_paths(agent)


def _status_body(args, capsys):
    from agent_py_agent.cli.local_status_snapshot import cmd_status

    assert cmd_status(args) == 0
    output = capsys.readouterr().out
    return json.loads(output) if args.json else output


def _status_write(path, payload):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_gateway_status_renderer_keeps_archive_totals(tmp_path):
    """展示入口必须保留真实归档总量，不能随热路径默认值一起丢失。"""
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.agent.gateway_parts.status_rendering import render_gateway_status

    paths = gateway_paths_from_root(tmp_path / "gateway")
    for folder in (paths.done, paths.failed, paths.responses):
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "request.json").write_text("{}", encoding="utf-8")

    lines = render_gateway_status(SimpleNamespace(), paths)
    counts_line = next(line for line in lines if line.startswith("gateway requests="))
    assert json.loads(counts_line.partition("=")[2]) == {
        "pending": 0, "processing": 0, "done": 1, "failed": 1, "responses": 1,
    }


class TestCmdStatus:
    def test_status_basic(self, tmp_path, capsys):
        args, _, _ = _status_fixture(tmp_path)
        text = _status_body(args, capsys)
        assert "MY-AGENT STATUS" in text and "agent=test_agent" in text
        assert "Local Store" in text and "records=未知" in text

    def test_status_json_does_not_report_running_when_gateway_process_is_dead(self, tmp_path, capsys):
        args, _, paths = _status_fixture(tmp_path, json_mode=True)
        _status_write(paths.state, {"status": "running"})
        payload = _status_body(args, capsys)
        assert payload["gateway"]["alive"] is False
        assert payload["gateway"]["status"] == "stopped"

    def test_status_json_reports_bad_gateway_state_files(self, tmp_path, capsys):
        args, _, paths = _status_fixture(tmp_path, json_mode=True)
        paths.root.mkdir(parents=True)
        paths.state.write_text("{bad state", encoding="utf-8")
        paths.heartbeat.write_text("{bad heartbeat", encoding="utf-8")
        payload = _status_body(args, capsys)
        assert payload["gateway"]["state_load_error"]["context"] == "cli.status.gateway_state.read"
        assert payload["gateway"]["heartbeat_load_error"]["context"] == "cli.status.gateway_heartbeat.read"
        assert payload["coverage"]["gateway_state"]["status"] == "unavailable"

    def test_status_json_truncates_subagent_goals(self, tmp_path, capsys):
        args, agent, _ = _status_fixture(tmp_path, json_mode=True)
        long_goal = "读取很多项目并输出详细报告。" * 80
        _status_write(Path(agent.runtime_paths["subagent_workspace"]) / "subagent_board.json", {
            "generated_at": 5, "summary": {"total": 1}, "hot_list": [], "recent": [{
                "id": "sub-long", "status": "DONE", "verification_status": "VERIFIED", "goal": long_goal,
                "artifact_registry_refs": [{"path": "/tmp/full-registry-entry.json"}],
                "artifact_refs": ["/tmp/a.md", "/tmp/b.md", "/tmp/c.md", "/tmp/d.md"],
                "updated_at": 1.0,
            }],
        })
        payload = _status_body(args, capsys)
        item = payload["subagents"]["recent"][0]
        assert item["goal_truncated"] is True
        assert len(item["goal"]) < len(long_goal)
        assert item["goal"].endswith("...")
        assert "artifact_registry_refs" not in item
        assert item["artifact_refs"] == ["/tmp/a.md", "/tmp/b.md", "/tmp/c.md"]
        assert payload["coverage"]["subagents"]["generated_at"] == 5

    def test_status_with_recent_flag(self, tmp_path, capsys):
        args, agent, _ = _status_fixture(tmp_path)
        args.recent = True
        _status_write(Path(agent.runtime_paths["subagent_workspace"]) / "subagent_board.json", {
            "generated_at": 5, "summary": {"total": 1}, "hot_list": [], "recent": [{
                "id": "run_001", "status": "RUNNING", "verification_status": "pending", "goal": "测试任务",
            }],
        })
        assert "run_001 RUNNING/pending" in _status_body(args, capsys)


class TestCmdTimeline:
    """测试 cmd_timeline 命令。"""

    def test_timeline_basic(self, tmp_path: Path):
        """正常显示时间线。"""
        from agent_py_agent.cli.local_commands import cmd_timeline

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.limit = 20
        args.source_type = None
        args.event_type = None
        args.details = False
        args.json = False

        mock_timeline_item = MagicMock()
        mock_timeline_item.source_type = "gateway_request"
        mock_timeline_item.source_id = "req_001"
        mock_timeline_item.event_type = "completed"
        mock_timeline_item.created_at = 1704067200.0
        mock_timeline_item.title = "请求完成"

        mock_agent = MagicMock()
        mock_agent.local_store.timeline.return_value = [mock_timeline_item]

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_timeline(args)
            assert result == 0

    def test_timeline_empty(self, tmp_path: Path):
        """空时间线显示提示。"""
        from agent_py_agent.cli.local_commands import cmd_timeline

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.limit = 20
        args.source_type = None
        args.event_type = None
        args.details = False
        args.json = False

        mock_agent = MagicMock()
        mock_agent.local_store.timeline.return_value = []

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_timeline(args)
            assert result == 0


class TestCmdMemoryList:
    """测试 cmd_memory_list 命令。"""

    def test_memory_list_basic(self, tmp_path: Path):
        """正常列出记忆。"""
        from agent_py_agent.cli.local_commands import cmd_memory_list

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.limit = 20

        mock_record = MagicMock()
        mock_record.__dict__ = {"id": "mem_001", "content": "测试记忆", "kind": "note"}

        mock_agent = MagicMock()
        mock_agent.memory.all.return_value = [mock_record]

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_memory_list(args)
            assert result == 0


class TestCmdMemorySearch:
    """测试 cmd_memory_search 命令。"""

    def test_memory_search_basic(self, tmp_path: Path):
        """正常搜索记忆。"""
        from agent_py_agent.cli.local_commands import cmd_memory_search

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.query = "测试"
        args.limit = 5

        mock_record = MagicMock()
        mock_record.__dict__ = {"id": "mem_001", "content": "测试记忆", "kind": "note"}

        mock_agent = MagicMock()
        mock_agent.recall.return_value = [mock_record]

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_memory_search(args)
            assert result == 0


class TestCmdRemember:
    """测试 cmd_remember 命令。"""

    def test_remember_basic(self, tmp_path: Path):
        """正常记住内容。"""
        from agent_py_agent.cli.local_commands import cmd_remember

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.content = "这是一条测试记忆"
        args.kind = "note"

        # 创建一个简单的 dict-based mock 对象
        class MockRecord:
            def __init__(self):
                self.id = "mem_001"
                self.content = "这是一条测试记忆"
                self.kind = "note"

        mock_agent = MagicMock()
        mock_agent.remember.return_value = MockRecord()

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent):
            result = cmd_remember(args)
            assert result == 0


class TestCmdRun:
    """测试 cmd_run 命令。"""

    def test_run_basic(self, tmp_path: Path):
        """正常执行单轮请求。"""
        from agent_py_agent.cli.local_commands import cmd_run

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.prompt = "测试 prompt"
        args.inject = None
        args.prompt_file = None
        args.save = True
        args.show_prompt = False
        args.resume_context = None
        # EXEC-33b: cmd_run 现在读 args.resume——MagicMock 默认真值会把普通 run
        # 误判成续跑路径; 显式置空。
        args.resume = ""
        args.delivery_contract_file = ""

        mock_result = MagicMock()
        mock_result.response = "测试响应"
        mock_result.prompt = "最终的 prompt"
        mock_result.backend = "test"
        mock_result.used_memories = 0
        mock_result.tool_rounds = 1
        mock_result.memory_route_matches = 0
        mock_result.prompt_token_estimate = 100
        mock_result.runtime_injection_token_estimate = 0
        mock_result.archive_events = 0
        mock_result.recovery_snapshot_path = None
        mock_result.recovery_snapshot_error = None
        mock_result.memory_resume_context_injected = False
        mock_result.memory_resume_context_token_estimate = 0
        # 2026-08-14 cmd_run 改走 run_with_resume: mock 需提供 ok 收口
        # (unresumable → 单轮结束返回 0) + conversation_store(会话绑定)。
        mock_result.runtime_status = "ok"
        mock_result.runtime_reason = ""
        mock_result.runtime_source = ""

        from agent_py_agent.agent.conversation.store import ConversationStore

        mock_agent = MagicMock()
        mock_agent.run.return_value = mock_result
        # CLI真实来源绑定读取owner学习政策；用完整临时路径，不能让MagicMock造假JSON或绕过原读取。
        mock_agent.home_paths = isolated_cli_owner_paths(tmp_path)
        mock_agent.conversation_store = ConversationStore(mock_agent.home_paths.owner_home_dir / "conversations")

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_commands.ThinkingSpinner"):
            result = cmd_run(args)
            assert result == 0
        mock_agent.run.assert_called_once()

    def test_run_streaming_response_not_printed_twice(self, tmp_path: Path, capsys):
        """流式输出已经写到 stdout 时，cmd_run 不应再重复打印完整 response。"""
        from agent_py_agent.cli.local_commands import cmd_run

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.prompt = "测试 prompt"
        args.inject = None
        args.prompt_file = None
        args.save = True
        args.show_prompt = False
        args.resume_context = None
        # EXEC-33b: cmd_run 现在读 args.resume——MagicMock 默认真值会把普通 run
        # 误判成续跑路径; 显式置空。
        args.resume = ""
        args.delivery_contract_file = ""

        result_payload = SimpleNamespace(
            response="流式最终响应",
            prompt="最终的 prompt",
            backend="test",
            used_memories=0,
            tool_rounds=1,
            memory_route_matches=0,
            prompt_token_estimate=100,
            runtime_injection_token_estimate=0,
            archive_events=0,
            recovery_snapshot_path=None,
            recovery_snapshot_error=None,
            memory_resume_context_injected=False,
            memory_resume_context_token_estimate=0,
            memory_compact_suggested=False,
            runtime_status="ok",
            runtime_reason="",
            runtime_source="",
        )

        from agent_py_agent.agent.conversation.store import ConversationStore

        class StreamingAgent:
            def __init__(self):
                self.home_paths = isolated_cli_owner_paths(tmp_path)
                self.conversation_store = ConversationStore(self.home_paths.owner_home_dir / "conversations")
                self.config = SimpleNamespace(request_timeout=23)

            def run(self, *args, **kwargs):
                kwargs["on_chunk"]("流式最终响应")
                return result_payload

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=StreamingAgent()), \
             patch("agent_py_agent.cli.local_commands.ThinkingSpinner"):
            result = cmd_run(args)

        assert result == 0
        assert capsys.readouterr().out.count("流式最终响应") == 1

    def test_run_streaming_response_does_not_repeat_model_final(
        self, tmp_path: Path, capsys
    ):
        """模型最终正文已流式送达时，不应整体重印一遍。"""
        from agent_py_agent.cli.local_commands import cmd_run

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.prompt = "测试 prompt"
        args.inject = None
        args.prompt_file = None
        args.save = True
        args.show_prompt = False
        args.resume_context = None
        # EXEC-33b: cmd_run 现在读 args.resume——MagicMock 默认真值会把普通 run
        # 误判成续跑路径; 显式置空。
        args.resume = ""
        args.delivery_contract_file = ""

        result_payload = SimpleNamespace(
            response="流式最终响应",
            model_response="流式最终响应",
            prompt="最终的 prompt",
            backend="test",
            used_memories=0,
            tool_rounds=1,
            memory_route_matches=0,
            prompt_token_estimate=100,
            runtime_injection_token_estimate=0,
            archive_events=0,
            recovery_snapshot_path=None,
            recovery_snapshot_error=None,
            memory_resume_context_injected=False,
            memory_resume_context_token_estimate=0,
            memory_compact_suggested=False,
            runtime_status="ok",
            runtime_reason="",
            runtime_source="",
        )

        from agent_py_agent.agent.conversation.store import ConversationStore

        class StreamingAgent:
            def __init__(self):
                self.home_paths = isolated_cli_owner_paths(tmp_path)
                self.conversation_store = ConversationStore(self.home_paths.owner_home_dir / "conversations")
                self.config = SimpleNamespace(request_timeout=23)

            def run(self, *args, **kwargs):
                kwargs["on_chunk"]("流式最终响应")
                return result_payload

        with patch(
            "agent_py_agent.cli.local_commands.make_agent",
            return_value=StreamingAgent(),
        ), patch("agent_py_agent.cli.local_commands.ThinkingSpinner"):
            result = cmd_run(args)

        output = capsys.readouterr().out
        assert result == 0
        assert output.count("流式最终响应") == 1

    def test_run_hides_tentative_tool_protocol_and_prints_committed_final(
        self, tmp_path: Path, capsys
    ):
        """未提交的模型工具协议不得先于最终答复打印到用户终端。"""
        from agent_py_agent.cli.local_commands import cmd_run

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.prompt = "测试 prompt"
        args.inject = None
        args.prompt_file = None
        args.save = True
        args.show_prompt = False
        args.resume_context = None
        # EXEC-33b: cmd_run 现在读 args.resume——MagicMock 默认真值会把普通 run
        # 误判成续跑路径; 显式置空。
        args.resume = ""
        args.delivery_contract_file = ""

        result_payload = SimpleNamespace(
            response="最终已经完成，文件在当前目录。",
            prompt="最终的 prompt",
            backend="test",
            used_memories=0,
            tool_rounds=1,
            memory_route_matches=0,
            prompt_token_estimate=100,
            runtime_injection_token_estimate=0,
            archive_events=0,
            recovery_snapshot_path=None,
            recovery_snapshot_error=None,
            memory_resume_context_injected=False,
            memory_resume_context_token_estimate=0,
            memory_compact_suggested=False,
            runtime_status="ok",
            runtime_reason="",
            runtime_source="",
        )

        from agent_py_agent.agent.conversation.store import ConversationStore

        class StreamingToolAgent:
            def __init__(self):
                self.home_paths = isolated_cli_owner_paths(tmp_path)
                self.conversation_store = ConversationStore(self.home_paths.owner_home_dir / "conversations")
                self.config = SimpleNamespace(request_timeout=23)

            def run(self, *args, **kwargs):
                kwargs["on_chunk"]('[TOOL_CALL]\n{"tool":"run_command"}\n[/TOOL_CALL]')
                return result_payload

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=StreamingToolAgent()), \
             patch("agent_py_agent.cli.local_commands.ThinkingSpinner"):
            result = cmd_run(args)

        output = capsys.readouterr().out

        assert result == 0
        assert "[TOOL_CALL]" not in output
        assert "run_command" not in output
        assert "最终已经完成" in output

    def test_run_returns_nonzero_for_structured_blocked_status(self, tmp_path: Path):
        """系统级阻断要通过机器状态变成非零退出码，不能靠读取最终中文文本。"""
        from agent_py_agent.cli.local_commands import cmd_run

        args = MagicMock()
        args.config = str(tmp_path / "config.yaml")
        args.prompt = "测试 prompt"
        args.inject = None
        args.prompt_file = None
        args.save = True
        args.show_prompt = False
        args.resume_context = None
        # EXEC-33b: cmd_run 现在读 args.resume——MagicMock 默认真值会把普通 run
        # 误判成续跑路径; 显式置空。
        args.resume = ""
        args.delivery_contract_file = ""

        result_payload = SimpleNamespace(
            response="[RUNTIME_BLOCKED] blocked",
            prompt="最终的 prompt",
            backend="test",
            used_memories=0,
            tool_rounds=1,
            memory_route_matches=0,
            prompt_token_estimate=100,
            runtime_injection_token_estimate=0,
            archive_events=0,
            recovery_snapshot_path=None,
            recovery_snapshot_error=None,
            memory_resume_context_injected=False,
            memory_resume_context_token_estimate=0,
            memory_compact_suggested=False,
            runtime_status="blocked",
            runtime_reason="RUNTIME_BLOCKED",
        )

        mock_agent = MagicMock()
        mock_agent.run.return_value = result_payload
        from agent_py_agent.agent.conversation.store import ConversationStore

        # 非零必须来自原blocked结果，不能因缺失owner路径/假会话账在模型前返回2而假绿。
        mock_agent.home_paths = isolated_cli_owner_paths(tmp_path)
        mock_agent.conversation_store = ConversationStore(mock_agent.home_paths.owner_home_dir / "conversations")

        with patch("agent_py_agent.cli.local_commands.make_agent", return_value=mock_agent), \
             patch("agent_py_agent.cli.local_commands.ThinkingSpinner"):
            result = cmd_run(args)

        assert result == 2
        mock_agent.run.assert_called_once()


@pytest.mark.parametrize("json_mode", [False, True])
def test_status_unidentified_stale_attempts(tmp_path, capsys, json_mode):
    args, _, paths = _status_fixture(tmp_path, json_mode=json_mode)
    _status_write(paths.state, {"status": "stopped", "unidentified_stale_attempts": 9})
    output = _status_body(args, capsys)
    if json_mode:
        assert output["gateway"]["unidentified_stale_attempts"] == 9
    else:
        assert "- unidentified_stale_attempts=9" in output
        assert "runtime-stale-attempts" in output


def test_status_zero_unidentified_stale_attempts_prints_no_line(tmp_path, capsys):
    args, _, paths = _status_fixture(tmp_path)
    _status_write(paths.state, {"status": "stopped"})
    assert "unidentified_stale_attempts" not in _status_body(args, capsys)


@pytest.mark.parametrize("json_mode", [False, True])
def test_status_surviving_background_sessions(tmp_path, capsys, json_mode):
    args, _, paths = _status_fixture(tmp_path, json_mode=json_mode)
    _status_write(paths.state, {"status": "stopped", "surviving_background_sessions": 2})
    output = _status_body(args, capsys)
    if json_mode:
        assert output["gateway"]["surviving_background_sessions"] == 2
    else:
        assert ("- background_sessions_after_stop=2"
                "（Gateway 停机时登记为非终态的后台进程会话；未逐一核实进程存活）") in output


def test_status_zero_surviving_background_sessions_prints_no_line(tmp_path, capsys):
    args, _, paths = _status_fixture(tmp_path)
    _status_write(paths.state, {"status": "stopped"})
    assert "background_sessions_after_stop" not in _status_body(args, capsys)


def _file_receipt(root, *, wal_index=None):
    receipt = {}
    for leaf in root.rglob("*"):
        if not leaf.is_file():
            continue
        info = leaf.stat()
        if leaf == wal_index:
            # SQLite 的只读事务也会更新现有 WAL 索引的读标记。仍核验文件清单和索引身份。
            value = (info.st_dev, info.st_ino, info.st_size, info.st_mode)
        else:
            value = (info.st_mtime_ns, leaf.read_bytes())
        receipt[leaf.relative_to(root)] = value
    return receipt


def test_status_public_parser_reads_committed_store_without_initializing_or_mutating(tmp_path, capsys, monkeypatch):
    from agent_py_agent.agent.local_storage.store import LocalStore
    from agent_py_agent.cli import common, parser

    args, agent, paths = _status_fixture(tmp_path, json_mode=True)
    db_path = Path(agent.runtime_paths["local_store_path"])
    wal_index = db_path.with_name(db_path.name + "-shm")
    store = LocalStore(db_path)
    store.record_event("fixture_done", payload={"source_type": "fixture", "title": "已提交"})
    _status_write(paths.state, {"status": "stopped"})
    _status_write(paths.done / "request.json", {})
    with Path(args.config).open("a", encoding="utf-8") as config:
        config.write('extension_plugins: ["missing_status_test_plugin:init"]\n')

    monkeypatch.setitem(vars(common), "SimpleAgent", lambda *args, **kw: pytest.fail("status initialized Agent"))
    before = _file_receipt(tmp_path, wal_index=wal_index)
    assert parser.main(["--config", args.config, "status", "--json"]) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["local_store"]["record_count"] == 0
    assert result["local_store"]["event_count"] == 1
    assert result["timeline"][0]["title"] == "已提交"
    assert result["gateway"]["archive_request_counts"]["done"] == 1
    assert result["coverage"]["active_work"]["status"] == "unavailable"
    assert "local_store" not in result["coverage"]
    assert _file_receipt(tmp_path, wal_index=wal_index) == before


def test_status_caps_queue_and_event_scan_and_reports_unavailable_counts(tmp_path, capsys, monkeypatch):
    from agent_py_agent.agent.local_storage.store import LocalStore
    from agent_py_agent.cli import local_status_snapshot

    args, agent, paths = _status_fixture(tmp_path, json_mode=True)
    monkeypatch.setattr(local_status_snapshot, "_STATUS_SCAN_ENTRIES", 3)
    args.limit = 10000
    store = LocalStore(agent.runtime_paths["local_store_path"])
    for index in range(5):
        store.record_event("fixture_done", payload={"index": index})
        _status_write(paths.done / f"req-{index}.json", {})
    payload = _status_body(args, capsys)
    assert payload["local_store"]["event_count"] is None
    assert len(payload["timeline"]) == 3
    assert [item["payload"]["index"] for item in payload["timeline"]] == [4, 3, 2]
    assert payload["gateway"]["archive_request_counts"]["done"] is None
    assert payload["coverage"]["gateway_queues"]["queues"]["done"]["lower_bound"] == 3
    assert payload["coverage"]["local_store"]["count_lower_bounds"] == {"event_count": 4}
    assert payload["coverage"]["timeline"]["status"] == "partial"
    assert payload["coverage"]["limit"]["applied"] == 100


def test_status_does_not_open_oversized_or_linked_snapshot(tmp_path, capsys, monkeypatch):
    from agent_py_agent.cli import local_status_snapshot

    args, _, paths = _status_fixture(tmp_path, json_mode=True)
    monkeypatch.setattr(local_status_snapshot, "_STATUS_FILE_BYTES", 32)
    _status_write(paths.state, {"unidentified_stale_attempts": 20, "status": "running"})
    paths.heartbeat.symlink_to(paths.state)
    result = _status_body(args, capsys)
    assert result["gateway"]["state_load_error"]["error_type"] == "ManagedFileReadLimitExceeded"
    assert result["gateway"]["heartbeat_load_error"]["error_type"] == "NoFollowPathError"
    assert result["coverage"]["gateway_state"]["effect_outcome"] == "not_started"


def test_status_preserves_missing_owner_and_gateway_paths(tmp_path, capsys):
    args, agent, paths = _status_fixture(tmp_path, json_mode=True)
    assert not (tmp_path / "home").exists()
    assert not paths.root.exists()
    result = _status_body(args, capsys)
    assert result["local_store"]["record_count"] is None
    assert result["coverage"]["local_store"]["status"] == "unavailable"
    assert not (tmp_path / "home").exists()
    assert not paths.root.exists()
    assert not Path(agent.runtime_paths["local_store_path"]).exists()


@pytest.mark.parametrize("status,heartbeat_current,expected", [
    ("running", False, "running"),
    ("running", True, "stale"),
    ("failed", True, "failed"),
    ("replaced", False, "starting"),
    ("replaced", True, "stale"),
    ("malformed_birth", False, "starting"),
])
def test_status_applies_same_generation_to_phase_and_fields(tmp_path, capsys, status, heartbeat_current, expected):
    import os
    import time

    from agent_py_agent.agent.common.process_identity import process_birth
    from agent_py_agent.agent.gateway_parts.daemon_control import write_pid_record
    from agent_py_agent.agent.gateway_parts.daemon_metadata import (
        complete_process_identity,
        process_host_id,
    )

    args, _, paths = _status_fixture(tmp_path, json_mode=True)
    pid = os.getpid()
    born = {"pid": pid, "host_id": process_host_id(), "start_time": process_birth(pid)}
    assert complete_process_identity(born) == born
    started_at = time.time() - 300
    write_pid_record(paths.pid, process_identity=born, started_at=started_at)
    replaced = {**born, "start_time": "old-generation"}
    state_birth = replaced if status == "replaced" else born
    if status == "malformed_birth":
        state_birth = {**born, "start_time": True}
    _status_write(paths.state, {
        "pid": born["pid"], "status": "running" if status not in {"running", "failed"} else status,
        "started_at": started_at, "process_identity": state_birth, "http_capacity": {"fixture": 3},
        "unidentified_stale_attempts": 7,
        "build_identity": {"version": "fixture-release", "git_sha": "fixture-source", "runtime_prefix": "/fixture"},
    })
    _status_write(paths.heartbeat, {
        "pid": born["pid"], "status": "running", "started_at": started_at, "updated_at": started_at,
        "process_identity": born if heartbeat_current else replaced,
    })
    initial_files = _file_receipt(tmp_path)
    result = _status_body(args, capsys)
    gateway = result["gateway"]
    assert gateway["alive"] is True
    assert gateway["status"] == expected
    assert bool(gateway["heartbeat_age_seconds"]) is heartbeat_current
    if status in {"replaced", "malformed_birth"}:
        assert "http_capacity" not in gateway
        assert gateway["unidentified_stale_attempts"] == 0
        assert gateway["build_identity"]["status"] == "unavailable"
        assert result["coverage"]["gateway_state"]["error_code"] == "STATUS_GATEWAY_GENERATION_UNVERIFIED"
    else:
        assert gateway["http_capacity"] == {"fixture": 3}
        assert gateway["unidentified_stale_attempts"] == 7
        assert gateway["build_identity"]["version"] == "fixture-release"
    assert _file_receipt(tmp_path) == initial_files


def test_status_keeps_invalid_pid_receipt(tmp_path, capsys):
    args, _, paths = _status_fixture(tmp_path, json_mode=True)
    _status_write(paths.pid, {"pid": -1})
    original = paths.pid.read_bytes()
    result = _status_body(args, capsys)
    assert result["gateway"]["alive"] is False
    assert paths.pid.read_bytes() == original


def test_status_portable_queue_scan_refuses_parent_symlink(tmp_path, capsys, monkeypatch):
    from agent_py_agent.cli import local_status_snapshot

    args, _, paths = _status_fixture(tmp_path, json_mode=True)
    monkeypatch.setattr(local_status_snapshot, "_SCANDIR_BY_FD", False)
    # 同一个被测调用应保留正常目录计数，同时拒绝经父链接访问的项目。
    _status_write(paths.responses / "response.json", {})
    elsewhere = tmp_path / "other-project"
    _status_write(elsewhere / "pending" / "must-not-count.json", {})
    paths.inbox.parent.symlink_to(elsewhere, target_is_directory=True)
    result = _status_body(args, capsys)
    assert result["gateway"]["request_counts"]["pending"] is None
    assert result["gateway"]["archive_request_counts"]["responses"] == 1
    pending = result["coverage"]["gateway_queues"]["queues"]["pending"]
    assert pending["load_error"]["error_type"] == "NoFollowPathError"


@pytest.mark.parametrize("json_mode", [False, True])
def test_status_renders_without_importing_startup_recovery(tmp_path, capsys, monkeypatch, json_mode):
    import sys
    from importlib import reload

    from agent_py_agent.cli import local_status_payload, local_status_snapshot, local_status_view

    args, _, _ = _status_fixture(tmp_path, json_mode=json_mode)
    monkeypatch.setitem(sys.modules, "agent_py_agent.agent.startup_recovery", None)
    monkeypatch.setitem(sys.modules, "agent_py_agent.cli.shared_progress", None)
    monkeypatch.setitem(sys.modules, "agent_py_agent.cli.local_doctor", None)
    monkeypatch.setitem(sys.modules, "agent_py_agent.agent.local_storage.models", None)
    for module in (local_status_payload, local_status_snapshot, local_status_view):
        reload(module)
    output = _status_body(args, capsys)
    if json_mode:
        assert output["gateway"]["status"] == "stopped"
    else:
        assert "status=stopped" in output
