"""BotHeart 配置系统 — 环境变量前缀 BOTHEART_，支持 .env 文件。

所有配置均可通过环境变量覆盖，例如 BOTHEART_LLM_BASE_URL。
"""
from __future__ import annotations

from pathlib import Path
from typing import Literal

from pydantic import Field, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
    web_port: int = Field(8080, ge=1, le=65535)
    # Web 面板鉴权 token；为空表示不鉴权
    admin_token: str = ""
    # 拥有者绑定，格式 "platform:external_id"，例如 "qq:12345678"
    owner_binding: str = ""

    # ---- LLM（OpenAI 兼容接口）----
    llm_base_url: str = "https://api.openai.com/v1"
    llm_api_key: str = ""
    # 快速模型：日常对话
    llm_chat_model: str = "gpt-4o-mini"
    # 强模型：复杂任务/工具调用/记忆整理
    llm_think_model: str = "gpt-4o"
    # pro 禁令：开启时禁止任何角色使用 pro 级模型（按模型名分词含 "pro" 判定），防高单价模型烧钱
    llm_block_pro: bool = True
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
    napcat_token: str = ""

    # ---- 向量记忆 ----
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_collection: str = "botheart_memories"
    # ---- 图片理解 ----
    # 视觉模型名：配置后图片消息由视觉模型描述成文本进上下文（如 qwen-vl-plus / glm-4v-flash）
    # 未配置时自动兜底走 NapCat OCR（只识别图中文字）
    vision_model: str = ""
    # 视觉接口地址/Key：留空则复用 LLM 的 base_url 与 api_key
    vision_base_url: str = ""
    vision_api_key: str = ""
    # ---- 联网搜索 ----
    # 搜索引擎：bing（免 key，HTML 抓取）/ bocha / tavily（后两者需 search_api_key）
    search_provider: str = "bing"
    search_api_key: str = ""
    # ---- 语音转写（ASR）----
    # 开启后语音消息转文字再进对话（需 OpenAI 兼容 /audio/transcriptions 接口）
    asr_enabled: bool = False
    # ASR 接口地址/Key：留空则复用 LLM 的 base_url 与 api_key
    asr_base_url: str = ""
    asr_api_key: str = ""
    # ASR 模型名（如 whisper-1、FunAudioLLM/SenseVoiceSmall）
    asr_model: str = ""
    # ---- GitHub 提醒 ----
    # 监控仓库：逗号分隔的 owner/repo，例如 "NapNeko/NapCatQQ,owner/repo"
    github_repos: str = ""
    # 可选 GitHub Token（私有仓库或提高 API 限额；公开仓库可留空）
    github_token: str = ""
    # 轮询间隔（分钟）
    github_poll_min: int = Field(5, ge=1, le=1440)
    # 通知目标：qq:private:123 / qq:group:456；留空则发给 owner_binding
    github_notify_channel: str = ""
    # 首次启动是否补发当前已有的 issue/PR（默认只提醒之后新增的）
    github_notify_existing: bool = False
    # ---- 安全与限流 ----
    # Web 面板监听地址（原生运行时生效；Docker 内固定 0.0.0.0）
    web_host: str = "127.0.0.1"
    # 入站消息文本最大长度（防超长消息打爆上下文/消耗额度）
    max_message_chars: int = Field(3000, ge=100)
    # 同通道连续回复最小间隔（秒）：间隔内新消息静默忽略（防刷额度）
    rate_cool_down_s: float = Field(3.0, ge=0.0)
    # 同通道每分钟 LLM 回复上限（0=不限制）
    rate_limit_per_min: int = Field(10, ge=0)
    # 限流统计窗口（秒）：rate_limit_per_min 在窗口内生效
    rate_window_s: int = Field(60, ge=1)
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
    sandbox_net_requires_approval: bool = True
    sandbox_max_concurrent: int = Field(1, ge=1, le=4)
    sandbox_image: str = "botheart-sandbox:latest"
    sandbox_pool_size: int = Field(2, ge=0, le=20)
    sandbox_timeout: int = Field(30, ge=1, le=300)
    # 仅无网 Docker 执行失败后的重试次数；联网执行始终不重试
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
    # 非 CORE 记忆衰减后低于该重要性的清理阈值
    memory_delete_importance: float = Field(0.12, ge=0.0, le=1.0)
    # 记忆清理的年龄门槛（天）：重要性过低且超过该年龄才删除
    memory_delete_age_days: float = Field(30.0, ge=0.0)
    # 对话摄取时记忆内容截断上限（字符）
    memory_content_max_chars: int = Field(300, ge=50)

    # ---- 人格成长 ----
    # 运行时开关：关闭后不再反思/审查，也不向提示词注入成长段。
    # 运行中切换即时生效；启动时关闭则本轮不装配成长服务（改回开启需重启装配）。
    growth_enabled: bool = True

    # ---- 对话行为 ----
    reply_max_len: int = Field(400, ge=1)
    # 超过该长度的人话回复会被拆成多条发送
    reply_split_len: int = Field(60, ge=1)
    # 两条回复之间的最小间隔（人话化节奏）
    reply_min_interval_s: float = Field(1.2, ge=0.0)
    # 上下文携带的完整历史轮数（大上下文：更多完整消息）
    history_turns: int = Field(20, ge=1)
    # 工具/思考轮数上限：LLM 调用工具后最多重入几轮（0=禁用工具循环）
    agent_tool_rounds: int = Field(6, ge=0, le=10)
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


settings = Settings()
