# LLM: 会话持久路径在本上下文唯一组装，所有领域必须共用；compact根优先由宿主注入，不持有线程、任务或唤醒业务状态。
# 模块用途: 管理原会话目录与读取侧索引，支持无副作用的只读打开，不迁移任何数据格式。
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from ..common.nofollow_fs import ensure_private_dir
from ..common.opaque_id import validate_opaque_id, validate_path_segment
from .models import WakeSignal
from .store_index import ScanIndexes
from .store_io import safe_file_stem


# LLM: 明确 urgency 字段保持原有归一规则；路径与唤醒创建共用，不读取用户自然语言。
# 函数用途: 将结构化唤醒级别归到现有紧急或普通队列。
def wake_urgency(value: str) -> str:
    return "urgent" if str(value or "").strip().lower() == "urgent" else "normal"


# LLM: 线程 ID 会直接拼进会话文件名，可能来自模型参数等不可信输入：非空时按 opaque ID 拒绝式校验（不含斜杠、点段、
#   绝对路径），不合法抛 OpaqueIdError（ValueError），绝不改写成别的名字；空值保持原映射（不存在的文件，读为空）。
#   现存 Mac 与测试机的会话文件名全部符合该格式（2026-09-27 核对）。
# 函数用途: 返回可安全拼进会话目录的线程文件名主干，挡住跨目录读取其它 owner 的会话。
def _thread_stem(thread_id: str) -> str:
    return validate_path_segment(thread_id, kind="thread_id") if thread_id else thread_id


# LLM: 目录初始化和路径计算不拥有生命周期；各领域显式接收此上下文，不能另建 canonical 根。
# 类用途: 为同一会话 Store 提供唯一持久位置和只读扫描投影。
class ConversationStorage:
    # LLM: initialize=False仅供已认证owner内的只读重放，不创建目录；写侧保持默认初始化，compact_root只保存宿主路径不读写冷库。
    # 函数用途: 建立会话路径和扫描上下文，可接收唯一owner compact根，不读取配置或密钥。
    def __init__(self, root: str | Path, *, initialize: bool = True, compact_root: str | Path | None = None):
        self.root = Path(root)
        self.compact_root = Path(compact_root) if compact_root is not None else None
        self.threads_dir = self.root / "threads"
        self.messages_dir = self.root / "messages"
        self.model_usage_dir = self.root / "model_usage"
        self.tasks_dir = self.root / "tasks"
        # 会话间派活记录（第一期）：每任务一个 JSON，正文仍只存在 guidance 里。
        self.session_tasks_dir = self.root / "session_tasks"
        # 每对会话每小时的计数（结构化节流，不是业务权威账本）。
        self.session_pair_rate_dir = self.root / "session_pair_rate"
        self.policies_dir = self.root / "progress_policies"
        self.observations_dir = self.root / "observations"
        self.guidance_dir = self.root / "guidance"
        self.guidance_dedupe_dir = self.root / "guidance_dedupe"
        self.guidance_turn_index_dir = self.root / "guidance_turn_index"
        self.guidance_input_index_dir = self.root / "guidance_input_index"
        self.guidance_submission_batches_dir = self.root / "guidance_submission_batches"
        self.guidance_ack_batches_dir = self.root / "guidance_ack_batches"
        self.guidance_reply_obligations_path = self.root / "guidance_reply_obligations.sqlite3"
        self.goals_dir = self.root / "goals"
        self.wake_queue_dir = self.root / "wake_queue"
        self.wake_handled_dir = self.wake_queue_dir / "handled"
        self.observation_handled_path = self.root / "observation_handled.json"
        self.guidance_delivered_path = self.root / "guidance_delivered.json"
        self.bindings_path = self.root / "channel_bindings.json"
        self.user_latest_path = self.root / "user_latest_threads.json"
        self.supply_episodes_path = self.root / "supply_episodes.json"
        self.background_claims_dir = self.root / "background_claims"
        self.wake_dedupe_dir = self.wake_queue_dir / "dedupe"
        # 仅保存可重建定位；原wake/发布记录仍是责任状态的唯一权威。
        self.wake_task_index_path = self.wake_queue_dir / "task_responsibility.sqlite3"
        self.wake_task_index_lock_path = self.wake_queue_dir / "task_responsibility.guard"
        self.wake_task_locks_dir = self.wake_queue_dir / "task_locks"
        # 唤醒毒丸：每条唤醒的尝试账、已结案记录、人工重放后的留档；按需创建，不进 ensure_dirs。
        self.wake_attempts_dir = self.wake_queue_dir / "attempts"
        self.wake_quarantine_dir = self.wake_queue_dir / "quarantine"
        self.wake_replayed_dir = self.wake_quarantine_dir / "replayed"
        # 结案时读不出的 pending 信封与读不出的尝试账，原字节原样留档（按需创建，不进 ensure_dirs）。
        self.wake_quarantine_unreadable_dir = self.wake_quarantine_dir / "unreadable"
        self.wake_quarantine_ledger_dir = self.wake_quarantine_dir / "ledger"
        # 超过保留期的结案记录连同坏账留档、读不出的信封一起移到这里（只移不删，保持原相对位置），由运维清理（按需创建，不进 ensure_dirs）。
        self.wake_quarantine_archive_dir = self.wake_quarantine_dir / "archive"
        self.indexes = ScanIndexes()
        if initialize:
            self.ensure_dirs()

    # LLM: 显式提交根优先于构造注入；默认工作区布局回到owner/compact，其余同级夹具回退，不建目录或授予路径权限。
    # 函数用途: 为冷转定位与检查点writer一致的compact根，避免默认嵌套会话库猜错目录。
    def resolve_compact_root(self, explicit: str | Path | None = None) -> Path:
        if explicit is not None:
            return Path(explicit)
        if self.compact_root is not None:
            return self.compact_root
        if (len(self.root.parents) >= 4 and self.root.parent.parent.name == 'workspaces'
                and self.root.parents[2].name == 'runtime' and self.root.parents[3].name == 'workspace'):
            return self.root.parents[3].parent / 'compact'
        return self.root.parent / 'compact'

    # LLM: 可写初始化在热路径外建立派生覆盖标记；旧账不自动全扫重建，initialize=False不进入此处。
    # 函数用途: 准备原有私有目录和空库的责任定位投影，不改业务权威记录。
    def ensure_dirs(self) -> None:
        for path in self.managed_dirs():
            # 目录缺失时按 0700 新建（pdp 2026-10-03：私有写只动自己建的东西；已存在的目录一律不动）。
            ensure_private_dir(path)
        from .store_wake_publication import initialize_task_responsibility_index

        initialize_task_responsibility_index(self)

    # LLM: 目录集合是初始化唯一来源，不引入按任务命名的新数据目录。
    # 函数用途: 列出本会话存储管理的固定目录，供初始化和维护核对。
    def managed_dirs(self) -> tuple[Path, ...]:
        from ..user_space import kept_files

        wake_leaf_dirs = (
            self.wake_dedupe_dir,
            self.wake_queue_dir / "urgent",
            self.wake_queue_dir / "normal",
            self.wake_handled_dir,
        )
        return (
            self.threads_dir,
            self.messages_dir,
            self.model_usage_dir,
            self.tasks_dir,
            self.session_tasks_dir,
            self.session_tasks_dir / "dedupe",
            self.session_pair_rate_dir,
            self.policies_dir,
            self.observations_dir,
            self.guidance_dir,
            self.guidance_dedupe_dir,
            self.guidance_turn_index_dir,
            self.guidance_input_index_dir,
            self.guidance_submission_batches_dir,
            self.guidance_ack_batches_dir,
            self.goals_dir,
            self.background_claims_dir,
            self.wake_queue_dir,
            *(d for d in wake_leaf_dirs if not kept_files.will_use_kept(d / "probe.json")),
        )

    # LLM: 保留原八项次序，追加留存清理会移动或删除记录的数据目录；仅返回路径元组，不检查存在或创建目录，
    #   孤儿锁仍由原周期入口的try-flock与inode复核协议回收，不改变任何锁协议或归档边界。
    # 函数用途: 列出消费、归档和留存清理后可能遗留孤儿伴生锁的数据目录。
    def lock_sidecar_dirs(self) -> tuple[Path, ...]:
        from ..user_space import kept_files

        wake_leaf_dirs = (
            self.wake_queue_dir / "urgent",
            self.wake_queue_dir / "normal",
            self.wake_handled_dir,
            self.wake_dedupe_dir,
        )
        return (
            self.policies_dir,
            self.background_claims_dir,
            *(d for d in wake_leaf_dirs if not kept_files.will_use_kept(d / "probe.json")),
            self.wake_attempts_dir,
            self.wake_quarantine_dir,
            self.goals_dir,
            self.threads_dir,
            self.tasks_dir,
            self.guidance_dedupe_dir,
            self.guidance_turn_index_dir,
            self.guidance_input_index_dir,
            self.model_usage_dir,
            self.root / "agent_transcript_events",
        )

    # LLM: 线程 ID 的原路径映射保持，权限与存在性校验仍在调用领域；路径段本身在这里拒绝式校验（_thread_stem）。
    # 函数用途: 定位 canonical 线程 JSON，供身份校验和原子更新共用。
    def thread_path(self, thread_id: str) -> Path:
        return self.threads_dir / f"{_thread_stem(thread_id)}.json"

    # LLM: 消息文件与原线程一一对应；历史读取和追加必须使用同一路径，路径段经 _thread_stem 校验。
    # 函数用途: 定位完整 transcript 的 JSONL 文件，不读取或裁剪内容。
    def message_path(self, thread_id: str) -> Path:
        return self.messages_dir / f"{_thread_stem(thread_id)}.jsonl"

    # LLM: 任务链接仍以显式任务 ID 寻址，不按标题或提示词推断归属。
    # 函数用途: 定位线程关联的任务链接文件，事务锁沿用这个路径。
    def task_path(self, task_id: str) -> Path:
        return self.tasks_dir / f"{task_id}.json"

    # LLM: 策略 ID 原样映射到现有文件；路径计算不授权调度或修改到期时间。
    # 函数用途: 定位进度策略 JSON，供原子策略更新和扫描核对。
    def policy_path(self, policy_id: str) -> Path:
        return self.policies_dir / f"{policy_id}.json"

    # LLM: 执行 claim 按原安全文件名映射，所有租约操作必须共用这一文件锁。
    # 函数用途: 定位精确执行范围的租约文件，不决定是否允许接管。
    def background_claim_path(self, thread_id: str) -> Path:
        return self.background_claims_dir / f"{safe_file_stem(thread_id)}.json"

    # LLM: 观察事件沿原 thread ID 存储；路径定位不消费事件，路径段经 _thread_stem 校验。
    # 函数用途: 定位本线程的观察 JSONL，供追加与未处理扫描共用。
    def observation_path(self, thread_id: str) -> Path:
        return self.observations_dir / f"{_thread_stem(thread_id)}.jsonl"

    # LLM: 补充消息按显式目标类型和 ID 沿用原安全文件名，投递状态另读回执。
    # 函数用途: 定位一个接收目标的 guidance 队列，不改变消息状态。
    def guidance_path(self, target_type: str, target_id: str) -> Path:
        return (
            self.guidance_dir / f"{safe_file_stem(target_type)}.{safe_file_stem(target_id)}.jsonl"
        )

    # LLM: Dedupe keys may contain channel and thread identifiers, so filenames use a full
    # cryptographic digest while the original key remains inside the validated receipt.
    # 函数用途: 返回一条 guidance 幂等回执的唯一安全文件路径。
    def guidance_dedupe_path(self, dedupe_key: str) -> Path:
        digest = hashlib.sha256(str(dedupe_key).encode("utf-8")).hexdigest()
        return self.guidance_dedupe_dir / f"{digest}.json"

    # LLM: The per-turn folder is a bounded lookup projection, never delivery authority. Receipt
    # state remains canonical and every ref stores the original dedupe key for validation.
    # 函数用途: 返回精确回合的补充消息索引目录，避免结束时扫描所有历史回执。
    def guidance_turn_index_path(self, expected_turn_id: str, dedupe_key: str) -> Path:
        turn_digest = hashlib.sha256(str(expected_turn_id).encode("utf-8")).hexdigest()
        receipt_digest = hashlib.sha256(str(dedupe_key).encode("utf-8")).hexdigest()
        return self.guidance_turn_index_dir / turn_digest / f"{receipt_digest}.json"

    # LLM: Gateway ingress ids are opaque and owner-scoped; only their digest appears in a path.
    # 函数用途: 返回普通消息回执到 guidance 回执的反向索引路径，供崩溃恢复找回半完成接入。
    def guidance_input_index_path(self, gateway_input_request_id: str) -> Path:
        digest = hashlib.sha256(gateway_input_request_id.encode("utf-8")).hexdigest()
        return self.guidance_input_index_dir / f"{digest}.json"

    # LLM: One provider-ack batch is immutable and addressed by exact turn plus its guidance ids.
    # 函数用途: 返回模型一次确认接收整批补充消息的原子提交文件位置。
    def guidance_ack_batch_path(
        self,
        expected_turn_id: str,
        guidance_ids: tuple[str, ...],
    ) -> Path:
        turn_digest = hashlib.sha256(expected_turn_id.encode("utf-8")).hexdigest()
        batch_source = json.dumps(sorted(guidance_ids), ensure_ascii=False, separators=(",", ":"))
        batch_digest = hashlib.sha256(batch_source.encode("utf-8")).hexdigest()
        return self.guidance_ack_batches_dir / turn_digest / f"{batch_digest}.json"

    # LLM: A provider call id is host-generated and immutable. Hashing it under the exact turn
    # yields one atomic provider-boundary authority without exposing identifiers in filenames.
    # 函数用途: 返回一次模型物理调用所对应的补充消息提交批次文件。
    def guidance_submission_batch_path(
        self,
        expected_turn_id: str,
        provider_call_id: str,
    ) -> Path:
        turn_digest = hashlib.sha256(expected_turn_id.encode("utf-8")).hexdigest()
        batch_digest = hashlib.sha256(provider_call_id.encode("utf-8")).hexdigest()
        return self.guidance_submission_batches_dir / turn_digest / f"{batch_digest}.json"

    # LLM: One sanitized path per thread is the sole durable goal record authority.
    # 函数用途: 返回当前 conversation thread 唯一的持续目标文件路径。
    def goal_path(self, thread_id: str) -> Path:
        return self.goals_dir / f"{safe_file_stem(thread_id)}.json"

    # LLM: 只按结构化 urgency 与唤醒 ID 沿用队列路径，不能从正文判断紧急程度。
    # 函数用途: 定位待处理唤醒文件，不生成或消费唤醒。
    def wake_signal_path(self, signal: WakeSignal) -> Path:
        return self.wake_queue_dir / wake_urgency(signal.urgency) / f"{signal.wake_signal_id}.json"

    # LLM: 唤醒 ID 按不透明 ID 合同拒绝式校验，不能借 ID 跨出目录；尝试账是该唤醒失败计数的唯一权威。
    # 函数用途: 定位一条唤醒的尝试账文件。
    def wake_attempt_path(self, wake_signal_id: str) -> Path:
        return self.wake_attempts_dir / f"{validate_opaque_id(wake_signal_id, kind='wake_signal_id')}.json"

    # LLM: 已结案唤醒的唯一位置；发布层把它当作与 pending/handled 并列的第三个安装位置。
    # 函数用途: 定位一条已结案唤醒的记录文件。
    def wake_quarantine_path(self, wake_signal_id: str) -> Path:
        return self.wake_quarantine_dir / f"{validate_opaque_id(wake_signal_id, kind='wake_signal_id')}.json"

    # LLM: 结案时读不出的 pending 信封原字节的留档位置；同一 ID 只有一份，重放遇到它拒绝（WAKE_REPLAY_SOURCE_UNREADABLE）。
    # 函数用途: 定位一条读不出的唤醒信封留档文件。
    def wake_quarantine_unreadable_path(self, wake_signal_id: str) -> Path:
        return self.wake_quarantine_unreadable_dir / f"{validate_opaque_id(wake_signal_id, kind='wake_signal_id')}.json"

    # LLM: 结案时读不出的尝试账原字节的留档位置；结案记录的 ledger_preserved_at 指向它，供排查，不参与任何判定。
    # 函数用途: 定位一条坏尝试账的留档文件。
    def wake_quarantine_ledger_path(self, wake_signal_id: str) -> Path:
        return self.wake_quarantine_ledger_dir / f"{validate_opaque_id(wake_signal_id, kind='wake_signal_id')}.json"

    # LLM: 归档后的结案记录位置；归档只换物理位置、不改发布语义：发布层把它当作 pending/handled/quarantine 之后的第四个
    #   只读安装位置（store_wake_publication._installed_signal），同键再发布返回原结案信号（failed_permanently），不会发布出
    #   新一代。重放遇到它拒绝（WAKE_REPLAY_ARCHIVED）。坏账留档与读不出的信封在 archive 下的 ledger/、unreadable/ 子目录里，
    #   与原位置同名。
    # 函数用途: 定位一条已归档的结案记录文件。
    def wake_quarantine_archive_path(self, wake_signal_id: str) -> Path:
        return self.wake_quarantine_archive_dir / f"{validate_opaque_id(wake_signal_id, kind='wake_signal_id')}.json"

    # LLM: 去重键与线程共同决定原回执路径，不增加第二份投递状态。
    # 函数用途: 定位精确去重键的唤醒回执文件。
    def wake_dedupe_path(self, thread_id: str, dedupe_key: str) -> Path:
        return (
            self.wake_dedupe_dir / f"{safe_file_stem(thread_id)}.{safe_file_stem(dedupe_key)}.json"
        )

    # LLM: thread/task使用完整摘要寻址；锁文件不承载执行或投递状态，不扫描历史代次。
    # 函数用途: 为同任务责任检查与发布提供唯一串行化位置。
    def wake_task_lock_path(self, thread_id: str, task_id: str) -> Path:
        digest = hashlib.sha256(json.dumps([thread_id, task_id], separators=(",", ":")).encode()).hexdigest()
        return self.wake_task_locks_dir / f"{digest}.guard"
