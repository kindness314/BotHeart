"""Phone Agent Phase 3：高频国产 App 安全 DeepLink 白名单与脱敏轨迹配方记忆。

安全约束：
1. DeepLink 严格白名单只读收录，严禁收录任何支付、付款码、转账、扫码支付、注销或系统敏感入口。
2. 轨迹配方仅存脱敏操作骨架（应用包名 + 动作类型 + 控件角色/ID 提示），绝不保存输入原文、联系人、地址、金额或屏幕隐私文字。
3. 配方仅在主人显式确认保存后入库，同类任务连续失败 2 次自动作废。
"""
from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import quote
from uuid import uuid4

_UNSAFE_HINT_RE = re.compile(
    r"(1[3-9]\d{9}|\d{6,}|[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+|密码|验证码|银行卡|余额|转账|付款|支付)",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class DeepLinkSpec:
    id: str
    app_name: str
    package: str
    aliases: tuple[str, ...]
    uri_template: str
    param_keys: tuple[str, ...] = ("query",)
    description: str = ""


# 严格只读安全白名单（绝不含支付/转账/付款码/下单入口）
SAFE_DEEPLINKS: tuple[DeepLinkSpec, ...] = (
    DeepLinkSpec(
        id="taobao_search",
        app_name="淘宝",
        package="com.taobao.taobao",
        aliases=("淘宝", "taobao"),
        uri_template="taobao://s.taobao.com/search?q={query}",
        param_keys=("query",),
        description="淘宝商品搜索页",
    ),
    DeepLinkSpec(
        id="jd_search",
        app_name="京东",
        package="com.jingdong.app.mall",
        aliases=("京东", "jd"),
        uri_template="openapp.jdmobile://virtual?params=%7B%22category%22%3A%22jump%22%2C%22des%22%3A%22productList%22%2C%22keyWord%22%3A%22{query}%22%7D",
        param_keys=("query",),
        description="京东商品搜索页",
    ),
    DeepLinkSpec(
        id="meituan_search",
        app_name="美团",
        package="com.sankuai.meituan",
        aliases=("美团", "美团外卖", "meituan"),
        uri_template="imeituan://www.meituan.com/search?q={query}",
        param_keys=("query",),
        description="美团搜索页",
    ),
    DeepLinkSpec(
        id="amap_search",
        app_name="高德地图",
        package="com.autonavi.minimap",
        aliases=("高德", "高德地图", "amap"),
        uri_template="androidamap://poi?sourceApplication=botheart&keywords={query}&dev=0",
        param_keys=("query",),
        description="高德地图地点检索",
    ),
    DeepLinkSpec(
        id="bilibili_search",
        app_name="哔哩哔哩",
        package="tv.danmaku.bili",
        aliases=("b站", "哔哩哔哩", "bilibili"),
        uri_template="bilibili://search?keyword={query}",
        param_keys=("query",),
        description="B站视频搜索页",
    ),
    DeepLinkSpec(
        id="netease_music_search",
        app_name="网易云音乐",
        package="com.netease.cloudmusic",
        aliases=("网易云", "网易云音乐"),
        uri_template="orpheus://search?keyword={query}",
        param_keys=("query",),
        description="网易云音乐搜索页",
    ),
    DeepLinkSpec(
        id="xiaohongshu_search",
        app_name="小红书",
        package="com.xingin.xhs",
        aliases=("小红书", "xhs"),
        uri_template="xhsdiscover://search/result?keyword={query}",
        param_keys=("query",),
        description="小红书搜索结果页",
    ),
    DeepLinkSpec(
        id="zhihu_search",
        app_name="知乎",
        package="com.zhihu.android",
        aliases=("知乎", "zhihu"),
        uri_template="zhihu://search?q={query}",
        param_keys=("query",),
        description="知乎搜索页",
    ),
    DeepLinkSpec(
        id="baidu_search",
        app_name="百度",
        package="com.baidu.searchbox",
        aliases=("百度", "baidu"),
        uri_template="baiduboxapp://v1/easybrowse/open?url=https%3A%2F%2Fm.baidu.com%2Fs%3Fword%3D{query}",
        param_keys=("query",),
        description="百度搜索页",
    ),
)

DEEPLINK_BY_ID: dict[str, DeepLinkSpec] = {spec.id: spec for spec in SAFE_DEEPLINKS}


def resolve_deeplink(entry_id: str, query: str = "") -> dict[str, str]:
    """根据白名单 ID 构造安全 DeepLink 载荷（参数严格 URL 编码，杜绝协议注入）。"""
    spec = DEEPLINK_BY_ID.get((entry_id or "").strip().lower())
    if spec is None:
        raise ValueError(f"不支持或不在安全白名单内的 DeepLink 入口：{entry_id}")
    clean_q = re.sub(r"[\x00-\x1f\x7f]", "", (query or "").strip())[:80]
    if "query" in spec.param_keys and not clean_q:
        raise ValueError(f"DeepLink 入口 {spec.id} 需要提供 query 参数")
    encoded_q = quote(clean_q, safe="")
    uri = spec.uri_template.format(query=encoded_q)
    return {
        "entry_id": spec.id,
        "app_name": spec.app_name,
        "package": spec.package,
        "uri": uri,
        "query": clean_q,
    }


def match_deeplink_for_goal(goal: str, installed_packages: set[str] | None = None) -> dict[str, str] | None:
    """尝试从自然语言复杂任务中提取 1 步直达的搜索类 DeepLink（仅匹配已安装应用，保守不误触发）。"""
    text = (goal or "").strip()
    if not text or len(text) > 120:
        return None
    lower = text.lower()
    for spec in SAFE_DEEPLINKS:
        if installed_packages is not None and spec.package not in installed_packages:
            continue
        matched_alias = next((a for a in spec.aliases if a in lower), None)
        if not matched_alias:
            continue
        m = re.search(r"(?:搜一下|搜索|搜|找一下|找|查一下|查|听一下|听|播放|看)([^\s，,。.！!并然后加入播放]{1,24})", text)
        if not m:
            continue
        query = m.group(1).strip()
        # 剔除重复出现的应用名本身
        for alias in spec.aliases:
            if query.lower() == alias:
                query = ""
                break
        if query:
            return resolve_deeplink(spec.id, query)
    return None


def sanitize_skeleton_steps(raw_steps: list[dict[str, Any]]) -> list[dict[str, str]]:
    """仅保留脱敏动作骨架（op + 非隐私 target_hint），彻底剥离输入原文、数字凭据与页面文本。"""
    out: list[dict[str, str]] = []
    allowed_ops = {
        "open_app", "open_deeplink", "click_index", "click_text", "click_id",
        "tap_xy", "long_press", "swipe", "input_text", "input_and_submit",
        "scroll_down", "scroll_up", "back", "home", "recents", "wait_ms",
    }
    for step in raw_steps[:20]:
        if not isinstance(step, dict):
            continue
        op = str(step.get("op") or "").strip().lower()
        if op not in allowed_ops:
            continue
        hint = str(step.get("target_hint") or "").strip()[:32]
        if op in {"input_text", "input_and_submit"}:
            # 绝不把用户输入内容保存进配方
            hint = "<user_input>"
        elif _UNSAFE_HINT_RE.search(hint):
            hint = "<redacted>"
        pkg = str(step.get("pkg") or "").strip()[:80]
        item = {"op": op}
        if pkg:
            item["pkg"] = pkg
        if hint:
            item["target_hint"] = hint
        out.append(item)
    return out


@dataclass
class PhoneRecipe:
    recipe_id: str
    goal_pattern: str
    app_package: str
    steps: list[dict[str, str]] = field(default_factory=list)
    success_count: int = 1
    consecutive_failures: int = 0
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> dict[str, Any]:
        return {
            "recipe_id": self.recipe_id,
            "goal_pattern": self.goal_pattern,
            "app_package": self.app_package,
            "steps": self.steps,
            "success_count": self.success_count,
            "consecutive_failures": self.consecutive_failures,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> PhoneRecipe | None:
        if not isinstance(data, dict):
            return None
        rid = str(data.get("recipe_id") or "").strip()
        pattern = str(data.get("goal_pattern") or "").strip()
        steps = sanitize_skeleton_steps(data.get("steps") or [])
        if not rid or not pattern or not steps:
            return None
        return cls(
            recipe_id=rid,
            goal_pattern=pattern[:80],
            app_package=str(data.get("app_package") or "").strip()[:120],
            steps=steps,
            success_count=max(0, int(data.get("success_count", 1))),
            consecutive_failures=max(0, int(data.get("consecutive_failures", 0))),
            updated_at=float(data.get("updated_at", time.time())),
        )


class PhoneRecipeStore:
    """脱敏轨迹配方存储（内存 + 可选 DB kv 表持久化，连续失败 2 次自动淘汰）。"""

    KV_KEY = "phone_agent_recipes_v1"
    MAX_RECIPES = 40
    MAX_CONSECUTIVE_FAILURES = 2

    def __init__(self) -> None:
        self._recipes: dict[str, PhoneRecipe] = {}
        self._loaded_db_id: int | None = None

    async def load(self, db: Any | None = None) -> None:
        if db is None or id(db) == self._loaded_db_id:
            return
        try:
            raw_str = await db.kv_get(self.KV_KEY)
            if raw_str:
                raw = json.loads(raw_str)
                if isinstance(raw, list):
                    self._recipes.clear()
                    for item in raw[:self.MAX_RECIPES]:
                        rec = PhoneRecipe.from_dict(item)
                        if rec is not None and rec.consecutive_failures < self.MAX_CONSECUTIVE_FAILURES:
                            self._recipes[rec.recipe_id] = rec
            self._loaded_db_id = id(db)
        except Exception:
            pass

    async def _persist(self, db: Any | None = None) -> None:
        if db is None:
            return
        try:
            payload = json.dumps([r.to_dict() for r in self._recipes.values()], ensure_ascii=False)
            await db.kv_set(self.KV_KEY, payload)
        except Exception:
            pass

    async def save_recipe(
        self,
        goal_pattern: str,
        app_package: str,
        raw_steps: list[dict[str, Any]],
        *,
        db: Any | None = None,
    ) -> PhoneRecipe:
        await self.load(db)
        clean_goal = re.sub(r"[\x00-\x1f\x7f]", "", (goal_pattern or "").strip())[:80]
        if _UNSAFE_HINT_RE.search(clean_goal):
            clean_goal = _UNSAFE_HINT_RE.sub("<redacted>", clean_goal)
        steps = sanitize_skeleton_steps(raw_steps)
        if not clean_goal or not steps:
            raise ValueError("配方目标或脱敏步骤骨架为空，无法保存。")
        recipe = PhoneRecipe(
            recipe_id=uuid4().hex[:12],
            goal_pattern=clean_goal,
            app_package=(app_package or "").strip()[:120],
            steps=steps,
            success_count=1,
            consecutive_failures=0,
            updated_at=time.time(),
        )
        self._recipes[recipe.recipe_id] = recipe
        if len(self._recipes) > self.MAX_RECIPES:
            oldest = sorted(self._recipes.values(), key=lambda r: r.updated_at)[0]
            self._recipes.pop(oldest.recipe_id, None)
        await self._persist(db)
        return recipe

    def find_matching(self, goal: str, app_package: str = "") -> PhoneRecipe | None:
        text = (goal or "").strip().lower()
        if not text:
            return None

        def _grams(s: str) -> set[str]:
            out: set[str] = set(re.findall(r"[a-z0-9]{2,}", s))
            for seg in re.findall(r"[\u4e00-\u9fa5]{2,}", s):
                for i in range(len(seg) - 1):
                    out.add(seg[i : i + 2])
            return out

        tokens = _grams(text)
        best: tuple[int, PhoneRecipe] | None = None
        for rec in self._recipes.values():
            if rec.consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                continue
            score = 0
            if app_package and rec.app_package and app_package == rec.app_package:
                score += 3
            rec_tokens = _grams(rec.goal_pattern.lower())
            overlap = len(tokens & rec_tokens)
            if overlap == 0 and score == 0:
                continue
            score += overlap
            if best is None or score > best[0]:
                best = (score, rec)
        return best[1] if best is not None and best[0] >= 3 else None

    async def record_outcome(self, recipe_id: str, succeeded: bool, *, db: Any | None = None) -> None:
        rec = self._recipes.get(recipe_id)
        if rec is None:
            return
        if succeeded:
            rec.success_count += 1
            rec.consecutive_failures = 0
            rec.updated_at = time.time()
        else:
            rec.consecutive_failures += 1
            if rec.consecutive_failures >= self.MAX_CONSECUTIVE_FAILURES:
                self._recipes.pop(recipe_id, None)
        await self._persist(db)

    def list_recipes(self) -> list[dict[str, Any]]:
        return [r.to_dict() for r in sorted(self._recipes.values(), key=lambda x: -x.updated_at)]


phone_recipes = PhoneRecipeStore()
