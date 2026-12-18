"""读者先行的发行边界：这些流还没有带旧版读回凭据的事务导回器。"""
from types import MappingProxyType

# 只用固定的 owner 相对路径检查有无分片；发现只会阻止交接，不能赋予读、写或退役权限。
# 删除登记必须与完整的容量、可重入写回、物理户核对、双旧版读回和新旧再合并合同一同发布。
# 每轮上下文包与运行事实不在此列（主人 12-17 22:2x）：只打包本版启用后的新回合，回退后旧版
# 看不到这些回合、只报缺失，不报错、不重跑、不重发；不导回。旧存量从不打包，旧版照常读。
PENDING_PACK_HANDOFF = MappingProxyType({
    'compact': ('compact_archive', ('segments', 'compact')),
})
