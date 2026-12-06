"""H1 review round 5: an ambiguous delete keeps the purge request (only a
definite failure withdraws it), a domain that expires releases its slot in
the same transaction, and a Public Suffix List regroup runs in bounded,
resumable batches that release the reporting lock between them. Each class
has a negative control."""
import json
import tempfile
import threading
from collections import Counter
from datetime import timedelta
from pathlib import Path
from unittest import mock, skipUnless

import httpx
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from broker import services, supervisor
from broker.models import AppInstall
from broker.tests.base import reset_broker
from egress import baseline, ingest, jobs, notices, psl, regroup, slots
from egress.models import (
    CATALOG, NEW, REVIEWED, UNSEEDED, EgressCount, EgressDomain, EgressHost, EgressNotice, EgressPurge, EgressState,
)

from .base import envelope, row
from .test_review_r8 import NEW_LIST, OLD_LIST, app_not_found, gone, utc

# --- 1. an ambiguous delete keeps the request ---------------------------------------------


@skipUnless(connection.vendor == "postgresql", "the uninstall's transaction and row locks need Postgres")
class AmbiguousDeleteTests(TransactionTestCase):
    """The app manager may have removed the app when its delete gave no clear
    answer (no reply, a timeout, a 5xx, an unreadable success, anything
    unexpected): the purge request stays and the waker settles it. Only a
    definite failure (never sent, or refused with a 4xx) withdraws it."""

    AMBIGUOUS = (
        supervisor.SupervisorNoReply("no reply"),
        supervisor.SupervisorUnavailable("dropped"),
        supervisor.SupervisorError("server error", 500),
        supervisor.SupervisorError("supervisor reply isn't JSON", 200),
        supervisor.SupervisorError("no status"),
        RuntimeError("unexpected"),
    )
    DEFINITE = (
        supervisor.NotSent("refused"),
        supervisor.Conflict("busy", 409),
        supervisor.Invalid("bad", 422),
        supervisor.SupervisorError("refused the token", 403),
    )

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)
        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)
        ingest.ingest(envelope([row()]))

    def uninstall_failing(self, exc):
        with mock.patch("broker.supervisor.delete_app", side_effect=exc):
            with self.assertRaises(type(exc)):
                services.uninstall("weather", purge=True)

    def kept(self):
        return EgressPurge.objects.filter(app_id="weather", requested__isnull=False).exists()

    def test_each_ambiguous_failure_keeps_the_request(self):
        for exc in self.AMBIGUOUS:
            with self.subTest(exc=repr(exc)):
                self.uninstall_failing(exc)
                self.assertTrue(self.kept())
                self.assertTrue(jobs.pending("weather"))  # the page says pending
                self.assertTrue(AppInstall.objects.filter(app_id="weather").exists())
                self.assertTrue(EgressHost.objects.exists())  # nothing deleted on a maybe
                jobs.unmark_purge("weather")

    def test_each_definite_failure_withdraws_it(self):
        for exc in self.DEFINITE:
            with self.subTest(exc=repr(exc)):
                self.uninstall_failing(exc)
                self.assertFalse(EgressPurge.objects.exists())
                self.assertFalse(jobs.pending("weather"))

    def through_the_socket(self, answer):
        """The real client against a stub app manager: DELETE gets ``answer``
        (a response, or an exception raised in the transport)."""

        def handler(request):
            if request.method == "DELETE":
                if isinstance(answer, Exception):
                    raise answer
                return answer
            # GET: the app manager still has the app, idle (so the lease is released;
            # an unreadable or bare 404 here would keep it for the supervisor).
            return httpx.Response(200, json={"id": "weather", "status": "stopped"})

        with override_settings(BDH_SUPERVISOR_SOCKET="/run/none.sock", BDH_SUPERVISOR_TOKEN="t"), \
                mock.patch.object(supervisor, "transport", httpx.MockTransport(handler)):
            with self.assertRaises(supervisor.SupervisorError):
                services.uninstall("weather", purge=True)

    def test_transport_outcomes(self):
        cases = (
            (httpx.ReadTimeout("read timed out"), True),
            (httpx.RemoteProtocolError("server disconnected"), True),
            (httpx.Response(502, text="bad gateway"), True),
            (httpx.Response(500, json={"detail": "boom"}), True),
            (httpx.Response(200, text="<html>"), True),  # an unreadable success
            (httpx.ConnectError("connection refused"), False),  # never sent
            (httpx.Response(409, json={"detail": "busy"}), False),
            (httpx.Response(403, json={"detail": "token"}), False),
        )
        for answer, keep in cases:
            with self.subTest(answer=repr(answer)):
                self.through_the_socket(answer)
                self.assertEqual(self.kept(), keep)
                jobs.unmark_purge("weather")

    def delete_still_running(self):
        """The hub's DELETE timed out; the app manager is still deleting. Its
        GET doesn't wait for the delete, so it still shows the app."""
        self.uninstall_failing(supervisor.SupervisorNoReply("timed out"))
        return mock.patch("broker.supervisor.get_app", return_value={"id": "weather", "running": False})

    def test_a_get_that_sees_the_app_mid_delete_keeps_it_and_the_app_gone_purges(self):
        with self.delete_still_running():
            for _ in range(3):
                self.assertEqual(jobs.retry_purges(), 0)
        self.assertTrue(self.kept())
        self.assertTrue(jobs.pending("weather"))
        self.assertTrue(EgressHost.objects.exists())
        with gone():  # the delete went through: app_not_found
            self.assertEqual(jobs.retry_purges(), 1)
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(EgressPurge.objects.get(app_id="weather").done)
        self.assertFalse(jobs.pending("weather"))

    def test_a_404_that_doesnt_name_the_app_purges_nothing(self):
        """An older app manager or a missing route answers 404 too: only the
        explicit ``app_not_found`` naming the app confirms it is gone."""
        self.uninstall_failing(supervisor.SupervisorNoReply("timed out"))
        AppInstall.objects.filter(app_id="weather").delete()  # the hub's record is gone either way
        for bare in (supervisor.NotFound("Not Found", 404),
                     supervisor.NotFound("no such app", 404, {"error": "app_not_found", "app": "other"})):
            with self.subTest(bare=bare.body), mock.patch("broker.supervisor.get_app", side_effect=bare):
                for _ in range(3):
                    self.assertEqual(jobs.retry_purges(), 0)
                self.assertTrue(self.kept())
                self.assertTrue(EgressHost.objects.exists())
        with gone():  # control: the explicit answer purges
            self.assertEqual(jobs.retry_purges(), 1)
        self.assertFalse(EgressHost.objects.exists())

    def test_negative_control_withdrawing_on_the_get_loses_the_purge(self):
        real = jobs._gone

        def old_gone(r):  # the rule before: the same record and the app manager has it means "still there"
            if AppInstall.objects.filter(pk=r.install_pk).exists() and jobs._manager(r.app_id) == "has":
                return False
            return real(r)

        def old_settle(now=None):
            for r in list(EgressPurge.objects.filter(requested__isnull=False)):
                if old_gone(r) is False:
                    jobs.unmark_purge(r.app_id)
            return 0

        with self.delete_still_running(), mock.patch.object(jobs, "settle_requests", old_settle):
            jobs.retry_purges()
        self.assertFalse(self.kept())  # withdrawn mid-delete
        with gone():
            jobs.retry_purges()
        self.assertTrue(EgressHost.objects.exists())  # the app is gone and its report stays

    def test_a_second_uninstall_finishes_it(self):
        self.uninstall_failing(supervisor.SupervisorNoReply("no reply"))  # it removed the app, but no reply came
        self.assertTrue(self.kept())
        self.assertTrue(EgressHost.objects.exists())
        # The admin runs the uninstall again; the manager has no such app now.
        with mock.patch("broker.supervisor.delete_app", side_effect=app_not_found), \
                gone():
            result = services.uninstall("weather", purge=True)
        self.assertFalse(result["report_pending"])
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(EgressPurge.objects.get(app_id="weather").done)

    def test_negative_control_treating_it_as_definite_loses_the_request(self):
        with mock.patch.object(services, "delete_ambiguous", return_value=False):
            self.uninstall_failing(supervisor.SupervisorNoReply("no reply"))
        self.assertFalse(EgressPurge.objects.exists())  # lost: the data would stay though the app is gone


class DeleteAmbiguousTests(TestCase):
    def test_the_rule(self):
        self.assertFalse(services.delete_ambiguous(supervisor.NotSent("x")))
        self.assertTrue(services.delete_ambiguous(supervisor.SupervisorNoReply("x")))
        self.assertTrue(services.delete_ambiguous(supervisor.SupervisorUnavailable("x")))
        for status in (400, 403, 404, 409, 422, 499):
            self.assertFalse(services.delete_ambiguous(supervisor.SupervisorError("x", status)), status)
        for status in (None, 200, 204, 500, 502, 503, 504):
            self.assertTrue(services.delete_ambiguous(supervisor.SupervisorError("x", status)), status)
        self.assertTrue(services.delete_ambiguous(ValueError("x")))


# --- 2. an expired domain releases its slot in the same transaction ---------------------------


class ExpiryReleasesTheSlotTests(TestCase):
    def setUp(self):
        utc(self)
        cap = mock.patch.object(ingest, "APP_DOMAINS", 3)
        cap.start()
        self.addCleanup(cap.stop)
        self.round = 0

    def counter(self):
        c = EgressCount.objects.filter(scope="domains:weather").first()
        return c.keys if c else 0

    def consistent(self):
        self.assertEqual(self.counter(), EgressDomain.objects.filter(app_id="weather").count())

    def fill(self, review=False):
        self.round += 1
        hosts = [f"api.r{self.round}d{i}.com" for i in range(3)]
        ingest.ingest(envelope([row(host=h, sni=h) for h in hosts]))
        self.assertEqual(EgressDomain.objects.filter(app_id="weather").count(), 3)  # all admitted
        if review:
            for dom in EgressDomain.objects.filter(app_id="weather")[:2]:
                notices.looks_fine("weather", dom.domain, None)
            self.assertEqual(EgressDomain.objects.filter(status=REVIEWED).count(), 2)
        self.consistent()

    def age(self):
        old = timezone.now() - timedelta(days=200)
        EgressDomain.objects.update(last_seen=old)
        EgressHost.objects.update(first_seen=old, last_seen=old)
        if hasattr(EgressDomain, "reviewed_at"):
            EgressDomain.objects.filter(status=REVIEWED).update(reviewed_at=old)

    def test_churn_keeps_the_counter_equal_to_the_rows(self):
        for i in range(5):
            with self.subTest(round=i):
                self.fill(review=i % 2 == 1)  # stale new/listed ones and reviewed decisions
                self.age()
                jobs.prune()
                self.assertFalse(EgressDomain.objects.filter(app_id="weather").exists())
                self.consistent()  # every slot released: the next round is admitted in full

    def test_a_failure_mid_way_leaves_both_or_neither(self):
        self.fill()
        self.age()
        calls = [0]

        def failing(items):
            calls[0] += 1
            if calls[0] == 2:
                raise RuntimeError("crash")
            return Counter(items)

        with mock.patch.object(jobs, "BATCH", 1), mock.patch.object(slots, "Counter", side_effect=failing):
            with self.assertRaises(RuntimeError):
                jobs.prune()
        self.assertEqual(EgressDomain.objects.count(), 2)  # the first batch went, the second rolled back
        self.consistent()
        jobs.prune()
        self.assertFalse(EgressDomain.objects.exists())
        self.consistent()

    def test_negative_control_a_delete_without_its_release_leaks_slots(self):
        self.fill()
        self.age()
        with mock.patch.object(jobs, "_delete_domains", side_effect=jobs._delete):
            jobs.prune()
        self.assertFalse(EgressDomain.objects.exists())
        self.assertEqual(self.counter(), 3)  # leaked
        ingest.ingest(envelope([row(host="api.fresh.com", sni="api.fresh.com")]))
        self.assertFalse(EgressDomain.objects.filter(domain="fresh.com").exists())  # refused for the leak


# --- 3. the regroup runs in bounded, resumable batches ---------------------------------------


class Lists:
    def lists(self):
        folder = Path(tempfile.mkdtemp())
        self.list = folder / "public_suffix_list.dat"
        self.write(OLD_LIST)
        p = mock.patch.object(psl, "LIST", self.list)
        p.start()
        self.addCleanup(p.stop)
        self.addCleanup(regroup.clear_cache)

    def write(self, text):
        self.list.write_text(text, encoding="utf-8")
        regroup.clear_cache()

    def seed(self):
        """weather (listed: shared.com) has h0..h5.shared.com; frame (not
        listed) has x0..x2.shared.com. All grouped on the old list."""
        baseline.apply({"weather": frozenset({"shared.com"})}, etag='"v1"',
                       hosts={"weather": frozenset({"a.shared.com"})})
        ingest.ingest(envelope([row(host=f"h{i}.shared.com", sni=f"h{i}.shared.com") for i in range(6)]
                               + [row(app="frame", host=f"x{i}.shared.com", sni=f"x{i}.shared.com")
                                  for i in range(3)]))
        regroup.ensure()
        self.assertTrue(regroup.done())
        self.assertEqual(set(EgressHost.objects.values_list("domain", flat=True)), {"shared.com"})


class BatchedRegroupTests(Lists, TestCase):
    PAIRS = 9

    def setUp(self):
        utc(self)
        self.lists()
        self.seed()

    def snapshot(self):
        return (sorted(EgressHost.objects.values_list("app_id", "host", "domain", "conns")),
                sorted(EgressDomain.objects.values_list("app_id", "domain", "status")),
                sorted(EgressCount.objects.filter(scope__startswith="domains:").values_list("scope", "keys")))

    def check_final(self):
        state = EgressState.get()
        self.assertEqual((state.psl_sha, state.regroup_app, state.regroup_host), (regroup.list_sha(), "", ""))
        for app_id, host, domain in EgressHost.objects.values_list("app_id", "host", "domain"):
            self.assertEqual(domain, host, (app_id, host))
        self.assertEqual(set(EgressDomain.objects.filter(app_id="weather").values_list("status", flat=True)),
                         {CATALOG})  # inherited from shared.com, which the list names
        self.assertEqual(set(EgressDomain.objects.filter(app_id="frame").values_list("status", flat=True)),
                         {UNSEEDED})
        self.assertFalse(EgressDomain.objects.filter(domain="shared.com").exists())
        for app_id in ("weather", "frame"):
            self.assertEqual(EgressCount.objects.get(scope=f"domains:{app_id}").keys,
                             EgressDomain.objects.filter(app_id=app_id).count())
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())

    def test_one_batch_a_call_resumes_to_the_end(self):
        self.write(NEW_LIST)
        calls = 0
        while regroup.ensure(budget=0, batch=1):
            calls += 1
            self.assertLess(calls, 50)
            if calls == 1:
                state = EgressState.get()
                self.assertEqual((state.regroup_app, state.regroup_host), ("frame", "x0.shared.com"))
                self.assertFalse(regroup.done())
        # One name a batch in each pass (listed names, then the rest), and the empty batch ending each.
        self.assertEqual(calls, 2 * (self.PAIRS + 1))
        self.check_final()

    def test_each_batch_reads_at_most_its_size(self):
        self.write(NEW_LIST)
        sizes, real = [], regroup._apply

        def spy(pairs, *args, **kwargs):
            sizes.append(len(pairs))
            return real(pairs, *args, **kwargs)

        with mock.patch.object(regroup, "_apply", side_effect=spy):
            regroup.ensure(batch=4)
        self.assertEqual(sizes, [4, 4, 1, 4, 4, 1])  # two passes
        self.check_final()

    def test_a_crash_mid_batch_rolls_back_and_resumes(self):
        self.write(NEW_LIST)
        calls, real = [0], regroup._apply

        def crash(*args, **kwargs):
            calls[0] += 1
            if calls[0] == 3:
                raise RuntimeError("crash")
            return real(*args, **kwargs)

        with mock.patch.object(regroup, "_apply", side_effect=crash), self.assertRaises(RuntimeError):
            regroup.ensure(batch=1)
        state = EgressState.get()
        self.assertEqual((state.regroup_app, state.regroup_host), ("frame", "x1.shared.com"))
        self.assertEqual(EgressHost.objects.get(app_id="frame", host="x2.shared.com").domain, "shared.com")
        regroup.ensure(batch=1)
        self.check_final()

    def test_redoing_every_batch_changes_nothing(self):
        self.write(NEW_LIST)
        regroup.ensure()
        self.check_final()
        before = self.snapshot()
        EgressState.objects.update(psl_sha="", regroup_sha="", regroup_app="", regroup_host="", regroup_pass=1)
        self.assertTrue(regroup.ensure(batch=2))
        self.assertEqual(self.snapshot(), before)

    def test_a_list_change_under_way_starts_over(self):
        self.write(NEW_LIST)
        regroup.ensure(budget=0, batch=1)
        self.write(OLD_LIST)  # back again, mid-way
        regroup.ensure()
        self.assertEqual(set(EgressHost.objects.values_list("domain", flat=True)), {"shared.com"})
        self.assertEqual(EgressState.get().psl_sha, regroup.list_sha())

    def test_ingest_mid_regroup_raises_no_false_notice(self):
        self.write(NEW_LIST)
        regroup.ensure(budget=0, batch=1)  # only frame's x0 so far
        ingest.ingest(envelope([row(host="h5.shared.com", sni="h5.shared.com")]))
        self.assertFalse(EgressNotice.objects.exists())
        # Stored in the group it has, for the regroup to move in its turn.
        self.assertFalse(EgressHost.objects.filter(host="h5.shared.com").exclude(domain="shared.com").exists())
        self.assertFalse(EgressDomain.objects.filter(domain="h5.shared.com").exists())
        regroup.ensure()
        self.check_final()

    def test_negative_control_ingest_grouping_with_the_new_list_raises_a_false_notice(self):
        self.write(NEW_LIST)
        regroup.ensure(budget=0, batch=1)
        with mock.patch.object(regroup, "stored_groups", return_value={}):
            ingest.ingest(envelope([row(host="h5.shared.com", sni="h5.shared.com")]))
        self.assertEqual(EgressDomain.objects.get(app_id="weather", domain="h5.shared.com").status, NEW)
        self.assertTrue(EgressNotice.objects.filter(domain="h5.shared.com", acked_at__isnull=True).exists())

    def test_the_catalog_refresh_waits_for_the_regroup(self):
        body = json.dumps({"v": 1, "apps": {"weather": {"domains": ["a.shared.com", "b.shared.com"]}}})
        baseline.transport = httpx.MockTransport(
            lambda request: httpx.Response(200, text=body, headers={"etag": '"v2"'}))
        self.addCleanup(setattr, baseline, "transport", None)
        self.write(NEW_LIST)
        with mock.patch.object(regroup, "TICK_BUDGET", 0), mock.patch.object(regroup, "BATCH", 1):
            self.assertEqual(baseline.refresh(force=True), "deferred")
        self.assertEqual(EgressState.get().baseline["etag"], '"v1"')
        self.assertEqual(baseline.refresh(force=True), "updated")  # the regroup finishes within its budget
        self.assertEqual(EgressState.get().baseline["etag"], '"v2"')
        self.assertEqual(baseline.current()["weather"], {"a.shared.com", "b.shared.com"})
        self.assertTrue(regroup.done())


class RegroupAtTheCapTests(Lists, TestCase):
    """At the domain cap, which split-off group keeps a slot doesn't depend on
    the batch size, and a listed one always beats an unlisted sibling.

    weather keeps one domain (the cap is 1): shared.com, with a, m and z. The
    new list splits it into a.shared.com, m.shared.com and z.shared.com, and
    the catalog lists m.shared.com. Taken in name order one at a time, a and z
    would each meet the cap on either side of m."""

    def setUp(self):
        utc(self)
        self.lists()
        cap = mock.patch.object(ingest, "APP_DOMAINS", 1)
        cap.start()
        self.addCleanup(cap.stop)
        baseline.apply({"weather": frozenset({"shared.com"})}, etag='"v1"',
                       hosts={"weather": frozenset({"m.shared.com"})})
        ingest.ingest(envelope([row(host=f"{h}.shared.com", sni=f"{h}.shared.com") for h in "amz"]))
        regroup.ensure()
        self.assertEqual(list(EgressDomain.objects.values_list("domain", flat=True)), ["shared.com"])

    def outcome(self):
        return (sorted(EgressHost.objects.values_list("host", "domain")),
                sorted(EgressDomain.objects.values_list("domain", "status", "slot")),
                EgressCount.objects.get(scope="domains:weather").keys,
                sorted(EgressNotice.objects.filter(acked_at__isnull=True).values_list("kind", "domain")))

    def run_with(self, batch):
        self.write(NEW_LIST)
        while regroup.ensure(budget=0, batch=batch):
            pass
        self.assertTrue(regroup.done())
        return self.outcome()

    def expected(self):
        hosts, domains, keys, open_notices = self.outcome()
        self.assertEqual(domains, [("m.shared.com", CATALOG, slots.OWNED)])  # the listed one has the slot
        self.assertEqual(keys, 1)  # the cap holds, and the counter is the rows
        self.assertEqual(dict(hosts)["m.shared.com"], "m.shared.com")
        self.assertNotIn("a.shared.com", dict(hosts))  # a and z folded into (other)
        self.assertNotIn("z.shared.com", dict(hosts))
        self.assertEqual(open_notices, [])  # nothing new was seen

    def test_the_same_result_whatever_the_batch_size(self):
        results = []
        for batch in (1, 2, 1000):
            with self.subTest(batch=batch):
                sid = transaction.savepoint()
                results.append(self.run_with(batch))
                self.expected()
                transaction.savepoint_rollback(sid)
                self.write(OLD_LIST)
        self.assertEqual(results[0], results[1])
        self.assertEqual(results[0], results[2])

    def test_regrouping_again_changes_nothing(self):
        first = self.run_with(1)
        for batch in (1, 1000):
            EgressState.objects.update(psl_sha="", regroup_sha="", regroup_app="", regroup_host="", regroup_pass=1)
            regroup.ensure(budget=1e9, batch=batch)
            self.assertEqual(self.outcome(), first)

    def test_a_list_change_mid_way_gives_a_given_slot_back(self):
        self.write(NEW_LIST)
        regroup.ensure(budget=0, batch=1)  # pass 1 reached m: shared.com gave m its slot
        while EgressState.get().regroup_pass == 1:
            regroup.ensure(budget=0, batch=1)
        self.assertEqual(EgressDomain.objects.get(domain="shared.com").slot, slots.GIVEN)
        self.write(OLD_LIST)  # back again: m returns to shared.com, which counts once more
        regroup.ensure(budget=1e9)
        self.assertEqual(list(EgressDomain.objects.values_list("domain", "slot")), [("shared.com", slots.OWNED)])
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys, 1)

    def test_a_group_ingest_refills_mid_way_stays_under_the_cap(self):
        self.write(NEW_LIST)
        while EgressState.get().regroup_pass == 1 or not EgressDomain.objects.filter(slot=slots.GIVEN).exists():
            regroup.ensure(budget=0, batch=1)
        ingest.ingest(envelope([row(host="shared.com", sni="shared.com")]))  # a name that stays in shared.com
        regroup.ensure(budget=1e9)
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys,
                         EgressDomain.objects.filter(app_id="weather").count())
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys, 1)  # the cap held: it folded
        self.assertFalse(EgressDomain.objects.exclude(slot=slots.OWNED).exists())

    def test_negative_control_one_pass_gives_the_slot_to_an_unlisted_name(self):
        real = regroup._apply

        def one_pass(pairs, base, now, listed_only=False):
            return real(pairs, base, now, listed_only=False)

        with mock.patch.object(regroup, "_apply", side_effect=one_pass):
            self.run_with(1000)
        self.assertEqual(list(EgressDomain.objects.values_list("domain", flat=True)), ["a.shared.com"])


@skipUnless(connection.vendor == "postgresql", "row locks need Postgres")
class RegroupLockTests(Lists, TransactionTestCase):
    """Between batches the reporting lock is free: a report is stored while a
    regroup is under way, not after it."""

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)
        self.lists()
        self.seed()
        self.write(NEW_LIST)

    def race(self, regroup_body):
        reached, go, errors = threading.Event(), threading.Event(), []

        def regrouping():
            try:
                regroup_body(reached, go)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        def report():
            try:
                ingest.ingest(envelope([row(host="api.example.net", sni="api.example.net")]))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        a = threading.Thread(target=regrouping)
        a.start()
        self.assertTrue(reached.wait(10))
        b = threading.Thread(target=report)
        b.start()
        b.join(3.0)
        waited = b.is_alive()
        go.set()
        a.join(20)
        b.join(20)
        self.assertEqual(errors, [])
        return waited

    def test_a_report_goes_in_between_batches(self):
        real = regroup._step
        state = {"n": 0}

        def body(reached, go):
            def step(batch):
                done = real(batch)
                state["n"] += 1
                if state["n"] == 1:
                    reached.set()
                    go.wait(10)
                return done

            with mock.patch.object(regroup, "_step", side_effect=step):
                regroup.ensure(batch=1)

        self.assertFalse(self.race(body))
        self.assertTrue(EgressHost.objects.filter(host="api.example.net").exists())
        self.assertTrue(regroup.done())

    def test_negative_control_a_one_shot_regroup_holds_reports_up(self):
        def body(reached, go):
            with transaction.atomic():
                EgressState.locked()  # the old regroup: the whole thing under one lock
                reached.set()
                go.wait(10)

        self.assertTrue(self.race(body))
