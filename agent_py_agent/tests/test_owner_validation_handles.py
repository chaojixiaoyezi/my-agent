"""产物检查不从未核实的文件提取内容，个人目录内的有效别名继续可用。"""
import os
from zipfile import ZipFile

import pytest

from agent_py_agent.agent.contracts import artifact_openers, static_site_check
from agent_py_agent.agent.contracts.artifact_acceptance import (
    ArtifactAcceptanceRequest,
    validate_artifact,
)
from agent_py_agent.agent.contracts.artifact_acceptance_models import artifact_ref_payload
from agent_py_agent.agent.tooling.web_project_integrity import _is_server_side_template_project
from agent_py_agent.agent.verification.project_facts import _read_small


@pytest.fixture(params=["owners/local/main", "owners/providers/feishu/users/u"])
def project(tmp_path, request):
    folder = tmp_path / request.param / "project"
    folder.mkdir(parents=True)
    return folder


@pytest.fixture
def outside(tmp_path):
    folder = tmp_path / "owners/providers/feishu/users/other"
    folder.mkdir(parents=True)
    return folder


def test_artifact_payload_has_no_unverified_facts(project, outside):
    path = project / "sample.json"
    (outside / "sample.json").write_text("{}", encoding="utf-8")
    path.symlink_to(outside / "sample.json")
    payload = artifact_ref_payload(path)
    assert not payload.hash and payload.size_bytes == 0
    report = validate_artifact(ArtifactAcceptanceRequest(path, project))
    assert not report.ok and "链接" in report.findings[0].message
    # git、uv、pnpm、cp -l 会给普通文件留下第二个名字：照旧能验收。
    path.unlink()
    path.write_text("{}", encoding="utf-8")
    os.link(path, project / "copy")
    assert artifact_ref_payload(path).size_bytes == 2
    assert validate_artifact(ArtifactAcceptanceRequest(path, project)).ok


def test_document_is_read_from_checked_stream(project, outside):
    path, foreign = project / "sample.docx", outside / "sample.docx"
    for target in (path, foreign):
        with ZipFile(target, "w") as doc:
            doc.writestr("word/document.xml", "<doc/>")
    os.link(path, project / "copy.docx")
    (project / "alias.docx").symlink_to(path)
    for name in ("sample.docx", "copy.docx", "alias.docx"):
        assert artifact_openers.open_docx(project / name).finding is None
    (project / "foreign.docx").symlink_to(foreign)
    assert artifact_openers.open_docx(project / "foreign.docx").finding is not None


def test_site_and_project_metadata_ignore_untrusted_inputs(project, outside):
    page = project / "index.html"
    (outside / "index.html").write_text("{{ item }}", encoding="utf-8")
    page.symlink_to(outside / "index.html")
    assert not static_site_check.small_text(page)
    assert not _is_server_side_template_project(page, project)
    assert not _read_small(page)
    page.unlink()
    page.write_text("{{ item }}", encoding="utf-8")
    os.link(page, project / "copy.html")
    (project / "linked.html").symlink_to(page)
    for name in ("index.html", "copy.html", "linked.html"):
        assert static_site_check.small_text(project / name) == _read_small(project / name) == "{{ item }}"
    assert _is_server_side_template_project(page, project)


def test_refused_report_does_not_reopen_a_reference(project):
    authorized = project / "current"
    authorized.mkdir()
    path = project / "other.json"
    path.write_text("{}", encoding="utf-8")
    report = validate_artifact(ArtifactAcceptanceRequest(path, authorized))
    assert report.findings[0].code == "ARTIFACT_PATH_OUTSIDE_WORKSPACE"
    payload = report.to_dict()["artifact_ref_payload"]
    assert not payload.get("hash") and not payload.get("size_bytes")
    assert artifact_ref_payload(path).size_bytes == 2


def test_unread_local_script_prevents_a_complete_site_check(project, monkeypatch):
    (project / "index.html").write_text('<html><body><script src="app.js"></script></body></html>')
    script = project / "app.js"
    script.write_text("document.getElementById('notfound').value = 'a';")
    check = static_site_check.check_static_site
    options = {"strict_dom_bindings": True}
    assert "getElementById:notfound" in check(options, project).result.missing_dom_id_hits
    os.link(script, project / "retained.js")
    assert "getElementById:notfound" in check(options, project).result.missing_dom_id_hits
    opened = static_site_check.open_user_binary

    def refuse_script(path, **kwargs):
        if path == script:
            raise PermissionError(path)
        return opened(path, **kwargs)

    monkeypatch.setattr(static_site_check, "open_user_binary", refuse_script)
    for post_write in (False, True):
        outcome = check({**options, "post_write_check": post_write}, project)
        assert outcome.executed and not outcome.passed and outcome.result.scan_incomplete
        assert outcome.result.scan_coverage["unread_files"] == [str(script)]
    monkeypatch.setattr(static_site_check, "open_user_binary", opened)
    assert "getElementById:notfound" in check(options, project).result.missing_dom_id_hits


def test_project_facts_probe_missing_files_once(project, monkeypatch):
    from agent_py_agent.agent.verification.project_facts import project_facts_for

    (project / ".git").mkdir()
    calls = []

    def count(call):
        def counted(path, *args, **kwargs):
            calls.append((str(path), call.__name__))
            return call(path, *args, **kwargs)
        return counted

    with monkeypatch.context() as watch:
        watch.setattr(os, "stat", count(os.stat))
        watch.setattr(os, "lstat", count(os.lstat))
        assert project_facts_for(project).verify_commands == ()
        print(project.name, "project_facts_for", len(calls))
        counts = []
        for depth in (1, 10):
            path = project.joinpath(*(["src"] * depth), "Makefile")
            calls.clear()
            assert not _read_small(path)
            counts.append(len(calls))
        print("missing", counts)
    assert counts == [1, 1]
    (project / "Makefile").write_text("test:\n")
    assert "make test" in project_facts_for(project).verify_commands


@pytest.mark.parametrize("reader", ["site", "facts", "json"])
def test_size_limit_rejects_before_read_and_checks_growth(project, monkeypatch, reader):
    import io

    from agent_py_agent.agent.capability import pack_verification_matching as matching
    from agent_py_agent.agent.verification import project_facts

    read, limit = {
        "site": (static_site_check.small_text, static_site_check.SMALL_TEXT_MAX_BYTES),
        "facts": (_read_small, project_facts._MAX_FACT_FILE_BYTES),
        "json": (matching._json_document, matching.MAX_FIELD_MATCH_FILE_BYTES),
    }[reader]
    path = project / "sample.json"
    path.write_bytes(b'{"version":1}')
    identity = path.stat()
    original = io.open
    delivered = []
    grow = False

    def watch_stream(file, mode="r", *args, **kwargs):
        stream = original(file, mode, *args, **kwargs)
        if mode == "rb" and os.path.samestat(os.fstat(stream.fileno()), identity):
            if grow:
                with original(path, "ab") as writer:
                    writer.write(b" " * (limit + 1))
            receive = stream.read

            def observed(size=-1):
                data = receive(size)
                delivered.append(len(data))
                return data

            stream.read = observed
        return stream

    monkeypatch.setattr(io, "open", watch_stream)
    for factor in (1, 10):
        with path.open("wb") as writer:
            writer.truncate(factor * (limit + 1))
        assert not read(path)
    print(reader, limit, delivered)
    assert delivered == []
    path.write_bytes(b'{"version":1}')
    grow = True
    assert not read(path)
    assert delivered == [limit + 1]
    grow = False
    path.write_bytes(b'{"version":2}')
    assert read(path) == ({"version": 2} if reader == "json" else '{"version":2}')
