from botheart.core.db import DB, dumps_json
from botheart.memory.experience import redact_secrets
from botheart.schemas.message import ChatChannel, ChatMessage, Segment


async def record_feature_message(
    db: DB, channel: ChatChannel, text: str, segments: list[Segment], receipt: str, *, origin: str,
) -> bool:
    outgoing = ChatMessage(platform=channel.platform, channel=channel, sender_id='self',
                           sender_name='', raw_text=text, is_self=True)
    return bool(await db.execute_mod(
        "INSERT INTO messages(id, channel_key, role, content, sender_id, sender_name, segments_json,"
        " ts, platform_msg_id, plugin_derived, origin)"
        " SELECT ?,?,'assistant',?,?,?,?,?,?,1,? WHERE NOT EXISTS"
        " (SELECT 1 FROM messages WHERE channel_key=? AND role='assistant' AND platform_msg_id=? AND ?<>'')",
        (outgoing.id, channel.key(), redact_secrets(text), outgoing.sender_id, '',
         redact_secrets(dumps_json([segment.model_dump() for segment in segments])), outgoing.timestamp,
         receipt, origin, channel.key(), receipt, receipt),
    ))
