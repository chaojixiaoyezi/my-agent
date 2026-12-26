"""B2-MIGRATION-03 backlog/catalog split, Astra-1 multi-owner idle reads and first-batch progress (wave 2, mig)."""
from __future__ import annotations

import collections
import hashlib
import json
import os
import re
import sqlite3
from pathlib import Path

import pytest

from agent_py_agent.agent.user_space import storage_migration as sm

_NOW = 1_796_000_000.0
_DAY = 86400.0
_COLUMNS = ("operation_id,agent_run_id,attempt_id,attempt_generation,tool_operation_generation,operation_type,"
            "canonical_scope,status,handler_started_at,settled_at,outcome_json,created_at,updated_at")


@pytest.fixture(autouse=True)
def _fresh_process_state(monkeypatch):
    for name, value in (("_STARTED", set()), ("_SOURCE_SIGNATURES", {}), ("_PAUSED", {}), ("_QUIET", {}),
                        ("_MANIFEST_CACHE", {}), ("_CAUGHT_UP", {}), ("_FOREGROUND", {"active": 0, "arrivals": 0}),
                        ("_OWNER_FACTS", collections.OrderedDict()), ("_RESUME", {})):
        monkeypatch.setattr(sm, name, value, raising=False)  # raising=False: the guards also run on the base export


# 函数用途: 模拟进程重启：清空编排器的全部进程内状态（落盘的清单与检查点保留）。
def _restart():
    for name in ("_STARTED", "_SOURCE_SIGNATURES", "_PAUSED", "_QUIET", "_MANIFEST_CACHE", "_CAUGHT_UP", "_OWNER_FACTS",
                 "_RESUME"):
        getattr(sm, name, set()).clear()
    sm._FOREGROUND.update(active=0, arrivals=0)


# 函数用途: 建一个带真实运行库与审计热源的 owner：runtime 若干已结算操作、audit 若干行，时间跨两个月。
def _owner(root: Path, *, runtime_rows: int, audit_lines: int, output: int = 300) -> Path:
    from agent_py_agent.agent.runtime_db.repository import RuntimeRepository

    root.mkdir(parents=True)
    RuntimeRepository(root / "runtime.db")
    conn = sqlite3.connect(root / "runtime.db")
    conn.execute("INSERT INTO agent_runs(agent_run_id,task_run_id,status,current_attempt_id,created_at,updated_at)"
                 " VALUES('run','tr','done','attempt-run',1,2)")
    start = _NOW - 60 * _DAY
    step = 50 * _DAY / max(1, runtime_rows)
    conn.executemany(
        f"INSERT INTO tool_operations({_COLUMNS}) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        ((f"op-{i:06d}", "run", "attempt-run", 1, i, "shell", "", "SUCCEEDED", start + i * step, start + i * step + 1,
          json.dumps({"schema": "managed_operation.v1", "result": {"ok": True, "output": "y" * output}}),
          start + i * step, start + i * step + 2) for i in range(1, runtime_rows + 1)))
    conn.commit()
    conn.close()
    audit = root / "logs" / "audit" / "audit.jsonl"
    audit.parent.mkdir(parents=True)
    audit.write_text("".join(json.dumps({"entry_id": f"e{i}", "timestamp": start + i * 50 * _DAY / audit_lines,
                                         "detail": "z" * 360}) + "\n" for i in range(audit_lines)))
    return root


# 函数用途: 按 r9_gate_proof 的身份与签名口径取一行的 (身份, 签名)。
def _key(domain: str, row: dict) -> tuple[str, bytes]:
    if domain == "runtime" and isinstance(row.get("outcome_json"), str):
        row = {**row, "outcome_json": json.loads(row["outcome_json"])}
    identity = row["operation_id" if domain == "runtime" else "entry_id"]
    return str(identity), hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":"),
                                                    ensure_ascii=False).encode()).digest()


# 函数用途: 从热源取期望行集（迁移前捕获）。
def _expected(root: Path) -> dict:
    out = {"runtime": {}, "audit": {}}
    conn = sqlite3.connect(f"file:{root / 'runtime.db'}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    for row in conn.execute(f"SELECT {_COLUMNS} FROM tool_operations"):
        identity, signature = _key("runtime", dict(row))
        out["runtime"][identity] = signature
    conn.close()
    for line in (root / "logs/audit/audit.jsonl").read_bytes().splitlines():
        identity, signature = _key("audit", json.loads(line))
        out["audit"][identity] = signature
    return out


# LLM: r9_gate_proof.py verify 循环的副本（不导入基准脚本），只数已发布冷段里的行：每段须在 owner 内、路径含日期段、是普通
#   文件、整文件摘要与清单相符；每行按身份与签名计入，同一身份出现两次即重复。
# 函数用途: 对清单列出的封存段做 oracle 式核验，返回 (错误, 缺失或不符的行数, 重复行数)。
def _oracle(root: Path, expected: dict) -> tuple[list, dict, int]:
    manifest = json.loads((root / "data/storage-migration/manifest.json").read_text())
    errors, found, duplicates = [], {domain: {} for domain in expected}, 0
    for domain in expected:
        for segment in manifest.get("domains", {}).get(domain, {}).get("sealed_segments", []):
            path = (root / segment["relative_path"]).resolve()
            if (not path.is_relative_to(root.resolve()) or not path.is_file()
                    or not any(re.fullmatch(r"\d{4}-\d\d(?:-\d\d)?", part) for part in path.relative_to(root.resolve()).parts)):
                errors.append("invalid segment " + domain)
                continue
            digest = hashlib.sha256()
            with path.open("rb") as handle:
                for raw in handle:
                    digest.update(raw)
                    record = json.loads(raw)
                    identity, signature = _key(domain, record.get("payload", record))
                    duplicates += identity in found[domain]
                    found[domain][identity] = signature
            if digest.hexdigest() != segment.get("sha256"):
                errors.append("segment hash " + domain)
    missing = {domain: sum(1 for identity, signature in expected[domain].items()
                           if found[domain].get(identity) != signature) for domain in expected}
    return errors, missing, duplicates


# 函数用途: 列出 owner 冷档目录里的全部文件（相对路径），用于核对没有孤儿段或临时文件。
def _archive_files(root: Path) -> set[str]:
    files = set()
    for parts in (("data", "runtime", "archive"), ("logs", "audit", "archive")):
        base = root.joinpath(*parts)
        if base.is_dir():
            files.update(path.relative_to(root).as_posix() for path in base.rglob("*") if path.is_file())
    return files


# 函数用途: 以给定预算反复推进一个 owner，直到连续两轮四个域都无事可做；返回推进片数。
def _drain(root: Path, budget: dict, *, limit: int = 4000) -> int:
    quiet = slices = 0
    while quiet < 2 * len(sm.DOMAIN_ORDER) and slices < limit:
        receipt = sm.run_storage_migration_slice(root, now=_NOW, **budget)
        slices += 1
        quiet = 0 if (receipt.get("rows") or receipt.get("segments") or receipt.get("error")) else quiet + 1
    return slices


_BUDGET = {"max_rows": 16, "max_bytes": 64 * 1024, "slice_seconds": 30.0, "cpu_budget": 1.0}


# LLM: B2-MIGRATION-03 积压一半：真实运行域与审计域入口、每片至多 16 行，段按一片字节预算（64 KiB）合并封存。段数与清单
#   重写次数须以“数据字节/预算 + 月份”为界，不随片数增长；检查点保持小；oracle 式核验无误、行不缺不重；冷档目录里只有清单
#   列出的段。基线 78aee35b1 每片封一个段并重写清单：段数等于有进展的片数，远超此界。
# 函数用途: 验证积压按字节预算封存大段、清单写入有界且无损。
def test_backlog_seals_segments_by_byte_target_and_bounds_manifest_writes(tmp_path, monkeypatch):
    root = _owner(tmp_path / "owner", runtime_rows=1200, audit_lines=900)
    expected = _expected(root)
    manifest_path, checkpoint_path = sm.manifest_path(root), root / "data/storage-migration/checkpoint.json"
    writes = collections.Counter()
    sizes = {"checkpoint": 0}

    def counted(real_write):
        def counting(path, payload, *args):
            result = real_write(path, payload, *args)
            name = "manifest" if Path(path) == manifest_path else "checkpoint"
            writes[name] += 1
            writes[name + "_bytes"] += os.stat(path).st_size
            if Path(path) == checkpoint_path:
                sizes["checkpoint"] = max(sizes["checkpoint"], os.stat(path).st_size)
            return result

        return counting

    # 清单走带落盘等待的私有写入，检查点走普通写入，两个入口都要数到。
    for entry in ("write_private_json_file_atomic_unlocked", "write_json_file_atomic_unlocked"):
        monkeypatch.setattr(sm, entry, counted(getattr(sm, entry)))
    slices = _drain(root, _BUDGET)
    manifest = sm.read_manifest(root)
    errors, missing, duplicates = _oracle(root, expected)
    assert (errors, missing, duplicates) == ([], {"runtime": 0, "audit": 0}, 0)
    assert {domain: manifest["domains"][domain]["state"] for domain in sm.DOMAIN_ORDER} == dict.fromkeys(
        sm.DOMAIN_ORDER, "verified")
    segments = 0
    for domain in ("runtime", "audit"):
        listed = manifest["domains"][domain]["sealed_segments"]
        data = sum(item["bytes"] for item in listed)
        months = len({item["relative_path"].rsplit("/", 2)[-2] for item in listed})
        # each sealed segment but the last of a month holds at least one byte target
        assert len(listed) <= data // _BUDGET["max_bytes"] + months + 1, (domain, len(listed), data, months)
        assert all(item.get("sealed_at") == _NOW for item in listed)
        segments += len(listed)
    assert slices > 5 * segments  # many more productive slices than sealed segments
    # one catalog write per sealed segment or state transition, never one per slice
    assert 0 < writes["manifest"] <= segments + 2 * len(sm.DOMAIN_ORDER)
    assert manifest_path.stat().st_size < 64 * 1024 and sizes["checkpoint"] < 16 * 1024
    assert _archive_files(root) == {item["relative_path"] for domain in ("runtime", "audit")
                                    for item in manifest["domains"][domain]["sealed_segments"]}
    checkpoint = json.loads(checkpoint_path.read_text())  # nothing left staged once every domain is verified
    assert all("staged" not in entry for entry in checkpoint.get("domains", {}).values())
    assert "caught_up" not in manifest["domains"]["runtime"]  # the baseline lives in the checkpoint now


class _Crash(BaseException):
    """A process kill at an exact point: bypasses every `except Exception` in the slice."""


# LLM: 每个发布步骤都可能被杀：暂存时（改名成打开段之后、追加并删小段之后、检查点写入之前）、封存核验之后清单发布之前、
#   清单发布之后检查点之前。每处注入一次“杀进程”，重启后换一个行数预算（重做的片分段与崩溃前不同）继续推进到完成：
#   oracle 核验无误、行不缺不重、冷档目录里没有孤儿段。
# 函数用途: 验证在每个发布步骤崩溃后续跑无丢失、无重复、无孤儿。
@pytest.mark.parametrize("point", ["adopt", "append", "part_unlink", "seal", "after_publish"])
def test_a_kill_at_every_publish_step_resumes_without_loss_or_duplication(tmp_path, monkeypatch, point):
    root = _owner(tmp_path / "owner", runtime_rows=300, audit_lines=300)
    expected = _expected(root)
    budget = {"max_rows": 8, "max_bytes": 16 * 1024, "slice_seconds": 30.0, "cpu_budget": 1.0}
    armed = {"left": 1, "sealed": False}

    def fire():
        if armed["left"]:
            armed["left"] = 0
            raise _Crash(point)

    real_write, real_publish, real_stage = sm._write_checkpoint, sm._publish_manifest, sm._stage_part
    real_after, real_unlink, real_seal = sm._checkpoint_after_publish, sm.unlink_file_beneath, sm._seal_open

    def seal(*args):
        armed["sealed"] = True
        return real_seal(*args)

    def stage(owner_root, opened, planned_part):
        part, target = planned_part
        new_segment = target not in opened
        real_stage(owner_root, opened, planned_part)
        if point == "adopt" and new_segment and armed["left"]:
            # 已改名为打开段，调用方尚未登记本片进度。
            assert target in opened and (owner_root / target).is_file()
            assert not (owner_root / part["relative_path"]).exists()
            fire()

    def write(owner_root, checkpoint):
        opened = [item for entry in (checkpoint.get("domains") or {}).values()
                  for item in (entry.get("staged") or {}).get("open", [])]
        if point == "append" and any(len(item["lengths"]) > 1 for item in opened):
            fire()
        return real_write(owner_root, checkpoint)

    def publish(owner_root, mutate):
        if point == "seal" and armed["sealed"]:
            fire()
        return real_publish(owner_root, mutate)

    def after(*args):
        if point == "after_publish" and armed["sealed"]:
            fire()
        return real_after(*args)

    def unlink(owner_root, parts):
        if point == "part_unlink" and not parts[-1].endswith(".c.jsonl"):
            fire()
        return real_unlink(owner_root, parts)

    monkeypatch.setattr(sm, "_write_checkpoint", write)
    monkeypatch.setattr(sm, "_publish_manifest", publish)
    monkeypatch.setattr(sm, "_checkpoint_after_publish", after)
    monkeypatch.setattr(sm, "unlink_file_beneath", unlink)
    monkeypatch.setattr(sm, "_seal_open", seal)
    monkeypatch.setattr(sm, "_stage_part", stage)
    crashed = False
    for _ in range(4000):
        try:
            receipt = sm.run_storage_migration_slice(root, now=_NOW, **budget)
        except _Crash:
            crashed = True
            _restart()
            budget = {**budget, "max_rows": 5}  # the redone slices cut different parts than the killed one
            continue
        manifest = sm.read_manifest(root)
        if (not armed["left"] and not (receipt.get("rows") or receipt.get("segments"))
                and all(manifest["domains"].get(d, {}).get("state") == "verified" for d in sm.DOMAIN_ORDER)):
            break
    assert crashed
    _drain(root, budget)
    errors, missing, duplicates = _oracle(root, expected)
    assert (errors, missing, duplicates) == ([], {"runtime": 0, "audit": 0}, 0)
    manifest = sm.read_manifest(root)
    listed = {item["relative_path"] for domain in ("runtime", "audit")
              for item in manifest["domains"][domain]["sealed_segments"]}
    assert _archive_files(root) == listed  # no orphan part, open segment or temporary file left behind


# LLM: 约束 5：78aee35b1 写下的清单（每片一个小段、游标与追平基准在清单里）原地前移：旧段全部保留、不重封已封存的行，
#   之后的积压按字节预算合并封存，追平基准移出清单。
# 函数用途: 验证旧版清单被无损前移且不重封。
def test_a_manifest_written_by_78aee35b1_is_migrated_forward_in_place(tmp_path):
    from agent_py_agent.agent.audit.migration_slices import advance_audit_archive_slice

    root = _owner(tmp_path / "owner", runtime_rows=0, audit_lines=400)
    expected = {"audit": _expected(root)["audit"]}
    state: dict = {}
    legacy = []
    for _ in range(10):  # ten 16-line slices sealed and published one by one, as 78aee35b1 did
        result = advance_audit_archive_slice(root, state=state, max_rows=16, max_bytes=1 << 20,
                                             deadline=float("inf"), should_yield=lambda: False)
        legacy += [{**item, "source_generation": result["source_generation"]} for item in result["new_segments"]]
        state = {"source_generation": result["source_generation"], "snapshot_end": result["snapshot_end"],
                 "source_highwater": result["source_highwater"]}
    sm.update_manifest(root, lambda data: data.update(
        cursor={"next_domain": "audit"},
        domains={"audit": {**state, "state": "copying", "verified_once": False, "sealed_segments": legacy,
                           "last_error": None, "effective_budget": {}, "updated_at": _NOW,
                           "caught_up": {"signature": [None], "month": "2026-11"}}}))
    _drain(root, {"max_rows": 16, "max_bytes": 32 * 1024, "slice_seconds": 30.0, "cpu_budget": 1.0})
    entry = sm.read_manifest(root)["domains"]["audit"]
    listed = entry["sealed_segments"]
    assert listed[:len(legacy)] == legacy  # every legacy record kept verbatim, in order
    assert entry["state"] == "verified" and "caught_up" not in entry
    assert len(listed) - len(legacy) < (400 - 160) // 16  # the rest sealed in byte-target segments, not per slice
    errors, missing, duplicates = _oracle(root, expected)
    assert (errors, missing, duplicates) == ([], {"audit": 0}, 0)  # nothing re-archived: no row twice


# LLM: 回退到 78aee35b1 再前移：回退期间旧版本从清单续点重封了已暂存的区间（它不读检查点、不动发布序号），前移后的编排器若沿用
#   暂存块就会再封一次同一批行。暂存块记下所基于的已发布代次与续点，对不上即作废（打开段删掉），从清单续点继续。
# 函数用途: 验证被回退期间的旧版本推进过的域不沿用过期暂存块：行不缺不重、冷档目录里没有孤儿。
def test_a_staged_block_overtaken_by_a_rolled_back_writer_is_dropped_without_duplicates(tmp_path):
    from agent_py_agent.agent.audit.migration_slices import advance_audit_archive_slice

    root = _owner(tmp_path / "owner", runtime_rows=0, audit_lines=400)
    expected = {"audit": _expected(root)["audit"]}
    budget = {"max_rows": 16, "max_bytes": 1 << 20, "slice_seconds": 30.0, "cpu_budget": 1.0}
    for _ in range(12):  # three audit visits stage 48 lines in an open segment; audit publishes nothing yet
        sm.run_storage_migration_slice(root, now=_NOW, **budget)
    assert json.loads(sm.checkpoint_path(root).read_text())["domains"]["audit"]["staged"]["open"]
    record = sm.read_manifest(root)["domains"].get("audit", {})
    state = {key: record[key] for key in ("source_generation", "snapshot_end", "source_highwater") if key in record}
    for _ in range(5):  # the rolled-back build seals 80 lines from the published resume point, one slice at a time
        result = advance_audit_archive_slice(root, state=state, max_rows=16, max_bytes=1 << 20,
                                             deadline=float("inf"), should_yield=lambda: False)
        state = {"source_generation": result["source_generation"], "snapshot_end": result["snapshot_end"],
                 "source_highwater": result["source_highwater"]}
        added = [{**item, "source_generation": result["source_generation"]} for item in result["new_segments"]]

        def publish(data, added=added, state=state):
            entry = data["domains"].get("audit", {})
            data["domains"]["audit"] = {**entry, **state, "state": "copying",
                                        "sealed_segments": [*entry.get("sealed_segments", []), *added]}
        sm.update_manifest(root, publish)
    _restart()  # forward again: a new process of this build
    _drain(root, budget)
    errors, missing, duplicates = _oracle(root, expected)
    assert (errors, missing, duplicates) == ([], {"audit": 0}, 0)
    listed = {item["relative_path"] for item in sm.read_manifest(root)["domains"]["audit"]["sealed_segments"]}
    assert _archive_files(root) == listed


# 函数用途: 写一个已追平的 owner：每个域一条已核验记录，审计域列出若干段（段文件不必存在：空闲片从不读段）。
def _idle_owner(root: Path, segments: int) -> Path:
    listed = [{"relative_path": f"logs/audit/archive/2026-11/audit-{index:06d}.jsonl", "sha256": "0" * 64,
               "bytes": 512, "rows": 1, "period": "2026-11", "source_generation": "g"} for index in range(segments)]
    domains = {domain: {"state": "verified", "source_generation": "g", "snapshot_end": 10, "source_highwater": 10,
                        "verified_once": True, "sealed_segments": listed if domain == "audit" else [],
                        "last_error": None} for domain in sm.DOMAIN_ORDER}
    sm.update_manifest(root, lambda data: data.update(domains=domains, cursor={"next_domain": "scheduler"}))
    return root


# 类用途: 已追平的替身域入口：回报不变的续点；armed 时多封一个新段。
class _CoveredStep:
    def __init__(self):
        self.appends: dict[str, int] = {}

    def __call__(self, owner_root, *, state, max_rows, max_bytes, deadline, should_yield):
        extra = self.appends.pop(str(owner_root), 0)
        segments = []
        if extra:
            path = Path(owner_root) / "logs/audit/archive/2026-12/late.jsonl"
            path.parent.mkdir(parents=True, exist_ok=True)
            data = b'{"payload": {"entry_id": "late"}}\n'
            path.write_bytes(data)
            segments.append({"relative_path": "logs/audit/archive/2026-12/late.jsonl", "bytes": len(data), "rows": 1,
                             "sha256": hashlib.sha256(data).hexdigest()})
        return {"source_generation": "g", "snapshot_end": 10 + extra, "source_highwater": 10 + extra,
                "new_segments": segments, "rows": extra, "bytes": 0, "yielded": False, "complete": True, "error": None}


# LLM: Astra-1 多 owner 空载：两个健康空闲 owner（1 段与 1,209 段）轮转三轮（24 片）：0 次整份清单读取、0 次替换；
#   新进程只读小检查点。之后任一 owner 追加仍能封段发布。基线只缓存一份清单，第二个 owner 每轮把它挤掉：每轮读两次整份清单。
# 函数用途: 验证多 owner 空载轮转不读整份清单且之后追加照常发布。
def test_two_idle_owners_rotate_without_reading_a_full_manifest(tmp_path, monkeypatch):
    owners = [_idle_owner(tmp_path / "a", 1), _idle_owner(tmp_path / "b", 1209)]
    step = _CoveredStep()
    monkeypatch.setattr(sm, "_resolve", lambda domain: step)
    budget = {"max_rows": 128, "max_bytes": 8 << 20, "slice_seconds": 30.0, "cpu_budget": 1.0}

    def cycle():
        return [sm.run_storage_migration_slice(owner, now=_NOW, **budget) for owner in owners for _ in sm.DOMAIN_ORDER]

    cycle()  # first visit of each domain sets the caught-up baseline
    reads, writes = [], []
    real_read = sm.read_manifest
    monkeypatch.setattr(sm, "read_manifest", lambda root: (reads.append(root), real_read(root))[1])

    def noted(real_write):
        return lambda path, *args: (writes.append(path), real_write(path, *args))[1]

    for entry in ("write_private_json_file_atomic_unlocked", "write_json_file_atomic_unlocked"):
        monkeypatch.setattr(sm, entry, noted(getattr(sm, entry)))
    identities = [os.stat(sm.manifest_path(owner)) for owner in owners]
    receipts = cycle() + cycle() + cycle()
    assert len(receipts) == 24 and not any(receipt["rows"] or receipt["segments"] for receipt in receipts)
    assert reads == [] and writes == []
    _restart()  # a new process: the small facts come from each owner's checkpoint, not from the catalog
    cycle()
    assert reads == [] and writes == []
    assert [(info.st_ino, info.st_mtime_ns) for info in identities] == [
        (info.st_ino, info.st_mtime_ns) for info in (os.stat(sm.manifest_path(owner)) for owner in owners)]
    step.appends[str(owners[1])] = 1  # a later append in the big owner still seals and publishes
    late = [sm.run_storage_migration_slice(owners[1], now=_NOW + 40 * _DAY, **budget) for _ in sm.DOMAIN_ORDER]
    assert sum(receipt["segments"] for receipt in late) == 1
    domains = sm.read_manifest(owners[1])["domains"]  # the stand-in step serves every domain: count them all
    assert sum(len(entry["sealed_segments"]) for entry in domains.values()) == 1210


# LLM: Fable B2-MIGRATION-06 跟进：前台到达持续不断（每次 should_yield 询问前都有一次新到达）时，未在片首暂停的片仍至少推进
#   一批：运行域一个表批次、调度两行、审计/工具三行，四个域都到 verified。基线运行域与调度域每片都停在第一批之前（零行）。
# 函数用途: 验证持续前台到达下每个域每片至少推进一批并全部核验。
def test_continuous_foreground_arrivals_still_advance_every_domain_each_slice(tmp_path, monkeypatch):
    root = _owner(tmp_path / "owner", runtime_rows=64, audit_lines=24)
    for parts, field in ((("data", "scheduler", "history.jsonl"), "ended_at"),
                         (("data", "telemetry", "tool_calls.jsonl"), "started_at")):
        source = root.joinpath(*parts)
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_text("".join(json.dumps({"run_id": f"r{i}", field: _NOW - 400 * _DAY + i}) + "\n"
                                  for i in range(24)))
    real_resolve = sm._resolve
    rows: dict[str, list[int]] = collections.defaultdict(list)

    def resolve(domain):
        step = real_resolve(domain)

        def arriving(owner_root, *, should_yield, **options):
            def pressed():
                sm.note_foreground_start()  # a new request arrives before every yield check...
                sm.note_foreground_end()  # ...and finishes at once, so no slice is paused at its start
                return should_yield()

            receipt = step(owner_root, should_yield=pressed, **options)
            rows[domain].append(receipt["rows"])
            return receipt
        return arriving

    monkeypatch.setattr(sm, "_resolve", resolve)
    for _ in range(160):
        sm.run_storage_migration_slice(root, now=_NOW, max_rows=8, max_bytes=1 << 20, slice_seconds=30.0,
                                       cpu_budget=1.0)
    manifest = sm.read_manifest(root)
    assert {domain: manifest["domains"].get(domain, {}).get("state") for domain in sm.DOMAIN_ORDER} == dict.fromkeys(
        sm.DOMAIN_ORDER, "verified")
    assert rows["runtime"][0] == 8 and min(rows["scheduler"][:3]) >= 2 and min(rows["audit"][:3]) >= 3
