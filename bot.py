"""
House Bot - one private bot for the friend server.

Modules:
  - music:     YouTube/SoundCloud queue player (yt-dlp + ffmpeg)
  - admin:     natural-language moderation ("kick X", "give admin to Y")
               with a hard rule: destructive actions NEVER fire without
               the requester tapping Confirm first (approval-card model).
               Only whitelisted user IDs can use it at all.
  - watch:     potofgreed service health checks every 2 minutes -
               DOWN / back-up alerts in the log channel, plus !status.
  - starboard: 1 ⭐ on any human message reposts it to #starboard.
  - updates:   patch / version tracker for 17 feeds (games, NVIDIA
               drivers, devices, iOS, free games), posting to #game-updates every 3 hours,
               with per-feed health alerts in the audit channel.
  - media:     !request a show / season / episode (Sonarr) or a movie
               (Radarr). Whitelisted user IDs only.
  - assistant: plain English for all of the above (2026-12-07) -
               @-mention the bot or start with "vicbot"; it asks when
               unsure, never guesses and acts. Rules in cogs/nlu.py.

(cogs/soundboard.py still exists in the repo but is NOT loaded -
Victor killed !sfx on 2026-10-31 after seeing the native Discord
soundboard live: the bot layer added nothing.)

Config lives in .env (see .env.example). The token never goes in code.
"""

import logging
import sys

import discord
from discord.ext import commands

import core

# Belt and braces: if anything ever does `import bot` again, hand it
# THIS module instead of letting Python load a second copy.
if __name__ == "__main__":
    sys.modules.setdefault("bot", sys.modules[__name__])

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
log = logging.getLogger("housebot")

# Config + the audit helper live in core.py (2026-12-02). Cogs import
# them from core, NEVER from bot: this file runs as __main__, and a
# `from bot import ...` in a cog loads a second, never-logged-in copy
# of it - that silently killed every audit alert until Dec 2.
from core import (  # noqa: E402
    ADMIN_USER_IDS,
    AUDIT_CHANNEL_ID,
    PREFIX,
    TOKEN,
)

intents = discord.Intents.default()
intents.message_content = True  # privileged - enable in Dev Portal
intents.members = True          # privileged - enable in Dev Portal
intents.voice_states = True

bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)
# Hand core the LIVE bot before any cog loads, so core.audit() posts
# through the instance that actually logs in.
core.bind(bot)


@bot.event
async def on_ready():
    log.info("Logged in as %s (id %s)", bot.user, bot.user.id if bot.user else "?")
    log.info("discord.py version: %s", discord.__version__)
    log.info("Admin whitelist: %s", sorted(ADMIN_USER_IDS) or "EMPTY - admin module disabled")
    # Server split (2026-12-07): say where everything is aimed, so a
    # wrong or missing server id is visible at startup, not at the
    # first missing alert.
    for g in bot.guilds:
        roles = []
        if g.id == core.OPS_GUILD_ID:
            roles.append("ops alerts")
        if g.id == core.UPDATES_GUILD_ID:
            roles.append("game-updates + free-games")
        log.info("In server: %s (id %s)%s", g.name, g.id,
                 f" - {', '.join(roles)}" if roles else "")
    for name, gid in (("OPS_GUILD_ID", core.OPS_GUILD_ID),
                      ("UPDATES_GUILD_ID", core.UPDATES_GUILD_ID)):
        if gid is None:
            log.warning("%s is not set", name)
        elif bot.get_guild(gid) is None:
            log.warning("%s=%s - the bot is NOT in that server", name, gid)
    ops = core.ops_channel(bot)
    if ops is not None:
        log.info("Ops alerts -> #%s (id %s) in %s (id %s)",
                 ops.name, ops.id, ops.guild.name, ops.guild.id)
    elif AUDIT_CHANNEL_ID is None and core.OPS_GUILD_ID is None:
        log.warning("AUDIT_CHANNEL_ID is not set - watch/tracker alerts "
                    "will only appear in the container log")
    else:
        log.warning("Ops alert channel not found - alerts only in the log")


@bot.event
async def on_command_error(ctx: commands.Context, error: Exception):
    # A bare "!play" used to fail silently in the log. Answer in chat.
    if isinstance(error, commands.MissingRequiredArgument):
        await ctx.send(f"Missing something - usage: `{PREFIX}{ctx.command.name} "
                       f"{ctx.command.signature}`" if ctx.command else "Missing an argument.")
    elif isinstance(error, commands.CommandNotFound):
        # Not every !word is a command, so a far-off word stays quiet -
        # but a near miss ("!paly") used to fail silently too. Suggest
        # the command, never run it (2026-12-07: ask, don't guess).
        from cogs.nlu import suggest_command
        typed = (ctx.invoked_with or "").lower()
        names = [n for c in bot.commands for n in (c.name, *c.aliases)]
        guess = suggest_command(typed, names) if typed and typed != "do" else None
        if guess:
            await ctx.reply(f"Did you mean `{PREFIX}{guess}`? (Nothing was run.) "
                            "You can also just @-mention me and say what you want.")
    elif isinstance(error, commands.CommandOnCooldown):
        pass  # per-command error handlers report their own cooldowns
    else:
        log.error("command %s failed: %s", ctx.command, error)
        await ctx.send(f"That command hit an error: {error}")


@bot.command(name="help")
async def help_cmd(ctx: commands.Context):
    await ctx.send(
        "**House Bot**\n"
        f"`{PREFIX}play <song or URL>` add to the music queue - a panel with "
        "pause / skip / stop / queue buttons posts with each track\n"
        f"`{PREFIX}skip` / `{PREFIX}stop` / `{PREFIX}queue` / `{PREFIX}np` / `{PREFIX}leave`\n"
        f"`{PREFIX}panel` re-drop the music player panel at the bottom of the channel\n"
        f"`{PREFIX}updates` last known patch / version for every tracked game, NVIDIA drivers, device and iOS, plus free game drops from Epic, Steam and GOG (posts land in #game-updates)\n"
        "Star a message with ⭐ and it lands in #starboard\n"
        f"`{PREFIX}status` potofgreed service health (dashboard, Jellyfin)\n"
        "Or just talk to me: @-mention me (or start with `vicbot`) and say it "
        "normally - `@VicBot put on some drake`, `vicbot what's playing`, "
        "`@VicBot is everything up?`. If I'm not sure what you mean I ask first.\n"
        "Admins: same thing for moderation and requests, e.g. `@VicBot boot Marcus`, "
        "`@VicBot make a private channel called planning for me and @Marcus`, "
        "`@VicBot get me the second season of Severance` - "
        "anything destructive asks you to confirm first.\n"
        f"Admins: `{PREFIX}request <title>` gets a show or movie - add `season 2` "
        "or `S03E04` for part of a show."
    )


async def _load() -> None:
    # One bad cog used to kill startup outright, and restart:
    # unless-stopped crash-looped the whole bot with nothing outside
    # reporting it. Load each cog on its own so the rest still come
    # up; the failure is loud in the log instead of fatal.
    for ext in ("cogs.music", "cogs.admin", "cogs.watch",
                "cogs.starboard", "cogs.updates", "cogs.media",
                "cogs.assistant"):
        try:
            await bot.load_extension(ext)
        except Exception:
            log.exception("failed to load %s - continuing without it", ext)


if __name__ == "__main__":
    if not TOKEN:
        raise SystemExit("DISCORD_TOKEN is empty - copy .env.example to .env and fill it in.")
    import asyncio

    async def _main() -> None:
        # Load extensions and start the bot on ONE event loop. The old
        # shape (asyncio.run(_load()) followed by bot.run()) ran cog
        # setup on a throwaway loop that closed immediately, silently
        # killing anything a cog started while loading - that is what
        # strangled the updates tracker on 2026-10-31 (it logged
        # "loaded", then never polled, and its HTTP session was bound
        # to the dead loop).
        async with bot:
            await _load()
            await bot.start(TOKEN)

    asyncio.run(_main())
