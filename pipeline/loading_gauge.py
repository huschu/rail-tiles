"""
A way's loading gauge and which profiles fit which, from loading_gauge.json.

The tag names the profile a line is cleared for. `admits` answers whether a
vehicle built to one profile fits a line cleared for another: yes, no, or
unknown. Unknown is the answer for every pair the table does not list, which
is every pair across families and every value the table does not name.

The table compares profiles and nothing else. Whether a train can use a line
also depends on its track gauge and on the line being in service, which a
client reads from `gauge_mm` and `lifecycle`.
"""
import json
import os
import re


def load():
    with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "loading_gauge.json")) as f:
        return json.load(f)


TABLE = load()
_ADMITS = {k: frozenset(v) for k, v in TABLE["admits"].items()}
_REJECTS = {k: frozenset(v) for k, v in TABLE["rejects"].items()}
_RANKED = frozenset(_ADMITS) | frozenset(_REJECTS)
_SPELLINGS = {k.upper(): v for k, v in TABLE["aliases"].items()} | {c.upper(): c for c in _RANKED}


def code(raw):
    """The profile a loading_gauge value names, or None. Spellings of one
    profile share a code, in any case. A list of ranked profiles is the one
    that admits the others. Any other value stays as tagged."""
    if not raw:
        return None
    v = " ".join(str(raw).split())
    codes = {_SPELLINGS.get(x.strip().upper()) for x in re.split("[;,]", v) if x.strip()}
    if None not in codes:
        for c in codes:
            if all(admits(c, d) for d in codes):
                return c
    return v or None


def admits(track, vehicle):
    """True when a vehicle of profile `vehicle` fits a line cleared for
    `track`, False when it does not, None when the table does not say."""
    if track == vehicle or vehicle in _ADMITS.get(track, ()):
        return True
    if vehicle in _REJECTS.get(track, ()):
        return False
    return None


def narrowed(base, others):
    """`base` after meeting each of `others` on the same line: a profile
    `base` admits replaces it, two that reject each other leave None, and one
    the table cannot rank against it changes nothing."""
    for o in others:
        fits = admits(base, o)
        if fits:
            base = o
        elif fits is False and admits(o, base) is False:
            return None
    return base


def shared(own, others):
    """The profile of one drawn track that stands for several: `own`
    narrowed by the tracks beside it, or theirs when it has none."""
    others = [o for o in others if o]
    if own is None and others:
        own = others[0]
    return narrowed(own, others)
