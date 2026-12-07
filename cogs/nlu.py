"""Plain-English understanding for VicBot (2026-12-07) - stdlib only.

Victor's ask: talk to the bot normally - no exact commands, quotes or
magic words - and when it is unsure, it ASKS before doing anything.
No AI and no network: this is typo correction (difflib + swapped
letters), synonym rewriting, intent routing and slot extraction (who /
which channel / which song / which show), as pure functions with no
discord import so every rule is unit-tested (tests/test_nlu.py).

What this module never does: pick a guess and act on it. It returns
what it read (and what it corrected); the callers (cogs/assistant.py,
cogs/admin.py) ask when a detail is missing, and anything destructive
still goes through the admin Confirm card.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Optional

SIMILARITY = 0.75  # difflib ratio a typo needs to be corrected

# Every word the admin parser (cogs/admin.py) keys on.
ADMIN_VOCAB = frozenset("""
create make add category categories channel text voice private admin called
named give grant let access into remove revoke kick take from lock read only
announcement unlock hide public rename topic slowmode delete nuke disconnect
call move ban untimeout unmute timeout lift mute strip role rights demote
promote assign purge clear message messages chat last under for day days hour
hours hrs min mins minute minutes
""".split())

# Words that pick a music / media / basic command.
COMMAND_VOCAB = frozenset("""
play skip pause resume unpause stop leave queue playing song songs music next
panel status updates update help request download season episode movie series
show film
""".split())

VOCAB = ADMIN_VOCAB | COMMAND_VOCAB
_FUZZY_TARGETS = sorted(w for w in VOCAB if len(w) >= 4)
_SWAP_TARGETS = sorted(w for w in VOCAB if len(w) >= 3)

# Correctly spelled everyday words that sit within 75% of a vocabulary
# word ("that" ~ "chat", "more" ~ "move", "rule" ~ "role"). They are
# never "corrected" - correct input must read exactly as typed.
NEVER_CORRECT = frozenset("""
all also and any are back ball band bank bat bay bed bell best bike bill bit
blue boat body bold book born boss both box boys but buy cake calm came can
cant card care case cast cat chair chill clay clean clips close cold cool cost
could cute dad dark date dead deal dear did die dog done door down dream drop
each east easy else even ever face fact fair fall far fast fear feel feet fell
felt file fill find fine fire fish five flat flow food foot form four free
friend fun game games gave get girl goal gold gone good got great green guy
had hair half hall hand hard has hate have head hear heat held hell help her
here hers hey hide high hill him his hit hold hole home hope host hot how huge
idea ill into its job join joke just keep kept kid kids kill kind king knew
know lady lake land lane late lay lead left less life lift like line link list
live lock long look lord lose lost lot loud love low luck made mail main mall
man many mark mass may meal mean meet men mike mind mine miss mode mom moon
more most move movie much must name near neat neck need new news nice nick
night nine none nor note now odd off old once one open our out over own page
paid pain pair part pass past path pay peak pick plan planning player please
plus poll pool poor post pull push put race rain rank rate real red rest rich
ride right ring rise risk road rock role room rose rule run safe said sake
sale same save saw say sea seat see seek seem seen self sell send set she shop
shot show sick side sign site size skin slow small snow some son soon sort
soul spot star stay step still such suit sure take tale talk tall task team
tell ten than that the them then they thing this thread three tile time tiny
told tone too took top tour town toy tree trip true try turn two type unit
upon used user very view vote wait wake walk wall want war warm was wash way
week well went were west what when who whom why wide wife will win wind wise
wish with wolf won wood word wore work yeah year yes yet you young your yours
today tonight change chance cell clearly fail firm house least level market
ready series serious service sing strong test chill clip
""".split())

# Correction stops after these words: what follows is free text (a
# channel name, a song, a show) and must reach the parser exactly as
# typed. "rename"/"topic" switch to free text after their "to".
_FREE_TEXT_AFTER = frozenset({"called", "named", "titled", "play", "request",
                              "download", "watch", "hear", "listen"})
_FREE_TEXT_AFTER_TO = frozenset({"rename", "topic"})

_TOKEN = re.compile(r"\S+")
_CORE = re.compile(r"^([^A-Za-z]*)([A-Za-z]+)([^A-Za-z]*)$")


def _swapped(word: str) -> Optional[str]:
    """A vocabulary word this one becomes by swapping two neighbouring
    letters ("bna" -> "ban") - difflib scores short swaps too low."""
    for target in _SWAP_TARGETS:
        if len(target) != len(word) or target == word:
            continue
        diff = [i for i, (a, b) in enumerate(zip(word, target)) if a != b]
        if len(diff) == 2 and diff[1] == diff[0] + 1 \
                and word[diff[0]] == target[diff[1]] \
                and word[diff[1]] == target[diff[0]]:
            return target
    return None


def guess_word(word: str) -> Optional[str]:
    """The vocabulary word a misspelled word most likely is, or None."""
    word = word.lower()
    if len(word) < 3 or word in VOCAB or word in NEVER_CORRECT:
        return None
    hit = _swapped(word)
    if hit:
        return hit
    if len(word) < 4:
        return None
    # Same first letter: real typos keep it (kcik, creat, chanel, privte,
    # timout), while most everyday look-alikes don't (cause/pause,
    # reason/season, strong/song, success/access).
    targets = [t for t in _FUZZY_TARGETS if t[0] == word[0]]
    best = difflib.get_close_matches(word, targets, n=1, cutoff=SIMILARITY)
    return best[0] if best else None


@dataclass
class Reading:
    """One message, as typed and as corrected (token for token)."""
    text: str
    tokens: list = field(default_factory=list)  # as typed
    fixed: list = field(default_factory=list)   # corrected, same length
    fixes: list = field(default_factory=list)   # [(typed, read as)]

    @property
    def corrected(self) -> str:
        return " ".join(self.fixed)

    def words(self) -> list:
        """Corrected tokens, lowercase, punctuation stripped."""
        return [re.sub(r"[^a-z0-9#@<>'-]", "", t.lower()) for t in self.fixed]

    def fixes_note(self) -> str:
        if not self.fixes:
            return ""
        return "(read " + ", ".join(f"{a} as {b}" for a, b in self.fixes) + ")"


def correct_typos(text: str, protected=frozenset()) -> Reading:
    """Correct misspelled command words, leave everything else alone.

    Never touched: @/# mentions, words of 3 letters or fewer (except a
    swapped-letter vocabulary word like "bna"), vocabulary words,
    everyday words (NEVER_CORRECT), any word in `protected` (member,
    role and channel names of the server), and free text after
    "called"/"named"/"play"/... (and after "to" in rename/topic)."""
    reading = Reading(text=text)
    free_text = False
    free_after_to = False
    for m in _TOKEN.finditer(text):
        tok = m.group(0)
        new = tok
        core = _CORE.match(tok)
        low = core.group(2).lower() if core else tok.lower()
        if core and not free_text and not any(c in core.group(1) for c in "@#<"):
            if low not in protected:
                guess = guess_word(low)
                if guess:
                    new = core.group(1) + guess + core.group(3)
                    reading.fixes.append((core.group(2), guess))
                    low = guess
        reading.tokens.append(tok)
        reading.fixed.append(new)
        if low in _FREE_TEXT_AFTER:
            free_text = True
        elif low in _FREE_TEXT_AFTER_TO:
            free_after_to = True
        elif free_after_to and low == "to":
            free_text = True
    return reading


def name_tokens(names) -> set:
    """Lowercase word pieces of server names - protected from correction."""
    out = set()
    for name in names:
        for piece in re.split(r"[^a-z0-9]+", (name or "").lower()):
            if piece:
                out.add(piece)
    return out


# ---------------- admin synonyms ----------------

_ADMIN_SYNONYMS = [
    (r"\bremove\s+(.+?)\s+from\s+(?:the\s+|this\s+)?server\b", r"kick \1"),
    (r"\b(?:get|kick|throw|pull)\s+(.+?)\s+(?:out\s+of|off(?:\s+of)?)\s+"
     r"(?:the\s+)?(?:vc|voice\s+chat|voice|call)\b", r"disconnect \1"),
    (r"\b(?:boot|yeet|get\s+rid\s+of|throw\s+out|kick\s+out)\b", "kick"),
    (r"\b(?:permaban|perma-ban|perm\s+ban|banish)\b", "ban"),
    (r"\bshut\s+(\S+)\s+up\b", r"timeout \1"),
    (r"\b(?:silence|shush)\b", "timeout"),
    (r"\b(?:unsilence|unshush)\b", "untimeout"),
    (r"\b(?:drag|pull)\s+(.+?)\s+(?:to|into|over\s+to)\b", r"move \1 to"),
    (r"\b(?:lock\s+down|lockdown)\b", "lock"),
    (r"\breopen\b", "unlock"),
    (r"\btake\s+away\b", "remove"),
    (r"\b(?:wipe|clean\s+up)\b(?=.*\b(?:messages?|chat)\b)", "purge"),
    (r"\b(?:set\s+up|spin\s+up|open\s+up|open|start|build)\b"
     r"(?=.*\b(?:channel|category|vc)\b)", "create"),
]


def admin_synonyms(text: str) -> str:
    """Rewrite everyday phrasings into the words the admin parser knows
    ("boot Marcus" -> "kick Marcus"). Only phrasings the parser could
    not read before are rewritten, so correct old input is unchanged."""
    out = text
    for pattern, repl in _ADMIN_SYNONYMS:
        out = re.sub(pattern, repl, out, flags=re.IGNORECASE)
    low = out.lower()
    if re.search(r"\bnew\b.*\b(?:channel|category|vc)\b", low) \
            and not re.search(r"\b(?:create|make|add)\b", low):
        out = "create " + out
    return out


_NOT_A_NAME = frozenset({"me", "us", "him", "her", "them", "my", "our", "you",
                         "everyone", "everybody", "the", "a", "an", "new",
                         "text", "voice", "private", "public", "this", "that",
                         "it", "admins", "admin", "mods"})


def guess_channel_name(text: str) -> Optional[str]:
    """A new channel's name when it was not given as "called X":
    "make a clips channel", "create channel clips", "new channel for
    clips". None when unsure (the caller then asks)."""
    low = text.lower()
    patterns = (
        r"\b(?:create|make|add)\s+(?:a\s+|an\s+|new\s+|the\s+)*"
        r"(?:(?:text|voice|private)\s+)*channel\s+(?:for\s+)?([a-z0-9][\w-]*)",
        r"\b(?:create|make|add)\s+(?:a\s+|an\s+|new\s+|the\s+)*([a-z0-9][\w-]*)\s+"
        r"(?:(?:text|voice|private)\s+)*channel\b",
    )
    for pattern in patterns:
        m = re.search(pattern, low)
        if m and m.group(1) not in _NOT_A_NAME and m.group(1) not in ADMIN_VOCAB:
            return m.group(1)
    return None


# Admin verbs, for "I got the action but not the detail" questions.
MEMBER_VERBS = {
    "kick": "kick", "ban": "ban", "timeout": "time out", "mute": "time out",
    "untimeout": "lift the timeout on", "unmute": "lift the timeout on",
    "disconnect": "disconnect", "dc": "disconnect", "move": "move",
    "promote": "give a role to", "demote": "take a role from",
}
CHANNEL_VERBS = {
    "lock": "lock", "unlock": "unlock", "rename": "rename",
    "topic": "set the topic of", "slowmode": "set slowmode on",
    "delete": "delete", "nuke": "delete", "hide": "hide",
}
UNSUPPORTED = {"unban": "unban people", "warn": "warn people",
               "nickname": "change nicknames", "nick": "change nicknames"}


def admin_verb(text: str) -> Optional[tuple]:
    """(kind, verb) for the first admin verb in the text: kind is
    "member", "channel", "create" or "unsupported"."""
    low = text.lower()
    for word in re.findall(r"[a-z-]+", low):
        if word in UNSUPPORTED:
            return "unsupported", word
        if word in MEMBER_VERBS:
            return "member", word
        if word in CHANNEL_VERBS:
            return "channel", word
    if re.search(r"\b(?:create|make|add)\b", low) and re.search(r"\b(?:channel|categor\w*|vc)\b", low):
        return "create", "create"
    if re.search(r"\b(?:give|grant|add|let|assign)\b", low) and re.search(r"\b(?:role|access|admin|rights)\b", low):
        return "member", "give"
    if re.search(r"\b(?:remove|revoke|take|strip)\b", low) and re.search(r"\b(?:role|access|admin|rights)\b", low):
        return "member", "remove"
    if re.search(r"\b(?:purge|clear)\b", low):
        return "channel", "purge"
    if re.search(r"\b(?:private|public|read-only|read\s+only)\b", low):
        return "channel", "private" if "private" in low else "lock"
    return None


# ---------------- routing: music / media / basic ----------------

_POLITE = frozenset("""
hey yo hi hello ok okay please pls plz can could would will you u go ahead and
now just kindly bot vicbot housebot i want wanna need to me us lets let's yo
quick real quickly also then so
""".split())

_PLAY_HEADS = (("put", "on"), ("throw", "on"), ("listen", "to"), ("queue", "up"),
               ("play",), ("spin",), ("blast",), ("hear",))
_MEDIA_HEADS = ("request", "download", "get", "grab", "fetch", "find", "add",
                "watch", "snag")
_MEDIA_NOUNS = frozenset({"show", "shows", "movie", "movies", "film", "series",
                          "season", "seasons", "episode", "episodes", "tv",
                          "anime", "documentary", "doc"})
_VAGUE_SONG = frozenset({"", "music", "something", "anything", "a song",
                         "some music", "songs", "tunes", "a track", "some songs",
                         "some tunes", "a banger", "something good"})
_SONG_FILLER_LEAD = re.compile(
    r"^(?:(?:some|the|a|an|me|us|song|songs|track|tune|music|by|called|named)\b\s*)+",
    re.IGNORECASE)
_TRAILING_FILLER = re.compile(
    r"(?:\s+(?:please|pls|plz|thanks|thx|for\s+me|for\s+us|rn|right\s+now|now|"
    r"in\s+(?:the\s+)?(?:vc|call|voice(?:\s+chat)?)|on\s+(?:jellyfin|plex|the\s+server|sonarr|radarr)|"
    r"to\s+(?:jellyfin|plex|the\s+server|sonarr|radarr)))+[\s?!.]*$",
    re.IGNORECASE)


@dataclass
class Intent:
    """What a message asks for. `slot` is the free-text part (song, show)
    exactly as typed; `ask` is a question to send INSTEAD of acting."""
    kind: str                      # "music" | "media" | "basic"
    name: str                      # command name: play, skip, status, request...
    slot: str = ""
    ask: Optional[str] = None
    media_kind: Optional[str] = None   # "tv" | "movie" | None (both)


def _strip_polite(words: list) -> int:
    i = 0
    while i < len(words) and words[i] in _POLITE:
        i += 1
    return i


def _after(reading: Reading, index: int) -> str:
    """Original (as typed) text after token `index`, trailing filler cut."""
    rest = " ".join(reading.tokens[index:]).strip()
    rest = _TRAILING_FILLER.sub("", rest).strip(" ?!.,")
    return rest


def song_query(raw: str) -> str:
    return _SONG_FILLER_LEAD.sub("", raw).strip(" ?!.,")


_ORDINALS = {w: i for i, w in enumerate(
    "first second third fourth fifth sixth seventh eighth ninth tenth eleventh twelfth".split(), 1)}
_NUMBER_WORDS = {w: i for i, w in enumerate(
    "one two three four five six seven eight nine ten eleven twelve".split(), 1)}


def media_query(raw: str) -> tuple:
    """(query for media.parse_request, media kind, question or None).

    Pulls the title and season / episode out of everyday phrasing:
    "the second season of severance" -> "severance season 2". A vague
    season ("the new season") is a question, never a guess."""
    text = " " + raw.strip(" ?!.,") + " "
    low = text.lower()
    kind = None
    if re.search(r"\b(?:movie|movies|film|documentary|doc)\b", low):
        kind = "movie"
    if re.search(r"\b(?:show|shows|series|tv|season|seasons|episode|episodes|anime)\b", low):
        kind = "tv" if kind is None else None   # both named = unsure, search both
    vague = re.search(r"\b(?:the\s+)?(?:new|newest|latest|last|next|recent|current)\s+"
                      r"(?:season|episode|ep)\b(?:\s+of)?", text, re.IGNORECASE)
    if vague:
        # Which season "the new one" is depends on the show - ask, but
        # keep the title so the answer only has to be the season.
        text = text[:vague.start()] + " " + text[vague.end():]
        title, _kind, ask = media_query(text)
        return title, "tv", ask or ("Which season of **" + title + "** do you want? "
                                    "Reply with a number like `2`, an episode like "
                                    "`S02E03`, or `whole show`.")

    season = episode = None
    def num(s):
        s = s.lower()
        return int(s) if s.isdigit() else _ORDINALS.get(s) or _NUMBER_WORDS.get(s)
    numw = r"(\d{1,3}|" + "|".join(list(_ORDINALS) + list(_NUMBER_WORDS)) + ")"
    patterns = [
        (rf"\bs(\d{{1,2}})\s*e(\d{{1,3}})\b", "se"),
        (rf"\bepisode\s+{numw}\s+of\s+(?:the\s+)?season\s+{numw}\b", "es"),
        (rf"\bseason\s+{numw},?\s+(?:episode|ep)\s+{numw}\b", "se"),
        (rf"\b(?:the\s+)?{numw}\s+season\b", "s"),
        (rf"\bseason\s+{numw}\b", "s"),
        (rf"\bs(\d{{1,2}})\b", "s"),
    ]
    for pattern, shape in patterns:
        m = re.search(pattern, text, re.IGNORECASE)
        if m:
            if shape == "se":
                season, episode = num(m.group(1)), num(m.group(2))
            elif shape == "es":
                episode, season = num(m.group(1)), num(m.group(2))
            else:
                season = num(m.group(1))
            text = text[:m.start()] + " " + text[m.end():]
            break
    text = re.sub(r"\b(?:all\s+(?:the\s+)?seasons|the\s+whole\s+(?:show|series|thing)|"
                  r"the\s+entire\s+(?:show|series)|every\s+season)\b", " ", text,
                  flags=re.IGNORECASE)
    year = None
    m = re.search(r"(\(|\bfrom\s+|\bthe\s+)?\b((?:19|20)\d{2})\)?(\s+(?:one|version))?\s*$",
                  text.strip(), re.IGNORECASE)
    if m and text.strip()[:m.start()].strip():
        explicit = bool(m.group(1) or m.group(3))
        # "Blade Runner 2049" is a title, not a year: a bare trailing
        # number only counts if it is not in the future.
        if explicit or int(m.group(2)) <= datetime.now().year + 1:
            year = m.group(2)
            text = text.strip()[:m.start()]
    # Leading wrapper words around the title. "the" only goes when it
    # introduces a wrapper ("the movie Dune"), so "The Boys" keeps it.
    text = re.sub(r"^\s*(?:me|us)\b\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\s*(?:(?:the|a|an)\s+)?(?:new\s+)?(?:tv\s+show|show|series|"
                  r"movie|film|anime|documentary|doc)\b\s*", "", text, flags=re.IGNORECASE)
    text = re.sub(r"^\s*(?:(?:called|named|titled|of|for)\b\s*)+", "",
                  text, flags=re.IGNORECASE)
    text = re.sub(r"(?:\s+(?:of|from|the|tv|show|series|movie|film|for\s+me|"
                  r"please|pls|on\s+jellyfin|on\s+plex))+\s*$", "",
                  text, flags=re.IGNORECASE)
    title = " ".join(text.split()).strip(" ?!.,")
    if not title:
        return "", kind, "What should I request - which show or movie?"
    query = title
    if year:
        query += f" ({year})"
    if season is not None and episode is not None:
        query += f" S{season:02d}E{episode:02d}"
        kind = "tv"
    elif season is not None:
        query += f" season {season}"
        kind = "tv"
    return query, kind, None


def season_answer(title: str, answer: str) -> Optional[str]:
    """Query for a reply to "which season?": "2" / "season 2" / "S02E03"
    / "whole show". None if the reply is still unclear."""
    low = answer.lower().strip(" ?!.,")
    m = re.search(r"\bs(\d{1,2})\s*e(\d{1,3})\b", low)
    if m:
        return f"{title} S{int(m.group(1)):02d}E{int(m.group(2)):02d}"
    if re.search(r"\b(?:whole|all|entire|every|everything|full)\b", low):
        return title
    m = re.search(r"\b(\d{1,2})\b", low)
    if m:
        return f"{title} season {int(m.group(1))}"
    for word, n in {**_ORDINALS, **_NUMBER_WORDS}.items():
        if re.search(rf"\b{word}\b", low):
            return f"{title} season {n}"
    return None


def route(reading: Reading) -> Optional[Intent]:
    """Music / media / basic intent from the head of the message (after
    "hey", "can you", "please"...). None = not one of those (the caller
    tries the admin parser next)."""
    words = reading.words()
    i = _strip_polite(words)
    head = words[i:]
    if not head:
        return None
    low = " ".join(head)
    w0 = head[0]

    # --- music ---
    for phrase in _PLAY_HEADS:
        if tuple(head[:len(phrase)]) == phrase:
            slot = song_query(_after(reading, i + len(phrase)))
            if slot.lower() in _VAGUE_SONG:
                return Intent("music", "play", ask="What should I play? Reply with a song, artist or link.")
            return Intent("music", "play", slot=slot)
    if w0 == "add" and re.search(r"\bto\s+(?:the\s+)?(?:queue|playlist)\s*$", low):
        raw = re.sub(r"\s+to\s+(?:the\s+)?(?:queue|playlist)\s*[?!.]*$", "",
                     _after(reading, i + 1), flags=re.IGNORECASE)
        slot = song_query(raw)
        if slot.lower() in _VAGUE_SONG:
            return Intent("music", "play", ask="What should I add to the queue?")
        return Intent("music", "play", slot=slot)
    if w0 == "queue":
        slot = song_query(_after(reading, i + 1))
        if slot and slot.lower() not in {"please", "pls"}:
            return Intent("music", "play", slot=slot)
        return Intent("music", "queue")
    if w0 in {"skip", "next"} or re.match(r"(?:next|skip)\s+(?:song|track|one)", low):
        return Intent("music", "skip")
    if w0 in {"pause", "hold"}:
        return Intent("music", "pause")
    if w0 in {"resume", "unpause", "continue"} or low.startswith("keep playing"):
        return Intent("music", "resume")
    if w0 == "stop" and not re.search(r"\b(?:kick|ban|timeout|mute)\b", low):
        return Intent("music", "stop")
    if w0 == "leave" or re.match(r"(?:get\s+out|go\s+away|bye\b|disconnect\s+yourself|"
                                 r"leave\s+the\s+(?:call|vc|voice))", low):
        return Intent("music", "leave")
    if w0 in {"np", "panel", "controls"}:
        return Intent("music", "panel" if w0 in {"panel", "controls"} else "np")
    if re.search(r"\b(?:what'?s|what\s+is|whats)\s+(?:this\s+song|playing|on)\b|"
                 r"\bnow\s+playing\b|\bcurrent\s+song\b|\bwhat\s+song\b", low):
        return Intent("music", "np")
    if re.search(r"\b(?:what'?s|whats|what\s+is)\s+(?:next|queued|in\s+the\s+queue)\b|"
                 r"\b(?:show|see)\s+(?:me\s+)?(?:the\s+)?queue\b", low):
        return Intent("music", "queue")

    # --- basic ---
    if w0 in {"help", "commands"} or re.search(r"\bwhat\s+can\s+you\s+do\b|\bhow\s+do\s+i\s+use\b", low):
        return Intent("basic", "help")
    if w0 in {"status", "health"} or re.search(
            r"\b(?:is|are)\s+(?:everything|the\s+servers?|services|jellyfin|the\s+dashboard|"
            r"potofgreed)\s+(?:up|down|ok|okay|alive|running|working)\b|\bserver\s+status\b", low):
        return Intent("basic", "status")
    if w0 in {"updates", "update", "patches"} or re.search(
            r"\b(?:any|new|latest)\s+(?:game\s+)?(?:updates|patches|patch\s+notes)\b|"
            r"\bfree\s+games\b|\bpatch\s+notes\b", low):
        return Intent("basic", "updates")

    # --- media ---
    if w0 in _MEDIA_HEADS:
        rest_words = set(head[1:])
        is_media = w0 in {"request", "download", "watch", "snag"} \
            or bool(rest_words & _MEDIA_NOUNS) \
            or (len(head) > 1 and head[1] in {"me", "us"})
        if w0 == "add" and not (rest_words & _MEDIA_NOUNS):
            is_media = False          # "add Marcus to #x" is admin
        if is_media:
            query, kind, ask = media_query(_after(reading, i + 1))
            return Intent("media", "request", slot=query, ask=ask, media_kind=kind)
    m = re.match(r"(?:i\s+)?(?:want|wanna|would\s+like)\s+(?:to\s+)?(?:watch|see)\s+", low)
    if m:
        query, kind, ask = media_query(_after(reading, i + len(m.group(0).split())))
        return Intent("media", "request", slot=query, ask=ask, media_kind=kind)
    return None


def understood_bits(reading: Reading) -> list:
    """Command words recognised anywhere in the message (for the
    "here's what I did understand" reply)."""
    seen = []
    for w in reading.words():
        if w in VOCAB and w not in {"for", "from", "into", "under", "read", "only",
                                    "text", "last", "let", "take", "call"} \
                and w not in seen:
            seen.append(w)
    return seen


def suggest_command(word: str, names) -> Optional[str]:
    """Closest real command for a mistyped !word ("paly" -> "play")."""
    word = word.lower()
    names = sorted(set(names))
    for target in names:
        if len(target) == len(word) and target != word:
            diff = [i for i, (a, b) in enumerate(zip(word, target)) if a != b]
            if len(diff) == 2 and diff[1] == diff[0] + 1 \
                    and word[diff[0]] == target[diff[1]] and word[diff[1]] == target[diff[0]]:
                return target
    best = difflib.get_close_matches(word, names, n=1, cutoff=SIMILARITY)
    return best[0] if best else None
