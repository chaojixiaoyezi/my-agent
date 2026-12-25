"""在停机副本上用旧版原子写入器放大两类文件，单独保存验真清单。"""

import json
import signal
import sys
from hashlib import sha256
from pathlib import Path

from agent_py_agent.agent.common.json_io import write_json_file_atomic_unlocked


def main():
    signal.alarm(480)
    root = Path(sys.argv[1])
    home = root / "data"
    assert (root / "normal-old.json").exists() and home.is_dir() and not home.is_symlink()
    gateway = home / "owners/local/main/workspace/runtime/services/gateway/responses"
    person = home / "owners/providers/feishu/users/ou_red/workspace/runtime/workspaces"
    response = min(gateway.glob("*.json"), key=lambda p: p.stat().st_size)
    index = next(person.glob("*/conversations/guidance_input_index/*.json"))
    templates = [response.read_text(), index.read_text()]
    match = json.loads(templates[1])
    message = json.loads(match["dedupe_key"])["channel_message_id"]
    hashes = {"responses": {}, "guidance_input_index": {}}
    for i in range(20000):
        key = f"gwreq-msg-{i:032x}"
        name = sha256(key.encode()).hexdigest()
        rows = (
            (response.with_name(key + ".json"), templates[0].replace(response.stem, key)),
            (
                index.with_name(name + ".json"),
                templates[1].replace(match["gateway_input_request_id"], key).replace(message, name[:32]),
            ),
        )
        for path, body in rows:
            assert not path.exists()
            write_json_file_atomic_unlocked(path, json.loads(body))
            hashes[path.parent.name][path.name] = sha256(path.read_bytes()).hexdigest()
    (root / "enlarged.json").write_text(json.dumps(hashes))
    print([(k, len(v)) for k, v in hashes.items()])


if __name__ == "__main__":
    main()
