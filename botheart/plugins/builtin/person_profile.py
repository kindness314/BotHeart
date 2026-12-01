"""心主动阅读、写下和修订对当前人物的认识。"""
from __future__ import annotations

import json

from botheart.plugins.base import BotPlugin, PluginContext

plugin = BotPlugin(name='person_profile', description='心自己写下的有来源、可修订的人物认识')

_ITEM = {'type':'object', 'additionalProperties':False,
         'properties':{'content':{'type':'string','minLength':1,'maxLength':2000},
                       'source_ids':{'type':'array','minItems':1,'maxItems':30,'items':{'type':'string'}}},
         'required':['content','source_ids']}


@plugin.tool(
    'person_profile',
    description=('管理你自己对当前人物的认识，严格限于当前人物和当前原始会话。get读取当前版本与历史；'
                 'write首次写下认识；revise携带最新revision提交完整下一版。'
                 'profile分facts事实、judgments你自己的暂时判断、relationship_notes关系笔记。'
                 '每项都必须引用self_memory可读取的message:id或experience:id，事实需要对方本人原话；'
                 '不能把自己的话当对方事实、不能跨群和私聊、不能清空来源。认识可纠正，不修改人格。'),
    parameters={'type':'object','additionalProperties':False,
                'properties':{'action':{'type':'string','enum':['get','write','revise']},
                              'revision':{'type':'integer','minimum':1},
                              'profile':{'type':'object','additionalProperties':False,
                                         'properties':{layer:{'type':'array','maxItems':20,'items':_ITEM}
                                                       for layer in ('facts','judgments','relationship_notes')},
                                         'required':['facts','judgments','relationship_notes']}},
                'required':['action']})
async def person_profile(ctx: PluginContext, action: str, profile: dict | None = None,
                         revision: int | None = None) -> str:
    orch = getattr(ctx, 'orchestrator', None)
    service = getattr(orch, 'person_profiles', None)
    identity = getattr(orch, 'identity', None)
    msg = getattr(ctx, 'msg', None)
    if service is None or identity is None or msg is None:
        return json.dumps({'ok':False,'error':'人物认识服务或当前消息身份不可用'},ensure_ascii=False)
    try:
        person = await identity.resolve(msg.platform, msg.sender_id, msg.sender_name)
        channel = msg.channel.key()
        if action == 'get':
            record = await service.get(person.id, channel)
        elif action == 'write':
            record = await service.write(person.id, channel, profile)
        elif action == 'revise':
            record = await service.revise(person.id, channel, profile, expected_revision=revision)
        else:
            raise ValueError('action 必须是 get、write 或 revise')
        return json.dumps({'ok':True,'record':record},ensure_ascii=False)
    except ValueError as exc:
        return json.dumps({'ok':False,'error':str(exc)},ensure_ascii=False)
    except Exception as exc:
        return json.dumps({'ok':False,'error':f'读取或保存人物认识失败：{type(exc).__name__}'},ensure_ascii=False)
