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
# Minecraft server address for the status module.
MC_ADDRESS = os.environ.get("MC_ADDRESS", "localhost:25565").strip()
# Watch module: optional "Name=URL,Name=URL" HTTP check overrides.
# Default checks are built from the MC_ADDRESS host (dashboard, Jellyfin).
WATCH_URLS_RAW = os.environ.get("WATCH_URLS", "").strip()
# Minecraft backups folder INSIDE the container (docker-compose mounts
# the host folder read-only). Missing folder = freshness check skips.
WATCH_BACKUP_DIR = os.environ.get("WATCH_BACKUP_DIR", "/backups").strip()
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
    if AUDIT_CHANNEL_ID is None:
        log.warning("AUDIT channel not configured - alert only in log")
        return
    bot = _bot
    if bot is None:
        log.warning("AUDIT called before core.bind() - alert only in log")
        return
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
