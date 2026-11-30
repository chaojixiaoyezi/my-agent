# my-agent 企业规模化容器镜像(Tier 5 部署)。多阶段:build 装依赖、runtime 精简。
# 同一镜像跑两种进程:ASGI 入站(默认 CMD)与 worker(清单里覆盖 command)。
#
# 运行边界:
#  - tini 作 PID 1:转发信号给整组 + 回收孤儿子进程(my-agent 跑大量工具子进程);
#  - 非 root 运行(USER appuser):避免默认扩大应用权限。
#  - HEALTHCHECK 打 /healthz:容器层存活探测。

# 默认使用标准 Python 3.14；设置 PYTHON_FREE_THREADED=1 选择 3.14t。
# 普通3.14与3.14t均使用纯Python psycopg，目标系统必须保留libpq5。
ARG PYTHON_FREE_THREADED=0
FROM ghcr.io/astral-sh/uv:latest AS uv

FROM debian:trixie-slim AS python1
COPY --from=uv /uv /usr/local/bin/uv
ENV UV_PYTHON_INSTALL_DIR=/opt/python UV_PYTHON_BIN_DIR=/usr/local/bin
RUN apt-get update && apt-get install -y --no-install-recommends ca-certificates libpq5 \
    && rm -rf /var/lib/apt/lists/* \
    && uv python install --default 3.14t

FROM python:3.14-slim-trixie AS python0
COPY --from=uv /uv /usr/local/bin/uv

# 固定官方发行资产及摘要，在与最终镜像相同的 Debian 发行版验证二进制 ABI。
FROM python:3.14-slim-trixie AS owner-observer
ARG TARGETARCH
ARG WATCHMAN_ARCHIVE_URL=https://github.com/facebook/watchman/releases/download/v2026.07.27.00/watchman-v2026.07.27.00-linux.zip
ARG WATCHMAN_ARCHIVE_SHA256=e02227ea30fc07af4131f4c00b851d270dd231c24f86b670d46fa7c9aa95b022
COPY deploy/install_watchman.py /opt/observer-verify/install_watchman.py
RUN python /opt/observer-verify/install_watchman.py --target-arch "${TARGETARCH:-amd64}" \
    --url "$WATCHMAN_ARCHIVE_URL" --sha256 "$WATCHMAN_ARCHIVE_SHA256"

FROM python${PYTHON_FREE_THREADED} AS build
WORKDIR /app
# 3.14t 的 PyCryptodome 需要从源码构建，编译器和 C 头文件只进入 build 阶段。
ARG PYTHON_FREE_THREADED
RUN if [ "$PYTHON_FREE_THREADED" = 1 ]; then \
      apt-get update && apt-get install -y --no-install-recommends gcc libc6-dev \
      && rm -rf /var/lib/apt/lists/*; \
    fi
ARG MY_AGENT_GIT_SHA
COPY pyproject.toml setup.py package_boundary_policy.py README.md LICENSE NOTICE ./
COPY agent_py_agent ./agent_py_agent
# 独立 venv 为两个 ABI 提供统一的包搜索路径。
RUN python_version=3.14 \
    && if [ "$PYTHON_FREE_THREADED" = 1 ]; then python_version=3.14t; fi \
    && uv venv --no-python-downloads --python "$python_version" /opt/venv \
    && uv pip install --python /opt/venv/bin/python --no-cache ".[scale,secrets]" \
    && uv pip check --python /opt/venv/bin/python

FROM python${PYTHON_FREE_THREADED} AS runtime
# tini:轻量 init,PID 1 信号转发 + 僵尸回收。
# bubblewrap:执行节点的强制用户命令隔离；系统包优先于 wheel 内 vendor 离线版本，
# 避免 vendor ELF 与镜像 glibc/libcap 漂移。
RUN apt-get update && apt-get install -y --no-install-recommends bubblewrap tini libpq5 \
    tesseract-ocr tesseract-ocr-eng tesseract-ocr-chi-sim tesseract-ocr-chi-tra \
    && rm -rf /var/lib/apt/lists/*
COPY --from=owner-observer /opt/owner-observer/bin/ /usr/local/bin/
COPY --from=owner-observer /opt/owner-observer/lib/ /usr/local/lib/
COPY deploy/WATCHMAN_NOTICES.md /usr/local/share/licenses/owner-observer/NOTICE.md
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8080 PATH="/opt/venv/bin:${PATH}"
# 非 root:固定 uid 便于 K8s runAsUser 对齐
RUN useradd -r -u 10001 -m appuser
USER 10001
# 构建期验证最终镜像里的 bwrap 能加载；namespace/mount 真自检在 worker 启动和
# K8s readiness 中运行，因为那才是最终节点的真实 seccomp/userns 环境。
RUN python -m agent_py_agent.agent.tooling.sandbox --binary-only --quiet
RUN PSYCOPG_IMPL=python python -c 'import psycopg'
# 从最终虚拟环境验证真实 Watchman cookie，探针脚本只在本次构建挂载。
RUN --mount=type=bind,source=deploy/verify_owner_observer.py,target=/tmp/verify_owner_observer.py \
    watchman --version && python /tmp/verify_owner_observer.py --skip-parent-death
EXPOSE 8080
# PID 1 = tini;-g 把信号转发给整个进程组(回收工具子进程)
ENTRYPOINT ["/usr/bin/tini", "-g", "--"]
# 默认起 ASGI 入站;worker Deployment 用 command 覆盖成 worker_entry
CMD ["python", "-m", "agent_py_agent.agent.asgi_entry"]
HEALTHCHECK --interval=15s --timeout=3s --start-period=10s --retries=3 \
    CMD ["python", "-c", "import sys,urllib.request; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/healthz').status==200 else 1)"]
