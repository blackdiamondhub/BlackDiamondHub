"""The app catalog (blackdiamondhub/bdh-app-catalog): what can be installed.

Fetched with ``If-None-Match`` and cached on disk (``BDH_CATALOG_CACHE_DIR``),
refreshed when it is over an hour old and on demand (``catalog_refresh``).
A failed or invalid fetch keeps the last good copy.

Versions are listed newest first (PEP 440). :func:`versions` hides what this
hub can't use: yanked versions, newer hub APIs, SDK requirements the hub's
bdh-sdk doesn't meet and, unless the hub follows the beta channel
(``[store] channel = "beta"`` in its site.toml), beta versions
(``"channel": "beta"``, PEP 440 pre-releases until they're promoted).
"""
import json
import logging
import os
import re
import threading
import time
from importlib.metadata import PackageNotFoundError, version as dist_version
from pathlib import Path

import httpx
from django.conf import settings
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version

log = logging.getLogger(__name__)

SCHEMA = 1
# What this hub understands beyond hub_api (a catalog entry's ``min_hub``):
# 1 = scoped Home Assistant grants (ha.call:<d>.<s>@<target>). An entry
# asking for more is hidden here and refused by the supervisor too.
HUB_LEVEL = 1
NEEDS_HUB = "needs a newer hub"
MAX_AGE = 3600.0
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
MAX_BYTES = 4 * 1024 * 1024
DEFAULT_URL = "https://raw.githubusercontent.com/blackdiamondhub/bdh-app-catalog/main/catalog.json"

# Tests swap in an httpx.MockTransport.
transport = None

_lock = threading.Lock()
_cache = {"data": None, "etag": "", "fetched": 0.0, "dir": None, "disk_mtime": 0.0, "ok": 0.0, "failed": 0.0}


class CatalogError(Exception):
    pass


def url():
    return getattr(settings, "BDH_CATALOG_URL", "") or DEFAULT_URL


def cache_dir():
    configured = getattr(settings, "BDH_CATALOG_CACHE_DIR", "")
    return Path(configured or os.path.join(settings.MEDIA_ROOT, ".catalog"))


CHANNELS = ("stable", "beta")


def hub_channel():
    """The release channel this hub follows: ``stable`` (default) or ``beta``."""
    value = getattr(settings, "HUB_CHANNEL", "stable")
    return value if value in CHANNELS else "stable"


def is_beta(entry):
    """Whether catalog version ``entry`` is on the beta channel (no channel means stable)."""
    return isinstance(entry, dict) and entry.get("channel") == "beta"


def hub_api():
    from bdh_sdk.plugins import API_VERSION

    return API_VERSION


def sdk_version():
    try:
        return dist_version("bdh-sdk")
    except PackageNotFoundError:
        return ""


def validate(data):
    """``data`` if it is a catalog this hub understands, else CatalogError."""
    if not isinstance(data, dict):
        raise CatalogError("catalog is not an object")
    if data.get("schema") != SCHEMA:
        raise CatalogError(f"unknown catalog schema {data.get('schema')!r} (this hub reads {SCHEMA})")
    apps = data.get("apps")
    if not isinstance(apps, dict):
        raise CatalogError("catalog has no apps")
    for app_id, app in apps.items():
        if not isinstance(app, dict) or not isinstance(app.get("versions"), list):
            raise CatalogError(f"catalog app {app_id!r} is malformed")
    return data


# --- the cache ---------------------------------------------------------------

def _paths():
    root = cache_dir()
    return root / "catalog.json", root / "etag"


def _load_disk():
    data_path, etag_path = _paths()
    try:
        data = validate(json.loads(data_path.read_text(encoding="utf-8")))
    except (OSError, ValueError, CatalogError):
        return None, "", 0.0
    try:
        etag = etag_path.read_text(encoding="utf-8").strip()
    except OSError:
        etag = ""
    return data, etag, data_path.stat().st_mtime


def _save_disk(raw, etag):
    data_path, etag_path = _paths()
    try:
        data_path.parent.mkdir(parents=True, exist_ok=True)
        tmp = data_path.with_suffix(".tmp")
        tmp.write_bytes(raw)
        os.replace(tmp, data_path)
        etag_path.write_text(etag, encoding="utf-8")
    except OSError as exc:
        log.warning("catalog cache not saved: %s", exc)


def _touch_disk():
    try:
        os.utime(_paths()[0])
    except OSError:
        pass


def _mark_failed():
    """A refresh failed: here, and for every process sharing the cache dir
    (``refresh_failed`` holds when, as ``time.time()``: file times are too
    coarse to order against it), so none takes the copy as current (#584)."""
    _cache["failed"] = time.time()
    marker = _paths()[0].with_name("refresh_failed")
    try:
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text(repr(_cache["failed"]), encoding="utf-8")
    except OSError as exc:
        log.warning("catalog refresh failure not shared: %s", exc)


def _clear_failed():
    """A refresh answered: the copy is current again for every process."""
    try:
        _paths()[0].with_name("refresh_failed").unlink()
    except OSError:
        pass


def _failed_at():
    """When a refresh last failed in any process sharing the cache dir (0.0:
    none since one answered). An unreadable record counts as just now."""
    marker = _paths()[0].with_name("refresh_failed")
    try:
        text = marker.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return 0.0
    except OSError:
        return time.time()
    try:
        return float(text)
    except ValueError:
        return time.time()


def _disk_mtime():
    try:
        return _paths()[0].stat().st_mtime
    except OSError:
        return 0.0


def _ensure_loaded():
    """Fill the in-memory copy from disk (once per cache dir), and again whenever
    another process (the supervisor sync, ``catalog_refresh``) saved a newer copy.

    Compares against the disk mtime this process last saw, not ``fetched``: that
    one is backdated on failures (retry backoff) and must not trigger a reload."""
    root = str(cache_dir())
    if _cache["dir"] != root:
        data, etag, fetched = _load_disk()
        _cache.update(data=data, etag=etag, fetched=fetched, dir=root, disk_mtime=fetched)
        return
    mtime = _disk_mtime()
    if mtime > _cache["disk_mtime"]:
        data, etag, fetched = _load_disk()
        _cache["disk_mtime"] = mtime
        if data is not None:
            _cache.update(data=data, etag=etag, fetched=fetched)


def reset():
    with _lock:
        _cache.update(data=None, etag="", fetched=0.0, dir=None, disk_mtime=0.0, ok=0.0, failed=0.0)
        _clear_failed()
        _background["thread"] = None


def refresh(force=False):
    """Fetch the catalog if it is stale (or ``force``). Returns ``"updated"``,
    ``"unchanged"`` or ``"fresh"``; raises CatalogError (the cached copy stays)."""
    with _lock:
        _ensure_loaded()
        if not force and _cache["data"] is not None and time.time() - _cache["fetched"] < MAX_AGE:
            return "fresh"
        headers = {"Accept": "application/json"}
        if _cache["etag"] and _cache["data"] is not None:
            headers["If-None-Match"] = _cache["etag"]
        try:
            with httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=True) as client:
                resp = client.get(url(), headers=headers)
        except httpx.HTTPError as exc:
            # retry in 5 minutes, not every call
            _cache["fetched"] = time.time() - MAX_AGE + 300
            _mark_failed()
            raise CatalogError(f"catalog fetch failed: {exc}") from exc
        if resp.status_code == 304 and _cache["data"] is not None:
            _cache["fetched"] = _cache["ok"] = time.time()
            _touch_disk()
            _clear_failed()
            _cache["disk_mtime"] = _disk_mtime()
            return "unchanged"
        if resp.status_code != 200:
            _cache["fetched"] = time.time() - MAX_AGE + 300
            _mark_failed()
            raise CatalogError(f"catalog fetch failed: HTTP {resp.status_code}")
        raw = resp.content
        if len(raw) > MAX_BYTES:
            _mark_failed()
            raise CatalogError("catalog is too large")
        try:
            data = validate(json.loads(raw))
        except ValueError as exc:
            _cache["fetched"] = time.time() - MAX_AGE + 300
            _mark_failed()
            raise CatalogError(f"catalog is not JSON: {exc}") from exc
        except CatalogError:
            _cache["fetched"] = time.time() - MAX_AGE + 300
            _mark_failed()
            raise
        etag = resp.headers.get("etag", "")
        _save_disk(raw, etag)
        _clear_failed()
        _cache.update(data=data, etag=etag, fetched=time.time(), disk_mtime=_disk_mtime(), ok=time.time())
        return "updated"


_background = {"thread": None}


def _refresh_quietly():
    try:
        refresh()
    except CatalogError as exc:
        log.warning("%s", exc)


def get_cached():
    """The cached catalog right away, refreshing it in the background when stale.

    For pages: they shouldn't wait on GitHub. Only the very first fetch (nothing
    cached yet) blocks. Returns ``(data, thread)``; ``thread`` is the refresh
    started, if any (tests join it)."""
    with _lock:
        _ensure_loaded()
        data, stale = _cache["data"], time.time() - _cache["fetched"] >= MAX_AGE
    if data is None:
        return get(), None
    if not stale:
        return data, None
    with _lock:
        running = _background["thread"]
        if running and running.is_alive():
            return data, None
        thread = threading.Thread(target=_refresh_quietly, name="catalog-refresh", daemon=True)
        _background["thread"] = thread
    thread.start()
    return data, thread


def get(refresh_stale=True):
    """The catalog (refreshing it first when stale); None if never fetched."""
    if refresh_stale:
        try:
            refresh()
        except CatalogError as exc:
            log.warning("%s", exc)
    with _lock:
        _ensure_loaded()
        return _cache["data"]


def snapshot():
    """The catalog this process has, without ever waiting: no fetch, and no
    ``_lock`` either (``refresh`` holds it across its HTTP request, up to
    ``TIMEOUT``). Reads the one ``_cache["data"]`` reference, which a refresh
    replaces whole. Loads (or reloads) the disk copy only when the lock is
    free right now. None when nothing is cached yet.

    For labels (``broker.names``): naming an app must never stall a page,
    the app proxy or a notification on GitHub."""
    root = str(cache_dir())
    data = _cache["data"] if _cache["dir"] == root else None
    if data is None or _disk_mtime() > _cache["disk_mtime"]:
        if _lock.acquire(blocking=False):
            try:
                _ensure_loaded()
                data = _cache["data"]
            finally:
                _lock.release()
    return data


def confirmed_age():
    """Seconds since this hub last knew its catalog copy was current (a fetch
    that answered, here or by another process saving the shared copy);
    infinite when never, or when a fetch failed since, in this process or any
    other sharing the cache dir (``refresh_failed``, removed by the next fetch
    that answers): the copy may predate
    what was published meanwhile. ``fetched`` can't say: a failure backdates it."""
    root = str(cache_dir())
    ok = _cache["ok"] if _cache["dir"] == root else 0.0
    last = max(ok, _disk_mtime())
    if not last or max(_cache.get("failed", 0.0), _failed_at()) >= last:
        return float("inf")
    return time.time() - last


# --- reading it ----------------------------------------------------------------

def compatible(entry, api=None, sdk=None, channel=None):
    """Whether this hub can use catalog version ``entry`` (and why not)."""
    if not isinstance(entry, dict) or not isinstance(entry.get("version"), str):
        return False, "malformed"
    if entry.get("yanked"):
        return False, "yanked"
    if is_beta(entry) and (channel or hub_channel()) != "beta":
        return False, "beta (this hub follows stable)"
    api = hub_api() if api is None else api
    wanted = entry.get("hub_api")
    if not isinstance(wanted, int) or isinstance(wanted, bool) or wanted > api:
        return False, f"needs hub API {wanted}"
    if wanted >= 2 and (entry.get("kind") != "image" or not entry.get("image")):
        return False, "not an image"
    if "min_hub" in entry:
        level = entry["min_hub"]
        if not isinstance(level, int) or isinstance(level, bool) or level < 1 or level > HUB_LEVEL:
            return False, NEEDS_HUB
    spec = entry.get("requires_sdk") or ""
    if spec:
        sdk = sdk_version() if sdk is None else sdk
        try:
            if not sdk or Version(sdk) not in SpecifierSet(spec):
                return False, f"needs bdh-sdk {spec}"
        except (InvalidSpecifier, InvalidVersion):
            return False, f"bad requires_sdk {spec!r}"
    return True, ""


def app(app_id, data=None):
    data = get() if data is None else data
    entry = ((data or {}).get("apps") or {}).get(app_id)
    return entry if isinstance(entry, dict) else None


def versions(app_id, data=None):
    """Usable versions of ``app_id``, newest first (PEP 440)."""
    entry = app(app_id, data)
    if entry is None:
        return []
    usable = [v for v in entry.get("versions") or () if compatible(v)[0]]
    return sorted(usable, key=_version_key, reverse=True)


def _version_key(entry):
    try:
        return (1, Version(entry["version"]))
    except InvalidVersion:
        return (0, Version("0"))


def apps(data=None):
    """``{app_id: app}`` for apps with at least one usable version."""
    data = get() if data is None else data
    return {app_id: entry for app_id, entry in ((data or {}).get("apps") or {}).items()
            if isinstance(entry, dict) and versions(app_id, data)}


def find(app_id, version=None, data=None):
    """The catalog entry for ``app_id`` at ``version`` (newest usable when None).

    With the cached catalog, an app or version it doesn't list yet (published
    since the last hourly fetch) triggers one forced refresh before giving up.
    The entry is an :class:`Admitted` (a dict) that also says the publisher."""
    return admit(app_id, version, data)


class Admitted(dict):
    """A catalog version entry plus ``publisher``: the GitHub account of the app's repo in the same catalog
    read that listed the entry ("" when it names none). An entry built by hand (tests, old callers) is
    a plain dict, whose publisher is unknown (:func:`publisher_of` gives None)."""

    publisher = ""


def publisher_of(entry):
    """``entry``'s admitting publisher, or None when ``entry`` didn't come from :func:`admit`."""
    return entry.publisher if isinstance(entry, Admitted) else None


def admit(app_id, version=None, data=None):
    """:func:`find`'s entry as an :class:`Admitted`, its publisher from the same ``data``."""
    if data is None:
        data = get()
        entry = app(app_id, data)
        if entry is None or (version is not None and not any(
                isinstance(v, dict) and v.get("version") == version for v in entry.get("versions") or ())):
            try:
                refresh(force=True)
            except CatalogError as exc:
                log.warning("%s", exc)
            data = get(refresh_stale=False)
    out = Admitted(_find(app_id, version, data))
    out.publisher = publisher(app_id, data)
    return out


BY_IMAGE_FORCE_EVERY = 900.0
_by_image_forced = {}


def _may_force(app_id, digest):
    """At most one forced catalog refresh per unlisted build per :data:`BY_IMAGE_FORCE_EVERY` (the
    worker's housekeeping asks every minute while an image waits to be admitted)."""
    import time as _time

    now = _time.monotonic()
    last = _by_image_forced.get((app_id, digest))
    if last is not None and now - last < BY_IMAGE_FORCE_EVERY:
        return False
    _by_image_forced[(app_id, digest)] = now
    return True


def by_image(app_id, image, data=None):
    """The :class:`Admitted` entry of ``app_id`` whose image is ``image`` (same digest), from one catalog
    read; None when the catalog lists no such build (after one forced refresh). Yanked or not, any
    channel: this vouches for who published a build that already runs, not whether to install it.
    Raises :class:`CatalogError` when no catalog can be read at all."""
    digest = str(image or "").rsplit("@", 1)[-1]
    if not digest.startswith("sha256:"):
        return None

    def look(d):
        for v in (app(app_id, d) or {}).get("versions") or ():
            if isinstance(v, dict) and str(v.get("image") or "").rsplit("@", 1)[-1] == digest:
                out = Admitted(v)
                out.publisher = publisher(app_id, d)
                return out
        return None

    if data is not None:
        return look(data)
    data = get()
    found = look(data) if data is not None else None
    if found is None and data is not None and not _may_force(app_id, digest):
        return None  # asked again soon after a forced refresh that didn't list it: the copy is fresh
    if found is None:
        try:
            refresh(force=True)
        except CatalogError:
            if data is None:
                raise
        data = get(refresh_stale=False)
        if data is None:
            raise CatalogError("no catalog")
        found = look(data)
    return found


def publisher(app_id, data):
    """The GitHub account (org or user) of ``app_id``'s source repo in catalog ``data`` (lower case), or ""."""
    repo = (app(app_id, data) or {}).get("repo")
    if not isinstance(repo, str) or "/" not in repo:
        return ""
    repo = repo.strip().removeprefix("https://github.com/").removeprefix("github.com/")
    org = repo.split("/", 1)[0].strip().lower()
    return org if re.fullmatch(r"[a-z0-9][a-z0-9-]{0,99}", org or "") else ""


def _find(app_id, version, data):
    if app(app_id, data) is None:
        raise CatalogError(f"{app_id} isn't in the catalog")
    usable = versions(app_id, data)
    if version is None:
        if not usable:
            raise CatalogError(f"{app_id} has no version this hub can run")
        return usable[0]
    for entry in app(app_id, data).get("versions") or ():
        if isinstance(entry, dict) and entry.get("version") == version:
            ok, why = compatible(entry)
            if not ok:
                if why == NEEDS_HUB:
                    from .names import app_name

                    name = app_name(app_id)
                    raise CatalogError(f"This version of {name} needs a newer hub. The hub updates "
                                       f"itself; {name} can be updated after that.")
                raise CatalogError(f"{app_id} {version}: {why}")
            return entry
    raise CatalogError(f"{app_id} has no version {version}")
