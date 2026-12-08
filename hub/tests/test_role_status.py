"""M8a-1 (f2, plan §2.10): role status lines and their invalidation.

- each role gets its own line, and a container app gets a status ticket for that role only when its manifest
  asks (``status_ticket: true``); a guest's line is never built with an admin ticket;
- an invalidation shows the hub's own "Checking..." for the roles it names, never the old text, and never
  restores the old text as good (stale or fresh) until the app answers again;
- a pull that was running when the invalidation came is never cached as fresh;
- a sleeping app's invalidated line stays "Checking..." and the tile doesn't wake it (the hub's wake does);
- r1 H1: an invalidation landing at any cache write boundary of a pull (fresh, asleep) is never lost: the line
  the pull leaves is "Checking..." until the app answers again;
- r1 H3: a status read never starts a sleeping app itself, with no line cached (a restart) or an aged one
  (invalidated or not): at most it asks ``broker.wake``, whose start is conditional, so an admin's stop stands;
- :func:`hub.status.pull` replaces it at once.
(The status ticket admits ``appliances.view`` only: appliances/tests/test_app_authorize.py and
test_app_history.py "a status ticket".)
"""
import threading
import time
from datetime import timedelta
from unittest import mock

from django.core.cache import cache
from django.test import TestCase, TransactionTestCase, override_settings

from broker import lifecycle, remote, tickets
from broker.tests.base import TEST_IMAGE, make_install, manifest, open_to_guests, reset_broker, save_all
from broker.tests.base import supervisor_runs_installs
from broker.tests.test_remote import STATUS, FakeApp
from hub import status
from hub.plugins import ADMIN, GUEST, PluginSpec, Status, Tile

STATE = {}


def role_status(mode):
    if STATE.get("asleep"):
        raise remote.Asleep("roles", 3600)
    gate = STATE.get("gate")
    if gate is not None:
        STATE["entered"].set()
        gate.wait(5)
    STATE.setdefault("calls", []).append(mode)
    return Status(f"{STATE.get('text', 'one')} for {mode}")


PLUGINS = (PluginSpec(id="roles", app="roles", status="hub.tests.test_role_status.role_status",
                      tiles=(Tile(title="Roles", url_name="hub_settings_location", icon="wifi/hub/icon.svg",
                                  section="more"),)),)


def line(mode):
    return status.home_data(mode)["status"]["roles"]


@override_settings(HUB_PLUGINS=PLUGINS)
class InvalidationTests(TestCase):
    def setUp(self):
        open_to_guests(self)
        cache.clear()
        STATE.clear()

    def test_each_role_has_its_own_line(self):
        self.assertEqual(line(GUEST)["text"], "one for guest")
        self.assertEqual(line(ADMIN)["text"], "one for admin")

    def test_invalidated_shows_checking_never_the_old_text(self):
        line(GUEST), line(ADMIN)
        status.invalidate(["roles"], "test")
        with mock.patch.object(status, "_run_hook", side_effect=RuntimeError("down")):
            # The app can't answer: still "Checking...", never the old line as stale.
            for mode in (GUEST, ADMIN):
                got = line(mode)
                self.assertEqual(got["text"], status.CHECKING_TEXT)
                self.assertTrue(got["checking"])
                self.assertFalse(got["stale"])
                self.assertNotIn("rows", got)
        STATE["text"] = "two"
        self.assertEqual(line(GUEST)["text"], "two for guest")  # it answered: its own line again
        self.assertNotIn("checking", line(GUEST))

    def test_only_the_named_roles(self):
        line(GUEST), line(ADMIN)
        status.invalidate(["roles"], "test", modes=(None, ADMIN))
        with mock.patch.object(status, "_run_hook", side_effect=RuntimeError("down")):
            self.assertEqual(line(ADMIN)["text"], status.CHECKING_TEXT)
        self.assertEqual(line(GUEST)["text"], "one for guest")
        self.assertEqual(STATE["calls"], [GUEST, ADMIN])  # the guest line stayed cached

    def test_a_pull_running_across_an_invalidation_is_not_cached_fresh(self):
        STATE.update(gate=threading.Event(), entered=threading.Event())
        job = status._status_job(PLUGINS[0], GUEST)
        future = status._executor.submit(status._run_hook, *job)
        self.assertTrue(STATE["entered"].wait(5))
        status.invalidate(["roles"], "test")  # lands while the hook reads the old state
        STATE["gate"].set()
        entry = future.result(5)
        self.assertTrue(entry["invalidated"])
        self.assertIsNone(cache.get(status._fresh_key("status", "roles", GUEST)))
        STATE.pop("gate")
        with mock.patch.object(status, "_run_hook", side_effect=RuntimeError("down")):
            self.assertEqual(line(GUEST)["text"], status.CHECKING_TEXT)

    def test_pull_replaces_checking(self):
        line(GUEST), line(ADMIN)
        status.invalidate(["roles"], "test")
        STATE["text"] = "fresh"
        self.assertEqual(status.pull("roles"), 2)  # one per role
        with mock.patch.object(status, "_run_hook", side_effect=AssertionError("served from the cache")):
            self.assertEqual(line(GUEST)["text"], "fresh for guest")
            self.assertEqual(line(ADMIN)["text"], "fresh for admin")

    def test_an_invalidation_at_any_cache_write_boundary_is_never_lost(self):
        """The class test for r1 H1: for every cache write a pull makes (on the fresh path, and on the asleep
        path serving a last good line), an invalidation from another thread lands just before it and just
        after it. Whatever the interleaving, the line afterwards is "Checking...", never the old text."""
        for path in ("fresh", "asleep"):
            n = self._writes(path)
            self.assertGreater(n, 0)
            for at in range(1, 2 * n + 1):
                with self.subTest(path=path, at=at):
                    self._race(path, at)

    def _prepare(self, path):
        cache.clear()
        STATE.clear()
        status._INV.clear()
        if path == "asleep":
            line(GUEST)  # a last good line, young enough to serve while it sleeps
            cache.delete(status._fresh_key("status", "roles", GUEST))
            STATE["asleep"] = True

    def _writes(self, path):
        self._prepare(path)
        spy = _Boundary(status.cache, at=None)
        with mock.patch.object(status, "cache", spy):
            status._run_hook(*status._status_job(PLUGINS[0], GUEST))
        return spy.n

    def _race(self, path, at):
        self._prepare(path)
        spy = _Boundary(status.cache, at=at)
        with mock.patch.object(status, "cache", spy):
            status._run_hook(*status._status_job(PLUGINS[0], GUEST))
            spy.join()
        self.assertTrue(spy.fired)
        STATE.pop("asleep", None)
        with mock.patch.object(status, "_run_hook", side_effect=RuntimeError("down")):
            got = line(GUEST)
        self.assertEqual(got["text"], status.CHECKING_TEXT)

    def test_an_unknown_app_is_ignored(self):
        self.assertEqual(status.pull("nope"), 0)
        self.assertEqual(status.invalidate(["", "nope"], "test"), ["nope"])


class _Boundary:
    """``status.cache`` with a hook at each write: at write boundary ``at`` (before write 1 is 1, after it 2,
    ...), another thread invalidates the app and is given 0.2 s to finish."""

    def __init__(self, real, at):
        self.real, self.at, self.n, self.k = real, at, 0, 0
        self.owner = threading.get_ident()
        self.fired, self.threads = False, []

    def _boundary(self):
        if threading.get_ident() != self.owner:
            return
        self.k += 1
        if self.k == self.at:
            self.fired = True
            t = threading.Thread(target=status.invalidate, args=(["roles"], "race"))
            t.start()
            t.join(0.2)
            self.threads.append(t)

    def _write(self, name, *a, **kw):
        self._boundary()
        if threading.get_ident() == self.owner:
            self.n += 1
        out = getattr(self.real, name)(*a, **kw)
        self._boundary()
        return out

    def set(self, *a, **kw):
        return self._write("set", *a, **kw)

    def delete(self, *a, **kw):
        return self._write("delete", *a, **kw)

    def __getattr__(self, name):
        return getattr(self.real, name)

    def join(self):
        for t in self.threads:
            t.join(5)
            assert not t.is_alive()


class _Remote:
    """A container app, "cams", on demand, served by a FakeApp."""

    def setUp(self):
        open_to_guests(self)
        reset_broker()
        cache.clear()
        self.addCleanup(reset_broker)
        self.install = make_install(runtime="container", lifecycle="on_demand", manifest_image=TEST_IMAGE,
                                    manifest=manifest(wake_every=3600, status_ticket=True))
        supervisor_runs_installs(self)
        self.app = FakeApp(self.install, {"status": STATUS})
        self.awake = True
        self.starts = 0
        for p in (mock.patch("broker.remote.requests.request", side_effect=self.request),
                  mock.patch("broker.supervisor.enabled", return_value=True),
                  mock.patch("broker.supervisor.start", side_effect=self.start),
                  mock.patch("broker.supervisor.health", side_effect=lambda app_id: {"healthy": self.awake})):
            p.start()
            self.addCleanup(p.stop)

    def request(self, *args, **kwargs):
        if not self.awake:
            import requests

            raise requests.ConnectionError("refused")
        return self.app(*args, **kwargs)

    def start(self, app_id, wait=False, if_desired=None, not_after=None):
        self.starts += 1
        self.awake = True
        return {"healthy": True}

    def poll(self, mode):
        cache.delete(status._fresh_key("status", "cams", mode))
        return status.home_data(mode)["status"].get("cams")



@override_settings(HUB_PLUGINS=())
class RemoteRoleStatusTests(_Remote, TestCase):
    """A container app: the status ticket, and a sleeping app's "Checking..."."""

    def tickets_sent(self):
        return [(b["mode"], b.get("ticket")) for _m, _p, b in self.app.calls if b and b.get("hook") == "status"]

    def test_each_role_gets_a_ticket_for_that_role_only(self):
        self.poll(GUEST), self.poll(ADMIN)
        sent = self.tickets_sent()
        self.assertEqual([m for m, _t in sent], [GUEST, ADMIN])
        self.install.refresh_from_db()
        fence = {"app_id": "cams", "install_pk": self.install.pk, "generation": self.install.generation}
        for mode, ticket in sent:
            self.assertEqual(tickets.verify_status(ticket, **fence).cls, mode)
            with self.assertRaises(tickets.BadTicket):  # a status ticket is never a read ticket
                tickets.verify_read(ticket, vid="", **fence)

    def test_no_ticket_unless_the_manifest_asks(self):
        for flag in (None, False, "true", 1):
            with self.subTest(flag=flag):
                m = manifest(wake_every=3600)
                if flag is not None:
                    m["status_ticket"] = flag
                self.install.manifest = m
                save_all(self.install)
                remote.installs_changed()
                self.app.calls.clear()
                self.poll(ADMIN)
                self.assertEqual(self.tickets_sent(), [(ADMIN, None)])
                self.assertIsNone(remote.status_ticket("cams", ADMIN))
        self.install.manifest = manifest(wake_every=3600, status_ticket=True)
        save_all(self.install)
        self.assertIsNone(remote.status_ticket("cams", None))  # no role, no ticket
        self.assertIsNone(remote.status_ticket("cams", "owner"))

    def test_a_sleeping_app_shows_checking_and_is_not_woken_for_it(self):
        self.poll(GUEST)
        self.awake = False
        lifecycle.forget("cams")
        status.invalidate(["cams"], "test")
        with mock.patch("broker.supervisor.get_app", return_value={"running": False}), \
                mock.patch.object(status, "CHECKING_TTL", 0.2):
            got = self.poll(GUEST)
            self.assertEqual(got["text"], status.CHECKING_TEXT)
            self.assertEqual(self.starts, 0)
            # Served for CHECKING_TTL only, so the tile asks again soon after the hub's wake.
            time.sleep(0.3)
            self.assertIsNone(cache.get(status._fresh_key("status", "cams", GUEST)))
        self.awake = True
        self.assertGreater(status.pull("cams"), 0)
        self.assertEqual(status.home_data(GUEST)["status"]["cams"]["text"], STATUS["text"])
        self.assertEqual(self.starts, 0)


@override_settings(HUB_PLUGINS=())
class SleepingStatusTests(_Remote, TransactionTestCase):
    """r1 H3: no read of a sleeping app (its status line, or any other tile hook) undoes an admin's stop.
    Committed (TransactionTestCase): the status pool's threads read and write the database."""

    def setUp(self):
        super().setUp()
        self.install.manifest = manifest(wake_every=3600, status_ticket=True, hooks=["status"])
        save_all(self.install)
        remote.installs_changed()
        self.desired = "idle"
        self.conditions = []
        status._asked.clear()
        self.addCleanup(status._asked.clear)
        p = mock.patch("broker.supervisor.get_app",
                       side_effect=lambda app_id, **kw: {"running": self.awake, "desired": self.desired})
        p.start()
        self.addCleanup(p.stop)

    def start(self, app_id, wait=False, if_desired=None, not_after=None):
        """The supervisor: a conditional start compares the desired state."""
        from broker import supervisor

        self.conditions.append(if_desired)
        if if_desired is not None and if_desired != self.desired:
            raise supervisor.Conflict("no", 409, {"kind": "desired_changed", "desired": self.desired})
        return super().start(app_id, wait=wait, if_desired=if_desired)

    def stopped_by_admin(self):
        self.awake = False
        self.desired = "stopped"
        lifecycle.forget("cams")

    def age(self, invalidated):
        self.poll(GUEST)
        key = status._last_key("status", "cams", GUEST, status._stamp("cams"))
        last = cache.get(key)
        cache.set(key, {**last, "updated": last["updated"] - 7200}, 86400)
        if invalidated:
            status.invalidate(["cams"], "test")

    def wake_runs(self):
        from django.utils import timezone

        from broker import wake

        return wake.run_due(now=timezone.now() + timedelta(seconds=wake.WINDOW + 1))

    def test_no_line_cached_never_starts_it(self):
        """A restart (empty cache): nothing shown, no start; the wake asked for is time-driven (unscoped) and
        conditional, and is dropped."""
        from broker.models import WakeState

        self.stopped_by_admin()
        self.assertIsNone(self.poll(GUEST))
        self.assertEqual((self.starts, self.conditions), (0, []))
        self.assertIsNone(WakeState.objects.get(install_id=self.install.pk).deferred_scope)
        self.assertEqual(self.wake_runs(), [("cams", "desired_stopped")])
        self.assertEqual(self.starts, 0)

    def test_an_aged_line_never_starts_it(self):
        from broker.models import WakeState

        self.age(invalidated=False)
        self.stopped_by_admin()
        got = self.poll(GUEST)
        self.assertTrue(got["stale"])
        self.assertEqual(got["text"], STATUS["text"])
        self.assertEqual((self.starts, self.conditions), (0, []))
        self.assertTrue(WakeState.objects.filter(install_id=self.install.pk).exists())
        self.assertEqual(self.wake_runs(), [("cams", "desired_stopped")])
        self.assertEqual(self.starts, 0)

    def test_an_aged_invalidated_line_never_starts_it(self):
        """"Checking..." stays; the line's age alone asks for the time-driven (unscoped) wake, which is
        conditional, so the admin's stop stands."""
        from broker.models import WakeState

        self.age(invalidated=True)
        self.stopped_by_admin()
        self.assertEqual(self.poll(GUEST)["text"], status.CHECKING_TEXT)
        self.assertEqual((self.starts, self.conditions), (0, []))
        self.assertIsNone(WakeState.objects.get(install_id=self.install.pk).deferred_scope)
        self.assertEqual(self.wake_runs(), [("cams", "desired_stopped")])
        self.assertEqual(self.starts, 0)

    def test_an_invalidation_alone_never_asks_for_a_wake(self):
        """r2 H1: a keyless invalidation of a young line shows "Checking..." and asks nothing, so a wake's
        timing never tells an app of a change it may not see (only the line's age asks)."""
        from broker.models import WakeState

        self.poll(GUEST)
        self.awake = False
        lifecycle.forget("cams")
        status.invalidate(["cams"], "test")
        for _ in range(3):
            self.assertEqual(self.poll(GUEST)["text"], status.CHECKING_TEXT)
        self.assertFalse(WakeState.objects.exists())
        self.assertEqual(self.starts, 0)

    def test_a_status_read_asks_for_a_wake_at_most_every_so_often(self):
        from broker.models import WakeState

        self.awake = False
        lifecycle.forget("cams")
        for _ in range(5):
            self.poll(GUEST)
        self.assertEqual(WakeState.objects.get(install_id=self.install.pk).coalesced, 0)  # one, not five
        self.assertEqual(self.starts, 0)
        self.assertEqual(self.wake_runs(), [("cams", "woken")])
        self.assertEqual(self.conditions, ["idle"])

    def test_every_other_read_starts_it_only_on_condition(self):
        """The class beyond status lines: a tile hook that may wake (shortcuts here; cards take the same
        path) asks for a conditional start, which an admin's stop refuses."""
        self.install.manifest = manifest(wake_every=3600, status_ticket=True, hooks=["status", "shortcuts"])
        save_all(self.install)
        remote.installs_changed()
        self.app.replies["shortcuts"] = []
        self.stopped_by_admin()
        status.all_shortcuts()
        self.assertEqual(self.starts, 0)
        self.assertNotIn(None, self.conditions)
        self.assertIn("idle", self.conditions)
