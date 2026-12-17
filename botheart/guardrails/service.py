"""持久费用禁令；管理员定价计算费用，不推断供应商实际扣款。"""
from __future__ import annotations

import asyncio
import copy
import json
import logging
import re
import sqlite3
import threading
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

from botheart.config import settings

from .store import GuardrailStore

THRESHOLD_CNY = Decimal("1.00")
_CALLS_MAX_ROWS = 5000
_PRUNE_EVERY_N_WRITES = 200
log = logging.getLogger(__name__)

# 只有这两处官方端点可产生自动价格；其他来源一律按人工价格处理。
DEEPSEEK_SOURCE = "https://api-docs.deepseek.com/zh-cn/quick_start/pricing/"
OPENROUTER_SOURCE = "https://openrouter.ai/api/v1/models"
_OFFICIAL_SOURCES = {DEEPSEEK_SOURCE, OPENROUTER_SOURCE}


class GuardrailBlocked(ValueError):
    """全局锁、模型禁令或缺失定价；调用方不得重试或备用绕过。"""

    def __init__(self, message: str, *, request_started: bool = False):
        super().__init__(message)
        self.request_started = request_started


def is_pro_model(name: str) -> bool:
    if not name:
        return False
    import unicodedata
    norm = unicodedata.normalize("NFKC", str(name)).lower()
    parts = [p for p in re.split(r"[^a-z0-9]+", norm) if p]
    return any(p == "pro" or bool(re.fullmatch(r"(?:[a-z]*\d+)?pro(?:\d+)?", p)) for p in parts)


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _provider(value: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("provider 必须明确填写供应商来源或 base URL")
    value = value.strip().rstrip("/")
    if "://" not in value:
        return value.lower()
    parsed = urlsplit(value)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("provider 必须是无凭据、无查询参数的 HTTP(S) base URL")
    host = parsed.hostname.lower()
    if ":" in host:
        host = f"[{host}]"
    port = parsed.port
    if port and not ((parsed.scheme.lower() == "https" and port == 443) or (parsed.scheme.lower() == "http" and port == 80)):
        host += f":{port}"
    return urlunsplit((parsed.scheme.lower(), host, parsed.path.rstrip("/"), "", ""))


def _decimal(value: Any, field: str) -> Decimal:
    try:
        if value is None or isinstance(value, bool):
            raise ValueError
        amount = Decimal(str(value))
        if not amount.is_finite() or amount < 0:
            raise ValueError
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ValueError(f"{field} 必须是有限非负十进制数") from exc
    return amount


def _prices(rows: list[dict]) -> list[dict]:
    if not isinstance(rows, list):
        raise ValueError("prices 必须是列表")
    result = []
    seen = set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError("每条价格必须是对象")
        provider = _provider(row.get("provider", ""))
        model, operation = row.get("model", ""), row.get("operation", "chat")
        if not isinstance(model, str) or not isinstance(operation, str) or not operation.strip():
            raise ValueError("model 必须是字符串，operation 不能为空")
        model, operation = model.strip(), operation.strip()
        key = (provider, model, operation)
        if key in seen:
            raise ValueError("重复的供应商、模型与 operation 价格")
        seen.add(key)
        currency = row.get("currency", "CNY")
        if currency not in {"CNY", "USD"}:
            raise ValueError("currency 仅支持 CNY 或 USD")
        fx = _decimal(row.get("cny_per_unit", "1" if currency == "CNY" else None), "cny_per_unit")
        if fx <= 0 or (currency == "CNY" and fx != 1):
            raise ValueError("CNY 汇率必须为 1，USD 必须明确配置正汇率")
        fixed = row.get("per_request")
        fixed = _decimal(fixed, "per_request") if fixed is not None else None
        if fixed is not None:
            rates = {name: _decimal(row.get(name, "0"), name) for name in ("input_per_million", "output_per_million", "cached_input_per_million")}
            if any(rates.values()):
                raise ValueError("per_request 固定价不能与 token 计价混用")
        else:
            if operation in ("chat", "vision"):
                if "input_per_million" not in row or "output_per_million" not in row:
                    raise ValueError(f"{operation} token 计价必须明确填写 input_per_million 与 output_per_million")
            elif operation == "embed":
                if "input_per_million" not in row:
                    raise ValueError("embed token 计价必须明确填写 input_per_million")
            input_rate = _decimal(row.get("input_per_million", "0"), "input_per_million")
            output_rate = _decimal(row.get("output_per_million", "0"), "output_per_million")
            cached_raw = row["cached_input_per_million"] if "cached_input_per_million" in row and row["cached_input_per_million"] is not None else input_rate
            cached_rate = _decimal(cached_raw, "cached_input_per_million")
            rates = {
                "input_per_million": input_rate,
                "output_per_million": output_rate,
                "cached_input_per_million": cached_rate,
            }
        source = row.get("source_url")
        if source is not None and not isinstance(source, str):
            raise ValueError("source_url 必须是字符串")
        auto = row.get("auto", False)
        if not isinstance(auto, bool):
            raise ValueError("auto 必须是布尔值")
        result.append({"provider": provider, "model": model, "operation": operation, "currency": currency, "cny_per_unit": str(fx), **{name: str(rate) for name, rate in rates.items()}, "per_request": str(fixed) if fixed is not None else None})
        if source in _OFFICIAL_SOURCES:
            result[-1]["source_url"] = source
            result[-1]["price_kind"] = row.get("price_kind", "catalog")
        if auto:
            if source not in _OFFICIAL_SOURCES:
                raise ValueError("自动价格必须来自已核验的官方来源")
            result[-1]["auto"] = True
    return result


def _count(value: Any) -> int:
    if isinstance(value, bool):
        raise ValueError("invalid token count")
    decimal = _decimal(value, "tokens")
    if decimal != decimal.to_integral_value():
        raise ValueError("fractional token count")
    return int(decimal)


class UsageCall:
    """单个外发请求，价格在进入上下文时冻结。"""

    def __init__(
        self,
        provider: str,
        model: str,
        operation: str,
        billable: bool,
        price: dict | None,
        epoch: int,
        task: asyncio.Task | None,
        *,
        tracked_in_store: bool = True,
    ) -> None:
        self.id = uuid4().hex
        self.provider, self.model, self.operation = provider, model, operation
        self.billable, self.price, self.epoch, self.task = billable, price, epoch, task
        self.tracked_in_store = tracked_in_store
        self.created_at = _now()
        self.usage: dict | None = None
        self.usage_received = False
        self.content_emitted = False
        self.reported_cost: Decimal | None = None
        self.reported_basis: str | None = None
        self.cancel_requested = False
        self._cancel_sent = False
        self.incident_id: str | None = None

    def mark_content_emitted(self) -> None:
        self.content_emitted = True

    def record_usage(self, usage: Any) -> None:
        if usage is None:
            return
        self.usage_received = True
        try:
            if hasattr(usage, "model_dump"):
                usage = usage.model_dump()
            if not isinstance(usage, dict):
                raise ValueError("usage must be a mapping")
            # 若兼容网关末片回传空 dict {}，不覆盖此前已采集的有效用量/费用，防静默绕过熔断
            if not usage and (self.usage is not None or self.reported_cost is not None):
                return
            new_reported_cost: Decimal | None = None
            new_reported_basis: str | None = None
            # 仅准确匹配已核验供应商端点；第三方同名字段不能绕过费用检查。
            opencode_bases = {"https://opencode.ai/zen/v1", "https://opencode.ai/zen/go/v1", "https://opencode.ai/inference/openai/v1"}
            if self.price and self.price["currency"] == "USD" and self.provider in opencode_bases | {"https://openrouter.ai/api/v1"}:
                reported, basis = usage.get("cost"), "provider_reported"
                if self.provider in opencode_bases:
                    details = usage.get("opencode")
                    if not isinstance(details, dict):
                        details = {}
                    if details.get("billing_source") in {"go", "go-plus"}:
                        reported, basis = details.get("allowance"), "provider_allowance"
                    elif details.get("billing_source") not in {"balance", "free"} or details.get("estimated"):
                        reported = None
                if reported is not None:
                    new_reported_cost = _decimal(reported, "供应商费用") * Decimal(self.price["cny_per_unit"])
                    new_reported_basis = basis
                    counts_report = {"cost_usd": str(_decimal(reported, "供应商费用")), "basis": basis}
                else:
                    counts_report = None
            else:
                counts_report = None
            # 只保留计价字段；消息和密钥不进入审计。
            counts = {}
            if counts_report is not None:
                counts["provider_cost"] = counts_report
            for name in ("prompt_tokens", "input_tokens", "completion_tokens", "output_tokens", "total_tokens", "cached_tokens", "prompt_cache_hit_tokens"):
                if name in usage and usage[name] is not None:
                    counts[name] = _count(usage[name])
            for name in ("prompt_tokens_details", "input_tokens_details"):
                details = usage.get(name)
                if isinstance(details, dict) and details.get("cached_tokens") is not None:
                    counts["cached_tokens"] = _count(details["cached_tokens"])
            if not counts and new_reported_cost is None and (self.usage is not None or self.reported_cost is not None):
                return
            # 防止尾片残缺或回退计数覆盖此前已采集的更高费用，静默绕过熔断
            prev_usage, prev_cost_val, prev_basis = self.usage, self.reported_cost, self.reported_basis
            prev_computed = self.cost()
            self.reported_cost = new_reported_cost
            self.reported_basis = new_reported_basis
            self.usage = counts
            if prev_computed is not None:
                new_computed = self.cost()
                if new_computed is None or new_computed < prev_computed:
                    self.usage = prev_usage
                    self.reported_cost = prev_cost_val
                    self.reported_basis = prev_basis
        except (TypeError, ValueError, InvalidOperation, OverflowError):
            # 异常尾片绝不清空此前已采集的有效计费数据
            if self.usage is None and self.reported_cost is None:
                self.reported_cost = None
                self.reported_basis = None
                self.usage = None

    def audit(self, status: str, cost: Decimal | None = None, basis: str = "unknown") -> dict:
        return {"id": self.id, "created_at": self.created_at, "provider": self.provider, "model": self.model, "operation": self.operation, "billable": self.billable, "status": status, "cost_cny": str(cost) if cost is not None else None, "basis": basis, "usage": self.usage, "price": self.price, "cancel_requested": self.cancel_requested, "incident_id": self.incident_id}

    def cost(self) -> Decimal | None:
        if not self.billable or self.price is None:
            return None
        if self.reported_cost is not None:
            return self.reported_cost
        price = self.price
        fixed = price["per_request"]
        with localcontext() as ctx:
            ctx.prec = max(60, sum(len(str(value)) for value in price.values()) + len(str(self.usage)) + 20)
            fx = Decimal(price["cny_per_unit"])
            if fixed is not None:
                return Decimal(fixed) * fx
            usage = self.usage
            if usage is None:
                return None
            prompt = usage.get("prompt_tokens", usage.get("input_tokens"))
            output = usage.get("completion_tokens", usage.get("output_tokens"))
            if self.operation == "embed":
                prompt = prompt if prompt is not None else usage.get("total_tokens")
                output = 0 if output is None else output
            if prompt is None or output is None:
                return None
            cached = usage.get("cached_tokens", usage.get("prompt_cache_hit_tokens", 0))
            if cached > prompt:
                # 网关返回异常 cached > prompt 时按未命中缓存保守全额计费，绝不返回 None 绕过单次上限
                cached = 0
            return (Decimal(prompt - cached) * Decimal(price["input_per_million"]) + Decimal(cached) * Decimal(price["cached_input_per_million"]) + Decimal(output) * Decimal(price["output_per_million"])) * fx / Decimal(1000000)


class GuardrailService:
    def __init__(self, data_dir: str | Path) -> None:
        path = Path(data_dir)
        if path.suffix.lower() not in {".sqlite3", ".sqlite", ".db"}:
            path /= "guardrails.sqlite3"
        self._mutex = threading.RLock()
        self._store = GuardrailStore(path)
        lock_interrupted = bool(getattr(settings, "guardrail_lock_on_interrupted", False))
        interrupted_count = self._store.recover_pending(lock_on_interrupted=lock_interrupted)
        if interrupted_count and not lock_interrupted:
            log.warning("禁令启动恢复：发现 %d 条重启中断的未结算计费请求，已记入审计日志（未锁定全局 API）", interrupted_count)
        try:
            self._store.prune_calls(_CALLS_MAX_ROWS)
        except sqlite3.Error:
            log.debug("启动清理 guardrails.calls 失败（不影响运行）", exc_info=True)
        self._incident, self._epoch, prices = self._store.load()
        self._prices = _prices(prices)
        self._cost_enabled = self._store.cost_enabled()
        self._provider_cost_enabled = self._store.provider_cost_enabled()
        self._active: dict[str, UsageCall] = {}
        self._storage_failed = False
        self._writes_since_prune = 0
        self._incidents, self._calls = self._store.history()

    def _storage_error(self, exc: BaseException) -> GuardrailBlocked:
        self._storage_failed = True
        if self._incident is None:
            self._incident = {"id": uuid4().hex, "created_at": _now(), "reason": "storage_failure", "cost_cny": None, "basis": "unknown", "detail": "禁令存储不可用，保持暂停；修复存储后由管理员核实恢复"}
        self._cancel_others(self._incident["id"])
        return GuardrailBlocked("禁令存储不可用，已暂停所有对外 API")

    def check_open(self) -> None:
        with self._mutex:
            if self._storage_failed or (self._cost_enabled and self._incident is not None):
                raise GuardrailBlocked("所有对外 API 已暂停，需管理员核实当前事故并人工恢复")

    def check_model(self, model: str, block_pro: bool | None = None) -> None:
        if (settings.llm_block_pro if block_pro is None else block_pro) and is_pro_model(model):
            raise GuardrailBlocked(f"pro 禁令生效：已拦截模型「{model}」（可在禁令管理页调整）")

    def set_prices(self, prices: list[dict]) -> None:
        normalized = _prices(prices)
        with self._mutex:
            try:
                self._store.replace_prices(normalized)
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc
            self._prices = normalized

    def prices(self) -> list[dict]:
        """只读当前价格表副本；供自动报价刷新做指纹与合并，不触碰历史/事故状态。"""
        with self._mutex:
            return copy.deepcopy(self._prices)

    @staticmethod
    def _managed_by_source(row: dict, provider: str, source_url: str, price_kind: str) -> bool:
        """判断某条价格是否由该官方来源托管。

        新条目带 auto=True；历史生产数据没有该字段，只要 provider、官方 source_url
        与官方产出的 price_kind 同时吻合，就视为同来源条目并允许接管。人工价格即使
        与自动价同 key，只要没有官方来源标记就不会被刷新覆盖。
        """
        if row["provider"] != provider or row.get("source_url") != source_url:
            return False
        if row.get("auto") is True:
            return True
        # 历史条目没有 auto 标记：必须与官方来源产出的币种和价格类型同时吻合才接管。
        expected_currency = "CNY" if source_url == DEEPSEEK_SOURCE else "USD"
        return row.get("price_kind") == price_kind and row.get("currency") == expected_currency

    def merge_auto_prices(self, provider: str, source_url: str, rows: list[dict]) -> dict:
        """原子地按成功返回的 key 覆盖同来源自动价，保留其他所有价格。

        只有本次成功解析出的 (provider, model, operation) 才会被更新；未返回的旧模型、
        当前配置但官方未报价的模型、其他来源与全部人工价格一律保留原值，不主动删除。
        官方缺价时宁可保留上一次有效价格，也不清空或套用其他模型报价。
        整个「读当前表 → 合并 → 落盘」在既有互斥锁内完成，避免与管理员保存价格并发时
        丢手工条目。
        """
        provider = _provider(provider)
        if source_url == DEEPSEEK_SOURCE:
            price_kind = "upper_bound"
        elif source_url == OPENROUTER_SOURCE:
            price_kind = "catalog"
        else:
            raise ValueError("自动报价来源必须是已核验的官方端点")
        incoming = _prices(rows)
        for row in incoming:
            if row["provider"] != provider or row.get("source_url") != source_url:
                raise ValueError("自动报价的供应商或来源与刷新目标不一致")
            row["auto"] = True
            row["price_kind"] = price_kind
        with self._mutex:
            existing = self._prices
            managed = [
                row for row in existing
                if self._managed_by_source(row, provider, source_url, price_kind)
            ]
            manual_keys = {
                (row["provider"], row["model"], row["operation"]) for row in existing
                if not self._managed_by_source(row, provider, source_url, price_kind)
            }
            incoming_keys = {(row["provider"], row["model"], row["operation"]) for row in incoming}
            replaced_keys = incoming_keys - manual_keys
            kept = [
                row for row in existing
                if (row["provider"], row["model"], row["operation"]) not in replaced_keys
            ]
            added = [row for row in incoming if (row["provider"], row["model"], row["operation"]) not in manual_keys]
            normalized = _prices(kept + added)
            try:
                self._store.replace_prices(normalized)
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc
            self._prices = normalized
            return {
                "provider": provider,
                "source_url": source_url,
                "refreshed": len(added),
                "preserved_manual": len(manual_keys & incoming_keys),
                "preserved_previous": sum(
                    1 for row in managed
                    if (row["provider"], row["model"], row["operation"]) not in incoming_keys
                ),
            }

    def set_cost_enabled(self, enabled: bool) -> None:
        with self._mutex:
            try:
                self._store.set_cost_enabled(enabled)
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc
            self._cost_enabled = enabled

    def set_provider_cost_enabled(self, provider: str, enabled: bool) -> None:
        provider = _provider(provider)
        if not isinstance(enabled, bool):
            raise ValueError("enabled 必须是布尔值")
        with self._mutex:
            try:
                self._store.set_provider_cost_enabled(provider, enabled)
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc
            self._provider_cost_enabled[provider] = enabled

    def _cancel_others(self, incident_id: str) -> None:
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        for call in self._active.values():
            if call.task is not None and call.task is not current and not call.task.done() and not call._cancel_sent:
                call._cancel_sent = True
                call.cancel_requested = True
                call.incident_id = incident_id
                loop = call.task.get_loop()
                try:
                    if loop is asyncio.get_running_loop():
                        call.task.cancel()
                    else:
                        loop.call_soon_threadsafe(call.task.cancel)
                except RuntimeError:
                    if not loop.is_closed():
                        loop.call_soon_threadsafe(call.task.cancel)

    @asynccontextmanager
    async def request(self, provider: str, model: str = "", operation: str = "chat", billable: bool = True):
        # check -> register -> yield 不含 await；同一事件循环锁定后不会再启动新发送。
        with self._mutex:
            provider = _provider(provider)
            cost_enabled = self._cost_enabled and self._provider_cost_enabled.get(provider, True)
            if self._storage_failed or (self._cost_enabled and self._incident is not None):
                raise GuardrailBlocked("所有对外 API 已暂停，需管理员核实当前事故并人工恢复")
            self.check_model(model)
            matched = next((row for row in self._prices if (row["provider"], row["model"], row["operation"]) == (provider, model, operation)), None)
            if cost_enabled and billable and (matched is None or (operation in ("search", "asr") and matched["per_request"] is None)):
                raise GuardrailBlocked(f"尚未明确配置供应商 {provider} / {model} / {operation} 的计费价格，请先在禁令管理页配置")
            call = UsageCall(
                provider,
                model,
                operation,
                billable,
                copy.deepcopy(matched),
                self._epoch,
                asyncio.current_task(),
                tracked_in_store=cost_enabled,
            )
            self._active[call.id] = call
            if cost_enabled:
                try:
                    with self._store.transaction() as conn:
                        self._store.put_call(conn, call.audit("in_flight"))
                except (sqlite3.Error, OSError) as exc:
                    self._active.pop(call.id, None)
                    raise self._storage_error(exc) from exc
        if not cost_enabled:
            try:
                yield call
            except asyncio.CancelledError as exc:
                if call.cancel_requested:
                    raise GuardrailBlocked('请求因全局禁令被取消，需人工核实恢复', request_started=True) from exc
                raise
            finally:
                with self._mutex:
                    self._active.pop(call.id, None)
            return
        try:
            yield call
        except BaseException as exc:
            self._settle(call, "cancelled" if isinstance(exc, asyncio.CancelledError) else "error")
            if isinstance(exc, asyncio.CancelledError) and call.cancel_requested:
                raise GuardrailBlocked('请求因全局禁令被取消，需人工核实恢复', request_started=True) from exc
            raise
        else:
            self._settle(call, "success")
        finally:
            with self._mutex:
                self._active.pop(call.id, None)

    def _settle(self, call: UsageCall, status: str) -> None:
        with self._mutex:
            should_calculate = call.billable and (status == "success" or call.usage_received or call.content_emitted)
            cost = call.cost() if should_calculate else None
            basis = (call.reported_basis or ("estimated_upper_bound" if call.price and call.price.get("price_kind") == "upper_bound" else "calculated")) if cost is not None else ("not_billable" if not call.billable else "unknown")
            lock_unknown = bool(getattr(settings, "guardrail_lock_on_unknown_usage", False))
            unknown_usage = should_calculate and cost is None
            if unknown_usage and not lock_unknown:
                log.warning("费用禁令告警：请求缺少可计费用量（provider=%s model=%s op=%s），仅记录审计不锁定全局 API", call.provider, call.model, call.operation)
            reason = "over_threshold" if cost is not None and cost > THRESHOLD_CNY else ("unknown_usage" if unknown_usage and lock_unknown else None)
            blocked = False
            try:
                with self._store.transaction() as conn:
                    existing, epoch = self._store.state(conn)
                    stale = call.epoch != epoch
                    if self._cost_enabled and reason and not stale and existing is None and not self._storage_failed:
                        incident = {"id": uuid4().hex, "created_at": _now(), "reason": reason, "provider": call.provider, "model": call.model, "operation": call.operation, "cost_cny": str(cost) if cost is not None else None, "basis": basis, "usage": call.usage, "price": call.price, "in_flight": [active.id for active in self._active.values() if active.id != call.id], "resumed_at": None, "resumed_by": None, "resume_note": None}
                        # 先内存关闭门禁；写盘失败仍保持关闭，不放过下一次请求。
                        self._incident = incident
                        conn.execute("INSERT INTO incidents(id,created_at,payload) VALUES(?,?,?)", (incident["id"], incident["created_at"], json.dumps(incident, ensure_ascii=False)))
                        conn.execute("UPDATE state SET incident_id=? WHERE id=1 AND incident_id IS NULL AND epoch=?", (incident["id"], call.epoch))
                        existing = incident
                    if self._cost_enabled and existing is not None:
                        self._incident = existing
                        call.incident_id = existing["id"]
                        for active in self._active.values():
                            if active.id != call.id:
                                active.cancel_requested = True
                                active.incident_id = existing["id"]
                                if active.tracked_in_store:
                                    self._store.put_call(conn, active.audit("in_flight"))
                    audit = call.audit(status, cost, basis)
                    audit["settled_at"] = _now()
                    if unknown_usage and not lock_unknown:
                        audit["warning"] = "unknown_usage"
                    if stale:
                        audit["stale_after_resume"] = True
                    self._store.put_call(conn, audit)
                    blocked = self._storage_failed or (self._cost_enabled and (existing is not None or stale))
                self._writes_since_prune += 1
                if self._writes_since_prune >= _PRUNE_EVERY_N_WRITES:
                    self._writes_since_prune = 0
                    try:
                        self._store.prune_calls(_CALLS_MAX_ROWS)
                    except sqlite3.Error:
                        pass
                if self._cost_enabled and self._incident is not None:
                    self._cancel_others(self._incident["id"])
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc
            # gate取消转专用异常以保活业务循环；普通shutdown仍传播CancelledError。
            if blocked and (status != "cancelled" or call.cancel_requested):
                raise GuardrailBlocked(
                    '当前请求触发或遭遇禁令，全局对外 API 已暂停；需人工核实恢复' if self._incident
                    else '请求属于恢复前已取消批次，响应已拒绝', request_started=True,
                )

    def resume(self, incident_id: str, note: str, actor: str) -> None:
        if not isinstance(note, str) or not note.strip():
            raise ValueError("恢复必须填写核实说明")
        if not isinstance(actor, str) or not actor.strip():
            raise ValueError("恢复必须记录操作者")
        with self._mutex:
            if self._storage_failed:
                if self._incident is None or self._incident['id'] != incident_id:
                    raise ValueError('事故编号已过时，请刷新后核实当前事故')
                if self._active:
                    raise GuardrailBlocked('仍有此前的请求等待结算，请稍后再确认恢复')
                try:
                    self._store.recover_pending()
                    saved, epoch, prices = self._store.load()
                    cost_enabled = self._store.cost_enabled()
                    providers = self._store.provider_cost_enabled()
                    normalized_prices = _prices(prices)
                    if saved is None:
                        with self._store.transaction() as conn:
                            current, epoch = self._store.state(conn)
                            if current is not None:
                                raise ValueError('已发现持久化事故，请刷新后核实')
                            audit = {**self._incident, 'resumed_at': _now(), 'resumed_by': actor.strip(),
                                     'resume_note': note.strip()}
                            conn.execute('INSERT INTO incidents(id,created_at,payload) VALUES(?,?,?)',
                                         (incident_id, audit['created_at'], json.dumps(audit, ensure_ascii=False)))
                            conn.execute('UPDATE state SET epoch=epoch+1 WHERE id=1')
                        epoch += 1
                except (sqlite3.Error, OSError) as exc:
                    raise self._storage_error(exc) from exc
                self._incident, self._epoch, self._prices = saved, epoch, normalized_prices
                self._cost_enabled = cost_enabled
                self._provider_cost_enabled = providers
                self._storage_failed = False
                if saved is None:
                    return
                if saved['id'] != incident_id:
                    raise ValueError('已发现持久化事故，请刷新后核实')
            try:
                self._store.resume(incident_id, note.strip(), actor.strip(), _now())
                self._incident, self._epoch, prices = self._store.load()
                self._prices = _prices(prices)
            except (sqlite3.Error, OSError) as exc:
                raise self._storage_error(exc) from exc

    def is_paused(self) -> bool:
        """O(1) 内存态暂停检查：不查 SQLite、不做 deepcopy，供每轮热路径使用。"""
        with self._mutex:
            return self._storage_failed or (self._cost_enabled and self._incident is not None)

    def active_incident(self) -> dict | None:
        with self._mutex:
            if self._storage_failed or self._cost_enabled:
                return copy.deepcopy(self._incident)
            return None

    def snapshot(self) -> dict:
        with self._mutex:
            storage_warning = None
            try:
                self._incidents, self._calls = self._store.history()
            except (sqlite3.Error, OSError):
                storage_warning = '暂时无法读取最新事故和请求记录，显示上次读取的数据。'
            incidents = self._incidents
            if self._incident and not any(row["id"] == self._incident["id"] for row in incidents):
                incidents = [self._incident, *incidents]
            providers = set(self._provider_cost_enabled)
            providers.update(row["provider"] for row in self._prices)
            search_provider = {"bocha": "https://api.bochaai.com/v1", "tavily": "https://api.tavily.com", "bing": "https://www.bing.com"}.get(settings.search_provider)
            if search_provider:
                providers.add(search_provider)
            for value in (settings.llm_base_url, settings.vision_base_url, settings.asr_base_url):
                if value:
                    try:
                        providers.add(_provider(value))
                    except ValueError:
                        pass
            return copy.deepcopy({"cost_enabled": self._cost_enabled, "provider_cost_enabled": self._provider_cost_enabled, "configured_providers": sorted(providers), "paused": self._storage_failed or (self._cost_enabled and self._incident is not None), "incident": self._incident, "threshold_cny": "1.00", "currency": "CNY", "block_pro": bool(settings.llm_block_pro), "prices": self._prices, "incidents": incidents, "calls": self._calls, 'storage_warning': storage_warning})


_services: dict[Path, GuardrailService] = {}
_services_lock = threading.Lock()


def get_guardrails(data_dir: str | Path | None = None) -> GuardrailService:
    path = Path(settings.data_dir if data_dir is None else data_dir).resolve()
    with _services_lock:
        if path not in _services:
            _services[path] = GuardrailService(path)
        return _services[path]
