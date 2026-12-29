"""登记与能力包只消费同一次打开的文件。测试数据全在本人目录中。"""
import hashlib
import os

import pytest

from agent_py_agent.agent.artifacts.registry import (
    ArtifactRegistration,
    register_artifact,
    registry_path,
)
from agent_py_agent.agent.capability import pack_verification_matching as matching
from agent_py_agent.agent.capability import pack_verification_originals as originals
from agent_py_agent.agent.capability import pack_verifier_runner
from agent_py_agent.agent.common.nofollow_fs import NoFollowPathError


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/u"])
def home(tmp_path, request):
    root = tmp_path / request.param
    (root / "project").mkdir(parents=True)
    return root


def test_registry_refuses_unbound_alias_and_accepts_moved_file(home, tmp_path):
    project = home / "project"
    link = project / "alias"
    link.symlink_to(tmp_path / "absent")
    with pytest.raises(NoFollowPathError, match="链接"):
        register_artifact(ArtifactRegistration(workspace_root=project, path=link))
    assert not registry_path(project).exists()
    link.unlink()
    target = home / "target"
    target.write_bytes(b"verified")
    link.symlink_to(target)
    result = register_artifact(ArtifactRegistration(workspace_root=project, path=link))
    assert result.path == str(target)
    assert (result.size_bytes, result.sha256) == (8, hashlib.sha256(b"verified").hexdigest())


def test_registry_checks_the_opened_source(home):
    path = home / "project/output"
    path.write_bytes(b"test")
    os.link(path, home / "second")
    with pytest.raises(NoFollowPathError):
        register_artifact(ArtifactRegistration(workspace_root=path.parent, path=path))
    assert not registry_path(path.parent).exists()


def test_optional_copy_and_verifier_share_regular_file_rule(home):
    path = home / "project/source"
    content = b'{"id": 1}'
    path.write_bytes(content)
    os.link(path, home / "second")
    destination = home / "task/data/pack_verification"
    digest = hashlib.sha256(content).hexdigest()
    assert not originals._store_copy(path, destination, digest)
    assert not destination.exists()
    assert matching.file_state(path) is None
    assert not matching.file_readable(path, None)
    assert matching._json_document(path) is None
    with pytest.raises(NoFollowPathError):
        pack_verifier_runner._file_sha256(path)
    (home / "second").unlink()
    assert originals._store_copy(path, destination, digest)
    assert matching.file_state(path).sha256 == digest
    assert matching._json_document(path) == {"id": 1}
    assert pack_verifier_runner._file_sha256(path) == digest


def test_originals_manifest_uses_a_private_name(home):
    folder = home / "task/data/pack_verification"
    folder.mkdir(parents=True)
    manifest = folder / originals.ORIGINALS_MANIFEST
    original = folder / "previous"
    original.write_bytes(b'{"files":[]}')
    manifest.symlink_to(original)
    assert originals.load_task_originals(folder) is None
    assert not originals._write_private(manifest, b'{"files":[]}')
    assert manifest.is_symlink()
    manifest.unlink()
    assert originals._write_private(manifest, b'{"files":[]}')
    assert originals.load_task_originals(folder) == {}
