
# LLM: 主上下文包只持久化运行引用与结构化合同；快照单次私有原子写，最新选择用整数文件时间并显式处理同代副本同时间片。
# 模块用途: 构造本轮主上下文包，必要时保存快照并把目录符号链接风险记入结构化日志。
from __future__ import annotations

import json
import logging
import os
import stat
import time as time_module
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..common.json_io import (
    PrivateDirectoryChainResult,
    ensure_private_directory_chain,
    read_json_object_report,
    write_private_text_file_if_changed,
)
from ..common.step_looks import step_real_path
from ..common.tool_output_paths import tool_output_index_marks, tool_output_root
from ..common.value_parsing import text_value
from ..memory_archive.compact_tool_output_refs import CarriedIndexSource
from . import context_bundle_contracts as contracts
from . import kept_files
from .context_bundle_contracts import (
    finalize_context_bundle_contracts,
    main_context_contract_sections,
)
from .context_bundle_rendering import render_markdown_bundle, render_prompt_section
from .home_layout import safe_task_slug

_LOGGER = logging.getLogger(__name__)


class _TurnPathResolver:
    """单回合构造上下文包时的前缀解析表：同一祖先链只 lstat 一次，不跨回合留缓存。"""

    __slots__ = ("_resolved_dirs", "_exists_by_resolved")

    def __init__(self) -> None:
        self._resolved_dirs: dict[Path, Path] = {}
        self._exists_by_resolved: dict[str, bool] = {}

    def resolve_and_check(self, raw: str | Path) -> tuple[str, bool]:
        expanded = Path(os.path.abspath(os.path.expanduser(os.fspath(raw))))
        resolved, exists = self._walk(expanded)
        res_str = os.fspath(resolved)
        self._exists_by_resolved[res_str] = exists
        return res_str, exists

    def resolve_str(self, raw: str | Path) -> str:
        return self.resolve_and_check(raw)[0]

    def exists_resolved(self, resolved_str: str) -> bool:
        known = self._exists_by_resolved.get(resolved_str)
        if known is not None:
            return known
        ok = os.path.exists(resolved_str)
        self._exists_by_resolved[resolved_str] = ok
        return ok

    def _walk(self, target: Path) -> tuple[Path, bool]:
        direct = self._resolved_dirs.get(target)
        if direct is not None:
            return direct, self._exists_by_resolved.get(os.fspath(direct), True)
        anc = next((parent for parent in target.parents if parent in self._resolved_dirs), None)
        if anc is None:
            real = step_real_path(target)
            try:
                info = os.stat(real)
            except OSError:  # absent: unresolved leaf or root does not exist on disk yet
                return real, False
            if stat.S_ISDIR(info.st_mode):
                self._resolved_dirs[target] = real
                if real == target:
                    for parent in target.parents:
                        self._resolved_dirs[parent] = parent
                        self._exists_by_resolved[os.fspath(parent)] = True
            return real, True

        cur_raw = anc
        cur_real = self._resolved_dirs[anc]
        rel_parts = target.relative_to(anc).parts
        for idx, part in enumerate(rel_parts):
            cur_raw = cur_raw / part
            known_dir = self._resolved_dirs.get(cur_raw)
            if known_dir is not None:
                cur_real = known_dir
                continue
            candidate = cur_real / part
            if self._exists_by_resolved.get(os.fspath(candidate)) is False:
                return candidate.joinpath(*rel_parts[idx + 1:]), False
            try:
                info = os.lstat(candidate)
            except FileNotFoundError:  # absent: missing subdirectory or file means remainder is not on disk
                self._exists_by_resolved[os.fspath(candidate)] = False
                return candidate.joinpath(*rel_parts[idx + 1:]), False
            except OSError:  # absent: inaccessible component treated as non-existent without following symlinks
                return candidate.joinpath(*rel_parts[idx + 1:]), False
            if stat.S_ISLNK(info.st_mode):
                tail_raw = cur_raw.joinpath(*rel_parts[idx + 1:])
                real = step_real_path(tail_raw)
                return real, os.path.exists(real)
            cur_real = candidate
            self._exists_by_resolved[os.fspath(cur_real)] = True
            if stat.S_ISDIR(info.st_mode):
                self._resolved_dirs[cur_raw] = cur_real
        return cur_real, True


@dataclass(frozen=True)
class MainContextBundleRequest:
    root: str | Path
    home_paths: Any | None
    user_prompt: str
    request_id: str = ""
    run_id: str = ""
    task_id: str = ""
    source: str = "run"
    context_scope: str = "default"
    save: bool = True
    memory_count: int = 0
    runtime_injection_count: int = 0
    routed_required_read_paths: tuple[str, ...] = ()
    routed_candidate_paths: tuple[str, ...] = ()
    # 本轮实际注入记忆的来源清单（编号/版本/种类/baseline 或 supplement）与记忆决策发现码；只写文件，不进提示。
    recalled_refs: tuple[dict[str, object], ...] = ()
    recall_findings: tuple[str, ...] = ()
    resume_context_injected: bool = False
    task_attributes: dict | None = None
    workspace_roots: tuple[str, ...] = ()
    write_boundary: dict | None = None
    tool_runtime_snapshot: object | None = None
    tool_runtime_errors: tuple[dict[str, object], ...] = ()
    artifact_refs: tuple[str, ...] = ()
    owner_type: str = "main_agent"
    owner_id: str = "root"
    root_run_id: str = ""
    parent_run_id: str = ""
    created_at: str | None = None
    # 回合起点的 owner 工具输出主索引标记（tool_output_index_marks）；只供收尾跳过旧前缀，不进提示。
    tool_index_marks: dict[str, list[int]] | None = None
    tool_index_sources: tuple[CarriedIndexSource, ...] | None = field(default=None, kw_only=True)


@dataclass(frozen=True)
class MainContextBundleResult:
    prompt_section: str
    json_path: str = ""
    markdown_path: str = ""
    bundle: dict[str, object] | None = None


def _archive_chain_state(
    anchor: Path,
    rel_parts: tuple[str, ...],
    *,
    resolver: _TurnPathResolver | None = None,
) -> tuple[bool, bool]:
    """检查归档目录链是否存在符号链接；同时返回 snapshots 目录是否尚未落盘。"""
    if resolver is not None and anchor.parent in resolver._resolved_dirs:
        if resolver._resolved_dirs[anchor.parent] != anchor.parent:
            return True, False
    try:
        anchor_info = os.lstat(anchor)
    except FileNotFoundError:  # absent: archive root not yet created on disk has no symlinks and no snapshots dir
        if resolver is not None and anchor.parent in resolver._resolved_dirs:
            resolver._exists_by_resolved[os.fspath(anchor)] = False
        return False, True
    if stat.S_ISLNK(anchor_info.st_mode):
        return True, False
    if (
        resolver is not None
        and stat.S_ISDIR(anchor_info.st_mode)
        and anchor.parent in resolver._resolved_dirs
        and resolver._resolved_dirs[anchor.parent] == anchor.parent
    ):
        resolver._resolved_dirs[anchor] = anchor
        resolver._exists_by_resolved[os.fspath(anchor)] = True
    snapshots_absent = False
    cur = anchor
    for idx, part in enumerate(rel_parts):
        cur = cur / part
        try:
            info = os.lstat(cur)
        except FileNotFoundError:  # absent: missing descendant directory cannot contain a symlink
            if idx == 0:
                snapshots_absent = True
            return False, snapshots_absent
        if stat.S_ISLNK(info.st_mode):
            return True, False
    return False, snapshots_absent


# LLM: 快照只在 save 且有 owner home 时落盘；个人规范根下只存一条 JSON 行进 runtime.db（不写 .md 与 latest_* 副本，
#   md 在读取时现场渲染，latest 即按时间倒序第一行）；归档目录存在符号链接或非个人根维持原磁盘写入语义。
# 函数用途: 构造主上下文包；按需写入快照，并保留原有提示段与 JSON 字节。
def build_main_context_bundle(request: MainContextBundleRequest) -> MainContextBundleResult:
    resolver = _TurnPathResolver()
    if request.home_paths is not None:
        owner_home = getattr(request.home_paths, "owner_home_dir", None)  # absent: minimal fixtures omit owner_home_dir
        resolver.resolve_and_check(owner_home if owner_home else request.home_paths.root)
    if not request.save or request.home_paths is None:
        bundle = _bundle_payload(request, path_resolver=resolver)
        prompt_section = render_prompt_section(bundle, json_path="")
        bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
        prompt_section = render_prompt_section(bundle, json_path="")
        bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
        return MainContextBundleResult(prompt_section=prompt_section, bundle=bundle)

    archive = _memory_archive_root(request.home_paths)
    today = date.today().isoformat()
    has_symlink, snapshots_absent = _archive_chain_state(
        archive,
        ("snapshots", "context_bundles", today),
        resolver=resolver,
    )
    candidate_base = archive / "snapshots" / "context_bundles" / today
    stem = _bundle_stem(request)
    candidate_json = candidate_base / f"{stem}.json"
    candidate_md = candidate_base / f"{stem}.md"
    kept_ref = None if has_symlink else kept_files.active_ref(candidate_json)

    if kept_ref is not None:
        manifest, manifest_path, manifest_ref, manifest_raw = _prepare_kept_manifest(request, archive, snapshots_absent)
        bundle = _bundle_payload(request, path_resolver=resolver, archive_clean=snapshots_absent, manifest=manifest)
        explicit = bundle.get("tool_index_sources_complete") is True
        incoming_marks = bundle.get("tool_index_marks")
        zeros = json.dumps({key: [0, 0, 0] for key in incoming_marks}) if explicit else ""
        if incoming_marks is not None:
            bundle = _carried_tool_index_window(bundle, candidate_json, archive_clean=snapshots_absent)
        prompt_section = render_prompt_section(bundle, json_path=str(candidate_json))
        bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
        prompt_section = render_prompt_section(bundle, json_path=str(candidate_json))
        bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
        prompt_section = render_prompt_section(bundle, json_path=str(candidate_json))
        fields = {key: json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True)
                  for key, value in bundle.items()}
        prepared = _join_bundle_fields(fields)
        yesterday = date.fromisoformat(today) - timedelta(days=1)
        prior_key = f"{yesterday.isoformat()}/{candidate_json.name}"
        with kept_files.transaction(kept_ref.root, scope="user", durable=False) as conn:
            if manifest_ref is not None:
                _write_manifest_row(conn, manifest_path, manifest_ref, manifest_raw)
            patches = _current_bundle_fields(conn, kept_ref, prior_key, bundle, fields, incoming_marks, explicit, zeros)
            if patches:
                for key, raw in patches.items():
                    if raw is None:
                        fields.pop(key, None)
                    else:
                        fields[key] = raw
                prepared = _join_bundle_fields(fields)
            _write_prepared_row(conn, candidate_json, kept_ref, prepared)
        if patches:
            for key, raw in patches.items():
                if raw is None:
                    bundle.pop(key, None)
                else:
                    bundle[key] = json.loads(raw)
        return MainContextBundleResult(
            prompt_section=prompt_section,
            json_path=str(candidate_json),
            markdown_path=str(candidate_md),
            bundle=bundle,
        )

    bundle = _bundle_payload(request, path_resolver=resolver)
    prompt_section = render_prompt_section(bundle, json_path="")
    bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
    prompt_section = render_prompt_section(bundle, json_path="")
    bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
    directory_result = _prepare_snapshot_directory(request)
    json_path, markdown_path = _snapshot_paths(request, directory_result)
    if "tool_index_marks" in bundle:
        bundle = _carried_tool_index_window(bundle, json_path)
    prompt_section = render_prompt_section(bundle, json_path=str(json_path))
    bundle = finalize_context_bundle_contracts(bundle, prompt_section, path_resolver=resolver)
    prompt_section = render_prompt_section(bundle, json_path=str(json_path))
    _write_bundle_files(json_path, markdown_path, bundle, directory_result)
    return MainContextBundleResult(
        prompt_section=prompt_section,
        json_path=str(json_path),
        markdown_path=str(markdown_path),
        bundle=bundle,
    )


def _prepare_kept_manifest(request, archive, archive_clean):
    from ..contracts.tool_manifest_contract import tool_manifest_payload
    from ..tooling.models import ToolRuntimeSnapshot
    from .context_bundle_tool_manifest import (
        _assert_manifest_owner_boundary,
        _encoded_failure_fields,
        _manifest_summary,
        _store_manifest_text,
        manifest_content_text,
        tool_manifest_file_content,
    )

    snapshot = request.tool_runtime_snapshot
    if not isinstance(snapshot, ToolRuntimeSnapshot):
        snapshot = ToolRuntimeSnapshot(run_id=text_value(request.run_id), runtimes=(),
                                       available_tool_names=frozenset(), unavailable_tools=(),
                                       allowed_tools=None, owner_type=contracts._owner_type(request))
    payload = tool_manifest_payload(snapshot, include_failure_catalog=False)
    payload["tool_load_errors"] = [dict(item) for item in contracts._sequence(request.tool_runtime_errors) if isinstance(item, dict)]
    content = tool_manifest_file_content(payload)
    catalog = _encoded_failure_fields()
    # 与工具清单相同的规范字节；复用现有不变目录，不在持写事务时编码工具定义。
    encoded = [manifest_content_text(key).encode() + b":" +
               (catalog[key] if key in catalog else manifest_content_text(content[key]).encode())
               for key in sorted(content.keys() | catalog.keys())]
    raw = b"{" + b",".join(encoded) + b"}"
    summary = _manifest_summary(payload, None, [raw], save=False)
    archive = Path(os.path.abspath(archive))
    path = archive / "snapshots/tool_manifests" / (summary["manifest_sha256"] + ".json")
    _assert_manifest_owner_boundary(archive, path, str(path), archive_clean=archive_clean)
    ref = kept_files.active_ref(path)
    summary["manifest_ref"] = (str(path) if ref is not None else
                               _store_manifest_text(request.home_paths, summary["manifest_sha256"], [raw], archive_clean=archive_clean))
    return summary, path, ref, raw


def _write_manifest_row(conn, path, ref, raw):
    # 清单的键就是正文的摘要：键在、长度对，正文就是这一份。近一兆的正文不为比较再读一遍。
    if conn.execute(f"SELECT 1 FROM kept_files WHERE family=? AND key=? AND {ref.family.size_sql()}=?",
                    (ref.family.name, ref.key, len(raw))).fetchone() is None:
        kept_files.write(path, raw, durable=False)


def _write_prepared_row(conn, path, ref, raw):
    saved = conn.execute("SELECT body FROM kept_files WHERE family=? AND key=?",
                         (ref.family.name, ref.key)).fetchone()
    if saved is None or ref.family.plain(saved[0]) != raw:
        kept_files.write(path, raw, durable=False)


def _join_bundle_fields(fields):
    # 各顶层键来自固定的快照合同；值已分别编码。普通路径的缩进、键序、换行与整包 dumps 相同。
    text = "{\n" + ",\n".join(f'  "{key}": ' + fields[key].replace("\n", "\n  ")
                                 for key in sorted(fields)) + "\n}"
    return text.replace("\n", os.linesep).encode("utf-8")


def _current_bundle_fields(conn, ref, prior_key, bundle, fields, incoming_marks, explicit, zeros):
    # 只取这个 scope 可能同时更新的字段；现存的包坏了或属于别的 scope，照原来的做法用新包盖掉。
    saved = conn.execute(
        "SELECT key, mtime_ns, body FROM kept_files WHERE family=? AND key IN (?,?) ORDER BY key DESC",
        (ref.family.name, ref.key, prior_key if incoming_marks is not None else ref.key),
    ).fetchall()
    for key, mtime, body in saved:
        kind, scope, artifacts, marks, since, complete = conn.execute(
            """SELECT json_type(doc), doc -> '$.scope', doc -> '$.artifact_refs', doc -> '$.tool_index_marks',
                      doc -> '$.tool_index_since_ns', doc -> '$.tool_index_sources_complete'
               FROM (SELECT CASE WHEN json_valid(raw) THEN raw END AS doc FROM (SELECT CAST(? AS TEXT) AS raw))""",
            (ref.family.plain(body),),
        ).fetchone()
        if kind != "object" or scope is None or json.loads(scope) != bundle["scope"]:
            continue
        patch = {}
        if key == ref.key and artifacts is not None and json.loads(artifacts) != bundle["artifact_refs"]:
            # 收尾已经附上的引用优先；同一次请求新增加的引用仍按请求次序附后。
            merged = conn.execute(
                """WITH old(v) AS (SELECT value FROM json_each(?, '$.items')),
                        fresh(v) AS (SELECT value FROM json_each(?, '$.items')),
                        items(v) AS (SELECT v FROM old UNION ALL SELECT f.v FROM fresh f
                                     WHERE NOT EXISTS (SELECT 1 FROM old WHERE old.v->>'$.ref' IS f.v->>'$.ref'))
                   SELECT json_set(?, '$.items', json_group_array(json(v))) FROM items""",
                (artifacts, fields["artifact_refs"], artifacts),
            ).fetchone()[0]
            patch["artifact_refs"] = merged
        has_marks = marks is not None and isinstance(json.loads(marks), dict)
        if explicit:
            if has_marks:
                patch["tool_index_marks"] = conn.execute(
                    """WITH present(k,v) AS (SELECT key, ? -> fullkey FROM json_each(?)),
                            joined(k,v) AS (SELECT k,v FROM present UNION ALL SELECT n.key, n.value
                                            FROM json_each(?) n WHERE NOT EXISTS (SELECT 1 FROM present WHERE k=n.key))
                       SELECT json_group_object(k,json(v)) FROM joined""", (marks, marks, zeros)
                ).fetchone()[0]
            else:
                patch["tool_index_marks"] = zeros
            patch["tool_index_sources_complete"] = "true" if complete == "true" and has_marks else "false"
        elif incoming_marks is not None or key == ref.key and has_marks:
            patch["tool_index_marks"] = marks if has_marks else None
        if not explicit and key == ref.key and complete is not None:
            patch["tool_index_sources_complete"] = complete
        if incoming_marks is not None or key == ref.key and has_marks:
            valid_since = since is not None and type(json.loads(since)) is int
            patch["tool_index_since_ns"] = (since if valid_since else str(mtime)) if (has_marks or explicit) else None
        return {name: raw for name, raw in patch.items() if
                (name in bundle if raw is None else name not in bundle or json.loads(raw) != bundle[name])}
    return {}


# LLM: Compact 自动续跑按同一 stem 重写快照（跨零点则落到新日期目录）；同 scope 旧快照在时沿用其标记与起点，
#   明确来源保留首片标记并合入新来源；旧件不可读时保留来源并报告不完整，不静默展开历史目录。
# 函数用途: 让同一 scope 重建的上下文包继承最早一片的工具索引读取窗口。
def _carried_tool_index_window(
    bundle: dict[str, object],
    json_path: Path,
    *,
    archive_clean: bool = False,
) -> dict[str, object]:
    try:
        earlier = json_path.parent.with_name((date.fromisoformat(json_path.parent.name) - timedelta(days=1)).isoformat())
    except ValueError:
        earlier = json_path.parent
    from . import read_packed_turn_files
    from .kept_file_families import resolve_kept_path
    from .turn_file_pack import TurnFile

    priors = tuple(dict.fromkeys((json_path, earlier / json_path.name)))
    kept_hits: dict[Path, TurnFile] = {}
    missing_for_packed: list[Path] = []
    for prior in priors:
        prior_ref = resolve_kept_path(prior)
        if prior_ref is not None and kept_files.is_family_marked(prior_ref.root, prior_ref.family):
            hit = kept_files.read_with_stat(prior)
            if hit is not None:
                kept_hits[prior] = TurnFile(prior, hit[0], hit[1].st_mtime_ns, 0o600, False)
                continue
            if archive_clean:
                continue
        if not prior.exists():
            missing_for_packed.append(prior)
    try:
        packed = read_packed_turn_files(missing_for_packed) if missing_for_packed else {}
    except OSError:
        packed = {}
    for prior in priors:
        kept_hit = kept_hits.get(prior)
        loose = kept_hit is None and not archive_clean and prior not in missing_for_packed
        if kept_hit is None and not loose and prior not in packed:
            continue
        source = kept_hit if kept_hit is not None else (prior if loose else packed[prior])
        old = read_json_object_report(source, context="context_bundle.prior_window").payload or {}
        if old and old.get("scope") != bundle.get("scope"):
            continue
        marks, since = old.get("tool_index_marks"), old.get("tool_index_since_ns")
        try:
            if type(since) is not int:
                if kept_hit is not None:
                    since = kept_hit.mtime_ns
                elif loose:
                    since = prior.stat().st_mtime_ns
                else:
                    since = packed[prior].mtime_ns
        except OSError:
            marks = None
        rest = {key: value for key, value in bundle.items() if key not in ("tool_index_marks", "tool_index_since_ns")}
        if bundle.get("tool_index_sources_complete") is True:
            inherited = {key: [0, 0, 0] for key in bundle["tool_index_marks"]}
            inherited.update(marks if isinstance(marks, dict) else {})
            rest["tool_index_marks"] = inherited
            rest["tool_index_sources_complete"] = old.get("tool_index_sources_complete") is True and isinstance(marks, dict)
            if type(since) is int:
                rest["tool_index_since_ns"] = since
            return rest
        return {**rest, "tool_index_marks": marks, "tool_index_since_ns": since} if isinstance(marks, dict) else rest
    return bundle


def _kept_day_latest_bundle_path(json_path: Path) -> Path | None:
    from .kept_file_families import resolve_kept_path

    if json_path.name != "latest_context_bundle.json":
        return None
    ref = resolve_kept_path(json_path)
    if ref is None or not kept_files.is_family_marked(ref.root, ref.family):
        return None
    day_prefix = json_path.parent.name + "/"
    upper = day_prefix[:-1] + chr(ord("/") + 1)
    with kept_files._borrow_read_connection(ref.root, "user") as conn:
        row = conn.execute(
            """SELECT key FROM kept_files
                WHERE family = 'user_context_bundle'
                  AND key >= ? AND key < ?
                  AND key LIKE '%.json'
             ORDER BY mtime_ns DESC,
                      revision DESC,
                      (substr(key, instr(key, '/') + 1) != 'latest_context_bundle.json') DESC,
                      key DESC
                LIMIT 1""",
            (day_prefix, upper),
        ).fetchone()
    if row is None:
        return None
    return json_path.parent.parent / str(row[0])


def latest_main_context_bundle_path(home_paths: Any | None) -> str:
    if home_paths is None:
        return ""
    from .kept_file_families import resolve_kept_path

    base = _memory_archive_root(home_paths) / "snapshots" / "context_bundles"
    probe_ref = resolve_kept_path(base / "2000-01-01" / "probe.json")
    if probe_ref is not None and kept_files.is_family_marked(probe_ref.root, probe_ref.family):
        with kept_files._borrow_read_connection(probe_ref.root, "user") as conn:
            row = conn.execute(
                """SELECT key FROM kept_files
                    WHERE family = 'user_context_bundle'
                      AND key LIKE '%.json'
                 ORDER BY mtime_ns DESC,
                          revision DESC,
                          substr(key, 1, instr(key, '/') - 1) DESC,
                          (substr(key, instr(key, '/') + 1) != 'latest_context_bundle.json') DESC,
                          substr(key, instr(key, '/') + 1) DESC
                    LIMIT 1"""
            ).fetchone()
        if row is not None:
            return str(base / str(row[0]))
    if not base.exists():
        return ""
    candidates = _latest_bundle_candidates(base)
    return str(candidates[0]) if candidates else ""


def read_context_bundle_markdown(path: str | Path) -> str:
    """现场生成或读取上下文包 Markdown：只存 JSON 一行，有人查看时当场渲染。"""
    target = Path(path)
    json_path = target.with_suffix(".json") if target.suffix == ".md" else target
    resolved_latest = _kept_day_latest_bundle_path(json_path)
    if resolved_latest is not None:
        json_path = resolved_latest
    elif target.suffix == ".md" and target.is_file():
        return target.read_text(encoding="utf-8")
    from .turn_file_pack import TurnFileSource

    raw = TurnFileSource(json_path).read_bytes()
    bundle = json.loads(raw.decode("utf-8"))
    if not isinstance(bundle, dict):
        raise ValueError(f"context bundle JSON root must be an object: {json_path}")
    return render_markdown_bundle(bundle, json_path=str(json_path))


def _bundle_payload(
    request: MainContextBundleRequest,
    *,
    path_resolver: _TurnPathResolver | None = None,
    archive_clean: bool = False,
    manifest: dict | None = None,
) -> dict[str, object]:
    home_paths = request.home_paths
    resolver = path_resolver if path_resolver is not None else _TurnPathResolver()
    created_at = request.created_at or _now_iso()
    payload = {
        "schema": "main_context_bundle.v1",
        "version": 1,
        "created_at": created_at,
        "identity": _identity_payload(request),
        "scope": _scope_payload(request),
        "workspace_refs": _workspace_refs(request, home_paths, resolver),
        "task": _task_payload(request),
        "memory_refs": _memory_refs(request, home_paths, resolver),
        "recovery_refs": _recovery_refs(request, home_paths, resolver),
        "tooling": _tooling_payload(request),
        "next_action": {
            "expected": "build_prompt_and_run_tool_loop",
            "explanation": "Use refs first, read bodies only when needed.",
        },
    }
    if manifest is None:
        payload.update(main_context_contract_sections(request, home_paths, path_resolver=resolver, archive_clean=archive_clean))
    else:
        payload.update({
            "schema_policy": contracts._schema_policy(), "owner_model": contracts._owner_model(request, home_paths, path_resolver=resolver),
            "run_scope": contracts._run_scope(request, path_resolver=resolver), "tool_manifest": manifest,
            "artifact_refs": contracts._artifact_refs(request), "acceptance_contract": contracts._acceptance_contract(request),
            "prompt_budget": contracts._prompt_budget(0),
        })
    if request.tool_index_sources is not None:
        paths = tuple(tool_output_root(source.root) / "index.jsonl" for source in request.tool_index_sources)
        payload["tool_index_marks"] = tool_output_index_marks(request.root, index_paths=paths)
        payload["tool_index_sources_complete"] = True
    elif request.tool_index_marks is not None:
        payload["tool_index_marks"] = dict(request.tool_index_marks)
    return payload


def _identity_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "owner_type": request.owner_type or "main_agent",
        "owner_id": request.owner_id or "root",
        "root_run_id": request.root_run_id or request.run_id,
        "parent_run_id": request.parent_run_id,
        "source": request.source or "run",
    }


def _scope_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "request_id": request.request_id,
        "run_id": request.run_id,
        "task_id": request.task_id,
        "context_scope": request.context_scope or "default",
    }


def _workspace_refs(
    request: MainContextBundleRequest,
    home_paths: Any | None,
    resolver: _TurnPathResolver | None = None,
) -> dict[str, object]:
    root = resolver.resolve_str(request.root) if resolver is not None else str(Path(request.root).resolve())
    if home_paths is None:
        return {"primary_workspace_root": root}
    my_home = resolver.resolve_str(home_paths.root) if resolver is not None else str(Path(home_paths.root).resolve())
    raw_owner_id = getattr(home_paths, "owner_id", "")  # absent: minimal home_paths fixtures may omit owner_id
    return {
        "primary_workspace_root": root,
        "my_agent_home": my_home,
        "owner_id": str(raw_owner_id or ""),
        "owner_home": _resolved_home_attr(home_paths, "owner_home_dir", resolver),
        "owner_tasks_root": _resolved_home_attr(home_paths, "owner_tasks_dir", resolver),
        "owner_memory_root": _resolved_home_attr(home_paths, "owner_memory_dir", resolver),
        "owner_artifacts_root": _resolved_home_attr(home_paths, "owner_artifacts_dir", resolver),
    }


def _task_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "user_prompt_preview": _preview(request.user_prompt, max_chars=240),
        "attributes": dict(request.task_attributes or {}),
    }


# LLM: 只放记忆相关的引用、计数与来源清单，不含记忆正文；recalled_refs/recall_findings 只写上下文包文件，
#   提示段只渲染 related_memory_count，新增字段不改变模型可见字节。
# 函数用途: 生成上下文包的 memory_refs 段，供恢复与真实验收核对本轮注入了哪些记忆、来自哪条召回路径。
def _memory_refs(
    request: MainContextBundleRequest,
    home_paths: Any | None,
    resolver: _TurnPathResolver | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "related_memory_count": int(request.memory_count),
        "routed_required_read_paths": list(request.routed_required_read_paths),
        "routed_candidate_paths": list(request.routed_candidate_paths),
        "recalled_refs": [dict(item) for item in request.recalled_refs],
        "recall_findings": list(request.recall_findings),
    }
    if home_paths is not None:
        payload.update(
            {
                "owner_daily_memory_root": _resolved_home_attr(home_paths, "owner_memory_daily_dir", resolver),
                "owner_key_memory_path": _resolved_home_attr(home_paths, "owner_memory_md", resolver),
                "owner_lessons_root": _resolved_home_attr(home_paths, "owner_memory_lessons_dir", resolver),
                "owner_indexes_root": _resolved_home_attr(home_paths, "owner_memory_indexes_dir", resolver),
            }
        )
    return payload


def _resolved_home_attr(
    home_paths: Any,
    attr: str,
    resolver: _TurnPathResolver | None = None,
) -> str:
    raw = getattr(home_paths, attr, None)  # absent: MyAgentHomePaths and minimal fixtures omit optional legacy fields
    if not raw:
        return ""
    if resolver is not None:
        return resolver.resolve_str(raw)
    return str(Path(raw).resolve())


def _recovery_refs(
    request: MainContextBundleRequest,
    home_paths: Any | None,
    resolver: _TurnPathResolver | None = None,
) -> dict[str, object]:
    payload: dict[str, object] = {
        "resume_context_injected": bool(request.resume_context_injected),
    }
    if home_paths is not None:
        archive = _memory_archive_root(home_paths)
        if resolver is not None:
            archive_resolved, archive_exists = resolver.resolve_and_check(archive)
            if not archive_exists:
                archive_base = Path(archive_resolved)
                compact_root = os.fspath(archive_base / "compact_applies")
                resolver._exists_by_resolved[compact_root] = False
                payload.update(
                    {
                        "compact_applies_root": compact_root,
                        "snapshots_root": os.fspath(archive_base / "snapshots"),
                        "tokens_root": os.fspath(archive_base / "tokens"),
                    }
                )
                return payload
            payload.update(
                {
                    "compact_applies_root": resolver.resolve_str(archive / "compact_applies"),
                    "snapshots_root": resolver.resolve_str(archive / "snapshots"),
                    "tokens_root": resolver.resolve_str(archive / "tokens"),
                }
            )
            return payload
        payload.update(
            {
                "compact_applies_root": str((archive / "compact_applies").resolve()),
                "snapshots_root": str((archive / "snapshots").resolve()),
                "tokens_root": str((archive / "tokens").resolve()),
            }
        )
    return payload


def _tooling_payload(request: MainContextBundleRequest) -> dict[str, object]:
    return {
        "runtime_injection_count_before_bundle": int(request.runtime_injection_count),
        "tool_gateway": "default_tool_registry",
    }


# LLM: 目录链准备与符号链接警告只做一次；警告只记账，不让可选快照拖垮回合。
# 函数用途: 准备当天快照目录并记录符号链接警告，返回供单次写入复用的目录结果。
def _prepare_snapshot_directory(request: MainContextBundleRequest) -> PrivateDirectoryChainResult:
    archive = _memory_archive_root(request.home_paths)
    base = archive / "snapshots" / "context_bundles" / date.today().isoformat()
    directory_result = ensure_private_directory_chain(archive, base)
    if directory_result.warning:
        warning = directory_result.warning
        _LOGGER.warning(
            "context bundle snapshot directory permissions skipped reason_code=%s path=%s",
            warning["reason_code"],
            warning["path"],
            extra={
                "reason_code": warning["reason_code"],
                "severity": warning["severity"],
                "path": warning["path"],
                "structured_warning": warning,
            },
        )
    return directory_result


# LLM: 路径在写之前就能确定（stem 只依赖请求标识）；先算好路径，才能一次渲染定稿、每文件只写一遍。
# 函数用途: 由目录准备结果与请求标识计算本回合 JSON/Markdown 快照的最终路径。
def _snapshot_paths(
    request: MainContextBundleRequest,
    directory_result: PrivateDirectoryChainResult,
) -> tuple[Path, Path]:
    base = directory_result.directory
    stem = _bundle_stem(request)
    return base / f"{stem}.json", base / f"{stem}.md"


# LLM: 快照的最终字节只由定稿后的 bundle 决定；json/md 与两个 latest 副本都用内存文本各写一遍，不读回、不重写。
#   同一 stem 重建出逐字节相同的快照时（磁盘已是同内容的私有文件）跳过替换与刷盘，磁盘内容不变即崩溃语义不变。
# 函数用途: 把定稿后的快照 JSON/Markdown 与 latest 副本各写一遍（私有原子写，内容未变则跳过）。
def _write_bundle_files(
    json_path: Path,
    markdown_path: Path,
    bundle: dict[str, object],
    directory_result: PrivateDirectoryChainResult,
) -> None:
    json_text = json.dumps(bundle, ensure_ascii=False, indent=2, sort_keys=True)
    markdown_text = render_markdown_bundle(bundle, json_path=str(json_path))
    target_json = json_path
    target_md = markdown_path
    if directory_result.warning:
        real_dir = Path(os.path.realpath(directory_result.directory))
        target_json = real_dir / json_path.name
        target_md = real_dir / markdown_path.name
    write_private_text_file_if_changed(target_json, json_text, ensure_parent_private=False)
    write_private_text_file_if_changed(target_md, markdown_text, ensure_parent_private=False)
    _write_latest_copies(directory_result, json_text, markdown_text)


# LLM: latest 副本直接写内存文本，不把刚写的文件读回来；准备结果显式携带归档根，不遍历或 chmod 目录链。
# 函数用途: 用同一份内存文本刷新两个 latest 文件，只做私有原子写（内容未变则跳过）。
def _write_latest_copies(
    directory_result: PrivateDirectoryChainResult,
    json_text: str,
    markdown_text: str,
) -> None:
    if directory_result.warning:
        base_dir = Path(os.path.realpath(directory_result.directory))
    else:
        relative_base = directory_result.directory.relative_to(directory_result.root)
        base_dir = directory_result.root / relative_base
    latest_json = base_dir / "latest_context_bundle.json"
    latest_markdown = base_dir / "latest_context_bundle.md"
    write_private_text_file_if_changed(latest_json, json_text, ensure_parent_private=False)
    write_private_text_file_if_changed(latest_markdown, markdown_text, ensure_parent_private=False)


def _memory_archive_root(home_paths: Any) -> Path:
    owner_home = getattr(home_paths, "owner_home_dir", None)
    if owner_home:
        return Path(owner_home) / "memory_archive"
    return Path(home_paths.memory_archive_dir)


# LLM: 最新选择仍只读取当前owner快照；整数mtime保留文件系统精度，同目录同时间片优先已发布latest副本，不回退其它owner。
# 函数用途: 稳定排列归档与最新副本；旧日副本不能因名称优先级越过同时间片的新目录归档。
def _latest_bundle_candidates(base: Path) -> list[Path]:
    latest = [path for path in base.glob("*/latest_context_bundle.json") if path.is_file()]
    regular = [
        path
        for path in base.glob("*/*.json")
        if path.is_file() and not path.name.startswith("latest_context_bundle")
    ]
    return sorted(
        [*latest, *regular],
        key=lambda item: (
            _safe_mtime(item), str(item.parent), item.name == "latest_context_bundle.json", item.name,
        ),
        reverse=True,
    )


def _bundle_stem(request: MainContextBundleRequest) -> str:
    raw = request.request_id or request.run_id or request.task_id or f"context-{time_module.time_ns()}"
    return safe_task_slug(raw, max_chars=120)


def _preview(value: object, *, max_chars: int) -> str:
    text = " ".join(str(value or "").split())
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars].rstrip()}..."


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# LLM: 不把纳秒先转浮点秒，避免相邻快照被舍入成同一代；IO失败仍沿原排序最低值，不伪造文件存在。
# 函数用途: 只读快照修改时间，保留整数精度且不改变CLI读取错误合同。
def _safe_mtime(path: Path) -> int:
    try:
        return path.stat().st_mtime_ns
    except OSError:
        return 0


__all__ = [
    "MainContextBundleRequest",
    "MainContextBundleResult",
    "build_main_context_bundle",
    "latest_main_context_bundle_path",
    "read_context_bundle_markdown",
]
