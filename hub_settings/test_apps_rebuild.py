"""Settings -> Apps and Manage for a new build of an app's running version
(#505, UI rule 22): the offer, the outcome notes, and the words used."""
import re
import threading
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.messages import get_messages
from django.urls import reverse

from broker import jobs, services
from broker.models import AppInstall, AuditEntry
from broker.tests.test_rebuilds import IMG_B, IMG_C, RebuildTestCase
from broker.tests.test_supervisor import version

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
        self.assertIn('<span class="ap-upsep"> · </span><span class="ap-upfail">Update failed</span>', page)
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
