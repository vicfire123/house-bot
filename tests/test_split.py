"""Server split (2026-12-07, Victor's call).

The bot is in two servers:
  - the friend server (UPDATES_GUILD_ID): the ONLY home of #game-updates
    and #free-games posts - the private server must never double-post;
  - Victor's private server (OPS_GUILD_ID): every operational alert goes
    to #vicbot-logs there, and never to a same-named channel elsewhere.

Run from the repo root:  python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import unittest
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import core  # noqa: E402
from cogs import updates  # noqa: E402

FRIEND, PRIVATE = 111, 222


class Channel:
    def __init__(self, cid, name, guild):
        self.id, self.name, self.guild = cid, name, guild
        self.sent = []

    async def send(self, text=None, **kw):
        self.sent.append(text)


class Guild:
    def __init__(self, gid, channel_names):
        self.id = gid
        self.name = f"guild-{gid}"
        self.text_channels = [Channel(gid * 10 + i, n, self)
                              for i, n in enumerate(channel_names)]
        self.created = []

    def get_channel(self, cid):
        return next((c for c in self.text_channels if c.id == cid), None)

    async def create_text_channel(self, name, **kw):
        ch = Channel(self.id * 10 + 9, name, self)
        self.text_channels.append(ch)
        self.created.append(name)
        return ch


class Bot:
    def __init__(self, guilds):
        self.guilds = guilds

    def get_guild(self, gid):
        return next((g for g in self.guilds if g.id == gid), None)

    def get_channel(self, cid):
        for g in self.guilds:
            ch = g.get_channel(cid)
            if ch is not None:
                return ch
        return None


def run(coro):
    return asyncio.new_event_loop().run_until_complete(coro)


def two_servers(private_has_game_updates=False):
    # The PRIVATE server is listed FIRST on purpose: the old code took
    # the first #game-updates (or first server it could create one in)
    # across all servers.
    private = Guild(PRIVATE, ["general", "vicbot-logs"]
                    + (["game-updates", "free-games"] if private_has_game_updates else []))
    friend = Guild(FRIEND, ["general", "vicbot-logs", "game-updates", "free-games"])
    return private, friend, Bot([private, friend])


def config(**kw):
    values = {"OPS_GUILD_ID": PRIVATE, "UPDATES_GUILD_ID": FRIEND,
              "AUDIT_CHANNEL_ID": None, "OPS_CHANNEL_NAME": "vicbot-logs"}
    values.update(kw)
    return mock.patch.multiple(core, **values)


def updates_cog(bot):
    cog = updates.Updates.__new__(updates.Updates)
    cog.bot = bot
    cog._channel = None
    return cog


class OpsAlertTests(unittest.TestCase):
    def test_alert_lands_in_private_vicbot_logs_not_friend(self):
        private, friend, bot = two_servers()
        with config(), mock.patch.object(core, "_bot", bot):
            run(core.audit(None, "restore PASS"))
        logs = lambda g: next(c for c in g.text_channels if c.name == "vicbot-logs")  # noqa: E731
        self.assertEqual(logs(private).sent, ["restore PASS"])
        self.assertEqual(logs(friend).sent, [])

    def test_pinned_channel_id_outside_ops_server_is_ignored(self):
        private, friend, bot = two_servers()
        friend_logs = next(c for c in friend.text_channels if c.name == "vicbot-logs")
        with config(AUDIT_CHANNEL_ID=friend_logs.id), \
                mock.patch.object(core, "_bot", bot):
            run(core.audit(None, "x"))
            self.assertEqual(core.ops_channel(bot).guild.id, PRIVATE)
        self.assertEqual(friend_logs.sent, [])

    def test_pinned_channel_id_inside_ops_server_wins(self):
        private, _friend, bot = two_servers()
        general = next(c for c in private.text_channels if c.name == "general")
        with config(AUDIT_CHANNEL_ID=general.id):
            self.assertIs(core.ops_channel(bot), general)

    def test_missing_ops_channel_never_falls_back_to_another_server(self):
        private = Guild(PRIVATE, ["general"])
        friend = Guild(FRIEND, ["vicbot-logs"])
        bot = Bot([private, friend])
        with config(), mock.patch.object(core, "_bot", bot):
            run(core.audit(None, "x"))
        self.assertEqual(friend.text_channels[0].sent, [])

    def test_is_ops_channel_protects_the_live_channel(self):
        private, friend, bot = two_servers()
        logs = next(c for c in private.text_channels if c.name == "vicbot-logs")
        with config(), mock.patch.object(core, "_bot", bot):
            self.assertTrue(core.is_ops_channel(logs.id))
            self.assertFalse(core.is_ops_channel(private.text_channels[0].id))
            self.assertFalse(core.is_ops_channel(None))


class UpdatesScopeTests(unittest.TestCase):
    def test_game_updates_only_in_friend_server(self):
        private, friend, bot = two_servers(private_has_game_updates=True)
        with config():
            ch = run(updates_cog(bot)._resolve_channel())
        self.assertEqual(ch.guild.id, FRIEND)

    def test_free_games_follow_the_friend_server(self):
        private, friend, bot = two_servers(private_has_game_updates=True)
        cog = updates_cog(bot)
        with config():
            main = run(cog._resolve_channel())
        target = cog._post_target({"channel": "free-games"}, main)
        self.assertEqual((target.guild.id, target.name), (FRIEND, "free-games"))

    def test_never_creates_game_updates_in_private_server(self):
        private = Guild(PRIVATE, ["general"])
        bot = Bot([private])  # friend server missing (e.g. kicked)
        with config():
            ch = run(updates_cog(bot)._resolve_channel())
        self.assertIsNone(ch)
        self.assertEqual(private.created, [])

    def test_stale_cache_outside_friend_server_is_dropped(self):
        private, friend, bot = two_servers(private_has_game_updates=True)
        cog = updates_cog(bot)
        cog._channel = next(c for c in private.text_channels if c.name == "game-updates")
        with config():
            ch = cog._target_channel()
        self.assertEqual(ch.guild.id, FRIEND)

    def test_unset_updates_guild_still_excludes_ops_server(self):
        private, friend, bot = two_servers(private_has_game_updates=True)
        with config(UPDATES_GUILD_ID=None):
            ch = run(updates_cog(bot)._resolve_channel())
        self.assertEqual(ch.guild.id, FRIEND)


if __name__ == "__main__":
    unittest.main()
