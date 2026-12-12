"""固定脚本可用 python3 -m agent_py_agent.cred_http 读取响应正文。"""
import argparse
import shutil
import sys

from .runtime_sdk import credential_request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("target")
    parser.add_argument("method")
    parser.add_argument("path_or_url")
    parser.add_argument("--headers", help="JSON 对象")
    parser.add_argument("--body", help="文本请求体")
    try:
        reply = credential_request(**vars(parser.parse_args()))
        if reply["body"] is None:
            with open(reply["body_path"], "rb") as stream:
                shutil.copyfileobj(stream, sys.stdout.buffer)
        else:
            sys.stdout.buffer.write(reply["body"])
    except RuntimeError as exc:
        parser.exit(1, f"{exc}\n")


if __name__ == "__main__":
    main()
