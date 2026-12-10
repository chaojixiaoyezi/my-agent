"""MC-20261209 B：模型给出 valid_until 不晚于 valid_from 的候选时只丢该条，日报、其他候选与游标照常提交。

真机（local/main 2026-11-20 起 12 次/日，2026-12-09 06:10Z、10:20Z；飞书 owner u-1 2026-12-05/06 同样出现）：
验证阶段不核有效期先后，整批拖到候选账本提交才抛 ValueError("candidate valid_until must be later than valid_from")，
记成 CURATOR_COMMIT_FAILED（确定性重放码），同一输入连败三次打开熔断。TUI 与飞书 owner 同一路径参数化覆盖。
"""
from __future__ import annotations

import pytest

from agent_py_agent.tests.test_memory_curator_v2 import (
    _conversation,
    _service,
    _StaticStructuredBackend,
    _valid_output,
)

_OWNERS = ["local/main", "feishu/ou_mc_fixture_owner"]
_WINDOWS = {
    # 与提交端同一口径：带时区的 ISO 时间归一到 UTC 后比较；+08:00 的 14:10 晚于 UTC 06:00。
    "inverted": ("2026-12-09T14:10:00+08:00", "2026-12-09T06:00:00+00:00"),
    "equal": ("2026-12-09T06:10:00+00:00", "2026-12-09T14:10:00+08:00"),
    "unparseable_from": ("next tuesday", "2026-12-31T00:00:00+00:00"),
}


@pytest.mark.parametrize("owner_id", _OWNERS)
@pytest.mark.parametrize("window", sorted(_WINDOWS))
def test_invalid_validity_window_drops_only_that_candidate(tmp_path, owner_id, window):
    store, thread, message = _conversation(tmp_path)
    output = _valid_output(thread.thread_id, message.message_id, message.content)
    invalid = dict(output["candidates"][0])
    invalid["subject_key"] = f"{invalid['subject_key']}.window"
    invalid["valid_from"], invalid["valid_until"] = _WINDOWS[window]
    output["candidates"].insert(0, invalid)
    service = _service(tmp_path, _StaticStructuredBackend(output), store, owner_id=owner_id)

    result = service.run(reason="admin")

    assert (result.status, result.failure_code) == ("succeeded", "")
    assert "dropped_evidence:candidate:candidate_validity_window_invalid" in result.warnings
    assert service.state_store.load().per_thread_cursors == {thread.thread_id: message.message_id}
    assert service.state_store.load().consecutive_failures == 0
    candidates = service.candidate_service.list()
    assert [item.subject_key for item in candidates] == [output["candidates"][1]["subject_key"]]
    assert len(service.daily_store.list(day="1970-01-01")) == 1


@pytest.mark.parametrize("owner_id", _OWNERS)
def test_valid_window_is_kept_unchanged(tmp_path, owner_id):
    store, thread, message = _conversation(tmp_path)
    output = _valid_output(thread.thread_id, message.message_id, message.content)
    output["candidates"][0]["valid_from"] = "2026-12-09T06:00:00+00:00"
    output["candidates"][0]["valid_until"] = "2026-12-09T14:10:00+08:00"
    service = _service(tmp_path, _StaticStructuredBackend(output), store, owner_id=owner_id)

    result = service.run(reason="admin")

    assert (result.status, result.failure_code) == ("succeeded", "")
    assert not any(item.startswith("dropped_evidence:") for item in result.warnings)
    [candidate] = service.candidate_service.list()
    assert (candidate.valid_from, candidate.valid_until) == ("2026-12-09T06:00:00+00:00", "2026-12-09T06:10:00+00:00")
