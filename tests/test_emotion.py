"""情感引擎测试：情绪随消息变化、时间衰减。"""
import time

from botheart.agent.emotion import EmotionEngine


async def test_positive_message_raises_valence():
    e = EmotionEngine()
    before = e.get_state().valence
    await e.observe("哈哈 今天太开心了 谢谢你", is_user=True)
    assert e.get_state().valence > before


async def test_negative_message_lowers_valence():
    e = EmotionEngine()
    await e.observe("哈哈 开心", is_user=True)
    v_high = e.get_state().valence
    await e.observe("我很难过，伤心死了", is_user=True)
    assert e.get_state().valence < v_high


async def test_user_sadness_empathy():
    """用户负面消息 → bot 情绪也略降（共情）。"""
    e = EmotionEngine()
    await e.observe("我失恋了，好难过", is_user=True)
    assert e.get_state().valence < 0.2  # 低于默认基线


async def test_arousal_bounds():
    e = EmotionEngine()
    for _ in range(10):
        await e.observe("哇！天哪！太激动了！！", is_user=True)
    assert e.get_state().arousal <= 1.0
    assert e.get_state().valence <= 1.0


async def test_decay_back_to_baseline():
    e = EmotionEngine()
    await e.observe("哈哈 开心 太棒了", is_user=True)
    await e.observe("嘿嘿 真高兴", is_user=True)
    v_excited = e.get_state().valence
    e.decay(time.time() + 6000)  # 100 分钟后
    assert e.get_state().valence < v_excited


def test_describe_text():
    e = EmotionEngine()
    assert "心情" in e.describe()


async def test_anger_dim_rises():
    e = EmotionEngine()
    await e.observe("我好生气，气死我了", is_user=True)
    s = e.get_state()
    assert s.anger > 0.25, f"愤怒维度应上升，got {s.anger}"


async def test_joy_dim_rises():
    e = EmotionEngine()
    await e.observe("哈哈 今天超开心", is_user=True)
    assert e.get_state().joy > 0.25


async def test_state_persists_across_sessions(db):
    """跨会话：情绪状态存入 kv，新引擎可恢复。"""
    e1 = EmotionEngine(db=db)
    await e1.observe("哈哈 太高兴了", is_user=True)
    joy = e1.get_state().joy
    assert joy > 0.2
    e2 = EmotionEngine(db=db)
    await e2.observe("嗯", is_user=True)  # 触发 load
    assert e2.get_state().joy > 0.2, "joy 应从持久化恢复而非默认 0.1"
