"""读者先行的发行边界：这些流还没有带旧版读回凭据的事务导回器。"""
from types import MappingProxyType

# 只用固定的 owner 相对路径检查有无分片；发现只会阻止交接，不能赋予读、写或退役权限。
# 删除登记必须与完整的容量、可重入写回、物理户核对、双旧版读回和新旧再合并合同一同发布。
PENDING_PACK_HANDOFF = MappingProxyType({
    'context_bundle': ('d_bundle', ('archive', 'segments', 'context_bundle')),
    'runtime_fact': ('f_fact', ('archive', 'segments', 'runtime_fact')),
    'compact': ('compact_archive', ('segments', 'compact')),
})
