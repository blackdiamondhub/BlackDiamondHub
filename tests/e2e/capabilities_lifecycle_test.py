"""Capability tests that wait on the app lifecycle: sleeping apps' status,
wake_every, and an install's upgrade/rollback/uninstall sequence.

Runs on the "caps-life" stack (SUITE=caps-life in run_stack.sh), next to the
"caps" leg so the waits overlap. Container state is read with docker inspect,
never with requests that would wake the app.
"""
import time

import pytest
import requests

from caps import (
    FEED, PRODUCER, STORE, PlatformGap, app_get, broker_rpc, django, gap, info, inspect, ok, poll, port,
    running, stop, subscription, token,
)
from stack_test import ENV, get

pytestmark = pytest.mark.skipif(ENV.get("SUITE") != "caps-life", reason="needs the caps stack (SUITE=caps-life)")


def _status(app):
    return get("/hub/api/status/").json()["status"].get(app)


def _started(app):
    state = inspect(f"bdh-app-{app}")
    return state and state["State"]["StartedAt"]


# --- status while asleep ------------------------------------------------------

def test_sleeping_app_tile_is_served_from_cache():
    app_get(PRODUCER, "")
    shown = poll("producer status", lambda: (_status(PRODUCER) or {}).get("text", "").startswith("probe status #")
                 and _status(PRODUCER), 60)
    stop(PRODUCER)
    started = _started(PRODUCER)
    # Past the 5 s status refresh, so each request asks the (sleeping) app again.
    deadline = time.monotonic() + 20
    while time.monotonic() < deadline:
        now = _status(PRODUCER)
        assert now and now["text"] == shown["text"], now
        assert not running(PRODUCER), "asking a sleeping app's status woke it"
        time.sleep(3)
    assert _started(PRODUCER) == started


@gap("there is no status.push op: a sleeping app can't update its tile without being woken")
def test_status_push_updates_tile_without_waking():
    if running(PRODUCER):
        stop(PRODUCER)
    resp = broker_rpc(token(PRODUCER), "status.push", {"app": PRODUCER, "text": "pushed while asleep"})
    if resp.status_code != 200 or not resp.json().get("ok"):
        raise PlatformGap(f"status.push: {resp.status_code} {resp.text[:200]}")
    poll("pushed status", lambda: (_status(PRODUCER) or {}).get("text") == "pushed while asleep", 30)
    assert not running(PRODUCER)


# --- wake_every ---------------------------------------------------------------

def test_background_app_goes_back_to_sleep():
    app_get(FEED, "status-log")
    assert running(FEED)
    # The supervisor's idle timeout is 75 s on this stack; nothing here touches the app meanwhile.
    poll("feed asleep", lambda: not running(FEED), 180, interval=3)


@gap("the hub's waker polls tile-less apps every 600 s, so a shorter wake_every (20 s here) is not honoured")
def test_wake_every_wakes_sleeping_app():
    if running(FEED):
        stop(FEED)
    started = _started(FEED)
    # Two wake_every periods plus slack.
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        if running(FEED) or _started(FEED) != started:
            break
        time.sleep(2)
    else:
        raise PlatformGap("feed was not woken within 2x its wake_every")
    poll("feed asleep again", lambda: not running(FEED), 180, interval=3)


# --- upgrade / rollback / uninstall -------------------------------------------

def _upgrade(version, timeout=180, wait=True):
    return django(f"""
import json
from broker import services
from broker.models import AppInstall
try:
    r = services.upgrade(AppInstall.objects.get(app_id={STORE!r}), services._entry({STORE!r}, {version!r}),
                         wait={wait!r}, timeout={timeout})
    print(json.dumps({{"ok": True, "version": r.version}}))
except Exception as exc:
    print(json.dumps({{"ok": False, "error": repr(exc)}}))
""")


def _supervisor(app):
    return django(f"""
import json
from broker import supervisor
try:
    a = supervisor.get_app({app!r})
    keys = ("version", "previous_version", "rollback_available", "upgrade_stage", "running", "status", "error")
    print(json.dumps({{k: a.get(k) for k in keys}}))
except supervisor.NotFound:
    print(json.dumps(None))
""")


def _data_intact():
    assert app_get(STORE, "files/data").json() == {"found": True, "value": "v1"}
    assert ok(STORE, "state.get", {"app": STORE, "key": "k"}) == {"found": True, "value": "v1"}
    assert ok(STORE, "settings.get", {"app": STORE, "key": "color"}) == {"found": True, "value": "blue"}


def _fixtures():
    """The fixture ids install_caps.py installs (its GRANTS), read from that file: one list, not two."""
    import ast
    from pathlib import Path

    tree = ast.parse((Path(__file__).parent / "install_caps.py").read_text(encoding="utf-8"))
    grants = next(n.value for n in tree.body if isinstance(n, ast.Assign) and getattr(n.targets[0], "id", "") == "GRANTS")
    return sorted(ast.literal_eval(grants))


def _nightly_pass_at_three():
    """Run the entrypoint's nightly update pass as if the hub's hour were 03, recording that it got past
    the hour gate and the supervisor's views and what it listed, acted on and returned."""
    return django("""
import io, json
from django.core.management import call_command
from broker import services, supervisor
from broker.management.commands import app_autoupdate
from broker.models import AppInstall

def versions():
    out = {}
    for i in AppInstall.objects.order_by("app_id"):
        try:
            live = supervisor.get_app(i.app_id).get("version")
        except supervisor.NotFound:
            live = None
        out[i.app_id] = [i.version, live]
    return out

seen = {"views_called": False, "views": None, "update_all": None, "results": None}
real_views, real_update_all = services.bulk_views, services.update_all

def views():
    seen["views_called"] = True
    seen["views"] = real_views()  # None from a supervisor without pins or builds of its own (OLD)
    return seen["views"]

def update_all(**kw):
    seen["update_all"] = {k: kw.get(k) for k in ("only_auto", "hub_driven", "builds", "by")}
    seen["results"] = real_update_all(**kw)
    return seen["results"]

services.bulk_views, services.update_all = views, update_all
before = versions()
# What a pass that ignored the switch would have moved: it must not be empty, or nothing was proved.
would = sorted(r.app_id for r, _, _ in services.pending_updates(views=real_views(), builds=False))
app_autoupdate.local_hour = lambda: app_autoupdate.NIGHT_HOUR
out, err = io.StringIO(), io.StringIO()
call_command("app_autoupdate", "--nightly", "--timeout", "60", stdout=out, stderr=err)
print(json.dumps({
    "before": before, "after": versions(), "out": out.getvalue(), "err": err.getvalue(),
    "would_move": would, "called": seen["update_all"], "results": seen["results"],
    "views_called": seen["views_called"], "caps": supervisor.capabilities(fresh=True),
    "hub_auto": {i.app_id: i.auto_update for i in AppInstall.objects.all()},
    # The supervisor's own switch (it applies new builds in its own window); absent (None) on a
    # supervisor that has no window of its own.
    "sup_auto": {x.get("app_id"): x.get("auto_update") for x in supervisor.list_apps() if isinstance(x, dict)},
}))
""")


def test_nightly_window_leaves_every_fixture_alone():
    # Every test here picks its app's version; a run that starts in the hub's
    # 03:00 hour must not have the nightly pass pick one instead (it moved
    # e2e_store from 1.0.0 to the crashing 3.0.0 before the upgrade tests).
    fixtures = _fixtures()
    assert STORE in fixtures and len(fixtures) >= 5, fixtures
    r = _nightly_pass_at_three()
    # It ran: past the hour gate, with the supervisor's views, into the nightly update_all ...
    assert r["err"] == "", r  # no "skipped: ...", "catalog refresh failed", "auto-update sync failed"
    assert r["views_called"], r
    assert r["called"] == {"only_auto": True, "hub_driven": True, "builds": False, "by": "nightly"}, r
    # ... with something it would have moved had the switch been on (e2e_store: 2.0.0, 3.0.0) ...
    assert STORE in r["would_move"], r
    # ... and moved nothing, because every fixture is opted out in the hub and in the supervisor.
    assert r["results"] == {}, r
    assert r["out"].strip() == "", r
    assert r["after"] == r["before"], r
    assert r["before"][STORE] == ["1.0.0", "1.0.0"], r
    assert r["caps"] in ("old", "new"), r
    for app in fixtures:
        assert r["hub_auto"].get(app) is False, (app, r)
        # A supervisor with a window of its own (NEW) holds the opt-out too; an OLD one has no window.
        want = False if r["caps"] == "new" else None
        assert app in r["sup_auto"] and r["sup_auto"][app] is want, (app, r)


def test_store_upgrade_keeps_data():
    start = info(STORE)
    assert (start["version"], start["auto_update"]) == ("1.0.0", False), start
    assert _supervisor(STORE)["version"] == "1.0.0"
    assert app_get(STORE, "files/data?write=v1").json() == {"found": True, "value": "v1"}
    ok(STORE, "state.set", {"app": STORE, "key": "k", "value": "v1"})
    django(f"""
from hub_settings.models import AppSetting
AppSetting.objects.update_or_create(app_id={STORE!r}, key="color", defaults={{"value": "blue"}})
print("{{}}")
""")
    _data_intact()
    poll("store subscribed", lambda: subscription(STORE) == ["e2e_store/#"], 60)

    assert _upgrade("2.0.0") == {"ok": True, "version": "2.0.0"}
    assert _supervisor(STORE)["version"] == "2.0.0"
    _data_intact()
    assert subscription(STORE) == ["e2e_store/#"]


@gap("no health gate on upgrade: an update that can't start stays installed with no automatic rollback")
def test_unhealthy_upgrade_rolls_back():
    # Not waiting: the hub's own wait keeps restarting the crashing app to
    # fetch its manifest well past its timeout.
    result = _upgrade("3.0.0", wait=False)
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        sup = _supervisor(STORE) or {}
        if sup.get("version") == "2.0.0" and sup.get("status") == "installed":
            assert app_get(STORE, "files/data").json() == {"found": True, "value": "v1"}
            return
        time.sleep(5)
    raise PlatformGap(f"3.0.0 left in place: upgrade={result} supervisor={_supervisor(STORE)}")


@gap("a supervisor rollback isn't reflected in the hub: AppInstall.version keeps the rolled-back-from version")
def test_rollback_recovers_data_and_hub_agrees():
    if _supervisor(STORE)["version"] != "2.0.0":
        # The hub's own rollback timeout: a rollback stops a crash-looping container and restores
        # its data, which can take longer than the default 5 s request timeout.
        django(f"from broker import supervisor; supervisor.request('POST', '/apps/{STORE}/rollback', "
               f"timeout=supervisor.START_TIMEOUT); print('{{}}')")
    poll("supervisor back on 2.0.0", lambda: _supervisor(STORE)["version"] == "2.0.0", 120, interval=3)
    _data_intact()
    hub = info(STORE)["version"]
    if hub != "2.0.0":
        raise PlatformGap(f"supervisor runs 2.0.0, hub says {hub}")


def test_uninstall_removes_token_routes_and_subscriptions():
    tok, app_port = token(STORE), port(STORE)
    django(f"from broker import services; services.uninstall({STORE!r}, purge=True); print('{{}}')")

    assert broker_rpc(tok, "state.keys", {"app": STORE}).status_code == 403
    assert django(f"""
import json
from broker.models import AppInstall, AppSubscription
print(json.dumps([AppInstall.objects.filter(app_id={STORE!r}).exists(),
                  AppSubscription.objects.filter(app_id={STORE!r}).exists()]))
""") == [False, False]
    assert _supervisor(STORE) is None
    for name, kind in ((f"bdh-app-{STORE}", "container"), (f"bdh-app-{STORE}-data", "volume"),
                       (f"bdh-app-{STORE}", "network")):
        poll(f"{kind} {name} removed", lambda: inspect(name, kind) is None, 60)
    # Uninstalling from another process (manage.py) reaches the server's spec
    # cache at its next one-minute re-read.
    poll(f"/apps/{STORE}/ gone", lambda: get(f"/apps/{STORE}/").status_code == 404, 90, interval=3)
    try:
        resp = requests.get(f"http://localhost:{app_port}/{STORE}/files/data", timeout=10)
        assert resp.status_code != 200, f"old app port still serves the app: {resp.text[:200]}"
    except requests.ConnectionError:
        pass


@gap("uninstall (even with purge) leaves the app's hub-side state and settings behind")
def test_uninstall_purges_hub_side_data():
    left = django(f"""
import json
from hub_settings.models import AppSetting, AppState
print(json.dumps({{"state": AppState.objects.filter(app_id={STORE!r}).count(),
                  "settings": AppSetting.objects.filter(app_id={STORE!r}).count()}}))
""")
    if any(left.values()):
        raise PlatformGap(f"left behind after uninstall: {left}")
