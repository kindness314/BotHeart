"""身份解析测试：跨平台绑定、自动建人、解绑。"""
from botheart.identity import IdentityResolver
from botheart.schemas.message import Platform


async def test_resolve_creates_and_reuses(db):
    r = IdentityResolver(db)
    p1 = await r.resolve(Platform.QQ, "10001", "小明")
    p2 = await r.resolve(Platform.QQ, "10001", "小明")
    assert p1.id == p2.id
    assert p1.name == "小明"
    assert len(await r.list_persons()) == 1


async def test_cross_platform_same_person(db):
    """多对话共通：QQ 与 Discord 绑定到同一 Person。"""
    r = IdentityResolver(db)
    p = await r.resolve(Platform.QQ, "10001", "小明")
    await r.bind(p.id, Platform.DISCORD, "xiaoming", "小明")
    p2 = await r.resolve(Platform.DISCORD, "xiaoming", "小明")
    assert p2.id == p.id
    assert len(p2.bindings) == 2


async def test_unbind(db):
    r = IdentityResolver(db)
    p = await r.resolve(Platform.QQ, "10001", "小明")
    await r.bind(p.id, Platform.DISCORD, "xm", "")
    await r.unbind(p.id, Platform.DISCORD, "xm")
    p2 = await r.get_person(p.id)
    assert all(b.platform != Platform.DISCORD for b in p2.bindings)


async def test_is_owner_default_false(db):
    r = IdentityResolver(db)
    await r.resolve(Platform.QQ, "10001", "小明")
    assert not await r.is_owner(Platform.QQ, "10001")
