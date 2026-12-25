"""封口的请求先把请求号排进网关库，攒够一组一起抄进历史库；查历史的人什么都不少看。"""
from __future__ import annotations

import logging
import sqlite3
from contextlib import closing

import pytest

from agent_py_agent.agent.gateway_parts import gateway_history_index as history
from agent_py_agent.agent.gateway_parts import recovery, request_worker
from agent_py_agent.agent.gateway_parts.io import GatewayJsonReadReport, write_json_file_atomic
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files
from agent_py_agent.cli import kept_export
from agent_py_agent.tests.test_turn_transition_lock_retire import _agent, _finish, _prepare

KEPT_VIEW = False


def _waiting(paths):
    with closing(sqlite3.connect(paths.root / "gateway_state.sqlite3")) as conn:
        return [row[0] for row in conn.execute("SELECT request_id FROM gateway_history_waiting ORDER BY seq")]


def _copied(paths):
    if not (paths.root / "history_index.sqlite3").exists():
        return []
    with closing(sqlite3.connect(paths.root / "history_index.sqlite3")) as conn:
        return [row[0] for row in conn.execute("SELECT request_id FROM history ORDER BY rowid")]


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setattr(history, "_EXPORT_GROUP_ROWS", 3)
    paths = gateway_paths_from_root(tmp_path / "gateway")
    paths.root.mkdir()
    with kept_files.writable_process_scope(True):
        kept_files.enable_gateway_on_startup(paths.root)
        yield paths
        kept_files.close_connections(paths.root)


def _finished(paths, request_id):
    write_json_file_atomic(paths.terminal / f"{request_id}.json", {
        "id": request_id, "terminal_response": {"id": request_id, "status": "done", "response": f"答复{request_id}"}})
    return history.GatewayHistoryIndex(paths).hold(request_id)


@pytest.mark.parametrize("channel", ["tui", "feishu"])
def test_a_finished_turn_writes_no_second_database_and_the_history_still_shows_it(tmp_path, monkeypatch, channel):
    agent = _agent(tmp_path, channel)
    paths = gateway_paths_from_root(agent.home_paths.root / "owners/local/main/workspace/runtime/services/gateway")
    paths.root.mkdir(parents=True, exist_ok=True)
    kept_files.enable_gateway_on_startup(paths.root)
    reported = []
    monkeypatch.setattr(request_worker.side_effect_logging, "_report_gateway_side_effect_error",
                        lambda *row: reported.append(row))
    _finish(agent, *_prepare(agent, channel, 0))
    (request_id,) = _waiting(paths)
    assert _copied(paths) == [] and reported == []
    marker = recovery._terminal_projection_marker_path(paths, request_id)
    assert kept_files.read(marker) is not None
    shown = history.GatewayHistoryIndex(paths).get(request_id)
    assert shown["id"] == request_id and shown["response"] == "synthetic reply"
    assert _waiting(paths) == [] and _copied(paths) == [request_id]


def test_a_full_group_is_copied_in_the_order_of_the_answers(gateway):
    assert [_finished(gateway, name) for name in ("one", "two", "three")] == [False, False, True]
    history.GatewayHistoryIndex(gateway).take()
    assert _copied(gateway) == ["one", "two", "three"] and _waiting(gateway) == []
    assert [_finished(gateway, name) for name in ("four", "five", "six")] == [False, False, True]


@pytest.mark.parametrize("look", [
    lambda index: [row["id"] for row in index.page(after="", limit=9)],
    lambda index: [index.get("one")["id"], index.get("two")["id"]],
    lambda index: index.migrate_batch() and _copied(index.paths),
    lambda index: index.maintenance_step(cutoff=None) and _copied(index.paths),
])
def test_every_reader_takes_the_waiting_requests_in_first(gateway, look):
    _finished(gateway, "one")
    _finished(gateway, "two")
    assert sorted(look(history.GatewayHistoryIndex(gateway))) == ["one", "two"]
    assert _waiting(gateway) == []


def test_a_kill_before_the_line_is_crossed_out_copies_nothing_twice(gateway, monkeypatch):
    _finished(gateway, "one")
    index, real = history.GatewayHistoryIndex(gateway), kept_files.transaction

    def killed(*_args, **_options):
        raise KeyboardInterrupt

    monkeypatch.setattr(history.kept_files, "transaction", killed)
    with pytest.raises(KeyboardInterrupt):
        index.take()
    monkeypatch.setattr(history.kept_files, "transaction", real)
    assert _copied(gateway) == ["one"] and _waiting(gateway) == ["one"]
    index.take()
    assert _copied(gateway) == ["one"] and _waiting(gateway) == []


def test_an_answer_that_cannot_be_read_does_not_hold_up_the_others(gateway, caplog):
    for name in ("one", "lost", "two"):
        _finished(gateway, name)
    kept_files.remove(gateway.terminal / "lost.json")
    with caplog.at_level(logging.WARNING, logger=history.__name__):
        history.GatewayHistoryIndex(gateway).take()
    assert "GATEWAY_HISTORY_SOURCE_UNREADABLE request_id=lost" in caplog.text
    assert _copied(gateway) == ["one", "two"] and _waiting(gateway) == []


def test_an_answer_that_could_not_be_read_this_time_comes_with_the_next_look(gateway, monkeypatch):
    for name in ("one", "shaky", "two"):
        _finished(gateway, name)
    read = history.read_json_file_report

    def shaky(path, **options):
        if path.name == "shaky.json":
            return GatewayJsonReadReport({}, {"error_type": "OSError"}, transient=True)
        return read(path, **options)

    with monkeypatch.context() as disk:
        disk.setattr(history, "read_json_file_report", shaky)
        history.GatewayHistoryIndex(gateway).take()
        assert _copied(gateway) == ["one", "two"] and _waiting(gateway) == ["shaky"]
    assert history.GatewayHistoryIndex(gateway).get("shaky")["response"] == "答复shaky"
    assert _copied(gateway) == ["one", "two", "shaky"] and _waiting(gateway) == []


def test_a_history_that_cannot_be_written_keeps_the_requests_waiting(gateway, monkeypatch, caplog):
    _finished(gateway, "one")
    index = history.GatewayHistoryIndex(gateway)
    index.take()
    _finished(gateway, "two")

    def full(*_args, **_options):
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as broken, caplog.at_level(logging.WARNING, logger=history.__name__):
        broken.setattr(history.GatewayHistoryIndex, "_write_appends", full)
        assert index.get("one")["response"] == "答复one"
    assert "GATEWAY_HISTORY_STILL_WAITING" in caplog.text and _waiting(gateway) == ["two"]
    assert index.get("two")["response"] == "答复two"


def test_the_way_back_copies_everything_first(gateway):
    _finished(gateway, "one")
    _finished(gateway, "two")
    kept_export.export_gateway(gateway.root)
    assert _copied(gateway) == ["one", "two"] and _waiting(gateway) == []
    assert (gateway.terminal / "one.json").is_file()
