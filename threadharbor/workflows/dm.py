"""Direct messages get one polite redirect to the help channel. No agent.

Operators (the approver plus release approvers — the maintainer, the co-maintainer) never reach
here: events.decide routes their DMs to a private engineering conversation so
they can commission builds by DM. Everyone else gets the redirect.
"""

from __future__ import annotations

from ..db import utcnow
from ..events import Inbound
from ..language import dm_redirect_message
from ..runtime import Runtime


async def handle_dm(rt: Runtime, inbound: Inbound) -> None:
    conn = rt.conn
    existing = conn.execute(
        "SELECT response_ts FROM dm_responses WHERE channel_id = ? AND message_ts = ?",
        (inbound.channel_id, inbound.ts),
    ).fetchone()
    if existing is not None:
        return
    text = dm_redirect_message(rt.cfg.help_channel_name)
    response_ts = await rt.slack.post_message(inbound.channel_id, text)
    conn.execute(
        """
        INSERT OR REPLACE INTO dm_responses (channel_id, message_ts, user_id, response_ts, created_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (inbound.channel_id, inbound.ts, inbound.user_id, response_ts, utcnow()),
    )
    conn.commit()
    rt.bus.publish("dm.redirected", channel_id=inbound.channel_id, user_id=inbound.user_id)
