"""Rate limits (plan §5.3): class quotas, and the physical-send caps that nothing can pass.

- **Class quotas** (per appliance, control and principal class, the control's ``rate.<class>``) count
  commands that weren't refused, by ``issued_at``. Admin force skips them; they give the UI
  ``next_allowed_at``.
- **Caps** (the control's ``rate.cap`` per control, the contract's ``rate.appliance_cap`` per appliance
  across every control, class and force) count :class:`~appliances.models.CommandAttempt` rows over a
  rolling window, aged from the physical send:

  - ``claimed``/``sending`` (an outstanding reservation): always counts;
  - ``sent``: while ``sent_at`` is in the window;
  - ``uncertain``: while its latest possible send (``send_by``, + the skew margin for execute) is;
  - ``not_sent``: never.

  A check made for an attempt excludes that attempt's own row.

Callers hold the appliance's row lock, so the count and the reservation that follows are one step.
"""
from datetime import timedelta

from django.db.models import Q

from bdh_sdk.appliance_contracts import parse_rate

from ..models import Command, CommandAttempt
from .common import EXECUTE_SKEW, INHUB, OUTSTANDING, REFUSED, SENT, UNCERTAIN


def _window(rate):
    count, seconds = parse_rate(rate)
    return count, timedelta(seconds=seconds)


def class_quota(appliance_pk, control, ctl, principal_class, now):
    """``(ok, next_allowed_at)`` for one more ``principal_class`` command on ``control`` (a
    :class:`ControlDef`). ``next_allowed_at`` is when the next would be allowed (None: now)."""
    rate = (ctl.rate or {}) if ctl is not None else {}
    rows = Command.objects.filter(appliance_id=appliance_pk, control=control,
                                  principal_class=principal_class).exclude(state=REFUSED)
    nxt = None
    if principal_class in rate:
        count, window = _window(rate[principal_class])
        times = sorted(rows.filter(issued_at__gt=now - window).values_list("issued_at", flat=True))
        if len(times) >= count:
            nxt = times[len(times) - count] + window
    gap = rate.get("min_interval_s")
    if gap:
        last = rows.order_by("-issued_at").values_list("issued_at", flat=True).first()
        if last is not None and last + timedelta(seconds=gap) > now:
            nxt = max(nxt or now, last + timedelta(seconds=gap))
    return nxt is None, nxt


def latest_send(transport, send_by):
    """The latest moment an attempt could have been sent."""
    return send_by if transport == INHUB else send_by + EXECUTE_SKEW


def _counted(qs, now, window):
    since = now - window
    return qs.filter(Q(outcome__in=OUTSTANDING)
                     | Q(outcome=SENT, sent_at__gt=since)
                     | Q(outcome=UNCERTAIN, transport=INHUB, send_by__gt=since)
                     | (Q(outcome=UNCERTAIN, send_by__gt=since - EXECUTE_SKEW) & ~Q(transport=INHUB)))


def _leaves(rows, window):
    """When each counted row leaves the window."""
    out = []
    for outcome, sent_at, send_by, transport in rows:
        if outcome == SENT and sent_at is not None:
            out.append(sent_at + window)
        else:  # uncertain, or an outstanding reservation (an upper bound)
            out.append(latest_send(transport, send_by) + window)
    return sorted(out)


def _cap(qs, rate, now, exclude):
    count, window = _window(rate)
    qs = _counted(qs, now, window)
    if exclude is not None:
        qs = qs.exclude(attempt_id=exclude)
    rows = list(qs.values_list("outcome", "sent_at", "send_by", "transport"))
    if len(rows) < count:
        return True, None
    return False, _leaves(rows, window)[len(rows) - count]


def caps(appliance_pk, control, ctl, contract, now, exclude=None):
    """``(ok, cap_until)``: whether one more physical send fits both caps. ``exclude`` is the attempt
    the check is made for (never counted against itself)."""
    until = []
    per_control = (ctl.rate or {}).get("cap") if ctl is not None else None
    if per_control:
        ok, at = _cap(CommandAttempt.objects.filter(command__appliance_id=appliance_pk, command__control=control),
                      per_control, now, exclude)
        if not ok:
            until.append(at)
    rate = getattr(contract, "rate", None) or {}
    for per_appliance in rate.get("appliance_caps") or ([rate["appliance_cap"]] if rate.get("appliance_cap") else []):
        ok, at = _cap(CommandAttempt.objects.filter(command__appliance_id=appliance_pk), per_appliance, now, exclude)
        if not ok:
            until.append(at)
    return (not until), (max(until) if until else None)
