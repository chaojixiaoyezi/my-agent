# LLM: 线程快照只有唯一文件；内容损坏在原锁内修复且只记原因码，安全路径仍拒绝；截断字段不从文案推断。
# 模块用途: 冻结人格前缀并展示期间行变化；坏缓存不阻断回合，截断窗口移出不当作撤销。
from __future__ import annotations

import copy
import errno
import json
import logging
import os
import stat
import threading
from collections import OrderedDict
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

from ..capability.agents_source_network import source_request_budget
from ..common.cache_freshness import cache_entry_trustworthy
from ..common.json_io import locked_json_path, write_private_text_file_atomic_unlocked
from ..common.nofollow_fs import ensure_private_dir
from ..common.opaque_id import validate_path_segment
from ..user_space.owner_quota import OwnerQuotaAdmission, OwnerQuotaChange

# 动态人格行变化总字符预算；超出仅给数量，避免尾巴吞掉窗口。
PERSONA_UPDATES_MAX_CHARS = 4000
# 三个合法 2 MiB 人格文件经 JSON 转义与元数据包裹后的有界读回上限。
_MAX_PERSONA_SNAPSHOT_BYTES = 36 * 1024 * 1024
# 线程人格快照内存缓存最大条目数上限。
_SNAPSHOT_CACHE_MAX_ENTRIES = 4096
_SNAPSHOT_CACHE: OrderedDict[tuple[object, ...], dict[str, Any]] = OrderedDict()
_SNAPSHOT_CACHE_LOCK = threading.Lock()


# LLM: 只接受已提交线程的代次/所选档案与实际协议；候选模型或候选压缩不能产生新 epoch。
# 类用途: 保存本次准备的线程断点，不持有 Store、凭据或正文，允许容量投影安全复制。
@dataclass(frozen=True)
class ThreadPersonaScope:
    thread_id: str
    compact_generation: int
    model_profile_id: str
    protocol: tuple[str, str]


# LLM: 安全渲染段与截断集合来自同一次Repository snapshot；只有结构字段决定删除资格，不解析正文。
#   persona_epoch 记录渲染时读到的人格失效代次（清理迁移会推进它），冻结写入在锁内核对。
# 类用途: 携带当前人格展示、不完整target与渲染时的失效代次，供线程冻结和变化计算同源消费。
@dataclass(frozen=True)
class RenderedPersonaSections:
    sections: dict[str, str]
    truncated_targets: frozenset[str]
    # None 表示调用方未提供代次（旧路径/测试构造），冻结时不核对；提供时与持久代次不一致即拒绝写。
    persona_epoch: int | None = None
    agents_source_metadata: dict | None = None
    # 未读到正文的 target 不能确认一次有效的前缀刷新。
    unavailable_targets: frozenset[str] = frozenset()


# LLM: 主/子/后台渲染安全点共用，只加载线程元数据，不读消息；缺线程保持一次性准备语义。
# 函数用途: 从运行参数绑定真实线程事实，候选投影复用该值，不读取候选配置来刷新快照。
def thread_persona_scope(agent: object, params: object) -> ThreadPersonaScope | None:
    attrs = getattr(params, "task_attributes", None)
    thread_id = str(attrs.get("conversation_thread_id") or "").strip() if isinstance(attrs, dict) else ""
    store = getattr(agent, "conversation_store", None)
    if not thread_id or store is None:
        return None
    thread = store.threads.load(thread_id)
    if thread is None:
        return None
    protocol = getattr(params, "tool_protocol_snapshot", None)
    return ThreadPersonaScope(thread_id, thread.compact_generation, thread.model_profile_id,
                              (str(getattr(agent.config, "model_backend", "") or ""), str(getattr(protocol, "source_protocol", ""))))


# LLM: 路径只由已校验线程 ID 派生，拒绝符号链接；目录/文件私有创建，不向线程 JSON 塞正文。
# 函数用途: 在 owner 的 persona/thread_prefix 下确定唯一快照地址，防止跨 owner 或跨目录读写。
def _snapshot_path(home: Path, thread_id: str) -> Path:
    name = validate_path_segment(thread_id, kind="thread_id")
    directory = home / "persona" / "thread_prefix"
    if any(path.is_symlink() for path in (home, home / "persona", directory)):
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    ensure_private_dir(home / "persona")
    ensure_private_dir(directory)
    path = directory / f"{name}.json"
    if path.is_symlink():
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    return path


# LLM: 原锁内首建/内容修复/换代只存安全渲染段；截断集合仅控制当轮删除资格，不借此刷新快照。
#   来源在首帧/换代写回前也核当前权限，防止没有旧快照时把已撤权的在途render首次激活。
#   同epoch差分消费独立复核当前来源的完整metadata，与旧active共享一个网络期限；拒绝不撤销合法旧前缀。
#   渲染之后发生过受控失效（清理迁移推进了持久代次）时，禁止把旧渲染写回快照：返回空固定段，
#   让调用方下一轮按当前人格重新渲染，旧约定不再从固定前缀注入（2905）。
#   批量失效在推进代次后、遍历完成前会立起持久失效屏障；Phase 1 在屏障活跃时对尚未更新到当期
#   owner_epoch 的旧快照绝不放行，退回 Phase 2 排队或做中断兜底恢复，消除清理窗口内的旧前缀泄漏。
# 函数用途: 原子维护唯一固定人格，按同次截断事实计算增量；安全路径/写入错误仍暴露。
def freeze_thread_persona(home: Path, scope: ThreadPersonaScope, current: RenderedPersonaSections,
                          *, source_repository=None) -> tuple[list[str], str]:
    path = _snapshot_path(home, scope.thread_id)
    epoch = {"compact_generation": scope.compact_generation, "model_profile_id": scope.model_profile_id,
             "protocol": list(scope.protocol)}
    # Phase 1: 稳态读命中仅持单线程快照锁，不争抢全局 thread_prefix.lock；退出锁后再算增量。
    sections: dict[str, str] | None = None
    with source_request_budget(), locked_json_path(path):
        state = _hot_persona_epoch_state(home)
        if state is None or (current.persona_epoch is not None and current.persona_epoch != state.epoch):
            return [], ""
        saved = _read_snapshot_cached(path, log_invalid=False)
        snapshot_fresh = not state.barrier_active or _snapshot_owner_epoch(saved) == state.epoch
        if (
            saved is not None
            and snapshot_fresh
            and saved["epoch"] == epoch
            and not (saved.get("user_refresh_pending") is True and "user" not in current.unavailable_targets)
        ):
            source_ok = True
            if source_repository is not None and not saved.get("agents_source_revoked"):
                try:
                    source_repository.require_active_permission(saved.get("agents_source"))
                except (ValueError, OSError):
                    source_ok = False
            if source_ok:
                # 退出快照锁前再核一次代次屏障，拦截与读取交错启动的全局清理。
                state_after = _hot_persona_epoch_state(home)
                if state_after is None:
                    return [], ""
                if state_after == state:
                    sections = saved["sections"]
                    if source_repository is not None and (
                        _source_is_pending(saved, current)
                        or _source_diff_denied(current, source_repository)
                    ):
                        current = replace(
                            current,
                            sections=current.sections | {"agents": sections["agents"], "diagnostics": sections["diagnostics"]},
                        )
                elif current.persona_epoch is not None and current.persona_epoch != state_after.epoch:
                    return [], ""
    if sections is not None:
        updates = "" if sections == current.sections else persona_updates(sections, current)
        return [value for value in sections.values() if value], updates

    # Phase 2: 首次建档、换代、user 刷新、撤权或失效屏障期间走全局 thread_prefix.lock（严格保持 global -> per-thread 锁序）。
    with source_request_budget(), locked_json_path(_thread_prefix_lock_path(home)):
        state = _hot_persona_epoch_state(home)
        if state is None or (current.persona_epoch is not None and current.persona_epoch != state.epoch):
            return [], ""
        saved = _read_snapshot_cached(path, log_invalid=False)
        saved_owner_epoch = _snapshot_owner_epoch(saved)
        # 若此前清理进程在遍历中异常中断，持有全局锁后对未升至当期 owner_epoch 的旧快照执行兜底失效/刷新。
        obligation = _barrier_obligation(state, saved_owner_epoch) if saved is not None else None
        crash_full_invalidate = obligation == "full"
        crash_user_invalidate = obligation == "user"
        if crash_full_invalidate:
            saved = None
        elif crash_user_invalidate and saved is not None:
            saved = dict(saved)
            saved["sections"] = saved["sections"] | {"user": ""}
            saved["user_refresh_pending"] = True

        if source_repository is not None and saved is not None and _revoke_source_locked(home, path, saved, source_repository):
            return [value for value in saved["sections"].values() if value], ""
        candidate = _snapshot_record(epoch, current, owner_epoch=state.epoch)
        revoke_candidate = (source_repository is not None and current.agents_source_metadata is not None
                            and (saved is None or saved["epoch"] != epoch))
        if revoke_candidate and _revoke_source_locked(home, path, candidate, source_repository):
            return [value for value in candidate["sections"].values() if value], ""
        sections, saved_after = _read_or_freeze_snapshot_record(
            path,
            epoch,
            current,
            owner_epoch=state.epoch,
            force_rebuild=crash_full_invalidate,
            force_user_refresh=crash_user_invalidate,
        )
        if source_repository is not None and (
            _source_is_pending(saved_after, current)
            or _source_diff_denied(current, source_repository)
        ):
            current = replace(current, sections=current.sections | {"agents": sections["agents"], "diagnostics": sections["diagnostics"]})
    updates = "" if sections == current.sections else persona_updates(sections, current)
    return [value for value in sections.values() if value], updates


# LLM: 快照「读或首次写」收成单层小函数（mc4-3102 拆平）：调用方已持线程前缀锁，
#   这里再拿快照文件锁并用原子替换写入；返回本次生效的 sections 与完整记录。
# 函数用途: 读快照；缺失、代次不一致或中断清理兜底时按当前渲染写一份并返回 (sections, saved)。
def _read_or_freeze_snapshot_record(
    path: Path,
    epoch: dict[str, object],
    current: RenderedPersonaSections,
    *,
    owner_epoch: int | None = None,
    force_rebuild: bool = False,
    force_user_refresh: bool = False,
) -> tuple[dict, dict]:
    with locked_json_path(path):
        saved = _read_snapshot_cached(path)
        if saved is None or force_rebuild or saved["epoch"] != epoch:
            carry_user_refresh = (
                saved is not None and saved.get("user_refresh_pending") is True
                and "user" in current.unavailable_targets
            )
            saved = _snapshot_record(epoch, current, owner_epoch=owner_epoch)
            if carry_user_refresh:
                saved["user_refresh_pending"] = True
            write_private_text_file_atomic_unlocked(path, json.dumps(saved, ensure_ascii=False))
            _invalidate_snapshot_cache(path)
        elif (
            (saved.get("user_refresh_pending") is True or force_user_refresh)
            and "user" not in current.unavailable_targets
        ):
            # 做梦仅使 user 失效时，同代次下轮仅把新 user 刷新回固定前缀，不改 agents/soul/来源元数据。
            updated = {key: value for key, value in saved.items() if key != "user_refresh_pending"}
            updated["sections"] = saved["sections"] | {"user": str(current.sections.get("user") or "")}
            if owner_epoch is not None:
                updated["owner_epoch"] = owner_epoch
            write_private_text_file_atomic_unlocked(path, json.dumps(updated, ensure_ascii=False))
            _invalidate_snapshot_cache(path)
            saved = updated
        elif force_user_refresh and "user" in current.unavailable_targets:
            # user 本轮不可读时持久化 pending 标记与新 owner_epoch，避免继续放行旧 user 正文。
            updated = dict(saved)
            updated["sections"] = saved["sections"] | {"user": ""}
            updated["user_refresh_pending"] = True
            if owner_epoch is not None:
                updated["owner_epoch"] = owner_epoch
            write_private_text_file_atomic_unlocked(path, json.dumps(updated, ensure_ascii=False))
            _invalidate_snapshot_cache(path)
            saved = updated
        return saved["sections"], saved


def _read_or_freeze_snapshot(
    path: Path, epoch: dict[str, object], current: RenderedPersonaSections
) -> dict:
    sections, _saved = _read_or_freeze_snapshot_record(path, epoch, current)
    return sections


# LLM: 无I/O；来源元数据属于同次渲染，首帧及正常换代共用同一记录形状。
# 函数用途: 构造待冻结记录，元数据缺失时保持旧版本格式。
def _snapshot_record(
    epoch: dict, current: RenderedPersonaSections, *, owner_epoch: int | None = None
) -> dict:
    saved: dict[str, Any] = {"schema_version": 1, "epoch": epoch, "sections": current.sections}
    if owner_epoch is not None:
        saved["owner_epoch"] = owner_epoch
    if current.agents_source_metadata is not None:
        saved["agents_source"] = current.agents_source_metadata
    return saved


# LLM: 已持原thread_prefix锁；撤权只推进一次持久代次并清空agents，不能把在途旧render写回；保留其它人格。
# 函数用途: 让失去授权或原路径身份的active来源立即失效。
def _revoke_source_locked(home, path, saved, repository) -> bool:
    if saved.get("agents_source_revoked"):
        return False
    try:
        repository.require_active_permission(saved.get("agents_source"))
        return False
    except (ValueError, OSError):
        next_epoch = _bump_persona_epoch(home)
        saved["sections"] = saved["sections"] | {"agents": "", "diagnostics": ""}
        saved["agents_source_revoked"] = True
        saved["owner_epoch"] = next_epoch
        with locked_json_path(path):
            write_private_text_file_atomic_unlocked(path, json.dumps(saved, ensure_ascii=False))
            _invalidate_snapshot_cache(path)
        return True


# LLM: 仅比较来源CAS而非抓取时间/状态；旧无元数据快照视为原owner默认，新source不得提前进差分。
# 函数用途: 判断当前渲染是不是还没有到断点激活的新来源。
def _source_is_pending(saved, current) -> bool:
    if saved.get("agents_source_revoked"):
        return True
    before, after = saved.get("agents_source"), current.agents_source_metadata
    if before is None:
        return after is not None and after["snapshot"]["kind"] != "owner_default"
    if after is None:
        return True
    fields = ("owner", "kind", "locator", "config_version", "revision")
    return any(before["snapshot"][key] != after["snapshot"][key] for key in fields)


# LLM: 差分是一次新的正文消费；CAS或摘要相同也不能复用旧redirect权限，拒绝只屏蔽AGENTS差分。
# 函数用途: 复核本次渲染来源，避免撤权的新正文进入动态增量。
def _source_diff_denied(current, repository) -> bool:
    try:
        repository.require_active_permission(current.agents_source_metadata)
        return False
    except (ValueError, OSError):
        return True


# LLM: 内容损坏等价于缺失，调用方须在原锁内重建；链接/非普通文件和IO安全错误仍抛出，不含正文日志。
#   只有打开时明确的 ENOENT 才算缺失：类型、大小与正文都取自同一个不跟随链接打开的描述符，元数据或读取的其它
#   OSError（EIO 等）原样抛出，失效遍历因此保留屏障、不签完成（Path.exists/is_file 会把这类错误折成假）。
# 函数用途: 有界读回快照，内容不合法记录原因码后返回None，不让缓存优化卡死回合。
def _read_snapshot(path: Path, *, log_invalid: bool = True) -> dict | None:
    def _invalid() -> None:
        return _invalid_snapshot(path) if log_invalid else None

    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        descriptor = os.open(path, flags)
    except FileNotFoundError:
        return None
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise ValueError("PERSONA_PREFIX_SYMLINK") from None
        raise
    with os.fdopen(descriptor, "rb") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("PERSONA_PREFIX_INVALID")
        if info.st_size > _MAX_PERSONA_SNAPSHOT_BYTES:
            return _invalid()
        raw = handle.read(_MAX_PERSONA_SNAPSHOT_BYTES + 1)
    if len(raw) > _MAX_PERSONA_SNAPSHOT_BYTES:
        return _invalid()
    try:
        saved = json.loads(raw.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return _invalid()
    if not isinstance(saved, dict) or saved.get("schema_version") != 1 or not isinstance(saved.get("epoch"), dict):
        return _invalid()
    if "user_refresh_pending" in saved and not isinstance(saved["user_refresh_pending"], bool):
        return _invalid()
    if "owner_epoch" in saved and (
        isinstance(saved["owner_epoch"], bool)
        or not isinstance(saved["owner_epoch"], int)
        or saved["owner_epoch"] < 0
    ):
        return _invalid()
    sections = saved.get("sections")
    if not isinstance(sections, dict) or list(sections) != ["agents", "soul", "user", "diagnostics"]:
        return _invalid()
    if not all(isinstance(value, str) for value in sections.values()):
        return _invalid()
    return saved


# 函数用途: 复制线程快照字典，避免调用方修改缓存对象。
def _copy_snapshot(saved: dict[str, Any]) -> dict[str, Any]:
    copied: dict[str, Any] = {
        key: value
        for key, value in saved.items()
        if key not in {"epoch", "sections", "agents_source"}
    }
    copied["epoch"] = copy.deepcopy(saved["epoch"])
    copied["sections"] = dict(saved["sections"])
    if "agents_source" in saved:
        copied["agents_source"] = copy.deepcopy(saved["agents_source"])
    return copied


# 函数用途: 按规范路径失效线程快照内存缓存。
def _invalidate_snapshot_cache(path: Path) -> None:
    resolved_key = str(path.resolve(strict=False))
    with _SNAPSHOT_CACHE_LOCK:
        stale_keys = [key for key in _SNAPSHOT_CACHE if key[0] == resolved_key]
        for key in stale_keys:
            _SNAPSHOT_CACHE.pop(key, None)


# LLM: 按文件 dev/ino/size/mtime_ns/ctime_ns 指纹复用已解析的快照字典，避免每轮重复解析 21KB JSON；
#   链接、非普通文件、超限与损坏仍严格回落原路径，并向调用方返回隔离副本。
# 函数用途: 带 stat 指纹校验的线程快照缓存读取。
def _read_snapshot_cached(path: Path, *, log_invalid: bool = True) -> dict | None:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("PERSONA_PREFIX_INVALID")
    if info.st_nlink != 1:
        return _read_snapshot(path, log_invalid=log_invalid)
    if info.st_size > _MAX_PERSONA_SNAPSHOT_BYTES:
        return _invalid_snapshot(path) if log_invalid else None
    resolved_key = str(path.resolve(strict=False))
    if cache_entry_trustworthy(max(info.st_mtime_ns, info.st_ctime_ns)):
        cache_key = (
            resolved_key,
            info.st_dev,
            info.st_ino,
            info.st_size,
            info.st_mtime_ns,
            info.st_ctime_ns,
        )
        with _SNAPSHOT_CACHE_LOCK:
            cached = _SNAPSHOT_CACHE.get(cache_key)
            if cached is not None:
                _SNAPSHOT_CACHE.move_to_end(cache_key)
                return _copy_snapshot(cached)
    saved = _read_snapshot(path, log_invalid=log_invalid)
    if saved is not None:
        try:
            post_info = path.lstat()
        except OSError:
            post_info = None
        if (
            post_info is not None
            and not stat.S_ISLNK(post_info.st_mode)
            and stat.S_ISREG(post_info.st_mode)
            and post_info.st_nlink == 1
            and post_info.st_size <= _MAX_PERSONA_SNAPSHOT_BYTES
            and cache_entry_trustworthy(max(post_info.st_mtime_ns, post_info.st_ctime_ns))
        ):
            post_key = (
                resolved_key,
                post_info.st_dev,
                post_info.st_ino,
                post_info.st_size,
                post_info.st_mtime_ns,
                post_info.st_ctime_ns,
            )
            stored = _copy_snapshot(saved)
            with _SNAPSHOT_CACHE_LOCK:
                _SNAPSHOT_CACHE[post_key] = stored
                _SNAPSHOT_CACHE.move_to_end(post_key)
                while len(_SNAPSHOT_CACHE) > _SNAPSHOT_CACHE_MAX_ENTRIES:
                    _SNAPSHOT_CACHE.popitem(last=False)
    return saved


# LLM: 内容错误只输出线程ID/固定原因码，无正文、路径和异常堆栈；仅_read_snapshot的内容验证分支调用。
# 函数用途: 报告快照内容失效并返回缺失标记，让原锁内流程重建。
def _invalid_snapshot(path: Path) -> None:
    logging.getLogger(__name__).warning("thread_id=%s reason_code=PERSONA_PREFIX_INVALID", path.stem)
    return None


# LLM: 只比较安全行；结构截断target不完整，不能证明删除，只算当前有/快照无；超预算留相同口径数量。
# 函数用途: 按target展示新增及可证明的删除，截断文件只报新增，避免尾窗移动被误认成约定撤销。
def persona_updates(previous: dict[str, str], current: RenderedPersonaSections) -> str:
    changes = {target: _line_changes(previous[target], current.sections[target], target in current.truncated_targets)
               for target in previous}
    changes = {target: rows for target, rows in changes.items() if rows}
    if not changes:
        return ""
    heading = "# Persona Updates\n以下为冻结人格之后的行变化；本轮请结合这些变化，固定段在下次压缩或换模型后刷新。"
    sections = [f"## {target}\n" + "\n".join(rows) for target, rows in changes.items()]
    detail = heading + "\n" + "\n".join(sections)
    if len(detail) <= PERSONA_UPDATES_MAX_CHARS:
        return detail
    counts = [_change_counts(target, rows, target in current.truncated_targets) for target, rows in changes.items()]
    return heading + "\n" + "\n".join(counts) + "\n变化超过尾部预算，下次压缩后整体生效。"


# LLM: 截断材料只做成员差，避免重复/移动或尾窗移出造成伪增删；完整材料沿原difflib顺序，字符不改。
# 函数用途: 不完整target只给快照里不存在的当前行，完整target保留原增删。
def _line_changes(previous: str, current: str, additions_only: bool) -> list[str]:
    if previous == current:
        return []
    old, new = previous.splitlines(), current.splitlines()
    if additions_only:
        previous_lines = set(old)
        return ["+ " + line for line in new if line not in previous_lines]
    start, limit = 0, min(len(old), len(new))
    while start < limit and old[start] == new[start]:
        start += 1
    end_old, end_new = len(old), len(new)
    while end_old > start and end_new > start and old[end_old - 1] == new[end_new - 1]:
        end_old -= 1
        end_new -= 1
    old, new = old[start:end_old], new[start:end_new]
    result = []
    for kind, i, j, a, b in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if kind != "equal":
            result.extend("- " + line for line in old[i:j])
            result.extend("+ " + line for line in new[a:b])
    return result


# LLM: 计数与明细用同一增量和截断资格，截断时不输出删除数，不推测被挤出行的语义。
# 函数用途: 给预算溢出的target生成简短条数，完整target仍显示增删数量。
def _change_counts(target: str, rows: list[str], additions_only: bool) -> str:
    added = sum(row.startswith("+ ") for row in rows)
    if additions_only:
        return f"- {target}: 新增 {added} 行"
    removed = sum(row.startswith("- ") for row in rows)
    return f"- {target}: 新增 {added} 行，删除 {removed} 行"


# LLM: 清理迁移后的受控失效：先推进持久失效代次并立起失效屏障（锁内递增），再删除命中快照；
#   在途渲染的旧代次冻结会被 freeze_thread_persona 拒绝，同时 Phase 1 在屏障活跃时对尚未升至
#   当期 owner_epoch 的旧快照绝不放行，退回 Phase 2 等待遍历完成或执行中断恢复。
# 函数用途: 让包含被清理条目的线程快照受控失效，返回实际删除的快照数。
def expire_thread_personas_containing(home: Path, contents: list[str], *, admission: OwnerQuotaAdmission | None = None) -> int:
    needles = _content_needles(contents)
    if not needles:
        return 0
    directory = home / "persona" / "thread_prefix"
    if any(part.is_symlink() for part in (home, home / "persona", directory)):
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    with _expiration_lock(_thread_prefix_lock_path(home), admission):
        prev_state = _read_persona_epoch_state(home)
        new_epoch = _bump_persona_epoch(
            home,
            admission=admission,
            start_invalidation=True,
            full_invalidation=True,
        )
        # 此前中断的遍历留下的屏障：本次完整遍历顺带按 freeze 兜底同一规则偿还每个旧快照欠的失效，
        #   遍历走完即可连同本次一起签完成；遍历中途抛错则屏障照旧保留，由下次遍历或 freeze 兜底接续。
        pending = prev_state if prev_state.barrier_active else None
        expired = _expire_snapshots_locked(directory, needles, admission, pending=pending, new_epoch=new_epoch)
        _complete_persona_invalidation(home, expected_epoch=new_epoch, admission=admission)
        return expired


def _expiration_lock(path, admission):
    if admission is not None:
        lock = path.with_name(path.name + ".lock")
        if not lock.exists():
            # 零字节锁不收费，但创建会改变配额所核验的目录内容。
            admission.check([OwnerQuotaChange(lock, 0, append=True)])
    return locked_json_path(path)


# LLM: 目录遍历与失效收成单层小函数（mc4-3102 拆平）：调用方已持线程前缀锁，遍历中跳过
#   链接与非普通文件（IO 安全错误仍由底层抛出）；返回失效个数。
# 函数用途: 让目录里命中内容的快照失效，返回失效个数。
def _expire_snapshots_locked(directory: Path, needles: list[str], admission, *,
                             pending: _PersonaEpochState | None = None, new_epoch: int = 0) -> int:
    expired = 0
    for path in _snapshot_json_paths(directory):
        if _expire_snapshot_locked(path, needles, admission, pending=pending, new_epoch=new_epoch):
            expired += 1
    return expired


# LLM: 失效遍历的唯一枚举口。只有目录确实不存在才算没有快照；读目录或判定条目类型时的其它 IO 错误
#   （EIO、EMFILE 等）原样抛出，调用方因此保留失效屏障、不签完成。Path.glob/is_dir 会把这类错误吞成
#   空结果，留下虚假的完成水位。链接与非普通文件照旧跳过。
# 函数用途: 按名称顺序列出快照目录里的普通 *.json 文件，不跟随链接。
def _snapshot_json_paths(directory: Path) -> list[Path]:
    try:
        with os.scandir(directory) as entries:
            names = [entry.name for entry in entries
                     if entry.name.endswith(".json") and entry.is_file(follow_symlinks=False)]
    except (FileNotFoundError, NotADirectoryError):
        return []
    return [directory / name for name in sorted(names)]


# LLM: 线程前缀锁是 freeze 写入与 expire 失效的唯一互斥点（mc4-3102）：「核对代次→写快照」
#   与「推进代次→失效快照」在同一把锁内完成，两者之间不再有交错窗口；锁文件只作 flock
#   锚点、不写内容，放 persona 目录下与其它人格状态同域。
# 函数用途: 返回线程前缀锁文件路径。
def _thread_prefix_lock_path(home: Path) -> Path:
    return home / "persona" / "thread_prefix.lock"


# LLM: 失效代次放 persona/ 下的持久小文件；只在锁内递增，读取是单次原子读，不携带正文。
# 函数用途: 返回人格失效代次文件的路径。
def _persona_epoch_path(home: Path) -> Path:
    return home / "persona" / "thread_prefix_epoch.json"


# LLM: 记录代次、已完成遍历代次、失效中屏障与全量清理代次，兼容旧版仅含 {"epoch": N} 的文件。
# 类用途: 表达人格代次与跨快照批量失效屏障状态，供 Phase 1 快速路径与 Phase 2 中断恢复共用。
@dataclass(frozen=True)
class _PersonaEpochState:
    epoch: int
    completed_epoch: int
    invalidation_in_progress: bool
    full_epoch: int

    @property
    def barrier_active(self) -> bool:
        return self.invalidation_in_progress or self.completed_epoch < self.epoch


def _parse_nonneg_int(value: object, *, default: int) -> int:
    if isinstance(value, bool) or value is None:
        return default
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return default


def _snapshot_owner_epoch(saved: dict[str, Any] | None) -> int:
    if saved is None:
        return 0
    return _parse_nonneg_int(saved.get("owner_epoch"), default=0)


# LLM: 只有文件确实不存在才是"从未失效"的 0 状态；读文件的其它 IO 错误（EIO、EACCES、EMFILE 等）原样抛出，
#   写方因此不会拿默认值回退代次或丢掉未完成的全量失效；热路径经 _hot_persona_epoch_state 走空固定段兜底。
# 函数用途: 读取当前人格失效代次与屏障状态；缺失、链接或坏内容按 0/无屏障处理。
def _read_persona_epoch_state(home: Path) -> _PersonaEpochState:
    path = _persona_epoch_path(home)
    if path.is_symlink():
        return _PersonaEpochState(0, 0, False, 0)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, UnicodeDecodeError, json.JSONDecodeError):
        return _PersonaEpochState(0, 0, False, 0)
    if not isinstance(payload, dict):
        return _PersonaEpochState(0, 0, False, 0)
    epoch = _parse_nonneg_int(payload.get("epoch"), default=0)
    if "invalidation_in_progress" in payload:
        raw_flag = payload["invalidation_in_progress"]
        invalidation_in_progress = raw_flag if isinstance(raw_flag, bool) else True
    else:
        invalidation_in_progress = False
    if "completed_epoch" in payload:
        completed_epoch = min(epoch, _parse_nonneg_int(payload["completed_epoch"], default=0))
    else:
        completed_epoch = 0 if invalidation_in_progress else epoch
    barrier_active = invalidation_in_progress or completed_epoch < epoch
    if "full_epoch" in payload:
        full_epoch = min(epoch, _parse_nonneg_int(payload["full_epoch"], default=epoch))
    else:
        full_epoch = epoch if barrier_active else 0
    return _PersonaEpochState(
        epoch=epoch,
        completed_epoch=completed_epoch,
        invalidation_in_progress=invalidation_in_progress,
        full_epoch=full_epoch,
    )


# 函数用途: 读取当前人格失效代次；缺失、链接或坏内容按 0 处理（首次渲染不核对）。
#   读错误也按 0：渲染所带代次只供 freeze 锁内核对，freeze 自己读不到或代次不符都返回空固定段，不会放行旧快照。
def _read_persona_epoch(home: Path) -> int:
    try:
        return _read_persona_epoch_state(home).epoch
    except OSError:
        return 0


# 函数用途: 热路径读取代次状态；读错误返回 None，调用方按代次不符的既有兜底返回空固定段，不读也不写快照。
def _hot_persona_epoch_state(home: Path) -> _PersonaEpochState | None:
    try:
        return _read_persona_epoch_state(home)
    except OSError:
        return None


# LLM: freeze 中断兜底与失效遍历偿还共用的唯一判定：只看屏障活跃时 owner_epoch 落后于当期的旧快照；
#   全量失效未完成且晚于该快照时须整份重建，否则只欠 user 段刷新（agents/soul 冻结段原样保留）。
# 函数用途: 返回一个旧快照在当前屏障下欠的失效类型（'full'/'user'），不欠返回 None。
def _barrier_obligation(state: _PersonaEpochState, saved_owner_epoch: int) -> str | None:
    if not state.barrier_active or saved_owner_epoch >= state.epoch:
        return None
    if state.full_epoch > state.completed_epoch and state.full_epoch > saved_owner_epoch:
        return "full"
    return "user"


def _write_persona_epoch_state_locked(
    path: Path, state: _PersonaEpochState, *, admission=None
) -> None:
    text = json.dumps(
        {
            "epoch": state.epoch,
            "completed_epoch": state.completed_epoch,
            "invalidation_in_progress": state.invalidation_in_progress,
            "full_epoch": state.full_epoch,
        }
    )
    if admission is not None:
        size = len(text.encode("utf-8"))
        admission.check([OwnerQuotaChange(path, size)], staging_bytes=size)
    write_private_text_file_atomic_unlocked(path, text)


# 函数用途: 在文件锁内把人格失效代次 +1（可选开启批量失效屏障），返回新代次。
def _bump_persona_epoch(
    home: Path,
    *,
    admission=None,
    start_invalidation: bool = False,
    full_invalidation: bool = False,
) -> int:
    if any(part.is_symlink() for part in (home, home / "persona")):
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    ensure_private_dir(home / "persona")
    path = _persona_epoch_path(home)
    if path.is_symlink():
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    with _expiration_lock(path, admission):
        prev = _read_persona_epoch_state(home)
        next_value = prev.epoch + 1
        if start_invalidation:
            next_state = _PersonaEpochState(
                epoch=next_value,
                completed_epoch=prev.completed_epoch,
                invalidation_in_progress=True,
                full_epoch=next_value if full_invalidation else prev.full_epoch,
            )
        elif prev.barrier_active:
            # 保留未收口的历史中断屏障，防止单线程来源撤权把未清理完的旧快照重新放行。
            next_state = _PersonaEpochState(
                epoch=next_value,
                completed_epoch=prev.completed_epoch,
                invalidation_in_progress=True,
                full_epoch=prev.full_epoch,
            )
        else:
            next_state = _PersonaEpochState(
                epoch=next_value,
                completed_epoch=next_value,
                invalidation_in_progress=False,
                full_epoch=prev.full_epoch,
            )
        _write_persona_epoch_state_locked(path, next_state, admission=admission)
    return next_value


# 函数用途: 批量失效遍历全部快照完成后落盘关闭失效屏障并推进 completed_epoch。
def _complete_persona_invalidation(
    home: Path, *, expected_epoch: int, admission=None
) -> None:
    path = _persona_epoch_path(home)
    if path.is_symlink():
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    with _expiration_lock(path, admission):
        current = _read_persona_epoch_state(home)
        if current.epoch != expected_epoch:
            return
        _write_persona_epoch_state_locked(
            path,
            _PersonaEpochState(
                epoch=expected_epoch,
                completed_epoch=expected_epoch,
                invalidation_in_progress=False,
                full_epoch=current.full_epoch,
            ),
            admission=admission,
        )


# LLM: 复核与删除在同一把快照锁内完成，避免预筛后快照被冻结刷新导致误删新快照。
#   pending 是本次遍历开始前仍活跃的中断屏障：欠整份重建的旧快照与命中条目同样删除；只欠 user 刷新的旧快照
#   按 USER 刷新的同一写法清空 user 段并标记待刷新，agents/soul 冻结段原样保留。
# 函数用途: 在锁内复核命中（或偿还中断屏障欠账）后删除一个快照文件，返回是否删除。
def _expire_snapshot_locked(path: Path, needles: list[str], admission, *,
                            pending: _PersonaEpochState | None = None, new_epoch: int = 0) -> bool:
    with _expiration_lock(path, admission):
        saved, obligation = None, None
        if pending is not None:
            try:
                saved = _read_snapshot_cached(path)
            except ValueError:
                saved = None
            if saved is not None:
                obligation = _barrier_obligation(pending, _snapshot_owner_epoch(saved))
        if obligation != "full" and not _snapshot_contains(path, needles):
            if obligation == "user":
                _clear_user_section_locked(path, saved, new_epoch, admission)
            return False
        if admission is not None:
            admission.check([OwnerQuotaChange(path, None)])
        path.unlink()
        _invalidate_snapshot_cache(path)
        return True


# 函数用途: 调用方已持快照锁：清空旧快照的 user 段并标记待刷新，代次记为本次遍历的新代次。
def _clear_user_section_locked(path: Path, saved: dict[str, Any], new_epoch: int, admission) -> None:
    sections = saved["sections"]
    if saved.get("user_refresh_pending") is True and not str(sections.get("user") or ""):
        return
    updated = dict(saved)
    updated["sections"] = sections | {"user": ""}
    updated["user_refresh_pending"] = True
    updated["owner_epoch"] = new_epoch
    text = json.dumps(updated, ensure_ascii=False)
    if admission is not None:
        size = len(text.encode("utf-8"))
        admission.check([OwnerQuotaChange(path, size)], staging_bytes=size)
    write_private_text_file_atomic_unlocked(path, text)
    _invalidate_snapshot_cache(path)


# LLM: 只做行级子串判断（被清理行是快照行的子串），不解析正文语义；缺失/损坏/超限视为不含，
#   坏缓存不阻断迁移，也不把链接目标读进来。
# 函数用途: 判断快照的 agents 段是否仍包含任一被清理条目。
def _snapshot_contains(path: Path, needles: list[str]) -> bool:
    try:
        saved = _read_snapshot_cached(path)
    except ValueError:
        return False
    if saved is None:
        return False
    lines = str(saved["sections"].get("agents", "")).splitlines()
    return any(needle in line for line in lines for needle in needles)


# 函数用途: 把被清理条目正文拆成非空行，作为快照命中的最小比较单位。
def _content_needles(contents: list[str]) -> list[str]:
    needles: list[str] = []
    for text in contents:
        needles.extend(part.strip() for part in str(text or "").splitlines() if part.strip())
    return needles


# LLM: 仅清空各线程冻结前缀里的 user 段并推进持久代次；agents 与 soul 冻结前缀必须原样保留。
# 函数用途: USER.md 做梦整合提交后使各线程快照的 user 前缀失效，不影响 agents/soul 冻结段。
def expire_thread_user_persona_prefixes(owner_home: Path) -> int:
    """Clear only the frozen `user` section in existing thread snapshots after USER.md dreaming."""
    home = Path(owner_home)
    directory = home / "persona" / "thread_prefix"
    if any(part.is_symlink() for part in (home, home / "persona", directory)):
        raise ValueError("PERSONA_PREFIX_SYMLINK")
    with locked_json_path(_thread_prefix_lock_path(home)):
        prev_state = _read_persona_epoch_state(home)
        # 中断的全量失效仍欠的快照不能被本次 USER 刷新签成当期代次：保留其原 owner_epoch，
        #   首次冻结才会在全局锁下走中断恢复、按当前 AGENTS 重建，而不是沿用已删除的旧规则。
        full_pending = prev_state.barrier_active and prev_state.full_epoch > prev_state.completed_epoch
        new_epoch = _bump_persona_epoch(
            home,
            start_invalidation=True,
            full_invalidation=False,
        )
        expired = 0
        for path in _snapshot_json_paths(directory):
            with locked_json_path(path):
                try:
                    saved = _read_snapshot_cached(path)
                except ValueError:
                    continue
                if saved is None:
                    continue
                sections = saved["sections"]
                if saved.get("user_refresh_pending") is True and not str(sections.get("user") or ""):
                    continue
                updated = dict(saved)
                updated["sections"] = sections | {"user": ""}
                updated["user_refresh_pending"] = True
                saved_owner_epoch = _snapshot_owner_epoch(saved)
                updated["owner_epoch"] = (
                    saved_owner_epoch
                    if full_pending and saved_owner_epoch < prev_state.full_epoch
                    else new_epoch
                )
                write_private_text_file_atomic_unlocked(
                    path, json.dumps(updated, ensure_ascii=False)
                )
                _invalidate_snapshot_cache(path)
                expired += 1
        if not full_pending:
            _complete_persona_invalidation(home, expected_epoch=new_epoch)
        return expired
