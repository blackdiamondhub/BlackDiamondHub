"""The consumer broker ops (seam S6; M3 PR2, plan §5–§7): what an app reads and asks of appliances.

``appliances.state``, ``history``, ``next_allowed``, ``open_commands``, ``command_status`` and
``command``. Every op reads what the caller may see fresh (:mod:`.access`); a key it may not see answers
exactly as a key that doesn't exist. Only ``command`` takes a page ticket (:mod:`broker.tickets`): a
``ticket`` on any other op is ``invalid``, with nothing verified.

``command`` is one transaction (:func:`pipeline.accept` with a :class:`_Gate`): the replay lookup, the
ticket and its principal, the grant, the spend and the recorded refusals, under the locks plan §2 names.
Refusals come back as ``refused`` results, never errors (S6); ``needs_ticket``, ``bad_ticket`` and
``not_granted`` aren't recorded under the request id, so a bad ticket can't reserve one.
"""
import math
import types
import uuid
from datetime import datetime, timedelta, timezone as dt_tz

from django.db import transaction
from django.utils import timezone

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap

from ..models import Appliance, Command, CurrentValue
from . import access, pipeline, principals, results
from .common import ADMIN, GUEST, OPEN, contract_of

#: History answers at most this many points (the newest), as the SDK fake does.
MAX_POINTS = 5000
MAX_RANGE = 31 * 86400
MIN_STEP = 60
#: ``open_commands`` also lists commands that ended this recently.
RECENT = timedelta(seconds=60)


def _err(code, message):
    from broker.rpc import OpError

    return OpError(code, message)


def _invalid(message):
    return _err("invalid", message)


def _missing():
    return _err("not_found", "no such appliance")


def _shape(fn, *args, **kw):
    try:
        return fn(*args, **kw)
    except (ValueError, TypeError) as exc:
        raise _invalid(str(exc)) from None


def _key(payload):
    return _shape(ap._name, "appliance key", payload.get("key"), ap._KEY_RE)


def _no_ticket(payload):
    if "ticket" in payload and payload["ticket"] is not None:
        raise _invalid("a page ticket is for one command")


def _gen(install):
    auth = getattr(install, "auth", None)
    if not auth or not auth[0]:
        raise _err("forbidden", "appliance ops need an authenticated app token")
    return auth[0]


def _reasons(install, payload):
    """The reason set the caller understands (P1): ``reasons`` on the op, default 1. Level 2 is recorded on
    the caller's token generation, so an asynchronous push to it may say ``paused`` (push._queue)."""
    raw = payload.get("reasons")
    if raw is None:
        return 1
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 1:
        raise _invalid("reasons must be a positive integer")
    level = min(raw, results.REASONS_LEVEL)
    if level >= 2:
        record_reasons(install.pk, _gen(install), level)
    return level


def record_reasons(install_pk, generation, level):
    from django.db import IntegrityError

    from ..models import ConsumerReasons

    if ConsumerReasons.objects.filter(install_id=install_pk, generation=generation, level__gte=level).exists():
        return
    try:
        with transaction.atomic():
            row, made = ConsumerReasons.objects.get_or_create(install_id=install_pk, generation=generation,
                                                             defaults={"level": level})
            if not made and row.level < level:
                ConsumerReasons.objects.filter(pk=row.pk, level__lt=level).update(level=level)
    except IntegrityError:  # a concurrent op recorded it
        pass


def reasons_for(install_pk, generation):
    """The reason set an install generation negotiated (1 when it never said)."""
    from ..models import ConsumerReasons

    return ConsumerReasons.objects.filter(install_id=install_pk, generation=generation).values_list(
        "level", flat=True).first() or 1


def _live(qs):
    return qs.filter(remove_requested_at__isnull=True)


def _visible(install, key, op):
    """The appliance ``key`` names if ``install`` may ``op`` it, else ``not_found`` (also for no such key)."""
    a = _live(Appliance.objects.filter(key=key)).first()
    if a is None or not access.visible(install, op, a):
        raise _missing()
    return a


def _epoch(dt):
    return dt.timestamp() if dt is not None else None


def _view(a):
    contract = contract_of(a)
    ref = {"key": a.key, "type": a.type, "name": a.name}
    if contract is not None and contract.id != a.type:
        ref["extends"] = contract.id
    values, newest = {}, None
    for row in CurrentValue.objects.filter(appliance_id=a.pk):
        values[row.sensor] = row.value
        newest = row.observed_at if newest is None or row.observed_at > newest else newest
    return {**ref, "values": values, "observed_at": _epoch(newest), "descriptor": None}


# -- reads -------------------------------------------------------------------------------------------

def state(install, payload):
    key = _key(payload) if payload.get("key") is not None else None
    _no_ticket(payload)
    if key is not None:
        return {"appliances": [_view(_visible(install, key, access.READ))]}
    shares = access.shared_list()
    seen = [a for a in _live(Appliance.objects.all()).order_by("key")
            if access.visible(install, access.READ, a, shares=shares)]
    return {"appliances": [_view(a) for a in seen]}


def history(install, payload):
    key = _key(payload)
    sensor = _shape(ap._name, "sensor id", payload.get("sensor"))
    since = _shape(ap._time, "since", payload.get("since"))
    until = _shape(ap._time, "until", payload.get("until"))
    step = payload.get("step")
    if step is not None and (isinstance(step, bool) or not isinstance(step, (int, float)) or not math.isfinite(step)):
        raise _invalid("step must be seconds")
    _no_ticket(payload)
    a = _visible(install, key, access.HISTORY)
    contract = contract_of(a)
    if contract is None or sensor not in contract.sensors:
        raise _err("not_found", "no such sensor")
    if until < since or until - since > MAX_RANGE:
        raise _invalid("since..until must be 0-31 days")
    if step is not None and step < MIN_STEP:
        raise _invalid(f"step must be at least {MIN_STEP} seconds")
    from appliance_history import store

    start = datetime.fromtimestamp(since, tz=dt_tz.utc)
    end = datetime.fromtimestamp(until, tz=dt_tz.utc)
    try:
        rows = store.series_values(a.key, sensor, start, end)
        # ``until`` is inclusive: the store's range isn't, and takes at most MAX_OBS_RANGE, so the last
        # instant is asked on its own (r1 M9: an exact 31-day range is answered, not refused).
        rows = list(rows) + list(store.series_values(a.key, sensor, end, end + timedelta(microseconds=1)))
    except Exception:  # noqa: BLE001 - the history database didn't answer
        raise _err("unavailable", "history isn't available now") from None
    points = [[at.timestamp(), v] for at, v in rows]
    if step is not None:
        buckets = {}
        for t, v in points:
            end = since + (math.floor((t - since) / step) + 1) * step
            buckets[min(end, until)] = v  # the bucket's last value, at its end
        points = [[t, buckets[t]] for t in sorted(buckets)]
    return {"key": a.key, "sensor": sensor, "points": points[-MAX_POINTS:]}


def next_allowed(install, payload):
    from . import rate

    key = _key(payload)
    control = _shape(ap._name, "control", payload.get("control"))
    _no_ticket(payload)
    a = _visible(install, key, access.READ)
    contract = contract_of(a)
    ctl = contract.controls.get(control) if contract is not None else None
    if ctl is None:
        raise _err("not_found", "no such control")
    ok, nxt = rate.class_quota(a.pk, control, ctl, ADMIN, timezone.now())
    return {"next_allowed_at": None if ok else _epoch(nxt)}


def _mine(install):
    return Command.objects.filter(install_id=install.pk, install_gen=_gen(install))


def open_commands(install, payload):
    key = _key(payload)
    _no_ticket(payload)
    level = _reasons(install, payload)
    a = _visible(install, key, access.READ)
    now = timezone.now()
    rows = [c for c in _mine(install).filter(appliance_id=a.pk).order_by("issued_at")
            if (c.state in OPEN and c.settled_at is None) or (c.settled_at is not None and now - c.settled_at < RECENT)]
    return {"commands": [results.wire(c, level) for c in rows]}


def command_status(install, payload):
    raw = _shape(ap._id, "command id", payload.get("id"))
    _no_ticket(payload)
    level = _reasons(install, payload)
    try:
        cid = uuid.UUID(raw)
    except ValueError:
        raise _err("not_found", "no such command") from None
    cmd = _mine(install).filter(pk=cid).first()
    if cmd is None:
        raise _err("not_found", "no such command")
    return results.wire(cmd, level)


# -- command -----------------------------------------------------------------------------------------

class ConsumerGone(Exception):
    """The calling install or the token it signed with isn't current any more (plan §5 step 1)."""


def _consumer_ok(row, install):
    """The caller's install row (locked) still exists, is enabled and still accepts the token it signed
    with (else ``ConsumerGone``: an error, as for any unknown token)."""
    from broker import tokens

    return (row is not None and row["enabled"] and tokens.still_current(install.pk, install.auth, build=False))


def _caller_ok(row, generation):
    """r1 H3: under the caller's install lock, the caller may submit a command now: it signed with its
    CURRENT generation's token (not the previous one a pending rotation still accepts) and that generation
    was minted for the build admitted for it now. While a rotation is pending (``settings_pending``) not
    even the current generation may command: the app hasn't confirmed it runs with that token yet (r2).
    Who publishes the caller doesn't matter: the admin's Control appliances grant is the gate (a
    third-party caller is only marked on the permission row)."""
    from broker import tokens
    from broker.models import AppInstall

    if row is None or not row["enabled"] or not generation or generation != row["generation"]:
        return False
    if row["settings_pending"]:
        return False
    obj = AppInstall.objects.filter(pk=row["pk"]).first()
    return obj is not None and tokens.minted_for(obj, generation)


def _shim(row):
    return types.SimpleNamespace(pk=row["pk"], app_id=row["app_id"], granted_permissions=row["granted_permissions"],
                                 requested_permissions=row["requested_permissions"])


class _Gate:
    """The broker's part of the accept transaction (plan §5; :func:`pipeline.accept`)."""

    def __init__(self, install, claim, why, views, app_name):
        self.install, self.claim, self.why, self.views = install, claim, why, views
        self.app_name = app_name
        self.guest = claim is not None and claim.cls == GUEST
        self.restarted = False
        self.until = None
        self.rows = {}
        self.shares = None
        self.target_pk = None
        self.moved = False
        self.caller = False

    def before(self, appliance):
        """Locks before the appliance's (plan §2), for every command (r1 H3/H4): the guest list FOR SHARE
        (whoever the ticket names, the caller's view may be capped by it), then the caller's and the
        target connector's installs FOR SHARE in pk order."""
        from hub import guest_access

        self.shares = guest_access.share_row_for_share()
        self.target_pk = access.connector_of(appliance.pk)[0]
        self.rows = access.lock_installs({self.install.pk, self.target_pk})
        row = self.rows.get(self.install.pk)
        if not _consumer_ok(row, self.install):
            raise ConsumerGone()
        self.caller = _caller_ok(row, self.install.auth[0])

    def check(self, appliance, value, now):
        """After the replay lookup and the epoch share: the ticket and its principal, the caller, the grant,
        the spend. A reason returned is refused and not recorded."""
        from broker.models import TicketUse

        if self.why:
            return self.why
        if now.timestamp() > self.claim.expires:
            return "bad_ticket"  # r1 M6: it ran out while this waited for the locks
        try:
            self.until = principals.hold(self.claim.sk, self.claim.uid, self.claim.cls, now)
        except principals.Gone:
            return "bad_ticket"
        if self.target_pk != access.connector_of(appliance.pk)[0]:
            # The appliance was rebound after its connector's install was locked (r5): once more from the top.
            if not self.restarted:
                raise pipeline.Restart()
            self.moved = True
            if not self.guest:
                return "not_granted"
        if not self.caller:
            return "not_granted"  # r1 H3: not its current generation, minted for the build admitted now
        caller = _shim(self.rows[self.install.pk])
        if not access.visible(caller, access.CONTROL, appliance, shares=self.shares, control=self.control):
            return "not_granted"
        if self.guest and not access.normal(appliance):
            return "not_granted"
        if TicketUse.objects.filter(pk=self.claim.tid_hash).exists():
            return "bad_ticket"  # spent already (its request id expired): the same answer as any bad ticket
        TicketUse.objects.create(tid_hash=self.claim.tid_hash, app_id=self.install.app_id,
                                 expires=datetime.fromtimestamp(self.claim.expires + 5, tz=dt_tz.utc))
        return None

    def fields(self):
        return {"install_gen": self.install.auth[0], "app_name": (self.app_name or "")[:80],
                "principal_until": self.until, "principal_ref": principals.seal(self.claim.sk)}

    def recorded(self, appliance):
        if not self.guest:
            return []
        from . import policy

        if self.moved or not policy.guest_ok(self.rows.get(self.install.pk), self.rows.get(self.target_pk),
                                             appliance, self.shares, self.views):
            return ["not_shared"]
        return []


def _normalised(appliance, control, value):
    contract = contract_of(appliance) if appliance is not None else None
    if contract is None:
        return value
    try:
        return contracts.check_command(contract, control, value)
    except contracts.CommandError:
        return value


def _correlation(install, raw):
    if raw is None:
        return None
    try:
        return uuid.UUID(raw)
    except ValueError:
        return uuid.uuid5(uuid.NAMESPACE_URL, f"bdh:{install.app_id}:{raw}")


def command(install, payload):
    from broker import names, tickets
    from django.contrib.auth import get_user_model

    key = _key(payload)
    control = _shape(ap._name, "control", payload.get("control"))
    request_id = _shape(ap._id, "request_id", payload.get("request_id"))
    correlation = _shape(ap._id, "correlation_id", payload.get("correlation_id"), optional=True)
    deadline_s = payload.get("deadline_s")
    if deadline_s is not None and (isinstance(deadline_s, bool) or not isinstance(deadline_s, (int, float))
                                   or not 1 <= deadline_s <= 300):
        raise _invalid("deadline_s must be 1-300 seconds")
    if "value" not in payload:
        raise _invalid("value is required")
    ticket = payload.get("ticket")
    if ticket is not None and not isinstance(ticket, str):
        raise _invalid("ticket must be a string")
    value = payload["value"]
    gen = _gen(install)
    level = _reasons(install, payload)
    appliance = _live(Appliance.objects.filter(key=key)).first()

    claim, why = None, None
    if ticket is None:
        why = "needs_ticket"
    else:
        try:
            claim = tickets.verify(ticket, app_id=install.app_id, install_pk=install.pk, generation=gen, key=key,
                                   control=control, value=_normalised(appliance, control, value),
                                   request_id=request_id)
        except tickets.BadTicket:
            why = "bad_ticket"
    now = timezone.now()
    if appliance is None:
        # Exactly as a hidden one: the ticket first, then not_granted; nothing recorded or spent.
        with transaction.atomic():
            if not _consumer_ok(access.lock_installs({install.pk}).get(install.pk), install):
                raise _err("not_found", "unknown or disabled app token")
            if why is None:
                try:
                    principals.hold(claim.sk, claim.uid, claim.cls, now)
                except principals.Gone:
                    why = "bad_ticket"
        res = pipeline.unrecorded(why or "not_granted", now)
        res.request_id = request_id
        return results.wire(res, level)

    views = None
    if claim is not None and claim.cls == GUEST:
        from hub import guest_access

        views = guest_access.views_uncached()  # never under the locks (plan §6)
    user = get_user_model().objects.filter(pk=claim.uid).first() if claim is not None and claim.uid else None
    gate = _Gate(install, claim, why, views, names.install_name(install))
    gate.control = control
    try:
        cmd = pipeline.accept(
            appliance, control, value, user=user, principal_class=claim.cls if claim is not None else ADMIN,
            via="page", origin="broker", request_id=request_id, scope=f"inst:{install.pk}",
            label=(getattr(user, "first_name", "") or "") if claim is not None and claim.cls == ADMIN else "",
            install_id=install.pk, app_id=install.app_id, deadline_s=deadline_s,
            ticket_hash=claim.tid_hash if claim is not None else "",
            correlation_id=_correlation(install, correlation), gate=gate)
    except ConsumerGone:
        raise _err("not_found", "unknown or disabled app token") from None
    except Appliance.DoesNotExist:
        res = pipeline.unrecorded(why or "not_granted", now)
        res.request_id = request_id
        return results.wire(res, level)
    return results.wire(cmd, level)


# -- the final check (txn B) for an app's command -----------------------------------------------------

class FinalPrincipal:
    """The principal behind an app's command, re-checked in the final check under row locks held through
    the handoff (plan §3, §6). ``before()`` takes the locks that come before the appliance's.

    r1 H3/H4: for every app command, not only a guest's, the calling app is re-checked too: its install
    still enabled, at the generation the command was accepted under, minted for the build admitted now,
    and still able to command the target, the guest cap applied from the locked guest list
    (an admin ticket's command from an app that became usable by guests is capped as well)."""

    def __init__(self, cmd, views):
        self.cmd, self.views = cmd, views
        self.guest = cmd.principal_class == GUEST
        self.rows, self.shares, self.target_pk = {}, None, None

    @classmethod
    def for_command(cls, cmd):
        from . import policy

        # An app's page command, or an S14 screen redemption of one (M5 H2 §5): the same locked caller,
        # session and sharing checks. policy.failures skips its own user re-check for exactly these.
        if cmd is None or not policy.covered_by_principal(cmd):
            return None
        views = None
        if cmd.principal_class == GUEST:
            from hub import guest_access

            views = guest_access.views_uncached()  # before the transaction: no network call under locks
        return cls(cmd, views)

    def before(self):
        from hub import guest_access

        self.shares = guest_access.share_row_for_share()
        self.target_pk = access.connector_of(self.cmd.appliance_id)[0]
        self.rows = access.lock_installs({self.cmd.install_id, self.target_pk})

    def _caller(self, cmd, appliance):
        """Whether the calling app may still command ``appliance`` (read under the locks ``before`` took)."""
        row = self.rows.get(cmd.install_id)
        if row is None or row["generation"] != cmd.install_gen:
            return False
        if not _caller_ok(row, cmd.install_gen):
            return False
        return access.visible(_shim(row), access.CONTROL, appliance, shares=self.shares, control=cmd.control)

    def check(self, cmd, now):
        """``(reason or None, principal_until)``. The principal stands no later than the end captured at
        accept (r1 M6: a session renewed since can't extend it)."""
        from . import policy

        if cmd.principal_until is not None and now >= cmd.principal_until:
            return "authority_changed", None
        sk = principals.unseal(cmd.principal_ref)
        try:
            until = principals.hold(sk, cmd.user_id, cmd.principal_class, now)
        except principals.Gone:
            return "authority_changed", None
        if cmd.principal_until is not None and (until is None or until > cmd.principal_until):
            until = cmd.principal_until
        if self.target_pk is None or self.target_pk != access.connector_of(cmd.appliance_id)[0]:
            return ("not_shared" if self.guest else "authority_changed"), until
        if self.guest and not policy.guest_ok(self.rows.get(cmd.install_id), self.rows.get(self.target_pk),
                                              cmd.contract, self.shares, self.views):
            return "not_shared", until  # a guest's: the sharing it was accepted under ended
        appliance = Appliance.objects.filter(pk=cmd.appliance_id).first()
        if appliance is None or not self._caller(cmd, appliance):
            return "authority_changed", until
        return None, until
