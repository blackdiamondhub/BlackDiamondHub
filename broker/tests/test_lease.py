"""App leases (broker/leases.py): one install, update or uninstall of an app at a time,
from any process, and a lease left behind by a dead process can be taken over."""
import io
import threading
import time
import uuid
from contextlib import ExitStack
from datetime import timedelta
from unittest.mock import patch

from django.core.management import call_command
from django.db import connections
from django.test import TestCase, TransactionTestCase, override_settings, skipUnlessDBFeature
from django.utils import timezone

from broker import catalog, leases, services
from broker.models import AppInstall, AppLease

from .base import reset_broker
from .test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, catalog_data, version


@override_settings(**SUPERVISOR)
class LeaseTests(SupervisorMixin, CatalogTestCase, TestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        patcher = patch.object(services, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("broker.remote.fetch_manifest")
        patcher.start()
        self.addCleanup(patcher.stop)

    def install(self, *versions, **kw):
        self.served = catalog_data(*versions)
        catalog.refresh(force=True)
        return services.install("hello", **kw)

    def newer(self):
        self.served = catalog_data(version("1.1.0"), version("1.0.0"))
        catalog.refresh(force=True)

    def age(self, **kw):
        AppLease.objects.update(**kw)

    def test_an_uninstall_waits_for_an_update_and_an_update_for_an_uninstall(self):
        # Each lease is taken as another process would (not this thread's current one).
        self.install()
        self.newer()
        lease = leases.acquire("hello", "update")
        with self.assertRaises(services.Busy):
            services.uninstall("hello", purge=True)
        lease.release()
        self.assertTrue(AppInstall.objects.exists())
        self.assertIn("hello", self.sup.apps)
        lease = leases.acquire("hello", "uninstall")
        for attempt in (lambda: services.update_to("hello", "1.1.0"), lambda: services.install("hello")):
            with self.assertRaises(services.Busy):
                attempt()
        lease.release()
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")
        # Nothing is left held afterwards.
        self.assertFalse(AppLease.objects.exists())
        self.assertEqual(services.update_to("hello", "1.1.0").version, "1.1.0")
        services.uninstall("hello")
        self.assertFalse(AppLease.objects.exists())

    def test_a_new_install_waits_for_another_install(self):
        self.served = catalog_data()
        catalog.refresh(force=True)
        lease = leases.acquire("hello", "install")
        with self.assertRaises(services.Busy):
            services.install("hello")
        lease.release()
        self.assertFalse(AppInstall.objects.exists())

    def test_the_install_handed_to_a_job_holds_until_it_finishes(self):
        record = self.install(wait=False)
        self.assertTrue(record.lease_token)
        self.assertEqual(AppLease.objects.get().op, leases.PENDING)
        self.assertTrue(leases.busy("hello"))
        with self.assertRaises(services.Busy):
            services.uninstall("hello", purge=True)
        services.finish("hello", lease_token=record.lease_token)
        self.assertFalse(AppLease.objects.exists())
        self.assertFalse(leases.busy("hello"))

    def test_a_lease_from_before_a_restart_is_taken_over(self):
        self.install()
        leases.acquire("hello", "update")
        self.age(boot_id="an-earlier-boot")
        self.assertFalse(leases.busy("hello"))
        self.assertEqual(services.uninstall("hello")["deleted"], "hello")
        self.assertFalse(AppLease.objects.exists())

    def test_a_stale_heartbeat_is_taken_over_only_when_the_supervisor_is_idle(self):
        self.install()
        leases.acquire("hello", "update")
        self.age(heartbeat=timezone.now() - timedelta(seconds=leases.STALE_AFTER + 5))
        self.sup.status = "installing"
        self.assertTrue(leases.busy("hello"))
        with self.assertRaises(services.Busy):
            services.uninstall("hello")
        self.sup.status = "installed"
        self.assertFalse(leases.busy("hello"))
        services.uninstall("hello")
        self.assertFalse(AppInstall.objects.exists())

    def test_a_fresh_heartbeat_is_never_taken_over(self):
        self.install()
        leases.acquire("hello", "update")
        with self.assertRaises(services.Busy):
            services.uninstall("hello")

    def test_a_holder_that_was_taken_over_changes_nothing(self):
        record = self.install(wait=False)
        self.age(boot_id="an-earlier-boot")
        with leases.holding(leases.acquire("hello", "uninstall")) as theirs:
            with self.assertRaises(leases.Lost):
                services.finish("hello", lease_token=record.lease_token)
            self.assertTrue(AppLease.objects.filter(token=theirs.token).exists())

    # --- fencing: the handoff is single-use and a superseded holder writes nothing ---

    def writes(self):
        """(PUT/DELETE requests the supervisor got, the record as stored)."""
        sent = [r.method for r in self.sup.requests if r.method in ("PUT", "DELETE")]
        return sent, AppInstall.objects.filter(app_id="hello").values_list("version", "enabled").first()

    def test_a_handoff_is_adopted_once(self):
        record = self.install(wait=False)
        handed = record.lease_token
        lease = leases.adopt("hello", handed)
        # The lease has a new token: the handoff can't be adopted again ...
        self.assertNotEqual(lease.token, handed)
        with self.assertRaises(leases.Lost):
            leases.adopt("hello", handed)
        with self.assertRaises(leases.Lost):
            services.finish("hello", lease_token=handed)
        # ... and the caller that handed it off can't write with it any more.
        stale = leases.Lease("hello", leases.PENDING, handed)
        with self.assertRaises(leases.Lost):
            with stale.fence():
                pass
        self.assertEqual(AppLease.objects.get().token, lease.token)
        lease.release()

    def test_a_handoff_belongs_to_its_install_attempt(self):
        first = self.install(wait=False)
        # The hub restarts before the job runs; a new attempt (an update) takes over and hands off.
        self.age(boot_id="an-earlier-boot")
        self.newer()
        second = services.update_to("hello", "1.1.0", wait=False)
        self.assertNotEqual(first.lease_token, second.lease_token)
        before = self.writes()
        with self.assertRaises(leases.Lost):
            services.finish("hello", lease_token=first.lease_token)
        self.assertEqual(self.writes(), before)
        # Without a token nothing can take a live handoff either.
        with self.assertRaises(services.Busy):
            services.finish("hello")
        self.assertEqual(services.finish("hello", lease_token=second.lease_token).version, "1.1.0")
        self.assertFalse(AppLease.objects.exists())

    def superseded(self):
        """A lease this thread holds that another process has since taken over."""
        mine = leases.acquire("hello", "update")
        self.age(boot_id="an-earlier-boot")
        theirs = leases.acquire("hello", "uninstall")
        return mine, theirs

    def test_a_superseded_holder_makes_no_supervisor_calls_or_record_writes(self):
        self.install()
        self.newer()
        operations = {
            "uninstall": lambda: services.uninstall("hello", purge=True),
            "update": lambda: services.update_to("hello", "1.1.0"),
            "update, no wait": lambda: services.update_to("hello", "1.1.0", wait=False),
            "install": lambda: services.install("hello", "1.1.0"),
            "finish": lambda: services._finish(AppInstall.objects.get(), 5),
            "restore": lambda: services._restore(AppInstall.objects.get(), {"version": "0.9.0"}, reput=True),
        }
        for name, operation in operations.items():
            with self.subTest(name):
                mine, theirs = self.superseded()
                before = self.writes()
                with leases.holding(mine):
                    with self.assertRaises(leases.Lost):
                        operation()
                self.assertEqual(self.writes(), before)
                self.assertIn("hello", self.sup.apps)
                self.assertEqual(AppInstall.objects.get().version, "1.0.0")
                # The lease that took over is untouched.
                self.assertEqual(AppLease.objects.get().token, theirs.token)
                theirs.release()

    def test_a_superseded_new_install_leaves_nothing_behind(self):
        self.served = catalog_data()
        catalog.refresh(force=True)
        mine = leases.acquire("hello", "install")
        self.age(boot_id="an-earlier-boot")
        theirs = leases.acquire("hello", "install")
        with leases.holding(mine):
            with self.assertRaises(leases.Lost):
                services.install("hello")
        self.assertFalse(AppInstall.objects.exists())
        self.assertEqual(self.sup.apps, {})
        theirs.release()

    def test_heartbeats_keep_a_long_operation_alive(self):
        lease = leases.acquire("hello", "update")
        self.age(heartbeat=timezone.now() - timedelta(hours=1))
        lease.beat(force=True)
        self.assertGreater(AppLease.objects.get().heartbeat, timezone.now() - timedelta(minutes=1))
        AppLease.objects.all().delete()
        with self.assertRaises(leases.Lost):
            lease.beat(force=True)

    # --- an operation that gives up while the supervisor is still working ---

    def test_a_timed_out_install_keeps_its_lease_until_the_supervisor_is_idle(self):
        # A real install, update and finish whose wait outlasts the stale interval and then
        # times out: the supervisor is still pulling, so nothing may take the app over yet.
        def clean():
            AppLease.objects.all().delete()
            AppInstall.objects.all().delete()
            self.sup.apps.clear()
            self.sup.status = "installed"

        def fresh_install():
            self.served = catalog_data()
            catalog.refresh(force=True)
            return lambda: services.install("hello", timeout=0.3)

        def update():
            self.install()
            self.newer()
            return lambda: services.update_to("hello", "1.1.0", timeout=0.3)

        def finish():
            self.served = catalog_data()
            catalog.refresh(force=True)
            record = services.install("hello", wait=False)
            return lambda: services.finish("hello", timeout=0.3, lease_token=record.lease_token)

        real_sleep = time.sleep
        with patch.object(leases, "STALE_AFTER", 0.15), patch.object(leases, "BEAT_EVERY", 0.05), \
                patch.object(services, "sleep", lambda s: real_sleep(0.05)):
            for name, setup in (("install", fresh_install), ("update", update), ("finish", finish)):
                with self.subTest(name):
                    clean()
                    attempt = setup()
                    self.sup.status = "installing"
                    with self.assertRaisesRegex(services.ServiceError, "still installing"):
                        attempt()
                    # Kept, and stale by now: still not takeable while the supervisor works.
                    self.assertTrue(AppLease.objects.exists())
                    real_sleep(0.25)
                    self.assertTrue(leases.busy("hello"))
                    with self.assertRaises(services.Busy):
                        services.uninstall("hello", purge=True)
                    with self.assertRaises(services.Busy):
                        leases.acquire("hello", "update")
                    self.assertIn("hello", self.sup.apps)
                    # The supervisor finishes: now the app can be changed again.
                    self.sup.status = "installed"
                    self.assertFalse(leases.busy("hello"))
                    services.uninstall("hello", purge=True)
                    self.assertFalse(AppLease.objects.exists())
                    self.assertNotIn("hello", self.sup.apps)

    def test_a_failed_install_frees_its_lease_at_once(self):
        # The supervisor gave up (failed), so it isn't working on the app: nothing to wait for.
        self.served = catalog_data()
        catalog.refresh(force=True)
        self.sup.status = "failed"
        with self.assertRaises(services.InstallFailed):
            services.install("hello", timeout=5)
        self.assertFalse(AppLease.objects.exists())

    def test_scheduled_updates_skip_a_busy_app(self):
        self.install()
        self.newer()
        lease = leases.acquire("hello", "uninstall")
        self.assertEqual(services.update_all(), {"hello": "busy"})
        out = io.StringIO()
        call_command("app_autoupdate", stdout=out)
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")
        lease.release()
        self.assertEqual(services.update_all(), {"hello": "updated 1.1.0"})

    # --- finish under contention: a result for every attempt, failure only for a live one ---
    #
    # However finish loses the lease, it ends one of three ways: SUPERSEDED when a newer
    # attempt is confirmed (and the newer attempt's row and lease untouched), quietly when the
    # app is gone, a lease error while its own attempt is still the current one. Never
    # "done" with no result, never "failed" for an attempt that was replaced.

    def run_finish(self, attempt, token=None):
        from broker import jobs

        jobs.clear()
        self.addCleanup(jobs.clear)
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        jobs.start("hello", "Installing", services.finish, "hello", attempt, lease_token=token)
        return jobs.get("hello")

    def as_another_process(self, fn):
        """Run ``fn`` the way another hub process would: not under this thread's lease."""
        saved = leases.current()
        leases._local.lease = None
        try:
            return fn()
        finally:
            leases._local.lease = saved

    def reinstall_for_guests(self):
        """After a hub restart, a newer attempt: uninstall, then install with "Show to guests"."""
        self.age(boot_id="an-earlier-boot")

        def reinstall():
            services.uninstall("hello")
            return services.install("hello", show_to_guests=True, wait=False)
        newer = self.as_another_process(reinstall)
        self.assertTrue(AppInstall.objects.get().guest_opt_in)
        return newer

    def state(self):
        """The record and lease as they are: what a stale finish must not change."""
        row = AppInstall.objects.filter(app_id="hello").values_list(
            "install_attempt", "version", "enabled", "manifest_image", "guest_opt_in",
            "guest_opt_in_attempt").first()
        return row, list(AppLease.objects.values_list("token", "op", "boot_id"))

    def assert_settled(self, job, attempt, newer_state=None, current_error=False):
        """The rule above, from the job and the database alone."""
        row = AppInstall.objects.filter(app_id="hello").first()
        if row is None:
            self.assertEqual(job["state"], "done", job)
            self.assertNotIn("result", job["info"])
        elif str(row.install_attempt) != str(attempt):
            self.assertEqual((job["state"], job["info"].get("result")), ("done", services.SUPERSEDED), job)
            if newer_state is not None:
                self.assertEqual(self.state(), newer_state, "the stale finish changed the newer attempt")
        elif current_error:
            self.assertEqual(job["state"], "failed", job)
            self.assertRegex(job["error"], "lease|taken over|being|installing|updating|finishing")
        else:
            self.assertEqual(job["state"], "done", job)
            self.assertIn(job["info"].get("result"), (services.VERIFIED, services.PENDING), job)

    def test_a_rejected_handoff_of_a_replaced_attempt_says_superseded(self):
        # Path 1: the old token is refused before adoption.
        first = self.install(wait=False)
        self.reinstall_for_guests()
        newer = self.state()
        job = self.run_finish(first.install_attempt, first.lease_token)
        self.assertEqual(job["info"].get("result"), services.SUPERSEDED)
        self.assert_settled(job, first.install_attempt, newer)

    def test_a_lease_lost_while_finishing_a_replaced_attempt_says_superseded(self):
        # Path 2: adopted, then a newer attempt takes over mid-finish.
        first = self.install(wait=False)
        real = services.wait_installed
        seen = {}

        def wait(app_id, timeout=services.INSTALL_TIMEOUT):
            if not seen:
                seen["newer"] = self.reinstall_for_guests()
                seen["state"] = self.state()
            return real(app_id, timeout)
        with patch.object(services, "wait_installed", wait):
            job = self.run_finish(first.install_attempt, first.lease_token)
        self.assertTrue(seen)
        self.assertEqual(job["info"].get("result"), services.SUPERSEDED)
        self.assert_settled(job, first.install_attempt, seen["state"])

    def test_a_heal_that_races_a_newer_attempt_says_superseded(self):
        # Path 3: Settings heals an install the hub lost track of; a newer attempt takes the
        # lease after the heal checked it and before its tokenless finish takes it.
        from broker import jobs
        from hub_settings import apps_views

        first = self.install(wait=False)
        self.age(boot_id="an-earlier-boot")  # the hub restarted: the handoff is nobody's
        real_busy = leases.busy
        seen = {}

        def racing(app_id):
            if seen:
                return real_busy(app_id)
            free = real_busy(app_id)
            with patch.object(leases, "busy", real_busy):
                seen["newer"] = self.reinstall_for_guests()
            seen["state"] = self.state()
            return free
        jobs.clear()
        self.addCleanup(jobs.clear)
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        with patch.object(leases, "busy", racing):
            apps_views._heal(AppInstall.objects.get(), {"status": "installed"})
        job = jobs.get("hello")
        self.assertTrue(seen, "the heal didn't run")
        self.assertEqual(job["info"].get("result"), services.SUPERSEDED)
        self.assert_settled(job, first.install_attempt, seen["state"])

    def test_a_lease_lost_by_the_current_attempt_is_still_an_error(self):
        cases = {
            "handoff taken over": "token",
            "live lease, no token": "busy",
            "taken over mid-finish": "mid",
        }
        for name, how in cases.items():
            with self.subTest(name):
                AppLease.objects.all().delete()
                AppInstall.objects.all().delete()
                first = self.install(wait=False)
                token = first.lease_token
                wait = services.wait_installed
                if how == "token":
                    self.age(boot_id="an-earlier-boot")
                    leases.acquire("hello", "uninstall")
                elif how == "busy":
                    token = None
                else:
                    real = services.wait_installed

                    def wait(app_id, timeout=services.INSTALL_TIMEOUT):
                        self.age(boot_id="an-earlier-boot")
                        leases.acquire("hello", "update")
                        return real(app_id, timeout)
                with patch.object(services, "wait_installed", wait):
                    before = self.state()
                    job = self.run_finish(first.install_attempt, token)
                self.assert_settled(job, first.install_attempt, current_error=True)
                if how != "mid":
                    self.assertEqual(self.state(), before)
                self.assertEqual(AppLease.objects.count(), 1, "the other holder's lease went")

    def test_finishing_an_uninstalled_app_is_a_quiet_no_op(self):
        first = self.install(wait=False)
        self.age(boot_id="an-earlier-boot")
        self.as_another_process(lambda: services.uninstall("hello"))
        job = self.run_finish(first.install_attempt, first.lease_token)
        self.assert_settled(job, first.install_attempt)
        self.assertFalse(AppInstall.objects.exists())
        self.assertFalse(AppLease.objects.exists())

    def test_every_lease_step_of_finish_settles_by_the_rule(self):
        # The class, not the instances: take the lease away before each lease call finish
        # makes (adopt, every fence, check and beat, wherever they are), with and without a
        # newer attempt confirmed, and check the outcome against the rule.
        names = ("fence", "check", "beat")
        original = {name: getattr(leases.Lease, name) for name in names}

        def wrapped(before):
            stack = ExitStack()
            for name in names:
                def call(lease, *a, _name=name, **kw):
                    before(_name)
                    return original[_name](lease, *a, **kw)
                stack.enter_context(patch.object(leases.Lease, name, call))
            return stack

        steps = []
        first = self.install(wait=False)
        with wrapped(steps.append):
            job = self.run_finish(first.install_attempt, first.lease_token)
        self.assertEqual(job["state"], "done", job)
        self.assertGreaterEqual(steps.count("fence"), 2, steps)

        def take_over(newer):
            self.age(boot_id="an-earlier-boot")
            leases.acquire("hello", "update")
            if newer:
                attempt = uuid.uuid4()
                AppInstall.objects.filter(app_id="hello").update(
                    install_attempt=attempt, guest_opt_in=True, guest_opt_in_attempt=attempt)
        for at in range(-1, len(steps)):  # -1: before adopt
            for newer in (True, False):
                with self.subTest(step=steps[at] if at >= 0 else "adopt", n=at, newer=newer):
                    AppLease.objects.all().delete()
                    AppInstall.objects.all().delete()
                    first = self.install(wait=False)
                    seen, count = {}, [0]
                    if at == -1:
                        take_over(newer)
                        seen["state"] = self.state()

                    def cut(name):
                        if count[0] == at and not seen:
                            take_over(newer)
                            seen["state"] = self.state()
                        count[0] += 1
                    with wrapped(cut):
                        job = self.run_finish(first.install_attempt, first.lease_token)
                    self.assertTrue(seen, "the lease was never taken")
                    self.assert_settled(job, first.install_attempt, seen["state"], current_error=True)


@skipUnlessDBFeature("has_select_for_update")
class LeaseRaceTests(TransactionTestCase):
    """On the real database: a takeover can't land in the middle of a fenced write."""

    def test_a_takeover_waits_for_a_fenced_write_and_then_fences_the_old_holder(self):
        mine = leases.acquire("hello", "update")
        AppLease.objects.update(boot_id="an-earlier-boot")  # takeable from here on
        inside, events = threading.Event(), []

        def holder():
            try:
                with mine.fence():
                    inside.set()
                    time.sleep(0.5)  # the takeover below is waiting meanwhile
                    events.append("write committed")
            finally:
                connections.close_all()

        def taker():
            try:
                inside.wait(5)
                leases.acquire("hello", "uninstall")
                events.append("taken over")
            finally:
                connections.close_all()

        threads = [threading.Thread(target=holder), threading.Thread(target=taker)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(15)
        self.assertEqual(events, ["write committed", "taken over"])
        with self.assertRaises(leases.Lost):
            with mine.fence():
                pass
        self.assertEqual(AppLease.objects.get().op, "uninstall")


@override_settings(**SUPERVISOR)
class LeaseBeatTests(SupervisorMixin, CatalogTestCase, TransactionTestCase):
    """The heartbeat is periodic: it doesn't depend on the holder calling ``beat()``.

    On committed rows, as another process sees them.
    """

    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        for target, value in ((leases, ("BEAT_EVERY", 0.05)), (leases, ("STALE_AFTER", 0.3))):
            patcher = patch.object(target, *value)
            patcher.start()
            self.addCleanup(patcher.stop)
        patcher = patch.object(services, "sleep", lambda s: None)
        patcher.start()
        self.addCleanup(patcher.stop)
        patcher = patch("broker.remote.fetch_manifest")
        patcher.start()
        self.addCleanup(patcher.stop)
        self.addCleanup(connections.close_all)

    def heartbeat(self):
        return AppLease.objects.get(app_id="hello").heartbeat

    def advances(self, seconds=0.4):
        before = self.heartbeat()
        time.sleep(seconds)
        return self.heartbeat() > before

    def test_the_heartbeat_runs_across_the_handoff_into_finish(self):
        self.served = catalog_data()
        catalog.refresh(force=True)
        record = services.install("hello", wait=False)
        # Handed off, nobody calling beat(): the lease still beats while the job is queued.
        self.assertEqual(AppLease.objects.get().op, leases.PENDING)
        self.assertTrue(self.advances(), "a handed-off lease stopped beating")
        self.assertTrue(leases.busy("hello"))
        # finish adopts it; a slow step that never calls beat() (the manifest fetch) still beats.
        seen = []

        def slow_manifest(install, tries=None, attempt=None):
            seen.append(self.advances())
            seen.append(leases.busy("hello"))
            return services.VERIFIED

        with patch.object(services, "_load_manifest", slow_manifest):
            services.finish("hello", lease_token=record.lease_token)
        self.assertEqual(seen, [True, True], "finish's lease stopped beating (or went stale)")
        # Released: no lease, and nothing beats a row back into existence.
        self.assertFalse(AppLease.objects.exists())
        time.sleep(0.2)
        self.assertFalse(AppLease.objects.exists())

    def test_a_held_lease_beats_until_released_or_left(self):
        lease = leases.acquire("hello", "update")
        self.assertTrue(self.advances())
        self.assertTrue(leases.busy("hello"))
        lease.leave_to_supervisor()
        self.assertFalse(self.advances(), "a lease left to the supervisor kept beating")
        AppLease.objects.all().delete()
        lease = leases.acquire("hello", "update")
        lease.release()
        self.assertFalse(AppLease.objects.exists())

    def test_an_unadopted_handoff_stops_beating(self):
        lease = leases.acquire("hello", "install")
        with patch.object(leases, "PENDING_BEAT_MAX", 0.2):
            lease.hand_off()
        time.sleep(0.3)
        self.assertFalse(self.advances(), "a handoff nobody adopted beats forever")
        # So it goes stale and, with the supervisor idle, can be taken over.
        self.assertFalse(leases.busy("hello"))
        leases.acquire("hello", "uninstall").release()


class FinishCallerTests(TestCase):
    """Every caller outside the unit tests finishes with the lease it was handed.

    ``install``/``update_to`` with ``wait=False`` hand off a live lease; a
    ``finish`` without that token is Busy until the handoff goes stale, which
    once broke the stack tests' install script.
    """

    def test_no_caller_finishes_without_the_handed_off_lease(self):
        import ast
        from pathlib import Path

        root = Path(__file__).resolve().parents[2]
        bare = []
        for path in root.rglob("*.py"):
            rel = path.relative_to(root)
            if {".venv", "node_modules", ".work"} & set(rel.parts):
                continue
            if "tests" in rel.parts[:-1] and rel.name.startswith("test_"):
                continue  # unit tests call it bare on purpose, to test the refusal
            source = path.read_text(encoding="utf-8", errors="replace")
            if "finish(" not in source:
                continue
            for node in ast.walk(ast.parse(source)):
                if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                        and node.func.attr == "finish"
                        and isinstance(node.func.value, ast.Name) and node.func.value.id == "services"
                        and not any(k.arg == "lease_token" for k in node.keywords)):
                    bare.append(f"{rel}:{node.lineno}")
        self.assertEqual(bare, [], "services.finish() without lease_token=")