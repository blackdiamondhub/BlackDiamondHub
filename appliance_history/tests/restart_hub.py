"""A hub process for ``test_restart``: it feeds readings through the real apply path into the real
history buffer and flusher, then kills itself (SIGKILL, as a crash or ``docker kill`` would) or runs
on to a rollup. Prints one JSON line per step for the test to read.

    python -m appliance_history.tests.restart_hub '<plan json>'

The test passes the databases it created (``DB_NAME``, ``HISTORY_DB_NAME``) in the environment."""
import json
import os
import signal
import sys
import threading
import time


def out(**kw):
    print(json.dumps(kw), flush=True)


def wait(cond, timeout):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.05)
    return False


def main():
    plan = json.loads(sys.argv[1])
    os.environ.setdefault("DJANGO_SETTINGS_MODULE", "BlackDiamondHub.settings")
    import django

    django.setup()

    from bdh_sdk import appliances as ap

    from appliance_history import store
    from appliance_history.models import Obs
    from appliances import apply
    from appliances.models import Appliance

    store.RETRY_EVERY = plan.get("retry_every", 1.0)
    store.start()  # the real flusher thread, as the hub's worker starts it
    heater = Appliance.objects.get(key=plan["key"])
    base = plan["base"]
    step = plan["step"]
    fed_at = {}

    def feed(i, extra=None):
        values = {"upper_tank_temp": 40.0 + i}
        values.update(extra or {})
        fed_at[i] = time.monotonic()
        apply.apply(heater, ap.Decoded(values=values, observed_at=base + step * i,
                                       events=(ap.Event("alarm", base + step * i, {"n": i}),)),
                    "esphome", evaluate=False)

    def drained():
        s = store.status()
        return s["buffered"] == 0 and s["down_since"] is None

    def flushed_within(first):
        t0 = fed_at[first]
        ok = wait(drained, store.FLUSH_WITHIN + 20)
        return {"drained": ok, "latency": time.monotonic() - t0}

    if plan["phase"] == "A":
        # 1. healthy: written within the window.
        for i in range(0, 5):
            feed(i, {"hot_water_pct": 50 + i})
        out(step="healthy", **flushed_within(0))
        # 2. one failed write: the rows go back to the buffer, in order, and are written on the retry.
        real = Obs.objects.bulk_create
        failed = threading.Event()

        def flaky(*a, **k):
            if not failed.is_set():
                failed.set()
                raise django.db.OperationalError("history down (test)")
            return real(*a, **k)

        Obs.objects.bulk_create = flaky
        for i in range(5, 10):
            feed(i)
        out(step="retried", failed=failed.wait(store.FLUSH_WITHIN + 5), **flushed_within(5))
        Obs.objects.bulk_create = real
        # 3. readings buffered, then the process dies before the flush.
        first = plan["kill_from"]
        for i in range(first, plan["kill_to"] + 1):
            feed(i)
        s = store.status()
        with store._state.lock:
            rows = ([[str(r[0]), r[1]] for r in store._state.obs]
                    + [[str(r[0]), r[1], r[2]] for r in store._state.events])
        out(step="killing", buffered=s["buffered"], age=time.monotonic() - fed_at[first],
            readings=list(range(first, plan["kill_to"] + 1)), rows=rows)
        os.kill(os.getpid(), signal.SIGKILL)
        return
    # Phase B: the restarted hub. The connector sends what it still has (a duplicate and a reading the
    # crash lost) and goes on.
    for i in plan["replay"]:
        feed(i)
    out(step="restarted", **flushed_within(plan["replay"][0]))
    now = base + step * (max(plan["replay"]) + 1) + 120
    store.rollup(now)
    out(step="rolled", now=now)


if __name__ == "__main__":
    main()
