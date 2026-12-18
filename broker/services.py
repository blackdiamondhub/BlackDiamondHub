"""Installing, upgrading and removing container apps.

The catalog says what exists, bdh-supervisor runs it and :class:`AppInstall`
is the hub's record: the version, the token generation, the public port (whose
index is the supervisor's slot) and what the admin approved. An update that
asks for more than was approved (permissions, network, companions) raises
:class:`ReapprovalRequired` until it is approved.
"""
import hashlib
import json
import logging
import re
import threading
import time
import uuid

from django.conf import settings
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone
from packaging.version import InvalidVersion, Version

from . import catalog, contracts, grants, ha_policy, leases, names, oplog, remote, supervisor, tokens
from .errors import ServiceError
from .leases import Busy
from .models import AppInstall, is_reserved
from .tokens import token_for

log = logging.getLogger(__name__)

NETWORKS = ("none", "outbound", "lan")  # least to most privileged
INSTALL_TIMEOUT = 900.0
POLL = 2.0
UNKNOWN_BACKOFF = (0.5, 8.0)  # first and longest wait after a transient answer (wait_installed)
MANIFEST_TRIES = 30
TZ_RE = re.compile(r"^[A-Za-z0-9_+\-/]{1,64}$")
BRAND_KEYS = ("name", "subtitle")

# Tests replace this.
sleep = time.sleep


class InstallFailed(ServiceError):
    """The supervisor reported the install as failed (not merely slow)."""


class AutoUpdateOff(ServiceError):
    """An automatic pass listed an app whose auto-update was turned off before it acted."""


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
    """Permissions an earlier version asked for and the admin left off (not
    ones waiting for the admin's Home Assistant check, see :func:`apply_access`,
    unless the admin explicitly left them off: :func:`_ha_declined`)."""
    waiting = _ha_waiting(install) - _ha_declined(install)
    return {p for p in set(install.requested_permissions or ()) - set(install.granted_permissions or ())
            if p not in waiting}


def widened(install, entry):
    """What ``entry`` asks for beyond ``install``'s approval (empty when nothing).

    Permissions the admin already declined don't count: they stay off without
    asking again."""
    want = requested(entry)
    out = {}
    # Reads of contracts this hub doesn't know can't be granted, so there's nothing to approve.
    # A legacy (unlimited) ha.call string is never granted anew, so it isn't
    # asked for; limited ones under Home Assistant access the app holds wait
    # for the admin's check on Manage (plan §6.1), not for this update.
    held = _ha_held_domains(install)
    perms = sorted(p for p in set(want["permissions"]) - set(install.granted_permissions or ()) - declined(install)
                   if contracts.grantable(p) and not _is_legacy_call(p) and _ha_call_ok(p)
                   and not (_is_call(p) and _call_domain(p) in held))
    if perms:
        out["permissions"] = perms
    if _rank(want["network"]) > _rank(install.approved_network):
        out["network"] = want["network"]
    companions = sorted(set(want["companions"]) - set(install.approved_companions or ()))
    if companions:
        out["companions"] = companions
    return out


# --- what the hub tells the supervisor ---------------------------------------

def time_zone(strict=False):
    """The hub's location time zone. Without one: ``settings.TIME_ZONE`` (UTC),
    or with ``strict`` "" (unknown: the supervisor then never rebuilds the app
    in the nightly window, rather than running it at UTC 03:00)."""
    try:
        from bdh_sdk.location import location

        where = location()
        tz = where.timezone if where else ""
    except Exception:
        tz = ""
    if strict:
        return tz if tz and TZ_RE.match(tz) else ""
    tz = tz or getattr(settings, "TIME_ZONE", "UTC") or "UTC"
    return tz if TZ_RE.match(tz) else "UTC"


def hub_brand():
    brand = getattr(settings, "HUB_BRAND", None) or {}
    return {k: brand[k] for k in BRAND_KEYS if isinstance(brand.get(k), str)}


def _local_ids():
    return {spec.id for spec in getattr(settings, "HUB_PLUGINS", ())}


def _put(install, opt_in=False, expect_image=None, op=None):
    """Send ``install`` to the supervisor as a new install attempt: a finish or a
    manifest fetch still running for an earlier attempt then writes nothing.

    The install screen's "show to guests" (``opt_in``) is written in the same
    update as the new attempt, bound to it (R-5); any new attempt drops an
    earlier attempt's opt-in. ``expect_image``: the build the install's token
    was minted for (the supervisor installs exactly it, or refuses)."""
    install.install_attempt = uuid.uuid4()
    install.guest_opt_in = bool(opt_in)
    install.guest_opt_in_attempt = install.install_attempt if opt_in else None
    AppInstall.objects.filter(pk=install.pk).update(
        install_attempt=install.install_attempt, guest_opt_in=install.guest_opt_in,
        guest_opt_in_attempt=install.guest_opt_in_attempt)
    return _send(install, supervisor.INSTALL, expect_image=expect_image, op=op)


def hub_builds(install):
    """Whether the hub drives ``install``'s builds (hub M2): an appliance connector, whose token is paired
    with one build, so every build change is the hub's (minted first, then asked for by digest) and the
    supervisor never swaps its build by itself. Every connector, bound or not yet: a binding made between
    a nightly swap's check and the swap must not find a build the hub never minted for."""
    from .remote import is_connector

    return (is_connector(install.manifest)
            or grants.APPLIANCES_REPORT in (install.requested_permissions or ()))


def rollback_paired(install, view):
    """Whether a rollback of ``install`` changes a hub-paired build at EITHER end (hub M2), so it goes only
    with an operation id to a supervisor that keeps outcomes (``supervisor._with_op``): the build that
    runs (:func:`hub_builds`), or the one it restores (``view``'s ``previous_image``), classified only by
    the catalog entry of that exact digest (``catalog.by_image``): one that asks ``appliances.report`` is
    a connector. Never by its version: another build of the same version says nothing about this one. A
    build no entry lists by digest counts as hub-paired (fail closed). An update's or a
    rebuild's both ends are in :func:`hub_builds` already (the row asks for the target's permissions
    before its request; a rebuild keeps the version)."""
    if hub_builds(install):
        return True
    prev = (view or {}).get("previous_image") or ""
    try:
        entry = catalog.by_image(install.app_id, prev) if prev else None
    except catalog.CatalogError:
        entry = None
    if entry is None:
        return True
    return grants.APPLIANCES_REPORT in requested(entry)["permissions"]


def _catalog_moved(app_id, exc):
    """The supervisor refused a build because its catalog names another one than the hub checked
    (``image_mismatch``; ``digest_changed`` from one before hub M2): read the catalog again, so the next
    attempt asks for (and mints for) the build listed now. Nothing was installed or started."""
    if getattr(exc, "kind", "") not in ("image_mismatch", "digest_changed"):
        return
    try:
        catalog.refresh(force=True)
    except Exception as err:  # noqa: BLE001 - the next page load tries again
        log.info("%s: catalog not refreshed after %s: %s", app_id, exc.kind, err)


def _send(install, mode, caps=None, expect_image=None, rebase=True, op=None):
    """``install``'s settings (``mode``) to the supervisor. A connector's write always names the build its
    token was minted for (hub M2: ``tokens.image_of`` of its generation, unless the caller names it), so
    the supervisor applies a token only with the build it is for. A connector's token write the supervisor
    refuses (``image_mismatch``: that build isn't the installed or staged one, as after an interrupted
    update or rollback) re-bases the token on the build that runs (:func:`_rebase_token`) and is sent
    once more; a refused or unconfirmed pairing is recorded for the admin (``apps.pairing``)."""
    driven = hub_builds(install)
    if driven and not expect_image:
        expect_image = tokens.image_of(install.app_id, install.generation)
    try:
        return supervisor.put_app(
            install.app_id, version=install.version, token=token_for(install), slot=install.slot,
            network=install.approved_network or "none", allow_lan=install.allow_lan,
            time_zone=time_zone(strict=True), legacy_time_zone=time_zone(), hub_brand=hub_brand(),
            mode=mode, auto_update=install.auto_update, caps=caps, expect_image=expect_image or None,
            generation=install.generation, hub_builds=driven, op=op or supervisor.new_op())
    except supervisor.Unpaired as exc:
        _note_pairing(install, str(exc))
        raise
    except supervisor.Conflict as exc:
        if not (driven and rebase and mode == supervisor.SETTINGS and exc.kind == "image_mismatch"):
            raise
        if not _rebase_token(install):
            _note_pairing(install, f"its token is for a build that isn't running; held: {exc}")
            raise
        return _send(install, mode, caps, rebase=False)


def _note_pairing(install, detail):
    """Admin-visible (Settings → Apps, the audit log): a connector write the hub didn't send or the
    supervisor refused because the build and its token couldn't be paired. Once per distinct reason."""
    from .models import AuditEntry

    detail = str(detail)[:300]
    last = (AuditEntry.objects.filter(app_id=install.app_id, op="apps.pairing").order_by("-pk")
            .values_list("detail", flat=True).first())
    if last != detail:
        AuditEntry.record(install.app_id, "apps.pairing", False, detail)
    log.warning("%s: %s", install.app_id, detail)


def _rebase_token(install):
    """A connector's token names a build the supervisor won't run (its write was refused
    ``image_mismatch``: a crash or a lost reply left A running with B's generation pending, B never went
    live). Discard that generation and pair the token with what runs (``remote.running_image``): back to
    the generation minted for it when that is the one the pending change replaces (nothing minted), else
    one minted for it now, through ``settings_pending``. The row's version follows what runs, in the same
    transaction (a crash after the row took a new version but before its PUT left it ahead), so the build
    is admitted again (``bindings.admitted_now``). False (nothing re-paired: held) when what runs can't be
    told, when an image-changing operation of the app can't be settled yet (``oplog.settle``: a request
    still on its way could land after the re-pair), or when the token is already for what runs."""
    from . import oplog
    from .models import AuditEntry

    # Every operation that could still change the build is settled first: refused, applied, or marked
    # dead so it is refused if it arrives. Then what runs is what will keep running.
    if not oplog.settle(install.app_id):
        return False
    # Whatever version the hub's row says: a crash after the row took a new version but before its PUT
    # leaves the row ahead of what runs, and the token and the row must be paired with what runs.
    live, live_version = remote.running_build(install)
    if not live:
        return False
    with leases.fence():
        row = _lock_identity(install.pk)
        _version_follows(row, live_version)
        repaired = not _same_build(tokens.image_of(row.app_id, row.generation), live)
        if repaired:
            held = row.previous_generation if row.settings_pending else None
            if held and _same_build(tokens.image_of(row.app_id, held), live):
                tokens.switch_generation(row, held, pending=False)  # the token it runs: nothing to confirm
            else:
                tokens.switch_generation(row, tokens.next_generation(row.app_id, row.generation, image=live))
    install.version = row.version
    if not repaired:
        return False
    tokens.copy_generation(install, row)
    AuditEntry.record(install.app_id, "apps.token", True, f"token re-paired with the running build {live[-19:]}")
    return True


def _version_follows(row, live_version):
    """THE live-version reconcile (hub M2), on ``row`` locked by the caller (``_lock_identity``, in its
    transaction): the row's version becomes the one the supervisor runs, so the build is verified and
    admitted again (``remote.fetch_manifest``, ``bindings.admitted_now`` read the row's version), and what
    it asks for becomes that version's (granted permissions narrowed to it). Audited. True when it
    changed."""
    from .models import AppInstall, AuditEntry

    was = row.version
    if not live_version or was == live_version:
        return False
    try:
        asked = requested(catalog.find(row.app_id, live_version))["permissions"]
    except catalog.CatalogError:
        asked = list(row.requested_permissions or ())
    now = timezone.now()
    # Home Assistant access as the version that runs asks for it (its scoped lists; unlimited grants
    # kept only as held, see apply_access), worked out on what the row held before.
    row.requested_permissions = asked
    holdings = _ha_holdings(row)
    row.granted_permissions = list(_grantable(p for p in row.granted_permissions or () if p in asked))
    apply_access(row, holdings)
    granted = row.granted_permissions
    AppInstall.objects.filter(pk=row.pk).update(version=live_version, version_changed=now,
                                                requested_permissions=asked, granted_permissions=granted,
                                                ha_held=row.ha_held, updated=now)
    row.version, row.version_changed = live_version, now
    AuditEntry.record(row.app_id, "apps.version", True, f"version {was} → {live_version}: the version that runs")
    log.info("%s: the hub's record follows the live version %s (was %s)", row.app_id, live_version, was)
    return True


def _installed_version(view):
    """The version ``view`` (the supervisor's) says is installed, or None while that isn't settled (an
    install or update still under way, nothing installed yet, no view)."""
    if not isinstance(view, dict) or view.get("upgrade_stage"):
        return None
    return view.get("installed_version") or None


def close_applied(app_id, ops=(), view=None, record=None):
    """THE close of applied image-changing operations (hub M2): ``ops`` (journal operations of ``app_id``
    the supervisor applied) come off the hub's journal (``broker.oplog``) only in the transaction that
    puts the app's row on the version installed (:func:`_version_follows`), read from ``view`` (the
    supervisor's answer after the change) or asked now. So no applied operation is ever off the journal
    while the row may still name the build it replaced: a restart before the follow finds it there.

    Raises :class:`OutcomeUnknown` (``ops`` stay) when the supervisor can't be asked. Returns None (``ops``
    stay; the follow after the install, or a later ``oplog.settle``, closes them) while the change is
    still being installed; else the view. ``record`` (the caller's copy) takes the row's new version."""
    from .models import PendingOp

    ops = [o for o in ops or () if o]
    if view is None:
        try:
            view = supervisor.get_app(app_id)
        except supervisor.SupervisorError as exc:
            raise OutcomeUnknown(f"{app_id}: an applied operation can't be followed yet; what is installed "
                                 f"can't be told: {exc}") from exc
    install = record if record is not None and record.pk else AppInstall.objects.filter(app_id=app_id).first()
    live_version = _installed_version(view)
    if install is None:  # uninstalled since: nothing to follow
        PendingOp.objects.filter(app_id=app_id, op__in=ops).delete()
        return view
    if not live_version:
        return None
    try:
        with leases.fence():
            row = _lock_identity(install.pk)
            _version_follows(row, live_version)
            if ops:
                PendingOp.objects.filter(app_id=app_id, op__in=ops).delete()
    except AppInstall.DoesNotExist:
        PendingOp.objects.filter(app_id=app_id, op__in=ops).delete()
        return view
    if record is not None:
        for name in ("version", "version_changed", "requested_permissions", "granted_permissions", "ha_held"):
            setattr(record, name, getattr(row, name))
    return view


def put_settings(install):
    """Send ``install``'s runtime settings (token, slot, network, time zone,
    auto-update) without making it an install: the version, the rollback pin
    and the hub's install attempt all stay. None when the supervisor can't be
    asked what it supports (the caller tries again later); an old one gets
    today's body, which is all it understands."""
    caps = supervisor.capabilities()
    if caps == supervisor.UNKNOWN:
        caps = supervisor.capabilities(fresh=True)
        if caps == supervisor.UNKNOWN:
            log.info("%s: settings not synced; the supervisor can't be reached", install.app_id)
            return None
    # A pending token stays pending: the supervisor has it, but the app may
    # still run the previous one until it's seen using the new one (#505).
    return _send(install, supervisor.SETTINGS, caps)


def _wait_transient(exc):
    """Whether ``exc`` (from asking the supervisor about an install) says nothing about the install, so
    the wait asks again: its 503 ``app_state_unknown``, or a supervisor that can't be reached right now
    (restarting: not sent, connection refused, no reply). A request the hub itself refused to send
    (:class:`supervisor.Unsupported`, e.g. ``Unpaired``) is never transient."""
    if isinstance(exc, supervisor.Unsupported):
        return False
    return supervisor.state_unknown(exc) or isinstance(exc, supervisor.SupervisorUnavailable)


def wait_installed(app_id, timeout=INSTALL_TIMEOUT, target=None):
    """Poll the supervisor until ``app_id`` is installed; returns its view.

    With ``target`` (an admitted new build), only that image counts: the app
    installed on another one (the build failed, or was replaced) raises
    :class:`InstallFailed`.

    A supervisor that can't tell the app's state right now (503 ``app_state_unknown``, e.g. its Docker
    inspections are backed up) or can't be reached (restarting: not sent, no reply) is asked again with
    backoff until the deadline (:func:`_wait_transient`): only a definitive answer (failed, another
    build) or the deadline ends the wait. Any other error is raised at once.

    The deadline bounds the whole wait: no request starts after it, each request's timeout and each
    sleep are cut to the time left, and an answer that arrives after it is not taken (not even
    "installed")."""
    deadline = time.monotonic() + timeout
    backoff = UNKNOWN_BACKOFF[0]
    last = None  # the last thing the supervisor said: a view, or a transient error

    def expired():
        if isinstance(last, supervisor.SupervisorError):
            return ServiceError(f"{app_id}: the supervisor couldn't say how the install went "
                                f"within {int(timeout)}s: {last}")
        if last is not None:
            return ServiceError(f"{app_id} is still {last.get('status')} after {int(timeout)}s")
        return ServiceError(f"{app_id}: no answer from the supervisor within {int(timeout)}s")

    while True:
        left = deadline - time.monotonic()
        if left <= 0:
            raise expired()
        try:
            view = supervisor.get_app(app_id, timeout=supervisor.within(left))
        except supervisor.SupervisorError as exc:
            if not _wait_transient(exc):
                raise
            last = exc
            left = deadline - time.monotonic()
            if left <= 0:
                raise expired() from exc
            log.info("%s: install state unknown for now (%s); asking again in %.1fs", app_id, exc,
                     min(backoff, left))
            leases.beat()
            sleep(min(backoff, left))
            backoff = min(backoff * 2, UNKNOWN_BACKOFF[1])
            continue
        if time.monotonic() > deadline:
            # Too late to count, whatever it says: the caller's budget is spent.
            raise ServiceError(f"{app_id}: the supervisor's answer ({view.get('status')}) came after "
                               f"the {int(timeout)}s deadline")
        last = view
        backoff = UNKNOWN_BACKOFF[0]
        if view.get("status") == "installed":
            if target is None or view.get("image") == target:
                return view
            if not view.get("rebuild_target") or view["rebuild_target"].get("image") != target:
                raise _build_failed(app_id, view, target)
        if view.get("status") == "failed":
            if target is not None:
                raise _build_failed(app_id, view, target)
            raise InstallFailed(f"{app_id} install failed: {view.get('error') or 'unknown error'}")
        left = deadline - time.monotonic()
        if left <= 0:
            raise expired()
        leases.beat()
        sleep(min(POLL, left))


def _build_failed(app_id, view, target):
    failed = view.get("rebuild_failed") or {}
    exc = InstallFailed(f"{app_id}: the new build wasn't installed: "
                        f"{failed.get('error') or view.get('error') or 'it runs another build'}")
    exc.kind = failed.get("kind") if failed.get("image") == target else ""
    return exc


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
                # Committed: now the image it was verified against can be admitted (never inside the
                # fence's transaction: admission takes rules._lock, which comes before any row lock).
                _admit(install)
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


def _admit(install):
    """Admit the image ``install``'s manifest was just verified against (appliances.bindings). Never
    fails the operation: until it is admitted the app's appliances aren't read, and the worker retries."""
    from appliances import bindings

    try:
        bindings.admit_running(install)
    except Exception:  # noqa: BLE001
        log.exception("%s: admitting its running image failed; the hub tries again", install.app_id)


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
    """``permissions`` minus reads of contracts this hub doesn't know, appliance grants of a type it
    doesn't know, and strings outside the permission grammar (``ha.ws`` and the like): never granted."""
    from bdh_sdk.plugins import valid_permission

    from appliances.control import access

    return [p for p in permissions if valid_permission(p) and contracts.grantable(p) and access.grantable(p)]


def _by_default(asked, have=()):
    """What approving without choosing grants: personal reads stay off unless
    already granted (design §5.4); the admin turns them on by hand. Appliance
    control starts off too (M3, UX): only an admin's switch turns it on."""
    return [p for p in asked if (not contracts.personal(p) and not _is_control(p)) or p in have]


def _is_control(perm):
    return isinstance(perm, str) and perm.startswith("appliances.control:")


def bump_grants(pk, before, after):
    """In the transaction that changes install ``pk``'s granted permissions from ``before`` to ``after``
    (S15.1, plan §9): when its ``appliances.control:`` grants change, lock the install row, then the
    appliances either set covers (pk order), and bump their epochs, so a command accepted under the old
    grants is refused ``authority_changed`` at its final check. Nothing for any other change."""
    from appliances.control import access, epoch
    from appliances.models import Appliance

    stored = (AppInstall.objects.select_for_update().filter(pk=pk)
              .values_list("granted_permissions", flat=True).first())
    if before is None:
        before = stored  # what it holds until the caller's save
    old = sorted(p for p in before or () if _is_control(p))
    new = sorted(p for p in after or () if _is_control(p))
    if old == new:
        return
    pks = access.cover(old) | access.cover(new)
    locked = list(Appliance.objects.select_for_update(of=("self",)).filter(pk__in=pks).order_by("pk")
                  .values_list("pk", flat=True))
    epoch.bump(*locked)


def install(app_id, version=None, *, network=None, allow_lan=None, approve=False, permissions=None,
            wait=True, timeout=INSTALL_TIMEOUT, show_to_guests=False, scene_seen=None, by="",
            auto_update=None):
    """Install ``app_id`` from the catalog, or update it when it is installed.

    ``auto_update`` False installs it with auto-update off from its first row (the e2e fixtures:
    a nightly pass must never see one on); None keeps the default (on) or what it has.

    A fresh install approves what the version asks for, narrowed by
    ``network`` and ``permissions`` (``allow_lan`` None means off). An
    installed app goes through :func:`update_to`, so its LAN access and grants
    are kept unless asked otherwise.

    ``show_to_guests`` (a fresh install only) puts the app on Settings -> What
    guests see once this install's manifest is verified and says it has
    something for guests (``hub.guest_access.on_manifest``).

    ``scene_seen`` (the install screen: ``{(instance, scene): hash}``): the
    scenes the admin allowed there are approved with the reach they were
    shown; one that changed since, or wasn't shown, stays awaiting approval
    on Manage (it can't run until Save there).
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
    off = auto_update is False
    if existing is not None:
        return update_to(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                         permissions=permissions, wait=wait, timeout=timeout, disable_autoupdate=off)
    _refuse_unlimited(app_id, _entry(app_id, version))
    with leases.held(app_id, "install") as lease:
        if AppInstall.objects.filter(app_id=app_id).exists():  # installed while we waited
            return update_to(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                             permissions=permissions, wait=wait, timeout=timeout, disable_autoupdate=off)
        record = _install_new(app_id, version, network, allow_lan, permissions, show_to_guests,
                              scene_seen=scene_seen, by=by, auto_update=not off)
        if wait:
            _finish(record, timeout)
        else:
            lease.hand_off()
            record.lease_token = lease.token
        return record


def _install_new(app_id, version, network, allow_lan, permissions, show_to_guests=False, *, scene_seen=None,
                 by="", auto_update=True):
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
            network=want["network"], lifecycle=entry.get("lifecycle") or "", auto_update=bool(auto_update),
            memory_mb=entry.get("memory_mb") if isinstance(entry.get("memory_mb"), int) else None,
            # Staged, not admitted: the image is admitted once a manifest is verified against it
            # running (appliances.bindings.admit_running).
            pending_publisher=catalog.publisher_of(entry) or "", pending_image=entry.get("image") or "")
        # A fresh install of a version that still asks for unlimited access
        # gets it only while the hub accepts such versions (today's install,
        # shadowed in log mode); refused outright after that (_refuse_unlimited).
        apply_access(record, holdings=record.granted_permissions if ha_policy.legacy_accept() else ())
        record.full_clean(exclude=["port"])
        record.save()
        _note_ha_declines(record, permissions)
    if scene_seen is not None:
        _approve_install_scenes(record, scene_seen, by)
    # The delete runs outside the failed block: inside it, the raise would roll it back.
    op = oplog.begin(app_id, "install", record.pending_image, record.generation)
    try:
        with leases.fence():
            # Its first generation was minted for pending_image (AppInstall.save): the supervisor
            # installs exactly that build, or refuses before it creates anything.
            _put(record, opt_in=show_to_guests, expect_image=record.pending_image, op=op)
    except supervisor.SupervisorError as exc:
        if _definitely_not_taken(exc):
            _off_journal(op, exc)
        _catalog_moved(app_id, exc)
        with leases.fence():
            record.delete()
        raise
    # Applied, not followed yet: it stays on the journal until the install is followed (``_finish``).
    return record


def _approve_install_scenes(record, seen, by):
    """The install screen's scenes: approved with the reach shown, if it is
    still that; otherwise left for Manage (never a reason to fail the install)."""
    try:
        ha_policy.store_exact_scenes(record, record.granted_permissions or (), by=by, seen=seen,
                                     skip_changed=True)
    except Exception:
        log.exception("%s: couldn't store the scenes approved on the install screen", record.app_id)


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
    # The install's applied operation comes off the journal only with the row on what is installed
    # (close_applied); one that can't be settled now stays for the next settle.
    try:
        oplog.settle(record.app_id, view=view)
    except Exception:  # noqa: BLE001 - never fails the install: it stays on the journal
        log.exception("%s: its operations weren't settled after the install", record.app_id)
    # The supervisor's own view (where the app is, its network and lifecycle):
    # not from the app, so it doesn't wait for the manifest's verification.
    if not _apply_view(record, view, attempt):
        return SUPERSEDED, None
    settle_ha_access(record, view)
    _bind_installed_build(record, view)
    seed_ha_picks(record)
    record.guest_result = None
    state = _load_manifest(record, attempt=attempt)
    if state == VERIFIED:
        _reconnect(record)
    return state, getattr(record, "guest_result", None)


def _reconnect(record):
    """A reinstall of the same app from the same verified publisher reads its appliances again.
    Never fails the install: the worker's housekeeping retries."""
    from appliances import bindings

    try:
        fresh = AppInstall.objects.filter(pk=record.pk).first()
        if fresh is not None:
            bindings.reconnect_after_install(fresh)
    except Exception:  # noqa: BLE001
        log.exception("%s: reconnecting its appliances failed; the hub tries again", record.app_id)


def update_to(app_id, version=None, *, approve=False, network=None, allow_lan=None, permissions=None,
              disable_autoupdate=False, wait=True, timeout=INSTALL_TIMEOUT, only_auto=False):
    """Upgrade, downgrade or reinstall installed container app ``app_id``.

    The one update path for Settings, "Update all", the nightly auto-update
    and ``app_install``. What the admin approved stays as it is: LAN access
    (``allow_lan`` None keeps it) and granted permissions only change when a
    version asks for more and ``approve`` is given; approving a new ``lan``
    network is the admin's LAN grant.

    ``only_auto`` (an automatic pass): the app's auto-update is read again under the lease, and
    :class:`AutoUpdateOff` is raised with nothing sent when it was turned off after the pass
    listed the app.

    Holds the app's lease (:mod:`broker.leases`); raises :class:`Busy` while
    another install, update or uninstall of it runs.
    """
    with leases.held(app_id, "update") as lease:
        record = update_to_locked(app_id, version, approve=approve, network=network, allow_lan=allow_lan,
                                  permissions=permissions, disable_autoupdate=disable_autoupdate,
                                  wait=wait, timeout=timeout, only_auto=only_auto)
        if not wait:
            lease.hand_off()
            record.lease_token = lease.token
        return record


def update_to_locked(app_id, version=None, *, approve=False, network=None, allow_lan=None, permissions=None,
                     disable_autoupdate=False, wait=True, timeout=INSTALL_TIMEOUT, only_auto=False):
    record = AppInstall.objects.get(app_id=app_id)
    if not record.is_container:
        raise ServiceError(f"{app_id} isn't a container app")
    if only_auto and not record.auto_update:
        raise AutoUpdateOff(f"{app_id}: auto-update is off")
    entry = _entry(app_id, version)
    _refuse_unlimited(app_id, entry, record)
    extra = widened(record, entry)
    if extra and not approve:
        raise ReapprovalRequired(app_id, entry["version"], extra)
    if allow_lan is None and extra.get("network") == "lan":
        allow_lan = True
    if disable_autoupdate:
        record.auto_update = False
    return upgrade(record, entry, network=network, allow_lan=allow_lan, approve=bool(extra),
                   permissions=permissions, wait=wait, timeout=timeout, own_auto_update=disable_autoupdate)


def upgrade(record, entry, *, network=None, allow_lan=None, approve=False, permissions=None,
            wait=True, timeout=INSTALL_TIMEOUT, own_auto_update=False):
    """``own_auto_update``: this update also sets ``record.auto_update`` (the
    nightly pass turning it off); otherwise the stored setting is sent as it
    is now and never written back (#505: a toggle meanwhile must win)."""
    extra = widened(record, entry)
    if extra and not approve:
        raise ReapprovalRequired(record.app_id, entry["version"], extra)
    want = requested(entry)
    before = {f: getattr(record, f) for f in _UPGRADE_FIELDS}
    holdings = _ha_holdings(record)
    old_access = ha_policy.current_grants(record)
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
    apply_access(record, holdings)
    fence = ha_policy.current_grants(record) != old_access
    # The old manifest stays until the new version's is fetched: clearing it
    # took the app's pages down (404) for the whole update.
    # Provenance first, committed: a new publisher ends its appliances' connector before the new
    # image is asked for, so no old binding vouches for it.
    from appliances import bindings

    bindings.stage_image(record, entry)
    # The build this attempt runs: a new version's catalog build, or for the same version the build that
    # runs now (an install never pulls a new build of the version it runs: the supervisor checks it is the
    # running one). The attempt's one token generation is minted for it, recorded before the request.
    build = (entry.get("image") or "") if changed else (tokens.build_of(record) or entry.get("image") or "")
    # An update that changes Home Assistant access fences it on that one generation (no mint of its own),
    # written in the same write: the old token keeps the old access, the new one none until promoted.
    minted = _mint_for_build(record, build, ha_swap=_ha_swap(record, old_access, before, entry) if fence else None)
    # What a definite non-application puts back with the generation, in the same write.
    ha_back = {f: before[f] for f in tokens.WITH_GENERATION} if fence else None
    op = oplog.begin(record.app_id, "update", build, record.generation)
    try:
        with leases.fence():
            # Only the fields an update owns: a stale copy mustn't write back
            # the manifest (or anything else another process changed).
            fields = [*_UPGRADE_FIELDS, "updated"]
            if own_auto_update:
                fields.append("auto_update")
            else:
                stored = AppInstall.objects.filter(pk=record.pk).values_list("auto_update", flat=True).first()
                if stored is not None:
                    record.auto_update = stored
            bump_grants(record.pk, None, record.granted_permissions)
            record.save(update_fields=fields)
            _note_ha_declines(record, permissions)
            _put(record, expect_image=build, op=op)
            if fence:
                _bind_attempt(record)
    except supervisor.SupervisorError as exc:
        source = _source_stays(exc, op, record.app_id)
        if fence and not source:
            # It may have gone through with the new token: both tokens stay
            # accepted for the app's other calls (settings_pending), but Home
            # Assistant access stays fenced: the old token keeps the old
            # access, the new one has none until the supervisor (or the app
            # using it) shows which container runs (settle_ha_access).
            _bind_attempt(record)
        if source:
            _undo_mint(record, minted, also=ha_back)
        _catalog_moved(record.app_id, exc)
        if source:
            _restore(record, before, reput=False)
        raise
    # Applied, not followed yet: off the journal once the update is followed (``_finish``).
    if wait:
        try:
            _finish(record, timeout)
        except InstallFailed as exc:
            # The supervisor kept (and restarts) the old version; say so, or
            # the app would look current and never be offered the update again.
            if _source_stays(exc, op, record.app_id):
                _back_on_old_build(record, minted, also=ha_back)
                _restore(record, before, reput=True)
            raise
    return record


def _source_stays(exc, op, app_id):
    """THE decision whether a failed update puts its source back (:func:`_restore`, the only caller is
    :func:`upgrade`): only on a definite non-application of the new version. A request that raised:
    :func:`_not_taken` (never sent, a definite refusal, or the supervisor's record of ``op`` says
    ``refused`` or ``dead``). The wait after an applied request: :class:`InstallFailed`, the supervisor's
    own state (``failed``: it kept the old version and runs it). ``applied`` (``close_applied`` already
    put the row on what is installed) or an unknown outcome restores nothing: the row stays as it is and
    the operation stays on the journal, whose settle puts the row on what runs."""
    if isinstance(exc, InstallFailed):
        return True
    return _not_taken(exc, op, app_id)


def _not_taken(exc, op, app_id):
    """Whether request ``op`` (which raised ``exc``) certainly changed nothing, so what it staged may be
    undone: :func:`_definitely_not_taken`, or, for an ambiguous answer, the supervisor's own record of the
    operation says ``refused``, or ``dead`` (never seen, and marked so it never takes effect if it arrives
    late). ``applied``, ``unknown`` or no record (an older supervisor) is never "not taken"."""
    if _definitely_not_taken(exc):
        _off_journal(op, exc)
        return True
    return _settled(op, app_id) in ("refused", "dead")


def _off_journal(op, exc):
    """Request ``op`` was certainly not sent (``exc``): off the hub's journal, unless the hub held it back
    because the supervisor keeps no operation outcomes (:class:`supervisor.OpHeld`, a hub-paired app's
    image change): that one stays on the journal, holding every re-pair of the app, until a supervisor that
    keeps outcomes settles it (``oplog.settle``: marked dead) or the hub discards it."""
    if not isinstance(exc, supervisor.OpHeld):
        oplog.finish(op)


def _settled(op, app_id):
    """The supervisor's record of operation ``op`` (:func:`supervisor.settle_op`). ``refused`` or ``dead``
    takes it off the hub's journal (``broker.oplog``); ``applied`` only with the row on what is installed
    (:func:`close_applied`), and when that can't be read it stays and counts as ``unknown``; anything else
    leaves it there to be settled before the app's token is re-paired."""
    outcome = supervisor.settle_op(op, app_id)
    if outcome == "applied":
        try:
            close_applied(app_id, [op])
        except OutcomeUnknown as exc:
            log.warning("%s", exc)
            return "unknown"
    elif outcome in oplog.FINAL:
        oplog.finish(op)
    return outcome


def _definitely_not_taken(exc):
    """Whether a supervisor request that raised ``exc`` certainly changed nothing: never sent, or a
    definite refusal (:func:`_definite_refusal`). A lost reply, a generic 5xx, a 401/403 or a malformed
    answer may have been taken: never "not taken" (the pairing it minted stays pending until what runs is
    known; a token write for a build that doesn't run is refused and re-paired, :func:`_rebase_token`)."""
    return isinstance(exc, supervisor.NotSent) or _definite_refusal(exc)


# What upgrade() changes on the record, put back when the new version fails.
# The token generation is not one of them: it changes only through tokens.switch_generation
# (_mint_for_build, put back by _undo_mint / _back_on_old_build), with HA's fields in the same write.
_UPGRADE_FIELDS = ("version", "version_changed", "requested_permissions", "granted_permissions",
                   "approved_companions", "approved_network", "allow_lan", "ha_held",
                   "pending_access", "ha_generation")


def _restore(record, before, *, reput):
    log.warning("%s: upgrade to %s failed; staying on %s", record.app_id, record.version, before["version"])
    for name, value in before.items():
        setattr(record, name, value)
    op = oplog.begin(record.app_id, "restore", "", record.generation) if reput else None
    reply, applied = None, False
    with leases.fence():
        bump_grants(record.pk, None, record.granted_permissions)
        record.save(update_fields=[*before, "updated"])
        if reput:
            # Point the supervisor back at the version that is still installed,
            # which clears its failed state without pulling anything.
            try:
                reply, applied = _put(record, op=op), True
            except supervisor.SupervisorError as exc:
                if _definitely_not_taken(exc):
                    _off_journal(op, exc)
                log.warning("%s: couldn't point the supervisor back at %s: %s",
                            record.app_id, record.version, exc)
    if applied:
        try:  # off the journal only with the row on what is installed (close_applied)
            close_applied(record.app_id, [op], view=reply if isinstance(reply, dict) else None)
        except OutcomeUnknown as exc:
            log.warning("%s", exc)
    remote.installs_changed()


def deployed_build(record, view):
    """The image ``record``'s container runs per the supervisor's inspection
    in ``view`` (running, on the record's version), or "" when that can't be
    told: a supervisor too old to inspect, a stopped container, no view."""
    if not isinstance(view, dict) or "container_image" not in view or view.get("running") is not True:
        return ""
    if view.get("status") != "installed" or (view.get("installed_version") or "") != (record.version or ""):
        return ""
    return view.get("container_image") or ""


def dropped_token(record, deployed):
    """What names the hub's current drop of ``record``'s Home Assistant
    access (``ha_dropped``) and the build it would be turned back on for (the
    version, the bound build, its token generation and ``deployed``, the
    image the container runs: :func:`deployed_build`) on a form that offers
    to. A form loaded before the app changed again, the supervisor's own
    same-version rebuild included, never matches (#584). "" when nothing was
    dropped or the running build can't be told."""
    info = record.ha_dropped if isinstance(record.ha_dropped, dict) else None
    if not info or not info.get("at") or not deployed:
        return ""
    named = "|".join((str(info["at"]), record.version or "", record.ha_image or "", str(record.generation),
                      deployed))
    return hashlib.sha256(named.encode()).hexdigest()[:40]


def restore_token(record):
    """:func:`dropped_token` for a form loaded now (the supervisor asked now)."""
    if not (isinstance(record.ha_dropped, dict) and record.ha_dropped.get("at")):
        return ""
    return dropped_token(record, deployed_build(record, _view_now(record.app_id)))


def set_permissions(app_id, permissions, *, keep_scoped_ha=False, restore=""):
    """Grant ``app_id`` exactly ``permissions`` (only ones it asks for).

    ``keep_scoped_ha``: the caller's list leaves out the limited ``ha.call``
    strings (Manage's Permissions form: they're on the Home Assistant card,
    saved by :func:`save_ha_access`), so the ones granted now stay granted
    and nothing is recorded as declined.

    ``restore``: the :func:`dropped_token` of the drop the form was loaded
    after (:func:`restore_token`). Only with the current one, checked here
    under the app's lease against the build the container runs now,
    does a checked unlimited string the hub turned off come back (the admin
    turned that switch on, on a form that showed it off): a form from before
    the drop, another form's save, one from before a later drop, or one
    loaded before the app moved to another version or build never restores
    anything (#584)."""
    from . import shares

    with leases.held(app_id, "access"):
        # The build that runs, asked now under the lease: a restore is for the
        # build the form was loaded on, never a replacement (#584).
        view = _view_now(app_id) if restore else None
        return _set_permissions(app_id, permissions, keep_scoped_ha, restore, view, shares)


def _set_permissions(app_id, permissions, keep_scoped_ha, restore, view, shares):
    with transaction.atomic():
        record = AppInstall.objects.select_for_update().get(app_id=app_id)
        _refuse_mid_swap(record)
        before = contracts.readable(record)
        holdings = _ha_holdings(record)
        if keep_scoped_ha:
            permissions = [p for p in _strings(permissions) if not (_is_call(p) and not _is_legacy_call(p))]
            permissions += [p for p in record.granted_permissions or () if _is_call(p) and not _is_legacy_call(p)]
        record.granted_permissions = _grantable(_narrow(record.requested_permissions or [], permissions))
        if ha_policy.accepts_legacy() and restore \
                and restore == dropped_token(record, deployed_build(record, view)):
            # The admin turns back on unlimited access the hub itself turned
            # off (reconcile_running), while this hub still accepts it. Only
            # those strings: one the admin turned off stays off, and
            # apply_access never grants one anew on any other path.
            dropped = set((record.ha_dropped or {}).get("strings") or ())
            holdings = sorted(set(holdings) | {p for p in record.granted_permissions
                                               if _is_legacy_call(p) and p in dropped})
        apply_access(record, holdings)
        bump_grants(record.pk, None, record.granted_permissions)
        fields = ["granted_permissions", "ha_held", "updated"]
        if record.ha_dropped and ha_policy.current_grants(record):
            record.ha_dropped = None
            fields.append("ha_dropped")
        record.save(update_fields=fields)
        if not keep_scoped_ha:
            _note_ha_declines(record, permissions)
        transaction.on_commit(lambda: _reads_changed(shares, app_id, before))
    remote.installs_changed()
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
    try:
        state, guest = _finish(record, timeout, attempt)
    except InstallFailed:
        _settle_quietly(record)
        raise
    jobs.set_info(app_id, result=state)
    if state == PENDING:
        log.info("%s: installed; its manifest isn't verified yet (guests can't use it until it is)", app_id)
    if guest == "nothing":
        jobs.note(app_id, NOTHING_FOR_GUESTS.format(name=names.install_name(record)))
    return record


def update_available(record, data=None, version=None):
    """The newest compatible catalog version newer than ``record``'s (or than
    ``version``: the live one, which differs after a rollback), or None."""
    if not record.is_container:
        return None
    api = catalog.hub_api()
    usable = [v for v in catalog.versions(record.app_id, data) if v.get("hub_api") == api
              and catalog.compatible(v)[0] and not _unlimited_refused(v)]
    if not usable:
        return None
    newest = usable[0]
    return newest if _newer(newest["version"], version or record.version or "") else None


def _newer(a, b):
    """Whether version ``a`` is newer than ``b`` (PEP 440, so 2.3.0b2 > 2.3.0b1 > 2.2.0)."""
    try:
        return Version(a) > Version(b)
    except InvalidVersion:
        return a != b


def pending_updates(data=None, *, only_auto=False, views=None, builds=True, only=None, hub_driven=False):
    """``[(record, entry, kind)]`` for installed container apps with an update.

    ``kind`` is ``new_version`` (a newer usable version) or, given the
    supervisor's ``views`` (``{app_id: view}``), ``new_build`` (a new build of
    the version it runs, see :func:`rebuild_offer`). New builds are the
    supervisor's to apply in its nightly window, so ``only_auto`` (the hub's
    own nightly pass) never lists them; an admin's "Update all" does,
    whatever the app's auto-update setting. The exception (``hub_driven``, the
    nightly pass): an app whose builds the hub drives (:func:`hub_builds`, and
    its supervisor says so) is never swapped by the supervisor on its own, so
    the nightly pass lists its new build when the nightly window would have
    taken it (not ``manual``, not the build that failed before), and
    :func:`update_build` mints its token before the container starts.
    `builds=False` leaves them out
    (the `views` then only say which apps are pinned): given ``views``, an
    app without one is left out (whether it is pinned can't be told).
    ``only`` limits it to those app ids."""
    out = []
    for record in AppInstall.objects.filter(runtime=AppInstall.CONTAINER).order_by("app_id"):
        if only_auto and not record.auto_update:
            continue
        if only is not None and record.app_id not in only:
            continue
        view = views.get(record.app_id) if views is not None else None
        if views is not None and not isinstance(view, dict):
            continue
        if isinstance(view, dict) and view.get("pinned"):
            # Rolled back and pinned: only the admin's own Update on its page
            # moves it (never Update all, never overnight; UI rule 22).
            continue
        live = view.get("installed_version") if isinstance(view, dict) else None
        entry = update_available(record, data, version=live)
        if entry is not None:
            out.append((record, entry, NEW_VERSION))
        elif views is not None and builds and not only_auto:
            offer = rebuild_offer(record, views.get(record.app_id), data)
            if offer is not None:
                out.append((record, offer["entry"], NEW_BUILD))
        elif views is not None and hub_driven and (nightly := _nightly_build(record, view, data)):
            out.append((record, nightly, NEW_BUILD))
    return out


def _nightly_build(record, view, data):
    """The catalog entry of the new build the nightly pass installs for an app whose builds the hub
    drives, or None: the supervisor says it drives them no more (``hub_builds``), the app is one
    (:func:`hub_builds`), and the build is one its own nightly window would have taken (offered, not
    ``manual``, not the build that failed last time)."""
    if not (isinstance(view, dict) and view.get("hub_builds") and hub_builds(record)):
        return None
    offer = rebuild_offer(record, view, data)
    if offer is None or offer["manual"]:
        return None
    failed = (view.get("rebuild_failed") or {}).get("image") or ""
    if failed and _same_build(failed, offer["entry"].get("image")):
        return None
    return offer["entry"]


def update_all(*, only_auto=False, timeout=INSTALL_TIMEOUT, views=None, by="", builds=True, only=None,
               hub_driven=False):
    """Update every app with a newer version (or, with ``views``, a new build)
    that needs no new approval. ``by`` is the admin who asked (audited);
    ``only`` limits it to those app ids (the ones the admin was shown).
    ``views`` come from :func:`bulk_views`. ``hub_driven`` (the nightly pass): also the new builds
    of apps whose builds the hub drives (:func:`pending_updates`).

    Returns ``{app_id: "updated <v>" | "updated <v> (new build)" | "needs approval"
    | "busy" | "failed: ..."}``; an app that is being installed, updated or
    uninstalled elsewhere is "busy".
    """
    results = {}
    for record, entry, kind in pending_updates(only_auto=only_auto, views=views, builds=builds, only=only,
                                               hub_driven=hub_driven):
        try:
            if kind == NEW_BUILD:
                update_build(record.app_id, timeout=timeout, by=by, only_auto=only_auto)
                results[record.app_id] = f"updated {entry['version']} (new build)"
            else:
                update_to(record.app_id, entry["version"], timeout=timeout, only_auto=only_auto)
                results[record.app_id] = f"updated {entry['version']}"
        except AutoUpdateOff:
            results[record.app_id] = "skipped: auto-update off"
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


# --- new builds of the running version (#505) ----------------------------------

NEW_VERSION, NEW_BUILD = "new_version", "new_build"


def views_by_id():
    """``{app_id: view}`` from one supervisor list, or None when it can't be
    asked or is too old to report new builds."""
    if not supervisor.enabled() or supervisor.capabilities() != supervisor.NEW:
        return None
    try:
        return {v.get("app_id"): v for v in supervisor.list_apps() if isinstance(v, dict)}
    except supervisor.SupervisorError as exc:
        log.info("supervisor views unavailable: %s", exc)
        return None


class ViewsUnavailable(ServiceError):
    """A bulk update can't see the supervisor's apps (pins, live versions)."""


def bulk_views():
    """The supervisor's views for a bulk update (Update all, the nightly
    pass): None when it is confirmed OLD (it has no pins or new builds),
    ``{app_id: view}`` when NEW. Raises :class:`ViewsUnavailable` when it
    can't be asked or can't list its apps: then nothing is updated, since a
    pinned app must never be moved by a pass that couldn't see the pin."""
    if not supervisor.enabled():
        raise ViewsUnavailable("the supervisor isn't configured")
    caps = supervisor.capabilities(fresh=True)
    if caps == supervisor.OLD:
        return None
    if caps != supervisor.NEW:
        raise ViewsUnavailable("the supervisor can't be asked what it supports")
    try:
        return {v.get("app_id"): v for v in supervisor.list_apps() if isinstance(v, dict)}
    except supervisor.SupervisorError as exc:
        raise ViewsUnavailable(f"the supervisor's app list is unavailable: {exc}") from exc


def rebuild_offer(record, view, data=None):
    """What an admin's Update of ``record``'s running version would install, or None.

    ``{"version", "entry", "manual"}``: ``version`` is the live one (the
    supervisor's, which differs from the hub's after a rollback), ``entry``
    the hub catalog's entry for it, and ``manual`` True when the nightly
    window won't take it (the app failed, is pinned after a rollback, or has
    a newer version waiting). None unless the supervisor reports a new build
    this hub may run without asking for more."""
    if not record.is_container or not isinstance(view, dict) or view.get("rebuild_available") is not True:
        return None
    version = view.get("installed_version") or ""
    if not version or not view.get("image"):
        return None
    if view.get("rebuild_blocked") not in (None, "", "unknown"):
        return None  # the supervisor's own check: it asks for more than was approved
    if _same_build(cache.get(ASKS_MORE_KEY.format(record.app_id)), view.get("catalog_image")):
        return None  # the supervisor refused this build for asking for more (UI rule 22)
    data = catalog.get() if data is None else data  # never a forced refresh per row
    try:
        entry = catalog.find(record.app_id, version, data)
    except catalog.CatalogError:
        return None
    if entry.get("hub_api") != catalog.hub_api() or not catalog.compatible(entry)[0]:
        return None
    if widened(record, entry):
        return None
    manual = (view.get("status") == "failed" or bool(view.get("pinned"))
              or update_available(record, data, version=version) is not None)
    return {"version": version, "entry": entry, "manual": manual}


# A build the supervisor refused because it asks for more than was approved:
# not offered again until the catalog has a different build (its view can lag
# until its next catalog poll). Kept a week; a hub restart forgets it, and
# the next tap is refused and remembered again.
ASKS_MORE_KEY = "bdh:rebuild_asks_more:{}"
ASKS_MORE_TTL = 7 * 24 * 3600


class RebuildRefused(ServiceError):
    """The supervisor refused the new build; ``kind`` says why (its 409/503 kind)."""

    def __init__(self, message, kind=""):
        super().__init__(message)
        self.kind = kind


def update_build(app_id, *, timeout=INSTALL_TIMEOUT, by="", on_attempt=None, only_auto=False):
    """Install the catalog's current build of ``app_id``'s running version now
    (an admin's Update; the nightly window doesn't apply). ``by`` is the
    admin who asked (audited).

    Checked again under the app's lease before anything is sent (a queued
    Update all job may run long after its list was made): the build must
    still be offered (:func:`rebuild_offer`: usable on this hub's channel and
    API, asking for nothing new). The supervisor checks, under its own lock,
    that the version is still the one it runs. On success the hub's record
    follows the live version (after a rollback it can differ) before the new
    build's manifest is fetched. A failed build leaves the app on its previous
    build. Success is only reported for the build the supervisor said it took
    (its ``rebuild_target``); anything else is :class:`OutcomeUnknown`.

    Raises :class:`supervisor.Unsupported` (the supervisor is too old),
    :class:`supervisor.SupervisorUnavailable`, :class:`RebuildRefused`,
    :class:`OutcomeUnknown` or :class:`InstallFailed` (with ``kind`` verify
    or download).

    ``on_attempt(attempt)`` is called under the lease just before the request
    is sent, with what this attempt targets as read then: ``version``,
    ``image`` and ``failed_before`` (the failure the supervisor already
    reported). A reply that never comes is settled against these (#505)."""
    from .models import AuditEntry

    who = f" by {by}" if by else ""

    def audit(ok, detail):
        AuditEntry.record(app_id, "apps.update_build", ok, detail + who)

    caps = supervisor.capabilities(fresh=True)
    if caps == supervisor.OLD:
        raise supervisor.Unsupported("the supervisor is too old for new builds")
    if caps != supervisor.NEW:
        raise supervisor.SupervisorUnavailable("the supervisor can't be reached")
    with leases.held(app_id, "update"):
        record = AppInstall.objects.get(app_id=app_id)
        if not record.is_container:
            raise ServiceError(f"{app_id} isn't a container app")
        if only_auto and not record.auto_update:
            raise AutoUpdateOff(f"{app_id}: auto-update is off")
        view = supervisor.get_app(app_id)
        live = view.get("installed_version") or ""
        if not live:
            raise RebuildRefused(f"{app_id} isn't installed", "not_installed")
        data = catalog.get()
        offer = rebuild_offer(record, view, data)
        if offer is None:
            kind = "needs_approval" if _build_asks_more(record, live, data) else "not_eligible"
            audit(False, f"{live}: {kind}")
            raise RebuildRefused(f"{app_id}: no new build of {live} this hub may install now", kind)
        # The build this hub checked: the supervisor installs exactly it, or
        # refuses (digest_changed) when its catalog names a newer one (#505).
        want = offer["entry"].get("image") or ""
        from_image = view.get("image") or "?"
        if on_attempt is not None:
            on_attempt({"version": live, "image": want, "failed_before": view.get("rebuild_failed") or {}})
        # Provenance before the new build is asked for (appliances.bindings.stage_image).
        from appliances import bindings

        bindings.stage_image(record, offer["entry"])
        # The attempt's one token generation, minted for the build asked for and recorded before the request.
        minted = _mint_for_build(record, want)
        op = oplog.begin(app_id, "rebuild", want, record.generation)
        try:
            with leases.fence():
                staged = supervisor.put_app(
                    app_id, version=live, token=token_for(record), slot=record.slot,
                    network=record.approved_network or "none", allow_lan=record.allow_lan,
                    time_zone=time_zone(strict=True), legacy_time_zone=time_zone(), hub_brand=hub_brand(),
                    mode=supervisor.REBUILD, auto_update=record.auto_update, caps=caps,
                    expect_image=want or None, generation=record.generation, hub_builds=hub_builds(record),
                    op=op)
        except supervisor.SupervisorError as exc:
            if _not_taken(exc, op, app_id):
                _undo_mint(record, minted)
                if not _definitely_not_taken(exc):
                    audit(False, f"{live}: not taken ({getattr(exc, 'kind', '') or type(exc).__name__}); "
                                 f"stays on {from_image}")
                    raise
            if isinstance(exc, supervisor.Conflict):
                _refused_build(app_id, exc, live, view, want, audit)
            if isinstance(exc, supervisor.NotSent):
                raise  # it never reached the supervisor: nothing changed
            if isinstance(exc, supervisor.SupervisorUnavailable):
                # The PUT may have been taken but its answer was lost: the outcome
                # isn't known (never "not updated"). Only a view that ties a build
                # to this request (the build it checked) counts; anything else,
                # including no change yet (the PUT may still be waiting for the
                # supervisor's lock), stays unconfirmed.
                staged = _staged_after_lost_reply(app_id, view, want)
                if staged is None:
                    audit(False, f"{live}: outcome unknown (no reply); was {from_image}")
                    raise OutcomeUnknown(str(exc)) from exc
            else:
                if getattr(exc, "kind", "") == "catalog_unavailable":
                    audit(False, f"{live}: catalog_unavailable")
                    raise RebuildRefused(str(exc), "catalog_unavailable") from exc
                raise
            replied = []  # an outcome inferred from a view: it stays on the journal for oplog.settle
        else:
            replied = [op]  # applied: off the journal with the follow below (close_applied)
        target = (staged.get("rebuild_target") or {}).get("image") or ""
        audit(True, f"{live}: started {from_image} -> {target or '(build not reported)'}")
        try:
            # Without a target nothing ties what gets installed to this request.
            done = wait_installed(app_id, timeout, target=target or None)
        except supervisor.SupervisorError as exc:
            # Acknowledged, then the supervisor stopped answering: it may be
            # installing the build right now (never "not updated").
            audit(False, f"{live}: outcome unknown (no answer while installing {target or '?'}): {exc}")
            raise OutcomeUnknown(str(exc)) from exc
        except InstallFailed as exc:
            if not target:
                audit(False, f"{live}: outcome unknown (build not reported)")
                raise OutcomeUnknown(str(exc)) from exc
            audit(False, f"{live}: failed ({getattr(exc, 'kind', '') or 'error'}) {target}")
            # Back on the generation minted for the build that still runs (no mint), then put the hub's
            # settings back on that build (a settings sync: the version and the pin stay).
            _back_on_old_build(record, minted)
            try:
                put_settings(AppInstall.objects.get(pk=record.pk))
            except supervisor.SupervisorError as err:
                log.warning("%s: couldn't resync after a failed build: %s", app_id, err)
            raise
        except ServiceError as exc:  # still installing at the deadline
            audit(False, f"{live}: outcome unknown ({exc})")
            raise OutcomeUnknown(str(exc)) from exc
        _follow_live(record, done, replied)
        attempt = record.install_attempt
        if _apply_view(record, done, attempt):
            _load_manifest(record, attempt=attempt)
        if not target:
            audit(False, f"{live}: outcome unknown (build not reported); runs {done.get('image') or '?'}")
            raise OutcomeUnknown(f"{app_id}: the supervisor didn't say which build it took")
        audit(True, f"{live}: updated to {done.get('image') or target}")
        return record


def _refused_build(app_id, exc, live, view, want, audit):
    """``update_build``'s answer to a refusal (409) from the supervisor: raises :class:`RebuildRefused`."""
    kind = getattr(exc, "kind", "")
    audit(False, f"{live}: {kind} {exc}")
    if kind == "needs_approval":
        cache.set(ASKS_MORE_KEY.format(app_id), view.get("catalog_image") or want, ASKS_MORE_TTL)
    elif kind in ("image_mismatch", "digest_changed"):
        # Not retried: the admin reloads, and the page then offers the
        # newer build (the hub's catalog copy is read again now).
        _catalog_moved(app_id, exc)
    raise RebuildRefused(str(exc), kind) from exc


def rollback(app_id, *, by=""):
    """Back to ``app_id``'s previous build (and the data snapshot the supervisor took before the update),
    with the token generation and publisher this install was admitted with for THAT build
    (:class:`broker.models.AdmittedBuild`, proof of admission): an existing generation, nothing minted or
    overwritten. With no admission record (a build admitted before the record existed) nothing is
    substituted: a fresh generation is drawn and the build is admitted only if the catalog lists it, held
    otherwise ("can't confirm the earlier build"). The generation is written through
    ``settings_pending`` before the request (so generation → build is on record before the restored
    container's first broker call), and the supervisor switches the token in the same write as the image,
    or refuses (``image_mismatch``) when its previous build isn't the one the hub paired. A definite
    refusal puts the generation back; an ambiguous answer puts it back only when the supervisor's record
    of the operation (:func:`supervisor.settle_op`) says ``refused`` or ``dead`` (never seen, and refused
    if it arrives late), finishes on ``applied``, and keeps the pairing otherwise. Raises
    :class:`supervisor.Unsupported` from a supervisor that can't pair, :class:`RebuildRefused` (``kind``:
    ``no_previous`` or the supervisor's) or :class:`OutcomeUnknown` (still not known)."""
    from .models import AdmittedBuild, AuditEntry

    who = f" by {by}" if by else ""
    if not supervisor.can_pair():
        raise supervisor.Unsupported("the supervisor can't pair a rollback's build with its token")
    with leases.held(app_id, "update"):
        record = AppInstall.objects.get(app_id=app_id)
        if not record.is_container:
            raise ServiceError(f"{app_id} isn't a container app")
        # Every earlier image-changing request of the app is settled first (broker.oplog): one still on
        # its way could land after the rollback and leave the restored build with the wrong token.
        if not oplog.settle(app_id):
            AuditEntry.record(app_id, "apps.rollback", False, f"an earlier request isn't settled yet; held{who}")
            raise OutcomeUnknown(f"{app_id}: an earlier update's outcome isn't known yet; try again in a moment")
        view = supervisor.get_app(app_id)
        prev = view.get("previous_image") or ""
        if not prev or not view.get("rollback_available"):
            raise RebuildRefused(f"{app_id} has no previous build to go back to", "no_previous")
        # Proof of admission, never of issue: the generation and publisher this install ran the build with
        # when it was admitted (broker.models.AdmittedBuild). A generation minted for an attempt the
        # supervisor refused, or the publisher the install has now, is never substituted. With no record
        # the restored build gets a fresh generation and is admitted only through the catalog
        # (bindings.admit_running holds it otherwise: "can't confirm the earlier build").
        # Both ends classified (rollback_paired): restoring a connector's build, or leaving one, needs a
        # supervisor that keeps operation outcomes, whatever the build that runs now is.
        paired = rollback_paired(record, view)
        proof = AdmittedBuild.latest(record, prev)
        gen = proof.generation if proof is not None and proof.generation else None
        if gen is not None and not tokens.minted_for(record, gen, prev):
            gen = None
        publisher = proof.publisher if proof is not None else None
        with leases.fence():
            row = _lock_identity(record.pk)
            before = (row.generation, row.settings_pending, row.previous_generation)
            staged = None
            if publisher is not None and not _same_build(row.admitted_image, prev):
                staged = (row.pending_image, row.pending_publisher)
                row.pending_image, row.pending_publisher = prev, publisher
                row.save(update_fields=["pending_image", "pending_publisher", "updated"])
            if gen is None:
                gen = tokens.next_generation(row.app_id, row.generation, image=prev)
            if row.generation != gen:
                tokens.switch_generation(row, gen, previous=row.generation)
            else:
                before = None
        from_image = view.get("image") or ""
        tokens.copy_generation(record, row)
        record.pending_image, record.pending_publisher = row.pending_image, row.pending_publisher
        op = oplog.begin(app_id, "rollback", prev, gen)
        try:
            with leases.fence():
                done = supervisor.rollback(app_id, expect_image=prev, token=token_for(record), generation=gen,
                                           op=op, hub_builds=paired)
        except supervisor.SupervisorError as exc:
            kind = getattr(exc, "kind", "") or type(exc).__name__
            if _definitely_not_taken(exc):
                _off_journal(op, exc)
                _undo_mint(record, before)
                _unstage(record, prev, staged)
                AuditEntry.record(app_id, "apps.rollback", False, f"{prev}: {kind}{who}")
                if isinstance(exc, supervisor.Conflict):
                    raise RebuildRefused(str(exc), kind) from exc
                raise
            # An ambiguous answer (a lost reply, a 5xx, a malformed body): only the supervisor's record of
            # THIS operation decides. ``refused``, or ``dead`` (never seen, now refused if it arrives late),
            # undoes; ``applied`` finishes; anything else keeps the pairing (reconciled later). A read of
            # what runs proves nothing: a delayed request can still land after it.
            outcome = _settled(op, app_id)
            if outcome in ("refused", "dead"):
                _undo_mint(record, before)
                _unstage(record, prev, staged)
                AuditEntry.record(app_id, "apps.rollback", False, f"{prev}: {kind}, {outcome}: not taken{who}")
                raise
            done = None
            if outcome == "applied":  # followed by _settled (close_applied), or still on the journal
                try:
                    done = supervisor.get_app(app_id)
                except supervisor.SupervisorError:
                    done = None
            if done is None:
                AuditEntry.record(app_id, "apps.rollback", False, f"{prev}: outcome {outcome}{who}")
                raise OutcomeUnknown(str(exc)) from exc
        # Applied: off the journal only with the row on what is installed (_follow_live → close_applied).
        unconfirmed = "" if proof is not None else (
            "; can't confirm the earlier build: held until the catalog lists it")
        AuditEntry.record(app_id, "apps.rollback", True, f"to {prev} (generation {gen}){who}{unconfirmed}"[:300])
        _follow_live(record, done, [op])
        attempt = record.install_attempt
        if _apply_view(record, done, attempt):
            _load_manifest(record, attempt=attempt)
        return record


def _unstage(record, image, staged):
    """A refused rollback: the build it staged for admission is unstaged (only if it is still the one
    staged)."""
    if staged is None:
        return
    with leases.fence():
        row = _lock_identity(record.pk)
        if row is not None and _same_build(row.pending_image, image):
            row.pending_image, row.pending_publisher = staged
            row.save(update_fields=["pending_image", "pending_publisher", "updated"])
            record.pending_image, record.pending_publisher = staged


def _build_asks_more(record, live, data):
    try:
        return bool(widened(record, catalog.find(record.app_id, live, data)))
    except catalog.CatalogError:
        return False


LOST_REPLY_TRIES = 10


class OutcomeUnknown(ServiceError):
    """A new build was asked for but the hub can't tie what happened to the
    request: the answer was lost and the supervisor couldn't be asked since,
    or it shows a change without saying it was this build."""


def _same_build(a, b):
    """Whether two image references name the same build (by digest: the org
    part of the name was renamed once)."""
    a, b = str(a or "").rsplit("@", 1)[-1], str(b or "").rsplit("@", 1)[-1]
    return bool(a) and a.startswith("sha256:") and a == b


def _staged_after_lost_reply(app_id, before, want):
    """After a lost answer to a rebuild PUT for build ``want``: the
    supervisor's view once it ties a build to this request, else None.

    Tied means: it staged exactly ``want`` (``rebuild_target``, saved before
    it answers), or the version is unchanged and the app now runs, or newly
    failed on, exactly ``want`` (it finished before the hub looked; returned
    with ``want`` as its target). A staged build of another digest, an
    unchanged view, an install without a target, or no answer at all ties
    nothing: the caller reports the outcome as unknown (#505)."""
    if not want:
        return None
    for _ in range(LOST_REPLY_TRIES):
        sleep(POLL)
        try:
            view = supervisor.get_app(app_id)
        except supervisor.SupervisorError:
            continue
        staged = (view.get("rebuild_target") or {}).get("image")
        if staged:
            if _same_build(staged, want):
                return view
            return None  # another build is staged: not this request's
        same_version = (view.get("installed_version") or "") == (before.get("installed_version") or "")
        if not same_version:
            return None
        if view.get("status") != "installing":
            if _same_build(view.get("image"), want) and not _same_build(before.get("image"), want):
                return {**view, "rebuild_target": {"image": view.get("image")}}
            failed = view.get("rebuild_failed") or {}
            if _same_build(failed.get("image"), want) and failed != (before.get("rebuild_failed") or {}):
                return {**view, "rebuild_target": {"image": failed.get("image")}}
    return None


def _follow_live(record, view, ops=()):
    """After a new build installed, make the hub's row say the version that
    runs (after a rollback it still says the one rolled back from), before
    anything reads the manifest against it, and take the request's applied
    operations ``ops`` off the journal in the same transaction
    (:func:`close_applied`). Fenced by the app's lease."""
    try:
        close_applied(record.app_id, ops, view=view, record=record)
    except OutcomeUnknown as exc:  # only without a view; never here
        log.warning("%s", exc)


def backfill_auto_update(views=None):
    """Send each app's auto-update setting and time zone to a supervisor that
    doesn't have them yet (or has them wrong): a settings sync, so no version,
    pin or install attempt changes. Only for a supervisor confirmed NEW;
    returns the app ids synced."""
    if not supervisor.enabled() or supervisor.capabilities(fresh=True) != supervisor.NEW:
        return []
    views = views_by_id() if views is None else views
    if views is None:
        return []
    zone = time_zone(strict=True)
    pairs = supervisor.can_pair()
    synced = []
    for record in AppInstall.objects.filter(runtime=AppInstall.CONTAINER).order_by("app_id"):
        view = views.get(record.app_id)
        if not view or not view.get("installed_version"):
            continue
        if record.pending_access:
            # Settled on the app's own status (its container inspected now),
            # never on the list's view, which carries no container evidence.
            try:
                with leases.held(record.app_id, "update"):
                    now = _view_now(record.app_id)
                    if now is not None:
                        settle_ha_access(AppInstall.objects.get(pk=record.pk), now)
            except (Busy, AppInstall.DoesNotExist):
                pass
        # A supervisor that pairs builds learns which apps' builds the hub drives (hub M2) here too:
        # until then it may still swap a connector on its own (admission re-mints for that swap).
        flag_ok = not pairs or bool(view.get("hub_builds")) == hub_builds(record)
        # A connector the supervisor holds unpaired (its start gate refused it) is re-paired by this sync.
        if pairs and hub_builds(record) and view.get("paired") is False:
            flag_ok = False
        # A connector whose row isn't on the version that runs (an image change applied while the hub
        # wasn't following it: a restart before _follow_live) is reconciled even when its token matches:
        # until then its build can't be verified or admitted, and no appliance call goes to it.
        drifted = hub_builds(record) and view["installed_version"] != record.version
        if view.get("auto_update") is record.auto_update and (view.get("time_zone") or "") == zone \
                and not record.settings_pending and flag_ok and not drifted:
            continue
        try:
            with leases.held(record.app_id, "update"):
                fresh = AppInstall.objects.get(pk=record.pk)
                if drifted:
                    # Settled first (oplog.settle): an operation still on its way could change what runs.
                    # Then the version (and, when it names another build, the token) follows what runs.
                    _rebase_token(fresh)
                    fresh = AppInstall.objects.get(pk=record.pk)
                    if view.get("auto_update") is fresh.auto_update and (view.get("time_zone") or "") == zone \
                            and not fresh.settings_pending and flag_ok:
                        continue
                if put_settings(fresh) is not None:
                    synced.append(record.app_id)
        except (Busy, AppInstall.DoesNotExist):
            continue
        except supervisor.SupervisorError as exc:
            log.warning("%s: settings not synced: %s", record.app_id, exc)
    return synced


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


class UninstallStale(ServiceError):
    """The appliances it reads changed since the uninstall form was shown (or no form token was sent)."""


class HistoryDown(ServiceError):
    """Remove was chosen and the history database didn't answer; nothing changed."""


class UninstallFailed(ServiceError):
    """The app wasn't uninstalled (or it isn't known whether it was) after its appliances were settled:
    ``appliances`` (keys) are left with no connector. ``waiting``: some removals wait for the worker to
    learn whether the app is gone."""

    def __init__(self, message, *, appliances, waiting=False):
        super().__init__(message)
        self.appliances = appliances
        self.waiting = waiting


KEEP, REMOVE = "keep", "remove"
EXPECT_ANY = object()  # the CLI: computed under the lease, so whatever is there now


def uninstall(app_id, purge=False, *, appliances=KEEP, expect=EXPECT_ANY, eligible=None):
    """Remove ``app_id``: its container (and with ``purge`` its data: the container's volume and the hub's
    ``PURGED_APP_DATA`` rows for it) and its record.

    The appliances it reads lose their connector (``appliances="keep"``: readings, history and mapping
    stay; a reinstall of the same app from the same publisher connects them again), or with
    ``appliances="remove"`` are deleted with their history, after the record is gone and retried by the
    worker until done. ``expect`` is ``appliances.bindings.uninstall_token`` as the form showed it; a
    different or missing one raises :class:`UninstallStale` before anything is touched.

    Holds the app's lease, so it can't run while the app is being installed or
    updated (raises :class:`Busy`), and nothing can update it meanwhile.
    ``eligible(record)`` is called under the lease, with the record as it is
    then (or None), before anything is touched; it raises to refuse.

    The result has ``appliances``: ``{"kept": [...], "removed": [...], "still_removing": [...]}`` (keys).

    With ``purge`` the connection report's delete is owed from before the
    uninstall's own transaction (its own commit), so a failure after the app
    manager has removed the app can't roll the request back. It is withdrawn
    only on a definite failure (nothing was sent, or the manager refused with a
    4xx): after an ambiguous delete (no reply, a timeout, a 5xx) the manager may
    have removed the app, so the request stays and the waker settles it
    against the manager (``egress.jobs.settle_requests``). It is confirmed
    (after that transaction has committed) only once the app is certainly gone.
    """
    from appliances import remove
    from appliances.models import Appliance

    if appliances not in (KEEP, REMOVE):
        raise ServiceError("appliances must be keep or remove")
    from appliances import bindings

    with leases.held(app_id, "uninstall"):
        progress = {"removed": False, "maybe": False}
        marked = False  # this attempt's purge choice committed (a refused or rolled-back one isn't)
        try:
            settled = None
            first = AppInstall.objects.filter(app_id=app_id).first()
            # The exclusive history fence of its appliances, around each transaction that changes them
            # (taken before the hub transaction, released after it commits).
            keys = list(bindings.bound_to(first).values_list("key", flat=True)) if first is not None else []
            with bindings.history_fence(keys), leases.fence():
                record = AppInstall.objects.filter(app_id=app_id).first()  # read under the lease
                if eligible is not None:
                    eligible(record)
                if record is not None:
                    _check_snapshot(app_id, record, expect)  # refused here: nothing changed yet
                if purge:
                    _owe_report_purge(app_id)
                else:
                    _drop_purge_choice(app_id)  # an earlier attempt's purge never carries over to this one
                if record is not None:
                    # Committed before anything is deleted: a failure later leaves exactly these appliances
                    # with no connector (and those to remove prepared: fenced, but nothing is deleted until
                    # the supervisor confirmed the app is gone).
                    settled = _prepare_uninstall(app_id, record, appliances, expect)
            marked = True  # the fence's transaction committed the mark (a failure above rolled it back)
            prepared = list((settled or {}).get("marked", []))
            for attempt in (0, 1):
                try:
                    with bindings.history_fence(keys), leases.fence():
                        record = AppInstall.objects.filter(app_id=app_id).first()
                        result = _uninstall(app_id, record, purge, appliances, settled=settled, progress=progress)
                    break
                except supervisor.SupervisorError as exc:
                    outcome = _settle_prepared(app_id, prepared, exc) if prepared and not attempt else None
                    if outcome == GONE:
                        continue  # the supervisor no longer knows the app: deleting it again finishes it
                    # Not uninstalled (or not known to be): its appliances were settled before the delete,
                    # so they are left with no connector: kept, or (prepared, outcome unknown) waiting for
                    # the worker to learn whether the app is gone. The page says so (UninstallFailed).
                    left = list((settled or {}).get("kept", [])) + list((settled or {}).get("removed", []))
                    left += list(Appliance.objects.filter(pk__in=prepared).values_list("key", flat=True))
                    if left:
                        raise UninstallFailed(str(exc), appliances=sorted(set(left)),
                                              waiting=bool(prepared) and outcome != KEPT) from exc
                    raise
            marked = result["appliances"].pop("marked", [])
            if marked:
                remove.confirm(marked)  # the app is gone: its removals may delete history now
                removed, pending = remove.finish_pending(pks=marked, force=True)
                result["appliances"]["removed"], result["appliances"]["still_removing"] = removed, pending
        except BaseException:
            if purge and marked and not progress["removed"] and not progress["maybe"]:
                _withdraw_report_purge(app_id)
            raise
        if purge:
            result["report_pending"] = not _clear_report(app_id)
    return result


def _owe_report_purge(app_id):
    from egress import jobs as egress_jobs

    # The request first: once it's written, the report's delete is owed. It
    # deletes nothing until the uninstall is confirmed, and then only what
    # came before the confirmation.
    try:
        egress_jobs.mark_purge(app_id)
    except Exception as exc:  # noqa: BLE001 - the database being unreachable
        raise ServiceError(f"couldn't clear its connection report ({type(exc).__name__}); "
                           "nothing was uninstalled") from exc


def _drop_purge_choice(app_id):
    """An uninstall without purge is starting: an earlier attempt's unconfirmed purge request goes, so a
    waiting uninstall finished later (``egress.jobs.purge_asked``) reads this attempt's choice."""
    from egress import jobs as egress_jobs

    try:
        egress_jobs.unmark_purge(app_id)
    except Exception as exc:  # noqa: BLE001 - the database being unreachable
        raise ServiceError(f"couldn't record the uninstall's choice ({type(exc).__name__}); "
                           "nothing was uninstalled") from exc


def _withdraw_report_purge(app_id):
    from egress import jobs as egress_jobs

    try:  # not uninstalled: its report stays as it was
        egress_jobs.unmark_purge(app_id)
    except Exception:  # noqa: BLE001 - the waker settles it from the app's state
        log.warning("couldn't withdraw a connection report clear; the hub settles it later")


def _clear_report(app_id):
    """True once the uninstalled app's report is cleared; False while it is owed."""
    from egress import jobs as egress_jobs

    try:
        return egress_jobs.confirm_if_gone(app_id) and egress_jobs.run_purge(app_id)
    except Exception:  # noqa: BLE001 - the waker confirms and retries it
        log.warning("couldn't clear an uninstalled app's connection report yet; the hub retries")
        return False


def delete_ambiguous(exc):
    """True when a failed delete may still have removed the app: no reply (a
    read timeout, a dropped connection), a transport failure after sending, a
    5xx, an unreadable success, or anything unexpected. False only when it
    certainly didn't act: never sent, or refused with a 4xx."""
    if isinstance(exc, supervisor.NotSent):
        return False
    if isinstance(exc, supervisor.SupervisorUnavailable):  # SupervisorNoReply and other transport failures
        return True
    if isinstance(exc, supervisor.SupervisorError):
        return exc.status is None or not 400 <= exc.status < 500
    return True


GONE, KEPT, WAITING = "gone", "kept", "waiting"


def _settle_prepared(app_id, pks, exc):
    """Deleting the app failed with ``exc`` after its appliances' removal was prepared. Definitely not
    applied (or no app manager to ask): cancel them, they stay with no connector (KEPT). Otherwise ask
    the supervisor once: it doesn't know the app (the delete happened): GONE (carry on); it still has
    it: KEPT; no answer leaves them prepared, WAITING (the worker decides later:
    ``appliances.remove.resolve_prepared``)."""
    from appliances import remove

    if isinstance(exc, (supervisor.NotSent, supervisor.SupervisorDisabled)) or _definite_refusal(exc):
        remove.cancel_prepared(pks)
        return KEPT
    try:
        supervisor.get_app(app_id)
    except supervisor.NotFound as again:
        if again.app_gone(app_id):
            return GONE
        # A 404 that doesn't name the app (an older supervisor, a missing route): unconfirmed. Kept.
        log.warning("%s: uninstall outcome unconfirmed (%s); its appliances are kept", app_id, again)
        remove.cancel_prepared(pks)
        return KEPT
    except supervisor.SupervisorError as again:
        log.warning("%s: uninstall outcome unknown (%s); its appliance removals wait", app_id, again)
        return WAITING
    remove.cancel_prepared(pks)
    return KEPT


def _check_token(app_id, expect, token):
    if expect is not EXPECT_ANY and (not expect or expect != token):
        raise UninstallStale(f"{app_id}: its appliances changed since the page was shown")


def _check_snapshot(app_id, record, expect):
    """The form's token against the appliances ``record`` reads now, before the attempt changes anything
    (checked again, locked, by :func:`_settle_appliances`)."""
    from appliances import bindings

    if expect is not EXPECT_ANY:
        _check_token(app_id, expect, bindings.uninstall_snapshot(record)[1])


def _settle_appliances(app_id, record, appliances, expect):
    """Before anything is deleted: check the form's token against the appliances ``record`` reads now,
    and persist what happens to exactly those (Remove: marked for removal, connector ended; Keep:
    connector ended), in one transaction, locking the install, then the appliances in pk order, then
    their bindings. Returns ``(summary, marked appliance pks)``."""
    from appliances import bindings, rules
    from appliances import remove as appliance_remove
    from appliances.models import Appliance

    summary = {"kept": [], "removed": [], "still_removing": []}
    marked = []
    with rules._lock, transaction.atomic():
        AppInstall.objects.select_for_update().filter(pk=record.pk).first()
        ids = list(bindings.Binding.objects.filter(install_id=record.pk, until__isnull=True)
                   .order_by("appliance_id").values_list("appliance_id", flat=True))
        list(Appliance.objects.select_for_update().filter(pk__in=ids).order_by("pk").values_list("pk", flat=True))
        # Every target's binding before any mapping, incident or delivery work (one appliance's
        # unbind touches those; the next one's binding lock must not come after them).
        list(bindings.Binding.objects.select_for_update().filter(appliance_id__in=ids, until__isnull=True)
             .order_by("pk").values_list("pk", flat=True))
        rows, token = bindings.uninstall_snapshot(record)
        _check_token(app_id, expect, token)
        if appliances == REMOVE:
            for pk, key, _name in sorted(rows):
                a = Appliance.objects.get(pk=pk)
                # Prepared only: confirmed (history may go) once the app is gone (uninstall()).
                appliance_remove.mark(a, reason=bindings.Binding.UNINSTALL, confirmed=False)
                marked.append(pk)
                summary["removed"].append(key)
        else:
            summary["kept"] = [a.key for a in bindings.unbind_all(record, bindings.Binding.UNINSTALL)]
    return summary, marked


def _prepare_uninstall(app_id, record, appliances, expect):
    from appliances import bindings
    from appliances import remove as appliance_remove

    if appliances == REMOVE and bindings.bound_to(record).exists():
        try:  # first: if history can't be cleared, nothing is touched
            appliance_remove.store.ping()
        except Exception as exc:  # noqa: BLE001
            raise HistoryDown(f"{app_id}: the history database didn't answer ({exc})") from exc
    summary, marked = _settle_appliances(app_id, record, appliances, expect)
    if marked:
        summary["marked"] = marked
        summary["removed"] = []
    return summary


def _uninstall(app_id, record, purge, appliances=KEEP, expect=EXPECT_ANY, settled=None, progress=None):
    result = {"deleted": False, "purged_data": False}
    if record is not None and settled is None:
        settled = _prepare_uninstall(app_id, record, appliances, expect)
    summary = settled or {"kept": [], "removed": [], "still_removing": []}
    if record is None or record.is_container:
        # With no record it may still be a container the supervisor knows of.
        try:
            result = supervisor.delete_app(app_id, purge_data=purge)
            if progress is not None:
                progress["removed"] = True  # from here the app is gone, whatever fails next
        except supervisor.NotFound as exc:
            # Only the configured supervisor saying it doesn't know THIS app means it is gone; any other
            # 404 (an older supervisor, a missing route) confirms nothing, so nothing local is deleted.
            if not exc.app_gone(app_id):
                raise
            if record is None:
                raise ServiceError(f"{app_id} isn't installed") from None
            if progress is not None:
                progress["removed"] = True  # the supervisor no longer has it
        except supervisor.SupervisorDisabled:
            if record is None:
                raise ServiceError(f"{app_id} isn't installed") from None
            raise  # no app manager to ask: the container may still run, so nothing local is deleted
        except BaseException as exc:
            if progress is not None and delete_ambiguous(exc):
                progress["maybe"] = True  # it may have acted: the purge request stays
            raise
    if record is not None:
        finish_local_uninstall(record, purge=purge)
    result = dict(result or {})
    result["appliances"] = summary
    return result

# What the hub keeps for an app by its id that a purged uninstall ("Also delete its data and settings") deletes:
# its saved settings, its remembered state and its vault secrets. Without purge they stay, for a
# reinstall. Every other table keyed by app id is either dropped by every uninstall or kept on purpose
# (audit, history, admin decisions); broker/tests/test_uninstall_purge.py makes a new one pick a side.
PURGED_APP_DATA = ("hub_settings.AppSetting", "hub_settings.AppState", "hub_settings.AppSecret")


def _purge_app_data(app_id):
    from django.apps import apps

    for label in PURGED_APP_DATA:
        apps.get_model(label).objects.filter(app_id=app_id).delete()


def finish_local_uninstall(record, purge=False):
    """The hub's half of an uninstall, once the app manager confirmed the app is gone (or it never had a
    container): the install's connections end (a Keep for whatever is left), its guest access and
    credential reservations go, and its row; with ``purge`` also its settings, state and secrets
    (``PURGED_APP_DATA``). One transaction. The caller holds the app's lease, the history fence of its
    bound appliances and ``leases.fence()``."""
    from appliances import bindings, rules
    from hub import guest_access

    with rules._lock, transaction.atomic():
        # The one order (plan §2, r5): the guest list, then the install's identity (fence, row, its
        # commandable appliances bumped, bindings), then ending the bindings and the list entry.
        guest_access.lock_list(by="uninstall")
        bindings.lock_identity(record.pk)
        # Anything connected meanwhile can't be (adding and connecting take this app's lease); a
        # Keep for whatever is left is the safe default.
        bindings.unbind_all(record, bindings.Binding.UNINSTALL)
        guest_access.on_uninstall(record.app_id)
        bindings.release(record)
        from appliances import connector_ops

        connector_ops.forget_install(record)  # its proposals; its Ignored list stays for a reinstall
        record.delete()  # its credential generations stay issued: a reinstall draws a new one
        if purge:
            _purge_app_data(record.app_id)


def finish_deferred_uninstall(app_id, install_pk):
    """A purged uninstall whose outcome was unknown (any appliance choice), once the app manager is said
    to have no such app (``egress.jobs.settle_requests``): the hub's half with the purge choice it was
    started with. Under the app's lease, asking the app manager again there. True when there is
    nothing left to do here; False to try again later."""
    from appliances import bindings
    from egress import jobs as egress_jobs

    try:
        with leases.held(app_id, "resolve"):
            row = AppInstall.objects.filter(pk=install_pk).first()
            if row is None or not row.is_container:
                return True  # gone already, or never a container: no deferred half
            try:
                supervisor.get_app(app_id)
                return False  # it has the app
            except supervisor.NotFound as exc:
                if not exc.app_gone(app_id):
                    return False
            except supervisor.SupervisorError:
                return False
            keys = list(bindings.bound_to(row).values_list("key", flat=True))
            with bindings.history_fence(keys), leases.fence():
                row = AppInstall.objects.filter(pk=install_pk).first()
                if row is not None:
                    finish_local_uninstall(row, purge=egress_jobs.purge_asked(app_id, row.pk))
    except leases.Busy:
        return False
    return True


TOKEN_RESENDS = 3
# While a change is pending the hub accepts the previous token as well as the
# new one (tokens.previous_token), so the app keeps working either way.
TOKEN_PENDING = ("Not changed: the last token change is still finishing. The current token still works. "
                 "Try again in a minute.")
# Asleep or unknown: it finishes only once the app is seen using the new token.
# No "Restart" advice: a restart starts it on the new token but exchanges
# nothing signed, so by itself it doesn't finish the change.
TOKEN_PENDING_ASLEEP = ("Not changed: the last token change finishes when {app} next starts. "
                        "The current token still works.")


def _token_pending_note(app_id):
    """The refusal for a pending change, by what the supervisor says the app is doing now."""
    from .names import app_name

    try:
        running = supervisor.get_app(app_id).get("running") is True
    except Exception:  # unreachable or a bad reply: unknown
        running = False
    return (TOKEN_PENDING if running else TOKEN_PENDING_ASLEEP).format(app=app_name(app_id))


class TokenChangePending(ServiceError):
    """A token change is still waiting for the supervisor to confirm it."""


def _definite_refusal(exc):
    """Whether the supervisor certainly didn't apply a request: a 404, a 422
    (rejected before anything runs) or a 409 naming why. A 5xx, a 401/403, a
    malformed 2xx or anything else may have been applied."""
    status = getattr(exc, "status", None)
    if isinstance(exc, (supervisor.NotFound, supervisor.Invalid)) and status in (404, 422):
        return True
    return isinstance(exc, supervisor.Conflict) and status == 409 and bool(getattr(exc, "kind", ""))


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
    """Give ``app_id`` a new token (the supervisor recreates its container).

    For a container app the new generation stands only once the supervisor
    was sent it (#505), so it needs a supervisor confirmed NEW (an older or
    unreachable one raises, and nothing changes). A change still pending
    refuses a new one (:class:`TokenChangePending`). The generation is
    written (with ``settings_pending``) just before the request, so a crash
    mid-send leaves a marker, and put back only when the request definitely
    wasn't sent or was definitely refused (:func:`_definite_refusal`). Any
    other failure (a lost answer, a 5xx, a malformed reply) may have been
    applied: the hub keeps the new one and sends it again (settings syncs are
    idempotent); still unconfirmed, it raises :class:`OutcomeUnknown` and
    ``app_autoupdate`` resends it on its next pass
    (:func:`backfill_auto_update`)."""
    with leases.held(app_id, "token"):
        record = AppInstall.objects.get(app_id=app_id)
        if not record.is_container:
            with leases.fence():
                # The row lock serialises this writer of the row; the draw is recorded as issued. The app's
                # bindings are locked too: the token is part of its approved identity (lock_identity).
                record = _lock_identity(record.pk)
                old, new = tokens.rotate(record)
                # No container to confirm it. A change already pending stays pending, still accepting the
                # token the app runs (the previous one); otherwise the new one stands at once.
                tokens.switch_generation(record, new, pending=record.settings_pending)
            return record
        if record.settings_pending:
            raise TokenChangePending(_token_pending_note(app_id))
        caps = supervisor.capabilities(fresh=True)
        if caps == supervisor.OLD:
            raise supervisor.Unsupported("the supervisor is too old to confirm a token change; "
                                         "the token wasn't changed")
        if caps != supervisor.NEW:
            raise supervisor.SupervisorUnavailable("the supervisor can't be asked; the token wasn't changed")
        with leases.fence():
            record = _lock_identity(record.pk)
            old, new = tokens.rotate(record)
            tokens.switch_generation(record, new)
        try:
            _send(record, supervisor.SETTINGS, caps)
        except supervisor.SupervisorError as exc:
            if isinstance(exc, supervisor.NotSent) or _definite_refusal(exc):
                _put_back_generation(record, old)  # never applied: it runs the old token
                raise
            confirmed = False
            for _ in range(TOKEN_RESENDS):
                sleep(POLL)
                try:
                    _send(record, supervisor.SETTINGS, caps)
                    confirmed = True
                    break
                except supervisor.SupervisorError as again:
                    if _definite_refusal(again):
                        # Refused now, but the first send may have been applied:
                        # left pending for the nightly resend, never put back.
                        break
            if not confirmed:
                log.warning("%s: new token sent but not confirmed; app_autoupdate resends it", app_id)
                raise OutcomeUnknown(str(exc)) from exc
        # Taken, not yet in use: the previous token stays accepted (and signs
        # first) until the app is seen using the new one (tokens.confirm_token).
    return record


def _put_back_generation(record, old):
    """Never applied: the previous token is the token again. The new one was recorded as issued when
    drawn, so it is never given out again."""
    with leases.fence():
        row = _lock_identity(record.pk)
        tokens.switch_generation(row, old, pending=False)
    tokens.copy_generation(record, row)


def _mint_for_build(record, image, *, ha_swap=None):
    """Before an update or a rebuild asks the supervisor for build ``image``: the attempt's one token
    generation, minted for that build and recorded (generation → build) BEFORE the request, so the new
    container never makes a broker call with a token the hub can't tie to its build. Written through
    ``settings_pending`` (``tokens.switch_generation``): the token the app runs now stays accepted for
    calls until it is seen using the new one. Returns what to put back to when the request definitely
    wasn't taken (:func:`_undo_mint`), or None when nothing was minted (no image named, or the token was
    minted for that build already: a retry of the same build mints nothing more).

    ``ha_swap`` (an update that changes Home Assistant access, :func:`_ha_swap`): the attempt's one
    generation is minted even for the build it runs now (the swap needs a token of its own to fence), and
    the swap's fields are written with it (``tokens.switch_generation(also=)``): never a second mint."""
    if ha_swap is None and (not image or not record.is_container):
        return None
    with leases.fence():
        row = _lock_identity(record.pk)
        if ha_swap is None and tokens.minted_for(row, row.generation, image):
            return None
        before = (row.generation, row.settings_pending, row.previous_generation)
        new = tokens.next_generation(row.app_id, row.generation, image=image or "")
        tokens.switch_generation(row, new, also=ha_swap(row, new) if ha_swap else None)
    tokens.copy_generation(record, row)
    return before


def _undo_mint(record, before, *, also=None):
    """The request for the new build definitely wasn't taken: back on the token the app runs, exactly as
    before (an existing generation: nothing minted or overwritten). ``also``: Home Assistant's fields as
    they were before the attempt (an access swap's fence), put back in the same write."""
    if before is None:
        return
    gen, pending, previous = before
    with leases.fence():
        row = _lock_identity(record.pk)
        if pending:
            tokens.switch_generation(row, gen, previous=previous, also=also)
        else:
            tokens.switch_generation(row, gen, pending=False, also=also)
    tokens.copy_generation(record, row)


def _back_on_old_build(record, before, *, also=None):
    """The new build failed and the old one runs on: rebind to the generation minted for it (an existing
    one: nothing minted), through ``settings_pending``, so the settings put back carry its token. The
    new build's token stays accepted for calls until the old one is seen in use (the supervisor may have
    handed it over), but no write signed with it commits: it was minted for the build that failed.
    ``also``: Home Assistant's fields as before the attempt, in the same write (the failed build's token
    gets no Home Assistant access)."""
    if before is None:
        return
    gen, _pending, _previous = before
    with leases.fence():
        row = _lock_identity(record.pk)
        tokens.switch_generation(row, gen, previous=row.generation, also=also)
    tokens.copy_generation(record, row)


def _lock_identity(pk):
    """Lock install ``pk``, then its active appliance bindings, before its token changes: the token is part
    of the identity a connector's answers are committed against (``appliances.bindings.lock_identity``)."""
    from appliances.bindings import lock_identity

    row = lock_identity(pk)
    if row is None:
        raise AppInstall.DoesNotExist(f"install {pk} is gone")
    return row


def set_auto_update(app_id, on, *, by=""):
    """An admin's auto-update switch (#505). Taken under the app's lease, like
    every other writer of the setting, so an install or update running at the
    same time can't send the old value after it: raises :class:`Busy` while
    one runs. The new value goes to a supervisor that has the nightly window
    as a settings sync (the version and the pin stay); one that can't be told
    now is told by the next app_autoupdate pass."""
    from .models import AuditEntry

    with leases.held(app_id, "auto-update"):
        record = AppInstall.objects.get(app_id=app_id)
        record.auto_update = bool(on)
        with leases.fence():
            record.save(update_fields=["auto_update", "updated"])
        AuditEntry.record(app_id, "apps.auto_update", True, json.dumps({"on": record.auto_update, "by": by}))
        if record.is_container and supervisor.enabled() and supervisor.capabilities() == supervisor.NEW:
            try:
                put_settings(record)
            except supervisor.SupervisorError as exc:
                log.info("%s: auto-update not synced yet: %s", app_id, exc)
    return record


def resync(record):
    """Send ``record``'s settings to the supervisor again and take its upstream back."""
    if not record.is_container:
        return None
    view = _send(record, supervisor.SETTINGS)
    if view.get("upstream") and view["upstream"] != record.upstream:
        record.upstream = view["upstream"]
        record.save(update_fields=["upstream", "updated"])
    return view


# --- Home Assistant write access (plan §6) -----------------------------------
#
# Every writer of granted_permissions goes through apply_access: it never
# grants an unlimited (legacy) ha.call string the install didn't already
# hold (only the admin's Permissions switch does, set_permissions, for the
# strings the hub itself turned off (ha_dropped), and only while the hub
# accepts unlimited access), keeps a held one while the
# admin hasn't checked the limited list that replaces it (ha_held), and
# leaves the limited strings of such a domain waiting for that check (Save
# on Manage, save_ha_access). An update
# that changes what the app can control in Home Assistant gets a new token
# generation, and its access starts only once the new container is up
# (pending_access, settle_ha_access).

class UnlimitedRefused(ServiceError):
    """This hub no longer installs versions that can control anything in Home Assistant."""


def _is_call(p):
    return isinstance(p, str) and p.startswith("ha.call:")


def _is_legacy_call(p):
    from bdh_sdk import ha_scope

    return _is_call(p) and ha_scope.is_legacy_call(p)


def _ha_call_ok(p):
    """Whether ``p`` may ever be granted: not an ha.call, or a valid one."""
    from bdh_sdk import ha_scope

    return not _is_call(p) or ha_scope.call_grant_problem(p) in (None, "legacy")


def _call_domain(p):
    return p[len("ha.call:"):].split(".", 1)[0]


def _ha_holdings(record):
    """The unlimited ha.call strings ``record`` holds now (granted or held)."""
    requested = set(record.requested_permissions or ())
    granted = {p for p in record.granted_permissions or () if p in requested}
    return sorted(p for p in granted | set(record.ha_held or ()) if _is_legacy_call(p))


def _ha_held_domains(record):
    return {_call_domain(p) for p in _ha_holdings(record)}


def _ha_waiting(record):
    """Limited ha.call strings ``record`` asks for that wait for the admin's check."""
    held = _ha_held_domains(record)
    return {p for p in record.requested_permissions or ()
            if _is_call(p) and not _is_legacy_call(p) and _call_domain(p) in held}


def _ha_declined(record):
    """Limited ha.call strings the admin explicitly left off."""
    from .models import HaDeclinedGrant

    if not record.pk:
        return set()
    return set(HaDeclinedGrant.objects.filter(install=record).values_list("permission", flat=True))


def _note_ha_declines(record, chosen=None):
    """Remember which limited ha.call strings the admin left off, from the
    admin's own selection ``chosen`` (the install screen's or Manage's list;
    None: no explicit choice), taken exactly as submitted: before any of it
    is held back to wait for Save. A string the admin unticked is declined,
    whether it was waiting or already granted; one the admin ticked isn't.
    With no explicit choice, granting a string removes its row."""
    from .models import HaDeclinedGrant

    if not record.pk:
        return
    keep = set(_strings(chosen)) if chosen is not None else set(record.granted_permissions or ())
    HaDeclinedGrant.objects.filter(install=record, permission__in=keep).delete()
    if chosen is None:
        return
    for p in record.requested_permissions or ():
        if _is_call(p) and not _is_legacy_call(p) and p not in keep:
            HaDeclinedGrant.objects.get_or_create(install=record, permission=p)


def apply_access(record, holdings):
    """Make ``record.granted_permissions``/``ha_held`` follow the rules above,
    given the unlimited strings it held before this change (``holdings``)."""
    requested = list(record.requested_permissions or ())
    holdings = set(holdings)
    granted = [p for p in record.granted_permissions or ()
               if _ha_call_ok(p) and not (_is_legacy_call(p) and p not in holdings)]
    # Held unlimited access the version asks for again (a rollback before
    # Save) is granted again: it never stopped being in force.
    # (Only held ones: one the admin turned off on Manage stays off.)
    granted += [p for p in sorted(holdings) if p in requested and p not in granted
                and p in (record.ha_held or ())]
    limited = [p for p in requested if _is_call(p) and not _is_legacy_call(p)]
    held = sorted(p for p in holdings if p not in requested
                  and any(_call_domain(s) == _call_domain(p) for s in limited))
    domains = {_call_domain(p) for p in held} | {_call_domain(p) for p in granted if _is_legacy_call(p)}
    record.granted_permissions = [p for p in granted if not (
        _is_call(p) and not _is_legacy_call(p) and _call_domain(p) in domains)]
    record.ha_held = held
    return record


def _unlimited_refused(entry):
    """Whether this hub refuses to install ``entry`` because it asks for
    unlimited Home Assistant access: once the hub blocks (``enforce``), or
    no longer accepts such versions at all. During the transition (log
    mode) it is installed, shadowed, and shown as able to control anything."""
    if not any(_is_legacy_call(p) for p in requested(entry)["permissions"]):
        return False
    return not ha_policy.accepts_legacy()


def _refuse_unlimited(app_id, entry, record=None):
    """Once this hub no longer accepts unlimited Home Assistant access, a
    version asking for it isn't installed (UX spec §2.11)."""
    if not _unlimited_refused(entry):
        return
    name = names.app_name(app_id)
    msg = (f"Not installed: this version of {name} can control anything in Home Assistant, "
           f"which this hub no longer allows")
    if record is not None and record.version:
        raise UnlimitedRefused(f"{msg}. {name} stays on v{record.version}.")
    raise UnlimitedRefused(f"{msg}, so it can't be installed.")


class AccessChangePending(ServiceError):
    """An update is swapping the app's Home Assistant access: an admin change waits."""


WAKE_HOLD = 300.0     # how long Save keeps a woken on_demand app up for its first call
ANNOUNCE_WAIT = 15.0  # how long Save waits for that call once the app has started


def ha_waiting(record, view=None):
    """True when an update's Home Assistant access waits only on the new
    container presenting its token: the supervisor runs this attempt's
    version, but the container hasn't called the broker yet. ``view`` is
    the supervisor's (read when not given; None when it can't be had)."""
    pending = record.pending_access
    if not pending or pending.get("seen"):
        return False
    if view is None:
        view = supervisor.running_view(record.app_id)
    return (isinstance(view, dict) and view.get("status") == "installed"
            and (view.get("installed_version") or "") == pending.get("version"))


def ha_access_status(record, view=None):
    """What Manage says about an app's Home Assistant access while an update
    swaps it: ``{"state": "waiting"|"updating", "text": ...}``, or None
    when nothing is pending."""
    if not record.pending_access:
        return None
    name = names.install_name(record)
    if ha_waiting(record, view):
        # The admin's approval is in; the new container takes it up when it starts (UX item 5).
        # An app still waiting for the card's Save (ha_held) keeps its old access after the
        # restart, so it can't be told it "starts using this list".
        what = "the new version" if record.ha_held else "this list"
        return {"state": "waiting",
                "text": f"Saved. {name} starts using {what} when it restarts, usually within a few seconds."}
    return {"state": "updating", "text": f"{name} is being updated"}


def wake_for_access(record):
    """Save on an app whose update waits for it to start: an ``on_demand``
    app is woken (a short hold, then a start) so its startup call to the
    broker settles the swap now rather than at its next natural wake.
    Returns True when the swap was settled. Never raises."""
    app_id = record.app_id
    view = _view_now(app_id)
    if not ha_waiting(record, view) or view.get("lifecycle") != "on_demand":
        return False
    key = "ha-access"
    try:
        supervisor.hold(app_id, key, time.time() + WAKE_HOLD, "Home Assistant access waits for it to start")
        supervisor.start(app_id, wait=True)
    except supervisor.SupervisorError as exc:
        log.info("%s: couldn't wake it for its Home Assistant access: %s", app_id, exc)
        return False
    settled = False
    deadline = time.monotonic() + ANNOUNCE_WAIT
    while time.monotonic() < deadline:
        fresh = AppInstall.objects.filter(pk=record.pk).first()
        if fresh is None or not fresh.pending_access:
            settled = fresh is not None
            break
        if fresh.pending_access.get("seen"):
            fresh = settle_on_use(fresh)
            settled = fresh is not None and not fresh.pending_access
            if settled:
                break
        time.sleep(0.25)
    try:
        supervisor.release(app_id, key)
    except supervisor.SupervisorError:
        pass  # it lapses by itself
    return settled


def _refuse_mid_swap(record):
    if record.pending_access:
        if ha_waiting(record):
            raise AccessChangePending(f"Waiting for {names.install_name(record)} to start. Change its "
                                      "Home Assistant access once it has.")
        raise AccessChangePending(f"{names.install_name(record)} is being updated; change its Home "
                                  "Assistant access once the update has finished")


def _ha_swap(record, old_access, before, entry=None):
    """The update changes Home Assistant access (plan §4.10 item 4): the fields that fence it on the
    attempt's one new token generation, for :func:`_mint_for_build` to write in the same write as the
    generation (``tokens.switch_generation``). The old access stays with the old container's token until
    the supervisor confirms the new one runs; the new token has none until then. Called under the
    install's identity locks with the locked row and the generation just minted. With a token change
    still pending (an earlier build's mint the app hasn't been seen using yet), the old access stays with
    the token the app was last seen using (``previous_generation``): the one ``switch_generation`` keeps
    accepted beside the new one, while the unconfirmed one in between stops working."""
    def swap(row, new):
        old = row.previous_generation if row.settings_pending and row.previous_generation else row.generation
        return {"ha_generation": old, "pending_access": {
            "generation": new, "old_generation": old, "version": record.version,
            "image": (entry or {}).get("image") or "", "old": list(old_access),
            "old_granted": [p for p in before["granted_permissions"] or () if _is_call(p)],
            "old_held": list(before["ha_held"] or ()),
            # The version it replaces, for a rollback the supervisor makes itself.
            "old_version": before["version"] or "",
            "old_requested": list(before["requested_permissions"] or ()),
            "old_all_granted": list(before["granted_permissions"] or ()),
            # What the new version gets, applied on promotion even if the hub's
            # row was put back meanwhile (a lost answer to the PUT).
            "new": {"version": record.version,
                    "requested_permissions": list(record.requested_permissions or ()),
                    "granted_permissions": list(record.granted_permissions or ()),
                    "ha_held": list(record.ha_held or ())},
        }}
    return swap


def _bind_attempt(record):
    """Tie the pending access to the install attempt just sent: only the
    supervisor's view of that attempt can promote it."""
    pending = dict(record.pending_access or {})
    pending["attempt"] = str(record.install_attempt)
    record.pending_access = pending
    with leases.fence():
        # The attempt too: after a lost answer the PUT's own write of it was
        # rolled back with the rest, but the supervisor may run it.
        AppInstall.objects.filter(pk=record.pk).update(pending_access=pending,
                                                       install_attempt=record.install_attempt)


def _minted_for_running(row, generation, view, image):
    """Whether token ``generation`` of ``row`` was minted for the build the container runs (``image``,
    from the supervisor's inspection; ``IssuedGeneration.image``, ``tokens.minted_for``). Only a view
    with no container evidence (a supervisor too old to inspect) leaves the build out. Fails closed: a
    generation with no recorded build, or none named, is minted for nothing."""
    if "container_image" not in view:
        return True
    if not (isinstance(generation, int) and image):
        return False
    return tokens.minted_for(row, generation, image) or _grandfather(row, generation, view, image)


def _grandfather(row, generation, view, image):
    """Adopt, once, a token generation an older hub image made, so an app keeps the Home Assistant
    access it had across the deploy without a re-pair. Such a generation was recorded by the
    provenance migration either with no build (``IssuedGeneration.image`` "": the install named none)
    or with the build the hub had admitted for its version (``admitted_image``), which a supervisor's
    own same-version rebuild (#505) may have replaced since: a stale digest of the same version.

    Only a ``legacy`` generation (one an older image made; never one this hub drew, whatever build it
    was drawn for), and only once: adoption clears the mark in the same write. Only when the container
    itself runs and presents that generation's token, the version it runs is the one the install's
    admitted build is for (the installed version; while a swap is pending, the
    version it replaces), its image is the catalog's digest of that version, and the generation isn't a
    pending swap's new token (minted by this hub for its build). A recorded digest must be the
    install's admitted build and no other version's catalog build. Records the running build on the
    generation (one-time: it is minted for that build after) and audits it. Anything else: False
    (fenced). The caller holds ``row``'s identity locks (leases.fence + _lock_identity)."""
    from .models import AuditEntry, IssuedGeneration

    issued = IssuedGeneration.objects.filter(app_id=row.app_id, generation=generation, legacy=True).first()
    if issued is None or view.get("running") is not True:
        return False
    recorded = issued.image or ""
    if recorded and _same_build(recorded, image):
        return False  # minted for it already: nothing to adopt
    tid = view.get("container_token_id")
    if not isinstance(tid, str) or tid != tokens.token_id(row.app_id, generation):
        return False
    live = view.get("installed_version") or ""
    pending = row.pending_access or {}
    if generation == pending.get("generation"):
        return False  # a swap's new token: minted by this hub for its build, never one an older hub made
    if not live or live != (pending.get("old_version") if pending else row.version):
        return False
    data = catalog.get(refresh_stale=False)  # the cached copy: no network under the identity locks
    if data is None:
        return False
    try:
        entry = catalog.by_image(row.app_id, image, data)
        stale = catalog.by_image(row.app_id, recorded, data) if recorded else None
    except catalog.CatalogError:
        return False
    if not entry or entry.get("version") != live or not _same_build(image, entry.get("image")):
        return False
    if recorded:
        # A same-version rebuild the hub didn't drive: the build the hub admitted for this version,
        # replaced in the catalog since (or still listed, as this version only).
        if not _same_build(recorded, row.admitted_image) or (stale and stale.get("version") != live):
            return False
    if not IssuedGeneration.objects.filter(pk=issued.pk, image=issued.image, legacy=True).update(image=image,
                                                                                                legacy=False):
        return False
    detail = {"generation": generation, "version": live, "image": _digest(image)}
    if recorded:
        detail["from_image"] = _digest(recorded)
    AuditEntry.record(row.app_id, "ha.generation_adopted", True, json.dumps(detail))
    log.info("%s: token generation from before the provenance record adopted for %s", row.app_id, live)
    return True


def _running_generation(record, view, pending):
    """The token generation the app's container runs (the fingerprint from
    the supervisor's inspection of the container; the record's ``token_id``
    only when no container exists or the supervisor is too old to inspect),
    or None when it doesn't say; "unknown" when it names neither side of
    the swap."""
    if "container_image" in view:
        # The supervisor inspects containers: only the token a running
        # container actually presents counts. No container, or a missing or
        # null fingerprint, says nothing (never the record's token_id, which
        # is only what the hub sent, nor ``seen``).
        tid = view.get("container_token_id") if view.get("running") is True else None
    else:
        tid = view.get("token_id")  # a supervisor too old to inspect
    if not isinstance(tid, str) or not tid:
        return None
    for gen in (pending.get("generation"), pending.get("old_generation")):
        if isinstance(gen, int) and tokens.token_id(record.app_id, gen) == tid:
            return gen
    return "unknown"


def settle_ha_access(record, view):
    """Settle an update's pending Home Assistant access from the supervisor's
    ``view``.

    Promoted (the new access starts, the old token is retired) only on
    activation evidence from the running container: the supervisor shows
    *this* attempt installed (the pending version, running the catalog
    image the hub checked, and the new token's ``token_id`` when it reports
    one), and the container itself presented the new token on a call of its
    own to the broker (``seen``, tokens.confirm_token). The token the hub
    PUT is not evidence on its own: it only says what was sent. Put back (the old access, bound to the one
    container that runs) when it shows the update didn't take. Anything
    else waits: the old token keeps the old access, the new one has none."""
    if not record.pending_access:
        return
    if "container_image" not in view and supervisor.inspects_containers() is not False:
        # A view without the container's own evidence (the /apps list, or
        # one taken when the supervisor couldn't say what it can do) settles
        # nothing unless the supervisor is known to be too old to inspect.
        return
    with leases.fence():
        # The install's identity locks (a token generation changes here: tokens.switch_generation).
        row = _lock_identity(record.pk)
        pending = row.pending_access if row else None
        if not pending:
            record.pending_access = None
            return
        if pending.get("attempt") and str(row.install_attempt) != pending["attempt"]:
            return  # another attempt owns the row now
        installed = view.get("status") == "installed"
        live = view.get("installed_version") or (view.get("version") if installed else "")
        running = _running_generation(row, view, pending)
        if installed and live == pending.get("version"):
            # The container's own image (and it must be running) when the
            # supervisor inspects it; its record otherwise.
            image = running_image(view)
            evidence = "container_image" not in view or view.get("running") is True
            image_ok = evidence and (not pending.get("image") or _same_build(image, pending["image"])
                                     or image == pending["image"])
            # On an inspected container the fingerprint must name the new
            # generation; only a supervisor too old to inspect may say nothing.
            gen_ok = bool(pending.get("seen")) and (
                running == pending.get("generation") if "container_image" in view
                else running in (None, pending.get("generation")))
            # And that generation was minted for the build that runs (IssuedGeneration.image): a token
            # identifies one build, so the new access never starts on a build it wasn't minted for.
            gen_ok = gen_ok and _minted_for_running(row, pending.get("generation"), view, image)
            if not (pending.get("attempt") and image_ok and gen_ok):
                return
            _promote(row, pending, image or "")
        elif installed or view.get("status") == "failed":
            if isinstance(running, int):
                if not _minted_for_running(row, running, view, running_image(view)):
                    # The container presents a token the hub can name, but not one minted for the
                    # build it runs: adopted for nothing, stay fenced (fail closed).
                    return
                bind = running
            elif "container_image" in view and view.get("running") is True:
                # Inspected and running, but presenting no token the hub can
                # name: stay pending (the old token keeps the old access, the
                # new one none) until it does. ``seen`` says a container once
                # presented the new token, not that this one runs it.
                return
            elif running is None and not row.settings_pending:
                bind = row.generation  # no token change was sent: one generation exists
            elif running is None and "container_image" not in view and pending.get("seen"):
                bind = pending.get("generation")
            else:
                return  # can't tell which token runs: stay fenced
            _discard_pending(row, pending, bind,
                             rolled_back=bool(live) and live == pending.get("old_version")
                             and live != pending.get("version"))
        else:
            return
    tokens.copy_generation(record, row)  # with pending_access and ha_generation
    for name in ("granted_permissions", "ha_held", "requested_permissions", "version", "ha_image"):
        setattr(record, name, getattr(row, name))


def _promote(row, pending, running_image=""):
    """On ``row``, locked by the caller (its identity locks, in its transaction)."""
    new = pending.get("new") or {}
    fields = ["ha_image", "updated"]
    if new and row.version != new.get("version"):
        # The row was put back after a lost answer, but the new version runs.
        row.version = new["version"]
        row.requested_permissions = new.get("requested_permissions") or []
        row.granted_permissions = new.get("granted_permissions") or []
        row.ha_held = new.get("ha_held") or []
        fields += ["version", "requested_permissions", "granted_permissions", "ha_held"]
    # Bound to the build the supervisor shows running (checked against the
    # catalog image above), else the one the hub checked.
    row.ha_image = running_image or pending.get("image") or row.ha_image
    row.save(update_fields=fields)
    # The new token is the only one now, with the new access, in one write.
    gen = pending.get("generation")
    tokens.switch_generation(row, gen, pending=False, also={"pending_access": None, "ha_generation": gen})
    tokens.note_admitted(row, gen)
    log.info("%s: Home Assistant access moved to the new version", row.app_id)


def _discard_pending(record, pending, bind, *, rolled_back=False):
    """The update didn't take: the HA access in force before it is back, for
    the token generation ``bind`` only (the container that runs).
    ``rolled_back``: the supervisor runs the old version again (its own
    rollback), so the row goes back to that version and its grants."""
    # The old access is pending["old"]: limited strings the new version
    # still asks for stay granted, unlimited ones come back as held (in force
    # whatever this version asks for, until the admin's Save drops them).
    old = pending.get("old") or ()
    fields = ["granted_permissions", "ha_held", "updated"]
    if rolled_back and "old_requested" in pending:
        record.version = pending["old_version"]
        record.requested_permissions = list(pending["old_requested"])
        others = [p for p in pending.get("old_all_granted") or () if not _is_call(p)]
        fields += ["version", "requested_permissions"]
    else:
        others = [p for p in record.granted_permissions or () if not _is_call(p)]
    asked = set(record.requested_permissions or ())
    record.granted_permissions = others + [p for p in old if not _is_legacy_call(p) and p in asked]
    record.ha_held = sorted({p for p in old if _is_legacy_call(p)})
    # The token that runs is the only one from now on: the other side of
    # the swap never ran (or no longer does), so it is retired.
    record.save(update_fields=fields)
    tokens.switch_generation(record, bind, pending=False, also={"pending_access": None, "ha_generation": bind})
    tokens.note_admitted(record, bind)
    log.info("%s: update didn't take; Home Assistant access is as before (token %s)", record.app_id, bind)


def settle_on_use(install, deadline=None):
    """The new container presented its token on a Home Assistant call while
    its access is pending: settle now against a fresh supervisor view (read
    by ``deadline``), unless an update (or an admin change) holds the app.
    Returns the row as it is afterwards, or None when it couldn't be settled
    now."""
    try:
        with leases.held(install.app_id, "update"):
            fresh = AppInstall.objects.get(pk=install.pk)
            if fresh.pending_access:
                # A failed ask is caught inside the lease: a block that fails
                # makes the lease ask the supervisor (unbounded) whether it
                # is still busy, which a hung supervisor would hold up.
                view = _view_now(install.app_id, deadline)
                if view is None:
                    return None
                settle_ha_access(fresh, view)
            return AppInstall.objects.get(pk=install.pk)
    except (Busy, AppInstall.DoesNotExist, supervisor.SupervisorError):
        return None


# Settling a swap the new container announced while the lease was held
# (the update that installed it still finishing): retried in the background.
SETTLE_RETRY_S = 2
SETTLE_RETRY_FOR = 900
_settling = set()
_settling_lock = threading.Lock()


def _run_later(fn):
    def run():
        from django.db import close_old_connections

        try:
            fn()
        finally:
            close_old_connections()  # this thread's own connection

    threading.Thread(target=run, name="bdh-settle", daemon=True).start()


def settle_presented(install):
    """Any broker RPC (the SDK's startup announce included) authenticated
    with the pending generation's token, by an app that has run since it
    was handed it: the new container is up and presents that token, so
    settle the swap now. If an update or an admin change holds the app (or
    the supervisor can't be asked), settle it in the background as soon as
    the lease is free (bounded). Returns the row to serve the request with.

    It tries once per RPC, and the RPC's one fence deadline starts here
    (``fence_deadline``): the HA check that follows (ha_access_now) doesn't
    settle again and shares what is left of it, so the supervisor holds an
    RPC up at most FENCE_DEADLINE in all."""
    pending = install.pending_access
    generation = getattr(install, "auth_generation", None)
    if not pending or generation is None or generation != pending.get("generation"):
        return install
    deadline = time.monotonic() + supervisor.FENCE_DEADLINE
    install.fence_deadline, install.settle_tried = deadline, True
    with supervisor.asks_by(deadline):
        fresh = settle_on_use(install, deadline)
    if fresh is None:
        _queue_settle(install.app_id, install.pk, generation)
        return install
    fresh.auth_generation = generation
    fresh.fence_deadline, fresh.settle_tried = deadline, True
    return fresh


def _queue_settle(app_id, pk, generation):
    with _settling_lock:
        if app_id in _settling:
            return
        _settling.add(app_id)

    def work():
        try:
            deadline = time.monotonic() + SETTLE_RETRY_FOR
            while time.monotonic() < deadline:
                row = AppInstall.objects.filter(pk=pk).first()
                if row is None or not row.pending_access or row.pending_access.get("generation") != generation:
                    return
                done = settle_on_use(row)
                if done is not None and not done.pending_access:
                    return
                sleep(SETTLE_RETRY_S)
            log.warning("%s: its new container presented its token, but the swap couldn't be settled "
                        "within %d s", app_id, SETTLE_RETRY_FOR)
        except Exception:
            log.exception("%s: settling its access swap failed", app_id)
        finally:
            with _settling_lock:
                _settling.discard(app_id)

    _run_later(work)


def _ha_strings(perms):
    return sorted(p for p in perms or () if _is_call(p))


def reconcile_running(record, view, *, build=False):
    """Make ``record`` follow the version (or, ``build``, the build) the
    supervisor really runs, when it isn't the one the hub's HA access was
    approved for: the supervisor's own rollback after an update was
    promoted (to an older version, or to an older build of the same one),
    or any other change the hub didn't make. The running version gets no
    Home Assistant writes: every ha.call grant and held string is dropped
    (the admin approves them again on Manage: Save on the Home Assistant
    card for limited access, the Permissions switch for unlimited access
    while the hub accepts it), ``ha_dropped`` says so on Manage until then,
    and the access is bound to the build that runs from now on. Audited.
    The hub's own admitted same-version rebuild is never this: it is
    adopted (_binding_on). Returns True when it changed anything."""
    from .models import AuditEntry

    if not isinstance(view, dict) or record.pending_access:
        return False
    live = view.get("installed_version") or ""
    if not live or view.get("status") != "installed":
        return False
    image = running_image(view) or view.get("image") or ""
    with transaction.atomic():
        row = AppInstall.objects.select_for_update().filter(pk=record.pk).first()
        if row is None or row.pending_access:
            return False
        if row.version == live and not (build and image and not (row.ha_image
                                                             and _same_build(image, row.ha_image))):
            return False
        had = _ha_strings(row.granted_permissions) + _ha_strings(row.ha_held)
        manifest = view.get("manifest") if isinstance(view.get("manifest"), dict) else None
        if manifest is not None and isinstance(manifest.get("permissions"), list):
            row.requested_permissions = [p for p in manifest["permissions"] if isinstance(p, str)]
        asked = set(row.requested_permissions or ())
        row.granted_permissions = [p for p in row.granted_permissions or () if not _is_call(p) and p in asked]
        old_version, old_image = row.version, row.ha_image
        row.version, row.ha_held, row.ha_image = live, [], image or None
        fields = ["version", "requested_permissions", "granted_permissions", "ha_held", "ha_image", "updated"]
        if had:
            # Said on Manage and the Apps list until an admin saves its access again.
            row.ha_dropped = {"at": timezone.now().isoformat(), "strings": sorted(set(had)), "from": old_version,
                              "to": live, "build": bool(build and old_version == live)}
            fields.append("ha_dropped")
        if row.ha_paused:
            row.ha_paused = None
            fields.append("ha_paused")
        with leases.fence():
            row.save(update_fields=fields)
        AuditEntry.record(row.app_id, "ha.reconciled", True, json.dumps(
            {"from": old_version, "to": live, "build": bool(build and old_version == live),
             "from_image": _digest(old_image), "to_image": _digest(image), "dropped": had})[:500])
    log.warning("%s: the supervisor runs %s (%s), not the build its Home Assistant access was approved "
                "for; its writes are off until the admin approves them again", row.app_id, live,
                _digest(image))
    for name in ("version", "requested_permissions", "granted_permissions", "ha_held", "ha_image", "ha_dropped",
                 "ha_paused"):
        setattr(record, name, getattr(row, name))
    return True


def _digest(image):
    return str(image or "").rsplit("@", 1)[-1][:19]


# What ha_access_now finds about the container that runs.
BOUND, ADOPT, UNCONFIRMED, UNVERIFIED, MISMATCH = "bound", "adopt", "unconfirmed", "unverified", "mismatch"


def running_image(view):
    """The image the app container really runs (the supervisor's inspection
    of it), else, from a supervisor too old to say, the one its record names."""
    if "container_image" in view:
        return view.get("container_image") or ""
    return view.get("image") or ""


def _binding(install, view, generation):
    """How the container the supervisor runs (``view``) relates to the
    build and token ``install``'s HA access is bound to. Judged on the
    container's own evidence (``running``, ``container_image`` and
    ``container_token_id``, from one inspection), never on what the
    supervisor's record says should run:

    * BOUND: the approved version and build, running the caller's token.
    * ADOPT: the approved version on the build the hub itself admitted
      (``admitted_image``, from the install's publisher) after the bound
      one, or with no build bound yet (``ha_image`` not set), even once
      the catalog has moved on to a newer rebuild; with no build bound
      yet, also one the hub's own catalog copy lists for that version and
      publisher. The supervisor's ``catalog_image`` alone never adopts. Never while the supervisor
      holds a rollback pin: a rolled-back build that later becomes the
      catalog's head is still a rollback.
    * MISMATCH: another version, or, on positive evidence only, another
      build of it: one the hub admitted before the bound or the admitted
      build, from another publisher, or admitted since a publisher change;
      a rollback pin; or a build a current catalog copy lists for another
      version or publisher, or doesn't list while the supervisor's head
      isn't it either.
    * UNVERIFIED: another build of the approved version that the hub can
      neither tie nor rule out yet (listed but not admitted yet, or the
      hub's catalog copy isn't current): the grants stay, but that build
      gets no Home Assistant writes until the hub can tell (#584).
    * UNCONFIRMED: the hub can't see what runs (the container isn't
      running, no image or token fingerprint, the caller's token isn't
      the one it runs). A supervisor too old to report the container's
      evidence never gets BOUND or ADOPT."""
    if "container_image" not in view:
        how = _binding_on(install, view, generation, view.get("image") or "", view.get("token_id"))
        return how if how in (MISMATCH, UNVERIFIED) else UNCONFIRMED
    if view.get("running") is not True:
        return UNCONFIRMED
    image, tid = view.get("container_image") or "", view.get("container_token_id")
    if not image or not isinstance(tid, str) or not tid:
        return UNCONFIRMED
    return _binding_on(install, view, generation, image, tid)


def _binding_on(install, view, generation, image, tid):
    if isinstance(tid, str) and tid and generation is not None:
        if tokens.token_id(install.app_id, generation) != tid:
            return UNCONFIRMED  # some other process presents this token
    if (view.get("installed_version") or "") != install.version:
        # The very build the access is bound to still runs: an update that
        # kept the access as it was (no fence) has written the new version
        # but not swapped yet. Anything else on another version is not it.
        if image and install.ha_image and _same_build(image, install.ha_image):
            return BOUND
        return MISMATCH
    if not image:
        return UNCONFIRMED
    catalog_image = view.get("catalog_image") or ""  # the supervisor's head: never proof alone
    if install.ha_image and _same_build(image, install.ha_image):
        return BOUND
    if view.get("pinned"):
        # The supervisor rolled it back and the hub hasn't moved it since:
        # whatever build that is, it isn't one the hub admitted.
        return MISMATCH
    if _admitted_after_bound(install, image):
        # The hub's own admission of the build that runs, newer than the
        # bound one: a same-version rebuild the catalog may have moved past
        # already (its catalog_image is the next rebuild, not yet applied).
        # Only the hub's admission ties a build: the supervisor's catalog
        # head never does on its own (#584 review).
        return ADOPT
    if _admitted_before(install, image):
        return MISMATCH  # an older build, another publisher's, or one since a publisher change
    if _unknown_origin(install, image):
        # Admitted, on the approved version, after the bound build, but nothing
        # says who published the bound one: never tied, never dropped, whatever
        # the catalogs list by now (#584).
        _log_deferred(install, image, "nothing says who published the build its access is bound to")
        return UNVERIFIED
    return _hub_catalog_says(install, image, catalog_image)


def _admitted_before(install, image):
    """Positive evidence that ``image`` isn't the build to run now: the hub
    admitted it for ``install`` from another publisher, before the bound
    build, or before the build it admitted since (``admitted_image``)."""
    running = _first_admission(install, image)
    if running is None:
        return False
    if install.publisher and running.publisher != install.publisher:
        return True
    bound = _first_admission(install, install.ha_image) if install.ha_image else None
    made_by = _bound_publisher(install, bound) if bound is not None else ""
    if made_by and made_by != running.publisher:
        return True  # the publisher changed since the access was approved: approve it again
    if bound is not None and not made_by and running.pk > bound.pk \
            and _recorded_between(install, bound.pk, running.pk) - {running.publisher}:
        return True  # admitted from another publisher since the backfilled bound build
    for other in (install.ha_image, install.admitted_image):
        if other and not _same_build(other, image):
            seen = _first_admission(install, other)
            if seen is not None and running.pk < seen.pk:
                return True
    return False


# How long the hub's catalog copy counts as current for evidence against a
# build: the sweep (reconcile_all, every half hour) revalidates it first, so a
# copy confirmed in this window is that pass's own. Older, or a fetch failed
# since (a copy from before a rebuild was published can't speak for it), the
# hub can't tell and waits (#584).
CATALOG_CURRENT_FOR = 600.0
_deferred_logged = {}


def _hub_catalog_says(install, image, catalog_image=""):
    """The build that runs isn't one the hub's admissions tie to the access
    (or rule out): the hub's own catalog copy decides, read without waiting
    on the network (an RPC may be waiting). MISMATCH only on positive
    evidence from a current copy: it lists the build for another version or
    publisher (the install's, or the bound build's), or doesn't list it at
    all while the supervisor's catalog doesn't name it either (its head, a
    copy fetched on its own schedule, may be newer than the hub's).
    Otherwise UNVERIFIED (#584): the grants and the binding stay as they
    are, the build's Home Assistant writes are refused until the hub can
    tell (its admission of a listed build, or the next sweep), and nothing
    is asked of the admin."""
    data = catalog.snapshot()
    current = data is not None and catalog.confirmed_age() < CATALOG_CURRENT_FOR
    entry = catalog.by_image(install.app_id, image, data=data) if data is not None else None
    bound = _first_admission(install, install.ha_image) if install.ha_image else None
    if entry is not None:
        others = {p for p in (install.publisher, _bound_publisher(install, bound) if bound else "") if p}
        if (entry.get("version") or "") != install.version \
                or (entry.publisher and others and others != {entry.publisher}):
            if current:
                return MISMATCH
            why = "the hub's catalog copy isn't current"
        elif not install.ha_image:
            # No build bound yet (a row from before builds were bound): its
            # access was approved for the version, and the hub's own catalog
            # lists this build for it, from its publisher. Its first binding.
            return ADOPT
        else:
            why = "the catalog lists it, but the hub hasn't admitted it yet"
    elif current and not (catalog_image and _same_build(image, catalog_image)):
        return MISMATCH
    elif current:
        why = "the supervisor's catalog lists it, the hub's copy doesn't yet"
    else:
        why = "the hub's catalog copy isn't current"
    _log_deferred(install, image, why)
    return UNVERIFIED


def _log_deferred(install, image, why):
    key = (install.app_id, _digest(image))
    now = time.monotonic()
    if now - _deferred_logged.get(key, -1e9) >= 900:
        _deferred_logged[key] = now
        log.warning("%s: runs %s, not the build its Home Assistant access is bound to, and %s; "
                    "its access is kept but its writes wait until the hub can tell", install.app_id,
                    _digest(image), why)

def _bound_publisher(install, bound):
    """Who published ``bound`` (the admission record of the build the HA
    access is bound to), on evidence from no later than its admission: its
    own record, else the install's publisher recorded at or before it (the
    newest admission up to it that names one). "" when nothing says: a
    record backfilled by migration 0011 (publisher unknown) with nothing
    recorded before it. Never what was recorded later, nor the catalog (it
    names the app's publisher today, whoever built that digest): a new
    publisher's own admissions never vouch for an older build (#584)."""
    if bound.publisher:
        return bound.publisher
    from .models import AdmittedBuild

    before = (AdmittedBuild.objects.filter(install_id=install.pk, id__lte=bound.pk).exclude(publisher="")
              .order_by("-id").values_list("publisher", flat=True).first())
    return before or ""


def _unknown_origin(install, image):
    """Whether the build that runs (``image``) is one the hub admitted from the
    install's publisher after the bound build, but nothing says who published
    the bound build (:func:`_bound_publisher`): neither tied nor ruled out."""
    if not image or not install.ha_image or not install.publisher:
        return False
    bound = _first_admission(install, install.ha_image)
    running = _first_admission(install, image)
    return bound is not None and running is not None and running.pk > bound.pk \
        and running.publisher == install.publisher and not _bound_publisher(install, bound)


def _recorded_between(install, after, before):
    """The publishers ``install``'s admissions recorded strictly between
    admission records ``after`` and ``before`` (by id), blanks left out."""
    from .models import AdmittedBuild

    return set(AdmittedBuild.objects.filter(install_id=install.pk, id__gt=after, id__lt=before)
               .exclude(publisher="").values_list("publisher", flat=True))


def _first_admission(install, image):
    """The oldest AdmittedBuild record of ``install`` for ``image`` (by digest), or None."""
    from .models import AdmittedBuild

    for row in AdmittedBuild.objects.filter(install_id=install.pk).order_by("id"):
        if _same_build(row.image, image):
            return row
    return None


def _admitted_after_bound(install, image):
    """Whether ``image`` (the build that runs, on the approved version) is the
    one the hub admitted for ``install`` (``admitted_image``, from a known
    publisher) and was first admitted after the build its HA access is bound
    to (or no build is bound yet): the hub's own same-version rebuild, never
    an older build coming back. A bound build with no admission record, or
    another publisher's, ties nothing (#584).

    A bound build whose admission records no publisher (backfilled by
    migration 0011, before the hub recorded them) is unknown, never another
    publisher's: it ties only on evidence from no later than its admission
    (:func:`_bound_publisher`). Without that, the build waits (UNVERIFIED,
    :func:`_unknown_origin`), however many builds its publisher has had
    admitted since."""
    if not image or not install.publisher or not _same_build(image, install.admitted_image):
        return False
    running = _first_admission(install, image)
    if running is None or running.publisher != install.publisher:
        return False
    if not install.ha_image:
        return True
    bound = _first_admission(install, install.ha_image)
    if bound is None or running.pk <= bound.pk:
        return False
    return _bound_publisher(install, bound) == install.publisher


def _bind_installed_build(record, view):
    """The hub's own install or update of ``record`` (no access swap in
    flight) finished: bind its HA access to the build the supervisor shows
    for that attempt, when that is the catalog's build (or the supervisor is
    too old to say which the catalog's is)."""
    if record.pending_access or not isinstance(view, dict) or view.get("status") != "installed":
        return
    image = view.get("image") or ""
    if not image or (view.get("installed_version") or "") != record.version or view.get("pinned"):
        return
    if "catalog_image" in view and not _same_build(image, view.get("catalog_image") or ""):
        return
    if record.ha_image and _same_build(image, record.ha_image):
        return
    with leases.fence():
        AppInstall.objects.filter(pk=record.pk, version=record.version, pending_access__isnull=True) \
            .update(ha_image=image)
    record.ha_image = image


def _adopt_build(install, image):
    """Bind ``install``'s HA access to ``image`` (the build that runs)."""
    from .models import AuditEntry

    before = install.ha_image
    with leases.fence():
        AppInstall.objects.filter(pk=install.pk, ha_image=before).update(ha_image=image)
    install.ha_image = image
    if before:
        AuditEntry.record(install.app_id, "ha.build_adopted", True, json.dumps(
            {"version": install.version, "from_image": _digest(before), "to_image": _digest(image)}))


def ha_access_now(install, generation):
    """Before a Home Assistant write (or ``ha.targets``) by ``install``,
    authenticated with ``generation``'s token: the row as it stands once
    the container that runs is checked. Read fresh from the supervisor on
    every call (never a cached view that may predate its own rollback).

    A pending swap is settled when the new container presents its token.
    Otherwise the access is bound to a version, a build (``ha_image``) and
    a token generation: a container on another version, or on a build the
    hub can't tie to the catalog (an older build of the same version), has
    its HA writes dropped (reconcile_running). When the hub can't confirm
    what runs (the supervisor down past its grace, no image, the caller's
    token not the one it runs, an update holding the app) the row comes
    back marked ``running_unconfirmed``: the caller refuses scoped calls
    (``not_ready``), never legacy ones while the hub records. A build of the
    approved version the hub can't verify yet (UNVERIFIED) comes back marked
    ``running_unverified`` as well: every write is refused, legacy ones
    too, and its grants are kept."""
    if not install.is_container or not supervisor.enabled():
        return install
    # One FENCE_DEADLINE per RPC, shared by every supervisor ask (started
    # by settle_presented when it tried first): a hung supervisor (or Docker
    # behind it) never holds a write up longer. During an outage the last
    # good view stands in (VIEW_STALE): a legacy grant keeps working through it.
    deadline = getattr(install, "fence_deadline", None) or time.monotonic() + supervisor.FENCE_DEADLINE
    # Every ask below, however deep (a capability probe, a stale lease's
    # busy check), shares it: supervisor.within bounds the thread's asks.
    with supervisor.asks_by(deadline):
        return _ha_access_now(install, generation, deadline)


def _ha_access_now(install, generation, deadline):
    pending = install.pending_access
    if pending:
        if generation is not None and generation == pending.get("generation") \
                and not getattr(install, "settle_tried", False):
            fresh = settle_on_use(install, deadline)
            if fresh is not None:
                fresh.auth_generation = generation
                fresh.fence_deadline, fresh.settle_tried = deadline, True
                return fresh
        return install
    if not ha_policy.current_grants(install):
        return install  # nothing to reconcile: it has no HA writes
    view = supervisor.running_view(install.app_id, deadline=deadline)
    if view is None:
        install.running_unconfirmed = True
        return install
    how = _binding(install, view, generation)
    if how == BOUND:
        _unpaused(install)
        return install
    if how == ADOPT:
        _adopt_build(install, running_image(view))
        _unpaused(install)
        return install
    if how == UNCONFIRMED:
        install.running_unconfirmed = True
        return install
    if how == UNVERIFIED:
        _unverified(install)
        return install
    try:
        # Not while the hub itself changes the app (its update writes the
        # new version before the supervisor runs it), and only on a view
        # read now, under the lease.
        with leases.held(install.app_id, "update"):
            supervisor.forget_view(install.app_id)
            now = _view_now(install.app_id, deadline)
            if now is None:
                install.running_unconfirmed = True
                return install
            fresh = AppInstall.objects.get(pk=install.pk)
            again = _binding(fresh, now, generation)
            if again == MISMATCH:
                if not reconcile_running(install, now, build=True):
                    install.running_unconfirmed = True  # it couldn't be settled now
            elif again == ADOPT:
                _adopt_build(install, running_image(now))
                _unpaused(install)
            elif again == BOUND:
                _unpaused(install)
            elif again == UNVERIFIED:
                _unverified(install)
            elif again == UNCONFIRMED:
                install.running_unconfirmed = True
    except Busy:
        install.running_unconfirmed = True
    except AppInstall.DoesNotExist:
        install.running_unconfirmed = True
    return install


def _unverified(install):
    """The build that runs can't be verified yet (_binding: UNVERIFIED): every
    Home Assistant write it makes is refused (``not_ready``), legacy ones
    too, while its grants stay stored for when it is (#584)."""
    install.running_unconfirmed = install.running_unverified = True
    _paused(install, sweep=False)


def _paused(install, *, sweep):
    """Record that ``install``'s writes are paused (``ha_paused``): Manage says
    so at once; the Apps list once a later ``app_autoupdate`` sweep still
    finds it paused (``checks``), never on the first check (UX)."""
    if not install.ha_paused:
        info = {"since": timezone.now().isoformat(), "checks": 0}
        if AppInstall.objects.filter(pk=install.pk, ha_paused__isnull=True).update(ha_paused=info):
            install.ha_paused = info
        return
    if sweep:
        info = dict(install.ha_paused, checks=int(install.ha_paused.get("checks") or 0) + 1)
        AppInstall.objects.filter(pk=install.pk).update(ha_paused=info)
        install.ha_paused = info


def _unpaused(install):
    """The hub can tell the build ``install`` runs again: the pause ends."""
    if getattr(install, "ha_paused", None):
        AppInstall.objects.filter(pk=install.pk).update(ha_paused=None)
        install.ha_paused = None


def _view_now(app_id, deadline=None):
    """The supervisor's view of ``app_id`` read now (never a cached or stale
    one; by ``deadline``, FENCE_DEADLINE from now by default), or None."""
    try:
        view = supervisor.get_app_bounded(app_id, deadline)
    except supervisor.SupervisorError:
        return None
    return view if isinstance(view, dict) else None


def reconcile_all():
    """Every container app with HA access against what the supervisor runs
    (each ``app_autoupdate`` pass). Returns the app ids changed."""
    done = []
    try:
        views = {v.get("app_id"): v for v in supervisor.list_apps() if isinstance(v, dict)}
    except supervisor.SupervisorError as exc:
        log.info("HA access not reconciled: %s", exc)
        return done
    try:
        # A build the supervisor runs is judged against a catalog confirmed
        # now (_hub_catalog_says); when that fails, the sweep waits, never drops.
        catalog.refresh(force=True)
    except catalog.CatalogError as exc:
        log.info("catalog not refreshed for the HA access sweep: %s", exc)
    for record in AppInstall.objects.filter(runtime=AppInstall.CONTAINER, pending_access__isnull=True):
        if record.app_id not in views or not ha_policy.current_grants(record):
            continue
        try:
            with leases.held(record.app_id, "update"):
                fresh = AppInstall.objects.get(pk=record.pk)
                # The list carries no container evidence (and may predate an
                # update that finished since): each app is read now.
                now = _view_now(record.app_id)
                how = _binding(fresh, now, None) if now else UNCONFIRMED
                if how == ADOPT:
                    _adopt_build(fresh, running_image(now))
                    _unpaused(fresh)
                elif how == BOUND:
                    _unpaused(fresh)
                elif how == UNVERIFIED:
                    _paused(fresh, sweep=True)  # the grants stay; Manage and the Apps list say so
                elif how == MISMATCH and reconcile_running(fresh, now, build=True):
                    supervisor.forget_view(record.app_id)
                    done.append(record.app_id)
        except (Busy, AppInstall.DoesNotExist):
            continue
    return done


def _settle_quietly(record):
    try:
        fresh = AppInstall.objects.get(pk=record.pk)
        if fresh.pending_access:
            settle_ha_access(fresh, supervisor.get_app(record.app_id))
    except Exception:
        log.exception("%s: couldn't settle the pending Home Assistant access", record.app_id)


def settle_pending_access():
    """Settle every app's pending Home Assistant access against the
    supervisor (each ``app_autoupdate`` pass): an update that timed out, a
    hub restart mid-update, or the supervisor's own rollback. Returns the
    app ids looked at."""
    done = []
    for record in AppInstall.objects.filter(pending_access__isnull=False).order_by("app_id"):
        try:
            with leases.held(record.app_id, "update"):
                fresh = AppInstall.objects.get(pk=record.pk)
                if fresh.pending_access:
                    settle_ha_access(fresh, supervisor.get_app(record.app_id))
                    done.append(record.app_id)
        except (Busy, AppInstall.DoesNotExist):
            continue
        except supervisor.SupervisorError as exc:
            log.info("%s: pending Home Assistant access not settled: %s", record.app_id, exc)
    return done


def save_ha_access(app_id, *, picks=None, permissions=None, reapprove=(), by="", reader_for=None, seen=None):
    """The admin's Save on Manage's Home Assistant card: the listed (limited)
    access becomes the app's, the unlimited access it held is dropped, and
    ``picks`` (``{cap: [entity, ...]}``) replace the chosen lists given. A
    list not given is confirmed as shown: its proposal ("Chosen for you")
    if it was never saved, else the saved picks.

    ``permissions`` (optional) is the subset of the app's limited strings
    the admin ticked; the rest are declined (and stay declined). Only
    strings the app asks for are granted, never an unlimited one, never one
    the admin declined. Scenes approved before keep their stored hash unless
    named in ``reapprove``. ``seen`` (the card's form: ``{(instance, scene):
    hash}``): a scene is approved only with the reach the admin was shown,
    else ha_policy.SceneChanged and nothing is saved. Refused while an update swaps the app's access;
    when that waits only on an on_demand app starting, Save wakes it first
    (wake_for_access) and goes ahead once its first call has settled it."""
    with leases.held(app_id, "access"):
        # Under the lease, so nothing is woken while an update holds the app.
        waiting = AppInstall.objects.filter(app_id=app_id, pending_access__isnull=False).first()
        if waiting is not None:
            wake_for_access(waiting)  # an on_demand app waiting to start: start it now
        return _save_ha_access(app_id, picks=picks, permissions=permissions, reapprove=reapprove, by=by,
                               reader_for=reader_for, seen=seen)


def _save_ha_access(app_id, *, picks, permissions, reapprove, by, reader_for, seen):
    from .models import AuditEntry

    with leases.held(app_id, "access"), transaction.atomic():
        record = AppInstall.objects.select_for_update().get(app_id=app_id)
        _refuse_mid_swap(record)
        limited = [p for p in record.requested_permissions or ()
                   if _is_call(p) and not _is_legacy_call(p) and _ha_call_ok(p)]
        if permissions is not None:
            # The admin's selection, declines included, is stored first, as
            # given; only then is the grant worked out from it.
            _note_ha_declines(record, permissions)
            chosen = set(_strings(permissions))
            limited = [p for p in limited if p in chosen]
        else:
            limited = [p for p in limited if p not in _ha_declined(record)]
        given = {ha_policy.pick_key(k): v for k, v in (picks or {}).items()}
        dropped = list(record.ha_held or ())
        granted = [p for p in record.granted_permissions or () if not _is_call(p)]
        record.granted_permissions = granted + limited
        record.ha_held = []
        record.ha_dropped = None  # the admin has seen and saved its access
        record.save(update_fields=["granted_permissions", "ha_held", "ha_dropped", "updated"])
        _note_ha_declines(record)
        current = ha_policy.picks(record)
        # Each (instance, list) on its own: the same list on two instances is
        # saved, proposed and confirmed independently.
        for (inst, cap) in ha_policy.caps(limited):
            if (inst, cap) in given:
                targets = given[(inst, cap)]
            elif ha_policy.proposal(record, cap, inst) or not ha_policy.picks_confirmed(record, cap, inst):
                targets = ha_policy.proposal(record, cap, inst)  # "Chosen for you", saved as shown
            else:
                targets = current.get((inst, cap), ())
            ha_policy.save_picks(record, cap, targets, instance=inst, by=by, reader_for=reader_for,
                                 reapprove=reapprove, seen=seen)
        ha_policy.store_exact_scenes(record, limited, by=by, reader_for=reader_for, reapprove=reapprove,
                                     seen=seen)
        AuditEntry.record(app_id, "ha.access_saved", True, json.dumps(
            {"granted": limited, "dropped": dropped, "by": by})[:500])
    remote.installs_changed()
    return record


def save_ha_picks(app_id, instance, cap, targets, *, by=""):
    """The Choose page's Save: ``targets`` become the app's list for ``cap``
    on ``instance``, confirmed. Only that list: the app's other access, and
    an upgrade still waiting for the card's Save, stay as they are (UX §2.9).
    Refused while an update swaps the app's access (AccessChangePending)."""
    with leases.held(app_id, "access"), transaction.atomic():
        record = AppInstall.objects.select_for_update().get(app_id=app_id)
        _refuse_mid_swap(record)
        if (instance, cap) not in ha_policy.caps(ha_policy.scoped(record.requested_permissions)):
            raise ServiceError("this version doesn't ask for that list")
        # Choose lists are pick: lists only; nothing here approves a scene.
        ha_policy.save_picks(record, cap, targets, instance=instance, by=by, seen={})  # audited there
        after = ha_policy.picks(record).get((instance, cap), set())
    remote.installs_changed()
    return after


def seed_ha_picks(record):
    """Propose the plan's reviewed seeds for the "choose" lists ``record``
    asks for, among the entities (or notify services) Home Assistant has
    (ha_policy.apply_seeds; once per list ever). Nothing is authorized until
    the admin's Save. Nothing is proposed while HA can't be read: a later
    install or update tries again."""
    if not ha_policy.caps(ha_policy.scoped(record.requested_permissions)):
        return
    try:
        ha_policy.apply_seeds(record, lambda cap, targets, inst: ha_policy.seed_exists(record, cap, targets,
                                                                                      inst))
    except Exception:
        log.exception("%s: couldn't propose its Home Assistant lists", record.app_id)
