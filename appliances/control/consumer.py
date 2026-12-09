"""The consumer broker ops (seam S6; M3 PR2, plan §5–§7): what an app reads and asks of appliances.

``appliances.state``, ``view``, ``history``, ``authorize``, ``own_open_commands``, ``next_allowed``,
``open_commands``, ``command_status`` and ``command``. Every op reads what the caller may see fresh (:mod:`.access`); a key it may not see answers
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
    # No verified viewer on a keyed read yet: the app's own (capped) view. Ticketed reads: a follow-up.
    if a is None or not access.visible(install, op, a, principal=None):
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
            if access.visible(install, access.READ, a, shares=shares, principal=None)]  # the app's own view
    return {"appliances": [_view(a) for a in seen]}


def view(install, payload):
    """``appliances.view`` (M8 plan §2.2): :mod:`.view`. ``{key?, detail?, ticket?, vid?}``."""
    from . import view as projection

    key = _key(payload) if payload.get("key") is not None else None
    want = payload.get("detail", False)
    if not isinstance(want, bool):
        raise _invalid("detail must be true or false")
    # The principal is decided in the projection's snapshot (M8 r1 M3).
    return projection.project(install, payload, _gen(install), key=key, with_detail=want)


def history(install, payload):
    """PR2's ``history`` plus M8 (plan §2.2): an optional ``read`` ticket (with ``vid``) picks the principal,
    as for ``view``; ``shape`` ``"last"`` (PR2's points) or ``"changes"`` (segments of a bool or text sensor;
    the feeder's ``last_fed_at`` answers ``feeds``). At most :data:`history.ROW_CAP` raw rows are read, newest
    first, through a cursor, and at most :data:`MAX_POINTS` points, segments or feeds are answered, newest
    kept: either cut answers ``truncated``. ``from`` is always the coverage boundary: the answer is complete
    from there to ``until`` (``since`` when nothing was cut), whichever cut set it."""
    from . import history as shapes
    from . import view as projection

    key = _key(payload)
    sensor = _shape(ap._name, "sensor id", payload.get("sensor"))
    since = _shape(ap._time, "since", payload.get("since"))
    until = _shape(ap._time, "until", payload.get("until"))
    step = payload.get("step")
    if step is not None and (isinstance(step, bool) or not isinstance(step, (int, float)) or not math.isfinite(step)):
        raise _invalid("step must be seconds")
    shape = payload.get("shape", "last")
    if shape not in ("last", "changes"):
        raise _invalid('shape must be "last" or "changes"')
    if shape == "changes" and step is not None:
        raise _invalid("changes take no step")
    # As for ``view`` (M8 r1 M3): the install re-read, then the principal; a tile-pull ticket never reads history.
    # The guest cap is ``visible``'s: a capped app (no ticket) and a guest reach only guest-shared appliances.
    fresh = projection._fresh(install)
    who = projection.principal(fresh, payload, _gen(fresh), tile=False)
    a = _live(Appliance.objects.filter(key=key)).first()
    if a is None or not access.visible(fresh, access.HISTORY, a, principal=who.cls):
        raise _missing()
    contract = contract_of(a)
    if contract is None or sensor not in contract.sensors:
        raise _err("not_found", "no such sensor")
    if until < since or until - since > MAX_RANGE:
        raise _invalid("since..until must be 0-31 days")
    if step is not None and step < MIN_STEP:
        raise _invalid(f"step must be at least {MIN_STEP} seconds")
    fed = sensor == FEED_SENSOR and FEED_PORTIONS in contract.sensors
    if shape == "changes" and not fed and contract.sensors[sensor].kind not in (contracts.BOOL, contracts.STR):
        raise _invalid("changes are for on/off and text sensors")
    from appliance_history import store

    from .. import rules

    start = datetime.fromtimestamp(since, tz=dt_tz.utc)
    end = datetime.fromtimestamp(until, tz=dt_tz.utc)
    # Charts hold a value as long as the live state calls it current (r2 M3), never the store's own hold.
    limit = shapes.hold(rules.freshness(a))
    budget = shapes.ROW_CAP  # one row budget for the whole call (r2 M4), LIMIT pushed into SQL
    retained = since  # the oldest time every stream read is complete from; the requested grid stays ``since``
    before, portions = None, []
    paired = shape == "changes" and fed
    window = timedelta(seconds=shapes.PORTIONS_WITHIN)
    try:
        # The feeder's feeds are read to the end of the last pairing window too (r4 M1): a feed just past
        # ``until`` is a candidate for its own portions, so an earlier feed never takes them.
        rows, cut = _bounded(store.iter_series(a.key, sensor, start, end + window if paired else end,
                                               newest_first=True, limit=budget + 1,
                                               max_range=store.MAX_OBS_RANGE + window), budget)
        if cut:
            retained = max(retained, rows[0][0])
        if shape == "changes" and not cut:
            got = store.value_before(a.key, sensor, start, timedelta(seconds=limit))
            before = (got[0].timestamp(), got[1]) if got is not None else None
        if paired:
            # A feed's portions come with it or within PORTIONS_WITHIN after it: the range plus that window,
            # whatever is left of the budget. A cut there drops the feeds whose window it reaches.
            left = budget - len(rows)
            got, pcut = _bounded(store.iter_series(
                a.key, FEED_PORTIONS, start, end + window, newest_first=True, limit=left + 1,
                max_range=store.MAX_OBS_RANGE + window), left)
            portions = got
            if pcut:
                retained = max(retained, got[0][0] if got else until + shapes.PORTIONS_WITHIN)
            cut = cut or pcut
    except Exception:  # noqa: BLE001 - the history database didn't answer
        raise _err("unavailable", "history isn't available now") from None
    # r2 M5: the rows were read by key. Answer only if the key still names the appliance that was authorised
    # (same row, same type, so the same contract) and it is still visible to this principal: a key reused by a
    # replacement mid-read, a retype, or a revocation meanwhile answers ``not_found``, never someone else's rows.
    if not _still_authorised(install, payload, who, a):
        raise _missing()
    out = {"key": a.key, "sensor": sensor, "shape": shape, "from": retained}
    if shape == "last":
        out["points"], over = shapes.points([r for r in rows if r[0] >= retained], since, until, step, MAX_POINTS)
    elif fed:
        feeds = shapes.feeds(rows, portions, retained, until, before=before[1] if before else None)
        over = len(feeds) > MAX_POINTS
        out["feeds"] = feeds[-MAX_POINTS:]
    else:
        segs = shapes.segments(rows, retained, until, limit, before=before)
        out["segments"], over = segs[-MAX_POINTS:], len(segs) > MAX_POINTS
    if over:  # the MAX_POINTS cut kept the newest: ``from`` is where what's kept starts covering
        out["from"] = max(retained, _covers_from(out, since, step))
    out["truncated"] = bool(cut or over)
    return out


def _covers_from(out, since, step):
    """Where the kept part of a MAX_POINTS-cut answer starts: the first kept bucket's start (its end, on the
    ``since`` grid, less one step), raw point, segment or feed."""
    if "points" in out:
        t = out["points"][0][0]
        return t if step is None else since + (math.ceil((t - since) / step) - 1) * step
    if "segments" in out:
        return out["segments"][0][0]
    return out["feeds"][0][0]


def _still_authorised(install, payload, who, a):
    """After the read: the install re-read, the key's live appliance is the same row and type as ``a``, and
    ``access.visible`` still lets ``who`` read its history."""
    from . import view as projection

    fresh = projection._fresh(install)  # gone, disabled or a retired token raises not_found
    now = _live(Appliance.objects.filter(key=a.key)).values_list("pk", "type").first()
    if now != (a.pk, a.type):
        return False
    return access.visible(fresh, access.HISTORY, Appliance.objects.get(pk=a.pk), principal=who.cls)


#: ``authorize``'s ops: the data a cached answer came from (M8 plan §2.2 H1, §3.4).
AUTHORIZE_OPS = ("view", "view_detail", "history", "changes")


def authorize(install, payload):
    """``appliances.authorize`` (M8 plan §2.2, H1): ``{ticket, vid, op, key?, sensor?}`` -> ``{ok, cls, rev}``.

    The app asks it before serving anything it cached for a browser. It runs the checks the named op runs,
    fresh and in one snapshot, with nothing memoised: the install re-read, the read ticket (``vid``
    included) and its principal, the op's own grant under the guest cap, and the key (and sensor) it names.
    A refusal is the op's own error. ``rev`` is the view revision in the same snapshot: newer than the
    cache entry's means re-fetch."""
    from . import view as projection

    op = payload.get("op")
    if op not in AUTHORIZE_OPS:
        raise _invalid("op must be one of " + ", ".join(AUTHORIZE_OPS))
    if payload.get("ticket") is None:
        raise _invalid("authorize needs a read ticket")
    key = _key(payload) if payload.get("key") is not None else None
    sensor = _shape(ap._name, "sensor id", payload.get("sensor")) if op == "history" else None
    if op in ("history", "changes") and key is None:
        raise _invalid(f"{op} needs a key")
    if op != "history" and payload.get("sensor") is not None:
        raise _invalid("only history takes a sensor")
    with projection.snapshot():
        current = projection.rev()
        fresh = projection._fresh(install)
        who = projection.principal(fresh, payload, _gen(fresh), tile=False)
        if op in ("view_detail", "changes") and not who.detail:
            raise _err("not_admitted", f"{op.replace('_', ' ')} needs an admin's read ticket")
        if key is not None:
            if op == "history":
                a = _live(Appliance.objects.filter(key=key)).first()
                if a is None or not access.visible(fresh, access.HISTORY, a, principal=who.cls):
                    raise _missing()
                contract = contract_of(a)
                if contract is None or sensor not in contract.sensors:
                    raise _err("not_found", "no such sensor")
            elif not projection.viewable(fresh, who, key):
                raise _missing()
    return {"ok": True, "cls": who.cls, "rev": current}


def own_open_commands(install, payload):
    """``appliances.own_open_commands`` (M8 plan §3.2, M10): ``{}`` -> ``{commands: [{command_id, observe_by}]}``,
    this install's own non-final commands of its current token generation, whatever the guest cap. Only
    enough to keep the app awake for them: no key, control, value or principal."""
    if payload:
        raise _invalid("own_open_commands takes no parameters")
    rows = _mine(install).filter(state__in=OPEN).order_by("issued_at")
    return {"commands": [{"command_id": str(c.command_id), "observe_by": _epoch(c.observe_by)} for c in rows]}


#: The feeder's feed sensor and its portions (``pet_feeder/1``): ``changes`` of it answer ``feeds``.
FEED_SENSOR, FEED_PORTIONS = "last_fed_at", "last_fed_portions"


def _bounded(newest_first, cap):
    """At most ``cap`` rows from a newest-first stream, oldest first, as epoch seconds; ``(rows, truncated)``.
    The stream is LIMITed to ``cap + 1`` in SQL, so one more row only says there was more."""
    rows = []
    for at, v in newest_first:
        if len(rows) >= cap:
            return rows[::-1], True
        rows.append((at.timestamp(), v))
    return rows[::-1], False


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

    def credential(self, appliance, now):
        """M8 §2.3.1 step 1, before the request id is looked up: the ticket was verified with the vid of
        its session (``command``), or this is its reason."""
        return self.why

    def caller_id(self):
        return pipeline.caller_digest(self.claim.uid, self.claim.cls, self.claim.vid)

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
        if not access.visible(caller, access.CONTROL, appliance, shares=self.shares, control=self.control,
                              principal=access.control_principal(self.claim.cls)):
            return "not_granted"
        if self.guest and (not access.normal(appliance) or access.guest_control_forbidden(appliance)):
            return "not_granted"  # M8 ruling (a): never a guest's water heater command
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
            # M8 (plan §2.1, H1): a page ticket stands only with the vid of the session it was minted for, from
            # the request's signed identity (SDK 0.67 sends it). A missing or other vid is bad_ticket, never a pass.
            vid = payload.get("vid")
            claim = tickets.verify(ticket, app_id=install.app_id, install_pk=install.pk, generation=gen, key=key,
                                   control=control, value=_normalised(appliance, control, value),
                                   request_id=request_id, vid=vid if isinstance(vid, str) else "")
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
    and still able to command the target, from the locked guest list. The principal is the command's
    (``access.control_principal``): an admin's command lifts the app-level guest cap, as at accept, so
    an app that became usable by guests still sends its admin's command; a guest's, or an app's own, is
    capped. (Reversed from r1 H3/H4, which capped an admin ticket's command too.)"""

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
        return access.visible(_shim(row), access.CONTROL, appliance, shares=self.shares, control=cmd.control,
                              principal=access.control_principal(cmd.principal_class))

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
        if self.guest and access.guest_control_forbidden(appliance):
            return "not_shared", until
        return None, until
