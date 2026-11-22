"""技能提案持久状态，供业务校验与命令选项共用。"""

PROPOSAL_PENDING = "pending_confirmation"
PROPOSAL_COMMITTED = "committed"
PROPOSAL_REJECTED = "rejected"
PROPOSAL_STATUSES = frozenset({PROPOSAL_PENDING, PROPOSAL_COMMITTED, PROPOSAL_REJECTED})
