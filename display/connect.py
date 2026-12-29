"""Turn UniFi Connect screens off overnight and back on in the morning.

The screensaver goes black at night on any screen. A UniFi Connect display can
also switch its backlight off: when its saver shows during the night the page
asks for that (:func:`sleep`), and :func:`wake_due` turns it back on once the
night is over. The page then closes its saver behind the dark screen, since the
tap that wakes the backlight never reaches the page. A tap wakes the screen
(the display reloads the page) and it sleeps again after the screensaver timeout.

Set up on the Display settings page: the console's address, a local user and
its password. Without them nothing here does anything.
"""
import logging
import threading
import time
import warnings

import requests
from bdh_sdk import secrets
from bdh_sdk.storage import app_state
from urllib3.exceptions import InsecureRequestWarning

from .options import APP, value
from .schedule import is_night, lodge_minute, window

log = logging.getLogger(__name__)

SLEPT = "connect_slept"  # app_state key: {ip: record} of the screens turned off tonight (see _records)
TIMEOUT = 10
WAKE_EVERY = 60  # seconds
# After a morning wake the console couldn't do, the sweep tries that screen again after these waits
# (then every 15 min), and gives the screen up after a day of failures.
RETRY_AFTER = (60, 120, 240, 480, 900)
GIVE_UP_AFTER = 24 * 3600


def _now():
    return time.time()


def _records(state):
    """The sleep records: ``{ip: {}}`` for a screen slept tonight, plus ``fails``, ``first_fail`` and
    ``next_try`` (epoch seconds) once the morning sweep has failed to turn it on. Kept in app_state so a
    restart keeps the backoff. Reads the older plain list of IPs too."""
    raw = state.get(SLEPT) or {}
    if isinstance(raw, list):
        return {ip: {} for ip in raw}
    return {ip: dict(rec or {}) for ip, rec in raw.items()}


def _save(state, records):
    if records:
        state.set(SLEPT, records)
    else:
        state.delete(SLEPT)


class ConnectError(Exception):
    pass


def config():
    """``(host, username, password)``, or None when not set up."""
    host = (value("connect_host") or "").strip().rstrip("/")
    username = (value("connect_username") or "").strip()
    password = secrets.get("connect_password", app=APP) if host and username else None
    if not (host and username and password):
        return None
    if "://" not in host:
        host = f"https://{host}"
    return host, username, password


def configured():
    try:
        return config() is not None
    except Exception:
        return False


def night_now():
    night = window()
    return bool(night) and is_night(lodge_minute(), night["from"], night["until"])


def send(ip, action):
    """Run ``action`` (e.g. ``display_off``) on the Connect screen at ``ip``.

    Returns False when Connect isn't set up or has no screen at ``ip``;
    raises :class:`ConnectError` when the console fails.
    """
    conf = config()
    if not conf:
        return False
    host, username, password = conf
    with requests.Session() as session:
        session.verify = False  # the console's own self-signed certificate
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore", InsecureRequestWarning)
                login = session.post(f"{host}/api/auth/login", timeout=TIMEOUT,
                                     json={"username": username, "password": password})
                login.raise_for_status()
                session.headers["X-Csrf-Token"] = login.headers.get("X-Csrf-Token", "")
                devices = session.get(f"{host}/proxy/connect/api/v2/devices", timeout=TIMEOUT)
                devices.raise_for_status()
                device = next((d for d in devices.json().get("data") or ()
                               if (d.get("extraInfo") or {}).get("ethIP") == ip), None)
                if device is None:
                    return False
                act = next((a for a in (device.get("type") or {}).get("supportedActions") or ()
                            if a.get("name") == action), None)
                if act is None:
                    raise ConnectError(f"{device.get('name') or ip} can't {action}")
                done = session.patch(f"{host}/proxy/connect/api/v2/devices/{device['id']}/status",
                                     timeout=TIMEOUT, json={"id": act["id"], "name": action})
                done.raise_for_status()
        except (requests.RequestException, ValueError) as exc:
            # Never the exception text: a failed login can echo what was sent.
            raise ConnectError(f"{action} on {ip} failed ({type(exc).__name__})") from None
    return True


_locks_guard = threading.Lock()
_locks = {}
# Guards the whole sleep-record map for one read-change-write of a single entry (_change). Never held
# during console I/O, so a slow console call for one screen can't hold up, or overwrite, another's record.
_map_guard = threading.Lock()


def _lock(ip):
    """One lock per screen: a sleep and a wake for the same screen run one after the other, so a wake
    never reads the record while that screen's sleep is half done (saver.js light() covers the wake that
    came first). It may be held during that screen's console call; it never guards the map itself."""
    with _locks_guard:
        return _locks.setdefault(ip, threading.Lock())


def _record(ip):
    with _map_guard:
        return _records(app_state(APP)).get(ip)


def _change(ip, change):
    """Set ``ip``'s sleep record to ``change(current record or None)`` (None removes it). Re-reads the map
    under the map lock and writes back only this entry, so no other address's record is lost."""
    with _map_guard:
        state = app_state(APP)
        records = _records(state)
        new = change(records.get(ip))
        if new is None:
            records.pop(ip, None)
        else:
            records[ip] = new
        _save(state, records)


def sleep(ip):
    """Turn the screen at ``ip`` off, if it's night and it's a Connect screen."""
    if not ip:
        return False
    with _lock(ip):
        if not night_now() or not send(ip, "display_off"):
            return False
        _change(ip, lambda _: {})  # a fresh night: the console just worked, so no backoff carries over
    log.info("Connect screen %s off for the night", ip)
    return True


def wake(ip):
    """Turn the screen at ``ip`` back on now if it was slept for the night (a pop-up is showing on it).
    It goes back to sleep through its screensaver, as after a tap."""
    if not ip:
        return False
    with _lock(ip):
        if _record(ip) is None:
            return False
        # A pop-up tries now, whatever the sweep's backoff says. Not sent (Connect isn't set up any more, or
        # the console has no screen at this address): the screen is still dark, so its record stays as it
        # was, backoff included, for the next pop-up or the morning sweep.
        if not send(ip, "display_on"):
            log.warning("Connect screen %s not turned on for a pop-up (Connect not set up, or no such screen)", ip)
            return False
        _change(ip, lambda _: None)
    log.info("Connect screen %s on for a pop-up", ip)
    return True


def _after_failure(ip, now):
    def change(rec):
        if rec is None:
            return None
        first = rec.get("first_fail", now)
        if now - first >= GIVE_UP_AFTER:
            log.warning("Connect screen %s given up: not turned on after %d h of tries", ip,
                        GIVE_UP_AFTER // 3600)
            return None
        fails = rec.get("fails", 0) + 1
        return {"fails": fails, "first_fail": first,
                "next_try": now + RETRY_AFTER[min(fails, len(RETRY_AFTER)) - 1]}
    return change


def wake_due():
    """Turn the screens slept overnight back on once the night is over.

    Only a screen the console turned on is done. One it couldn't (console down, Connect not set up, no
    such screen) is tried again after 1, 2, 4 and 8 min, then every 15 min, and given up with a warning
    after 24 h of failures."""
    with _map_guard:
        ips = list(_records(app_state(APP)))
    if not ips or night_now():
        return []
    woken = []
    for ip in ips:
        with _lock(ip):
            rec = _record(ip)  # re-read: a pop-up's wake may have just turned it on
            now = _now()
            if rec is None or rec.get("next_try", 0) > now:
                continue
            try:
                sent = send(ip, "display_on")
            except ConnectError as exc:
                log.warning("%s", exc)
                sent = False
            if sent:
                _change(ip, lambda _: None)
                woken.append(ip)
            else:
                _change(ip, _after_failure(ip, now))
    if woken:
        log.info("Connect screens on: %s", ", ".join(woken))
    return woken


def _wake_loop(stop):
    from django.db import close_old_connections

    while not stop.wait(WAKE_EVERY):
        try:
            wake_due()
        except Exception:
            log.exception("Connect wake check failed")
        finally:
            close_old_connections()


def start():
    stop = threading.Event()
    threading.Thread(target=_wake_loop, args=(stop,), name="display-connect-wake", daemon=True).start()
    return stop
