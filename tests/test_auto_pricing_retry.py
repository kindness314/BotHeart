import asyncio

import pytest

from botheart.config import settings
from botheart.guardrails import GuardrailService, auto_pricing


async def test_official_price_failure_retries_before_daily_refresh(tmp_path, monkeypatch):
    config = settings.model_copy(update={
        'llm_mock': False, 'llm_base_url': 'https://api.deepseek.com/v1',
        'llm_chat_model': 'deepseek-v4-flash', 'llm_think_model': 'deepseek-v4-flash',
        'llm_embed_model': '', 'vision_model': '', 'asr_enabled': False,
    })
    retried = asyncio.Event()
    attempts = 0

    async def fetch(provider, models, fx):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise OSError('fixture network interruption')
        retried.set()
        return [], []

    monkeypatch.setattr(auto_pricing, 'FAILED_REFRESH_RETRY_S', 0.05, raising=False)
    pricer = auto_pricing.AutoPricingService(
        GuardrailService(tmp_path), config, fetch=fetch, startup_delay_s=0, check_interval_s=0.01,
    )
    task = asyncio.create_task(pricer.run())
    try:
        await asyncio.wait_for(retried.wait(), timeout=0.75)
        assert attempts == 2
    finally:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
