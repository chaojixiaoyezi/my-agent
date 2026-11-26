"""S5-8 / D-9：竞争感知的 owner 公平份额，停泊长轮询与原生流池共用的新准入判定。

无竞争时单个 owner 可借到调用方自己的借用上限（D-9：X = 75%）。出现竞争——低于保障份额的 owner 因池满被拒——时，
已达保障份额的 owner 的新准入被拒，直到饥饿 owner 拿到名额或其记录过期。只限新准入，从不撤销已准入的名额。
"""
from __future__ import annotations

# 到期仍未回来重试的饥饿记录作废，一次性的拒绝不会长期压住其他 owner 的借用。
# 低于保障份额却因池满被拒的 owner 保持“饥饿”的秒数：覆盖一个通知长轮询最长周期（25 s）与客户端重连退避。
OWNER_STARVED_HOLD_SECONDS = 30.0


# 类用途: 记录饥饿 owner，判定新准入是否因竞争被拒。自身不带锁：调用方在自己的准入锁内调用全部方法。
class ContentionFairShare:
    __slots__ = ("capacity", "_starved")

    # LLM: 饥饿表的插入顺序即到期顺序（重新登记先删后插）；条目数不超过池容量。
    # 函数用途: 以池容量初始化空的饥饿表。
    def __init__(self, capacity: int) -> None:
        self.capacity = max(1, int(capacity))
        self._starved: dict[object, float] = {}

    # LLM: 只从表头删到期条目，每次判定摊销 O(到期条目数)。
    # 函数用途: 清除已过保留期的饥饿记录。
    def _prune(self, now: float) -> None:
        starved = self._starved
        while starved:
            owner = next(iter(starved))
            if starved[owner] > now:
                return
            del starved[owner]

    # LLM: 活跃 owner 数 = 持有名额的 owner 数 + 饥饿 owner 数；既持有又饥饿的 owner 计两次，保障份额只会偏小
    #   （对占用多的 owner 更保守），换来 O(1) 判定。下限 1：每个 owner 至少保障一个名额。
    # 函数用途: 返回当前每个 owner 的保障份额。
    def guaranteed(self, holders: int) -> int:
        return max(1, self.capacity // max(1, holders + len(self._starved)))

    # LLM: 调用方只在池满拒绝时调用；已达保障份额的 owner 不算饥饿（它拿到了保障，只是借不到更多）。
    # 函数用途: 登记一次池满拒绝，低于保障份额的 owner 记为饥饿并刷新保留期。
    def note_full(self, owner: object, count: int, holders: int, now: float) -> None:
        self._prune(now)
        if count >= self.guaranteed(holders):
            return
        starved = self._starved
        starved.pop(owner, None)
        if len(starved) >= self.capacity:
            del starved[next(iter(starved))]
        starved[owner] = now + OWNER_STARVED_HOLD_SECONDS

    # LLM: 只在调用方确知该 owner 已没有在等的请求时调用（前台子进程准入的最后一个等待者超时或取消离开）；
    #   饥饿记录只为"还会回来领名额"的 owner 保留，人走了还留着会在保留期内白白挡住空闲名额。
    # 函数用途: 撤销一个 owner 的饥饿登记。
    def forget(self, owner: object) -> None:
        self._starved.pop(owner, None)

    # LLM: 工作保守：有其他饥饿 owner、本 owner 已达保障份额、且空闲名额不多于其他饥饿 owner 数时才拒绝；
    #   空闲足够时照常借用，低于保障份额的 owner 从不因此被拒。放行的 owner 移出饥饿表。
    # 函数用途: 判定一次未超容量的新准入能否放行。
    def admit(self, owner: object, count: int, total: int, holders: int, now: float) -> bool:
        starved = self._starved
        if not starved:
            return True
        self._prune(now)
        others = len(starved) - (owner in starved)
        if others and count >= self.guaranteed(holders) and self.capacity - total <= others:
            return False
        starved.pop(owner, None)
        return True
