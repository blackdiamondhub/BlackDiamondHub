"""Installing, upgrading and removing container apps.

The catalog says what exists, bdh-supervisor runs it and :class:`AppInstall`
is the hub's record: the version, the token generation, the public port (whose
index is the supervisor's slot) and what the admin approved. An update that
asks for more than was approved (permissions, network, companions) raises
:class:`ReapprovalRequired` until it is approved.
"""
import json
import logging
import re
import time
import uuid

from django.conf import settings
from django.db import transaction
from django.utils import timezone
from packaging.version import InvalidVersion, Version

from . import catalog, contracts, leases, names, remote, supervisor
from .errors import ServiceError
from .leases import Busy
from .models import AppInstall, is_reserved
from .tokens import token_for

log = logging.getLogger(__name__)

NETWORKS = ("none", "outbound", "lan")  # least to most privileged
INSTALL_TIMEOUT = 900.0
POLL = 2.0
MANIFEST_TRIES = 30
TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")
BRAND_KEYS = ("name", "subtitle")

# Tests replace this.
sleep = time.sleep


class InstallFailed(ServiceError):
    """The supervisor reported the install as failed (not merely slow)."""


class ReapprovalRequired(ServiceError):
    """The new version wants more than the admin approved; ``widened`` says what."""

    def __init__(self, app_id, version, widened):
        self.widened = widened
        parts = []
        if widened.get("permissions"):
            parts.append("permissions " + ", ".join(widened["permissions"]))
        if widened.get("network"):
            parts.append(f"network {widened['network']}")
        if widened.get("companions"):
            parts.append("companions " + ", ".join(widened["companions"]))
        super().__init__(f"{app_id} {version} needs approval for: {'; '.join(parts)}")


# --- what the catalog asks for ------------------------------------------------

def _strings(value):
    return sorted({v for v in value or () if isinstance(v, str)})


def requested(entry):
    """What catalog version ``entry`` asks for."""
    network = entry.get("network")
    return {
        "permissions": _strings(entry.get("permissions")),
        "network": network if network in NETWORKS else "none",
        "companions": _strings(entry.get("companions")),
    }


def _rank(network):
    return NETWORKS.index(network) if network in NETWORKS else 0


def declined(install):
    """Permissions an earlier version asked for and the admin left off."""
    return set(install.requested_permissions or ()) - set(install.granted_permissions or ())


def widened(install, entry):
    """What ``entry`` asks for beyond ``install``'s approval (empty when nothing).

    Permissions the admin already declined don't count: they stay off without
    asking again."""
    want = requested(entry)
    out = {}
    # Reads of contracts this hub doesn't know can't be granted, so there's nothing to approve.
    perms = sorted(p for p in set(want["permissions"]) - set(install.granted_permissions or ()) - declined(install)
                   if contracts.grantable(p))
    if perms:
        out["permissions"] = perms
    if _rank(want["network"]) > _rank(install.approved_network):
        out["network"] = want["network"]
    companions = sorted(set(want["companions"]) - set(install.approved_companions or ()))
    if companions:
        out["companions"] = companions
    return out


# --- what the hub tells the supervisor ---------------------------------------

def time_zone():
    try:
        from bdh_sdk.location import location

        where = location()
        tz = where.timezone if where else ""
    except Exception:
        tz = ""
    tz = tz or getattr(settings, "TIME_ZONE", "UTC") or "UTC"
    return tz if TZ_RE.match(tz) else "UTC"


def hub_brand():
    brand = getattr(settings, "HUB_BRAND", None) or {}
    return {k: brand[k] for k in BRAND_KEYS if isinstance(brand.get(k), str)}


def _local_ids():
    return {spec.id for spec in getattr(settings, "HUB_PLUGINS", ())}


def _put(install, opt_in=False):
    """Send ``install`` to the supervisor as a new install attempt: a finish or a
    manifest fetch still running for an earlier attempt then writes nothing.

    The install screen's "show to guests" (``opt_in``) is written in the same
    update as the new attempt, bound to it (R-5); any new attempt drops an
    earlier attempt's opt-in."""
    install.install_attempt = uuid.uuid4()
    install.guest_opt_in = bool(opt_in)
    install.guest_opt_in_attempt = install.install_attempt if opt_in else None
    AppInstall.objects.filter(pk=install.pk).update(
        install_attempt=install.install_attempt, guest_opt_in=install.guest_opt_in,
        guest_opt_in_attempt=install.guest_opt_in_attempt)
    return supervisor.put_app(
        install.app_id, version=install.version, token=token_for(install), slot=install.slot,
        network=install.approved_network or "none", allow_lan=install.allow_lan,
        time_zone=time_zone(), hub_brand=hub_brand())


def wait_installed(app_id, timeout=INSTALL_TIMEOUT):
    """Poll the supervisor until ``app_id`` is installed; returns its view."""
    deadline = time.monotonic() + timeout
    while True:
        view = supervisor.get_app(app_id)
        if view.get("status") == "installed":
            return view
        if view.get("status") == "failed":
            raise InstallFailed(f"{app_id} install failed: {view.get('error') or 'unknown error'}")
        if time.monotonic() >= deadline:
            raise ServiceError(f"{app_id} is still {view.get('status')} after {int(timeout)}s")
        leases.beat()
        sleep(POLL)


def _apply_view(install, view, attempt):
    """Take the supervisor's view of ``install``; False (nothing written) when
    ``attempt`` isn't the row's current install attempt any more."""
    fields = {"upstream": view.get("upstream") or "", "enabled": True}
    for name in ("network", "lifecycle"):
        if isinstance(view.get(name), str):
            fields[name] = view[name]
    if isinstance(view.get("memory_mb"), int):
        fields["memory_mb"] = view["memory_mb"]
    # A conditional update, not save(): a finish for an older attempt mustn't
    # overwrite what a newer install or update wrote (so no post_save either:
    # installs_changed is called by hand). Fenced: a holder that was taken
    # over must not change the app.
    with leases.fence():
        written = AppInstall.objects.filter(pk=install.pk, install_attempt=attempt).update(
            updated=timezone.now(), **fields)
    if not written:
        log.info("%s: install attempt %s was superseded; not finishing it", install.app_id, attempt)
        return False
    for name, value in fields.items():
        setattr(install, name, value)
    remote.installs_changed(instance=install)
    return True


def _load_manifest(install, tries=MANIFEST_TRIES, attempt=None):
    """Start the app and fetch its manifest (its tiles, settings and permissions).

    A just-recreated app can take a few seconds to answer, so keep trying.
    Returns VERIFIED, PENDING (not fetched or not verified yet) or SUPERSEDED.
    """
    try:
        for n in range(tries):
            try:
                with leases.fence():  # the manifest is saved on the record
                    supervisor.start(install.app_id, wait=True)
                    remote.fetch_manifest(install, attempt=attempt)
                return VERIFIED
            except remote.Stale as exc:
                log.info("%s", exc)
                return SUPERSEDED
            except (supervisor.SupervisorError, remote.RemoteError) as exc:
                if n == tries - 1:
                    log.warning("%s: manifest not fetched yet: %s", install.app_id, exc)
                    return PENDING
            sleep(POLL)
    finally:
        remote.installs_changed()
    return PENDING


def _entry(app_id, version):
    entry = catalog.find(app_id, version)
    api = catalog.hub_api()
    if entry.get("hub_api") != api:
        raise ServiceError(f"{app_id} {entry['version']} is a hub API {entry.get('hub_api')} app; "
                           f"container apps need hub API {api}")
    return entry


# --- the operations -----------------------------------------------------------

def _narrow(asked, permissions):
    """``asked`` limited to ``permissions`` (all of ``asked`` when that is None)."""
    if permissions is None:
        return list(asked)
    keep = set(_strings(permissions))
    return [p for p in asked if p in keep]


def _grantable(permissions):
    """``permissions`` minus reads of contracts this hub doesn't know (never granted)."""
    return [p for p in permissions if contracts.grantable(p)]


def _by_default(asked, have=()):
    """What approving without choosing grants: personal reads stay off unless
    already granted (design §5.4); the admin turns them on by hand."""
    return [p for p in asked if not contracts.personal(p) or p in have]


def install(app_id, version=None, *, network=None, allow_lan=None, approve=False, permissions=None,
            wait=True, timeout=INSTALL_TIMEOUT, show_to_guests=False):
    """Install ``app_id`` from the catalog, or update it when it is installed.

    A fresh install approves what the version asks for, narrowed by
    ``network`` and ``permissions`` (``allow_lan`` None means off). An
    installed app goes through :func:`update_to`, so its LAN access and grants
    are kept unless asked otherwise.

    ``show_to_guests`` (a fresh install only) puts the app on Settings -> What
    guests see once this install's manifest is verified and says it has
    something for guests (``hub.guest_access.on_manifest``).
    """
    if network is not None and network not in NETWORKS:
        raise ServiceError(f"network must be one of {', '.join(NETWORKS)}")
    if is_reserved(app_id):
        raise ServiceError(f"{app_id} is reserved for the hub and can't be installed")
    if app_id in _local_ids():
        raise ServiceError(f"{app_id} runs in-process on this hub; set runtime = \"container\" "
                           f"in its [apps.{app_id}] site table to run it in a container")
    existing = AppInstall.objects.filter(app_id=app_id).first()
    if existing is not None and not existing.is_container:
        raise ServiceError(f"{app_id} is an external app; remove it with broker_app --remove first")
    if not supervisor.enabled():
        raise supervisor.SupervisorDisabled("the supervisor isn't configured on this hub")
    if existing is not None:
        return update_to(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                         permissions=permissions, wait=wait, timeout=timeout)
    with leases.held(app_id, "install") as lease:
        if AppInstall.objects.filter(app_id=app_id).exists():  # installed while we waited
            return update_to(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                             permissions=permissions, wait=wait, timeout=timeout)
        record = _install_new(app_id, version, network, allow_lan, permissions, show_to_guests)
        if wait:
            _finish(record, timeout)
        else:
            lease.hand_off()
            record.lease_token = lease.token
        return record


def _install_new(app_id, version, network, allow_lan, permissions, show_to_guests=False):
    entry = _entry(app_id, version)
    want = requested(entry)
    approved = want["network"] if network is None else network
    with leases.fence():
        key = AppInstall.cookie_key(app_id)
        clash = next((i.app_id for i in AppInstall.objects.select_for_update()
                      if AppInstall.cookie_key(i.app_id) == key), None)
        if clash:
            raise ServiceError(f"{app_id} clashes with installed app {clash}")
        record = AppInstall(
            app_id=app_id, runtime=AppInstall.CONTAINER, version=entry["version"], enabled=False,
            requested_permissions=want["permissions"],
            granted_permissions=_grantable(_by_default(want["permissions"]) if permissions is None
                                           else _narrow(want["permissions"], permissions)),
            approved_network=approved, allow_lan=bool(allow_lan), approved_companions=want["companions"],
            network=want["network"], lifecycle=entry.get("lifecycle") or "",
            memory_mb=entry.get("memory_mb") if isinstance(entry.get("memory_mb"), int) else None)
        record.full_clean(exclude=["port"])
        record.save()
    # The delete runs outside the failed block: inside it, the raise would roll it back.
    try:
        with leases.fence():
            _put(record, opt_in=show_to_guests)
    except supervisor.SupervisorError:
        with leases.fence():
            record.delete()
        raise
    return record


VERIFIED, PENDING, SUPERSEDED = "verified", "pending", "superseded"


def _finish(record, timeout, attempt=None):
    """Wait for the supervisor, then take its view and the manifest, both bound
    to ``attempt`` (default: the record's current one).

    Returns ``(state, guest)``: ``state`` is VERIFIED (a manifest verified
    against the running image was saved), PENDING (none could be yet; the hub
    tries again when it next sees the app up) or SUPERSEDED (a newer install or
    update took over; nothing more was written); ``guest`` is the manifest's
    guest result (``hub.guest_access.on_manifest``) or None."""
    attempt = attempt or record.install_attempt
    view = wait_installed(record.app_id, timeout)
    # The supervisor's own view (where the app is, its network and lifecycle):
    # not from the app, so it doesn't wait for the manifest's verification.
    if not _apply_view(record, view, attempt):
        return SUPERSEDED, None
    record.guest_result = None
    state = _load_manifest(record, attempt=attempt)
    return state, getattr(record, "guest_result", None)


def update_to(app_id, version=None, *, approve=False, network=None, allow_lan=None, permissions=None,
              disable_autoupdate=False, wait=True, timeout=INSTALL_TIMEOUT):
    """Upgrade, downgrade or reinstall installed container app ``app_id``.

    The one update path for Settings, "Update all", the nightly auto-update
    and ``app_install``. What the admin approved stays as it is: LAN access
    (``allow_lan`` None keeps it) and granted permissions only change when a
    version asks for more and ``approve`` is given; approving a new ``lan``
    network is the admin's LAN grant.

    Holds the app's lease (:mod:`broker.leases`); raises :class:`Busy` while
    another install, update or uninstall of it runs.
    """
    with leases.held(app_id, "update") as lease:
        record = update_to_locked(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                                  permissions=permissions, disable_autoupdate=disable_autoupdate,
                                  wait=wait, timeout=timeout)
        if not wait:
            lease.hand_off()
            record.lease_token = lease.token
        return record


def update_to_locked(app_id, version=None, *, approve=False, network=None, allow_lan=None, permissions=None,
                     disable_autoupdate=False, wait=True, timeout=INSTALL_TIMEOUT):
    record = AppInstall.objects.get(app_id=app_id)
    if not record.is_container:
        raise ServiceError(f"{app_id} isn't a container app")
    entry = _entry(app_id, version)
    extra = widened(record, entry)
    if extra and not approve:
        raise ReapprovalRequired(app_id, entry["version"], extra)
    if allow_lan is None and extra.get("network") == "lan":
        allow_lan = True
    if disable_autoupdate:
        record.auto_update = False
    return upgrade(record, entry, network=network, allow_lan=allow_lan, approve=bool(extra),
                   permissions=permissions, wait=wait, timeout=timeout)


def upgrade(record, entry, *, network=None, allow_lan=None, approve=False, permissions=None,
            wait=True, timeout=INSTALL_TIMEOUT):
    extra = widened(record, entry)
    if extra and not approve:
        raise ReapprovalRequired(record.app_id, entry["version"], extra)
    want = requested(entry)
    before = {f: getattr(record, f) for f in _UPGRADE_FIELDS}
    if approve:
        if permissions is None:
            skip = declined(record)
            record.granted_permissions = _by_default([p for p in want["permissions"] if p not in skip],
                                                     record.granted_permissions or ())
        record.approved_companions = want["companions"]
        record.approved_network = want["network"]
    if permissions is not None:
        # Narrowing never needs approval; widening only comes with it.
        allowed = want["permissions"] if approve else record.granted_permissions or ()
        record.granted_permissions = _narrow([p for p in want["permissions"] if p in allowed], permissions)
    if network is not None:
        record.approved_network = network
    if allow_lan is not None:
        record.allow_lan = bool(allow_lan)
    changed = record.version != entry["version"]
    if changed and record.version:
        record.version_changed = timezone.now()
    record.version = entry["version"]
    record.requested_permissions = want["permissions"]
    record.granted_permissions = _grantable(p for p in record.granted_permissions or ()
                                            if p in want["permissions"])
    # The old manifest stays until the new version's is fetched: clearing it
    # took the app's pages down (404) for the whole update.
    try:
        with leases.fence():
            record.save()
            _put(record)
    except supervisor.SupervisorError:
        _restore(record, before, reput=False)
        raise
    if wait:
        try:
            _finish(record, timeout)
        except InstallFailed:
            # The supervisor kept (and restarts) the old version; say so, or
            # the app would look current and never be offered the update again.
            _restore(record, before, reput=True)
            raise
    return record


# What upgrade() changes on the record, put back when the new version fails.
_UPGRADE_FIELDS = ("version", "version_changed", "requested_permissions", "granted_permissions",
                   "approved_companions", "approved_network", "allow_lan")


def _restore(record, before, *, reput):
    log.warning("%s: upgrade to %s failed; staying on %s", record.app_id, record.version, before["version"])
    for name, value in before.items():
        setattr(record, name, value)
    with leases.fence():
        record.save()
        if reput:
            # Point the supervisor back at the version that is still installed,
            # which clears its failed state without pulling anything.
            try:
                _put(record)
            except supervisor.SupervisorError as exc:
                log.warning("%s: couldn't point the supervisor back at %s: %s",
                            record.app_id, record.version, exc)
    remote.installs_changed()


def set_permissions(app_id, permissions):
    """Grant ``app_id`` exactly ``permissions`` (only ones it asks for)."""
    from . import shares

    record = AppInstall.objects.get(app_id=app_id)
    before = contracts.readable(record)
    record.granted_permissions = _grantable(_narrow(record.requested_permissions or [], permissions))
    record.save(update_fields=["granted_permissions", "updated"])
    remote.installs_changed()
    transaction.on_commit(lambda: _reads_changed(shares, app_id, before))
    return record


def _reads_changed(shares, app_id, before):
    try:
        shares.reads_changed(app_id, before)
    except Exception:
        log.exception("couldn't notify %s of its changed reads", app_id)


NOTHING_FOR_GUESTS = "{name} has nothing for guests, so it always needs sign-in."


def finish(app_id, attempt=None, timeout=INSTALL_TIMEOUT, lease_token=None):
    """Finish an install or update started with ``wait=False``.

    ``attempt`` is the install attempt the caller started; when the app has
    been reinstalled or updated since, this does nothing.

    Adopts the lease that install/update handed off (``lease_token``). Without
    one it takes the lease like an install would, which is :class:`Busy` while
    a handoff or any other lease is live, so a ``wait=False`` caller must pass
    the token it was given. Every way the lease can go to
    someone else (the handoff was taken over, a live lease is in the way, it
    was taken over while finishing) ends in :func:`_lease_went`: SUPERSEDED
    when a newer attempt is confirmed, quietly when the app is gone, the lease
    error while this attempt is still the current one.
    """
    try:
        lease = leases.adopt(app_id, lease_token)
    except leases.LeaseError as exc:
        return _lease_went(app_id, attempt, exc)
    try:
        with leases.holding(lease):
            return _finish_attempt(app_id, attempt, timeout)
    except leases.Lost as exc:
        return _lease_went(app_id, attempt, exc)


def _lease_went(app_id, attempt, exc):
    """``finish`` lost the lease (``exc``): settle this attempt's result or re-raise.

    Reads the record as it is now and writes nothing to it: the attempt that
    has the lease owns the record.
    """
    from . import jobs

    record = AppInstall.objects.filter(app_id=app_id).first()
    if record is None:
        log.info("%s: uninstalled before its install attempt %s finished", app_id, attempt)
        return None
    if attempt is not None and str(record.install_attempt) != str(attempt):
        log.info("%s: install attempt %s was superseded (%s); not finishing it", app_id, attempt, exc)
        jobs.set_info(app_id, result=SUPERSEDED)
        return record
    raise exc


def _finish_attempt(app_id, attempt, timeout):
    from . import jobs

    record = AppInstall.objects.filter(app_id=app_id).first()
    if record is None:
        if attempt is None:
            raise AppInstall.DoesNotExist(app_id)
        log.info("%s: uninstalled before its install attempt %s finished", app_id, attempt)
        return None
    if attempt is not None and str(record.install_attempt) != str(attempt):
        log.info("%s: install attempt %s was superseded; not finishing it", app_id, attempt)
        jobs.set_info(app_id, result=SUPERSEDED)
        return record
    state, guest = _finish(record, timeout, attempt)
    jobs.set_info(app_id, result=state)
    if state == PENDING:
        log.info("%s: installed; its manifest isn't verified yet (guests can't use it until it is)", app_id)
    if guest == "nothing":
        jobs.note(app_id, NOTHING_FOR_GUESTS.format(name=names.install_name(record)))
    return record


def update_available(record, data=None):
    """The newest compatible catalog version newer than ``record``'s, or None."""
    if not record.is_container:
        return None
    api = catalog.hub_api()
    usable = [v for v in catalog.versions(record.app_id, data) if v.get("hub_api") == api]
    if not usable:
        return None
    newest = usable[0]
    return newest if _newer(newest["version"], record.version or "") else None


def _newer(a, b):
    """Whether version ``a`` is newer than ``b`` (PEP 440, so 2.3.0b2 > 2.3.0b1 > 2.2.0)."""
    try:
        return Version(a) > Version(b)
    except InvalidVersion:
        return a != b


def pending_updates(data=None, *, only_auto=False):
    """``[(record, entry)]`` for installed container apps with a newer usable version."""
    out = []
    for record in AppInstall.objects.filter(runtime=AppInstall.CONTAINER).order_by("app_id"):
        if only_auto and not record.auto_update:
            continue
        entry = update_available(record, data)
        if entry is not None:
            out.append((record, entry))
    return out


def update_all(*, only_auto=False, timeout=INSTALL_TIMEOUT):
    """Update every app with a newer version that needs no new approval.

    Returns ``{app_id: "updated <v>" | "needs approval" | "busy" | "failed: ..."}``;
    an app that is being installed, updated or uninstalled elsewhere is "busy".
    """
    results = {}
    for record, entry in pending_updates(only_auto=only_auto):
        try:
            update_to(record.app_id, entry["version"], timeout=timeout)
            results[record.app_id] = f"updated {entry['version']}"
        except ReapprovalRequired:
            results[record.app_id] = "needs approval"
        except Busy:
            results[record.app_id] = "busy"
        except AppInstall.DoesNotExist:  # uninstalled since the list was made
            results[record.app_id] = "busy"
        except (ServiceError, catalog.CatalogError, supervisor.SupervisorError) as exc:
            log.warning("%s: update to %s failed: %s", record.app_id, entry["version"], exc)
            results[record.app_id] = f"failed: {exc}"
    return results


def install_site_apps(*, timeout=INSTALL_TIMEOUT):
    """Install every ``runtime = "container"`` app in ``site.toml`` that isn't installed.

    Each gets what its newest version asks for; ``allow_lan = true`` in its
    site table also allows host networking. Returns ``{app_id: "installed <v>"
    | "failed: ..."}`` for the apps it tried.
    """
    site_apps = getattr(settings, "HUB_SITE_APPS", {}) or {}
    installed = set(AppInstall.objects.values_list("app_id", flat=True))
    results = {}
    for app_id in sorted(set(getattr(settings, "HUB_CONTAINER_APPS", ())) - installed):
        conf = site_apps.get(app_id) or {}
        try:
            record = install(app_id, allow_lan=conf.get("allow_lan") is True, timeout=timeout)
            results[app_id] = f"installed {record.version}"
        except (ServiceError, catalog.CatalogError, supervisor.SupervisorError) as exc:
            log.warning("%s: site install failed: %s", app_id, exc)
            results[app_id] = f"failed: {exc}"
    return results


class NotEligible(ServiceError):
    """The app may not be removed this way (checked under its lease)."""


def uninstall(app_id, purge=False, *, eligible=None):
    """Remove ``app_id``: the appliances it serves, its container (and with ``purge`` its data) and its record.

    Holds the app's lease, so it can't run while the app is being installed or
    updated (raises :class:`Busy`), and nothing can update it meanwhile.
    ``eligible(record)`` is called under the lease, with the record as it is
    then (or None), before anything is touched; it raises to refuse.
    """
    with leases.held(app_id, "uninstall"), leases.fence():
        record = AppInstall.objects.filter(app_id=app_id).first()  # read under the lease
        if eligible is not None:
            eligible(record)
        return _uninstall(app_id, record, purge)


def _uninstall(app_id, record, purge):
    from appliances import remove

    result = {"deleted": False, "purged_data": False}
    if record is not None:
        try:  # first: if history can't be cleared, nothing else is touched
            remove.remove_all(record)
        except Exception as exc:  # noqa: BLE001 - usually the history database being unreachable
            raise ServiceError(f"couldn't remove its appliances ({exc}); nothing was uninstalled") from exc
    if record is None or record.is_container:
        # With no record it may still be a container the supervisor knows of.
        try:
            result = supervisor.delete_app(app_id, purge_data=purge)
        except (supervisor.NotFound, supervisor.SupervisorDisabled):
            if record is None:
                raise ServiceError(f"{app_id} isn't installed") from None
    if record is not None:
        from hub import guest_access

        with transaction.atomic():
            guest_access.on_uninstall(app_id)
            record.delete()
    return result


# --- Leftover data: what the supervisor kept after an uninstall (#477) ---------
#
# GET /data lists apps that have no supervisor record but still own data
# volumes, each with an opaque ``generation`` that changes whenever an install
# claims the data or a volume is replaced. DELETE /data/{id} deletes only that
# generation (409 ``changed`` otherwise), so a page opened before a reinstall
# can never delete what the reinstall used.

APP_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
GENERATION_RE = re.compile(r"^[0-9a-f]{32}$")
LEFTOVER_STATES = ("not_installed", "partly_deleted")
REASON_CODES = ("in_use", "driver", "not_found", "not_tried")
DATA_ROLES = ("data", "snapshot")


class Leftovers:
    """What Settings → Apps shows under Leftover data.

    ``status`` is ``ok`` (``rows`` is the list, maybe empty), ``hidden`` (no
    supervisor, or one too old to list data: no card) or ``error`` (it
    couldn't be asked just now).
    """

    def __init__(self, status, rows=()):
        self.status, self.rows = status, list(rows)

    def __repr__(self):
        return f"Leftovers({self.status!r}, {self.rows!r})"


class DataDeleted:
    """The outcome of :func:`delete_data`: one of ``DATA_OUTCOMES``, with the
    volume names the supervisor confirmed deleted and the ones it kept."""

    def __init__(self, outcome, deleted=(), kept=()):
        self.outcome, self.deleted, self.kept = outcome, list(deleted), list(kept)

    def __repr__(self):
        return f"DataDeleted({self.outcome!r}, deleted={self.deleted!r}, kept={self.kept!r})"


DATA_OUTCOMES = ("deleted", "already_gone", "busy", "partial", "unknown", "changed", "installed",
                 "in_use", "failed", "unreachable", "unsupported")
# Outcomes where nothing was tried because the hub or the supervisor refused first.
_REFUSED = ("busy", "installed", "changed", "in_use")


def _data_volumes(app_id):
    return (f"bdh-app-{app_id}-data", f"bdh-app-{app_id}-data-snap")


class _Malformed(ValueError):
    """A supervisor reply that isn't the shape it promised: nothing in it is believed."""


def _names(app_id, value):
    """``value`` as a non-empty list of ``app_id``'s own data volume names, each once; else :class:`_Malformed`."""
    own = _data_volumes(app_id)
    if not (isinstance(value, list) and value and all(isinstance(n, str) and n in own for n in value)
            and len(set(value)) == len(value)):
        raise _Malformed("volume names")
    return list(value)


def _kept(app_id, value):
    """``value`` as a non-empty list of ``{name, reason_code}`` for ``app_id``'s volumes; else :class:`_Malformed`."""
    if not (isinstance(value, list) and value and all(isinstance(k, dict) for k in value)):
        raise _Malformed("kept")
    names = _names(app_id, [k.get("name") for k in value])
    if not all(k.get("reason_code") in REASON_CODES for k in value):
        raise _Malformed("reason code")
    return [{"name": n, "reason_code": k["reason_code"]} for n, k in zip(names, value)]


def _leftover_row(item):
    """One row of the supervisor's listing, checked; :class:`_Malformed` if it isn't the promised shape."""
    if not isinstance(item, dict):
        raise _Malformed("row")
    app_id, generation, state = item.get("app_id"), item.get("generation"), item.get("state", "not_installed")
    if not (isinstance(app_id, str) and APP_ID_RE.fullmatch(app_id)
            and isinstance(generation, str) and GENERATION_RE.fullmatch(generation) and isinstance(state, str)):
        raise _Malformed("row")
    volumes = item.get("volumes")
    if not (isinstance(volumes, list) and all(isinstance(v, dict) for v in volumes)):
        raise _Malformed("volumes")
    names = _names(app_id, [v.get("name") for v in volumes])
    roles = dict(zip(_data_volumes(app_id), DATA_ROLES))
    if any(v.get("role") != roles[n] for n, v in zip(names, volumes)):
        raise _Malformed("role")
    return {"app_id": app_id, "generation": generation,
            # Anything but a confirmed partial delete reads "Not installed" (never worked out from volumes).
            "state": state if state in LEFTOVER_STATES else "not_installed",
            "volumes": [{"name": n, "role": roles[n]} for n in names]}


def leftover_data(timeout=None):
    """:class:`Leftovers` from the supervisor: rows for apps not installed here and not being changed.

    A listing that isn't the promised shape (any row) is ``error``: the card offers
    "Check again" and nothing in it is shown or deletable.
    """
    if not supervisor.enabled():
        return Leftovers("hidden")
    try:
        reply = supervisor.leftover_data(timeout=timeout or supervisor.TIMEOUT)
    except supervisor.SupervisorDisabled:
        return Leftovers("hidden")
    except supervisor.SupervisorError as exc:
        if exc.status in (404, 405) and not exc.kind:
            return Leftovers("hidden")  # a supervisor from before GET /data
        log.warning("leftover data: couldn't list it (%s)", type(exc).__name__)
        return Leftovers("error")
    if isinstance(reply, dict) and not reply.get("supported"):
        return Leftovers("hidden")  # an answer from before GET /data could list data
    try:
        if not (isinstance(reply, dict) and isinstance(reply.get("leftovers"), list)):
            raise _Malformed("listing")
        rows = [_leftover_row(item) for item in reply["leftovers"]]
        if len({r["app_id"] for r in rows}) != len(rows):
            raise _Malformed("an app listed twice")
    except _Malformed as exc:
        log.warning("leftover data: the listing isn't the expected shape (%s)", exc)
        return Leftovers("error")
    installed = set(AppInstall.objects.filter(app_id__in=[r["app_id"] for r in rows])
                    .values_list("app_id", flat=True))
    return Leftovers("ok", [r for r in rows if r["app_id"] not in installed and not leases.busy(r["app_id"])])


def leftover_row(app_id):
    """The Leftover data row for ``app_id`` (a quick look, 3 s), or None if there isn't one or nobody can say.

    Never raises: it only decides whether an uninstall message links to the card.
    """
    try:
        listing = leftover_data(timeout=supervisor.QUICK_TIMEOUT)
    except Exception:  # noqa: BLE001 - the uninstall already happened; only the link is lost
        log.warning("leftover data: couldn't look for %s's row", app_id, exc_info=True)
        return None
    return next((r for r in listing.rows if r["app_id"] == app_id), None) if listing.status == "ok" else None


def _data_reply(app_id, generation):
    """Ask the supervisor to delete ``app_id``'s data of ``generation``; one outcome per reply.

    ``deleted`` and ``partial`` are claimed only on their own status with every
    confirmation field well formed; any other reply that may have acted is ``unknown``.
    """
    try:
        status, reply = supervisor.delete_data(app_id, generation)
    except supervisor.SupervisorNoReply:
        return DataDeleted("unknown")  # it may have acted: never "not deleted"
    except supervisor.SupervisorDisabled:
        return DataDeleted("unsupported")
    except supervisor.SupervisorUnavailable:
        return DataDeleted("unreachable")
    except supervisor.SupervisorError as exc:
        kind, status, body = exc.kind, exc.status, exc.body or {}
        if not kind:
            # An old supervisor has no such route; any other untyped reply (a proxy's 502,
            # a body that isn't JSON) doesn't say what happened.
            return DataDeleted("unsupported" if status in (404, 405) else "unknown")
        typed = {(404, "no_data"): "already_gone", (409, "changed"): "changed",
                 (409, "installed"): "installed", (409, "in_use"): "in_use",
                 (500, "partial"): "partial", (502, "unknown"): "unknown", (502, "driver"): "failed"}
        outcome = typed.get((status, kind), "failed")
        if outcome == "partial":
            try:
                deleted, kept = _names(app_id, body.get("deleted")), _kept(app_id, body.get("kept"))
                after = body.get("generation")
                # A confirmed partial delete moves the data to a new generation: one that isn't
                # exactly 32 hex characters, or is the one we sent, confirms nothing.
                if (set(deleted) & {k["name"] for k in kept}
                        or not (isinstance(after, str) and GENERATION_RE.fullmatch(after))
                        or after == generation):
                    raise _Malformed("partial")
            except _Malformed:
                log.warning("leftover data: %s: a partial reply that doesn't add up", app_id)
                return DataDeleted("unknown")
            return DataDeleted("partial", deleted, kept)
        if outcome == "failed" and (status, kind) == (502, "driver"):
            try:
                return DataDeleted("failed", kept=_kept(app_id, body.get("kept")))
            except _Malformed:
                return DataDeleted("failed")
        return DataDeleted(outcome)
    try:
        if status != 200 or not isinstance(reply, dict):
            raise _Malformed(f"HTTP {status}")
        return DataDeleted("deleted", _names(app_id, reply.get("deleted")))
    except _Malformed:
        log.warning("leftover data: %s: a delete reply that doesn't confirm it (HTTP %s)", app_id, status)
        return DataDeleted("unknown")


def delete_data(app_id, generation, *, by=""):
    """Delete the data ``app_id`` left behind, as listed with ``generation``; returns :class:`DataDeleted`.

    Refused, with no supervisor call, while a job runs for the app or its
    lease is held (``busy``), or once it is installed again (``installed``,
    checked under the lease and again inside its fence). Every attempt is
    audited (``app.data_delete``), with confirmed names only.
    """
    from . import jobs
    from .models import AuditEntry

    if not (isinstance(app_id, str) and APP_ID_RE.fullmatch(app_id)
            and isinstance(generation, str) and GENERATION_RE.fullmatch(generation)):
        raise ValueError("not an app id and generation")
    result = None
    try:
        if jobs.running(app_id):
            result = DataDeleted("busy")
        else:
            with leases.held(app_id, "data_delete"):
                if jobs.running(app_id) or AppInstall.objects.filter(app_id=app_id).exists():
                    result = DataDeleted("busy" if jobs.running(app_id) else "installed")
                else:
                    with leases.fence():
                        if AppInstall.objects.filter(app_id=app_id).exists():
                            result = DataDeleted("installed")
                        else:
                            result = _data_reply(app_id, generation)
    except (leases.Busy, leases.Lost):
        result = DataDeleted("busy")
    detail = {"by": str(by or "")[:150], "outcome": result.outcome}
    if result.outcome in ("deleted", "partial", "failed"):
        detail.update(deleted=result.deleted, kept=result.kept)
    AuditEntry.record(app_id, "app.data_delete", result.outcome not in _REFUSED, json.dumps(detail))
    return result


def rotate_token(app_id):
    """Give ``app_id`` a new token (the supervisor recreates its container)."""
    record = AppInstall.objects.get(app_id=app_id)
    record.generation += 1
    record.save()
    if record.is_container:
        _put(record)
    return record


def resync(record):
    """Send ``record`` to the supervisor again and take its upstream back."""
    if not record.is_container:
        return None
    view = _put(record)
    if view.get("upstream") and view["upstream"] != record.upstream:
        record.upstream = view["upstream"]
        record.save(update_fields=["upstream", "updated"])
    return view
