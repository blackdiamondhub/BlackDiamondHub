"""M5 H2 §11 rollback rehearsal phases (``scripts/rehearse_execute_rollback.sh`` runs each in ``manage.py shell``).

The H2 tree (``new_*`` phases) and the 44fc97f image (``old_*`` phases) run in separate containers against
ONE Postgres database migrated by H2. State between phases is the database plus /share (the commands the
"connector" holds and its vendor-write log). The connector side of each old/new phase is a 0.66-style
connector: the raw RPC body its SDK sends (preflight: attempt_id/binding_gen/auth_epoch; report bound to
the attempt), signed with the install's token, through each hub's own ``/_broker/rpc`` routing.

Phase name: env REH_PHASE.
"""
import json
import os
import sys
import threading
import time
from unittest import mock

from django.contrib.auth import get_user_model
from django.test import Client

SHARE = "/share"
PHASE = os.environ["REH_PHASE"]
WRITES = f"{SHARE}/vendor_writes.log"


def say(*a):
    print(f"[{PHASE}]", *a, flush=True)


def save(name, obj):
    with open(f"{SHARE}/{name}.json", "w") as f:
        json.dump(obj, f, default=str)


def load(name):
    with open(f"{SHARE}/{name}.json") as f:
        return json.load(f)


def writes():
    return open(WRITES).read().splitlines() if os.path.exists(WRITES) else []


def vendor_write(label):
    with open(WRITES, "a") as f:
        f.write(f"{label}\n")


def supervisor_runs_admitted():
    """No supervisor here: it runs whatever build the hub admitted (as the tests' rig says)."""
    from broker import remote
    from broker.models import AppInstall

    def live(install, fresh=False):
        row = AppInstall.objects.filter(pk=getattr(install, "pk", install)).first()
        return (row.admitted_image or None) if row is not None else None

    mock.patch.object(remote, "live_image", side_effect=live).start()
    mock.patch.object(remote, "running_image", side_effect=lambda install: (
        (AppInstall.objects.get(pk=install.pk).manifest_image or None) if install.is_container else "")).start()


def install():
    from broker.models import AppInstall

    return AppInstall.objects.get(pk=load("rig")["install_pk"])


def rpc(op, payload):
    """The connector's RPC to whichever hub runs now."""
    from broker.tests.base import auth

    resp = Client().post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                         SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install()))
    body = resp.json() if resp.get("Content-Type", "").startswith("application/json") else resp.content[:200]
    return resp.status_code, body


def connector_preflight(name):
    c = load(name)
    return rpc("appliances.preflight", {"attempt_id": c["attempt_id"], "binding_gen": c["binding_gen"],
                                        "auth_epoch": c["auth_epoch"]})


def connector_report(name):
    """The feed record the permitted write created, bound to the attempt (a 0.66 connector: no sample time)."""
    c = load(name)
    t = time.time()
    return rpc("appliances.report", {"key": c["key"], "observed_at": t, "command_id": c["command_id"],
                                     "attempt_id": c["attempt_id"],
                                     "values": {"online": True, "last_fed_at": t, "last_fed_portions": c["value"]}})


def rows():
    from appliances.models import Command, CommandAttempt

    out = {}
    for name in ("A", "B", "C"):
        try:
            c = load(name)
        except FileNotFoundError:
            continue
        cmd = Command.objects.get(pk=c["command_id"])
        atts = list(CommandAttempt.objects.filter(command_id=cmd.pk).order_by("n").values_list("n", "outcome"))
        out[name] = {"state": cmd.state, "reason": cmd.reason, "permit": cmd.permit_attempt is not None,
                     "attempts": atts}
    return out


def totals():
    from appliances.models import Command, CommandAttempt

    return {"commands": Command.objects.count(), "attempts": CommandAttempt.objects.count(),
            "vendor_writes": len(writes())}


def report_state(tag):
    say(tag, json.dumps({"rows": rows(), "totals": totals()}, default=str))


# -- the H2 side ------------------------------------------------------------------------------------------

def new_rig():
    """The seam (real broker, pipeline and ExecuteTransport; loopback dispatch to an in-process connector).
    The first call builds the install, appliance and approval as SeamBase does; later calls reuse them."""
    from appliances.models import Appliance
    from appliances.tests import h2_seam
    from appliances.tests.test_seam_e2e import SeamBase

    class T(SeamBase):
        def runTest(self):
            pass

    from appliances.control import rate

    # Three feeds in a few minutes on one feeder: the rig steps past the feed quota and cap (not under test).
    mock.patch.object(rate, "class_quota", return_value=(True, None)).start()
    mock.patch.object(rate, "caps", return_value=(True, None)).start()
    t = T()
    t.addCleanup = lambda *a, **k: None
    t.client = Client()
    if not os.path.exists(f"{SHARE}/rig.json"):
        t.setUp()
        save("rig", {"install_pk": t.install.pk, "feeder_pk": t.feeder.pk, "admin": t.admin.username})
    else:
        supervisor_runs_admitted()
        t.install = install()
        t.admin = get_user_model().objects.get(username=load("rig")["admin"])
        t.feeder = Appliance.objects.get(pk=load("rig")["feeder_pk"])
        t.seam = h2_seam.Seam(t, t.install)
        t.vendor = t.seam.vendor
    return t


def held(cmd):
    return {"command_id": cmd.command_id, "attempt_id": cmd.attempt_id, "binding_gen": cmd.binding_gen,
            "auth_epoch": cmd.auth_epoch, "key": cmd.key, "value": cmd.value}


def new_park(name):
    """A command handed off, its connector held in its vendor reads (before preflight); then this hub dies."""
    from appliances.control import common

    t = new_rig()
    cmd = t.feed()
    t.vendor.park()
    t.seam.send_async(cmd)
    assert t.vendor.parked.is_set(), "the connector never reached its vendor read"
    save(name, held(t.seam.loop.calls[-1]["command"]))
    from appliances.tests import h2_seam

    assert h2_seam.states(cmd)[2] == common.SENDING
    report_state("parked before preflight; the hub stops now")
    os._exit(0)


def new_permit(name):
    """A command whose connector took its permit and is held before its vendor write; then this hub dies."""
    from bdh_sdk import appliances as ap

    t = new_rig()
    permitted = threading.Event()

    class HeldAfterPermit:
        def execute(self, cmd):
            refused = ap.preflight(cmd)
            assert refused is None, refused
            save(name, held(cmd))
            permitted.set()
            threading.Event().wait()  # held before the vendor write; the hub dies under it

    t.seam.loop.connector = HeldAfterPermit()
    cmd = t.feed()
    threading.Thread(target=lambda: t.seam.send(cmd), daemon=True).start()
    assert permitted.wait(20), "the connector never took its permit"
    report_state("permit issued, connector held before its write; the hub stops now")
    os._exit(0)


def new_quiesce():
    from django.core.management import call_command

    call_command("appliances_quiesce")
    report_state("after quiesce")


def new_back(names):
    """The re-upgraded H2 hub: its start-up, --off, its dispatcher and sweep; the held connector's late
    report; and a replay attempt for each command."""
    from django.core.management import call_command

    from appliances.control import pipeline

    t = new_rig()
    before = totals()
    pipeline.startup_sweep()
    call_command("appliances_quiesce", "--off")
    for pk in pipeline._pending():
        pipeline.dispatch(pk, t.seam.transport)
    pipeline.sweep()
    for name in names:
        if load(name).get("late_report"):
            say(name, "late report to the H2 hub:", connector_report(name))
        say(name, "replay dispatch:", pipeline.dispatch(load(name)["command_id"], t.seam.transport))
    after = totals()
    say("new attempts:", after["attempts"] - before["attempts"], "new writes:",
        after["vendor_writes"] - before["vendor_writes"], "in-process connector writes:", t.vendor.writes)
    report_state("after re-upgrade and --off")


# -- the 44fc97f side -------------------------------------------------------------------------------------

def old_hub(name, *, permitted_connector=False, preflight_before_start=False):
    from appliances.control import pipeline

    supervisor_runs_admitted()
    say("hub build", os.environ.get("HUB_BUILD", "?"), "quiesce module present:",
        os.path.exists("/app/appliances/control/quiesce.py"))
    before = totals()
    if preflight_before_start:
        # Negative control: no quiesce; the held connector's preflight reaches the old web process
        # before its worker's start-up sweep.
        say(name, "old preflight:", connector_preflight(name))
    say("startup_sweep:", pipeline.startup_sweep())
    report_state("old image up")
    if not permitted_connector and not preflight_before_start:
        code, body = connector_preflight(name)  # the held connector resumes: its pre-write check
        say(name, "old preflight:", code, body)
        if code == 200 and body.get("result", {}).get("ok"):
            vendor_write(f"{name} after an old-hub permit")
    for tick in (1, 2):
        pending = pipeline._pending()
        for pk in pending:
            pipeline.dispatch(pk)
        pipeline.sweep()
        say(f"tick {tick}: pending={pending}")
        if tick == 1:
            time.sleep(10)
    if permitted_connector:
        # Released: the connector makes the write its (H2) permit allowed, once, then reports it.
        vendor_write(f"{name} under its H2 permit")
        say(name, "late report to the old hub:", connector_report(name))
        c = load(name)
        c["late_report"] = True
        save(name, c)
    after = totals()
    say("new attempts:", after["attempts"] - before["attempts"], "new writes:",
        after["vendor_writes"] - before["vendor_writes"])
    report_state("old image, after two sweeps")


def old_negative(name):
    supervisor_runs_admitted()
    code, body = connector_preflight(name)
    say(name, "old preflight with NO quiesce:", code, body)
    if code == 200 and body.get("result", {}).get("ok"):
        vendor_write(f"{name} after an old-hub permit (negative control)")
    report_state("negative control")


PHASES = {
    "new_park_A": lambda: new_park("A"),
    "new_quiesce": new_quiesce,
    "old_A": lambda: old_hub("A"),
    "new_back_A": lambda: new_back(["A"]),
    "new_permit_B": lambda: new_permit("B"),
    "old_B": lambda: old_hub("B", permitted_connector=True),
    "new_back_B": lambda: new_back(["A", "B"]),
    "new_park_C": lambda: new_park("C"),
    "old_neg_C": lambda: old_negative("C"),
}
PHASES[PHASE]()
sys.stdout.flush()
