# LLM: 参数说明只补充工具级规则；role索引只挂item，包引用经 allowed_skills 解析，不从资料线索推断授权。
#   effort 是用户八档而不是供应商原始字段，创建时冻结，发送时沿唯一换算表过滤模型声明。
# 模块用途: 集中保存派工参数与示例；保留 exact covers、模型、角色、工作区和显式包授权含义。

from __future__ import annotations

_CREATE_USE_CASES = [
    "将可并行的独立任务分给不同角色，分别核验交付物",
    "把大范围检索或独立验证交给隔离上下文，只接收结论",
]
_CREATE_KEYWORDS = ["子代理", "派工", "拆分", "任务", "分别", "分头", "并行", "不同项目", "各项目", "subagent", "delegate", "spawn"]
_CREATE_PARAMETER_DETAILS = {
    "goal": "每项必填。写清目标、约束、交付及互不重叠的文件或模块范围。",
    "persistent_goal": "仅明确要求持续推进时填目标正文，默认普通派工。",
    "covers": "承接时勿漏 items 或 coverage.targets 的原 id。未知、关闭或重复会整批拒绝。返工先重开，不拿无关 id 顶替。未绑定项由父级核实更新。",
    "description": "本项职责短标题，勿复制整批说明。",
    "role": "默认 worker。可用角色模板索引（标识、职责、能力）\n{role_template_index}",
    "agent_name": "展示名，不影响权限。",
    "model": "用 user_config 或 self_map 查获准的模型名或编号，同名用编号。省略、空串或 null 继承父级，勿传密钥。",
    "effort": "推理强度，默认继承，按模型能力换算。",
    "tool_preset": "默认自动。read_only 只读，none 不覆盖自动策略。",
    "allowed_tools": "初选，普通角色会补齐默认工具。精确限制用 delegation_constraints.permitted_tools。",
    "allowed_skills": "按项授权技能名、stable_id 或 capability:<package_id>，写入目标或资料不授权。",
    "plan": "初始步骤。",
    "input_refs": "资料线索，如文件、网址或产物引用。",
    "output_files": "工作区内交付路径，可共享任务根目录。仅供协调，非必填。",
    "artifact_refs": "已有产物引用。",
    "replacement_for_run_ids": "要接管的旧运行编号。",
    "review_requirement_id": "独立审核候选编号，宿主另核身份、任务和版本。",
    "long_running": "仅持续值守时启用，仍检查进展。",
    "service_window_seconds": "配合 long_running，填最短值守秒数。",
    "delegation_constraints": "仅可收紧父级授权。",
}
_CREATE_INPUT_MEDIA_DETAILS = {
    "input_media_refs": "仅复制本会话 INPUT_MEDIA_MANIFEST 中的 media_ref，勿传路径。模型须支持该媒体。",
}
_CREATE_EXAMPLES = [
    '{"tool":"create_subagents","batch_summary":"完成现有Todo","items":[{"goal":"实现req-03用户模块","covers":["req-03"],"description":"实现用户模块","output_files":["src/auth/"]},{"goal":"补齐req-04测试","covers":["req-04"],"description":"补齐模块测试","role":"tester"}]}',
    '{"tool":"create_subagents","items":[{"goal":"实现用户认证模块并写到platform/auth/，要可运行","description":"实现用户认证","output_files":["platform/auth/"]}]}',
    '{"tool":"create_subagents","items":[{"goal":"完成清单外的独立资料A","description":"核对资料A","input_refs":["data/a.md"]},{"goal":"完成清单外的独立资料B","description":"核对资料B","input_refs":["data/b.md"]}]}',
]
