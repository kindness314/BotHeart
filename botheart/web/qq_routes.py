"""QQ 账号形象与 OneBot/NapCat 会话管理路由子模块（从 web/api.py 按职责拆出）。"""
import asyncio
from typing import Any, Callable
from urllib.parse import urlsplit

from fastapi import APIRouter, HTTPException

from botheart.logging import get_logger
from botheart.schemas import Platform

log = get_logger(__name__)


def register_qq_routes(
    api: APIRouter,
    deps: Any,
    *,
    qq_account_update_model: type,
    qq_send_body_model: type,
    qq_request_handle_body_model: type,
    validate_probe_url: Callable[..., tuple[bool, str]],
    normalize_history: Callable[[list[dict], str], list[dict]],
    normalize_system_msgs: Callable[[Any, Any], list[dict]],
) -> None:
    """挂载 /qq/* 管理路由到 /api 子路由器，保持路径、鉴权与异常语义 100% 不变。"""

    @api.get("/qq/account")
    async def get_qq_account() -> dict:
        """读取当前 QQ 登录态（QQ 号/昵称/连接状态），供账号形象卡显示。"""
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        return {
            "connected": bool(getattr(qq, "connected", False)),
            "bot_id": str(getattr(qq, "bot_id", "") or ""),
            "bot_name": str(getattr(qq, "bot_name", "") or ""),
        }

    @api.put("/qq/account")
    async def put_qq_account(body: qq_account_update_model) -> dict:  # type: ignore[valid-type]
        """修改 QQ 账号形象（昵称/签名/在线状态/头像），逐项调用 OneBot API。"""
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        if not bool(getattr(qq, "connected", False)):
            raise HTTPException(status_code=409, detail="NapCat 未连接，无法修改账号形象")
        results: dict[str, bool] = {}
        if body.nickname:
            results["nickname"] = await qq.set_nickname(body.nickname.strip())
        if body.signature is not None:
            results["signature"] = await qq.set_signature(body.signature)
        if body.online_status is not None:
            results["online_status"] = await qq.set_online_status(body.online_status)
        if body.avatar:
            avatar_url = body.avatar.strip()
            if any(ord(c) <= 0x20 or ord(c) == 0x7F for c in avatar_url):
                raise HTTPException(status_code=400, detail="头像链接包含非法控制字符")
            parsed_avatar = urlsplit(avatar_url)
            if parsed_avatar.username is not None or parsed_avatar.password is not None:
                raise HTTPException(status_code=400, detail="头像链接禁止包含凭据")
            ok_url, err_msg = await asyncio.to_thread(
                validate_probe_url,
                avatar_url,
                allowed_schemes={"http", "https"},
                allow_loopback=False,
            )
            if not ok_url:
                raise HTTPException(status_code=400, detail=err_msg)
            results["avatar"] = await qq.set_avatar(avatar_url)
        if not results:
            raise HTTPException(status_code=400, detail="没有要修改的字段")
        return {"ok": all(results.values()), "results": results}

    def _require_qq():
        if deps.adapters is None:
            raise HTTPException(status_code=503, detail="适配器未就绪")
        qq = deps.adapters.get(Platform.QQ)
        if qq is None:
            raise HTTPException(status_code=503, detail="QQ 适配器未注册")
        if not bool(getattr(qq, "connected", False)):
            raise HTTPException(status_code=409, detail="NapCat 未连接，QQ 管理不可用")
        client = getattr(qq, "client", None)
        if client is None:
            raise HTTPException(status_code=503, detail="QQ 客户端未就绪")
        return qq, client

    async def _call_or_502(client: Any, action: str, params: dict) -> Any:
        resp = await client.call_action(action, params)
        if resp is None:
            raise HTTPException(status_code=502, detail=f"NapCat 无响应: {action}")
        if resp.get("status") != "ok":
            reason = resp.get("msg") or resp.get("wording") or f"retcode={resp.get('retcode')}"
            raise HTTPException(status_code=502, detail=f"NapCat 返回错误（{action}）：{reason}")
        return resp.get("data")

    async def _qq_chat_denied_map(chats: list[dict]) -> dict[str, bool]:
        keys = list(dict.fromkeys(f"qq:{c['type']}:{c['id']}" for c in chats))
        if not keys:
            return {}
        allowed: set[str] = set()
        for start in range(0, len(keys), 500):
            batch = keys[start : start + 500]
            placeholders = ",".join("?" * len(batch))
            rows = await deps.db.query(
                f"SELECT key, value FROM kv WHERE key IN ({placeholders})",
                tuple(batch),
            )
            for row in rows:
                if row["value"] == "0":
                    allowed.add(row["key"])
        return {k: k not in allowed for k in keys}

    @api.get("/qq/chats")
    async def list_qq_chats() -> dict:
        qq, client = _require_qq()
        friends, groups = await asyncio.gather(
            client.call_action("get_friend_list"),
            client.call_action("get_group_list"),
        )
        chats: list[dict] = []
        for f in (((friends or {}).get("data")) or []):
            if not isinstance(f, dict):
                continue
            uid = str(f.get("user_id") or "")
            chats.append({"type": "private", "id": uid, "name": str(f.get("remark") or f.get("nickname") or uid)})
        for g in (((groups or {}).get("data")) or []):
            if not isinstance(g, dict):
                continue
            gid = str(g.get("group_id") or "")
            chats.append({
                "type": "group",
                "id": gid,
                "name": str(g.get("group_name") or gid),
                "member_count": g.get("member_count"),
            })
        denied = await _qq_chat_denied_map(chats)
        for c in chats:
            c["denied"] = denied[f"qq:{c['type']}:{c['id']}"]
        return {"chats": chats, "self_id": str(getattr(qq, "bot_id", "") or "")}

    @api.get("/qq/chats/{chat_type}/{chat_id}/permission")
    async def qq_chat_permission_get(chat_type: str, chat_id: str) -> dict:
        if chat_type not in ("private", "group"):
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        key = f"qq:{chat_type}:{chat_id}"
        return {"denied": (await deps.db.kv_get(key)) != "0"}

    @api.put("/qq/chats/{chat_type}/{chat_id}/permission")
    async def qq_chat_permission_put(chat_type: str, chat_id: str, body: dict) -> dict:
        if chat_type not in ("private", "group"):
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        denied = body.get("denied")
        if not isinstance(denied, bool):
            raise HTTPException(status_code=422, detail='body 需要 {"denied": bool}')
        await deps.db.kv_set(f"qq:{chat_type}:{chat_id}", "1" if denied else "0")
        return {"ok": True, "denied": denied}

    @api.get("/qq/chats/{chat_type}/{chat_id}/history")
    async def qq_chat_history(chat_type: str, chat_id: str, before_seq: int = 0) -> dict:
        qq, client = _require_qq()
        try:
            cid = int(chat_id)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"非法会话 id: {chat_id}")
        if chat_type == "group":
            action, params = "get_group_msg_history", {"group_id": cid}
        elif chat_type == "private":
            action, params = "get_friend_msg_history", {"user_id": cid}
        else:
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        if before_seq:
            params["message_seq"] = before_seq
        resp = await client.call_action(action, params)
        if resp is None:
            raise HTTPException(status_code=502, detail=f"NapCat 无响应: {action}")
        if resp.get("status") != "ok":
            reason = str(resp.get("msg") or resp.get("wording") or f"retcode={resp.get('retcode')}")
            if "不存在" in reason:
                return {"messages": []}
            raise HTTPException(status_code=502, detail=f"NapCat 返回错误（{action}）：{reason}")
        messages = ((resp.get("data")) or {}).get("messages") or []
        self_id = str(getattr(qq, "bot_id", "") or "")
        return {"messages": normalize_history(messages, self_id)}

    @api.post("/qq/chats/{chat_type}/{chat_id}/send")
    async def qq_chat_send(chat_type: str, chat_id: str, body: qq_send_body_model) -> dict:  # type: ignore[valid-type]
        _, client = _require_qq()
        text = body.text.strip()
        if not text and not body.images and not body.faces:
            raise HTTPException(status_code=400, detail="消息不能为空")
        if len(body.images) > 5:
            raise HTTPException(status_code=400, detail="一次最多发 5 张图片")
        if sum(len(b) for b in body.images) > 20_000_000:
            raise HTTPException(status_code=400, detail="图片总大小超限")
        try:
            cid = int(chat_id)
        except ValueError:
            raise HTTPException(status_code=400, detail=f"非法会话 id: {chat_id}")
        segments: list[dict] = []
        for b64 in body.images:
            segments.append({"type": "image", "data": {"file": f"base64://{b64}"}})
        for face_id in body.faces:
            segments.append({"type": "face", "data": {"id": face_id}})
        if text:
            segments.append({"type": "text", "data": {"text": text}})
        if chat_type == "group":
            params = {"message_type": "group", "group_id": cid, "message": segments}
        elif chat_type == "private":
            params = {"message_type": "private", "user_id": cid, "message": segments}
        else:
            raise HTTPException(status_code=400, detail=f"未知会话类型: {chat_type}")
        data = await _call_or_502(client, "send_msg", params)
        return {"ok": True, "message_id": str((data or {}).get("message_id") or "")}

    @api.get("/qq/requests")
    async def list_qq_requests() -> dict:
        _, client = _require_qq()
        friend_resp, group_resp = await asyncio.gather(
            client.call_action("get_friend_system_msg"),
            client.call_action("get_group_system_msg"),
        )
        friend_data = (friend_resp or {}).get("data")
        group_data = (group_resp or {}).get("data")
        requests = normalize_system_msgs(friend_data, group_data)
        known = {r["flag"] for r in requests}
        try:
            rows = await deps.db.query(
                "SELECT * FROM qq_requests WHERE status='pending' ORDER BY req_time DESC"
            )
        except Exception:
            rows = []
            log.warning("读取本地申请记录失败", exc_info=True)
        for row in rows or []:
            flag = str(row["flag"])
            if flag in known:
                continue
            req: dict[str, Any] = {
                "kind": str(row["kind"] or "friend"),
                "flag": flag,
                "user_id": str(row["user_id"] or ""),
                "nickname": str(row["nickname"] or ""),
                "comment": str(row["comment"] or ""),
                "source": "事件落库",
                "time": row["req_time"] or 0,
                "handled": False,
            }
            if req["kind"] == "group":
                req["sub_type"] = str(row["sub_type"] or "add")
                req["group_id"] = str(row["group_id"] or "")
                req["group_name"] = ""
            requests.append(req)
        requests.sort(key=lambda r: r.get("time") or 0, reverse=True)
        return {"requests": requests}

    @api.post("/qq/requests/handle")
    async def handle_qq_request(body: qq_request_handle_body_model) -> dict:  # type: ignore[valid-type]
        _, client = _require_qq()
        if not body.flag:
            raise HTTPException(status_code=400, detail="缺少申请 flag")
        if body.kind == "friend":
            params: dict[str, Any] = {"flag": body.flag, "approve": body.approve}
            if body.approve and body.remark:
                params["remark"] = body.remark
            await _call_or_502(client, "set_friend_add_request", params)
        elif body.kind == "group":
            params = {
                "flag": body.flag,
                "sub_type": body.sub_type or "add",
                "approve": body.approve,
            }
            if not body.approve and body.reason:
                params["reason"] = body.reason
            await _call_or_502(client, "set_group_add_request", params)
        else:
            raise HTTPException(status_code=400, detail=f"未知申请类型: {body.kind}")
        log.info("面板处理 QQ 申请: kind=%s approve=%s", body.kind, body.approve)
        try:
            note = body.remark or body.reason or ""
            await deps.db.execute(
                "UPDATE qq_requests SET status='handled', note=? WHERE flag=? AND status='pending'",
                (note, body.flag),
            )
        except Exception:
            log.warning("申请状态标记失败: %s", body.flag, exc_info=True)
        return {"ok": True}
