# 模块用途: 固化脚本副作用声明 effects 的唯一词表，以及"已启动但失败"的脚本效果裁决（确定失败还是结果未确认）。
from __future__ import annotations

SCRIPT_EFFECTS_KEY = 'effects'
# 模型可声明的三类；每类一句话含义同时用于工具说明与拒绝回执。
SCRIPT_EFFECTS_MEANINGS: dict[str, str] = {
    'read_only': '只读取和计算：除了本次输出之外不改动任何东西（文件、数据库、消息、远端系统都不改）；失败或重跑都没有外部影响。',
    'idempotent': '可能写外部系统，但用同样输入重复执行结果相同（例如按主键覆盖写）；重跑安全。',
    'external': '可能产生不能安全重复的外部效果（发消息/邮件、下单、付款、删除、追加写）。',
}
# 宿主自动登记（候选固化、草稿提升、资产图采纳）显式写入的值；按 external 对待，通知里请 agent 补声明。
SCRIPT_EFFECTS_UNDECLARED = 'undeclared'
# 只有这三种依据能证明同一次执行可以自动重放；process_completed 说明脚本已跑完、效果已发生。
REPLAY_SAFE_EFFECT_BASES = frozenset({'sandbox_no_network', 'declared_read_only', 'declared_idempotent'})


class ScriptEffectsError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


# 函数用途: 读取脚本记录上的声明；缺失或非法一律按 undeclared 报告（不改写记录）。
def script_effects(record) -> str:
    metadata = record.get('metadata') if isinstance(record, dict) else None
    value = metadata.get(SCRIPT_EFFECTS_KEY) if isinstance(metadata, dict) else None
    return value if value in SCRIPT_EFFECTS_MEANINGS else SCRIPT_EFFECTS_UNDECLARED


# 函数用途: 生成给模型/用户看的声明说明，列出允许值和各自含义。
def effects_guidance() -> str:
    values = '；'.join(f'{name}：{meaning}' for name, meaning in SCRIPT_EFFECTS_MEANINGS.items())
    return (f'effects 是脚本副作用声明，取值 read_only、idempotent、external 之一（{values}）。'
            '只有脚本除了自身输出之外什么都不改时才声明 read_only；拿不准就声明 external。')


# 函数用途: 给出补声明的一行命令，供通知、/status 与拒绝回执复用。
def declare_effects_command(script_id: str) -> str:
    return f'scripts update script_id={script_id} effects=read_only|idempotent|external'


# 函数用途: 校验模型提交的 effects；required=True（新建或改了逻辑）时缺失即拒绝，不替模型补默认值。
def validate_effects_declaration(value, *, required: bool) -> str | None:
    if value is None:
        if required:
            raise ScriptEffectsError('SCRIPT_EFFECTS_REQUIRED', (
                '新建脚本或修改脚本逻辑时必须在最外层参数 effects 里声明副作用。' + effects_guidance()))
        return None
    if value not in SCRIPT_EFFECTS_MEANINGS:
        raise ScriptEffectsError('SCRIPT_EFFECTS_INVALID', (
            f'effects={value!r} 不是允许值。' + effects_guidance()))
    return value


# 依据只读已执行的结构化事实：清理是否核实、宿主投递是否已开始受理、沙箱实际出站、数据源、退出码与声明；不看输出正文。
# 函数用途: 裁决已启动却失败的一次脚本执行，返回 (effect_outcome, effect_basis)。
def classify_started_failure(*, error_code: str, exit_code, cleanup_failed: bool, network_access,
                             has_sources: bool, effects: str, delivery_unverified: bool = False) -> tuple[str, str]:
    if cleanup_failed:
        # 进程组未确认回收，子进程可能仍在运行。
        return 'unknown', 'process_cleanup_unverified'
    if delivery_unverified:
        # 宿主已受理过本次的投递意向，或受理途中出错：消息可能已发出，脚本自己的沙箱与声明管不到这一步。
        return 'unknown', 'delivery_unverified'
    if network_access is False and not has_sources:
        return 'failed', 'sandbox_no_network'
    if effects == 'read_only':
        return 'failed', 'declared_read_only'
    if effects == 'idempotent':
        return 'failed', 'declared_idempotent'
    if type(exit_code) is int and exit_code == 0 and error_code not in ('SCRIPT_TIMEOUT', 'CANCELLED'):
        # 进程自己正常退出，只是输出不合约：效果（若有）已经发生，不是"不确定"。
        return 'failed', 'process_completed'
    return 'unknown', 'undetermined'
