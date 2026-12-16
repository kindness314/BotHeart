"""按当前供应商/模型自动刷新官方报价。

设计约束：
- 只复用 ``pricing`` 里已核验的官方适配（DeepSeek / OpenRouter）；未知供应商不套用
  别家报价，也不会被当成免费，缺价门禁保持原样。
- 自动价格与人工价格共存：刷新只替换同一官方来源的托管条目，人工条目永远保留。
- 网络/解析失败保留上一次有效价格，只记录可观察警告；不修改费用开关、pro 禁令，
  也不恢复任何费用事故。
- 不在每次推理时抓取：进程启动后延迟一次、配置指纹变化时一次、之后每 24 小时一次。
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Awaitable, Callable

from .pricing import DEEPSEEK_BASES, DEEPSEEK_SOURCE, OPENROUTER_SOURCE, fetch_prices
from .service import _decimal, _provider

log = logging.getLogger(__name__)

SOURCE_BY_PROVIDER: dict[str, str] = {
    **{base: DEEPSEEK_SOURCE for base in DEEPSEEK_BASES},
    "https://openrouter.ai/api/v1": OPENROUTER_SOURCE,
}
OPENROUTER_PROVIDER = "https://openrouter.ai/api/v1"
# 保守周期：官方价格变动不频繁，避免管理端点被反复抓取。
REFRESH_INTERVAL_S = 24 * 60 * 60
FAILED_REFRESH_RETRY_S = 5 * 60
MAX_FAILED_REFRESH_RETRY_S = 60 * 60
# 只做廉价的配置指纹比较，不发起网络请求。
CHECK_INTERVAL_S = 60.0
# 给启动时的模型自检留出时间，避免第一次刷新读到旧模型名。
STARTUP_DELAY_S = 20.0

FetchFn = Callable[[str, list[tuple[str, str]], str | None], Awaitable[tuple[list[dict], list[str]]]]


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def collect_targets(settings: Any) -> dict[str, list[tuple[str, str]]]:
    """当前配置实际使用的供应商 → [(模型, operation)]，保持配置顺序并去重。"""
    groups: dict[str, list[tuple[str, str]]] = {}
    # mock 模式不产生真实 LLM 供应商费用；ASR 关闭时不属于当前实际调用面。
    candidates: tuple[tuple[str, str, str], ...] = ()
    if not bool(getattr(settings, "llm_mock", False)):
        candidates = (
            (settings.llm_base_url, settings.llm_chat_model, "chat"),
            (settings.llm_base_url, settings.llm_think_model, "chat"),
            (settings.llm_base_url, settings.llm_embed_model, "embed"),
            (settings.vision_base_url or settings.llm_base_url, settings.vision_model, "vision"),
        )
    if bool(getattr(settings, "asr_enabled", False)):
        candidates += ((settings.asr_base_url or settings.llm_base_url, settings.asr_model, "asr"),)
    for provider, model, operation in candidates:
        if not model:
            continue
        try:
            canonical = _provider(provider)
        except ValueError:
            continue
        pairs = groups.setdefault(canonical, [])
        pair = (model, operation)
        if pair not in pairs:
            pairs.append(pair)
    return groups


def existing_usd_rate(prices: list[dict]) -> tuple[str | None, list[str]]:
    """从已保存价格里取唯一的明确 USD 汇率；没有或互相矛盾时返回 None。"""
    values: set[Decimal] = set()
    for row in prices:
        if row.get("currency") != "USD":
            continue
        try:
            value = Decimal(str(row.get("cny_per_unit")))
        except (InvalidOperation, TypeError, ValueError):
            continue
        if not value.is_finite() or value <= 0:
            continue
        values.add(value)
    if len(values) == 1:
        return str(next(iter(values))), []
    if len(values) > 1:
        return None, ["已保存价格中存在多个不同的 USD 汇率，无法确定自动报价使用的汇率，已跳过美元供应商刷新"]
    return None, []


class AutoPricingService:
    """官方报价自动刷新器；生命周期由 main 的任务列表统一取消。"""

    def __init__(
        self,
        service: Any,
        settings: Any,
        *,
        fetch: FetchFn | None = None,
        interval_s: float = REFRESH_INTERVAL_S,
        check_interval_s: float = CHECK_INTERVAL_S,
        startup_delay_s: float = STARTUP_DELAY_S,
    ) -> None:
        self.service = service
        self.settings = settings
        self.interval_s = interval_s
        self.check_interval_s = check_interval_s
        self.startup_delay_s = startup_delay_s
        self._fetch = fetch or fetch_prices
        self._lock = asyncio.Lock()
        self._fingerprint_value: Any = None
        self._last_refresh = 0.0
        self._retry_delay = 0.0
        self.last_report: dict[str, Any] | None = None

    def targets(self) -> dict[str, list[tuple[str, str]]]:
        return collect_targets(self.settings)

    def _targets_fingerprint(self) -> tuple:
        return tuple(
            (provider, tuple(pairs)) for provider, pairs in sorted(self.targets().items())
        )

    def _openrouter_rate(self) -> str | None:
        try:
            rate, _ = existing_usd_rate([
                row for row in self.service.prices()
                if row.get("provider") == OPENROUTER_PROVIDER
            ])
        except Exception:
            return None
        return rate

    def _fingerprint(self) -> tuple:
        return (self._targets_fingerprint(), self._openrouter_rate())

    def _stale(
        self,
        start_targets: tuple,
        start_rate: str | None,
        source: str,
        explicit_fx: str | None,
    ) -> bool:
        """抓取期间配置或 OpenRouter 汇率是否已变化，变化则本次结果不得落盘。"""
        if self._targets_fingerprint() != start_targets:
            return True
        if source == OPENROUTER_SOURCE and explicit_fx is None:
            return self._openrouter_rate() != start_rate
        return False

    async def refresh(self, *, reason: str = "manual", usd_cny: str | None = None) -> dict:
        """刷新一次。单个供应商抓取失败只记警告，不阻止其他供应商；存储失败向上抛。"""
        async with self._lock:
            report: dict[str, Any] = {
                "at": _now(),
                "reason": reason,
                "providers": {},
                "refreshed": 0,
                "stale": 0,
                "warnings": [],
            }
            start_targets: tuple = ()
            start_rate: str | None = None
            try:
                prices = self.service.prices()
                stored_rate, rate_warnings = existing_usd_rate([
                    row for row in prices if row.get("provider") == OPENROUTER_PROVIDER
                ])
                start_rate = stored_rate
                report["warnings"].extend(rate_warnings)
                groups = self.targets()
                start_targets = tuple(
                    (provider, tuple(pairs)) for provider, pairs in sorted(groups.items())
                )
                report["targets"] = {provider: len(pairs) for provider, pairs in groups.items()}
                for provider, models in groups.items():
                    source = SOURCE_BY_PROVIDER.get(provider)
                    if source is None:
                        report["warnings"].append(
                            f"{provider}：没有可核验的官方自动报价适配，保留现有价格；未知价格仍会阻止请求"
                        )
                        report["providers"][provider] = {"status": "unsupported"}
                        continue
                    if self._stale(start_targets, start_rate, source, usd_cny):
                        report["warnings"].append(
                            "配置或 USD 汇率在抓取期间发生变化，跳过本次结果写入；下一轮按新配置重刷"
                        )
                        report["providers"][provider] = {"status": "stale"}
                        report["stale"] += 1
                        break
                    fx: str | None = "1"
                    if source == OPENROUTER_SOURCE:
                        raw_fx = usd_cny or stored_rate
                        if not raw_fx:
                            report["warnings"].append(
                                "OpenRouter：尚无明确的 USD 人民币汇率，已跳过自动报价（不会猜测汇率）"
                            )
                            report["providers"][provider] = {"status": "missing_fx"}
                            continue
                        try:
                            fx = str(_decimal(raw_fx, "USD人民币汇率"))
                        except ValueError as exc:
                            report["warnings"].append(f"OpenRouter：{exc}，已跳过自动报价")
                            report["providers"][provider] = {"status": "invalid_fx"}
                            continue
                    try:
                        rows, notes = await self._fetch(provider, models, fx)
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:  # 网络/解析失败都保留最后一次有效价格
                        report["warnings"].append(
                            f"{provider}：自动报价获取失败（{exc}），保留上一次有效价格"
                        )
                        report["providers"][provider] = {"status": "failed"}
                        log.warning("自动报价获取失败，保留旧价格: %s (%s)", provider, exc)
                        continue
                    report["warnings"].extend(notes)
                    if not rows:
                        report["warnings"].append(
                            f"{provider}：官方端点未返回可计算条目，保留上一次有效价格"
                        )
                        report["providers"][provider] = {"status": "empty"}
                        continue
                    # 等待网络期间设置可能已变；旧配置抓到的结果不能覆盖新配置。
                    if self._stale(start_targets, start_rate, source, usd_cny):
                        report["warnings"].append(
                            "配置或 USD 汇率在抓取期间发生变化，跳过本次结果写入；下一轮按新配置重刷"
                        )
                        report["providers"][provider] = {"status": "stale"}
                        report["stale"] += 1
                        break
                    merged = self.service.merge_auto_prices(provider, source, rows)
                    report["refreshed"] += int(merged.get("refreshed", 0))
                    report["providers"][provider] = {"status": "refreshed", **merged}
                    log.info(
                        "自动报价已刷新: %s（新增/覆盖 %s，保留旧价 %s）",
                        provider, merged.get("refreshed"), merged.get("preserved_previous"),
                    )
                completed_normally = True
            except BaseException:
                completed_normally = False
                raise
            finally:
                self.last_report = report
                # 仅在未发生未捕获存储/内部异常时推进指纹；异常中断时退避重试，避免静默跳过 24h（R7-11）。
                fingerprint = (start_targets, start_rate)
                failed = (not completed_normally) or any(
                    provider.get('status') == 'failed' for provider in report['providers'].values()
                )
                if failed:
                    prior_delay = self._retry_delay if fingerprint == self._fingerprint_value else 0.0
                    self._retry_delay = min(MAX_FAILED_REFRESH_RETRY_S, max(FAILED_REFRESH_RETRY_S, prior_delay * 2))
                else:
                    self._retry_delay = 0.0
                # 记录本次尝试指纹，避免异常后 run() 每 60s 无视 _retry_delay 空转；同时靠 _retry_delay 在退避到期后自动重试
                self._fingerprint_value = fingerprint
                self._last_refresh = time.monotonic()
            return report

    async def run(self) -> None:
        """启动及配置变更时刷新，供应商抓取失败时提前重试。"""
        await asyncio.sleep(self.startup_delay_s)
        while True:
            try:
                interval = min(self.interval_s, self._retry_delay) if self._retry_delay else self.interval_s
                due = time.monotonic() - self._last_refresh >= interval
                if self._fingerprint() != self._fingerprint_value or due:
                    await self.refresh(reason="periodic")
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("自动报价周期刷新失败（保留现有价格与门禁状态）", exc_info=True)
            await asyncio.sleep(self.check_interval_s)
