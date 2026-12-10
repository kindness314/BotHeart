# BotHeart — 一个有心的 AI 家人

> 跨平台 · 有记忆 · 有人格 · 会主动关心你

BotHeart 是一个可自托管的 AI 家人机器人，能记住日常对话、保持稳定的人格，并主动联系你。QQ 可以通过开放平台的官方机器人或 NapCat 的 OneBot v11 接入。

## 功能特性

- **QQ 接入**。官方机器人支持私聊和群内 @；NapCat 可通过 OneBot v11 接入 QQ 私聊和群聊。
- **长期记忆**：结构化记忆（主题 / 状态 / 版本链 / 置信度，同主题新代旧保证不错乱）+ **用户画像卡**（LLM 把人物记忆聚合为喜好 / 关系 / 重要事实 / 近况，注入对话上下文）+ SQLite 为主、Qdrant 向量为辅（本地嵌入可选）；历史压缩归档保留原文（摘要可回溯），记忆带来源证据链接
- **人格系统**：YAML 人设卡片 + 情感引擎，回复风格、语气、情绪随人设与对话内容变化，支持热编辑。
- **主动对话**：在设定的时间段内主动发起问候 / 关心，自带每日次数与冷却限制。
- **插件系统**：内置骰子 / 时间 / 便签 / 记住 / 计算 / 帮助 / 身份查询（/whoami）/ 梦境（/梦境 手动整理记忆）等插件；用户插件目录热加载，也可为 LLM 暴露工具调用
- **代码沙箱**：可选 Docker 沙箱（`--network none` 断网隔离）安全执行用户代码，让 AI 真正"动手算"。
- **大上下文**：长会话自动压缩为「摘要 + 关键原话」，多级压缩让历史容量远超单次模型窗口，久聊不"失忆"。
- **敏感操作审批**。通过 Web 面板审批，或在已绑定为 BotHeart 管理员的 QQ 私聊明确同意。多张待审单时用审批号指定要批准的一项。
- **Web 管理面板**：零构建、离线可用的中文面板，提供状态（一键数据导出）/ 设置 / 人设 / 记忆 / 人物（画像卡）/ 插件 / 审批 / QQ 接入 / 测试对话（可测插件命令）/ 日志十个页面
- **Android 伴侣**。支持配对聊天、图片、语音、文件、日历、用机提醒，以及面向指定拥有者的抖音扫码登录恢复与 AnyRouter 远程重登/手动签到。睡前及手动考前提醒可以重复触发，授权后可在其他应用上方弹窗。[Android 伴侣构建与使用](client/README.md)
- **私有中继自动化**：支持在个人 Linux 主机隐藏虚拟桌面（`Xvnc :99`，零 TCP 端口）运行持久化浏览器，通过 `0600` Unix socket 与私有 SSH 隧道提供**抖音登录态巡检/扫码恢复/白名单受控续火花**以及 **AnyRouter 每日自动签到/远程重登**；状态与异常经 QQ 私聊推送，遇到人机/WAF 验证一律显式上报人工处理，绝不绕过验证。[Fedora 私有中继部署说明](deploy/fedora/README.md)

记忆召回口径：只返回 `active` 状态、且属于当前人物或 `global` 的记忆；向量命中与 SQLite 候选使用同一过滤规则（人物归属 / 类型 / 最小重要性），跨人物、已删除、已取代（superseded）或已归档（archived）的记忆不会经向量返回；被过滤的条目不计访问次数。

## 架构

```mermaid
flowchart LR
    subgraph 平台层
        QQ["QQ 私聊 / 群聊"]
    end
    subgraph 外部依赖
        NapCat["NapCat<br/>QQ 协议实现"]
        LLM["LLM API<br/>OpenAI 兼容"]
        Qdrant["Qdrant 向量库"]
    end
    subgraph BotHeart
        Adapters["适配器层<br/>OneBot v11"]
        Bus["事件总线<br/>EventBus"]
        Orchestrator["编排器<br/>Agent 主循环"]
        Persona["人设与情感<br/>PersonaManager / EmotionEngine"]
        Memory["记忆系统<br/>MemoryStore / Recall"]
        Plugins["插件系统<br/>内置 + 用户插件"]
        Sandbox["代码沙箱<br/>Docker 隔离"]
        Web["Web 管理面板<br/>FastAPI"]
    end

    QQ --> NapCat
    NapCat -- "WebSocket :3001" --> Adapters
    Adapters --> Bus --> Orchestrator
    Orchestrator --> Persona
    Orchestrator --> Memory
    Orchestrator --> Plugins
    Orchestrator --> Sandbox
    Memory <--> Qdrant
    Orchestrator --> LLM
    Web <--> Bus
    Web <--> Memory
    Web <--> Plugins
```

**核心流程**：NapCat 把 QQ 消息转成 OneBot v11 事件 → 适配器转为内部 `ChatMessage` 发到事件总线 → 编排器按顺序执行「插件规则 → 命令 → 人设与情感加工 → 记忆召回 → LLM 生成 → 记忆写入」，最后经适配器把回复发回 QQ。

## 快速开始

### 方式一：桌面应用（Windows 推荐）

前置条件：安装 [Docker Desktop](https://www.docker.com/products/docker-desktop/)。

1. 双击 **`start.bat`**（或右键 → 使用 PowerShell 运行）：自动检查 Docker、创建 `.env`、构建启动三件套、打开管理面板。
2. 接入 QQ 时可选以下方式。
   - **QQ 官方机器人**：在 QQ 开放平台取得 AppID、AppSecret，事件订阅选择 WebSocket。在 BotHeart 面板「QQ 接入 → QQ 官方 bot」填写凭据，勾选启用，点击「保存并重载」。状态就绪后，在 QQ 私聊机器人或在群中 @ 它，再到面板「会话」页放行该会话。
   - **NapCat**：在 [NapCat WebUI](http://localhost:6099/webui) 扫码登录。预置配置已开启 3001 端口的 OneBot v11 WebSocket，登录态会保存。
3. 在面板「设置」页选择你的 LLM 供应商、填入 API Key，点「测试连接」确认，然后到「测试对话」页跟你的 AI 家人聊两句。

> 想要一个**独立的桌面程序**（不再每次开浏览器 + 输 token）？运行 `desktop/build.ps1` 打包出 `BotHeart.exe`，双击即用：自动拉起后端、免登录打开面板。

### 方式二：Docker Compose（跨平台）

前置条件：安装 Docker（任意带 compose 插件的环境）。

```bash
# 1. 准备配置
cp .env.example .env        # Linux / macOS
copy .env.example .env      # Windows

# 2. 启动三件套（botheart 主服务 / napcat QQ 接入 / qdrant 向量库）
cd docker
docker compose up -d --build
```

然后按上面第 2、3 步完成 QQ 扫码登录与 LLM 配置。数据持久化在宿主机 `./data`、`./docker/napcat_config` 与命名卷中，删除容器不丢登录态与记忆。

要在独立环境构建和试用新版服务，可使用 `docker/compose.local.yaml`。[容器构建与本地验证](docker/README.md)

### 方式三：原生运行

前置条件：Python 3.11+，自行准备 NapCat 与 Qdrant。

```bash
python -m pip install -e .[dev]
copy .env.example .env      # Windows
python -m botheart.main            # 监听 .env 中 BOTHEART_WEB_HOST / BOTHEART_WEB_PORT（默认 127.0.0.1:8080）
# 或等价：uvicorn botheart.main:app --host 0.0.0.0 --port 8080
```

## 一键卸载

双击 **`uninstall.bat`**（或右键 → 使用 PowerShell 运行）：停止并删除全部容器与数据卷（记忆 / 日志 / QQ 登录态）、删除本地 `data/` 与相关镜像。**此操作不可恢复**，项目代码与 `.env` 保留。

## Web 面板引导

启动后访问 <http://localhost:8080>（若设置了 `BOTHEART_ADMIN_TOKEN`，首次会要求输入 token）。

面板顶部有 8 个页面：

| 页面 | 用途 |
| --- | --- |
| 状态 | 各服务连接状态一览（LLM / NapCat / 向量库 / 沙箱 / 主动对话） |
| 设置 | **引导向导**：第 1 步 LLM（未配 Key 会提示演示模式）→ 第 2 步 NapCat → 第 3 步 行为（主动对话）→ 第 4 步 完成 |
| 人设 | 编辑人设卡片（身份 / 性格 / 说话风格 / 对话示例），保存即热生效 |
| 记忆 | 按人物与类型筛选、查看、删除长期记忆 |
| 人物 | 管理认识的每个人及其平台绑定 |
| 插件 | 查看插件列表、启用 / 禁用 |
| 审批 | 敏感操作审批：查看参数、批准 / 拒绝（沙箱执行等高风险工具默认需审批） |
| QQ 接入 | **内嵌 NapCat WebUI**：扫码登录 QQ、OneBot 网络配置，与 AI 面板统一管理 |
| 测试对话 | 以控制台身份与 AI 对话，验证整体链路 |

## 配置项

| 设置 | **分组卡片式配置**：顶部三张服务状态卡（LLM / NapCat / 向量记忆，含「测试连接」按钮），下方 LLM / QQ 接入 / 行为三组配置，保存即热生效 |

| 配置键 | 默认值 | 说明 |
| --- | --- | --- |
| `BOTHEART_DATA_DIR` | `data` | 运行时数据目录（数据库 / 日志 / 人设 / 用户插件） |
| `BOTHEART_WEB_PORT` | `8080` | Web 面板端口 |
| `BOTHEART_ADMIN_TOKEN` | 空 | Web 面板鉴权 token，空 = 不鉴权 |
| `BOTHEART_OWNER_BINDING` | 空 | 拥有者绑定，格式 `platform:external_id`（如 `qq:12345678`） |
| `BOTHEART_LLM_BASE_URL` | `https://api.openai.com/v1` | OpenAI 兼容 API 地址 |
| `BOTHEART_LLM_API_KEY` | 空 | API Key，空 = 自动 mock 演示模式 |
| `BOTHEART_LLM_CHAT_MODEL` | `gpt-4o-mini` | 快速模型：日常对话 |
| `BOTHEART_LLM_THINK_MODEL` | `gpt-4o` | 强模型：复杂任务 / 工具调用 / 记忆整理 |
| `BOTHEART_LLM_EMBED_MODEL` | `text-embedding-3-small` | 向量嵌入模型 |
| `BOTHEART_LLM_TEMPERATURE` | `0.85` | 生成温度 |
| `BOTHEART_LLM_MOCK` | `false` | 强制使用内置 mock 模型 |
| `BOTHEART_NAPCAT_WS_URL` | `ws://127.0.0.1:3001` | NapCat OneBot v11 WebSocket 地址（compose 注入 `ws://napcat:3001`） |
| `BOTHEART_NAPCAT_TOKEN` | 空 | NapCat 访问 token |
| `BOTHEART_QDRANT_URL` | `http://127.0.0.1:6333` | Qdrant 地址（compose 注入 `http://qdrant:6333`） |
| `BOTHEART_QDRANT_COLLECTION` | `botheart_memories` | 记忆向量集合名 |
| `BOTHEART_SANDBOX_ENABLED` | `false` | 启用 Docker 代码沙箱 |
| `BOTHEART_SANDBOX_IMAGE` | `botheart-sandbox:latest` | 沙箱镜像名 |
| `BOTHEART_SANDBOX_POOL_SIZE` | `2` | 沙箱容器池大小 |
| `BOTHEART_SANDBOX_TIMEOUT` | `30` | 沙箱单次执行超时（秒） |
| `BOTHEART_INITIATOR_ENABLED` | `false` | 启用主动对话 |
| `BOTHEART_INITIATOR_INTERVAL_MIN` | `30` | 主动对话触发间隔（分钟） |
| `BOTHEART_INITIATOR_MAX_PER_DAY` | `4` | 每人每日最多主动对话次数 |
| `BOTHEART_INITIATOR_WAKE_HOUR` | `8` | 主动对话开始小时 |
| `BOTHEART_INITIATOR_SLEEP_HOUR` | `23` | 主动对话结束小时 |
| `BOTHEART_REPLY_MAX_LEN` | `400` | 单条回复最大长度（字符） |
| `BOTHEART_REPLY_SPLIT_LEN` | `60` | 超长回复拆条阈值 |
| `BOTHEART_REPLY_MIN_INTERVAL_S` | `1.2` | 两条回复最小间隔（秒） |
| `BOTHEART_HISTORY_TURNS` | `12` | 上下文历史轮数 |
| `BOTHEART_MEMORY_RECALL_K` | `6` | 记忆召回条数 |
| `BOTHEART_MEMORY_CONSOLIDATE_INTERVAL_MIN` | `10` | 记忆固化间隔（分钟） |
| `BOTHEART_PERSONA_FILE` | `persona.yaml` | 人设文件路径（相对 `data_dir`） |
| `BOTHEART_DOUYIN_RECOVERY_OWNER_CHANNEL` | 空 | 抖音恢复/续火花拥有者私聊通道（如 `qqbot:private:<id>`） |
| `BOTHEART_DOUYIN_RECOVERY_SOCKET` | 空 | 抖音私有中继 Unix socket 或 `127.0.0.1` 转发地址 |
| `BOTHEART_DOUYIN_RECOVERY_TOKEN` | 空 | 抖音私有中继 Bearer Token |
| `BOTHEART_DOUYIN_RECOVERY_POLL_MIN` | `10` | 抖音状态巡检间隔（分钟） |
| `BOTHEART_DOUYIN_STREAK_ENABLED` | `false` | 是否开启定时受控续火花 |
| `BOTHEART_DOUYIN_STREAK_TIME` | `09:00` | 每日受控续火花触发时间（上海时区 `HH:MM`） |
| `BOTHEART_ANYROUTER_OWNER_CHANNEL` | 空 | AnyRouter 签到与远程重登拥有者私聊通道 |
| `BOTHEART_ANYROUTER_RELAY_SOCKET` | 空 | AnyRouter 私有中继 Unix socket 或 `127.0.0.1` 转发地址 |
| `BOTHEART_ANYROUTER_RELAY_TOKEN` | 空 | AnyRouter 私有中继 Bearer Token |
| `BOTHEART_ANYROUTER_CHECKIN_TIME` | `08:30` | 每日自动签到检查时间（上海时区 `HH:MM`） |
| `BOTHEART_ANYROUTER_POLL_MIN` | `15` | AnyRouter 状态巡检间隔（分钟） |

## 插件开发指南

用户插件放在 `data/plugins/` 目录（首次启动自动创建），每个 `.py` 文件定义全局变量 `plugin` 即被自动加载，修改后无需重启（自动热重载）。

```python
# data/plugins/hello.py —— 用户插件示例
from botheart.plugins import BotPlugin

plugin = BotPlugin(
    name="hello",
    description="打招呼示例",
    version="0.1.0",
    author="你",
)


# 命令插件：群友发 /hello 或 /hi 时触发
@plugin.command("hello", aliases=("hi",), description="打个招呼")
async def hello(ctx, msg, args):
    return f"你好呀，{msg.sender_name}！"


# 消息规则插件：消息命中正则时触发（返回 None 则继续传递给下一个处理器）
@plugin.on_message(pattern=r"晚安")
async def goodnight(ctx, msg):
    return "晚安，做个好梦 ~"
```

要点：

- **命令**：`ctx` 为 `PluginContext`，可用 `ctx.send_text(channel, text)` 主动发消息、`ctx.reply(msg, text)` 回复当前会话、`ctx.memory_add(person_id, content)` 写记忆。
- **权限**：`permission="owner"` 的命令只对拥有者开放（`BOTHEART_OWNER_BINDING` 指定的人）。
- **工具**：`@plugin.tool("name", description=..., parameters={...})` 可把函数暴露为 LLM 工具，让 AI 在对话中调用。
- **规则优先级**：`@plugin.on_message(pattern=..., priority=n)`，数字越大越先执行。
- 内置插件列表：`/roll`（骰子）、`/time`、`/note`（便签）、`/notes`、`/记住`、`/忘了`、`/calc`（安全计算）、`/help`、`/whoami`（查看身份）、`/梦境`（主人手动触发记忆整理）、`/douyin`（`/抖音`，主人私聊查询抖音状态或 `/douyin renew` 受控续火花）、`/anyrouter`（`/签到`，主人私聊查看或立即触发 AnyRouter 当日签到）

## 常见问题（FAQ）

**Q：QQ 消息收不到 / 发不出？**
官方机器人请查看面板「QQ 接入 → QQ 官方 bot」的连接状态和错误原因，再检查「会话」页是否已放行目标私聊或群聊。

先看 NapCat WebUI（<http://localhost:6099>）是否登录成功、OneBot v11 WebSocket 服务器是否已开启；再检查面板「状态」页 NapCat 连接是否正常，确认 `BOTHEART_NAPCAT_WS_URL` 与 NapCat 配置的端口 / token 一致。

**Q：面板端口 8080 被占用？**
修改 `.env` 的 `BOTHEART_WEB_PORT` 与 compose 中 `8080:8080` 的左侧端口后重启。

**Q：没填 API Key 能用吗？**
能。BotHeart 会自动进入 mock 演示模式（`BOTHEART_LLM_MOCK` 可强制开启）：对话与记忆功能可完整体验，只是回复内容为内置模板而非真实模型输出。面板「状态」页会明确显示当前是否为 mock。

**Q：群聊/私聊的回复范围怎么控制？**
`.env` 里配置：`BOTHEART_GROUP_ALLOW`（群白名单，空=全部）、`BOTHEART_GROUP_BLOCK`（群黑名单）、`BOTHEART_PRIVATE_POLICY`（私聊：all 全部 / owner 仅主人 / none 不回复）。

**Q：群友撤回的消息机器人还会引用吗？**
不会。撤回事件会把对应历史标记归档，机器人后续上下文不再包含已撤回内容。

**Q：代码沙箱怎么启用？**
原生运行:先 `docker build -f docker/Dockerfile.sandbox -t botheart-sandbox:latest .`,再设 `BOTHEART_SANDBOX_ENABLED=true`。Docker 部署下沙箱镜像已内置在主镜像里,由容器内嵌套的 dockerd(DinD)管理,不依赖宿主机 Docker socket;compose 需 `privileged: true`(默认已带),沙箱容器全部无网络、只读根、nobody 运行。

**Q：数据都存在哪里？**
所有运行时数据（SQLite 数据库、日志、人设、用户插件、NapCat 与 Qdrant 卷）都在项目根目录 `data/` 与命名卷中，备份该目录即可完整迁移。

**Q：如何升级？**
```bash
cd docker
docker compose pull && docker compose up -d --build
```

**Q：面板要求输入令牌（token）？**
这是默认的安全策略：未配置 `BOTHEART_ADMIN_TOKEN` 时首次启动会**自动生成随机令牌**并写入 `data/admin_token.txt`（之后重启复用同一令牌，不会变来变去）。面板访问需输入该令牌；建议在 `.env` 里配置自己的 token 后重启。使用桌面应用（BotHeart.exe）时令牌自动注入，无需手动输入。

**Q：NapCat 镜像名为什么是 `mlikiowa/napcat-docker`？**
这是官方 [NapNeko/NapCat-Docker](https://github.com/NapNeko/NapCat-Docker) 仓库发布的镜像名。本项目开发时本地 Docker 守护进程不可用，`docker manifest inspect mlikiowa/napcat-docker:latest` 无法在线验证，故在 compose 中通过 `NAPCAT_IMAGE` 占位变量（默认 `mlikiowa/napcat-docker:latest`）引用——如需切换官方后续发布的镜像名，设置 `NAPCAT_IMAGE` 环境变量即可：


```bash
NAPCAT_IMAGE=<新镜像名> docker compose up -d
```

**Q：供应商没有嵌入模型（如 OpenCode Go），向量记忆用不了？**
把 `.env` 的 `BOTHEART_EMBED_ENGINE` 改为 `local` 即可启用本地嵌入（fastembed + bge 中文小模型，约 55MB，首次使用自动下载；国内网络可先设 `HF_ENDPOINT=https://hf-mirror.com`）。离线向量化，不依赖任何外部嵌入 API。

**Q：国内网络拉取镜像超时 / 失败？**
Docker Hub 在国内经常连接超时。两种解法：
1. 提前用国内镜像源手动拉取并打标签（推荐）：
```bash
docker pull docker.m.daocloud.io/library/python:3.12-slim && docker tag docker.m.daocloud.io/library/python:3.12-slim python:3.12-slim
docker pull docker.m.daocloud.io/qdrant/qdrant:latest && docker tag docker.m.daocloud.io/qdrant/qdrant:latest qdrant/qdrant:latest
docker pull docker.m.daocloud.io/mlikiowa/napcat-docker:latest && docker tag docker.m.daocloud.io/mlikiowa/napcat-docker:latest mlikiowa/napcat-docker:latest
```
2. 或给 Docker 配置 registry-mirror（在 Docker Desktop 设置 → Docker Engine 里加 `"registry-mirrors": ["https://docker.m.daocloud.io"]`），之后 `docker compose up -d` 即可。

**Q：NapCat 每次重启都要重新扫码登录？**
扫码登录成功一次后，在 `docker/.env` 写入 `NAPCAT_QQ=<你的QQ号>`（如 `NAPCAT_QQ=123456789`），再 `docker compose up -d` 重建 napcat，NapCat 会用本地登录态自动快速登录，此后重启 / 重建容器都免扫码。想恢复手动扫码就删掉这一行。

## 项目结构

```
BotHeart/
├── botheart/            # 主代码
│   ├── adapters/        #   平台适配器（OneBot v11 / QQ / QQBot / 微信）
│   ├── agent/           #   人设 / 情感 / 主动对话 / 成长
│   ├── memory/          #   记忆系统（SQLite + Qdrant）
│   ├── plugins/         #   插件系统 + 内置插件（含抖音巡检 / AnyRouter 签到）
│   ├── sandbox/         #   Docker / gVisor 代码沙箱
│   ├── web/             #   Web 管理面板 + Companion API
│   └── core/            #   事件总线 / 数据库 / LLM 客户端
├── client/              # Android Companion 客户端（Kotlin / Compose）
├── deploy/fedora/       # Fedora 隐藏虚拟桌面与私有中继 systemd 模板
├── docker/              # 部署文件（Dockerfile / compose）
├── scripts/             # 辅助脚本与前端校验测试
├── data/                # 运行时数据（自动生成，已 gitignore）
├── docs/                # 开发契约与进度文档
├── .env.example         # 配置示例
└── pyproject.toml
```
