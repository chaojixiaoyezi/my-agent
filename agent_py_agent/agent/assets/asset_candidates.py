# LLM: 候选只来自 S3 的结构化指纹统计（路径 + 内容 sha），绝不调用模型、不改监控提示词与运行路径；自动登记只写资产库、
#   监控 uses 与描述（R2），不改变任何运行行为，切换监控到工作流留给 S6 影子运行。候选与修复任务放在本 owner 既有
#   data/asset_run_summary.sqlite3 的新表里，经 usage_connection 沿 RunSummaryIndex 短连接与原锁写入，不新建库文件、
#   不新增锁；旧版本只认 summary_runs/summary_assets，忽略这些表（回滚安全）。慢操作（读文件、写资产库、写调度库）都在
#   候选库连接之外做，状态变更用 "WHERE status=原值" 的 CAS，多入口并发时只有一个生效。
# 模块用途: 监控重复操作的固化候选（E2：检测、自动登记、列出/批准/拒绝、按路径主动固化）与资产修复任务（E3）。
from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import posixpath
import re
import sqlite3
import stat
import time
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path

from .asset_description import (
    DESCRIPTION_KEY,
    DESCRIPTION_MAX_SIZE,
    apply_description,
    description_view,
)
from .script_effects import SCRIPT_EFFECTS_KEY, validate_effects_declaration

_LOGGER = logging.getLogger(__name__)
_DDL = """
CREATE TABLE IF NOT EXISTS asset_candidates(candidate_id TEXT PRIMARY KEY, kind TEXT NOT NULL, job_id TEXT NOT NULL,
    fingerprint TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    payload TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS asset_candidates_identity ON asset_candidates(kind, job_id, fingerprint);
CREATE INDEX IF NOT EXISTS asset_candidates_time ON asset_candidates(created_at, candidate_id);
CREATE INDEX IF NOT EXISTS asset_candidates_fingerprint ON asset_candidates(kind, fingerprint, status);
CREATE TABLE IF NOT EXISTS asset_candidate_state(key TEXT PRIMARY KEY, payload TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS asset_repairs(repair_id TEXT PRIMARY KEY, kind TEXT NOT NULL, asset_id TEXT NOT NULL,
    version TEXT NOT NULL, status TEXT NOT NULL, created_at REAL NOT NULL, updated_at REAL NOT NULL,
    payload TEXT NOT NULL);
CREATE UNIQUE INDEX IF NOT EXISTS asset_repairs_identity ON asset_repairs(kind, asset_id, version);
CREATE INDEX IF NOT EXISTS asset_repairs_status_time ON asset_repairs(status, created_at);
"""
_STATUSES = frozenset({'pending', 'auto_promoted', 'promoted', 'rejected'})
_KINDS = frozenset({'script', 'skill', 'workflow'})
_PROMOTED = frozenset({'auto_promoted', 'promoted'})
_REWIRE_STATUSES = frozenset({'shadowing', 'diverged', 'switched', 'stopped', 'rolled_back'})
_SCRIPT_INTERPRETERS = {'.py': ('python3', 'main.py'), '.sh': ('bash', 'main.sh'), '.bash': ('bash', 'main.sh')}
_DOC_SUFFIXES = ('.md', '.txt')
_SECRET_PATH = re.compile(r"(?i)(secret|credential|password|passwd|token|\.env\b|private[_-]?key|id_rsa|\.pem\b)")
_USES_LINE_PREFIX = '【自动固化的资产】'
_KIND_LABELS = {'script': '固定脚本', 'skill': 'skill', 'workflow': '工作流'}
_REPAIR_WAKE_REASON = 'asset_repair_required'
_FIXED_COMMAND_KINDS = frozenset({'script', 'template'})
# 查看类小工具（模型每轮顺手跑的 ls/cat/git status 之类）不算监控的固定步骤。
_INSPECTION_PROGRAMS = frozenset({
    'ls', 'cat', 'head', 'tail', 'wc', 'date', 'pwd', 'echo', 'printf', 'find', 'grep', 'egrep', 'rg', 'sed', 'awk',
    'jq', 'yq', 'sort', 'uniq', 'cut', 'tr', 'stat', 'du', 'df', 'ps', 'which', 'whoami', 'env', 'true', 'false',
    'sleep', 'test', 'git', 'diff', 'file', 'basename', 'dirname', 'realpath', 'readlink', 'tree', 'less', 'more',
    'nl', 'shell'})


# LLM: 结构化错误：code 供 API/工具映射，str(err) 以 code 加冒号开头，与 AssetDescriptionError 同一口径。
# 类用途: 候选与修复服务的可预期失败（不存在、已定案、来源不可用等）。
class AssetCandidateError(ValueError):
    # LLM: 只保存码、消息与小字典细节，不携带正文或路径以外的敏感值。
    # 函数用途: 构造带错误码的候选异常。
    def __init__(self, code: str, message: str = '', *, detail: dict | None = None) -> None:
        self.code = code
        self.detail = dict(detail or {})
        super().__init__(f'{code}: {message}' if message else code)


# LLM: 接受 MyAgentHomePaths 或 owner 根路径；路径入口沿 usage_store 的纯解析，不建目录。
# 函数用途: 把调用方给的 owner 统一成带调度与工作区路径的 home 对象。
def _home(owner_home):
    from .usage_store import _owner_home_paths

    return _owner_home_paths(owner_home)


# LLM: 只拼本 owner 根，返回绝对路径；不创建任何文件。
# 函数用途: 取 owner 根目录。
def _root(owner_home) -> Path:
    return Path(getattr(owner_home, 'owner_home_dir', owner_home)).absolute()


# LLM: 写连接复用 S3 的 usage_connection（RunSummaryIndex 短连接 + 原 locked_json_path）；本模块的表只在缺失时补建，
#   user_version 不动。调用方只在连接内做纯 SQL，不读文件、不写其它库，缩短原锁持有时间。
# 函数用途: 打开候选库的一个完整写事务（退出提交、异常回滚）。
@contextmanager
def _writer(owner_home):
    from .usage_store import usage_connection

    with usage_connection(_root(owner_home)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='asset_repairs_status_time'").fetchone() is None:
            conn.executescript(_DDL)
        yield conn


# LLM: 只读打开（mode=ro），不取原锁、不建库建表；库或指定表缺失时给出 None（table=None 只要求库存在），
#   读路径因此不会为空 owner 建库。
# 函数用途: 取得本 owner 摘要库的只读连接。
@contextmanager
def _reader(owner_home, table='asset_candidates'):
    from ..io.sqlite_pool import open_budgeted_sqlite
    from .usage_store import usage_db_path

    path = usage_db_path(_root(owner_home))
    try:
        info = path.lstat()
    except FileNotFoundError:
        yield None
        return
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        yield None
        return
    with closing(open_budgeted_sqlite(path, path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
        try:
            ready = table is None or conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
        except sqlite3.Error:
            ready = None
        yield conn if ready else None


# LLM: 时间统一为带本机时区的 ISO 8601，0 或缺失返回空串。
# 函数用途: 把时间戳格式化成接口时间串。
def _iso(value) -> str:
    return datetime.fromtimestamp(float(value)).astimezone().isoformat() if value else ''


# LLM: 种类、来源监控与指纹三元组决定唯一候选；同一指纹在不同监控是不同候选（各自声明 uses）。
# 函数用途: 生成稳定的候选编号。
def candidate_id_of(kind: str, job_id: str, fingerprint: str) -> str:
    return 'cand_' + hashlib.sha256(f'{kind}\0{job_id}\0{fingerprint}'.encode()).hexdigest()[:32]


# LLM: 每个 (资产, 版本) 只有一个修复任务；同一版本反复失败只更新计数与最近一次上下文。
# 函数用途: 生成稳定的修复任务编号。
def repair_id_of(kind: str, asset_id: str, version: str) -> str:
    return 'repair_' + hashlib.sha256(f'{kind}\0{asset_id}\0{version}'.encode()).hexdigest()[:32]


# LLM: actor 可以是显示名字符串或 {kind, display}；kind 只认 user/agent，缺省按 agent（agent 代用户执行）。
# 函数用途: 规范调用方身份，供描述历史与候选记录使用。
def _actor(actor) -> tuple[str, str]:
    if type(actor) is dict:
        kind = actor.get('kind') if actor.get('kind') in ('user', 'agent') else 'agent'
        return kind, str(actor.get('display') or '')[:64]
    return 'agent', str(actor or '')[:64]


# LLM: 读当前 capability 配置（读不到用默认）；窗口 1–90 天、最少轮次 ≥2，非法值回落默认，不因配置坏掉而停维护。
# 函数用途: 返回 (窗口天数, 最少轮次, 刷新间隔秒数)。
def promotion_settings(agent=None) -> tuple[int, int, object]:
    from ..capability.runtime_config_reload import CapabilityConfig, capability_config_for_agent

    default = CapabilityConfig()
    config = default
    if agent is not None:
        try:
            config = capability_config_for_agent(agent)
        except Exception:  # noqa: BLE001 - 配置读不到时沿默认值，不影响所在维护入口。
            _LOGGER.debug('ASSET_CANDIDATE_CONFIG_UNAVAILABLE', exc_info=True)
    window = getattr(config, 'asset_promotion_window_days', default.asset_promotion_window_days)
    rounds = getattr(config, 'asset_promotion_min_rounds', default.asset_promotion_min_rounds)
    window = window if type(window) is int and 1 <= window <= 90 else default.asset_promotion_window_days
    rounds = rounds if type(rounds) is int and rounds >= 2 else default.asset_promotion_min_rounds
    return window, rounds, getattr(config, 'asset_usage_refresh_seconds', default.asset_usage_refresh_seconds)


# LLM: 状态表只放小 JSON；读失败按默认值。
# 函数用途: 在已打开的候选库连接里读一个状态值。
def _state(conn, key, default):
    row = conn.execute('SELECT payload FROM asset_candidate_state WHERE key=?', (key,)).fetchone()
    try:
        return json.loads(row[0]) if row else default
    except ValueError:
        return default


# LLM: 覆盖写一个状态值，和同一事务一起提交。
# 函数用途: 在已打开的候选库连接里写一个状态值。
def _save_state(conn, key, value) -> None:
    conn.execute('INSERT INTO asset_candidate_state VALUES(?,?) ON CONFLICT(key) DO UPDATE SET payload=excluded.payload',
                 (key, json.dumps(value, ensure_ascii=False, allow_nan=False)))


# LLM: 只读快照里取未删除监控；调度库不存在或读失败按"没有监控"处理，维护不因此失败。
# 函数用途: 列出本 owner 的监控（按 job_id 排序）。
def _monitors(owner_home) -> list[dict]:
    from ..scheduler.monitor_state import _resolve_repository
    from ..scheduler.repository import SchedulerNotFoundError

    try:
        jobs, _errors = _resolve_repository(_root(owner_home)).list_jobs()
    except (SchedulerNotFoundError, OSError, ValueError):
        return []
    return sorted((job for job in jobs if job.get('status') != 'deleted'), key=lambda job: str(job.get('job_id')))


# LLM: 结果按 S3 合同（按轮次数降序）截断；只要内容 sha 可读的脚本与 .md/.txt 文档读取，模板与 heredoc 永不成为候选。
#   已匹配登记脚本（asset_id 非空）的指纹不再成为脚本候选，但仍参与工作流序列（步骤可直接引用该脚本）。
# 函数用途: 找出一个监控在窗口内达到门槛的脚本、skill 与工作流候选。
def _detect_monitor(owner_home, job_id, *, window_days, min_rounds, now, max_rounds, max_sequences,
                    fixed=None) -> list[tuple]:
    from .asset_usage import fingerprint_rounds

    found, frequent = [], {}
    for row in fingerprint_rounds(owner_home, job_id, window_days=window_days, now=now):
        if row['rounds'] < min_rounds:
            break
        if fixed is not None and row['kind'] in _FIXED_COMMAND_KINDS and (
                row['kind'] == 'script' or row['label'].split(' ')[0] not in _INSPECTION_PROGRAMS):
            fixed.append(row)
        if not row['path'] or not row['content_sha256']:
            continue
        if row['kind'] == 'script':
            frequent[row['fingerprint']] = row
            if not row['asset_id']:
                found.append(('script', row['fingerprint'], _evidence(row, window_days)))
        elif row['kind'] == 'doc_read' and row['path'].lower().endswith(_DOC_SUFFIXES):
            found.append(('skill', row['fingerprint'], _evidence(row, window_days)))
    if len(frequent) >= 3:
        found.extend(_sequence_candidates(owner_home, job_id, frequent, window_days=window_days, min_rounds=min_rounds,
                                          now=now, max_rounds=max_rounds, max_sequences=max_sequences))
    return found


# LLM: 证据只含哈希、规范化路径、计数与样例 run 编号，不含正文。
# 函数用途: 把一行指纹统计转成候选证据。
def _evidence(row, window_days) -> dict:
    return {'fingerprint': 'sha256:' + row['fingerprint'], 'path': row['path'], 'content_sha256': row['content_sha256'],
            'rounds': row['rounds'], 'occurrences': row['occurrences'], 'window_days': window_days,
            'sample_run_ids': list(row['sample_run_ids'])[:5], 'first_seen': row['first_seen'] or '',
            'last_seen': row['last_seen'] or '', 'asset_id': row['asset_id'] or ''}


# LLM: 只读最近 max_rounds 个已抽到调用的轮次（S3 usage_rounds 的 job+时间索引），每轮用 round_invocations 取有序调用；
#   序列只由高频脚本指纹按首次出现顺序组成（同轮重试不重复计），长度 ≥3 且在 ≥min_rounds 轮里完全相同才算候选，
#   每个监控默认只取轮次最多的 1 个（一个监控通常只有一套固定流程，避免近似重复的草稿）。
# 函数用途: 找出一个监控反复执行的同一脚本序列。
def _sequence_candidates(owner_home, job_id, frequent, *, window_days, min_rounds, now, max_rounds, max_sequences):
    from .asset_usage import round_invocations

    since = now - window_days * 86400.0
    with _reader(owner_home, 'usage_rounds') as conn:
        run_ids = [] if conn is None else [row[0] for row in conn.execute(
            "SELECT run_id FROM usage_rounds WHERE job_id=? AND ended_at>=? AND ended_at<=? AND coverage='complete' "
            "ORDER BY ended_at DESC LIMIT ?", (job_id, since, now, int(max_rounds)))]
    counts: dict[tuple, list[str]] = {}
    for run_id in run_ids:
        sequence = []
        for call in round_invocations(owner_home, run_id):
            if call['kind'] == 'script' and call['fingerprint'] in frequent and call['fingerprint'] not in sequence:
                sequence.append(call['fingerprint'])
        if len(sequence) >= 3:
            counts.setdefault(tuple(sequence), []).append(run_id)
    ranked = sorted(((key, runs) for key, runs in counts.items() if len(runs) >= min_rounds),
                    key=lambda item: (-len(item[1]), item[0]))[:max_sequences]
    result = []
    for key, runs in ranked:
        fingerprint = hashlib.sha256('\0'.join(('workflow', *key)).encode()).hexdigest()
        steps = [{'fingerprint': 'sha256:' + value, 'path': frequent[value]['path'],
                  'content_sha256': frequent[value]['content_sha256'], 'asset_id': frequent[value]['asset_id'] or ''}
                 for value in key]
        result.append(('workflow', fingerprint, {'fingerprint': 'sha256:' + fingerprint, 'path': '', 'sequence': steps,
                                                 'rounds': len(runs), 'occurrences': len(runs), 'window_days': window_days,
                                                 'sample_run_ids': runs[:5]}))
    return result


# LLM: 文件名主干转成安全资产 ID（非法字符换下划线、限长）；空主干给出种类前缀。
# 函数用途: 由源路径给出建议的资产 ID。
def _suggested_id(path: str, kind: str) -> str:
    stem = posixpath.splitext(posixpath.basename(path or ''))[0]
    value = re.sub(r'[^A-Za-z0-9_.-]', '_', stem).strip('._-')[:64]
    if kind == 'skill':
        value = value.lower()
    return value if value and value[0].isalnum() else f'{kind}_' + (value or 'asset')


# LLM: 名字只取文件名（脚本/文档）或"监控名 固定流程"（工作流），不读正文。
# 函数用途: 给候选建议一个展示名。
def _suggested_name(kind: str, evidence: dict, job: dict | None) -> str:
    if kind == 'workflow':
        return f"{str((job or {}).get('name') or '监控')[:60]} 固定流程"
    return posixpath.basename(evidence.get('path') or '') or kind


# LLM: 检测阶段只用路径与序列结构生成确定性描述草稿（W1 兜底模板），不读文件正文、不调用模型；登记时再按正文重写。
# 函数用途: 生成候选的建议名字与描述草稿。
def _proposal(kind: str, evidence: dict, job: dict | None) -> dict:
    from .description_generator import deterministic_description

    name = _suggested_name(kind, evidence, job)
    if kind == 'workflow':
        snapshot = {'name': name, 'steps': [
            {'step_id': f'step{index}', 'name': posixpath.basename(step['path']), 'mode': 'deterministic_script',
             'script_id': step.get('asset_id') or _suggested_id(step['path'], 'script')}
            for index, step in enumerate(evidence.get('sequence') or (), 1)]}
    elif kind == 'script':
        snapshot = {'name': name, 'path': evidence.get('path'), 'interpreter': _interpreter(evidence.get('path'))[0]}
    else:
        snapshot = {'name': name, 'frontmatter_description': f"按 {evidence.get('path')} 的口径执行。"}
    return {'name': name, 'asset_id': _suggested_id(evidence.get('path') or name, kind) if kind != 'workflow'
            else 'flow_' + str(evidence.get('fingerprint', ''))[7:19], 'description': deterministic_description(kind, snapshot)}


# LLM: 只按后缀映射到固定脚本支持的解释器（python3/bash）；其它后缀返回空，登记时报 SCRIPT_INTERPRETER_UNSUPPORTED。
# 函数用途: 返回 (解释器, 入口文件名)。
def _interpreter(path) -> tuple[str, str]:
    return _SCRIPT_INTERPRETERS.get(posixpath.splitext(str(path or ''))[1].lower(), ('', ''))


# LLM: 读一次本 owner 全部候选的身份与状态（表按 owner 有界：只有达到门槛的指纹才会入表）。
# 函数用途: 返回 ({(kind, job_id, fingerprint): (candidate_id, status)}, {被拒绝的 (kind, fingerprint)})。
def _known(owner_home) -> tuple[dict, set]:
    with _reader(owner_home) as conn:
        rows = [] if conn is None else conn.execute(
            'SELECT kind,job_id,fingerprint,candidate_id,status FROM asset_candidates').fetchall()
    known = {(kind, job_id, fingerprint): (candidate_id, status) for kind, job_id, fingerprint, candidate_id, status in rows}
    rejected = {(kind, fingerprint) for kind, _job, fingerprint, _id, status in rows if status == 'rejected'}
    return known, rejected


# LLM: 新候选 INSERT OR IGNORE（并发检测只留一行）；已有 pending 候选只刷新证据与时间，已定案的不动。
#   拒绝过的 (种类, 指纹) 在任何监控下都不再提议。
# 函数用途: 把一次检测的结果写入候选表，返回 (新增数, 刷新数)。
def _upsert(owner_home, detected, jobs_by_id, *, now) -> tuple[int, int]:
    known, rejected = _known(owner_home)
    inserts, refreshes = [], []
    for job_id, kind, fingerprint, evidence in detected:
        current = known.get((kind, job_id, fingerprint))
        if current is None:
            if (kind, fingerprint) in rejected:
                continue
            payload = {'evidence': evidence, 'proposal': _proposal(kind, evidence, jobs_by_id.get(job_id)),
                       'promoted_asset': None, 'rewire': {'status': 'not_started'}, 'uses': None, 'blocked': None}
            inserts.append((candidate_id_of(kind, job_id, fingerprint), kind, job_id, fingerprint, 'pending', now, now,
                            json.dumps(payload, ensure_ascii=False, allow_nan=False)))
        elif current[1] == 'pending':
            refreshes.append((current[0], evidence))
    if not inserts and not refreshes:
        return 0, 0
    with _writer(owner_home) as conn:
        inserted = sum(conn.execute('INSERT OR IGNORE INTO asset_candidates VALUES(?,?,?,?,?,?,?,?)', row).rowcount
                       for row in inserts)
        for candidate_id, evidence in refreshes:
            row = conn.execute("SELECT payload FROM asset_candidates WHERE candidate_id=? AND status='pending'",
                               (candidate_id,)).fetchone()
            if row is None:
                continue
            payload = json.loads(row[0])
            if payload.get('evidence') != evidence:
                payload['evidence'] = evidence
                conn.execute("UPDATE asset_candidates SET payload=?,updated_at=? WHERE candidate_id=? AND status='pending'",
                             (json.dumps(payload, ensure_ascii=False, allow_nan=False), now, candidate_id))
    return inserted, len(refreshes)


# LLM: 内容寻址：绝对路径直接读，相对路径依次在给定根下找；只读常规文件、不跟随末级链接、有字节上限，sha256 必须等于
#   指纹里的内容 sha，否则视为文件已改（SOURCE_CHANGED）或找不到（SOURCE_UNAVAILABLE）；疑似凭据路径一律不读。
#   beneath 为 owner 根边界（见 _owner_bounds）时只读根内文件，见 _read_source。
# 函数用途: 取得与指纹完全一致的源文件文本，返回 (文本或 None, 失败码)。
def _source_text(path: str, sha: str, roots, *, max_bytes=4 * 1024 * 1024, beneath=None) -> tuple[str | None, str]:
    if not path or not sha or path.startswith('~'):
        return None, 'SOURCE_UNAVAILABLE'
    if _SECRET_PATH.search(path):
        return None, 'SOURCE_SECRET_PATH'
    targets = [path] if path.startswith('/') else [os.path.join(str(root), path) for root in roots if root]
    changed = False
    for target in dict.fromkeys(targets):
        raw = _read_source(target, beneath, max_bytes)
        if raw is None:
            continue
        if hashlib.sha256(raw).hexdigest() != sha:
            changed = True
            continue
        try:
            return raw.decode('utf-8'), ''
        except UnicodeDecodeError:
            return None, 'SOURCE_NOT_TEXT'
    return None, 'SOURCE_CHANGED' if changed else 'SOURCE_UNAVAILABLE'


# LLM: scoped owner 只读自己 owner 根内的文件：路径按文本落在根内，才自真实根逐级不跟随链接地读（链接、硬链接、非普通
#   文件、超限、根外路径一律不读），监控记录里的绝对路径或工作目录借不到别的 owner 与宿主文件；本机管理员（beneath 为
#   None）沿原样打开（末级不跟随）。读不到都返回 None。
# 函数用途: 按 owner 边界读出一个候选源文件的全部字节。
def _read_source(target: str, beneath, max_bytes: int) -> bytes | None:
    if beneath is not None:
        from ..common.nofollow_fs import read_bytes_beneath

        normalized = os.path.normpath(target)
        for root in beneath:
            if normalized.startswith(root + os.sep):
                try:
                    return read_bytes_beneath(beneath[-1], tuple(normalized[len(root) + 1:].split(os.sep)),
                                              max_bytes=max_bytes)
                except (OSError, ValueError):
                    return None
        return None
    try:
        descriptor = os.open(target, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_NONBLOCK', 0))
    except OSError:
        return None
    try:
        info = os.fstat(descriptor)
        if not stat.S_ISREG(info.st_mode) or info.st_size > max_bytes:
            return None
        chunks = []
        while chunk := os.read(descriptor, 1 << 20):
            chunks.append(chunk)
        return b''.join(chunks)
    except OSError:
        return None
    finally:
        os.close(descriptor)


# LLM: 本机管理员（local/main）的源文件可在任意根下；其它 owner 只认自己的 owner 根（配置写法与真实路径两种前缀都认，
#   真实根放最后，读取一律自真实根下行）。
# 函数用途: 返回读源文件时的 owner 根边界 (文本根, 真实根)，本机管理员返回 None。
def _owner_bounds(paths):
    from ..contracts.owner_access import is_local_admin_owner

    if is_local_admin_owner(paths):
        return None
    home = str(paths.owner_home_dir)
    return os.path.normpath(os.path.abspath(home)), os.path.realpath(home)


# LLM: S3 记录的相对路径相对于调用时的工作目录（run_command 的 working_dir），每次调用都记下该目录；候选根依次为调用方
#   给的工作区（工具当前项目）、这条证据最近调用记下的目录、来源监控会话的 cwd/workspace_root、owner 工作区、owner 根，
#   去重保序。读取按内容寻址，根猜错只会找不到或 sha 不符，不会读错文件。
# 函数用途: 返回读取源文件时尝试的根目录。
def _source_roots(paths, workspace_root=None, extra=()) -> list[str]:
    roots = (workspace_root, *extra, getattr(paths, 'owner_workspace_dir', None), getattr(paths, 'owner_home_dir', None))
    return list(dict.fromkeys(str(root) for root in roots if root))


# LLM: 模型自选 working_dir、任务工作区、Gateway 会话没有 cwd 时，只有调用记录知道相对路径的基准；只取绝对目录，
#   是否越过 owner 边界由 _read_source 判定。
# 函数用途: 返回这条证据（监控、路径、内容）最近调用记下的工作目录，作为相对路径的候选根。
def _invocation_roots(paths, job_id, payload) -> list[str]:
    from .asset_usage import invocation_dirs

    evidence = payload.get('evidence') or {}
    path, sha = str(evidence.get('path') or ''), str(evidence.get('content_sha256') or '')
    if not job_id or not path or not sha or path.startswith('/'):
        return []
    return [cwd for cwd in invocation_dirs(paths.owner_home_dir, job_id, path, sha) if os.path.isabs(cwd)]


# LLM: 定时轮次在监控自己的会话里跑，工具 working_dir 默认就是该会话的 cwd；只读一次调度记录与会话记录，
#   任何失败（没有会话库、会话已删）都返回空列表，由其它根兜底。
# 函数用途: 取来源监控会话的工作目录，作为相对路径的候选根。
def _thread_roots(paths, job_id, agent) -> list[str]:
    if not job_id:
        return []
    try:
        from ..scheduler.monitor_state import _resolve_repository

        thread_id = str(_resolve_repository(_root(paths.owner_home_dir)).get_job(job_id).get('thread_id') or '')
        thread = _owner_conversation_store(paths, agent).threads.load(thread_id) if thread_id else None
    except Exception:  # noqa: BLE001 - 会话根只是候选之一，读不到就用其它根。
        _LOGGER.debug('ASSET_CANDIDATE_THREAD_ROOT_UNAVAILABLE', exc_info=True)
        return []
    return [value for value in (getattr(thread, 'cwd', ''), getattr(thread, 'workspace_root', '')) if value]


# LLM: 只给出 S2 合同里的模板描述（W1 兜底，含正文第一行注释），按 4000 字上限截断；调用方可用自己的描述覆盖。
# 函数用途: 生成登记时写入的资产描述。
def _asset_description(kind, snapshot, override) -> str:
    from .description_generator import deterministic_description

    text = override if isinstance(override, str) and override.strip() else deterministic_description(kind, snapshot)
    return text.strip()[:DESCRIPTION_MAX_SIZE]


# LLM: 已有同内容固定脚本直接复用（不重复登记）；否则在原 Store 锁内以 expected_revision=0 新建（并发同 ID 时 CAS 失败，
#   再比对内容决定复用或换带 sha 后缀的 ID）。描述经 S2 的 description_scope 在原锁内写旁路文件（R2 立即满足）。
# 函数用途: 把候选源文件登记为固定脚本，返回 (资产引用, 描述正文)。
def _register_script(paths, payload, *, name, description, by_kind, by_display, roots, effects=None):
    from .description_scope import description_scope
    from .descriptor import asset_descriptor_from_definition
    from .script_store import ScriptStore
    from .usage_store import registered_script_hashes

    owner_home = Path(paths.owner_home_dir)
    evidence = payload['evidence']
    interpreter, entrypoint = _interpreter(evidence['path'])
    if not interpreter:
        raise AssetCandidateError('SCRIPT_INTERPRETER_UNSUPPORTED', f"只支持 .py/.sh/.bash：{evidence['path']}")
    code, error = _source_text(evidence['path'], evidence['content_sha256'], roots, beneath=_owner_bounds(paths))
    if code is None:
        raise AssetCandidateError(error, f"源文件不可用或已改动：{evidence['path']}")
    code_sha = hashlib.sha256(code.encode('utf-8')).hexdigest()
    store = ScriptStore(owner_home)
    proposal = payload.get('proposal') or {}
    base_id = proposal.get('asset_id') or _suggested_id(evidence['path'], 'script')
    display = name or proposal.get('name') or posixpath.basename(evidence['path'])
    snapshot = {'id': base_id, 'name': display, 'path': evidence['path'], 'interpreter': interpreter, 'content': code}
    text = _asset_description('script', snapshot, description)
    for script_id in (base_id, f"{base_id}_{evidence['content_sha256'][:8]}"):
        existing = registered_script_hashes(owner_home).get(code_sha)
        if existing:
            return {'kind': 'script', 'id': existing, 'version': _current_version(owner_home, 'script', existing)}, text
        if store.get_script(script_id) is not None:
            continue
        descriptor = asset_descriptor_from_definition(
            {'name': display, 'summary': text.split('\n', 1)[0][:200], 'access_targets': [], 'data_sources': [],
             'credential_refs': [], 'io_contract': {},
             'metadata': {'promotion': {'source_path': evidence['path'], 'source_sha256': evidence['content_sha256']},
                          # agent 点名固化时显式声明的副作用；宿主登记不带，由 Store 记 undeclared。
                          **({SCRIPT_EFFECTS_KEY: effects} if effects else {})}},
            script_id, 'script')
        try:
            with description_scope(owner_home, 'script', script_id, text, by_kind=by_kind, by_display=by_display,
                                   change_summary='自动固化登记'):
                store.save_script(descriptor, code, entrypoint=entrypoint, interpreter=interpreter,
                                  timeout_seconds=120, expected_revision=0)
        except ValueError as exc:
            if not str(exc).startswith('ASSET_REVISION_CONFLICT'):
                raise
            continue
        return {'kind': 'script', 'id': script_id, 'version': _current_version(owner_home, 'script', script_id)}, text
    raise AssetCandidateError('ASSET_ID_UNAVAILABLE', f'没有可用的脚本 ID：{base_id}')


# LLM: owner 自己的 skills/<id>/ 目录；先写 skill_meta.json（enabled=false 与描述块），再写 SKILL.md，任何时刻都不会出现
#   "已启用"的半成品，因此不进技能索引、不被携带或绑定；目录已存在时换带 sha 后缀的 ID，不覆盖别人的 skill。
#   写入沿原资产根锁与 owner 配额准入。
# 函数用途: 把候选文档登记成一个不注入的 owner skill，返回 (资产引用, 描述正文)。
def _register_skill(paths, payload, *, name, description, by_kind, by_display, roots, now):
    from ..common.nofollow_fs import write_text_atomic_beneath
    from ..user_space.owner_quota import OwnerQuotaChange, owner_quota_enforcer_from_policy
    from . import asset_root_lock
    from .descriptor import clean_json

    home = Path(paths.owner_home_dir).absolute()
    evidence = payload['evidence']
    content, error = _source_text(evidence['path'], evidence['content_sha256'], roots, beneath=_owner_bounds(paths))
    if content is None:
        raise AssetCandidateError(error, f"源文档不可用或已改动：{evidence['path']}")
    proposal = payload.get('proposal') or {}
    base_id = proposal.get('asset_id') or _suggested_id(evidence['path'], 'skill')
    summary = f"按 {evidence['path']} 的口径执行（自动固化，默认不注入）。"
    snapshot = {'id': base_id, 'name': name or base_id, 'frontmatter_description': summary, 'body': content}
    text = _asset_description('skill', snapshot, description)
    with owner_quota_enforcer_from_policy(home).admission() as admission, asset_root_lock(home):
        for skill_id in (base_id, f"{base_id}_{evidence['content_sha256'][:8]}"):
            directory = home / 'skills' / skill_id
            if directory.exists() or directory.is_symlink():
                # 同一文档（同内容 sha）已固化过（例如另一个监控也在读）就复用，不重复建 skill。
                if _promoted_skill_sha(home, skill_id) == evidence['content_sha256']:
                    return {'kind': 'skill', 'id': skill_id, 'version': _current_version(home, 'skill', skill_id)}, text
                continue
            body = f"---\nname: {skill_id}\ndescription: {json.dumps(summary, ensure_ascii=False)}\n---\n\n{content}"
            meta = {'enabled': False, 'revision': 1,
                    DESCRIPTION_KEY: apply_description(None, text, by_kind=by_kind, by_display=by_display, now=now,
                                                       change_summary='自动固化登记'),
                    'metadata': {'promotion': {'source_path': evidence['path'],
                                               'source_sha256': evidence['content_sha256']}}}
            meta_text = json.dumps(clean_json(meta), ensure_ascii=False, allow_nan=False) + '\n'
            admission.check([OwnerQuotaChange(directory / 'skill_meta.json', len(meta_text.encode('utf-8'))),
                             OwnerQuotaChange(directory / 'SKILL.md', len(body.encode('utf-8')))])
            write_text_atomic_beneath(home, ('skills', skill_id, 'skill_meta.json'), meta_text)
            write_text_atomic_beneath(home, ('skills', skill_id, 'SKILL.md'), body)
            return {'kind': 'skill', 'id': skill_id, 'version': '1'}, text
    raise AssetCandidateError('ASSET_ID_UNAVAILABLE', f'没有可用的 skill ID：{base_id}')


# LLM: 只读 skill 旁路文件（不跟随链接）；缺失、读失败或不是对象都按空字典。
# 函数用途: 读取一个 owner skill 的 skill_meta.json。
def _skill_meta(home, skill_id) -> dict:
    from ..common.nofollow_fs import read_bytes_beneath

    try:
        meta = json.loads(read_bytes_beneath(home, ('skills', skill_id, 'skill_meta.json')) or b'{}')
    except (OSError, ValueError):
        return {}
    return meta if type(meta) is dict else {}


# LLM: 只认本模块写下的 metadata.promotion.source_sha256。
# 函数用途: 返回一个 owner skill 自动固化时的源文档 sha，非自动固化的返回空串。
def _promoted_skill_sha(home, skill_id) -> str:
    promotion = (_skill_meta(home, skill_id).get('metadata') or {}).get('promotion')
    return str(promotion.get('source_sha256') or '') if type(promotion) is dict else ''


# LLM: 序列里每个脚本指纹必须已对应固定脚本（已登记的 asset_id，或本 owner 已固化的脚本候选）；缺任何一个就等下次。
#   草稿沿 S2 工具的宽松草稿入口（同一 codec、不发布、不能被监控引用或运行）；同 ID 已有正式版或草稿时直接复用。
# 函数用途: 由重复脚本序列生成工作流草稿，返回 (资产引用, 描述正文)。
def _register_workflow_draft(paths, payload, *, name, description):
    from .asset_dependents import save_lenient_workflow_draft
    from .revision_history import get_draft
    from .workflow_store import WorkflowStore

    owner_home = Path(paths.owner_home_dir)
    evidence = payload['evidence']
    with _reader(owner_home) as conn:
        promoted = {} if conn is None else {
            row[0]: json.loads(row[1]).get('promoted_asset') for row in conn.execute(
                "SELECT fingerprint,payload FROM asset_candidates WHERE kind='script' AND status IN ('auto_promoted','promoted')")}
    script_ids = []
    for step in evidence.get('sequence') or ():
        asset = promoted.get(step['fingerprint'].removeprefix('sha256:'))
        script_id = step.get('asset_id') or (asset or {}).get('id')
        if not script_id:
            raise AssetCandidateError('SCRIPTS_NOT_PROMOTED', f"序列中的脚本还没有固化：{step['path']}")
        script_ids.append((script_id, posixpath.basename(step['path'])))
    proposal = payload.get('proposal') or {}
    workflow_id = proposal.get('asset_id') or 'flow_' + evidence['fingerprint'].removeprefix('sha256:')[:12]
    display = name or proposal.get('name') or workflow_id
    steps = [{'step_id': f'step{index}', 'name': f'{index}. {label}', 'mode': 'deterministic_script', 'script_id': sid,
              **({'next_step_ids': [f'step{index + 1}']} if index < len(script_ids) else {})}
             for index, (sid, label) in enumerate(script_ids, 1)]
    text = _asset_description('workflow', {'id': workflow_id, 'name': display, 'steps': steps}, description)
    if WorkflowStore(owner_home).get_workflow(workflow_id) is not None:
        return {'kind': 'workflow', 'id': workflow_id, 'version': 'published'}, text
    if get_draft(owner_home, 'workflow', workflow_id) is None:
        definition = {'descriptor': {'name': display, 'summary': text.split('\n', 1)[0][:200]}, 'steps': steps,
                      'body_markdown': text}
        save_lenient_workflow_draft(owner_home, definition, workflow_id, owner_id=getattr(paths, 'owner_id', ''))
    return {'kind': 'workflow', 'id': workflow_id, 'version': 'draft'}, text


# LLM: S4 的描述队列按需惰性导入（本基线可能还没有该模块）；只登记"需要模型重写描述"，模型在 S4 的后台通道里跑，
#   这里绝不调用模型；任何失败只记 debug，登记照常成功。
# 函数用途: 请求后台用模型重写刚登记资产的描述，返回是否已登记请求。
def _request_model_description(owner_home, kind, asset_id) -> bool:
    try:
        from .description_backfill import request_description
    except ImportError:
        return False
    try:
        request_description(_root(owner_home), kind, asset_id, purpose='promotion', reason='auto_promotion')
        return True
    except Exception:  # noqa: BLE001 - 模型描述只是锦上添花，确定性描述已满足 R2。
        _LOGGER.debug('ASSET_CANDIDATE_DESCRIPTION_REQUEST_FAILED', exc_info=True)
        return False


# LLM: 纯函数；保留原描述全文（可能是用户写的），只新增或扩展一行"【自动固化的资产】…"，R4 由此对齐；超过 4000 字返回 None。
# 函数用途: 生成追加了新资产名的监控描述。
def monitor_description_with_asset(text: str, kind: str, asset_id: str) -> str | None:
    label = f'{_KIND_LABELS.get(kind, kind)} {asset_id}'
    lines = text.split('\n') if text else []
    for index, line in enumerate(lines):
        if line.startswith(_USES_LINE_PREFIX):
            items = [item for item in line[len(_USES_LINE_PREFIX):].rstrip('。').split('、') if item]
            if label in items:
                return text
            lines[index] = _USES_LINE_PREFIX + '、'.join([*items, label]) + '。'
            result = '\n'.join(lines)
            return result if len(result) <= DESCRIPTION_MAX_SIZE else None
    result = (text.rstrip() + '\n' if text and text.strip() else '') + _USES_LINE_PREFIX + label + '。'
    return result if len(result) <= DESCRIPTION_MAX_SIZE else None


# LLM: 只取 W1 监控快照需要的结构字段；没有描述的监控先用确定性模板补一段基础说明，再追加资产行。
# 函数用途: 把调度 job 转成 W1 描述生成器的监控快照。
def _monitor_snapshot(job: dict) -> dict:
    from ..scheduler.monitor_state import declared_rule_uses, declared_uses

    rule_uses = declared_rule_uses(job)
    rules = [{'id': rule.get('id'), 'name': rule.get('name'), 'use_llm': rule.get('use_llm', True),
              'prompt': rule.get('prompt'), 'uses': rule_uses.get(str(rule.get('id') or ''), [])}
             for rule in job.get('rules') or () if type(rule) is dict]
    target = job.get('execution_target') if type(job.get('execution_target')) is dict else {}
    return {'name': job.get('name'), 'alias': job.get('alias'), 'prompt': job.get('prompt'), 'rules': rules,
            'execution_target': {'kind': target.get('kind'), 'id': target.get('asset_id') or target.get('id')} if target else None,
            'uses': declared_uses(job)}


# LLM: 走 S1 唯一的"逻辑 + uses + 描述"写口：写前重读 job 取新鲜记录 version（job50 每轮都会抬 version），空 patch +
#   MonitorAssetChange(require_description=True)；CAS 冲突时只在逻辑版本未变时重试一次，逻辑被改过就放弃（下拍重试）。
#   提示词与规则一字不改，运行行为不变。
# 函数用途: 在来源监控的 uses 里声明新资产并同步追加描述，返回 {'status': declared|already|pending|skipped, ...}。
def declare_monitor_use(owner_home, job_id, kind, asset_id, *, now=None) -> dict:
    from ..scheduler.monitor_state import (
        MonitorAssetChange,
        _resolve_repository,
        declared_uses,
        monitor_description_block,
        monitor_logic_version,
        normalize_uses,
    )
    from ..scheduler.repository import SchedulerConflictError, SchedulerNotFoundError
    from .description_generator import deterministic_description

    try:
        repository = _resolve_repository(_root(owner_home))
    except (SchedulerNotFoundError, OSError, ValueError):
        return {'status': 'skipped', 'reason': 'MONITOR_NOT_FOUND'}
    expected_logic = None
    for _attempt in range(2):
        try:
            job = repository.get_job(job_id)
        except SchedulerNotFoundError:
            return {'status': 'skipped', 'reason': 'MONITOR_NOT_FOUND'}
        logic = monitor_logic_version(job)
        if expected_logic is not None and logic != expected_logic:
            return {'status': 'pending', 'reason': 'MONITOR_CHANGED'}
        expected_logic = logic
        uses = declared_uses(job)
        if {'kind': kind, 'id': asset_id} in uses:
            return {'status': 'already'}
        if len(uses) >= 32:
            return {'status': 'skipped', 'reason': 'USES_FULL'}
        current = description_view(monitor_description_block(repository, job_id))['text']
        base = current or deterministic_description('monitor', _monitor_snapshot(job))
        text = monitor_description_with_asset(base, kind, asset_id)
        if text is None:
            return {'status': 'skipped', 'reason': 'DESCRIPTION_FULL'}
        change = MonitorAssetChange(description=text, by_kind='agent', require_description=True,
                                    uses=normalize_uses([*uses, {'kind': kind, 'id': asset_id}]),
                                    change_summary=f'自动固化：声明引用 {_KIND_LABELS.get(kind, kind)} {asset_id}')
        try:
            updated = repository.update_job(job_id, patch={}, expected_version=int(job['version']), now=now,
                                            asset_change=change)
        except SchedulerConflictError:
            continue
        except SchedulerNotFoundError:
            return {'status': 'skipped', 'reason': 'MONITOR_NOT_FOUND'}
        except Exception as exc:  # noqa: BLE001 - 声明失败不回滚已登记资产，原因记下由后续维护拍有限重试。
            return {'status': 'pending', 'reason': f'ERROR_{type(exc).__name__}'}
        return {'status': 'declared', 'logic_version': monitor_logic_version(updated)}
    return {'status': 'pending', 'reason': 'MONITOR_CONFLICT'}


# LLM: 按种类登记资产（脚本 → 固定脚本；文档 → 不注入 skill；序列 → 工作流草稿），再请求 S4 后台重写描述，
#   脚本/skill 在来源监控声明 uses；返回新 payload（不写候选库，由调用方 CAS 落盘）。
# 函数用途: 执行一次候选固化，返回更新后的候选 payload。
def _promote(paths, kind, job_id, payload, *, name=None, description=None, actor=None, workspace_root=None, now,
             agent=None, effects=None):
    by_kind, by_display = _actor(actor)
    owner_home = Path(paths.owner_home_dir)
    roots = [] if kind == 'workflow' else _source_roots(
        paths, workspace_root, (*_invocation_roots(paths, job_id, payload), *_thread_roots(paths, job_id, agent)))
    if kind == 'script':
        asset, text = _register_script(paths, payload, name=name, description=description, by_kind=by_kind,
                                       by_display=by_display, roots=roots, effects=effects)
    elif kind == 'skill':
        asset, text = _register_skill(paths, payload, name=name, description=description, by_kind=by_kind,
                                      by_display=by_display, roots=roots, now=now)
    else:
        asset, text = _register_workflow_draft(paths, payload, name=name, description=description)
    result = {**payload, 'promoted_asset': asset, 'blocked': None,
              'proposal': {**(payload.get('proposal') or {}), 'description': text,
                           **({'name': name} if name else {})}}
    if kind != 'workflow':
        result['description_requested'] = _request_model_description(owner_home, kind, asset['id'])
        result['uses'] = declare_monitor_use(owner_home, job_id, kind, asset['id'], now=now) if job_id else {
            'status': 'skipped', 'reason': 'NO_SOURCE_MONITOR'}
    return result


# LLM: 只在状态仍等于读到的旧值时写入（CAS）；并发时另一方已改则返回 False，由调用方重读。
# 函数用途: 以状态 CAS 落盘一个候选的新状态与 payload。
def _commit(owner_home, candidate_id, expected_status, status, payload, *, now) -> bool:
    with _writer(owner_home) as conn:
        return conn.execute('UPDATE asset_candidates SET status=?,updated_at=?,payload=? WHERE candidate_id=? AND status=?',
                            (status, now, json.dumps(payload, ensure_ascii=False, allow_nan=False), candidate_id,
                             expected_status)).rowcount == 1


# LLM: 读一个候选的原始行；不存在返回 None。
# 函数用途: 按编号读取候选。
def _row(owner_home, candidate_id):
    with _reader(owner_home) as conn:
        if conn is None:
            return None
        return conn.execute('SELECT candidate_id,kind,job_id,fingerprint,status,created_at,updated_at,payload '
                            'FROM asset_candidates WHERE candidate_id=?', (str(candidate_id),)).fetchone()


# LLM: 对外形状按 API §2.9；另带 blocked（自动固化被挡的原因）、uses（来源监控声明结果）与 rejection（拒绝原因）。
# 函数用途: 把候选行投影成接口里的 Candidate。
def _view(row) -> dict:
    candidate_id, kind, job_id, fingerprint, status, created_at, updated_at, raw = row
    payload = json.loads(raw)
    return {'candidate_id': candidate_id, 'kind': kind, 'status': status,
            'source_monitor': {'kind': 'monitor', 'id': job_id} if job_id else None,
            'evidence': payload.get('evidence') or {}, 'proposal': payload.get('proposal') or {},
            'promoted_asset': payload.get('promoted_asset'), 'rewire': payload.get('rewire') or {'status': 'not_started'},
            'uses': payload.get('uses'), 'blocked': payload.get('blocked'), 'rejection': payload.get('rejection'),
            'created_at': _iso(created_at), 'updated_at': _iso(updated_at)}


# LLM: 游标只编码排序键和过滤签名，换过滤条件的旧游标按 INVALID_SCHEMA 拒绝；有效期由 API 层管理。
# 函数用途: 生成或解析列表游标。
def _cursor_encode(created_at, candidate_id, signature) -> str:
    raw = json.dumps([created_at, candidate_id, signature], separators=(',', ':')).encode()
    return 'c1.' + base64.urlsafe_b64encode(raw).decode().rstrip('=')


# LLM: 解码失败、签名不符都视为非法参数，不回退到第一页。
# 函数用途: 解析列表游标，返回 (created_at, candidate_id)。
def _cursor_decode(cursor, signature) -> tuple[float, str]:
    try:
        if not isinstance(cursor, str) or not cursor.startswith('c1.'):
            raise ValueError
        body = cursor[3:]
        created_at, candidate_id, found = json.loads(base64.urlsafe_b64decode(body + '=' * (-len(body) % 4)))
        if found != signature or type(created_at) not in (int, float) or not isinstance(candidate_id, str):
            raise ValueError
        return float(created_at), candidate_id
    except (ValueError, TypeError):
        raise ValueError('INVALID_SCHEMA: cursor 无效或与过滤条件不符') from None


# LLM: 只读；status/kind/source_monitor 按 API 校验（非法值 INVALID_SCHEMA），按创建时间倒序 keyset 分页，limit 1–100。
#   source_monitor 接受 job_id 字符串或 {kind: monitor, id}。库或表不存在时返回空页。
# 函数用途: 列出本 owner 的固化候选（S4 assets.candidates.list 的底层）。
def list_candidates(owner_home, *, status='all', kind=None, source_monitor=None, limit=50, cursor=None) -> dict:
    if status != 'all' and status not in _STATUSES:
        raise ValueError('INVALID_SCHEMA: status 只能是 pending、auto_promoted、promoted、rejected 或 all')
    if kind is not None and kind not in _KINDS:
        raise ValueError('INVALID_SCHEMA: kind 只能是 script、workflow 或 skill')
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('INVALID_SCHEMA: limit 必须是 1–100 的整数')
    job_id = source_monitor.get('id') if type(source_monitor) is dict else source_monitor
    if source_monitor is not None and (not isinstance(job_id, str) or not job_id
                                       or type(source_monitor) is dict and source_monitor.get('kind', 'monitor') != 'monitor'):
        raise ValueError('INVALID_SCHEMA: source_monitor 必须是监控引用 {kind: monitor, id}')
    signature = [status, kind, job_id]
    clauses, args = [], []
    if status != 'all':
        clauses.append('status=?')
        args.append(status)
    if kind is not None:
        clauses.append('kind=?')
        args.append(kind)
    if job_id is not None:
        clauses.append('job_id=?')
        args.append(job_id)
    if cursor is not None:
        after = _cursor_decode(cursor, signature)
        clauses.append('(created_at<? OR created_at=? AND candidate_id<?)')
        args.extend((after[0], after[0], after[1]))
    where = (' WHERE ' + ' AND '.join(clauses)) if clauses else ''
    with _reader(owner_home) as conn:
        rows = [] if conn is None else conn.execute(
            'SELECT candidate_id,kind,job_id,fingerprint,status,created_at,updated_at,payload FROM asset_candidates'
            + where + ' ORDER BY created_at DESC, candidate_id DESC LIMIT ?', (*args, limit + 1)).fetchall()
    items = [_view(row) for row in rows[:limit]]
    following = _cursor_encode(rows[limit - 1][5], rows[limit - 1][0], signature) if len(rows) > limit else None
    return {'items': items, 'next_cursor': following}


_SETTLED_WORKFLOWS = ("SELECT job_id,payload FROM asset_candidates WHERE kind='workflow' "
                      "AND status IN ('auto_promoted','promoted')")


# LLM: 只读；已固化的工作流候选（自动生成或用户批准）按工作流 ID 映射到来源监控，同一 ID 取最新候选；候选库不存在或读失败为空。
# 函数用途: 返回 {工作流 ID: 来源监控 job_id}，供 workflows list 标出草稿来自哪个监控。
def workflow_source_monitors(owner_home) -> dict[str, str]:
    with _reader(owner_home) as conn:
        if conn is None:
            return {}
        try:
            rows = conn.execute(_SETTLED_WORKFLOWS + ' ORDER BY created_at, candidate_id').fetchall()
        except sqlite3.Error:
            return {}
    found = {}
    for job_id, raw in rows:
        asset = json.loads(raw).get('promoted_asset') or {}
        if job_id and isinstance(asset.get('id'), str) and asset['id']:
            found[asset['id']] = job_id
    return found


# LLM: 只读；一个监控最新的已固化工作流候选，返回工作流 ID 与候选里登记的描述；没有返回 None。不发布、不改候选。
# 函数用途: 查一个监控自动生成的工作流。
def monitor_workflow(owner_home, job_id) -> dict | None:
    with _reader(owner_home) as conn:
        if conn is None:
            return None
        try:
            row = conn.execute(_SETTLED_WORKFLOWS + ' AND job_id=? ORDER BY created_at DESC, candidate_id DESC LIMIT 1',
                               (str(job_id),)).fetchone()
        except sqlite3.Error:
            return None
    payload = json.loads(row[1]) if row is not None else {}
    asset = payload.get('promoted_asset') or {}
    if asset.get('kind') != 'workflow' or not isinstance(asset.get('id'), str) or not asset['id']:
        return None
    return {'id': asset['id'], 'description': str((payload.get('proposal') or {}).get('description') or '')}


# LLM: 用户主动要求：不看门槛立即固化（pending 与曾被拒绝的都可以，用户的最新明确要求优先）；已固化的报
#   CANDIDATE_ALREADY_SETTLED 并带出已有资产。rewire=True 只对工作流返回"由 agent 启动影子运行"的提示，这里不启动。
# 函数用途: 批准并立即固化一个候选（S4 assets.candidates.approve 与工具 promote 的底层）。
def approve_candidate(owner_home, candidate_id, *, name=None, description=None, rewire=False, actor,
                      workspace_root=None, effects=None, require_effects=False) -> dict:
    paths = _home(owner_home)
    row = _row(paths.owner_home_dir, candidate_id)
    if row is None:
        raise AssetCandidateError('CANDIDATE_NOT_FOUND', f'候选不存在：{candidate_id}')
    view = _view(row)
    if row[4] in _PROMOTED:
        raise AssetCandidateError('CANDIDATE_ALREADY_SETTLED', f'候选已经固化：{candidate_id}',
                                  detail={'status': row[4], 'asset': view['promoted_asset']})
    if row[1] == 'script':
        # agent 点名固化（scripts promote）与 agent 保存同一合同：副作用声明显式给出，缺了按 SCRIPT_EFFECTS_REQUIRED 拒绝（写入前）；
        #   页面批准与维护拍自动固化是宿主登记（require_effects=False），不带声明时由 Store 记 undeclared。
        effects = validate_effects_declaration(effects, required=require_effects)
    now = time.time()
    payload = _promote(paths, row[1], row[2], json.loads(row[7]), name=name, description=description, actor=actor,
                       workspace_root=workspace_root, now=now, effects=effects if row[1] == 'script' else None)
    payload['approval'] = {'actor': _actor(actor)[1], 'at': _iso(now), 'previous_status': row[4]}
    if not _commit(paths.owner_home_dir, row[0], row[4], 'promoted', payload, now=now):
        current = _row(paths.owner_home_dir, candidate_id)
        raise AssetCandidateError('CANDIDATE_ALREADY_SETTLED', f'候选状态已被其它操作改变：{candidate_id}',
                                  detail={'status': current[4] if current else '', 'asset': payload['promoted_asset']})
    result = {'candidate_id': row[0], 'status': 'promoted', 'asset': payload['promoted_asset'],
              'rewire': {'status': 'not_started'}, 'uses': payload.get('uses')}
    if rewire and row[1] == 'workflow':
        result['next_action'] = ('草稿已就绪：补全并用 workflows publish（带 description）发布后，由 agent 对来源监控 '
                                 f"{row[2] or '（无）'} 启动影子运行比对；比对一致后才切换监控，这里不会自动切换。")
    elif rewire:
        result['next_action'] = '脚本与 skill 已在来源监控 uses 中声明，不改变提示词；无需影子运行。'
    return result


# LLM: 只有 pending 可以拒绝；已拒绝的重复调用原样返回（幂等），已固化的报 CANDIDATE_ALREADY_SETTLED。拒绝原因与操作者
#   记在 payload，之后同一 (种类, 指纹) 在任何监控下都不再提议。
# 函数用途: 拒绝一个候选（S4 assets.candidates.reject 与工具 reject_candidate 的底层）。
def reject_candidate(owner_home, candidate_id, *, reason='', actor) -> dict:
    owner_dir = _root(owner_home)
    row = _row(owner_dir, candidate_id)
    if row is None:
        raise AssetCandidateError('CANDIDATE_NOT_FOUND', f'候选不存在：{candidate_id}')
    if row[4] == 'rejected':
        return {'candidate_id': row[0], 'status': 'rejected'}
    if row[4] != 'pending':
        raise AssetCandidateError('CANDIDATE_ALREADY_SETTLED', f'候选已经固化：{candidate_id}',
                                  detail={'status': row[4], 'asset': _view(row)['promoted_asset']})
    now = time.time()
    payload = json.loads(row[7])
    from ..common.log_redaction import redact_sensitive_text

    payload['rejection'] = {'reason': redact_sensitive_text(str(reason or ''))[:500], 'actor': _actor(actor)[1],
                            'at': _iso(now)}
    if not _commit(owner_dir, row[0], 'pending', 'rejected', payload, now=now):
        current = _row(owner_dir, candidate_id)
        if current is not None and current[4] == 'rejected':
            return {'candidate_id': row[0], 'status': 'rejected'}
        raise AssetCandidateError('CANDIDATE_ALREADY_SETTLED', f'候选状态已被其它操作改变：{candidate_id}',
                                  detail={'status': current[4] if current else ''})
    return {'candidate_id': row[0], 'status': 'rejected'}


# LLM: S6 影子运行的状态或已比对轮数变化时调用：只改同一来源监控下、已固化成该工作流的候选的 payload.rewire
#   （json_set 只动这一个键，不覆盖 uses 等其它字段；进度没变不写）。先只读查找，没有对应候选（例如用户手写的工作流、
#   库或表还不存在）时不打开写连接、不建库；尽力而为，任何失败只记日志并返回 0，不影响影子运行本身。
# 函数用途: 把一个监控影子运行的进度写进对应工作流候选的 rewire，返回改动的候选数。
def set_candidate_rewire(owner_home, *, job_id, workflow_id, status, compared=0, matched=0, now=None) -> int:
    if status not in _REWIRE_STATUSES or not isinstance(job_id, str) or not isinstance(workflow_id, str) \
            or not job_id or not workflow_id:
        return 0
    compared, matched = max(0, int(compared or 0)), max(0, int(matched or 0))
    rewire = {'status': status, 'parity': round(matched / compared, 4) if compared else None, 'rounds_compared': compared}
    match = ("kind='workflow' AND job_id=? AND status IN ('auto_promoted','promoted') "
             "AND json_extract(payload,'$.promoted_asset.id')=?")
    try:
        with _reader(owner_home) as conn:
            if conn is None or conn.execute('SELECT 1 FROM asset_candidates WHERE ' + match + ' LIMIT 1',
                                            (job_id, workflow_id)).fetchone() is None:
                return 0
        with _writer(owner_home) as conn:
            return conn.execute(
                "UPDATE asset_candidates SET payload=json_set(payload,'$.rewire',json(?)),updated_at=? WHERE " + match
                + " AND (json_extract(payload,'$.rewire.status') IS NOT ? "
                "OR json_extract(payload,'$.rewire.rounds_compared') IS NOT ?)",
                (json.dumps(rewire, allow_nan=False), time.time() if now is None else float(now), job_id, workflow_id,
                 status, compared)).rowcount
    except Exception as exc:  # noqa: BLE001 - 影子记录已写入，进度回写失败不能让影子运行的调用方误以为失败。
        _LOGGER.warning('asset candidate rewire update skipped for %s: %s', job_id, type(exc).__name__)
        return 0


# LLM: 用户说"把 X 固定下来"：路径必须在当前工作区/owner 下且是 .py/.sh/.bash（脚本）或 .md/.txt（skill）；先按内容 sha 找
#   已有候选（有则走 approve），没有就按各监控窗口内的指纹找来源监控（找不到也照样登记，只是不声明 uses），新建一条
#   已固化候选，同一文件以后不再重复提议。
# 函数用途: 按路径立即固化一个脚本或文档。
def promote_path(owner_home, path, *, name=None, description=None, actor, workspace_root=None, window_days=None,
                 effects=None, require_effects=False) -> dict:
    paths = _home(owner_home)
    owner_dir = Path(paths.owner_home_dir)
    text = str(path or '').strip()
    lowered = text.lower()
    kind = 'script' if _interpreter(lowered)[0] else 'skill' if lowered.endswith(_DOC_SUFFIXES) else ''
    if not kind or '\0' in text or '..' in Path(text).parts:
        raise AssetCandidateError('CANDIDATE_PATH_INVALID', '只支持工作区内的 .py/.sh/.bash 脚本或 .md/.txt 文档')
    if _SECRET_PATH.search(text):
        raise AssetCandidateError('SOURCE_SECRET_PATH', '疑似凭据文件不能固化')
    # 用户点名固化只接受工作区内的文件（工具当前项目或 owner 工作区），owner 根下的数据目录不算。
    roots = [str(root) for root in dict.fromkeys((workspace_root, getattr(paths, 'owner_workspace_dir', None))) if root]
    absolute = text if text.startswith('/') else ''
    for root in ([] if absolute else roots):
        if os.path.isfile(os.path.join(root, text)):
            absolute = os.path.join(root, text)
            break
    if not absolute or not any(os.path.realpath(absolute).startswith(os.path.realpath(root).rstrip('/') + '/')
                               for root in roots):
        raise AssetCandidateError('CANDIDATE_PATH_INVALID', f'文件不在当前工作区或不存在：{text}')
    try:
        with open(absolute, 'rb') as handle:
            sha = hashlib.sha256(handle.read(4 * 1024 * 1024 + 1)).hexdigest()
    except OSError:
        raise AssetCandidateError('SOURCE_UNAVAILABLE', f'文件不可读：{text}') from None
    with _reader(owner_dir) as conn:
        rows = [] if conn is None else conn.execute(
            'SELECT candidate_id,kind,job_id,fingerprint,status,created_at,updated_at,payload FROM asset_candidates '
            "WHERE kind=? AND json_extract(payload,'$.evidence.content_sha256')=? ORDER BY created_at",
            (kind, sha)).fetchall()
    for row in rows:
        if row[4] in _PROMOTED:
            raise AssetCandidateError('CANDIDATE_ALREADY_SETTLED', f'已经固化：{text}',
                                      detail={'status': row[4], 'asset': _view(row)['promoted_asset'],
                                              'candidate_id': row[0]})
    if kind == 'script':
        # 声明缺失或非法在登记候选之前就拒绝，不留下半截记录。
        validate_effects_declaration(effects, required=require_effects)
    if rows:
        return approve_candidate(owner_dir, rows[0][0], name=name, description=description, actor=actor,
                                 workspace_root=workspace_root, effects=effects, require_effects=require_effects)
    shown = os.path.relpath(absolute, next(root for root in roots
                                           if os.path.realpath(absolute).startswith(os.path.realpath(root).rstrip('/') + '/')))
    job_id, evidence = _find_source_monitor(owner_dir, kind, sha, window_days or promotion_settings()[0])
    evidence = evidence or {'path': shown, 'content_sha256': sha, 'rounds': 0, 'occurrences': 0,
                            'window_days': window_days or promotion_settings()[0], 'sample_run_ids': [],
                            'first_seen': '', 'last_seen': '', 'asset_id': ''}
    evidence = {**evidence, 'path': shown}
    from .usage_fingerprints import fingerprint_of

    fingerprint = fingerprint_of('script' if kind == 'script' else 'doc_read', (shown, sha))
    evidence['fingerprint'] = 'sha256:' + fingerprint
    now = time.time()
    payload = {'evidence': evidence, 'proposal': _proposal(kind, evidence, None), 'promoted_asset': None,
               'rewire': {'status': 'not_started'}, 'uses': None, 'blocked': None}
    candidate_id = candidate_id_of(kind, job_id, fingerprint)
    with _writer(owner_dir) as conn:
        conn.execute('INSERT OR IGNORE INTO asset_candidates VALUES(?,?,?,?,?,?,?,?)',
                     (candidate_id, kind, job_id, fingerprint, 'pending', now, now,
                      json.dumps(payload, ensure_ascii=False, allow_nan=False)))
    return approve_candidate(owner_dir, candidate_id, name=name, description=description, actor=actor,
                             workspace_root=workspace_root, effects=effects, require_effects=require_effects)


# LLM: 只读各监控窗口内的指纹统计，按内容 sha 找轮次最多的那个监控；找不到返回 ('', None)。
# 函数用途: 为按路径固化找来源监控与证据。
def _find_source_monitor(owner_home, kind, sha, window_days) -> tuple[str, dict | None]:
    from .asset_usage import fingerprint_rounds

    best = ('', None, 0)
    wanted = 'script' if kind == 'script' else 'doc_read'
    for job in _monitors(owner_home):
        for row in fingerprint_rounds(owner_home, str(job['job_id']), window_days=window_days):
            if row['kind'] == wanted and row['content_sha256'] == sha and row['rounds'] > best[2]:
                best = (str(job['job_id']), _evidence(row, window_days), row['rounds'])
    return best[0], best[1]


# LLM: 一拍内：按 job_id 轮转（游标存状态表，超时下拍续上）检测各监控候选并入表，再按 脚本 → skill → 工作流 的顺序
#   自动固化最多 max_promotions 个 pending 候选（被挡的按退避时间跳过，补声明 uses 的也在这里重试）；全程只读 S3 合同
#   查询、绝不调用模型，单拍受 max_seconds 预算约束。
# 函数用途: 为一个 owner 推进一片固化候选检测与自动处理。
def run_owner_asset_candidates(home, *, now=None, window_days=3, min_rounds=3, max_seconds=2.0, max_promotions=16,
                               max_sequence_rounds=72, max_sequences=1, workspace_root=None, agent=None) -> dict:
    current = time.time() if now is None else float(now)
    deadline = time.monotonic() + max_seconds
    paths = _home(home)
    owner_home = Path(paths.owner_home_dir)
    result = {'executed': True, 'monitors': 0, 'new': 0, 'refreshed': 0, 'promoted': 0, 'blocked': 0,
              'declared': 0, 'partial': False}
    jobs = _monitors(owner_home)
    if not jobs:
        return {**result, 'executed': False, 'reason': 'no_monitors'}
    with _writer(owner_home) as conn:
        start = _state(conn, 'monitor_cursor', {'after': ''})['after']
    order = [job for job in jobs if str(job['job_id']) > start] + [job for job in jobs if str(job['job_id']) <= start]
    detected, fixed_by_job, last = [], {}, start
    for job in order:
        if time.monotonic() >= deadline:
            result['partial'] = True
            break
        job_id, fixed = str(job['job_id']), []
        detected.extend((job_id, kind, fingerprint, evidence) for kind, fingerprint, evidence in _detect_monitor(
            owner_home, job_id, window_days=window_days, min_rounds=min_rounds, now=current,
            max_rounds=max_sequence_rounds, max_sequences=max_sequences, fixed=fixed))
        if fixed:
            fixed_by_job[job_id] = fixed
        result['monitors'] += 1
        last = job_id
    jobs_by_id = {str(job['job_id']): job for job in jobs}
    result['new'], result['refreshed'] = _upsert(owner_home, detected, jobs_by_id, now=current)
    with _writer(owner_home) as conn:
        _save_state(conn, 'monitor_cursor', {'after': '' if not result['partial'] else last})
    _auto_promote(paths, result, now=current, deadline=deadline, limit=max_promotions, workspace_root=workspace_root,
                  agent=agent)
    result['adoption_runs'] = _reserve_adoptions(paths, jobs_by_id, fixed_by_job, now=current, window_days=window_days,
                                                 min_rounds=min_rounds, deadline=deadline)
    return result


# LLM: pending 候选按种类优先级取一页，跳过还在退避期的；失败只记 blocked（码、次数、下次时间），候选保持 pending；
#   已固化但 uses 声明还挂起的（监控刚好在改）也在预算内重试声明。
# 函数用途: 自动固化一批 pending 候选。
def _auto_promote(paths, result, *, now, deadline, limit, workspace_root, agent=None):
    owner_home = Path(paths.owner_home_dir)
    with _reader(owner_home) as conn:
        rows = [] if conn is None else conn.execute(
            "SELECT candidate_id,kind,job_id,status,payload FROM asset_candidates WHERE status='pending' "
            "OR status IN ('auto_promoted','promoted') AND json_extract(payload,'$.uses.status')='pending' "
            "ORDER BY CASE kind WHEN 'script' THEN 0 WHEN 'skill' THEN 1 ELSE 2 END, created_at LIMIT ?",
            (limit * 4,)).fetchall()
    done = 0
    for candidate_id, kind, job_id, status, raw in rows:
        if done >= limit or time.monotonic() >= deadline:
            result['partial'] = True
            break
        payload = json.loads(raw)
        if status != 'pending':
            asset = payload.get('promoted_asset') or {}
            attempts = int((payload.get('uses') or {}).get('attempts') or 1) + 1
            uses = declare_monitor_use(owner_home, job_id, kind, asset.get('id', ''), now=now)
            if uses.get('status') == 'pending' and attempts >= 6:
                uses = {**uses, 'status': 'skipped'}
            payload['uses'] = {**uses, 'attempts': attempts}
            result['declared'] += int(uses.get('status') == 'declared')
            _commit(owner_home, candidate_id, status, status, payload, now=now)
            continue
        blocked = payload.get('blocked') or {}
        if blocked and float(blocked.get('retry_after') or 0) > now:
            continue
        done += 1
        try:
            updated = _promote(paths, kind, job_id, payload, workspace_root=workspace_root, now=now, agent=agent)
        except AssetCandidateError as exc:
            attempts = int(blocked.get('attempts') or 0) + 1
            payload['blocked'] = {'code': exc.code, 'message': str(exc)[:300], 'at': _iso(now), 'attempts': attempts,
                                  'retry_after': now + min(24, attempts) * 3600.0}
            _commit(owner_home, candidate_id, 'pending', 'pending', payload, now=now)
            result['blocked'] += 1
            continue
        except Exception as exc:  # noqa: BLE001 - 单个候选失败不能拖垮整拍，原因记在候选上。
            _LOGGER.warning('ASSET_CANDIDATE_PROMOTION_FAILED kind=%s error_type=%s', kind, type(exc).__name__)
            attempts = int(blocked.get('attempts') or 0) + 1
            payload['blocked'] = {'code': 'PROMOTION_FAILED', 'message': type(exc).__name__, 'at': _iso(now),
                                  'attempts': attempts, 'retry_after': now + min(24, attempts) * 3600.0}
            _commit(owner_home, candidate_id, 'pending', 'pending', payload, now=now)
            result['blocked'] += 1
            continue
        if _commit(owner_home, candidate_id, 'pending', 'auto_promoted', updated, now=now):
            result['promoted'] += 1
            result['declared'] += int((updated.get('uses') or {}).get('status') == 'declared')


# LLM: 在用、有会话、没有整体执行目标、监控级 uses 没有工作流的监控，返回其中每轮靠模型跑的规则编号：单任务监控 use_llm
#   不为 false 时是 ''（S3 记的规则编号）；规则监控取 use_llm 为 true、没有执行目标、规则 uses 里也没有工作流的规则。
#   纯工具规则（use_llm=false）本来就是固定执行，它跑的命令不算。空集表示不安排整理轮。
# 函数用途: 给出一个监控里可请 agent 把固定部分整理成工作流的规则编号。
def _llm_rule_ids(job) -> frozenset:
    from ..scheduler.monitor_state import monitor_declared_uses

    def workflow_in(uses):
        return any(isinstance(item, dict) and item.get('kind') == 'workflow' for item in uses)

    if job.get('status') != 'active' or not job.get('thread_id') or job.get('execution_target') is not None:
        return frozenset()
    declared = monitor_declared_uses(job)
    if workflow_in(declared['uses']):
        return frozenset()
    rules = [rule for rule in job.get('rules') or () if isinstance(rule, dict)]
    if not rules:
        return frozenset({''}) if job.get('use_llm', True) is True else frozenset()
    return frozenset(str(rule.get('id') or '') for rule in rules
                     if rule.get('use_llm') is True and rule.get('execution_target') is None
                     and not workflow_in(declared['rules'].get(str(rule.get('id') or ''), ())))


# LLM: 只算模型规则（rule_ids）里的调用。一条固定命令要在这些规则里够 min_rounds 轮，且整个观察窗口都在跑：最早一次在
#   窗口第一天内、最近一次在最后一天内。流程刚建或刚改的监控因此要攒满一个窗口才整理（用户可能还没想好）。
#   保留行的轮次换成模型规则里的轮次，样例轮换成模型规则里最近一轮（并带上那一轮的规则编号）。
# 函数用途: 把一个监控反复执行的固定命令收窄到模型规则里长期稳定在跑的那些。
def _stable_llm_commands(owner_home, job_id, rule_ids, rows, *, now, window_days, min_rounds) -> list[dict]:
    since, day = now - window_days * 86400.0, 86400.0
    rules = sorted(rule_ids)
    where = (f"job_id=? AND ended_at>=? AND ended_at<=? AND rule_id IN ({','.join('?' * len(rules))}) "
             f"AND fingerprint IN ({','.join('?' * len(rows))})")
    with _reader(owner_home, 'usage_invocations') as conn:
        if conn is None:
            return []
        stats = {fingerprint: (rounds, first, last) for fingerprint, rounds, first, last in conn.execute(
            f'SELECT fingerprint,count(DISTINCT run_id),min(started_at),max(ended_at) FROM usage_invocations '
            f'WHERE {where} GROUP BY fingerprint', (job_id, since, now, *rules, *(row['fingerprint'] for row in rows)))}
        kept = [{**row, 'rounds': stats[row['fingerprint']][0]} for row in rows
                if row['fingerprint'] in stats and stats[row['fingerprint']][0] >= min_rounds
                and stats[row['fingerprint']][1] <= since + day and stats[row['fingerprint']][2] >= now - day]
        kept.sort(key=lambda row: -row['rounds'])
        if kept:
            sample = conn.execute(
                f"SELECT run_id,rule_id FROM usage_invocations WHERE job_id=? AND ended_at>=? AND ended_at<=? "
                f"AND rule_id IN ({','.join('?' * len(rules))}) AND fingerprint=? ORDER BY ended_at DESC LIMIT 1",
                (job_id, since, now, *rules, kept[0]['fingerprint'])).fetchone()
            kept[0] = {**kept[0], 'sample_run_ids': [sample[0]] if sample else [],
                       'sample_rule_id': str(sample[1] or '') if sample else ''}
    return kept


# LLM: 每条固定命令（最多 8 条）给出模型规则（rule_ids）里窗口内的轮次数、退出码分布、工作目录，以及从一轮样例
#   生产调用里取的脱敏原命令（≤600 字；脚本按路径、命令模板按指纹对上）；样例读不到（超时、索引已清理）时只给统计。
#   工作目录只看窗口内统计：同一目录占这条命令过半调用才给（飞书 owner 根、固定项目目录）；各轮不一致（TUI 的 Gateway
#   轮次各在自己的临时目录 runs/<日期>/<编号>，会被清理）时不给目录、只给不同目录数，也不用样例轮的目录。
#   样例只查 owner 主索引（含封存段）和这一轮自己的运行归档索引（runs/<日期>/<sha256(轮次)前 24 位>，与
#   run_task_workspace_writer 同一口径，日期取开始时间前后一天），不枚举全部历史运行。命令按样例轮里的先后排。
# 函数用途: 汇总一个监控反复执行的固定命令，作为整理轮的证据。
def _production_calls(owner_home, run_id: str, started_at: float, *, deadline: float,
                      index_paths=None) -> list[dict] | None:
    from ..common.tool_output_paths import tool_output_index_paths_for_lookup
    from . import usage_store as usage

    anchor = Path(owner_home).expanduser().resolve(strict=False)
    wanted, ids, floor = frozenset({run_id.encode()}), frozenset({run_id}), float(started_at) - 300.0
    calls, marks = {}, None
    for path in tool_output_index_paths_for_lookup(Path(owner_home), index_paths=index_paths):
        if usage._sealed_before(path.name, floor):
            continue
        try:
            descriptor = os.open(path, os.O_RDONLY | getattr(os, 'O_NOFOLLOW', 0))
        except OSError:
            continue
        try:
            info = os.fstat(descriptor)
            if not stat.S_ISREG(info.st_mode) or info.st_mtime < floor:
                continue
            tracked = info.st_size >= 1024 * 1024
            rows = usage._page_rows(anchor, path, [run_id], deadline) if tracked and path.is_relative_to(anchor) else None
            if rows is None:
                start = 0
                if tracked:
                    marks = _index_marks(owner_home) if marks is None else marks
                    key = path.relative_to(anchor).as_posix() if path.is_relative_to(anchor) else str(path)
                    start, _keep = usage._scan_start(marks.get(key), info, descriptor, floor, rewind_bytes=64 * 1024)
                lines, _end = usage._scan_index_rows(descriptor, start, info.st_size, wanted, deadline=deadline)
                if lines is None:
                    return None
                rows = []
                for line in lines:
                    try:
                        rows.append(json.loads(line))
                    except ValueError:
                        continue
            for row in rows:
                _merge_call(calls, row, ids, usage)
        finally:
            os.close(descriptor)
    return sorted(calls.values(), key=lambda call: call['at'])


def _index_marks(owner_home) -> dict:
    from .asset_usage import _reader as usage_reader
    from .usage_store import _state as usage_state

    try:
        with usage_reader(owner_home) as conn:
            return usage_state(conn, 'index_marks', {}) if conn is not None else {}
    except sqlite3.Error:
        return {}


def _merge_call(calls: dict, row, wanted: frozenset, usage) -> None:
    parsed = usage._call_from_index_row(row, wanted)
    if parsed is None or not parsed[1]['call_id']:
        return
    info = parsed[1]
    call = calls.setdefault(info['call_id'], {'tool': info['tool'], 'command': '', 'cwd': '', 'at': 0.0, 'sha256': '',
                                              'path': '', 'operation_id': ''})
    call['command'] = call['command'] or info['command']
    call['cwd'] = call['cwd'] or info['cwd']
    call['at'] = call['at'] or info['at']
    operation = row.get('tool_operation') if isinstance(row.get('tool_operation'), dict) else {}
    if isinstance(operation.get('operation_id'), str) and operation['operation_id'] and not call['operation_id']:
        call['operation_id'] = operation['operation_id']
    digest = str(row.get('sha256') or '').removeprefix('sha256:')
    if len(digest) == 64 and not call['sha256']:
        call['sha256'] = digest
    if isinstance(row.get('path'), str) and row['path'] and not call['path']:
        call['path'] = row['path']


def _fixed_command_evidence(owner_home, job_id, rows, *, rule_ids, now, window_days, deadline) -> list[dict]:
    from ..common.log_redaction import redact_sensitive_text
    from ..common.tool_output_paths import tool_output_index_paths_for_lookup, tool_output_root
    from .usage_fingerprints import classify_shell_call

    rows = rows[:8]
    wanted = [row['fingerprint'] for row in rows]
    rules = sorted(rule_ids)
    window = (job_id, now - window_days * 86400.0, now, *rules, *wanted)
    where = (f"job_id=? AND ended_at>=? AND ended_at<=? AND rule_id IN ({','.join('?' * len(rules))}) "
             f"AND fingerprint IN ({','.join('?' * len(wanted))})")
    codes, dirs, started = {}, {}, None
    sample = rows[0]['sample_run_ids'][0] if rows[0]['sample_run_ids'] else ''
    with _reader(owner_home, 'usage_invocations') as conn:
        if conn is not None:
            for fingerprint, code, count in conn.execute(
                    f'SELECT fingerprint,exit_code,count(*) FROM usage_invocations WHERE {where} GROUP BY fingerprint,exit_code',
                    window):
                codes.setdefault(fingerprint, {})['none' if code is None else str(code)] = count
            try:
                for fingerprint, cwd, count in conn.execute(
                        f"SELECT fingerprint,cwd,count(*) FROM usage_invocations WHERE {where} AND cwd!='' "
                        'GROUP BY fingerprint,cwd ORDER BY count(*) DESC', window):
                    dirs.setdefault(fingerprint, []).append((cwd, count))
            except sqlite3.Error:
                pass  # 早期构建的表没有 cwd 列，只少给目录。
            found = conn.execute('SELECT started_at FROM usage_rounds WHERE run_id=?', (sample,)).fetchone() if sample else None
            started = float(found[0]) if found else None
    texts, order, calls = {}, {}, None
    if started is not None:
        key = hashlib.sha256(sample.encode('utf-8')).hexdigest()[:24]
        own = {tool_output_root(Path(owner_home) / 'runs' / datetime.fromtimestamp(started + shift).date().isoformat() / key
                                / 'work') / 'index.jsonl' for shift in (-86400.0, 0.0, 86400.0)}
        paths = [*tool_output_index_paths_for_lookup(owner_home, include_history=False),
                 *sorted(path for path in own if path.is_file())]
        calls = _production_calls(owner_home, sample, started, deadline=deadline, index_paths=paths)
    for call in calls or ():
        if not call['command']:
            continue
        record = classify_shell_call(call['command'], cwd=call['cwd'], workspace_root=call['cwd'])[0]
        for row in rows:
            same = record['path'] == row['path'] if row['kind'] == 'script' else record['fingerprint'] == row['fingerprint']
            if same and record['kind'] == row['kind'] and row['fingerprint'] not in texts:
                texts[row['fingerprint']] = redact_sensitive_text(call['command'])[:600]
                order[row['fingerprint']] = len(order)
    rows = sorted(rows, key=lambda row: order.get(row['fingerprint'], len(rows)))
    result = []
    for row in rows:
        seen = dirs.get(row['fingerprint'], [])
        stable = bool(seen) and seen[0][1] * 2 > sum(count for _cwd, count in seen)
        result.append({'kind': row['kind'], 'path': row['path'], 'rounds': row['rounds'],
                       'exit_codes': codes.get(row['fingerprint'], {}), 'command': texts.get(row['fingerprint'], ''),
                       'working_dir': seen[0][0] if stable else '', 'working_dirs': len(seen)})
    return result


_ADOPTION_STEPS = (
    '做法：先 schedule get 看这个监控，确认这些命令确实是每轮固定要跑的部分；是的话用 workflows save 建工作流并带 '
    'description 发布：每条命令一个 tool_call 步骤（run_command，原命令；上面给了工作目录的写进 working_dir），'
    '靠退出码判断的写 ok_exit_codes（如 [0,10]），后续步骤需要时用 condition 按 return_code 分支；'
    'descriptor.io_contract 的 outputs 只写最后一步真有的输出键（run_command 步骤有 return_code、stdout、stderr），'
    '不确定就留空，写了没有的键每轮都会按失败记录；'
    '再 schedule update 这个监控：prompt 改成每轮先 '
    'workflows run 这个工作流，再按结果做原来需要模型判断的部分（工作流失败时按原步骤手工补做并说明），uses 加上这个工作流，'
    '同时给出新的完整 description。不要为了验证额外运行有副作用的命令（可用 workflows preview）。'
    '命令里每轮会变的值（IP、时间、编号等）不能写死在步骤里，工作流目前不能把这类值代入 run_command 命令，'
    '这样的命令留在 prompt 里照旧由模型执行。这些命令其实每轮不同或只是临时排查时不用整理。\n'
    '这一轮不要执行这个监控原来的巡检业务。最后用一两句话说明改了什么；没有整理就说明原因。')


# LLM: 整理轮的提示词由宿主写定：逐条列出证据（原命令，取不到时给脚本路径或命令模板；工作目录、轮次数、退出码分布），
#   再写做法。工作目录各轮不同时写明不同目录数，并要求步骤不写 working_dir、命令里的目录用绝对路径。
#   命令已脱敏且每条最多 600 字、最多 8 条。
# 函数用途: 生成整理轮的提示词。
def _adoption_prompt(job, commands) -> str:
    job_id = str(job['job_id'])
    lines = []
    for index, item in enumerate(commands, 1):
        codes = '，'.join(f'{code}:{count} 次' for code, count in sorted(item['exit_codes'].items())) or '未知'
        text = item['command'] or (f"（最近一轮里没取到原命令，{'脚本' if item['kind'] == 'script' else '命令模板'} "
                                   f"{item['path']}）")
        where = item['working_dir'] or (
            f"各轮不同（{item['working_dirs']} 个，多是每轮自己的临时目录，过后会被清理），步骤不要写 working_dir，"
            '命令用到的目录写成绝对路径' if item['working_dirs'] > 1 else '未知')
        lines.append(f"{index}. {text}\n   工作目录：{where}；最近 {item['rounds']} 轮都在跑；退出码分布：{codes}")
    return (f"这一轮不是常规巡检，是宿主安排的整理轮，不需要用户确认：监控「{job.get('name') or job_id}」（job_id={job_id}）"
            '最近每轮都在跑下面这些同样的固定命令，请把它们整理成工作流，让监控以后每轮调用这个工作流。\n'
            + '\n'.join(lines) + '\n\n' + _ADOPTION_STEPS)


# LLM: 预约走与 owner agent 同一套调度写对象：原 owner 账本与配额、可重放历史索引（预约前对账旧副本要用）、全局到期
#   索引（Gateway 据此到点派发这一轮）。只读入口 monitor_state._resolve_repository 没有后两者，不能用来预约。
# 函数用途: 打开一个 owner 可写的调度账本。
def _owner_scheduler(paths):
    from ..scheduler import SchedulerDueIndex, SchedulerRepository
    from ..user_space.owner_quota import owner_quota_enforcer_from_policy

    owner_home = Path(paths.owner_home_dir)
    return SchedulerRepository(paths.owner_scheduler_dir, owner_provider=paths.owner_provider,
                               owner_kind=paths.owner_kind, owner_id=paths.owner_id, due_owner_id=owner_home.name,
                               quota_enforcer=owner_quota_enforcer_from_policy(owner_home),
                               due_index=SchedulerDueIndex(Path(paths.global_index_dir) / 'scheduler_due.sqlite3'))


# LLM: 整理轮是监控自己的一轮（调度账本预约，trigger=workflow_adoption，与 failure_investigation 同形）：带监控创建人的
#   身份、在监控所在会话执行、结果按监控原通知方式回报，所以 agent 能用 schedule update 改这个监控。内部无任务的唤醒
#   回合没有会话和发起人身份，改不了监控（E2E 两个通道都是 CHANNEL_ACTOR_IDENTITY_INVALID）。多规则监控用样例轮的规则。
# 函数用途: 为监控预约一轮整理轮，返回运行编号；本函数不运行模型。
def _reserve_adoption_run(paths, job, commands, *, rule_id, now) -> str:
    run = _owner_scheduler(paths).reserve_adoption_run(str(job['job_id']), rule_id=rule_id if job.get('rules') else '',
                                                       prompt=_adoption_prompt(job, commands), now=now)
    return str(run['run_id'])


# LLM: 同一监控同一批固定命令（模型规则里长期稳定的指纹集合的哈希）只安排一次整理轮；失败或一条原命令都没读到（样例读
#   超时、索引已清理）最多试 3 次，第 3 次没读到原命令也照排（只带统计）。监控正在跑（有活动运行）或状态刚变时记 busy，
#   不占次数，下一拍再试；正在影子试运行的监控先不整理。状态在 asset_candidate_state 的 adoption 键，只保留在用监控的
#   条目；状态只读取出，本拍有变化或有要清掉的条目才开写事务。每拍最多排 limit 个，超时留到下一拍。
# 函数用途: 为可整理成工作流的监控预约整理轮，返回本拍预约的数量。
def _reserve_adoptions(paths, jobs_by_id, fixed_by_job, *, now, window_days, min_rounds, deadline,
                       limit=2) -> int:
    from ..scheduler.repository import SchedulerConflictError
    from ..scheduler.schedule import ScheduleValidationError

    owner_home = Path(paths.owner_home_dir)
    with _reader(owner_home, 'asset_candidate_state') as conn:
        state = _state(conn, 'adoption', {}) if conn is not None else {}
    changed, sent = {}, 0
    for job_id, rows in sorted(fixed_by_job.items()):
        if sent >= limit or time.monotonic() >= deadline:
            break
        job = jobs_by_id.get(job_id) or {}
        rule_ids = _llm_rule_ids(job)
        rows = _stable_llm_commands(owner_home, job_id, rule_ids, rows, now=now, window_days=window_days,
                                    min_rounds=min_rounds) if rule_ids else []
        if not rows:
            continue
        signature = hashlib.sha256('\0'.join(sorted(row['fingerprint'] for row in rows)).encode()).hexdigest()
        entry = state.get(job_id) if isinstance(state.get(job_id), dict) else {}
        same = entry.get('signature') == signature
        if same and (entry.get('status') == 'sent' or int(entry.get('attempts') or 0) >= 3):
            continue
        previous = int(entry.get('attempts') or 0) if same else 0
        entry = {'signature': signature, 'attempts': previous + 1, 'at': _iso(now)}
        try:
            commands = _fixed_command_evidence(owner_home, job_id, rows, rule_ids=rule_ids, now=now,
                                               window_days=window_days, deadline=deadline)
            if entry['attempts'] < 3 and not any(command['command'] for command in commands):
                entry.update(status='deferred')
            else:
                entry.update(status='sent', run_id=_reserve_adoption_run(
                    paths, job, commands, rule_id=rows[0].get('sample_rule_id') or sorted(rule_ids)[0], now=now))
                sent += 1
        except (SchedulerConflictError, ScheduleValidationError) as exc:
            entry.update(status='busy', attempts=previous, error_type=type(exc).__name__)
        except Exception as exc:  # noqa: BLE001 - 预约失败只记录，下拍有限重试，不影响候选和修复。
            entry.update(status='failed', error_type=type(exc).__name__)
        changed[job_id] = entry
    if changed or any(key not in jobs_by_id for key in state):
        with _writer(owner_home) as conn:
            current = _state(conn, 'adoption', {})
            current.update(changed)
            _save_state(conn, 'adoption', {key: value for key, value in current.items() if key in jobs_by_id})
    return sent


# LLM: 与使用账同一刷新间隔（asset_usage_refresh_seconds，0 关闭）；到期戳在本模块状态表：先只读查戳，未到期零写入，
#   到期时在写事务里复核并先写戳（RunSummaryIndex 原锁下的 CAS 认领，跨进程只有一个推进者），再跑候选与修复两片。
#   任何异常只返回结构化结果，不影响所在维护拍；绝不调用模型。
# 函数用途: 间隔到期时为一个 owner 推进候选检测、自动固化与修复任务（Gateway owner 维护拍与 CLI 维护入口调用）。
def refresh_owner_asset_candidates(agent, home, *, now=None) -> dict:
    current = time.time() if now is None else float(now)
    try:
        window_days, min_rounds, interval = promotion_settings(agent)
        if type(interval) not in (int, float) or not interval > 0:
            return {'executed': False, 'reason': 'disabled'}
        owner_home = Path(home.owner_home_dir)
        with _reader(owner_home, None) as conn:
            if conn is None:
                return {'executed': False, 'reason': 'no_store'}
            last = None
            try:
                row = conn.execute("SELECT payload FROM asset_candidate_state WHERE key='refresh'").fetchone()
                last = json.loads(row[0]).get('at') if row else None
            except sqlite3.Error:
                last = None
        if type(last) is float and 0 <= current - last < interval:
            return {'executed': False, 'reason': 'not_due'}
        with _writer(owner_home) as conn:
            last = _state(conn, 'refresh', {}).get('at')
            if type(last) is float and 0 <= current - last < interval:
                return {'executed': False, 'reason': 'not_due'}
            _save_state(conn, 'refresh', {'at': current})
        result = run_owner_asset_candidates(home, now=current, window_days=window_days, min_rounds=min_rounds,
                                            agent=agent)
        result['repairs'] = scan_owner_repairs(home, now=current, agent=agent)
        return result
    except Exception as exc:  # noqa: BLE001 - 候选/修复故障不能拖垮所在维护拍。
        _LOGGER.warning('ASSET_CANDIDATE_REFRESH_FAILED error_type=%s', type(exc).__name__)
        return {'executed': False, 'reason': 'asset_candidates_unavailable', 'error_type': type(exc).__name__}


# ---------------------------------------------------------------------------------------------------------------------
# E3：资产修复任务
# ---------------------------------------------------------------------------------------------------------------------


# LLM: 每个 (资产, 版本) 一条任务：首次 INSERT 写入失败上下文（run、步骤、错误码与脱敏错误，≤500 字）；同版本再次失败只
#   累加次数并更新最近一次上下文，不新建任务。返回 (任务视图, 是否新建)。
# 函数用途: 登记一个资产版本需要修复。
def note_repair_needed(owner_home, *, kind, asset_id, version, run_id, step_id='', error_code='', error_message='',
                       workflow_id='', thread_id='', now=None) -> tuple[dict, bool]:
    from ..common.log_redaction import redact_sensitive_text

    if kind not in ('script', 'workflow') or not asset_id:
        raise ValueError('INVALID_SCHEMA: 修复任务只接受 script 或 workflow 资产')
    current = time.time() if now is None else float(now)
    version = str(version)
    repair_id = repair_id_of(kind, asset_id, version)
    failure = {'run_id': str(run_id), 'step_id': str(step_id or ''), 'error_code': str(error_code or '')[:128],
               'error_message': redact_sensitive_text(str(error_message or ''))[:500],
               'workflow_id': str(workflow_id or ''), 'at': _iso(current)}
    with _writer(owner_home) as conn:
        row = conn.execute('SELECT payload,status FROM asset_repairs WHERE repair_id=?', (repair_id,)).fetchone()
        if row is None:
            payload = {'failure': failure, 'first_failure': failure, 'occurrences': 1, 'thread_id': thread_id,
                       'wake': {'status': 'not_sent', 'attempts': 0}, 'validation': None, 'fix_version': None}
            conn.execute('INSERT INTO asset_repairs VALUES(?,?,?,?,?,?,?,?)',
                         (repair_id, kind, asset_id, version, 'open', current, current,
                          json.dumps(payload, ensure_ascii=False, allow_nan=False)))
            created = True
        else:
            payload = json.loads(row[0])
            if payload.get('failure', {}).get('run_id') != failure['run_id']:
                payload['occurrences'] = int(payload.get('occurrences') or 0) + 1
                payload['failure'] = failure
                conn.execute('UPDATE asset_repairs SET payload=?,updated_at=? WHERE repair_id=?',
                             (json.dumps(payload, ensure_ascii=False, allow_nan=False), current, repair_id))
            created = False
    return {'repair_id': repair_id, 'kind': kind, 'asset_id': asset_id, 'version': version,
            'status': 'open' if created else row[1], **payload}, created


# LLM: 只读；按状态过滤、创建时间倒序，最多 100 条。
# 函数用途: 列出本 owner 的修复任务。
def list_repairs(owner_home, *, status='open', limit=50) -> list[dict]:
    if status not in ('open', 'closed', 'all') or type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('INVALID_SCHEMA: status 只能是 open、closed、all，limit 1–100')
    with _reader(owner_home, 'asset_repairs') as conn:
        rows = [] if conn is None else conn.execute(
            'SELECT repair_id,kind,asset_id,version,status,created_at,updated_at,payload FROM asset_repairs'
            + ('' if status == 'all' else ' WHERE status=?') + ' ORDER BY created_at DESC LIMIT ?',
            ((limit,) if status == 'all' else (status, limit))).fetchall()
    return [{'repair_id': row[0], 'kind': row[1], 'asset_id': row[2], 'version': row[3], 'status': row[4],
             'created_at': _iso(row[5]), 'updated_at': _iso(row[6]), **json.loads(row[7])} for row in rows]


# LLM: 版本号统一用版本历史的最新发布版本（与工作流运行的 definition_version 同一编号，无锁只读）；没有历史记录的旧资产
#   退回 Store revision 并加 r 前缀，两种编号不会互相误判相等；资产不存在返回空串。
# 函数用途: 读取资产当前版本号（字符串）。
def _current_version(owner_home, kind, asset_id) -> str:
    from .revision_history import peek_latest_version

    latest = peek_latest_version(owner_home, kind, asset_id)
    if latest and latest.get('version'):
        return str(latest['version'])
    if kind == 'skill':
        meta = _skill_meta(Path(owner_home), asset_id)
        return f"r{meta.get('revision', 1)}" if meta else ''
    if kind == 'script':
        from .script_store import ScriptStore

        record = ScriptStore(owner_home).get_script(asset_id)
        return f"r{record.get('revision', 0)}" if record else ''
    from .workflow_store import WorkflowStore

    record = WorkflowStore(owner_home).get_workflow(asset_id)
    return f'r{record.descriptor.revision}' if record is not None else ''


# LLM: 副作用全部被挡的复核：工作流按当前正式定义完整解码（同一 codec）并检查每个脚本步骤引用的固定脚本存在；固定脚本只取
#   当前代码，python3 用 compile 做语法检查、shell 只检查非空，不执行任何脚本、网络或工具。返回 (是否通过, 说明)。
# 函数用途: 修复后不执行地复核资产当前版本。
def _validate_without_side_effects(owner_home, kind, asset_id) -> tuple[bool, str]:
    from .script_store import ScriptStore

    store = ScriptStore(owner_home)
    if kind == 'script':
        return _script_check(store, asset_id)
    from .asset_dependents import preview_workflow_analysis_skills
    from .workflow_store import WorkflowStore

    record = WorkflowStore(owner_home).get_workflow(asset_id)
    if record is None:
        return False, 'ASSET_NOT_FOUND'
    for step in record.steps:
        if step.script_id:
            ok, note = _script_check(store, step.script_id)
            if not ok:
                return False, f'{step.step_id}: {note}'
    try:
        # 预览只解析分析步骤引用的 skill，不执行脚本/模型、不建运行账本。
        preview_workflow_analysis_skills(owner_home, record)
    except Exception as exc:  # noqa: BLE001 - 预览失败即复核不通过，原因只记类型。
        return False, f'PREVIEW_FAILED: {type(exc).__name__}'
    return True, 'ok'


# LLM: 只取固定脚本当前代码做静态检查：python3 编译语法、其它解释器只要求非空；不执行。
# 函数用途: 不执行地检查一个固定脚本，返回 (是否通过, 说明)。
def _script_check(store, script_id) -> tuple[bool, str]:
    record = store.get_script(script_id)
    if record is None:
        return False, f'SCRIPT_MISSING: {script_id}'
    code = record.get('code') or ''
    if not code.strip():
        return False, f'EMPTY_CODE: {script_id}'
    if record.get('interpreter') == 'python3':
        try:
            compile(code, str(record.get('entrypoint') or 'main.py'), 'exec', dont_inherit=True)
        except (SyntaxError, ValueError) as exc:
            return False, f'SYNTAX_ERROR: {script_id}: {type(exc).__name__}'
    return True, 'ok'


# LLM: 关闭只在 agent 已发布新版本（当前版本 ≠ 任务版本）且不执行地复核通过时发生；复核不过保持 open 并记录原因。
#   描述历史不在这里写：修复版本经工具发布时已按 R2 带了描述。CAS 只改 open 的任务。
# 函数用途: 复核并关闭一个修复任务（维护拍自动调用，也可由服务直接调用）。
def close_repair(owner_home, repair_id, *, actor='agent', now=None) -> dict:
    current = time.time() if now is None else float(now)
    owner_dir = _root(owner_home)
    with _reader(owner_dir, 'asset_repairs') as conn:
        row = None if conn is None else conn.execute(
            'SELECT kind,asset_id,version,status,payload FROM asset_repairs WHERE repair_id=?', (repair_id,)).fetchone()
    if row is None:
        raise AssetCandidateError('REPAIR_NOT_FOUND', f'修复任务不存在：{repair_id}')
    kind, asset_id, version, status, raw = row
    if status != 'open':
        return {'repair_id': repair_id, 'status': status}
    fixed = _current_version(owner_dir, kind, asset_id)
    if not fixed or fixed == version:
        raise AssetCandidateError('REPAIR_FIX_NOT_PUBLISHED', f'{kind} {asset_id} 还没有发布修复版本（当前 {fixed or "缺失"}）')
    ok, note = _validate_without_side_effects(owner_dir, kind, asset_id)
    payload = json.loads(raw)
    payload['validation'] = {'ok': ok, 'note': note, 'version': fixed, 'at': _iso(current), 'side_effects': 'blocked',
                             'actor': _actor(actor)[1]}
    payload['fix_version'] = fixed
    with _writer(owner_dir) as conn:
        conn.execute("UPDATE asset_repairs SET status=?,updated_at=?,payload=? WHERE repair_id=? AND status='open'",
                     ('closed' if ok else 'open', current, json.dumps(payload, ensure_ascii=False, allow_nan=False),
                      repair_id))
    return {'repair_id': repair_id, 'status': 'closed' if ok else 'open', 'validation': payload['validation']}


# LLM: 从工作流运行列表投影（只读）取窗口内 failed/paused_for_resume 的运行，已看过的 run 记在状态表（有界 512 个）不重读；
#   需要修复的步骤：脚本步骤登记脚本当前版本，其它步骤登记工作流运行时的定义版本。新任务尝试唤醒（见 _wake_repair），
#   已有 open 任务检查是否已发布修复并自动复核关闭。全程有界、不调用模型。
# 函数用途: 为一个 owner 推进一片修复任务的发现、唤醒与关闭。
def scan_owner_repairs(home, *, now=None, agent=None, lookback_days=2, max_runs=64) -> dict:
    current = time.time() if now is None else float(now)
    paths = _home(home)
    owner_home = Path(paths.owner_home_dir)
    result = {'scanned': 0, 'created': 0, 'woken': 0, 'closed': 0}
    with _writer(owner_home) as conn:
        seen = list(_state(conn, 'repair_seen_runs', []))
    since = current - lookback_days * 86400.0
    found = [(run_id, None) for run_id in _failed_workflow_runs(owner_home, since=since, limit=max_runs, skip=set(seen))]
    found += _failed_target_runs(owner_home, since=since, limit=max_runs, skip=set(seen))
    for run_id, script_id in found:
        seen.append(run_id)
        result['scanned'] += 1
        tasks = (_repairs_from_run(owner_home, run_id, now=current) if script_id is None
                 else _repairs_from_target_run(paths, run_id, script_id, now=current))
        for task, created in tasks:
            if created:
                result['created'] += 1
                result['woken'] += int(_wake_repair(paths, task, agent=agent, now=current))
    with _writer(owner_home) as conn:
        _save_state(conn, 'repair_seen_runs', seen[-512:])
    for task in list_repairs(owner_home, status='open', limit=50):
        if task.get('wake', {}).get('status') == 'failed' and int(task['wake'].get('attempts') or 0) < 3:
            result['woken'] += int(_wake_repair(paths, task, agent=agent, now=current))
        try:
            if close_repair(owner_home, task['repair_id'], now=current)['status'] == 'closed':
                result['closed'] += 1
        except AssetCandidateError:
            continue
    return result


# LLM: 只读运行列表投影（mode=ro），库不存在返回空；按开始时间升序取窗口内的失败/暂停运行。
# 函数用途: 列出最近需要检查修复标记的工作流运行编号。
def _failed_workflow_runs(owner_home, *, since, limit, skip) -> list[str]:
    from ..io.sqlite_pool import open_budgeted_sqlite

    path = Path(owner_home) / 'data' / 'workflow_run_index.sqlite3'
    try:
        if not stat.S_ISREG(path.lstat().st_mode):
            return []
    except OSError:
        return []
    try:
        with closing(open_budgeted_sqlite(path, path.as_uri() + '?mode=ro', uri=True, timeout=1)) as conn:
            rows = conn.execute("SELECT run_id FROM runs WHERE status IN ('failed','paused_for_resume') AND sort_time<=? "
                                'ORDER BY sort_time DESC, run_id LIMIT ?', (-since, limit + len(skip))).fetchall()
    except sqlite3.Error:
        return []
    return [row[0] for row in rows if row[0] not in skip][:limit]


# LLM: 执行目标是固定脚本的监控由 scripts 工具直接跑，needs_repair 只落在调度运行的 structured_result；S3 已把这些
#   轮次记进 usage_rounds（coverage=target），这里只读其中窗口内的 run 编号（有界、跳过已看过的）。
# 函数用途: 列出最近需要检查修复标记的固定脚本目标运行，返回 [(run_id, script_id)]。
def _failed_target_runs(owner_home, *, since, limit, skip) -> list[tuple[str, str]]:
    targets = {}
    for job in _monitors(owner_home):
        target = job.get('execution_target') if type(job.get('execution_target')) is dict else {}
        if target.get('kind') == 'script' and target.get('asset_id'):
            targets[str(job['job_id'])] = str(target['asset_id'])
    if not targets:
        return []
    with _reader(owner_home, 'usage_rounds') as conn:
        rows = [] if conn is None else conn.execute(
            'SELECT run_id,job_id FROM usage_rounds WHERE ended_at>=? AND job_id IN (%s) ORDER BY ended_at DESC LIMIT ?'
            % ','.join('?' * len(targets)), (since, *targets, limit + len(skip))).fetchall()
    return [(run_id, targets[job_id]) for run_id, job_id in rows if run_id not in skip][:limit]


# LLM: 经 S3 的调度历史精确查询读运行终态；structured_result.needs_repair 为真才登记（脚本当前版本）。
# 函数用途: 由一次固定脚本目标运行生成修复任务，返回 [(任务, 是否新建)]。
def _repairs_from_target_run(paths, run_id, script_id, *, now) -> list[tuple[dict, bool]]:
    from .usage_store import _terminal_run

    try:
        run, _authoritative = _terminal_run(paths, run_id)
    except Exception:  # noqa: BLE001 - 读不到的运行跳过，不影响其它运行。
        return []
    # 已交给本轮模型的修复不能再由历史扫描发起一次独立唤醒。
    if (run or {}).get('script_repair'):
        return []
    outcome = (run or {}).get('structured_result')
    if type(outcome) is not dict or outcome.get('needs_repair') is not True:
        return []
    owner_home = Path(paths.owner_home_dir)
    return [note_repair_needed(owner_home, kind='script', asset_id=script_id,
                               version=_current_version(owner_home, 'script', script_id) or '0', run_id=run_id,
                               error_code=str(outcome.get('error_code') or ''),
                               error_message=str(outcome.get('error') or outcome.get('stderr') or ''), now=now)]


# LLM: 读一次运行记录；需要修复的步骤去重后各登记一次（脚本步骤记脚本当前版本，其它记工作流定义版本）。
# 函数用途: 由一次工作流运行生成修复任务，返回 [(任务, 是否新建)]。
def _repairs_from_run(owner_home, run_id, *, now) -> list[tuple[dict, bool]]:
    from ..workflows.run_store import WorkflowRunStore

    try:
        run = WorkflowRunStore(owner_home).load_run(run_id)
    except Exception:  # noqa: BLE001 - 读不到的运行跳过，不影响其它运行。
        return []
    if getattr(run, 'ephemeral_debug', False):
        return []
    found, done = [], set()
    for step in run.steps:
        if not step.needs_repair:
            continue
        if step.script_id:
            key = ('script', step.script_id, _current_version(owner_home, 'script', step.script_id) or '0')
        else:
            version = run.definition_version if run.definition_version is not None else _current_version(
                owner_home, 'workflow', run.workflow_id)
            key = ('workflow', run.workflow_id, str(version or '0'))
        if not key[1]:
            continue
        if key in done:
            continue
        done.add(key)
        found.append(note_repair_needed(owner_home, kind=key[0], asset_id=key[1], version=key[2], run_id=run_id,
                                        step_id=step.step_id, error_code=step.error_code,
                                        error_message=step.error_message, workflow_id=run.workflow_id, now=now))
    return found


# LLM: 与后台空闲维护（conversation/background_idle_maintenance._idle_host）同一取法：同 owner 才沿用 agent 的已解析
#   配置，外部（飞书 scoped）owner 用本人的默认规范路径，绝不继承 Gateway 本主路径；会话库必须落在本 owner 根下，
#   只读打开（initialize=False），唤醒仍走原账本与原锁。
# 函数用途: 打开一个 owner 自己的会话库，供修复唤醒使用。
def _owner_conversation_store(paths, agent):
    from types import SimpleNamespace

    from ..conversation.store import ConversationStore
    from ..user_space.owner_resolver import owner_identity_from_config, owner_identity_from_owner_id
    from ..user_space.runtime_paths import resolve_runtime_paths_for_agent

    config = getattr(agent, 'config', None)
    same_owner = config is not None and owner_identity_from_config(config) == owner_identity_from_owner_id(paths.owner_id)
    owner_root = Path(paths.owner_home_dir).resolve()
    root = resolve_runtime_paths_for_agent(config if same_owner else SimpleNamespace(), owner_root, paths).paths[
        'conversation_workspace']
    if not Path(root).resolve().is_relative_to(owner_root):
        raise ValueError('ASSET_REPAIR_OWNER_STORE_MISMATCH: 会话库不在本 owner 根下')
    return ConversationStore(root, initialize=False, compact_root=paths.owner_compact_dir)


# LLM: 来源会话：执行目标就是该资产（或该工作流）的监控优先，其次 uses 声明了它的监控；都没有返回空串。
# 函数用途: 为修复任务找一个应被唤醒的监控会话。
def _repair_thread(owner_home, task) -> str:
    workflow_id = (task.get('failure') or {}).get('workflow_id') or ''
    wanted = {(task['kind'], task['asset_id'])} | ({('workflow', workflow_id)} if workflow_id else set())
    fallback = ''
    for job in _monitors(owner_home):
        if not job.get('thread_id'):
            continue
        target = job.get('execution_target') if type(job.get('execution_target')) is dict else {}
        if (target.get('kind'), target.get('asset_id')) in wanted:
            return str(job['thread_id'])
        refs = {(ref.get('kind'), ref.get('id')) for ref in (job.get('uses') or ()) if type(ref) is dict}
        if not fallback and refs & wanted:
            fallback = str(job['thread_id'])
    return fallback


# LLM: 复用调度/后台同一唤醒机制：在本 owner 会话库里对来源监控的会话发一条去重唤醒（dedupe_key=asset-repair:<编号>），
#   与治理复核等系统通知同形：不带 root_task_id（修复编号不是会话任务，带上会让后台按任务恢复发起人身份而拒绝运行），
#   修复编号只在 metadata.asset_repair 里；
#   未知原因由后台主代理按结构化事件恢复。没有来源会话时不唤醒（任务保持 open，可从列表看到）；失败只记原因，
#   维护拍最多再试 3 次。只写唤醒账，不运行模型。
# 函数用途: 唤醒 owner 的 agent 处理一个修复任务，返回是否已发出唤醒。
def _wake_repair(paths, task, *, agent, now) -> bool:
    owner_home = Path(paths.owner_home_dir)
    thread_id = task.get('thread_id') or _repair_thread(owner_home, task)
    wake = dict(task.get('wake') or {})
    if not thread_id:
        wake.update(status='no_thread')
        _save_repair_wake(owner_home, task['repair_id'], wake, thread_id, now)
        return False
    wake['attempts'] = int(wake.get('attempts') or 0) + 1
    try:
        store = _owner_conversation_store(paths, agent)
        failure = task.get('failure') or {}
        signal = store.wakes.raise_signal({
            'thread_id': thread_id, 'urgency': 'normal',
            'reason': _REPAIR_WAKE_REASON, 'dedupe_key': f"asset-repair:{task['repair_id']}", 'now': now,
            'summary': f"{_KIND_LABELS.get(task['kind'], task['kind'])} {task['asset_id']} v{task['version']} 运行需要修复："
                       f"{failure.get('error_code') or '步骤失败'}",
            'metadata': {'asset_repair': {key: task.get(key) for key in ('repair_id', 'kind', 'asset_id', 'version')}
                         | {'failure': failure},
                         'next_action': ('只读核查失败上下文。用到该资产的监控都开了 allow_self_repair 时，直接修复并发布新版本'
                                         '（R2：逻辑改动须同时更新描述），发布后系统会在不执行副作用的前提下复核并关闭任务；'
                                         '否则不要改它：把诊断和修改方案（改哪里、为什么、改后效果）写进本轮结果告诉用户，等用户同意。'
                                         '不要另建绕过用的新资产，不要重跑原业务副作用。')}})
        wake.update(status='sent', wake_signal_id=str(getattr(signal, 'wake_signal_id', '') or ''), at=_iso(now))
        woken = True
    except Exception as exc:  # noqa: BLE001 - 唤醒失败只记录，任务保持 open，下拍有限重试。
        wake.update(status='failed', error_type=type(exc).__name__)
        woken = False
    _save_repair_wake(owner_home, task['repair_id'], wake, thread_id, now)
    return woken


# LLM: 只改 payload 里的唤醒信息与来源会话。
# 函数用途: 保存一个修复任务的唤醒结果。
def _save_repair_wake(owner_home, repair_id, wake, thread_id, now) -> None:
    with _writer(owner_home) as conn:
        row = conn.execute('SELECT payload FROM asset_repairs WHERE repair_id=?', (repair_id,)).fetchone()
        if row is None:
            return
        payload = json.loads(row[0])
        payload.update(wake=wake, thread_id=thread_id)
        conn.execute('UPDATE asset_repairs SET payload=?,updated_at=? WHERE repair_id=?',
                     (json.dumps(payload, ensure_ascii=False, allow_nan=False), now, repair_id))
