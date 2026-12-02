"""Watch cog: restore-seen.json is written only when something changed
(2026-12-02 - it used to be rewritten every 2-minute cycle).

Run from the repo root:  python -m unittest discover -s tests -v
"""

import asyncio
import os
import sys
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from cogs import watch  # noqa: E402

LINE = ("2026-11-29T10:00:33+00:00 PASS backup=potofgreed-config-2026-11-29"
        ".tar.gz age_h=7 service=uptime-kuma http=302")


def make(lines, seen):
    w = watch.Watch.__new__(watch.Watch)
    w._restore_seen = seen
    w.saves = 0
    w.alerts = []

    def save():
        w.saves += 1
    w._save_restore_seen = save
    w._restore_lines = lambda: list(lines)

    async def audit(guild, text):
        w.alerts.append(text)
    w._audit = audit
    return w


class RestoreSeenTests(unittest.TestCase):

    def test_no_new_lines_means_no_write(self):
        w = make([LINE, LINE], seen=2)
        for _ in range(5):
            asyncio.run(w._announce_restore_results())
        self.assertEqual(w.saves, 0)
        self.assertEqual(w.alerts, [])

    def test_new_line_announces_and_writes_once(self):
        w = make([LINE, LINE], seen=1)
        asyncio.run(w._announce_restore_results())
        asyncio.run(w._announce_restore_results())
        self.assertEqual(w.saves, 1)
        self.assertEqual(len(w.alerts), 1)
        self.assertIn("Restore test PASSED", w.alerts[0])


if __name__ == "__main__":
    unittest.main()
