"""供应商报价与返回费用的来源、币种和阈值，不发送付费请求。"""
from decimal import Decimal

import pytest

from botheart.guardrails import GuardrailBlocked, GuardrailService
from botheart.config import settings


@pytest.mark.parametrize('source,billing,basis', [
    ('https://opencode.ai/zen/v1', 'balance', 'provider_reported'),
    ('https://opencode.ai/zen/go/v1', 'go', 'provider_allowance'),
    ('https://openrouter.ai/api/v1', '', 'provider_reported'),
])
async def test_verified_provider_cost_overrides_token_estimate(tmp_path, monkeypatch, source, billing, basis):
    monkeypatch.setattr(settings, 'llm_block_pro', False)
    guards = GuardrailService(tmp_path)
    guards.set_prices([{'provider': source, 'model': 'small', 'operation': 'chat', 'currency': 'USD',
        'cny_per_unit': '7', 'input_per_million': '0.01', 'output_per_million': '0.01'}])
    usage = {'prompt_tokens': 1, 'completion_tokens': 1, 'cost': '0.2'}
    if billing:
        usage['opencode'] = {'billing_source': billing, 'allowance': '0.2'}
        if billing == 'go':
            usage['cost'] = '0'
    with pytest.raises(GuardrailBlocked):
        async with guards.request(source, 'small') as call:
            call.record_usage(usage)
    incident = guards.snapshot()['incident']
    assert Decimal(incident['cost_cny']) == Decimal('1.4')
    assert incident['basis'] == basis


async def test_unverified_origin_cannot_claim_free_provider_cost(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'llm_block_pro', False)
    guards = GuardrailService(tmp_path)
    guards.set_prices([{'provider': 'https://opencode.ai.proxy.invalid/v1', 'model': 'small',
        'currency': 'CNY', 'per_request': '1.01'}])
    with pytest.raises(GuardrailBlocked):
        async with guards.request('https://opencode.ai.proxy.invalid/v1', 'small') as call:
            call.record_usage({'cost': '0', 'opencode': {'billing_source': 'go'}})
    assert guards.snapshot()['incident']['basis'] == 'calculated'


def test_parse_openrouter_catalog_exact_model_and_explicit_fx():
    from botheart.guardrails.pricing import catalog_prices
    data = {'data': [{'id': 'vendor/small', 'pricing': {'prompt': '0.000002',
        'completion': '0.000006', 'input_cache_read': '0.000001'}}]}
    rows, warnings = catalog_prices('https://openrouter.ai/api/v1', [('vendor/small','chat'),('missing','chat')], data, '7')
    assert len(rows) == 1
    assert rows[0]['input_per_million'] == '2.000000'
    assert rows[0]['cached_input_per_million'] == '1.000000'
    assert rows[0]['cny_per_unit'] == '7'
    assert rows[0]['source_url'] == 'https://openrouter.ai/api/v1/models'
    assert warnings and 'missing' in warnings[0]
    with pytest.raises(ValueError, match='汇率'):
        catalog_prices('https://openrouter.ai/api/v1', [('vendor/small','chat')], data, None)


def test_deepseek_prices_use_official_peak_upper_bound():
    from botheart.guardrails.pricing import catalog_prices
    html = '''<table><tr><th>模型</th><th>deepseek-flash</th><th>deepseek-v4-pro</th></tr>
<tr><td>百万tokens输入 （缓存命中）</td><td>空闲时段</td><td>0.02元</td><td>0.15元</td></tr>
<tr><td>高峰时段</td><td>0.04元</td><td>0.30元</td></tr>
<tr><td>百万tokens输入 （缓存未命中）</td><td>空闲时段</td><td>1元</td><td>4.5元</td></tr>
<tr><td>高峰时段</td><td>2元</td><td>9元</td></tr>
<tr><td>百万tokens输出</td><td>空闲时段</td><td>4元</td><td>13.5元</td></tr>
<tr><td>高峰时段</td><td>8元</td><td>27元</td></tr></table>'''
    rows, warnings = catalog_prices('https://api.deepseek.com/v1', [('deepseek-flash','chat')], html, None)
    assert rows[0]['input_per_million'] == '2'
    assert rows[0]['output_per_million'] == '8'
    assert rows[0]['cached_input_per_million'] == '0.04'
    assert rows[0]['price_kind'] == 'upper_bound'
    assert warnings


def test_unsupported_origin_and_non_token_pricing_are_not_guessed():
    from botheart.guardrails.pricing import catalog_prices
    with pytest.raises(ValueError, match='供应商'):
        catalog_prices('https://api.deepseek.com.proxy.invalid/v1', [], '', None)
    data = {'data': [{'id': 'm', 'pricing': {'prompt': '0.1', 'completion':'0.1', 'request':'2'}}]}
    rows, warnings = catalog_prices('https://openrouter.ai/api/v1', [('m','chat')], data, '7')
    assert rows == [] and warnings

@pytest.mark.parametrize('extra', ['web_search','input_cache_write_1h','audio','internal_reasoning','future_fee'])
def test_unhandled_additional_fee_cannot_import_token_only_price(extra):
    from botheart.guardrails.pricing import catalog_prices
    payload = {'data':[{'id':'m','pricing':{'prompt':'0.01','completion':'0.01',extra:'0.2'}}]}
    rows, warnings = catalog_prices('https://openrouter.ai/api/v1',[('m','chat')],payload,'7')
    assert rows == [] and warnings
