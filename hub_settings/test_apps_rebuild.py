"""Settings -> Apps and Manage for a new build of an app's running version
(#505, UI rule 22): the offer, the outcome notes, and the words used."""
import re
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse

from broker import jobs, services, supervisor
from broker.models import AppInstall, AuditEntry
from broker.tests.test_rebuilds import IMG_A, IMG_B, IMG_C, RebuildTestCase
from broker.tests.test_supervisor import catalog_data, version

from . import apps_views

BANNED = re.compile(r"\b(rebuild|rebuilt|image|digest)s?\b", re.I)


def visible_text(html):
    html = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    return re.sub(r"<[^>]+>", " ", html)


class AppsRebuildPageTests(RebuildTestCase):
    def setUp(self):
        super().setUp()
        jobs.inline = True
        self.addCleanup(setattr, jobs, "inline", False)
        jobs.clear()
        self.addCleanup(jobs.clear)
        staff = get_user_model().objects.create_user("staff", password="pw", is_staff=True)
        self.client.force_login(staff)
        patcher = patch("hub_settings.apps_views.ha_config.instances",
                        return_value=[{"id": "ha", "name": "Home Assistant", "site": "", "default": True}])
        patcher.start()
        self.addCleanup(patcher.stop)

    def apps(self):
        return self.client.get(reverse("hub_settings_apps"))

    def manage(self):
        return self.client.get(reverse("hub_settings_app_manage", args=["hello"]))

    def build(self, **extra):
        return self.client.post(reverse("hub_settings_app_update", args=["hello"]), {"kind": "new_build", **extra})

    def messages(self, response):
        return [str(m) for m in get_messages(response.wsgi_request)]

    def assert_plain_words(self, response):
        found = BANNED.findall(visible_text(response.content.decode()))
        self.assertEqual(found, [], "UI rule 22: say 'update' and 'build', never these")

    def offered(self, *versions):
        self.publish(*(versions or (version("1.0.0", image=IMG_B),)))
        record = self.make()
        self.sup.offer()
        return record

    def test_the_row_offers_update_and_counts_it(self):
        self.offered()
        page = self.apps()
        row = page.context["rows"][0]
        self.assertEqual((row["build"], row["update"], row["update_kind"], row["retry"]), ("1.0.0", "", "new_build", False))
        self.assertEqual(page.context["updates"], 1)
        self.assertContains(page, 'name="kind" value="new_build"')
        self.assertContains(page, 'aria-label="Update Hello to the latest build"')
        self.assert_plain_words(page)

    def test_nothing_is_offered_by_an_old_supervisor(self):
        self.offered()
        self.sup.flag = 0
        self.assertEqual(self.manage().context["app"]["build"], "")
        self.assertNotContains(self.manage(), 'value="new_build"')

    def test_update_installs_the_build_and_says_so_once(self):
        self.offered()
        response = self.build(next="apps")
        self.assertEqual(self.messages(response), ["Updating Hello."])
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        page = self.manage()
        self.assertContains(page, "Updated to the latest build of v1.0.0.")
        self.assert_plain_words(page)
        self.assertEqual(self.apps().context["rows"][0]["build"], "")  # nothing left to offer

    def test_a_failed_download_shows_retry_and_update_failed(self):
        self.offered()
        self.sup.outcome = "download"
        self.build()
        page = self.manage()
        self.assertContains(page, "Update failed: the download didn&#x27;t finish. Hello is still on its previous build.")
        self.assertContains(page, 'class="hst-note bad"')
        self.assertNotContains(page, "boom")  # the supervisor's raw error stays in the log
        self.assertContains(page, ">Retry</button>")
        self.assert_plain_words(page)
        row = self.apps()
        self.assertContains(row, '<span class="ap-upfail">Update failed</span>')
        self.assertContains(row, 'aria-label="Retry the update for Hello"')
        self.assertEqual(row.context["rows"][0]["status"], "")  # not "Install failed": the old build runs

    def test_a_failed_verify_has_its_own_words(self):
        self.offered()
        self.sup.outcome = "verify"
        self.build()
        self.assertContains(self.manage(), "Update failed: the new build couldn&#x27;t be verified.")

    def test_a_build_that_asks_for_more_is_not_offered_again(self):
        # UX rule 22: an offer the admin can't approve disappears: header, Details,
        # Apps row, Update all and MCP all read rebuild_offer.
        self.offered()
        self.sup.refuse = (409, "needs_approval")  # the supervisor's check of the new build
        self.build()
        page = self.manage()
        self.assertContains(page, apps_views.BUILD_ASKS_MORE.format(app="Hello").replace("'", "&#x27;"))
        self.assertEqual(page.context["app"]["build"], "")
        self.assertNotContains(page, 'value="new_build"')
        listing = self.apps()
        self.assertEqual((listing.context["rows"][0]["build"], listing.context["updates"]), ("", 0))
        self.assertNotContains(listing, 'value="new_build"')
        self.assertNotContains(listing, "Update all")
        self.assertEqual(services.pending_updates(views=services.views_by_id()), [])
        # A different build in the catalog is offered again.
        self.sup.refuse = None
        self.publish(version("1.0.0", image=IMG_C))
        self.sup.offer(image=IMG_C)
        self.assertEqual(self.manage().context["app"]["build"], "1.0.0")

    def test_a_supervisor_that_is_too_old_or_away_keeps_the_offer(self):
        # Both fix themselves (it updates itself, or comes back): a later tap can work.
        self.offered()
        for exc, text in ((supervisor.Unsupported("old"), apps_views.BUILD_TOO_OLD),
                          (supervisor.SupervisorUnavailable("down"), apps_views.BUILD_UNREACHABLE)):
            with self.subTest(text=text):
                jobs.clear()
                with patch.object(services, "update_build", side_effect=exc):
                    self.build()
                page = self.manage()
                self.assertContains(page, text.format(app="Hello").replace("'", "&#x27;"))
                self.assertEqual(page.context["app"]["build"], "1.0.0")
                self.assertContains(page, 'value="new_build"')
                self.assertEqual(self.apps().context["rows"][0]["build"], "1.0.0")

    def test_a_refused_switch_says_its_state_and_shows_the_stored_value(self):
        from broker import leases

        for stored, said in ((True, "on"), (False, "off")):
            with self.subTest(stored=stored):
                AppInstall.objects.all().delete()
                self.offered()
                AppInstall.objects.update(auto_update=stored)
                lease = leases.acquire("hello", "update")  # another worker's update
                try:
                    # The admin taps it to the other value.
                    response = self.client.post(reverse("hub_settings_app_auto_update", args=["hello"]),
                                                {} if stored else {"auto_update": "on"}, follow=True)
                finally:
                    lease.release()
                # ux: neutral with the info icon, like the other "Not updated" notes; never green.
                html = response.content.decode()
                self.assertIn('<div class="hst-note" role="status"><i class="fas fa-circle-info" '
                              f'aria-hidden="true"></i> Not changed: Hello is updating. '
                              f'Update automatically is still {said}.</div>', html)
                self.assertNotIn('hst-note ok', html)
                self.assertEqual(self.messages(response),
                                 [f"Not changed: Hello is updating. Update automatically is still {said}."])
                self.assertIs(AppInstall.objects.get().auto_update, stored)
                box = re.search(r'<input type="checkbox" name="auto_update"[^>]*>', self.manage().content.decode())
                self.assertEqual(" checked" in box.group(0), stored, box.group(0))
                self.assertIn('autocomplete="off"', box.group(0))  # no browser-restored tap

    def test_build_row_only_alongside_a_version_update(self):
        self.offered()
        page = self.manage()
        self.assertContains(page, 'id="ap-build"')
        self.assertNotContains(page, 'id="ap-build-row"')
        AppInstall.objects.all().delete()
        self.sup.apps.clear()
        self.offered(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        page = self.manage()
        self.assertContains(page, "Update to v1.1.0")
        self.assertContains(page, 'id="ap-build-row"')
        self.assertContains(page, "Latest build of v1.0.0")
        self.assertContains(page, "Stays on v1.0.0")
        self.assertNotContains(page, 'id="ap-build"')
        self.assert_plain_words(page)

    def pinned(self):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        self.make("1.1.0", live="1.0.0")
        self.sup.state["hello"]["pinned"] = True
        self.sup.offer()

    def test_pinned_after_a_rollback_compares_with_the_live_version(self):
        # UX 2: the header offers v1.1.0 against the live v1.0.0, and the build
        # of v1.0.0 sits in Details.
        self.pinned()
        page = self.manage()
        self.assertEqual(page.context["app"]["version"], "1.0.0")
        self.assertContains(page, "Update to v1.1.0")
        self.assertContains(page, 'id="ap-build-row"')
        self.assertContains(page, "Latest build of v1.0.0")
        self.assertNotContains(page, 'id="ap-build"')
        self.assert_plain_words(page)
        self.build()
        self.assertEqual(AppInstall.objects.get().version, "1.0.0")
        self.assertContains(self.manage(), "Updated to the latest build of v1.0.0.")

    def test_the_pinned_header_update_installs_the_newer_version(self):
        self.pinned()
        self.client.post(reverse("hub_settings_app_update", args=["hello"]))
        self.assertEqual(self.sup.puts()[-1]["version"], "1.1.0")
        self.assertFalse(self.sup.state["hello"]["pinned"])

    def test_a_pinned_app_gets_no_apps_list_button_and_no_update_all(self):
        self.pinned()
        page = self.apps()
        row = page.context["rows"][0]
        self.assertEqual((row["update"], row["build"]), ("", ""))
        self.assertEqual(page.context["updates"], 0)
        self.assertNotContains(page, "Update all")
        self.assertNotContains(page, 'name="next" value="apps"')
        response = self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertIn("Nothing to update", self.messages(response)[0])
        self.assertEqual(self.sup.rebuild_puts(), [])
        self.assertEqual(len(self.sup.puts()), 0)

    def test_update_all_leaves_out_running_updates_and_hides_at_zero(self):
        # UX 3 and 4: a row whose update runs shows its status only.
        self.offered()
        self.assertEqual(self.apps().context["updates"], 1)
        jobs.inline = False
        release = threading.Event()
        self.addCleanup(release.set)
        jobs.start("hello", "Updating", release.wait, 20, info={"version": "1.0.0", "kind": services.NEW_BUILD})
        page = self.apps()
        self.assertEqual(page.context["updates"], 0)
        self.assertNotContains(page, "Update all")
        self.assertNotContains(page, 'name="next" value="apps"')  # no row button
        self.assertContains(page, "Updating…")
        response = self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertIn("Nothing to update", self.messages(response)[0])
        self.assertEqual(self.sup.rebuild_puts(), [])

    def test_every_apps_row_update_button_is_a_touch_target(self):
        # UX 5: 48 px, the version update too (the class carries the size).
        self.offered(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        page = self.apps().content.decode()
        self.assertIn('class="hst-btn sm ap-upd" type="submit">Update to v1.1.0', page)
        self.assertIn(".hst-btn.sm.ap-upd", page)

    def test_update_failed_has_its_own_line_on_phones(self):
        self.offered()
        self.sup.outcome = "download"
        self.build()
        page = self.apps().content.decode()
        self.assertIn('<span class="ap-upsep"> ·&nbsp;</span><span class="ap-upfail">Update failed</span>', page)
        self.assertIn(".ap-item .ap-upfail { display: block; }", page)

    def test_too_old_supervisor_says_so_once_instead_of_updating(self):
        self.offered()
        self.sup.flag = 0
        response = self.build(next="apps")
        self.assertEqual(self.messages(response), [apps_views.BUILD_TOO_OLD.format(app="Hello")])
        self.assertEqual([b for b in self.sup.puts() if b.get("mode") == "rebuild"], [])
        self.assertIsNone(jobs.get("hello"))

    def test_unreachable_supervisor_is_not_too_old(self):
        self.offered()
        self.sup.healthz_down = True
        response = self.build(next="apps")
        self.assertEqual(self.messages(response), [apps_views.BUILD_UNREACHABLE.format(app="Hello")])

    def unconfirmed(self):
        return apps_views.BUILD_UNCONFIRMED.format(app="Hello").replace("'", "&#x27;")

    def test_a_lost_reply_never_says_not_updated(self):
        # UX 1: amber, and it stays (reload to check) until the real result.
        self.offered()
        self.sup.drop_reply = True
        self.sup.down_after_put = True
        self.build()
        for _ in range(2):
            page = self.manage()
            self.assertContains(page, self.unconfirmed())
            self.assertContains(page, 'class="hst-note warn"')
            self.assertNotContains(page, "Not updated")
            self.assert_plain_words(page)

    def test_the_real_result_replaces_the_amber_note(self):
        self.offered()
        self.sup.drop_reply = self.sup.down_after_put = True
        self.build()
        self.assertContains(self.manage(), self.unconfirmed())
        self.sup.down_after_put = False  # it answers again, and runs the build
        page = self.manage()
        self.assertNotContains(page, self.unconfirmed())
        self.assertContains(page, "Updated to the latest build of v1.0.0.")

    def test_a_failed_result_replaces_the_amber_note(self):
        self.offered()
        self.sup.outcome = "download"
        self.sup.drop_reply = self.sup.down_after_put = True
        self.build()
        self.sup.down_after_put = False
        page = self.manage()
        self.assertNotContains(page, self.unconfirmed())
        self.assertContains(page, "Update failed: the download didn&#x27;t finish.")

    def test_a_newer_build_since_the_page_was_drawn_says_reload_and_the_reload_offers_it(self):
        # Ruling item 3 (ux's words): not retried; the reloaded page offers it.
        self.offered()

        def published():
            self.served = catalog_data(version("1.0.0", image=IMG_C))
            self.sup.offer(image=IMG_C)

        self.sup.during_put = published
        self.build()
        page = self.manage()
        self.assertContains(page, "Not updated: a newer build of Hello just came out. Hello is unchanged. "
                                  "Update again to get it.")
        self.assert_plain_words(page)
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        self.sup.during_put = None
        reloaded = self.manage()
        self.assertEqual(reloaded.context["app"]["build"], "1.0.0")
        self.assertContains(reloaded, 'value="new_build"')
        self.assertEqual(len(self.sup.rebuild_puts()), 1)  # nothing was retried by itself
        self.build()
        self.assertEqual(self.sup.state["hello"]["image"], IMG_C)
        self.assertContains(self.manage(), "Updated to the latest build of v1.0.0.")

    def test_a_retry_after_a_failure_is_not_settled_by_the_old_failure(self):
        # Ruling item 8: the earlier failure of the same build is still in the
        # view when the retry's answer is lost; only a new failure settles it.
        self.offered()
        self.sup.outcome = "download"
        self.build()
        self.assertContains(self.manage(), "Update failed: the download didn&#x27;t finish.")
        self.sup.outcome = "ok"
        self.sup.lost_put = lambda: None  # the retry's answer never comes
        self.build()
        for _ in range(2):
            page = self.manage()
            self.assertContains(page, self.unconfirmed())
            self.assertNotContains(page, "Update failed:")  # the note (the CSS mentions the words)
            self.assertContains(page, '<div class="hst-note warn" role="status" id="ap-note">')
        job = jobs.get("hello")
        self.assertEqual(job["info"]["failed_before"]["image"], IMG_B)
        self.assertEqual(job["info"]["outcome"], "unknown")
        # A page that read this job never writes into the one that replaced it.
        jobs.clear("hello")
        jobs.start("hello", "Updating", lambda: None, info={"kind": services.NEW_BUILD, "outcome": "unknown"})
        self.assertFalse(jobs.set_info("hello", expect_id=job["id"], outcome="failed"))
        self.assertEqual(jobs.get("hello")["info"]["outcome"], "unknown")

    def between_enqueue_and_worker(self, change):
        """Run ``change`` after the POST queued the job, before the worker's preflight."""
        real = services.update_build

        def worker(*args, **kwargs):
            change()
            return real(*args, **kwargs)

        return patch.object(services, "update_build", side_effect=worker)

    def test_the_amber_note_follows_the_build_the_worker_sent(self):
        # Reviewer delta item 4: the catalog names C by the time the worker
        # runs; the worker sends C and its reply is lost. C running settles it.
        from broker import catalog

        self.offered()

        def published():
            self.served = catalog_data(version("1.0.0", image=IMG_C))
            catalog.refresh(force=True)
            self.sup.offer(image=IMG_C)

        self.sup.drop_reply = self.sup.down_after_put = True
        with self.between_enqueue_and_worker(published):
            self.build()
        self.assertEqual(self.sup.rebuild_puts()[-1].get("expect_image"), IMG_C)
        self.assertEqual(jobs.get("hello")["info"]["image"], IMG_C)
        self.assertContains(self.manage(), self.unconfirmed())
        self.sup.down_after_put = False
        page = self.manage()
        self.assertEqual(self.sup.state["hello"]["image"], IMG_C)
        self.assertNotContains(page, self.unconfirmed())
        self.assertContains(page, "Updated to the latest build of v1.0.0.")

    def test_a_failure_recorded_before_the_worker_ran_does_not_settle_its_attempt(self):
        # The nightly pass failed B after the POST queued the job; the worker's
        # own attempt then times out unapplied: still unconfirmed, not "failed".
        self.offered()

        def nightly_failed():
            self.sup.state["hello"]["rebuild_failed"] = {"image": IMG_B, "kind": "download",
                                                         "error": "nightly", "at": 1}

        self.sup.lost_put = lambda: None
        with self.between_enqueue_and_worker(nightly_failed):
            self.build()
        self.assertEqual(jobs.get("hello")["info"]["failed_before"]["error"], "nightly")
        for _ in range(2):
            page = self.manage()
            self.assertContains(page, self.unconfirmed())
            self.assertNotContains(page, '<div class="hst-note bad"')

    def two_apps(self):
        from broker import catalog
        from broker.tests.base import make_install, manifest

        data = catalog_data(version("1.0.0", image=IMG_B))
        data["apps"]["other"] = catalog_data(version("1.0.0", image=IMG_C), app_id="other")["apps"]["other"]
        self.served = data
        catalog.refresh(force=True)
        self.make()
        self.sup.offer()
        other = make_install("other", runtime=AppInstall.CONTAINER, version="1.0.0", approved_network="none",
                             manifest=manifest(id="other", version="1.0.0"), requested=["alerts"], grants=["alerts"])
        self.sup.seed("other", slot=other.slot)
        self.sup.offer("other", image=IMG_C)

    def test_update_all_updates_only_the_apps_it_was_shown(self):
        # Ruling item 9: "other" is busy when the admin taps Update all, so it
        # isn't in the list; the worker (started for real) leaves it alone
        # even though it is free by the time the worker runs.
        self.two_apps()
        busy = {"other"}
        with patch.object(apps_views.jobs, "running", side_effect=lambda app_id: app_id in busy):
            response = self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertEqual(self.messages(response), ["Updating 1 app in the background."])
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertEqual(self.sup.state["other"]["image"], IMG_A)
        self.assertEqual([b["version"] for b in self.sup.rebuild_puts()], ["1.0.0"])
        self.assertEqual(jobs.get("*")["state"], jobs.DONE)

    def test_update_all_needs_the_app_managers_list(self):
        # Ruling item 7: no list, no bulk update (the POST and the worker alike).
        self.two_apps()
        with patch.object(supervisor, "list_apps", side_effect=supervisor.SupervisorUnavailable("down")):
            response = self.client.post(reverse("hub_settings_apps_update_all"))
            self.assertEqual(self.messages(response)[-1:], [apps_views.BULK_UNREACHABLE])
            apps_views._update_all("staff", ["hello", "other"])
        self.assertEqual(self.sup.puts(), [])
        supervisor.forget_capabilities()
        self.sup.healthz_down = True
        response = self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertEqual(self.messages(response)[-1:], [apps_views.BULK_UNREACHABLE])
        self.assertEqual(self.sup.puts(), [])

    def test_the_admin_is_named_in_the_audit(self):
        self.offered()
        self.build()
        self.assertTrue(all(d.endswith(" by staff") for op, ok, d in self.ops() if op == "apps.update_build"))
        AuditEntry.objects.all().delete()
        AppInstall.objects.all().delete()
        self.sup.apps.clear()
        self.offered(version("1.0.0", image=IMG_C))
        self.sup.offer(image=IMG_C)
        self.client.post(reverse("hub_settings_apps_update_all"))
        details = [d for op, ok, d in self.ops() if op == "apps.update_build"]
        self.assertTrue(details and all(d.endswith(" by staff") for d in details), details)

    def test_update_all_applies_builds_whatever_auto_update_says(self):
        self.offered()
        AppInstall.objects.update(auto_update=False)
        self.client.post(reverse("hub_settings_apps_update_all"))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)

    def test_auto_update_toggle_tells_the_supervisor_without_touching_the_version(self):
        record = self.offered()
        self.client.post(reverse("hub_settings_app_auto_update", args=["hello"]))
        last = self.sup.puts()[-1]
        self.assertEqual((last["mode"], last["auto_update"], last["version"]), ("settings", False, "1.0.0"))
        after = AppInstall.objects.get()
        self.assertEqual((after.auto_update, after.install_attempt), (False, record.install_attempt))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.auto_update").exists())
