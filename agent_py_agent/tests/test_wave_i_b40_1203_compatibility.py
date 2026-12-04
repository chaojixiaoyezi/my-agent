"""用 1203 原版代码校验 Wave I 在三个发布断点留下的持久状态。"""

import subprocess
import sys
from pathlib import Path

import pytest

from agent_py_agent.agent.capability import skill_learning_publish, skill_learning_store
from agent_py_agent.agent.user_space.owner_quota import OwnerQuotaExceeded, OwnerQuotaProjection
from agent_py_agent.tests import test_skill_learning_queue_recovery as queue_recovery
from agent_py_agent.tests.test_skill_learning import NAME, _FakeBackend, _output

learning_owner = queue_recovery.learning_owner
_REPO = Path(__file__).resolve().parents[2]
_CHECK_1203 = """
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from types import ModuleType, SimpleNamespace

from agent_py_agent.agent.capability import skill_learning, skill_learning_store


def load_1203(current):
    name = current.__name__
    source = f"ab49748e1:{name.replace('.', '/')}.py"
    blob = subprocess.check_output(["git", "show", source])
    historical = ModuleType(name)
    historical.__file__ = source
    historical.__package__ = current.__package__
    sys.modules[name] = historical
    exec(compile(blob, source, "exec"), historical.__dict__)
    return historical


old_store = load_1203(skill_learning_store)
old_engine = load_1203(skill_learning)
assert old_engine.learning_source_version is old_store.learning_source_version
store = old_store.SkillLearningStore(Path(sys.argv[1]), Path(sys.argv[2]))
assert store.registry_path.is_file()
registry = store.load_registry()
assert registry.pending_operation is None


class RequestValidated(Exception):
    pass


def stop_after_request_validation(request):
    assert request["request_key"] == sys.argv[3]
    assert request["attempt_id"] == sys.argv[4]
    raise RequestValidated


service = old_engine.SkillLearningService(
    store, old_engine.SkillLearningSettings(autonomous_verified=True),
    old_engine.SkillLearningRuntime(backend=object(), snapshot_provider=lambda: SimpleNamespace(entries=())),
)
service._validate_lesson_source = stop_after_request_validation
with store.run_lock():
    try:
        outcome = service._run_first()
    except RequestValidated:
        pass
    else:
        raise AssertionError((outcome.status, outcome.code))

# 用 1203 原版写回无关的有效台账字段，再交还同一份磁盘状态。
with store.state_lock():
    store.save_registry(replace(registry, blocked_names={*registry.blocked_names, "independent-user-skill"}))
"""


@pytest.mark.parametrize("phase", ["inflight", "quota-retry", "discarding"])
def test_1203_accepts_interrupted_wave_i_then_wave_i_resumes(learning_owner, monkeypatch, phase):
    backend = _FakeBackend(_output())
    service = queue_recovery._service(learning_owner, backend)
    store = service.store
    request = queue_recovery._lesson(learning_owner)
    assert store.enqueue(request) == "queued"
    [path] = store.pending_requests()
    original_request = store.read_request(path)
    check_write = store.check_write
    version_path = store.versions_dir / NAME / "v1.md"

    def stop_at_version(target, text):
        if target != version_path:
            return check_write(target, text)
        if phase == "quota-retry":
            raise OwnerQuotaExceeded(OwnerQuotaProjection(30, 42, 32))
        if phase == "discarding":
            raise OSError("version write failed")
        raise KeyboardInterrupt

    def interrupt_discard(*_args, **_kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(store, "check_write", stop_at_version)
        patch.setattr(skill_learning_publish, "_rollback_created_skill", interrupt_discard)
        if phase == "quota-retry":
            result = service.run_pending()
            assert (result.status, result.code) == ("retry", skill_learning_store.CODE_STORAGE_LIMIT)
        else:
            with pytest.raises(KeyboardInterrupt):
                service.run_pending()

    assert store.skill_path(NAME).is_file()
    assert not version_path.exists()
    intent = store.load_publish_intent()
    operation = intent["operation_id"]
    assert (intent["phase"] == "discarding") == (phase == "discarding")
    assert len(backend.prompts) == 1
    saved_request = path.read_bytes()
    saved_intent = store.publish_intent_path.read_bytes()

    historical = subprocess.run(
        [sys.executable, "-c", _CHECK_1203, str(store.directory), str(store.skills_root),
         request["request_key"], original_request["attempt_id"]],
        cwd=_REPO, capture_output=True, text=True, check=False, timeout=30,
    )
    assert historical.returncode == 0, historical.stderr
    assert path.read_bytes() == saved_request
    assert store.publish_intent_path.read_bytes() == saved_intent

    restarted = queue_recovery._service(learning_owner, backend)
    if phase == "discarding":
        recovery = restarted.store.recover_lifecycle()
        assert recovery["completed"] and "handoff" not in recovery
        assert not store.skill_path(NAME).exists()
        assert not store.publish_intent_path.exists()
    assert restarted.run_pending().status == "published"
    registry = restarted.store.load_registry()
    assert registry.pending_operation is None and "independent-user-skill" in registry.blocked_names
    assert registry.skills[NAME].last_operation_id == operation
    assert version_path.read_bytes() == store.skill_path(NAME).read_bytes()
    assert not store.publish_intent_path.exists() and not path.exists()
    assert len(backend.prompts) == 1
