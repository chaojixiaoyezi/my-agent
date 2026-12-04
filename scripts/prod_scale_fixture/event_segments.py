"""基于原应用的事件分段合同验证及重建证明。"""

from __future__ import annotations

import json
import time
from pathlib import Path


def finalize_segment(root: Path, segment: Path, identity: str) -> tuple[str, int]:
    from agent_py_agent.agent.local_storage.event_segment_proofs import segment_day
    from agent_py_agent.agent.local_storage.events import (
        _event_line_facts,
        event_segment_manifest_path,
        write_event_segment_manifest_unlocked,
    )

    day = segment_day(segment.name)
    valid = bool(identity and day and segment.parent == root)
    if valid:
        with segment.open("rb") as handle:
            for line in handle:
                timestamp, event_id = _event_line_facts(line)
                if not line.endswith(b"\n") or not timestamp or not event_id:
                    valid = False
                    break
    if valid:
        write_event_segment_manifest_unlocked(segment, identity)
        if event_segment_manifest_path(segment).is_file():
            return "verified", 1
    quarantine = root / "quarantine"
    quarantine.mkdir(exist_ok=True)
    destination = quarantine / segment.name
    if segment != destination:
        if destination.exists():
            number = 1
            while destination.exists():
                destination = quarantine / f"{segment.stem}.q{number}.jsonl"
                number += 1
        segment.rename(destination)
    sidecar = destination.with_name(destination.stem + ".quarantine.json")
    with sidecar.open("x", encoding="utf-8") as handle:
        json.dump({"segment": destination.name, "reason": "FIXTURE_EVENT_PROOF_UNAVAILABLE",
                   "bytes": destination.stat().st_size, "quarantined_at": time.time()}, handle)
        handle.write("\n")
    return "quarantined", 1
