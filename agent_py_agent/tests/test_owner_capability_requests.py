from __future__ import annotations

from pathlib import Path


def test_owner_capability_requests_report_corrupt_files(tmp_path: Path):
    from agent_py_agent.agent.user_space.capability_requests import list_capability_requests_report
    from agent_py_agent.agent.user_space.home_doctor import build_home_doctor_report
    from agent_py_agent.agent.user_space.home_layout import ensure_my_agent_home

    home = ensure_my_agent_home(tmp_path)
    bad_path = home.owner_capability_requests_dir / "broken.json"
    bad_path.write_text("{bad capability request}\n", encoding="utf-8")

    report = list_capability_requests_report(home)
    doctor = build_home_doctor_report(home)

    assert report.requests == []
    assert report.load_errors
    assert report.load_errors[0]["context"] == "owner_capability_request.read"
    assert report.load_errors[0]["path"] == str(bad_path)
    assert doctor["capability_requests"]["load_errors"] == report.load_errors
