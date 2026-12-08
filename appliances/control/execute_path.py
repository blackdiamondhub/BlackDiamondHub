"""The execute branch of dispatch (M5 H2, plan-delta-h2 §3): the connector makes the write.

- **Claim (txn A)**, under the appliance's lock: :func:`execute_check`, the locked ``attempts.exists()``
  check (one claim per command across transports), then the attempt ``claimed``.
- **Hand-off (txn B)**: the principal's locks first (``FinalPrincipal.before()``: the guest list, then the
  caller's and the connector's installs in one pk-ordered lock), then the appliance; :func:`execute_check`
  again; the attempt ``sending``, stamped with this process's :data:`BOOT`. No permit: the connector's
  ``appliances.preflight`` takes it (``connector_ops.preflight``, the same :func:`execute_check`).
- **Send**, outside any transaction (``ExecuteTransport.execute``).
- **Record (txn C)**: :func:`record`. ``accepted`` with this attempt's permit: ``sent``/``dispatched``, then
  :func:`reconcile` from stored evidence. ``accepted`` without it never becomes ``dispatched``. A refusal
  with no permit and no evidence: ``not_sent``. Anything else: ``uncertain``. A late answer for a final
  command records the attempt's outcome only.

Evidence (S16.3): :func:`store_evidence` runs inside ``apply.apply``'s transaction, under the same appliance
lock and binding/token re-check as the report's values (``broker.rpc.appliances_report``).
"""
import logging
import time
import uuid
from datetime import timedelta

from django.db import transaction
from django.utils import timezone

from bdh_sdk import appliances as ap

from ..models import Appliance, AttemptEvidence, Binding, Command, CommandAttempt
from . import policy, push, quiesce, rate
from .common import (ACCEPTED, ATTEMPT_BOUND, CLAIMED, CONFIRMED, DISPATCHED, EXECUTE, NO_SENSOR, NOT_SENT, OBSERVED,
                     OPEN, OUTSTANDING, SENDING, SENT, TIMED_OUT, UNCERTAIN, VALUE_MATCH, authority_digest,
                     rule_matches, transport_for)
from .transport import NotSent

log = logging.getLogger(__name__)

#: This process's boot: stamped on each execute attempt at hand-off. Start-up recovery takes only an
#: earlier boot's ``sending`` attempts (r4): a live dispatcher's attempt is never touched.
BOOT = uuid.uuid4().hex
#: How long a connector's preflight may still be in flight past the attempt's send-by (its HTTP timeout).
PREFLIGHT_TIMEOUT = timedelta(seconds=10)
#: The periodic sweep acts on a live execute attempt only this long past its send-by (plus the timeout).
SWEEP_MARGIN = timedelta(seconds=5)
#: At most this many evidence rows per attempt (a chatty connector can't grow the table).
MAX_EVIDENCE = 20


def effective_contract(appliance):
    """The effective contract (base plus the approved extension for the admitted build), or None. A
    base-type binding is its base. For a binding on an extension (review r1-4):

    - the admitted build declares it, approved: base merged with that extension;
    - the admitted build dropped it and that drop is approved for the build (``registry.admitted_drop``):
      the base type, with the base type's authority and caps (what the admin approved);
    - anything else (declared but not approved, its schema missing, dropped without approval): None, no
      authority. Never a silent base fallback (``registry.get`` answers the base type for reads)."""
    from bdh_sdk import appliance_contracts as contracts

    from .. import registry

    try:
        b = (Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True)
             .select_related("install").first())
        bound = b.contract if b is not None else None
        if bound and contracts.is_extension_id(bound):
            ext = registry._active_extension(appliance)
            if ext is not None:
                return registry._effective(ext) if ext.id == bound else None
            if registry.admitted_drop(b.install, bound):
                return contracts.BASE.get(getattr(appliance, "type", None))
            return None
        return registry.get(appliance)
    except Exception:  # noqa: BLE001 - an unknown or broken registration: no authority
        return None


def _min_send_by(cmd, attempt):
    return min(attempt.send_by, cmd.send_by) if attempt is not None else cmd.send_by


def execute_check(cmd, attempt, locked, held, principal, now, *, exclude=None):
    """Every reason ``cmd`` may not be sent through the connector now (plan §3.2), [] when it may. Called
    with the appliance's lock held (and the principal's locks before it): at the claim (``attempt`` None),
    the hand-off and the connector's preflight, so all three apply one rule.

    ``held``: the binding ticket the caller holds (``bindings.capture``). ``principal``: the command's
    :class:`~.consumer.FinalPrincipal` (None for a command no app submitted)."""
    from .. import bindings
    from . import pipeline

    contract = effective_contract(locked)
    ctl = contract.controls.get(cmd.control) if contract is not None else None
    # 0. The full write policy, the same function accept and the in-hub final check use (r3): overrides,
    # the guest flag, needs_screen, the binding and connector, the execute approval, the quiesce flag, the
    # deadline and (for a command FinalPrincipal doesn't cover) the user re-check.
    reasons = policy.failures(cmd, ctl, transport=EXECUTE, captured=True, now=now)
    # 1. One server-side transport rule.
    if transport_for(locked) != EXECUTE or cmd.transport != EXECUTE or (
            attempt is not None and attempt.transport != EXECUTE):
        reasons.append("authority_changed")
    # 3. The effective contract under the lock: its id and its authority digest (a same-id change counts).
    if contract is None or contract.id != cmd.contract or authority_digest(contract) != cmd.authority:
        reasons.append("authority_changed")
    # 2. The binding and the build the attempt was claimed for.
    if held is None or held.binding != cmd.binding_id or not bindings.still(held):
        reasons.append("connector_changed")
    elif attempt is not None and ((attempt.image or "") != (held.image or "") or attempt.binding_id != held.binding):
        reasons.append("authority_changed")
    # 6. The value against the latest descriptor; the caps (this attempt's own reservation excluded).
    why = pipeline.value_reason(contract, cmd.control, cmd.value, locked.descriptor)
    if why:
        reasons.append(why)
    if ctl is not None:
        ok, _until = rate.caps(cmd.appliance_id, cmd.control, ctl, contract, now, exclude=exclude)
        if not ok:
            reasons.append("cap_reached")
    # 5. The principal, re-checked under the locks before the appliance's; it must stand through send-by.
    if not reasons and principal is not None:
        why, until = principal.check(cmd, now)
        if why:
            reasons.append(why)
        elif until is not None and until < _min_send_by(cmd, attempt):
            reasons.append("authority_changed")
    return reasons


def refuse(cmd, reasons, now):
    """Refuse ``cmd`` with the first of ``reasons`` (nothing was sent). A ``writes_disabled`` while paused
    records the cause, so results say "paused" (§11, P1). Returns the reason."""
    from . import pipeline

    reason = policy.first(reasons)
    if not pipeline._can_refuse(cmd.pk):
        return reason
    if reason == "writes_disabled" and quiesce.is_paused():
        Command.objects.filter(pk=cmd.pk, settled_at__isnull=True).update(cause=quiesce.PAUSED)
    pipeline.settle(cmd.pk, "refused", reason, now)
    return reason


def envelope(cmd, attempt, appliance):
    """The S2/S4 envelope the connector's ``execute`` gets: this attempt, sent by no later than its send-by."""
    return ap.Command(
        command_id=str(cmd.pk), attempt_id=str(attempt.pk), key=appliance.key, contract=cmd.contract,
        control=cmd.control, value=cmd.value, principal_class=cmd.principal_class, via=cmd.via,
        issued_at=cmd.issued_at.timestamp(), send_by=_min_send_by(cmd, attempt).timestamp(),
        binding_gen=int(cmd.binding_gen), auth_epoch=int(cmd.auth_epoch),
        correlation_id=str(cmd.correlation_id) if cmd.correlation_id else None,
        confirmation=str(cmd.confirmation_id) if cmd.confirmation_id else None,
        observe_by=cmd.observe_by.timestamp() if cmd.observe_by else None)


def dispatch(cmd, transport):
    """Claim, hand off, send and record one accepted execute command. Returns the attempt, or None."""
    from broker.models import AppInstall

    from .. import bindings
    from . import pipeline

    appliance = Appliance.objects.filter(pk=cmd.appliance_id).first()
    if appliance is None:
        return None
    binding = Binding.objects.filter(appliance_id=appliance.pk, until__isnull=True).first()
    install = AppInstall.objects.filter(pk=binding.install_id).first() if binding is not None else None
    reason, held = None, None
    if install is None:
        reason = "no_connector"
    else:
        held = bindings.capture(install, appliance.key)
        if held is None:
            reason = bindings.fence(install) or "connector_changed"
    if reason is not None:
        with transaction.atomic():
            pipeline._lock_appliance(cmd.appliance_id)
            cmd = pipeline._fresh(cmd.pk)
            if cmd is not None and cmd.state == ACCEPTED and not cmd.attempts.exists():
                refuse(cmd, [pipeline._authority(cmd, reason)], timezone.now())
        return None

    # The claim (txn A): one per command, whatever the transport (finding 6).
    with transaction.atomic():
        locked = pipeline._lock_appliance(cmd.appliance_id)
        cmd = pipeline._fresh(cmd.pk)
        if locked is None or cmd is None or cmd.state != ACCEPTED or cmd.attempts.exists():
            return None
        now = timezone.now()
        reasons = execute_check(cmd, None, locked, held, None, now)
        if reasons:
            refuse(cmd, reasons, now)
            return None
        attempt = CommandAttempt.objects.create(
            attempt_id=uuid.uuid4(), command=cmd, n=1, binding_id=held.binding, mapping_version=0,
            image=held.image or "", served=[], transport=EXECUTE, role="", outcome=CLAIMED, claimed_at=now,
            send_by=cmd.send_by)
    return handoff(attempt.pk, cmd.pk, held, install, transport)


def handoff(attempt_id, cmd_id, held, install, transport):
    """Txn B, then the send outside any transaction, then txn C (:func:`record`)."""
    from . import consumer, pipeline

    cmd = pipeline._fresh(cmd_id)
    principal = consumer.FinalPrincipal.for_command(cmd)
    with transaction.atomic():
        if principal is not None:
            principal.before()  # the guest list, then ONE pk-ordered lock of both installs (§3.2)
        locked = pipeline._lock_appliance(cmd.appliance_id)
        cmd = pipeline._fresh(cmd_id)
        attempt = pipeline._current_claim(cmd, attempt_id)
        if attempt is None or locked is None:
            return None
        now = timezone.now()
        if cmd.state != ACCEPTED:
            pipeline._attempt(attempt, NOT_SENT, "superseded" if cmd.reason == "superseded" else "stale_attempt")
            return attempt
        reasons = execute_check(cmd, attempt, locked, held, principal, now, exclude=attempt.pk)
        if reasons:
            pipeline._attempt(attempt, NOT_SENT, policy.first(reasons))
            refuse(cmd, reasons, now)
            return attempt
        pipeline._attempt(attempt, SENDING, boot=BOOT)
        binding = Binding.objects.get(pk=held.binding)
        command = envelope(cmd, attempt, locked)
        appliance = locked
    try:
        out = transport.execute(install, held.image, appliance, binding, command, time.time(),
                                authority=cmd.authority)
    except NotSent as exc:
        out = exc
    except Exception:  # noqa: BLE001 - it may have reached the connector: uncertain, never resent
        log.exception("appliance command %s: execute failed", str(cmd_id)[:8])
        from .execute import UNCERTAIN as U, Outcome

        out = Outcome(U, "send_error")
    return record(attempt_id, cmd_id, out)


def has_evidence(attempt_pk):
    return AttemptEvidence.objects.filter(attempt_id=attempt_pk).exists()


def record(attempt_id, cmd_id, out, now=None):
    """Txn C: the connector's answer for one attempt (plan §3.4). A final command never changes here.

    §13.4: ``confirmed`` settles a command ``confirmed`` only when all hold: its frozen class is C, the
    attempt's generation declared ``execute_results: 2`` at its preflight, the attempt holds the command's
    permit and was still live, and the command is open. Otherwise it counts as ``accepted``."""
    from . import pipeline
    from .execute import ACCEPTED as OK
    from .execute import CONFIRMED as YES

    cmd = pipeline._fresh(cmd_id)
    if cmd is None:
        return None
    with transaction.atomic():
        pipeline._lock_appliance(cmd.appliance_id)
        cmd = pipeline._fresh(cmd_id)
        attempt = CommandAttempt.objects.filter(pk=attempt_id, command_id=cmd_id).first()
        if cmd is None or attempt is None:
            return None
        now = now or timezone.now()
        permitted = cmd.permit_attempt == attempt.pk
        final = cmd.settled_at is not None
        live = attempt.outcome in OUTSTANDING
        if isinstance(out, NotSent):
            if attempt.outcome == NOT_SENT:
                return attempt  # its preflight refused and recorded the true reason already
            if attempt.outcome == SENDING and not permitted and not has_evidence(attempt.pk):
                pipeline._attempt(attempt, NOT_SENT, out.reason)
                if not final:
                    refuse(cmd, [_link_reason(out.reason)], now)
            else:
                # Refused after its permit, or with evidence stored: a contract violation (S16.3).
                log.warning("appliance command %s: attempt %s refused (%s) after %s", str(cmd.pk)[:8],
                            str(attempt.pk)[:8], out.reason, "its permit" if permitted else "evidence")
                if live:
                    pipeline._attempt(attempt, UNCERTAIN, out.reason or "send_error")
                if not final:
                    # Its evidence may be stored already (it waited for this answer): S16.5 now.
                    reconcile(pipeline._fresh(cmd.pk), now)
            return attempt
        if out.result in (OK, YES):
            if not permitted:
                log.warning("appliance command %s: accepted without a permit for attempt %s", str(cmd.pk)[:8],
                            str(attempt.pk)[:8])
                if live:
                    pipeline._attempt(attempt, UNCERTAIN, "no_permit")
                return attempt
            confirmed = (out.result == YES and confirmable(cmd, attempt) and live and not final)
            if live or attempt.outcome == UNCERTAIN:
                # A late ack (the attempt made uncertain meanwhile) records its outcome only.
                pipeline._attempt(attempt, SENT, sent_at=now)
            if not final and cmd.state == ACCEPTED and live:
                Command.objects.filter(pk=cmd.pk, state=ACCEPTED, settled_at__isnull=True).update(
                    state=DISPATCHED, dispatched_at=now)
                push.changed(cmd.pk)
                pipeline.supersede(cmd, now)
            if confirmed:
                pipeline.settle(cmd.pk, CONFIRMED, "", now)
            elif not final:
                reconcile(pipeline._fresh(cmd.pk), now)
            return attempt
        if live:
            pipeline._attempt(attempt, UNCERTAIN, out.reason or "send_error")
        if not final:
            reconcile(pipeline._fresh(cmd.pk), now)
        return attempt


def confirmable(cmd, attempt):
    """Whether a ``confirmed`` answer may settle ``cmd`` (§13.4): frozen class C, and the attempt's
    generation negotiated ``execute_results: 2`` at its preflight. A 0.66 connector never can."""
    return cmd.settle_class == NO_SENSOR and (attempt.results_level or 1) >= 2


def _link_reason(reason):
    """A transport or connector refusal as a command reason (the closed S2 set)."""
    return reason if reason in ap.REASONS else "send_error"


# -- evidence (S16) --------------------------------------------------------------------------------------

def store_evidence(locked, held, install, payload, values, observed_at, now=None):
    """Inside ``apply.apply``'s transaction, after its lock and binding/token re-check (§13.3): store what
    in this report is eligible evidence, then reconcile. ``observed_at``: the report's sample time (0.67:
    the vendor read time the envelope carries; a 0.66 connector: the hub's receipt time), None when a
    0.67 report carries none (then nothing here is evidence).

    - **Attempt-bound** (``command_id`` + ``attempt_id``, S16.3): for a class A or B command only.
    - **Reading**: for every open class-A command on this appliance with a permit, a report carrying its
      frozen sensor.

    Either is stored only when eligible: sampled no earlier than the permit and no later than
    ``observe_by``, through the command's frozen binding generation, from the build bound at its permit.
    Returns whether anything was stored. A report that isn't evidence is ordinary data (logged by id)."""
    now = now or timezone.now()
    stored = []
    if payload.get("command_id") is not None or payload.get("attempt_id") is not None:
        cmd = _attempt_bound(locked, held, install, payload, values, observed_at, now)
        if cmd is not None:
            stored.append(cmd)
    if observed_at is not None and held is not None and held.install == install.pk:
        for cmd in (Command.objects.filter(appliance_id=locked.pk, transport=EXECUTE, settle_class=VALUE_MATCH,
                                           state__in=OPEN, settled_at__isnull=True, permit_attempt__isnull=False)
                    .order_by("issued_at")):
            rule = cmd.observe_rule or {}
            sensor = rule.get("sensor")
            if not sensor or sensor not in (values or {}):
                continue
            attempt = CommandAttempt.objects.filter(pk=cmd.permit_attempt, command_id=cmd.pk).first()
            if attempt is None or _ineligible(cmd, attempt, held, observed_at):
                continue
            if _save(attempt, cmd, install, held, observed_at, {sensor: values[sensor]}, AttemptEvidence.READING,
                     now):
                stored.append(cmd)
    for cmd in {c.pk: c for c in stored}.values():
        reconcile(Command.objects.filter(pk=cmd.pk).first(), now)
    return bool(stored)


def _ineligible(cmd, attempt, held, at):
    """Why a sample taken at ``at`` can't be evidence for ``cmd``'s permitted ``attempt`` (§13.3), or ""."""
    if at is None:
        return "no sample time"
    if cmd.permitted_at is None or cmd.permit_attempt != attempt.pk:
        return "no permit"
    if at < cmd.permitted_at:
        return "sampled before the permit"
    if cmd.observe_by is not None and at > cmd.observe_by:
        return "sampled after observe_by"
    if held is None or held.binding is None or held.binding != cmd.binding_gen or attempt.binding_id != cmd.binding_gen:
        return "another binding"
    if (attempt.image or "") != (held.image or ""):
        return "another build"
    return ""


def _save(attempt, cmd, install, held, at, values, source, now):
    if AttemptEvidence.objects.filter(attempt_id=attempt.pk).count() >= MAX_EVIDENCE:
        log.info("appliance report: evidence for attempt %s not counted (too much evidence)", str(attempt.pk)[:8])
        return False
    if AttemptEvidence.objects.filter(attempt_id=attempt.pk, observed_at=at, source=source).exists():
        return False
    AttemptEvidence.objects.create(attempt_id=attempt.pk, command_id=cmd.pk, install_id=install.pk,
                                   binding_gen=held.binding, observed_at=at, values=dict(values),
                                   received_at=now, build=held.image or "", source=source)
    return True


def _attempt_bound(locked, held, install, payload, values, observed_at, now):
    """S16.3 + §13.3: a report naming one attempt. Returns its command when stored, else None."""
    raw_cmd, raw_att = payload.get("command_id"), payload.get("attempt_id")
    try:
        cmd_id, att_id = uuid.UUID(str(raw_cmd)), uuid.UUID(str(raw_att))
    except (TypeError, ValueError, AttributeError):
        log.info("appliance report: evidence with malformed ids ignored")
        return None
    attempt = CommandAttempt.objects.filter(pk=att_id, command_id=cmd_id).select_related("command").first()
    why = None
    if attempt is None:
        why = "unknown attempt"
    elif attempt.command.appliance_id != locked.pk:
        why = "another appliance"
    elif attempt.transport != EXECUTE:
        why = "not an execute attempt"
    elif held is None or held.install != install.pk or held.binding is None:
        why = "not the bound connector"
    elif attempt.binding_id != held.binding or attempt.command.binding_id != held.binding:
        why = "another binding"
    elif attempt.command.settle_class not in (VALUE_MATCH, ATTEMPT_BOUND):
        why = "its control settles without evidence"
    else:
        why = _ineligible(attempt.command, attempt, held, observed_at) or None
    if why:
        log.info("appliance report: evidence for attempt %s not counted (%s)", str(att_id)[:8], why)
        return None
    if not _save(attempt, attempt.command, install, held, observed_at, values, AttemptEvidence.ATTEMPT, now):
        return None
    return attempt.command


def reconcile(cmd, now=None):
    """S16.5 + §13.3 under the appliance's lock: an open class A or B command whose attempt is ``sent`` or
    ``uncertain`` with its permit becomes ``observed`` from **stored evidence only** (never the current
    value), read with the rule frozen on it at accept (never the live contract): an eligible row (sampled
    within ``permitted_at`` .. ``observe_by``, its frozen binding generation, the permitted build) whose
    value matches. Class B counts attempt-bound rows only; class C never settles here. The binding must
    still be the command's. An attempt still ``sending`` waits for its ack. Final states are never
    rewritten. Returns whether it settled."""
    from . import pipeline

    if cmd is None or cmd.settled_at is not None or cmd.state not in OPEN or cmd.transport != EXECUTE:
        return False
    rule = cmd.observe_rule or {}
    if cmd.settle_class not in (VALUE_MATCH, ATTEMPT_BOUND) or not rule.get("sensor"):
        return False
    attempt = CommandAttempt.objects.filter(command_id=cmd.pk).order_by("-n").first()
    if attempt is None or attempt.outcome not in (SENT, UNCERTAIN) or cmd.permit_attempt != attempt.pk:
        return False
    if cmd.permitted_at is None:
        return False
    active = (Binding.objects.filter(appliance_id=cmd.appliance_id, until__isnull=True)
              .values_list("pk", flat=True).first())
    if active != cmd.binding_gen or attempt.binding_id != cmd.binding_gen:
        return False  # rebound since: the old binding's evidence settles nothing
    rows = AttemptEvidence.objects.filter(attempt_id=attempt.pk, command_id=cmd.pk, binding_gen=cmd.binding_gen,
                                          build=attempt.image or "", observed_at__gte=cmd.permitted_at)
    if cmd.observe_by is not None:
        rows = rows.filter(observed_at__lte=cmd.observe_by)
    if cmd.settle_class == ATTEMPT_BOUND:
        rows = rows.filter(source=AttemptEvidence.ATTEMPT)
    sensor = rule["sensor"]
    for ev in rows.order_by("observed_at"):
        if sensor not in (ev.values or {}):
            continue
        reading = ev.values[sensor]
        if rule_matches(rule, cmd.value, reading):
            return pipeline.settle(cmd.pk, OBSERVED, "", now or timezone.now(), value_observed=reading,
                                   observed_at=ev.observed_at)
    return False


# -- recovery and the sweep ------------------------------------------------------------------------------

def startup_recover():
    """At start-up only (r4): execute attempts an earlier boot left open. ``claimed`` (never handed off) and
    ``sending`` without a permit couldn't have been written (only a permit lets the connector write, and
    under the lock here none can be taken any more): ``not_sent``, the command refused ``hub_unreachable``.
    ``sending`` with its permit may have been written: ``uncertain``, then reconciled from stored evidence
    (S16.5; otherwise it ends ``timed_out`` at ``observe_by`` plus the grace). Returns the count."""
    from . import pipeline

    rows = list(CommandAttempt.objects.filter(transport=EXECUTE, outcome__in=OUTSTANDING)
                .exclude(outcome=SENDING, boot=BOOT).values_list("pk", "command_id", "command__appliance_id"))
    n = 0
    for att_pk, cmd_pk, appliance_pk in sorted(rows, key=lambda r: (r[2], str(r[0]))):
        with transaction.atomic():
            pipeline._lock_appliance(appliance_pk)
            attempt = CommandAttempt.objects.filter(pk=att_pk, outcome__in=OUTSTANDING).first()
            cmd = pipeline._fresh(cmd_pk)
            if attempt is None or cmd is None or (attempt.outcome == SENDING and attempt.boot == BOOT):
                continue
            n += 1
            now = timezone.now()
            if cmd.permit_attempt == attempt.pk:
                pipeline._attempt(attempt, UNCERTAIN, "restarted")
                reconcile(pipeline._fresh(cmd_pk), now)
            else:
                pipeline._attempt(attempt, NOT_SENT, "hub_unreachable")
                if cmd.settled_at is None:
                    refuse(cmd, ["hub_unreachable"], now)
    return n


def sweep(now=None):
    """Each tick (r4): a live execute attempt is left alone until ``min(send_by)`` + the preflight timeout +
    a margin has passed; by then its preflight refuses ``deadline``, so no permit can come. Then: no permit
    → ``not_sent``, the command refused ``deadline``; a permit → ``uncertain``, then S16.5."""
    from . import pipeline

    now = now or timezone.now()
    cutoff = now - PREFLIGHT_TIMEOUT - SWEEP_MARGIN
    rows = list(CommandAttempt.objects.filter(transport=EXECUTE, outcome__in=OUTSTANDING, send_by__lt=cutoff)
                .values_list("pk", "command_id", "command__appliance_id"))
    rows += list(CommandAttempt.objects.filter(transport=EXECUTE, outcome__in=OUTSTANDING,
                                               command__send_by__lt=cutoff)
                 .values_list("pk", "command_id", "command__appliance_id"))
    n = 0
    for att_pk, cmd_pk, appliance_pk in sorted(set(rows), key=lambda r: (r[2], str(r[0]))):
        with transaction.atomic():
            pipeline._lock_appliance(appliance_pk)
            attempt = CommandAttempt.objects.filter(pk=att_pk, outcome__in=OUTSTANDING).first()
            cmd = pipeline._fresh(cmd_pk)
            if attempt is None or cmd is None or _min_send_by(cmd, attempt) >= cutoff:
                continue
            n += 1
            if cmd.permit_attempt == attempt.pk:
                pipeline._attempt(attempt, UNCERTAIN, "no_answer")
                reconcile(pipeline._fresh(cmd_pk), now)
            else:
                pipeline._attempt(attempt, NOT_SENT, "deadline")
                if cmd.settled_at is None:
                    refuse(cmd, ["deadline"], now)
    return n


__all__ = ["BOOT", "dispatch", "execute_check", "record", "reconcile", "startup_recover", "store_evidence",
           "sweep", "TIMED_OUT"]
