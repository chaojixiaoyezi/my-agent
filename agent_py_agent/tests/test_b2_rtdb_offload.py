"""B2 rtdb：runtime.db 工具结果正文在结算时按预览大小外置（行生来就是回执形态，之后不再原地改写）。"""
from __future__ import annotations

import json

from agent_py_agent.agent.runtime_db import tool_result_blobs as blobs
from agent_py_agent.agent.settings.defaults import default_config_int

# 介于预览上限与旧外置门槛（32000）之间：旧代码一律内联，新代码一律外置。
BODY_CHARS = 6_000


def test_settle_trigger_moves_bodies_above_the_preview_size(tmp_path):
    bound = blobs.tool_result_inline_max_chars()
    assert bound == default_config_int("tool_output_preview_chars")
    assert bound < BODY_CHARS < default_config_int("tool_output_externalize_min_chars")
    result = {"tool": "shell", "ok": True, "output": "结果line " * (BODY_CHARS // 7), "effect_outcome": "confirmed",
              "result_envelope": {"exit_code": 0}, "redacted_input": {"command": "cat file"}}
    slim, blob = blobs.externalize_tool_result(result)
    assert blob is not None and slim["output"] == "" and slim["externalized"]["bytes"] == len(blob.data)
    assert len(json.dumps(slim, ensure_ascii=False)) < bound
    blobs.write_tool_result_blob(tmp_path, blob)
    assert blobs.rehydrate_tool_result(slim, tmp_path) == result
    small = {"ok": True, "output": "x" * (bound // 2)}
    assert blobs.externalize_tool_result(small) == (small, None)
