"""Regression tests for the audit double-import bug (fixed 2026-12-02).

The bug: the container runs `python bot.py`, so bot.py is `__main__`.
Cogs did `from bot import audit`, which loaded bot.py a SECOND time as
`bot`, with its own never-logged-in commands.Bot. Every cog alert went
to that dead copy and only ever reached the container log.

ProductionStartTest reproduces the production condition exactly: it
runs `python bot.py` in a subprocess - the same command as the
Dockerfile CMD - with every real cog loading. A sitecustomize hook
replaces ONLY commands.Bot.start (no Discord login). Once the cogs are
loaded, the hook fires each cog's real alert path and reports which
channel the messages landed in. Nothing touches the network; data
files go to a temp dir.

Run from the repo root:  python -m unittest discover -s tests -v
"""

import json
import os
import re
import subprocess
import sys
import tempfile
import textwrap
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CHANNEL_ID = 4242

HOOK = textwrap.dedent(f"""
    # Loaded automatically by Python at startup (sitecustomize). Swaps
    # out Bot.start so `python bot.py` runs its real startup path -
    # core.bind, every cog load - but never logs in to Discord.
    import json, sys
    from datetime import datetime, timedelta, timezone
    from discord.ext import commands

    async def _fake_start(self, token, *, reconnect=True):
        try:
            import core
        except ImportError:  # pre-fix code: lets the test fail, not crash
            core = None
        sent = []

        class Channel:
            async def send(self, text, **kw):
                sent.append(text)

        # Only the LIVE bot can see the channel - exactly the property
        # the dead second copy lacked in production.
        self.get_channel = lambda cid: Channel() if cid == {CHANNEL_ID} else None
        out = {{"cogs": sorted(self.cogs)}}
        out["core_bound_to_live_bot"] = bool(core) and core.bound_bot() is self
        import bot as imported_bot
        out["import_bot_is_main"] = imported_bot is sys.modules["__main__"]

        await self.get_cog("Watch")._audit(None, "watch-alert")
        await self.get_cog("Admin").audit(None, "admin-alert")
        await self.get_cog("Media").audit(None, "media-alert")
        upd = self.get_cog("Updates")
        feed = next(f for f in sys.modules["cogs.updates"].FEEDS
                    if f["key"] == "nba2k27")
        long_ago = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
        upd.health["nba2k27"] = {{"last_ok": None, "last_fail": long_ago,
                                  "first_fail": long_ago, "alerted": False}}
        await upd._record_fail(feed)
        out["sent"] = sent
        print("RESULT " + json.dumps(out), flush=True)

    commands.Bot.start = _fake_start
""")


class ProductionStartTest(unittest.TestCase):
    """`python bot.py` as __main__, the way the Dockerfile runs it."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        hook_dir = os.path.join(cls.tmp.name, "hook")
        os.makedirs(hook_dir)
        with open(os.path.join(hook_dir, "sitecustomize.py"), "w") as fh:
            fh.write(HOOK)
        data = cls.tmp.name
        env = dict(os.environ,
                   PYTHONPATH=hook_dir,
                   PYTHONDONTWRITEBYTECODE="1",
                   DISCORD_TOKEN="test-token-not-real",
                   AUDIT_CHANNEL_ID=str(CHANNEL_ID),
                   UPDATES_DATA_FILE=os.path.join(data, "updates-state.json"),
                   RESTORE_SEEN_FILE=os.path.join(data, "restore-seen.json"),
                   STARBOARD_DATA_FILE=os.path.join(data, "starboard.json"),
                   WATCH_RESTORE_RESULTS=os.path.join(data, "none.log"),
                   WATCH_BACKUP_DIR=os.path.join(data, "no-backups"))
        proc = subprocess.run([sys.executable, "bot.py"], cwd=ROOT, env=env,
                              capture_output=True, text=True, timeout=60)
        cls.stderr = proc.stderr
        lines = [ln for ln in proc.stdout.splitlines()
                 if ln.startswith("RESULT ")]
        cls.result = json.loads(lines[-1][len("RESULT "):]) if lines else None

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def setUp(self):
        self.assertIsNotNone(self.result,
                             "bot.py never reached Bot.start:\n" + self.stderr[-3000:])

    def test_every_cog_loaded(self):
        for cog in ("Admin", "Media", "Minecraft", "Updates", "Watch"):
            self.assertIn(cog, self.result["cogs"])

    def test_core_is_bound_to_the_live_bot(self):
        self.assertTrue(self.result["core_bound_to_live_bot"])

    def test_import_bot_cannot_make_a_second_copy(self):
        self.assertTrue(self.result["import_bot_is_main"])

    def test_every_alert_path_reaches_the_live_channel(self):
        sent = self.result["sent"]
        for text in ("watch-alert", "admin-alert", "media-alert"):
            self.assertIn(text, sent)
        self.assertTrue(any("Tracker feed" in s and "NBA 2K27" in s for s in sent),
                        f"feed-health alert missing from {sent}")
        self.assertNotIn("unreachable", self.stderr)


class NoBotImportsTest(unittest.TestCase):
    """Static guard: nothing outside bot.py may import `bot`."""

    def test_no_module_imports_bot(self):
        pattern = re.compile(r"^\s*(from\s+bot\s+import|import\s+bot\b)", re.M)
        offenders = []
        for folder, _dirs, files in os.walk(ROOT):
            if ".git" in folder or os.sep + "tests" in folder:
                continue
            for name in files:
                if name.endswith(".py") and name != "bot.py":
                    path = os.path.join(folder, name)
                    with open(path, encoding="utf-8") as fh:
                        if pattern.search(fh.read()):
                            offenders.append(os.path.relpath(path, ROOT))
        self.assertEqual(offenders, [])


if __name__ == "__main__":
    unittest.main()
