"""H1 review round 7: purge requests and owed deletes are checked in a
rotation (none starves behind the first 20); mid-regroup, ingest takes no
slot ahead of the regroup's order (listed names first); and a slot is given
back exactly once, whichever path deletes the row (``egress.slots``). The
counter is checked against the rows that own a slot after every step. Each
class has a negative control."""
from datetime import timedelta
from unittest import mock

from django.db import DatabaseError, transaction
from django.test import TestCase
from django.utils import timezone

from broker import supervisor
from broker.tests.base import reset_broker
from egress import baseline, ingest, jobs, regroup, slots
from egress import names as N
from egress.models import CATALOG, EgressDomain, EgressHost, EgressNotice, EgressPurge, EgressState

from .base import envelope, row
from .test_review_r8 import NEW_LIST, OLD_LIST, utc
from .test_review_r9 import Lists

# --- 1. every request is checked in turn ---------------------------------------------------


class SettleRotationTests(TestCase):
    """20 requests whose apps are still there can't keep a 21st, whose app is
    gone, from being settled: a persisted keyset cursor resumes after the last
    one checked and wraps around."""

    APPS = [f"app{i:02d}" for i in range(21)]
    GONE_APP = "app20"

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)
        now = timezone.now()
        for app_id in self.APPS:
            EgressPurge.objects.create(app_id=app_id, requested=now)

    def manager(self):
        def get_app(app_id):
            if app_id == self.GONE_APP:
                raise supervisor.NotFound("no such app", 404, {"error": "app_not_found", "app": app_id})
            return {"id": app_id, "running": True}

        return mock.patch("broker.supervisor.get_app", side_effect=get_app)

    def settled(self):
        return EgressPurge.objects.filter(app_id=self.GONE_APP, purged_at__isnull=False).exists()

    def test_the_21st_settles_within_two_ticks(self):
        with self.manager() as get_app:
            jobs.retry_purges()
            self.assertEqual(get_app.call_count, 20)  # still bounded a tick
            jobs.retry_purges()
        self.assertTrue(self.settled())
        self.assertTrue(EgressPurge.objects.get(app_id=self.GONE_APP).done)
        for app_id in self.APPS[:20]:  # the rest stay asked for
            self.assertTrue(jobs.pending(app_id))
            self.assertIsNone(EgressPurge.objects.get(app_id=app_id).purged_at)

    def test_the_cursor_wraps_and_checks_each_in_turn(self):
        seen = []
        with mock.patch.object(jobs, "_gone", side_effect=lambda r: seen.append(r.app_id)):
            for _ in range(3):
                jobs.settle_requests()
        self.assertEqual(seen[:21], self.APPS)  # all 21 within the first 21 checks
        self.assertEqual(len(seen), 60)
        for app_id in self.APPS:
            self.assertGreaterEqual(seen.count(app_id), 2)

    def test_a_settled_one_leaves_the_rotation(self):
        with self.manager():
            for _ in range(4):
                jobs.retry_purges()
        self.assertEqual(EgressPurge.objects.filter(requested__isnull=False).count(), 20)

    def test_negative_control_the_first_20_only_starve_it(self):
        def first_20(n):
            return list(EgressPurge.objects.filter(requested__isnull=False).order_by("pk")[:n])

        with self.manager(), mock.patch.object(jobs, "_next_requests", side_effect=first_20):
            for _ in range(5):
                jobs.retry_purges()
        self.assertFalse(self.settled())


class OwedRotationTests(TestCase):
    """The same for confirmed deletes that fail: 20 that keep failing don't
    hold back a 21st."""

    APPS = [f"app{i:02d}" for i in range(21)]

    def setUp(self):
        utc(self)
        now = timezone.now()
        for app_id in self.APPS:
            EgressPurge.objects.create(app_id=app_id, purged_at=now, done=False)
        real = jobs._purge_rows

        def failing(app_id, cutoff):
            if app_id != "app20":
                raise DatabaseError("lock timeout")
            return real(app_id, cutoff)

        p = mock.patch.object(jobs, "_purge_rows", side_effect=failing)
        p.start()
        self.addCleanup(p.stop)

    def test_the_21st_is_deleted_within_two_ticks(self):
        jobs.retry_purges()
        jobs.retry_purges()
        self.assertTrue(EgressPurge.objects.get(app_id="app20").done)

    def test_negative_control_first_20_by_id_starve_it(self):
        def by_id(n):
            return list(EgressPurge.objects.filter(done=False, purged_at__isnull=False)
                        .order_by("pk").values_list("app_id", flat=True)[:n])

        with mock.patch.object(jobs, "_owed", side_effect=by_id):
            for _ in range(5):
                jobs.retry_purges()
        self.assertFalse(EgressPurge.objects.get(app_id="app20").done)


# --- 2 and 3. ingest during a regroup; one release per slot --------------------------------


class SlotCase(Lists, TestCase):
    """weather keeps one domain (the cap is 1): shared.com, holding the listed
    a.shared.com (2 connections) and the unlisted x.shared.com (5). The new
    list makes shared.com a public suffix, splitting it."""

    def setUp(self):
        utc(self)
        self.lists()
        self.cap = 1
        cap = mock.patch.object(ingest, "APP_DOMAINS", 1)
        cap.start()
        self.addCleanup(cap.stop)
        baseline.apply({"weather": frozenset({"shared.com"})}, etag='"v1"',
                       hosts={"weather": frozenset({"a.shared.com"})})
        ingest.ingest(envelope([row(host="a.shared.com", sni="a.shared.com", conns=2),
                                row(host="x.shared.com", sni="x.shared.com", conns=5)]))
        regroup.ensure()
        self.assertEqual(list(EgressDomain.objects.values_list("domain", flat=True)), ["shared.com"])
        self.invariant()

    def invariant(self):
        """The counter is exactly the rows that own a slot, and never more than the cap."""
        rows = sorted(EgressDomain.objects.values_list("domain", "slot"))
        self.assertEqual(slots.counted("weather"), slots.held("weather"), rows)
        self.assertLessEqual(slots.held("weather"), ingest.APP_DOMAINS, rows)

    def conns(self, host):
        return sum(EgressHost.objects.filter(app_id="weather", host=host).values_list("conns", flat=True))

    def domains(self):
        return sorted(EgressDomain.objects.filter(app_id="weather").values_list("domain", "status", "slot"))

    def finish(self, batch=1):
        while regroup.ensure(budget=0, batch=batch):
            self.invariant()
        self.invariant()
        self.assertTrue(regroup.done())


class IngestDuringRegroupTests(SlotCase):
    def test_the_reviewers_case(self):
        self.write(NEW_LIST)
        ingest.ingest(envelope([row(host="x.shared.com", sni="x.shared.com", conns=5)]))  # before the first step
        self.invariant()
        self.assertEqual(self.domains(), [("shared.com", CATALOG, slots.OWNED)])  # x stays in its group
        self.finish(batch=1)
        self.assertEqual(self.domains(), [("a.shared.com", CATALOG, slots.OWNED)])  # the listed one has it
        self.assertEqual(EgressHost.objects.get(host="a.shared.com").domain, "a.shared.com")
        self.assertEqual(self.conns("a.shared.com"), 2)
        self.assertEqual(self.conns("x.shared.com"), 0)
        self.assertEqual(self.conns(N.OTHER), 10)  # both x rollups, under Other
        self.assertEqual(slots.counted("weather"), 1)
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())

    def test_every_interleaving_gives_the_listed_name_the_slot(self):
        for batch in (1, 1000):
            steps = 7 if batch == 1 else 5
            for when in range(steps):
                for host, conns in (("a.shared.com", 4), ("x.shared.com", 5), ("y.shared.com", 6),
                                    ("shared.com", 7)):
                    with self.subTest(batch=batch, when=when, host=host):
                        sid = transaction.savepoint()
                        self.write(NEW_LIST)
                        k = 0
                        while True:
                            if k == when:
                                ingest.ingest(envelope([row(host=host, sni=host, conns=conns)]))
                                self.invariant()
                            more = regroup.ensure(budget=0, batch=batch)
                            self.invariant()
                            if not more:
                                break
                            k += 1
                        if when > k:  # after the regroup
                            ingest.ingest(envelope([row(host=host, sni=host, conns=conns)]))
                            self.invariant()
                        total = sum(EgressHost.objects.values_list("conns", flat=True))
                        self.assertEqual(total, 7 + conns)  # nothing dropped
                        if host == "shared.com":
                            # A name that stays in shared.com: before the regroup reaches a, it keeps
                            # shared.com its slot (that group isn't emptied); after, it folds. Either
                            # way one slot, at the cap (checked after every step above).
                            self.assertEqual(slots.counted("weather"), 1)
                            transaction.savepoint_rollback(sid)
                            self.write(OLD_LIST)
                            continue
                        self.assertEqual(self.domains(), [("a.shared.com", CATALOG, slots.OWNED)])
                        self.assertEqual(slots.counted("weather"), 1)
                        self.assertEqual(self.conns("a.shared.com"), 2 + (conns if host == "a.shared.com" else 0))
                        total = sum(EgressHost.objects.values_list("conns", flat=True))
                        self.assertEqual(total, 7 + conns)  # nothing dropped
                        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())
                        transaction.savepoint_rollback(sid)
                        self.write(OLD_LIST)

    def test_negative_control_regrouping_ingests_own_names_first_gives_x_the_slot(self):
        def chunk_first(state, pairs):  # the rule before: the chunk's names regrouped at once
            if state.psl_sha != regroup.list_sha():
                regroup.prepare(state)
                regroup._apply(sorted(set(pairs)), regroup._base(state), timezone.now())
            return {}

        self.write(NEW_LIST)
        with mock.patch.object(regroup, "stored_groups", side_effect=chunk_first):
            ingest.ingest(envelope([row(host="x.shared.com", sni="x.shared.com", conns=5)]))
        self.finish(batch=1)
        self.assertEqual([d for d, _, _ in self.domains()], ["x.shared.com"])  # the unlisted name won


class OneReleasePerSlotTests(SlotCase):
    def to_given(self):
        """Step until a.shared.com has taken shared.com's slot (shared.com given)."""
        self.write(NEW_LIST)
        while EgressDomain.objects.filter(domain="shared.com").exclude(slot=slots.GIVEN).exists():
            self.assertTrue(regroup.ensure(budget=0, batch=1))
            self.invariant()
        self.assertEqual(self.domains(), [("a.shared.com", CATALOG, slots.OWNED),
                                          ("shared.com", CATALOG, slots.GIVEN)])
        self.assertEqual(slots.counted("weather"), 1)

    def expire_shared(self):
        EgressDomain.objects.filter(domain="shared.com").update(last_seen=timezone.now() - timedelta(days=200))
        jobs.prune()

    def test_the_reviewers_case_expiry_between_batches(self):
        self.to_given()
        self.expire_shared()
        self.assertFalse(EgressDomain.objects.filter(domain="shared.com").exists())
        self.invariant()
        self.assertEqual(slots.counted("weather"), 1)
        self.finish(batch=1)
        self.assertEqual(self.domains(), [("a.shared.com", CATALOG, slots.OWNED)])
        self.assertEqual(slots.counted("weather"), 1)  # x folded: the cap held

    def test_a_purge_between_batches(self):
        self.to_given()
        EgressPurge.objects.create(app_id="weather", purged_at=timezone.now() + timedelta(seconds=1), done=False)
        self.assertTrue(jobs.run_purge("weather"))
        self.invariant()
        self.assertEqual(slots.counted("weather"), 0)
        self.finish()

    def test_the_regroup_deleting_a_given_row(self):
        self.to_given()
        self.finish()  # x moves out, shared.com empties and goes
        self.assertFalse(EgressDomain.objects.filter(domain="shared.com").exists())
        self.assertEqual(slots.counted("weather"), 1)

    def test_a_name_in_a_given_row_at_the_cap_folds(self):
        self.to_given()
        ingest.ingest(envelope([row(host="shared.com", sni="shared.com", conns=3)]))  # a name of shared.com's own
        self.invariant()
        self.assertFalse(EgressHost.objects.filter(host="shared.com").exists())  # folded at once
        self.assertEqual(EgressDomain.objects.get(domain="shared.com").slot, slots.GIVEN)
        self.finish()
        self.assertEqual(self.domains(), [("a.shared.com", CATALOG, slots.OWNED)])
        self.assertEqual(slots.counted("weather"), 1)
        self.assertEqual(self.conns(N.OTHER), 5 + 3)  # x and the shared.com name, under Other
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())

    def test_a_name_in_a_given_row_with_room_takes_a_slot(self):
        with mock.patch.object(ingest, "APP_DOMAINS", 2):
            self.to_given()
            ingest.ingest(envelope([row(host="shared.com", sni="shared.com", conns=3)]))
            self.invariant()
            self.assertEqual(EgressDomain.objects.get(domain="shared.com").slot, slots.OWNED)
            self.assertEqual(slots.counted("weather"), 2)
            self.finish()
            self.assertEqual(self.conns("shared.com"), 3)
            self.assertEqual([d for d, _, _ in self.domains()], ["a.shared.com", "shared.com"])
            self.assertEqual(slots.counted("weather"), 2)

    def test_settling_a_given_row_with_names_at_the_cap_folds_them(self):
        """A list change mid-way: the regroup starts over and settles the
        given shared.com, which still holds x, with a.shared.com on the slot."""
        self.to_given()
        self.write(OLD_LIST)
        self.finish()
        self.assertEqual(slots.counted("weather"), 1)
        self.assertEqual(self.domains(), [("shared.com", CATALOG, slots.OWNED)])
        self.assertEqual(self.conns(N.OTHER), 5)  # x folded at the settle
        self.assertEqual(self.conns("a.shared.com"), 2)  # a back in shared.com

    def test_negative_control_an_unconditional_settle_exceeds_the_cap(self):
        def old_settle():  # the rule before: a given row with names takes a slot whatever the cap
            for app_id in EgressDomain.objects.filter(slot=slots.GIVEN).values_list("app_id", flat=True):
                ingest._reserve(slots.scope(app_id), slots.DAY, 1 << 30)
            EgressDomain.objects.exclude(slot=slots.OWNED).update(slot=slots.OWNED)

        self.to_given()
        self.write(OLD_LIST)
        with mock.patch.object(regroup, "_settle_slots", side_effect=old_settle):
            with transaction.atomic():
                regroup.prepare(EgressState.locked())  # the restart settles, before any name moves
        self.assertEqual(slots.held("weather"), 2)
        self.assertGreater(slots.held("weather"), ingest.APP_DOMAINS)

    def test_negative_control_releasing_for_every_row_double_counts(self):
        self.to_given()
        with mock.patch.object(slots, "owning", side_effect=lambda qs: qs):
            self.expire_shared()
        self.assertEqual(slots.counted("weather"), 0)  # released twice
        self.assertNotEqual(slots.counted("weather"), slots.held("weather"))
        self.finish_unchecked()
        self.assertEqual(EgressDomain.objects.filter(app_id="weather").count(), 2)  # x got in past the cap

    def finish_unchecked(self):
        while regroup.ensure(budget=0, batch=1):
            pass


class StateFieldTests(TestCase):
    def test_the_cursor_is_kept_on_the_state(self):
        now = timezone.now()
        pks = [EgressPurge.objects.create(app_id=f"a{i}", requested=now).pk for i in range(3)]
        with mock.patch.object(jobs, "_gone", return_value=None), mock.patch.object(jobs, "SETTLE_BATCH", 2):
            jobs.settle_requests()
            self.assertEqual(EgressState.get().settle_after, pks[1])
            jobs.settle_requests()
            self.assertEqual(EgressState.get().settle_after, pks[0])  # a2, then wrapped to a0
