"""用 1208 从停服副本选取相互关联的原记录，只在夹具中改为等长的示例路径。"""

import io
import json
import sys
import tarfile
from pathlib import Path

from lab import owner

from agent_py_agent.agent.gateway_parts.recovery import _capability_selection_scope


def conversation(root, thread):
    (work,) = (root / "workspace/runtime/workspaces").iterdir()
    base = work / "conversations"
    for section, suffix in (("threads", ".json"), ("messages", ".jsonl"), ("model_usage", ".jsonl")):
        yield base / section / (thread + suffix)
    history = base / "threads/task_history" / thread
    if history.exists():
        yield history / "index.json"
        yield from sorted((history / "pages").glob("*.json"))


def selected(lab, home):
    main = owner(home, "main").home_dir
    blue = owner(home, "ou_blue").home_dir
    gateway = main / "workspace/runtime/services/gateway"
    rid = json.loads((lab / "aged.json").read_bytes())[0]
    key = rid + ".json"
    canonical = json.loads((gateway / "requests/terminal" / key).read_bytes())
    yield from ((p, p.read_bytes()) for p in conversation(main, canonical["conversation_claim"]["thread_id"]))
    (attachment,) = (main / "media/input").iterdir()
    yield attachment, attachment.read_bytes()
    for folder in ("requests/terminal", "requests/done", "responses", "projection_state/terminal_complete"):
        path = gateway / folder / key
        yield path, path.read_bytes()
    scheduler = blue / "data/scheduler"
    store = scheduler / "store.json"
    data = json.loads(store.read_bytes())
    (job,) = [j for j in data["jobs"].values() if j["name"] == "ou_blue-mon-later"]
    assert not data["runs"]
    data["jobs"] = {job["job_id"]: job}
    yield store, json.dumps(data, ensure_ascii=False, sort_keys=True, indent=2).encode()
    history = scheduler / "history.jsonl"
    yield history, b"".join(
        line for line in history.read_bytes().splitlines(keepends=True) if json.loads(line)["job_id"] == job["job_id"]
    )
    yield from ((p, p.read_bytes()) for p in conversation(blue, job["thread_id"]))
    (waiting,) = (blue / "data/channel-delivery/pending").glob("*.json")
    yield waiting, waiting.read_bytes()


def portable(lab, path, body):
    edited = body
    for name in ("b17", lab.name):
        old = str(lab.parent / name / "data").encode()
        new = b"/example/" + name.encode() + b"/"
        assert len(old) > len(new)
        edited = edited.replace(old, new.ljust(len(old), b"x"))
    if path.parent.name in ("terminal", "done"):
        proof = json.loads(body)["capability_closeout"]
        scope = proof["selection_boundary"]["scope"]
        assert scope == _capability_selection_scope(proof)
        changed = _capability_selection_scope(json.loads(edited)["capability_closeout"])
        edited = edited.replace(scope["terminal_response_sha256"].encode(), changed["terminal_response_sha256"].encode())
        assert json.loads(edited)["capability_closeout"]["selection_boundary"]["scope"] == changed
    assert len(edited) == len(body)
    assert not any(x in edited for x in (b"/Users/", b"/private/tmp/", b"api_key", b"access_token", b"Bearer "))
    return edited


def record(lab, target):
    home = lab / "normal"
    with tarfile.open(target, "x:xz", format=tarfile.PAX_FORMAT) as tar:
        for path, body in selected(lab, home):
            entry = tarfile.TarInfo(path.relative_to(home).as_posix())
            seconds, nanos = divmod(path.stat().st_mtime_ns, 10**9)
            entry.mtime = seconds
            entry.pax_headers["mtime"] = f"{seconds}.{nanos:09}"
            entry.size = len(body)
            entry.mode = 0o600
            tar.addfile(entry, io.BytesIO(portable(lab, path, body)))


if __name__ == "__main__":
    record(Path(sys.argv[1]), Path(sys.argv[2]))
