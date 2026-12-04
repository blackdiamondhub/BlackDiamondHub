"""Guest-share seed, algorithm v1 (issue #469). FROZEN: never edit this file.

The one implementation used by migration 0012 and by ``guest_seed --dry-run``.
A test pins this file's sha256; a change needs a new ``v2`` module and a new
migration. It imports nothing from the live hub so later changes to the
renderer can't change what an old migration computes.

Inputs are plain data so the migration can feed it historical-model rows:

    installs: [{"app_id", "enabled", "runtime", "version", "manifest",
                "manifest_fetched_at", "version_changed"}]
    quick_raw: the saved AppSetting("hub", "quick") value (or None)
    assistant_raw: the saved AppSetting("hub", "assistant_apps") value (or None)

Returns {"algo": 1, "apps": [...], "reasons": {id: [...]}, "eligible": [...],
"skipped": {id: reason}}.
"""
ALGO = 1
GUEST, ADMIN = "guest", "admin"
ROLES = frozenset({GUEST, ADMIN})
SECTIONS = frozenset({"mountain", "lodge", "more"})
DEFAULT_ASSISTANT_APPS = ("scenes", "fireplace")


def _quick_modes(raw):
    """hub.quick.clean()'s "modes" part: {app: [valid roles]} for list values only."""
    modes = raw.get("modes") if isinstance(raw, dict) else None
    out = {}
    for app, allowed in (modes.items() if isinstance(modes, dict) else ()):
        if isinstance(app, str) and isinstance(allowed, list):
            out[app] = [m for m in allowed if m in ROLES]
    return out


def _quick_allows_guest(modes, app_id):
    allowed = modes.get(app_id)
    return allowed is None or GUEST in allowed


def _assistant_apps(raw):
    """hub.tools.chosen_apps(): comma string or list, else the default."""
    value = raw
    if isinstance(value, str):
        value = [v.strip() for v in value.split(",")]
    if not isinstance(value, (list, tuple)):
        value = DEFAULT_ASSISTANT_APPS
    return {v for v in value if isinstance(v, str) and v}


def _tiles(manifest):
    """[(modes)] for each tile broker.remote._tiles would keep."""
    out = []
    for t in manifest.get("tiles") or ():
        if not isinstance(t, dict) or not t.get("title") or t.get("section") not in SECTIONS:
            continue
        url = t.get("url")
        if not isinstance(url, str) or not url.strip():
            continue
        raw = t.get("modes")
        out.append(frozenset(m for m in raw if m in ROLES) if raw else ROLES)
    return out


def _skip_reason(row):
    if not row.get("enabled"):
        return "disabled"
    if row.get("runtime") != "container":
        return "not a container app"
    manifest = row.get("manifest")
    if manifest is None:
        return "no manifest"
    if not isinstance(manifest, dict) or manifest.get("id") != row["app_id"]:
        return "malformed manifest"
    got, want = manifest.get("version"), row.get("version")
    if got and want and got != want:
        return "stale manifest"
    fetched, changed = row.get("manifest_fetched_at"), row.get("version_changed")
    if fetched is not None and changed is not None and fetched < changed:
        return "stale manifest"  # an update's new manifest hasn't arrived yet
    if manifest.get("kind") == "connector":
        return "connector"
    if not isinstance(manifest.get("hooks") or [], list) or not isinstance(manifest.get("tiles") or [], list):
        return "malformed manifest"
    return None


def compute(installs, quick_raw=None, assistant_raw=None):
    qmodes = _quick_modes(quick_raw)
    chosen = _assistant_apps(assistant_raw)
    apps, reasons, eligible, skipped = [], {}, [], {}
    for row in sorted(installs, key=lambda r: r["app_id"]):
        app_id = row["app_id"]
        why = _skip_reason(row)
        if why:
            skipped[app_id] = why
            continue
        m = row["manifest"]
        hooks = {h for h in m.get("hooks") or () if isinstance(h, str)}
        assistant = m.get("assistant", True) is not False
        tiles = _tiles(m)
        guest_tile = any(GUEST in modes for modes in tiles)
        shortcuts = "shortcuts" in hooks
        tools = assistant and "tools" in hooks and "run_tool" in hooks
        if guest_tile or shortcuts or (assistant and "tools" in hooks):
            eligible.append(app_id)
        quick_guest = _quick_allows_guest(qmodes, app_id)
        usable = assistant and app_id in chosen
        shows = guest_tile if tiles else True
        why = []
        if guest_tile:
            why.append("tile")
        if shortcuts and quick_guest:
            why.append("quick")
        if usable and ((tools and shows) or (shortcuts and "run_shortcut" in hooks and quick_guest)):
            why.append("voice")
        if why:
            apps.append(app_id)
            reasons[app_id] = why
    return {"algo": ALGO, "apps": apps, "reasons": reasons, "eligible": eligible, "skipped": skipped}
