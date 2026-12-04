"""R2 执行与发布权威操作（3.txt F/G/H 节落地）。

本 mixin 在 RuntimeRepository 上补充：
- 三层 fence 校验（F.6/F.7）：claim/renew/handler 前/settle/PublishOperation
  五处同时验证 current_attempt_id + current_attempt_generation +
  workspace_epoch + tool_operation_generation；旧 attempt 靠旧行不得获权。
- ToolOperation 状态机（G.1-G.5）：CLAIMED→EXECUTING（CAS 写
  handler_started_at）→SUCCEEDED/FAILED/CANCELLED/UNKNOWN。
- 资源锁（G.6-G.9）：holder instance + PID/start token + attempt generation +
  workspace_epoch + lease；renew 也 CAS；多资源按 canonical scope 排序
  一次取得全部锁，未取得全部时 handler=0。
- 资源 mutation 账（G.12-G.14）：canonical scope + version + 状态；
  unknown/unscoped 写置 DIRTY → 阻止文件发布等不可逆后续动作。
- PublishOperation（H.2-H.9）：staging→共享唯一通道；preimage CAS、
  原子 replace、崩溃只落 COMMITTED 或 DIRTY/UNKNOWN；完成后才写
  ArtifactRecord。

所有状态转换 fail-closed：CAS rowcount≠1 一律 RuntimeConflictError。
"""

# LLM: 这里仅定义真实执行、资源修改和发布状态；机器验收合同已经退休，
# 不得重新加入 VERIFIED/NOT_VERIFIED 一类业务质量终态。
# 模块用途: 为 runtime.db 提供工具执行、资源锁、发布和崩溃恢复原语。

from __future__ import annotations

import errno
import hashlib
import json
import math
import os
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any

from ..common.heartbeat import process_start_time, start_time_matches
from ..common.id_generator import new_id
from ..common.opaque_id import OpaqueIdError as OpaqueIdError
from ..common.opaque_id import validate_opaque_id
from .operation_index_contract import (
    TOOL_OPERATION_CREATED_INDEX,
    tool_operation_created_index_present,
)

# G.1 ToolOperation 六态。
OP_CLAIMED = "CLAIMED"
OP_EXECUTING = "EXECUTING"
OP_SUCCEEDED = "SUCCEEDED"
OP_FAILED = "FAILED"
OP_CANCELLED = "CANCELLED"
OP_UNKNOWN = "UNKNOWN"
_OPERATION_STATES = frozenset(
    {OP_CLAIMED, OP_EXECUTING, OP_SUCCEEDED, OP_FAILED, OP_CANCELLED, OP_UNKNOWN}
)
#: G.5：CANCELLED 只允许能证明 handler 未启动（handler_started_at=0）的操作。
_CANCELLABLE_FROM = (OP_CLAIMED,)

# R1-03 收口闸：agent_runs 终态单一权威（v5 六轮评审闭合）。
# '' 是旧 /ask 路径初始值，按 created 兼容映射（迁移红线，不得误伤）。
AGENT_RUN_TERMINAL_STATUSES = frozenset({"done", "failed", "cancelled"})
RUN_STATUS_LEGACY_CREATED = frozenset({"", "created"})
# attempt 层未知终态（2026-08-15 双席核对点3/证据4, 长期助手 同款 unknown 语义）：
# 执行者死亡 + 结果不可知(UNKNOWN op / 外部副作用未核实)——诚实标注, 绝不
# 等同 failed(已知失败), 也绝不触发自动续跑(recovered 前 create_attempt
# fail-closed 拒绝)。recovered = 人工核对后显式释放, 恢复路径的唯一出口。
ATTEMPT_STATUS_PENDING = "pending"
ATTEMPT_STATUS_UNKNOWN = "unknown"
ATTEMPT_STATUS_RECOVERED = "recovered"
#: unknown → recovered 的人工处置结构化取值：confirmed_noop(已核实无副作用) /
#: recorded(副作用已核实并入账) / abandoned(不再核对，接受未知后果)。
#: recover_attempt_unknown 与 /recover 命令共用这一份，禁止从自然语言推断。
ATTEMPT_EFFECT_DISPOSITIONS = ("recorded", "confirmed_noop", "abandoned")
_ATTEMPT_TERMINAL_STATUSES = frozenset(
    {"done", "failed", "cancelled", ATTEMPT_STATUS_UNKNOWN, ATTEMPT_STATUS_RECOVERED}
)
#: 执行权锁 scope 前缀（R1-03）：scope=attempt-exec:{agent_run_id}，
#: 唯一承载「同一时刻恰一 worker 持有 run 执行权」。
EXEC_LOCK_SCOPE_PREFIX = "attempt-exec:"
#: 执行权锁 lease：worker 每工具轮 renew（主/子代理共用），孤儿兜底
#: 宽限期默认 2×lease（find_orphaned_attempts grace_seconds 缺省值）。
EXEC_LOCK_LEASE_SECONDS = 60
EXEC_LOCK_GRACE_SECONDS = 2 * EXEC_LOCK_LEASE_SECONDS


def exec_lock_scope(agent_run_id: str) -> str:
    """R1-03：run 执行权锁 canonical scope（排序键用途也要统一走这里）。"""
    return f"{EXEC_LOCK_SCOPE_PREFIX}{agent_run_id}"


# LLM: S2-6 前置：代数改由 attempt_tool_generations 的持久单调高水位给出，不再用 COUNT(*)+1。
#   取 max(高水位, 现存行最大代数)+1：兼容旧版本写入、尚未计入高水位的行（存量库首次分配即按现存行补齐）；
#   行被删除后高水位不回退，代数绝不复用。写语句先取写锁，同一 attempt 的并发创建按写锁串行。
# 函数用途: 在调用方的写事务里分配本 attempt 的下一个工具操作代数。
def next_tool_operation_generation(conn: sqlite3.Connection, attempt_id: str) -> int:
    # fetchall 走完语句：RETURNING 的游标停在半途会让随后的 COMMIT 报"语句仍在执行"。
    rows = conn.execute(
        "INSERT INTO attempt_tool_generations(attempt_id, high_water) VALUES(?, "
        "(SELECT COALESCE(MAX(tool_operation_generation), 0) FROM tool_operations WHERE attempt_id = ?) + 1) "
        "ON CONFLICT(attempt_id) DO UPDATE SET high_water = MAX(high_water + 1, excluded.high_water) "
        "RETURNING high_water",
        (attempt_id, attempt_id),
    ).fetchall()
    return int(rows[0][0])


# LLM: S2-6 墓碑与托管领取共用这一份请求指纹：与 _claim_mismatch_reason 比较的五个身份字段一致。
#   瘦身保留这些字段（双轨审查 D-P1-2）；此前版本瘦身的行已丢掉参数哈希与幂等字段，按空串入指纹，
#   任何真实请求都对不上，只会被判为身份冲突。
# 函数用途: 把工具名、参数哈希与幂等范围/命名空间/键编码成稳定指纹。
def tool_operation_request_fingerprint(tool: str, args_hash: str, idempotency_scope: str,
                                       idempotency_namespace: str, idempotency_key: str) -> str:
    encoded = json.dumps([tool, args_hash, idempotency_scope, idempotency_namespace, idempotency_key],
                         ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _unknown_operation_outcome(outcome_json: str | bytes | None, reason: str) -> str:
    # 保留原 holder/lease/resource_scopes，只追加结构化原因，避免丢掉副作用追踪锚点。
    try:
        loaded = json.loads(outcome_json)
    except (TypeError, json.JSONDecodeError):
        loaded = {}
    payload = dict(loaded) if isinstance(loaded, dict) else {}
    payload["reason"] = reason
    payload["unknown_reason"] = reason
    return json.dumps(payload, ensure_ascii=False)


# LLM: attempt 终态判定的唯一对外出口，集合仍只在 _ATTEMPT_TERMINAL_STATUSES；unknown/recovered 也算终态（不会再有执行者推进）。
#   调用方不得自己列举 attempt 状态；新增状态只改集合，未登记的状态按“未结束”处理（宁可拒绝也不误判空闲）。
# 函数用途: 判断一个 attempt 是否已经结束，供 /endtask 这类控制命令确认执行树里没有还在跑的执行。
def attempt_status_is_terminal(status: object) -> bool:
    return str(status or "") in _ATTEMPT_TERMINAL_STATUSES


# LLM: 持主判死的唯一口径：pid 不存在 → 死；启动指纹"确证不同" → 死（PID 复用）；其余
#   （读不到指纹、记录为空、跨表示不可比）一律保守判活。指纹读取统一走 common.heartbeat
#   （与写端 _start_token 同源），比较走 start_time_matches（兼容旧数字记录）。
# 函数用途: 判断执行权锁记录的持主是否仍活着，供锁接管与孤儿回收使用。
def holder_is_alive(pid: int, start_token: str = "") -> bool:
    """R1-03 持主判死：pid 不存在 → 死；start_token 失配（PID 复用）→ 死。

    读不到指纹或记录为空 → 保守视为存活（fail-closed：
    无法证明死亡就不接管）。指纹统一取 common.heartbeat 的字符串
    （Linux /proc ticks、macOS sysctl 秒.微秒；旧 macOS lstart 记录与之不可比，按不可核验处理）。
    """
    if int(pid or 0) <= 0:
        return True
    if os.name == "nt":
        from ..common.heartbeat import windows_process_alive

        observed = windows_process_alive(int(pid))
        if observed is not True:
            return observed is None
        return not start_token or start_time_matches(str(start_token), process_start_time(int(pid)))
    else:
        try:
            os.kill(int(pid), 0)
        except PermissionError:
            return True
        except OSError:
            return False
    if not start_token:
        return True
    return start_time_matches(str(start_token), process_start_time(int(pid)))


# G.12 mutation 状态。
MUT_MUTATING = "MUTATING"
MUT_STABLE = "STABLE"
MUT_DIRTY = "DIRTY"

# H.7 publish 状态：崩溃只允许 COMMITTED 或 DIRTY/UNKNOWN。
PUB_STAGING = "STAGING"
PUB_COMMITTED = "COMMITTED"
PUB_DIRTY = "DIRTY"
PUB_UNKNOWN = "UNKNOWN"

#: 测试 10：同资源同 preimage 恰一发布，另一争用发布方收到此冲突码。
RESOURCE_VERSION_CONFLICT = "RESOURCE_VERSION_CONFLICT"

# R4（K 节）outbox 状态机（K.3/K.4/K.6）：
# PENDING → IN_FLIGHT（claim 租约）→ ACKED（provider 确认）| FAILED（退避重试）
# FAILED 重试超限 → DEAD_LETTER（可查询、可人工重放，K.6）。
# reconcile（K.3）：provider query 确认实际副作用 —— confirmed 落 ACKED，
# absent/unknown 回 PENDING 退避（at-least-once：宁可重发不可丢）。
OUTBOX_PENDING = "PENDING"
OUTBOX_IN_FLIGHT = "IN_FLIGHT"
OUTBOX_ACKED = "ACKED"
OUTBOX_FAILED = "FAILED"
OUTBOX_DEAD_LETTER = "DEAD_LETTER"

#: K.6：投递重试上限，超限进 dead-letter（完整证据保留，可人工重放）。
MAX_DELIVERY_ATTEMPT_COUNT = 8

# inbox 状态（K.4）：重复投递由 effect_key UNIQUE 去重，只处理一次。
INBOX_RECEIVED = "RECEIVED"
INBOX_PROCESSED = "PROCESSED"

#: 默认资源锁租期（秒）。lease 过期 ≠ 持有者死亡（G.8），reconcile 前不得
#: 直接把资源交给第二 writer。
DEFAULT_LEASE_SECONDS = 60


class RuntimeStopFenced(RuntimeError):
    """同一线程内本代执行已收到持久停止，不能再领取工作。"""

    error_code = "CANCELLED"


def require_unfenced_attempt(conn, attempt_id: str) -> None:
    if conn.execute("SELECT 1 FROM thread_stop_fences WHERE attempt_id=?", (attempt_id,)).fetchone():
        raise RuntimeStopFenced("此执行轮已停止，工具尚未执行；请由用户发起新的请求。")


class RuntimeConflictError(RuntimeError):
    """权威库内状态冲突（CAS 失败/资源已被占/版本失配）。"""


# LLM: This typed conflict means another verified-live execution currently owns the
# canonical run lock; callers may retry later and must not classify it as a code bug.
# 类用途: 表示同一 run 已有真实存活执行者，供 Gateway 进入可恢复等待而不是报程序异常。
class RuntimeExecutionBusyError(RuntimeConflictError):
    """活执行者占用同一执行权锁；状态未损坏，可在持有者让位后重试。"""


# LLM: 只由 create_attempt 的 unknown 闸抛出；error_code 是 Gateway 给客户端选文案的唯一依据，
# 调用方不得解析异常文本。仍是 RuntimeConflictError 子类，既有 except/pytest.raises 语义不变。
# 类用途: 表示这条执行链的结果未确认、必须先经 /recover 人工处置，重试不会自行解除。
class RuntimeRecoveryRequiredError(RuntimeConflictError):
    """run 或当前执行轮处于 unknown，自动挂载被拒，需人工显式恢复。"""

    error_code = "RUN_RECOVERY_REQUIRED"


class BackgroundFailedRootAuthorityRequired(RuntimeRecoveryRequiredError):
    """后台挂载失败根时尚无本代有效授权；模型和工具均未启动。"""


def sha256_of(path: Path) -> str:
    """文件内容 digest（preimage/postimage/ArtifactRecord 共用）。"""
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 16), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _validate_manifest_rel_path(rel: str) -> None:
    """H.3：publish manifest 路径必须是共享根下的安全相对路径。

    拒绝：绝对路径、点段（. / ..）、反斜杠、控制字符与空白（lstrip("/")
    只剥前导斜杠，不足以挡 ../ 逃逸）。合法形态是斜杠分隔的相对段，
    每段为非空且不含点段。
    """
    if rel.startswith("/") or "\\" in rel:
        raise RuntimeConflictError(f"manifest 路径非法: {rel!r}")
    segments = rel.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise RuntimeConflictError(f"manifest 路径非法(空段/点段): {rel!r}")
    if any(ord(ch) < 32 for ch in rel):
        raise RuntimeConflictError(f"manifest 路径非法(含控制字符): {rel!r}")


def _assert_publish_path_contained(root: Path, rel: str, label: str) -> None:
    """G3：发布路径执行级文件系统校验（探针 symlink_publish_wrote_outside）。

    stage 的字符串检查（H.3/_validate_manifest_rel_path）挡不住 DB 直改
    与未来新增的写入路径；apply 前对 staging/shared 两侧逐项做第二道
    拒绝式防线：
    - symlink 组件拒绝：路径链上任何组件（含最后组件）是 symlink 即拒。
      内核路径解析沿中间组件的 symlink 出根（os.replace 会把文件写到
      链接指向的外部位置）；且 symlink 是 TOCTOU 面——resolve 校验后
      链接被替换就绕过。最后组件是 symlink 同样拒绝：preimage 校验的
      sha256_of 跟随链接读外部，os.replace 替换的只是链接本身（内容
      寻址断裂）。
    - 根包含：resolve 后必须仍在根内（B.2 拒绝式，防 .. 逃逸与 DB
      直改注入的越界路径）。
    fail-closed：任一检查不过 → 抛 RuntimeConflictError，publish 保持
    STAGING，零副作用。
    """
    candidate = root / rel
    cur: Path | None = candidate
    while cur is not None and cur != root:
        if cur.is_symlink():
            raise RuntimeConflictError(
                f"发布路径 {rel!r} 含 symlink 组件（{label} 侧）: {cur}"
            )
        cur = cur.parent
    resolved = candidate.resolve()
    if resolved != root and root not in resolved.parents:
        raise RuntimeConflictError(
            f"发布路径 {rel!r} 逃逸出 {label}（resolve 后 {resolved}）"
        )


def _sha256_fd(fd: int) -> str:
    """从已打开的 fd 计算内容 digest（G3 补：digest 与后续复制强绑定
    同一 fd，算 digest 与读内容之间无路径重解析窗口）。"""
    digest = hashlib.sha256()
    while True:
        chunk = os.read(fd, 1 << 20)
        if not chunk:
            break
        digest.update(chunk)
    return digest.hexdigest()


# LLM: 每次open保留原nofollow/directory与mkdir/ELOOP口径，输入父FD由调用方拥有；本函数只返回新子FD。
# 函数用途: 按原规则打开或创建单个父目录组件。
def _open_parent_component(fd: int, seg: str, rel: str, *, create_dirs: bool) -> int:
    try:
        return os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
    except OSError as exc:
        if create_dirs and exc.errno == errno.ENOENT:
            os.mkdir(seg, dir_fd=fd)
            return os.open(seg, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
        if exc.errno == errno.ELOOP:
            raise RuntimeConflictError(f"发布路径 {rel!r} 含 symlink 组件: {seg}") from exc
        raise


# LLM: 借入root永不关闭；逐段打开后立即回收上一自有FD，成功只转交末级，异常/中断回收当前自有FD；路径拒绝和nofollow不变。
# 函数用途: 安全解析发布父目录并消除多级路径的中间FD泄漏。
def _resolve_parent_fd(root_fd: int, rel: str, *, create_dirs: bool) -> tuple[int, str]:
    """G3 补：从根 fd 逐段 openat（O_NOFOLLOW|O_DIRECTORY）到 rel 的父目录。

    返回 (父目录 fd, 末段名)。父 fd 持有后，后续 read/rename/unlink 都
    用 dir_fd 引用同一目录 inode——路径字符串不再被重新解析，CAS 与
    apply 之间即使有人把目录换成 symlink 也不影响（3.txt G3 首选方案）。

    fail-closed：
    - 任一段是 symlink → openat(O_NOFOLLOW) ELOOP → RuntimeConflictError；
    - 空段/点段/".." → 拒绝（防 DB 直改注入逃逸，openat 不跟 ".."）；
    - 父目录不存在且 create_dirs → mkdirat 逐段创建（新建目录不可能是
      symlink，创建后再 open O_NOFOLLOW 仍防并发替换）；
    - 其余 OSError 上抛。
    """
    parts = rel.split("/")
    if not parts or parts[0] == "" or any(seg in ("", ".", "..") for seg in parts):
        raise RuntimeConflictError(f"发布路径非法段: {rel!r}")
    fd = root_fd
    try:
        for seg in parts[:-1]:
            next_fd = _open_parent_component(fd, seg, rel, create_dirs=create_dirs)
            previous_fd, fd = fd, next_fd
            if previous_fd != root_fd:
                os.close(previous_fd)
    except BaseException:
        if fd != root_fd:
            os.close(fd)
        raise
    name = parts[-1]
    if name in ("", ".", ".."):
        raise RuntimeConflictError(f"发布路径非法末段: {rel!r}")
    return fd, name


def _exists_at(parent_fd: int, name: str, rel: str) -> bool:
    """G3 补：父 fd 内 openat(O_NOFOLLOW) 探测末段是否存在。

    不存在 → False；末段是 symlink → ELOOP → RuntimeConflictError
    （G3：拒绝而非跟随，防 preimage 校验读外部）。
    """
    try:
        probe = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            return False
        if exc.errno == errno.ELOOP:
            raise RuntimeConflictError(f"发布路径 {rel!r} 含 symlink 组件: {name}") from exc
        raise
    os.close(probe)
    return True


def _digest_at(parent_fd: int, name: str, rel: str) -> str:
    """G3 补：父 fd 内 openat(O_NOFOLLOW) 打开末段并读 digest。

    ENOENT → RuntimeConflictError（preimage 不存在）；末段 symlink →
    ELOOP → RuntimeConflictError（不跟随）。
    """
    try:
        probe = os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise RuntimeConflictError(f"{RESOURCE_VERSION_CONFLICT}: {rel} 不存在/非文件") from exc
        if exc.errno == errno.ELOOP:
            raise RuntimeConflictError(f"发布路径 {rel!r} 含 symlink 组件: {name}") from exc
        raise
    try:
        return _sha256_fd(probe)
    finally:
        os.close(probe)


def _open_staged_file(parent_fd: int, name: str, rel: str) -> int:
    """G3 补：打开 staging 文件（ENOENT → RuntimeConflictError 保持
    「staging 缺失」语义；symlink → ELOOP → 拒绝）。"""
    try:
        return os.open(name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=parent_fd)
    except OSError as exc:
        if exc.errno == errno.ENOENT:
            raise RuntimeConflictError(f"staging 缺失发布文件: {rel}") from exc
        if exc.errno == errno.ELOOP:
            raise RuntimeConflictError(f"发布路径 {rel!r} 含 symlink 组件: {name}") from exc
        raise


def _write_store_from_fd(store_file: Path, src_fd: int) -> None:
    """G2 补+G3 补：内容寻址落盘（同文件系统原子，H.5 同款写法）。

    写 .tmp-{pid}-{uuid} 再 os.replace 到最终名：任何时刻 store 里要么
    无该 digest 文件、要么是完整内容，绝无半写。数据源是已打开的 fd
    （CAS 算 digest 的同一 fd）——复制内容与 digest 强绑定，staging
    路径被并发替换也不影响。失败清理临时文件后上抛 → publish 停在
    STAGING。
    """
    tmp = store_file.parent / f".tmp-{os.getpid()}-{uuid.uuid4().hex[:8]}"
    try:
        with open(tmp, "wb") as out:
            os.lseek(src_fd, 0, os.SEEK_SET)
            while True:
                chunk = os.read(src_fd, 1 << 20)
                if not chunk:
                    break
                out.write(chunk)
        os.replace(tmp, store_file)
    except OSError:
        tmp.unlink(missing_ok=True)
        raise


def directory_id_for_opaque(opaque_id: str, *, kind: str) -> str:
    """G1 补（B.3）：opaque ID → 框架目录 ID。

    ID 不直接成为物理路径权威：拼路径前先过 validate_opaque_id（拒绝式，
    非法抛 OpaqueIdError，fail-closed），映射登记在 id_path_mapping。
    directory_id 由框架决定——框架生成的 ID 形态本身即安全路径段
    （subagent-1780127110-469bfd0e），且存量任务目录即按 ID 命名，直接
    复用保证零破坏；目录名轮换时只改本函数 + 映射表迁移，不碰调用方。
    """
    return validate_opaque_id(opaque_id, kind=kind)


class RuntimeOperationsMixin:
    # ------------------------------------------------------------- 三层 fence
    def publish_thread_stop(self, roots: list, stop_id: str, *, deadline: float | None = None) -> bool:
        """仅封闭已观测的根代及同树活跃子代，新代不受旧停止回执影响。"""
        from ..io.sqlite_scope import SQLiteCommitDurability, sqlite_commit_durability

        with sqlite_commit_durability(SQLiteCommitDurability.PRE_EFFECT), self._runtime_connection() as conn:
            # 普通调用沿用原连接预算；停止车道只把抢写等待收紧到本步剩余时间。
            if deadline is None:
                conn.execute("BEGIN IMMEDIATE")
            else:
                timeout = int(conn.execute("PRAGMA busy_timeout").fetchone()[0])
                remaining_ms = max(0, int((deadline - time.monotonic()) * 1000))
                conn.execute(f"PRAGMA busy_timeout={min(timeout, remaining_ms)}")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                finally:
                    conn.execute(f"PRAGMA busy_timeout={timeout}")
            complete = True
            for thread_id, run_id, attempt_id in roots:
                root = conn.execute(
                    "SELECT r.task_run_id,t.thread_id FROM agent_runs r JOIN task_runs tr ON tr.task_run_id=r.task_run_id "
                    "JOIN tasks t ON t.task_id=tr.task_id WHERE r.agent_run_id=? AND r.current_attempt_id=? "
                    "AND r.parent_agent_run_id='' AND (?='' OR t.thread_id=?)", (run_id, attempt_id, thread_id, thread_id),
                ).fetchone()
                if root is None:
                    # 旧代可能已被真正换出。只有同一回执已封闭过这个准确身份才可补签。
                    if not conn.execute("SELECT 1 FROM thread_stop_fences WHERE attempt_id=? AND stop_id=?",
                                        (attempt_id, stop_id)).fetchone():
                        complete = False
                    continue
                thread_id = root["thread_id"]
                conn.execute("INSERT OR IGNORE INTO thread_stop_fences VALUES (?, ?, ?)",
                             (attempt_id, thread_id, stop_id))
                conn.execute(
                    "INSERT OR IGNORE INTO thread_stop_fences(attempt_id,thread_id,stop_id) "
                    "SELECT a.attempt_id, ?, ? FROM agent_runs r JOIN agent_attempts a "
                    "ON a.attempt_id=r.current_attempt_id WHERE r.task_run_id=? "
                    "AND r.status IN ('', 'created') AND a.status IN ('pending', 'running')",
                    (thread_id, stop_id, root["task_run_id"]),
                )
            conn.commit()
        return complete

    def register_id_path(self, opaque_id: str, *, kind: str) -> str:
        """B.3：登记 opaque ID → 目录 ID 映射（幂等）。

        先拒绝式校验（非法 → OpaqueIdError 上抛，调用方 fail-closed）；
        登记后返回 directory_id 供路径拼接。重复登记幂等，返回首次
        登记的 directory_id。
        """
        directory_id = directory_id_for_opaque(opaque_id, kind=kind)
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT OR IGNORE INTO id_path_mapping(opaque_id, id_kind,
                                                      directory_id, created_at)
                VALUES(?, ?, ?, ?)
                """,
                (opaque_id, kind, directory_id, now),
            )
            conn.commit()
        return directory_id

    def directory_id_for(self, opaque_id: str, *, kind: str) -> str:
        """B.3：查映射；未登记先登记（路径拼接统一入口）。

        ID 本身不直接当路径权威——查不到映射时先 register（校验+登记），
        返回 DB 里固定下来的 directory_id。
        """
        with self._runtime_connection() as conn:
            row = conn.execute(
                "SELECT directory_id FROM id_path_mapping WHERE opaque_id = ?",
                (opaque_id,),
            ).fetchone()
        if row is not None:
            return str(row["directory_id"])
        return self.register_id_path(opaque_id, kind=kind)

    def current_fence(self, agent_run_id: str) -> dict[str, Any]:
        """当前权威 fence 快照（F.6 校验基准，调用方不得自行拼装）。"""
        with self._runtime_connection() as conn:
            run = conn.execute(
                "SELECT current_attempt_id, current_attempt_generation, workspace_epoch "
                "FROM agent_runs WHERE agent_run_id = ?",
                (agent_run_id,),
            ).fetchone()
        if run is None:
            raise KeyError(f"agent_run 不存在: {agent_run_id}")
        return {
            "agent_run_id": agent_run_id,
            "current_attempt_id": str(run["current_attempt_id"] or ""),
            "current_attempt_generation": int(run["current_attempt_generation"]),
            "workspace_epoch": int(run["workspace_epoch"]),
        }

    def verify_fence(
        self,
        *,
        agent_run_id: str,
        attempt_id: str | None = None,
        workspace_epoch: int | None = None,
        tool_operation_id: str | None = None,
        tool_operation_generation: int | None = None,
    ) -> sqlite3.Row:
        """F.6：claim/renew/handler 前/settle/PublishOperation 五处统一校验。

        校验项：
        - attempt_id 必须是当前 current pointer（F.7：旧 attempt 靠旧行不获权）；
        - attempt 行的 attempt_generation 必须等于 current_attempt_generation；
        - workspace_epoch 必须等于 agent_runs.workspace_epoch（F.1）；
        - tool_operation_id（给定时）对应行必须存在、属于当前 run/attempt、
          代数 ≥ 1；tool_operation_generation（给定时）必须等于该操作行
          自己的 generation —— 调用方拿错代数（旧操作行/凭空代数）即拒绝。

        任一失配 → RuntimeConflictError（fail-closed）。返回 attempt 行供
        调用方继续使用。
        """
        run = self.current_fence(agent_run_id)
        if attempt_id is not None:
            current_id = run["current_attempt_id"]
            if current_id != str(attempt_id):
                raise RuntimeConflictError(
                    f"fence 失败: attempt {attempt_id!r} 已不是 current pointer "
                    f"(当前 {current_id!r})"
                )
            attempt = self.get_attempt(str(attempt_id))
            if attempt is None:
                raise RuntimeConflictError(f"fence 失败: attempt 不存在: {attempt_id}")
            if int(attempt["attempt_generation"]) != run["current_attempt_generation"]:
                raise RuntimeConflictError(
                    f"fence 失败: attempt generation {attempt['attempt_generation']} "
                    f"≠ current {run['current_attempt_generation']}"
                )
        if workspace_epoch is not None and int(workspace_epoch) != run["workspace_epoch"]:
            raise RuntimeConflictError(
                f"fence 失败: workspace_epoch {workspace_epoch} ≠ "
                f"current {run['workspace_epoch']}"
            )
        if tool_operation_id is not None:
            op = self.get_operation(tool_operation_id)
            if op is None:
                raise RuntimeConflictError(
                    f"fence 失败: tool_operation 不存在: {tool_operation_id}"
                )
            if str(op["agent_run_id"]) != str(agent_run_id):
                raise RuntimeConflictError(
                    f"fence 失败: tool_operation 属于其它 run: {op['agent_run_id']}"
                )
            if attempt_id is not None:
                if str(op["attempt_id"]) != str(attempt_id):
                    raise RuntimeConflictError(
                        f"fence 失败: tool_operation 属于其它 attempt: {op['attempt_id']}"
                    )
                if int(op["attempt_generation"]) != run["current_attempt_generation"]:
                    raise RuntimeConflictError(
                        f"fence 失败: tool_operation attempt_generation "
                        f"{op['attempt_generation']} ≠ current "
                        f"{run['current_attempt_generation']}"
                    )
            op_generation = int(op["tool_operation_generation"])
            if op_generation < 1:
                raise RuntimeConflictError(
                    f"fence 失败: 非法 tool_operation_generation {op_generation}"
                )
            if tool_operation_generation is not None and int(
                tool_operation_generation
            ) != op_generation:
                raise RuntimeConflictError(
                    f"fence 失败: tool_operation_generation "
                    f"{tool_operation_generation} ≠ 行自身 {op_generation}"
                )
        elif tool_operation_generation is not None:
            # 只有代数没有操作行 → 无从对照自身代数，拒绝（防凭空代数）。
            raise RuntimeConflictError(
                "fence 失败: tool_operation_generation 必须配 tool_operation_id"
            )
        if attempt_id is None:
            return None
        return self.get_attempt(str(attempt_id))

    # --------------------------------------------------------- ToolOperation
    def create_tool_operation(
        self,
        *,
        agent_run_id: str,
        attempt_id: str,
        operation_type: str,
        canonical_scope: str = "",
    ) -> sqlite3.Row:
        """创建 CLAIMED 操作（A.6：必须先有 current attempt 才能执行工具）。

        tool_operation_generation 由 attempt_tool_generations 的持久高水位单调分配（F.5 独立代数，S2-6）。
        """
        operation_id = new_id("session_id")  # 操作 ID 复用 session 前缀（框架 ID 族）
        with self._runtime_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            attempt = conn.execute(
                "SELECT a.attempt_generation,a.status AS attempt_status,r.status AS run_status FROM agent_runs r JOIN agent_attempts a "
                "ON a.agent_run_id=r.agent_run_id AND a.attempt_id=r.current_attempt_id "
                "AND a.attempt_generation=r.current_attempt_generation WHERE r.agent_run_id=? AND a.attempt_id=?",
                (agent_run_id, attempt_id),
            ).fetchone()
            if attempt is None:
                raise RuntimeConflictError(f"fence 失败: attempt {attempt_id!r} 已不是 current pointer")
            require_unfenced_attempt(conn, attempt_id)
            if OP_CANCELLED.lower() in (attempt["run_status"], attempt["attempt_status"]):
                raise RuntimeStopFenced("此执行轮已取消，工具尚未执行；请由用户发起新的请求。")
            now = time.time()
            generation = next_tool_operation_generation(conn, attempt_id)
            conn.execute(
                """
                INSERT INTO tool_operations(operation_id, agent_run_id, attempt_id,
                                             attempt_generation, tool_operation_generation,
                                             operation_type, canonical_scope, status,
                                             handler_started_at, settled_at, outcome_json,
                                             created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, 'CLAIMED', 0, 0, '{}', ?, ?)
                """,
                (
                    operation_id,
                    agent_run_id,
                    attempt_id,
                    int(attempt["attempt_generation"]),
                    generation,
                    operation_type,
                    canonical_scope,
                    now,
                    now,
                ),
            )
            conn.commit()
        row = self.get_operation(operation_id)
        assert row is not None
        return row

    def get_operation(self, operation_id: str) -> sqlite3.Row | None:
        with self._runtime_connection() as conn:
            return conn.execute(
                "SELECT * FROM tool_operations WHERE operation_id = ?", (operation_id,)
            ).fetchone()

    def operations_for_attempt(self, attempt_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM tool_operations WHERE attempt_id = ? "
                "ORDER BY tool_operation_generation",
                (attempt_id,),
            ).fetchall()
        return list(rows)

    def operations_created_page(
        self, *, start: float, end: float, limit: int, after: tuple[float, str] | None = None,
    ) -> list[sqlite3.Row]:
        """按 [start, end) 读取本 owner 的工具操作身份。续页用上一行的时间和操作编号。"""
        from .recovery_guard import RuntimeDatabaseDeferred

        if not (math.isfinite(start) and math.isfinite(end) and start < end):
            raise ValueError("工具操作时间窗必须提供有限且递增的 start、end")
        if type(limit) is not int or limit < 1:
            raise ValueError("limit 必须为正整数")
        if after is None:
            where, params = "created_at>=? AND created_at<?", (start, end)
        else:
            when, operation_id = after
            if not start <= when < end or not isinstance(operation_id, str):
                raise ValueError("after 必须是当前时间窗内的 (created_at, operation_id)")
            # 游标已经限定在时间窗内；额外的 start 下界会使 SQLite 只按第一列定位。
            where, params = "(created_at, operation_id)>(?,?) AND created_at<?", (when, operation_id, end)
        with self._runtime_connection() as conn:
            if not tool_operation_created_index_present(conn):
                raise RuntimeDatabaseDeferred("tool_operation_created_index_missing", effect_outcome="not_started")
            # 仅投影覆盖键。正文沿原精确编号读口，宽结果不进入范围查询的排序或扫描。
            return conn.execute(
                f"SELECT operation_id, created_at FROM tool_operations INDEXED BY {TOOL_OPERATION_CREATED_INDEX} "
                f"WHERE {where} ORDER BY created_at, operation_id LIMIT ?",
                (*params, limit),
            ).fetchall()

    def mark_operation_executing(
        self,
        operation_id: str,
        *,
        agent_run_id: str | None = None,
        attempt_id: str | None = None,
        tool_operation_generation: int | None = None,
    ) -> sqlite3.Row:
        """G.2 + G4 补：CLAIMED→EXECUTING 原子 start 门（调 handler 前）。

        G4 补（3.txt G4-3）：传 fence 参数（主链 authority_fence 用）时，
        current-pointer 条件并入同一 UPDATE——create 与 mark 之间发生
        takeover 也无法把旧 attempt 的操作置 EXECUTING（原子判定，无
        验证与写入之间的竞争窗口）。不传（测试/非主链路径）＝ 仅
        CLAIMED CAS，行为与 G.2 一致。
        """
        with self._runtime_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            operation = conn.execute("SELECT attempt_id FROM tool_operations WHERE operation_id=?", (operation_id,)).fetchone()
            if operation is not None:
                require_unfenced_attempt(conn, operation["attempt_id"])
            now = time.time()
            if all(v is not None for v in (agent_run_id, attempt_id, tool_operation_generation)):
                updated = conn.execute(
                    """
                    UPDATE tool_operations
                    SET status = 'EXECUTING', handler_started_at = ?, updated_at = ?
                    WHERE operation_id = ? AND status = 'CLAIMED' AND handler_started_at = 0
                      AND agent_run_id = ?
                      AND attempt_id = (
                          SELECT current_attempt_id FROM agent_runs r WHERE r.agent_run_id = ?)
                      AND attempt_generation = (
                          SELECT current_attempt_generation FROM agent_runs r WHERE r.agent_run_id = ?)
                      AND tool_operation_generation = ?
                    """,
                    (
                        now, now, operation_id,
                        agent_run_id, agent_run_id, agent_run_id,
                        tool_operation_generation,
                    ),
                ).rowcount
            else:
                updated = conn.execute(
                    """
                    UPDATE tool_operations
                    SET status = 'EXECUTING', handler_started_at = ?, updated_at = ?
                    WHERE operation_id = ? AND status = 'CLAIMED' AND handler_started_at = 0
                    """,
                    (now, now, operation_id),
                ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"operation 无法进入 EXECUTING: {operation_id} 非 CLAIMED、"
                    f"已启动或 fence 失配(旧 attempt)"
                )
            conn.commit()
        row = self.get_operation(operation_id)
        assert row is not None
        return row

    def settle_operation(
        self,
        operation_id: str,
        outcome: str,
        details: dict[str, Any] | None = None,
    ) -> sqlite3.Row:
        """G.3/G.5 + G4 补：settle 为 SUCCEEDED/FAILED/CANCELLED（单事务 CAS）。

        - CANCELLED 只允许 handler 未启动（started_at=0）且仍 CLAIMED/未 settle；
          已 EXECUTING 的操作无法证明零副作用 → 必须 UNKNOWN（G.4）。
        - 已 settle 的操作不可再次 settle（状态机单向，fail-closed）。
        - G4 补（3.txt G4-2）：fence 校验与最终 UPDATE 合并为一条带
          current-pointer 条件的 UPDATE——settle 前先 verify、后 UPDATE
          是两事务，二者之间可发生 takeover；现在 settle 的原子判定在
          UPDATE 的 WHERE 里（attempt 必须仍是 current pointer 且代数
          匹配），verify 与写入零窗口。rowcount=0 后的 SELECT 只用于
          诊断报错原因，不构成状态决策。
        - 旧 attempt 的操作结算被拒后保持非终态（EXECUTING/CLAIMED），
          由 create_attempt 的 takeover 收尾统一转 UNKNOWN（G4 补 4）。
        """
        outcome = str(outcome or "").strip().upper()
        if outcome not in {OP_SUCCEEDED, OP_FAILED, OP_CANCELLED}:
            raise RuntimeConflictError(f"非法 settle 结果: {outcome!r}")
        now = time.time()
        with self._runtime_connection() as conn:
            updated = conn.execute(
                """
                UPDATE tool_operations
                SET status = ?, settled_at = ?, outcome_json = ?, updated_at = ?
                WHERE operation_id = ?
                  AND settled_at = 0
                  AND attempt_id = (
                      SELECT current_attempt_id FROM agent_runs r
                      WHERE r.agent_run_id = tool_operations.agent_run_id)
                  AND attempt_generation = (
                      SELECT current_attempt_generation FROM agent_runs r
                      WHERE r.agent_run_id = tool_operations.agent_run_id)
                  AND (? != 'CANCELLED' OR handler_started_at = 0)
                """,
                (
                    outcome,
                    now,
                    json.dumps(details or {}, ensure_ascii=False),
                    now,
                    operation_id,
                    outcome,
                ),
            ).rowcount
            if updated == 1:
                conn.commit()
                row = self.get_operation(operation_id)
                assert row is not None
                return row
            # 诊断（不构成决策）：区分失败原因，报结构化错误。
            op = conn.execute(
                "SELECT status, settled_at, handler_started_at, agent_run_id, "
                "attempt_id, attempt_generation, tool_operation_generation "
                "FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            if op is None:
                raise KeyError(f"operation 不存在: {operation_id}")
            if int(op["settled_at"]) != 0:
                raise RuntimeConflictError(
                    f"operation 已 settle,禁止二次 settle: {operation_id}"
                )
            if outcome == OP_CANCELLED and int(op["handler_started_at"]) != 0:
                raise RuntimeConflictError(
                    f"operation {operation_id} 已启动 handler(无法证明零副作用),"
                    f"禁止 CANCELLED,只能 UNKNOWN"
                )
            current = conn.execute(
                "SELECT current_attempt_id, current_attempt_generation "
                "FROM agent_runs WHERE agent_run_id = ?",
                (str(op["agent_run_id"]),),
            ).fetchone()
            raise RuntimeConflictError(
                f"settle 拒绝: operation {operation_id} 已不是 current pointer"
                f"(操作 attempt={op['attempt_id']}/gen={op['attempt_generation']},"
                f"当前={current['current_attempt_id'] if current else '?'}/"
                f"gen={current['current_attempt_generation'] if current else '?'})"
            )

    def mark_operation_unknown(
        self,
        operation_id: str,
        reason: str,
    ) -> sqlite3.Row:
        """G.4：EXECUTING owner 消失/timeout/无法证明零副作用 → UNKNOWN。

        outcome_json 保留 claim 元数据（holder/lease/resource_scopes/幂等身份），
        reason 并入 unknown_reason 键（与 _record_from_row 读取侧一致）——整段
        覆盖会抹掉 resource_scopes，使 settle 失败后的锁释放/标 DIRTY 拿不到
        scope（B 切片 d 红点 + f2 sibling 撞锁）。
        """
        now = time.time()
        with self._runtime_connection() as conn:
            row = conn.execute(
                "SELECT outcome_json FROM tool_operations WHERE operation_id = ?",
                (operation_id,),
            ).fetchone()
            outcome_json = row["outcome_json"] if row is not None else None
            updated = conn.execute(
                """
                UPDATE tool_operations
                SET status = 'UNKNOWN', outcome_json = ?, updated_at = ?
                WHERE operation_id = ? AND settled_at = 0
                """,
                (_unknown_operation_outcome(outcome_json, reason), now, operation_id),
            ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"operation 已 settled,禁止标记 UNKNOWN: {operation_id}"
                )
            conn.commit()
        row = self.get_operation(operation_id)
        assert row is not None
        return row

    def can_reopen_operation(self, operation_id: str) -> bool:
        """G.3：仅 CLAIMED 且 handler 未启动时可安全 reopen。"""
        op = self.get_operation(operation_id)
        return (
            op is not None
            and str(op["status"]) == OP_CLAIMED
            and int(op["handler_started_at"]) == 0
        )

    # ------------------------------------------------------------ 资源锁
    def acquire_locks(
        self,
        scopes: list[str],
        *,
        holder_instance: str,
        attempt_id: str,
        attempt_generation: int,
        workspace_epoch: int,
        pid: int = 0,
        start_token: str = "",
        tool_operation_generation: int = 0,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> list[sqlite3.Row]:
        """G.9：canonical scope 排序，一次取得全部锁；任一被占 → 全不取。

        单事务内逐条 INSERT，UNIQUE(canonical_scope) 冲突 → 事务回滚，本次
        未取得任何锁（handler=0 语义由调用方执行）。
        """
        ordered = sorted({str(s).strip() for s in scopes if str(s).strip()})
        if not ordered:
            return []
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        try:
            with self._runtime_connection() as conn:
                for scope in ordered:
                    conn.execute(
                        """
                        INSERT INTO resource_locks(lock_id, canonical_scope, holder_instance,
                                                   pid, start_token, attempt_id,
                                                   attempt_generation, workspace_epoch,
                                                   tool_operation_generation, lease_expires_at,
                                                   created_at, updated_at)
                        VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            uuid.uuid4().hex,
                            scope,
                            holder_instance,
                            int(pid),
                            start_token,
                            attempt_id,
                            int(attempt_generation),
                            int(workspace_epoch),
                            int(tool_operation_generation),
                            lease_until,
                            now,
                            now,
                        ),
                    )
                conn.commit()
        except sqlite3.IntegrityError as exc:
            raise RuntimeConflictError(
                f"资源锁冲突: 未取得全部锁（{', '.join(ordered)}）: {exc}"
            ) from exc
        return [self.lock_for_scope(scope) for scope in ordered]

    def lock_for_scope(self, canonical_scope: str) -> sqlite3.Row | None:
        with self._runtime_connection() as conn:
            return conn.execute(
                "SELECT * FROM resource_locks WHERE canonical_scope = ?",
                (canonical_scope,),
            ).fetchone()

    def renew_lock(
        self,
        *,
        canonical_scope: str,
        holder_instance: str,
        attempt_id: str,
        attempt_generation: int,
        lease_seconds: int = DEFAULT_LEASE_SECONDS,
    ) -> sqlite3.Row:
        """G.7：renew 必须 CAS；holder 不符 / attempt 不符 / 已失去 current
        pointer → 拒绝。"""
        now = time.time()
        lease_until = now + max(1, int(lease_seconds))
        with self._runtime_connection() as conn:
            run = conn.execute(
                "SELECT current_attempt_id, current_attempt_generation FROM agent_runs "
                "WHERE current_attempt_id = ?",
                (attempt_id,),
            ).fetchone()
            if run is None or int(run["current_attempt_generation"]) != int(attempt_generation):
                raise RuntimeConflictError(
                    f"renew 拒绝: attempt {attempt_id} 已失去 current pointer"
                )
            updated = conn.execute(
                """
                UPDATE resource_locks
                SET lease_expires_at = ?, updated_at = ?
                WHERE canonical_scope = ? AND holder_instance = ?
                  AND attempt_id = ? AND attempt_generation = ?
                """,
                (lease_until, now, canonical_scope, holder_instance,
                 attempt_id, int(attempt_generation)),
            ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"renew CAS 失败: scope={canonical_scope} holder={holder_instance!r}"
                )
            conn.commit()
        row = self.lock_for_scope(canonical_scope)
        assert row is not None
        return row

    def release_locks(
        self,
        scopes: list[str],
        *,
        holder_instance: str,
    ) -> int:
        """释放本 holder 的资源锁（幂等：无锁也返回 0）。"""
        ordered = sorted({str(s).strip() for s in scopes if str(s).strip()})
        if not ordered:
            return 0
        with self._runtime_connection() as conn:
            released = 0
            for scope in ordered:
                released += conn.execute(
                    "DELETE FROM resource_locks WHERE canonical_scope = ? AND holder_instance = ?",
                    (scope, holder_instance),
                ).rowcount
            conn.commit()
        return released

    def expired_locks(self, now: float | None = None) -> list[sqlite3.Row]:
        """G.8：lease 过期的锁。过期 ≠ 持有者死亡——第二 writer 必须先在
        进程层终止/对账旧持有者，否则标 UNKNOWN/dirty。"""
        now = time.time() if now is None else now
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM resource_locks WHERE lease_expires_at < ?",
                (now,),
            ).fetchall()
        return list(rows)

    # --------------------------------------------------------- 资源 mutation
    def begin_mutation(self, *, canonical_scope: str, attempt_id: str) -> sqlite3.Row:
        """STABLE→MUTATING（CAS）。对应 G.12：writer 动身前先声明。"""
        now = time.time()
        with self._runtime_connection() as conn:
            existing = conn.execute(
                "SELECT mutation_id, state FROM resource_mutations "
                "WHERE canonical_scope = ?",
                (canonical_scope,),
            ).fetchone()
            if existing is None:
                mutation_id = uuid.uuid4().hex
                conn.execute(
                    """
                    INSERT INTO resource_mutations(mutation_id, canonical_scope, version,
                                                   state, dirty_reason, attempt_id, updated_at)
                    VALUES(?, ?, 0, 'MUTATING', '', ?, ?)
                    """,
                    (mutation_id, canonical_scope, attempt_id, now),
                )
            else:
                mutation_id = str(existing["mutation_id"])
                updated = conn.execute(
                    """
                    UPDATE resource_mutations
                    SET state = 'MUTATING', attempt_id = ?, updated_at = ?
                    WHERE mutation_id = ? AND state = 'STABLE'
                    """,
                    (attempt_id, now, mutation_id),
                ).rowcount
                if updated != 1:
                    raise RuntimeConflictError(
                        f"begin_mutation 失败: {canonical_scope} 非 STABLE 状态"
                    )
            conn.commit()
        row = self.mutation_for_scope(canonical_scope)
        assert row is not None
        return row

    def mark_mutation_stable(self, canonical_scope: str) -> sqlite3.Row:
        """MUTATING→STABLE（CAS）。"""
        now = time.time()
        with self._runtime_connection() as conn:
            updated = conn.execute(
                """
                UPDATE resource_mutations
                SET state = 'STABLE', updated_at = ?
                WHERE canonical_scope = ? AND state = 'MUTATING'
                """,
                (now, canonical_scope),
            ).rowcount
            if updated != 1:
                raise RuntimeConflictError(
                    f"mark_mutation_stable 失败: {canonical_scope} 非 MUTATING"
                )
            conn.commit()
        row = self.mutation_for_scope(canonical_scope)
        assert row is not None
        return row

    def mark_mutation_dirty(
        self,
        *,
        canonical_scope: str,
        reason: str,
        attempt_id: str = "",
    ) -> sqlite3.Row:
        """G.14：unknown/unscoped 写置 DIRTY；reconcile 前阻止发布/验收/交付。"""
        now = time.time()
        with self._runtime_connection() as conn:
            existing = conn.execute(
                "SELECT mutation_id FROM resource_mutations WHERE canonical_scope = ?",
                (canonical_scope,),
            ).fetchone()
            if existing is None:
                conn.execute(
                    """
                    INSERT INTO resource_mutations(mutation_id, canonical_scope, version,
                                                   state, dirty_reason, attempt_id, updated_at)
                    VALUES(?, ?, 0, 'DIRTY', ?, ?, ?)
                    """,
                    (uuid.uuid4().hex, canonical_scope, reason, attempt_id, now),
                )
            else:
                conn.execute(
                    """
                    UPDATE resource_mutations
                    SET state = 'DIRTY', dirty_reason = ?, attempt_id = ?, updated_at = ?
                    WHERE mutation_id = ?
                    """,
                    (reason, attempt_id, now, str(existing["mutation_id"])),
                )
            conn.commit()
        row = self.mutation_for_scope(canonical_scope)
        assert row is not None
        return row

    def mutation_for_scope(self, canonical_scope: str) -> sqlite3.Row | None:
        with self._runtime_connection() as conn:
            return conn.execute(
                "SELECT * FROM resource_mutations WHERE canonical_scope = ?",
                (canonical_scope,),
            ).fetchone()

    def workspace_dirty(self) -> list[sqlite3.Row]:
        """任何 DIRTY mutation → 阻止发布/验收/交付（G.14）。"""
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM resource_mutations WHERE state = 'DIRTY'"
            ).fetchall()
        return list(rows)

    # --------------------------------------------------- PublishOperation
    def create_publish(
        self,
        *,
        binding_id: str,
        agent_run_id: str,
        attempt_id: str,
        workspace_epoch: int,
    ) -> sqlite3.Row:
        """H.2：publish 的唯一入口——先立 STAGING 记录，再写 manifest。"""
        self.verify_fence(
            agent_run_id=agent_run_id, attempt_id=attempt_id, workspace_epoch=workspace_epoch
        )
        publish_id = new_id("delegation_id")  # publish 复用 delegation 前缀（框架 ID 族）
        now = time.time()
        with self._runtime_connection() as conn:
            conn.execute(
                """
                INSERT INTO publish_operations(publish_id, binding_id, agent_run_id,
                                               attempt_id, workspace_epoch, status,
                                               manifest_json, preimage_digests_json,
                                               postimage_digests_json, committed_at,
                                               created_at, updated_at)
                VALUES(?, ?, ?, ?, ?, 'STAGING', '[]', '{}', '{}', 0, ?, ?)
                """,
                (publish_id, binding_id, agent_run_id, attempt_id,
                 int(workspace_epoch), now, now),
            )
            conn.commit()
        row = self.get_publish(publish_id)
        assert row is not None
        return row

    def get_publish(self, publish_id: str) -> sqlite3.Row | None:
        with self._runtime_connection() as conn:
            return conn.execute(
                "SELECT * FROM publish_operations WHERE publish_id = ?", (publish_id,)
            ).fetchone()

    def publishes_for_attempt(self, attempt_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM publish_operations WHERE attempt_id = ? ORDER BY created_at",
                (attempt_id,),
            ).fetchall()
        return list(rows)

    def stage_publish_manifest(
        self,
        publish_id: str,
        manifest: list[dict[str, Any]],
    ) -> sqlite3.Row:
        """H.3：publish_manifest 记录路径/kind/preimage/postimage/权限。

        B.2/H.3：manifest 路径是共享根下的相对路径——拒绝绝对路径、
        点段（. / ..）、反斜杠与控制字符，防止发布路径逃逸出共享根。
        """
        normalized: list[dict[str, Any]] = []
        for item in manifest:
            raw = str(item.get("path") or "").strip()
            if not raw:
                raise RuntimeConflictError("manifest 项缺少 path")
            # 校验必须在剥前导斜杠之前：lstrip("/") 会把绝对路径伪装成相对路径。
            _validate_manifest_rel_path(raw)
            rel = raw.lstrip("/")
            kind = str(item.get("kind") or "updated").strip()
            if kind not in {"created", "updated", "deleted"}:
                raise RuntimeConflictError(f"manifest 项非法 kind: {kind!r}")
            normalized.append(
                {
                    "path": rel,
                    "kind": kind,
                    "preimage_digest": str(item.get("preimage_digest") or "").strip(),
                    "postimage_digest": str(item.get("postimage_digest") or "").strip(),
                    "permissions": int(item.get("permissions") or 0),
                }
            )
        with self._runtime_connection() as conn:
            conn.execute(
                """
                UPDATE publish_operations
                SET manifest_json = ?, updated_at = ?
                WHERE publish_id = ? AND status = 'STAGING'
                """,
                (json.dumps(normalized, ensure_ascii=False), time.time(), publish_id),
            )
            conn.commit()
        row = self.get_publish(publish_id)
        assert row is not None
        return row

    def publish(
        self,
        *,
        publish_id: str,
        staging_root: str | Path,
        shared_root: str | Path,
        crash_point: str = "",
        artifact_store_root: str | Path | None = None,
    ) -> sqlite3.Row:
        """H.4-H.8：staging→共享唯一通道，preimage CAS + 原子 apply。

        流程（fail-closed）：
        1. 重验三层 fence（F.6 publish 点）+ workspace_dirty 检查（G.14）；
        2. preimage CAS：逐项比对共享现文件 digest 与 manifest 声明的
           preimage（created=必须不存在；updated/deleted=必须存在且匹配），
           任一失配 → RESOURCE_VERSION_CONFLICT（测试 10）；
        3. G2 补（H.8）：内容寻址落盘——apply 前把每个 postimage 复制进
           artifact store（不可变、同 digest 单副本，写时先重算 staging
           实际 digest 与 manifest 声明比对，防「声明 A 实为 B」）；
           store 写入失败 → 停在 STAGING（无副作用，可重试）；
        4. crash_point 注入（测试 13 用）：after_fence / after_preimage /
           mid_apply → 落 DIRTY 返回，不继续；
        5. 逐项原子 apply：fd-relative os.rename（G3 补，同文件系统原子
           H.5，父目录 fd 在 CAS 前已固定，无 TOCTOU）；删除项 unlink；
           文件系统侧无法整树原子时库内 manifest 即 journal（H.6）；
        6. 全部成功后 status=COMMITTED + committed_at（H.7），随后写
           ArtifactRecord（H.8：发布完成才写；主键独立 artifact_record_id，
           content_digest 只是内容 hash，同内容不同路径各一条记录）。

        崩溃（真实进程死/注入）只可能观测到 COMMITTED 或 DIRTY/UNKNOWN。
        artifact_store_root 缺省 = 共享区同级的 .artifacts（owner 级元数据，
        不混入共享区交付内容）。
        """
        publish_row = self.get_publish(publish_id)
        if publish_row is None:
            raise KeyError(f"publish 不存在: {publish_id}")
        if str(publish_row["status"]) not in {PUB_STAGING}:
            raise RuntimeConflictError(
                f"publish {publish_id} 已处于 {publish_row['status']},不可重放"
            )
        manifest: list[dict[str, Any]] = json.loads(publish_row["manifest_json"] or "[]")
        self.verify_fence(
            agent_run_id=str(publish_row["agent_run_id"]),
            attempt_id=str(publish_row["attempt_id"]),
            workspace_epoch=int(publish_row["workspace_epoch"]),
        )
        if crash_point == "after_fence":
            return self._set_publish_state(publish_id, PUB_DIRTY, {"stage": crash_point})
        if self.workspace_dirty():
            raise RuntimeConflictError(
                f"workspace 有 DIRTY mutation,阻止发布: "
                f"{[r['canonical_scope'] for r in self.workspace_dirty()]}"
            )
        staging = Path(staging_root).resolve()
        shared = Path(shared_root).resolve()
        # G3：执行级路径防线——每项（staging/shared 两侧）resolve 根包含 +
        # symlink 组件拒绝（第一层防线，挡 DB 直改注入的越界路径）。随后
        # G3 补 fd-relative 化：从根 fd 逐段 openat/O_NOFOLLOW，检查与使用
        # 共用同一父 fd，路径不再重解析（TOCTOU 面消除）。
        for item in manifest:
            rel = str(item["path"])
            _assert_publish_path_contained(shared, rel, "共享根")
            if str(item["kind"]) != "deleted":
                _assert_publish_path_contained(staging, rel, "staging")
        open_fds: list[int] = []
        try:
            # G3 补：持根 fd（O_NOFOLLOW 防根本身被换 symlink），逐段 openat
            # 预解析每项父目录 fd；父 fd 固定后 CAS/apply 全程不重解析路径。
            shared_fd = os.open(shared, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            staging_fd = os.open(staging, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
            open_fds += [shared_fd, staging_fd]
            resolved_items: list[tuple[int | None, str, int, str]] = []
            for item in manifest:
                rel = str(item["path"])
                kind = str(item["kind"])
                if kind == "deleted":
                    s_parent: int | None = None
                    s_name = ""
                else:
                    try:
                        s_parent, s_name = _resolve_parent_fd(staging_fd, rel, create_dirs=False)
                    except FileNotFoundError:
                        raise RuntimeConflictError(
                            f"staging 缺失发布文件: {rel}"
                        ) from None
                    open_fds.append(s_parent)
                try:
                    d_parent, d_name = _resolve_parent_fd(
                        shared_fd, rel, create_dirs=(kind != "deleted")
                    )
                except FileNotFoundError:
                    raise RuntimeConflictError(
                        f"{RESOURCE_VERSION_CONFLICT}: {rel} 不存在/非文件"
                    ) from None
                open_fds.append(d_parent)
                resolved_items.append((s_parent, s_name, d_parent, d_name))
            # H.4：preimage CAS（fd-relative：created 探测与 updated/deleted
            # 读 digest 都走已固定的父 fd + openat(O_NOFOLLOW)，无路径重解析）。
            for (s_parent, s_name, d_parent, d_name), item in zip(resolved_items, manifest):
                rel = str(item["path"])
                expected = str(item["preimage_digest"] or "").strip()
                kind = str(item["kind"])
                if kind == "created":
                    if _exists_at(d_parent, d_name, rel):
                        raise RuntimeConflictError(
                            f"{RESOURCE_VERSION_CONFLICT}: {rel} 已存在(预期 created)"
                        )
                else:
                    actual = _digest_at(d_parent, d_name, rel)
                    if expected and actual != expected:
                        raise RuntimeConflictError(
                            f"{RESOURCE_VERSION_CONFLICT}: {rel} preimage digest 失配 "
                            f"(期望 {expected[:12]}…,实际 {actual[:12]}…)"
                        )
            if crash_point == "after_preimage":
                return self._set_publish_state(publish_id, PUB_DIRTY, {"stage": crash_point})
            # G2 补（H.8）：内容寻址落盘——发布即冻结。apply 前完成，失败停在
            # STAGING（无副作用，可重试）。落盘内容以重算 digest 为权威：manifest
            # 的 postimage_digest 是 staging 阶段算的，若 staging 被改则声明失配
            # → fail-closed，绝不让「声明 A 实为 B」进 store/验收。
            # G3 补：digest 计算与 store 复制共用同一 staging fd——「算的
            # 内容」与「复制的内容」强绑定，无复制窗口。
            if artifact_store_root is None:
                artifact_store_root = Path(shared).parent / ".artifacts"
            store_root = Path(artifact_store_root).resolve()
            store_root.mkdir(parents=True, exist_ok=True)
            for (s_parent, s_name, d_parent, d_name), item in zip(resolved_items, manifest):
                if str(item["kind"]) == "deleted":
                    continue
                staged_fd = _open_staged_file(s_parent, s_name, str(item["path"]))
                open_fds.append(staged_fd)
                actual = _sha256_fd(staged_fd)
                declared = str(item.get("postimage_digest") or "").strip()
                if declared and actual != declared:
                    raise RuntimeConflictError(
                        f"postimage digest 失配(staging 被改): {str(item['path'])} "
                        f"(声明 {declared[:12]}…,实际 {actual[:12]}…)"
                    )
                store_file = store_root / actual
                if not store_file.exists():
                    _write_store_from_fd(store_file, staged_fd)
                item["_store_path"] = str(store_file)
                item["_store_digest"] = actual
            # H.6：逐项 apply（库内 manifest 即 journal；中间崩 → 部分项已写，
            # 状态由 _set_publish_state 落 DIRTY，reconcile 用 journal 对账）。
            # G3 补：fd-relative 原子替换——rename/unlink 都指已固定的父 fd
            # 与末段名，目标目录/源目录不再按路径字符串解析。
            applied = 0
            for (s_parent, s_name, d_parent, d_name), item in zip(resolved_items, manifest):
                rel = str(item["path"])
                kind = str(item["kind"])
                if kind == "deleted":
                    try:
                        os.unlink(d_name, dir_fd=d_parent)
                    except FileNotFoundError:
                        pass  # 现代码 unlink(missing_ok=True)
                else:
                    try:
                        # 同文件系统原子（H.5）；父 fd 固定，不重解析路径。
                        os.rename(s_name, d_name, src_dir_fd=s_parent, dst_dir_fd=d_parent)
                    except OSError as exc:
                        if exc.errno == errno.ENOENT:
                            raise RuntimeConflictError(
                                f"staging 缺失发布文件: {rel}"
                            ) from exc
                        raise
                    if int(item.get("permissions") or 0):
                        tfd = os.open(d_name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=d_parent)
                        try:
                            os.fchmod(tfd, int(item["permissions"]))
                        finally:
                            os.close(tfd)
                applied += 1  # noqa: SIM113
                if crash_point == "mid_apply" and applied == 1:
                    return self._set_publish_state(publish_id, PUB_DIRTY, {"stage": crash_point})
        except RuntimeConflictError:
            raise
        except OSError as exc:
            # 文件系统侧失败：无法证明零副作用 → DIRTY（H.7）。
            return self._set_publish_state(
                publish_id, PUB_DIRTY, {"stage": "apply", "error": str(exc)}
            )
        finally:
            for fd in open_fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
        # H.7/H.8：全量成功 → COMMITTED + ArtifactRecord。
        with self._runtime_connection() as conn:
            conn.execute(
                """
                UPDATE publish_operations
                SET status = 'COMMITTED', committed_at = ?, updated_at = ?
                WHERE publish_id = ?
                """,
                (time.time(), time.time(), publish_id),
            )
            for item in manifest:
                if str(item["kind"]) == "deleted":
                    continue
                store_path = str(item.get("_store_path") or "")
                content_digest = str(item.get("_store_digest") or "")
                if not store_path or not content_digest:
                    raise RuntimeConflictError(
                        f"artifact 未落盘（发布流程缺陷）: {str(item['path'])}"
                    )
                conn.execute(
                    """
                    INSERT INTO artifact_records(artifact_record_id, attempt_id,
                                                 agent_run_id, publish_id, rel_path,
                                                 content_digest, size, content_path,
                                                 created_at)
                    VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        new_id("artifact_record_id"),
                        str(publish_row["attempt_id"]),
                        str(publish_row["agent_run_id"]),
                        publish_id,
                        str(item["path"]),
                        content_digest,
                        Path(store_path).stat().st_size,
                        store_path,
                        time.time(),
                    ),
                )
            conn.commit()
        self.append_event(
            event_type="publish.committed",
            attempt_id=str(publish_row["attempt_id"]),
            agent_run_id=str(publish_row["agent_run_id"]),
            payload={"publish_id": publish_id, "items": len(manifest)},
        )
        row = self.get_publish(publish_id)
        assert row is not None
        return row

    def _set_publish_state(
        self,
        publish_id: str,
        state: str,
        details: dict[str, Any],
    ) -> sqlite3.Row:
        with self._runtime_connection() as conn:
            conn.execute(
                """
                UPDATE publish_operations
                SET status = ?, updated_at = ?
                WHERE publish_id = ?
                """,
                (state, time.time(), publish_id),
            )
            conn.commit()
        row = self.get_publish(publish_id)
        assert row is not None
        # A.8：崩溃/失败也进权威事件流（append-only，追到 attempt）。
        self.append_event(
            event_type=f"publish.{state.lower()}",
            attempt_id=str(row["attempt_id"]),
            agent_run_id=str(row["agent_run_id"]),
            payload={"publish_id": publish_id, **details},
        )
        return row

    def artifacts_for_attempt(self, attempt_id: str) -> list[sqlite3.Row]:
        with self._runtime_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM artifact_records WHERE attempt_id = ? ORDER BY created_at",
                (attempt_id,),
            ).fetchall()
        return list(rows)
