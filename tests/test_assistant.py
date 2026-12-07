"""Plain-English assistant + admin flow (2026-12-07), end to end with
stand-in Discord objects: the real Assistant, the real Admin parser and
Confirm card, nothing on the network.

Run from the repo root:  python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import discord  # noqa: E402

from cogs import admin as admin_mod  # noqa: E402
from cogs import assistant as assistant_mod  # noqa: E402

VICTOR, MARCUS, FRIEND, BOT = 1, 2, 3, 99


class Role:
    def __init__(self, name, position, managed=False):
        self.name, self.position, self.managed = name, position, managed
        self.id = 500 + position

    def __lt__(self, other):
        return self.position < other.position

    def __ge__(self, other):
        return self.position >= other.position


class Member:
    def __init__(self, mid, name, top_role, bot=False):
        self.id, self.name, self.display_name = mid, name, name
        self.top_role, self.bot = top_role, bot
        self.kicked = False
        self.mention = f"<@{mid}>"

    async def kick(self, reason=None):
        self.kicked = True

    def __str__(self):
        return self.name


def channel(cls, cid, name):
    ch = mock.MagicMock(spec=cls)
    ch.id, ch.name = cid, name
    ch.mention = f"<#{cid}>"
    return ch


class Guild:
    def __init__(self):
        self.everyone = Role("@everyone", 0)
        self.mod = Role("Mod", 2)
        self.bot_role = Role("VicBot", 5, managed=True)
        self.roles = [self.everyone, self.mod, self.bot_role]
        self.default_role = self.everyone
        self.members = [Member(VICTOR, "ebkxvee", Role("Owner", 9)),
                        Member(MARCUS, "Marcus", self.everyone),
                        Member(FRIEND, "Friend", self.everyone),
                        Member(BOT, "VicBot", self.bot_role, bot=True)]
        self.owner_id = VICTOR
        self.general = channel(discord.TextChannel, 10, "general")
        self.planning = channel(discord.TextChannel, 11, "planning")
        self.lounge = channel(discord.VoiceChannel, 12, "Lounge")
        self.channels = [self.general, self.planning, self.lounge]
        self.text_channels = [self.general, self.planning]
        self.voice_channels = [self.lounge]
        self.categories = []
        self.voice_client = None

    def get_member(self, mid):
        return next((m for m in self.members if m.id == mid), None)

    def member(self, mid):
        return self.get_member(mid)


class Message:
    _next_id = 1000

    def __init__(self, guild, author_id, content, mentions=(), channel_mentions=(),
                 reference=None):
        Message._next_id += 1
        self.id = Message._next_id
        self.guild = guild
        self.author = guild.member(author_id)
        self.content = content
        self.mentions = list(mentions)
        self.channel_mentions = list(channel_mentions)
        self.role_mentions = []
        self.reference = reference
        self.channel = guild.general
        self.replies = []

    async def reply(self, text=None, view=None, **kw):
        self.replies.append((text, view))
        sent = mock.MagicMock()
        sent.id = Message._next_id = Message._next_id + 1
        return sent


class Context:
    def __init__(self, message):
        self.message, self.author, self.guild = message, message.author, message.guild
        self.invoked = []

    async def invoke(self, command, **kwargs):
        self.invoked.append((command, kwargs))


class Bot:
    def __init__(self):
        self.user = mock.MagicMock()
        self.user.id = BOT
        self.cogs = {}
        self.contexts = []

    def get_cog(self, name):
        return self.cogs.get(name)

    def get_command(self, name):
        return name if name in {"play", "skip", "pause", "resume", "stop", "leave",
                                "queue", "np", "panel", "help", "status", "updates"} else None

    async def get_context(self, message):
        ctx = Context(message)
        self.contexts.append(ctx)
        return ctx


class Media:
    def __init__(self):
        self.requests = []

    async def handle_request(self, ctx, query, **kw):
        self.requests.append((ctx.author.id, query, kw))


def run(coro):
    return asyncio.run(coro)


class AssistantTest(unittest.TestCase):
    def setUp(self):
        self.guild = Guild()
        self.bot = Bot()
        with mock.patch("core.ADMIN_USER_IDS", {VICTOR}):
            self.admin = admin_mod.Admin(self.bot)
            self.assistant = assistant_mod.Assistant(self.bot)
        self.admin.admin_ids = {VICTOR}
        self.assistant.admin_ids = {VICTOR}
        self.audits = []

        async def audit(_guild, text):
            self.audits.append(text)
        self.admin.audit = audit
        self.media = Media()
        self.bot.cogs = {"Admin": self.admin, "Media": self.media}

    def say(self, author, text, **kw):
        msg = Message(self.guild, author, f"<@{BOT}> {text}",
                      mentions=[self.guild.member(BOT), *kw.pop("mentions", [])], **kw)

        async def go():
            await self.assistant.on_message(msg)
        run(go())
        return msg

    # ---- restriction: admin is Victor only ----

    def test_non_whitelisted_user_cannot_run_admin(self):
        marcus = self.guild.member(MARCUS)
        for text in ("kick Marcus", "ban Marcus", "kcik Marcus", "boot Marcus",
                     "create a private channel called planning", "purge the last 20 messages"):
            msg = self.say(FRIEND, text)
            self.assertEqual(msg.replies, [], text)
        msg = Message(self.guild, FRIEND, "!do kick Marcus")
        run(self.assistant.on_message(msg))
        self.assertEqual(msg.replies, [])
        self.assertEqual(self.audits, [])
        self.assertFalse(marcus.kicked)

    def test_non_whitelisted_user_cannot_request_media(self):
        msg = self.say(FRIEND, "get me the boys season 2")
        self.assertEqual((msg.replies, self.media.requests), ([], []))

    def test_non_whitelisted_user_keeps_music_and_basic(self):
        self.say(FRIEND, "play despacito")
        self.say(FRIEND, "is everything up")
        invoked = [i for ctx in self.bot.contexts for i in ctx.invoked]
        self.assertEqual(invoked, [("play", {"query": "despacito"}), ("status", {})])

    # ---- typo fix + Confirm card ----

    def test_typo_proposes_with_note_and_waits_for_confirm(self):
        msg = self.say(VICTOR, "kcik Marcus")
        text, view = msg.replies[-1]
        self.assertIn("**KICK Marcus** from the server", text)
        self.assertIn("(read kcik as kick)", text)
        self.assertIn("Nothing happens unless you confirm", text)
        self.assertIsInstance(view, admin_mod.ConfirmView)
        self.assertFalse(self.guild.member(MARCUS).kicked)   # only Confirm runs it
        self.assertTrue(any("(read kcik as kick)" in a for a in self.audits))

    def test_typo_in_create_channel(self):
        msg = self.say(VICTOR, "creat a privte chanel called planning2")
        text, view = msg.replies[-1]
        self.assertIn("Create text channel **planning2**", text)
        self.assertIn("PRIVATE", text)
        self.assertIn("(read creat as create, privte as private, chanel as channel)", text)

    def test_correct_input_reads_exactly_as_before(self):
        cases = [("kick Marcus", []), ("ban Marcus", []), ("timeout Marcus for 10 minutes", []),
                 ("create a text channel called clips", []),
                 ("rename #general to lobby", [self.guild.general]),
                 ("lock #general", [self.guild.general])]
        for text, chans in cases:
            with self.subTest(text=text):
                old = self.admin.parse(Message(self.guild, VICTOR, text, channel_mentions=chans))
                msg = self.say(VICTOR, text, channel_mentions=chans)
                card, view = msg.replies[-1]
                self.assertIsInstance(view, admin_mod.ConfirmView)
                self.assertIn(old.description, card)
                self.assertNotIn("(read", card)

    # ---- loose phrasing ----

    def test_synonym_and_missing_called(self):
        msg = self.say(VICTOR, "boot marcus")
        self.assertIn("**KICK Marcus**", msg.replies[-1][0])
        msg = self.say(VICTOR, "make a clips channel")
        self.assertIn("Create text channel **clips**", msg.replies[-1][0])

    # ---- ask, don't guess ----

    def test_unknown_person_asks_with_suggestion(self):
        msg = self.say(VICTOR, "kick Marcsu")
        text, view = msg.replies[-1]
        self.assertIn("Who should I kick?", text)
        self.assertIsInstance(view, assistant_mod.ClarifyView)
        labels = [b.label for b in view.children]
        self.assertIn("Marcus", labels)
        self.assertFalse(any("PROPOSED" in a for a in self.audits))

    def test_missing_detail_answered_by_reply(self):
        msg = self.say(VICTOR, "rename #general", channel_mentions=[self.guild.general])
        text, _view = msg.replies[-1]
        self.assertIn("Rename #general to what?", text)
        (question_id,) = list(self.assistant.pending)
        ref = mock.MagicMock()
        ref.message_id = question_id
        answer = Message(self.guild, VICTOR, "lobby", reference=ref)
        run(self.assistant.on_message(answer))
        card, view = answer.replies[-1]
        self.assertIn("Rename **#general** to **#lobby**", card)
        self.assertIsInstance(view, admin_mod.ConfirmView)

    def test_only_the_asker_can_answer(self):
        self.say(VICTOR, "rename #general", channel_mentions=[self.guild.general])
        (question_id,) = list(self.assistant.pending)
        ref = mock.MagicMock()
        ref.message_id = question_id
        answer = Message(self.guild, FRIEND, "lobby", reference=ref)
        run(self.assistant.on_message(answer))
        self.assertEqual(answer.replies, [])
        self.assertIn(question_id, self.assistant.pending)

    def test_create_without_name_asks(self):
        msg = self.say(VICTOR, "make a new channel")
        self.assertIn("What should I call the new channel?", msg.replies[-1][0])

    def test_nothing_understood_says_what_it_got(self):
        msg = self.say(VICTOR, "do the thing with Marcus")
        text = msg.replies[-1][0]
        self.assertIn("person **Marcus**", text)
        self.assertIn("What should I do?", text)
        self.assertNotIn("Didn't catch that", text)

    def test_unsupported_action_says_so(self):
        msg = self.say(VICTOR, "unban Marcus")
        self.assertIn("can't unban", msg.replies[-1][0])

    def test_vague_song_asks_then_plays_the_answer(self):
        msg = self.say(VICTOR, "play some music")
        self.assertIn("What should I play?", msg.replies[-1][0])
        (question_id,) = list(self.assistant.pending)
        ref = mock.MagicMock()
        ref.message_id = question_id
        run(self.assistant.on_message(Message(self.guild, VICTOR, "the weeknd", reference=ref)))
        self.assertEqual(self.bot.contexts[-1].invoked, [("play", {"query": "weeknd"})])

    def test_media_always_confirms(self):
        self.say(VICTOR, "get me the boys season 2")
        self.assertEqual(self.media.requests,
                         [(VICTOR, "the boys season 2", {"confirm_all": True, "kind": "tv"})])

    def test_vague_season_asks_first(self):
        msg = self.say(VICTOR, "get me the new season of the bear")
        self.assertIn("Which season of **the bear**", msg.replies[-1][0])
        self.assertEqual(self.media.requests, [])
        (question_id,) = list(self.assistant.pending)
        ref = mock.MagicMock()
        ref.message_id = question_id
        run(self.assistant.on_message(Message(self.guild, VICTOR, "3", reference=ref)))
        self.assertEqual(self.media.requests[-1][1], "the bear season 3")

    def test_prefixed_commands_are_left_to_the_command_system(self):
        msg = Message(self.guild, VICTOR, "!kick Marcus")
        run(self.assistant.on_message(msg))
        self.assertEqual(msg.replies, [])

    def test_name_trigger(self):
        msg = Message(self.guild, VICTOR, "hey vicbot, kcik Marcus")
        run(self.assistant.on_message(msg))
        self.assertIn("**KICK Marcus**", msg.replies[-1][0])


if __name__ == "__main__":
    unittest.main()
