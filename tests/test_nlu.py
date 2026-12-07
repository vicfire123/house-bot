"""Plain-English rules (cogs/nlu.py, 2026-12-07) - pure functions.

Run from the repo root:  python -m unittest discover -s tests -v
"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from cogs import nlu  # noqa: E402

# The admin help examples - correctly spelled input must read exactly
# as typed (no correction, nothing rewritten).
OLD_EXAMPLES = [
    "kick Marcus", "ban Marcus", "timeout Marcus for 10 minutes",
    "lift the timeout on Marcus", "disconnect Marcus", "move Marcus to Lounge",
    "give admin rights to Marcus", "remove the Mod role from Marcus",
    "purge the last 20 messages", "create a text channel called clips",
    "create a voice channel called Movie Night",
    "create a private channel called planning for me and @Marcus",
    "make #general read-only", "lock #memes", "unlock #memes",
    "give Marcus access to #planning", "remove Marcus from #planning",
    "rename #clips to highlights", "delete #old-channel",
]


class TypoTests(unittest.TestCase):
    def test_required_typos_are_corrected(self):
        for typed, meant in [("kcik", "kick"), ("creat", "create"), ("chanel", "channel"),
                             ("privte", "private"), ("timout", "timeout"), ("bna", "ban")]:
            with self.subTest(typed=typed):
                self.assertEqual(nlu.guess_word(typed), meant)

    def test_sentence_correction_and_card_note(self):
        r = nlu.correct_typos("kcik Marcus")
        self.assertEqual(r.corrected, "kick Marcus")
        self.assertEqual(r.fixes_note(), "(read kcik as kick)")
        r = nlu.correct_typos("creat a privte chanel called planning")
        self.assertEqual(r.corrected, "create a private channel called planning")
        self.assertEqual(r.fixes, [("creat", "create"), ("privte", "private"),
                                   ("chanel", "channel")])
        r = nlu.correct_typos("timout Marcus for 10 minuts")
        self.assertEqual(r.corrected, "timeout Marcus for 10 minutes")
        self.assertEqual(nlu.correct_typos("bna Marcus").corrected, "ban Marcus")

    def test_names_are_left_alone(self):
        for name in ("marcus", "planning", "Marcus", "Planning"):
            self.assertIsNone(nlu.guess_word(name), name)
        r = nlu.correct_typos("give marcus access to planning")
        self.assertEqual(r.fixes, [])

    def test_correct_input_is_untouched(self):
        for text in OLD_EXAMPLES:
            with self.subTest(text=text):
                r = nlu.correct_typos(text)
                self.assertEqual(r.fixes, [])
                self.assertEqual(r.corrected, text)

    def test_everyday_words_are_not_corrected(self):
        for word in ("that", "rule", "more", "all", "our", "your", "right",
                     "nick", "mark", "movie", "room", "talk", "list", "lost",
                     # found by a 900-word scan, 2026-12-07
                     "area", "cause", "cell", "chance", "change", "clearly", "fail",
                     "firm", "house", "learn", "least", "level", "market", "onto",
                     "ready", "reason", "relate", "republican", "serious", "service",
                     "sing", "strong", "success", "test", "yall"):
            self.assertIsNone(nlu.guess_word(word), word)

    def test_server_names_are_protected(self):
        # A member nicknamed "Kcik" is a name, not a typo of kick.
        r = nlu.correct_typos("ban Kcik", protected={"kcik"})
        self.assertEqual(r.corrected, "ban Kcik")

    def test_mentions_and_free_text_are_not_corrected(self):
        r = nlu.correct_typos("create a channel called chanel")
        self.assertEqual(r.corrected, "create a channel called chanel")
        r = nlu.correct_typos("renmae #clips to chanel")
        self.assertEqual(r.corrected, "rename #clips to chanel")
        r = nlu.correct_typos("kick <@123> @kcik")
        self.assertEqual(r.fixes, [])


class RouteTests(unittest.TestCase):
    def route(self, text):
        return nlu.route(nlu.correct_typos(text))

    def test_music(self):
        i = self.route("can you put on some drake")
        self.assertEqual((i.kind, i.name, i.slot), ("music", "play", "drake"))
        i = self.route("paly blinding lights please")
        self.assertEqual((i.name, i.slot), ("play", "blinding lights"))
        self.assertEqual(self.route("add despacito to the queue").slot, "despacito")
        self.assertEqual(self.route("skip this").name, "skip")
        self.assertEqual(self.route("what's playing?").name, "np")
        self.assertEqual(self.route("what's next").name, "queue")
        self.assertEqual(self.route("stop").name, "stop")

    def test_vague_song_asks(self):
        for text in ("play music", "play something", "play"):
            i = self.route(text)
            self.assertEqual(i.name, "play")
            self.assertTrue(i.ask, text)

    def test_basic(self):
        self.assertEqual(self.route("is everything up?").name, "status")
        self.assertEqual(self.route("any updates").name, "updates")
        self.assertEqual(self.route("what can you do").name, "help")

    def test_media(self):
        i = self.route("get me the boys season 2")
        self.assertEqual((i.kind, i.slot, i.media_kind), ("media", "the boys season 2", "tv"))
        i = self.route("download the second season of severance")
        self.assertEqual(i.slot, "severance season 2")
        self.assertEqual(self.route("request blade runner 2049").slot, "blade runner 2049")
        self.assertEqual(self.route("get me dune from 2021").slot, "dune (2021)")
        i = self.route("grab the movie dune")
        self.assertEqual((i.slot, i.media_kind), ("dune", "movie"))
        i = self.route("get me episode 4 of season 3 of the bear")
        self.assertEqual(i.slot, "the bear S03E04")

    def test_vague_season_asks_but_keeps_title(self):
        i = self.route("I want to watch the new season of the bear")
        self.assertTrue(i.ask)
        self.assertEqual(i.slot, "the bear")
        self.assertEqual(nlu.season_answer("the bear", "season 3"), "the bear season 3")
        self.assertEqual(nlu.season_answer("the bear", "S03E02"), "the bear S03E02")
        self.assertEqual(nlu.season_answer("the bear", "the whole show"), "the bear")
        self.assertIsNone(nlu.season_answer("the bear", "dunno"))

    def test_admin_is_not_routed_to_music_or_media(self):
        for text in ["kick Marcus", "add Marcus to #planning", "get rid of Marcus",
                     "give Marcus access to #planning", "boot marcus"] + OLD_EXAMPLES:
            self.assertIsNone(self.route(text), text)


class SynonymTests(unittest.TestCase):
    def test_everyday_admin_phrasings(self):
        cases = {
            "boot marcus": "kick marcus",
            "get rid of marcus": "kick marcus",
            "remove marcus from the server": "kick marcus",
            "shut marcus up for 5 minutes": "timeout marcus for 5 minutes",
            "get marcus out of vc": "disconnect marcus",
            "drag marcus to lounge": "move marcus to lounge",
            "lock down #memes": "lock #memes",
            "new channel called clips": "create new channel called clips",
        }
        for text, want in cases.items():
            self.assertEqual(nlu.admin_synonyms(text), want)

    def test_channel_name_without_called(self):
        self.assertEqual(nlu.guess_channel_name("make a clips channel"), "clips")
        self.assertEqual(nlu.guess_channel_name("create channel clips"), "clips")
        self.assertEqual(nlu.guess_channel_name("make a new channel for clips"), "clips")
        self.assertIsNone(nlu.guess_channel_name("make a channel for me"))
        self.assertIsNone(nlu.guess_channel_name("make a channel"))


class SuggestTests(unittest.TestCase):
    def test_command_typos(self):
        names = ["play", "skip", "status", "updates", "request", "queue", "help"]
        self.assertEqual(nlu.suggest_command("paly", names), "play")
        self.assertEqual(nlu.suggest_command("satus", names), "status")
        self.assertEqual(nlu.suggest_command("reqeust", names), "request")
        self.assertIsNone(nlu.suggest_command("hello", names))


if __name__ == "__main__":
    unittest.main()
