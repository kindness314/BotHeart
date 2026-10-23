# ============================================================
# BotHeart all-in-one 镜像:QQ NT + NapCat + BotHeart + Qdrant + 内嵌 dockerd(沙箱 DinD) 单容器
#
# 基础镜像 mlikiowa/napcat-docker(Ubuntu 22.04)内置:
#   - QQ NT Linux(/opt/QQ/qq)+ Xvfb 虚拟显示
#   - NapCat.Shell.zip(/app/NapCat.Shell.zip,首次启动解压到 /app/napcat)
#   - gosu / ffmpeg / curl / unzip 等运行时
# 本层追加:Python 3.12(uv 安装,规避镜像内 apt 依赖冲突)+ BotHeart + Qdrant
#   + dockerd 静态二进制 + 沙箱 rootfs(阶段一)。
#
# 构建(国内网络可切换镜像源):
#   docker build -f docker/Dockerfile \
#     --build-arg NAPCAT_IMAGE=docker.m.daocloud.io/mlikiowa/napcat-docker:latest \
#     --build-arg PIP_INDEX_URL=https://pypi.tuna.tsinghua.edu.cn/simple \
#     --build-arg GITHUB_MIRROR=https://gh.m.daocloud.io/https://github.com \
#     --build-arg APT_MIRROR=http://mirrors.aliyun.com \
#     --build-arg DOCKER_CE_MIRROR=https://mirrors.aliyun.com/docker-ce/linux/static \
#     -t botheart:latest .
# ============================================================
# FROM 引用的 ARG 必须在首个 FROM 之前(全局作用域)声明
ARG NAPCAT_IMAGE=mlikiowa/napcat-docker:latest

# ============================================================
# 阶段一:沙箱 rootfs(与 docker/Dockerfile.sandbox 内容一致,供原生运行单独构建)
# Docker 部署下不构建独立沙箱镜像,而是把 rootfs 打成 tar 烤进主镜像,
# 由容器内嵌套的 dockerd(DinD)在首启时 docker import 为 botheart-sandbox:latest。
# ============================================================
FROM python:3.12-slim AS sandbox-rootfs

# 沙箱 rootfs 的 Debian 源(只给主机部分,如 http://mirrors.aliyun.com;/debian 与 /debian-security 路径自动保留)
# 注:Docker Desktop NAT 下 apt 默认 HTTP 管道化会假死,必须 Pipeline-Depth=0
ARG APT_MIRROR=""
RUN if [ -n "${APT_MIRROR}" ]; then \
        sed -i "s|http://deb.debian.org|${APT_MIRROR}|g" /etc/apt/sources.list.d/debian.sources; \
    fi \
    && apt-get -o Acquire::http::Pipeline-Depth=0 -o Acquire::https::Pipeline-Depth=0 update \
    && apt-get -o Acquire::http::Pipeline-Depth=0 -o Acquire::https::Pipeline-Depth=0 \
        install -y --no-install-recommends fonts-noto-cjk \
    && rm -rf /var/lib/apt/lists/*

ARG PIP_INDEX_URL=""
RUN if [ -n "${PIP_INDEX_URL}" ]; then pip config set global.index-url "${PIP_INDEX_URL}"; fi \
    && pip install --no-cache-dir numpy pandas matplotlib

WORKDIR /app
COPY botheart/sandbox/runner.py /app/runner.py

# 导出 rootfs tar:排除运行时挂载点内容(保留空目录,/tmp 是 runner 的 HOME)
FROM sandbox-rootfs AS sandbox-export
RUN tar --exclude='./proc/*' --exclude='./sys/*' --exclude='./dev/*' --exclude='./run/*' \
        --exclude='./tmp/*' --exclude='./sandbox-rootfs.tar' \
        -C / -cf /sandbox-rootfs.tar .

FROM ${NAPCAT_IMAGE}

ARG GITHUB_MIRROR="https://github.com"

# ---------- uv（装 Python + 装依赖；镜像内 apt 状态与 linuxqq 冲突，不可用） ----------
# GitHub 镜像偶发 SSL 断流(与 qdrant 同款问题),加外层重试;全部失败则构建失败
RUN ok=0; for i in 1 2 3 4 5; do \
        curl -fSL --retry 3 --retry-all-errors "${GITHUB_MIRROR}/astral-sh/uv/releases/latest/download/uv-x86_64-unknown-linux-gnu.tar.gz" \
            -o /tmp/uv.tar.gz && ok=1 && break; \
        echo "uv 下载失败(第 ${i} 次),5s 后重试"; sleep 5; \
    done; [ "${ok}" = 1 ] \
    && tar -xzf /tmp/uv.tar.gz -C /usr/local/bin --strip-components=1 \
    && rm /tmp/uv.tar.gz

# ---------- Python 3.12（python-build-standalone，glibc 2.17+ 兼容） ----------
ENV UV_PYTHON_INSTALL_MIRROR="${GITHUB_MIRROR}/astral-sh/python-build-standalone/releases/download"
RUN uv python install 3.12 \
    && uv venv /opt/venv --python 3.12
ENV PATH="/opt/venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# ---------- BotHeart ----------
# 先拷依赖声明再拷源码，利用 Docker 层缓存
WORKDIR /app
COPY pyproject.toml ./
COPY botheart/ ./botheart/
COPY docker/ ./docker/
ARG PIP_INDEX_URL=""
ENV UV_INDEX_URL="${PIP_INDEX_URL}"
RUN uv pip install --python /opt/venv/bin/python --no-cache .

# ---------- Qdrant 静态二进制(向量库,容器内 127.0.0.1:6333) ----------
# QDRANT_MIRROR 独立开关:GitHub 直连抖断时单独切镜像,不影响 uv 层缓存
ARG QDRANT_MIRROR="${GITHUB_MIRROR}"
ARG QDRANT_VERSION=v1.19.1
# GitHub 直连偶发 SSL 断流(实测),加外层重试;全部失败则构建失败
RUN ok=0; for i in 1 2 3 4 5; do \
        curl -fSL --retry 3 --retry-all-errors "${QDRANT_MIRROR}/qdrant/qdrant/releases/download/${QDRANT_VERSION}/qdrant-x86_64-unknown-linux-musl.tar.gz" \
            -o /tmp/qdrant.tar.gz && ok=1 && break; \
        echo "qdrant 下载失败(第 ${i} 次),5s 后重试"; sleep 5; \
    done; [ "${ok}" = 1 ] \
    && tar -xzf /tmp/qdrant.tar.gz -C /usr/local/bin qdrant \
    && rm /tmp/qdrant.tar.gz

# ---------- 内嵌 dockerd(沙箱 DinD;镜像内 apt 不可用,用官方静态二进制) ----------
# 沙箱容器全部 network=none 且由容器内 dockerd 管理,不依赖宿主机 Docker socket
ARG DOCKER_CE_MIRROR="https://download.docker.com/linux/static"
ARG DOCKER_CE_VERSION=27.5.1
# 与 uv/qdrant 同款问题：镜像源偶发 SSL 断流，加外层重试
RUN ok=0; for i in 1 2 3 4 5; do \
        curl -fSL --retry 3 --retry-all-errors "${DOCKER_CE_MIRROR}/stable/x86_64/docker-${DOCKER_CE_VERSION}.tgz" \
            -o /tmp/docker.tgz && ok=1 && break; \
        echo "dockerd 下载失败(第 ${i} 次),5s 后重试"; sleep 5; \
    done; [ "${ok}" = 1 ] \
    && tar -xzf /tmp/docker.tgz -C /usr/local/bin --strip-components=1 \
    && rm /tmp/docker.tgz

# ---------- 沙箱 rootfs(首启时由 entrypoint docker import 为沙箱镜像) ----------
COPY --from=sandbox-export /sandbox-rootfs.tar /opt/sandbox-rootfs.tar

# ---------- 运行时环境 ----------
ENV BOTHEART_DOCKER=1 \
    BOTHEART_NAPCAT_WS_URL=ws://127.0.0.1:3001 \
    BOTHEART_QDRANT_URL=http://127.0.0.1:6333 \
    FASTEMBED_CACHE_PATH=/app/data/fastembed_cache \
    QDRANT__STORAGE__STORAGE_PATH=/app/data/qdrant/storage

# 仅暴露管理面板；3001/6333/6099 均容器内回环，不对外
EXPOSE 8080

ENTRYPOINT ["/bin/bash", "/app/docker/entrypoint.sh"]
