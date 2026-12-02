# LLM: 增量结论账(收尾一公里根治,E1/E2 实锤):长跑子代理把活干完却在最终结果块上崩,
#   "结论只活在最终一次性输出里"→ 收尾崩/被取消=过程价值清零(某轮 12 个漏报里 10 个
#   来自两条被取消的路)。本工具让"确认一条结论就持久化一条"成为可能:确认即入账,
#   账在 findings.jsonl,收尾崩/重派/取消都不丢;整合/收口层从账合并,最终报告只是
#   账本的汇总视图。代码只搬运内容不定性(claim 写什么由模型定,零自然语言判断)。
# 模块用途: record_finding 工具——把一条已确认结论追加进本 run 的结论账本文件。
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

from ...common.json_io import (
    locked_json_path,
    read_jsonl_objects_report,
)

# 认领字段的最大字符数。
_MAX_CLAIM_CHARS = 2000
# 记录发现工具最多携带的引用条数。
_MAX_REF_COUNT = 20
def _finding_record_for_context(
    claim: str,
    params: dict[str, object],
    *,
    run_id: str,
    attempt_id: str,
    source: str,
) -> dict[str, object]:
    refs_value = params.get("evidence_refs")
    refs = refs_value if isinstance(refs_value, list) else ([refs_value] if refs_value else [])
    evidence_refs = [str(item).strip() for item in refs if str(item or "").strip()][:_MAX_REF_COUNT]
    kind = str(params.get("kind") or "finding").strip() or "finding"
    requested_id = str(params.get("finding_id") or "").strip()
    finding_id = requested_id or f"rf-{uuid.uuid4().hex[:12]}"
    record: dict[str, object] = {
        "version": 1,
        "id": finding_id,
        "kind": kind,
        "claim": claim[:_MAX_CLAIM_CHARS],
        "evidence_refs": evidence_refs,
        "confidence": str(params.get("confidence") or "").strip(),
        "created_at": time.time(),
        "run_id": run_id,
        "attempt_id": attempt_id,
        "source": source,
    }
    return record


def _append_finding_revision(
    path: Path,
    record: dict[str, object],
) -> tuple[bool, int]:
    """Append one stable finding revision, reusing an identical retry."""
    with locked_json_path(path):
        report = read_jsonl_objects_report(
            path,
            context="record_finding.idempotency",
        )
        if report.load_errors:
            raise OSError("findings.jsonl 存在损坏行，已按 fail-closed 拒绝追加")
        same_id = [
            row for row in report.records if str(row.get("id") or "") == str(record.get("id") or "")
        ]
        if same_id and _same_finding_projection(same_id[-1], record):
            return False, int(same_id[-1].get("revision") or len(same_id))
        revision = (
            max(
                [int(row.get("revision") or index + 1) for index, row in enumerate(same_id)],
                default=0,
            )
            + 1
        )
        record["revision"] = revision
        record["updated_at"] = time.time()
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
    return True, revision


def _same_finding_projection(
    existing: dict[str, Any],
    current: dict[str, object],
) -> bool:
    ignored = {
        # Run epochs are trace metadata.  Re-projecting the same stable
        # finding through another execution path must not fabricate a business
        # revision merely because that path did not carry identical run tags.
        "audit_run_epoch",
        "ingest_run_epoch",
        "attempt_id",
        "created_at",
        "revision",
        "run_id",
        # 首次写入的工具归属保留在原记录上。
        "source",
        "updated_at",
    }
    return {key: value for key, value in existing.items() if key not in ignored} == {
        key: value for key, value in current.items() if key not in ignored
    }


