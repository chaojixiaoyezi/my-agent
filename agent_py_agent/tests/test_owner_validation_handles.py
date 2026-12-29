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


def test_artifact_payload_has_no_unverified_facts(project):
    path = project / "sample.json"
    path.write_text("{}", encoding="utf-8")
    os.link(path, project / "copy")
    payload = artifact_ref_payload(path)
    assert not payload.hash and payload.size_bytes == 0
    report = validate_artifact(ArtifactAcceptanceRequest(path, project))
    assert not report.ok and "链接" in report.findings[0].message


def test_document_is_read_from_checked_stream(project):
    path = project / "sample.docx"
    with ZipFile(path, "w") as doc:
        doc.writestr("word/document.xml", "<doc/>")
    os.link(path, project / "copy")
    assert artifact_openers.open_docx(path).finding is not None
    (project / "copy").unlink()
    (project / "alias.docx").symlink_to(path)
    assert artifact_openers.open_docx(project / "alias.docx").finding is None


def test_site_and_project_metadata_ignore_untrusted_inputs(project):
    page = project / "index.html"
    page.write_text("{{ item }}", encoding="utf-8")
    os.link(page, project / "copy")
    assert not static_site_check.small_text(page)
    assert not _is_server_side_template_project(page, project)
    assert not _read_small(page)
    (project / "copy").unlink()
    (project / "linked.html").symlink_to(page)
    assert static_site_check.small_text(project / "linked.html") == "{{ item }}"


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


def test_unread_local_script_prevents_a_complete_site_check(project):
    (project / "index.html").write_text('<html><body><script src="app.js"></script></body></html>')
    script = project / "app.js"
    script.write_text("document.getElementById('notfound').value = 'a';")
    check = static_site_check.check_static_site
    options = {"strict_dom_bindings": True}
    assert "getElementById:notfound" in check(options, project).result.missing_dom_id_hits
    retained = project / "retained.js"
    os.link(script, retained)
    for post_write in (False, True):
        outcome = check({**options, "post_write_check": post_write}, project)
        assert outcome.executed and not outcome.passed and outcome.result.scan_incomplete
        assert outcome.result.scan_coverage["unread_files"] == [str(script)]
    retained.unlink()
    assert "getElementById:notfound" in check(options, project).result.missing_dom_id_hits
