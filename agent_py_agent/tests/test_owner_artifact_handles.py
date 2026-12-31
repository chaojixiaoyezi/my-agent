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


def test_registry_accepts_a_file_with_a_second_name(home):
    path = home / "project/output"
    path.write_bytes(b"test")
    os.link(path, home / "second")
    done = register_artifact(ArtifactRegistration(workspace_root=path.parent, path=path))
    assert (done.size_bytes, done.sha256, done.status) == (4, hashlib.sha256(b"test").hexdigest(), "ready")


def test_optional_copy_and_verifier_share_regular_file_rule(home, tmp_path):
    path = home / "project/source"
    content = b'{"id": 1}'
    foreign = tmp_path / "owners/providers/feishu/users/other"
    foreign.mkdir(parents=True)
    (foreign / "source").write_bytes(content)
    path.symlink_to(foreign / "source")
    destination = home / "task/data/pack_verification"
    digest = hashlib.sha256(content).hexdigest()
    assert not originals._store_copy(path, destination, digest)
    assert not destination.exists()
    assert matching.file_state(path) is None
    assert not matching.file_readable(path, None)
    assert matching._json_document(path) is None
    with pytest.raises(NoFollowPathError):
        pack_verifier_runner._file_sha256(path)
    path.unlink()
    path.write_bytes(content)
    os.link(path, home / "second")  # 第二个名字不影响验收
    assert originals._store_copy(path, destination, digest)
    assert matching.file_readable(path, None)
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


@pytest.fixture
def moved_project(home):
    root = home / "project"
    (root / "sub").mkdir()
    entry = home / "old"
    entry.symlink_to(root, target_is_directory=True)
    path = root / "sub/doc.json"
    path.write_text('{"kind":"doc","revision":1}')
    return root, entry, path


def _declaration(check_field):
    from agent_py_agent.agent.capability_verification_manifest import (
        DeliverableDeclaration,
        DeliverableFieldMatch,
    )

    field = DeliverableFieldMatch("json", "kind", ("doc",)) if check_field else None
    return DeliverableDeclaration("doc", ("sub/*.json",), field)


@pytest.mark.parametrize("check_field", [False, True])
def test_moved_output_rechecks_revisions(home, moved_project, monkeypatch, check_field):
    from types import SimpleNamespace

    from agent_py_agent.agent.capability import pack_verification_service as service
    from agent_py_agent.agent.capability.pack_verification_hooks import written_paths
    from agent_py_agent.agent.capability_verification_manifest import VerifierDeclaration

    root, entry, path = moved_project
    verifier = VerifierDeclaration("check", "scripts/check.py", "python", "doc", ("{target}",), 5)
    install = SimpleNamespace(package_sha256="a" * 64, manifest=SimpleNamespace(plugin_id="pkg"))
    declarations = SimpleNamespace(deliverables=(_declaration(check_field),), verifiers=(verifier,))
    package = service.PinnedVerificationPackage(install, declarations)
    ledger = service.PackVerificationLedger(home / "task/run.jsonl")
    scope = service._RunScope(home, root, ledger, (package,), None, ("run", "attempt"))
    monkeypatch.setattr(service, "_run_scope", lambda *_: scope)
    first = hashlib.sha256(path.read_bytes()).hexdigest()
    checked = []

    def check(request):
        digest = pack_verifier_runner._file_sha256(request.target)
        checked.append((request.target, digest))
        return service.PackVerificationResult("check", "pkg", "passed" if digest == first else "failed",
                                              target="sub/doc.json", target_sha256=digest)

    monkeypatch.setattr(service, "run_pack_verifier", check)
    paths = written_paths({"target_path": str(entry / "sub/doc.json")})
    results = [service.verify_written_files(None, None, paths)]
    path.write_text('{"kind":"doc","revision":2}')
    results.append(service.verify_written_files(None, None, paths))
    results.append(service.verify_written_files(None, None, paths))
    assert [[item["status"] for item in result] for result in results] == [["passed"], ["failed"], ["failed"]]
    assert checked == [(path, first), (path, hashlib.sha256(path.read_bytes()).hexdigest())]
    assert ledger.written_paths() == {"sub/doc.json"} and ledger.count("result") == 2


@pytest.mark.parametrize("source", ["target", "input"])
def test_missing_digest_never_reuses_a_check(home, moved_project, source, monkeypatch):
    from types import SimpleNamespace

    from agent_py_agent.agent.capability import pack_verification_service as service

    root, _, path = moved_project
    package = SimpleNamespace(installation=SimpleNamespace(package_sha256="a" * 64))
    verifier = SimpleNamespace(id="check")
    ledger = service.PackVerificationLedger(home / "task/run.jsonl")
    scope = service._RunScope(home, root, ledger, (package,), None, ("run", "attempt"))
    extra = root / "input.json"
    extra.write_text("{}")
    monkeypatch.setattr(service, "_resolve_inputs", lambda *_: ((("--source", extra),), {}))
    monkeypatch.setattr(service, "run_pack_verifier",
                        lambda _: service.PackVerificationResult("check", "pkg", "passed", target="sub/doc.json"))
    unverified = extra if source == "input" else path
    with unverified.open("wb") as out:
        out.truncate(matching.MAX_SCAN_HASHED_FILE_BYTES + 1)
    for _ in range(2):
        service._run_once(scope, (package, verifier), path, service.TRIGGER_POST_WRITE)
    assert ledger.count("result") == 2
    assert all(not row["key"] for row in ledger.records())


@pytest.mark.parametrize("mode", ["all", "candidates", "originals"])
def test_moved_workspace_has_one_verified_root(home, moved_project, mode):
    root, entry, path = moved_project
    link = path.with_name("alias.json")
    link.symlink_to(path)
    patterns = ("**/*.json",)
    expected = matching.scan_workspace(root, patterns)
    assert set(expected.files) == {"sub/doc.json"}
    if mode == "all":
        assert matching.scan_workspace(entry, patterns) == expected
    elif mode == "candidates":
        assert matching.scan_workspace_candidates(entry, ["sub/doc.json", "sub/alias.json"], patterns) == expected
    else:
        pack = home / "task/data/pack_verification"
        originals.capture_task_originals((pack, entry), expected, [("pkg", [_declaration(False)])])
        record = originals.load_task_originals(pack)["sub/doc.json"]
        assert record.copied and originals.original_copy_path(pack, record).read_bytes() == path.read_bytes()


def test_registry_size_counts_the_stream_that_was_hashed(home, monkeypatch):
    import io
    import json

    path = home / "project/notes.txt"
    path.write_bytes(b"first")
    original = path.stat()
    open_stream = io.open
    changed = []

    def append_before_first_read(file, mode="r", *args, **kwargs):
        stream = open_stream(file, mode, *args, **kwargs)
        if mode == "rb" and os.path.samestat(os.fstat(stream.fileno()), original):
            with open_stream(path, "ab") as writer:
                writer.write(b"-second")
            changed.append(stream.fileno())
        return stream

    with monkeypatch.context() as watch:
        watch.setattr(io, "open", append_before_first_read)
        record = register_artifact(ArtifactRegistration(workspace_root=path.parent, path=path))
    assert len(changed) == 1
    row = json.loads(registry_path(path.parent).read_text())
    for item in (record.to_dict(), row):
        assert item["status"] == "ready"
        assert item["sha256"] == hashlib.sha256(b"first-second").hexdigest()
        assert item["size_bytes"] == len(b"first-second")


def test_subagent_registers_beneath_moved_ancestor(moved_project):
    from agent_py_agent.agent.subagents.models import SubAgentTask
    from agent_py_agent.agent.subagents.result_artifact_evidence import normalize_artifact_items

    _, entry, path = moved_project
    task = SubAgentTask(id="run1", root_id="task1", goal="g", thought="", plan=[], task_workspace_dir=str(entry / "sub"))
    item, = normalize_artifact_items(task, [{"path": str(entry / "sub/doc.json"), "kind": "json"}])
    assert item["artifact_id"] == item["registry_ref"]["artifact_id"]
    assert item["registry_ref"]["path"] == str(path)
    assert task.attributes["artifact_registry_refs"] == [item["registry_ref"]]
    assert len(registry_path(path.parent).read_text().splitlines()) == 1
    task.task_workspace_dir = str(entry)
    refused, = normalize_artifact_items(task, [{"path": str(path), "kind": "json"}])
    assert "artifact_id" not in refused
    assert not registry_path(entry).exists()


@pytest.mark.parametrize("deleted", [False, True])
def test_receipt_alias_is_registered_once(moved_project, monkeypatch, deleted):
    from types import SimpleNamespace

    from agent_py_agent.agent.agent_core import tool_call_archive_record as archive
    from agent_py_agent.agent.tooling.runtime_contracts import ToolResult

    root, entry, path = moved_project
    details = {"path": {"resolved": str(path), "raw": str(entry / "sub/doc.json")}}
    result = ToolResult("call", "read_file", "succeeded", handler_executed=True,
                        metadata={"handler_details": details})
    refs = archive._tool_result_refs_from_result(result)
    assert len(refs) == 2
    if deleted:
        path.unlink()
        for ref in refs:
            ref["status"] = "deleted"
    record = SimpleNamespace(params=SimpleNamespace(run_id="run1", task_id="task1"), result=result)
    monkeypatch.setattr(archive, "current_run_artifact_registry_root", lambda *_: root)
    output = {"call_id": "call", "tool_result_refs": refs}
    archive._register_tool_result_artifacts(None, output, record)
    assert "artifact_registration_failures" not in output
    assert len(registry_path(root).read_text().splitlines()) == 1
    row, = output["artifact_registry_refs"]
    assert row["path"] == str(path)
    assert row["status"] == ("deleted" if deleted else "ready")
