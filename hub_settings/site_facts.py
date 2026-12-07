"""What the hub tells apps about the place: its name and General -> City.

Shown under a setting declared with ``site_facts_note=True`` (bdh-sdk 0.65.0b3+)
so the admin doesn't repeat them. Read from the same sources an app reads
(``bdh_sdk.branding`` and ``bdh_sdk.location``), cleaned and capped as the voice
app does, with the SDK's default brand (the product, not a site) left out. It
describes what is configured, not what a given conversation managed to read.
Nothing here raises.
"""
import logging
import re

log = logging.getLogger(__name__)

MAX_PART = 80  # characters of a name or city, as the voice app puts them in its instructions


def _clean(text):
    text = re.sub(r"\s+", " ", str(text or "")).strip()
    return text[:MAX_PART].rstrip()


def name():
    """The site's name, or "" when none is configured (or only the SDK default)."""
    try:
        from bdh_sdk.branding import DEFAULT_NAME, brand

        found = _clean(brand().get("name"))
    except Exception as exc:
        log.warning("site facts: can't read the site's name (%s)", type(exc).__name__)
        return ""
    return "" if found == _clean(DEFAULT_NAME) else found


def city():
    """General -> City's label (e.g. "Sun Peaks, British Columbia, Canada"), or ""."""
    try:
        from bdh_sdk.location import location

        found = location()
    except Exception as exc:
        log.warning("site facts: can't read the location (%s)", type(exc).__name__)
        return ""
    return _clean(getattr(found, "label", "")) if found else ""


def facts():
    """``{"name": ..., "city": ...}``, either may be ""; None when both are."""
    found = {"name": name(), "city": city()}
    return found if found["name"] or found["city"] else None
