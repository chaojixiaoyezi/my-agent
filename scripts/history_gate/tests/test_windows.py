"""只测窗口归并、回执和红线的合同，文件调用数由真实网关实测。"""

import json
from contextlib import contextmanager
from io import StringIO

import pytest

from scripts.history_gate import measure
from scripts.history_gate.compare import write_comparison
from scripts.history_gate.counter import QUESTIONS
from scripts.history_gate.measure import select_samples
from scripts.history_gate.seed import check_log, check_tools


def test_each_first_has_its_own_ready_gateway_and_no_intervening_request(monkeypatch):
    events = []

    class Clock:
        def wait(self, seconds):
            events.append(seconds)

    class Calls:
        def so_far(self):
            return 0

        @contextmanager
        def phase(self, name):
            events.append(name)
            yield

    class Client:
        def ask(self, tools=(), *, user="local-agent"):
            events.append((user, len(tools)))
            return {"ok": True, "status": "done", "tool_calls": len(tools), "id": str(len(events))}

        def terminal(self):
            return self.ask(user="terminal")

        def control(self, command):
            events.append(command)

    @contextmanager
    def record(root, calls, log, name, errors):
        events.append("ready " + name)
        yield Client()
        events.append("stop " + name)

    monkeypatch.setattr(measure, "recorded_gateway", record)
    monkeypatch.setattr(measure, "Event", Clock)
    _, requests, errors = measure.windows(None, Calls(), None, 180)
    assert not errors
    assert set(requests) == {f"{name}.{n}" for name in QUESTIONS for n in (1, 2)}
    assert events.count(("local-agent", 5)) == events.count(("local-agent", 1)) == 2
    assert events.count(("terminal", 0)) == events.count((measure.people()[0], 0)) == 2
    assert events.index("/new") < events.index(180) < events.index("plain.1")
    assert events.index("feishu.1") < events.index(60) < events.index("plain.2")
    assert events[events.index("stop gateway"):] == [
        "stop gateway", "ready first.1", 20, "first.1", ("local-agent", 0), "stop first.1",
        "ready first.2", 20, "first.2", ("local-agent", 0), "stop first.2",
    ]


def test_finished_gateway_retains_diagnostics_without_accepting_a_bad_seed_or_partial_stop(tmp_path, monkeypatch):
    errors = {}
    summary = '[gateway-owner-maintenance] {"failed": 19, "ran": 21}'
    stop = "status=stopped drain_complete=true"

    @contextmanager
    def serve(root, preload, *, log_name):
        yield
        (root / log_name).write_text(f"{summary}\n{stop}\n", encoding="utf-8")

    monkeypatch.setattr(measure, "gateway", serve)
    with (tmp_path / "combined.log").open("wb") as log:
        with measure.recorded_gateway(tmp_path, measure.CounterFile(tmp_path, tmp_path), log, "gateway", errors):
            assert not errors
        assert errors == {"gateway": [summary]}
        with pytest.raises(RuntimeError, match="failed"):
            check_log(tmp_path / "gateway.log")
        stop = "status=stopped drain_complete=false"
        with pytest.raises(RuntimeError, match="完整停机"):
            with measure.recorded_gateway(tmp_path, measure.CounterFile(tmp_path, tmp_path), log, "first.1", errors):
                assert "first.1" not in errors
    assert (tmp_path / "combined.log").read_text(encoding="utf-8").count(summary) == 2


def test_keeps_the_cheaper_whole_request_including_first():
    totals = {"idle": 2300, "warm": 800_000}
    for index, name in enumerate(QUESTIONS):
        totals[name + ".1"] = 4000 + index
        totals[name + ".2"] = 4002
    chosen = select_samples(totals)
    assert chosen == {"idle": "idle", "warm": "warm", "first": "first.1", "plain": "plain.1",
                      "tool": "tool.1", "tools5": "tools5.2", "terminal": "terminal.2", "feishu": "feishu.2"}
    totals["first.2"] = 0
    with pytest.raises(ValueError, match="first.2"):
        select_samples(totals)


@pytest.mark.parametrize("window", ["first", "tools5"])
def test_new_windows_use_the_same_32_call_boundary(window):
    def profile(n, calls):
        rows = {name: [["gateway", "owner_scan", calls if name == window else 1000]]
                for name in (*QUESTIONS, "idle")}
        return {"conversations": n, "feishu": rows.pop("feishu"),
                "warm": [["gateway", "startup", n * 100]], "counts": rows}

    one = profile(4500, 3000)
    assert write_comparison(one, profile(45000, 3032), 32, StringIO()) == 0
    report = StringIO()
    assert write_comparison(one, profile(45000, 3033), 32, report) == 1
    assert f"{window}\towner_scan\t合计\t\t3000\t3033\t33\t是" in report.getvalue()
    one["log_errors"] = {"gateway": ['{"failed": 19}']}
    diagnostic = StringIO()
    assert write_comparison(one, profile(45000, 3033), 32, diagnostic) == 2
    assert diagnostic.getvalue() == report.getvalue()


def test_five_successful_reads_require_five_distinct_turns(tmp_path):
    index = tmp_path / "blobs/tool_outputs/index.jsonl"
    index.parent.mkdir(parents=True)
    rows = [dict(request_id="measured", ok=True, tool="read_file", turn_id=f"turn-{i}", call_id=f"call-{i}")
            for i in range(5)]

    def check(entries):
        index.write_text("".join(json.dumps(row) + "\n" for row in entries), encoding="utf-8")
        check_tools(tmp_path, {"measured": ["read_file"] * 5})

    check(rows)
    for broken in (rows[:-1], [*rows, rows[0]], [*rows[:-1], dict(rows[-1], ok=False)],
                   [*rows[:-1], dict(rows[-1], turn_id="turn-0")], [*rows[:-1], dict(rows[-1], call_id="call-0")]):
        with pytest.raises(RuntimeError):
            check(broken)
