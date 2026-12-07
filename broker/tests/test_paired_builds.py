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
from django.db import transaction

from broker import catalog, grants, leases, oplog, remote, services, supervisor, tokens
from broker.models import AdmittedBuild, AppInstall, AppLease, AuditEntry, IssuedGeneration, PendingOp

from .base import G, make_install, manifest
from .test_rebuilds import IMG_A, IMG_B, IMG_C, NewSupervisor, RebuildTestCase
from .test_supervisor import catalog_data, version


class PairedSupervisor(NewSupervisor):
    """A supervisor that pairs builds (``paired_builds`` in /healthz): checks ``expect_image`` against
    the build it would install, stores ``generation``/``hub_builds``, and rolls back with the token the
    hub paired with the previous build. ``paired`` 0 is one from before hub M2. ``catalog`` is ITS view
    of the catalog (``{version: image}``)."""

    def __init__(self):
        super().__init__()
        self.paired = supervisor.PAIRED_CONNECTORS
        self.catalog = {}
        self.at_request = []  # (route, generation sent, the build the hub had recorded for it then)
        self.state_unknown = False  # GET /apps/{id}: 503 app_state_unknown (inspections saturated)
        self.drop_settings = 0      # settings PUTs applied whose reply is lost
        self.check_token_pin = True  # negative controls: a supervisor that doesn't check a token's build
        # A rollback answered ambiguously: "500 taken" (applied), "500 not taken" (refused before anything
        # changed, op never recorded: a proxy's 500), "500 unknown" (cut off: op ``unknown``), "late"
        # (the reply is lost and the request itself arrives only when the hub calls ``self.late()``).
        self.rollback_reply = None
        self.ops = {}                # op id -> outcome (bdh-supervisor keeps them >= 24 h)
        self.ops_route = True        # False: GET /ops/... is a generic 404 (cannot be asked)
        self.held_request = None     # the "late" rollback or PUT, delivered by late()
        self.hold_put = False        # the next install/rebuild PUT's reply is lost and the request is late
        self.stage = None            # a pending stage's version: a version PUT for another -> 409 stage_pending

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
        if parts[0] == "ops" and len(parts) in (2, 3):
            self.requests.append(request)
            if not self.ops_route:
                return httpx.Response(404, json={"detail": "Not Found"})
            op = parts[1]
            if method == "POST" and len(parts) == 3 and parts[2] == "dead" and op not in self.ops:
                self.ops[op] = "dead"
            return httpx.Response(200, json={"op": op, "outcome": self.ops.get(op, "not_seen")})
        if method == "GET" and len(parts) == 2 and parts[0] == "apps" and self.state_unknown:
            self.requests.append(request)
            return httpx.Response(503, json={"error": "app_state_unknown", "app": parts[1],
                                             "detail": "the app's state can't be read now"})
        if method == "POST" and len(parts) == 3 and parts[2] == "rollback":
            if self.rollback_reply == "late" and self.held_request is None:
                self.held_request = request
                raise httpx.ReadTimeout("reply lost; the request is still on its way", request=request)
            return self._op(request, self._rollback)
        if method == "PUT" and len(parts) == 2 and parts[0] == "apps":
            if (self.hold_put and self.held_request is None
                    and json.loads(request.content).get("mode", "install") in ("install", "rebuild")):
                self.hold_put, self.held_request = False, request
                raise httpx.ReadTimeout("reply lost; the request is still on its way", request=request)
            return self._op(request, self._put)
        return super().__call__(request)

    def late(self):
        """The held rollback or PUT arrives now (after the hub gave up on it)."""
        request, self.held_request = self.held_request, None
        return self._op(request, self._put if request.method == "PUT" else self._rollback)

    def _op(self, request, handle):
        """bdh-supervisor's operation record: a dead or seen op is refused; the outcome is kept."""
        op = json.loads(request.content or b"{}").get("op")
        if op and op in self.ops:
            self.requests.append(request)
            kind = "op_dead" if self.ops[op] == "dead" else "op_replayed"
            return httpx.Response(409, json={"detail": f"operation {op}", "kind": kind})
        try:
            resp = handle(request)
        except httpx.ReadTimeout as exc:
            if op and "before it was taken" not in str(exc):
                self.ops[op] = "applied"  # applied, its reply lost (a request lost on the way leaves no record)
            raise
        if op and resp is not None:
            if resp.status_code < 300 or self.rollback_reply == "500 taken":
                self.ops[op] = "applied"
            elif self.rollback_reply == "500 unknown":
                self.ops[op] = "unknown"
            elif resp.status_code < 500:
                self.ops[op] = "refused"
        return resp

    def _rollback(self, request):
        parts = request.url.path.strip("/").split("/")
        self.requests.append(request)
        app_id, body = parts[1], json.loads(request.content or b"{}")
        st = self.state[app_id]
        prev = st.get("previous_image")
        if not prev:
            return httpx.Response(409, json={"detail": "no previous", "kind": "conflict"})
        if body.get("expect_image", "").rsplit("@", 1)[-1] != prev.rsplit("@", 1)[-1]:
            return httpx.Response(409, json={"detail": "another build", "kind": "image_mismatch"})
        if self.rollback_reply in ("500 not taken", "500 unknown"):
            return httpx.Response(500, text="Internal Server Error")
        self._seen("rollback", app_id, body)
        self.apps[app_id]["token"] = body["token"]
        st.update(image=prev, previous_image=st["image"], rollback_available=False, pinned=True,
                  generation=body["generation"])
        if self.rollback_reply == "500 taken":
            return httpx.Response(500, text="Internal Server Error")
        return httpx.Response(200, json=self.view(app_id))

    def _put(self, request):
        parts = request.url.path.strip("/").split("/")
        app_id, body = parts[1], json.loads(request.content)
        mode = body.get("mode", "install")
        st = self.state.get(app_id) or {}
        if self.stage and mode == "install" and body["version"] != self.stage:
            self.requests.append(request)
            return httpx.Response(409, json={"detail": f"moving to {self.stage}", "kind": "stage_pending"})
        driven = body.get("hub_builds") or st.get("hub_builds")
        if self.paired >= 2 and driven and not (body.get("expect_image") and body.get("generation")):
            # bdh-supervisor: a connector's image or token write must name its build and generation.
            self.requests.append(request)
            return httpx.Response(400, json={"detail": "name the build", "kind": "expect_image_required"})
        if self.paired >= 2 and driven and mode == "settings" and self.check_token_pin:
            # A token write names the build it is for: the installed (here: running) one.
            running = (st.get("image") or "").rsplit("@", 1)[-1]
            if body["expect_image"].rsplit("@", 1)[-1] != running:
                self.requests.append(request)
                return httpx.Response(409, json={"detail": f"runs {st.get('image')}", "kind": "image_mismatch"})
            self._seen("settings", app_id, body)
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
        resp = NewSupervisor.__call__(self, request)
        if mode == "settings" and resp.status_code < 300 and self.drop_settings:
            self.drop_settings -= 1
            raise httpx.ReadTimeout("reply lost", request=request)
        if mode == "install" and resp.status_code < 300 and body.get("expect_image"):
            self.state[app_id]["image"] = body["expect_image"]
            resp = httpx.Response(resp.status_code, json=self.view(app_id))
        return resp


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
        # As its admission would have (or the migration's backfill): proof that it runs ``image``.
        AdmittedBuild.note(record, image, record.publisher,
                           record.generation if tokens.minted_for(record, record.generation, image) else None)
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

    def test_a_connectors_settings_sync_names_the_build_its_token_is_for(self):
        record = self.connector()
        services.put_settings(record)
        body = self.sup.puts()[-1]
        self.assertEqual(body["mode"], "settings")
        self.assertEqual((body["expect_image"], body["generation"]), (IMG_A, record.generation))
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
        with self.assertRaises(supervisor.Unpaired):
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
        """The stage is only for a build the hub admitted before (an admission record): one with no
        record that the catalog doesn't list stays held, as any unknown image does."""
        self.updated()
        AdmittedBuild.objects.filter(image=IMG_A).delete()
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
        self.sup.check_token_pin = False  # and a supervisor that doesn't check the token's build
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

    def test_a_connector_switched_off_after_the_nightly_list_keeps_its_build(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.state["hello"]["hub_builds"] = True
        self.sup.offer(image=IMG_B)
        real = services.pending_updates

        def listed_then_switched_off(*args, **kwargs):
            listed = real(*args, **kwargs)
            self.assertEqual([(r.app_id, kind) for r, _, kind in listed], [("hello", services.NEW_BUILD)])
            AppInstall.objects.update(auto_update=False)
            return listed

        out = StringIO()
        with patch.object(services, "pending_updates", listed_then_switched_off), \
                patch("broker.management.commands.app_autoupdate.local_hour", return_value=3):
            call_command("app_autoupdate", "--nightly", stdout=out, stderr=StringIO())
        self.assertEqual(out.getvalue().strip(), "hello: skipped: auto-update off")
        self.assertEqual(self.sup.rebuild_puts(), [])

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

# -- no unpinned write for a connector, ever (fail closed) -----------------------------------------

class FailClosedTests(PairedTestCase):
    """A connector's image or token write goes only to a supervisor a probe confirms pairs connectors
    (``paired_builds`` >= ``PAIRED_CONNECTORS``), always naming the build and its generation. Old, unknown, stale-capability
    and pairing-only-installs supervisors get an admin-visible refusal and nothing is sent: never a
    legacy body, never an unpinned retry."""

    def assert_refused(self, call):
        sent = len(self.sup.puts())
        with self.assertRaises(supervisor.Unpaired) as err:
            call()
        self.assertEqual(err.exception.kind, "pairing_unavailable")
        self.assertEqual(len(self.sup.puts()), sent)  # nothing sent
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.pairing", allowed=False).exists())

    def every_write(self, record):
        return {"install": lambda: services._send(record, supervisor.INSTALL),
                "settings": lambda: services._send(record, supervisor.SETTINGS),
                "resync": lambda: services.resync(record)}

    def test_an_old_supervisor(self):
        record = self.connector()
        self.sup.flag = 0
        supervisor.forget_capabilities()
        for name, call in self.every_write(record).items():
            with self.subTest(name):
                self.assert_refused(call)

    def test_an_unknown_supervisor(self):
        """Today an install whose probe failed is sent as a legacy body: never for a connector."""
        record = self.connector()
        self.sup.healthz_down = True
        supervisor.forget_capabilities()
        for name, call in self.every_write(record).items():
            with self.subTest(name):
                self.assert_refused(call)

    def test_a_supervisor_that_pairs_only_installs(self):
        record = self.connector()
        self.sup.paired = supervisor.PAIRED_CONNECTORS - 1  # any level below what connectors need
        supervisor.forget_capabilities()
        for name, call in self.every_write(record).items():
            with self.subTest(name):
                self.assert_refused(call)

    def test_a_stale_capability_is_never_a_legacy_retry(self):
        record = self.connector()
        self.assertTrue(supervisor.can_pair(supervisor.PAIRED_CONNECTORS))  # cached: pairs connectors
        self.sup.paired, self.sup.flag = 0, 0  # the supervisor was rolled back to an older one
        with self.assertRaises(supervisor.Invalid):
            services._send(record, supervisor.SETTINGS)
        self.assertEqual(len(self.sup.puts()), 1)  # the paired body only; no legacy retry
        self.assertIn("expect_image", self.sup.puts()[-1])
        self.assert_refused(lambda: services._send(record, supervisor.SETTINGS))  # re-probed: refused

    def test_a_stale_cache_that_undersells_is_probed_again(self):
        record = self.connector()
        self.sup.paired = supervisor.PAIRED_CONNECTORS - 1
        supervisor.forget_capabilities()
        supervisor.capabilities()  # cached: below what connectors need
        self.sup.paired = supervisor.PAIRED_CONNECTORS  # updated since
        services._send(record, supervisor.SETTINGS)
        self.assertEqual(self.sup.puts()[-1]["expect_image"], IMG_A)

    def test_a_token_with_no_recorded_build_is_never_sent(self):
        record = self.connector()
        IssuedGeneration.objects.filter(app_id="hello", generation=record.generation).update(image="")
        self.assert_refused(lambda: services._send(record, supervisor.SETTINGS))

    def test_a_not_yet_synced_supervisor_learns_on_the_first_write(self):
        """The hub's first call says the app is hub-driven, whatever the supervisor stored."""
        record = self.connector()
        self.sup.state["hello"].pop("hub_builds", None)
        services._send(record, supervisor.SETTINGS)
        body = self.sup.puts()[-1]
        self.assertEqual((body["hub_builds"], body["expect_image"], body["generation"]),
                         (True, IMG_A, record.generation))
        self.assertIs(self.sup.state["hello"]["hub_builds"], True)

    def test_an_ordinary_app_keeps_todays_fallbacks(self):
        plain = make_install("plain", runtime=AppInstall.CONTAINER, approved_network="none",
                             manifest=manifest(id="plain"))
        self.sup.seed("plain", slot=plain.slot)
        self.sup.flag = 0
        supervisor.forget_capabilities()
        services._send(plain, supervisor.SETTINGS)
        self.assertNotIn("expect_image", self.sup.puts()[-1])


# -- a token write names its build; a refused one is re-paired with what runs ---------------------

class RebaseTests(PairedTestCase):
    """A crash or a lost reply can leave build A running while the hub holds a generation minted for B
    (an update or a rollback that never went live). Every token write names its build, so the supervisor
    refuses B's token for A (``image_mismatch``); the hub then discards B's generation and pairs the
    token with what runs (``remote.running_image``), and sends that."""

    def pending_for(self, image):
        with leases.fence():
            row = services._lock_identity(self.row().pk)
            tokens.switch_generation(row, tokens.next_generation("hello", row.generation, image=image))
        return row.generation

    def settings_puts(self):
        return [b for b in self.sup.puts() if b.get("mode") == "settings"]

    def test_an_interrupted_update(self):
        record = self.connector(image=IMG_A)
        a_gen = record.generation
        b_gen = self.pending_for(IMG_B)  # the update's mint; B never went live
        self.assertEqual(self.state(), (b_gen, a_gen, True))
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        refused, sent = self.settings_puts()[-2:]
        self.assertEqual((refused["expect_image"], refused["generation"]), (IMG_B, b_gen))
        self.assertEqual((sent["expect_image"], sent["generation"]), (IMG_A, a_gen))
        self.assertEqual(self.state(), (a_gen, None, False))  # B's generation discarded; nothing minted
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(self.row()))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.token", detail__contains="re-paired").exists())

    def test_an_interrupted_rollback(self):
        """B runs; the rollback to A switched to A's generation, but its reply was lost and A never
        went live."""
        self.publish(version("1.0.0", image=IMG_B))
        record = self.connector(image=IMG_B)
        b_gen = record.generation
        a_gen = self.pending_for(IMG_A)
        services.backfill_auto_update()
        self.assertEqual(self.state(), (b_gen, None, False))
        self.assertEqual(self.settings_puts()[-1]["expect_image"], IMG_B)
        self.assertEqual(self.sup.at_request[-1], ("settings", b_gen, IMG_B))
        self.assertNotEqual(a_gen, b_gen)

    def test_a_build_whose_token_was_never_minted_gets_one_minted_for_it(self):
        """Neither the pending generation nor the one it replaces is for what runs (B swapped in under
        the hub): one is minted for B now, through settings_pending."""
        record = self.connector(image=IMG_A)
        self.pending_for(IMG_C)
        self.sup.state["hello"]["image"] = IMG_B
        services.backfill_auto_update()
        gen, prev, pending = self.state()
        self.assertEqual(tokens.image_of("hello", gen), IMG_B)
        self.assertTrue(pending)
        self.assertEqual(self.settings_puts()[-1]["expect_image"], IMG_B)
        self.assertNotEqual(gen, record.generation)

    def test_a_retried_settings_after_a_lost_reply(self):
        """A rotation's reply is lost (applied): the resend names the same build and generation."""
        record = self.connector(image=IMG_A)
        self.sup.drop_settings = 1
        services.rotate_token("hello")
        first, again = self.settings_puts()[-2:]
        self.assertNotEqual(first.pop("op"), again.pop("op"))  # a resend is a new operation (never replayed)
        self.assertEqual(first, again)
        self.assertEqual((again["expect_image"], again["generation"]), (IMG_A, self.row().generation))
        self.assertNotEqual(self.row().generation, record.generation)

    def test_what_runs_unknown_holds(self):
        """The supervisor can't say what runs (503 app_state_unknown): nothing is re-paired or minted;
        the write stays refused and the admin sees why."""
        record = self.connector(image=IMG_A)
        b_gen = self.pending_for(IMG_B)
        self.sup.state_unknown = True
        self.assertEqual(services.backfill_auto_update(), [])
        self.assertEqual(self.state(), (b_gen, record.generation, True))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.pairing").exists())

    def test_negative_control_without_the_pin_a_runs_with_bs_token(self):
        """What the supervisor's check prevents: without it, A is handed B's token."""
        self.connector(image=IMG_A)
        b_gen = self.pending_for(IMG_B)
        self.sup.check_token_pin = False
        services.backfill_auto_update()
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(self.row()))
        self.assertEqual(tokens.image_of("hello", b_gen), IMG_B)  # B's token, now in A


# -- an unknown state holds admission ---------------------------------------------------------------

class StateUnknownTests(PairedTestCase):
    def test_a_503_app_state_unknown_holds(self):
        record = self.connector(image=IMG_A)
        self.sup.state_unknown = True
        from broker import remote

        self.assertIsNone(remote.running_image(record))
        self.assertFalse(bindings._still_running(self.row(), IMG_A))
        AppInstall.objects.filter(pk=record.pk).update(manifest_image=IMG_B)
        self.sup.state["hello"]["image"] = IMG_B
        self.assertEqual(bindings.admit_running(self.row()), bindings.HELD)
        self.sup.state_unknown = False
        self.assertTrue(bindings._still_running(self.row(), IMG_B))  # control: known, not held


# -- a rollback restores what was admitted, never what was merely issued ---------------------------

class RollbackProofTests(PairedTestCase):
    """A rollback restores a build's generation and publisher only from proof that this install admitted
    it (AdmittedBuild), never from a generation minted for an attempt the supervisor refused, nor from the
    publisher the install has now. With no proof it substitutes nothing: the restored build is admitted
    only if the catalog lists it, held otherwise. An ambiguous reply undoes nothing unless the supervisor's
    record of the operation says it was refused, or never seen and now dead."""

    def publish_from(self, org, *versions):
        self.served = catalog_data(*versions)
        self.served["apps"]["hello"]["repo"] = f"{org}/bdh-app-hello"
        catalog.refresh(force=True)

    def updated(self, publisher_a="acme", publisher_b="acme"):
        """IMG_A (G(1), from ``publisher_a``) admitted, then IMG_B (G(2), from ``publisher_b``)."""
        self.publish_from(publisher_b, version("1.0.0", image=IMG_B))
        self.connector(publisher=publisher_a)
        self.sup.offer(image=IMG_B)
        services.update_build("hello")
        AppLease.objects.all().delete()
        bindings.admit_running(self.row())
        tokens.authenticate(tokens.token_for(self.row()))
        self.assertEqual((self.row().admitted_image, self.row().publisher, self.state()),
                         (IMG_B, publisher_b, (G(2), None, False)))
        self.sup.state["hello"].update(previous_image=IMG_A, rollback_available=True)

    def restored(self):
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_A)
        AppLease.objects.all().delete()
        return bindings.admit_running(self.row())

    def test_admission_and_a_confirmed_rotation_are_recorded_a_refused_attempt_is_not(self):
        self.updated()
        rows = list(AdmittedBuild.objects.order_by("id").values_list("image", "generation"))
        self.assertEqual(rows, [(IMG_A, G(1)), (IMG_B, G(2))])
        # An attempt the supervisor refused: minted (issued), never admitted.
        self.publish_from("acme", version("1.0.0", image=IMG_C))
        self.sup.offer(image=IMG_C)

        def moved():
            self.sup.state["hello"]["catalog_image"] = IMG_A  # the supervisor's catalog moved meanwhile


        AppLease.objects.all().delete()
        real_mint = services._mint_for_build

        def mint_then_move(*a, **k):
            out = real_mint(*a, **k)
            moved()
            return out

        with patch.object(services, "_mint_for_build", mint_then_move), \
                self.assertRaises(services.RebuildRefused) as ctx:
            services.update_build("hello")
        self.assertEqual(ctx.exception.kind, "image_mismatch")
        self.assertIn(IMG_C, [i for _, i in self.issued()])
        self.assertFalse(AdmittedBuild.objects.filter(image=IMG_C).exists())
        # A rotation of the admitted build, once seen in use, is its newest proof.
        AppLease.objects.all().delete()
        services.rotate_token("hello")
        tokens.authenticate(tokens.token_for(self.row()))
        newest = AdmittedBuild.latest(self.row(), IMG_B)
        self.assertEqual(newest.generation, self.row().generation)
        self.assertNotEqual(newest.generation, G(2))

    def test_a_rollback_after_a_refused_attempt_uses_the_admitted_generation(self):
        """A refused attempt for IMG_A minted a newer generation for it; issue isn't admission."""
        self.updated()
        with leases.fence():
            refused = tokens.next_generation("hello", image=IMG_A)  # what the attempt minted, then refused
        newest_issued = max((g for g, i in self.issued() if i == IMG_A),
                            key=lambda g: IssuedGeneration.objects.get(app_id="hello", generation=g).pk)
        self.assertEqual(newest_issued, refused)  # negative control: proof of issue would pick this one
        services.rollback("hello")
        self.assertEqual(self.sup.at_request[-1], ("rollback", G(1), IMG_A))
        self.assertEqual(self.state(), (G(1), G(2), True))

    def test_a_delisted_build_with_a_record_keeps_its_own_publisher(self):
        """A from Acme, then B from Other (bindings ended). Rolled back to delisted A: admitted as Acme's,
        never as Other's (the install's publisher now)."""
        self.updated(publisher_b="other")
        self.assertIsNone(catalog.by_image("hello", IMG_A))
        services.rollback("hello")  # its own manifest fetch admits the restored build
        self.assertIn(self.restored(), ("admitted", "unchanged"))
        self.assertEqual((self.row().admitted_image, self.row().publisher), (IMG_A, "acme"))

    def test_a_delisted_build_with_no_record_is_held(self):
        self.updated(publisher_b="other")
        AdmittedBuild.objects.filter(image=IMG_A).delete()
        before = self.issued()
        services.rollback("hello")
        self.assertEqual(self.row().pending_image, "")  # nothing staged, no publisher substituted
        gen = self.row().generation
        self.assertNotIn(gen, [g for g, _ in before])  # a fresh generation, minted for IMG_A
        self.assertEqual(tokens.image_of("hello", gen), IMG_A)
        self.assertEqual(self.restored(), bindings.HELD)
        self.assertEqual((self.row().admitted_image, self.row().publisher), (IMG_B, "other"))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.rollback",
                                                  detail__contains="can't confirm the earlier build").exists())

    def test_a_listed_build_with_no_record_is_admitted_from_the_catalog(self):
        self.updated(publisher_b="other")
        self.publish_from("acme", version("1.0.0", image=IMG_A))
        AdmittedBuild.objects.filter(image=IMG_A).delete()
        services.rollback("hello")
        self.assertIn(self.restored(), ("admitted", "unchanged"))
        self.assertEqual((self.row().admitted_image, self.row().publisher), (IMG_A, "acme"))

    def test_an_ambiguous_reply_that_was_taken_finishes(self):
        self.updated()
        self.sup.rollback_reply = "500 taken"
        services.rollback("hello")
        self.assertEqual(self.state(), (G(1), G(2), True))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.rollback", allowed=True).exists())

    def test_an_ambiguous_reply_that_wasnt_taken_puts_everything_back(self):
        self.updated(publisher_b="other")
        self.sup.rollback_reply = "500 not taken"
        with self.assertRaises(supervisor.SupervisorError):
            services.rollback("hello")
        row = self.row()
        self.assertEqual(self.state(), (G(2), None, False))
        self.assertEqual((row.pending_image, row.admitted_image), ("", IMG_B))

    def test_an_ambiguous_reply_whose_outcome_cant_be_told_keeps_the_pairing(self):
        """No final answer about the operation: nothing is undone (the restored build may be starting with
        G(1)). An older supervisor (no operation record), one that was cut off mid-way (``unknown``)."""
        self.updated()
        for case in ("no operation record", "outcome unknown"):
            with self.subTest(case):
                self.sup.state["hello"].update(image=IMG_B, previous_image=IMG_A, rollback_available=True)
                with leases.fence():
                    row = services._lock_identity(self.row().pk)
                    tokens.switch_generation(row, G(2), pending=False)
                self.sup.rollback_reply = "500 not taken" if case == "no operation record" else "500 unknown"
                self.sup.ops_route = case != "no operation record"
                with self.assertRaises(services.OutcomeUnknown):
                    services.rollback("hello")
                self.assertEqual(self.state(), (G(1), G(2), True))
                self.assertEqual(self.row().pending_image, IMG_A)  # still staged with its admitted publisher

    def test_negative_control_the_old_rule_undid_a_taken_rollback(self):
        """What the operation record prevents: undoing on a 5xx (the old "any answer is a refusal") leaves
        the hub on B's generation while A runs with G(1)."""
        self.updated()
        self.sup.rollback_reply = "500 taken"
        with patch.object(services, "_definitely_not_taken", lambda exc: True), \
                self.assertRaises(supervisor.SupervisorError):
            services.rollback("hello")
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        self.assertEqual(self.state(), (G(2), None, False))  # the bug: A runs G(1), the hub expects G(2)



# -- round 25: an operation id per request; no stage replaced; a token re-paired across versions ----

class OperationTests(PairedTestCase):
    """Every image-changing request carries an operation id. On an ambiguous answer the hub asks the
    supervisor what became of THAT operation, and undoes what it staged only on ``refused`` or on
    ``dead`` (never seen; marked dead, so a late arrival is refused). Anything else keeps the pairing."""

    def updated(self):
        RollbackProofTests.updated(self)

    publish_from = RollbackProofTests.publish_from

    def test_every_image_changing_request_carries_an_operation_id(self):
        self.updated()
        services.rollback("hello")
        bodies = [json.loads(r.content) for r in self.sup.requests
                  if (r.method == "PUT" and r.url.path.startswith("/apps/"))
                  or (r.method == "POST" and r.url.path.endswith("/rollback"))]
        self.assertTrue(bodies)
        self.assertTrue(all(len(b.get("op") or "") == 32 for b in bodies), bodies)
        self.assertEqual(len({b["op"] for b in bodies}), len(bodies))  # one per request

    def test_not_taken_is_decided_by_the_operation_record_alone(self):
        err = supervisor.SupervisorError("Internal Server Error", 500)
        for outcome, undo in (("refused", True), ("dead", True), (None, True), ("applied", False),
                              ("unknown", False), ("pending", False)):
            with self.subTest(outcome):
                op = supervisor.new_op()
                if outcome:
                    self.sup.ops[op] = outcome
                with patch.object(supervisor, "OP_POLL", 0):
                    self.assertIs(services._not_taken(err, op, "hello"), undo)
                if outcome is None:
                    self.assertEqual(self.sup.ops[op], "dead")  # never seen: marked dead first
        self.sup.ops_route = False
        self.assertIs(services._not_taken(err, supervisor.new_op(), "hello"), False)  # can't be asked

    def test_a_get_that_overtakes_the_post_and_the_late_post_is_refused(self):
        """The rollback's reply is lost while the request itself is still on its way. The hub asks: not
        seen, so it marks the operation dead and undoes. The request arrives late: refused (op_dead),
        and the supervisor still runs B with G(2), as the hub now expects."""
        self.updated()
        self.sup.rollback_reply = "late"
        with self.assertRaises(supervisor.SupervisorError):
            services.rollback("hello")
        self.assertEqual(self.state(), (G(2), None, False))
        late = self.sup.late()
        self.assertEqual((late.status_code, late.json()["kind"]), (409, "op_dead"))
        self.assertEqual((self.sup.state["hello"]["image"], self.sup.state["hello"].get("generation")),
                         (IMG_B, None))
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.rollback",
                                                  detail__contains="dead: not taken").exists())

    def test_negative_control_a_read_alone_lets_the_late_post_land(self):
        """What marking it dead prevents: with a read alone ("not seen" taken as "not taken"), the late
        request lands after the hub undid: A runs with G(1) while the hub expects G(2)."""
        self.updated()
        self.sup.rollback_reply = "late"

        def read_only(op, app_id=None):
            out = supervisor.request("GET", f"/ops/{op}")
            return "refused" if out["outcome"] == "not_seen" else out["outcome"]

        with patch.object(supervisor, "settle_op", read_only), self.assertRaises(supervisor.SupervisorError):
            services.rollback("hello")
        self.assertEqual(self.sup.late().status_code, 200)
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        self.assertEqual(self.state(), (G(2), None, False))  # the bug: the hub pairs G(2) with what runs A

    def test_a_lost_rebuild_put_never_seen_puts_the_mint_back(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_B)
        self.sup.lost_put = lambda: None  # times out before the supervisor saw it
        with self.assertRaises(supervisor.SupervisorUnavailable):
            services.update_build("hello")
        self.assertEqual(self.state(), (G(1), None, False))
        self.assertEqual(list(self.sup.ops.values()), ["dead"])

    def test_a_lost_rebuild_put_that_was_applied_keeps_the_mint(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector()
        self.sup.offer(image=IMG_B)
        self.sup.drop_reply = True
        services.update_build("hello")
        self.assertEqual(tokens.image_of("hello", self.row().generation), IMG_B)
        self.assertEqual(list(self.sup.ops.values()), ["applied"])


class StagePendingTests(PairedTestCase):
    """The supervisor refuses a version change while another build is staged (409 stage_pending): a
    definite refusal, so the attempt's mint is put back and the record stays on what runs."""

    def test_a_version_change_while_a_stage_is_pending_changes_nothing(self):
        self.publish(version("1.1.0", image=IMG_B), version("1.0.0", image=IMG_A))
        self.sup.catalog = {"1.1.0": IMG_B}
        self.connector()
        self.sup.stage = "1.0.5"  # B' is staged and not settled yet
        with self.assertRaises(supervisor.Conflict) as ctx:
            services.update_to("hello", "1.1.0")
        self.assertEqual(ctx.exception.kind, "stage_pending")
        row = self.row()
        self.assertEqual((row.version, row.generation, row.previous_generation, row.settings_pending),
                         ("1.0.0", G(1), None, False))
        self.assertEqual(self.issued(), [(G(1), IMG_A), (G(2), IMG_B)])  # minted once, never handed out

    def test_negative_control_without_the_refusal_rule_the_mint_stays(self):
        self.publish(version("1.1.0", image=IMG_B), version("1.0.0", image=IMG_A))
        self.sup.catalog = {"1.1.0": IMG_B}
        self.connector()
        self.sup.stage = "1.0.5"
        with patch.object(services, "_not_taken", lambda exc, op, app_id: False), \
                self.assertRaises(supervisor.Conflict):
            services.update_to("hello", "1.1.0")
        self.assertEqual(self.state(), (G(2), G(1), True))  # the bug: B's generation pending while A runs


class CrashBetweenSaveAndPutTests(PairedTestCase):
    """A crash after the hub's row took the new version (and B's mint) but before its PUT: the
    supervisor still runs 1.0.0 on A. The next sync's token write names B and is refused; the token is
    re-paired with what runs, whatever version the row says."""

    def crashed(self):
        self.connector(image=IMG_A)
        # verified against A (its manifest), then the crash: the row took 1.1.0 and B's mint, no PUT
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0", manifest_image=IMG_A)
        with leases.fence():
            row = services._lock_identity(self.row().pk)
            tokens.switch_generation(row, tokens.next_generation("hello", row.generation, image=IMG_B))
        self.assertEqual(self.sup.state["hello"]["installed_version"], "1.0.0")

    def test_the_token_is_re_paired_with_the_running_build(self):
        self.crashed()
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        sent = [b for b in self.sup.puts() if b.get("mode") == "settings"][-1]
        self.assertEqual((sent["expect_image"], sent["generation"]), (IMG_A, G(1)))
        self.assertEqual(self.state(), (G(1), None, False))
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(self.row()))

    def test_the_row_takes_the_running_version_with_the_token(self):
        """The re-pair puts the row's version on what runs too (one transaction with the token), so the
        build is admitted again: ``admitted_now`` names A, as an appliance dispatch needs."""
        self.crashed()
        self.assertIsNone(bindings.admitted_now(self.row()))  # crashed: 1.1.0 on record, A runs: held
        services.backfill_auto_update()
        row = self.row()
        self.assertEqual(row.version, "1.0.0")
        self.assertEqual(bindings.admitted_now(row), IMG_A)
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.version",
                                                  detail__contains="1.1.0 → 1.0.0").exists())

    def test_a_row_ahead_whose_token_already_matches_is_reconciled_too(self):
        self.connector(image=IMG_A)
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0")
        self.assertFalse(services._rebase_token(self.row()))  # nothing re-paired ...
        self.assertEqual(self.row().version, "1.0.0")         # ... but the row is on what runs

    def test_negative_control_the_version_filter_holds_it_forever(self):
        self.crashed()
        real = remote.running_build

        def filtered(install):  # what runs only if it is the row's version (1.1.0: never)
            image, ver = real(install)
            return (image, ver) if ver == install.version else (None, None)

        with patch.object(remote, "running_build", filtered):
            services.backfill_auto_update()
        self.assertEqual(self.state(), (G(2), G(1), True))  # the bug: B's token stays pending, A held
        self.assertEqual(self.row().version, "1.1.0")
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.pairing").exists())

    def test_negative_control_without_the_version_reconcile_dispatch_stays_held(self):
        self.crashed()
        # Re-pair the token only (the round-25 behaviour): the row stays ahead and the build unadmitted.
        with leases.fence():
            row = services._lock_identity(self.row().pk)
            tokens.switch_generation(row, row.previous_generation, pending=False)
        self.assertEqual(self.row().version, "1.1.0")
        self.assertIsNone(bindings.admitted_now(self.row()))  # the bug: A runs and is never dispatched to


class Crash(BaseException):
    """The hub process dies here (nothing after it runs: no except, no settle)."""


class OpJournalTests(PairedTestCase):
    """The op fence survives a hub restart: every image-changing request is on the hub's journal
    (``PendingOp``, committed) before it is sent, and anything that re-pairs the app's token settles
    every outstanding operation first (asked; marked dead if never seen), holding while one can't be.
    So a request still on its way when the hub died is refused when it arrives, and the token stays
    paired with the build that runs."""

    publish_from = RollbackProofTests.publish_from

    def rebuild_lost_then_crash(self):
        """A rebuild to B is sent; its reply is lost while the request itself is still on its way; the
        hub dies before it settles anything (no tombstone). Then the hub restarts (its lease is gone)."""
        self.publish(version("1.0.0", image=IMG_B))
        self.connector(image=IMG_A)
        self.sup.offer(image=IMG_B)
        self.sup.hold_put = True
        with patch.object(services, "_not_taken", side_effect=Crash), self.assertRaises(Crash):
            services.update_build("hello")
        AppLease.objects.all().delete()  # restart
        self.assertEqual(list(PendingOp.objects.values_list("app_id", "kind", "image")), [("hello", "rebuild", IMG_B)])
        self.assertEqual(self.state(), (G(2), G(1), True))  # B's mint pending; A runs
        self.assertEqual(self.sup.ops, {})  # the supervisor never saw it (yet)

    def test_a_restart_before_the_tombstone_and_a_sync_that_overtakes_the_late_put(self):
        self.rebuild_lost_then_crash()
        op = PendingOp.objects.get().op
        self.assertEqual(services.backfill_auto_update(), ["hello"])  # B's token refused, re-paired to A
        self.assertEqual(self.sup.ops[op], "dead")  # settled first: never seen, marked dead
        self.assertFalse(PendingOp.objects.exists())
        late = self.sup.late()
        self.assertEqual((late.status_code, late.json()["kind"]), (409, "op_dead"))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        row = self.row()
        self.assertEqual(self.state(), (G(1), None, False))
        self.assertEqual(tokens.image_of("hello", row.generation), IMG_A)
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(row))

    def test_negative_control_a_rebase_that_doesnt_settle_lets_the_late_put_land(self):
        self.rebuild_lost_then_crash()
        with patch.object(oplog, "settle", lambda app_id: True):
            services.backfill_auto_update()
        self.assertEqual(self.state(), (G(1), None, False))  # re-paired to A ...
        self.assertEqual(self.sup.late().status_code, 202)   # ... and then B lands anyway
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertNotEqual(tokens.image_of("hello", self.row().generation), IMG_B)  # the bug: B with A's token

    def test_a_supervisor_that_cant_be_asked_holds(self):
        self.rebuild_lost_then_crash()
        self.sup.ops_route = False  # GET /ops: a generic 404 (can't be asked)
        with patch.object(supervisor, "OP_POLL", 0):
            self.assertEqual(services.backfill_auto_update(), [])
        self.assertEqual(self.state(), (G(2), G(1), True))  # nothing re-paired
        self.assertTrue(PendingOp.objects.exists())
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.pairing").exists())
        self.sup.ops_route = True
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.state(), (G(1), None, False))

    def test_a_rollback_settles_first_and_holds_while_it_cant(self):
        self.rebuild_lost_then_crash()
        self.sup.state["hello"].update(previous_image=IMG_C, rollback_available=True)
        self.sup.ops_route = False
        with patch.object(supervisor, "OP_POLL", 0), self.assertRaises(services.OutcomeUnknown):
            services.rollback("hello")
        self.assertFalse([r for r in self.sup.requests if r.url.path.endswith("/rollback")])  # never sent
        self.assertTrue(PendingOp.objects.filter(kind="rebuild").exists())

    def test_an_applied_operation_is_settled_and_comes_off(self):
        self.publish(version("1.0.0", image=IMG_B))
        self.connector(image=IMG_A)
        op = oplog.begin("hello", "rebuild", IMG_B, G(2))
        self.sup.ops[op] = "applied"
        self.assertTrue(oplog.settle("hello"))
        self.assertFalse(PendingOp.objects.exists())

    def test_every_finished_request_comes_off_the_journal(self):
        RollbackProofTests.updated(self)
        services.rollback("hello")
        self.assertFalse(PendingOp.objects.exists())

    def test_op_replayed_is_never_a_refusal(self):
        """409 ``op_replayed``: the original request's outcome counts (here: applied)."""
        self.connector(image=IMG_A)
        op = oplog.begin("hello", "rebuild", IMG_B, G(1))
        self.sup.ops[op] = "applied"
        with self.assertRaises(supervisor.OpReplayed) as ctx:
            services._send(self.row(), supervisor.INSTALL, expect_image=IMG_A, op=op)
        exc = ctx.exception
        self.assertIsInstance(exc, supervisor.SupervisorNoReply)
        self.assertFalse(services._definitely_not_taken(exc))
        self.assertIs(services._not_taken(exc, op, "hello"), False)  # applied: nothing undone
        self.assertFalse(PendingOp.objects.exists())  # final: off the journal

    def test_an_unjournaled_image_changing_request_is_never_sent(self):
        self.connector(image=IMG_A)
        before = len(self.sup.puts())
        with self.assertRaises(supervisor.NotSent):
            services._send(self.row(), supervisor.INSTALL, expect_image=IMG_A, op=supervisor.new_op())
        with self.assertRaises(supervisor.NotSent):
            services._send(self.row(), supervisor.INSTALL, expect_image=IMG_A)
        self.assertEqual(len(self.sup.puts()), before)

    def test_a_settings_write_needs_no_journal(self):
        self.connector(image=IMG_A)
        services._send(self.row(), supervisor.SETTINGS)
        self.assertEqual(self.sup.puts()[-1]["mode"], "settings")

    def test_begin_refuses_inside_a_transaction(self):
        with transaction.atomic(), self.assertRaises(oplog.NotOutside):
            oplog.begin("hello", "rebuild")
        self.assertFalse(PendingOp.objects.exists())


class AdmissionSettlesFirstTests(PairedTestCase):
    """Admission re-pairs a token too (``bindings.admit_running``): it settles every journaled operation
    of the app first (``oplog.settle``, the same settle-before-re-pair point as ``_rebase_token`` and a
    rollback) and holds while one can't be. So a request still on its way when the hub died is refused
    when it arrives, even when admission is the first thing to run after the restart."""

    publish_from = RollbackProofTests.publish_from

    def restarted_with_b_in_flight(self):
        OpJournalTests.rebuild_lost_then_crash(self)
        # After the restart the first verified fetch sees A running: admission would re-pair to it.
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_A)
        return PendingOp.objects.get().op

    def test_admission_first_settles_and_the_late_put_is_refused(self):
        op = self.restarted_with_b_in_flight()
        self.assertEqual(bindings.admit_running(self.row()), bindings.RETOKENED)
        self.assertEqual(self.sup.ops[op], "dead")  # settled before the re-pair
        self.assertFalse(PendingOp.objects.exists())
        late = self.sup.late()
        self.assertEqual((late.status_code, late.json()["kind"]), (409, "op_dead"))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)
        row = self.row()
        self.assertEqual(self.state(), (G(1), G(2), True))  # back on A's generation (B's until A is seen)
        self.assertEqual(tokens.image_of("hello", row.generation), IMG_A)
        self.assertEqual(self.sup.apps["hello"]["token"], tokens.token_for(row))

    def test_admission_holds_while_the_operation_cant_be_settled(self):
        self.restarted_with_b_in_flight()
        self.sup.ops_route = False  # GET /ops: can't be asked
        with patch.object(supervisor, "OP_POLL", 0):
            self.assertEqual(bindings.admit_running(self.row()), bindings.HELD)
        self.assertEqual(self.state(), (G(2), G(1), True))  # nothing re-paired
        self.assertTrue(PendingOp.objects.exists())

    def test_negative_control_admission_that_doesnt_settle_lets_the_late_put_land(self):
        self.restarted_with_b_in_flight()
        with patch.object(oplog, "settle", lambda app_id: True):
            self.assertEqual(bindings.admit_running(self.row()), bindings.RETOKENED)
        self.assertEqual(self.state()[0], G(1))  # re-paired to A ...
        self.assertEqual(self.sup.late().status_code, 202)   # ... and then B lands anyway
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        self.assertNotEqual(tokens.image_of("hello", self.row().generation), IMG_B)  # the bug: B with A's token


class AppliedRollbackFollowedTests(PairedTestCase):
    """The supervisor applied a cross-version rollback (1.1.0 on B back to 1.0.0 on A) and the hub
    stopped before it followed it (``_follow_live``): its row still says 1.1.0, so no manifest of A can
    be verified (the fetch reads the row's version) and no appliance call goes to it. Whatever finds out
    first puts the row on what runs: settling the applied operation from the journal (``oplog.settle``),
    or the startup backfill even when the token already matches."""

    def on_b_with_a_before(self):
        self.publish(version("1.0.0", image=IMG_A), version("1.1.0", image=IMG_B))
        self.connector(version_="1.0.0", image=IMG_A)
        self.sup.catalog = {"1.1.0": IMG_B}
        services.update_to("hello", "1.1.0")
        AppLease.objects.all().delete()
        AppInstall.objects.filter(app_id="hello").update(manifest_image=IMG_B)
        bindings.admit_running(self.row())
        tokens.authenticate(tokens.token_for(self.row()))
        row = self.row()
        self.assertEqual((row.version, row.admitted_image, self.state()), ("1.1.0", IMG_B, (G(2), None, False)))
        self.sup.state["hello"].update(previous_image=IMG_A, rollback_available=True)
        real = self.sup._rollback

        def cross_version(request):  # bdh-supervisor's rollback restores the previous VERSION too
            resp = real(request)
            if resp.status_code < 300:
                self.sup.state["hello"]["installed_version"] = "1.0.0"
                self.sup.apps["hello"]["version"] = "1.0.0"
                resp = httpx.Response(200, json=self.sup.view("hello"))
            return resp

        self.sup._rollback = cross_version

    def verified_fetch(self):
        """What remote.fetch_manifest verifies: what runs for the ROW's version (else Unverified)."""
        row = self.row()
        live = remote.running_image(row)
        if not live:
            raise remote.Unverified("hello manifest: not verified against the running image")
        AppInstall.objects.filter(pk=row.pk).update(manifest_image=live)

    def dispatched(self):
        """After recovery: verified, admitted, and an appliance call goes to A."""
        self.verified_fetch()
        AppLease.objects.all().delete()
        bindings.admit_running(self.row())
        self.assertEqual(bindings.admitted_now(self.row()), IMG_A)
        status, _, _, image, _ = supervisor.dispatch("hello", IMG_A, "GET", "/_bdh/manifest", {}, b"", 5)
        self.assertEqual((status, image), (200, IMG_A))

    def applied_then_crash(self):
        """The rollback's reply is lost and the hub dies before it settles; the request lands after."""
        self.on_b_with_a_before()
        self.sup.rollback_reply = "late"
        with patch.object(services, "_settled", side_effect=Crash), self.assertRaises(Crash):
            services.rollback("hello")
        self.assertEqual(self.sup.late().status_code, 200)  # applied: A on 1.0.0
        AppLease.objects.all().delete()  # restart
        self.assertEqual((self.sup.state["hello"]["installed_version"], self.sup.state["hello"]["image"]),
                         ("1.0.0", IMG_A))
        self.assertEqual(self.row().version, "1.1.0")
        self.assertEqual(PendingOp.objects.get().kind, "rollback")

    def test_settling_an_applied_operation_puts_the_row_on_what_runs(self):
        self.applied_then_crash()
        self.assertTrue(oplog.settle("hello"))
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.row().version, "1.0.0")
        self.assertTrue(AuditEntry.objects.filter(app_id="hello", op="apps.version",
                                                  detail__contains="1.1.0 → 1.0.0").exists())
        self.dispatched()

    def test_an_applied_operation_stays_while_what_runs_cant_be_told(self):
        self.applied_then_crash()
        self.sup.state_unknown = True
        self.assertFalse(oplog.settle("hello"))
        self.assertTrue(PendingOp.objects.exists())  # not off the journal unfollowed
        self.assertEqual(self.row().version, "1.1.0")
        self.sup.state_unknown = False
        self.assertTrue(oplog.settle("hello"))
        self.assertEqual(self.row().version, "1.0.0")

    def test_the_startup_backfill_follows_it_too(self):
        self.applied_then_crash()
        services.backfill_auto_update()
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.row().version, "1.0.0")
        self.dispatched()

    def test_negative_control_an_applied_operation_settled_without_following(self):
        self.applied_then_crash()
        with patch.object(services, "_version_follows", lambda row, live_version: False):
            self.assertTrue(oplog.settle("hello"))
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.row().version, "1.1.0")  # the bug: off the journal, row never follows
        with self.assertRaises(remote.Unverified):
            self.verified_fetch()  # A runs and is never verified, admitted or dispatched to
        self.assertIsNone(bindings.admitted_now(self.row()))

    def test_a_backfill_reconciles_a_row_whose_token_already_matches(self):
        """The reply came (the journal is empty), the hub died before _follow_live: the startup backfill
        follows the live version though nothing else needs sending."""
        self.on_b_with_a_before()
        with patch.object(services, "_follow_live", side_effect=Crash), self.assertRaises(Crash):
            services.rollback("hello")
        AppLease.objects.all().delete()  # restart
        # Applied, not followed: still on the journal (round 28: off it only with the follow).
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["rollback"])
        self.assertEqual(self.row().version, "1.1.0")
        services.backfill_auto_update()  # sends the pending token (A's generation) ...
        AppLease.objects.all().delete()
        tokens.authenticate(tokens.token_for(self.row()))
        self.assertEqual(self.state(), (G(1), None, False))
        # ... and with nothing left to send, a row still behind is reconciled all the same.
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0")
        self.assertEqual(services.backfill_auto_update(), [])
        self.assertEqual(self.row().version, "1.0.0")
        self.dispatched()

    def test_negative_control_a_backfill_that_skips_a_matching_token_leaves_it_held(self):
        self.on_b_with_a_before()
        with patch.object(services, "_follow_live", side_effect=Crash), self.assertRaises(Crash):
            services.rollback("hello")
        AppLease.objects.all().delete()
        services.backfill_auto_update()
        AppLease.objects.all().delete()
        tokens.authenticate(tokens.token_for(self.row()))
        AppInstall.objects.filter(app_id="hello").update(version="1.1.0")
        with patch.object(services, "_version_follows", lambda row, live_version: False):
            services.backfill_auto_update()
        self.assertEqual(self.row().version, "1.1.0")
        self.assertIsNone(bindings.admitted_now(self.row()))  # the bug: A runs, held for good


class AppliedCloseTests(PairedTestCase):
    """An applied operation comes off the journal only in the transaction that puts the row on the version
    installed (``services.close_applied``), on every path: the inline settle of an ambiguous reply, a
    successful reply, and ``oplog.settle``. When what is installed can't be read it stays (OutcomeUnknown)
    and the next settle follows it and takes it off."""

    on_b_with_a_before = AppliedRollbackFollowedTests.on_b_with_a_before
    verified_fetch = AppliedRollbackFollowedTests.verified_fetch
    dispatched = AppliedRollbackFollowedTests.dispatched

    def recovered(self):
        AppLease.objects.all().delete()  # restart
        self.sup.state_unknown = False
        self.assertTrue(oplog.settle("hello"))
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.row().version, "1.0.0")
        self.dispatched()

    def test_an_inline_settle_keeps_an_applied_operation_when_the_live_read_fails(self):
        """An ambiguous reply (500, applied), then a 503 on the read of what is installed: the operation
        stays on the journal and the rollback says OutcomeUnknown; the next settle follows it."""
        self.on_b_with_a_before()
        self.sup.rollback_reply = "500 taken"
        real = self.sup._rollback

        def then_unreadable(request):
            resp = real(request)
            self.sup.state["hello"]["installed_version"] = "1.0.0"
            self.sup.apps["hello"]["version"] = "1.0.0"
            self.sup.state_unknown = True
            return resp

        self.sup._rollback = then_unreadable
        with self.assertRaises(services.OutcomeUnknown):
            services.rollback("hello")
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["rollback"])
        self.assertEqual(self.row().version, "1.1.0")
        self.assertFalse(oplog.settle("hello"))  # still unreadable: held, kept
        self.assertTrue(PendingOp.objects.exists())
        self.recovered()

    def test_a_successful_reply_stays_on_the_journal_until_the_row_follows(self):
        self.on_b_with_a_before()
        with patch.object(services, "_version_follows", side_effect=Crash), self.assertRaises(Crash):
            services.rollback("hello")
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["rollback"])
        self.assertEqual(self.row().version, "1.1.0")
        self.recovered()

    def test_an_updates_operation_comes_off_with_its_follow(self):
        self.publish(version("1.0.0", image=IMG_A), version("1.1.0", image=IMG_B))
        self.connector(version_="1.0.0", image=IMG_A)
        self.sup.catalog = {"1.1.0": IMG_B}
        with patch.object(services, "_finish", side_effect=Crash), self.assertRaises(Crash):
            services.update_to("hello", "1.1.0")
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["update"])
        AppLease.objects.all().delete()
        self.assertTrue(oplog.settle("hello"))
        self.assertFalse(PendingOp.objects.exists())
        self.assertEqual(self.row().version, "1.1.0")
        self.sup.catalog["1.0.0"] = IMG_A
        services.update_to("hello", "1.0.0")
        self.assertFalse(PendingOp.objects.exists())  # followed by _finish: off the journal with it
        self.assertEqual(self.row().version, "1.0.0")

    def test_negative_control_off_the_journal_at_the_reply(self):
        """The old order (off the journal when the reply comes, the follow after): a crash in between
        leaves nothing to settle, the row on 1.1.0 and A never admitted."""
        self.on_b_with_a_before()

        def old_close(app_id, ops=(), view=None, record=None):
            for o in ops:
                oplog.finish(o)
            raise Crash

        with patch.object(services, "close_applied", old_close), self.assertRaises(Crash):
            services.rollback("hello")
        AppLease.objects.all().delete()
        self.assertTrue(oplog.settle("hello"))
        self.assertEqual(self.row().version, "1.1.0")
        with self.assertRaises(remote.Unverified):
            self.verified_fetch()
        self.assertIsNone(bindings.admitted_now(self.row()))


class AppliedUpdateNotRestoredTests(PairedTestCase):
    """A failed update puts its source back only on a definite non-application (``services._source_stays``):
    an update the supervisor finished, whose reply was lost and which settles as ``applied``, has its row on
    the new version already (``close_applied``); putting the old one back would name a build that doesn't run."""

    verified_fetch = AppliedRollbackFollowedTests.verified_fetch

    def updated_reply_lost(self):
        self.publish(version("1.0.0", image=IMG_A), version("1.1.0", image=IMG_B))
        self.connector(version_="1.0.0", image=IMG_A)
        self.sup.catalog = {"1.1.0": IMG_B}
        real = self.sup._put

        def finished_reply_lost(request):
            resp = real(request)
            if json.loads(request.content).get("mode", "install") == "install" and resp.status_code < 300:
                raise httpx.ReadTimeout("reply lost", request=request)
            return resp

        self.sup._put = finished_reply_lost
        with self.assertRaises(Exception):
            services.update_to("hello", "1.1.0")
        self.sup._put = real
        self.assertEqual(list(self.sup.ops.values()), ["applied"])
        self.assertEqual((self.sup.state["hello"]["image"], self.sup.apps["hello"]["version"]), (IMG_B, "1.1.0"))

    def back_to_1_0_0(self):
        return [b for b in self.sup.puts() if b.get("mode", "install") == "install" and b.get("version") == "1.0.0"]

    def test_an_update_applied_with_its_reply_lost_stays_on_the_new_version(self):
        self.updated_reply_lost()
        self.assertEqual(self.row().version, "1.1.0")
        self.assertEqual(self.back_to_1_0_0(), [])  # no restore sent
        self.assertFalse(PendingOp.objects.exists())  # followed: off the journal with the row on 1.1.0
        # The request's own row write rolled back with it (the fence); the reconcile put the row on 1.1.0.
        self.assertEqual(list(AuditEntry.objects.filter(app_id="hello", op="apps.version").values_list("detail", flat=True)),
                         ["version 1.0.0 → 1.1.0: the version that runs"])
        AppLease.objects.all().delete()
        self.verified_fetch()
        bindings.admit_running(self.row())
        tokens.authenticate(tokens.token_for(self.row()))
        self.assertEqual(bindings.admitted_now(self.row()), IMG_B)
        status, _, _, image, _ = supervisor.dispatch("hello", IMG_B, "GET", "/_bdh/manifest", {}, b"", 5)
        self.assertEqual((status, image), (200, IMG_B))

    def test_an_update_refused_after_a_lost_reply_is_still_restored(self):
        """The other side of the one decision: the supervisor's record says the request was refused."""
        self.publish(version("1.0.0", image=IMG_A), version("1.1.0", image=IMG_B))
        self.connector(version_="1.0.0", image=IMG_A)
        self.sup.catalog = {"1.1.0": IMG_B}
        real = self.sup._put

        def refused_reply_lost(request):
            if json.loads(request.content).get("mode", "install") == "install":
                self.sup.ops[json.loads(request.content)["op"]] = "refused"
                raise httpx.ReadTimeout("reply lost before it was taken", request=request)
            return real(request)

        self.sup._put = refused_reply_lost
        with self.assertRaises(Exception):
            services.update_to("hello", "1.1.0")
        self.assertEqual(self.row().version, "1.0.0")
        self.assertEqual(self.state(), (G(1), None, False))  # the mint put back
        self.assertFalse(PendingOp.objects.exists())

    def test_negative_control_restoring_whatever_the_outcome(self):
        """The old order: the source put back on every request error, applied or not."""
        with patch.object(services, "_source_stays",
                          lambda exc, op, app_id: services._not_taken(exc, op, app_id) or True), \
                patch.object(services, "_undo_mint", lambda record, before, **kw: None):
            self.updated_reply_lost()
        self.assertEqual(self.row().version, "1.0.0")  # the bug: the row names A while B runs
        AppLease.objects.all().delete()
        with self.assertRaises(remote.Unverified):
            self.verified_fetch()
        self.assertIsNone(bindings.admitted_now(self.row()))


class OpHeldTests(PairedTestCase):
    """A hub-paired app's image change (a connector's rollback, update or rebuild) goes only to a
    supervisor that keeps operation outcomes (``paired_builds`` >= 3): with no operation id a lost reply
    could never be settled. At levels 1 and 2 nothing is sent (``supervisor.OpHeld``) and the operation
    stays on the journal until a supervisor that keeps outcomes settles it."""

    publish_from = RollbackProofTests.publish_from

    def at(self, level):
        self.sup.paired = level
        supervisor.forget_capabilities()

    def rollbacks(self):
        return [r for r in self.sup.requests if r.method == "POST" and r.url.path.endswith("/rollback")]

    def test_a_connectors_rollback_is_never_sent_at_level_1(self):
        self.rollback_held(1)

    def test_a_connectors_rollback_is_never_sent_at_level_2(self):
        self.rollback_held(2)

    def rollback_held(self, level):
        RollbackProofTests.updated(self)
        AppLease.objects.all().delete()
        self.at(level)
        with self.assertRaises(supervisor.OpHeld):
            services.rollback("hello")
        self.assertEqual(self.rollbacks(), [])
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["rollback"])
        self.assertEqual(self.state(), (G(2), None, False))  # the attempt's generation put back
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)
        # Settled once a supervisor that keeps outcomes can be asked: never seen, marked dead.
        self.at(supervisor.PAIRED_CONNECTORS)
        op = PendingOp.objects.get().op
        self.assertTrue(oplog.settle("hello"))
        self.assertEqual(self.sup.ops[op], "dead")
        self.assertFalse(PendingOp.objects.exists())

    def test_a_connectors_rebuild_and_update_are_never_sent_at_level_1(self):
        self.rebuild_held(1)

    def test_a_connectors_rebuild_and_update_are_never_sent_at_level_2(self):
        self.rebuild_held(2)

    def rebuild_held(self, level):
        self.publish(version("1.1.0", image=IMG_C), version("1.0.0", image=IMG_B))
        self.sup.catalog = {"1.1.0": IMG_C}
        self.connector(image=IMG_A)
        self.sup.offer(image=IMG_B)
        before = len(self.sup.puts())
        self.at(level)
        with self.assertRaises(supervisor.OpHeld):
            services.update_build("hello")
        AppLease.objects.all().delete()
        with self.assertRaises(supervisor.OpHeld):
            services.update_to("hello", "1.1.0")
        self.assertEqual([b for b in self.sup.puts()[before:] if b.get("mode") != "settings"], [])
        self.assertEqual(sorted(PendingOp.objects.values_list("kind", flat=True)), ["rebuild", "update"])
        self.assertEqual(self.state(), (G(1), None, False))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_A)

    def ordinary_now(self, previous=None):
        """``hello`` runs an ordinary build (B) and its previous build (A) is listed as ``previous``
        (catalog permissions; None: the catalog doesn't list A at all)."""
        RollbackProofTests.updated(self)
        AppInstall.objects.filter(app_id="hello").update(manifest={"id": "hello", "version": "1.0.0"})
        if previous is not None:
            self.publish_from("acme", version("1.0.0", image=IMG_A, permissions=previous))
        AppLease.objects.all().delete()
        self.assertFalse(services.hub_builds(self.row()))

    def held_with_nothing_sent(self, level):
        self.at(level)
        with self.assertRaises(supervisor.OpHeld):
            services.rollback("hello")
        self.assertEqual(self.rollbacks(), [])
        self.assertEqual(list(PendingOp.objects.values_list("kind", flat=True)), ["rollback"])
        self.assertEqual(self.state(), (G(2), None, False))
        self.assertEqual(self.sup.state["hello"]["image"], IMG_B)

    def test_an_ordinary_apps_rollback_to_an_ordinary_build_at_level_1_is_unchanged(self):
        self.ordinary_now(previous=["alerts"])
        self.at(1)
        services.rollback("hello")
        self.assertEqual(len(self.rollbacks()), 1)
        self.assertNotIn("op", json.loads(self.rollbacks()[0].content))
        self.assertFalse(PendingOp.objects.exists())

    def test_restoring_a_connectors_build_from_an_ordinary_one_is_never_sent_at_level_1(self):
        self.ordinary_now(previous=["appliances.report"])
        self.held_with_nothing_sent(1)

    def test_restoring_a_connectors_build_from_an_ordinary_one_is_never_sent_at_level_2(self):
        self.ordinary_now(previous=["appliances.report"])
        self.held_with_nothing_sent(2)

    def test_a_rollback_target_the_catalog_cant_classify_counts_as_a_connector(self):
        self.ordinary_now(previous=None)  # A isn't listed: fail closed
        self.held_with_nothing_sent(1)

    def same_version_other_digest(self):
        """The catalog lists an ORDINARY build at the target's version (1.0.0), but with another digest
        (IMG_C); the build the rollback restores (IMG_A) is listed by no digest."""
        self.ordinary_now(previous=None)
        self.publish_from("acme", version("1.0.0", image=IMG_C, permissions=["alerts"]))
        self.sup.state["hello"]["previous_version"] = "1.0.0"
        self.assertIsNone(catalog.by_image("hello", IMG_A))

    def test_a_rollback_target_listed_only_by_its_version_is_held_at_level_1(self):
        self.same_version_other_digest()
        self.held_with_nothing_sent(1)

    def test_a_rollback_target_listed_only_by_its_version_is_held_at_level_2(self):
        self.same_version_other_digest()
        self.held_with_nothing_sent(2)

    def test_negative_control_classifying_the_target_by_version(self):
        self.same_version_other_digest()
        self.at(1)
        real = services.rollback_paired

        def by_version_too(install, view):
            if services.hub_builds(install):
                return True
            if catalog.by_image(install.app_id, view.get("previous_image") or "") is None:
                entry = catalog.find(install.app_id, view.get("previous_version"))
                return grants.APPLIANCES_REPORT in services.requested(entry)["permissions"]
            return real(install, view)

        with patch.object(services, "rollback_paired", by_version_too):
            services.rollback("hello")
        self.assertEqual(len(self.rollbacks()), 1)  # the bug: an unclassified build restored with no op
        self.assertNotIn("op", json.loads(self.rollbacks()[0].content))

    def leaving_a_connector(self, level):
        """The reverse direction: a connector runs now; the build it goes back to is listed as ordinary."""
        RollbackProofTests.updated(self)
        self.publish_from("acme", version("1.0.0", image=IMG_A, permissions=["alerts"]))
        AppLease.objects.all().delete()
        self.assertTrue(services.hub_builds(self.row()))
        self.held_with_nothing_sent(level)

    def test_leaving_a_connectors_build_for_an_ordinary_one_is_never_sent_at_level_1(self):
        self.leaving_a_connector(1)

    def test_leaving_a_connectors_build_for_an_ordinary_one_is_never_sent_at_level_2(self):
        self.leaving_a_connector(2)

    def test_negative_control_a_gate_on_the_current_build_alone_sends_the_connectors_restore(self):
        self.ordinary_now(previous=["appliances.report"])
        self.at(1)
        with patch.object(services, "rollback_paired", lambda install, view: services.hub_builds(install)):
            services.rollback("hello")
        self.assertEqual(len(self.rollbacks()), 1)
        self.assertNotIn("op", json.loads(self.rollbacks()[0].content))  # the bug: a connector restored unsettleable

    def test_negative_control_without_the_gate_a_connectors_rollback_goes_out_with_no_op(self):
        RollbackProofTests.updated(self)
        AppLease.objects.all().delete()
        self.at(2)
        real = supervisor._with_op
        with patch.object(supervisor, "_with_op",
                          lambda body, op, changing, app_id, paired=False, caps=None: real(body, op, changing, app_id)):
            services.rollback("hello")
        self.assertEqual(len(self.rollbacks()), 1)
        self.assertNotIn("op", json.loads(self.rollbacks()[0].content))  # the bug: a reply lost is never settled


class UnpairedViewTests(PairedTestCase):
    """The supervisor's start gate refused a connector (``paired`` False in its view): the next sync
    re-pairs it with a settings write naming the build and its generation."""

    def test_an_unpaired_connector_is_synced(self):
        self.connector(image=IMG_A)
        services.backfill_auto_update()
        self.assertEqual(services.backfill_auto_update(), [])  # in sync: nothing to send
        self.sup.state["hello"]["paired"] = False
        self.assertEqual(services.backfill_auto_update(), ["hello"])
        sent = self.sup.puts()[-1]
        self.assertEqual((sent["mode"], sent["expect_image"], sent["generation"]), ("settings", IMG_A, G(1)))
