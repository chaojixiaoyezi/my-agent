"""在停机副本推进一轮到期归档，比较热件、封存件和首次可写投递页。"""

import json
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace

from inventory import deliveries
from lab import PEOPLE, owner, save
from upgrade import aged_locations

from agent_py_agent.agent.gateway_parts import io, runtime_file_retention
from agent_py_agent.agent.gateway_parts.paths import gateway_paths_from_root
from agent_py_agent.agent.user_space import kept_files


def exercise(root, source, label):
    home = root / ("retire-" + label) / "data"
    shutil.copytree(root / source, home, symlinks=True)
    paths = gateway_paths_from_root(home / "owners/local/main/workspace/runtime/services/gateway")
    target = root / (label + "-retire.json")
    lab = SimpleNamespace(root=root, home=home)
    recorded = json.loads((root / (label + "-recover.json")).read_bytes())
    now = max(job["last_run_at"] for row in recorded.values() for job in row["jobs"]) + runtime_file_retention._COHORT_RETENTION_SECONDS + 86400
    before = aged_locations(lab)
    original = {key: io.read_json_snapshot(paths.responses / key).payload for key in before}
    data = {"before": before, "now": now, "pages": [], "deliveries": {}}
    with kept_files.writable_process_scope(True):
        for who in PEOPLE:
            spool = owner(home, who).home_dir / "data/channel-delivery"
            view = deliveries(spool)
            data["deliveries"][who] = {
                "before": len(recorded[who]["deliveries"]["pending"]),
                "after": [r.request_id for r in view["pending"]],
                "by_name": [r.request_id for r in view["by_name"].values() if r],
            }
        while not data["pages"] or not data["pages"][-1]["complete"]:
            page = runtime_file_retention.compact_legacy_gateway_terminal_slice(
                paths, now=now, unlink_grace_seconds=0,
            )
            data["pages"].append(page)
            save(target, data)
        kept_files.close_connections()
        data["after"] = aged_locations(lab)
        data["same"] = {key: bool(reply) and io.read_json_snapshot(paths.responses / key).payload == reply
                        for key, reply in original.items()}
        save(target, data)
        kept_files.close_connections()
    print(label, len(data["pages"]), sum(len(p["errors"]) for p in data["pages"]), data["same"])
    for key in data["after"]:
        print(key, before[key]["version"], data["after"][key]["version"],
              [k for k, v in data["after"][key]["locations"].items() if v["archive"]])


if __name__ == "__main__":
    _, location, source, label = sys.argv
    exercise(Path(location), source, label)
