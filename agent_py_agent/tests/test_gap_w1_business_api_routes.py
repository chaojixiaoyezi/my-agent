"""冷启动导入顺序、完整分片注册与 W1 HTTP 业务路由的运行时回归。"""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.tests import test_gap_w1_wire_roundtrip as roundtrip

wire = roundtrip.wire




@pytest.mark.parametrize("action", ["llm.gateway.test", "llm_records.list"])
def test_registered_w1_business_routes_roundtrip(wire, action):
    status, _, envelope = roundtrip.business(wire, action)
    assert status == 200, envelope
    assert envelope["state"] == "completed" and envelope["error"] is None
    if action == "llm.gateway.test":
        assert envelope["data"]["ok"] is True
        assert envelope["data"]["model"] == "private-alice"
        assert len(wire[2]) == 1
    else:
        assert envelope["data"]["items"] == []
        assert wire[2] == []
