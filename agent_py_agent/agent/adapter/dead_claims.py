from __future__ import annotations

"""LLM: 认领一条消息有 120 秒租约；适配器被杀后，租约没到期的那些原来要干等。这里只管一件事：上一个认领者确实死了，就把认领放掉。

模块用途: 适配器重启后，马上接回上一个进程没办完的消息和回复。
"""

import logging
import sqlite3
import time
import uuid
from typing import TYPE_CHECKING

from ..io.projection_read_error import ProjectionReadUnavailableError

if TYPE_CHECKING:
    from .delivery import GatewayReplyDeliveryStore
    from .ingress import GatewayIngressStore

_LOGGER = logging.getLogger(__name__)


# LLM: 进程号用完会再发给别人，所以主机和起始时间一起写进名字，重启后的适配器凭这三样认得出它死没死。
#   起始时间这一刻问不出来就空着：空的认不出死活，照旧等租约到期。
# 函数用途: 给本进程的一个工作者起认领用的名字。
def claimant_name(kind: str) -> str:
    from ..gateway_parts.daemon_metadata import build_process_identity

    identity = build_process_identity()
    return f"{kind}:{identity['pid']}:{uuid.uuid4().hex}:{identity['host_id']}:{identity['start_time'] or ''}"


# LLM: 只有查实了才算死：别的主机、认不出的名字（上一版写的、配置里自己起的）、系统不让问的，都不算。
# 函数用途: 认领者的名字里写着的那个进程，是不是确实已经死了。
def claimant_is_dead(owner: str) -> bool:
    from ..gateway_parts.daemon_metadata import process_identity_is_live

    parts = owner.split(":", 4)
    if len(parts) != 5 or not parts[1].isdecimal():
        return False
    _kind, pid, _worker, host_id, start = parts
    return process_identity_is_live({
        "host_id": host_id, "pid": int(pid), "start_time": int(start) if start.isdecimal() else start,
    }) is False


# LLM: 工作者的线程起来时做一次。认领着的要到租约到期才“到点”，所以从此刻往后翻，一页一页翻完；放掉走原来的 epoch 核对，
#   别的字段一个不动（回送记录里的外发标记留着，接着发时用的还是同一个去重编号）。没做成就照旧等租约到期。
# 函数用途: 把已经死掉的进程留下的认领都放掉，返回放掉了几条。
def release_dead_claims(store: GatewayIngressStore | GatewayReplyDeliveryStore) -> int:
    dead: dict[str, bool] = {}
    released, after = 0, (time.time(), float("inf"), "")
    try:
        while after is not None:
            page, after = store.waiting_page(after)
            for record in page:
                owner = record.claim_owner
                if owner and owner not in dead:
                    dead[owner] = claimant_is_dead(owner)
                if owner and dead[owner]:
                    released += store.release_claim(record, owner=owner, epoch=record.claim_epoch) is not None
    except (OSError, sqlite3.Error, ProjectionReadUnavailableError) as exc:  # keep: 租约还在，到期照样有人接着办
        _LOGGER.warning("adapter takeover of dead claims stopped error_type=%s", type(exc).__name__)
    return released
