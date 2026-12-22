"""Which apps guests can use (#469): the one access helper.

An **admin** is an active staff account signed in on the hub. Everyone else
is a guest: nobody signed in, a signed-in account without staff, and native
clients (an app-port WebSocket with no Origin has its cookie dropped).

Admins can use every app. Guests can use the hub's own in-process apps
(Settings, the display) and the container apps the admin shares on
Settings -> What guests see (:class:`hub_settings.models.GuestShares`),
while each one is:

* installed, enabled and a catalog (container) app,
* eligible: not a connector, and it has a guest tile, Quick actions
  shortcuts or assistant tools,
* not waiting for an update's manifest, and
* running the image its stored manifest was verified against
  (``AppInstall.manifest_image`` against the supervisor's view). With no
  supervisor (unset, half set, or unreachable) nothing can vouch for the
  image, so guests get no catalog app (fail closed). A NULL
  ``manifest_image`` (a manifest stored before this check existed) proves
  nothing: the app stays hidden from guests until a fetch verifies it (the
  migration's list is what the admin meant, not proof of the running image).
  ``guest_verify --wake-legacy`` at start-up does that for each one; after
  that a legitimate start (``broker.remote.verify_later``) does.
  A guest's request never wakes an app to verify it.

Every surface asks :func:`allowed` (or filters with :func:`visible`): tiles,
status, quick actions, tools, kiosk, saver, stats, the app's port, its
shell, ``_bare`` and ``_raw`` pages, push, alerts and the assistant's pages.
A share only adds this app-level gate; it never widens what a tile, tool,
shortcut or action offers guests.

The saved list and the install facts are cached for at most
:data:`CACHE_TTL` seconds per process, so a change made anywhere applies to
new requests within that. Open connections are re-checked by watchdogs
(:data:`RECHECK_EVERY`), and alerts by ``hub.alerts``.
"""
import hashlib
import logging
import threading
import time
from dataclasses import dataclass, field

from django.conf import settings
from django.db import transaction

from .plugins import ADMIN, GUEST

log = logging.getLogger(__name__)

CACHE_TTL = 2.0
RECHECK_EVERY = 15.0
# Apps whose alerts reach guests whether or not they're shared: they exist to
# alert whoever is at the screen (each alert's own admins_only still applies).
ALERT_PASSTHROUGH = frozenset({"sentinel", "feedback", "smarthq", "unifi_screens", "vacation_mode", "voice"})
NOT_AVAILABLE_SAY = "Sorry, I can't help with that here."

_lock = threading.Lock()
_shares = None      # (loaded_at, frozenset | None, revision)
_installs = None    # (loaded_at, {app_id: Info})
_views = None       # (loaded_at, {app_id: view} | None)
_logged_missing = False
_logged_off = False


class NotEligible(Exception):
    """The app can't be shown to guests (missing, not a catalog app, or nothing for guests)."""


class Stale(Exception):
    """An enable drawn for a connector's previous publisher (f2/g r1 H2): the form no longer shows what
    would be shared, so nothing changes."""


class Conflict(Exception):
    """The list changed since the form was loaded."""


@dataclass(frozen=True)
class Principal:
    """Who is asking, resolved once per request or connection."""

    admin: bool
    user_id: int | None = None
    username: str = ""
    session_key: str = ""
    native: bool = False
    # The X-BDH-Identity sent to the app with this request (broker.visitor).
    ident: dict = field(default_factory=dict, compare=False, hash=False)

    @property
    def mode(self):
        return ADMIN if self.admin else GUEST


ANONYMOUS = Principal(admin=False)


@dataclass(frozen=True)
class Info:
    enabled: bool
    container: bool
    version: str
    eligible: bool
    pending: bool
    manifest_image: str | None
    opt_in: bool = False


# --- who -------------------------------------------------------------------------

def is_admin(user):
    return bool(user is not None and user.is_authenticated and user.is_active and user.is_staff)


def principal_for(user, session_key="", *, native=False, ident=None):
    admin = is_admin(user) and not native
    return Principal(admin=admin, user_id=getattr(user, "pk", None) if admin else None,
                     username=user.get_username() if admin else "", session_key=session_key or "",
                     native=native, ident=ident or {})


def _admin(who):
    if isinstance(who, Principal):
        return who.admin
    if isinstance(who, str):
        return who == ADMIN
    return bool(who)


# --- eligibility -----------------------------------------------------------------

def eligible(spec):
    """Whether ``spec`` has anything for guests (see the module docstring)."""
    if getattr(spec, "kind", "app") == "connector":
        return False
    if any(GUEST in tile.modes for tile in getattr(spec, "tiles", ()) or ()):
        return True
    return bool(getattr(spec, "shortcuts", None) or getattr(spec, "tools", None))


def eligible_manifest(app_id, manifest):
    """:func:`eligible` for a stored manifest (also for disabled apps)."""
    from broker.remote import _tiles, headless_connector

    if not isinstance(manifest, dict) or manifest.get("id") != app_id or headless_connector(manifest):
        return False

    hooks = manifest.get("hooks") or ()
    hooks = {h for h in hooks if isinstance(h, str)} if isinstance(hooks, list) else set()
    assistant = manifest.get("assistant", True) is not False
    try:
        tiles = _tiles(app_id, manifest)
    except Exception:
        return False
    return any(GUEST in t.modes for t in tiles) or "shortcuts" in hooks or (assistant and "tools" in hooks)


# --- cached facts ------------------------------------------------------------------

def local_ids():
    return frozenset(spec.id for spec in getattr(settings, "HUB_PLUGINS", ()))


def _load_shares():
    from hub_settings.models import GuestShares

    row = GuestShares.objects.filter(pk=1).values("apps", "revision").first()
    if row is None:
        return None, 0
    return frozenset(a for a in row["apps"] or () if isinstance(a, str)), row["revision"]


def _shares_now():
    global _shares, _logged_missing
    now = time.monotonic()
    with _lock:
        hit = _shares
    if hit is not None and now - hit[0] < CACHE_TTL:
        return hit[1], hit[2]
    try:
        ids, rev = _load_shares()
    except Exception:
        log.exception("couldn't read the guest list; guests get no apps")
        return frozenset(), -1
    if ids is None and not _logged_missing:
        _logged_missing = True
        log.error("no guest list (hub_settings.GuestShares) yet: guests get no apps")
    with _lock:
        _shares = (now, ids, rev)
    return ids, rev


def shared_ids():
    """The ids on the saved list (empty when there is no list: fail closed)."""
    return _shares_now()[0] or frozenset()


def has_list():
    return _shares_now()[0] is not None


def revision():
    return _shares_now()[1]


def _info(row):
    from broker.models import AppInstall

    manifest = row["manifest"]
    pending = manifest is None or row["manifest_fetched_at"] is None
    if not pending and row["version_changed"] is not None and row["manifest_fetched_at"] < row["version_changed"]:
        pending = True  # an update's manifest hasn't arrived yet
    if not pending and isinstance(manifest, dict):
        got = manifest.get("version")
        pending = bool(got and row["version"] and got != row["version"])
    return Info(enabled=row["enabled"], container=row["runtime"] == AppInstall.CONTAINER,
                version=row["version"] or "", eligible=eligible_manifest(row["app_id"], manifest),
                pending=pending, manifest_image=row["manifest_image"], opt_in=bool(row["guest_opt_in"]))


def installs():
    """``{app_id: Info}`` for every install (cached; one query)."""
    global _installs
    now = time.monotonic()
    with _lock:
        hit = _installs
    if hit is not None and now - hit[0] < CACHE_TTL:
        return hit[1]
    if "broker" not in settings.INSTALLED_APPS:
        return {}
    from broker.models import AppInstall

    rows = AppInstall.objects.values("app_id", "enabled", "runtime", "version", "manifest", "manifest_fetched_at",
                                     "version_changed", "manifest_image", "guest_opt_in")
    out = {row["app_id"]: _info(row) for row in rows}
    with _lock:
        _installs = (now, out)
    return out


def supervisor_views():
    """``{app_id: view}`` from the supervisor (cached), None when it can't be
    asked, or "off" when it isn't configured (socket or token unset). Guests
    get no catalog app in either case (:func:`verified` fails closed)."""
    global _views, _logged_off
    from broker import supervisor

    if not supervisor.enabled():
        if not _logged_off:
            _logged_off = True
            log.warning("guest check: the supervisor isn't configured; guests get no catalog apps")
        return "off"
    now = time.monotonic()
    with _lock:
        hit = _views
    if hit is not None and now - hit[0] < CACHE_TTL:
        return hit[1]
    try:
        apps = supervisor.list_apps()
        out = {v.get("app_id"): v for v in apps if isinstance(v, dict)}
    except supervisor.SupervisorError as exc:
        log.warning("guest check: supervisor unavailable: %s", exc)
        out = None
    with _lock:
        _views = (now, out)
    return out


def running_image(view, version):
    """The image the supervisor runs for this version right now, or None
    (installing, mid-upgrade, failed, another version). A failed new build of
    the running version (``rebuild_failed``) left the old image in place and
    running, so that image still counts."""
    if not isinstance(view, dict) or view.get("upgrade_stage"):
        return None
    status = view.get("status")
    kept = status == "failed" and bool(view.get("rebuild_failed")) and not view.get("rebuild_target")
    if status != "installed" and not kept:
        return None
    if version and view.get("installed_version") != version:
        return None
    return view.get("image") or None


def verified(app_id, info=None):
    """Whether the stored manifest came from the image the app runs now.
    Fails closed: with no supervisor (its settings unset or only half set)
    nothing can say which image a catalog app runs, so it isn't verified.
    (External installs have no image; guests never get them at all.)"""
    info = info or installs().get(app_id)
    if info is None:
        return False
    views = supervisor_views()
    if views == "off" or views is None or not info.manifest_image:
        return False  # no supervisor, it can't say, or never verified (see the module docstring)
    image = running_image(views.get(app_id), info.version)
    return bool(image and info.manifest_image == image)


def guest_can_use(app_id):
    if app_id in local_ids():
        return True
    return catalog_guest_can_use(app_id)


#: The ``AppInstall`` fields :func:`_info` reads.
INFO_FIELDS = ("app_id", "enabled", "runtime", "version", "manifest", "manifest_fetched_at", "version_changed",
               "manifest_image", "guest_opt_in")


def views_uncached():
    """The supervisor's views now (no cache): ``{app_id: view}``, ``"off"`` or None (it can't say). For a
    guest-ticket command, fetched before its transaction (no network call under locks: plan §6)."""
    from broker import supervisor

    if not supervisor.enabled():
        return "off"
    try:
        return {v.get("app_id"): v for v in supervisor.list_apps() if isinstance(v, dict)}
    except supervisor.SupervisorError as exc:
        log.warning("guest check: supervisor unavailable: %s", exc)
        return None


def row_guest_can_use(row, shares, views):
    """:func:`catalog_guest_can_use` decided from a locked install row (``INFO_FIELDS``), the locked guest
    list ``shares`` and the supervisor's ``views`` (:func:`views_uncached`). No cache. Fails closed."""
    app_id = row["app_id"] if row else None
    if not app_id or app_id in local_ids() or app_id not in shares:
        return False
    info = _info(row)
    if not (info.enabled and info.container and info.eligible) or info.pending:
        return False
    if views == "off" or not isinstance(views, dict) or not info.manifest_image:
        return False
    image = running_image(views.get(app_id), info.version)
    return bool(image and info.manifest_image == image)


def catalog_guest_can_use(app_id):
    """:func:`guest_can_use` for a catalog install only: shared, enabled,
    eligible, not pending and verified. An id that is also an in-process
    app's never qualifies: the guest list can't say which of the two the
    admin meant, and the install mustn't inherit the in-process app's
    access (#470)."""
    if app_id in local_ids() or app_id not in shared_ids():
        return False
    info = installs().get(app_id)
    if info is None or not (info.enabled and info.container and info.eligible) or info.pending:
        return False
    return verified(app_id, info)


def needs_verify():
    """Enabled catalog apps whose manifest is pending or isn't verified against
    the image they run now (including ones never verified, from before #469)."""
    if supervisor_views() == "off":
        return []
    out = []
    for app_id, info in sorted(installs().items()):
        if not (info.enabled and info.container):
            continue
        if info.pending or not verified(app_id, info):
            out.append(app_id)
    return out


def legacy_shared():
    """Shared, enabled catalog apps whose manifest was never verified (NULL
    ``manifest_image``): the ones ``guest_verify --wake-legacy`` starts once."""
    shared = shared_ids()
    return sorted(app_id for app_id, info in installs().items()
                  if app_id in shared and info.enabled and info.container and info.manifest_image is None)


def exists(app_id):
    """Whether ``app_id`` is something this hub serves: an in-process app or an
    installed, enabled install (from the cached facts; never wakes it)."""
    if not app_id:
        return False
    if app_id in local_ids():
        return True
    info = installs().get(app_id)
    return bool(info and info.enabled)


def caching_allowed(app_id, who):
    """Whether a response for ``app_id`` may keep the app's own (private)
    caching: only an admin, and only for an app guests can use too. Anything
    a guest couldn't see is never stored (``private, no-store``), staff
    included, so signing out can't leave it in the browser's cache."""
    return _admin(who) and guest_can_use(app_id)


# --- decisions -------------------------------------------------------------------

def allowed(app_id, who):
    """Whether ``who`` (a :class:`Principal`, a mode, or True for an admin) may use ``app_id``."""
    if _admin(who):
        return True
    return bool(app_id) and guest_can_use(app_id)


def visible(specs, who):
    """``specs`` filtered to the apps ``who`` may use."""
    if _admin(who):
        return list(specs)
    return [s for s in specs if guest_can_use(s.id)]


def visible_ids(who):
    from .modes import plugins

    return sorted(s.id for s in visible(plugins(), who))


def view_signature(who):
    """Changes whenever the set of apps ``who`` sees changes (``/hub/api/view/``)."""
    from .modes import plugins

    role = ADMIN if _admin(who) else GUEST
    ids = visible_ids(who) if role == GUEST else sorted(s.id for s in plugins())
    return hashlib.sha256(f"{role}|{','.join(ids)}".encode()).hexdigest()[:16]


# --- writes ----------------------------------------------------------------------

def invalidate():
    global _shares, _installs, _views
    with _lock:
        _shares = _installs = _views = None


def _locked_row(by):
    from hub_settings.models import GuestShares

    row = GuestShares.objects.select_for_update().filter(pk=1).first()
    if row is None:
        row = GuestShares.objects.create(pk=1, apps=[], revision=0, updated_by=str(by or "")[:150])
        row = GuestShares.objects.select_for_update().get(pk=1)
    return row


def _changed():
    invalidate()
    try:
        from . import alerts

        alerts.reaudit_all()
    except Exception:
        log.exception("couldn't re-check open alerts")


def _audit(app_id, on, by, why=""):
    from broker.models import AuditEntry

    detail = f"by {by}" + (f": {why}" if why else "")
    AuditEntry.record(app_id, "guest.share" if on else "guest.hide", True, detail)


def can_share(app_id):
    """Whether ``app_id`` may be put on the list: an installed, eligible catalog app."""
    from broker.models import AppInstall

    install = AppInstall.objects.filter(app_id=app_id).values("runtime", "manifest").first()
    return bool(install and install["runtime"] == AppInstall.CONTAINER
                and eligible_manifest(app_id, install["manifest"]))


def lock_list(by="hub"):
    """``GuestShares`` FOR UPDATE, for a writer that goes on to lock an install (plan §2, r5: the guest
    list comes before any ``AppInstall`` row): the manifest refresh and uninstall take it first, as the
    Settings writers do."""
    return _locked_row(by)


def share_row_for_share():
    """The guest list (``access.Shares``: the apps, and apart the connectors whose appliance data is
    shared), its row taken ``FOR SHARE`` to the end of the transaction
    (a guest-ticket command at accept and in its final check: plan §6). Never cached. Empty when
    there is no list (fail closed)."""
    from django.db import connection

    from hub_settings.models import GuestShares

    with connection.cursor() as cur:
        cur.execute(f"SELECT apps, appliance_connectors FROM {GuestShares._meta.db_table} WHERE id = 1 FOR SHARE")
        got = cur.fetchone()
    from appliances.control.access import Shares, shares_of

    return shares_of(got[0], got[1]) if got else Shares()


def _bump_sharing(app_ids):
    """In the sharing writer's transaction, after ``GuestShares``: bump the epochs a sharing change of
    each of ``app_ids`` affects (plan §9): the appliances actively bound to it (the target side) and the
    targets of its open commands, of any principal (an admin's command lifts the app-level cap, but an
    in-flight one is still refused and resent rather than judged against a list that changed), that it
    can still command (the caller side; any other one was bumped by the change that took it out of the
    app's reach). Lock order: the installs, then the appliances, in pk
    order, then their epochs."""
    if not app_ids or "appliances" not in settings.INSTALLED_APPS:
        return
    from appliances.control import access, epoch
    from appliances.control.common import OPEN
    from appliances.models import Appliance, Command
    from broker.models import AppInstall

    rows = list(AppInstall.objects.select_for_update(of=("self",)).filter(app_id__in=sorted(app_ids))
                .order_by("pk").values("pk", "granted_permissions"))
    pks = set()
    for row in rows:
        own = access.own_bound(row["pk"])
        reach = own | access.cover([p for p in row["granted_permissions"] or () if isinstance(p, str)])
        callers = set(Command.objects.filter(install_id=row["pk"], state__in=OPEN, settled_at__isnull=True)
                      .values_list("appliance_id", flat=True))
        pks |= own | (callers & reach)
    locked = list(Appliance.objects.select_for_update(of=("self",)).filter(pk__in=pks).order_by("pk")
                  .values_list("pk", flat=True))
    epoch.bump(*locked)


def share(app_id, on, *, by, why="", bump=True):
    """Show (``on``) or hide one app for guests; True when it changed. ``bump`` False: the caller holds
    the app's identity lock (``bindings.lock_identity``), which bumped its commandable set already."""
    with transaction.atomic():
        row = _locked_row(by)
        ids = list(row.apps or ())
        if on:
            if app_id in ids:
                return False
            if not can_share(app_id):
                raise NotEligible(app_id)
            ids.append(app_id)
        else:
            if app_id not in ids:
                return False
            ids.remove(app_id)
        row.apps = sorted(ids)
        row.revision += 1
        row.updated_by = str(by or "")[:150]
        row.save()
        if bump:
            _bump_sharing([app_id])
        _audit(app_id, on, by, why)
        transaction.on_commit(_changed)
    return True


def share_connector(install_pk, on, *, by, why="", expect_publisher=None):
    """Show (``on``) or hide one connector's appliance data for guests (M8 plan §2.5); True when it changed.
    Apart from :func:`share` (its pages): the entry names the install pk and the publisher the hub verified
    for the build it runs now, so a reinstall, a publisher change or a rebind to another connector isn't
    shared until an admin shares it again. Raises :class:`NotEligible` when the hub can't vouch for the
    connector's publisher. Lock order: the guest list, the install, its appliances, their epochs.

    ``expect_publisher`` (an enable from a page): the publisher that page showed. It is compared with the
    install's verified publisher under the install's row lock; any difference (a replacement build kept the
    pk) raises :class:`Stale` and nothing changes. A disable never needs it: hiding is always safe."""
    from appliances.bindings import trusted_publisher
    from appliances.control import access, epoch
    from appliances.models import Appliance
    from broker.models import AppInstall

    with transaction.atomic():
        row = _locked_row(by)
        install = AppInstall.objects.select_for_update(of=("self",)).filter(pk=install_pk).first()
        before = access.parse_connectors(row.appliance_connectors)
        after = {e for e in before if e[0] != install_pk}
        if on:
            publisher = trusted_publisher(install)
            if not publisher:
                raise NotEligible(getattr(install, "app_id", "") or str(install_pk))
            if expect_publisher is not None and expect_publisher != publisher:
                raise Stale(getattr(install, "app_id", "") or str(install_pk))
            after.add((install_pk, publisher))
        if frozenset(after) == before:
            return False
        row.appliance_connectors = sorted([pk, pub] for pk, pub in after)
        row.revision += 1
        row.updated_by = str(by or "")[:150]
        row.save()
        locked = list(Appliance.objects.select_for_update(of=("self",)).filter(pk__in=access.own_bound(install_pk))
                      .order_by("pk").values_list("pk", flat=True))
        epoch.bump(*locked)
        _audit(getattr(install, "app_id", "") or str(install_pk), on, by,
               "appliance data" + (f": {why}" if why else ""))
        transaction.on_commit(_changed)
    return True


def save_all(ids, *, expected_revision, by):
    """Replace the list from Settings; raises :class:`Conflict` if it changed
    since ``expected_revision`` and :class:`NotEligible` for an app that can't be shared."""
    wanted = sorted(set(ids))
    with transaction.atomic():
        row = _locked_row(by)
        if row.revision != expected_revision:
            raise Conflict(row.revision)
        before = set(row.apps or ())
        for app_id in set(wanted) - before:
            if not can_share(app_id):
                raise NotEligible(app_id)
        row.apps = wanted
        row.revision += 1
        row.updated_by = str(by or "")[:150]
        row.save()
        _bump_sharing(set(wanted) ^ before)
        for app_id in sorted(set(wanted) - before):
            _audit(app_id, True, by)
        for app_id in sorted(before - set(wanted)):
            _audit(app_id, False, by)
        transaction.on_commit(_changed)
    return row.revision


def saved():
    """``(apps, revision, row)`` straight from the database (Settings)."""
    from hub_settings.models import GuestShares

    row = GuestShares.objects.filter(pk=1).first()
    return (list(row.apps or ()) if row else []), (row.revision if row else 0), row


def on_manifest(install, manifest, attempt):
    """Called inside the verified manifest write (``broker.remote``): drop an
    app that is no longer eligible, and apply the install screen's opt-in when
    it was given on this attempt. Returns "shared", "nothing" (opted in but
    nothing for guests), "dropped" or None."""
    from broker.models import AppInstall

    ok = eligible_manifest(install.app_id, manifest) and install.runtime == AppInstall.CONTAINER
    result = None
    opted = AppInstall.objects.filter(pk=install.pk, install_attempt=attempt, guest_opt_in=True,
                                      guest_opt_in_attempt=attempt).update(guest_opt_in=False)
    if opted:
        result = "nothing"
        if ok:
            share(install.app_id, True, by="install", why="shown to guests when installed", bump=False)
            result = "shared"
    if not ok and install.app_id in _saved_ids():
        share(install.app_id, False, by="update", why="has nothing for guests any more", bump=False)
        result = "dropped"
    return result


def _saved_ids():
    from hub_settings.models import GuestShares

    row = GuestShares.objects.filter(pk=1).values("apps").first()
    return set(row["apps"] or ()) if row else set()


def on_uninstall(app_id):
    """The app's row is being deleted: take it off the list in the same transaction (which holds the
    app's identity lock: its commandable set was bumped there)."""
    if app_id in _saved_ids():
        share(app_id, False, by="uninstall", why="uninstalled", bump=False)
