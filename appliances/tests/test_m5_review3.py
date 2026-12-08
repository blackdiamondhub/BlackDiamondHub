"""M5 H1 review round 2c: install state never changes authority.

The effective contract of a retained binding (schema, sensitivity, every cap) is always the last admitted
one, for every consumer: reads, history, the view, commands, the guest filter and admission. A connector
that isn't running (disabled, stopped, failed, mid-update, a held rebuild) is fenced separately: it can't
push, register or execute, and a command to its appliances is refused with the fence reason
(``bindings.fence``), never re-evaluated under a looser contract.

Reviewer's builder repro: a guest-shared app with ``appliances.read:*`` got 404 for a sensitive feeder
before ``broker_app --disable`` and 200, with the saved feeding timestamp, after: the live lookup dropped
the extension of a disabled connector, so the appliance fell back to its normal-sensitivity base.
"""
import inspect
from io import StringIO
from unittest import mock

from bdh_sdk.appliance_contracts import NUM, Extension, SensorDef
from django.core.management import call_command
from django.utils import timezone

from appliances import bindings, registry
from appliances.control import access, common, consumer
from appliances.control.common import ACCEPTED, REFUSED
from appliances.models import Appliance, Binding, Command, CurrentValue
from broker import remote
from broker.models import AppInstall
from hub import guest_access
from hub_settings.models import GuestShares

from .base import TYPE
from .test_consumer import ConsumerBase, consumer_install
from .test_control import IMAGE
from .test_m5_registry import ext

EXT_ID = "rheem_hpwh.heater/1"
SENSITIVE = Extension(EXT_ID, "Heater", extends=TYPE, owner="rheem_hpwh", sensitivity="sensitive",
                      rate={"appliance_cap": "1/min"},
                      sensors={"rheem_hpwh_last_service": SensorDef(NUM)})
IMAGE_B = "ghcr.io/blackdiamondhub/rheem-hpwh@sha256:" + "d" * 64

WILD = ("appliances.read:*", "appliances.history:*")
NAMED = (f"appliances.control:{EXT_ID}", f"appliances.history:{EXT_ID}")

# The supervisor's view of the connector per install state (what ``guest_access.running_image`` parses),
# the row change that goes with it, and the fence reason a command to its appliance gets.
STATES = {
    "enabled": ({"status": "installed", "image": IMAGE}, {}, None),
    "disabled": ({"status": "installed", "image": IMAGE}, {"enabled": False}, "not_bound"),
    "stopped": ({"status": "stopped", "image": IMAGE}, {}, "not_ready"),
    "failed": ({"status": "failed", "image": IMAGE}, {}, "not_ready"),
    "mid_update": ({"status": "installed", "upgrade_stage": "pulling", "image": IMAGE},
                   {"pending_image": IMAGE_B, "pending_publisher": "blackdiamondhub"}, "not_ready"),
    "held_rebuild": ({"status": "installed", "image": IMAGE_B}, {"manifest_image": IMAGE_B}, "not_admitted"),
}


def connector_manifest(extensions):
    from broker.tests.base import manifest

    return manifest(id="rheem_hpwh", name="Rheem", kind="connector",
                    appliance_types=[TYPE] + [e.id for e in extensions], tiles=[], hooks=[], settings=[],
                    settings_pages=[], permissions=["appliances.report", "appliances.register"],
                    extensions=[ext(e) for e in extensions])


class _Sensitive(ConsumerBase):
    """The Rheem heater bound to a *sensitive* extension of ``water_heater/1`` the connector's admitted
    image declares (approved), with a saved reading of the extension's sensor; three consumer apps:
    ``wild`` (read/history ``*``), ``named`` (control/history on the extension) and ``gapp`` (read ``*``,
    on the guest list with the connector)."""

    databases = {"default", "history"}

    def setUp(self):
        super().setUp()
        m = connector_manifest([SENSITIVE])
        registry.record("rheem_hpwh", IMAGE, m)
        AppInstall.objects.filter(pk=self.install.pk).update(manifest=m)
        Binding.objects.filter(appliance=self.heater, until__isnull=True).update(contract=EXT_ID)
        CurrentValue.objects.update_or_create(appliance=self.heater, sensor="rheem_hpwh_last_service",
                                              defaults={"value": 1.7e9, "observed_at": timezone.now(),
                                                        "source": "esphome"})
        self.wild = consumer_install("wild", perms=WILD)
        self.named = consumer_install("named", perms=NAMED)
        self.gapp = consumer_install("gapp", perms=("appliances.read:*",))
        # the connector's appliance data shared with guests (M8 §2.5: its own opt-in, pk + verified publisher;
        # its app id on the guest list alone shares none of it)
        from appliances.bindings import trusted_publisher

        self.install.refresh_from_db()
        GuestShares.objects.update_or_create(pk=1, defaults={
            "apps": ["gapp", "rheem_hpwh"],
            "appliance_connectors": [[self.install.pk, trusted_publisher(self.install)]]})
        self.assertTrue(trusted_publisher(self.install))
        self.sup_view = dict(STATES["enabled"][0])
        p = mock.patch.object(remote, "live_image", side_effect=self._live)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch.object(remote, "running_image", side_effect=self._running)
        p.start()
        self.addCleanup(p.stop)
        p = mock.patch("appliance_history.store.series_values", return_value=[])
        p.start()
        self.addCleanup(p.stop)
        self.assertEqual(registry.contract_id_of(self.heater), EXT_ID)  # really on the extension
        self.assertFalse(access.normal(self.heater))

    # the supervisor: the connector per ``self.sup_view``, every other app on its admitted build
    def _image(self, install, any_version=False):
        row = AppInstall.objects.filter(pk=getattr(install, "pk", install)).first()
        if row is None:
            return None
        if row.app_id != "rheem_hpwh":
            return row.admitted_image or None
        return guest_access.running_image({"installed_version": row.version, **self.sup_view},
                                          None if any_version else row.version)

    def _live(self, install, fresh=False):
        return self._image(install)

    def _running(self, install, any_version=False):
        return self._image(install, any_version) if install.is_container else ""

    def enter(self, state):
        view, row, _fence = STATES[state]
        self.sup_view = dict(view)
        if state == "held_rebuild":
            row = {**row, "manifest": connector_manifest([])}  # a base-only rebuild, not admitted
        if row:
            AppInstall.objects.filter(pk=self.install.pk).update(**row)
        self.install.refresh_from_db()

    # the ops, as an outcome that says only what is authorized
    def outcome(self, op, payload, install):
        resp = self.call(op, payload, install)
        body = resp.json()
        if resp.status_code != 200:
            return (resp.status_code, body["error"]["code"])
        r = body["result"]
        if op == "state":
            return (200, [(a["key"], a.get("extends"), sorted(a["values"])) for a in r["appliances"]])
        return (200, r)

    def reads(self):
        # one window for every read in the test: history answers ``from`` = the window's start, so two reads
        # with their own ``now`` would differ by the clock alone
        if not hasattr(self, "_now"):
            self._now = timezone.now().timestamp()
        now = self._now
        hist = {"key": "heater", "sensor": "setpoint", "since": now - 3600, "until": now}
        out = {}
        for name in ("wild", "named", "gapp"):
            app = getattr(self, name)
            out[(name, "state")] = self.outcome("state", {"key": "heater"}, app)
            out[(name, "state_list")] = self.outcome("state", {}, app)
            out[(name, "history")] = self.outcome("history", hist, app)
            out[(name, "next_allowed")] = self.outcome("next_allowed", {"key": "heater", "control": "mode"}, app)
        a = Appliance.objects.get(pk=self.heater.pk)
        c = registry.get(a)
        out["view"] = (registry.contract_id_of(a), c.sensitivity, sorted(registry.sensors(a)), c.rate,
                       sorted(c.controls), access.normal(a), access.guest_target(a, access.shared_list()))
        return out

    def named_command(self, request_id):
        ticket = self.mint(request_id=request_id, install=self.named)
        return self.command(request_id=request_id, install=self.named, ticket=ticket)

    def wild_command(self, request_id):
        ticket = self.mint(request_id=request_id, install=self.wild)
        return self.command(request_id=request_id, install=self.wild, ticket=ticket)

    def final_reason(self, res):
        """The refusal a command ends with: at accept, or once dispatch ran; ("sent", "") if it was sent."""
        if res["state"] == REFUSED:
            return res["reason"]
        self.assertEqual(res["state"], ACCEPTED, res)
        before = len(self.transport.writes)
        self.dispatch(res)
        cmd = Command.objects.get(pk=res["command_id"])
        if len(self.transport.writes) > before:
            return "sent"
        return cmd.reason


class AuthorityMatrixTests(_Sensitive):
    """Install state × op: the outcome equals the enabled baseline in every cell, and a command is refused
    with the fence reason when the connector isn't running."""

    def enabled_outcomes(self):
        reads = self.reads()
        # what the enabled baseline is: sensitive, so "*" and the guest filter hide it; the named grant reads
        self.assertEqual(reads[("wild", "state")], (404, "not_found"))
        self.assertEqual(reads[("wild", "state_list")], (200, []))
        self.assertEqual(reads[("wild", "history")], (404, "not_found"))
        self.assertEqual(reads[("gapp", "state")], (404, "not_found"))
        self.assertEqual(reads[("named", "state")][0], 200)
        self.assertEqual(reads[("named", "state")][1][0][1], EXT_ID)
        self.assertIn("rheem_hpwh_last_service", reads[("named", "state")][1][0][2])
        self.assertEqual(reads["view"][1], "sensitive")
        self.assertEqual(reads["view"][3]["appliance_caps"], ["20/h", "1/min"])
        return reads

    def check(self, state):
        before = self.enabled_outcomes()
        self.enter(state)
        got = self.reads()
        for cell in before:
            with self.subTest(state=state, cell=cell):
                self.assertEqual(got[cell], before[cell])
        # a grant that doesn't cover it is refused for that reason in every state
        self.assertEqual(self.wild_command(f"w-{state}")["reason"], "not_granted")
        # the named grant: sent while the connector runs, else refused with the fence reason, nothing sent
        expected = STATES[state][2]
        self.assertEqual(bindings.fence(self.install), expected)
        reason = self.final_reason(self.named_command(f"n-{state}"))
        self.assertEqual(reason, expected or "sent")

    def test_enabled(self):
        self.check("enabled")

    def test_disabled(self):
        self.check("disabled")

    def test_stopped(self):
        self.check("stopped")

    def test_failed(self):
        self.check("failed")

    def test_mid_update(self):
        self.check("mid_update")

    def test_held_rebuild(self):
        self.check("held_rebuild")

    def test_every_state_is_in_the_matrix(self):
        names = {n[len("test_"):] for n in dir(self) if n.startswith("test_")}
        self.assertTrue(set(STATES) <= names, set(STATES) - names)

    def test_negative_control_an_enabled_gated_lookup_loosens_every_disabled_cell(self):
        """The class of bug: the live lookup gated on ``enabled`` (what 55874ad had). Disabled, the
        appliance follows its normal base: ``*`` and the guest filter now let the saved reading out."""
        before = self.enabled_outcomes()

        def gated(install, cid):
            return registry.last_admitted(install, cid) if install is not None and install.enabled else None

        self.enter("disabled")
        with mock.patch.object(registry, "admitted_extension", side_effect=gated):
            got = self.reads()
        self.assertEqual(got[("wild", "state")][0], 200)
        self.assertEqual(got[("gapp", "state")][0], 200)
        self.assertNotEqual(got["view"], before["view"])


class ReviewerSequenceTests(_Sensitive):
    """The reviewer's exact sequence through the supported command: denied before, during and after."""

    def guest_read(self):
        resp = self.call("state", {"key": "heater"}, self.gapp)
        return resp.status_code, resp.content

    def test_denied_before_during_and_after_disable_enable(self):
        status, body = self.guest_read()
        self.assertEqual(status, 404, body)
        call_command("broker_app", "rheem_hpwh", "--disable", stdout=StringIO())
        self.assertFalse(AppInstall.objects.get(pk=self.install.pk).enabled)
        status, body = self.guest_read()
        self.assertEqual(status, 404, body)
        self.assertNotIn(b"rheem_hpwh_last_service", body)
        self.assertEqual(self.outcome("state", {}, self.gapp), (200, []))
        self.assertEqual(self.outcome("history", {"key": "heater", "sensor": "setpoint", "since": 0, "until": 60},
                                      self.wild), (404, "not_found"))
        call_command("broker_app", "rheem_hpwh", "--enable", stdout=StringIO())
        status, body = self.guest_read()
        self.assertEqual(status, 404, body)


class NoStateInAuthorityTests(_Sensitive):
    """Source guard: no function that decides an appliance's authority reads the state of an install."""

    WORDS = (".enabled", "lifecycle", "pending_", "settings_pending", "upgrade_stage", "running_image",
             "live_image", "admitted_now", "admitted_build", "dispatchable", "fence(", "status")

    def functions(self):
        out = [registry.get, registry._active_extension, registry.admitted_extension, registry.last_admitted,
               registry._approved_for_image, registry._admitted_manifest, registry._effective,
               registry.contract_id_of, registry.sensors, registry._owner_install, common.contract_of,
               consumer._view, consumer._visible, consumer.state, consumer.history, consumer.next_allowed]
        # every function in access but the two about the *caller* app (its guest eligibility, a fence
        # on the caller, not on the appliance's contract): lock_installs and capped
        for name, fn in inspect.getmembers(access, inspect.isfunction):
            if fn.__module__ == access.__name__ and name not in ("lock_installs", "capped"):
                out.append(fn)
        return out

    def test_no_authority_path_reads_install_state(self):
        for fn in self.functions():
            src = inspect.getsource(fn)
            body = src.split('"""', 2)[-1] if '"""' in src else src
            for word in self.WORDS:
                with self.subTest(fn=f"{fn.__module__}.{fn.__name__}", word=word):
                    self.assertNotIn(word, body)

    def test_negative_control_the_old_gate_is_caught(self):
        src = 'def admitted_extension(install, cid):\n    if install is None or not install.enabled:\n'
        self.assertTrue(any(w in src for w in self.WORDS))

    def test_allowed_is_only_reached_through_the_connector_fence(self):
        """``registry.allowed`` decides what a *connector's* register/mine may bind (not a consumer's
        authority); its callers reach it only past ``_connector``/``serves``, which require a running,
        admitted, enabled connector."""
        from appliances import connector_ops

        src = inspect.getsource(connector_ops)
        for name in ("register", "mine"):
            fn = getattr(connector_ops, name, None)
            if fn is None:
                continue
            body = inspect.getsource(fn)
            if "registry.allowed" in body:
                with self.subTest(fn=name):
                    self.assertLess(body.index("_connector("), body.index("registry.allowed"))
        self.assertIn("install.enabled", inspect.getsource(connector_ops._connector))
        self.assertTrue(src)


class FenceTests(_Sensitive):
    """``bindings.fence`` per state, and the dispatch reports it instead of connector_changed."""

    def test_each_state_has_its_reason(self):
        for state, (_v, _r, reason) in STATES.items():
            with self.subTest(state=state):
                sid = _savepoint()
                try:
                    self.enter(state)
                    self.assertEqual(bindings.fence(self.install), reason)
                finally:
                    _rollback(sid)
                    self.sup_view = dict(STATES["enabled"][0])

    def test_no_install_is_no_connector(self):
        self.assertEqual(bindings.fence(None), "no_connector")

    def test_negative_control_a_running_connector_that_gives_no_ticket_is_connector_changed(self):
        res = self.named_command("cc")
        self.assertEqual(res["state"], ACCEPTED, res)
        with mock.patch.object(bindings, "capture", return_value=None):
            self.dispatch(res)
        self.assertEqual(Command.objects.get(pk=res["command_id"]).reason, "connector_changed")

    def test_accept_refuses_a_disabled_connector_with_not_bound(self):
        self.enter("disabled")
        res = self.named_command("nb")
        self.assertEqual((res["state"], res["reason"]), (REFUSED, "not_bound"))
        self.assertEqual(self.transport.writes, [])


def _savepoint():
    from django.db import transaction

    return transaction.savepoint()


def _rollback(sid):
    from django.db import transaction

    transaction.savepoint_rollback(sid)
