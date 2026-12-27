"""退回旧版前，把记在库里的小文件和专用表放回旧版认得的文件里：每个人、网关各有一张登记表，所有导出都从这里走。"""
from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator
from pathlib import Path
from typing import TypeVar

from ..agent.common.nofollow_fs import regular_file_exists_beneath, unlink_file_beneath
from ..agent.io.readonly_sqlite import readonly_sqlite_connection
from ..agent.user_space import kept_files
from ..agent.user_space.storage_lane_proof import EmptyWakeProofs

TableExport = tuple[tuple[str, ...], Callable[[Path], list[Path]]]
_Export = TypeVar("_Export", bound=tuple[tuple[str, ...], Callable[[Path], object]])

# 能从原文件或事件重建的表，退回前清掉，以免再次升级时沿用旧结论。
PERSON_PROJECTIONS = (
    "ch_delivery_pending", "ch_delivery_meta", "message_dedupe", "message_dedupe_state", "message_dedupe_rotations",
    "kept_legacy_empty", "pending_foreground_recoveries", "pending_foreground_targets",
)
GATEWAY_PROJECTIONS = (
    "ch_delivery_pending", "ch_delivery_meta", "gw_ingress_entries", "gw_ingress_lanes", "gw_ingress_lane_heads",
    "gw_ingress_auth", "gw_ingress_correlation", "gw_ingress_quarantine", "gw_ingress_meta",
    "gateway_inbox_reservations", "gateway_inbox_usage", "gw_seg_receipts", "gw_seg_receipts_source",
    "gw_owner_quiet", "orphan_checked",
)
# 库外的可重建证明沿用写入方的相对路径，只清登记的普通文件。
GATEWAY_PROJECTION_FILES = (EmptyWakeProofs.parts,)


# LLM: 新增旧版没有的表时在这里加一行（表名、导出函数）；漏加的表退回旧版后就看不到了，由 test_fc_kept_export 逐表核对。
# 函数用途: 列出个人库里的专用表，以及把它们写回旧文件的函数。
def person_table_exports() -> tuple[TableExport, ...]:
    from ..agent.conversation.guidance_pending_index import export_guidance_to_files
    from ..agent.conversation.observation_index import export_observations_to_files
    from ..agent.gateway_parts.history_ledger import export_gateway_history_for_1208
    from ..agent.local_storage.waiting_rows import export_waiting_rows
    from ..agent.observability.task_call_retention import export_task_calls_sqlite_for_rollback
    from ..agent.observability.waiting_rounds import export_waiting_rounds
    from ..agent.run_intent_index import export_runtime_fact_locators
    from ..agent.user_space.fr_export_fc_d import export_wake_state_to_1208
    from ..agent.user_space.fr_export_fc_e import export_token_ledgers_to_1208
    from ..agent.user_space.fr_export_state import export_model_usage

    def call_records(owner_home: Path) -> list[Path]:
        written = export_task_calls_sqlite_for_rollback(owner_home)
        return [] if written is None else [written]

    return (
        (("conversation_guidance_entries", "conversation_guidance_delivered", "conversation_guidance_replies"),
         export_guidance_to_files),
        # 读不懂的原样行两家同在一张表里：插话那一家只收走自己的，剩下的由观察这一家写回以后才清空。
        (("conversation_observations", "conversation_observation_acks", "conversation_guidance_errors"),
         export_observations_to_files),
        (("runtime_fact_locators",), export_runtime_fact_locators),
        (("telemetry_rounds_waiting",), export_waiting_rounds),  # 排着的要先成段，后面一行才导得全
        (("telemetry_segments", "telemetry_task_calls", "telemetry_rounds", "telemetry_legacy", "telemetry_pieces",
          "telemetry_verified", "telemetry_progress"), call_records),
        (("model_usage_events", "model_usage_legacy_retirements", "model_usage_source_issues", "model_usage_totals"), export_model_usage),
        (("gateway_history_repairs", "gateway_history_coverage", "gateway_history_facts"), export_gateway_history_for_1208),
        (("wake_locators", "wake_root_locators", "wake_meta"), export_wake_state_to_1208),
        (("tok_turns", "tok_summary"), export_token_ledgers_to_1208),
        (("search_rows_waiting",), export_waiting_rows),
    )


# LLM: 旧小库里要记文件的大小和时间，所以排在小文件写回之后；中途被杀时这些表里还有行，count_person 会让它再导一次。
# 函数用途: 列出要等小文件写回以后才能导的专用表。
def person_exports_after_files() -> tuple[TableExport, ...]:
    from ..agent.conversation.session_list_index import export_session_task_list_projections

    return (
        (("conv_list_meta", "threadlist_entries", "sessiontasklist_entries", "sessiontasklist_artifact_refs",
          "sessiontasklist_artifact_errors", "sessiontasklist_changes", "sessiontasklist_publications",
          "sessiontasklist_sent_sources", "learningpending_entries", "learningpending_references"),
         export_session_task_list_projections),
    )


# LLM: 和个人的登记表同一个规矩：网关库里旧版没有的表，不在这里导出，就要在 GATEWAY_PROJECTIONS 里清空。
# 函数用途: 列出网关库里的专用表，以及把它们写回旧小库的函数。
def gateway_table_exports() -> tuple[tuple[tuple[str, ...], Callable[[Path], object]], ...]:
    from ..agent.gateway_parts.gateway_history_index import GatewayHistoryIndex
    from ..agent.gateway_parts.paths import gateway_paths_from_root
    from ..agent.gateway_parts.runtime_file_retention import export_terminal_segments_to_legacy
    from ..agent.gateway_parts.terminal_closeout_intent import export_closeout_intents_to_files
    from ..agent.owner_activity_index import export_owner_activity_to_legacy, orphan_journal_path

    def owner_activity(gateway_root: Path) -> None:
        homes = [folder.parent for folder in gateway_root.parents if folder.name == "owners"]
        if homes:  # 放在自定目录里的网关没有对应的全局索引，旧版启动时自己重建。
            export_owner_activity_to_legacy(gateway_root, orphan_journal_path(homes[-1]))

    return (
        (("gw_owner_activity", "gw_deadline_revisions", "gw_orphan_meta", "gw_orphan_changes"), owner_activity),
        (("gateway_history_waiting",), lambda root: GatewayHistoryIndex(gateway_paths_from_root(root)).take()),
        (("gateway_closeout_intents",),
         lambda root: export_closeout_intents_to_files(gateway_paths_from_root(root))),
        (("gw_seg_files", "gw_seg_tails", "gw_seg_scan", "gw_seg_policy", "gw_seg_cohort"),
         lambda root: export_terminal_segments_to_legacy(gateway_paths_from_root(root))),
    )


# LLM: 有的专用表不在 kept_families 里留标记（例如网关历史的待补交），只数小文件会以为这个人没有要导的。
# 函数用途: 数一处库里要导回的行和待处理的类，(0, 0) 就是不用导。
def _count(root: Path, scope: str, tables: Iterable[str], *, files: bool = True) -> tuple[int, int]:
    db_path = kept_files.db_path_for_root(root, scope)
    if not db_path.exists():
        return 0, 0
    with readonly_sqlite_connection(
        db_path, blocking=False, require_private_directory=False, stable_wal_snapshot=True, readonly_shm=True,
    ) as conn:
        present = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        counted = [conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
                   for table in (*(("kept_files",) if files else ()), *tables) if table in present]
        families = (conn.execute("SELECT COUNT(*) FROM kept_families WHERE enabled=1").fetchone()[0]
                    if "kept_families" in present else 0)
        if not any(counted) and not families and kept_files.has_kept_state(conn):
            families = 1  # 早期版本留在 kept_files_meta 里的“已进库”标记
        # 中断后可能只剩派生表。仅在整库看似已空时点查，不能让它们触发专用表的重复导出。
        if files and not families and not any(counted):
            projections = GATEWAY_PROJECTIONS if scope == "gateway" else PERSON_PROJECTIONS
            families = sum(1 for table in projections if table in present
                           and conn.execute(f"SELECT 1 FROM {table} LIMIT 1").fetchone() is not None)
    return sum(counted), families


# 函数用途: 数一个人还有多少内容要导回。
def count_person(owner_home: Path) -> tuple[int, int]:
    exports = (*person_table_exports(), *person_exports_after_files())
    return _count(owner_home, "user", [table for tables, _export in exports for table in tables])


# 函数用途: 数网关自己还有多少内容要导回。
def count_gateway(gateway_root: Path) -> tuple[int, int]:
    rows, families = _count(gateway_root, "gateway", [table for tables, _export in gateway_table_exports() for table in tables])
    return rows, families + sum(regular_file_exists_beneath(gateway_root, parts) for parts in GATEWAY_PROJECTION_FILES)


# 函数用途: 清空一处库里能重建的定位表；没建过的表跳过。
def _forget_projections(root: Path, scope: str, tables: Iterable[str]) -> None:
    if not kept_files.db_path_for_root(root, scope).exists():
        return
    with kept_files.transaction(root, scope=scope, durable=True) as conn:
        present = {str(row[0]) for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        for table in tables:
            if table == "pending_foreground_recoveries":
                # 表存在就表示已经回填。触发器挂在事件表上，必须一起卸下，旧版才能继续写事件。
                conn.execute("DROP TRIGGER IF EXISTS sync_foreground_recovery_insert")
                conn.execute("DROP TRIGGER IF EXISTS sync_foreground_recovery_delete")
                conn.execute("DROP TRIGGER IF EXISTS sync_foreground_recovery_update")
                conn.execute("DROP TABLE IF EXISTS pending_foreground_recoveries")
            elif table == "pending_foreground_targets":
                conn.execute("DROP TABLE IF EXISTS pending_foreground_targets")
            elif table in present:
                conn.execute(f"DELETE FROM {table}")
    kept_files.close_connections(root, scope=scope)


# LLM: 一组导完就清空。中途被杀、再来一次时，已经清空的那几组不能再导：导出函数会用空表把上次写好的旧索引换掉。
#   只给自己不看标记的导出函数用；个人那几张表的导出函数各自知道“启用了、但一行都没有”该写什么，不经过这里。
# 函数用途: 依次给出还有内容要导的几组专用表。
def _with_rows(root: Path, scope: str, exports: Iterable[_Export]) -> Iterator[_Export]:
    for tables, export in exports:
        if _count(root, scope, tables, files=False)[0]:
            yield tables, export


# LLM: 定位表和专用表在前，小文件表在后：它在最后一步才擦掉全部“已进库”标记，中途被杀时剩下的下次还会导。
# 函数用途: 写回个人文件，留到封段核对完成后再卸下派生表。
def export_person_files(owner_home: Path) -> list[Path]:
    written: list[Path] = []
    for tables, export in person_table_exports():
        written += export(owner_home)
        _forget_projections(owner_home, "user", tables)
    written += kept_files.export_all(owner_home, scope="user")
    for tables, export in _with_rows(owner_home, "user", person_exports_after_files()):
        written += export(owner_home)
        _forget_projections(owner_home, "user", tables)
    return written


# 函数用途: 核对封段会重新打开个人库并安装待办表，只在交接前的最后一笔事务卸下。
def forget_person_projections(owner_home: Path) -> None:
    _forget_projections(owner_home, "user", PERSON_PROJECTIONS)


# 函数用途: 单独导回个人库时，写完文件即可交接。
def export_person(owner_home: Path) -> list[Path]:
    written = export_person_files(owner_home)
    forget_person_projections(owner_home)
    return written


# 函数用途: 导出网关自己的全部内容，返回写回的文件。
def export_gateway(gateway_root: Path) -> list[Path]:
    for tables, export in _with_rows(gateway_root, "gateway", gateway_table_exports()):
        export(gateway_root)
        _forget_projections(gateway_root, "gateway", tables)
    _forget_projections(gateway_root, "gateway", GATEWAY_PROJECTIONS)
    for parts in GATEWAY_PROJECTION_FILES:
        if regular_file_exists_beneath(gateway_root, parts):
            unlink_file_beneath(gateway_root, parts)
    return kept_files.export_all(gateway_root, scope="gateway")
