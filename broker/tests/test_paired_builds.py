"""A connector's build and its token are paired BEFORE the container starts (hub M2).

Every image-changing request the hub makes (an install, an update, a rebuild, a rollback) names the
build the hub minted the attempt's token generation for (``expect_image``) and that generation. The
supervisor refuses another build (``image_mismatch``) before it creates or starts anything, and the hub
then puts its generation back. The supervisor never swaps a connector's build on its own
(``hub_builds``): the hub's nightly pass drives it through ``update_build``, which mints first. A
rollback goes back to the generation minted for the build it restores (nothing minted or overwritten).
These tests use the fake supervisor; ``bdh-supervisor``'s Docker integration tests cover the real one."""
import json
from io import StringIO
from unittest.mock import patch

import httpx
from appliances import bindings
from django.core.management import call_command

from broker import catalog, services, supervisor, tokens
from broker.models import AppInstall, AppLease, AuditEntry, IssuedGeneration

from .base import G, make_install, manifest
from .test_rebuilds import IMG_A, IMG_B, IMG_C, NewSupervisor, RebuildTestCase
from .test_supervisor import version


class PairedSupervisor(NewSupervisor):
    """A supervisor that pairs builds (``paired_builds`` in /healthz): checks ``expect_image`` against
    the build it would install, stores ``generation``/``hub_builds``, and rolls back with the token the
    hub paired with the previous build. ``paired`` 0 is one from before hub M2. ``catalog`` is ITS view
    of the catalog (``{version: image}``)."""

    def __init__(self):
        super().__init__()
        self.paired = 1
        self.catalog = {}
        self.at_request = []  # (route, generation sent, the build the hub had recorded for it then)

    def _seen(self, route, app_id, body):
        gen = body.get("generation")
        self.at_request.append((route, gen, tokens.image_of(app_id, gen) if gen else None))

    def __call__(self, request):
        path, method = request.url.path, request.method
        parts = path.strip("/").split("/")
        if path == "/healthz":
            resp = super().__call__(request)
            body = resp.json()
            if self.paired:
                body["paired_builds"] = self.paired
            return httpx.Response(200, json=body)
        if method == "POST" and len(parts) == 3 and parts[2] == "rollback":
            self.requests.append(request)
            app_id, body = parts[1], json.loads(request.content or b"{}")
            st = self.state[app_id]
            prev = st.get("previous_image")
            if not prev:
                return httpx.Response(409, json={"detail": "no previous", "kind": "conflict"})
            if body.get("expect_image", "").rsplit("@", 1)[-1] != prev.rsplit("@", 1)[-1]:
                return httpx.Response(409, json={"detail": "another build", "kind": "image_mismatch"})
            self._seen("rollback", app_id, body)
            self.apps[app_id]["token"] = body["token"]
            st.update(image=prev, previous_image=st["image"], rollback_available=False, pinned=True,
                      generation=body["generation"])
            return httpx.Response(200, json=self.view(app_id))
        if method == "PUT" and len(parts) == 2 and parts[0] == "apps":
            app_id, body = parts[1], json.loads(request.content)
            mode = body.get("mode", "install")
            if self.paired and mode in ("install", "rebuild"):
                st = self.state.get(app_id) or {}
                want = (st.get("catalog_image") if mode == "rebuild"
                        else self.catalog.get(body["version"]) or st.get("image"))
                expect = body.get("expect_image")
                if expect and want and expect.rsplit("@", 1)[-1] != want.rsplit("@", 1)[-1]:
                    self.requests.append(request)
                    return httpx.Response(409, json={"detail": f"the catalog has {want}", "kind": "image_mismatch"})
                self._seen(mode, app_id, body)
            if self.paired and "hub_builds" in body:
                self.state.setdefault(app_id, {})["hub_builds"] = body["hub_builds"]
            resp = super().__call__(request)
            if mode == "install" and resp.status_code < 300 and body.get("expect_image"):
                self.state[app_id]["image"] = body["expect_image"]
                resp = httpx.Response(resp.status_code, json=self.view(app_id))
            return resp
        return super().__call__(request)


class PairedTestCase(RebuildTestCase):
    supervisor_class = PairedSupervisor
    verified_fetch = True  # the manifest fetch verifies the running build (remote.fetch_manifest)

    def fetch(self, install, **kw):
        super().fetch(install, **kw)
        if self.verified_fetch:
            AppInstall.objects.filter(pk=install.pk).update(
                manifest_image=self.sup.state[install.app_id]["image"])

    def issued(self):
        return sorted(IssuedGeneration.objects.filter(app_id="hello").values_list("generation", "image"))

    def connector(self, version_="1.0.0", image=IMG_A, **kw):
        """A container connector (its builds are the hub's to drive) on build ``image``, its first token
        minted for that build."""
        kw.setdefault("admitted_image", image)
        record = make_install("hello", runtime=AppInstall.CONTAINER, version=version_, approved_network="none",
                              manifest=manifest(id="hello", version=version_, kind="connector"),
                              requested=["alerts"], grants=["alerts"], **kw)
        self.sup.seed("hello", version=version_, slot=record.slot, image=image)
        return record

    def row(self):
        return AppInstall.objects.get(app_id="hello")

    def state(self):
        r = self.row()
        return r.generation, r.previous_generation, r.settings_pending


class BodyTests(PairedTestCase):
    def test_every_image_changing_request_names_the_build_and_its_generation(self):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        self.sup.catalog = {"1.1.0": IMG_C}
        self.connector(image=IMG_A)
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        rebuild = self.sup.rebuild_puts()[-1]
        self.assertEqual((rebuild["expect_image"], rebuild["generation"], rebuild["hub_builds"]), (IMG_B, G(2), True))
        AppLease.objects.all().delete()
        services.update_to("hello", "1.1.0")
        install = [b for b in self.sup.puts() if b.get("mode") == "install"][-1]
        self.assertEqual((install["expect_image"], install["generation"], install["hub_builds"]), (IMG_C, G(3), True))
        # Each generation was on record, for that build, before the request that carried it.
        self.assertEqual([s for s in self.sup.at_request if s[0] != "settings"],
                         [("rebuild", G(2), IMG_B), ("install", G(3), IMG_C)])

    def test_a_settings_sync_never_names_a_build(self):
        record = self.connector()
        services.put_settings(record)
        body = self.sup.puts()[-1]
        self.assertEqual(body["mode"], "settings")
        self.assertNotIn("expect_image", body)
        self.assertIs(body["hub_builds"], True)

    def test_an_ordinary_app_is_not_hub_driven(self):
        record = self.make()
        self.assertFalse(services.hub_builds(record))
        services.put_settings(record)
        self.assertIs(self.sup.puts()[-1]["hub_builds"], False)

    def test_a_supervisor_that_cant_pair_never_gets_a_connectors_build(self):
        self.sup.paired = 0
        supervisor.forget_capabilities()
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_B)
        before = self.state()
        with self.assertRaises(supervisor.Unsupported):
            services.update_build("hello")
        self.assertEqual(self.sup.rebuild_puts(), [])
        self.assertEqual(self.state(), before)  # the attempt's mint was put back
        # An ordinary app on it still gets today's body.
        with self.subTest("ordinary app"):
            plain = make_install("plain", runtime=AppInstall.CONTAINER, approved_network="none",
                                 manifest=manifest(id="plain"))
            self.sup.seed("plain", slot=plain.slot)
            services.put_settings(plain)
            body = self.sup.puts()[-1]
            self.assertNotIn("hub_builds", body)
            self.assertNotIn("generation", body)


class MismatchTests(PairedTestCase):
    """The supervisor's catalog names another build than the hub minted for: nothing starts, the
    generation is put back, the hub reads its catalog again."""

    def test_a_rebuild_mismatch_puts_the_generation_back_and_refreshes_the_catalog(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_C)  # its catalog moved on after the hub's
        with patch.object(catalog, "refresh", wraps=catalog.refresh) as refresh, \
                self.assertRaises(services.RebuildRefused) as ctx:
            services.update_build("hello")
        self.assertEqual(ctx.exception.kind, "image_mismatch")
        self.assertTrue(any(c.kwargs.get("force") for c in refresh.call_args_list))
        self.assertEqual(self.state(), (G(1), None, False))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)  # nothing installed
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_B)])  # minted once, nothing overwritten

    def test_an_update_mismatch_puts_the_generation_back_and_refreshes_the_catalog(self):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_A))
        self.sup.catalog = {"1.1.0": IMG_B}
        self.connector()
        with patch.object(catalog, "refresh", wraps=catalog.refresh) as refresh, \
                self.assertRaises(supervisor.SupervisorError) as ctx:
            services.update_to("hello", "1.1.0")
        self.assertEqual(ctx.exception.kind, "image_mismatch")
        self.assertTrue(any(c.kwargs.get("force") for c in refresh.call_args_list))
        row = self.row()
        self.assertEqual((row.version, row.generation, row.previous_generation, row.settings_pending),
                         ("1.0.0", G(1), None, False))
        self.assertEqual(self.sup.state["hello"]["installed_version"], "1.0.0")


class RollbackTests(PairedTestCase):
    def updated(self):
        """A connector updated from IMG_A (G(1)) to IMG_B (G(2)), its new token confirmed."""
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        AppLease.objects.all().delete()
        # The manifest fetch sees IMG_B running and admits it (nothing minted: G(2) was minted for it).
        bindings.admit_running(self.row())
        self.assertEqual((self.row().manifest_image, self.row().admitted_image), (IMG_B, IMG_B))
        tokens.authenticate(tokens.token_for(self.row()))
        self.assertEqual(self.state(), (G(2), None, False))
        self.sup.state["hello"].update(previous_image=IMG_A, rollback_available=True)

    def test_a_rollback_goes_back_to_the_generation_minted_for_that_build(self):
        self.updated()
        before = self.issued()
        services.rollback("hello", by="admin")
        self.assertEqual(self.issued(), before)  # nothing minted or overwritten
        self.assertEqual(self.sup.at_request[-1], ("rollback", G(1), IMG_A))
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.app_token(tokens.settings.SECRET_KEY, "hello", G(1)))
        # Through settings_pending: the restored build's token is current, the other still accepted
        # until the app is seen using it.
        self.assertEqual(self.state(), (G(1), G(2), True))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.rollback", allowed=True).exists())

    def test_a_refused_rollback_puts_the_generation_back(self):
        self.updated()
        self.sup.state["hello"]["previous_image"] = IMG_C  # its previous build isn't the one paired
        with patch.object(services.supervisor, "get_app",
                          return_value={**self.sup.view("hello"), "previous_image": IMG_A}), \
                self.assertRaises(services.RebuildRefused) as ctx:
            services.rollback("hello")
        self.assertEqual(ctx.exception.kind, "image_mismatch")
        self.assertEqual(self.state(), (G(2), None, False))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)

    def test_a_build_with_no_recorded_generation_mints_one_before_the_request(self):
        self.updated()
        IssuedGeneration.objects.filter(app_id="hello", generation=G(1)).update(image="")  # an older hub made it
        services.rollback("hello")
        self.assertEqual(self.sup.at_request[-1], ("rollback", G(3), IMG_A))
        self.assertEqual(self.issued(), [(G(1), ""), (G(2), IMG_B), (G(3), IMG_A)])

    def test_a_supervisor_that_cant_pair_is_never_asked(self):
        self.updated()
        self.sup.paired = 0
        supervisor.forget_capabilities()
        with self.assertRaises(supervisor.Unsupported):
            services.rollback("hello")
        self.assertEqual(self.state(), (G(2), None, False))

    def restored(self):
        """The supervisor rolled back: the hub's manifest fetch sees the restored build running."""
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_A)
        return bindings.admit_running(self.row())

    def test_a_restored_build_the_catalog_no_longer_lists_is_admitted(self):
        """Found by the real-supervisor handoff rehearsal: the catalog lists only the newer build, so the
        restored one was held as unknown and every write of its (paired) token was refused."""
        self.updated()
        self.assertIsNone(catalog.by_image("hello", IMG_A))
        services.rollback("hello")
        self.assertIn(self.restored(), ("admitted", "unchanged"))  # the rollback's own fetch may admit it first
        row = self.row()
        self.assertEqual((row.admitted_image, row.pending_image), (IMG_A, ""))
        self.assertTrue(tokens.minted_for(row, G(1)))  # the restored build's writes commit
        self.assertFalse(tokens.minted_for(row, G(2)))
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_B)])  # admission minted nothing

    def test_negative_control_a_build_this_install_never_ran_is_still_held(self):
        """The stage is only for a build the hub paired before: one it never minted for and the catalog
        doesn't list stays held, as any unknown image does."""
        self.updated()
        IssuedGeneration.objects.filter(app_id="hello", generation=G(1)).update(image="")
        services.rollback("hello")
        self.assertEqual(self.row().pending_image, "")
        self.assertEqual(self.restored(), bindings.HELD)
        self.assertEqual(self.row().admitted_image, IMG_B)

    def test_a_refused_rollback_unstages_the_build(self):
        self.updated()
        self.sup.state["hello"]["previous_image"] = IMG_C
        with patch.object(services.supervisor, "get_app",
                          return_value={**self.sup.view("hello"), "previous_image": IMG_A}), \
                self.assertRaises(services.RebuildRefused):
            services.rollback("hello")
        row = self.row()
        self.assertEqual((row.pending_image, row.admitted_image), ("", IMG_B))


class StaleManifestTests(PairedTestCase):
    """Class test: after a hub-driven build change whose manifest fetch didn't verify the new build, the
    stored manifest image is the build before. Admission (the worker's admit_due, any admit_running)
    must not act on it: it would re-token the app back to the old build's generation and hand that token
    to the new container, whose writes would then be attributed to the old build."""

    verified_fetch = False

    def admit_due(self):
        AppLease.objects.all().delete()
        bindings.admit_due()

    def sent_tokens(self):
        return [b.get("token") for b in self.sup.puts() if b.get("token")]

    def token(self, gen):
        return tokens.app_token(tokens.settings.SECRET_KEY, "hello", gen)

    def assert_runs_with_its_own_token(self, gen, image, sent_before):
        self.assertEqual(self.sup.state["hello"]["image"], image)
        self.assertEqual(self.row().generation, gen)
        late = self.sent_tokens()[sent_before:]
        self.assertTrue(all(t == self.token(gen) for t in late), "no other build's token was sent to it")

    def updated(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector(manifest_image=IMG_A)
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        self.assertEqual(self.row().manifest_image, IMG_A)  # not verified yet

    def test_after_an_update(self):
        self.updated()
        sent = len(self.sent_tokens())
        self.admit_due()
        self.assert_runs_with_its_own_token(G(2), IMG_B, sent)
        # The fetch verifies IMG_B: admitted, nothing minted.
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_B)
        self.admit_due()
        self.assertEqual(self.row().admitted_image, IMG_B)
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_B)])

    def test_after_a_rollback(self):
        self.updated()
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_B)
        self.admit_due()
        self.sup.state["hello"].update(previous_image=IMG_A, rollback_available=True)
        services.rollback("hello")
        sent = len(self.sent_tokens())
        self.admit_due()
        self.assert_runs_with_its_own_token(G(1), IMG_A, sent)

    def test_unknown_running_build_holds(self):
        self.updated()
        with patch.object(services.supervisor, "get_app", side_effect=supervisor.SupervisorUnavailable("down")):
            self.assertEqual(bindings.admit_running(self.row()), bindings.HELD)
        self.assertEqual(self.row().generation, G(2))

    def test_negative_control_without_the_check_the_old_token_goes_to_the_new_build(self):
        self.updated()
        sent = len(self.sent_tokens())
        with patch.object(bindings, "_still_running", return_value=True):
            self.admit_due()
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertEqual(self.row().generation, G(1))  # the bug: IMG_B is handed IMG_A's token
        self.assertIn(self.token(G(1)), self.sent_tokens()[sent:])


class MintOnceTests(PairedTestCase):
    def test_admission_after_a_hub_driven_update_mints_nothing_more(self):
        from appliances import bindings

        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        self.assertFalse(bindings._needs_token(self.row(), IMG_B))
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_B)])


class InFlightTests(PairedTestCase):
    """A request authenticated before a build change commits only as the build its token was minted for:
    across an update and a rollback, never attributed to the other build."""

    def auth(self, gen):
        return gen, tokens.fingerprint(tokens.app_token(tokens.settings.SECRET_KEY, "hello", gen))

    def approve(self, image):
        AppInstall.objects.filter(app_id="hello").update(admitted_image=image, manifest_image=image)

    def test_across_an_update_and_a_rollback(self):
        self.publish(version("1.0.0", image=IMG_B))
        record = self.connector(manifest_image=IMG_A)
        old = self.auth(G(1))  # signed by the IMG_A container, in flight
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        self.approve(IMG_B)  # the new build admitted
        self.assertFalse(tokens.still_current(record.pk, old))  # never the new build's
        new = self.auth(G(2))
        self.assertTrue(tokens.still_current(record.pk, new))
        AppLease.objects.all().delete()
        self.sup.state["hello"].update(previous_image=IMG_A, rollback_available=True)
        services.rollback("hello")
        self.approve(IMG_A)  # the restored build admitted
        self.assertFalse(tokens.still_current(record.pk, new))  # the rolled-back build's write: refused
        self.assertTrue(tokens.still_current(record.pk, old))  # its own token again


class NightlyTests(PairedTestCase):
    """The supervisor never swaps a hub-driven connector on its own; the hub's nightly pass drives the
    build through update_build, which mints before the request."""

    def run_nightly(self):
        with patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=StringIO(), stderr=StringIO())

    def test_the_nightly_pass_drives_a_connectors_new_build(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.state["hello"]["hub_builds"] = True
        self.sup.offer(image=IMG_B)
        self.run_nightly()
        rebuild = self.sup.rebuild_puts()
        self.assertEqual(len(rebuild), 1)
        self.assertEqual((rebuild[0]["expect_image"], rebuild[0]["generation"]), (IMG_B, G(2)))
        self.assertEqual(self.sup.at_request[-1], ("rebuild", G(2), IMG_B))

    def test_not_an_ordinary_app_nor_a_failed_or_pinned_build(self):
        self.publish(version("1.0.0", image=IMG_B))
        for case in ("ordinary", "failed", "pinned", "auto-update off"):
            with self.subTest(case):
                AppInstall.objects.all().delete()
                AppLease.objects.all().delete()
                self.sup.requests.clear()
                record = self.make() if case == "ordinary" else self.connector()
                self.sup.state["hello"]["hub_builds"] = case != "ordinary"
                self.sup.offer(image=IMG_B)
                if case == "failed":
                    self.sup.state["hello"]["rebuild_failed"] = {"image": IMG_B, "kind": "verify"}
                if case == "pinned":
                    self.sup.state["hello"]["pinned"] = True
                if case == "auto-update off":
                    AppInstall.objects.filter(pk=record.pk).update(auto_update=False)
                self.run_nightly()
                self.assertEqual(self.sup.rebuild_puts(), [])

    def test_the_sync_tells_the_supervisor_which_apps_the_hub_drives(self):
        self.connector()
        self.sup.state["hello"]["hub_builds"] = False
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        self.assertIs(self.sup.puts()[-1]["hub_builds"], True)
        self.assertIs(self.sup.state["hello"]["hub_builds"], True)
        self.assertEqual(services.backfill_auto_update(), [])  # in step now
