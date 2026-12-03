"""宿主声明的本机会话标识与 transcript 交付能力。"""

LOCAL_CHAT_CHANNEL = "chat"
LOCAL_CHAT_SOURCE = "cli_chat"
LOCAL_AGENT_USER_ID = "local-agent"

# LLM: 本地会话路由的交付提交是权威 transcript append，不能按“未注册 IM”
# 处理。真实富 TUI 使用独立的 ``tui`` channel 身份，它和 CLI/chat 一样由
# ConversationStore 交付；未知外部通道仍不在此集合中并保持 fail-closed。
# 常量用途: 声明由 Gateway/CLI/TUI 的权威会话库直接承诺的路由能力。
TRANSCRIPT_DELIVERY_CHANNELS = frozenset(
    {"", "internal", "local", "cli", "terminal", "chat", "tui", "gateway-cli", "http"}
)


# LLM: 本地 transcript 能力只读程序声明的通道事实，不从模型正文、目标或
# adapter 建立失败推断。
# 函数用途: 判断一个路由是否可以用本地权威会话追加作为真实交付回执。
def supports_transcript_delivery(channel: str) -> bool:
    return str(channel or "").strip().lower() in TRANSCRIPT_DELIVERY_CHANNELS
