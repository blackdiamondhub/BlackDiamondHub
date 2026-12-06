"""Registrable domains (eTLD+1) from the vendored Public Suffix List.

The list is ``data/public_suffix_list.dat`` (ICANN and PRIVATE sections,
MPL-2.0), fetched from publicsuffix.org by the monthly update PR
(``.github/workflows/psl-update.yml``); ``data/psl.json`` records where it
came from. Nothing here touches the network.

Names are the canonical A-label form from ``egress.names``; the list's
U-label rules are converted to A-labels when it is loaded.
"""
import functools
import hashlib
import json
from pathlib import Path

from . import names as N

DATA = Path(__file__).resolve().parent / "data"
LIST = DATA / "public_suffix_list.dat"
PROVENANCE = DATA / "psl.json"


def _alabel(rule):
    try:
        return rule.encode("idna").decode("ascii").lower()
    except UnicodeError:
        return rule.lower()


def parse(text):
    """(rules, wildcards, exceptions): sets of label tuples, last label first."""
    rules, wild, exc = set(), set(), set()
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        line = line.split()[0]
        target = rules
        if line.startswith("!"):
            target, line = exc, line[1:]
        elif line.startswith("*."):
            target, line = wild, line[2:]
        labels = tuple(reversed([_alabel(part) for part in line.split(".")]))
        target.add(labels)
    return frozenset(rules), frozenset(wild), frozenset(exc)


@functools.lru_cache(maxsize=1)
def _rules():
    return parse(LIST.read_text(encoding="utf-8"))


def suffix_len(labels, rules=None):
    """How many trailing labels of ``labels`` (last label first) are the public suffix."""
    exact, wild, exc = rules or _rules()
    best = 1  # the implicit "*" rule
    for n in range(1, len(labels) + 1):
        head = labels[:n]
        if head in exc:
            return n - 1
        if head in exact:
            best = max(best, n)
        if n >= 2 and head[:-1] in wild:
            best = max(best, n)
    return best


def registrable(host, rules=None):
    """The registrable domain of a canonical name, or None when the name is
    itself a public suffix (or isn't a name at all)."""
    if not host or host in N.SENTINELS or N.is_ip(host):
        return None
    labels = tuple(reversed(host.split(".")))
    n = suffix_len(labels, rules)
    if len(labels) <= n:
        return None
    return ".".join(reversed(labels[: n + 1]))


def domain_of(host, rules=None):
    """The row's grouping key on the card: the registrable domain; an IP keeps
    its address, a name that is itself a public suffix keeps the full name and
    the sentinels stay as they are."""
    if not host or host in N.SENTINELS or N.is_ip(host):
        return host
    return registrable(host, rules) or host


def provenance():
    try:
        return json.loads(PROVENANCE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def list_sha256():
    return hashlib.sha256(LIST.read_bytes()).hexdigest()
