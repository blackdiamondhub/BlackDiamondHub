"""Reads the role names apps built on bdh-sdk before 0.59 still send (LEGACY).

bdh-sdk 0.59 dropped this translation. The hub keeps a copy until every app
at every site runs a 0.59 build; then this module goes.
"""
from bdh_sdk.plugins import ADMIN, GUEST

LEGACY = {"owner": ADMIN, "dashboard": GUEST}  # the names SDK 0.57/0.58 apps send (LEGACY)
LEGACY_STAY_KEY = "owner"  # the stay flag SDK 0.57/0.58 apps also send (LEGACY)


def normalize_modes(modes):
    """A frozenset of ``modes`` with the old names mapped to their roles."""
    return frozenset(LEGACY.get(m, m) for m in modes)


def allows(modes, mode):
    """Whether ``modes`` (maybe with old names) lets role ``mode`` see or use the thing."""
    return LEGACY.get(mode, mode) in normalize_modes(modes)


def stay_is_admin(value):
    """Whether a stay dict is an admin stay: its ``admin`` key, else the old key."""
    if not isinstance(value, dict):
        return False
    if "admin" in value:
        return bool(value["admin"])
    return bool(value.get(LEGACY_STAY_KEY))
