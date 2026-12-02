from __future__ import annotations

import logging
from types import SimpleNamespace

from agent_py_agent.agent import core
from agent_py_agent.agent.backends.errors import ModelNotConfiguredError
from agent_py_agent.agent.settings import curator_profile


# LLM: 档案不可用是配置状态：每批路由都会解析一次，只在建实例时记一条 info，不逐批记 WARNING；回退原因照常返回给运行记录。
# 函数用途: 覆盖策展档案不可用时的日志频度与回退原因。
def test_unavailable_curator_profile_logs_one_info_per_build_and_no_per_batch_warning(monkeypatch, caplog):
    def unavailable(agent, profile_id):
        raise ModelNotConfiguredError(profile_id=profile_id, profile_reason="profile_not_found")

    monkeypatch.setattr(curator_profile, "curator_model_config", unavailable)
    caplog.set_level(logging.INFO, logger=core.__name__)
    agent = SimpleNamespace(config=None)
    for _ in range(3):  # three batch routes
        assert core._curator_backend(agent, "aux-profile")[3] == "profile_not_found"
    core._build_memory_curator_backend(agent, SimpleNamespace(), SimpleNamespace(model_profile="aux-profile"))
    records = [record for record in caplog.records if record.name == core.__name__]
    assert [record.levelno for record in records] == [logging.INFO]
    assert "profile_not_found" in records[0].getMessage()
