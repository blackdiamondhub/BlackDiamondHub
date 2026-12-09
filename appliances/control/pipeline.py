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
from django.db.models import Q
from django.utils import timezone

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap

from ..models import (Appliance, Binding, Command, CommandAttempt, CommandRequest, ControlApproval,
                      ControlOverride, Intent, Mapping)
from . import epoch, policy, push, rate
from .common import (ACCEPTED, ADMIN, CLAIMED, DISPATCHED, EXECUTE, FAILED, INHUB, INTENT_FOR, NOT_SENT, OPEN,
                     OUTSTANDING, REFUSED, REQUEST_FOR, SEND_WITHIN, SENDING, SENT, UNCERTAIN, authority_digest,
                     contract_of, payload_digest, transport_for)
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
    if changed:
        # The principal behind it is no longer needed: a final command is never re-checked.
        Command.objects.filter(pk=cmd_id).exclude(principal_ref="").update(principal_ref="")
        push.changed(cmd_id)
    if changed and state not in ("observed", "confirmed"):
        # The intent it made stands only for a change the device took (or its app confirmed, §13.2).
        Intent.objects.filter(command_id=cmd_id, ended_at__isnull=True).update(ended_at=now, ended_how="not_set")
    return changed


def _can_refuse(cmd_id):
    """Refused promises nothing was sent: only while every attempt ended ``not_sent`` (§5.5). A claim
    still open (``claimed``/``sending``, also one whose txn B rolled back after a write) blocks it."""
    return not CommandAttempt.objects.filter(command_id=cmd_id).exclude(outcome=NOT_SENT).exists()


def _refuse(cmd_id, reason, now=None):
    if _can_refuse(cmd_id):
        return settle(cmd_id, REFUSED, reason, now)
    return False


# -- accept ----------------------------------------------------------------------------------------------

def _descriptor(contract, raw):
    """The appliance's stored descriptor checked against ``contract`` (``ap.describe``), or None when it
    has none. One that no longer fits its contract refuses every command (``invalid_value``): fail closed."""
    if not raw:
        return None
    try:
        return contracts.check_descriptor(contract, raw)
    except ValueError:
        raise contracts.CommandError("invalid_value", "its descriptor doesn't fit its contract") from None


def value_reason(contract, control, value, descriptor):
    """Why ``value`` can't be sent for ``control`` now, given the appliance's stored ``descriptor`` (the
    dynamic values and narrowed ranges its connector reported), or "". Every stage that may lead to a
    write checks this under the appliance's lock: accept, the claim, the final check, the connector's
    preflight."""
    if contract is None:
        return "unknown_control"
    try:
        contracts.check_command(contract, control, value, _descriptor(contract, descriptor))
    except contracts.CommandError as exc:
        return exc.reason
    return ""


class _Reused:
    """A request id reused for another payload: refused, nothing stored."""

    command_id = None
    state = REFUSED
    reason = "request_id_reused"
    value_observed = None
    settled_at = None
    issued_at = None

    def __init__(self, reason=None, now=None):
        if reason:
            self.reason = reason
        self.settled_at = self.issued_at = now


def unrecorded(reason, now=None):
    """A refusal that isn't recorded under its request id (plan §5: ``needs_ticket``, ``bad_ticket``,
    ``not_granted``): a retry is evaluated afresh."""
    return _Reused(reason, now or timezone.now())


def caller_digest(uid, cls, vid):
    """M8 §2.3.1: whose a request id's receipt is, SHA-256 of ``(uid, cls, vid)``. Only the same caller is
    replayed its recorded result."""
    import hashlib
    import json

    raw = json.dumps([uid, cls, vid or ""], separators=(",", ":"))
    return hashlib.sha256(raw.encode()).hexdigest()


class Restart(Exception):
    """Raised by a gate inside the accept transaction: roll it back and run it once more."""


def accept(appliance, control, value, *, user=None, principal_class=ADMIN, via="screen", origin="ui",
           request_id=None, scope=None, force=False, label="", install_id=None, app_id="", deadline_s=None,
           confirmation_id=None, ticket_hash="", correlation_id=None, override_how=None, now=None, gate=None):
    """Accept a command; returns the :class:`~appliances.models.Command` (a refused one too). The same
    (scope, request_id) with the same payload returns the first command, never a second.

    ``gate`` (the broker's ``appliances.command``, plan §5): an object whose ``before(appliance)`` takes
    the locks that come before the appliance's, ``credential(appliance, now)`` checks the ticket and its session before
    the request id is looked up, ``caller_id()`` names who a receipt belongs to (only that caller is replayed
    it, M8 §2.3.1), ``check(appliance, value, now)`` verifies and spends the ticket after the replay lookup
    (a reason either returns is refused and not recorded), ``fields()`` adds
    to the command and ``recorded(appliance)`` lists refusals that are recorded. It may raise
    :class:`Restart` once."""
    contract = contract_of(appliance)
    ctl = contract.controls.get(control) if contract is not None else None
    pre = None
    try:
        if contract is None:
            raise contracts.CommandError("unknown_control", "no contract")
        descriptor = _descriptor(contract, Appliance.objects.filter(pk=appliance.pk)
                                 .values_list("descriptor", flat=True).first())
        value = contracts.check_command(contract, control, value, descriptor)
    except contracts.CommandError as exc:
        pre = exc.reason
    if force and principal_class != ADMIN:
        force = False
    if scope is None and user is not None and request_id:
        scope = f"ui:{user.pk}"
    digest = payload_digest(appliance.key, control, value, force)
    deadline = SEND_WITHIN if not deadline_s else min(timedelta(seconds=float(deadline_s)), MAX_DEADLINE)
    retried = restarted = False
    while True:
        try:
            with transaction.atomic():
                cmd = _accept_locked(appliance, contract, ctl, control, value, pre, digest, deadline,
                                     user=user, principal_class=principal_class, via=via, origin=origin,
                                     request_id=request_id, scope=scope, force=force, label=label,
                                     install_id=install_id, app_id=app_id, confirmation_id=confirmation_id,
                                     ticket_hash=ticket_hash, correlation_id=correlation_id,
                                     override_how=override_how, now=now, gate=gate)
            if scope and request_id:
                cmd.request_id = request_id  # echoed in the result (results.to_dict)
            return cmd
        except Restart:
            if restarted:
                raise
            restarted = True
            if gate is not None:
                gate.restarted = True
        except IntegrityError:
            if not (scope and request_id) or retried:
                raise
            retried = True
            # A concurrent submit with the same request id (or ticket) won: the next round returns its command.


def _accept_locked(appliance, contract, ctl, control, value, pre, digest, deadline, *, user, principal_class, via,
                   origin, request_id, scope, force, label, install_id, app_id, confirmation_id, ticket_hash,
                   correlation_id, override_how, now, gate=None):
    if gate is not None:
        gate.before(appliance)
    locked = _lock_appliance(appliance.pk)
    if locked is None:
        raise Appliance.DoesNotExist(appliance.pk)
    # r2 (a): the contract again, under the appliance's lock, the same fence as the binding generation and
    # auth epoch captured below. Admission (bindings.lock_identity) and every rebind lock the appliance and
    # bump its epoch, so the contract read here is the one that generation and epoch were current with;
    # the one read before the lock may be another build's.
    # M5 H2: the transport, from the appliance's binding under its lock (one server-side rule, §1). An
    # execute appliance's contract is the admitted effective one with no base fallback (fails closed),
    # and its authority digest is captured with the command.
    transport = transport_for(locked)
    authority = ""
    if transport == EXECUTE:
        from . import execute_path

        contract = execute_path.effective_contract(locked)
        authority = authority_digest(contract) if contract is not None else ""
    else:
        contract = contract_of(locked)
    ctl = contract.controls.get(control) if contract is not None else None
    if not pre:
        # Again under the lock: the contract and the descriptor may have changed since accept read them.
        pre = value_reason(contract, control, value, locked.descriptor) or None
    # §13.5: how an execute command settles, frozen from this same contract snapshot under the lock.
    klass, rule, within = "", None, _observe_within(ctl)
    if transport == EXECUTE and ctl is not None:
        from .common import NO_SENSOR, SettleClassError, freeze_rule, settle_class
        from .execute_path import PREFLIGHT_TIMEOUT, SWEEP_MARGIN

        try:
            klass, rule = settle_class(ctl), freeze_rule(ctl)
        except SettleClassError:
            klass, pre = "", pre or "unknown_control"  # validation should have refused it: fail closed
        if klass == NO_SENSOR:
            # Nothing to observe: it ends once the sweep has resolved its attempt (§13.2).
            within = PREFLIGHT_TIMEOUT + SWEEP_MARGIN
    now = now or timezone.now()
    caller = ""
    if gate is not None:
        # M8 §2.3.1 step 1: the credential (the ticket, its binding and its session's vid) before ANY lookup
        # of the request id, so a call that can't prove its session never learns another's receipt.
        bad = gate.credential(appliance, now)
        if bad:
            return unrecorded(bad, now)
        caller = gate.caller_id()
    if scope and request_id:
        req = CommandRequest.objects.filter(scope=scope, request_id=request_id).select_related("command").first()
        if req is not None and req.expires > now:
            if req.payload_digest != digest:
                return _Reused()
            if gate is not None and (not req.caller or req.caller != caller):
                # §2.3.1: another caller (another session of the same install, same user and role included),
                # or a row from before callers were stored: request_id_reused, never the prior result.
                return _Reused(now=now)
            # The recorded outcome, accepted or refused, marked as the replay of this request id: the SDK
            # client settles a retry after a maybe-sent attempt only on this marker (0.66 client.command).
            cmd = req.command
            if gate is not None and cmd.install_gen != gate.install.auth[0]:
                # r1 M5: another token generation of the install (a reinstall, a rotation) reuses the id:
                # deduped, but the earlier generation's result is not its to see.
                return _Reused(now=now)
            cmd.replayed = True
            return cmd
        if req is not None:
            req.delete()
    gen, ep = epoch.share(appliance.pk)
    if gate is not None:
        bad = gate.check(appliance, value, now)
        if bad:
            return unrecorded(bad, now)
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
        ticket_hash=ticket_hash or "", forced=bool(force), transport=transport or INHUB, authority=authority,
        settle_class=klass, observe_rule=rule,
        state=ACCEPTED, issued_at=now, send_by=send_by, observe_by=send_by + within)
    if gate is not None:
        for field, v in gate.fields().items():
            setattr(cmd, field, v)
    reasons = list(gate.recorded(appliance)) if gate is not None else []
    if pre:
        reasons.append(pre)
    if not reasons:
        if gen is None:
            reasons.append("no_connector")
        elif ep is None:
            reasons.append("authority_changed")
        elif transport is None:
            reasons.append("source_unavailable")  # bound, but neither an in-hub source nor an execute connector
        elif transport == EXECUTE and contract is None:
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
        if cmd.reason == "writes_disabled" and transport == EXECUTE:
            from . import quiesce

            if quiesce.is_paused():
                cmd.cause = quiesce.PAUSED  # §11 / P1: the result says "paused" to clients that know it
        cmd.principal_ref = ""  # r1 M6: settled at once, so nothing needs the session again
    cmd.save(force_insert=True)
    if scope and request_id:
        # Refused commands are recorded too, so a retry gets the original refusal back, not a fresh check.
        CommandRequest.objects.create(scope=scope, request_id=request_id, payload_digest=digest, command=cmd,
                                      caller=caller, expires=now + REQUEST_FOR)
    if cmd.state == ACCEPTED:
        if cmd.kind == "state":
            Intent.objects.filter(appliance_id=appliance.pk, control=control, ended_at__isnull=True).update(
                ended_at=now, ended_how="replaced")
            Intent.objects.create(appliance_id=appliance.pk, control=control, value=value, source=principal_class,
                                  label=cmd.label, start=now, until=now + INTENT_FOR, command=cmd)
        if principal_class == ADMIN:
            ControlOverride.objects.filter(appliance_id=appliance.pk, control=control, cleared_at__isnull=True).update(
                cleared_at=now, cleared_by_id=cmd.user_id, cleared_how=override_how or ControlOverride.ADMIN_COMMAND)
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

    # The contract, read here under the appliance's lock the caller holds (r2 (a)), never the one the
    # caller read before it: one that another build's admission or a rebind changed since the command was
    # accepted (or since dispatch read it) is never the one checked. ``ctl``/``contract`` passed in are
    # ignored for every check.
    row = Appliance.objects.filter(pk=cmd.appliance_id).only("pk", "type", "descriptor").first()
    contract = contract_of(row) if row is not None else None
    ctl = contract.controls.get(cmd.control) if contract is not None else None
    reasons = policy.failures(cmd, ctl, transport=transport.name, role=role, now=now)
    if row is None or transport_for(row) != transport.name or cmd.transport != transport.name:
        reasons.append("authority_changed")  # one server-side transport rule at every stage (§1)
    if contract is None or contract.id != cmd.contract:
        reasons.append("authority_changed")
    if not bindings.still(t) or not bindings.served_ok(t.binding, served):
        reasons.append("connector_changed")
    # The value against the appliance's latest descriptor: a range the connector narrowed after the
    # command was accepted refuses it here, before any write.
    descriptor = row.descriptor if row is not None else None
    why = value_reason(contract, cmd.control, cmd.value, descriptor)
    if why:
        reasons.append(why)
    ok, _until = rate.caps(cmd.appliance_id, cmd.control, ctl, contract, now, exclude=exclude)
    if not ok:
        reasons.append("cap_reached")
    return reasons


def dispatch(command_id, transport=None):
    """Send one accepted command (plan §5.4 steps 2–4). Returns the attempt, or None."""
    from broker.models import AppInstall

    from .. import bindings, connector

    cmd = _fresh(command_id)
    if cmd is None or cmd.state != ACCEPTED or cmd.attempts.exists():
        return None
    transport = transport or transport_named(cmd.transport)
    if transport is None or cmd.transport != transport.name:
        return None
    if transport.name == EXECUTE:
        from . import execute_path

        return execute_path.dispatch(cmd, transport)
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
            # The connector fence (disabled, held, stopped, failed, mid-update) reports why; a connector
            # that is running and admitted yet gave no ticket changed under us.
            raise NotSent(bindings.fence(install) or "connector_changed")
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

    # 3. The claim (txn A): the reservation. One in-hub claim per command, ever: checked here under the
    # appliance's lock (and by the attempt_inhub_once constraint), so no second dispatcher can claim,
    # whatever happened to the first one's txn B.
    with transaction.atomic():
        _lock_appliance(cmd.appliance_id)
        cmd = _fresh(command_id)
        if cmd is None or cmd.state != ACCEPTED or cmd.attempts.exists():
            return None
        now = timezone.now()
        reasons = _checks(cmd, ctl, contract, t, served, translated.role, transport, now)
        if reasons:
            _refuse(cmd.pk, policy.first(reasons), now)
            return None
        attempt = CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=t.binding, mapping_version=t.version,
            image=t.image or "", served=[list(s) if s else None for s in served], transport=transport.name,
            role=translated.role, outcome=CLAIMED, claimed_at=now, send_by=cmd.send_by)

    return final_check(attempt.pk, cmd, ctl, contract, t, served, translated, transport)


def final_check(attempt_id, cmd, ctl, contract, t, served, translated, transport):
    """Step 4 (txn B): re-check everything, take the write permit, hand the write over. Returns the
    attempt as it ended (None if ``attempt_id`` isn't the command's current claim).

    Once the transport was asked to write (``left``), nothing may undo that: if txn B doesn't commit,
    a repair transaction records the attempt ``uncertain`` with the permit. If the repair fails too,
    the claim stays open: it is never re-claimed or re-sent, it blocks ``refused``, and the next
    start's sweep makes it uncertain."""
    from . import consumer

    left = False
    principal = consumer.FinalPrincipal.for_command(cmd)  # an app's command: its principal, re-checked below
    try:
        with transaction.atomic():
            if principal is not None:
                principal.before()  # the guest list and the installs come before the appliance (plan §2)
            _lock_appliance(cmd.appliance_id)
            cmd = _fresh(cmd.pk)
            attempt = _current_claim(cmd, attempt_id)
            if attempt is None:
                return None
            now = timezone.now()
            if cmd.state != ACCEPTED:
                _attempt(attempt, NOT_SENT, "superseded" if cmd.reason == "superseded" else "stale_attempt")
                return attempt
            reasons = _checks(cmd, ctl, contract, t, served, translated.role, transport, now, exclude=attempt.pk)
            until = None
            if not reasons and principal is not None:
                # The person behind it still stands, re-validated under row locks held through the handoff
                # (plan §3), and a guest's command is still shared (§6).
                why, until = principal.check(cmd, now)
                if why:
                    reasons.append(why)
            if reasons:
                reason = policy.first(reasons)
                _attempt(attempt, NOT_SENT, reason)
                _refuse(cmd.pk, reason, now)
                return attempt
            send_by = cmd.send_by
            bound = until is not None and until < send_by
            if bound:
                send_by = until  # the Runner writes no later than the principal stands
            _attempt(attempt, SENDING, preflight_at=now)
            if not Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                    permit_attempt=attempt.pk, permitted_at=now):
                _attempt(attempt, NOT_SENT, "already_permitted")
                return attempt
            left = True
            try:
                sent = transport.send(cmd.appliance_id, t, translated, send_by.timestamp())
            except NotSent as exc:
                left = False
                reason = "authority_changed" if bound and exc.reason == "deadline" else exc.reason
                _attempt(attempt, NOT_SENT, reason)
                _refuse(cmd.pk, reason, now)
                return attempt
            except Exception:  # noqa: BLE001 - it may have left: open until observed or timed out (S16.5)
                log.exception("appliance command %s: send failed after it may have left", cmd.pk)
                _attempt(attempt, UNCERTAIN, "send_error")
                return attempt
            now = timezone.now()
            _attempt(attempt, SENT, sent_at=now, link_session=sent.session, seq_at_send=sent.seq, host=sent.host)
            Command.objects.filter(pk=cmd.pk, state=ACCEPTED).update(state=DISPATCHED, dispatched_at=now)
            push.changed(cmd.pk)
            supersede(cmd, now)
            return attempt
    except DatabaseError:
        if not left:
            raise
        # The write was handed over but txn B didn't commit: record it as possibly sent (never sent again).
        log.exception("appliance command %s: sent, but recording it failed", cmd.pk)
        with transaction.atomic():
            _lock_appliance(cmd.appliance_id)
            CommandAttempt.objects.filter(pk=attempt_id, outcome__in=OUTSTANDING).update(
                outcome=UNCERTAIN, preflight_at=timezone.now())
            Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=True).update(
                permit_attempt=attempt_id, permitted_at=timezone.now())
        return CommandAttempt.objects.get(pk=attempt_id)


def _current_claim(cmd, attempt_id):
    """``attempt_id`` if it is ``cmd``'s newest attempt and still ``claimed``, else None. Read under the
    appliance's lock, which every write of a command's attempts holds (no row lock: the attempt comes
    after the binding in the lock order, and _checks locks the binding next)."""
    if cmd is None:
        return None
    newest = CommandAttempt.objects.filter(command_id=cmd.pk).order_by("-n").first()
    if newest is None or newest.pk != attempt_id or newest.outcome != CLAIMED:
        return None
    return newest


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
                                      settled_at__isnull=True, issued_at__lte=cmd.issued_at)
               .exclude(pk=cmd.pk).values_list("pk", flat=True))
    for pk in list(earlier):
        settle(pk, FAILED, "superseded", now)


# -- sweeps ----------------------------------------------------------------------------------------------

def startup_sweep():
    """At process start, before the dispatcher runs: a ``claimed``/``sending`` attempt may have been
    sent by the process that died. It becomes ``uncertain``, keeps its reservation and is never sent
    again; its command stays open until observed or timed out (S16.5)."""
    from . import execute_path

    with transaction.atomic():
        n = CommandAttempt.objects.filter(outcome__in=OUTSTANDING).exclude(transport=EXECUTE).update(
            outcome=UNCERTAIN)
    # Execute attempts (M5 H2 §3.4): only an earlier boot's, by whether a permit was issued, then S16.5.
    return n + execute_path.startup_recover()


def _try_lock_appliance(pk):
    """The appliance's row lock, or None when another transaction holds it (or it's gone)."""
    return Appliance.objects.select_for_update(of=("self",), skip_locked=True).filter(pk=pk).first()


def sweep(now=None):
    """Each tick: accepted commands nothing picked up by their deadline, readback expiry, pruning.

    Every write to an appliance's control rows takes that appliance's lock first, like accept and
    dispatch (lock order: appliance, then its control rows). Pruning works one appliance per
    transaction and skips an appliance whose lock is held (a send in progress); the next tick gets it."""
    from . import observe

    now = now or timezone.now()
    stuck = (Command.objects.filter(state=ACCEPTED, send_by__lt=now - timedelta(seconds=5), attempts__isnull=True)
             .values_list("pk", "appliance_id"))
    for pk, appliance_pk in list(stuck):
        with transaction.atomic():
            _lock_appliance(appliance_pk)
            if not CommandAttempt.objects.filter(command_id=pk).exists():
                _refuse(pk, "deadline", now)
    from . import execute_path

    execute_path.sweep(now)  # live execute attempts only once their preflight can no longer get a permit
    observe.expire(now)
    CommandRequest.objects.filter(expires__lt=now).delete()  # keyed by request, no appliance rows
    from broker.models import TicketUse

    TicketUse.objects.filter(expires__lt=now).delete()  # its ticket expired before: it can't come back
    prune(now)
    sweep_orphans()


def prune(now=None):
    """End expired intents and delete settled commands past ``KEEP_COMMANDS``, under each appliance's
    lock in pk order, skipping a locked one. Returns the appliance pks it skipped."""
    now = now or timezone.now()
    ended = Intent.objects.filter(ended_at__isnull=True, until__lt=now)
    old = Command.objects.filter(Q(settled_at__isnull=False) | ~Q(state__in=OPEN), issued_at__lt=now - KEEP_COMMANDS)
    pks = set(ended.values_list("appliance_id", flat=True)) | set(old.values_list("appliance_id", flat=True))
    skipped = []
    for appliance_pk in sorted(pks):
        with transaction.atomic():
            if _try_lock_appliance(appliance_pk) is None:
                skipped.append(appliance_pk)  # held, or deleted (then sweep_orphans)
                continue
            ended.filter(appliance_id=appliance_pk).update(ended_at=now, ended_how="expired")
            mine = old.filter(appliance_id=appliance_pk)
            if mine.exists():
                mine.delete()
    return skipped


def sweep_orphans():
    """Rows of appliances the previous image deleted without knowing these tables (rollback rule)."""
    live = Appliance.objects.values("pk")
    from ..models import AttemptEvidence

    for model in (Command, ControlApproval, Intent, ControlOverride):
        orphans = model.objects.exclude(appliance_id__in=live)
        if orphans.exists():
            orphans.delete()
    # Evidence has no FK: it goes with its command (pruned or orphaned).
    gone = AttemptEvidence.objects.exclude(command_id__in=Command.objects.values("pk"))
    if gone.exists():
        gone.delete()


# -- the dispatcher thread -------------------------------------------------------------------------------

_transports = {}
_dispatcher = None
_wake = threading.Event()


def set_transport(name, transport):
    """Tests: use ``transport`` for commands of ``name`` (None: the default again)."""
    if transport is None:
        _transports.pop(name, None)
    else:
        _transports[name] = transport


def transport_named(name):
    """The transport commands of ``name`` (``Command.transport``) are sent through, or None."""
    t = _transports.get(name)
    if t is None:
        if name == INHUB:
            from .. import worker
            from .transport import InHubEsphome

            t = InHubEsphome(worker.runner_for)
        elif name == EXECUTE:
            from .execute import ExecuteTransport

            t = ExecuteTransport()
        else:
            return None
        _transports[name] = t
    return t


def default_transport():
    """The in-hub transport (kept for callers that predate M5 H2)."""
    return transport_named(INHUB)


def wake():
    _wake.set()


#: Appliances dispatched at once (review r1-3). A connector may take up to its execute timeout (25 s) to
#: answer; one slow appliance must not hold another's command past its send window (15 s). Per appliance
#: there is never more than one dispatch in flight, in ``issued_at`` order.
MAX_PARALLEL = 4
_busy = set()
_busy_lock = threading.Lock()
_pool = None


def _pending():
    """``(command pk, appliance pk)`` of every command waiting to be sent, oldest first."""
    return list(Command.objects.filter(state=ACCEPTED, transport__in=(INHUB, EXECUTE), attempts__isnull=True,
                                       send_by__gt=timezone.now()).order_by("issued_at")
                .values_list("pk", "appliance_id"))


def _dispatch_one(pk, appliance_pk):
    from django.db import close_old_connections

    try:
        dispatch(pk)
    except Exception:  # noqa: BLE001 - one command never stops the others
        log.exception("appliance command %s: dispatch failed", pk)
    finally:
        with _busy_lock:
            _busy.discard(appliance_pk)
        close_old_connections()
        _wake.set()  # that appliance's next command, if any


def _submit_ready(submit):
    """Hand each idle appliance's OLDEST waiting command to ``submit(fn, *args)``: at most one in flight per
    appliance (so its commands go in order), at most ``MAX_PARALLEL`` in all. Returns the pks handed over."""
    seen, handed = set(), []
    for pk, appliance_pk in _pending():
        if appliance_pk in seen:
            continue  # only an appliance's oldest command may go; the rest wait their turn
        seen.add(appliance_pk)
        with _busy_lock:
            if appliance_pk in _busy or len(_busy) >= MAX_PARALLEL:
                continue
            _busy.add(appliance_pk)
        try:
            submit(_dispatch_one, pk, appliance_pk)
        except Exception:  # noqa: BLE001 - e.g. the pool is shutting down
            with _busy_lock:
                _busy.discard(appliance_pk)
            raise
        handed.append(pk)
    return handed


def _run():
    from concurrent.futures import ThreadPoolExecutor

    from django.db import close_old_connections

    global _pool
    _pool = ThreadPoolExecutor(MAX_PARALLEL, thread_name_prefix="appliance-send")
    while True:
        _wake.wait(2.0)
        _wake.clear()
        try:
            _submit_ready(_pool.submit)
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
