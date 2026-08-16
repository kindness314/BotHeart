"""BotHeart 配置系统 — 环境变量前缀 BOTHEART_，支持 .env 文件。

所有配置均可通过环境变量覆盖，例如 BOTHEART_LLM_BASE_URL。
"""
from __future__ import annotations

from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="BOTHEART_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # ---- 基础 ----
    data_dir: Path = Path("data")
    web_port: int = 8080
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
    llm_embed_model: str = "text-embedding-3-small"
    llm_temperature: float = 0.85
    # 无 API key 时用内置 mock 模型（演示/测试用）
    llm_mock: bool = False

    # ---- NapCat OneBot v11 ----
    napcat_ws_url: str = "ws://127.0.0.1:3001"
    napcat_token: str = ""

    # ---- 向量记忆 ----
    qdrant_url: str = "http://127.0.0.1:6333"
    qdrant_collection: str = "botheart_memories"
    # 图片视觉：开启后图片消息会附带图片地址发给 LLM（需模型支持视觉）
    image_vision: bool = False
    # ---- 安全与限流 ----
    # Web 面板监听地址（原生运行时生效；Docker 内固定 0.0.0.0）
    web_host: str = "127.0.0.1"
    # 入站消息文本最大长度（防超长消息打爆上下文/消耗额度）
    max_message_chars: int = 3000
    # 同通道连续回复最小间隔（秒）：间隔内新消息静默忽略（防刷额度）
    rate_cool_down_s: float = 3.0
    # 同通道每分钟 LLM 回复上限（0=不限制）
    rate_limit_per_min: int = 10
    # 限流统计窗口（秒）：rate_limit_per_min 在窗口内生效
    rate_window_s: int = 60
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
    sandbox_image: str = "botheart-sandbox:latest"
    sandbox_pool_size: int = 2
    sandbox_timeout: int = 30
    # 沙箱执行失败后的重试次数（超时/容器异常等；0=不重试）
    sandbox_retry_attempts: int = 1

    # ---- 主动对话 ----
    initiator_enabled: bool = False
    initiator_interval_min: int = 30
    initiator_max_per_day: int = 4
    initiator_wake_hour: int = 8
    initiator_sleep_hour: int = 23
    # 同一通道主动对话后的冷却时间（秒）：冷却内不重复触发
    initiator_channel_cooldown_s: int = 3600

    # ---- 记忆系统 ----
    # 记忆召回条数
    memory_recall_k: int = 6
    # CORE 记忆条数上限：超过后归档最旧（保留不召回，防无限膨胀）
    memory_core_max: int = 200
    # 记忆固化（LLM 总结）间隔（分钟）
    memory_consolidate_interval_min: int = 10
    # 记忆召回的新鲜度半衰期（天）：越旧的记忆新鲜度越低
    memory_recency_halflife_days: float = 7.0
    # 非 CORE 记忆衰减后低于该重要性的清理阈值
    memory_delete_importance: float = 0.12
    # 记忆清理的年龄门槛（天）：重要性过低且超过该年龄才删除
    memory_delete_age_days: float = 30.0
    # 对话摄取时记忆内容截断上限（字符）
    memory_content_max_chars: int = 300

    # ---- 对话行为 ----
    reply_max_len: int = 400
    # 超过该长度的人话回复会被拆成多条发送
    reply_split_len: int = 60
    # 两条回复之间的最小间隔（人话化节奏）
    reply_min_interval_s: float = 1.2
    # 上下文携带的完整历史轮数（大上下文：更多完整消息）
    history_turns: int = 20
    # 工具/思考轮数上限：LLM 调用工具后最多重入几轮（0=禁用工具循环）
    agent_tool_rounds: int = 3
    # ---- 大上下文（长会话压缩）----
    # 完整历史超过该条数时触发压缩（异步后台进行）
    history_compaction_threshold: int = 60
    # 每次压缩最旧的消息条数
    history_compaction_batch: int = 30
    # 压缩摘要最大字符数，超过则触发再次压缩（多级）
    history_summary_max_chars: int = 1200

    # ---- 敏感操作审批 ----
    # 审批超时（分钟），超时自动拒绝
    approval_timeout_min: int = 10
    # 沙箱执行代码是否默认需要主人审批（安全默认开）
    sandbox_requires_approval: bool = True

    # 人设文件路径（相对 data_dir 或绝对路径）
    persona_file: Path = Path("persona.yaml")

    @property
    def persona_path(self) -> Path:
        p = self.persona_file
        return p if p.is_absolute() else self.data_dir / p


settings = Settings()
