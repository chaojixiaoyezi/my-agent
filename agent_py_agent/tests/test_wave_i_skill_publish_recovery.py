import json
import shutil
import subprocess
import sys
from dataclasses import replace

import pytest

from agent_py_agent.agent.capability.skill_learning_promotion import propose_or_promote_skill
from agent_py_agent.agent.capability.skill_learning_publish import (
    CODE_NAME_BLOCKED,
    CODE_TARGET_USER_OWNED,
    CODE_USER_MODIFIED,
    PublishRequest,
    SkillLearningGateError,
    publish_learned_skill,
    render_learned_skill,
)
from agent_py_agent.agent.capability.skill_learning_store import (
    SkillLearningStore,
    SkillLearningStoreError,
)
from agent_py_agent.agent.user_space.owner_resolver import OwnerIdentity, ensure_owner_home
from agent_py_agent.tests.test_wave7_autonomous_learning_closure import decision

_CRASH_PUBLISH = """
import os
import sys
from agent_py_agent.agent.capability.skill_learning_publish import publish_learned_skill
from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore
from agent_py_agent.tests.test_wave_i_skill_publish_recovery import _publication

store = SkillLearningStore(sys.argv[1], sys.argv[2])
save_version = store.save_version
save_registry = store.save_registry
save_intent = store.save_publish_intent

def interrupt_intent(intent):
    save_intent(intent)
    if sys.argv[4] == "prepared_only":
        os._exit(91)

def interrupt_registry(registry):
    save_registry(registry)
    if sys.argv[4] == "after_registry":
        os._exit(91)

def interrupt(*args):
    if sys.argv[4] in {"after_version", "after_registry"}:
        save_version(*args)
        if sys.argv[4] == "after_registry":
            return
    os._exit(91)

store.save_version = interrupt
store.save_registry = interrupt_registry
store.save_publish_intent = interrupt_intent
publish_learned_skill(store, _publication(store, sys.argv[3]))
"""


_CRASH_DISCARD = """
import os
import sys
from agent_py_agent.agent.capability import skill_learning_publish as publisher
from agent_py_agent.agent.capability.skill_learning_store import SkillLearningStore
from agent_py_agent.tests.test_wave_i_skill_publish_recovery import _publication

store = SkillLearningStore(sys.argv[1], sys.argv[2])
discard = publisher._rollback_created_skill

def interrupt(*args, **kwargs):
    if sys.argv[3] != "before_cleanup":
        discard(*args, **kwargs)
    os._exit(92)

publisher._rollback_created_skill = interrupt
if sys.argv[3] == "recovery":
    store.recover_lifecycle()
else:
    def fail_version(*_args):
        raise OSError("version write failed")
    store.save_version = fail_version
    publisher.publish_learned_skill(store, _publication(store, "create"))
"""


def _publication(store, kind):
    candidate = decision()
    expected = {}
    if kind == "update":
        current = store.load_registry().skills[candidate.name]
        candidate = replace(candidate, decision="update", body=candidate.body + "\n复查日期排序。")
        expected = {"expected_revision": current.revision, "expected_sha256": current.sha256}
    return PublishRequest(candidate, {"operation_id": f"original-{kind}", "run_id": "run-original"},
                          **expected)


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "learned-user")],
                         ids=["local-main", "feishu-scoped"])
@pytest.mark.parametrize("kind", ["create", "update"])
@pytest.mark.parametrize("interruption", ["prepared_only", "before_version", "after_version", "after_registry", "user_edit", "replaced_inode", "replaced_old_inode", "user_delete"])
def test_skill_publication_recovers_only_its_prepared_body(tmp_path, owner, kind, interruption):
    home = ensure_owner_home(tmp_path, owner).home_dir
    store = SkillLearningStore(home / "data" / "skill_learning", home / "skills")
    if kind == "update":
        publish_learned_skill(store, _publication(store, "create"))
    source = _publication(store, kind)
    editor_file = tmp_path / "editor-temp"
    if kind == "update" and interruption == "replaced_old_inode":
        # 旧正文仍在位时分配替换文件，避免更新后复用旧 inode。
        editor_file.touch()
    result = subprocess.run(
        [sys.executable, "-c", _CRASH_PUBLISH, str(store.directory), str(store.skills_root), kind, interruption],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert result.returncode == 91, result.stderr

    reopened = SkillLearningStore(store.directory, store.skills_root)
    name = source.decision.name
    installed = reopened.skill_path(name)
    wanted = render_learned_skill(source.decision)
    pending = reopened.load_publish_intent()
    assert reopened.load_registry().pending_operation is None
    assert pending["operation_id"] == source.request["operation_id"]
    version = 1 if kind == "create" else 2
    assert pending["candidate_revision"] == version
    assert reopened.read_version(name, version) == (wanted if interruption in {"after_version", "after_registry"} else None)

    if interruption == "prepared_only":
        if kind == "create":
            assert not installed.exists()
        else:
            assert installed.read_text() == reopened.read_version(name, 1)
        prepared = home / pending["source_rel"]
        assert prepared.exists()
        recovered = reopened.recover_lifecycle()
        assert recovered["completed"] and recovered["kind"] == "publish"
        assert not prepared.exists()
        assert reopened.load_publish_intent() is None
        event = publish_learned_skill(reopened, source)
    elif interruption == "user_delete":
        assert installed.read_text() == wanted
        shutil.rmtree(installed.parent)
        recovered = reopened.recover_lifecycle()
        assert recovered["handoff"] == "user_modified"
        with pytest.raises(SkillLearningGateError) as conflict:
            publish_learned_skill(reopened, source)
        assert conflict.value.code == (CODE_NAME_BLOCKED if kind == "create" else CODE_TARGET_USER_OWNED)
        assert not installed.exists()
        assert reopened.read_version(name, version) is None
        return
    elif interruption in {"user_edit", "replaced_inode", "replaced_old_inode"}:
        assert installed.read_text() == wanted
        if interruption == "replaced_old_inode":
            user_text = reopened.read_version(name, 1) or wanted
        elif interruption == "replaced_inode":
            user_text = wanted
        else:
            user_text = wanted + "\n用户自己补记。"
        editor_file.write_text(user_text)
        editor_file.replace(installed)
        if interruption == "replaced_old_inode":
            if kind == "update":
                edited_file = installed.stat()
                assert [edited_file.st_dev, edited_file.st_ino] != pending["publish_old_binding"][1]
            recovered = reopened.recover_lifecycle()
            assert recovered["handoff"] == "user_modified"
            if kind == "update":
                with pytest.raises(SkillLearningGateError) as conflict:
                    publish_learned_skill(reopened, source)
                assert conflict.value.code == CODE_TARGET_USER_OWNED
        else:
            with pytest.raises(SkillLearningGateError) as conflict:
                propose_or_promote_skill(reopened, source)
            assert conflict.value.code == CODE_USER_MODIFIED
        assert installed.read_text() == user_text
        assert reopened.read_version(name, version) is None
        assert reopened.load_publish_intent() is None
        return
    else:
        assert installed.read_text() == wanted
        if interruption in {"after_version", "after_registry"}:
            recovered = reopened.recover_lifecycle()
            assert recovered["completed"] and recovered["kind"] == "publish"
        event = propose_or_promote_skill(reopened, source)
    assert (event.event, event.version) == ("published" if kind == "create" else "updated", version)
    registered = reopened.load_registry()
    assert registered.pending_operation is None
    assert reopened.load_publish_intent() is None
    assert registered.skills[name].last_operation_id == source.request["operation_id"]
    assert registered.skills[name].sha256 == event.sha256
    assert reopened.read_version(name, version) == wanted
    assert any(row["sha256"] == event.sha256 for row in registered.assets.values())
    assert publish_learned_skill(reopened, source) == event


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "learned-user")],
                         ids=["local-main", "feishu-scoped"])
@pytest.mark.parametrize("route", ["recovery", "rollback"])
def test_restart_after_interrupted_create_discard_allows_original_retry(tmp_path, owner, route):
    home = ensure_owner_home(tmp_path, owner).home_dir
    store = SkillLearningStore(home / "data" / "skill_learning", home / "skills")
    source = _publication(store, "create")
    if route == "recovery":
        prepared = subprocess.run(
            [sys.executable, "-c", _CRASH_PUBLISH, str(store.directory), str(store.skills_root), "create", "prepared_only"],
            capture_output=True, text=True, check=False, timeout=30,
        )
        assert prepared.returncode == 91, prepared.stderr

    discarded = subprocess.run(
        [sys.executable, "-c", _CRASH_DISCARD, str(store.directory), str(store.skills_root), route],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert discarded.returncode == 92, discarded.stderr
    pending = store.load_publish_intent()
    assert pending["phase"] == "discarding"
    assert not (home / pending["source_rel"]).exists()
    assert not store.skill_path(source.decision.name).exists()

    outcome = store.recover_lifecycle()
    assert outcome["completed"] and "handoff" not in outcome
    registry = store.load_registry()
    assert registry.pending_operation is None
    assert source.decision.name not in registry.blocked_names
    assert publish_learned_skill(store, source).event == "published"


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "learned-user")],
                         ids=["local-main", "feishu-scoped"])
@pytest.mark.parametrize("point", ["rename", "validation", "sync"])
def test_create_install_failure_discards_under_the_same_durable_intent(tmp_path, monkeypatch, owner, point):
    import os

    from agent_py_agent.agent.capability import skill_learning_publish as publisher

    home = ensure_owner_home(tmp_path, owner).home_dir
    store = SkillLearningStore(home / "data" / "skill_learning", home / "skills")
    source = _publication(store, "create")
    target = store.learned_root / source.decision.name

    def identity(stat):
        return stat.st_dev, stat.st_ino

    def is_target(fd, path):
        return path.exists() and identity(path.stat()) == identity(os.fstat(fd))

    rename, sync, read = os.rename, os.fsync, publisher._read_staged_text

    def rename_with_fault(src, dst, **kwargs):
        if os.fsdecode(src).startswith(".publish_") and dst == target.name:
            raise OSError("create final rename failed")
        return rename(src, dst, **kwargs)

    def sync_with_fault(fd):
        if target.exists() and is_target(fd, target.parent):
            raise OSError("create parent sync failed")
        return sync(fd)

    def read_with_fault(fd, **kwargs):
        if is_target(fd, target):
            raise OSError("create installed identity read failed")
        return read(fd, **kwargs)

    with monkeypatch.context() as patch:
        if point == "rename":
            patch.setattr(os, "rename", rename_with_fault)
        elif point == "sync":
            patch.setattr(os, "fsync", sync_with_fault)
        else:
            patch.setattr(publisher, "_read_staged_text", read_with_fault)
        with pytest.raises(SkillLearningGateError, match="INSTALL_FAILED"):
            publish_learned_skill(store, source)

    pending = store.load_publish_intent()
    assert pending["operation_id"] == source.request["operation_id"]
    assert pending["phase"] == "discarding"
    assert not target.exists()
    assert not (home / pending["source_rel"]).exists()
    recovered = store.recover_lifecycle()
    assert recovered["completed"] and "handoff" not in recovered
    assert publish_learned_skill(store, source).event == "published"


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "learned-user")],
                         ids=["local-main", "feishu-scoped"])
def test_create_discard_preserves_user_attachment_added_after_crash(tmp_path, owner):
    home = ensure_owner_home(tmp_path, owner).home_dir
    store = SkillLearningStore(home / "data" / "skill_learning", home / "skills")
    source = _publication(store, "create")
    interrupted = subprocess.run(
        [sys.executable, "-c", _CRASH_DISCARD, str(store.directory), str(store.skills_root), "before_cleanup"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert interrupted.returncode == 92, interrupted.stderr
    assert store.load_publish_intent()["phase"] == "discarding"
    installed = store.skill_path(source.decision.name)
    attachment = installed.with_name("notes.md")
    attachment.write_text("用户添加的说明。")

    recovered = store.recover_lifecycle()
    assert recovered["handoff"] == "user_modified"
    assert attachment.read_text() == "用户添加的说明。"
    assert installed.read_text() == render_learned_skill(source.decision)
    assert store.load_registry().pending_operation is None
    assert store.load_publish_intent() is None
    assert store.read_version(source.decision.name, 1) is None


@pytest.mark.parametrize("owner", [OwnerIdentity.local_main(), OwnerIdentity.provider_user("feishu", "learned-user")],
                         ids=["local-main", "feishu-scoped"])
def test_recovery_migrates_legacy_intent_and_keeps_pin_change(tmp_path, owner):
    home = ensure_owner_home(tmp_path, owner).home_dir
    store = SkillLearningStore(home / "data" / "skill_learning", home / "skills")
    publish_learned_skill(store, _publication(store, "create"))
    source = _publication(store, "update")
    name = source.decision.name
    interrupted = subprocess.run(
        [sys.executable, "-c", _CRASH_PUBLISH, str(store.directory), str(store.skills_root), "update", "before_version"],
        capture_output=True, text=True, check=False, timeout=30,
    )
    assert interrupted.returncode == 91, interrupted.stderr
    intent = store.load_publish_intent()
    legacy = {key: value for key, value in intent.items() if key != "expected_record_digest"}
    payload = store.load_registry().to_record()
    store.registry_path.write_text(json.dumps({**payload, "pending_operation": legacy}))

    valid_sidecar = store.publish_intent_path.read_bytes()
    with store.state_lock():
        store.save_publish_intent({**intent, "created_at": intent["created_at"] + 1})
    different_sidecar = store.publish_intent_path.read_bytes()
    legacy_registry = store.registry_path.read_bytes()
    with pytest.raises(SkillLearningStoreError, match="两份发布意图不一致"):
        store.recover_lifecycle()
    assert store.publish_intent_path.read_bytes() == different_sidecar
    assert store.registry_path.read_bytes() == legacy_registry
    store.publish_intent_path.unlink()

    with store.state_lock():
        registry = store.load_registry()
    assert store.publish_intent_path.read_bytes() == valid_sidecar
    assert json.loads(store.registry_path.read_bytes()) == payload
    record = registry.skills[name]
    with store.state_lock():
        store.save_registry(replace(
            registry, skills={name: replace(record, maintenance={**record.maintenance, "pinned": True})},
        ))
    assert store.recover_lifecycle()["completed"]
    assert store.load_registry().skills[name].maintenance["pinned"] is True
    assert store.skill_path(name).read_text() == render_learned_skill(source.decision)
    assert store.load_publish_intent() is None
