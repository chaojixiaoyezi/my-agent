import json

from agent_py_agent.agent.gateway_parts import business_api_v13_readers as readers


def test_workflow_receipt_sources(tmp_path, monkeypatch):
    from agent_py_agent.agent.workflows.run_store import WorkflowRunStore

    owner = "feishu/user/ou_test"
    primary = {}
    monkeypatch.setattr(WorkflowRunStore, "_read", lambda *args, **kwargs: primary)
    fallback = tmp_path / "data/workflows/runs/op.json"
    fallback.parent.mkdir(parents=True)

    def read():
        return readers.business_operation_receipt(tmp_path, owner, None, None, "op")

    for status, state in (
        ("skipped", "completed"),
        ("waiting_for_agent", "pending"),
        ("cancelled", "failed"),
        ("other", "unknown"),
    ):
        primary.update(
            owner_id=owner,
            status=status,
            failed_step_id="step",
            business_context={"space_id": "space"},
        )
        fallback.write_text(json.dumps({**primary, "status": "running"}))
        result = read()
        error = readers._observed_tool_error(
            "WORKFLOW_FAILED", workflow=primary, fallback_message="step"
        )
        assert result == {
            "operation_id": "op",
            "state": state,
            "target_refs": ["space"],
            "error": error if state == "failed" else None,
        }
        fallback.write_text(json.dumps(primary))
        primary["owner_id"] = "other"
        assert read() == result
        fallback.write_text(json.dumps(primary))
        assert read() is None
    primary = []
    fallback.write_text(json.dumps({"owner_id": owner}))
    assert read() == {
        "operation_id": "op",
        "state": "unknown",
        "target_refs": ["op"],
        "error": None,
    }
    fallback.write_text("{")
    assert read() is None
