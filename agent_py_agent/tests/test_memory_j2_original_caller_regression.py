"""J2 调用方前像反例：真实候选/Promotion/Lesson 仓库，受控实际类只从原正文 writer 抛出。不是现有 J2 writer 或真实 HTTP 验收。"""

from agent_py_agent.agent.memory_store import lessons
from agent_py_agent.tests.memory_confirmation_fixtures import confirm_candidate
from agent_py_agent.tests.test_memory_j1_write_ports import promotion_resources
from agent_py_agent.tests.test_memory_promotion_v2 import _lesson


def test_lesson_body_write_failure_reports_blocked_without_publication(tmp_path, monkeypatch):
    service, quota = promotion_resources(tmp_path)
    candidate = _lesson(service, content='原隔离 lesson 候选正文', runs=('run-1','run-2'), tasks=('task-1','task-2'))
    error = PermissionError('lesson body write denied')
    cause = OSError('controlled cause')
    error.__cause__ = cause
    seen = []
    def reject_raw(path, text, **kwargs):
        seen.append(path)
        raise error
    monkeypatch.setattr(lessons, 'write_private_text_file_atomic_unlocked', reject_raw)
    result = confirm_candidate(service, candidate.candidate_id)
    assert len(seen) == 1
    assert result.reason_code == "PROMOTION_IO_BLOCKED"
    assert result.status == "approved" and not result.promoted
    assert not service.lessons.list() and service.candidates.get(candidate.candidate_id).status != "promoted"
