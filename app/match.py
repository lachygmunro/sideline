"""DVarr-style both-team token matching (ResolverService)."""

from __future__ import annotations

import re
import unicodedata

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_VS = (" vs ", " vs. ", " v ", " @ ", " x ", " - ", " – ")
_SESSION = {
    "race", "qualifying", "quali", "practice", "sprint", "prelims", "preliminary",
    "highlights", "replay", "preview", "live", "early", "main",
}


def fold(s: str | None) -> str:
    if not s:
        return ""
    n = unicodedata.normalize("NFKD", s)
    return "".join(c for c in n if not unicodedata.combining(c))


def tokens(s: str | None) -> set[str]:
    if not s:
        return set()
    n = _NON_ALNUM.sub(" ", fold(s).lower())
    return {t for t in n.split() if len(t) > 1}


_UFC_SKIP = {
    "ufc", "fight", "night", "ppv", "prelims", "preliminary", "early", "main",
    "card", "live", "vs",
}


def ufc_fingerprint(title: str | None) -> frozenset[str] | None:
    names = frozenset(x for x in tokens(title) - _UFC_SKIP if not x.isdigit())
    return names if len(names) >= 2 else None


def event_sides(title: str | None) -> tuple[set[str], set[str]]:
    if not title:
        return set(), set()
    for sep in _VS:
        i = title.lower().find(sep)
        if i <= 0 or i + len(sep) >= len(title):
            continue
        a = tokens(title[:i])
        b = tokens(title[i + len(sep) :])
        if not a or not b:
            continue
        dash = sep.strip() in ("-", "–")
        if dash and (b <= _SESSION or a <= _SESSION or all(t.isdigit() for t in b)):
            continue
        return a, b
    t = tokens(title)
    return t, t


def shows_both_teams(prog: str | None, side_a: set[str], side_b: set[str]) -> bool:
    if not side_a and not side_b:
        return False
    t = tokens(prog)
    if not t:
        return False
    if side_a is side_b or side_a == side_b:
        return bool(side_a & t)
    unique_a, unique_b = side_a - side_b, side_b - side_a
    return bool(unique_a & t) and bool(unique_b & t)


def similarity(a: str | None, b: str | None) -> float:
    ta, tb = tokens(a), tokens(b)
    if not ta or not tb:
        return 0.0
    inter = len(ta & tb)
    union = len(ta | tb)
    return inter / union if union else 0.0


def event_similarity(prog: str | None, event_title: str | None, side_a: set[str], side_b: set[str]) -> float:
    plain = similarity(prog, event_title)
    if side_a is side_b or side_a == side_b:
        return plain
    shared = side_a & side_b
    if not shared:
        return plain
    ta, tb = tokens(prog) - shared, tokens(event_title) - shared
    if not ta or not tb:
        return plain
    inter = len(ta & tb)
    union = len(ta | tb)
    stripped = inter / union if union else 0.0
    return max(plain, stripped)


def side_coverage(prog: str | None, side_a: set[str], side_b: set[str]) -> int:
    t = tokens(prog)
    sides = set(side_a) | set(side_b)
    return sum(1 for tok in sides if tok in t)


def score_blob(blob: str, event_title: str, sport: str, side_a: set[str], side_b: set[str]) -> tuple:
    if sport == "ufc":
        hit = 1 if ufc_match(blob, event_title) else 0
        return (hit, similarity(blob, event_title))
    both = 1 if shows_both_teams(blob, side_a, side_b) else 0
    return (both, side_coverage(blob, side_a, side_b), event_similarity(blob, event_title, side_a, side_b))


def ufc_match(prog: str | None, event_title: str) -> bool:
    """UFC: 'UFC' + event number, or both fighter surnames. Never match on vs/fight/night alone."""
    ev = tokens(event_title)
    t = tokens(prog)
    if not ev or not t:
        return False
    other = {"one", "gfl", "bellator", "pfl", "boxing", "fury", "joshua", "glory"}
    if other & t and "ufc" not in t:
        return False
    skip = _UFC_SKIP | {"event", "et", "utc", "pm", "am", "prelim", "pie", "per", "view"}
    names = {x for x in ev if x not in skip and not x.isdigit()}
    nums = {x for x in ev if x.isdigit() and len(x) >= 3}
    overlap = names & t
    if len(overlap) >= 2:
        return True
    if nums & t and "ufc" in t:
        return True
    return "ufc" in t and bool(overlap)
