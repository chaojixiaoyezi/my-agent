"""仅使用临时 owner 和固定模型回执；写后退出，再由新解释器恢复原账和投影。"""
from __future__ import annotations

import json
import os
import signal
import sqlite3
import subprocess
import sys
import time
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace

import pytest

from agent_py_agent.agent.contracts.model_call_ledger import (
    ModelCallFinishParams,
    ModelCallLedger,
    ModelCallLedgerOptions,
    ModelCallStartedParams,
)
from agent_py_agent.agent.conversation import ConversationStore
from agent_py_agent.agent.runtime_db.schema import runtime_db_path

_OWNERS = ("local/main", "providers/feishu/users/ou_usage_fixture")
_FIELDS = ("input_tokens", "output_tokens", "total_tokens", "cache_read_input_tokens", "cache_write_input_tokens")
_COUNTS = ("call_count", "cache_hit_count", "cache_miss_count", "cache_unknown_count")
_MODELS = ("model-a", "model-b", "model-a")
pytestmark = pytest.mark.skipif(os.name != "posix", reason="需要 POSIX 会话和信号")


def _values(mapping, keys):
    return [mapping.get(key) for key in keys]


class _Backend:
    name = "fake"

    def __init__(self, factor):
        self.model_name = _MODELS[0]
        self._usage = iter((
            {"prompt_tokens": 100 * factor, "completion_tokens": 10 * factor,
             "prompt_tokens_details": {"cached_tokens": 40 * factor, "cache_write_tokens": 6 * factor}},
            {"input_tokens": 30 * factor, "output_tokens": 5 * factor,
             "cache_read_input_tokens": 0, "cache_creation_input_tokens": 5 * factor},
            {"prompt_tokens": 20 * factor, "completion_tokens": 2 * factor},
        ))

    def generate(self, prompt, **kwargs):
        from agent_py_agent.agent.backends import ModelResponse

        return ModelResponse(text="ok", backend=self.name, usage=next(self._usage))


def _record(root, *, details=True):
    from agent_py_agent.agent.agent_core.model.call_runtime import model_call_summary
    from agent_py_agent.agent.agent_core.model.llm_metrics import make_record_sink
    from agent_py_agent.agent.agent_core.tool_model_generation import (
        ModelGenerateParams,
        generate_model_response,
    )
    from agent_py_agent.agent.memory_archive.runtime_fact_source import (
        RuntimeFactSourceRequest,
        write_runtime_fact_source,
    )
    from agent_py_agent.tests.test_pp1118_w3_usage_checkpoint import _loop_params, _make_agent

    for i, owner in enumerate(_OWNERS, 1):
        folder = root / "owners" / owner
        home = folder
        home.mkdir(mode=0o700, parents=True)
        store = ConversationStore(home / "conversations")
        thread = store.threads.get_or_create({"canonical_user_id": owner})
        (folder / "thread").write_text(thread.thread_id)
        params = _loop_params(thread.thread_id)
        agent = _make_agent(folder, store, _Backend(i), SimpleNamespace(now=10.0))
        agent.home_paths.owner_home_dir = home
        agent.home_paths.owner_id = agent.config.my_agent_owner_id = owner
        agent.config.local_cost_persistence = "memory"
        if details:
            agent.config.llm_call_records_enabled = True
        agent._model_call_ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=make_record_sink(agent)))
        for index, model in enumerate(_MODELS):
            agent.backend.model_name = model
            generate_model_response(ModelGenerateParams(agent=agent, params=params, prompt="fixture", tool_rounds=index))
        calls = model_call_summary(agent, request_id=params.request_id, run_id=params.run_id, include_model_usage=True)
        # 收尾事实直接复用同一份累计快照，不传正文，不走真实归档。
        where = write_runtime_fact_source(RuntimeFactSourceRequest(root=home, request_id="fixture", model_calls=calls))
        assert Path(where).is_relative_to(home)


def _batch(root):
    # 1000 个首终态共用一个混合范围；超过明细保留上限后仍可凭累计检查点重开。
    ledger = ModelCallLedger()
    store = ConversationStore(root)
    thread = store.threads.get_or_create({"canonical_user_id": "fixture"})
    (root / "thread").write_text(thread.thread_id)
    for i in range(1000):
        ledger.started(ModelCallStartedParams(str(i), "fake", _MODELS[i % 2], 12, request_id="request"))
        ledger.finished(ModelCallFinishParams(str(i), input_tokens=12, output_tokens=3,
                                              cached_input_tokens=2, cache_creation_input_tokens=1,
                                              provider_usage_reported=True,
                                              provider_usage_fields=(_FIELDS[0], _FIELDS[1], *_FIELDS[3:])))
    summary = ledger.cumulative_summary(request_id="request", include_model_usage=True)
    store.model_usage.append_snapshot_once(dict(thread_id=thread.thread_id, request_id="request",
                                               model_calls={"schema": "model_call_summary.v1", **summary}))


def _detail_rows(home, owner):
    path = runtime_db_path(home)
    if not path.exists():
        return []
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='llm_call_records'").fetchone():
            return []
        rows = conn.execute("SELECT model,input_tokens,output_tokens,cached_tokens,metadata_json,owner_id "
                            "FROM llm_call_records ORDER BY rowid").fetchall()
    assert all(row[-1] == owner for row in rows)
    return [[*row[:4], json.loads(row[4]).get("usage_facts")] for row in rows]


def _groups(summary):
    return {name: _values(data, _FIELDS + _COUNTS) for name, data in summary.get("usage_by_model", {}).items()}


def _read_owner(folder, owner):
    from agent_py_agent.agent.conversation.model_metrics import model_metrics_from_thread
    from agent_py_agent.agent.observability.task_call_inspector import TaskCallInspector

    home = folder
    thread = (folder / "thread").read_text()
    store = ConversationStore(home / "conversations")
    usage = store.model_usage
    metrics = model_metrics_from_thread(store, thread)
    events, errors = usage.events_report(thread)
    assert not errors
    current = usage.summary(thread)
    assert current == usage._exact_summary(thread)
    for _ in range(8):
        coverage = usage.prepare_window_sources()["coverage"]
        if coverage == "complete":
            break
    from agent_py_agent.tests.kept_helpers import kept_json

    rows = TaskCallInspector(home, owner_id=owner).get_task_call_detail("task-1")["rounds"]
    archive = kept_json(home / "memory_archive/runtime_facts/fixture/task.json")["runtime_progress"]["model_calls"]
    return dict(coverage=coverage, known=current.get("model_totals_known"), totals=_values(current["provider"], (*_FIELDS[:2], *_FIELDS[3:], "call_count")),
                display=_values(metrics, (*_FIELDS[:2], _FIELDS[3], "cache_read_reported_calls")),
                events=[_values(e.model_calls, ("accounted_input_tokens", "output_tokens", "total_tokens",
                                                "cached_input_tokens", "cache_creation_input_tokens")) for e in events],
                archived=_values(archive, ("total_tokens", "cached_input_tokens", "cache_creation_input_tokens")),
                rounds=[_values(r, ("model", "prompt_tokens", "completion_tokens", "cached_tokens", "usage_facts"))
                        for r in rows], sql=_detail_rows(home, owner),
                grouped=_groups(current), archived_groups=_groups(archive),
                deltas=[_groups(e.model_calls) for e in events])


def _assert_records(result, *, details=True):
    for i, row in enumerate(result, 1):
        assert row["coverage"] == "complete"
        assert row["known"] is True
        assert row["totals"] == [155*i, 17*i, 40*i, 11*i, 3]
        assert row["display"] == [155*i, 17*i, 40*i, 2]
        assert row["events"] == [[100*i, 10*i, 110*i, 40*i, 6*i], [35*i, 5*i, 40*i, 0, 5*i], [20*i, 2*i, 22*i, 0, 0]]
        assert row["archived"] == [172*i, 40*i, 11*i]
        expected = []
        for model, tokens, read, write, hit in zip(_MODELS, row["events"], (40*i, 0, None), (6*i, 5*i, None),
                                                    (True, False, None), strict=True):
            expected.append([model, tokens[0], tokens[1], tokens[3],
                             dict(input_tokens=tokens[0], output_tokens=tokens[1], total_tokens=tokens[2],
                                  cache_read_input_tokens=read, cache_write_input_tokens=write, cache_hit=hit,
                                  input_reported=True, output_reported=True)])
        assert row["rounds"] == expected
        assert row["sql"] == (expected if details else [])
        assert row["grouped"] == row["archived_groups"] == {
            "model-a": [120*i, 12*i, 132*i, 40*i, 6*i, 2, 1, 0, 1],
            "model-b": [35*i, 5*i, 40*i, 0, 5*i, 1, 0, 1, 0],
        }
        assert row["deltas"] == [
            {"model-a": [100*i, 10*i, 110*i, 40*i, 6*i, 1, 1, 0, 0]},
            {"model-b": [35*i, 5*i, 40*i, 0, 5*i, 1, 0, 1, 0]},
            {"model-a": [20*i, 2*i, 22*i, 0, 0, 1, 0, 0, 1]},
        ]


def _gateway(root: Path, folder: Path, identity: dict) -> None:
    from agent_py_agent.agent.gateway_parts.daemon_control import write_pid_record
    from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
    from agent_py_agent.cli import gateway_process

    paths = gateway_paths_from_root(folder)
    ctx = SimpleNamespace(paths=paths, process_identity=identity, process_started_at=time.time())
    write_pid_record(paths.pid, process_identity=identity, started_at=ctx.process_started_at)
    _record(root)
    print("ready", flush=True)
    # 由真实 stop 命令投递后再让服务循环消费，父进程未投递成功时不能无限轮询。
    assert sys.stdin.readline().strip() == "consume" and paths.stop_request.is_file()
    stop = gateway_process.read_json_file(paths.stop_request)
    assert stop["target_process"] == identity and stop["timeout_seconds"] == 10
    report = gateway_process._run_gateway_service_loop(ctx)
    assert report["stop_request"]["source"] == "gateway_cli"
    assert report["stop_request"]["target_process"] == identity
    assert gateway_process._classify_gateway_service_return(ctx, report).kind == "planned_stop"


def _child(kind: str, root: Path, folder: Path) -> None:
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity
    from agent_py_agent.agent.user_space import kept_files

    # 重新打开的进程和正式的网关、终端一样会写：上一个进程排着队没来得及归档的那几轮，由它先接手再读。
    kept_files.declare_writable_process()
    if kind == "read":
        print(json.dumps([_read_owner(root / "owners" / owner, owner) for owner in _OWNERS]))
        return
    if kind == "batch-read":
        summary = ConversationStore(root).model_usage.summary((root / "thread").read_text())
        print(json.dumps([summary["provider"], _groups(summary)]))
        return

    identity = build_process_identity()
    assert identity["start_time"] and identity["pid"] == os.getpgrp() == os.getsid(0)
    print(json.dumps([identity["pid"], identity["start_time"]]), flush=True)
    assert sys.stdin.readline().strip() == "start"
    if kind == "gateway":
        _gateway(root, folder, identity)
        return
    if kind == "batch":
        _batch(root)
    else:
        _record(root, details=kind != "default")
    print(time.monotonic(), flush=True)
    if kind in ("SIGTERM", "SIGKILL"):
        signal.raise_signal(getattr(signal, kind))
        raise AssertionError("信号未终止测试子进程")


def _command(kind, root, folder):
    options = ["-X", "gil=0"] if not getattr(sys, "_is_gil_enabled", lambda: True)() else []
    return [sys.executable, *options, "-m", "agent_py_agent.tests.test_m1_usage_exit",
            kind, str(root), str(folder)]


def _send(proc, line):
    proc.stdin.write(line + "\n")
    proc.stdin.flush()


def _start(proc):
    from agent_py_agent.agent.gateway_parts.daemon_metadata import build_process_identity

    identity = build_process_identity(proc.pid)
    assert json.loads(proc.stdout.readline()) == [proc.pid, identity["start_time"]]
    assert proc.pid == os.getpgid(proc.pid) == os.getsid(proc.pid)
    _send(proc, "start")


def _read(root, *, batch=False):
    command = _command("batch-read" if batch else "read", root, root)
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, start_new_session=True) as proc:
        output, err = proc.communicate(timeout=60)
        assert proc.returncode == 0, err
    return json.loads(output)


@pytest.mark.parametrize("kind", ["normal", "SIGTERM", "SIGKILL", "batch", "default"])
def test_usage_after_exit(tmp_path, kind):
    root = tmp_path / "usage"
    with subprocess.Popen(_command(kind, root, root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, start_new_session=True) as proc:
        _start(proc)
        started = float(proc.stdout.readline())
        code = proc.wait(timeout=60)
        elapsed = time.monotonic() - started
    assert code == (-getattr(signal, kind) if kind.startswith("SIG") else 0)
    observed = _read(root, batch=kind == "batch")
    (tmp_path / "exit.json").write_text(json.dumps({"case": kind, "rc": code, "exit": elapsed, "read": observed}))
    if kind != "batch":
        _assert_records(observed, details=kind != "default")
        return
    assert elapsed < 1
    provider, groups = observed
    assert _values(provider, (*_FIELDS[:2], *_FIELDS[3:], "call_count")) == [12000, 3000, 2000, 1000, 1000]
    assert groups == {name: [6000, 1500, 7500, 1000, 500, 500, 500, 0, 0] for name in _MODELS[:2]}


def test_gateway_stop_reads_both_owners(tmp_path, monkeypatch):
    from agent_py_agent.agent.gateway_parts import daemon_control
    from agent_py_agent.cli import gateway_stop_command as stop
    from agent_py_agent.cli.parser import build_parser

    home = tmp_path / "home"
    monkeypatch.setenv("MY_AGENT_HOME", str(home))
    config = tmp_path / "agent.yaml"
    config.write_text(f'model_backend: echo\nmy_agent_home: "{home}"\n', encoding="utf-8")
    args = build_parser().parse_args(["--config", str(config), "gateway", "stop", "--timeout", "10"])
    agent = stop.make_lightweight_cli_agent_context(args)
    paths = stop.gateway_paths(agent)
    assert paths.root.resolve().is_relative_to(home.resolve())
    root = home / "usage"
    assert root.resolve().is_relative_to(home.resolve())
    with subprocess.Popen(_command("gateway", root, paths.root), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          text=True, start_new_session=True) as proc:
        _start(proc)
        assert proc.stdout.readline().strip() == "ready"
        assert daemon_control.get_running_pid(paths.pid, cleanup_stale=False) == proc.pid

        def wait_child(pid, timeout):
            # 父进程必须亲自 wait，不能用 kill(pid, 0) 轮询尚未回收的子进程。
            assert pid == proc.pid and timeout == 10
            _send(proc, "consume")
            return proc.wait(timeout=timeout) == 0

        monkeypatch.setattr(stop, "wait_for_pid_exit", wait_child)
        monkeypatch.setattr(stop, "terminate_pid", lambda pid: pytest.fail("不应升级为强停"))
        started = time.monotonic()
        assert stop.cmd_gateway_stop(args) == 0
        elapsed = time.monotonic() - started
        assert proc.returncode == 0
    observed = _read(root)
    (tmp_path / "exit.json").write_text(json.dumps({"case": "gateway", "rc": proc.returncode, "exit": elapsed, "read": observed}))
    _assert_records(observed)


def test_standalone_replay_late_attempt_and_missing_model_do_not_move_totals(tmp_path):
    from agent_py_agent.agent.contracts.model_call_ledger import ModelCallProviderAttemptParams
    from agent_py_agent.agent.conversation.auxiliary_model_call import (
        settle_standalone_model_usage,
    )

    ledger = ModelCallLedger()
    store = ConversationStore(tmp_path / "conversations")
    thread = store.threads.get_or_create({"canonical_user_id": "fixture"})
    request = SimpleNamespace(thread=thread, store=store, request_id="request", run_id="run", task_id="task",
                              agent=SimpleNamespace(_model_call_ledger=ledger, conversation_store=store))
    for i, model in enumerate(("model-a", "model-b", "")):
        ledger.started(ModelCallStartedParams(str(i), "fake", model, 20, request_id="request", run_id="run"))
    ledger.finished(ModelCallFinishParams("1", output_tokens=3, cache_suspected=True, provider_usage_reported=True,
                                         provider_usage_fields=("output_tokens", "cache_write_input_tokens")))
    settle_standalone_model_usage(request)
    assert "usage_by_model" not in ledger.cumulative_summary(request_id="request")
    detached = ledger.cumulative_summary(request_id="request", include_model_usage=True)
    b = detached["usage_by_model"]["model-b"]
    assert b["estimated_input_tokens"] == 20 and b["estimated_output_tokens"] == 0
    assert b["cache_write_input_tokens_reported_call_count"] == 1
    assert b["cache_read_input_tokens_reported_call_count"] == 0 and b["cache_unknown_count"] == 1
    b["input_tokens"] = 999
    ledger.finished(ModelCallFinishParams("0", input_tokens=70, output_tokens=7, provider_usage_reported=True,
                                         provider_usage_fields=("input_tokens", "output_tokens", "cache_read_input_tokens")))
    ledger.finished(ModelCallFinishParams("2", input_tokens=5, output_tokens=1))
    settle_standalone_model_usage(request)
    ledger.provider_attempt(ModelCallProviderAttemptParams("0", "late-http", "finished"))
    ledger.finished(ModelCallFinishParams("1", output_tokens=999))
    settle_standalone_model_usage(request)
    settle_standalone_model_usage(request)
    usage = ConversationStore(store.storage.root).model_usage
    rows, errors = usage.events_report(thread.thread_id)
    assert not errors and len(rows) == 3 and not _groups(rows[-1].model_calls)
    current = usage.summary(thread.thread_id)
    assert current == usage._exact_summary(thread.thread_id)
    assert current["model_totals_known"] is False
    assert _groups(current) == {"model-a": [70, 7, 77, 0, 0, 1, 0, 1, 0],
                                "model-b": [20, 3, 23, 0, 0, 1, 0, 0, 1]}
    assert current["estimated"]["input_tokens"] == 25 and current["provider"]["output_tokens"] == 10


def test_bounded_details_keep_typed_usage_not_supplied_metadata(tmp_path):
    from agent_py_agent.agent.agent_core.model.llm_metrics import (
        LLM_RECORDS_METADATA_MAX_BYTES,
        make_record_sink,
    )

    agent = SimpleNamespace(home_paths=SimpleNamespace(owner_home_dir=tmp_path, owner_id="fixture"),
                            config=SimpleNamespace(llm_call_records_enabled=True))
    ledger = ModelCallLedger(ModelCallLedgerOptions(record_sink=make_record_sink(agent)))
    ledger.started(ModelCallStartedParams("call", "fake", "model", 10, metadata={
        "usage_facts": {"cache_hit": True, "body": "not-saved"}, "prompt": "not-saved",
        "note": "a" * LLM_RECORDS_METADATA_MAX_BYTES,
    }))
    ledger.finished(ModelCallFinishParams("call", output_tokens=1, cache_suspected=True))
    with closing(sqlite3.connect(runtime_db_path(tmp_path).as_uri() + "?mode=ro", uri=True)) as conn:
        raw, = conn.execute("SELECT metadata_json FROM llm_call_records").fetchone()
    assert len(raw.encode()) <= LLM_RECORDS_METADATA_MAX_BYTES and "not-saved" not in raw
    facts = json.loads(raw)["usage_facts"]
    assert facts["cache_hit"] is None and facts["cache_write_input_tokens"] is None
    assert facts["total_tokens"] == 11 and not facts["input_reported"] and not facts["output_reported"]


def test_legacy_coverage_and_regression_keep_their_original_scope(tmp_path):
    from agent_py_agent.agent.runtime_errors import DataCorruptionError

    ledger = ModelCallLedger()
    store = ConversationStore(tmp_path / "thread")
    thread_id = store.threads.get_or_create({"canonical_user_id": "fixture"}).thread_id
    usage = store.model_usage
    for request in ("old", "new"):
        ledger.started(ModelCallStartedParams(request, "fake", "model", 10, request_id=request))
        ledger.finished(ModelCallFinishParams(request, output_tokens=1))
        summary = ledger.cumulative_summary(request_id=request, include_model_usage=request == "new")
        row = dict(thread_id=thread_id, request_id=request, model_calls={"schema": "model_call_summary.v1", **summary})
        usage.append_snapshot_once(row)
    result = usage.summary(thread_id)
    assert result["model_totals_known"] is False
    assert result["estimated"]["input_tokens"] == 20
    assert result["usage_by_model"]["model"]["input_tokens"] == 10
    row["model_calls"]["usage_by_model"]["model"]["input_tokens"] = 0
    with pytest.raises(DataCorruptionError, match="usage_by_model.input_tokens"):
        usage.append_snapshot_once(row)
    assert usage.summary(thread_id) == result


if __name__ == "__main__":
    _child(sys.argv[1], Path(sys.argv[2]), Path(sys.argv[3]))
