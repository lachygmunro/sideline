"""DVarr-style both-team token matching (ResolverService)."""

from __future__ import annotations

import re

_NON_ALNUM = re.compile(r"[^a-z0-9]+")
_VS = (" vs ", " vs. ", " v ", " @ ", " x ", " - ", " – ")
_SESSION = {
    "race", "qualifying", "quali", "practice", "sprint", "prelims", "preliminary",
    "highlights", "replay", "preview", "live", "early", "main",
}


def tokens(s: str | None) -> set[str]:
    if not s:
        return set()
    n = _NON_ALNUM.sub(" ", s.lower())
    return {t for t in n.split() if len(t) > 1}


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


def ufc_match(prog: str | None, event_title: str) -> bool:
    """UFC cards: overlap on distinctive tokens (ufc + number, or two fighter surnames)."""
    ev = tokens(event_title)
    t = tokens(prog)
    if not ev or not t:
        return False
    skip = {"ufc", "fight", "night", "ppv", "prelims", "preliminary", "early", "main", "card", "live"}
    distinctive = {x for x in ev if x not in skip and (not x.isdigit() or len(x) >= 3)}
    if distinctive & t:
        return True
    nums = {x for x in ev if x.isdigit()}
    return bool(nums & t) and "ufc" in t
