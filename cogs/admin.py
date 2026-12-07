"""Admin module: plain-English moderation + channel management,
behind an approval gate.

Safety model (deliberate, mirrors an approval-card workflow):
  1. Only user IDs in ADMIN_USER_IDS can talk to this module at all.
     Everyone else is ignored - silently, no error, no hints.
  2. Nothing destructive ever executes on the message alone. The bot
     replies with exactly what it understood and Confirm / Cancel
     buttons. Only the person who asked can confirm, and the offer
     expires in 60 seconds. Channel creates, deletes and permission
     changes go through the same card - server structure is not
     exempt.
  3. Hard refusals, no confirm can override them:
     - the server owner can never be a target
     - the bot can never target itself
     - a whitelisted admin can only be targeted by the server owner
     - roles at/above the bot's own top role can't be touched
       (Discord enforces this too; we check first and say so plainly)
     - the audit channel can't be deleted, renamed or re-permissioned
       (it is the paper trail - it protects itself)
  4. Every proposal, confirmation, cancellation and outcome is written
     to the audit channel + log.

Trigger: mention the bot ("@HouseBot kick Marcus"), start a message
with "!do " or "vicbot", or answer one of its questions - the listener
is cogs/assistant.py (2026-12-07), which also handles music / media /
status in plain English. Parsing is rule-based on purpose: predictable
beats clever when the output can ban somebody or delete a channel.
Plain-English layer (2026-12-07, Victor's ask): typos in command words
are corrected first (cogs/nlu.py, shown on the card as "(read kcik as
kick)"), everyday phrasings are mapped to the parser's words, and when
the action is clear but a detail is not (who, which channel, what
name) the bot ASKS - buttons or a reply - instead of guessing.
"""

import difflib
import logging
import re
from dataclasses import dataclass
from dataclasses import field as dc_field
from datetime import timedelta
from typing import Awaitable, Callable, Optional

import discord
from discord.ext import commands

from cogs import nlu

log = logging.getLogger("housebot.admin")

CONFIRM_TIMEOUT = 60  # seconds


@dataclass
class Action:
    """One parsed, not-yet-approved action."""
    description: str                      # plain English, shown on the card
    run: Callable[[], Awaitable[str]]     # does it, returns a result line
    destructive: bool = True
    kind: str = "member"                  # "member" or "channel"
    channel_id: Optional[int] = None      # target channel, for guard checks


# ---------------- lookups ----------------

def _find_member(guild: discord.Guild, text: str,
                 mentions: list[discord.Member]) -> Optional[discord.Member]:
    for m in mentions:
        return m
    low = text.lower()
    best = None
    for member in guild.members:
        for name in {member.display_name.lower(), member.name.lower()}:
            if name and name in low and len(name) >= 3:
                if best is None or len(name) > len(best[0]):
                    best = (name, member)
    return best[1] if best else None


def _find_role(guild: discord.Guild, text: str) -> Optional[discord.Role]:
    low = text.lower()
    roles = [r for r in guild.roles if r.name != "@everyone"]
    matched = [r for r in roles if r.name.lower() in low]
    if matched:
        return max(matched, key=lambda r: len(r.name))
    if "admin" in low:
        adminish = [r for r in roles if "admin" in r.name.lower()]
        if adminish:
            return max(adminish, key=lambda r: r.position)
    return None


def _find_voice_channel(guild: discord.Guild, text: str) -> Optional[discord.VoiceChannel]:
    low = text.lower()
    for ch in guild.voice_channels:
        if ch.name.lower() in low:
            return ch
    return None


def _find_channel(guild: discord.Guild, message: discord.Message):
    """A text/voice channel: explicit #mention first, else name match."""
    for ch in message.channel_mentions:
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)):
            return ch
    low = message.content.lower()
    best = None
    for ch in guild.channels:
        if isinstance(ch, (discord.TextChannel, discord.VoiceChannel)):
            name = ch.name.lower()
            if name and name in low and (best is None or len(name) > len(best.name)):
                best = ch
    return best


def _find_category(guild: discord.Guild, text: str) -> Optional[discord.CategoryChannel]:
    low = text.lower()
    for cat in guild.categories:
        if cat.name.lower() in low:
            return cat
    return None


def _slug(name: str) -> str:
    """Discord text-channel names: lowercase, hyphens, no symbols."""
    s = re.sub(r"[^a-z0-9\- ]", "", name.lower()).strip()
    return (re.sub(r"\s+", "-", s) or "channel")[:100]


def _extract_named(text: str) -> Optional[str]:
    """Pull X out of '... called X', '... named X', optionally quoted."""
    m = re.search(r"(?:called|named)\s+[\"']?(.+?)[\"']?"
                  r"(?:\s+in\s+the\s+|\s+in\s+|\s+under\s+|\s+for\s+|$)",
                  text, re.IGNORECASE)
    return m.group(1).strip() if m else None


def _parse_duration(text: str) -> timedelta:
    m = re.search(r"(\d+)\s*(d|day|days|h|hr|hrs|hour|hours|m|min|mins|minute|minutes)\b",
                  text.lower())
    if not m:
        return timedelta(minutes=10)
    n, unit = int(m.group(1)), m.group(2)
    if unit.startswith("d"):
        return timedelta(days=min(n, 28))
    if unit.startswith("h"):
        return timedelta(hours=n)
    return timedelta(minutes=n)


def _access_overwrite(channel, allow: bool) -> dict:
    """Permission kwargs for set_permissions, shaped by channel type."""
    if isinstance(channel, discord.VoiceChannel):
        return {"view_channel": allow, "connect": allow}
    return {"view_channel": allow, "send_messages": allow}


# ---------------- confirmation card ----------------

class ConfirmView(discord.ui.View):
    """The approval card. Only the requester can press, once."""

    def __init__(self, requester_id: int, action: Action,
                 on_outcome: Callable[[str], Awaitable[None]]):
        super().__init__(timeout=CONFIRM_TIMEOUT)
        self.requester_id = requester_id
        self.action = action
        self.on_outcome = on_outcome
        self.decided = False

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the person who asked can confirm this.", ephemeral=True)
            return False
        return True

    async def _finish(self, interaction: discord.Interaction, text: str):
        for child in self.children:
            child.disabled = True
        await interaction.response.edit_message(content=text, view=self)
        self.stop()

    @discord.ui.button(label="Confirm", style=discord.ButtonStyle.danger)
    async def confirm(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        if self.decided:
            return
        self.decided = True
        try:
            result = await self.action.run()
            await self._finish(interaction, f"Done. {result}")
            await self.on_outcome(f"CONFIRMED + DONE: {self.action.description} -> {result}")
        except discord.Forbidden:
            await self._finish(
                interaction,
                "Discord refused that - my role probably sits below the target's top role, "
                "or I'm missing a permission (channel work needs Manage Channels). "
                "Fix the role and ask again.")
            await self.on_outcome(f"FAILED (forbidden): {self.action.description}")
        except Exception as e:
            await self._finish(interaction, f"That failed: {e}")
            await self.on_outcome(f"FAILED: {self.action.description} -> {e}")

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel(self, interaction: discord.Interaction, _btn: discord.ui.Button):
        if self.decided:
            return
        self.decided = True
        await self._finish(interaction, f"Cancelled: {self.action.description}")
        await self.on_outcome(f"CANCELLED: {self.action.description}")

    async def on_timeout(self):
        if not self.decided:
            await self.on_outcome(f"EXPIRED (no confirmation): {self.action.description}")


class Admin(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        from core import ADMIN_USER_IDS, AUDIT_CHANNEL_ID, audit  # never from bot (see core.py)
        self.admin_ids = ADMIN_USER_IDS
        self.audit_channel_id = AUDIT_CHANNEL_ID
        self.audit = audit

    # ---------------- channel actions ----------------

    def parse_channel(self, message: discord.Message) -> Optional[Action]:
        guild = message.guild
        text = message.content
        low = text.lower()
        everyone = guild.default_role
        reason = f"Requested by {message.author}"

        # ---- create a category ----
        if re.search(r"\b(create|make|add)\b", low) and "categor" in low:
            name = _extract_named(text)
            if name:
                async def run(name=name):
                    cat = await guild.create_category(name, reason=reason)
                    return f"Created category **{cat.name}**."
                return Action(f"Create category **{name}**", run, kind="channel")
            return None

        # ---- create a channel ----
        if re.search(r"\b(create|make|add)\b", low) and "channel" in low:
            name = _extract_named(text)
            if not name:
                return None
            is_voice = "voice" in low or re.search(r"\bvc\b", low)
            category = _find_category(guild, text)
            private = "private" in low or "admin" in low
            guests = [m for m in message.mentions if m.id != self.bot.user.id]
            admin_role = None
            if "admin" in low:
                admin_role = _find_role(guild, text)

            async def run(name=name, is_voice=is_voice, category=category,
                          private=private, guests=guests, admin_role=admin_role):
                overwrites = None
                notes = ""
                if private:
                    overwrites = {
                        everyone: discord.PermissionOverwrite(view_channel=False),
                        guild.me: discord.PermissionOverwrite(view_channel=True),
                        message.author: discord.PermissionOverwrite(view_channel=True),
                    }
                    for g in guests:
                        overwrites[g] = discord.PermissionOverwrite(view_channel=True)
                    if admin_role is not None:
                        overwrites[admin_role] = discord.PermissionOverwrite(view_channel=True)
                    notes = " (private: hidden from @everyone)"
                # discord.py 2.7 uses a MISSING sentinel for these
                # parameters - passing overwrites=None explicitly is an
                # error ("expects a dict"), so only pass what's set.
                kwargs = {"reason": reason}
                if category is not None:
                    kwargs["category"] = category
                if overwrites is not None:
                    kwargs["overwrites"] = overwrites
                if is_voice:
                    ch = await guild.create_voice_channel(name, **kwargs)
                    return f"Created voice channel **{ch.name}**{notes}."
                ch = await guild.create_text_channel(_slug(name), **kwargs)
                return f"Created #{ch.name}{notes}."
            kind_word = "voice channel" if is_voice else "text channel"
            desc = f"Create {kind_word} **{name}**"
            if category:
                desc += f" in category **{category.name}**"
            if private:
                desc += " - PRIVATE (hidden from @everyone"
                if guests:
                    desc += ", visible to " + ", ".join(g.display_name for g in guests)
                desc += ")"
            return Action(desc, run, kind="channel")

        ch = _find_channel(guild, message)
        if ch is None:
            return None

        member = _find_member(guild, text,
                              [m for m in message.mentions if m.id != self.bot.user.id])
        role = _find_role(guild, text)

        # ---- grant access to a channel ----
        if re.search(r"\b(give|grant|add|let)\b", low) and re.search(r"\b(access|into|in|to)\b", low):
            who = member or role
            if who is not None:
                async def run(ch=ch, who=who):
                    await ch.set_permissions(who, reason=reason, **_access_overwrite(ch, True))
                    return f"{who.display_name if isinstance(who, discord.Member) else who.name} can now see #{ch.name}."
                label = who.display_name if isinstance(who, discord.Member) else who.name
                return Action(f"Give **{label}** access to **#{ch.name}**", run,
                              kind="channel", channel_id=ch.id)

        # ---- revoke access (before delete: "remove Marcus from #x" is this) ----
        if re.search(r"\b(remove|revoke|kick|take)\b", low) and re.search(r"\bfrom\b", low):
            who = member or role
            if who is not None:
                async def run(ch=ch, who=who):
                    await ch.set_permissions(who, reason=reason, **_access_overwrite(ch, False))
                    return f"{who.display_name if isinstance(who, discord.Member) else who.name} can no longer see #{ch.name}."
                label = who.display_name if isinstance(who, discord.Member) else who.name
                return Action(f"Remove **{label}**'s access to **#{ch.name}**", run,
                              kind="channel", channel_id=ch.id)

        # ---- lock / read-only (everyone can look, nobody can post) ----
        if re.search(r"\block\b", low) or "read-only" in low or "read only" in low \
                or "announcement" in low:
            async def run(ch=ch):
                if isinstance(ch, discord.VoiceChannel):
                    await ch.set_permissions(everyone, connect=False, reason=reason)
                    return f"#{ch.name} locked - @everyone can't connect."
                await ch.set_permissions(everyone, send_messages=False, reason=reason)
                return f"#{ch.name} is now read-only for @everyone."
            return Action(f"Lock **#{ch.name}** (@everyone can't post/connect)", run,
                          kind="channel", channel_id=ch.id)

        # ---- unlock ----
        if re.search(r"\bunlock\b", low):
            async def run(ch=ch):
                if isinstance(ch, discord.VoiceChannel):
                    await ch.set_permissions(everyone, connect=None, reason=reason)
                else:
                    await ch.set_permissions(everyone, send_messages=None, reason=reason)
                return f"#{ch.name} unlocked."
            return Action(f"Unlock **#{ch.name}**", run, kind="channel", channel_id=ch.id)

        # ---- make private / make public ----
        if "private" in low or re.search(r"\bhide\b", low):
            async def run(ch=ch):
                await ch.set_permissions(everyone, view_channel=False, reason=reason)
                return f"#{ch.name} is now private - hidden from @everyone."
            return Action(f"Make **#{ch.name}** private (hidden from @everyone)", run,
                          kind="channel", channel_id=ch.id)
        if "public" in low:
            async def run(ch=ch):
                await ch.set_permissions(everyone, view_channel=None, reason=reason)
                return f"#{ch.name} is public again (inherits category visibility)."
            return Action(f"Make **#{ch.name}** public", run, kind="channel", channel_id=ch.id)

        # ---- rename ----
        if re.search(r"\brename\b", low):
            m = re.search(r"\brename\b.*?\bto\s+[\"']?([^\"']+?)[\"']?\s*$", text, re.IGNORECASE)
            if m:
                new_name = m.group(1).strip()
                display = new_name if isinstance(ch, discord.VoiceChannel) else _slug(new_name)

                async def run(ch=ch, display=display):
                    await ch.edit(name=display, reason=reason)
                    return f"Channel renamed to #{display}."
                return Action(f"Rename **#{ch.name}** to **#{display}**", run,
                              kind="channel", channel_id=ch.id)

        # ---- topic ----
        if "topic" in low and isinstance(ch, discord.TextChannel):
            m = re.search(r"\btopic\b.*?\bto\s+[\"']?(.+?)[\"']?\s*$", text, re.IGNORECASE)
            if m:
                topic = m.group(1).strip()

                async def run(ch=ch, topic=topic):
                    await ch.edit(topic=topic, reason=reason)
                    return f"#{ch.name} topic set."
                return Action(f"Set **#{ch.name}** topic to \"{topic[:80]}\"", run,
                              kind="channel", channel_id=ch.id)

        # ---- slowmode ----
        if "slowmode" in low and isinstance(ch, discord.TextChannel):
            m = re.search(r"(\d+)", text)
            secs = min(int(m.group(1)), 21600) if m else 0

            async def run(ch=ch, secs=secs):
                await ch.edit(slowmode_delay=secs, reason=reason)
                return f"#{ch.name} slowmode set to {secs}s."
            return Action(f"Set **#{ch.name}** slowmode to **{secs}s**", run,
                          kind="channel", channel_id=ch.id)

        # ---- delete channel (after revoke: its phrasing overlaps) ----
        if re.search(r"\b(delete|remove|nuke)\b", low):
            async def run(ch=ch):
                name = ch.name
                await ch.delete(reason=reason)
                return f"#{name} deleted, along with its message history."
            return Action(
                f"**DELETE channel #{ch.name}** - its entire message history goes with it",
                run, kind="channel", channel_id=ch.id)

        return None

    # ---------------- member actions ----------------

    def parse(self, message: discord.Message) -> Optional[Action]:
        # Channel work first: its phrasings ("remove X from #chan",
        # "give X access") would otherwise trip the member patterns.
        channel_action = self.parse_channel(message)
        if channel_action is not None:
            return channel_action

        guild = message.guild
        text = message.content
        low = text.lower()
        mentions = [m for m in message.mentions if m.id != self.bot.user.id]
        member = _find_member(guild, text, mentions)

        # --- voice disconnect (before server kick: "kick from voice") ---
        if re.search(r"\b(disconnect|dc)\b", low) or ("kick" in low and ("voice" in low or " vc" in low or " call" in low)):
            if member is None:
                return None
            m = member

            async def run(m=m):
                if m.voice is None or m.voice.channel is None:
                    return f"{m.display_name} isn't in a voice channel."
                await m.move_to(None, reason=f"Requested by {message.author}")
                return f"{m.display_name} disconnected from voice."
            return Action(f"Disconnect **{m.display_name}** from voice", run)

        # --- move to a voice channel ---
        if "move" in low:
            ch = _find_voice_channel(guild, text)
            if member and ch:
                m = member

                async def run(m=m, ch=ch):
                    await m.move_to(ch, reason=f"Requested by {message.author}")
                    return f"{m.display_name} moved to {ch.name}."
                return Action(f"Move **{m.display_name}** to **{ch.name}**", run)

        # --- ban ---
        if re.search(r"\bban\b", low):
            if member is None:
                return None
            m = member

            async def run(m=m):
                await m.ban(reason=f"Requested by {message.author}", delete_message_seconds=0)
                return f"{m.display_name} banned."
            return Action(f"**BAN {m.display_name}** from the server", run)

        # --- kick ---
        if re.search(r"\bkick\b", low):
            if member is None:
                return None
            m = member

            async def run(m=m):
                await m.kick(reason=f"Requested by {message.author}")
                return f"{m.display_name} kicked (can rejoin with an invite)."
            return Action(f"**KICK {m.display_name}** from the server", run)

        # --- remove timeout / unmute (before timeout) ---
        if re.search(r"\b(untimeout|unmute|remove (the )?timeout|lift (the )?timeout)\b", low):
            if member is None:
                return None
            m = member

            async def run(m=m):
                await m.timeout(None, reason=f"Requested by {message.author}")
                return f"Timeout lifted for {m.display_name}."
            return Action(f"Lift the timeout on **{m.display_name}**", run)

        # --- timeout / mute ---
        if re.search(r"\b(timeout|mute)\b", low):
            if member is None:
                return None
            m = member
            dur = _parse_duration(text)

            async def run(m=m, dur=dur):
                await m.timeout(dur, reason=f"Requested by {message.author}")
                return f"{m.display_name} timed out for {dur}."
            return Action(f"Timeout **{m.display_name}** for {dur}", run)

        # --- remove a role (before give: "remove" is unambiguous) ---
        if re.search(r"\b(remove|take|strip|revoke)\b.*\b(role|rights|admin)\b", low) or "demote" in low:
            role = _find_role(guild, text)
            if member and role:
                m, r = member, role

                async def run(m=m, r=r):
                    await m.remove_roles(r, reason=f"Requested by {message.author}")
                    return f"Removed {r.name} from {m.display_name}."
                return Action(f"Remove role **{r.name}** from **{m.display_name}**", run)

        # --- give a role / make admin / promote ---
        if re.search(r"\b(give|grant|add|make|promote|assign)\b", low):
            role = _find_role(guild, text)
            if member and role:
                m, r = member, role

                async def run(m=m, r=r):
                    await m.add_roles(r, reason=f"Requested by {message.author}")
                    return f"{m.display_name} now has {r.name}."
                return Action(f"Give role **{r.name}** to **{m.display_name}**", run)

        # --- purge messages in this channel ---
        if re.search(r"\b(purge|clear|delete)\b", low) and re.search(r"\b(message|messages|chat|last)\b", low):
            n = re.search(r"(\d+)", text)
            count = min(int(n.group(1)), 200) if n else 10
            channel = message.channel

            async def run(channel=channel, count=count):
                deleted = await channel.purge(limit=count)
                return f"Deleted {len(deleted)} messages in #{channel.name}."
            return Action(f"Delete the last **{count} messages** in #{channel.name}", run)

        return None

    # ---------------- guards ----------------

    def guard(self, message: discord.Message, action: Action) -> Optional[str]:
        """Returns a refusal line, or None if the proposal may proceed."""
        # Channel actions: the audit channel protects itself; the rest
        # is bounded by the bot's role permissions, same as members.
        if action.kind == "channel":
            from core import is_ops_channel  # never from bot (see core.py)
            if is_ops_channel(action.channel_id):
                return ("Refused: that's the audit log channel. It doesn't get "
                        "deleted, renamed or re-permissioned - it's the paper trail.")
            return None

        guild = message.guild
        target_names = [m for m in message.mentions if m.id != self.bot.user.id]
        member = _find_member(guild, message.content, target_names)

        if member is not None:
            if member.id == guild.owner_id:
                return "Refused: that's the server owner. I never act on the owner."
            if member.id == self.bot.user.id:
                return "Refused: I won't act on myself."
            if member.id in self.admin_ids and message.author.id != guild.owner_id:
                return ("Refused: that person is a whitelisted admin. "
                        "Only the server owner can aim an action at another admin.")
            bot_member = guild.get_member(self.bot.user.id)
            if bot_member and member.top_role >= bot_member.top_role and member.id != message.author.id:
                return (f"Refused: {member.display_name}'s top role is at or above mine, "
                        "so Discord would block it anyway. Drag my role higher first.")
        return None

    # ---------------- plain English (2026-12-07) ----------------
    # The listener moved to cogs/assistant.py, which reads every
    # plain-English message once (typos, synonyms, music / media /
    # admin) and hands admin requests here. The parser above is
    # unchanged; these helpers only add what happens when it comes
    # back empty: repair a missing "called", or ASK for the detail.

    def repair(self, message) -> Optional["CorrectedMessage"]:
        """A create-channel request with the name given without
        "called" ("make a clips channel"): the same text with "called
        <name>" added, for the parser to read. None if unsure. The name
        is on the Confirm card, so it is never acted on unseen."""
        text = message.content
        if _extract_named(text):
            return None
        name = nlu.guess_channel_name(text)
        if not name:
            return None
        return CorrectedMessage(message, f"{text} called {name}")

    def clarify(self, message) -> Optional["Question"]:
        """The parser understood the action but not a detail: the
        question to ask instead of acting. None = not even the action."""
        guild = message.guild
        text = message.content
        found = nlu.admin_verb(text)
        if found is None:
            return None
        kind, verb = found
        bot_id = self.bot.user.id
        if kind == "unsupported":
            return Question(f"I can't {nlu.UNSUPPORTED[verb]} yet - nothing was done.")

        if kind == "create":
            what = "category" if "categor" in text.lower() else "channel"
            return Question(
                f"What should I call the new {what}? Reply with the name.",
                on_reply=lambda ans_msg, ans: CorrectedMessage(
                    message, f"{text} called {ans}"))

        if verb == "purge":
            return Question(
                "How many messages should I delete here? Reply with a number.",
                on_reply=lambda ans_msg, ans: CorrectedMessage(
                    message, f"purge the last {ans} messages"))

        low = text.lower()
        mentions = [m for m in message.mentions if m.id != bot_id]
        if kind == "channel" or (verb in ("give", "remove") and "access" in low):
            ch = _find_channel(guild, message)
            if ch is None:
                verb_text = nlu.CHANNEL_VERBS.get(verb, "use")
                if "access" in low:
                    verb_text = "change access to"
                picks = _close_channels(guild, text)
                return Question(
                    f"Which channel should I {verb_text}? "
                    + ("Did you mean one of these? Or reply with a #channel."
                       if picks else "Reply with a #channel."),
                    options=[(f"#{c.name}", CorrectedMessage(message, text, channel_mentions=[c]))
                             for c in picks],
                    on_reply=lambda ans_msg, ans: CorrectedMessage(
                        message, f"{text} {ans}",
                        channel_mentions=list(ans_msg.channel_mentions) or None))
            if verb == "rename":
                return Question(f"Rename #{ch.name} to what? Reply with the new name.",
                                on_reply=lambda ans_msg, ans: CorrectedMessage(
                                    message, f"{text} to {ans}"))
            if verb == "topic":
                return Question(f"What should #{ch.name}'s topic be? Reply with it.",
                                on_reply=lambda ans_msg, ans: CorrectedMessage(
                                    message, f"{text} to {ans}"))
            if "access" not in low:
                return None
            # access to a known channel, but for whom - fall through

        member = _find_member(guild, text, mentions)
        verb_text = nlu.MEMBER_VERBS.get(verb, {"give": "give that to",
                                                "remove": "take that from"}.get(verb, verb))
        if member is None:
            picks = _close_members(guild, text, bot_id)
            return Question(
                f"Who should I {verb_text}? "
                + ("Did you mean one of these? Or reply with an @-mention."
                   if picks else "Reply with an @-mention."),
                options=[(m.display_name, CorrectedMessage(message, text, mentions=[m]))
                         for m in picks],
                on_reply=lambda ans_msg, ans: CorrectedMessage(
                    message, f"{text} {ans}",
                    mentions=[m for m in ans_msg.mentions if m.id != bot_id] or None))

        if verb == "move" and _find_voice_channel(guild, text) is None:
            voices = list(guild.voice_channels)[:5]
            return Question(
                f"Move {member.display_name} to which voice channel?",
                options=[(vc.name, CorrectedMessage(message, f"{text} to {vc.name}"))
                         for vc in voices],
                on_reply=lambda ans_msg, ans: CorrectedMessage(message, f"{text} to {ans}"))

        if verb in ("give", "remove", "promote", "demote") and "access" not in low \
                and _find_role(guild, text) is None:
            roles = _close_roles(guild, text, self.bot.user.id)
            word = "give" if verb in ("give", "promote") else "take from"
            return Question(
                f"Which role should I {word} {member.display_name}?",
                options=[(r.name, CorrectedMessage(message, f"{text} role {r.name}"))
                         for r in roles],
                on_reply=lambda ans_msg, ans: CorrectedMessage(message, f"{text} role {ans}"))
        return None

    def understood(self, message, reading) -> str:
        """The reply when nothing could be acted on or asked about: say
        what WAS understood, then ask what was meant (2026-12-07 - the
        old reply was a generic "Didn't catch that")."""
        guild = message.guild
        text = message.content
        bits = []
        member = _find_member(guild, text,
                              [m for m in message.mentions if m.id != self.bot.user.id])
        if member is not None:
            bits.append(f"person **{member.display_name}**")
        ch = _find_channel(guild, message)
        if ch is not None:
            bits.append(f"channel **#{ch.name}**")
        role = _find_role(guild, text)
        if role is not None:
            bits.append(f"role **{role.name}**")
        words = nlu.understood_bits(reading)
        if words:
            bits.append("the words " + ", ".join(f"`{w}`" for w in words))
        head = ("I'm not sure what you want me to do. What I picked up: "
                + "; ".join(bits) + "." if bits else
                "I'm not sure what you want me to do - I didn't pick up a "
                "person, channel, song or show in that.")
        note = reading.fixes_note()
        return (head + (f" {note}" if note else "") + "\nWhat should I do? For example:\n"
                "- `kick Marcus` / `ban Marcus` / `timeout Marcus for 10 minutes`\n"
                "- `make a private channel called planning for me and @Marcus`\n"
                "- `lock #memes` / `rename #clips to highlights` / `give Marcus access to #planning`\n"
                "- `play <song>` / `skip` / `stop` / `what's playing`\n"
                "- `get me <show or movie>` / `status` / `any updates`")

    async def propose(self, message, action: Action, note: str = "") -> None:
        """Guard, audit, and post the Confirm card - unchanged flow:
        nothing runs until the requester presses Confirm. `note` is the
        typo line, e.g. "(read kcik as kick)", shown on the card."""
        refusal = self.guard(message, action)
        if refusal:
            await message.reply(refusal)
            await self.audit(message.guild,
                             f"REFUSED for {message.author}: {action.description} ({refusal})")
            return

        async def outcome(line: str):
            await self.audit(message.guild, f"[{message.author}] {line}")

        await self.audit(message.guild,
                         f"PROPOSED by {message.author}: {action.description}"
                         + (f" {note}" if note else ""))
        view = ConfirmView(message.author.id, action, outcome)
        await message.reply(
            f"Here's what I understood:\n**{action.description}**\n"
            + (f"{note}\n" if note else "")
            + "Nothing happens unless you confirm.",
            view=view)


# ---------------- plain-English helpers ----------------

class CorrectedMessage:
    """A message with typo-corrected / completed text (and optionally
    the person or channel picked from a "who?" / "which channel?"
    button). Everything else - guild, author, reply() - is the real
    message, so the parser and the Confirm card work unchanged."""

    def __init__(self, message, content: str, mentions=None, channel_mentions=None):
        self._message = message
        self.content = content
        if mentions is not None:
            self.mentions = mentions
        if channel_mentions is not None:
            self.channel_mentions = channel_mentions

    def __getattr__(self, name):
        return getattr(self._message, name)


@dataclass
class Question:
    """Asked INSTEAD of acting. options: [(button label, message for the
    parser)]; on_reply(answer message, answer text) -> message for the
    parser, when the answer comes back as a reply."""
    text: str
    options: list = dc_field(default_factory=list)
    on_reply: Optional[Callable] = None


def _words_outside_vocab(text: str) -> list:
    return [w for w in re.findall(r"[a-z0-9][a-z0-9_.-]*", text.lower())
            if len(w) >= 3 and w not in nlu.VOCAB and w not in nlu.NEVER_CORRECT
            and not w.isdigit()]


def _close(words: list, named: list, limit: int = 4) -> list:
    """Things whose name is close to one of the words, best first."""
    scored = []
    for obj, names in named:
        best = 0.0
        for w in words:
            for n in names:
                if n:
                    best = max(best, difflib.SequenceMatcher(None, w, n).ratio())
        if best >= 0.6:
            scored.append((best, obj))
    scored.sort(key=lambda x: -x[0])
    return [obj for _s, obj in scored[:limit]]


def _close_members(guild, text: str, bot_id: int) -> list:
    words = _words_outside_vocab(text)
    named = [(m, {m.display_name.lower(), m.name.lower()})
             for m in guild.members if m.id != bot_id and not m.bot]
    return _close(words, named)


def _close_channels(guild, text: str) -> list:
    words = _words_outside_vocab(text)
    named = [(c, {c.name.lower()}) for c in guild.channels
             if isinstance(c, (discord.TextChannel, discord.VoiceChannel))]
    return _close(words, named)


def _close_roles(guild, text: str, bot_id: int) -> list:
    me = guild.get_member(bot_id)
    roles = [r for r in guild.roles if r.name != "@everyone" and not r.managed
             and (me is None or r < me.top_role)]
    picks = _close(_words_outside_vocab(text), [(r, {r.name.lower()}) for r in roles])
    return picks or sorted(roles, key=lambda r: -r.position)[:5]


async def setup(bot: commands.Bot):
    await bot.add_cog(Admin(bot))
