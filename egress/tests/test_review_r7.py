"""The H1 review round: Undo fenced to its own revision, Looks fine for a
local name, audit names, the Public Suffix List regrouping at runtime, and
the key caps under Postgres concurrency and purge churn. Each class has a
negative control that shows the check would catch the bug."""
import json
import tempfile
import threading
from pathlib import Path
from unittest import mock, skipUnless

import httpx
from django.db import connection
from django.test import TestCase, TransactionTestCase

from broker import gateway_ops
from broker.models import AuditEntry
from broker.tests.base import reset_broker
from egress import baseline, ingest, jobs, notices, psl, regroup
from egress import names as N
from egress.models import (
    CATALOG, LOCAL_NAME, NEW, NEW_DOMAIN, REVIEWED, EgressCount, EgressDomain, EgressHost, EgressMismatchClear,
    EgressNotice, EgressPurge,
)

from .base import GW_ADDR, GW_TOKEN, envelope, gateway, row


def utc(case):
    from django.utils import timezone

    p = mock.patch("hub.quiet_hours.site_tz", return_value=timezone.get_fixed_timezone(0))
    p.start()
    case.addCleanup(p.stop)


class UndoFenceTests(TestCase):
    def setUp(self):
        utc(self)
        ingest.ingest(envelope([row(host="cdn.example.org", sni="other.example.com", mismatch=True)]))

    def test_undo_of_an_overtaken_review_changes_nothing(self):
        first = notices.looks_fine("weather", "example.org", None)
        second = notices.looks_fine("weather", "example.org", None)
        dom = EgressDomain.objects.get()
        rev = dom.review_rev
        self.assertFalse(notices.undo("weather", first))
        dom.refresh_from_db()
        self.assertEqual((dom.status, dom.review_rev), (REVIEWED, rev))
        self.assertTrue(EgressMismatchClear.objects.exists())
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())
        # The second one still undoes, and only its own effects.
        self.assertTrue(notices.undo("weather", second))
        dom.refresh_from_db()
        self.assertEqual(dom.status, REVIEWED)  # back to the first review's state
        self.assertNotEqual(dom.review_rev, rev)

    def test_negative_control_undo_reverses_all_three(self):
        token = notices.looks_fine("weather", "example.org", None)
        self.assertTrue(EgressMismatchClear.objects.exists())
        self.assertTrue(notices.undo("weather", token))
        self.assertNotEqual(EgressDomain.objects.get().status, REVIEWED)
        self.assertFalse(EgressMismatchClear.objects.exists())
        self.assertTrue(EgressNotice.objects.filter(acked_at__isnull=True).exists())
        self.assertFalse(notices.undo("weather", token))  # once

    def test_effects_of_another_revision_are_left(self):
        # A notice acknowledged by someone else (another revision) stays acknowledged.
        token = notices.looks_fine("weather", "example.org", None)
        EgressNotice.objects.update(ack_rev="someone-else")
        EgressMismatchClear.objects.update(rev="someone-else")
        self.assertTrue(notices.undo("weather", token))
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())
        self.assertTrue(EgressMismatchClear.objects.exists())


class LocalNameReviewTests(TestCase):
    def setUp(self):
        utc(self)
        ingest.ingest(envelope([row(host="nas.example.net", sni="", outcome="private_addr", addrs=[], up=0,
                                    down=0)]))

    def test_looks_fine_and_undo(self):
        n = EgressNotice.objects.get(kind=LOCAL_NAME)
        token = notices.looks_fine_local("weather", "nas.example.net", None)
        n.refresh_from_db()
        self.assertIsNotNone(n.acked_at)
        self.assertFalse(EgressDomain.objects.filter(status=REVIEWED).exists())  # no domain decision
        self.assertTrue(notices.undo("weather", token))
        n.refresh_from_db()
        self.assertIsNone(n.acked_at)

    def test_a_domain_looks_fine_leaves_the_local_flag(self):
        notices.looks_fine("weather", "example.net", None)
        self.assertTrue(EgressNotice.objects.filter(kind=LOCAL_NAME, acked_at__isnull=True).exists())

    def test_a_later_local_review_fences_the_earlier_undo(self):
        first = notices.looks_fine_local("weather", "nas.example.net", None)
        self.assertTrue(notices.undo("weather", first))
        second = notices.looks_fine_local("weather", "nas.example.net", None)
        self.assertFalse(notices.undo("weather", first))
        self.assertTrue(notices.undo("weather", second))

    def test_nothing_to_clear(self):
        self.assertIsNone(notices.looks_fine_local("weather", "other.example.net", None))


class AuditNameTests(TestCase):
    """The op in a path is the caller's text: it's never written to the audit log."""

    def setUp(self):
        reset_broker()
        self.addCleanup(reset_broker)
        gateway_ops.bucket.tokens, gateway_ops.bucket.last = gateway_ops.bucket.burst, None

    def post(self, op, token=GW_TOKEN):
        headers = {"HTTP_AUTHORIZATION": f"Bearer {token}"} if token else {}
        return self.client.post(f"/_broker/rpc/{op}", json.dumps(envelope()), content_type="application/json",
                                SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR, **headers)

    def ops(self):
        return set(AuditEntry.objects.values_list("op", flat=True))

    def test_unknown_gateway_ops_audit_a_fixed_name(self):
        secret = "gateway.secret_name"  # the op route allows [a-z_]+.[a-z_]+
        with gateway():
            self.assertEqual(self.post(secret).status_code, 404)
            self.post(secret, token="")
            self.post(secret, token="bdhgw1_" + "b" * 43)
        self.assertEqual(self.ops(), {gateway_ops.UNKNOWN_OP})
        self.assertFalse(AuditEntry.objects.filter(op__contains="secret").exists())

    def test_unknown_app_ops_audit_a_fixed_name(self):
        self.post("secret_name.example_net", token=GW_TOKEN)  # a gateway token on an app path
        self.post("secret_name.example_net", token="not-a-token")
        self.assertEqual(self.ops(), {"(unknown)"})
        self.assertFalse(AuditEntry.objects.filter(op__contains="secret").exists())

    def test_negative_control_a_known_op_is_named(self):
        with gateway():
            self.post("gateway.egress_report", token="")
        self.assertEqual(self.ops(), {"gateway.egress_report"})


OLD_LIST = "com\nnet\norg\n"
NEW_LIST = "com\nnet\norg\n// ===BEGIN PRIVATE DOMAINS===\nshared.com\n"


class PslRegroupTests(TestCase):
    """A Public Suffix List update regroups what's stored, at runtime, with
    the catalog file unchanged (304): nothing seen before raises a notice."""

    def setUp(self):
        utc(self)
        folder = Path(tempfile.mkdtemp())
        self.list = folder / "public_suffix_list.dat"
        self.list.write_text(OLD_LIST, encoding="utf-8")
        p = mock.patch.object(psl, "LIST", self.list)
        p.start()
        self.addCleanup(p.stop)
        regroup.clear_cache()
        self.addCleanup(regroup.clear_cache)
        hosts = {"weather": frozenset({"a.shared.com", "api.example.net"})}
        parsed = {app: frozenset(psl.domain_of(h) for h in names) for app, names in hosts.items()}
        self.assertEqual(parsed["weather"], {"shared.com", "example.net"})
        baseline.apply(parsed, etag='"v1"', hosts=hosts)
        ingest.ingest(envelope([row(host="b.shared.com", sni="b.shared.com", seq=1)], seq=1))
        self.assertEqual(EgressDomain.objects.get(domain="shared.com").status, CATALOG)
        self.assertFalse(EgressNotice.objects.exists())

    def new_list(self):
        self.list.write_text(NEW_LIST, encoding="utf-8")
        regroup.clear_cache()
        baseline.transport = httpx.MockTransport(lambda request: httpx.Response(304))
        self.addCleanup(setattr, baseline, "transport", None)
        self.assertEqual(baseline.refresh(force=True), "unchanged")

    def test_the_destination_inherits_catalog(self):
        self.new_list()
        ingest.ingest(envelope([row(host="b.shared.com", sni="b.shared.com")], seq=2))
        self.assertFalse(EgressNotice.objects.exists())
        regroup.ensure()  # mid-regroup the name stays in its group; the regroup moves it
        self.assertEqual(EgressHost.objects.get().domain, "b.shared.com")
        self.assertEqual(EgressDomain.objects.get(domain="b.shared.com").status, CATALOG)
        self.assertFalse(EgressDomain.objects.filter(domain="shared.com").exists())
        self.assertEqual(baseline.current()["weather"], {"a.shared.com", "example.net"})
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys, EgressDomain.objects.count())

    def test_the_waker_regroups_before_any_report(self):
        self.new_list()
        self.assertTrue(regroup.ensure())
        self.assertFalse(regroup.ensure())  # once per list
        self.assertEqual(EgressHost.objects.get().domain, "b.shared.com")

    def test_a_listed_name_settles_an_open_new_notice(self):
        ingest.ingest(envelope([row(host="a.other.com", sni="a.other.com")], seq=3))
        self.assertTrue(EgressNotice.objects.filter(kind=NEW_DOMAIN, domain="other.com").exists())
        self.new_list()
        regroup.ensure()
        self.assertTrue(EgressNotice.objects.filter(kind=NEW_DOMAIN, acked_at__isnull=True).exists())  # still new

    def test_negative_control_a_truly_new_domain_still_notifies(self):
        self.new_list()
        ingest.ingest(envelope([row(host="api.tracker.org", sni="api.tracker.org")], seq=4))
        n = EgressNotice.objects.get()
        self.assertEqual((n.kind, n.domain), (NEW_DOMAIN, "tracker.org"))

    def test_negative_control_without_the_regroup_a_false_notice_appears(self):
        self.new_list()
        with mock.patch.object(regroup, "stored_groups", return_value={}):  # grouped with the new list at once
            ingest.ingest(envelope([row(host="b.shared.com", sni="b.shared.com")], seq=5))
        self.assertEqual(EgressDomain.objects.get(domain="b.shared.com").status, NEW)
        self.assertTrue(EgressNotice.objects.filter(kind=NEW_DOMAIN, domain="b.shared.com").exists())


@skipUnless(connection.vendor == "postgresql", "row locks need Postgres")
class CapConcurrencyTests(TransactionTestCase):
    """Several reports stored at once never pass the hard cap, and the
    counters match the rows. Purges and reinstalls on the same day don't
    give keys back."""

    def setUp(self):
        utc(self)

    def burst(self, workers, per, app="weather", start=0):
        errors = []

        def run(w):
            try:
                for i in range(per):
                    n = start + w * per + i
                    ingest.ingest(envelope([row(app=app, host=f"h{n}.ex{n}.net", sni=f"h{n}.ex{n}.net", conns=1)],
                                           seq=10_000 + n, boot=f"{w + 1:032x}"))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        threads = [threading.Thread(target=run, args=(w,)) for w in range(workers)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    def named(self):
        return EgressHost.objects.filter(app_id="weather").exclude(host=N.OTHER).count()

    def test_concurrent_reports_stay_under_the_cap(self):
        with mock.patch.object(ingest, "APP_KEYS", 12), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            self.burst(6, 10)
        rows = EgressHost.objects.filter(app_id="weather").count()
        self.assertEqual(self.named(), 10)  # named rows stop short, leaving room for (other)
        self.assertLessEqual(rows, 12)
        self.assertEqual(EgressCount.objects.get(scope="app:weather").keys, rows)
        self.assertEqual(EgressCount.objects.get(scope="hub").keys, rows)

    def test_purge_and_reinstall_churn_gives_no_keys_back(self):
        with mock.patch.object(ingest, "APP_KEYS", 12), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            self.burst(3, 4)
            self.assertEqual(self.named(), 10)
            for round_ in range(1, 4):
                jobs.purge_app("weather")
                EgressPurge.objects.all().delete()  # reinstalled: no cutoff any more
                self.burst(3, 4, start=round_ * 100)
                self.assertEqual(self.named(), 0)  # the day's named keys were spent
                self.assertLessEqual(EgressCount.objects.get(scope="app:weather").keys, 12)
        self.assertEqual(EgressCount.objects.get(scope="hub").keys,
                         EgressCount.objects.get(scope="app:weather").keys)

    def test_negative_control_a_counter_reset_would_let_more_in(self):
        with mock.patch.object(ingest, "APP_KEYS", 12), mock.patch.object(ingest, "APP_FOLD_ROOM", 2):
            self.burst(3, 4)
            jobs.purge_app("weather")
            EgressPurge.objects.all().delete()
            EgressCount.objects.filter(scope__in=("app:weather", "hub")).update(keys=0)  # what a reset would do
            self.burst(3, 4, start=100)
        self.assertEqual(self.named(), 10)
