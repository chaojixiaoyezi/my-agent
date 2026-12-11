"""TUI 的业务命令适配；只消费明确 slash，不读取 Owner 业务文件。"""
from __future__ import annotations

# LLM: TUI 与聊天共用 BusinessCommandSession；当前空间由宿主认证会话持久化，客户端不缓存选择。
# 命令执行过程持有线程锁避免并发渲染交织，不读取底层文件系统（V02-02 / V07-03 / V13-03）。
# 模块用途: 统一适配 /space 与 /team 的终端交互命令。
import json
import threading
from collections.abc import Callable

from ..space_commands import (
    BusinessCommandSession,
    business_client_for_agent,
    consume_business_command,
)


# LLM: 拦截并消费以 /space 或 /team 开头的显式命令，展示标准回执。
# 函数用途: 处理 TUI 与命令行交互中的业务空间与团队控制命令。
def handle_tui_business_command(raw: str, *, agent: object, print_line: Callable[[str], None],
                                session_id: str = '') -> bool:
    if raw.strip().partition(' ')[0] not in {'/space', '/team'}:
        return False
    session = getattr(agent, '_tui_business_command_session', None)
    if session is None or getattr(agent, '_tui_business_command_scope', '') != session_id:
        session = BusinessCommandSession(business_client_for_agent(agent, conversation_id=session_id))
        agent._tui_business_command_session = session
        agent._tui_business_command_scope = session_id
    lock = getattr(agent, '_tui_business_command_lock', None)
    if lock is None:
        lock = threading.Lock()
        agent._tui_business_command_lock = lock
    try:
        with lock:
            result = consume_business_command(raw, session=session)
        if result and result.get('ok') and (raw.strip().startswith('/space use ') or raw.strip() == '/space clear'):
            selected = result['data']['space_id']
            print_line('当前会话空间：默认' if selected is None else f'当前会话空间：{selected}')
        else:
            print_line(json.dumps(result, ensure_ascii=False))
    except (ValueError, TypeError) as exc:
        print_line(f'业务命令未发送：{exc}')
    return True
