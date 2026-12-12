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


def test_media_last_record_with_and_without_lf(tmp_path):
    import pytest

    from agent_py_agent.agent.artifacts.registry import REGISTRY_RELATIVE_PATH

    owner = "providers/feishu/users/ou_test"

    def row(key, who):
        return json.dumps({"artifact_id": key, "source": "business_upload", "status": "ready",
                           "metadata": {"owner_id": who, "version_ref": "v", "display_name": "图", "space_id": "s"}},
                          ensure_ascii=False).encode()

    foreign = b"".join(row(f"other-{i}", "other") + b"\n" for i in range(4096))
    for large in False, True:
        prefix = foreign if large else foreign[:foreign.find(b"\n", 180_000) + 1]
        for suffix in b"\n", b"":
            home = tmp_path / f"owner-{large}-{len(suffix)}"
            path = home / "artifacts/business" / REGISTRY_RELATIVE_PATH
            path.parent.mkdir(parents=True)
            path.write_bytes(prefix + row("target", owner) + suffix)
            reader = readers._OwnerReaders(home, owner, None, None, probe_runtime_artifacts=False)

            def page(position):
                return reader._artifacts_media_page(request=readers.ObservationSourcePage(limit=1),
                    position=position, after=position.get("after", ""), revision="r", source_coverage="complete")

            result = page({})
            if large:
                assert result.coverage == "partial" and not result.records
                with readers.business_upload_registry.open_upload_registry(home) as source:
                    assert result.next_position == {
                        "phase": "media", "after": len(prefix), "revision": "r", "source_coverage": "complete",
                        "media_stamp": list(source.stamp),
                        "media_pending": {"id": "target", "offset": len(prefix), "next": path.stat().st_size},
                    }
                result = page(result.next_position)
            assert result.coverage == "complete" and result.next_position is None
            assert [(r.owner_id, r.value["artifact_id"]) for r in result.records] == [(owner, "target")]
            path.write_bytes(b"\xff" + suffix)
            with pytest.raises(readers.ObservationSourceError) as error:
                page({})
            assert error.value.details["reason"] == "ARTIFACT_MEDIA_REGISTRY_UNREADABLE"
