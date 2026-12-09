"""Navigation paths in copy ("Settings → Connectors"), built in one place so they never break across lines.

UX rule: a path the user follows is one unbreakable phrase. :func:`path` joins its parts with "→" and
no-break spaces (inside each part too), so it stays whole in HTML, in JSON a script renders and in phone
pushes alike. :func:`after` puts a trailing chevron on a link ("Open PetKit ›") the same way: "→" is for
Settings paths, "›" for links. Never write "›" or a plain-spaced "→" inside a path in copy;
``hub/tests/test_navpath.py`` fails on both.
"""
NBSP = "\u00a0"
ARROW = "→"
CHEVRON = "›"


def _whole(part):
    return NBSP.join(str(part).split())


def path(*parts):
    """``path("Settings", "Connectors")`` -> "Settings → Connectors" that can't break."""
    return f"{NBSP}{ARROW}{NBSP}".join(_whole(p) for p in parts if str(p).strip())


def settings(*parts):
    """A path under Settings: ``settings("Apps", "PetKit")``."""
    return path("Settings", *parts)


def after(words):
    """Link words with a trailing chevron that stays on the words' line: "Open PetKit ›"."""
    return f"{words}{NBSP}{CHEVRON}"