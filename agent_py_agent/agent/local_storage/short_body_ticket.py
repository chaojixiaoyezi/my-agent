"""K2a 已发布读票的值和持久标记。不持有连接或维护/写能力。"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path

SHORT_BODY_CURSOR = "local_store_short_body.v1"
EXPORT_KEY = "local_store_short_body_export.v1"
CLOSED_KEY = "local_store_short_body_closed.v1"


@dataclass(frozen=True, slots=True)
class ForegroundReadTicket:
    db: Path
    identity: str
    epoch: str
    generation: str | None

    @classmethod
    def from_metadata(cls, store, row):
        # 换代原语对老库未登记的 local_db_epoch 视作首代；仍区分“缺行”和显式 1。
        if row is None:
            return None
        raw, identity, generation = row
        if (not identity or identity != store._events_db_identity
                or (generation is not None and (not isinstance(generation, str)
                    or not re.fullmatch(r"[1-9][0-9]*", generation)))):
            return None
        try:
            cursor = json.loads(raw)
        # absent: 元数据游标不是 JSON 就不是本版写的票，与上面其它形状不符同样答没有票
        except (TypeError, ValueError):
            return None
        if not isinstance(cursor, dict) or type(cursor.get("inventory")) is not int or cursor["inventory"] != 1:
            return None
        epoch = cursor.get("epoch")
        if not isinstance(epoch, str) or not re.fullmatch(r"[0-9a-f]{64}:[0-9a-f]{32}:[0-9]+:[0-9]+", epoch):
            return None
        return cls(store.db_path, identity, epoch, generation)

    def check_local(self, store, conn):
        return store._short_body_ticket_in(conn) == self
