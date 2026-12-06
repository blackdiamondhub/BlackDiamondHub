"""H1 review round 4: the purge's intent survives a failure after the app is
removed, the purge runs serially with ingest (on Postgres), a Public Suffix
List split goes through the same domain cap as ingest, and a report naming a
non-public peer is audited as a count. Each class has a negative control."""
import json
import tempfile
import threading
import time
from pathlib import Path
from unittest import mock, skipUnless

import httpx
from django.db import connection
from django.test import TestCase, TransactionTestCase

from broker import gateway_ops, leases, services, supervisor
from broker.models import AppInstall, AuditEntry
from broker.tests.base import reset_broker
from egress import baseline, ingest, jobs, notices, psl, regroup
from egress import names as N
from egress.models import (
    CATALOG, GAP_REJECTED, REVIEWED, EgressCount, EgressDomain, EgressHost, EgressNotice, EgressPurge,
    GatewayGap,
)

from .base import GW_ADDR, GW_TOKEN, envelope, gateway, row


def utc(case):
    from django.utils import timezone

    p = mock.patch("hub.quiet_hours.site_tz", return_value=timezone.get_fixed_timezone(0))
    p.start()
    case.addCleanup(p.stop)


def app_not_found(app_id, *args, **kwargs):
    """The app manager's explicit answer that it has no ``app_id`` (``supervisor.app_gone``)."""
    raise supervisor.NotFound("no such app", 404, {"error": "app_not_found", "app": app_id})


def gone():
    """The app manager says it has no such app (the uninstall's evidence)."""
    return mock.patch("broker.supervisor.get_app", side_effect=app_not_found)


def removed():
    return mock.patch("broker.supervisor.delete_app", return_value={"deleted": True, "purged_data": True})


@skipUnless(connection.vendor == "postgresql", "the uninstall's transaction and row locks need Postgres")
class PurgeIntentTests(TransactionTestCase):
    """A failure in the hub's own cleanup after the app manager removed the
    app (the record's delete, guest access) can't lose the request: the
    uninstall's transaction rolls back, the request doesn't."""

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)
        AppInstall.objects.create(app_id="weather", runtime="container", port=9301)
        ingest.ingest(envelope([row()]))

    def fail_cleanup(self):
        return mock.patch("hub.guest_access.on_uninstall", side_effect=RuntimeError("cleanup"))

    def test_a_cleanup_failure_after_removal_keeps_the_request(self):
        with removed(), gone(), self.fail_cleanup():
            with self.assertRaises(RuntimeError):
                services.uninstall("weather", purge=True)
        self.assertTrue(AppInstall.objects.filter(app_id="weather").exists())  # rolled back with the failure
        purge = EgressPurge.objects.get(app_id="weather")
        self.assertIsNotNone(purge.requested)
        self.assertTrue(jobs.pending("weather"))  # the page says pending, not done
        # The app manager has no such app (the record is one the failure left behind): the waker purges.
        with gone():
            self.assertEqual(jobs.retry_purges(), 1)
        self.assertFalse(EgressHost.objects.exists())
        self.assertTrue(EgressPurge.objects.get(app_id="weather").done)
        # The admin runs the uninstall again to finish the hub's side: nothing more is owed.
        with removed(), gone():
            result = services.uninstall("weather", purge=True)
        self.assertFalse(result["report_pending"])
        self.assertFalse(AppInstall.objects.filter(app_id="weather").exists())

    def test_the_waker_settles_only_on_the_app_being_gone(self):
        jobs.mark_purge("weather")  # an uninstall asked, and its delete gave no clear answer
        with mock.patch("broker.supervisor.get_app", side_effect=RuntimeError("down")):
            self.assertEqual(jobs.retry_purges(), 0)
        with mock.patch("broker.supervisor.get_app", return_value={"id": "weather"}):
            self.assertEqual(jobs.settle_requests(), 0)  # it still has the app: kept, not withdrawn
        self.assertTrue(EgressPurge.objects.filter(requested__isnull=False).exists())
        self.assertTrue(EgressHost.objects.exists())
        with gone():
            self.assertEqual(jobs.retry_purges(), 1)
        self.assertFalse(EgressHost.objects.exists())

    def test_a_failure_before_removal_withdraws_it(self):
        # A definite refusal (409): the app manager didn't act. (An ambiguous one keeps it: test_review_r9.)
        with mock.patch("broker.supervisor.delete_app", side_effect=supervisor.Conflict("busy", 409)):
            with self.assertRaises(supervisor.Conflict):
                services.uninstall("weather", purge=True)
        self.assertFalse(EgressPurge.objects.exists())
        self.assertTrue(EgressHost.objects.exists())

    def test_negative_control_a_request_inside_the_uninstall_transaction_is_lost(self):
        # What the uninstall did before: the request written inside its transaction.
        with self.assertRaises(RuntimeError), leases.fence():
            jobs.mark_purge("weather")
            raise RuntimeError("cleanup")
        self.assertFalse(EgressPurge.objects.exists())

    def test_negative_control_the_old_settle_rule_drops_it(self):
        # The rule before: the same install record means still installed, whatever the app manager says.
        # After a cleanup failure that followed the removal (record rolled back, app gone) it drops the request.
        jobs.mark_purge("weather")

        def old_settle(now=None):
            for r in list(EgressPurge.objects.filter(requested__isnull=False)):
                if AppInstall.objects.filter(app_id=r.app_id).exists():
                    jobs.unmark_purge(r.app_id)  # "still installed": withdrawn
            return 1

        with gone(), mock.patch.object(jobs, "settle_requests", old_settle):
            jobs.retry_purges()
        self.assertFalse(EgressPurge.objects.exists())  # the request is lost
        self.assertTrue(EgressHost.objects.exists())  # and the data stays forever


@skipUnless(connection.vendor == "postgresql", "row locks need Postgres")
class PurgeIngestRaceTests(TransactionTestCase):
    """A chunk being stored when the purge is confirmed can't bring old rows
    back: the purge waits for it, and deletes what it stored."""

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)

    def race(self):
        reached, go, errors, out = threading.Event(), threading.Event(), [], {}
        real = ingest.schema.in_window

        def paused(r, now):
            # The chunk has read the purge cutoffs; it waits here before storing rows.
            if r["host"] == "late.example.net" and not reached.is_set():
                reached.set()
                go.wait(10)
            return real(r, now)

        old = int(time.time()) - 60

        def store():
            try:
                ingest.ingest(envelope([row(host="late.example.net", sni="late.example.net", first=old,
                                            last=old + 5)]))
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        def uninstall():
            try:
                with removed(), gone():
                    out["result"] = services.uninstall("weather", purge=True)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)
            finally:
                connection.close()

        with mock.patch.object(ingest.schema, "in_window", side_effect=paused):
            a = threading.Thread(target=store)
            a.start()
            self.assertTrue(reached.wait(10))
            b = threading.Thread(target=uninstall)
            b.start()
            b.join(1.0)
            out["waited"] = b.is_alive()  # the purge is waiting for the chunk
            go.set()
            a.join(10)
            b.join(10)
        self.assertEqual(errors, [])
        return out

    def test_the_purge_waits_for_a_chunk_in_flight(self):
        out = self.race()
        self.assertTrue(out["waited"])
        self.assertFalse(out["result"]["report_pending"])
        self.assertFalse(EgressHost.objects.filter(app_id="weather").exists())
        self.assertFalse(EgressDomain.objects.filter(app_id="weather").exists())

    def test_a_chunk_after_the_purge_drops_what_came_before(self):
        with removed(), gone():
            services.uninstall("weather", purge=True)
        old = int(time.time()) - 60
        ingest.ingest(envelope([row(host="late.example.net", sni="late.example.net", first=old, last=old + 5)]))
        self.assertFalse(EgressHost.objects.filter(app_id="weather").exists())

    def test_negative_control_without_the_lock_old_rows_come_back(self):
        stub = mock.Mock()
        stub.locked.return_value = None
        with mock.patch.object(jobs, "EgressState", stub):
            out = self.race()
        self.assertFalse(out["waited"])
        self.assertTrue(EgressHost.objects.filter(app_id="weather", host="late.example.net").exists())


OLD_LIST = "com\nnet\norg\n"
NEW_LIST = "com\nnet\norg\n// ===BEGIN PRIVATE DOMAINS===\nshared.com\n"


class RegroupCapTests(TestCase):
    """A split takes its slot through ingest's domain cap; past it the new
    group's names fold into (other). Catalog inheritance and Looks fine stay."""

    def setUp(self):
        utc(self)
        folder = Path(tempfile.mkdtemp())
        self.list = folder / "public_suffix_list.dat"
        self.write(OLD_LIST)
        p = mock.patch.object(psl, "LIST", self.list)
        p.start()
        self.addCleanup(p.stop)
        cap = mock.patch.object(ingest, "APP_DOMAINS", 1)
        cap.start()
        self.addCleanup(cap.stop)
        self.addCleanup(regroup.clear_cache)
        hosts = {"weather": frozenset({"a.shared.com"})}
        baseline.apply({"weather": frozenset({"shared.com"})}, etag='"v1"', hosts=hosts)
        baseline.transport = httpx.MockTransport(lambda request: httpx.Response(304))
        self.addCleanup(setattr, baseline, "transport", None)
        ingest.ingest(envelope([row(host="a.shared.com", sni="a.shared.com", conns=2),
                                row(host="x.shared.com", sni="x.shared.com", conns=5)]))
        self.assertEqual(EgressDomain.objects.get().domain, "shared.com")

    def write(self, text):
        self.list.write_text(text, encoding="utf-8")
        regroup.clear_cache()

    def check_counts(self):
        self.assertEqual(EgressCount.objects.get(scope="domains:weather").keys,
                         EgressDomain.objects.filter(app_id="weather").count())
        self.assertLessEqual(EgressDomain.objects.filter(app_id="weather").count(), 1)

    def test_a_split_at_capacity_folds_the_rest(self):
        self.write(NEW_LIST)
        self.assertTrue(regroup.ensure())
        self.check_counts()
        dom = EgressDomain.objects.get()
        self.assertEqual((dom.domain, dom.status), ("a.shared.com", CATALOG))  # took the freed slot, listed
        self.assertEqual(set(EgressHost.objects.values_list("host", flat=True)), {"a.shared.com", N.OTHER})
        other = EgressHost.objects.get(host=N.OTHER)
        self.assertEqual((other.conns, other.domain, other.port), (5, N.OTHER, 0))
        self.assertFalse(EgressNotice.objects.exists())  # nothing new was seen

    def test_a_reviewed_group_keeps_its_slot_and_decision(self):
        notices.looks_fine("weather", "shared.com", None)
        self.write(NEW_LIST)
        regroup.ensure()
        self.check_counts()
        dom = EgressDomain.objects.get()
        self.assertEqual((dom.domain, dom.status), ("shared.com", REVIEWED))
        self.assertIsNotNone(dom.reviewed_at)
        self.assertEqual(set(EgressHost.objects.values_list("host", flat=True)), {N.OTHER})
        self.assertEqual(EgressHost.objects.get().conns, 7)
        self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())

    def test_repeated_regrouping_stays_under_the_cap(self):
        for i, text in enumerate((NEW_LIST, OLD_LIST, NEW_LIST, OLD_LIST, NEW_LIST)):
            with self.subTest(round=i):
                self.write(text)
                regroup.ensure()
                self.check_counts()
                self.assertEqual(sum(EgressHost.objects.values_list("conns", flat=True)), 7)
                self.assertFalse(EgressNotice.objects.filter(acked_at__isnull=True).exists())
        # A new name past the cap takes no group (and raises nothing): the counts still match.
        ingest.ingest(envelope([row(host="api.tracker.org", sni="api.tracker.org")]))
        self.check_counts()

    def test_an_open_notice_follows_a_folded_name_to_other(self):
        notices.raise_mismatch("weather", "shared.com", "x.shared.com", "y.example.org", pushable=False)
        self.write(NEW_LIST)
        regroup.ensure()
        self.check_counts()
        n = EgressNotice.objects.get(acked_at__isnull=True)
        self.assertEqual(n.domain, N.OTHER)

    def test_negative_control_without_the_cap_it_passes_it(self):
        self.write(NEW_LIST)
        with mock.patch.object(ingest, "_reserve", return_value=True):
            regroup.ensure()
        self.assertEqual(EgressDomain.objects.filter(app_id="weather").count(), 2)
        self.assertEqual(set(EgressHost.objects.values_list("host", flat=True)), {"a.shared.com", "x.shared.com"})


class RejectedAuditTests(TestCase):
    """A report of a connection to a non-public address: a gap and an audit
    entry with the count, never the name or the address."""

    def setUp(self):
        utc(self)
        reset_broker()
        self.addCleanup(reset_broker)
        gateway_ops.bucket.tokens, gateway_ops.bucket.last = gateway_ops.bucket.burst, None

    def post(self, rows):
        with gateway():
            return self.client.post("/_broker/rpc/gateway.egress_report", json.dumps(envelope(rows)),
                                    content_type="application/json", SERVER_PORT="8099", REMOTE_ADDR=GW_ADDR,
                                    HTTP_AUTHORIZATION=f"Bearer {GW_TOKEN}")

    def test_rejected_rows_are_audited_as_a_count(self):
        answer = self.post([row(host="secret.example.net", sni="secret.example.net", addrs=["10.9.8.7"], conns=4),
                            row()])
        self.assertEqual(answer.status_code, 200)
        self.assertEqual(GatewayGap.objects.get(kind=GAP_REJECTED).conns, 4)
        entry = AuditEntry.objects.get()
        self.assertEqual((entry.op, entry.allowed), ("gateway.egress_report", False))
        text = json.dumps(list(AuditEntry.objects.values()), default=str)
        self.assertIn("4 connection(s)", text)
        self.assertNotIn("secret", text)
        self.assertNotIn("10.9.8.7", text)

    def test_negative_control_a_clean_report_audits_nothing(self):
        self.assertEqual(self.post([row()]).status_code, 200)
        self.assertFalse(AuditEntry.objects.exists())
