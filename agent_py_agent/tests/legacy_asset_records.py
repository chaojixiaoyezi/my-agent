"""仅在测试目录还原旧监控文件，读取走真实适配器。"""
import json


def legacy_monitor(home, identifier, *, name="", workflow_ids=(), script_ids=(), skill_ids=(),
                   alias="", schedule_spec=None, **metadata):
    from agent_py_agent.agent.assets.monitor_adapter import get_monitor_descriptor

    path = home / "data" / "monitors" / f"{identifier}.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({
        "schema_version": "asset_descriptor.v1", "kind": "monitor", "id": identifier,
        "revision": 1, "name": name or identifier, "schedule_spec": schedule_spec or {},
        "refs": {"workflows": list(workflow_ids), "scripts": list(script_ids), "skills": list(skill_ids)},
        "metadata": {"alias": alias, **metadata},
    }))
    return get_monitor_descriptor(home, identifier)


def legacy_versions(home, kind, identifier, count, *, code=b"print(0)\n", ref="a" * 64):
    import hashlib

    root = home / "data/asset_evolution"
    directory = root / "versions" / kind / identifier
    directory.mkdir(parents=True, exist_ok=True)

    def blob(raw):
        digest = hashlib.sha256(raw).hexdigest()
        path = root / "blobs" / digest[:2] / digest
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(raw)
        return digest

    payload = blob(json.dumps({"id": identifier, "kind": kind, "entrypoint": "main.py"}).encode())
    rows = []
    for version in range(1, count + 1):
        digest = blob(code if version == 1 else code + f"# {version}\n".encode()) if kind == "script" else None
        row = {"version": version, "fingerprint": digest or payload, "code_sha256": digest,
               "execution_definition_ref": ref, "published_at": "2026-12-11T00:00:00Z", "legacy": False,
               "restored_from": None, "summary_line": ""}
        rows.append(row)
        scripts = {}
        if kind == "workflow" and version <= 114:
            for name in (("collect", "extra") if version <= 18 else ("collect",)):
                scripts[name] = {"version": 1, "code_sha256": hashlib.sha256(code).hexdigest()}
        record = {**row, "schema_version": "asset_version.v1", "kind": kind, "asset_id": identifier,
                  "payload_blob": payload, "storage_revision": version, "side_blobs": {},
                  "pins": {"scripts": scripts, "skills": {}, "workflows": {}}}
        (directory / f"v{version}.json").write_text(json.dumps(record))
    directory.with_suffix(".json").write_text(json.dumps({"schema_version": "asset_version_index.v1",
        "kind": kind, "asset_id": identifier, "versions": rows, "latest": count, "deleted_at": None}))
    return record
