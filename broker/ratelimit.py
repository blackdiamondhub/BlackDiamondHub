"""Per-app token buckets, in memory (one hub process)."""
import threading
import time

# op -> (requests per second, burst)
DEFAULT = (20.0, 60.0)
SLOW = {
    "speakers.announce": (0.2, 3.0),
    "speakers.play": (0.2, 3.0),
    "speakers.tts": (0.5, 5.0),
    "ha.get_tts": (0.5, 5.0),
    "ha.upload_media": (0.5, 5.0),
    "ha.targets": (1.0, 5.0),
    "ha.registry": (1.0, 5.0),
    "secrets.get": (2.0, 20.0),
    "secrets.set": (0.5, 5.0),
    "secrets.delete": (0.5, 5.0),
    "tools.open": (1.0, 10.0),
    # The consumer appliance ops (M3 PR2, plan §6).
    "appliances.state": (2.0, 10.0),
    # M8 (plan §2.2): the Appliances app's one projection.
    "appliances.view": (2.0, 10.0),
    "appliances.history": (1.0, 5.0),
    # Asked before every cached serve (M8 plan §2.2 H1), and on start and wake (§3.2 M10).
    "appliances.authorize": (5.0, 20.0),
    "appliances.own_open_commands": (1.0, 5.0),
    "appliances.command": (0.5, 5.0),
    "appliances.next_allowed": (2.0, 10.0),
    "appliances.open_commands": (2.0, 10.0),
    "appliances.command_status": (2.0, 10.0),
    # Page tickets, keyed by session (broker.ticket_views).
    "tickets.page": (2.0, 10.0),
    # M8 (plan §2.1): read and action tickets, per session.
    "tickets.read": (1.0, 5.0),
    "tickets.action": (1.0, 5.0),
    # M8 (plan §2.10): one tile re-read per 10 s per app.
    "status.refresh": (0.1, 1.0),
}


class Limiter:
    def __init__(self):
        self._buckets = {}
        self._lock = threading.Lock()

    def _take(self, key, rate, burst, now):
        tokens, last = self._buckets.get(key, (burst, now))
        tokens = min(burst, tokens + (now - last) * rate)
        if tokens < 1:
            self._buckets[key] = (tokens, now)
            return False
        self._buckets[key] = (tokens - 1, now)
        return True

    def allow(self, app_id, op, now=None):
        now = time.monotonic() if now is None else now
        with self._lock:
            if not self._take((app_id, "*"), *DEFAULT, now):
                return False
            if op in SLOW:
                return self._take((app_id, op), *SLOW[op], now)
            return True

    def retry_after(self, app_id, op, now=None):
        """Seconds until ``app_id`` may call ``op`` again (0: now)."""
        now = time.monotonic() if now is None else now
        with self._lock:
            wait = 0.0
            limits = [((app_id, "*"), DEFAULT)] + ([((app_id, op), SLOW[op])] if op in SLOW else [])
            for key, (rate, burst) in limits:
                if key not in self._buckets:
                    continue
                tokens, last = self._buckets[key]
                tokens = min(burst, tokens + (now - last) * rate)
                if tokens < 1:
                    wait = max(wait, (1 - tokens) / rate)
            return round(wait, 3)

    def reset(self):
        with self._lock:
            self._buckets.clear()


limiter = Limiter()
