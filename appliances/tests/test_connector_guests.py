"""M8a-1 (g): Settings → Connectors, "Guests can see its appliances" (plan §2.5), one switch per connector.

The class: the form names the install it was drawn for and the wanted state, so nothing but an admin's
post for the install on the page can change the data opt-in, and the page shows the one state the hub
enforces (on, off, lapsed after a publisher change, locked when the hub can't vouch for the connector).
"""
import re

from django.contrib.auth import get_user_model
from django.urls import reverse

from appliances.control import access, epoch
from broker.models import AppInstall, AuditEntry
from hub_settings.models import GuestShares

from .test_app_view_r1 import GuestBase, other_connector
from .test_consumer import set_shares


class ConnectorGuestsTests(GuestBase):
    def setUp(self):
        super().setUp()
        self.client.force_login(self.admin)
        self.url = reverse("appliances_connector_guests", args=[self.install.app_id])

    def page(self):
        r = self.client.get(reverse("appliances_connectors"))
        self.assertEqual(r.status_code, 200)
        return r.content.decode()

    def block(self, html, app_id=None):
        """The switch block of one connector card."""
        app_id = app_id or self.install.app_id
        m = re.search(rf'<(form|div)[^>]*id="guests-{app_id}".*?</\1>', html, re.S)
        self.assertIsNotNone(m, f"no guest switch for {app_id}")
        return m.group(0)

    def shared(self):
        return access.connector_shared(self.install, access.shared_list())

    def post(self, on, pk=None, url=None):
        return self.client.post(url or self.url, {"pk": self.install.pk if pk is None else pk, "on": on})

    def audits(self):
        return list(AuditEntry.objects.filter(op__in=("guest.share", "guest.hide"))
                    .order_by("id").values_list("app_id", "op", "detail"))

    def test_off_on_off_with_notes_audit_and_rev(self):
        block = self.block(self.page())
        self.assertIn('name="on" value="1"', block)
        self.assertIn(f'name="pk" value="{self.install.pk}"', block)
        self.assertNotIn(" checked", block)
        self.assertIn("Off. Guests don't see these appliances.", block)

        rev = GuestShares.objects.filter(pk=1).values_list("revision", flat=True).first() or 0
        before = epoch.current(self.heater.pk)
        with self.captureOnCommitCallbacks(execute=True):
            r = self.post("1")
        self.assertRedirects(r, reverse("appliances_connectors") + f"#connector-{self.install.app_id}",
                             fetch_redirect_response=False)
        self.assertTrue(self.shared())
        self.assertEqual(GuestShares.objects.get(pk=1).revision, rev + 1)
        self.assertNotEqual(epoch.current(self.heater.pk), before)
        html = self.page()
        self.assertRegex(html, r"Guests can see [^<]+'s appliances\.</div>")  # the one-off note
        block = self.block(html)
        self.assertIn(" checked", block)
        self.assertIn('name="on" value="0"', block)
        self.assertNotRegex(self.page(), r"Guests can see [^<]+s appliances\.</div>")  # shown once

        self.post("0")
        self.assertFalse(self.shared())
        self.assertRegex(self.page(), r"Guests no longer see [^<]+s appliances\.")
        self.assertEqual(self.audits(), [(self.install.app_id, "guest.share", "by stefan: appliance data"),
                                         (self.install.app_id, "guest.hide", "by stefan: appliance data")])

    def test_a_double_post_or_a_stale_page_never_flips_it(self):
        """The form carries the wanted state, not a toggle."""
        self.post("1")
        self.post("1")
        self.assertTrue(self.shared())
        self.assertEqual(len(self.audits()), 1, "the second post changed nothing")
        self.post("0")
        self.post("0")
        self.assertFalse(self.shared())
        self.assertEqual(len(self.audits()), 2)
        self.post("")  # anything but "1" is off
        self.assertFalse(self.shared())

    def test_a_post_for_another_install_changes_nothing(self):
        """A stale pk (a reinstall), a malformed one, another app's install or one that isn't a connector:
        "isn't installed any more", nothing shared, nothing audited."""
        consumer = self.app
        cases = (
            ("a stale pk", self.url, self.install.pk + 999),
            ("no pk", self.url, ""),
            ("not a number", self.url, "x"),
            ("another app's pk", self.url, other_connector().pk),
            ("not a connector", reverse("appliances_connector_guests", args=[consumer.app_id]), consumer.pk),
        )
        for name, url, pk in cases:
            with self.subTest(name):
                r = self.post("1", pk=pk, url=url)
                self.assertRedirects(r, reverse("appliances_connectors"), fetch_redirect_response=False)
                self.assertIn("isn't installed any more. Nothing has changed.", self.page())
                self.assertEqual(GuestShares.objects.filter(pk=1).exclude(appliance_connectors=[])
                                 .exclude(appliance_connectors=None).count(), 0)
                self.assertEqual(self.audits(), [])

    def test_a_connector_the_hub_cant_vouch_for_is_locked(self):
        AppInstall.objects.filter(pk=self.install.pk).update(publisher="")
        block = self.block(self.page())
        self.assertTrue(block.startswith("<div"), "no form for a locked connector")
        self.assertIn("fa-lock", block)
        self.assertNotIn("<input", block)
        self.post("1")  # a forged post
        self.assertFalse(self.shared())
        self.assertIn("can't be shown to guests", self.page())
        self.assertEqual(self.audits(), [])

    def test_a_publisher_change_shows_lapsed_until_shared_again(self):
        set_shares((), [self.install])
        GuestShares.objects.filter(pk=1).update(appliance_connectors=[[self.install.pk, "someone-else"]])
        block = self.block(self.page())
        self.assertIn("Off since the connector changed", block)
        self.assertNotIn(" checked", block)
        self.assertIn('name="on" value="1"', block)
        self.post("1")
        self.assertTrue(self.shared())
        self.assertEqual(GuestShares.objects.get(pk=1).appliance_connectors,
                         [[self.install.pk, "blackdiamondhub"]], "the stale entry is replaced, not kept")

    def test_every_connector_card_has_its_own_switch(self):
        other = other_connector()
        set_shares((), [other])
        html = self.page()
        self.assertNotIn(" checked", self.block(html))
        self.assertIn(" checked", self.block(html, other.app_id))

    def test_only_an_admin_may_post_and_only_post(self):
        self.assertEqual(self.client.get(self.url).status_code, 405)
        self.client.logout()
        self.post("1")
        self.assertFalse(self.shared())
        guest = get_user_model().objects.create_user("visitor", is_staff=False)
        self.client.force_login(guest)
        r = self.post("1")
        self.assertNotEqual(r.status_code, 200)
        self.assertFalse(self.shared())
        self.assertEqual(self.audits(), [])
