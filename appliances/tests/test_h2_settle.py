"""M5 H2 §13: how a connector command settles, by the class frozen on it at accept.

- **A** (value match): stored evidence only, attempt-bound or a reading of the frozen sensor, sampled after
  the permit through the command's binding and build. Never ``CurrentValue``, never the live contract.
- **B** (``changes``): attempt-bound evidence only (PetKit's "Fed" is a correlated feed record).
- **C** (no sensor): ``confirmed`` from a connector that negotiated ``execute_results: 2``; anything else is a
  final ``dispatched`` ("Sent") at ``observe_by``. A 0.66 ``accepted`` never becomes ``confirmed``.

Each guard has a negative control that removes it and shows the case failing.
"""
import json
import pathlib
import time
import uuid
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from bdh_sdk import appliance_contracts as contracts
from bdh_sdk import appliances as ap
from bdh_sdk.appliance_contracts import ControlDef, Extension, SensorDef
from django.test import Client, SimpleTestCase
from django.urls import reverse
from django.utils import timezone

from appliances import approval, bindings, registry
from appliances.control import common, execute_path, observe, pipeline, results, settle_notes
from appliances.control.execute import CONFIRMED as YES
from appliances.control.execute import Outcome
from appliances.models import AttemptEvidence, Binding, Command, CommandAttempt, CurrentValue, SettleNote
from broker.models import AppInstall

from . import h2_rig, h2_seam
from .test_m5_registry import DIGEST_B, EXT_ID, FEEDER, ext, feeder_manifest
from .test_seam_e2e import LIGHT, SeamBase

REAL = json.loads((pathlib.Path(__file__).parent / "fixtures" / "settle_real_contracts.json").read_text())

#: A class-C extension action (no sensor) next to PetKit's class-A light.
RESET = ControlDef(type="object", kind="action", label="Reset filter", observe=None,
                   fields={"n": {"type": "int", "min": 1, "max": 5, "required": True}})
SETTLE_EXT = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                       sensors={"petkit_light": SensorDef("bool")},
                       controls={"petkit_light": LIGHT, "petkit_reset": RESET})


def _ctl(kind, observe):
    return SimpleNamespace(kind=kind, observe=observe, step=None)


# -- §13.1 the classifier ---------------------------------------------------------------------------------

class ClassifierTests(SimpleTestCase):
    def test_every_base_type_control_has_a_class(self):
        for cid, c in contracts.BASE.items():
            for name, ctl in c.controls.items():
                with self.subTest(cid, control=name):
                    self.assertIn(common.settle_class(ctl), (common.VALUE_MATCH, common.ATTEMPT_BOUND))
        lights = contracts.BASE["lights/1"].controls
        self.assertEqual(common.settle_class(lights["power"]), common.VALUE_MATCH)
        self.assertEqual(common.settle_class(contracts.BASE["pet_feeder/1"].controls["feed"]), common.ATTEMPT_BOUND)

    def test_the_real_effective_contracts(self):
        """Gemstone's power and brightness inherit lights/1's observe (A); only its extension actions are C.
        PetKit's feed is B (a feed record), its schedule edit C."""
        g = registry._effective(contracts.Contract.from_dict(REAL["gemstone"]))
        got = {n: common.settle_class(c) for n, c in g.controls.items()}
        self.assertEqual(got.pop("power"), common.VALUE_MATCH)
        self.assertEqual(got.pop("brightness_pct"), common.VALUE_MATCH)
        self.assertTrue(got)
        self.assertEqual(set(got.values()), {common.NO_SENSOR}, got)
        self.assertTrue(all(n.startswith("gemstone_") for n in got))
        p = registry._effective(contracts.Contract.from_dict(REAL["petkit"]))
        self.assertEqual({n: common.settle_class(c) for n, c in p.controls.items()},
                         {"feed": common.ATTEMPT_BOUND, "petkit_schedule_edit": common.NO_SENSOR})

    def test_explicit_rows_and_refusals(self):
        A, B, C = common.VALUE_MATCH, common.ATTEMPT_BOUND, common.NO_SENSOR
        self.assertEqual(common.settle_class(_ctl("state", {"sensor": "x", "equals": "value"})), A)
        self.assertEqual(common.settle_class(_ctl("action", {"sensor": "x", "equals": "value"})), A)
        self.assertEqual(common.settle_class(_ctl("action", {"sensor": "x", "changes": True})), B)
        self.assertEqual(common.settle_class(_ctl("action", None)), C)
        for bad in [_ctl("state", {"sensor": "x", "changes": True}),
                    _ctl("action", {"sensor": "x", "equals": "value", "changes": True}),
                    _ctl("action", {"sensor": "x"}),
                    _ctl("action", {}),
                    _ctl("action", {"equals": "value"}),
                    _ctl("action", {"sensor": "x", "equals": "value", "colour": 1}),
                    _ctl("action", "sensor"),
                    _ctl("toggle", None)]:
            with self.subTest(kind=bad.kind, observe=bad.observe), self.assertRaises(common.SettleClassError):
                common.settle_class(bad)

    def test_negative_control_nothing_falls_into_c(self):
        """Only an explicit ``observe: null`` is C: a malformed rule that a fall-through default would make C
        is refused instead (the mutant that returns C for anything unmatched fails here)."""
        with self.assertRaises(common.SettleClassError):
            common.settle_class(_ctl("action", {"sensor": "x", "equals": "other"}))

    def test_registry_refuses_a_contract_without_classes(self):
        bad = SimpleNamespace(controls={"x": _ctl("state", {"sensor": "x", "changes": True})})
        with self.assertRaises(common.SettleClassError):
            common.check_settle_classes(bad)

    def test_the_frozen_rule(self):
        step = SimpleNamespace(kind="state", observe={"sensor": "t", "equals": "value", "tolerance": "half_step",
                                                      "within": 60}, step=1.0)
        self.assertEqual(common.freeze_rule(step), {"sensor": "t", "within": 60, "tolerance": 0.5, "equals": "value"})
        self.assertIsNone(common.freeze_rule(_ctl("action", None)))
        self.assertTrue(common.rule_matches({"equals": "value", "tolerance": 0.5}, 50, 50.4))
        self.assertFalse(common.rule_matches({"equals": "value", "tolerance": 0.5}, 50, 50.6))
        self.assertFalse(common.rule_matches({"equals": "value"}, 1, float("nan")))
        self.assertTrue(common.rule_matches({"changes": True}, 1, 0))


# -- the seam: a connector with A and C controls ----------------------------------------------------------

class SettleBase(SeamBase):
    extension = SETTLE_EXT

    def accept(self, control, value):
        cmd = pipeline.accept(self.feeder, control, value, user=self.admin, principal_class=common.ADMIN,
                              via="screen", origin="ui", confirmation_id=uuid.uuid4())
        self.assertEqual(cmd.state, common.ACCEPTED, cmd.reason)
        return cmd

    def connector(self, *, answer=None, report=None, preflight=True):
        """A connector whose ``execute`` reads, (``preflight``) asks for the permit, writes once, then
        (``report``: values) reports bound to the attempt and answers ``answer`` (a raw dict, default
        accepted)."""
        vendor = self.vendor

        class Conn:
            def execute(self, cmd):
                vendor.read()
                if preflight:
                    refused = ap.preflight(cmd)
                    if refused:
                        return refused
                vendor.write(cmd.value)
                if report is not None:
                    ap.report(cmd.key, dict(report), command=cmd, sampled_at=time.time())
                return answer if answer is not None else ap.Accepted()

        self.seam.loop.connector = Conn()

    def report(self, values, **envelope):
        """A plain (unbound) report through the real broker, optionally with a 0.67 envelope."""
        return self.seam.broker.rpc("appliances.report", {"key": self.feeder.key, "values": values, **envelope})

    def cmd(self, c):
        return Command.objects.get(pk=c.pk)


class ClassCTests(SettleBase):
    def test_confirmed_from_a_level_2_connector(self):
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_reset", {"n": 1})
        self.assertEqual((c.settle_class, c.observe_rule), (common.NO_SENSOR, None))
        self.seam.send(c)
        got = self.cmd(c)
        self.assertEqual(got.state, common.CONFIRMED)
        self.assertIsNotNone(got.settled_at)
        self.assertEqual(self.vendor.writes, [{"n": 1}])
        self.assertEqual(results.wire(got, 2)["state"], "confirmed")
        lvl1 = results.wire(got, 1)
        self.assertEqual((lvl1["state"], lvl1.get("final")), ("dispatched", True))

    def test_negative_control_a_legacy_connectors_confirmed_is_only_accepted(self):
        """§13.4: a 0.66 connector (no ``execute_results``) answering ``confirmed`` (or anything after an
        ambiguous vendor answer) is ``dispatched``, then a final "Sent"; never ``confirmed``."""
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_reset", {"n": 1})
        self.seam.send(c)
        got = self.cmd(c)
        self.assertEqual((got.state, got.settled_at), (common.DISPATCHED, None))
        self.assertEqual(CommandAttempt.objects.get(command_id=c.pk).results_level, 1)
        observe.expire(got.observe_by + timedelta(seconds=6))
        got = self.cmd(c)
        self.assertEqual(got.state, common.DISPATCHED)
        self.assertIsNotNone(got.settled_at)
        self.assertTrue(results.is_final(got))
        self.assertEqual(results.wire(got, 2), {**results.wire(got, 2), "state": "dispatched", "final": True})

    def test_a_legacy_accepted_is_a_final_sent_for_every_reader(self):
        self.seam.broker.execute_results = 2  # even a level-2 connector's plain "accepted"
        self.connector()
        c = self.accept("petkit_reset", {"n": 1})
        self.seam.send(c)
        observe.expire(self.cmd(c).observe_by + timedelta(seconds=6))
        got = self.cmd(c)
        self.assertEqual(got.state, common.DISPATCHED)
        for level in (1, 2):
            self.assertEqual(results.wire(got, level)["state"], "dispatched")
            self.assertIs(results.wire(got, level).get("final"), True)
        self.assertNotEqual(results.to_dict(got)["state"], common.CONFIRMED)

    def test_confirmed_without_a_permit_settles_nothing(self):
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"}, preflight=False)
        c = self.accept("petkit_reset", {"n": 1})
        self.seam.send(c)
        got = self.cmd(c)
        self.assertEqual(got.state, common.ACCEPTED)
        self.assertIsNone(got.dispatched_at)
        self.assertEqual(CommandAttempt.objects.get(command_id=c.pk).outcome, common.UNCERTAIN)

    def test_a_late_confirmed_never_reopens_or_upgrades(self):
        self.seam.broker.execute_results = 2
        self.connector()
        c = self.accept("petkit_reset", {"n": 1})
        attempt = self.seam.send(c)
        observe.expire(self.cmd(c).observe_by + timedelta(seconds=6))
        settled = self.cmd(c)
        execute_path.record(attempt.pk, c.pk, Outcome(YES))
        again = self.cmd(c)
        self.assertEqual((again.state, again.settled_at), (common.DISPATCHED, settled.settled_at))

    def test_confirmed_on_a_class_a_command_waits_for_evidence(self):
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.assertIsNone(self.cmd(c).settled_at)

    def test_the_words(self):
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_reset", {"n": 1})
        self.seam.send(c)
        d = results.to_dict(self.cmd(c))
        self.assertEqual(d["words"], "Done")
        self.assertEqual(d["mark"], "outline")  # the outlined check; an observed result keeps the solid one
        self.assertTrue(d["detail"].startswith("Confirmed by "), d)
        self.assertTrue(d.get("detail_time"))
        self.assertTrue(results.confirmed_voice(self.cmd(c)).endswith(" confirmed it."))

    def test_the_push_carries_the_readers_level(self):
        """§13.8-7 for the push: a level-2 generation is pushed ``confirmed``, a level-1 one ``dispatched``
        with ``final: true`` (the same row)."""
        from broker import events_bridge

        from appliances.control import push
        from appliances.models import ConsumerReasons

        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_reset", {"n": 1})
        self.seam.send(c)
        Command.objects.filter(pk=c.pk).update(install_id=self.install.pk, install_gen=7)
        sent = []
        with mock.patch.object(events_bridge, "send_to_install", lambda i, g, t, p: sent.append(p)):
            push._queue(c.pk)
            ConsumerReasons.objects.create(install_id=self.install.pk, generation=7, level=2)
            push._queue(c.pk)
        self.assertEqual((sent[0]["state"], sent[0].get("final")), ("dispatched", True))
        self.assertEqual(sent[1]["state"], "confirmed")


class FreezeReverseTests(SettleBase):
    def test_a_class_c_command_stays_c_when_the_live_contract_says_a(self):
        """§13.8-5, the reverse case: accepted as C, a rebuild that now observes the control (A) changes
        nothing; the level-2 ``confirmed`` still settles it, with no evidence needed."""
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = self.accept("petkit_reset", {"n": 1})
        self.assertEqual(c.settle_class, common.NO_SENSOR)
        rule = {"sensor": "petkit_light", "equals": "value", "within": 60}
        with mock.patch.object(common, "settle_class", return_value=common.VALUE_MATCH), \
                mock.patch.object(common, "freeze_rule", return_value=rule):
            self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.CONFIRMED)


class ClassATests(SettleBase):
    def test_evidence_before_the_ack(self):
        self.connector(report={"petkit_light": True})
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        got = self.cmd(c)
        self.assertEqual((got.state, got.value_observed), (common.OBSERVED, True))
        self.assertEqual(got.settle_class, common.VALUE_MATCH)
        self.assertEqual(got.observe_rule["sensor"], "petkit_light")

    def test_ack_then_a_reading(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.report({"petkit_light": True})
        self.assertEqual(self.cmd(c).state, common.OBSERVED)
        ev = AttemptEvidence.objects.get(command_id=c.pk)
        self.assertEqual((ev.source, ev.build), (AttemptEvidence.READING, h2_seam_image(self, c)))

    def test_a_reading_with_another_value_settles_nothing(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.report({"petkit_light": False})
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)

    def test_no_ack_with_evidence(self):
        vendor = self.vendor

        class Crash:
            def execute(self, cmd):
                ap.preflight(cmd)
                vendor.write(cmd.value)
                ap.report(cmd.key, {"petkit_light": True}, command=cmd, sampled_at=time.time())
                raise ConnectionError("died")

        self.seam.loop.connector = Crash()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.OBSERVED)  # uncertain, then its stored evidence

    def test_a_report_the_fence_refuses_stores_no_evidence(self):
        """Must-see (iii): evidence is written only inside apply's fenced report transaction. A bound report
        signed with a token retired in flight is refused at the fence: no values, no evidence, and the ack
        leaves the command ``dispatched``."""
        vendor = self.vendor

        class Retired:
            def execute(self, cmd):
                vendor.read()
                refused = ap.preflight(cmd)
                if refused:
                    return refused
                vendor.write(cmd.value)
                with mock.patch.object(bindings, "auth_ok", return_value=False):
                    ap.report(cmd.key, {"petkit_light": True}, command=cmd, sampled_at=time.time())
                return ap.Accepted()

        self.seam.loop.connector = Retired()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.assertFalse(AttemptEvidence.objects.filter(command_id=c.pk).exists())
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.assertFalse(CurrentValue.objects.filter(appliance_id=self.feeder.pk, sensor="petkit_light",
                                                     value=True).exists())

    def test_a_pre_permit_sample_is_not_evidence(self):
        """§13.3: a 0.67 report whose sample predates the permit (a cached value) never counts."""
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        before = self.cmd(c).permitted_at - timedelta(seconds=5)
        self.report({"petkit_light": True}, report_sample_time=True, sampled_at=before.timestamp())
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.assertFalse(AttemptEvidence.objects.filter(command_id=c.pk).exists())

    def test_negative_control_a_post_permit_sample_is(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.report({"petkit_light": True}, report_sample_time=True, sampled_at=time.time())
        self.assertEqual(self.cmd(c).state, common.OBSERVED)

    def test_a_067_report_without_a_sample_time_is_not_evidence(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.report({"petkit_light": True}, report_sample_time=True)
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.assertEqual(CurrentValue.objects.get(appliance_id=self.feeder.pk, sensor="petkit_light").value, True)

    def test_a_066_report_counts_from_receipt_not_its_own_time(self):
        """A 0.66 connector has no sample time: its ``observed_at`` may be when it packaged a cached value,
        so it never makes a report count as later than its receipt (a future one counts from receipt), but an
        ``observed_at`` before the permit says the value predates the write (not evidence)."""
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        old = (self.cmd(c).permitted_at - timedelta(seconds=30)).timestamp()
        self.report({"petkit_light": True}, observed_at=old)
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)
        self.assertFalse(AttemptEvidence.objects.filter(command_id=c.pk).exists())
        self.report({"petkit_light": True}, observed_at=time.time() + 3600)
        got = self.cmd(c)
        self.assertEqual(got.state, common.OBSERVED)
        ev = AttemptEvidence.objects.get(command_id=c.pk).observed_at
        self.assertGreaterEqual(ev, got.permitted_at)
        self.assertLessEqual(ev, timezone.now())

    def test_current_value_alone_settles_nothing(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        CurrentValue.objects.update_or_create(appliance_id=self.feeder.pk, sensor="petkit_light",
                                              defaults={"value": True, "observed_at": timezone.now(),
                                                        "source": "connector"})
        pipeline.sweep(timezone.now())
        self.assertFalse(execute_path.reconcile(self.cmd(c)))
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)

    def test_restart_reconciles_from_stored_evidence(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        self.report({"petkit_light": True})
        # As if the hub restarted between storing and settling: the command open again, its evidence kept.
        Command.objects.filter(pk=c.pk).update(state=common.DISPATCHED, settled_at=None, value_observed=None)
        CurrentValue.objects.filter(appliance_id=self.feeder.pk).delete()
        self.assertTrue(execute_path.reconcile(self.cmd(c)))
        self.assertEqual(self.cmd(c).state, common.OBSERVED)

    def test_a_rebind_before_reconcile_settles_nothing(self):
        self.connector()
        c = self.accept("petkit_light", True)
        self.seam.send(c)
        with mock.patch.object(execute_path, "reconcile", return_value=False):
            self.report({"petkit_light": True})
        self.assertTrue(AttemptEvidence.objects.filter(command_id=c.pk).exists())
        bindings.end(self.feeder.__class__.objects.get(pk=self.feeder.pk), "test")
        self.register()
        self.connect()
        self.assertNotEqual(Binding.objects.get(appliance_id=self.feeder.pk, until__isnull=True).pk,
                            self.cmd(c).binding_gen)
        self.assertFalse(execute_path.reconcile(self.cmd(c)))

    def test_the_rule_frozen_at_accept_decides(self):
        """A live contract that now says C (a rebuild) changes nothing for a command already accepted:
        reconcile reads its frozen class and rule, never the contract."""
        self.connector(report={"petkit_light": True})
        c = self.accept("petkit_light", True)
        with mock.patch.object(common, "settle_class", return_value=common.NO_SENSOR), \
                mock.patch.object(common, "freeze_rule", return_value=None):
            self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.OBSERVED)


def h2_seam_image(test, c):
    return CommandAttempt.objects.get(command_id=c.pk).image


class ClassBTests(SettleBase):
    def test_fed_only_on_a_correlated_record(self):
        self.connector()  # no feed record
        c = h2_seam.accept_feed(self.feeder, self.admin)
        self.seam.send(c)
        self.report({"last_fed_at": time.time(), "last_fed_portions": 1})  # unbound: not this feed's record
        got = self.cmd(c)
        self.assertEqual((got.settle_class, got.state), (common.ATTEMPT_BOUND, common.DISPATCHED))
        self.assertFalse(AttemptEvidence.objects.filter(command_id=c.pk).exists())

    def test_negative_control_a_correlated_record_is_fed(self):
        self.connector(report={"last_fed_at": time.time(), "last_fed_portions": 1})
        c = h2_seam.accept_feed(self.feeder, self.admin)
        self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.OBSERVED)

    def test_a_feed_never_ends_confirmed(self):
        self.seam.broker.execute_results = 2
        self.connector(answer={"result": "confirmed"})
        c = h2_seam.accept_feed(self.feeder, self.admin)
        self.seam.send(c)
        self.assertEqual(self.cmd(c).state, common.DISPATCHED)


# -- §13.5 the card line and the Connectors note ---------------------------------------------------------

LIGHT_C = ControlDef(type="bool", kind="state", label="Light", guest=True, observe=None)
LIGHT_SLOW = ControlDef(type="bool", kind="state", label="Light", guest=True,
                        observe={"sensor": "petkit_light", "equals": "value", "within": 90})


def _variant(light):
    return Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                     sensors={"petkit_light": SensorDef("bool")}, controls={"petkit_light": light, "petkit_reset": RESET})


class NoteTests(SettleBase):
    def test_a_rule_only_change_is_admissible(self):
        """§13.5: how a result is checked isn't authority, so a build may change it under the same id; any
        other non-additive change still needs a new id."""
        self.assertTrue(registry.additive(SETTLE_EXT, _variant(LIGHT_C)))
        self.assertTrue(registry.additive(SETTLE_EXT, _variant(LIGHT_SLOW)))
        retyped = ControlDef(type="int", kind="state", label="Light", min=0, max=1, observe=None)
        self.assertFalse(registry.additive(SETTLE_EXT, _variant(retyped)))

    def test_changes_weaker_direction_first(self):
        before = registry._effective(SETTLE_EXT)
        both = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                         sensors={"petkit_light": SensorDef("bool"), "petkit_reset_at": SensorDef("num")},
                         controls={"petkit_light": LIGHT_C,
                                   "petkit_reset": ControlDef(type="object", kind="action", label="Reset filter",
                                                              fields=RESET.fields,
                                                              observe={"sensor": "petkit_reset_at", "changes": True,
                                                                       "within": 60})})
        got = settle_notes.changes(before, registry._effective(both))
        self.assertEqual([c["kind"] for c in got], [settle_notes.TO_APP, settle_notes.TO_HUB])
        text = settle_notes.note_text("0.4.0", got)
        self.assertEqual(text, "Updated to v0.4.0. Light: results are now confirmed by the app instead of checked "
                               "by the hub. Reset filter: results are now checked by the hub instead of confirmed "
                               "by the app.")
        rule = settle_notes.changes(before, registry._effective(_variant(LIGHT_SLOW)))
        self.assertEqual(rule, [{"control": "petkit_light", "label": "Light", "kind": settle_notes.RULE}])
        self.assertEqual(settle_notes.note_text("0.4.1", rule),
                         "Updated to v0.4.1. Light: the hub now checks the result differently.")
        self.assertEqual(settle_notes.changes(before, registry._effective(SETTLE_EXT)), [])

    def test_a_same_class_sensor_change_is_noted(self):
        """§13.5: a build that checks a control against another sensor (same class) is admissible and noted
        as a rule change, after any class change."""
        moved = Extension(EXT_ID, "PetKit feeder", extends=FEEDER, owner="petkit", minor=1,
                          sensors={"petkit_light": SensorDef("bool"), "petkit_lamp": SensorDef("bool")},
                          controls={"petkit_light": ControlDef(type="bool", kind="state", label="Light", guest=True,
                                                               observe={"sensor": "petkit_lamp", "equals": "value",
                                                                        "within": 60}),
                                    "petkit_reset": RESET})
        self.assertTrue(registry.additive(SETTLE_EXT, moved))
        got = settle_notes.changes(registry._effective(SETTLE_EXT), registry._effective(moved))
        self.assertEqual(got, [{"control": "petkit_light", "label": "Light", "kind": settle_notes.RULE}])

    def test_names_join_three_then_more(self):
        items = [{"control": f"c{i}", "label": f"L{i}", "kind": settle_notes.TO_APP} for i in range(5)]
        self.assertTrue(settle_notes.note_text("1", items).startswith("Updated to v1. L0, L1, L2 and 2 more: "))

    def test_card_lines(self):
        rows = approval._settle_rows("petkit", registry._effective(SETTLE_EXT), registry._effective(_variant(LIGHT_C)))
        self.assertEqual([r.lines for r in rows], [["Result confirmed by the app (was checked by the hub)"]])
        back = approval._settle_rows("petkit", registry._effective(_variant(LIGHT_C)), registry._effective(SETTLE_EXT))
        self.assertEqual([r.lines for r in back], [["Result checked by the hub (was confirmed by the app)"]])
        self.assertEqual(approval._settle_rows("petkit", registry._effective(SETTLE_EXT),
                                               registry._effective(_variant(LIGHT_SLOW))), [])

    def _admit(self, extension, image=DIGEST_B):
        """What admission does for an auto-admitted build: approve and record its declaration, then take the
        before and after maps around the admit."""
        install = AppInstall.objects.get(pk=self.install.pk)
        before = settle_notes.effective_by_binding(install)
        m = feeder_manifest(extensions=[ext(extension)])
        AppInstall.objects.filter(pk=install.pk).update(manifest=m)
        registry.approve("petkit", image, m, self.admin)
        registry.record("petkit", image, m)
        install.admitted_image = image
        AppInstall.objects.filter(pk=install.pk).update(admitted_image=image)
        after = settle_notes.effective_by_binding(install)
        return settle_notes.record(install, before, after, "0.4.0", image, timezone.now())

    def test_an_auto_admitted_rebuild_leaves_a_note_and_the_next_build_clears_it(self):
        self.assertEqual(self._admit(_variant(LIGHT_C))[0]["kind"], settle_notes.TO_APP)
        note = settle_notes.live(self.install.pk)
        self.assertIsNotNone(note)
        page = self.connectors_page()
        self.assertIn("Light: results are now confirmed by the app instead of checked by the hub.", page)
        self.assertIn(f'id="settle-note-{note.pk}"', page)
        self.assertEqual(self._admit(_variant(LIGHT_C), image="ghcr.io/x/petkit@sha256:" + "c" * 64), [])
        self.assertFalse(SettleNote.objects.exists())

    def test_dismiss(self):
        self._admit(_variant(LIGHT_C))
        note = settle_notes.live(self.install.pk)
        c = Client()
        c.force_login(self.admin)
        r = c.post(reverse("appliances_settle_note_dismiss", args=[note.pk]))
        self.assertEqual(r.status_code, 302)
        self.assertIsNone(settle_notes.live(self.install.pk))
        self.assertNotIn("settle-note-", self.connectors_page())

    def test_a_guest_cant_dismiss(self):
        from django.contrib.auth import get_user_model

        self._admit(_variant(LIGHT_C))
        note = settle_notes.live(self.install.pk)
        c = Client()
        c.force_login(get_user_model().objects.create_user("guest1"))
        c.post(reverse("appliances_settle_note_dismiss", args=[note.pk]))
        self.assertIsNotNone(settle_notes.live(self.install.pk))

    def connectors_page(self):
        c = Client()
        c.force_login(self.admin)
        r = c.get(reverse("appliances_connectors"))
        self.assertEqual(r.status_code, 200)
        return r.content.decode()
