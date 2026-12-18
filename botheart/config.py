"""BotHeart 配置系统 — 环境变量前缀 BOTHEART_，支持 .env 文件。

所有配置均可通过环境变量覆盖，例如 BOTHEART_LLM_BASE_URL。
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


APPROVAL_PREVIEW_CHARS = 1500


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BOTHEART_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        # 面板热更新用 setattr:开启赋值校验,非法值(越界/类型错)当场报错而非持久化后启动失败
        validate_assignment=True,
    )

    @model_validator(mode="before")
    @classmethod
    def _migrate_renamed_fields(cls, data):
        """旧配置字段改名迁移：image_vision(bool) → vision_model + vision_enabled。

        旧 .env 里 BOTHEART_IMAGE_VISION=true 曾开启图片视觉；改名后不迁移会静默丢失该能力。
        """
        if isinstance(data, dict):
            legacy = data.pop("image_vision", None)
            if legacy is not None:
                import logging as _logging

                _logging.getLogger(__name__).warning(
                    "配置项 BOTHEART_IMAGE_VISION 已废弃：图片视觉改由 BOTHEART_VISION_MODEL（模型名，留空禁用）控制，"
                    "如需视觉请在 .env 里填写视觉模型名"
                )
        return data

    # ---- 基础 ----
    data_dir: Path = Path("data")
    timezone: str = "Asia/Shanghai"
    chat_log_retention_days: int = Field(14, ge=7)
    web_port: int = Field(8080, ge=1, le=65535)
    # Web 面板鉴权 token；为空表示不鉴权
    admin_token: str = Field("", repr=False)
    companion_device_idle_days: int = Field(90, ge=1)
    # 拥有者绑定，格式 "platform:external_id"，例如 "qq:12345678"；
    # 主人在多个平台各有身份时用逗号分隔，例如 "qq:12345678,weixin:abc@im.wechat"
    owner_binding: str = ""

    # 任务板图片中文字体；可用 BOTHEART_TASK_BOARD_FONT 覆盖，缺失时明确报错。
    task_board_font: Path = Path("/usr/share/fonts/truetype/wqy/wqy-zenhei.ttc")

    # ---- LLM（OpenAI 兼容接口）----
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = Field("", repr=False)
    # 快速模型：日常对话
    llm_chat_model: str = "gpt-4o-mini"
    # 强模型：复杂任务/工具调用/记忆整理
    llm_think_model: str = "gpt-4o"
    # pro 禁令：开启时禁止任何角色使用 pro 级模型（按模型名分词含 "pro" 判定），防高单价模型烧钱
    llm_block_pro: bool = True
    # 费用禁令严格模式（默认关闭：缺 usage 与重启中断仅记录审计/告警，仅确认真实超额时锁死全站）
    guardrail_lock_on_unknown_usage: bool = False
    guardrail_lock_on_interrupted: bool = False
    llm_embed_model: str = "text-embedding-3-small"
    llm_temperature: float = Field(0.85, ge=0.0, le=2.0)
    # LLM 单次请求超时（秒）：超时断开防通道锁被占死（SDK 默认 600s 太长）
    llm_timeout_s: int = Field(120, ge=5, le=600)
    # 单次回复生成上限:防「写十万字小说」类请求无限烧 token(成本/内存 DoS)
    llm_max_tokens: int = Field(4096, ge=256, le=32768)
    # 无 API key 时用内置 mock 模型（演示/测试用）
    llm_mock: bool = False

    # ---- NapCat OneBot v11 ----
    napcat_ws_url: str = "ws://127.0.0.1:3001"
    napcat_token: str = Field("", repr=False)
    # 是否启用 NapCat/OneBot 适配器（只用官方 bot 或微信时可关）
    napcat_enabled: bool = True

    # ---- QQ 官方机器人（开放平台）----
    qqbot_enabled: bool = False
    qqbot_app_id: str = ""
    qqbot_app_secret: str = Field("", repr=False)
    qqbot_api_base: str = "https://api.bot.qq.com"
    # 被动回复窗口（秒）与窗口内可回复条数：超出后平台拒收
    qqbot_passive_window_s: int = Field(300, ge=10, le=3600)
    qqbot_passive_max_c2c: int = Field(4, ge=1, le=5)
    qqbot_passive_max_group: int = Field(5, ge=1, le=5)
    qqbot_text_chunk_limit: int = Field(5000, ge=200, le=5000)
    # 不超过该字节数的媒体走 base64 内联上传
    qqbot_media_inline_max: int = Field(3 * 1024 * 1024, ge=0)

    video_channels: str = ""
    video_asr_model: str = ""
    bili_resolver_url: str = ""
    bili_resolver_socket: str = ""
    bili_resolver_token: str = Field("", repr=False)
    ysu_owner_channel: str = ""
    ysu_relay_socket: str = ""
    ysu_relay_token: str = Field("", repr=False)
    ysu_credential_file: str = ""
    ysu_meter_account: str = ""
    ysu_allow_legacy_http: bool = False
    douyin_recovery_owner_channel: str = ""
    douyin_recovery_socket: str = ""
    douyin_recovery_token: str = Field("", repr=False)
    douyin_recovery_poll_min: int = Field(10, ge=1, le=1440)
    douyin_streak_enabled: bool = False
    douyin_streak_time: str = "09:00"
    anyrouter_owner_channel: str = ""
    anyrouter_relay_socket: str = ""
    anyrouter_relay_token: str = Field("", repr=False)
    anyrouter_checkin_time: str = "08:30"
    anyrouter_poll_min: int = Field(15, ge=1, le=1440)

    # ---- 微信 ClawBot ----
    weixin_enabled: bool = False
    weixin_api_base: str = "https://ilinkai.weixin.qq.com"
    weixin_cdn_base: str = "https://novac2c.cdn.weixin.qq.com/c2c"
    weixin_channel_version: str = "2.4.10/botheart-0.1.0"
    weixin_bot_agent: str = "BotHeart/0.1.0"
    # 登录态与入站媒体目录（相对 data_dir 或绝对路径）
    weixin_state_dir: Path = Path("weixin")
    weixin_media_dir: Path = Path("weixin/media")
    weixin_text_chunk_limit: int = Field(4000, ge=200, le=4000)
    weixin_max_media_bytes: int = Field(10 * 1024 * 1024, ge=0)
    weixin_poll_timeout_ms: int = Field(35000, ge=1000, le=60000)

    # ---- 向量记忆 ----
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_collection: str = "botheart_memories"
    # ---- 图片理解 ----
    # 视觉模型名：配置后图片消息由视觉模型描述成文本进上下文（如 qwen-vl-plus / glm-4v-flash）
    # 未配置时自动兜底走 NapCat OCR（只识别图中文字）
    vision_model: str = ""
    # 视觉接口地址/Key：留空则复用 LLM 的 base_url 与 api_key
    vision_base_url: str = ""
    vision_api_key: str = Field("", repr=False)
    # ---- 手机多步操控 GUI 视觉模型（可选 OpenAI 兼容接口，如 AutoGLM-Phone / UI-TARS / Qwen-VL）----
    # 留空时自动复用 vision_model（视觉帧）或 llm_think_model（纯无障碍树帧）
    phone_gui_model: str = ""
    phone_gui_base_url: str = ""
    phone_gui_api_key: str = Field("", repr=False)
    phone_task_default_budget: int = Field(12, ge=4, le=20)
    # ---- 联网搜索 ----
    # 搜索引擎：bing（免 key，HTML 抓取）/ bocha / tavily（后两者需 search_api_key）
    search_provider: str = "bing"
    search_api_key: str = Field("", repr=False)
    # ---- 语音转写（ASR）----
    # 开启后语音消息转文字再进对话（需 OpenAI 兼容 /audio/transcriptions 接口）
    asr_enabled: bool = False
    # ASR 接口地址/Key：留空则复用 LLM 的 base_url 与 api_key
    asr_base_url: str = ""
    asr_api_key: str = Field("", repr=False)
    # ASR 模型名（如 whisper-1、FunAudioLLM/SenseVoiceSmall）
    asr_model: str = ""
    # ---- 语音合成（TTS：默认自然神经语音，可随时切换自建定制 CV 模型服务）----
    tts_enabled: bool = True
    # 留空则使用 edge-tts；填入地址后走 OpenAI 兼容 /audio/speech（适配 GPT-SoVITS / CosyVoice / Fish-Speech）
    tts_base_url: str = ""
    tts_api_key: str = Field("", repr=False)
    tts_model: str = "tts-1"
    # 默认采用已选定的自然神经女声：晓伊（清凉克制、自然语速）
    tts_voice: str = "zh-CN-XiaoyiNeural"
    tts_rate: str = "+6%"
    tts_pitch: str = "-5Hz"
    tts_speed: float = Field(1.03, ge=0.5, le=2.0)
    # ---- GitHub 提醒与项目发现 ----
    # 监控仓库：逗号分隔的 owner/repo，例如 "NapNeko/NapCatQQ,owner/repo"（可留空，配合 github_owner_username 自动同步全部仓库）
    github_repos: str = ""
    # 要自动监控其全部公开/授权仓库的 GitHub 用户名（例如 kindness314），按 github_repo_sync_hours 定时刷新
    github_owner_username: str = ""
    # 自动同步仓库列表与兴趣画像的间隔（小时）
    github_repo_sync_hours: int = Field(6, ge=1, le=168)
    # 可选 GitHub Token（私有仓库或提高 API 限额；公开仓库可留空）
    github_token: str = Field("", repr=False)
    # 可选 GitHub Token 密钥文件路径（0600 权限文件，优先于空 github_token 热读取）
    github_token_file: str = ""
    # 开发部自动邀请专用组织凭据；不复用只读 GitHub Token。
    github_invite_token: str = Field("", repr=False)
    # 轮询间隔（分钟）
    github_poll_min: int = Field(5, ge=1, le=1440)
    # 通知目标：qq:private:123 / qq:group:456；留空则发给 owner_binding
    github_notify_channel: str = ""
    # 首次启动是否补发当前已有的 issue/PR（默认只提醒之后新增的）
    github_notify_existing: bool = False
    # 是否定时主动推荐优秀开源项目（默认基于主人仓库技术栈自动筛选）
    github_discover_enabled: bool = False
    # 优秀项目主动推荐间隔（小时）
    github_discover_interval_hours: int = Field(24, ge=6, le=168)
    # 每日主动推荐首选小时（本地时间 0-23）
    github_discover_hour: int = Field(10, ge=0, le=23)
    # 可选额外关注方向（逗号分隔；留空则完全从主人仓库自动提炼）
    github_discover_topics: str = ""
    # ---- 安全与限流 ----
    # Web 面板监听地址（原生运行时生效；Docker 内固定 0.0.0.0）
    web_host: str = "127.0.0.1"
    # 入站消息文本最大长度（防超长消息打爆上下文/消耗额度）
    max_message_chars: int = Field(3000, ge=100)
    agent_max_concurrent_turns: int = Field(6, ge=1, le=16)
    agent_channel_queue_max: int = Field(200, ge=1)
    # 私聊连续纯文本消息聚合窗口（秒）：同一人 1 秒内连发两三句短消息时合并为一轮理解；0=关闭
    inbound_coalesce_s: float = Field(1.0, ge=0.0, le=10.0)
    # 同通道连续回复最小间隔（秒）：间隔内新消息静默忽略（防刷额度）
    rate_cool_down_s: float = Field(3.0, ge=0.0)
    # 同通道每分钟 LLM 回复上限（0=不限制）
    rate_limit_per_min: int = Field(10, ge=0)
    # 限流统计窗口（秒）：rate_limit_per_min 在窗口内生效
    rate_window_s: int = Field(60, ge=1)
    poke_cooldown_s: float = Field(10.0, ge=0.0)
    poke_limit_per_min: int = Field(6, ge=0)
    # ---- 会话策略 ----
    # 群聊白名单：逗号分隔群号，空=全部群允许回复；黑名单优先级更高
    group_allow: str = ""
    group_block: str = ""
    # 私聊策略：all 全部回复 / owner 仅主人 / none 私聊不回复
    private_policy: str = "all"
    # 嵌入引擎："api" 用 LLM 供应商的嵌入接口；"local" 用 fastembed 本地模型（无需外部 API）
    embed_engine: str = "api"
    # 本地嵌入模型名（fastembed 支持：BAAI/bge-small-zh-v1.5 等；首次使用自动下载）
    embed_local_model: str = "BAAI/bge-small-zh-v1.5"
    # ---- 代码沙箱 ----
    sandbox_enabled: bool = False
    sandbox_backend: Literal["docker", "gvisor"] = "docker"
    sandbox_executor_url: str = "http://sandbox-executor:8099"
    sandbox_executor_token_file: Path = Path("/run/secrets/sandbox_token")
    sandbox_exec_timeout: int = Field(120, ge=1, le=1800)
    sandbox_max_concurrent: int = Field(1, ge=1, le=4)
    sandbox_image: str = "botheart-sandbox:latest"
    # 仅在确认 DinD 不支持嵌套 cgroup 时显式关闭，保留进程级 rlimit。
    sandbox_docker_cgroup_limits: bool = True
    sandbox_pool_size: int = Field(2, ge=0, le=20)
    sandbox_timeout: int = Field(30, ge=1, le=300)
    # 仅无网 Docker 基础设施失败后的重试次数；gVisor 执行始终不重试。
    sandbox_retry_attempts: int = Field(1, ge=0, le=5)

    # ---- 主动对话 ----
    initiator_enabled: bool = False
    initiator_interval_min: int = Field(30, ge=1)
    initiator_max_per_day: int = Field(4, ge=0)
    initiator_wake_hour: int = Field(8, ge=0, le=23)
    initiator_sleep_hour: int = Field(23, ge=0, le=23)
    # 同一通道主动对话后的冷却时间（秒）：冷却内不重复触发
    initiator_channel_cooldown_s: int = Field(3600, ge=0)

    # ---- 记忆系统 ----
    # 记忆召回条数
    memory_recall_k: int = Field(6, ge=1, le=50)
    # CORE 记忆条数上限：超过后归档最旧（保留不召回，防无限膨胀）
    memory_core_max: int = Field(200, ge=1)
    # 记忆固化（LLM 总结）间隔（分钟）
    memory_consolidate_interval_min: int = Field(10, ge=1)
    # 记忆召回的新鲜度半衰期（天）：越旧的记忆新鲜度越低
    memory_recency_halflife_days: float = Field(7.0, ge=0.01)
    # 非 CORE 记忆低于该重要性且长期未访问时归档（配置名保留兼容）
    memory_delete_importance: float = Field(0.12, ge=0.0, le=1.0)
    # 距创建或最后召回的时间门槛（天）
    memory_delete_age_days: float = Field(30.0, ge=0.0)
    # 对话摄取时记忆内容截断上限（字符）
    memory_content_max_chars: int = Field(300, ge=50)

    # ---- 人格成长 ----
    # 运行时开关：关闭后不再反思/审查，也不向提示词注入成长段。
    # 运行中切换即时生效；启动时关闭则本轮不装配成长服务（改回开启需重启装配）。
    growth_enabled: bool = True

    # ---- 外部扩展插件目录（可选，留空不加载；用于挂载独立维护的私有或第三方扩展） ----
    extra_plugins_dir: str = ""

    # ---- 本机 AgentMeter 监控对接（可选，默认留空不启用，零硬编码私人信息） ----
    agentmeter_endpoint: str = ""
    agentmeter_token: str = Field("", repr=False)
    agentmeter_host: str = "127.0.0.1:7318"
    agentmeter_owner_channel: str = ""
    agentmeter_alert_enabled: bool = False
    agentmeter_poll_min: int = Field(2, ge=1, le=60)

    # ---- 阅读塑造初始气质 ----
    # 总开关：关闭时不注入阅读段；plan/ingest/propose 不受它约束（启动时关闭则不装配服务）
    reading_enabled: bool = False
    # 允许后台由心自行选择是否阅读已有材料；回应仍待复核。
    reading_autonomous_enabled: bool = False
    # 原则自动审核：无原则问题自动采纳阅读反思，并在累计新反思后自动生成并审核自我总结；触红线或存疑时私聊提醒主人
    reading_auto_review_enabled: bool = False
    # 每累计多少篇新采纳反思自动重生成一版自我总结并送原则审核
    reading_auto_review_summary_every: int = Field(10, ge=3, le=100)
    # 单轮后台自动审核最多处理的待定反思条数（防突发额度峰值）
    reading_auto_review_batch_limit: int = Field(5, ge=1, le=20)
    # 注入 prompt 的已采纳倾向上限
    reading_select_limit: int = Field(4, ge=1, le=10)
    # 每次生成候选的上限
    reading_candidate_limit: int = Field(3, ge=1, le=10)
    # 单条短引文字符上限（版权边界）
    reading_quote_max_chars: int = Field(300, ge=50, le=1000)
    # 单次抽取的观点条数上限
    reading_viewpoint_max: int = Field(40, ge=1, le=200)
    # 观点数低于该值的作品不参与归纳取证（贡献噪声多、判别力低）；1 表示不启用该过滤
    reading_min_evidence_viewpoints: int = Field(1, ge=1)
    # 把已确认的自我总结并入「读书形成的倾向」段（默认关；开启由心自己决定）
    reading_inject_summary: bool = Field(False)
    # 用户自备原文目录（相对 data_dir 或绝对路径）：只读 <reading_dir>/<work_id>/*.txt
    # 的直接子文件，仅对书目 text: user_provided 的作品可用
    reading_dir: Path = Path("reading")

    # ---- 对话行为 ----
    # 心自行归纳且经用户采纳的沟通参考，只读，不改人格或注入原文。
    communication_learning_enabled: bool = False
    communication_learning_file: Path = Path("communication/learning.json")
    # 当前会话明确反馈的持续执行；独立于长期人格和沟通总结。
    communication_feedback_enabled: bool = False
    # 超过该长度的人话回复会被拆成多条发送
    reply_split_len: int = Field(240, ge=1)
    # 两条回复之间的最小间隔（人话化节奏）
    reply_min_interval_s: float = Field(1.2, ge=0.0)
    # 上下文携带的完整历史轮数（大上下文：更多完整消息）
    history_turns: int = Field(20, ge=1)
    # 工具/思考轮数上限：LLM 调用工具后最多重入几轮（0=禁用工具循环）
    agent_tool_rounds: int = Field(6, ge=0, le=10)
    agent_tool_result_max_chars: int = Field(8000, ge=500, le=60000)
    agent_tool_calls_per_round: int = Field(4, ge=1, le=8)
    agent_turn_timeout_s: int = Field(300, ge=30, le=1800)
    # ---- 掉线恢复 ----
    # 适配器重连后补拉本次掉线窗口内漏收的消息并补回（仅私聊/被触发的群消息）
    recovery_enabled: bool = True
    # 断开超过该秒数才视为一次"掉线"，闪断不触发补拉
    recovery_min_gap_s: int = Field(60, ge=0)
    # 重连后等待 QQ 离线消息重推就绪再补拉（秒）
    recovery_settle_s: float = Field(10.0, ge=0.0)
    # ---- 大上下文（长会话压缩）----
    # 完整历史超过该条数时触发压缩（异步后台进行）
    history_compaction_threshold: int = Field(60, ge=10)
    # 每次压缩最旧的消息条数
    history_compaction_batch: int = Field(30, ge=1)
    # 压缩摘要最大字符数，超过则触发再次压缩（多级）
    history_summary_max_chars: int = Field(1200, ge=200)

    # ---- 敏感操作审批 ----
    # 审批超时（分钟），超时自动拒绝
    approval_timeout_min: int = Field(10, ge=1)
    approval_qq_max_args_chars: int = Field(APPROVAL_PREVIEW_CHARS, ge=1)
    approval_max_pending_per_requester: int = Field(3, ge=0)
    approval_max_pending_per_channel: int = Field(5, ge=0)
    # 沙箱执行代码是否默认需要主人审批（安全默认开）
    sandbox_requires_approval: bool = True

    # 人设文件路径（相对 data_dir 或绝对路径）
    persona_file: Path = Path("persona.yaml")

    @field_validator("private_policy")
    @classmethod
    def _check_private_policy(cls, v: str) -> str:
        v = (v or "all").strip().lower()
        if v not in ("all", "owner", "none"):
            raise ValueError(f"private_policy 只能是 all/owner/none，收到: {v!r}")
        return v

    @field_validator("embed_engine")
    @classmethod
    def _check_embed_engine(cls, v: str) -> str:
        v = (v or "api").strip().lower()
        if v not in ("api", "local"):
            raise ValueError(f"embed_engine 只能是 api/local，收到: {v!r}")
        return v

    @property
    def persona_path(self) -> Path:
        p = self.persona_file
        return p if p.is_absolute() else self.data_dir / p

    @property
    def reading_path(self) -> Path:
        p = self.reading_dir
        return p if p.is_absolute() else self.data_dir / p

    def owner_bindings(self) -> list[tuple[str, str]]:
        """把 owner_binding 拆成 [(platform, external_id), ...]；忽略空段与格式错误项。"""
        out: list[tuple[str, str]] = []
        for part in (self.owner_binding or "").replace("，", ",").split(","):
            platform, sep, external_id = part.strip().partition(":")
            platform, external_id = platform.strip(), external_id.strip()
            if sep and platform and external_id and (platform, external_id) not in out:
                out.append((platform, external_id))
        return out

    def matches_owner(self, platform_value: str, external_id: str) -> bool:
        """该平台账号是否是配置里声明的主人（只比字符串，不依赖 schemas）。"""
        return (platform_value, external_id) in self.owner_bindings()

    @property
    def llm_config(self) -> "LLMConfigView":
        """按域分组的 LLM 只读配置视图（兼容所有现有扁平字段）。"""
        return LLMConfigView(
            base_url=self.llm_base_url,
            chat_model=self.llm_chat_model,
            think_model=self.llm_think_model,
            embed_model=self.llm_embed_model,
            temperature=self.llm_temperature,
            max_tokens=self.llm_max_tokens,
            timeout_s=self.llm_timeout_s,
            mock=self.llm_mock,
            block_pro=self.llm_block_pro,
        )

    @property
    def sandbox_config(self) -> "SandboxConfigView":
        """按域分组的沙箱只读配置视图（兼容所有现有扁平字段）。"""
        return SandboxConfigView(
            enabled=self.sandbox_enabled,
            backend=self.sandbox_backend,
            image=self.sandbox_image,
            pool_size=self.sandbox_pool_size,
            timeout=self.sandbox_timeout,
            retry_attempts=self.sandbox_retry_attempts,
            requires_approval=self.sandbox_requires_approval,
        )

    @property
    def guardrail_config(self) -> "GuardrailConfigView":
        """按域分组的费用护栏只读配置视图（兼容所有现有扁平字段）。"""
        return GuardrailConfigView(
            block_pro=self.llm_block_pro,
            lock_on_unknown_usage=self.guardrail_lock_on_unknown_usage,
            lock_on_interrupted=self.guardrail_lock_on_interrupted,
        )


@dataclass(frozen=True)
class LLMConfigView:
    base_url: str
    chat_model: str
    think_model: str
    embed_model: str
    temperature: float
    max_tokens: int
    timeout_s: float
    mock: bool
    block_pro: bool


@dataclass(frozen=True)
class SandboxConfigView:
    enabled: bool
    backend: str
    image: str
    pool_size: int
    timeout: int
    retry_attempts: int
    requires_approval: bool


@dataclass(frozen=True)
class GuardrailConfigView:
    block_pro: bool
    lock_on_unknown_usage: bool
    lock_on_interrupted: bool


settings = Settings()
