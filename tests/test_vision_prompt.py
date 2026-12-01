from botheart.config import settings
from botheart.core.vision import describe_image


async def test_video_prompt_is_accepted_when_vision_is_disabled(monkeypatch):
    monkeypatch.setattr(settings, 'vision_model', '')
    assert await describe_image('file:///fixture/frames.jpg', prompt='按时间描述视频帧') == ''
