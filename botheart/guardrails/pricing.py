"""仅从已核验官方端点读取报价；不把中转、套餐额度或未知价格视为免费。"""
from decimal import Decimal
from html.parser import HTMLParser
import re

import httpx

from .service import DEEPSEEK_SOURCE, OPENROUTER_SOURCE, _decimal, _provider

DEEPSEEK_BASES = {'https://api.deepseek.com', 'https://api.deepseek.com/v1'}
OPENCODE_BASES = {'https://opencode.ai/zen/v1', 'https://opencode.ai/zen/go/v1', 'https://opencode.ai/inference/openai/v1'}


class _Tables(HTMLParser):
    def __init__(self):
        super().__init__()
        self.rows = []
        self.row = None
        self.cell = None

    def handle_starttag(self, tag, attrs):
        if tag == 'tr': self.row = []
        if tag in ('td', 'th'): self.cell = []

    def handle_data(self, data):
        if self.cell is not None: self.cell.append(data)

    def handle_endtag(self, tag):
        if tag in ('td', 'th') and self.cell is not None:
            if self.row is not None: self.row.append(''.join(self.cell).strip())
            self.cell = None
        if tag == 'tr' and self.row is not None:
            self.rows.append(self.row)
            self.row = None


def catalog_prices(provider, models, payload, usd_cny):
    provider = _provider(provider)
    warnings = []
    rows = []
    if provider not in DEEPSEEK_BASES | {'https://openrouter.ai/api/v1'}:
        raise ValueError('该供应商尚无可核验的自动报价适配；请填写官方价格，订阅额度不能当作免费')
    fx = Decimal('1') if provider in DEEPSEEK_BASES else _decimal(usd_cny, 'USD人民币汇率')
    if fx <= 0: raise ValueError('人民币汇率必须为正数')
    rates = {}
    if provider in DEEPSEEK_BASES:
        parser = _Tables()
        parser.feed(payload)
        # 只采官方表的高峰行上界，明确显示估算，避免低估跨时段请求。
        category = None
        names = []
        for cells in parser.rows:
            joined = ''.join(cells)
            if 'deepseek-flash' in joined and 'deepseek-v4-pro' in joined:
                names = ['deepseek-flash', 'deepseek-v4-pro']
            elif 'deepseek-chat' in joined and 'deepseek-reasoner' in joined:
                names = ['deepseek-chat', 'deepseek-reasoner']
            if '缓存未命中' in joined: category = 'input_per_million'
            elif '缓存命中' in joined: category = 'cached_input_per_million'
            elif '百万tokens输出' in joined.replace(' ', ''): category = 'output_per_million'
            if category and '高峰时段' in joined and names:
                amounts = [re.fullmatch(r'\s*(\d+(?:\.\d+)?)\s*元\s*', c) for c in cells]
                values = [m.group(1) for m in amounts if m]
                if len(values) == 2:
                    for name, amount in zip(names, values): rates.setdefault(name, {})[category] = amount
        warnings.append('DeepSeek采用官方高峰价格上界计算，空闲时段可能低于估算；不是实际账单。')
    else:
        data_rows = payload.get('data') if isinstance(payload, dict) else None
        if not isinstance(data_rows, list):
            raise ValueError('OpenRouter 报价响应格式无效')
        for model in data_rows:
            if not isinstance(model, dict) or model.get('id') not in {name for name, _ in models}:
                continue
            p = model.get('pricing') or {}
            if not isinstance(p, dict) or p.get('prompt') is None or p.get('completion') is None:
                continue
            # 固定附加收费、缓存写入和分段价格未纳入当前计算模型，不能静默漏计；显式 null 可选字段视为 0（R7-11）。
            try:
                if p.get('overrides') or any(
                    _decimal(value, key)
                    for key, value in p.items()
                    if key not in {'prompt', 'completion', 'input_cache_read', 'overrides'} and value is not None
                ):
                    continue
                rates[model['id']] = {
                    target: str(_decimal(p['prompt'] if p.get(key) is None else p[key], key) * 1000000)
                    for target, key in [('input_per_million', 'prompt'), ('output_per_million', 'completion'), ('cached_input_per_million', 'input_cache_read')]
                }
            except ValueError:
                warnings.append(model['id'] + '：报价不是有限非负token单价，未导入')
    for model, operation in dict.fromkeys(models):
        canonical = model
        if provider in DEEPSEEK_BASES:
            if model in ('deepseek-v4-flash', 'deepseek-v4-flash-vision-exp', 'deepseek-chat') and 'deepseek-flash' in rates:
                canonical = 'deepseek-flash'
            elif model == 'deepseek-reasoner' and 'deepseek-reasoner' not in rates and 'deepseek-v4-pro' in rates:
                canonical = 'deepseek-v4-pro'
            elif model in ('deepseek-flash', 'deepseek-v4-flash') and 'deepseek-flash' not in rates and 'deepseek-chat' in rates:
                canonical = 'deepseek-chat'
        price = rates.get(canonical)
        if not price or len(price) != 3 or operation not in ('chat', 'vision'):
            warnings.append(f'{model}/{operation}：未找到能完整计算的官方报价，请人工核实')
            continue
        rows.append({'provider': provider, 'model': model, 'operation': operation,
            'currency': 'CNY' if provider in DEEPSEEK_BASES else 'USD', 'cny_per_unit': str(fx),
            **price, 'per_request': None,
            'source_url': DEEPSEEK_SOURCE if provider in DEEPSEEK_BASES else OPENROUTER_SOURCE,
            'price_kind': 'upper_bound' if provider in DEEPSEEK_BASES else 'catalog'})
    return rows, warnings


async def fetch_prices(provider, models, usd_cny):
    provider = _provider(provider)
    if provider in DEEPSEEK_BASES: url = DEEPSEEK_SOURCE
    elif provider == 'https://openrouter.ai/api/v1': url = OPENROUTER_SOURCE
    else: raise ValueError('该供应商暂无自动报价适配，请核对官方价格；不会套用其他供应商报价')
    # 免费管理读取，不带供应商密钥、不随每次推理重复抓取、不自动重试。
    async with httpx.AsyncClient(timeout=15, follow_redirects=True) as client:
        response = await client.get(url)
        response.raise_for_status()
    return catalog_prices(provider, models, response.text if provider in DEEPSEEK_BASES else response.json(), usd_cny)
