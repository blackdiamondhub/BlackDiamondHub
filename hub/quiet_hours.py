"""Quiet hours: when a non-urgent phone push waits for the morning.

Shared by every hub sender that pushes on its own schedule (the appliances
outbox, the connection report's daily push), so pushes and wall screens agree
on what "night" is: the display's night window when it has one on, else
22:00-07:00 in the hub's time zone. Critical pushes are never held.
"""
from datetime import timedelta
from datetime import timezone as dt_timezone

from bdh_sdk import appliances as ap

DEFAULT_NIGHT = (22 * 60, 7 * 60)
HELD = (ap.CHECK, ap.PROBLEM)


def site_tz():
    """The hub's time zone (UTC when it has no location)."""
    from bdh_sdk.location import tzinfo

    try:
        return tzinfo()
    except Exception:  # noqa: BLE001 - no location: UTC
        return dt_timezone.utc


def _window():
    """``((from, until), source)``: the display's night (``"display"``) if it has one on, else 22:00-07:00
    (``"default"``)."""
    try:
        from display import schedule

        window = schedule.window()
    except Exception:  # noqa: BLE001 - no display app here
        window = None
    if window:
        return (window["from"], window["until"]), "display"
    return DEFAULT_NIGHT, "default"


def night_window():
    """``(from, until)`` minutes after local midnight: the display's night if it has one on, else 22:00-07:00."""
    return _window()[0]


def is_night(now, window, tz):
    """Whether ``now`` falls in ``window`` (minutes after midnight, wrapping past it) in ``tz``."""
    start, end = window
    if start == end:
        return False
    local = now.astimezone(tz)
    minute = local.hour * 60 + local.minute
    return start <= minute < end if start < end else (minute >= start or minute < end)


def quiet_now(now=None):
    """True while the hub is in its quiet hours (what ``speakers.announce(respect_quiet_hours=True)`` skips)."""
    from django.utils import timezone

    return is_night(now or timezone.now(), night_window(), site_tz())


def checker():
    """A no-argument function answering :func:`quiet_now` for the window and zone read now: no database, so
    the speakers' event loop can ask it right before every playback attempt."""
    from django.utils import timezone

    window, tz = night_window(), site_tz()
    return lambda: is_night(timezone.now(), window, tz)


def status(now=None):
    """The broker's ``hub.quiet_hours`` answer (bdh_sdk.quiet_hours)."""
    from django.utils import timezone

    (start, end), source = _window()
    return {"quiet": is_night(now or timezone.now(), (start, end), site_tz()),
            "from": f"{start // 60:02d}:{start % 60:02d}", "until": f"{end // 60:02d}:{end % 60:02d}",
            "source": source, "announce_respects_quiet_hours": True}


def held_until(now, severity, window=None, tz=None):
    """When a ``severity`` push due ``now`` may go out: the end of the night
    (UTC) while it is night, or None to send now. ``window`` and ``tz``
    default to :func:`night_window` and :func:`site_tz`."""
    if severity not in HELD:
        return None
    start, end = window if window is not None else night_window()
    local = now.astimezone(tz if tz is not None else site_tz())
    minute = local.hour * 60 + local.minute
    if start == end:
        return None
    night = start <= minute < end if start < end else (minute >= start or minute < end)
    if not night:
        return None
    morning = local.replace(hour=end // 60, minute=end % 60, second=0, microsecond=0)
    if morning <= local:
        morning += timedelta(days=1)
    return morning.astimezone(dt_timezone.utc)
