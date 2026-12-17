"""BotHeart 持久化状态、双 .env 配置来源与密钥归属盘点（只读，绝不输出任何明文凭据）。"""
from __future__ import annotations

import os
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

# 视为敏感凭据的环境变量关键词（仅记录“是否已配置”和来源，严禁输出值）
_SECRET_KEY_TOKENS = (
    "TOKEN",
    "SECRET",
    "PASSWORD",
    "PASSWD",
    "API_KEY",
    "APIKEY",
    "COOKIE",
    "PRIVATE_KEY",
    "CREDENTIAL",
)


def is_secret_key(key: str) -> bool:
    up = (key or "").strip().upper()
    return any(tok in up for tok in _SECRET_KEY_TOKENS)


def parse_env_file_keys(path: Path) -> dict[str, str]:
    """轻量只读解析 .env 键值（仅在内存用于存在性与冲突检测，调用方禁止输出明文值）。"""
    result: dict[str, str] = {}
    if not path.is_file():
        return result
    try:
        raw = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return result
    for line in raw.splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip()
        if key.startswith("export "):
            key = key[7:].strip()
        if not key:
            continue
        val = v.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        result[key] = val
    return result


def inspect_env_sources(repo_root: Path) -> dict[str, Any]:
    """检查根 .env、docker/.env 与进程环境的配置来源与冲突（绝不泄露值）。"""
    root_env_path = repo_root / ".env"
    docker_env_path = repo_root / "docker" / ".env"

    root_kv = parse_env_file_keys(root_env_path)
    docker_kv = parse_env_file_keys(docker_env_path)

    conflicts: list[dict[str, Any]] = []
    for k in sorted(set(root_kv) & set(docker_kv)):
        if root_kv[k] != docker_kv[k]:
            conflicts.append({
                "key": k,
                "secret": is_secret_key(k),
                "sources": [".env", "docker/.env"],
            })

    secret_keys_configured = sorted(
        k for k, v in {**docker_kv, **root_kv}.items() if is_secret_key(k) and bool(v.strip())
    )
    env_override_keys = sorted(
        k for k in root_kv if k in os.environ and os.environ.get(k, "") != root_kv[k]
    )

    return {
        "root_env": {
            "path": str(root_env_path),
            "exists": root_env_path.is_file(),
            "key_count": len(root_kv),
        },
        "docker_env": {
            "path": str(docker_env_path),
            "exists": docker_env_path.is_file(),
            "key_count": len(docker_kv),
        },
        "precedence": [
            "1. 进程环境变量（含 docker-compose environment 显式覆盖）",
            "2. 根目录 .env（env_file 注入 BotHeart 运行时）",
            "3. docker/.env（仅用于 docker compose 插值，如 NAPCAT_QQ / 镜像源）",
        ],
        "conflicts": conflicts,
        "env_overrides_count": len(env_override_keys),
        "secret_keys_configured": secret_keys_configured,
    }


def _path_size_bytes(path: Path, *, max_files: int = 5000) -> tuple[int, int]:
    """统计文件或目录体积（字节数, 文件数），限定扫描上限防止大目录卡顿。"""
    if not path.exists():
        return 0, 0
    if path.is_file():
        try:
            return path.stat().st_size, 1
        except OSError:
            return 0, 0
    total = 0
    count = 0
    try:
        for p in path.rglob("*"):
            if count >= max_files:
                break
            if p.is_file():
                count += 1
                try:
                    total += p.stat().st_size
                except OSError:
                    pass
    except OSError:
        pass
    return total, count


@dataclass(frozen=True)
class StateItem:
    id: str
    path: str
    category: str  # "required" | "optional" | "rebuildable" | "host_external"
    contains_secrets: bool
    exists: bool
    size_bytes: int
    file_count: int
    migration_policy: str
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def collect_state_inventory(repo_root: Path, data_dir: Path, extra_plugins_dir: Path | None = None) -> list[StateItem]:
    """枚举 BotHeart 全量持久化状态、可重建缓存与宿主机外部依赖。"""
    ext_dir = extra_plugins_dir or (data_dir / "extensions")
    specs: list[tuple[str, Path | None, str, bool, str, str]] = [
        (
            "sqlite_primary",
            data_dir / "botheart.db",
            "required",
            True,
            "sqlite_backup_api",
            "核心业务数据库（消息、记忆、人物、设备令牌哈希、日程、KV）；禁止直接热拷贝原文件",
        ),
        (
            "guardrails_db",
            data_dir / "guardrails.sqlite3",
            "required",
            False,
            "sqlite_backup_api",
            "费用护栏数据库（费用账本、手工价格、激活中的全局暂停事故锁）；必须与主库一同迁移",
        ),
        (
            "reading_corpus_db",
            data_dir / "reading_corpus.sqlite3",
            "optional",
            False,
            "sqlite_backup_api",
            "自主阅读独立语料库（SQLite）；通过 Online Backup API 导出",
        ),
        (
            "companion_attachments",
            data_dir / "companion_attachments",
            "optional",
            True,
            "encrypt_in_bundle",
            "Android/Web 伴侣附件二进制正文（与主库 companion_attachments 元数据一一对应）",
        ),
        (
            "reading_library",
            data_dir / "reading",
            "optional",
            False,
            "encrypt_in_bundle",
            "用户自备阅读原文目录（与阅读进度与语料库配合实现无损迁移）",
        ),
        (
            "reading_archives",
            data_dir / "reading-full-round1",
            "optional",
            False,
            "encrypt_in_bundle",
            "阅读分段归档与章节上下文目录",
        ),
        (
            "persona_yaml",
            data_dir / "persona.yaml",
            "optional",
            False,
            "encrypt_in_bundle",
            "角色人格与说话风格配置文件",
        ),
        (
            "user_plugins",
            data_dir / "plugins",
            "optional",
            True,
            "manifest_and_hash",
            "用户安装或 Plugin Studio 生成的运行期插件目录",
        ),
        (
            "admin_token_file",
            data_dir / "admin_token.txt",
            "optional",
            True,
            "encrypt_or_reissue_on_target",
            "自动生成的本地管理员令牌文件（若未在 .env 显式设置 BOTHEART_ADMIN_TOKEN 时生效，跨信任边界迁移建议重新签发）",
        ),
        (
            "sqlite_backups",
            data_dir / "backups",
            "optional",
            True,
            "exclude_or_archive_separately",
            "每日/手动 SQLite 快照目录",
        ),
        (
            "qdrant_storage",
            data_dir / "qdrant",
            "required",
            False,
            "qdrant_snapshot_same_barrier",
            "向量记忆存储；迁移需与 SQLite 同一停写窗口或显式按源数据重建",
        ),
        (
            "qq_login_state",
            data_dir / "qq",
            "optional",
            True,
            "encrypt_separately_allow_relogin",
            "QQ NT / NapCat 登录态目录（含敏感凭据，跨机可能触发重新扫码）",
        ),
        (
            "napcat_config",
            data_dir / "napcat_config",
            "required",
            True,
            "encrypt_in_bundle",
            "NapCat OneBot 适配器配置（含接入令牌）",
        ),
        (
            "nodes_registry",
            data_dir / "nodes.json",
            "required",
            True,
            "encrypt_in_bundle",
            "分支节点注册表（仅存节点令牌 SHA-256 哈希与允许路由策略，迁移后节点自动重连）",
        ),
        (
            "extra_extensions",
            ext_dir,
            "optional",
            True,
            "manifest_and_hash",
            "动态挂载的外部/私有扩展目录（BOTHEART_EXTRA_PLUGINS_DIR）",
        ),
        (
            "secrets_dir",
            data_dir / "secrets",
            "optional",
            True,
            "encrypt_separately",
            "扩展或本地连接器独立凭据文件目录",
        ),
        (
            "weixin_state",
            data_dir / "weixin",
            "optional",
            True,
            "encrypt_separately_allow_relogin",
            "微信 ClawBot 登录态与入站媒体目录",
        ),
        (
            "root_env",
            repo_root / ".env",
            "required",
            True,
            "encrypt_secret_refs",
            "中心运行时主环境变量文件（含 LLM Key / Admin Token）",
        ),
        (
            "docker_env",
            repo_root / "docker" / ".env",
            "optional",
            True,
            "encrypt_secret_refs",
            "Docker Compose 插值配置（镜像源 / NAPCAT_QQ）",
        ),
        (
            "dind_dockerd_volume",
            None,
            "rebuildable",
            False,
            "rebuild_runtime_export_business_volumes_only",
            "Docker 命名卷 dockerd-data：内部运行时/镜像按 digest 重建，不跨宿主机直接搬运存储驱动目录",
        ),
        (
            "host_gateway",
            None,
            "host_external",
            True,
            "parameterized_template_manual_tls",
            "宿主机反代网关（如 HAProxy 8444 / Caddy）与 TLS 私钥：模板化配置，私钥独立管理不随普通导入覆盖",
        ),
        (
            "desktop_device_token",
            data_dir / "desktop-device-token.dat",
            "host_external",
            True,
            "rebind_per_machine",
            "Windows 本机 DPAPI 加密桌面令牌，绑定当前 Windows 用户与机器，不可跨机解密，换机需重新绑定",
        ),
    ]

    items: list[StateItem] = []
    for item_id, path, cat, has_secrets, policy, note in specs:
        if path is None:
            items.append(
                StateItem(
                    id=item_id,
                    path="<external>",
                    category=cat,
                    contains_secrets=has_secrets,
                    exists=False,
                    size_bytes=0,
                    file_count=0,
                    migration_policy=policy,
                    note=note,
                )
            )
            continue
        exists = path.exists()
        size_b, fcnt = _path_size_bytes(path) if exists else (0, 0)
        items.append(
            StateItem(
                id=item_id,
                path=str(path),
                category=cat,
                contains_secrets=has_secrets,
                exists=exists,
                size_bytes=size_b,
                file_count=fcnt,
                migration_policy=policy,
                note=note,
            )
        )
    return items
