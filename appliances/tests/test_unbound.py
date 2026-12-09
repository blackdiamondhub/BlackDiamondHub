"""Appliances with no connector, on every admin page (UX spec A-G), and the refusals that keep a stale
page from changing anything."""
import re
from html import unescape
from unittest import mock

from bdh_sdk import appliances as ap
from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import TestCase
from django.urls import reverse

from appliances import bindings
from appliances.models import Appliance, Binding, Mapping
from broker import services
from broker.models import AppInstall
from broker.tests.base import admit
from hub_settings.test_apps import uninstall_form

from .base import SPEC, appliance, approved_mapping, connector_install, mapping_stamp, supervisor_runs_admitted

IMAGE = "ghcr.io/blackdiamondhub/econet@sha256:" + "a" * 64
IMAGE_B = "ghcr.io/blackdiamondhub/econet@sha256:" + "b" * 64

# Words the UI never uses (UX spec, "Words in the UI"; hub/tests/test_role_names.py for the roles).
BANNED = re.compile(r"\b(bind|binds|binding|bindings|bound|unbound|rebind|rebound|owners?|staff)\b", re.I)


def visible_text(html):
    html = re.sub(r"(?is)<(script|style|template)\b.*?</\1>", " ", html)
    html = re.sub(r"(?s)<!--.*?-->", " ", html)
    text = re.sub(r"(?s)<[^>]+>", " ", html)
    return unescape(re.sub(r"\s+", " ", text))


class _Admin:
    databases = {"default", "history"}  # connect and a mapping save take the history fence strictly

    def setup(self):
        from hub_settings import vault

        from .test_views import KEY, REGISTRY

        vault.set_provider(vault.StaticKeyProvider(("k1", KEY)))
        self.addCleanup(vault.set_provider, None)
        for target, value in (
                              ("bdh_sdk.ha.get_registry", REGISTRY),
                              ("hub_settings.ha.instances", [{"id": "ha", "name": "Home Assistant"}]),
                              ("hub_settings.ha.default_id", "ha"),
                              ("appliances.worker.nudge", None)):
            patcher = mock.patch(target, return_value=value)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.admin = get_user_model().objects.create_user("admin", password="pw", is_staff=True,
                                                          is_superuser=True)
        self.client.force_login(self.admin)
        self.install = admit(connector_install(), IMAGE, runtime=AppInstall.CONTAINER, manifest_image=IMAGE)
        # The supervisor runs the admitted build and answers the spec through dispatch (who answered
        # is recorded: a container answer with no record is never committed).
        self.asked = supervisor_runs_admitted(self)
        self.heater = appliance(self.install)
        self.mapping = approved_mapping(self.heater)


class NoConnectorPagesTests(_Admin, TestCase):
    def setUp(self):
        self.setup()
        bindings.unbind_all(self.install, Binding.UNINSTALL)

    def test_appliances_page_says_no_connector_once(self):
        page = self.client.get(reverse("appliances"))
        self.assertContains(page, "No connector")
        self.assertContains(page, "Water heater has no connector.")
        self.assertContains(page, "Connect or remove them")

    def test_connectors_page_lists_it(self):
        page = self.client.get(reverse("appliances_connectors"))
        self.assertContains(page, "No connector")
        self.assertContains(page, "Water heater")

    def test_mapping_page_is_read_only(self):
        page = self.client.get(reverse("appliances_mapping", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Connect it first")

    def test_saving_a_mapping_with_no_connector_changes_nothing(self):
        before = Mapping.objects.get().version
        self.client.post(reverse("appliances_mapping", args=["heater"]),
                         {"stamp": mapping_stamp("heater"), "esphome_host": "10.0.0.9"})
        mapping = Mapping.objects.get()
        self.assertEqual((mapping.version, mapping.esphome_host), (before, "192.0.2.28"))

    def test_details_page_shows_the_connector_history(self):
        page = self.client.get(reverse("appliances_details", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "No connector")

    def test_connect_with_no_candidate_goes_back_to_connectors(self):
        AppInstall.objects.filter(pk=self.install.pk).delete()
        response = self.client.get(reverse("appliances_connect", args=["heater"]))
        self.assertRedirects(response, reverse("appliances_connectors"), fetch_redirect_response=False)

    def test_control_routes_with_no_connector_change_nothing(self):
        import json

        from appliances.control import policy
        from appliances.models import Command, ControlApproval

        def post(name, body):
            return self.client.post(reverse(name, args=["heater"]), data=json.dumps(body),
                                    content_type="application/json")

        self.assertEqual(self.client.get(reverse("appliances_controls", args=["heater"])).json(), {"controls": None})
        sent = post("appliances_controls_send", {"control": "mode", "value": "eco"}).json()
        self.assertEqual((sent["command"]["state"], sent["controls"]), ("refused", None))
        self.assertFalse(Command.objects.exclude(state="refused").exists())
        kept = post("appliances_controls_keep", {"control": "mode", "override": 1, "reported": "eco"}).json()
        self.assertEqual(kept, {"kept": False, "controls": None})
        self.assertEqual(self.client.get(reverse("appliances_changes", args=["heater"])).status_code, 200)
        self.client.post(reverse("appliances_control_allow", args=["heater"]), {"pk": self.heater.pk})
        self.assertIsNone(policy.live_approval(self.heater.pk))
        self.client.post(reverse("appliances_control_off", args=["heater"]), {"pk": self.heater.pk})
        self.assertFalse(ControlApproval.objects.filter(revoked_at__isnull=True).exists())

    def test_no_page_uses_the_words_the_ui_avoids(self):
        """Messages built in views.py are covered too (UX suggestion 10)."""
        AppInstall.objects.filter(pk=self.install.pk).delete()
        admit(connector_install("rheem"), IMAGE, runtime=AppInstall.CONTAINER, manifest_image=IMAGE)
        urls = [reverse("appliances"), reverse("appliances_connectors"),
                reverse("appliances_mapping", args=["heater"]), reverse("appliances_details", args=["heater"]),
                reverse("appliances_connect", args=["heater"]),
                reverse("hub_settings_app_manage", args=["rheem"])]
        for url in urls:
            with self.subTest(url):
                page = self.client.get(url, follow=True)
                self.assertEqual(page.status_code, 200)
                found = BANNED.findall(visible_text(page.content.decode()))
                self.assertEqual(found, [], url)


# Every appliances page and what a page with no connector does there. A new route fails here until it is
# listed, so the sweep above and the refusals below are extended with it.
ROUTES = {
    "appliances": "list", "appliances_ack": "post, incident", "appliances_howto": "incident",
    "appliances_howto_page": "incident", "appliances_connectors": "list", "appliances_new": "post, install",
    "appliances_mapping": "read-only with no connector", "appliances_details": "history",
    "appliances_delete": "hold to confirm", "appliances_delete_retry": "post",
    "appliances_connect": "review, then post with token",
    "appliances_controls": "no controls section", "appliances_controls_send": "refused, nothing sent",
    "appliances_controls_keep": "no-op", "appliances_changes": "read-only list",
    "appliances_control_allow": "not approvable", "appliances_control_off": "harmless revoke",
    "appliances_connector_guests": "post, install",
    # M5 proposals: POSTs that redirect to Connectors (swept above); a gone install is refused
    # (test_m5_registry RegisterTests / ProposalViewTests).
    "appliances_found_connect": "post; refused when the install is gone",
    "appliances_found_ignore": "post, hides the proposal", "appliances_ignored_forget": "post",
    "appliances_approve": "post; only a row an older image added",
    # §13.5: per connector install, not per appliance; staff only (test_h2_settle NoteTests).
    "appliances_settle_note_dismiss": "post, clears a connector's settle note",
}


class RouteTableTests(TestCase):
    def test_every_route_is_known(self):
        from appliances import urls

        names = {p.name for p in urls.urlpatterns if getattr(p, "name", None)}
        self.assertEqual(names - set(ROUTES), set(), "add the new route to ROUTES and to the sweep")
        self.assertEqual(set(ROUTES) - names, set(), "stale ROUTES entry")


class StaleRefusalTests(_Admin, TestCase):
    """A page opened before a change can't apply what it showed."""

    def setUp(self):
        self.setup()

    def test_a_stale_mapping_approval_is_refused_and_keeps_the_input(self):
        stamp = mapping_stamp("heater")
        Mapping.objects.update(version=2)  # approved again in another tab
        page = self.client.post(reverse("appliances_mapping", args=["heater"]),
                                {"stamp": stamp, "esphome_host": "10.0.0.9", "ha_device": "dev1"})
        self.assertEqual(page.status_code, 409)
        self.assertContains(page, "Not saved: the connector changed since you opened this page.", status_code=409)
        self.assertContains(page, 'value="10.0.0.9"', status_code=409)
        self.assertEqual(Mapping.objects.get().version, 2)

    def test_a_mapping_page_opened_before_a_reconnect_is_refused(self):
        stamp = mapping_stamp("heater")
        bindings.end(self.heater, Binding.UNINSTALL)
        b = bindings._new_binding(Appliance.objects.get(), self.install, Binding.ADMIN, None,
                                  bindings.timezone.now())
        self.assertIsNotNone(b)
        page = self.client.post(reverse("appliances_mapping", args=["heater"]), {"stamp": stamp})
        self.assertEqual(page.status_code, 409)

    def test_a_connector_change_between_the_spec_fetch_and_the_save_is_refused(self):
        """The save validates the connection the spec came from (the pin), under the locks."""
        import uuid

        real = bindings.pinned_mapping_spec
        for change in ("rebuild", "reconnect", "image"):  # "image" last: it leaves the image not admitted
            with self.subTest(change):
                stamp = mapping_stamp("heater")
                version = Mapping.objects.get().version

                def racing(appliance, fetch=None, served=None, change=change):
                    out = real(appliance, fetch, served=served)
                    if change == "rebuild":  # a same-attempt race: the install was redone meanwhile
                        AppInstall.objects.filter(pk=self.install.pk).update(install_attempt=uuid.uuid4())
                    elif change == "image":
                        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image="ghcr.io/x@sha256:" + "e" * 64)
                    else:
                        bindings.end(Appliance.objects.get(), Binding.UNINSTALL)
                        bindings._new_binding(Appliance.objects.get(), self.install, Binding.ADMIN, None,
                                              bindings.timezone.now())
                    return out

                with mock.patch.object(bindings, "pinned_mapping_spec", racing):
                    page = self.client.post(reverse("appliances_mapping", args=["heater"]),
                                            {"stamp": stamp, "esphome_host": "10.0.0.9", "ha_device": "dev1"})
                self.assertEqual(page.status_code, 409)
                self.assertEqual(Mapping.objects.get().version, version)
                self.assertEqual(Mapping.objects.get().esphome_host, "192.0.2.28")

    def test_a_mapping_post_without_its_stamp_is_refused(self):
        page = self.client.post(reverse("appliances_mapping", args=["heater"]), {"esphome_host": "10.0.0.9"})
        self.assertEqual(page.status_code, 409)
        self.assertEqual(Mapping.objects.get().esphome_host, "192.0.2.28")

    def test_an_uninstall_without_the_appliances_token_is_refused(self):
        form = uninstall_form("econet")
        form.pop("appliances_token")
        response = self.client.post(reverse("hub_settings_app_uninstall", args=["econet"]), form)
        self.assertIn(response.status_code, (302, 409))
        self.assertTrue(AppInstall.objects.filter(app_id="econet").exists())
        self.assertIsNotNone(bindings.active(self.heater))

    def test_an_uninstall_token_from_a_previous_install_is_refused(self):
        token = uninstall_form("econet")["appliances_token"]
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        bindings.release(self.install)
        AppInstall.objects.filter(pk=self.install.pk).delete()
        admit(connector_install(), IMAGE, runtime=AppInstall.CONTAINER, manifest_image=IMAGE)  # reinstalled
        form = dict(uninstall_form("econet"), appliances_token=token)
        self.client.post(reverse("hub_settings_app_uninstall", args=["econet"]), form)
        self.assertTrue(AppInstall.objects.filter(app_id="econet").exists())

    def test_a_signed_out_wall_screen_session_changes_nothing(self):
        """The wall screen's admin sign-in ended (the stay ended, or it was revoked) between showing the
        page and the tap: the session is gone, so the POST goes to sign-in and nothing changes."""
        form = uninstall_form("econet", appliances="remove")
        stamp = mapping_stamp("heater")
        Session.objects.all().delete()
        for url, data in ((reverse("hub_settings_app_uninstall", args=["econet"]), form),
                          (reverse("appliances_mapping", args=["heater"]), {"stamp": stamp, "esphome_host": "x"}),
                          (reverse("appliances_delete", args=["heater"]), {}),
                          (reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": "t"})):
            with self.subTest(url):
                response = self.client.post(url, data)
                self.assertEqual(response.status_code, 302)
                self.assertIn("login", response.url)
        self.assertTrue(AppInstall.objects.exists())
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertEqual(Mapping.objects.get().esphome_host, "192.0.2.28")


class ConnectFlowTests(_Admin, TestCase):
    """Settings → Connectors → Connect: the comparison, then one tap."""

    def setUp(self):
        self.setup()
        bindings.unbind_all(self.install, Binding.UNINSTALL)

    def test_review_then_connect(self):
        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        self.assertEqual(page.status_code, 200)
        token = page.context["token"]
        response = self.client.post(reverse("appliances_connect", args=["heater"]),
                                    {"to": "econet", "token": token})
        self.assertEqual(response.status_code, 302)
        b = bindings.active(self.heater)
        self.assertEqual((b.install_id, b.approval, b.approved_by), (self.install.pk, Binding.ADMIN, self.admin))

    def test_a_stale_review_is_refused(self):
        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        token = page.context["token"]
        Mapping.objects.update(version=5)
        response = self.client.post(reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": token})
        self.assertEqual(response.status_code, 409)
        self.assertContains(response, "Not connected: something changed since you opened this page.", status_code=409)
        self.assertIsNone(bindings.active(self.heater))

    def test_refusals_where_nothing_changed_use_the_neutral_note(self):
        """UX spec I: "is updating" and "isn't installed any more" are ⓘ notes; only "didn't answer"
        (which offers Try again) is red."""
        from appliances import connector
        from broker import leases

        info = '<div class="hst-note info" role="status"><i class="fas fa-circle-info" aria-hidden="true"></i> '
        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        token = page.context["token"]
        lease = leases.acquire("econet", "update")
        try:
            r = self.client.post(reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": token})
        finally:
            lease.release()
        self.assertContains(r, info + "EcoNet is updating. Nothing has changed.", status_code=409)
        self.assertNotContains(r, "hst-note bad", status_code=409)
        r = self.client.get(reverse("appliances_connect", args=["heater"]) + "?to=gone_app")
        self.assertContains(r, info + "That connector isn&#x27;t installed any more.", status_code=409)
        self.assertNotContains(r, "hst-note bad", status_code=409)
        with mock.patch("appliances.connector.mapping", side_effect=connector.ConnectorError("down")):
            r = self.client.get(reverse("appliances_connect", args=["heater"]) + "?to=econet")
        self.assertContains(r, '<div class="hst-note bad" role="alert">', status_code=502)
        self.assertContains(r, "Try again", status_code=502)

    def test_a_connect_that_cant_take_the_history_fence_changes_nothing(self):
        from appliance_history.store import FenceUnavailable

        page = self.client.get(reverse("appliances_connect", args=["heater"]))
        token = page.context["token"]
        with mock.patch.object(bindings, "history_fence", side_effect=FenceUnavailable("busy")):
            r = self.client.post(reverse("appliances_connect", args=["heater"]), {"to": "econet", "token": token})
        self.assertContains(r, '<div class="hst-note info" role="status"><i class="fas fa-circle-info" '
                               'aria-hidden="true"></i> Couldn&#x27;t connect right now. Nothing has changed. '
                               'Try again in a moment.', status_code=503)
        self.assertIsNone(bindings.active(self.heater))

class ApprovalStampTests(_Admin, TestCase):
    """The mapping form is bound to the connector's image and spec it was opened against."""

    def setUp(self):
        self.setup()

    def save(self, stamp, **extra):
        data = {"ha_instance": "ha", "ha_device": "dev1", "esphome_host": "192.0.2.28", "esphome_port": "6053",
                "stamp": stamp}
        data.update(extra)
        return self.client.post(reverse("appliances_mapping", args=["heater"]), data)

    def test_a_rebuild_in_the_same_install_attempt_makes_the_page_stale(self):
        stamp = mapping_stamp("heater")
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=IMAGE_B, admitted_image=IMAGE_B)
        self.assertEqual(self.save(stamp).status_code, 409)
        self.assertEqual(Mapping.objects.get().version, 1)

    def test_a_changed_spec_makes_the_page_stale(self):
        stamp = mapping_stamp("heater")
        changed = dict(SPEC, freshness={"upper_temp": 60})
        with mock.patch("appliances.connector.mapping", return_value=ap.MappingSpec.from_dict(changed)):
            self.assertEqual(self.save(stamp).status_code, 409)
        self.assertEqual(Mapping.objects.get().version, 1)

    def test_an_image_not_admitted_cannot_be_saved_against(self):
        stamp = mapping_stamp("heater")
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=IMAGE_B)  # not admitted yet
        self.assertEqual(self.save(stamp).status_code, 409)

    def test_a_save_that_cant_take_the_history_fence_is_refused_with_a_neutral_note(self):
        from appliance_history.store import FenceUnavailable
        from appliances import views

        stamp = mapping_stamp("heater")
        with mock.patch.object(bindings, "history_fence", side_effect=FenceUnavailable("busy")):
            r = self.save(stamp)
        self.assertEqual(r.status_code, 503)
        self.assertContains(r, '<div class="hst-note info" role="status"><i class="fas fa-circle-info" '
                               'aria-hidden="true"></i> ' + views.SAVE_BUSY.replace("'", "&#x27;"), status_code=503)
        self.assertEqual(views.SAVE_BUSY, "Couldn't save right now. Try again in a moment.")
        self.assertEqual(Mapping.objects.get().version, 1)
    def test_a_save_records_the_spec_and_sources_on_the_connector(self):
        Binding.objects.update(spec_digest="old", sources={})
        r = self.save(mapping_stamp("heater"))
        self.assertEqual(r.status_code, 302)
        b = bindings.active(self.heater)
        self.assertEqual(b.spec_digest, bindings.spec_digest(SPEC))
        self.assertEqual(b.sources, bindings.sources_of(Mapping.objects.get()))
        self.assertEqual(Mapping.objects.get().version, 2)

    def test_the_review_page_fetches_its_spec_from_the_admitted_image_only(self):
        AppInstall.objects.filter(pk=self.install.pk).update(manifest_image=IMAGE_B)
        bindings.end(self.heater, Binding.UNINSTALL)
        with mock.patch("appliances.connector.mapping") as asked:
            page = self.client.get(reverse("appliances_connect", args=["heater"]))
        asked.assert_not_called()  # an image the hub hasn't admitted is never asked, nor offered
        self.assertFalse(page.context.get("token") if page.context else "")


class ReconnectReviewTests(_Admin, TestCase):
    """An automatic reconnect compares the new connector's spec with the approved mapping."""

    def setUp(self):
        self.setup()
        Binding.objects.update(publisher="blackdiamondhub")
        bindings.unbind_all(self.install, Binding.UNINSTALL)
        bindings.release(self.install)
        AppInstall.objects.filter(pk=self.install.pk).delete()
        self.install = admit(connector_install(), IMAGE, runtime=AppInstall.CONTAINER, manifest_image=IMAGE,
                             publisher="blackdiamondhub")  # reinstalled

    def test_the_same_spec_keeps_the_approval(self):
        self.assertEqual([a.key for a in bindings.reconnect_after_install(self.install, fetch=lambda _i: SPEC)],
                         ["heater"])
        self.assertIsNotNone(Mapping.objects.get().approved_at)

    def test_a_changed_spec_connects_it_but_the_mapping_waits_for_review(self):
        changed = dict(SPEC, roles=dict(SPEC["roles"], upper_temp=dict(SPEC["roles"]["upper_temp"], match="x")))
        self.assertEqual([a.key for a in bindings.reconnect_after_install(self.install, fetch=lambda _i: changed)],
                         ["heater"])
        self.assertIsNotNone(bindings.active(self.heater))
        self.assertIsNone(Mapping.objects.get().approved_at)
        from broker.models import AuditEntry

        self.assertTrue(AuditEntry.objects.filter(detail__contains="mapping needs review").exists())

    def test_a_connector_that_doesnt_answer_is_tried_again_later(self):
        from appliances import connector

        def down(_i):
            raise connector.ConnectorError("down")

        self.assertEqual(bindings.reconnect_after_install(self.install, fetch=down), [])
        self.assertIsNone(bindings.active(self.heater))

    def test_no_stale_or_offline_alert_right_after_a_reconnect(self):
        """The mapping was last alive long ago (no connector for days): the reconnect gives it the
        usual grace before anything is stale or offline."""
        from datetime import timedelta

        from django.utils import timezone

        from appliances import rules
        from appliances.models import Incident

        long_ago = timezone.now() - timedelta(days=3)
        Mapping.objects.update(alive_at=long_ago.timestamp(), approved_at=long_ago,
                               role_seen={"upper_temp": {"at": long_ago.timestamp(), "ok": True}})
        bindings.reconnect_after_install(self.install, fetch=lambda _i: SPEC)
        rules.evaluate(Appliance.objects.get())
        rules.tick()
        self.assertFalse(Incident.objects.exists())


class InjectedNoteTests(_Admin, TestCase):
    """Notes are built on the server; nothing from the URL is shown."""

    def setUp(self):
        self.setup()

    def test_text_in_the_url_never_renders(self):
        evil = "<b>PWNED</b> call 555"
        for q in ({"removed": evil}, {"retry_failed": evil, "why": evil}, {"remove_partial": evil},
                  {"connected": evil, "to": evil}, {"partial": "1", "key": evil}, {"retry": evil, "key": "heater"},
                  {"done": evil}, {"created": evil}):
            with self.subTest(q):
                page = self.client.get(reverse("appliances_connectors"), q)
                self.assertEqual(page.status_code, 200)
                self.assertNotIn("PWNED", page.content.decode())
                self.assertNotIn("555", visible_text(page.content.decode()))

    def test_a_reason_key_shows_only_while_that_appliance_is_being_removed(self):
        url = reverse("appliances_connectors")
        pk = str(Appliance.objects.get(key="heater").pk)
        self.assertNotContains(self.client.get(url, {"retry": "history", "key": "heater", "id": pk}),
                               "the history database didn")
        Appliance.objects.update(remove_requested_at=bindings.timezone.now())
        self.assertContains(self.client.get(url, {"retry": "history", "key": "heater", "id": pk}),
                            "the history database didn")
        # The key alone, or the key with another appliance's id (a reused key), shows nothing.
        for q in ({"retry": "history", "key": "heater"}, {"retry": "history", "key": "heater", "id": pk + "0"}):
            self.assertNotContains(self.client.get(url, q), "the history database didn")


class ManageSnapshotTests(_Admin, TestCase):
    """Settings → Apps → Manage lists the appliances and its token from one snapshot."""

    def setUp(self):
        self.setup()

    def test_the_list_and_token_agree(self):
        page = self.client.get(reverse("hub_settings_app_manage", args=["econet"]))
        rows, token = bindings.uninstall_snapshot(self.install)
        self.assertContains(page, f'name="appliances_token" value="{token}"')
        self.assertContains(page, "Water heater")
        self.assertEqual([n for _pk, _k, n in rows], ["Water heater"])

    def test_the_publisher_note_uses_the_connectors_publisher(self):
        """Ruling: a connector made before the hub knew publishers is never reconnected by itself, even
        when the install has a publisher now."""
        AppInstall.objects.filter(pk=self.install.pk).update(publisher="blackdiamondhub")
        Binding.objects.update(publisher="")
        page = self.client.get(reverse("hub_settings_app_manage", args=["econet"]))
        self.assertContains(page, "<span data-reconnect-no>")
        self.assertContains(page, "<span data-reconnect-yes hidden>")
        Binding.objects.update(publisher="blackdiamondhub")
        page = self.client.get(reverse("hub_settings_app_manage", args=["econet"]))
        self.assertContains(page, "<span data-reconnect-yes>")