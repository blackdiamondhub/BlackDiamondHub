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

    def post(self, on, pk=None, url=None, publisher=None):
        """As the page posts it: with the publisher it showed (default: the one the hub verifies now)."""
        if publisher is None:  # what the page would show now (the page itself: test_the_form_names_...)
            from appliances.bindings import trusted_publisher

            publisher = trusted_publisher(AppInstall.objects.get(pk=self.install.pk))
        return self.client.post(url or self.url, {"pk": self.install.pk if pk is None else pk, "on": on,
                                                  "publisher": publisher})

    def page_publisher(self):
        m = re.search(r'name="publisher" value="([^"]*)"', self.block(self.page()))
        return m.group(1) if m else ""

    def audits(self):
        return list(AuditEntry.objects.filter(op__in=("guest.share", "guest.hide"))
                    .order_by("id").values_list("app_id", "op", "detail"))

    def test_the_switch_follows_what_the_page_lists_as_a_connector(self):
        """Merge with M5: a connector is what ``broker.remote.is_connector`` says (``capabilities``, with or
        without pages), never ``manifest["kind"]``. A connector with pages of its own gets a working switch;
        an app whose capabilities name no connector is refused like a gone one, whatever its old ``kind``."""
        def manifest_with(**kw):
            m = dict(self.install.manifest)
            m.pop("kind", None)
            m.update(kw)
            AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)

        manifest_with(capabilities=["ui", "connector"])
        self.assertIn('name="on" value="1"', self.block(self.page()))
        self.post("1")
        self.assertTrue(self.shared())
        self.post("0")
        self.assertFalse(self.shared())

        manifest_with(capabilities=["ui"], kind="connector")
        r = self.post("1")
        self.assertRedirects(r, reverse("appliances_connectors") + "#guests-note", fetch_redirect_response=False)
        self.assertIn("isn't installed any more. Nothing has changed.", self.page())
        self.assertFalse(self.shared())
        self.assertEqual(self.audits()[2:], [])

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
        self.assertRedirects(r, reverse("appliances_connectors") + "#guests-note",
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
                self.assertRedirects(r, reverse("appliances_connectors") + "#guests-note",
                                     fetch_redirect_response=False)
                html = self.page()
                self.assertIn("isn't installed any more. Nothing has changed.", html)
                self.assertIn('<div id="guests-note" class="hst-note info"', html)  # the anchor lands on it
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

    def test_the_form_names_the_publisher_it_shows(self):
        self.assertIn('name="publisher" value="blackdiamondhub"', self.block(self.page()))
        self.post("1", publisher=self.page_publisher())  # the page's own post is taken
        self.assertTrue(self.shared())

    def replace_publisher(self, new="mallory"):
        """A replacement build on the same install (same pk): the hub now verifies another publisher."""
        AppInstall.objects.filter(pk=self.install.pk).update(publisher=new)
        self.install.refresh_from_db()

    def test_a_stale_enable_after_a_publisher_change_is_refused(self):
        """r1 H2: the page was drawn for one publisher; a replacement on the same pk must not be opted in by
        it. Nothing is shared, audited or bumped, and the card is drawn as it is now with a note."""
        shown = self.page_publisher()
        self.replace_publisher()
        rev = GuestShares.objects.filter(pk=1).values_list("revision", flat=True).first() or 0
        before = epoch.current(self.heater.pk)
        r = self.post("1", publisher=shown)
        self.assertRedirects(r, reverse("appliances_connectors") + "#guests-note",
                             fetch_redirect_response=False)
        self.assertFalse(self.shared())
        self.assertEqual(GuestShares.objects.filter(pk=1).values_list("revision", flat=True).first() or 0, rev)
        self.assertEqual(epoch.current(self.heater.pk), before)
        self.assertEqual(self.audits(), [])
        html = self.page()
        self.assertIn("changed while this page was open, so guests still can't see its appliances. "
                      "Check its appliances below, then switch it on again.", html)
        block = self.block(html)
        self.assertNotIn(" checked", block)
        self.assertIn('name="publisher" value="mallory"', block, "drawn again for the publisher it has now")
        self.post("1")  # from the fresh page: the admin saw it, so it's shared
        self.assertTrue(self.shared())

    def test_an_enable_without_a_publisher_is_refused(self):
        for name, value in (("missing", None), ("empty", ""), ("another", "blackdiamondhub2")):
            with self.subTest(name):
                data = {"pk": self.install.pk, "on": "1"}
                if value is not None:
                    data["publisher"] = value
                self.client.post(self.url, data)
                self.assertFalse(self.shared())
        self.assertEqual(self.audits(), [])

    def test_a_stale_disable_is_still_taken(self):
        """Hiding is always safe: a page drawn before the change may switch it off."""
        shown = self.page_publisher()
        self.post("1")
        self.replace_publisher()
        set_shares((), [self.install])  # shared under the new publisher (another admin, a fresh page)
        self.assertTrue(self.shared())
        self.post("0", publisher=shown)
        self.assertFalse(self.shared())

    def test_negative_control_without_the_publisher_check_a_stale_enable_shares_the_replacement(self):
        from hub import guest_access

        shown = self.page_publisher()
        self.replace_publisher()
        real = guest_access.share_connector

        def unchecked(*a, expect_publisher=None, **kw):
            return real(*a, **kw)

        from unittest import mock

        with mock.patch.object(guest_access, "share_connector", unchecked):
            self.post("1", publisher=shown)
        self.assertTrue(self.shared(), "the leak the check closes: the replacement got shared")
        self.assertEqual(GuestShares.objects.get(pk=1).appliance_connectors, [[self.install.pk, "mallory"]])

    def test_the_check_is_made_under_the_install_lock(self):
        """The compare happens in ``share_connector``, after the install row is locked: a publisher change
        that commits between the page and the post is caught even when the view's own read was fresh."""
        from hub import guest_access

        with self.assertRaises(guest_access.Stale):
            AppInstall.objects.filter(pk=self.install.pk).update(publisher="mallory")
            guest_access.share_connector(self.install.pk, True, by="t", expect_publisher="blackdiamondhub")
        self.assertFalse(self.shared())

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
