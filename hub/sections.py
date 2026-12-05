"""The rules for home screen sections, shared by every path that saves a layout.

Both the home screen editor (:mod:`hub.home_edit`) and Settings → Home layout
check a layout's sections here, so they agree on what a valid one is:

- 1 to :data:`MAX_SECTIONS` sections, each with a unique key matching
  :data:`KEY` (an older layout already past the limit keeps its sections,
  but can't add one);
- every built-in section (the app sections, :data:`hub.site.SECTION_TITLES`)
  is there: they can be renamed but never removed;
- every name is non-blank and at most :data:`MAX_NAME` characters once its
  whitespace is tidied (:func:`tidy`), and no two names are the same ignoring
  case and whitespace.
"""
import re

from .site import SECTION_TITLES

KEY = re.compile(r"^[a-z0-9_-]{1,32}$")
MAX_SECTIONS, MAX_NAME = 12, 40
SIZES = ("s", "m", "l")
BUILTIN = tuple(SECTION_TITLES)


class SectionError(ValueError):
    """A layout's sections break a rule; ``message`` is for the person editing."""

    def __init__(self, code, message):
        self.code, self.message = code, message
        super().__init__(f"{code}: {message}")


def tidy(name):
    """``name`` with runs of whitespace made one space, and trimmed."""
    return " ".join(name.split()) if isinstance(name, str) else ""


def same(name):
    """The form two names are compared in: tidied, ignoring case."""
    return tidy(name).casefold()


def check(sections, stored_keys=()):
    """Check ``[{"key", "title"}, ...]``; return the tidied titles in order.

    ``stored_keys`` are the sections the stored layout has now. A layout saved
    before the limit (or an older one that got its built-ins back) may have
    more than :data:`MAX_SECTIONS`; it stays saveable as long as it adds no
    section: the limit only stops new ones.

    Raises :class:`SectionError` on the first rule broken.
    """
    if not isinstance(sections, list) or not sections:
        raise SectionError("shape", "A layout needs at least one section.")
    keys = set()
    for section in sections:
        key = section.get("key") if isinstance(section, dict) else None
        if not isinstance(key, str) or not KEY.match(key) or key in keys:
            raise SectionError("shape", "A section is malformed.")
        keys.add(key)
    if len(sections) > MAX_SECTIONS and not keys <= set(stored_keys):
        raise SectionError("too_many", f"There can be at most {MAX_SECTIONS} sections.")
    names, titles = {}, []
    for section in sections:
        title = section.get("title")
        if not isinstance(title, str) or not tidy(title):
            raise SectionError("blank", "Give every section a name.")
        title = tidy(title)
        if len(title) > MAX_NAME:
            raise SectionError("too_long", f"Section names can be at most {MAX_NAME} characters.")
        if same(title) in names:
            raise SectionError("duplicate", f"There’s already a section called “{names[same(title)]}”.")
        names[same(title)] = title
        titles.append(title)
    gone = [key for key in BUILTIN if key not in keys]
    if gone:
        raise SectionError("builtin", "Built-in sections can be renamed but not removed.")
    return titles


def keep_unposted(groups, stored, keep):
    """Put the tiles in ``keep`` back where the stored layout had them; return ``groups``.

    ``groups`` is the layout being saved (``[{"key", "title", "tiles"}]``),
    ``stored`` the stored one's groups (:func:`hub.modes.layout_groups`) and
    ``keep`` the known tiles the save didn't post (another mode's, one the page
    didn't draw, one installed since Settings' form was drawn). Each goes back
    in the section with the same key, at its old index and size. One whose
    section is gone, or that the stored layout didn't place, is left out, so it
    goes to its default section. Both the home screen editor and Settings →
    Home layout save through this, so a tile one of them didn't show never
    moves or resizes.
    """
    by_key = {g["key"]: g for g in groups}
    placed = {t["id"] for g in groups for t in g["tiles"]}
    for group in stored:
        into = by_key.get(group["key"])
        if into is None:
            continue
        for index, entry in enumerate(group["tiles"]):
            tile_id = entry.get("id")
            if isinstance(tile_id, str) and tile_id in keep and tile_id not in placed and entry.get("size") in SIZES:
                into["tiles"].insert(min(index, len(into["tiles"])), {"id": tile_id, "size": entry["size"]})
                placed.add(tile_id)
    return groups
