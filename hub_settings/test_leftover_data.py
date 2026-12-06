"""Settings -> Apps -> Leftover data (#477): data the supervisor kept after an
uninstall, listed with an opaque generation and deleted only as listed.

The supervisor side (generations, partial records, locks) is tested in
bdh-supervisor; here: what the hub shows, who may delete, what it refuses
before asking, how every reply maps to one outcome and message, what it
audits, and when an uninstall points at the card.
"""
import json
from contextlib import contextmanager
from unittest.mock import patch

import httpx
from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.test import Client, TestCase, override_settings
from django.urls import reverse

from broker import jobs, leases, services, supervisor
from broker.models import AppInstall, AppLease, AuditEntry
from broker.tests.base import reset_broker
from broker.tests.test_supervisor import SUPERVISOR, CatalogTestCase, SupervisorMixin, leftover
from hub_settings.test_apps import uninstall_form

GEN = "a" * 32
OTHER = "b" * 32
APPS = "/settings/apps/"
CARD = "/settings/apps/leftover/"
CARD_MARK = 'class="hst-card ap-left"'  # the card itself (the page's #leftover-data wraps it and the outcome)
# What a supervisor or Docker error might carry that must never reach a page or the audit.
SECRET_TOKEN = "t" * 64
SOCKET = "/run/test.sock"
LEAKY = f"driver said: Bearer {SECRET_TOKEN} at unix://{SOCKET} (Error response from daemon)"


def url(app_id="hello"):
    return reverse("hub_settings_leftover_delete", args=[app_id])


class IdPatternTests(TestCase):
    """App ids and generations are checked whole: ``$`` also matches before a final newline."""

    def test_no_trailing_newline_gets_through(self):
        self.assertIsNone(services.GENERATION_RE.fullmatch(GEN + "\n"))
        self.assertIsNone(services.APP_ID_RE.fullmatch("hello\n"))

    def test_nothing_checks_them_with_match_or_search(self):
        import pathlib
        import re

        root = pathlib.Path(__file__).resolve().parent.parent
        loose = re.compile(r"\b(?:APP_ID_RE|GENERATION_RE)\.(?:match|search)\(")
        found = [f"{path.relative_to(root)}:{n}" for path in root.glob("*/**/*.py")
                 if ".venv" not in path.parts and "node_modules" not in path.parts
                 for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1) if loose.search(line)]
        self.assertEqual(found, [], "use fullmatch")


@override_settings(**SUPERVISOR)
class LeftoverTestCase(SupervisorMixin, CatalogTestCase, TestCase):
    def setUp(self):
        super().setUp()
        reset_broker()
        self.addCleanup(reset_broker)
        jobs.clear()
        self.addCleanup(jobs.clear)
        self.staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(self.staff)
        patcher = patch("hub_settings.apps_views.ha_config.instances", return_value=[])
        patcher.start()
        self.addCleanup(patcher.stop)

    def answer(self, handler):
        """Route every supervisor request to ``handler(request)`` for the rest of the test."""
        patcher = patch.object(supervisor, "transport", httpx.MockTransport(handler))
        patcher.start()
        self.addCleanup(patcher.stop)

    def data_calls(self, method=None):
        return [r for r in self.sup.requests if r.url.path.startswith("/data")
                and (method is None or r.method == method)]

    def page(self):
        """The Leftover data card as the Apps page fetches it after loading."""
        return self.client.get(CARD)

    def post(self, app_id="hello", generation=GEN, client=None, **kw):
        data = {"generation": generation} if generation is not None else {}
        return (client or self.client).post(url(app_id), data, **kw)

    def said(self, response):
        """The one message the request left, as (level tag, text). The messages are then
        dropped, so the next request in the same test (a subtest) starts with none."""
        got = [(m.level_tag, str(m)) for m in get_messages(response.wsgi_request)]
        self.client.cookies.pop("messages", None)
        session = self.client.session
        if session.pop("_messages", None) is not None:
            session.save()
        self.assertEqual(len(got), 1, got)
        return got[0]

    def audit(self):
        entries = list(AuditEntry.objects.filter(op="app.data_delete"))
        self.assertEqual(len(entries), 1, [e.detail for e in entries])
        return entries[0], json.loads(entries[0].detail)


class ListingTests(LeftoverTestCase):
    """services.leftover_data(): hidden, error or ok, one case each."""

    def test_hidden_when_the_supervisor_is_off(self):
        with self.settings(BDH_SUPERVISOR_TOKEN=""):
            self.assertEqual(services.leftover_data().status, "hidden")
        self.assertEqual(self.data_calls(), [])

    def test_hidden_on_an_old_supervisor_404_without_a_kind(self):
        self.sup.leftovers = None
        self.assertEqual(services.leftover_data().status, "hidden")

    def test_hidden_on_405(self):
        self.answer(lambda r: httpx.Response(405, json={"detail": "Method Not Allowed"}))
        self.assertEqual(services.leftover_data().status, "hidden")

    def test_hidden_on_a_reply_without_supported(self):
        self.answer(lambda r: httpx.Response(200, json={"leftovers": [leftover()]}))
        self.assertEqual(services.leftover_data().status, "hidden")

    def test_error_when_unreachable(self):
        def down(request):
            raise httpx.ConnectError("no such file")
        self.answer(down)
        self.assertEqual(services.leftover_data().status, "error")

    def test_error_on_500(self):
        self.answer(lambda r: httpx.Response(500, text="Internal Server Error"))
        self.assertEqual(services.leftover_data().status, "error")

    def test_error_on_502_driver(self):
        self.answer(lambda r: httpx.Response(502, json={"kind": "driver"}))
        self.assertEqual(services.leftover_data().status, "error")

    def test_error_on_401(self):
        with self.settings(BDH_SUPERVISOR_TOKEN="x" * 64):
            self.assertEqual(services.leftover_data().status, "error")

    def test_error_on_a_timeout(self):
        def slow(request):
            raise httpx.ReadTimeout("timed out")
        self.answer(slow)
        self.assertEqual(services.leftover_data().status, "error")

    def test_ok_hides_installed_and_leased_apps(self):
        self.sup.leftovers = [leftover("hello"), leftover("cams", generation=OTHER), leftover("lights")]
        AppInstall.objects.create(app_id="cams", runtime=AppInstall.CONTAINER)
        lease = leases.acquire("lights", "install")
        self.addCleanup(lease.release)
        got = services.leftover_data()
        self.assertEqual(got.status, "ok")
        self.assertEqual([r["app_id"] for r in got.rows], ["hello"])
        self.assertEqual(got.rows[0]["generation"], GEN)

    def test_ok_with_no_rows(self):
        got = services.leftover_data()
        self.assertEqual((got.status, got.rows), ("ok", []))

    def test_an_unknown_state_reads_not_installed(self):
        self.sup.leftovers = [leftover("hello", state="half_done")]
        got = services.leftover_data().rows[0]
        self.assertEqual(got["state"], "not_installed")
        self.assertEqual(got["volumes"], [{"name": "bdh-app-hello-data", "role": "data"},
                                          {"name": "bdh-app-hello-data-snap", "role": "snapshot"}])


def malformed_listings():
    """Replies to GET /data that aren't the promised shape, each with a well-formed row beside it
    where it can have one: none of them may be shown (or offered for deleting) in part."""
    def row(**change):
        out = leftover("hello")
        out.update(change)
        return {k: v for k, v in out.items() if v is not DROP}

    def vols(*volumes):
        return row(volumes=list(volumes))

    data = {"name": "bdh-app-hello-data", "role": "data"}
    good = leftover("cams")
    rows = {
        "a row that isn't an object": ["hello"],
        "a bad app id": [row(app_id="Bad Id")],
        "an app id that isn't a string": [row(app_id=7)],
        "no app id": [row(app_id=DROP)],
        "a short generation": [row(generation="abc")],
        "a generation with a trailing newline": [row(generation=GEN + "\n")],
        "an app id with a trailing newline": [row(app_id="hello\n")],
        "no generation": [row(generation=DROP)],
        "a state that isn't a string": [row(state=["partly_deleted"])],
        "no volumes": [row(volumes=DROP)],
        "empty volumes": [vols()],
        "volumes not a list": [row(volumes={"name": "bdh-app-hello-data"})],
        "a volume that isn't an object": [vols("bdh-app-hello-data")],
        "another app's volume": [vols(data, {"name": "bdh-app-other-data", "role": "data"})],
        "a foreign name": [vols({"name": "/etc/passwd", "role": "data"})],
        "a volume twice": [vols(data, data)],
        "a role that doesn't match": [vols({"name": "bdh-app-hello-data", "role": "snapshot"})],
        "a missing role": [vols({"name": "bdh-app-hello-data-snap"})],
        "an app twice": [leftover("hello"), leftover("hello", generation=OTHER)],
    }
    out = {name: {"supported": 1, "leftovers": [good, *bad]} for name, bad in rows.items()}
    out.update({"leftovers missing": {"supported": 1}, "leftovers not a list": {"supported": 1, "leftovers": {}},
                "leftovers null": {"supported": 1, "leftovers": None},
                "a list, not an object": [good], "a string": "ok", "null": None})
    return out


DROP = object()


class MalformedListingTests(LeftoverTestCase):
    """Strict listing shape (#477 review): any malformed listing is "couldn't check", never a partial list."""

    def listing(self, body):
        self.answer(lambda r: httpx.Response(200, json=body) if r.url.path == "/data" else self.sup(r))

    def test_every_malformed_shape_is_an_error(self):
        for name, body in malformed_listings().items():
            with self.subTest(name):
                self.listing(body)
                got = services.leftover_data()
                self.assertEqual((got.status, got.rows), ("error", []))

    def test_every_malformed_shape_shows_check_again(self):
        for name, body in malformed_listings().items():
            with self.subTest(name):
                self.listing(body)
                page = self.page()
                self.assertContains(page, "Couldn\u2019t check for leftover data just now.")
                self.assertContains(page, "ap-recheck")
                self.assertNotContains(page, 'class="hst-app ap-left-row"')
                self.assertNotContains(page, "<form")

    def test_a_snapshot_alone_is_a_row(self):
        self.sup.leftovers = [{"app_id": "hello", "generation": GEN, "state": "partly_deleted",
                               "volumes": [{"name": "bdh-app-hello-data-snap", "role": "snapshot"}]}]
        self.assertEqual(services.leftover_data().status, "ok")

    def test_the_card_reply_is_marked(self):
        # The page inserts only a reply carrying this (never a sign-in page it was redirected to).
        for leftovers in ([leftover("hello")], [], None):
            with self.subTest(leftovers=leftovers):
                self.sup.leftovers = leftovers
                self.assertEqual(self.page()["X-Leftover-Card"], "1")


class CardTests(LeftoverTestCase):
    """The card on Settings -> Apps: one test per state, and the row's second line."""

    def test_the_apps_page_fetches_the_card_after_it_loads(self):
        # The Apps page never waits on the app manager: it has a slot the card is fetched into.
        self.sup.leftovers = [leftover("hello")]
        page = self.client.get(APPS)
        self.assertContains(page, f'<div id="ap-leftover" data-url="{CARD}"></div>')
        self.assertEqual(self.data_calls(), [])
        self.assertContains(self.page(), CARD_MARK)

    def test_hidden_listing_shows_no_card(self):
        self.sup.leftovers = None
        self.assertNotContains(self.page(), CARD_MARK)

    def test_error_shows_the_card_with_check_again_and_no_list(self):
        self.answer(lambda r: httpx.Response(500, text="boom") if r.url.path == "/data"
                    else httpx.Response(200, json={"apps": []}))
        page = self.page()
        self.assertContains(page, CARD_MARK)
        self.assertContains(page, "Couldn\u2019t check for leftover data just now.")
        self.assertContains(page, '<a class="hst-btn ap-recheck" href="/settings/apps/#leftover-data">Check again</a>',
                            html=False)
        self.assertNotContains(page, 'class="hst-app ap-left-row"')
        self.assertNotContains(page, "Data kept from apps that were uninstalled")

    def test_rows_show_the_card(self):
        self.sup.leftovers = [leftover("hello")]
        page = self.page()
        self.assertContains(page, '<h3>Leftover data</h3>', html=False)
        self.assertContains(page, "Data kept from apps that were uninstalled. Install the app again to pick it "
                                  "back up. Deleting it can\u2019t be undone.")
        self.assertContains(page, "<b>Hello</b>", html=False)  # the catalog's name, never the id
        self.assertContains(page, f'action="{url()}"')
        self.assertContains(page, f'<input type="hidden" name="generation" value="{GEN}">', html=False)
        self.assertContains(page, 'aria-label="Press and hold to delete Hello data"')
        self.assertContains(page, 'data-hold-variant="compact" data-hold-tone="danger"')
        self.assertContains(page, '<span class="lbl">Delete Hello data</span>', html=False)  # no icon (UX)
        self.assertNotContains(page, "fa-trash")
        self.assertContains(page, 'data-hold-pending="Deleting\u2026"', html=False)
        # Below Built in.
        body = page.content.decode()
        if "<h3>Built in</h3>" in body:
            self.assertLess(body.index("<h3>Built in</h3>"), body.index(CARD_MARK))

    def test_no_rows_shows_no_card(self):
        self.assertNotContains(self.page(), CARD_MARK)

    def sub_line(self, row):
        self.sup.leftovers = [row]
        body = self.page().content.decode()
        start = body.index('class="hst-app ap-left-row"')
        return body[body.index("<small>", start) + 7:body.index("</small>", start)]

    def test_partly_deleted_only_when_the_supervisor_says_so(self):
        self.assertEqual(self.sub_line(leftover(state="partly_deleted", snapshot=False)), "Partly deleted")

    def test_a_one_volume_leftover_never_cleaned_up_is_not_installed(self):
        self.assertEqual(self.sub_line(leftover(state="not_installed", snapshot=False)), "Not installed")

    def test_a_two_volume_leftover_is_not_installed(self):
        self.assertEqual(self.sub_line(leftover(state="not_installed")), "Not installed")

    def test_an_unknown_state_is_not_installed(self):
        self.assertEqual(self.sub_line(leftover(state="something_new")), "Not installed")

    def test_names_are_escaped(self):
        self.served = {"schema": 1, "apps": {"hello": {"name": "<b>Hi</b>", "description": "", "repo": "x/y",
                                                       "versions": []}}}
        from broker import catalog

        catalog.refresh(force=True)
        self.sup.leftovers = [leftover("hello")]
        page = self.page()
        self.assertNotContains(page, "<b>Hi</b> data")
        self.assertContains(page, "&lt;b&gt;Hi&lt;/b&gt;")


class AccessTests(LeftoverTestCase):
    def assert_untouched(self):
        self.assertEqual(self.data_calls("DELETE"), [])
        self.assertFalse(AuditEntry.objects.filter(op="app.data_delete").exists())

    def test_anonymous_goes_to_login(self):
        self.client.logout()
        response = self.post()
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assert_untouched()

    def test_signed_in_non_staff_goes_to_login(self):
        guest = get_user_model().objects.create_user("guest", password="pw")
        client = Client()
        client.force_login(guest)
        response = self.post(client=client)
        self.assertEqual(response.status_code, 302)
        self.assertIn("login", response["Location"])
        self.assert_untouched()

    def test_get_is_405(self):
        self.assertEqual(self.client.get(url()).status_code, 405)
        self.assert_untouched()

    def test_no_csrf_is_403(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.staff)
        self.assertEqual(self.post(client=client).status_code, 403)
        self.assert_untouched()

    def test_bad_or_missing_generation_or_app_is_400(self):
        for app_id, generation in (("hello", None), ("hello", ""), ("hello", "A" * 32), ("hello", "a" * 31),
                                   ("hello", "a" * 33), ("hello", "g" * 32), ("hello", GEN + "\n"),
                                   ("Hello", GEN), ("-x", GEN),
                                   ("x" * 65, GEN)):
            with self.subTest(app_id=app_id, generation=generation):
                self.assertEqual(self.post(app_id, generation).status_code, 400)
        self.assert_untouched()


class RefusalTests(LeftoverTestCase):
    """Refused before the supervisor is asked."""

    def setUp(self):
        super().setUp()
        self.sup.leftovers = [leftover("hello")]

    def refused(self, outcome, text):
        response = self.post()
        self.assertRedirects(response, APPS + "#leftover-data", fetch_redirect_response=False)
        self.assertEqual(self.said(response), ("warning", text))
        self.assertEqual(self.data_calls("DELETE"), [])
        entry, detail = self.audit()
        self.assertEqual(detail, {"by": "staff", "outcome": outcome})
        self.assertFalse(entry.allowed)

    def test_busy_lease(self):
        lease = leases.acquire("hello", "install")
        self.addCleanup(lease.release)
        self.refused("busy", "Hello is being installed or updated, so its data wasn\u2019t deleted. "
                             "Try again when it\u2019s finished.")
        self.assertEqual(AppLease.objects.get().op, "install")  # still theirs

    def test_running_job(self):
        jobs._jobs["hello"] = {"label": "Installing", "state": jobs.RUNNING, "error": "", "ended": 0.0, "info": {}}
        self.refused("busy", "Hello is being installed or updated, so its data wasn\u2019t deleted. "
                             "Try again when it\u2019s finished.")

    def test_a_job_that_starts_while_the_lease_is_taken(self):
        real = leases.acquire

        def acquire(app_id, op):
            jobs._jobs["hello"] = {"label": "Installing", "state": jobs.RUNNING, "error": "", "ended": 0.0,
                                   "info": {}}
            return real(app_id, op)

        with patch("broker.leases.acquire", side_effect=acquire):
            self.refused("busy", "Hello is being installed or updated, so its data wasn\u2019t deleted. "
                                 "Try again when it\u2019s finished.")
        self.assertFalse(AppLease.objects.exists())

    def test_installed_before_the_lease(self):
        AppInstall.objects.create(app_id="hello", runtime=AppInstall.CONTAINER)
        self.refused("installed", "Hello is installed again, so its data is in use. Nothing was deleted.")

    def test_installed_inside_the_fence(self):
        real = leases.fence

        @contextmanager
        def fence():
            AppInstall.objects.create(app_id="hello", runtime=AppInstall.CONTAINER)  # lands as the fence closes
            with real() as lease:
                yield lease

        with patch("broker.leases.fence", fence):
            self.refused("installed", "Hello is installed again, so its data is in use. Nothing was deleted.")
        self.assertFalse(AppLease.objects.exists())

    def test_a_lease_taken_over_before_the_fence_is_lost(self):
        real = leases.fence

        @contextmanager
        def fence():
            AppLease.objects.filter(app_id="hello").update(token="someone-else")  # a takeover
            with real() as lease:
                yield lease

        with patch("broker.leases.fence", fence), \
                patch.object(supervisor, "get_app", side_effect=supervisor.NotFound("gone", 404, {"error": "app_not_found", "app": "hello"})):
            self.refused("busy", "Hello is being installed or updated, so its data wasn\u2019t deleted. "
                                 "Try again when it\u2019s finished.")

    def test_the_call_runs_inside_the_fence_under_the_lease(self):
        real, inside = leases.fence, []

        @contextmanager
        def fence():
            with real() as lease:
                inside.append(True)
                yield lease
                inside.pop()

        def delete_data(app_id, generation):
            self.assertEqual(inside, [True], "called outside the fence")
            self.assertEqual(AppLease.objects.get(app_id="hello").op, "data_delete")
            return 200, {"deleted": ["bdh-app-hello-data"]}

        with patch("broker.leases.fence", fence), patch.object(supervisor, "delete_data", side_effect=delete_data) as d:
            self.post()
        d.assert_called_once_with("hello", GEN)
        self.assertFalse(AppLease.objects.exists())


class OutcomeTests(LeftoverTestCase):
    """Every supervisor reply maps to one outcome, message and level, and is audited."""

    def setUp(self):
        super().setUp()
        self.sup.leftovers = [leftover("hello")]

    def deleting(self, reply=None, raises=None):
        """POST a delete the supervisor answers with ``reply`` ((status, body)) or by raising ``raises``."""
        if raises is not None:
            def handler(request):
                if request.method == "DELETE":
                    raise raises
                return self.sup(request)
            self.answer(handler)
        elif reply is not None:
            self.sup.data_reply = reply
        response = self.post()
        self.assertRedirects(response, APPS + "#leftover-data", fetch_redirect_response=False)
        return response

    def check(self, response, level, text, outcome, allowed, deleted=None, kept=None):
        got_level, got_text = self.said(response)
        self.assertEqual((got_level, got_text), (level, text))
        entry, detail = self.audit()
        want = {"by": "staff", "outcome": outcome}
        if deleted is not None:
            want.update(deleted=deleted, kept=kept or [])
        self.assertEqual(detail, want)
        self.assertEqual(entry.allowed, allowed)
        for leak in (SECRET_TOKEN, SOCKET, "daemon", GEN, "Bearer"):
            self.assertNotIn(leak, got_text)
            self.assertNotIn(leak, entry.detail)

    def test_200_deleted(self):
        response = self.deleting()
        self.check(response, "success", "Hello data deleted.", "deleted", True,
                   deleted=["bdh-app-hello-data", "bdh-app-hello-data-snap"])
        self.assertEqual(json.loads(self.data_calls("DELETE")[0].content), {"generation": GEN})
        self.assertNotContains(self.page(), CARD_MARK)  # no rows left: no card

    def test_404_no_data_is_already_gone_never_deleted(self):
        response = self.deleting((404, {"kind": "no_data"}))
        self.check(response, "success", "Hello data was already gone.", "already_gone", True)

    def test_500_partial(self):
        body = {"kind": "partial", "deleted": ["bdh-app-hello-data-snap"],
                "kept": [{"name": "bdh-app-hello-data", "reason_code": "driver"}], "generation": OTHER,
                "detail": LEAKY}
        response = self.deleting((500, body))
        self.check(response, "warning", "Only some of Hello data was deleted. The rest is still on the hub. "
                                        "Delete it again to finish.", "partial", True,
                   deleted=["bdh-app-hello-data-snap"], kept=[{"name": "bdh-app-hello-data", "reason_code": "driver"}])
        self.assertContains(self.page(), CARD_MARK)  # still listed

    def assert_unknown(self, response):
        text = self.said(response)[1]
        self.assertEqual(text, "The hub couldn\u2019t confirm whether Hello data was deleted. Wait a minute, then "
                               '<a class="ap-msg-link" href="/settings/apps/#leftover-data">check again</a>.')
        entry, detail = self.audit()
        self.assertEqual(detail, {"by": "staff", "outcome": "unknown"})  # no names: nothing was confirmed
        self.assertTrue(entry.allowed)
        for leak in (SECRET_TOKEN, SOCKET, "daemon", GEN):
            self.assertNotIn(leak, entry.detail)
            self.assertNotIn(leak, text)
        self.assertNotIn("Partly", self.page().content.decode())

    def test_no_reply_after_send_is_unknown(self):
        for exc in (httpx.ReadTimeout(LEAKY), httpx.RemoteProtocolError(LEAKY), httpx.ReadError(LEAKY),
                    httpx.WriteError(LEAKY)):
            with self.subTest(type(exc).__name__):
                AuditEntry.objects.all().delete()
                self.assert_unknown(self.deleting(raises=exc))

    def test_a_status_without_a_kind_is_unknown(self):
        for status, body in ((502, "<html>Bad gateway</html>"), (500, LEAKY), (200, "not json"),
                             (401, {"detail": "bad token"}), (422, {"detail": [{"msg": "generation"}]})):
            with self.subTest(status=status):
                AuditEntry.objects.all().delete()

                def handler(request, status=status, body=body):
                    if request.method == "DELETE":
                        return (httpx.Response(status, json=body) if isinstance(body, dict)
                                else httpx.Response(status, text=body))
                    return self.sup(request)

                self.answer(handler)
                self.assert_unknown(self.post())

    def test_502_unknown_is_unknown_never_partial(self):
        # The supervisor itself couldn't tell what Docker removed.
        self.assert_unknown(self.deleting((502, {"kind": "unknown", "detail": LEAKY})))

    def test_409_changed(self):
        response = self.post(generation=OTHER)  # the fake has GEN: a stale page
        self.check(response, "warning", "Nothing was deleted. Hello data changed after this page opened. Look at the "
                                        "list again, then delete it if you still want to.", "changed", False)
        self.assertEqual(json.loads(self.data_calls("DELETE")[0].content), {"generation": OTHER})
        self.assertContains(self.page(), f'value="{GEN}"')  # the refreshed list offers the new one

    def test_409_installed(self):
        response = self.deleting((409, {"kind": "installed"}))
        self.check(response, "warning", "Hello is installed again, so its data is in use. Nothing was deleted.",
                   "installed", False)

    def test_409_in_use(self):
        response = self.deleting((409, {"kind": "in_use", "detail": LEAKY}))
        self.check(response, "error", "Couldn\u2019t delete Hello data, so it\u2019s still on the hub. Something on "
                                      "the hub is still using it.", "in_use", False)

    def test_502_driver(self):
        body = {"kind": "driver", "detail": LEAKY,
                "kept": [{"name": "bdh-app-hello-data", "reason_code": "driver"},
                         {"name": "bdh-app-hello-data-snap", "reason_code": "not_tried"}]}
        response = self.deleting((502, body))
        self.check(response, "error", "Couldn\u2019t delete Hello data, so it\u2019s still on the hub. Try again, or "
                                      "check the hub log.", "failed", True, deleted=[],
                   kept=[{"name": "bdh-app-hello-data", "reason_code": "driver"},
                         {"name": "bdh-app-hello-data-snap", "reason_code": "not_tried"}])

    def test_502_driver_with_a_malformed_kept_names_nothing(self):
        # Nothing was deleted either way; a kept list that doesn't add up isn't repeated in the audit.
        for kept in ([{"name": "/etc/passwd", "reason_code": "driver"}],
                     [{"name": "bdh-app-hello-data", "reason_code": LEAKY}],
                     [{"name": "bdh-app-hello-data", "reason_code": "driver"}] * 2, "x", None):
            with self.subTest(kept=kept):
                AuditEntry.objects.all().delete()
                response = self.deleting((502, {"kind": "driver", "kept": kept}))
                self.check(response, "error", "Couldn\u2019t delete Hello data, so it\u2019s still on the hub. Try "
                                              "again, or check the hub log.", "failed", True, deleted=[], kept=[])

    def test_another_typed_error_is_failed(self):
        for status, kind in ((500, "boom"), (409, "partial"), (400, "nope")):
            with self.subTest(status=status, kind=kind):
                AuditEntry.objects.all().delete()
                response = self.deleting((status, {"kind": kind}))
                self.check(response, "error", "Couldn\u2019t delete Hello data, so it\u2019s still on the hub. Try "
                                              "again, or check the hub log.", "failed", True, deleted=[], kept=[])

    def test_unreachable_before_send(self):
        for exc in (httpx.ConnectError(LEAKY), httpx.ConnectTimeout(LEAKY), httpx.PoolTimeout(LEAKY)):
            with self.subTest(type(exc).__name__):
                AuditEntry.objects.all().delete()
                response = self.deleting(raises=exc)
                self.check(response, "error", "Couldn\u2019t delete Hello data, so it\u2019s still on the hub. The "
                                              "hub couldn\u2019t reach its app manager. Try again in a minute.",
                           "unreachable", True)

    def test_unsupported_old_supervisor(self):
        for status in (404, 405):
            with self.subTest(status=status):
                AuditEntry.objects.all().delete()
                response = self.deleting((status, {"detail": "Not Found"}))
                self.check(response, "error", "Couldn\u2019t delete Hello data. This hub can\u2019t do that yet.",
                           "unsupported", True)

    def test_a_success_status_that_doesnt_confirm_it_is_unknown(self):
        # "deleted" needs 200 and the app's own names, each once; anything else names nothing.
        bodies = {"no deleted": {}, "deleted null": {"deleted": None}, "deleted empty": {"deleted": []},
                  "deleted a string": {"deleted": "bdh-app-hello-data"},
                  "a foreign name": {"deleted": ["bdh-app-hello-data", "/etc/passwd"]},
                  "another app's volume": {"deleted": ["bdh-app-other-data"]},
                  "a name twice": {"deleted": ["bdh-app-hello-data", "bdh-app-hello-data"]},
                  "a name that isn't a string": {"deleted": [7]},
                  "a list body": ["bdh-app-hello-data"]}
        for status in (200, 202, 302):
            for name, body in bodies.items():
                with self.subTest(status=status, body=name):
                    AuditEntry.objects.all().delete()
                    self.sup.leftovers = [leftover("hello")]
                    self.assert_unknown(self.deleting((status, body)))
        for status in (202, 302):  # well formed, but not the status that confirms it
            with self.subTest(status=status, body="valid"):
                AuditEntry.objects.all().delete()
                self.assert_unknown(self.deleting((status, {"deleted": ["bdh-app-hello-data"]})))

    def test_a_partial_that_doesnt_add_up_is_unknown(self):
        good = {"kind": "partial", "deleted": ["bdh-app-hello-data-snap"],
                "kept": [{"name": "bdh-app-hello-data", "reason_code": "driver"}], "generation": OTHER}
        bad = {"no deleted": {"deleted": DROP}, "deleted empty": {"deleted": []},
               "a foreign deleted": {"deleted": ["/etc/passwd"]},
               "no kept": {"kept": DROP}, "kept empty": {"kept": []}, "kept a string": {"kept": "x"},
               "a bad reason code": {"kept": [{"name": "bdh-app-hello-data", "reason_code": LEAKY}]},
               "no reason code": {"kept": [{"name": "bdh-app-hello-data"}]},
               "a foreign kept": {"kept": [{"name": "/etc/passwd", "reason_code": "driver"}]},
               "deleted and kept overlap": {"kept": [{"name": "bdh-app-hello-data-snap", "reason_code": "driver"}]},
               "no generation": {"generation": DROP}, "a bad generation": {"generation": "abc"},
               # The generation must be 32 hex characters exactly, and a new one: a partial delete
               # changes it, so getting back the one we sent doesn't confirm anything.
               "the generation we sent": {"generation": GEN},
               "32 hex characters and a newline": {"generation": OTHER + "\n"},
               "upper-case hex": {"generation": OTHER.upper()}}
        for name, change in bad.items():
            with self.subTest(name):
                AuditEntry.objects.all().delete()
                body = {k: v for k, v in {**good, **change}.items() if v is not DROP}
                self.assert_unknown(self.deleting((500, body)))

    def test_the_outcome_is_shown_with_the_card(self):
        # Not at the top of the page: the page comes back to #leftover-data, which wraps both.
        self.sup.data_reply = (500, {"kind": "partial", "deleted": ["bdh-app-hello-data-snap"],
                                     "kept": [{"name": "bdh-app-hello-data", "reason_code": "driver"}],
                                     "generation": OTHER})
        self.post()
        body = self.client.get(APPS).content.decode()
        text = "Only some of Hello data was deleted."
        self.assertEqual(body.count(text), 1)
        start = body.index('<div id="leftover-data"')
        self.assertLess(body.index('<div id="ap-leftover-msg">'), body.index(text))
        self.assertLess(start, body.index(text))
        self.assertLess(body.index(text), body.index('<div id="ap-leftover"'))

    def test_other_messages_stay_at_the_top(self):
        # An uninstall (no leftover tag) says it above the tabs' content, not in the card's slot.
        AppInstall.objects.create(app_id="hello", runtime=AppInstall.CONTAINER)
        self.sup.apps["hello"] = {"version": "1.0.0", "network": "none", "slot": 1}
        with patch("appliances.remove.finish_pending"):
            self.client.post(reverse("hub_settings_app_uninstall", args=["hello"]), uninstall_form("hello"))
        body = self.client.get(APPS).content.decode()
        self.assertLess(body.index("Uninstalled."), body.index('<div id="leftover-data"'))
        self.assertIn('<div id="ap-leftover-msg"></div>', body)
        self.assertNotIn("{#", body)  # no template comment leaks onto the page

    def test_every_outcome_has_one_message(self):
        from .apps_views import LEFTOVER_MESSAGES

        self.assertEqual(set(LEFTOVER_MESSAGES), set(services.DATA_OUTCOMES))


class UninstallLinkTests(LeftoverTestCase):
    """After an uninstall that keeps the data: a link to Leftover data only when the card lists it."""

    LINK = 'Uninstalled. Its data is kept under <a class="ap-msg-link" href="/settings/apps/#leftover-data">' \
           "Leftover data</a>."

    def uninstall(self, purge=False, keeps=True, listed=True):
        AppInstall.objects.create(app_id="hello", runtime=AppInstall.CONTAINER)
        self.sup.apps["hello"] = {"version": "1.0.0", "network": "none", "slot": 1}
        if listed:
            self.sup.leftovers = [leftover("hello")]
        real = supervisor.delete_app

        def delete_app(app_id, purge_data=False):
            out = real(app_id, purge_data=purge_data)
            return {**out, "purged_data": purge_data and not keeps}

        with patch.object(supervisor, "delete_app", side_effect=delete_app), patch("appliances.remove.finish_pending"):
            data = uninstall_form("hello", **({"purge": "on"} if purge else {}))
            response = self.client.post(reverse("hub_settings_app_uninstall", args=["hello"]), data)
        self.assertFalse(AppInstall.objects.exists())
        return self.said(response)

    def test_listed_row_links(self):
        self.assertEqual(self.uninstall(), ("success", self.LINK))

    def test_kept_volume_not_listed_is_plain(self):
        self.sup.leftovers = [leftover("other")]  # the supervisor kept hello's volume but doesn't list it
        self.assertEqual(self.uninstall(listed=False), ("success", "Uninstalled."))

    def test_old_supervisor_is_plain(self):
        self.sup.leftovers = None
        self.assertEqual(self.uninstall(listed=False), ("success", "Uninstalled."))

    def test_unreachable_or_5xx_listing_is_plain(self):
        for failure in ("down", "500", "timeout"):
            with self.subTest(failure):
                AppInstall.objects.all().delete()
                self.sup.leftovers = [leftover("hello")]

                def handler(request, failure=failure):
                    if request.url.path == "/data":
                        if failure == "down":
                            raise httpx.ConnectError("no")
                        if failure == "timeout":
                            raise httpx.ReadTimeout("slow")
                        return httpx.Response(500, text="boom")
                    return self.sup(request)

                with patch.object(supervisor, "transport", httpx.MockTransport(handler)):
                    self.assertEqual(self.uninstall(), ("success", "Uninstalled."))

    def test_purge_is_plain(self):
        self.assertEqual(self.uninstall(purge=True, keeps=False), ("success", "Uninstalled."))

    def test_a_malformed_listing_is_plain_success(self):
        for name, body in malformed_listings().items():
            with self.subTest(name):
                AppInstall.objects.all().delete()

                def handler(request, body=body):
                    if request.url.path == "/data":
                        return httpx.Response(200, json={**body, "leftovers": [*body["leftovers"], leftover("hello")]}
                                              if isinstance(body, dict) and isinstance(body.get("leftovers"), list)
                                              else body)
                    return self.sup(request)

                with patch.object(supervisor, "transport", httpx.MockTransport(handler)):
                    self.assertEqual(self.uninstall(listed=False), ("success", "Uninstalled."))

    def test_a_look_that_raises_is_plain_success(self):
        with patch("broker.services.leftover_data", side_effect=RuntimeError("anything")):
            self.assertEqual(self.uninstall(), ("success", "Uninstalled."))

    def test_purge_that_kept_the_data_links_when_listed(self):
        level, text = self.uninstall(purge=True, keeps=True)
        self.assertEqual(level, "warning")
        self.assertEqual(text, "Hello was uninstalled, but its data couldn\u2019t be deleted, so it\u2019s still on "
                               'the hub. You can delete it under <a class="ap-msg-link" '
                               'href="/settings/apps/#leftover-data">Leftover data</a>.')

    def test_the_quick_look_has_a_short_timeout(self):
        seen = []
        real = supervisor.leftover_data

        def look(timeout=supervisor.TIMEOUT):
            seen.append(timeout)
            return real(timeout=timeout)

        with patch.object(supervisor, "leftover_data", side_effect=look):
            self.uninstall()
        self.assertEqual(seen, [supervisor.QUICK_TIMEOUT])
        self.assertLessEqual(supervisor.QUICK_TIMEOUT.read, 3.0)


class HomeUninstallLinkTests(LeftoverTestCase):
    """The home screen's uninstall (C16 toast): the same rule, as ``leftover_url`` in its reply."""

    endpoint = "/hub/api/home/uninstall/hello/"

    def setUp(self):
        super().setUp()
        AppInstall.objects.create(app_id="hello", runtime=AppInstall.CONTAINER)

    def reply(self, purged):
        with patch("hub_settings.apps_views.uninstall_app", side_effect=lambda app_id, purge: (
                AppInstall.objects.filter(app_id=app_id).delete(), {"purged_data": purged})[1]):
            response = self.client.post(self.endpoint)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()

    def test_listed_row_links(self):
        self.sup.leftovers = [leftover("hello")]
        self.assertEqual(self.reply(False), {"ok": True, "purged_data": False,
                                             "leftover_url": "/settings/apps/#leftover-data"})

    def test_kept_volume_not_listed_is_plain(self):
        self.sup.leftovers = [leftover("other")]
        self.assertEqual(self.reply(False), {"ok": True, "purged_data": False})

    def test_old_supervisor_is_plain(self):
        self.sup.leftovers = None
        self.assertEqual(self.reply(False), {"ok": True, "purged_data": False})

    def test_unreachable_or_5xx_listing_is_plain(self):
        self.sup.leftovers = [leftover("hello")]
        for failure in ("down", "500"):
            with self.subTest(failure):
                AppInstall.objects.get_or_create(app_id="hello", runtime=AppInstall.CONTAINER)

                def handler(request, failure=failure):
                    if failure == "down":
                        raise httpx.ConnectError("no")
                    return httpx.Response(500, text="boom")

                with patch.object(supervisor, "transport", httpx.MockTransport(handler)):
                    self.assertEqual(self.reply(False), {"ok": True, "purged_data": False})

    def test_a_malformed_listing_is_plain(self):
        for name, body in malformed_listings().items():
            with self.subTest(name):
                AppInstall.objects.get_or_create(app_id="hello", runtime=AppInstall.CONTAINER)

                def handler(request, body=body):
                    if isinstance(body, dict) and isinstance(body.get("leftovers"), list):
                        body = {**body, "leftovers": [*body["leftovers"], leftover("hello")]}
                    return httpx.Response(200, json=body)

                with patch.object(supervisor, "transport", httpx.MockTransport(handler)):
                    self.assertEqual(self.reply(False), {"ok": True, "purged_data": False})

    def test_purged_is_plain(self):
        self.sup.leftovers = [leftover("hello")]  # even if the listing were stale
        self.assertEqual(self.reply(True), {"ok": True, "purged_data": True})
        self.assertEqual(self.data_calls(), [])  # not even asked
