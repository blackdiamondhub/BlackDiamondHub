"""The command pipeline (plan §5.4–§5.7): accept, translate, claim, the final check and the handoff.

- :func:`accept` (a hub view, later the broker op): validate, request id, then under the appliance's lock
  and its epoch row ``FOR SHARE``: policy, class quota, capture ``binding_gen``/``auth_epoch``, the
  intent, ``Command(accepted)``. Returns at once: "accepted, then pushed"; nothing waits on a device.
- :func:`dispatch` (the dispatcher thread, in the worker's process): the translate stage with no DB
  lock, the claim (txn A, an attempt row reserves the cap), then the final check (txn B) that grants
  the command's one write permit and hands the write to the transport, all under the appliance's lock.
- :func:`startup_sweep`: attempts left ``claimed``/``sending`` by a crash become ``uncertain``, keep
  their reservation and are never sent again. :func:`sweep`: deadlines, expiry, pruning, orphans.

The dispatcher only ever sends for an attempt it created in this process; nothing re-sends old rows.
"""
import logging
import threading
import time
import uuid
from datetime import timedelta

from django.db import DatabaseError, IntegrityError, transaction
from django.utils import timezone

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap

from ..models import (Appliance, Binding, Command, CommandAttempt, CommandRequest, ControlApproval,
                      ControlOverride, Intent, Mapping)
from . import epoch, policy, rate
from .common import (ACCEPTED, ADMIN, CLAIMED, DISPATCHED, FAILED, INHUB, INTENT_FOR, NOT_SENT, OPEN, OUTSTANDING,
                     REFUSED, REQUEST_FOR, SEND_WITHIN, SENDING, SENT, UNCERTAIN, contract_of, payload_digest)
from .transport import NotSent

log = logging.getLogger(__name__)

KEEP_COMMANDS = timedelta(days=180)
MAX_DEADLINE = timedelta(seconds=60)


def _lock_appliance(pk):
    return Appliance.objects.select_for_update(of=("self",)).filter(pk=pk).first()


def _observe_within(ctl):
    return timedelta(seconds=int(((ctl.observe or {}).get("within") or 60) if ctl is not None else 60))


# -- settling --------------------------------------------------------------------------------------------

def settle(cmd_id, state, reason="", now=None, value_observed=None, observed_at=None):
    """Make a command final, once (a final state is never rewritten). In a transaction under the
    appliance's lock. Returns whether it changed."""
    now = now or timezone.now()
    fields = {"state": state, "reason": reason or "", "settled_at": now}
    if value_observed is not None:
        fields.update(value_observed=value_observed, observed_at=observed_at or now)
    changed = bool(Command.objects.filter(pk=cmd_id, settled_at__isnull=True).update(**fields))
    if changed and state != "observed":
        # The intent it made stands only for a change the device took.
        Intent.objects.filter(command_id=cmd_id, ended_at__isnull=True).update(ended_at=now, ended_how="not_set")
    return changed


def _can_refuse(cmd_id):
    """Refused promises nothing was sent: never once an attempt was sent or may have been (§5.5)."""
    return not CommandAttempt.objects.filter(command_id=cmd_id, outcome__in=(SENT, UNCERTAIN)).exists()


def _refuse(cmd_id, reason, now=None):
    if _can_refuse(cmd_id):
        return settle(cmd_id, REFUSED, reason, now)
    return False


# -- accept ----------------------------------------------------------------------------------------------

class _Reused:
    """A request id reused for another payload: refused, nothing stored."""

    command_id = None
    state = REFUSED
    reason = "request_id_reused"
    value_observed = None
    settled_at = None
    issued_at = None


def accept(appliance, control, value, *, user=None, principal_class=ADMIN, via="screen", origin="ui",
           request_id=None, scope=None, force=False, label="", install_id=None, app_id="", deadline_s=None,
           confirmation_id=None, ticket_hash="", correlation_id=None, now=None):
    """Accept a command; returns the :class:`~appliances.models.Command` (a refused one too). The same
    (scope, request_id) with the same payload returns the first command, never a second."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    pre = None
    try:
        if contract is None:
            raise contracts.CommandError("unknown_control", "no contract")
        value = contracts.check_command(contract, control, value)
    except contracts.CommandError as exc:
        pre = exc.reason
    if force and principal_class != ADMIN:
        force = False
    if scope is None and user is not None and request_id:
        scope = f"ui:{user.pk}"
    digest = payload_digest(appliance.key, control, value, force)
    deadline = SEND_WITHIN if not deadline_s else min(timedelta(seconds=float(deadline_s)), MAX_DEADLINE)
    for _try in range(2):
        try:
            with transaction.atomic():
                return _accept_locked(appliance, contract, ctl, control, value, pre, digest, deadline,
                                      user=user, principal_class=principal_class, via=via, origin=origin,
                                      request_id=request_id, scope=scope, force=force, label=label,
                                      install_id=install_id, app_id=app_id, confirmation_id=confirmation_id,
                                      ticket_hash=ticket_hash, correlation_id=correlation_id, now=now)
        except IntegrityError:
            if not (scope and request_id) or _try:
                raise
            # A concurrent submit with the same request id won: the next round returns its command.
    raise AssertionError("unreachable")


def _accept_locked(appliance, contract, ctl, control, value, pre, digest, deadline, *, user, principal_class, via,
                   origin, request_id, scope, force, label, install_id, app_id, confirmation_id, ticket_hash,
                   correlation_id, now):
    if _lock_appliance(appliance.pk) is None:
        raise Appliance.DoesNotExist(appliance.pk)
    now = now or timezone.now()
    if scope and request_id:
        req = CommandRequest.objects.filter(scope=scope, request_id=request_id).select_related("command").first()
        if req is not None and req.expires > now:
            return req.command if req.payload_digest == digest else _Reused()
        if req is not None:
            req.delete()
    gen, ep = epoch.share(appliance.pk)
    mapping = Mapping.objects.filter(appliance_id=appliance.pk).first()
    send_by = now + deadline
    cmd = Command(
        command_id=uuid.uuid4(), correlation_id=correlation_id or uuid.uuid4(), appliance_id=appliance.pk,
        binding_id=gen, install_id=install_id, app_id=app_id or "",
        mapping_version=mapping.version if mapping is not None else 0,
        contract=contract.id if contract is not None else appliance.type, control=control, value=value,
        kind=ctl.kind if ctl is not None else "state", principal_class=principal_class, via=via,
        user_id=getattr(user, "pk", None), label=(label or "")[:80], origin=origin,
        confirmation_id=confirmation_id, binding_gen=gen or 0, auth_epoch=ep if ep is not None else -1,
        ticket_hash=ticket_hash or "", forced=bool(force), transport=INHUB, state=ACCEPTED, issued_at=now,
        send_by=send_by, observe_by=send_by + _observe_within(ctl))
    reasons = [pre] if pre else []
    if not reasons:
        if gen is None:
            reasons.append("no_connector")
        elif ep is None:
            reasons.append("authority_changed")
        else:
            reasons += policy.failures(cmd, ctl, captured=False, now=now)
    if not reasons and not force:
        ok, _nxt = rate.class_quota(appliance.pk, control, ctl, principal_class, now)
        if not ok:
            reasons.append("rate_limited")
    if not reasons:
        ok, _until = rate.caps(appliance.pk, control, ctl, contract, now)
        if not ok:
            reasons.append("cap_reached")
    if reasons:
        cmd.state, cmd.reason, cmd.settled_at = REFUSED, policy.first(reasons), now
    cmd.save(force_insert=True)
    if scope and request_id:
        CommandRequest.objects.create(scope=scope, request_id=request_id, payload_digest=digest, command=cmd,
                                      expires=now + REQUEST_FOR)
    if cmd.state == ACCEPTED:
        if cmd.kind == "state":
            Intent.objects.filter(appliance_id=appliance.pk, control=control, ended_at__isnull=True).update(
                ended_at=now, ended_how="replaced")
            Intent.objects.create(appliance_id=appliance.pk, control=control, value=value, source=principal_class,
                                  label=cmd.label, start=now, until=now + INTENT_FOR, command=cmd)
        if principal_class == ADMIN:
            ControlOverride.objects.filter(appliance_id=appliance.pk, control=control, cleared_at__isnull=True).update(
                cleared_at=now, cleared_by_id=cmd.user_id, cleared_how=ControlOverride.ADMIN_COMMAND)
        transaction.on_commit(wake)
    return cmd


# -- dispatch --------------------------------------------------------------------------------------------

def _authority(cmd, reason):
    """A failure while the captured authority changed reports ``authority_changed`` (§5.4.5)."""
    if epoch.current(cmd.appliance_id) != (cmd.binding_gen, cmd.auth_epoch):
        return "authority_changed"
    return reason


def _fresh(cmd_id):
    return Command.objects.filter(pk=cmd_id).first()


def _checks(cmd, ctl, contract, t, served, role, transport, now, exclude=None):
    from .. import bindings

    reasons = policy.failures(cmd, ctl, transport=transport.name, role=role, now=now)
    if not bindings.still(t) or not bindings.served_ok(t.binding, served):
        reasons.append("connector_changed")
    ok, _until = rate.caps(cmd.appliance_id, cmd.control, ctl, contract, now, exclude=exclude)
    if not ok:
        reasons.append("cap_reached")
    return reasons


def dispatch(command_id, transport=None):
    """Send one accepted command (plan §5.4 steps 2–4). Returns the attempt, or None."""
    from broker.models import AppInstall

    from .. import bindings, connector

    transport = transport or default_transport()
    cmd = _fresh(command_id)
    if cmd is None or cmd.state != ACCEPTED or cmd.transport != transport.name or cmd.attempts.exists():
        return None
    appliance = Appliance.objects.filter(pk=cmd.appliance_id).first()
    if appliance is None:
        return None
    contract = contract_of(appliance)
    ctl = contract.controls.get(cmd.control) if contract is not None else None

    # 2. The translate stage: no DB lock.
    served, translated, t = [], None, None
    try:
        binding = Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True).first()
        install = AppInstall.objects.filter(pk=binding.install_id).first() if binding is not None else None
        if install is None:
            raise NotSent("no_connector")
        t = bindings.capture(install, appliance.key)
        if t is None:
            raise NotSent("connector_changed")
        mapping = Mapping.objects.filter(appliance_id=appliance.pk).first()
        spec = ap.MappingSpec.from_dict(mapping.spec)
        snapshot = transport.snapshot(appliance.pk, t)
        if snapshot is None:
            raise NotSent("not_ready", "no readings on this link yet")
        with connector.answered_by() as served:
            commands = connector.translate(appliance, install, cmd.control, cmd.value, snapshot, spec, t.image)
        translated = transport.prepare(appliance.pk, t, commands, time.time())
    except NotSent as exc:
        reason = exc.reason
    except connector.ConnectorMissing:
        reason = "no_connector"
    except ap.CommandError as exc:
        reason = exc.reason if exc.reason in ("invalid_value", "not_ready") else "invalid_translation"
    except ValueError:
        reason = "invalid_translation"
    except connector.ConnectorError:
        reason = "not_ready"
    else:
        reason = None
    if reason is not None:
        with transaction.atomic():
            _lock_appliance(cmd.appliance_id)
            _refuse(cmd.pk, _authority(cmd, reason))
        return None

    # 3. The claim (txn A): the reservation.
    with transaction.atomic():
        _lock_appliance(cmd.appliance_id)
        cmd = _fresh(command_id)
        if cmd is None or cmd.state != ACCEPTED:
            return None
        now = timezone.now()
        reasons = _checks(cmd, ctl, contract, t, served, translated.role, transport, now)
        if reasons:
            _refuse(cmd.pk, policy.first(reasons), now)
            return None
        n = (cmd.attempts.order_by("-n").values_list("n", flat=True).first() or 0) + 1
        attempt = CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=n, binding_id=t.binding, mapping_version=t.version,
            image=t.image or "", served=[list(s) if s else None for s in served], transport=transport.name,
            role=translated.role, outcome=CLAIMED, claimed_at=now, send_by=cmd.send_by)

    return final_check(attempt.pk, cmd, ctl, contract, t, served, translated, transport)


def final_check(attempt_id, cmd, ctl, contract, t, served, translated, transport):
    """Step 4 (txn B): re-check everything, take the write permit, hand the write over. Returns the
    attempt as it ended."""
    sent = None
    try:
        with transaction.atomic():
            _lock_appliance(cmd.appliance_id)
            cmd = _fresh(cmd.pk)
            attempt = CommandAttempt.objects.get(pk=attempt_id)
            now = timezone.now()
            if cmd.state != ACCEPTED:
                _attempt(attempt, NOT_SENT, "superseded" if cmd.reason == "superseded" else "stale_attempt")
                return attempt
            reasons = _checks(cmd, ctl, contract, t, served, translated.role, transport, now, exclude=attempt.pk)
            if reasons:
                reason = policy.first(reasons)
                _attempt(attempt, NOT_SENT, reason)
                _refuse(cmd.pk, reason, now)
                return attempt
            _attempt(attempt, SENDING, preflight_at=now)
            if not Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                    permit_attempt=attempt.pk, permitted_at=now):
                _attempt(attempt, NOT_SENT, "already_permitted")
                return attempt
            try:
                sent = transport.send(cmd.appliance_id, t, translated, cmd.send_by.timestamp())
            except NotSent as exc:
                _attempt(attempt, NOT_SENT, exc.reason)
                _refuse(cmd.pk, exc.reason, now)
                return attempt
            except Exception:  # noqa: BLE001 - it may have left: open until observed or timed out (S16.5)
                log.exception("appliance command %s: send failed after it may have left", cmd.pk)
                _attempt(attempt, UNCERTAIN, "send_error")
                return attempt
            now = timezone.now()
            _attempt(attempt, SENT, sent_at=now, link_session=sent.session, seq_at_send=sent.seq, host=sent.host)
            Command.objects.filter(pk=cmd.pk, state=ACCEPTED).update(state=DISPATCHED, dispatched_at=now)
            supersede(cmd, now)
            return attempt
    except DatabaseError:
        if sent is None:
            raise
        # The write happened but txn B didn't commit: record it as possibly sent (never sent again).
        log.exception("appliance command %s: sent, but recording it failed", cmd.pk)
        with transaction.atomic():
            _lock_appliance(cmd.appliance_id)
            CommandAttempt.objects.filter(pk=attempt_id).update(outcome=UNCERTAIN, preflight_at=timezone.now())
            Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                permit_attempt=attempt_id, permitted_at=timezone.now())
        return CommandAttempt.objects.get(pk=attempt_id)


def _attempt(attempt, outcome, reason="", **fields):
    attempt.outcome = outcome
    if reason:
        attempt.reason = reason
    for k, v in fields.items():
        setattr(attempt, k, v)
    attempt.save(update_fields=["outcome", "reason", *fields])


def supersede(cmd, now):
    """Newest wins: every earlier open command on the control ends ``failed(superseded)`` (§5.6). One
    still being dispatched sees that in its final check and sends nothing."""
    earlier = (Command.objects.filter(appliance_id=cmd.appliance_id, control=cmd.control, state__in=OPEN,
                                      issued_at__lte=cmd.issued_at)
               .exclude(pk=cmd.pk).values_list("pk", flat=True))
    for pk in list(earlier):
        settle(pk, FAILED, "superseded", now)


# -- sweeps ----------------------------------------------------------------------------------------------

def startup_sweep():
    """At process start, before the dispatcher runs: a ``claimed``/``sending`` attempt may have been
    sent by the process that died. It becomes ``uncertain``, keeps its reservation and is never sent
    again; its command stays open until observed or timed out (S16.5)."""
    with transaction.atomic():
        return CommandAttempt.objects.filter(outcome__in=OUTSTANDING).update(outcome=UNCERTAIN)


def sweep(now=None):
    """Each tick: accepted commands nothing picked up by their deadline, readback expiry, pruning."""
    from . import observe

    now = now or timezone.now()
    stuck = (Command.objects.filter(state=ACCEPTED, send_by__lt=now - timedelta(seconds=5), attempts__isnull=True)
             .values_list("pk", "appliance_id"))
    for pk, appliance_pk in list(stuck):
        with transaction.atomic():
            _lock_appliance(appliance_pk)
            if not CommandAttempt.objects.filter(command_id=pk).exists():
                _refuse(pk, "deadline", now)
    observe.expire(now)
    CommandRequest.objects.filter(expires__lt=now).delete()
    Intent.objects.filter(ended_at__isnull=True, until__lt=now).update(ended_at=now, ended_how="expired")
    old = Command.objects.filter(issued_at__lt=now - KEEP_COMMANDS).exclude(state__in=OPEN)
    if old.exists():
        old.delete()
    sweep_orphans()


def sweep_orphans():
    """Rows of appliances the previous image deleted without knowing these tables (rollback rule)."""
    live = Appliance.objects.values("pk")
    for model in (Command, ControlApproval, Intent, ControlOverride):
        orphans = model.objects.exclude(appliance_id__in=live)
        if orphans.exists():
            orphans.delete()


# -- the dispatcher thread -------------------------------------------------------------------------------

_transport = None
_dispatcher = None
_wake = threading.Event()


def default_transport():
    global _transport
    if _transport is None:
        from .. import worker
        from .transport import InHubEsphome

        _transport = InHubEsphome(worker.runner_for)
    return _transport


def wake():
    _wake.set()


def _pending():
    return list(Command.objects.filter(state=ACCEPTED, transport=INHUB, attempts__isnull=True,
                                       send_by__gt=timezone.now()).order_by("issued_at").values_list("pk", flat=True))


def _run():
    from django.db import close_old_connections

    while True:
        _wake.wait(2.0)
        _wake.clear()
        try:
            for pk in _pending():
                try:
                    dispatch(pk)
                except Exception:  # noqa: BLE001 - one command never stops the others
                    log.exception("appliance command %s: dispatch failed", pk)
        except Exception:  # noqa: BLE001
            log.exception("appliance commands: dispatcher loop failed")
        finally:
            close_old_connections()


def start():
    """Start the dispatcher (once, in the worker's process), after the startup sweep."""
    global _dispatcher
    if _dispatcher is not None:
        return
    try:
        n = startup_sweep()
        if n:
            log.warning("appliance commands: %d attempts were in flight at the last stop; kept as uncertain", n)
    except Exception:  # noqa: BLE001
        log.exception("appliance commands: startup sweep failed")
    _dispatcher = threading.Thread(target=_run, name="appliance-commands", daemon=True)
    _dispatcher.start()
