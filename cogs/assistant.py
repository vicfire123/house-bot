"""Assistant: talk to VicBot in plain English (2026-12-07, Victor's ask).

"Understand me talking normally, without exact commands, quotes or
specific words. If it is unsure what I mean, ask me back before doing
anything - never guess and act, never silently fail."

How a message gets here: @-mention the bot, start with "!do " or
"vicbot" ("hey vicbot, skip this"), or reply to one of the bot's
questions. Prefixed !commands are untouched - they run exactly as
before (a mistyped one gets "did you mean" from bot.py).

One reading per message (cogs/nlu.py: typo correction, synonyms,
intent + details), then:
  - music / status / updates / help  -> the same commands as !play,
    !skip, !status... - for everyone, exactly who could use them before
  - media requests                   -> the !request flow, whitelist
    only, ALWAYS shown as a tap-to-confirm button (the title came out of
    a sentence)
  - admin                            -> the unchanged admin parser and
    its Confirm card, whitelist only
  - a detail missing / unclear       -> a question (buttons or "reply
    to this"), nothing done
  - nothing understood               -> what WAS understood + "what
    should I do?" (whitelisted users; others get the old silence, so
    friends chatting at the bot don't get lectured)
Pure code, Python stdlib only - no AI, no paid API.
"""

from __future__ import annotations

import logging
import re
import time
from dataclasses import dataclass
from typing import Awaitable, Callable

import discord
from discord.ext import commands

from cogs import nlu

log = logging.getLogger("housebot.assistant")

QUESTION_TIMEOUT = 120  # seconds a question waits for its answer
_NAME_TRIGGER = re.compile(r"^\s*(?:(?:hey|yo|ok|okay|hi)\s*,?\s*)?vic\s?bot\b[\s,:!-]*",
                           re.IGNORECASE)

MUSIC_COMMANDS = {"play": "play", "skip": "skip", "pause": "pause",
                  "resume": "resume", "stop": "stop", "leave": "leave",
                  "queue": "queue", "np": "np", "panel": "panel"}


@dataclass
class Pending:
    author_id: int
    expires: float
    handler: Callable[[discord.Message, str], Awaitable[None]]


class ClarifyView(discord.ui.View):
    """"Did you mean...?" buttons. Only the asker can press, once."""

    def __init__(self, requester_id: int, options: list, on_pick):
        super().__init__(timeout=QUESTION_TIMEOUT)
        self.requester_id = requester_id
        self.on_pick = on_pick
        self.decided = False
        for label, value in options[:5]:
            button = discord.ui.Button(label=str(label)[:80],
                                       style=discord.ButtonStyle.primary)
            button.callback = self._picker(label, value)
            self.add_item(button)
        cancel = discord.ui.Button(label="Cancel", style=discord.ButtonStyle.secondary)
        cancel.callback = self._picker(None, None)
        self.add_item(cancel)

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if interaction.user.id != self.requester_id:
            await interaction.response.send_message(
                "Only the person who asked can pick.", ephemeral=True)
            return False
        return True

    def _picker(self, label, value):
        async def callback(interaction: discord.Interaction):
            if self.decided:
                return
            self.decided = True
            self.stop()
            text = "Cancelled - nothing done." if value is None else f"OK - {label}."
            await interaction.response.edit_message(content=text, view=None)
            if value is not None:
                await self.on_pick(value)
        return callback


class Assistant(commands.Cog):
    def __init__(self, bot: commands.Bot):
        self.bot = bot
        from core import ADMIN_USER_IDS, PREFIX  # never from bot (see core.py)
        self.admin_ids = ADMIN_USER_IDS
        self.prefix = PREFIX
        self.pending: dict[int, Pending] = {}

    # ---------------- trigger ----------------

    def trigger_text(self, message: discord.Message):
        """The request text if the message is addressed to the bot,
        else None. Prefixed commands (other than "!do ") return None."""
        content = message.content.strip()
        if content.startswith("!do "):
            return content[4:].strip()
        if content.startswith(self.prefix):
            return None
        bot_id = self.bot.user.id
        mentioned = any(m.id == bot_id for m in message.mentions) \
            or f"<@{bot_id}>" in content or f"<@!{bot_id}>" in content
        bot_roles = set()
        for role in message.role_mentions:
            tags = getattr(role, "tags", None)
            if tags is not None and getattr(tags, "bot_id", None) == bot_id:
                mentioned = True
                bot_roles.add(role.id)
        if mentioned:
            text = content.replace(f"<@{bot_id}>", " ").replace(f"<@!{bot_id}>", " ")
            for rid in bot_roles:
                text = text.replace(f"<@&{rid}>", " ")
            return " ".join(text.split()).strip(" ,:")
        m = _NAME_TRIGGER.match(content)
        if m:
            return content[m.end():].strip()
        return None

    # ---------------- questions ----------------

    def _prune(self) -> None:
        now = time.monotonic()
        for mid in [k for k, p in self.pending.items() if p.expires < now]:
            del self.pending[mid]

    async def ask(self, message, text: str, handler=None, view=None):
        """Reply with a question; a reply to it goes to handler."""
        sent = await message.reply(text, view=view)
        if handler is not None:
            self._prune()
            self.pending[sent.id] = Pending(message.author.id,
                                            time.monotonic() + QUESTION_TIMEOUT,
                                            handler)
        return sent

    def _answer_text(self, message: discord.Message) -> str:
        bot_id = self.bot.user.id
        text = message.content.replace(f"<@{bot_id}>", " ").replace(f"<@!{bot_id}>", " ")
        return " ".join(text.split()).strip()

    # ---------------- the listener ----------------

    @commands.Cog.listener()
    async def on_message(self, message: discord.Message):
        if message.author.bot or message.guild is None:
            return
        ref = message.reference
        if ref is not None and ref.message_id in self.pending:
            p = self.pending[ref.message_id]
            if p.author_id == message.author.id and p.expires >= time.monotonic():
                del self.pending[ref.message_id]
                answer = self._answer_text(message)
                if not answer:
                    await message.reply("I didn't get an answer in that - nothing done.")
                    return
                await p.handler(message, answer)
                return
        text = self.trigger_text(message)
        if text is None:
            return
        try:
            await self.handle(message, text)
        except Exception as e:
            log.exception("assistant failed on %r", text)
            await message.reply(f"That hit an error, nothing more was done: {e}")

    def _protected(self, guild) -> set:
        names = [n for m in guild.members for n in (m.display_name, m.name)]
        names += [r.name for r in guild.roles] + [c.name for c in guild.channels]
        return nlu.name_tokens(names)

    async def handle(self, message: discord.Message, text: str) -> None:
        whitelisted = message.author.id in self.admin_ids
        if not text:
            if whitelisted:
                await message.reply("Yes? Tell me what you need - e.g. `play <song>`, "
                                    "`kick Marcus`, `get me <show>`, `status`.")
            return
        reading = nlu.correct_typos(text, self._protected(message.guild))

        intent = nlu.route(reading)
        if intent is not None:
            if intent.kind == "media" and not whitelisted:
                return  # same whitelist as !request: total silence
            await self.run_intent(message, intent)
            return

        if not whitelisted:
            return  # admin module + unknown: total silence, as before

        admin = self.bot.get_cog("Admin")
        if admin is None:
            await message.reply("The admin module isn't loaded right now - nothing done.")
            return
        await self.run_admin(message, reading, admin)

    # ---------------- admin ----------------

    async def run_admin(self, message, reading, admin) -> None:
        from cogs.admin import CorrectedMessage
        note = reading.fixes_note()
        # The parser reads the corrected text first, so anything it
        # understood before reads exactly the same; synonyms and the
        # missing-"called" repair only run when that comes back empty.
        proxy = CorrectedMessage(message, reading.corrected)
        action = admin.parse(proxy)
        if action is None:
            proxy = CorrectedMessage(message, nlu.admin_synonyms(reading.corrected))
            action = admin.parse(proxy)
        if action is None:
            repaired = admin.repair(proxy)
            if repaired is not None:
                action = admin.parse(repaired)
                if action is not None:
                    proxy = repaired
        if action is not None:
            await admin.propose(proxy, action, note)
            return
        question = admin.clarify(proxy)
        if question is not None:
            await self.ask_admin(message, question, note, admin)
            return
        await message.reply(admin.understood(proxy, reading))

    async def ask_admin(self, message, question, note, admin) -> None:
        async def resolve(proxy, target=message):
            # The card (or the next question) goes under the latest
            # message - the answer, when the answer was a reply.
            proxy.reply = target.reply
            action = admin.parse(proxy)
            if action is None:
                again = admin.clarify(proxy)
                if again is not None and again.text != question.text:
                    await self.ask_admin(target, again, note, admin)
                else:
                    await target.reply("I still couldn't tell what to do with that - "
                                       "nothing done. Try saying it in one go, "
                                       "e.g. `kick @Marcus`.")
                return
            await admin.propose(proxy, action, note)

        async def on_reply(answer_msg, answer):
            if question.on_reply is None:
                return
            await resolve(question.on_reply(answer_msg, answer), answer_msg)

        text = question.text + (f"\n{note}" if note else "")
        view = None
        if question.options:
            view = ClarifyView(message.author.id, question.options, resolve)
        if question.on_reply is not None:
            text += "\n(Reply to this message to answer. Nothing happens until you confirm.)"
        await self.ask(message, text, on_reply if question.on_reply else None, view)

    # ---------------- music / media / basic ----------------

    async def run_intent(self, message, intent) -> None:
        if intent.ask:
            await self.ask_intent(message, intent)
            return
        ctx = await self.bot.get_context(message)
        if intent.kind == "media":
            media = self.bot.get_cog("Media")
            if media is None:
                await message.reply("The media module isn't loaded right now - nothing done.")
                return
            await media.handle_request(ctx, intent.slot, confirm_all=True,
                                       kind=intent.media_kind)
            return
        name = MUSIC_COMMANDS.get(intent.name, intent.name) if intent.kind == "music" \
            else intent.name
        command = self.bot.get_command(name)
        if command is None:
            await message.reply(f"The `{self.prefix}{name}` command isn't loaded right now.")
            return
        vc = message.guild.voice_client
        # !pause / !resume say nothing when there is nothing to act on;
        # in plain English that would be a silent failure.
        if name == "pause" and not (vc and vc.is_playing()):
            await message.reply("Nothing is playing right now.")
            return
        if name == "resume" and not (vc and vc.is_paused()):
            await message.reply("Nothing is paused right now.")
            return
        if name == "leave" and vc is None:
            await message.reply("I'm not in a voice channel.")
            return
        if name == "play":
            await ctx.invoke(command, query=intent.slot)
        else:
            await ctx.invoke(command)

    async def ask_intent(self, message, intent) -> None:
        if intent.kind == "music":
            async def on_reply(answer_msg, answer):
                query = nlu.song_query(answer)
                if query.lower() in nlu._VAGUE_SONG:
                    await answer_msg.reply("I still need a song, artist or link - nothing queued.")
                    return
                await self.run_intent(answer_msg, nlu.Intent("music", "play", slot=query))
            await self.ask(message, intent.ask, on_reply)
            return

        title = intent.slot

        async def on_media_reply(answer_msg, answer):
            if title:
                query = nlu.season_answer(title, answer)
                if query is None:
                    await answer_msg.reply("I couldn't tell which season from that - nothing "
                                           f"requested. Try `get me {title} season 2`.")
                    return
                await self.run_intent(answer_msg, nlu.Intent(
                    "media", "request", slot=query, media_kind="tv"))
                return
            query, kind, ask = nlu.media_query(answer)
            if ask:
                await answer_msg.reply("I still couldn't tell what to request - nothing done.")
                return
            await self.run_intent(answer_msg, nlu.Intent("media", "request", slot=query,
                                                         media_kind=kind))
        await self.ask(message, intent.ask, on_media_reply)


async def setup(bot: commands.Bot):
    await bot.add_cog(Assistant(bot))
