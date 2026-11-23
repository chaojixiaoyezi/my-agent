"""S1-7：子代理记录规范化按类型缓存 dataclass 字段名集合；重复加载不再遍历 fields()，还原语义不变。"""
from __future__ import annotations

from dataclasses import asdict, fields

import pytest

from agent_py_agent.agent.subagents.manager import SubAgentManager
from agent_py_agent.agent.subagents.models import QualityContract, SubAgentTask
from agent_py_agent.agent.subagents.services.persistence import model_normalizers
from agent_py_agent.agent.subagents.services.persistence.service import task_from_payload


def test_field_names_are_a_cached_read_only_set():
    names = model_normalizers._field_names(QualityContract)
    assert names == frozenset(item.name for item in fields(QualityContract))
    # 同一类型返回同一个只读集合：缓存值被多线程共享，不能让调用方改写。
    assert model_normalizers._field_names(QualityContract) is names
    with pytest.raises(AttributeError):
        names.add("injected")  # type: ignore[attr-defined]


def test_repeated_task_loads_do_not_walk_dataclass_fields_again(tmp_path, monkeypatch):
    manager = SubAgentManager(tmp_path / "subs")
    task = manager.create_run(goal="整理 fixture 清单", thought="按清单核对", plan=["inspect"])
    payload = asdict(task)
    payload["future_generation_field"] = {"kept": True}
    calls: list[type] = []
    real_fields = model_normalizers.fields

    def counting_fields(model):
        calls.append(model)
        return real_fields(model)

    monkeypatch.setattr(model_normalizers, "fields", counting_fields)
    # 清掉本进程已缓存的值，让首次加载真实走一遍 fields()。
    getattr(model_normalizers._field_names, "cache_clear", lambda: None)()
    first = task_from_payload(dict(payload))
    walked = len(calls)
    second = task_from_payload(dict(payload))
    # 首次加载每个模型类型最多遍历一次字段（旧实现对 SubAgentTask 按键各算两遍，约 300 次）；再次加载为零次。
    assert SubAgentTask in calls and walked == len(set(calls))
    assert len(calls) == walked
    # 还原语义不变：已知字段照常还原，未知字段原样留在 extras。
    assert first.id == second.id == task.id and first.goal == task.goal
    assert first._extra_fields["future_generation_field"] == {"kept": True}
    assert second._extra_fields["future_generation_field"] == {"kept": True}
