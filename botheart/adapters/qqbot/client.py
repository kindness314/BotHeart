"""QQ 官方机器人 REST 客户端（开放平台 v2 API）。

职责：AccessToken 缓存（过期前 60s 刷新、并发 singleflight）、网关地址获取、
消息发送与富媒体上传（base64 直传 / URL 转存）。错误一律抛 ``QQBotError``
（HTTP 非 2xx 或响应业务码非 0），不吞异常、不返回空 dict。

协议事实（已核验官方文档与参考实现 @tencent-connect/qqbot-nodejs@1.0.5）：
- 令牌：``POST /app/getAppAccessToken`` body ``{"appId","clientSecret"}`` →
  ``{"access_token","expires_in":"7200"}``；请求头 ``Authorization: QQBot <token>``。
- 发消息：私聊 ``POST /v2/users/{openid}/messages``，群 ``POST /v2/groups/{group_openid}/messages``。
- 富媒体：``POST /v2/users/{openid}/files``（群为 ``/v2/groups/{group_openid}/files``），
  ``srv_send_msg=false`` 时仅返回 ``{"file_uuid","file_info","ttl"}`` 供后续 ``msg_type=7`` 发送。
"""
from __future__ import annotations

import asyncio
import base64
import json
import time
from typing import Any

import aiohttp
from yarl import URL

from botheart.logging import get_logger
from botheart.media.images import _PublicResolver, _attachment_url

log = get_logger(__name__)

# 令牌缓存提前刷新余量（秒）：过期前 60s 内再次请求令牌接口会换新令牌
_TOKEN_REFRESH_MARGIN_S = 60.0

_TIMEOUT_S = 20.0
_UPLOAD_TIMEOUT_S = 120.0
_DOWNLOAD_TIMEOUT = aiohttp.ClientTimeout(total=8, connect=3, sock_read=4)


class QQBotError(RuntimeError):
    """QQ 开放平台调用失败：HTTP 状态码与业务错误码一并保留。"""

    def __init__(self, message: str, *, status: int = 0, code: int | str | None = None) -> None:
        super().__init__(message)
        self.status = status
        self.code = code


class QQBotClient:
    """REST 客户端：令牌 + 网关地址 + 发消息 + 上传媒体。

    ``session`` 可注入；不注入时懒创建，``close()`` 只关闭自建会话。
    """

    def __init__(self, *, app_id: str, app_secret: str, api_base: str,
                 session: aiohttp.ClientSession | None = None) -> None:
        self.app_id = app_id
        self.app_secret = app_secret
        self.api_base = (api_base or "").rstrip("/")
        self._session = session
        self._owns_session = session is None
        self._token = ""
        self._token_expire_at = 0.0
        # singleflight：并发刷新只打一次令牌接口
        self._token_lock = asyncio.Lock()

    # ---------------------------------------------------------------- 令牌

    async def access_token(self) -> str:
        """取 AccessToken：缓存命中直接返回，否则加锁刷新（并发只发一次请求）。"""
        if self._token and time.monotonic() < self._token_expire_at:
            return self._token
        async with self._token_lock:
            if self._token and time.monotonic() < self._token_expire_at:
                return self._token
            data = await self._request(
                "POST",
                "/app/getAppAccessToken",
                body={"appId": self.app_id, "clientSecret": self.app_secret},
                auth=False,
            )
            token = str(data.get("access_token") or "")
            if not token:
                raise QQBotError("令牌响应缺少 access_token", code=data.get("code"))
            try:
                expires_s = float(data.get("expires_in") or 0)
            except (TypeError, ValueError):
                expires_s = 0.0
            if expires_s <= 0:
                expires_s = 7200.0
            self._token = token
            self._token_expire_at = time.monotonic() + max(expires_s - _TOKEN_REFRESH_MARGIN_S, 0.0)
            return token

    def invalidate_token(self) -> None:
        """作废当前令牌缓存：网关收到 4004/会话失效类关闭码后强制下次重取。"""
        self._token = ""
        self._token_expire_at = 0.0

    # ---------------------------------------------------------------- 业务接口

    async def gateway_url(self) -> str:
        """取 WebSocket 网关地址（``GET /gateway``）。"""
        data = await self._request("GET", "/gateway")
        url = str(data.get("url") or "").strip()
        if not url:
            raise QQBotError("网关响应缺少 url", code=data.get("code"))
        if not url.lower().startswith("wss://"):
            raise QQBotError(f"拒绝非 wss:// 网关地址：{url[:40]}")
        return url

    async def download_attachment(self, url: str | URL, max_bytes: int,
                                  declared_size: int | None = None) -> bytes | None:
        """读取 QQ CDN 附件，不转发 API 凭证，也不跟随跳转。"""
        approved_url = _attachment_url(str(url))
        limit = max_bytes if declared_size is None else min(max_bytes, declared_size)
        if approved_url is None or limit <= 0 or (declared_size is not None and declared_size > max_bytes):
            return None
        try:
            connector = aiohttp.TCPConnector(resolver=_PublicResolver(), use_dns_cache=False)
            async with aiohttp.ClientSession(
                connector=connector, timeout=_DOWNLOAD_TIMEOUT, trust_env=False,
                auto_decompress=False, cookie_jar=aiohttp.DummyCookieJar(),
                headers={"Accept-Encoding": "identity"},
            ) as session:
                async with session.get(approved_url, allow_redirects=False) as response:
                    if response.status != 200 or response.headers.get("Content-Encoding", "identity").lower() != "identity":
                        return None
                    length = response.content_length
                    if length is not None and (not 0 < length <= limit
                                               or declared_size is not None and length != declared_size):
                        return None
                    data = bytearray()
                    async for chunk in response.content.iter_chunked(64 * 1024):
                        if len(data) + len(chunk) > limit:
                            return None
                        data.extend(chunk)
                    if data and (declared_size is None or len(data) == declared_size):
                        return bytes(data)
        except (aiohttp.ClientError, OSError, ValueError, TimeoutError):
            # CDN 查询参数可能携带临时令牌，不记录原始地址。
            return None
        return None

    async def send_message(self, *, scope: str, target_id: str, body: dict) -> dict:
        """发送消息，返回平台响应（含 ``id``/``timestamp``/``ext_info``）。"""
        return await self._request("POST", self._message_path(scope, target_id), body=body)

    async def upload_media(self, *, scope: str, target_id: str, file_type: int,
                           file_name: str | None = None, data: bytes | None = None,
                           url: str | None = None) -> dict:
        """上传富媒体，返回 ``{"file_uuid", "file_info", "ttl"}``。

        ``data``（二进制直传，平台上限 5MB，调用方先做自限）与 ``url``（平台转存）
        二选一；``file_name`` 仅文件类型（file_type=4）需要。
        """
        if (data is None) == (url is None):
            raise QQBotError("upload_media 需要且只需要 data / url 之一")
        body: dict[str, Any] = {"file_type": file_type, "srv_send_msg": False}
        if data is not None:
            body["file_data"] = base64.b64encode(data).decode()
        else:
            body["url"] = url
        if file_name:
            body["file_name"] = file_name
        return await self._request(
            "POST", self._file_path(scope, target_id), body=body, timeout=_UPLOAD_TIMEOUT_S
        )

    async def close(self) -> None:
        """关闭自建 HTTP 会话；注入的会话由调用方负责关闭。"""
        if self._owns_session and self._session is not None:
            try:
                await self._session.close()
            except Exception:
                log.debug("关闭 QQBot HTTP 会话异常", exc_info=True)
            self._session = None

    # ---------------------------------------------------------------- 内部

    @staticmethod
    def _message_path(scope: str, target_id: str) -> str:
        from urllib.parse import quote
        safe_id = quote(str(target_id), safe="")
        if scope == "c2c":
            return f"/v2/users/{safe_id}/messages"
        if scope == "group":
            return f"/v2/groups/{safe_id}/messages"
        raise QQBotError(f"未知消息作用域: {scope}")

    @staticmethod
    def _file_path(scope: str, target_id: str) -> str:
        from urllib.parse import quote
        safe_id = quote(str(target_id), safe="")
        if scope == "c2c":
            return f"/v2/users/{safe_id}/files"
        if scope == "group":
            return f"/v2/groups/{safe_id}/files"
        raise QQBotError(f"未知消息作用域: {scope}")

    def _ensure_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            self._session = aiohttp.ClientSession(
                trust_env=False,
                cookie_jar=aiohttp.DummyCookieJar(),
            )
            self._owns_session = True
        return self._session

    async def _request(self, method: str, path: str, *, body: dict | None = None,
                       auth: bool = True, timeout: float = _TIMEOUT_S,
                       _retried: bool = False) -> dict:
        """发请求并归一化错误：非 2xx 或响应含 code/err_code 非 0 → QQBotError。"""
        headers = {"Content-Type": "application/json"}
        if auth:
            headers["Authorization"] = f"QQBot {await self.access_token()}"
        url = f"{self.api_base}{path}"
        try:
            async with self._ensure_session().request(
                method, url, json=body, headers=headers,
                timeout=aiohttp.ClientTimeout(total=timeout),
                allow_redirects=False,
            ) as resp:
                buf = bytearray()
                async for chunk in resp.content.iter_chunked(65536):
                    buf.extend(chunk)
                    if len(buf) > 4 * 1024 * 1024:
                        raise QQBotError(f"请求 {path} 响应体超过 4 MiB 上限", status=resp.status)
                text = buf.decode("utf-8", errors="replace")
                status = resp.status
        except asyncio.TimeoutError as exc:
            raise QQBotError(f"请求 {path} 超时") from exc
        except aiohttp.ClientError as exc:
            raise QQBotError(f"请求 {path} 失败: {exc}") from exc
        if status == 401 and auth and not _retried:
            log.warning("QQBot API %s 返回 401，作废令牌并重试一次", path)
            self.invalidate_token()
            return await self._request(method, path, body=body, auth=auth, timeout=timeout, _retried=True)
        payload: Any = None
        if text:
            try:
                payload = json.loads(text)
            except ValueError:
                payload = None
        if status < 200 or status >= 300:
            code = payload.get("code", payload.get("err_code")) if isinstance(payload, dict) else None
            detail = payload.get("message") if isinstance(payload, dict) else None
            raise QQBotError(f"HTTP {status}: {detail or text[:200] or '空响应'}", status=status, code=code)
        if not isinstance(payload, dict):
            raise QQBotError(f"响应不是 JSON 对象: {text[:200]}", status=status)
        for field in ("code", "err_code"):
            value = payload.get(field)
            if value is not None and str(value) != "0":
                raise QQBotError(
                    f"{payload.get('message') or payload.get('err_msg') or '业务错误'}（{field}={value}）",
                    status=status,
                    code=value,
                )
        return payload
