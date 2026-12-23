"""Plain-words nouns for appliances (M5 H2 §4b): one place builds the phrases UI copy uses.

- :func:`join_names`: names only (never ids), commas and "and" (no Oxford comma), at most 3 names, then
  "and N more" (unnamed ones folded in); with no names at all, None (callers use the count phrase).
- :func:`phrase`: "a pet feeder" / "2 pet feeders", "lights" for lights/1 (no article, no count), an
  extension by its base type, anything else "an appliance" / "N appliances".
- :func:`found_line`, :func:`carry_line`, :func:`carried_note`: the lines UX wrote, built from those.
"""
from bdh_sdk import appliance_contracts as ac

MAX_NAMES = 3
from hub import navpath

SETTINGS_PATH = navpath.settings("Connectors")

#: base type -> (singular with article, plural noun); None: uncountable, the same word for any number.
_NOUNS = {
    "lights/1": None,
    "pet_feeder/1": ("a pet feeder", "pet feeders"),
    "water_heater/1": ("a water heater", "water heaters"),
    "heat_pump/1": ("a heat pump", "heat pumps"),
    "generator/1": ("a generator", "generators"),
    "laundry/1": ("a laundry machine", "laundry machines"),
}
_LIGHTS = "lights"
_OTHER = ("an appliance", "appliances")


def base_of(type_id):
    """The base type id of ``type_id`` (an extension resolves to the base it extends, when known)."""
    if not type_id:
        return ""
    if type_id in ac.BASE or not ac.is_extension_id(type_id):
        return type_id
    from .. import registry

    try:  # the admitted declaration only (never a stored row admission hasn't approved)
        c = registry.admitted_extension(registry.owner_install(type_id), type_id)
    except Exception:  # noqa: BLE001 - unknown: the generic noun
        c = None
    return getattr(c, "extends", "") or ""


def phrase(type_id, count):
    """The count phrase for ``count`` (>= 1) appliances of ``type_id``."""
    base = base_of(type_id)
    if base in _NOUNS and _NOUNS[base] is None:
        return _LIGHTS
    one, many = _NOUNS.get(base, _OTHER)
    return one if count == 1 else f"{count} {many}"


def join_names(names, total=None):
    """"A", "A and B", "A, B and C", "A, B, C and N more". ``total`` counts unnamed ones too (default: the
    number of ``names``). None when no name is known."""
    named = [n.strip() for n in names if n and n.strip()]
    total = len(list(names)) if total is None else total
    if not named:
        return None
    shown = named[:MAX_NAMES]
    more = max(0, total - len(shown))
    if more:
        return f"{', '.join(shown)} and {more} more"
    if len(shown) == 1:
        return shown[0]
    return f"{', '.join(shown[:-1])} and {shown[-1]}"


def _subject(names, total, type_id=None):
    """``(subject, singular)``: the joined names, or with none known the count phrase."""
    joined = join_names(names, total)
    if joined is not None:
        return joined, total == 1
    if type_id is not None:
        p = phrase(type_id, total)
        return p, total == 1 and p != _LIGHTS  # "lights" takes the plural verb at any count
    return (_OTHER[0] if total == 1 else f"{total} {_OTHER[1]}"), total == 1


def _cap(s):
    return s[:1].upper() + s[1:] if s else s


def found_line(app, type_id, names, total=None):
    """"<App> found <phrase>: <names>." or "<App> found <phrase>." with no names."""
    total = len(list(names)) if total is None else total
    joined = join_names(names, total)
    head = f"{app} found {phrase(type_id, max(total, 1))}"
    return f"{head}: {joined}." if joined else f"{head}."


def carry_line(names, total, type_id=None):
    """The approval card's line (only when ``total`` >= 1 is carried)."""
    subject, one = _subject(names, total, type_id)
    if one:
        verb = "already has Allow control and keeps it"
    else:
        verb = "already have Allow control and keep it"
    return f"{_cap(subject)} {verb} under the new rules. You can turn it off in {SETTINGS_PATH}."


def carried_note(names, total, type_id=None):
    """The sentence after "Approved. <App> can use its new controls." when approvals were carried."""
    subject, one = _subject(names, total, type_id)
    return f"{_cap(subject)} {'keeps' if one else 'keep'} Allow control."
