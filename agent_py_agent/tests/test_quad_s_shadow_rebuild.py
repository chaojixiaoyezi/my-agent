"""S-SHADOW（Q-14 逐备份截止时间、Q-21 FTS 安全样本选择及 Q-13 离线前提说明）确定性回归测试。"""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import subprocess
import sys
import uuid
from contextlib import closing
from datetime import timedelta
from pathlib import Path

import pytest

from agent_py_agent.agent.local_storage import schema
from agent_py_agent.agent.local_storage import shadow_rebuild as rebuild
from agent_py_agent.agent.local_storage.store import LocalStore


# LLM: 仅模拟预检可用空间，其余落盘、锁、SQLite 与文件重命名均在测试隔离目录真实执行。
# 函数用途: 提供充足的磁盘空间预检返回值。
def _enough_space(_path: Path) -> int:
    return 128 * rebuild.SHADOW_REBUILD_MIN_FREE_RESERVE_BYTES


# LLM: 复用与既有 s8_2 相同的 NONE 存量库构造方法，确保每次都在真实未转换库上走完完整影子切换。
# 函数用途: 构造带指定记录、启用 FTS 且 auto_vacuum=NONE 的存量 LocalStore。
def _make_legacy_store(root: Path, rows: list[tuple[str, str, str]]) -> LocalStore:
    db = root / "local.db"
    store = LocalStore(db)
    if not store.fts_available:
        pytest.skip("SQLite installation does not support the LocalStore FTS tokenizer")
    for record_id, title, content in rows:
        store.upsert_record(
            source_type="fixture",
            source_id=record_id,
            title=title,
            content=content,
            record_id=record_id,
        )
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA auto_vacuum=NONE")
        conn.execute("VACUUM")
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (0,)
        conn.execute("PRAGMA journal_mode=WAL")
    return store


# LLM: 只转换回 NONE 以便在同库上执行第二次真实影子重建，验证混合期限备份共存。
# 函数用途: 把已切换的本地库重新压回 auto_vacuum=NONE 以触发下一次显式重建。
def _downgrade_to_none(db: Path) -> None:
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("PRAGMA journal_mode=DELETE")
        conn.execute("PRAGMA auto_vacuum=NONE")
        conn.execute("VACUUM")
        assert conn.execute("PRAGMA auto_vacuum").fetchone() == (0,)
        conn.execute("PRAGMA journal_mode=WAL")


# LLM: 侧车路径与备份同名加固定后缀，测试侧独立推导以便在基线上直接验行为缺陷而非属性缺失。
# 函数用途: 计算指定备份对应的保留期限元数据侧车路径。
def _retention_meta_path(backup: Path) -> Path:
    return backup.with_name(backup.name + ".retention.json")


# LLM: 测试进程退出边界时抛 BaseException，保留已落盘日志并释放句柄。
# 类用途: 模拟阶段边界中断。
class _SimulatedCrash(BaseException):
    pass


# LLM: 核心 Q-14 验收：30 天备份在第 8 天默认 7 天清理与新进程重启后均存活，过期后备份和元数据一并清除。
# 函数用途: 验证逐备份持久化保留截止时间跨清理调用与进程重启生效。
def test_q14_backup_retention_30d_survives_default_prune_at_day8_and_restart(tmp_path):
    store = _make_legacy_store(tmp_path / "s1", [("r1", "t1", "stable payload one")])
    db = store.db_path
    t0 = 1000.0
    result = store.shadow_rebuild_to_incremental(
        prune_first=False,
        backup_retention_days=30,
        now=t0,
        disk_free_fn=_enough_space,
    )
    assert result["status"] == "switched", result
    expected_until = t0 + timedelta(days=30).total_seconds()
    assert result["backup_retain_until"] == expected_until

    backup = Path(result["backup_path"])
    meta = _retention_meta_path(backup)
    assert backup.is_file()

    # 行为首检：第 8 天按默认 7 天清理，30 天备份不得被删（基线会在此直接红）。
    day8 = t0 + timedelta(days=8).total_seconds()
    assert rebuild.prune_expired_shadow_backups(db, now=day8) == {"removed": 0, "deferred": 0}
    assert backup.is_file() and meta.is_file()
    if os.name != "nt":
        assert stat.S_IMODE(meta.lstat().st_mode) == 0o600
    payload = json.loads(meta.read_text(encoding="utf-8"))
    assert payload["retain_until"] == expected_until
    assert payload["backup_name"] == backup.name

    # 独立全新进程模拟重启后再次以默认 7 天清理，30 天备份仍必须存活。
    script = (
        "import json, sys; from pathlib import Path; "
        "from agent_py_agent.agent.local_storage.shadow_rebuild import prune_expired_shadow_backups; "
        "res = prune_expired_shadow_backups(Path(sys.argv[1]), now=float(sys.argv[2])); "
        "print(json.dumps(res))"
    )
    env = dict(os.environ)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    proc = subprocess.run(
        [sys.executable, "-c", script, str(db), str(day8)],
        check=True,
        capture_output=True,
        text=True,
        env=env,
        timeout=30,
    )
    assert json.loads(proc.stdout.strip()) == {"removed": 0, "deferred": 0}
    assert backup.is_file() and meta.is_file()

    # 截止时刻前 1 秒仍存活；越过第 30 天后主备份与元数据一并清除。
    assert rebuild.prune_expired_shadow_backups(db, now=expected_until - 1.0) == {"removed": 0, "deferred": 0}
    assert backup.is_file() and meta.is_file()
    assert rebuild.prune_expired_shadow_backups(db, now=expected_until + 1.0) == {"removed": 1, "deferred": 0}
    assert not list(db.parent.glob(db.name + ".bak-*"))
    assert rebuild.prune_expired_shadow_backups(db, now=expected_until + 100.0) == {"removed": 0, "deferred": 0}


# LLM: 混合 30 天备份、7 天备份与无元数据旧备份共存时，清理器取 max(按天数截止, 记录截止) 且兼容旧 mtime 规则。
# 函数用途: 验证 max 语义在长记录和长入参两个方向以及旧备份上都准确。
def test_q14_mixed_deadlines_max_semantics_and_legacy_mtime_fallback(tmp_path):
    store = _make_legacy_store(tmp_path / "s2", [("r1", "t1", "mixed deadline payload")])
    db = store.db_path
    t0 = 1000.0

    # 备份 A：记录 30 天截止。
    res_a = store.shadow_rebuild_to_incremental(
        prune_first=False, backup_retention_days=30, now=t0, disk_free_fn=_enough_space,
    )
    assert res_a["status"] == "switched", res_a
    backup_a = Path(res_a["backup_path"])

    # 备份 B：记录 7 天截止。
    _downgrade_to_none(db)
    res_b = store.shadow_rebuild_to_incremental(
        prune_first=False, backup_retention_days=7, now=t0, disk_free_fn=_enough_space,
    )
    assert res_b["status"] == "switched", res_b
    backup_b = Path(res_b["backup_path"])

    # 备份 C：无元数据侧车的历史旧备份（mtime=t0）。
    backup_c = db.with_name(f"{db.name}.bak-9-{uuid.uuid4().hex}")
    backup_c.write_bytes(backup_b.read_bytes())
    os.utime(backup_c, (t0, t0))
    assert not _retention_meta_path(backup_c).exists()

    day8 = t0 + timedelta(days=8).total_seconds()
    # 调用方传入更长 retention_days=14：7 天备份和旧备份按 max(day14, recorded) 都必须保留。
    assert rebuild.prune_expired_shadow_backups(db, now=day8, retention_days=14) == {"removed": 0, "deferred": 0}
    assert backup_a.is_file() and backup_b.is_file() and backup_c.is_file()

    # 第 8 天按默认 7 天清理：30 天备份 A 存活，7 天备份 B 和旧备份 C 按规则清除。
    assert rebuild.prune_expired_shadow_backups(db, now=day8) == {"removed": 2, "deferred": 0}
    assert backup_a.is_file() and _retention_meta_path(backup_a).is_file()
    assert not backup_b.exists() and not _retention_meta_path(backup_b).exists()
    assert not backup_c.exists()

    # 越过第 30 天：备份 A 与侧车一并清理。
    day31 = t0 + timedelta(days=31).total_seconds()
    assert rebuild.prune_expired_shadow_backups(db, now=day31) == {"removed": 1, "deferred": 0}
    assert not list(db.parent.glob(db.name + ".bak-*"))


# LLM: 备份发布前写入元数据侧车，切换中断续跑后保留期限不丢失；候选缺失回滚时侧车必须同步清除。
# 函数用途: 验证切换崩溃恢复与回滚路径下备份元数据侧车的完整性与清理。
def test_q14_crash_recovery_preserves_deadline_and_rollback_removes_sidecar(tmp_path):
    # 分支一：after_backup_before_replace 中断后续跑完成切换，30 天期限依然生效。
    store1 = _make_legacy_store(tmp_path / "crash_complete", [("r1", "t1", "crash recover body")])
    db1 = store1.db_path
    t0 = 2000.0

    # 函数用途: 在备份移出后、新库发布前注入中断。
    def _stop_after_backup(phase: str) -> None:
        if phase == "after_backup_before_replace":
            raise _SimulatedCrash(phase)

    with pytest.raises(_SimulatedCrash):
        store1.shadow_rebuild_to_incremental(
            prune_first=False, backup_retention_days=30, now=t0,
            disk_free_fn=_enough_space, phase_hook=_stop_after_backup,
        )
    _, backup1 = rebuild._artifacts(db1, rebuild._load(db1))
    meta1 = _retention_meta_path(backup1)
    assert backup1.is_file() and meta1.is_file()

    day8 = t0 + timedelta(days=8).total_seconds()
    assert rebuild.prune_expired_shadow_backups(db1, now=day8)["reason"] == "rebuild_pending"
    assert rebuild.recover_interrupted_shadow_rebuild(db1) == {"recovered": True, "outcome": "switch_completed"}
    assert rebuild.prune_expired_shadow_backups(db1, now=day8) == {"removed": 0, "deferred": 0}
    assert backup1.is_file() and meta1.is_file()

    day31 = t0 + timedelta(days=31).total_seconds()
    assert rebuild.prune_expired_shadow_backups(db1, now=day31) == {"removed": 1, "deferred": 0}
    assert not list(db1.parent.glob(db1.name + ".bak-*"))

    # 分支二：候选缺失触发 backup_restored 回滚时，侧车文件同步清除不留孤儿。
    store2 = _make_legacy_store(tmp_path / "crash_rollback", [("r2", "t2", "rollback body")])
    db2 = store2.db_path
    with pytest.raises(_SimulatedCrash):
        store2.shadow_rebuild_to_incremental(
            prune_first=False, backup_retention_days=30, now=t0,
            disk_free_fn=_enough_space, phase_hook=_stop_after_backup,
        )
    shadow2, backup2 = rebuild._artifacts(db2, rebuild._load(db2))
    assert _retention_meta_path(backup2).is_file()
    shadow2.unlink()
    assert rebuild.recover_interrupted_shadow_rebuild(db2) == {"recovered": True, "outcome": "backup_restored"}
    assert not list(db2.parent.glob(db2.name + ".bak-*"))


# LLM: 损坏或符号链接的元数据侧车必须失败关闭，保守延期保留备份；活动读者未退出时不先删侧车，孤儿侧车可被清扫。
# 函数用途: 验证元数据侧车在损坏、链接、活动读者和孤儿残留场景下的保守与自愈行为。
def test_q14_corrupt_symlink_active_reader_and_orphan_sidecar_handling(tmp_path):
    store = _make_legacy_store(tmp_path / "s4", [("r1", "t1", "guard sidecar body")])
    db = store.db_path
    t0 = 1000.0
    result = store.shadow_rebuild_to_incremental(
        prune_first=False, backup_retention_days=7, now=t0, disk_free_fn=_enough_space,
    )
    backup = Path(result["backup_path"])
    meta = _retention_meta_path(backup)
    assert meta.is_file()
    original_meta = meta.read_bytes()
    day40 = t0 + timedelta(days=40).total_seconds()

    # 损坏的 JSON 侧车绝不降级成无元数据旧备份删除，必须 conservative defer。
    meta.write_text("{corrupt json", encoding="utf-8")
    assert rebuild.prune_expired_shadow_backups(db, now=day40) == {"removed": 0, "deferred": 1}
    assert backup.is_file()

    # 符号链接侧车同样失败关闭，保守保留备份。
    if os.name != "nt":
        target = tmp_path / "elsewhere.json"
        target.write_bytes(original_meta)
        meta.unlink()
        meta.symlink_to(target)
        assert rebuild.prune_expired_shadow_backups(db, now=day40) == {"removed": 0, "deferred": 1}
        assert backup.is_file()
        meta.unlink()

    # 恢复合法侧车；活动读者存在时清理延期且侧车必须保持完整。
    meta.write_bytes(original_meta)
    if os.name != "nt":
        os.chmod(meta, 0o600)
    with closing(sqlite3.connect(backup)) as active:
        assert active.execute("SELECT count(*) FROM records").fetchone() == (1,)
        assert rebuild.prune_expired_shadow_backups(db, now=day40) == {"removed": 0, "deferred": 1}
        assert backup.is_file() and meta.is_file()

    # 读者关闭后正常删除备份与侧车。
    assert rebuild.prune_expired_shadow_backups(db, now=day40) == {"removed": 1, "deferred": 0}
    assert not list(db.parent.glob(db.name + ".bak-*"))

    # 模拟删除主备份后崩溃留下的孤儿侧车，下一次清理应静默清扫且不计入 removed。
    orphan_backup = db.with_name(f"{db.name}.bak-3-{uuid.uuid4().hex}")
    orphan_meta = _retention_meta_path(orphan_backup)
    orphan_meta.write_bytes(original_meta)
    assert rebuild.prune_expired_shadow_backups(db, now=day40) == {"removed": 0, "deferred": 0}
    assert not orphan_meta.exists()


# LLM: 核心 Q-21 验收（批次一）：前三字符含 NUL、纯 NUL、重标点、短文本、中文正文全部落入前 5 条样本，切换成功且正文逐位无损。
# 函数用途: 验证含 NUL/标点/短串/中文记录通过显式影子重建 _verify_fts 并逐字节保留原正文。
def test_q21_shadow_rebuild_verify_fts_batch_one_preserves_bodies_bit_for_bit(tmp_path):
    cases = [
        ("nul_first3", "t", "a\x00b hello world"),
        ("nul_only", "x", "\x00\x00\x00\x00"),
        ("punct_heavy", "p", '!!! --- ??? ... """ () [] * ^ : ;'),
        ("short_en", "s", "hi"),
        ("cn_text", "中文标题", "空闲页重建全文索引测试正文"),
    ]
    assert len(cases) <= rebuild.SHADOW_REBUILD_FTS_SAMPLE_COUNT
    store = _make_legacy_store(tmp_path / "fts1", cases)
    result = store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=_enough_space)
    assert result["status"] == "switched", result

    with closing(sqlite3.connect(store.db_path)) as conn:
        conn.row_factory = sqlite3.Row
        for record_id, expected_title, expected_content in cases:
            rec = store.get_record(record_id)
            assert rec is not None
            assert rec.title == expected_title
            assert rec.content == expected_content
            fts_row = conn.execute(
                "SELECT id, title, content FROM records_fts WHERE id=?",
                (record_id,),
            ).fetchone()
            assert fts_row is not None
            assert fts_row["title"] == expected_title.replace("\x00", " ")
            assert fts_row["content"] == expected_content.replace("\x00", " ")
    assert [hit.id for hit in store.search("hello")] == ["nul_first3"]
    assert [hit.id for hit in store.search("空闲页")] == ["cn_text"]


# LLM: 核心 Q-21 验收（批次二）：前导 NUL、短中文、标点加词、英文正文与正文不可查/标题可查组合全部落入前 5 条样本。
# 函数用途: 验证前导 NUL、短中文、英文正文及标题回退样本通过 _verify_fts 并保留原文。
def test_q21_shadow_rebuild_verify_fts_batch_two_preserves_bodies_bit_for_bit(tmp_path):
    cases = [
        ("nul_leading", "n", "\x00\x00x payload after leading nul"),
        ("short_cn", "短", "中文"),
        ("punct_word", "w", "!!!--- alpha_beta ???"),
        ("en_text", "english title", "english searchable content body"),
        ("nul_body_title", "valid searchable title", "\x00\x00"),
    ]
    assert len(cases) <= rebuild.SHADOW_REBUILD_FTS_SAMPLE_COUNT
    store = _make_legacy_store(tmp_path / "fts2", cases)
    result = store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=_enough_space)
    assert result["status"] == "switched", result

    for record_id, expected_title, expected_content in cases:
        rec = store.get_record(record_id)
        assert rec is not None
        assert rec.title == expected_title
        assert rec.content == expected_content
    assert [hit.id for hit in store.search("payload")] == ["nul_leading"]
    assert [hit.id for hit in store.search("english")] == ["en_text"]
    assert [hit.id for hit in store.search("valid")] == ["nul_body_title"]


# LLM: 影子库的 records_fts 总按 trigram 重建；直接核验 trigram 索引下的样本选择，且不削弱对坏内容与坏倒排的拦截。
# 函数用途: 验证 trigram 下的安全样本选择与负例校验（坏内容/坏倒排索引仍被拒绝）。
def test_q21_verify_fts_trigram_samples_and_negative_oracle(tmp_path):
    root = tmp_path / "trigram"
    files = root / "files"
    files.mkdir(parents=True)
    db = root / "local.db"
    records_helper = rebuild._OfflineRecords(root, files)
    sample_rows = [
        (1, "nul_tri", "", "a\x00b hello world"),
        (2, "punct_tri", "", "!!! --- ??? ..."),
        (3, "combining_tri", "", "e\u0301a\u0301o\u0301"),
        (4, "cn_tri", "", "中文检索测试"),
        (5, "en_tri", "", "english token check"),
    ]
    with closing(sqlite3.connect(db)) as conn:
        conn.execute("CREATE TABLE metadata (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
        conn.execute(
            "CREATE TABLE records ("
            "id TEXT PRIMARY KEY, title TEXT NOT NULL, content_path TEXT NOT NULL, "
            "content_preview TEXT NOT NULL, content_hash TEXT NOT NULL, "
            # 校验 FTS 时同时读取记录时间（与真实表结构一致）。
            "created_at REAL NOT NULL DEFAULT 0, updated_at REAL NOT NULL DEFAULT 0)"
        )
        conn.execute(schema._FTS_TABLE_SQL.format(tokenizer=schema._FTS_TOKENIZE))
        schema._write_local_state(conn, schema.FTS_ROWID_ALIGNED_KEY, "true")
        schema._write_local_state(conn, schema._FTS_ACTIVE_COMPLETE_KEY, "true")
        for rowid, rid, title, content in sample_rows:
            rel_path = f"files/{rid}.txt"
            (files / f"{rid}.txt").write_text(content, encoding="utf-8")
            conn.execute(
                "INSERT INTO records(rowid,id,title,content_path,content_preview,content_hash) VALUES (?,?,?,?,?,?)",
                (rowid, rid, title, rel_path, content, hashlib.sha256(content.encode("utf-8")).hexdigest()),
            )
            records_helper._replace_fts_row_at(conn, rowid, rid, title, content)
        conn.commit()
        # 正常 trigram 索引应完整通过核验（含 NUL 前缀、纯标点、组合音标与中英文）。
        rebuild._verify_fts(conn, records_helper)

        # 负例 1：篡改 records_fts 中存储的正文（破坏行身份一致），必须报 shadow_fts_row_identity_mismatch。
        conn.execute("UPDATE records_fts SET content='tampered body' WHERE rowid=5")
        with pytest.raises(ValueError, match="shadow_fts_row_identity_mismatch"):
            rebuild._verify_fts(conn, records_helper)
        conn.rollback()

        # 负例 2：倒排索引与存储列错配（存储列与 records 一致但倒排表缺目标词），必须报 shadow_fts_sample_mismatch。
        conn.execute("UPDATE records_fts SET content='different inverted words' WHERE rowid=5")
        conn.execute("UPDATE records_fts_content SET c2='english token check' WHERE id=5")
        with pytest.raises(ValueError, match="shadow_fts_sample_mismatch"):
            rebuild._verify_fts(conn, records_helper)
        conn.rollback()

        # 负例 3：正文取不到无 NUL 样本时改取标题样本；标题倒排与存储列错配同样必须报 shadow_fts_sample_mismatch。
        (files / "nul_tri.txt").write_text("\x00\x00", encoding="utf-8")
        conn.execute("UPDATE records SET title='valid searchable title', content_preview=? WHERE rowid=1", ("\x00\x00",))
        conn.execute("UPDATE records_fts SET title='unrelated words', content='  ' WHERE rowid=1")
        conn.execute("UPDATE records_fts_content SET c1='valid searchable title' WHERE id=1")
        with pytest.raises(ValueError, match="shadow_fts_sample_mismatch"):
            rebuild._verify_fts(conn, records_helper)
        conn.rollback()


# LLM: 确认 Q-13 推迟决策被严格遵守：_publish 保持原换名顺序，且接口注释与回执明确标注离线前提。
# 函数用途: 验证 Q-13 未改变 _publish 换名顺序并正确记录离线前提说明。
def test_q13_publish_rename_order_preserved_and_offline_precondition_documented(tmp_path, monkeypatch):
    store = _make_legacy_store(tmp_path / "q13", [("r1", "t1", "offline precondition body")])
    db = store.db_path
    replaces: list[tuple[Path, Path]] = []
    real_replace = rebuild.os.replace

    # 函数用途: 记录 _publish 中的换名顺序。
    def _spy_replace(src: Path, dst: Path, **folders) -> None:
        replaces.append((Path(src), Path(dst)))
        real_replace(src, dst, **folders)

    monkeypatch.setattr(rebuild.os, "replace", _spy_replace)
    result = store.shadow_rebuild_to_incremental(prune_first=False, disk_free_fn=_enough_space)
    assert result["status"] == "switched", result
    assert result["offline_precondition"] == "unmanaged_external_sqlite_writers_excluded"
    # 原顺序保持：先 db -> backup，再 shadow -> db。
    db_moves = [(s, d) for s, d in replaces if s == db or d == db]
    assert len(db_moves) >= 2
    assert db_moves[0][0] == db and ".bak-" in db_moves[0][1].name
    assert ".shadow-" in db_moves[-1][0].name and db_moves[-1][1] == db
