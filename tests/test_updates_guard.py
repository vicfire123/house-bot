"""Regression tests for the Dec 1 audit fixes in cogs/updates.py.

  - Per-item saves: a Discord failure mid-batch used to leave state at
    the pre-batch item, so everything already posted posted again
    (reproduced in the audit: v1 went out twice).
  - Seen-id + version guard: a stale iTunes edge served BLEACH 1.1.0
    after 1.1.1 had posted (Dec 1 13:41Z -> 22:41Z). The bot posted a
    false "downgrade" and rolled state back, arming a duplicate 1.1.1.
  - Delivery health: a feed that fetched fine but could not post used
    to stay green forever.

Nothing here touches the network or the disk.
Run from the repo root:  python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cogs import updates  # noqa: E402


def run(coro):
    return asyncio.run(coro)


class FlakyChannel:
    """Real _post path; send() fails on the Nth call (0-based)."""

    def __init__(self, fail_at=None):
        self.sent = []
        self.fail_at = fail_at
        self.calls = 0

    async def send(self, embed=None, **kw):
        n = self.calls
        self.calls += 1
        if self.fail_at is not None and n == self.fail_at:
            raise RuntimeError("simulated Discord 503")
        self.sent.append(embed.description)


def make_cog(state, items_by_call=None):
    """Cog with no disk I/O. saves are counted, not written."""
    cog = updates.Updates.__new__(updates.Updates)
    cog.state = state
    cog.health = {}
    cog._channel = None
    cog.saves = []
    cog._save = lambda: cog.saves.append(dict(cog.state))
    cog._save_health = lambda: None
    cog._post_target = lambda feed, channel: channel
    cog.items = list(items_by_call or [])

    async def fetch():
        return cog.items.pop(0)
    cog._fetch = fetch
    return cog


def feed(key="f", versioned=False, set_feed=False):
    f = {"key": key, "name": key.upper(), "emoji": "x", "color": 0,
         "fetch": "_fetch"}
    if versioned:
        f["versioned"] = True
    if set_feed:
        f["set"] = True
    return f


def item(i, label=None):
    return updates._item(i, label or i, "")


class PerItemSaveTests(unittest.TestCase):

    def test_mid_batch_failure_does_not_repost(self):
        # The audit reproduction, as a test: stored a0, three new items,
        # the second send fails. Next run must post ONLY what failed.
        window = [item("a3", "v3"), item("a2", "v2"), item("a1", "v1")]
        cog = make_cog({"f": {"id": "a0", "label": "old"}},
                       [window, window])
        ch1 = FlakyChannel(fail_at=1)
        run(cog._run_feed(feed(), ch1))
        self.assertEqual(ch1.sent, ["**v1**"])
        self.assertEqual(cog.state["f"]["id"], "a1")  # saved after v1

        ch2 = FlakyChannel()
        run(cog._run_feed(feed(), ch2))
        self.assertEqual(ch2.sent, ["**v2**", "**v3**"])  # no second v1
        self.assertEqual(cog.state["f"]["id"], "a3")

    def test_crash_after_first_post_keeps_it_saved(self):
        # A kill between posts: whatever posted must already be on disk.
        window = [item("a2", "v2"), item("a1", "v1")]
        cog = make_cog({"f": {"id": "a0", "label": "old"}}, [window])
        run(cog._run_feed(feed(), FlakyChannel()))
        first_save_after_post = [s for s in cog.saves
                                 if s.get("f", {}).get("id") == "a1"]
        self.assertTrue(first_save_after_post,
                        "state was not saved between the two posts")

    def test_set_feed_mid_batch_failure_does_not_repost(self):
        window = [item("g3", "G3"), item("g2", "G2"), item("g1", "G1")]
        cog = make_cog({"f": {"id": "", "label": "x"}, "f:seen": []},
                       [window, window])
        ch1 = FlakyChannel(fail_at=1)
        run(cog._run_feed(feed(set_feed=True), ch1))
        self.assertEqual(len(ch1.sent), 1)
        ch2 = FlakyChannel()
        run(cog._run_feed(feed(set_feed=True), ch2))
        self.assertEqual(len(ch2.sent), 2)
        self.assertNotIn(ch1.sent[0], ch2.sent)


class VersionGuardTests(unittest.TestCase):

    def _bleach(self, state, windows):
        return make_cog(state, windows), feed("bleach", versioned=True)

    def test_bleach_cdn_flap_posts_once(self):
        # Dec 1: 1.1.1 posts, a stale edge serves 1.1.0, then 1.1.1 again.
        v110 = item("app-6758332966-1.1.0", "Version 1.1.0")
        v111 = item("app-6758332966-1.1.1", "Version 1.1.1")
        cog, f = self._bleach({"bleach": {"id": v110["id"],
                                          "label": "Version 1.1.0"}},
                              [[v111], [v110], [v111], [v110]])
        ch = FlakyChannel()
        for _ in range(4):
            run(cog._run_feed(f, ch))
        self.assertEqual(ch.sent, ["**Version 1.1.1**"])
        self.assertEqual(cog.state["bleach"]["id"], v111["id"])

    def test_repaired_state_blocks_the_armed_duplicate(self):
        # Deploy-time repair: state set to 1.1.1 with no ":ids" yet.
        # Neither a stale 1.1.0 nor the real 1.1.1 may post.
        v110 = item("app-6758332966-1.1.0", "Version 1.1.0")
        v111 = item("app-6758332966-1.1.1", "Version 1.1.1")
        cog, f = self._bleach({"bleach": {"id": v111["id"],
                                          "label": "Version 1.1.1"}},
                              [[v110], [v111]])
        ch = FlakyChannel()
        run(cog._run_feed(f, ch))
        run(cog._run_feed(f, ch))
        self.assertEqual(ch.sent, [])
        self.assertEqual(cog.state["bleach"]["id"], v111["id"])

    def test_real_new_version_still_posts(self):
        v111 = item("app-1-1.1.1", "Version 1.1.1")
        v120 = item("app-1-1.2.0", "Version 1.2.0")
        cog, f = self._bleach({"bleach": {"id": v111["id"],
                                          "label": "Version 1.1.1"}},
                              [[v120]])
        ch = FlakyChannel()
        run(cog._run_feed(f, ch))
        self.assertEqual(ch.sent, ["**Version 1.2.0**"])

    def test_unversioned_feed_never_reposts_a_seen_id(self):
        # Steam-style window where the stored item vanished: anything
        # seen before must not come back.
        a, b, c = item("n3"), item("n2"), item("n1")
        cog = make_cog({"f": {"id": "n2", "label": "n2"}},
                       [[a, b, c], [a, c]])
        ch = FlakyChannel()
        run(cog._run_feed(feed(), ch))      # posts n3 (newer than n2)
        cog.state["f"]["id"] = "gone"       # stored item scrolls away
        run(cog._run_feed(feed(), ch))      # window: n3, n1 - both seen
        self.assertEqual(ch.sent, ["**n3**"])

    def test_version_compare(self):
        v = updates._version_of
        self.assertEqual(v("Version 1.1.0"), (1, 1))
        self.assertEqual(v("Version 1.1"), (1, 1))
        self.assertEqual(v("iOS 27.2.1 (24B156)"), (27, 2, 1))
        self.assertIsNone(v("(none yet)"))
        self.assertTrue(updates._not_newer((1, 1), (1, 1, 1)))
        self.assertTrue(updates._not_newer((1, 1, 1), (1, 1, 1)))
        self.assertFalse(updates._not_newer((1, 2), (1, 1, 1)))
        self.assertFalse(updates._not_newer(None, (1,)))


IOS_RSS = """<?xml version="1.0"?><rss><channel>{items}</channel></rss>"""
IOS_ITEM = ("<item><title>{t}</title><link>https://x/{g}</link>"
            "<guid>{g}</guid><pubDate>Mon, 09 Nov 2026 18:00:00 GMT</pubDate>"
            "</item>")


class IosGuardTests(unittest.TestCase):
    """The iOS floor used to check only the MAJOR version; a minor
    regression inside the current major would post as 'new'."""

    def _cog(self, stored_label, stored_id, titles):
        cog = make_cog({"ios": {"id": stored_id, "label": stored_label}})
        rss = IOS_RSS.format(items="".join(
            IOS_ITEM.format(t=t, g=f"g-{t}") for t in titles))

        async def fake_text(url):
            return rss
        cog._get_text = fake_text
        return cog, next(f for f in updates.FEEDS if f["key"] == "ios")

    def test_minor_regression_in_current_major_is_silent(self):
        cog, f = self._cog("iOS 27.2.1 (24B156)", "g-27.2.1",
                           ["iOS 27.2 (24B100)", "iOS 18.7.2 (22H1)"])
        ch = FlakyChannel()
        run(cog._run_feed(f, ch))
        self.assertEqual(ch.sent, [])
        self.assertEqual(cog.state["ios"]["label"], "iOS 27.2.1 (24B156)")

    def test_newer_minor_posts(self):
        cog, f = self._cog("iOS 27.2.1 (24B156)", "g-27.2.1",
                           ["iOS 27.3 (24C50)", "iOS 27.2.1 (24B156)"])
        ch = FlakyChannel()
        run(cog._run_feed(f, ch))
        self.assertEqual(ch.sent, ["**iOS 27.3 (24C50)**"])


class DeliveryHealthTests(unittest.TestCase):

    def test_post_failure_is_not_a_good_check(self):
        cog = make_cog({"f": {"id": "a0", "label": "old"}},
                       [[item("a1", "v1")]])
        run(cog._run_feed(feed(), FlakyChannel(fail_at=0)))
        entry = cog.health["f"]
        self.assertIsNone(entry["last_ok"])
        self.assertEqual(entry["fail_reason"], "post")
        self.assertIsNotNone(entry["first_fail"])

    def test_persistent_post_failure_alerts_with_post_cause(self):
        cog = make_cog({"f": {"id": "a0", "label": "old"}},
                       [[item("a1", "v1")]])
        long_ago = (datetime.now(timezone.utc)
                    - timedelta(hours=30)).isoformat()
        cog.health["f"] = {"last_ok": None, "last_fail": long_ago,
                           "first_fail": long_ago, "alerted": False}
        sent = []

        async def fake_audit(guild, text):
            sent.append(text)
        with mock.patch("core.audit", fake_audit):
            run(cog._run_feed(feed(), FlakyChannel(fail_at=0)))
        self.assertEqual(len(sent), 1)
        self.assertIn("posting to Discord keeps failing", sent[0])

    def test_delivered_post_is_a_good_check(self):
        cog = make_cog({"f": {"id": "a0", "label": "old"}},
                       [[item("a1", "v1")]])
        cog.health["f"] = {"last_ok": None, "last_fail": "x",
                           "first_fail": "x", "alerted": True,
                           "fail_reason": "post"}
        run(cog._run_feed(feed(), FlakyChannel()))
        entry = cog.health["f"]
        self.assertIsNotNone(entry["last_ok"])
        self.assertFalse(entry["alerted"])
        self.assertNotIn("fail_reason", entry)

    def test_fetch_failure_still_counts(self):
        cog = make_cog({"f": {"id": "a0", "label": "old"}}, [None])
        run(cog._run_feed(feed(), FlakyChannel()))
        self.assertEqual(cog.health["f"]["fail_reason"], "fetch")


class SeedAndPruneTests(unittest.TestCase):

    def test_seed_is_silent_and_records_ids(self):
        cog = make_cog({}, [[item("s2"), item("s1")]])
        ch = FlakyChannel()
        run(cog._run_feed(feed(), ch))
        self.assertEqual(ch.sent, [])
        self.assertEqual(cog.state["f:ids"], ["s2", "s1"])
        self.assertIsNotNone(cog.health["f"]["last_ok"])

    def test_load_keeps_ids_keys_and_prunes_orphans(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "state.json")
            with open(path, "w") as fh:
                json.dump({"ios": {"id": "x"}, "ios:ids": ["x"],
                           "epic-free:seen": [], "dead-feed": {}}, fh)
            with mock.patch.object(updates, "DATA_FILE", path):
                cog = updates.Updates.__new__(updates.Updates)
                data = cog._load()
        self.assertIn("ios:ids", data)
        self.assertIn("epic-free:seen", data)
        self.assertNotIn("dead-feed", data)


if __name__ == "__main__":
    unittest.main()
