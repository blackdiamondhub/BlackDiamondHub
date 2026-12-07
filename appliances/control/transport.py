"""How a command reaches the device (plan §2E, §5.4).

The transport interface is small so the pipeline is written once: the translate stage asks it to
:meth:`~Transport.prepare` (no DB lock), and the final check (txn B, under the appliance's lock) asks
it to :meth:`~Transport.send` exactly once, only for the attempt that holds the command's write permit.

:class:`InHubEsphome` is the in-hub adapter: the hub's own ESPHome link (the appliance's source worker,
``appliances.worker.Runner``) makes the one synchronous write, on its own loop, after the last checks,
against the live session's real peer and the device write gate. M5's execute transport (the connector
writes) plugs in at the same two points.
"""
import asyncio
import math
import threading
from dataclasses import dataclass, field

from .common import HANDOFF_WAIT, INHUB

GRID_EPS = 1e-3
#: The finest target step a board may describe; anything finer (or not finite) is invalid metadata.
MIN_STEP = 0.01
#: The widest target range a board may describe (°C).
MAX_SPAN = 200.0


class NotSent(Exception):
    """Nothing was sent: ``reason`` is the S2 reason."""

    def __init__(self, reason, detail=""):
        super().__init__(f"{reason}: {detail}" if detail else reason)
        self.reason = reason


@dataclass(frozen=True)
class Translated:
    """One device command the connector's ``translate`` returned, checked against the board."""

    role: str
    command: object  # bdh_sdk.appliances.ClimateCmd | SelectCmd
    session: int  # the link session it was validated against
    # The exact link object (the Runner) that validated it: the write goes over that one or none.
    link: object = field(default=None, compare=False, repr=False)


@dataclass
class Sent:
    session: int
    seq: int
    host: str


class Handoff:
    """One handoff to the Runner's loop. Whichever of the loop (sending) and the dispatcher (giving up
    at :data:`HANDOFF_WAIT`) takes :attr:`lock` first decides; the other sees the decision."""

    def __init__(self, ticket, translated, send_by_ts):
        self.ticket = tuple(ticket)
        self.translated = translated
        self.send_by_ts = send_by_ts
        self.lock = threading.Lock()
        self.abandoned = False
        self.result = None  # Sent, or a NotSent


class Transport:
    name = ""

    def prepare(self, appliance_pk, ticket, commands, now_ts):
        """In the translate stage: check ``commands`` (the translation) can go over this link now.
        Returns the :class:`Translated` to send; raises :class:`NotSent`."""
        raise NotImplementedError

    def snapshot(self, appliance_pk, ticket):
        """The readings ``translate`` decides from (a ``bdh_sdk.appliances.Snapshot``)."""
        raise NotImplementedError

    def send(self, appliance_pk, ticket, translated, send_by_ts, wait=HANDOFF_WAIT):
        """In txn B, the permit held: make the one write. Returns :class:`Sent`; raises
        :class:`NotSent`. Any other exception means something may have left (uncertain)."""
        raise NotImplementedError


def climate_grid(info):
    """The board's target grid as ``(min, max, step)``: its min, then each multiple of its step in
    (min, max]. Raises :class:`NotSent` for metadata no real board sends (not finite, a step under
    :data:`MIN_STEP`, an empty or too wide range)."""
    try:
        lo = float(getattr(info, "visual_min_temperature", 0) or 0)
        hi = float(getattr(info, "visual_max_temperature", 0) or 0)
        step = float(getattr(info, "visual_target_temperature_step", 0) or 0)
    except (TypeError, ValueError):
        raise NotSent("invalid_translation", "the board's temperature range isn't numbers") from None
    if not all(math.isfinite(v) for v in (lo, hi, step)) or step < MIN_STEP or not lo <= hi <= lo + MAX_SPAN:
        raise NotSent("invalid_translation", "the board describes an invalid temperature grid")
    return lo, hi, step


def on_grid(value, grid):
    """Whether ``value`` is on ``grid`` (:func:`climate_grid`), in constant time and space."""
    lo, hi, step = grid
    if not isinstance(value, (int, float)) or isinstance(value, bool) or not math.isfinite(value):
        return False
    if value < lo - GRID_EPS or value > hi + GRID_EPS:
        return False
    if abs(value - lo) <= GRID_EPS:
        return True
    k = round(value / step)
    return abs(k * step - value) <= GRID_EPS and k * step > lo + GRID_EPS and k * step <= hi + GRID_EPS


def _names(items):
    return {getattr(m, "name", str(m)).lower() for m in (items or ())}


def check_on_board(cmd, info):
    """Raise :class:`NotSent` unless ``cmd`` fits the entity ``info`` the board described."""
    if info is None:
        raise NotSent("not_ready", f"{cmd.role} hasn't described itself")
    if cmd.kind == "climate":
        if cmd.mode is not None and cmd.mode not in _names(getattr(info, "supported_modes", ())):
            raise NotSent("invalid_translation", f"mode {cmd.mode} isn't one the board takes")
        if cmd.preset is not None and cmd.preset not in (getattr(info, "supported_custom_presets", ()) or ()):
            raise NotSent("invalid_translation", f"preset {cmd.preset!r} isn't one the board takes")
        if cmd.target_c is not None:
            if not on_grid(cmd.target_c, climate_grid(info)):
                raise NotSent("invalid_translation", f"{cmd.target_c} °C isn't on the board's grid")
    elif cmd.kind == "select":
        if cmd.option not in (getattr(info, "options", ()) or ()):
            raise NotSent("invalid_translation", f"option {cmd.option!r} isn't one the board takes")
    else:
        raise NotSent("invalid_translation", f"unknown command kind {cmd.kind!r}")


class InHubEsphome(Transport):
    """The hub's own ESPHome link. ``runners(appliance_pk)`` gives the source worker reading the
    appliance (None if there is none)."""

    name = INHUB

    def __init__(self, runners):
        self._runners = runners

    def _runner(self, appliance_pk, ticket):
        runner = self._runners(appliance_pk)
        if runner is None or tuple(runner.ticket) != tuple(ticket):
            raise NotSent("source_unavailable", "no link for this binding")
        return runner

    def snapshot(self, appliance_pk, ticket):
        runner = self._runner(appliance_pk, ticket)
        return runner.call(runner.command_snapshot)

    def prepare(self, appliance_pk, ticket, commands, now_ts):
        if len(commands) != 1:
            raise NotSent("invalid_translation", f"{len(commands)} device commands; exactly one is sent")
        cmd = commands[0]
        runner = self._runner(appliance_pk, ticket)
        session, active, info = runner.call(lambda: runner.command_info(cmd.role))
        if active != "esphome" or session is None:
            raise NotSent("source_unavailable", "the hub has no direct link to the device")
        check_on_board(cmd, info)
        return Translated(cmd.role, cmd, session, runner)

    def send(self, appliance_pk, ticket, translated, send_by_ts, wait=HANDOFF_WAIT):
        runner = self._runner(appliance_pk, ticket)
        if translated.link is None or runner is not translated.link:
            # Another Runner under the same ticket (a restart): its session may share the number and
            # describe other entities; the command was validated against the old one only.
            raise NotSent("source_unavailable", "the link the command was checked against was replaced")
        h = Handoff(ticket, translated, send_by_ts)
        loop = runner.loop
        if loop is None or loop.is_closed():
            raise NotSent("source_unavailable", "the link isn't running")
        try:
            fut = asyncio.run_coroutine_threadsafe(runner.handoff(h), loop)
        except RuntimeError:
            raise NotSent("source_unavailable", "the link isn't running") from None
        try:
            fut.result(wait)
        except Exception:  # noqa: BLE001 - timeout or the loop went away: decided below, under the lock
            pass
        with h.lock:
            if h.result is None:
                h.abandoned = True
                raise NotSent("handoff_timeout")
            result = h.result
        if isinstance(result, NotSent):
            raise result
        if isinstance(result, Sent):
            return result
        raise result  # something may have left: the caller marks the attempt uncertain
