"""退回旧版前，把一个人记在自己库里的小文件和专用表放回旧版认得的文件里：所有导出函数都登记在这一处。"""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from ..agent.user_space import kept_files

TableExport = tuple[tuple[str, ...], Callable[[Path], list[Path]]]


# LLM: 新增旧版没有的表时在这里加一行（表名、导出函数）；漏加的表退回旧版后就看不到了，由 test_fc_kept_export 逐表核对。
# 函数用途: 列出个人库里的专用表，以及把它们写回旧文件的函数。
def person_table_exports() -> tuple[TableExport, ...]:
    from ..agent.conversation.guidance_pending_index import export_guidance_to_files
    from ..agent.conversation.observation_index import export_observations_to_files
    from ..agent.user_space.fr_export_fc_d import export_wake_state_to_1208
    from ..agent.user_space.fr_export_fc_e import export_token_ledgers_to_1208

    return (
        (("conversation_guidance_entries", "conversation_guidance_delivered", "conversation_guidance_errors",
          "conversation_guidance_replies"), export_guidance_to_files),
        (("conversation_observations", "conversation_observation_acks"), export_observations_to_files),
        (("wake_locators", "wake_root_locators", "wake_meta"), export_wake_state_to_1208),
        (("tok_turns", "tok_summary"), export_token_ledgers_to_1208),
    )


# LLM: 专用表先导，小文件表最后导：它在最后一步才擦掉全部“已进库”标记，中途被杀时剩下的下次还会导。
# 函数用途: 导出一个人的全部内容，返回写回的文件。
def export_person(owner_home: Path) -> list[Path]:
    written = [path for _tables, export in person_table_exports() for path in export(owner_home)]
    return [*written, *kept_files.export_all(owner_home, scope="user")]
