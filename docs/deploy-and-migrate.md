# BotHeart 便携部署与跨机迁移指南（v2.1）

## 一、新云主机 5 分钟冷启中心（all-in-one）

1. 拉取代码并准备环境配置：
   ```bash
   git clone https://github.com/kindness314/BotHeart.git
   cd BotHeart
   cp .env.example .env
   # 按需填写 BOTHEART_ADMIN_TOKEN、BOTHEART_LLM_API_KEY、BOTHEART_OWNER_BINDING
   ```
2. 启动单容器中心：
   ```bash
   cd docker && docker compose up -d --build
   ```
3. 运行只读体检确认基线：
   ```bash
   docker exec botheart python -m botheart.ops.doctor --root /app --data-dir /app/data
   ```
4. 如需开放手机伴侣与分支节点 Reverse WS，按需套用参数化模板：
   - HAProxy：`deploy/haproxy/botheart-gateway.cfg.template`
   - Caddy：`deploy/caddy/Caddyfile.template`

---

## 二、1 分钟接入新分支节点（Windows / Linux）

1. 在中心面板或 API 注册节点并获取一次性独立令牌（`bhn_...`）：
   ```bash
   POST /api/nodes
   {"node_id": "win-pc", "title": "Windows 主力机", "transport_mode": "reverse_ws"}
   ```
2. 将 `node/dist/botheart-node-windows-amd64.exe`（约 5 MB，无依赖）与 `node.json`（参考 `node/node.example.json`）拷贝到目标电脑，把节点令牌写入环境变量 `BOTHEART_NODE_TOKEN`。
3. 安装开机静默自启：
   - Windows：`powershell -ExecutionPolicy Bypass -File node/scripts/install-node.ps1 -BinaryPath .\botheart-node.exe -ConfigPath .\node.json`
   - Linux：`./node/scripts/install-node.sh /usr/local/bin/botheart-node ~/.config/botheart-node/node.json ~/.config/botheart-node/node.env`
4. 节点会自动连上中心并在 Web「功能中心 → 分支节点中枢」及 Android 端显示在线状态。

---

## 三、整机跨服迁移标准流程（不依赖原机在线）

### 1. 原机器导出认证加密迁移包（`.bhpack`）
```bash
# 先做导出前体检
docker exec botheart python -m botheart.ops.doctor --pre-export --root /app --data-dir /app/data

# 口令仅通过环境变量注入，绝不写进命令历史
export BOTHEART_MIGRATE_PASSPHRASE="<强口令至少8位>"
docker exec -e BOTHEART_MIGRATE_PASSPHRASE botheart \
  python -m botheart.ops.migrate export \
  --root /app --data-dir /app/data \
  --output /app/data/backups/botheart-migrate.bhpack \
  --qdrant-url http://127.0.0.1:6333
```

### 2. 新机器离线预检与隔离恢复
```bash
export BOTHEART_MIGRATE_PASSPHRASE="<同一口令>"

# 1) 只读预检（验证 AES-GCM 认证标签、逐文件 SHA-256、SQLite integrity_check）
python -m botheart.ops.migrate import botheart-migrate.bhpack --check

# 2) 隔离恢复到新实例目录（默认拒绝覆盖非空目录，自动跑 post-import 体检）
python -m botheart.ops.migrate import botheart-migrate.bhpack --target /srv/botheart-new
```

### 3. 单写安全切换（防止双实例冲突）
1. **先停止旧云主机上的 `botheart` 容器**（避免 QQ 消息重复消费、定时任务双跑、Reverse WS 节点争抢连接）。
2. 在新主机启动 `docker compose up -d`（DinD `dockerd-data` 卷会自动在新主机干净重建，不搬运旧存储驱动目录）。
3. 核验新主机 `doctor --post-import` 全部通过；Windows 桌面快捷方式如换了域名/IP，重新运行一次 `desktop/bind-device-token.ps1` 重新绑定本机 DPAPI 令牌。
