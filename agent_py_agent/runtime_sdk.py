"""固定脚本的凭据客户端，仅使用标准库。"""
from __future__ import annotations

import base64
import json
import os
import socket


def credential_request(target, method, path_or_url, *, headers=None, body=None):
    """用本轮绑定的目标发同源请求。body 返回字节，大响应改用临时文件 body_path。"""
    if os.environ.get("MY_AGENT_CREDENTIAL_RPC_NETWORK_DISABLED") == "1":
        raise RuntimeError("NETWORK_DISABLED：本次运行未开放网络，未发送。请取得网络授权后重试，或移除网络请求。")
    path = os.environ.get("MY_AGENT_CREDENTIAL_RPC_SOCKET")
    token_file = os.environ.get("MY_AGENT_CREDENTIAL_RPC_TOKEN_FILE")
    if not path or not token_file:
        raise RuntimeError("CREDENTIAL_NOT_AUTHORIZED：未发送。请在运行脚本时用 credentials 绑定卡片。")
    try:
        with open(token_file, "rb") as stream:
            token = stream.read(65).decode("ascii")
        if len(token) != 64:
            raise ValueError
    except (OSError, ValueError):
        raise RuntimeError("CREDENTIAL_NOT_AUTHORIZED：本轮凭证文件不可用，未发送。请在原脚本运行期间使用 SDK。") from None
    packet = json.dumps({"op": "http", "token": token, "target": target, "method": method,
                         "path_or_url": path_or_url, "headers": headers, "body": body},
                        ensure_ascii=False, allow_nan=False).encode() + b"\n"
    try:
        with socket.socket(socket.AF_UNIX) as client:
            client.settimeout(120)
            client.connect(path)
            client.sendall(packet)
            with client.makefile("rb") as stream:
                reply = json.loads(stream.readline(2 << 20))
    except (OSError, ValueError):
        raise RuntimeError("CREDENTIAL_RPC_INTERRUPTED：宿主连接中断，请先核对请求结果，勿重复提交。") from None
    if "error_code" in reply:
        raise RuntimeError(f'{reply["error_code"]}：{reply["message"]}')
    if reply["body"] is not None:
        reply["body"] = base64.b64decode(reply["body"], validate=True)
    return reply


def credential_json(target: str, method: str, path_or_url: str, *,
                    headers: dict[str, str] | None = None, body: object = None):
    """按 JSON 解析业务响应。"""
    reply = credential_request(target, method, path_or_url, headers=headers, body=body)
    if reply["body"] is not None:
        return json.loads(reply["body"])
    with open(reply["body_path"], "rb") as stream:
        return json.load(stream)
