"""Refresh the vendored Public Suffix List (run by .github/workflows/psl-update.yml).

    python -m egress.psl_update [--preview FILE] [--baseline FILE]

Downloads ``public_suffix_list.dat`` and ``tests/test_psl.txt`` from
github.com/publicsuffix/list at its latest commit on main, rewrites
``egress/data/psl.json`` (commit, version line, sha256) and writes a Markdown
regrouping preview: the rules added and removed, and every domain in the
catalog's ``egress-baseline.json`` whose registrable domain changes. Exit 0
when the list changed, 3 when it is already current. Standard library only, so
CI runs it without installing the hub. Nothing in the hub calls this at runtime.
"""
import argparse
import hashlib
import json
import sys
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

from . import names as N
from . import psl

REPO = "publicsuffix/list"
API = f"https://api.github.com/repos/{REPO}/commits/main"
RAW = "https://raw.githubusercontent.com/" + REPO + "/{commit}/{path}"
BASELINE = "https://raw.githubusercontent.com/blackdiamondhub/bdh-app-catalog/main/egress-baseline.json"
UNCHANGED = 3


def _get(url, accept="*/*"):
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": "bdh-psl-update"})
    with urllib.request.urlopen(req, timeout=60) as resp:  # noqa: S310 - fixed https URLs
        return resp.read()


def version_of(text):
    for line in text.splitlines()[:40]:
        if line.startswith("// VERSION:"):
            return line.split(":", 1)[1].strip()
    return ""


def check_vectors(list_text, tests_text):
    """Run upstream's checkPublicSuffix() vectors against ``list_text``;
    returns how many were checked, or raises AssertionError."""
    import re

    check = re.compile(r"^checkPublicSuffix\((null|'[^']*'), (null|'[^']*')\);")
    rules = psl.parse(list_text)
    n = 0
    for line in tests_text.splitlines():
        m = check.match(line.strip())
        if not m:
            continue
        given, want = (None if a == "null" else a[1:-1] for a in m.groups())
        host = N.canonical_host(given) if given is not None else None
        got = psl.registrable(host, rules) if host else None
        expect = N.canonical_host(want) if want else None
        if got != expect:
            raise AssertionError(f"{given}: got {got}, want {expect}")
        n += 1
    if n < 50:
        raise AssertionError(f"only {n} vectors checked")
    return n


def _rule_lines(text):
    out = set()
    for raw in text.splitlines():
        line = raw.strip()
        if line and not line.startswith("//"):
            out.add(line.split()[0])
    return out


def preview(old_text, new_text, baseline):
    """Markdown: rules added/removed and baseline domains that regroup."""
    old_rules, new_rules = psl.parse(old_text), psl.parse(new_text)
    old_lines, new_lines = _rule_lines(old_text), _rule_lines(new_text)
    added, removed = sorted(new_lines - old_lines), sorted(old_lines - new_lines)
    moves = []
    for app_id, entry in sorted(((baseline or {}).get("apps") or {}).items()):
        for d in (entry or {}).get("domains") or []:
            host = N.canonical_host(d) if isinstance(d, str) else None
            if host is None:
                continue
            before, after = psl.domain_of(host, old_rules), psl.domain_of(host, new_rules)
            if before != after:
                moves.append((app_id, host, before, after))
    lines = [f"Rules added: {len(added)}, removed: {len(removed)}.", ""]
    for title, items in (("Added", added), ("Removed", removed)):
        if items:
            lines += [f"<details><summary>{title} ({len(items)})</summary>", "", "```"]
            lines += items[:500] + (["…"] if len(items) > 500 else []) + ["```", "</details>", ""]
    if baseline is None:
        lines.append("The catalog's egress-baseline.json couldn't be read, so regrouping wasn't checked.")
    elif not moves:
        lines.append("No baseline domain regroups.")
    else:
        lines += ["Baseline domains that regroup (each is treated as new for its app once, and inherits",
                  "`catalog` status where the old grouping was listed):", "",
                  "| App | Name | Before | After |", "|---|---|---|---|"]
        lines += [f"| {a} | {h} | {b} | {c} |" for a, h, b, c in moves]
    return "\n".join(lines) + "\n"


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--preview", type=Path, help="write the Markdown preview here")
    ap.add_argument("--baseline", help="egress-baseline.json path or URL (default: the catalog on main)")
    args = ap.parse_args(argv)

    commit = json.loads(_get(API, "application/vnd.github+json"))["sha"]
    new = _get(RAW.format(commit=commit, path="public_suffix_list.dat"))
    tests = _get(RAW.format(commit=commit, path="tests/test_psl.txt"))
    old = psl.LIST.read_bytes()
    if hashlib.sha256(new).hexdigest() == hashlib.sha256(old).hexdigest():
        print("public_suffix_list.dat is current")
        return UNCHANGED
    try:
        src = args.baseline or BASELINE
        raw = Path(src).read_bytes() if Path(src).exists() else _get(src, "application/json")
        baseline = json.loads(raw)
    except (OSError, ValueError):
        baseline = None
    text_old, text_new = old.decode("utf-8"), new.decode("utf-8")
    print(f"{check_vectors(text_new, tests.decode('utf-8'))} upstream vectors pass")
    psl.LIST.write_bytes(new)
    (psl.DATA / "test_psl.txt").write_bytes(tests)
    prov = psl.provenance()
    prov.update({
        "version": version_of(text_new),
        "commit": commit,
        "fetched": datetime.now(timezone.utc).date().isoformat(),
        "sha256": hashlib.sha256(new).hexdigest(),
        "tests": RAW.format(commit=commit, path="tests/test_psl.txt"),
    })
    psl.PROVENANCE.write_text(json.dumps(prov, indent=2) + "\n", encoding="utf-8")
    body = (f"Public Suffix List {prov['version']} (publicsuffix/list@{commit[:12]}).\n\n"
            + preview(text_old, text_new, baseline))
    if args.preview:
        args.preview.write_text(body, encoding="utf-8")
    else:
        print(body)
    return 0


if __name__ == "__main__":
    sys.exit(main())
