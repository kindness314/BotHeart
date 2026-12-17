#!/bin/bash
# ============================================================
# BotHeart all-in-one 入口:Xvfb + Qdrant + 内嵌 dockerd(沙箱)+ BotHeart(NapCat/QQ 由 BotHeart 面板托管)
#
# 进程编排:
#   1. 数据目录与权限(QQ 数据须 napcat 用户可写)
#   2. 反检测:删除容器标记文件(QQ NT 会检测运行环境)
#   3. Xvfb 虚拟显示(QQ NT 需要 DISPLAY=:1)
#   4. Qdrant 向量库(容器内 127.0.0.1:6333)
#   5. 内嵌 dockerd(沙箱 DinD;沙箱容器全部 network=none,无需网桥/iptables)
#   6. BotHeart 主程序(前台,PID 1 语义;QQ/NapCat 由 NapCatManager 拉起)
#
# 完整反检测（mount --bind 伪装 cgroup/DMI/mountinfo 等）需容器特权
# （cap_add: SYS_ADMIN），默认部署不启用——官方镜像在非特权下亦跳过这些步骤。
# ============================================================
set -e
umask 077
trap "" SIGPIPE

log() { echo "[entrypoint] $*"; }

# ---------- 1. 数据目录与权限 ----------
mkdir -p /app/data /app/.config/QQ /app/data/qdrant /app/data/fastembed_cache
chmod 700 /app/data /app/data/qdrant 2>/dev/null || true
chmod 600 /app/.env /app/docker/.env /app/data/admin_token.txt /app/data/nodes.json 2>/dev/null || true
chown -R napcat:napcat /app/.config 2>/dev/null || true
# /app/napcat 由 NapCatManager 首次解压 zip 创建；已存在则归 napcat
[ -d /app/napcat ] && chown -R napcat:napcat /app/napcat 2>/dev/null || true

# ---------- 2. 反检测：删除容器标记 ----------
rm -f /.dockerenv /.dockerinit /run/.containerenv /run/systemd/container /dev/.dockerenv 2>/dev/null || true
HOSTNAME_VAL="$(hostname)"
if [[ "${HOSTNAME_VAL}" =~ ^[a-f0-9]{12,}$ ]]; then
    hostname "localhost" 2>/dev/null || true
fi

# ---------- 3. Xvfb 虚拟显示 ----------
rm -f /tmp/.X1-lock
gosu napcat Xvfb :1 -nolisten tcp -screen 0 1080x760x16 +extension GLX +render >/dev/null 2>&1 &
log "Xvfb 已启动 (DISPLAY=:1)"

# ---------- 4. Qdrant 向量库 ----------
# root 运行：/app/data 为宿主机挂载，Windows Docker Desktop 下 chown 不生效，napcat 无权写
qdrant >/app/data/qdrant/qdrant.log 2>&1 &
log "Qdrant 已启动 (127.0.0.1:6333)，等待就绪..."
# BotHeart 向量库初始化只探测一次，须等 Qdrant 就绪再启动，否则永久降级为纯 SQLite
for i in $(seq 1 30); do
    curl -sf http://127.0.0.1:6333/healthz >/dev/null 2>&1 && break
    sleep 1
done
curl -sf http://127.0.0.1:6333/healthz >/dev/null 2>&1 && log "Qdrant 就绪" || log "警告: Qdrant 未就绪，向量记忆将降级"

# ---------- 5. 沙箱 Docker 守护进程（内嵌 DinD 或外部隔离 DinD） ----------
# 默认模式（BOTHEART_EMBEDDED_DIND=1 且未指定 DOCKER_HOST）：容器内启动内嵌 dockerd，
# 数据落命名卷 /var/lib/docker(overlay2 需要 POSIX 文件系统,Windows 挂载的 /app/data 不行);
# 沙箱容器全部 network=none,关闭网桥/iptables 避免 netfilter 依赖。
# 隔离部署模式（docker-compose.isolated.yml：BOTHEART_EMBEDDED_DIND=0 + DOCKER_HOST=tcp://sandbox-dind:2375）：
# 主容器以非特权（privileged: false）运行，不启动内嵌 dockerd，改由独立内网 sandbox-dind 容器提供沙箱。
# 注意:dockerd ping 通≠能建容器——DinD 外层 cgroup 委派异步就绪,实测 dockerd
# 启动后头几分钟建容器失败(runc 报 cgroup 非法状态),之后自愈;重启 dockerd 无效。
# 启动失败的容器由 SandboxManager._warmup 后台退避补起,此处不阻塞主程序。
if [ "${BOTHEART_EMBEDDED_DIND:-1}" != "0" ] && [ -z "${DOCKER_HOST:-}" ]; then
    rm -f /var/run/docker.pid /run/docker.pid 2>/dev/null || true
    dockerd --iptables=false --bridge=none >/app/data/dockerd.log 2>&1 &
    log "dockerd 已启动(内嵌,沙箱专用),等待就绪..."
    STAMP_FILE="/var/lib/docker/.sandbox-rootfs.sha256"
else
    log "跳过内嵌 dockerd，使用外部沙箱守护进程 (DOCKER_HOST=${DOCKER_HOST:-default})，等待就绪..."
    STAMP_FILE="/app/data/.sandbox-rootfs.sha256"
fi
for i in $(seq 1 30); do
    docker info >/dev/null 2>&1 && break
    sleep 1
done
if docker info >/dev/null 2>&1; then
    log "dockerd 就绪"
    # 沙箱镜像：按 /opt/sandbox-rootfs.tar 的 SHA-256 决定是否重新导入，防止升级主镜像后沙箱永久停留在旧版（R10-08）
    ROOTFS_HASH="$(sha256sum /opt/sandbox-rootfs.tar 2>/dev/null | awk '{print $1}')"
    OLD_HASH="$(cat "$STAMP_FILE" 2>/dev/null || true)"
    if ! docker image inspect botheart-sandbox:latest >/dev/null 2>&1 || [ -n "$ROOTFS_HASH" -a "$ROOTFS_HASH" != "$OLD_HASH" ]; then
        log "导入/更新沙箱镜像(rootfs 约数十秒)..."
        if docker import --change 'WORKDIR /app' /opt/sandbox-rootfs.tar botheart-sandbox:latest >/dev/null; then
            printf '%s\n' "$ROOTFS_HASH" > "$STAMP_FILE" 2>/dev/null || true
            log "沙箱镜像就绪"
        else
            log "警告: 沙箱镜像导入失败,沙箱将不可用"
        fi
    fi
else
    log "警告: dockerd 未就绪(内嵌模式需 privileged，隔离模式需 sandbox-dind 可达),沙箱将不可用"
fi

# ---------- 6. BotHeart 主程序(前台) ----------
log "启动 BotHeart..."
cd /app
exec /opt/venv/bin/python -m botheart.main
