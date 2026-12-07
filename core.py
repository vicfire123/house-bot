"""Shared config + the audit-channel helper (2026-12-02).

WHY THIS FILE EXISTS: the container runs `python bot.py`, so bot.py is
the module `__main__`, never `bot`. Cogs used to do `from bot import
audit`, which made Python load bot.py a SECOND time under the name
`bot` - with its own `commands.Bot` that never logged in. Every alert
the cogs sent (watch DOWN/UP, 24h feed health, restore-test results,
admin audit trail, !request log) went to that dead copy, failed with
"AUDIT channel unreachable", and only ever reached the container log
(found by the Dec 1 audit; the Nov 29 restore-test PASS never posted).

Rule now: cogs import from `core`, NEVER from `bot`. core is only ever
imported (never run as a script), so there is exactly one copy of it,
and bot.py hands it the live bot with core.bind(bot) before any cog
loads. tests/test_core.py runs bot.py as __main__ - the way the
Dockerfile does - and fails if this ever regresses.
"""

from __future__ import annotations

import logging
import os

log = logging.getLogger("housebot")


def _id_set(raw: str) -> set[int]:
    out = set()
    for part in raw.replace(",", " ").split():
        try:
            out.add(int(part))
        except ValueError:
            pass
    return out


TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
PREFIX = os.environ.get("COMMAND_PREFIX", "!").strip() or "!"
# Only these Discord user IDs may use the admin module. Everyone else is
# ignored silently. Set in .env: ADMIN_USER_IDS=123,456
ADMIN_USER_IDS = _id_set(os.environ.get("ADMIN_USER_IDS", ""))
# Optional channel for the audit log (every proposal + outcome lands here).
AUDIT_CHANNEL_ID_RAW = os.environ.get("AUDIT_CHANNEL_ID", "").strip()
AUDIT_CHANNEL_ID = int(AUDIT_CHANNEL_ID_RAW) if AUDIT_CHANNEL_ID_RAW.isdigit() else None


def _id_or_none(name: str):
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else None


# Server split (2026-12-07, Victor's call). The bot lives in two servers:
#   - OPS_GUILD_ID: Victor's private server. EVERY operational
#     notification (service health, restore tests, feed health, admin
#     proposals/outcomes, !request log) goes to #OPS_CHANNEL_NAME there
#     and NEVER to any other server.
#   - UPDATES_GUILD_ID: the friend server (YJN). The only server the
#     game-updates and free-games posters may post to (or create
#     #game-updates in) - the private server must never double-post.
# Music, starboard, admin, !request and basic commands act wherever the
# command was typed, in both servers.
# With OPS_GUILD_ID set, AUDIT_CHANNEL_ID only counts if it sits inside
# that server; otherwise the channel is found by name inside it.
OPS_GUILD_ID = _id_or_none("OPS_GUILD_ID")
OPS_CHANNEL_NAME = os.environ.get("OPS_CHANNEL_NAME", "").strip() or "vicbot-logs"
UPDATES_GUILD_ID = _id_or_none("UPDATES_GUILD_ID")
# Host used to build default watch HTTP checks (dashboard, Jellyfin) when WATCH_URLS is unset.
WATCH_HOST = os.environ.get("WATCH_HOST", "localhost").strip() or "localhost"
# Watch module: optional "Name=URL,Name=URL" HTTP check overrides.
# Default checks are built from WATCH_HOST (dashboard, Jellyfin).
WATCH_URLS_RAW = os.environ.get("WATCH_URLS", "").strip()
# Restore-test results log INSIDE the container (docker-compose mounts
# the host file read-only). The watch module announces each new result.
WATCH_RESTORE_RESULTS = os.environ.get("WATCH_RESTORE_RESULTS", "/restore-results.log").strip()

# The ONE live bot. Set by bot.py before cogs load.
_bot = None


def bind(bot) -> None:
    """Hand core the live, logging-in bot. bot.py calls this once.

    First bind wins: a stray second copy of bot.py must never swap the
    live bot out for its own dead one."""
    global _bot
    if _bot is not None and _bot is not bot:
        log.error("core.bind() called again with a different bot - "
                  "keeping the first (live) one")
        return
    _bot = bot


def bound_bot():
    return _bot


async def audit(guild, text: str) -> None:
    """Write one line to the audit channel (if configured) and the log.

    Alerts must never vanish silently: a missing channel id, an unbound
    bot, or a failed send is a warning in the log, so a dead audit
    channel is visible instead of swallowing the alarm it was meant to
    carry."""
    log.info("AUDIT: %s", text)
    if AUDIT_CHANNEL_ID is None and OPS_GUILD_ID is None:
        log.warning("AUDIT channel not configured - alert only in log")
        return
    bot = _bot
    if bot is None:
        log.warning("AUDIT called before core.bind() - alert only in log")
        return
    if OPS_GUILD_ID is not None:
        channel = ops_channel(bot)
        if channel is None:
            log.warning("AUDIT: no #%s in ops server %s - alert only in log",
                        OPS_CHANNEL_NAME, OPS_GUILD_ID)
            return
    else:
        channel = bot.get_channel(AUDIT_CHANNEL_ID)
        if channel is None:
            try:
                channel = await bot.fetch_channel(AUDIT_CHANNEL_ID)
            except Exception:
                log.warning("AUDIT channel %s unreachable - alert only in log",
                            AUDIT_CHANNEL_ID, exc_info=True)
                return
    try:
        await channel.send(text[:1900])
    except Exception:
        log.warning("AUDIT send failed - alert only in log", exc_info=True)


def ops_channel(bot=None):
    """The ops/audit channel, resolved INSIDE the ops server only.

    AUDIT_CHANNEL_ID wins if it belongs to the ops server; otherwise the
    first text channel named OPS_CHANNEL_NAME there. Never looks at any
    other server, so a same-named channel elsewhere can't catch alerts.
    Without OPS_GUILD_ID this is the legacy lookup by AUDIT_CHANNEL_ID.
    """
    bot = bot or _bot
    if bot is None:
        return None
    if OPS_GUILD_ID is None:
        return bot.get_channel(AUDIT_CHANNEL_ID) if AUDIT_CHANNEL_ID else None
    guild = bot.get_guild(OPS_GUILD_ID)
    if guild is None:
        return None
    if AUDIT_CHANNEL_ID is not None:
        pinned = guild.get_channel(AUDIT_CHANNEL_ID)
        if pinned is not None:
            return pinned
    for ch in guild.text_channels:
        if ch.name == OPS_CHANNEL_NAME:
            return ch
    return None


def is_ops_channel(channel_id) -> bool:
    """True for the live audit channel (and the pinned AUDIT_CHANNEL_ID),
    which the admin module refuses to delete / rename / re-permission."""
    if channel_id is None:
        return False
    if AUDIT_CHANNEL_ID is not None and channel_id == AUDIT_CHANNEL_ID:
        return True
    ch = ops_channel()
    return ch is not None and ch.id == channel_id


def updates_guilds(bot) -> list:
    """Servers the game-updates / free-games posters may use.

    UPDATES_GUILD_ID set: that server only (empty if the bot is not in
    it - the poster then skips the run rather than post elsewhere).
    Unset: every server except the ops server."""
    if UPDATES_GUILD_ID is not None:
        guild = bot.get_guild(UPDATES_GUILD_ID)
        return [guild] if guild is not None else []
    return [g for g in bot.guilds if g.id != OPS_GUILD_ID]
