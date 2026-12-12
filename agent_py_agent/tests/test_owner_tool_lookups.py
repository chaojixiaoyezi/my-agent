"""同一组只读工具合同分别经普通 TUI 和飞书个人空间验证。"""
import json

import pytest

from agent_py_agent.agent.assets.script_store import ScriptStore
from agent_py_agent.agent.scheduler.repository import SchedulerJobCreateRequest
from agent_py_agent.tests.test_asset_search_actions import IDENTITIES, _agent


@pytest.fixture(scope="module", params=IDENTITIES, ids=["tui", "feishu"])
def owner(tmp_path_factory, request):
    root = tmp_path_factory.mktemp("lookup")
    with pytest.MonkeyPatch.context() as env:
        agent = _agent(root, env, request.param)
        yield agent


def _read(owner, tool, **params):
    result = owner.tools.tools[tool].execute(params)
    assert result.ok and not result.error_code, result.output
    return json.loads(result.output)


@pytest.fixture(scope="module")
def monitor(owner):
    return owner.scheduler_repository.create_job(SchedulerJobCreateRequest(
        name="stock-watch", prompt="统计库存", thread_id="thread-1", creator={"local": True},
        schedule={"kind": "every", "every_seconds": 3600, "timezone": "UTC", "anchor_at": 1000},
        now=1000.0))[0]


def test_lists_are_bounded_and_pageable(owner, monitor, monkeypatch):
    # 在真实 owner 的读取边界放大投影，专测分页，不作为存储或性能验收。
    size = 1024
    jobs = [dict(monitor, job_id=f"job_{i:032x}", name=f"stock-{i:04d}") for i in range(size)]
    scripts = [{"id": f"stock-{i:04d}", "summary": "库存核对"} for i in range(size)]
    monkeypatch.setattr(owner.scheduler_repository, "list_jobs", lambda: (jobs, []))
    monkeypatch.setattr(ScriptStore, "list_scripts", lambda self, *, errors: scripts)
    for tool, args, key, field in (
        ("schedule", {"action": "list"}, "jobs", "job_id"),
        ("schedule", {"action": "search", "query": "stock"}, "jobs", "job_id"),
        ("scripts", {"action": "find", "query": "*"}, "scripts", "script_id"),
        ("scripts", {"action": "find", "query": "库存核对"}, "scripts", "script_id"),
    ):
        first = _read(owner, tool, **args, limit=size)
        assert first["total"] == size and first["has_more"]
        assert 0 < len(first[key]) == first["next_offset"] <= 8 and "offset" in first["page_hint"]
        second = _read(owner, tool, **args, offset=first["next_offset"])
        assert second[key] and not {row[field] for row in first[key]} & {row[field] for row in second[key]}
        last = _read(owner, tool, **args, offset=size - 1)
        assert len(last[key]) == 1 and not last["has_more"] and last["next_offset"] is None
