"""M5 H2 seam harness: the real broker (RPC endpoints), the real pipeline and :class:`ExecuteTransport`, with
``supervisor.dispatch`` replaced by a loopback that runs a PetKit-style connector's ``execute`` the way the
SDK runtime does (``ap.execute_scope``), and the connector's ``ap.preflight`` / ``ap.report`` going through
the SDK's own client code to the hub's real ``/_broker/rpc/...`` endpoints, signed with the install's token.

Only the HTTP hop between the supervisor and the app process is short-cut (its every failure mode is
classified in ``test_m5_execute``); everything the hub decides is the code that runs in production.

The vendor double counts reads and writes and can park the connector in its vendor reads (before
preflight), so a test can change the world under an in-flight attempt and then let it go.
"""
import json
import threading
import time
import uuid

from bdh_sdk import appliances as ap
from django.db import connection
from django.test import Client
from django.utils import timezone

from appliances.control import common, execute, pipeline
from appliances.models import Appliance, Command, CommandAttempt
from broker import supervisor
from broker.models import AppInstall
from broker.tests.base import auth


class Broker:
    """The SDK's appliances backend, answered by the hub's real broker RPC (``app_from_token``: the token says
    which app). Each call is a fresh request signed with the install's current token."""

    app_from_token = True

    def __init__(self, install):
        self.install_pk = install.pk
        self.calls = []
        #: §13.4: the ``execute_results`` level this connector's preflight declares (None: a 0.66 connector).
        self.execute_results = None

    def rpc(self, op, payload):
        install = AppInstall.objects.get(pk=self.install_pk)
        resp = Client().post(f"/_broker/rpc/{op}", json.dumps(payload), content_type="application/json",
                             SERVER_PORT="8099", HTTP_AUTHORIZATION=auth(install))
        self.calls.append((op, payload, resp.status_code))
        if resp.status_code != 200:
            raise RuntimeError(f"{op}: {resp.status_code}")
        return resp.json()["result"]

    def report(self, app_id, payload):
        return self.rpc("appliances.report", payload)

    def event(self, app_id, payload):
        return self.rpc("appliances.event", payload)

    def signal(self, app_id, payload):
        return self.rpc("appliances.signal", payload)

    def register(self, app_id, payload):
        return self.rpc("appliances.register", payload)

    def mine(self, app_id, payload):
        return self.rpc("appliances.mine", payload)

    def describe(self, app_id, payload):
        return self.rpc("appliances.describe", payload)

    def preflight(self, app_id, payload, timeout):
        # The SDK (0.67) declares its own level; None strips it, as a 0.66 connector sends none.
        payload = {k: v for k, v in payload.items() if k != "execute_results"}
        if self.execute_results is not None:
            payload = {**payload, "execute_results": self.execute_results}
        return self.rpc("appliances.preflight", payload)

    def preflights(self):
        return [c for c in self.calls if c[0] == "appliances.preflight"]


class Vendor:
    """PetKit's cloud: reads and writes counted. ``park()`` holds the next read until ``release()``."""

    def __init__(self):
        self.reads = 0
        self.writes = []
        self._gate = None
        self.parked = threading.Event()

    def park(self):
        self._gate = threading.Event()
        self.parked.clear()

    def release(self):
        if self._gate is not None:
            self._gate.set()

    def read(self):
        self.reads += 1
        gate = self._gate
        if gate is not None:
            self.parked.set()
            if not gate.wait(30):
                raise TimeoutError("the test never released the vendor read")

    def write(self, value):
        self.writes.append(value)


class PetKit:
    """A PetKit-style connector's ``execute``, in the order the SDK template asks: the account and device
    reads, ``ap.preflight``, the single vendor write, then (``evidence``) the feed record the write created,
    reported bound to this attempt (S16.3). ``crash``: the process dies right after the write."""

    def __init__(self, vendor, *, evidence=True, crash=False, refuse=None):
        self.vendor = vendor
        self.evidence = evidence
        self.crash = crash
        self.refuse = refuse
        self.preflight_answers = []

    def execute(self, cmd):
        self.vendor.read()  # the account
        self.vendor.read()  # the device
        if self.refuse:
            return ap.Refused(self.refuse)
        refused = ap.preflight(cmd)
        self.preflight_answers.append(refused.reason if refused else "ok")
        if refused:
            return refused
        self.vendor.write(cmd.value)
        if self.crash:
            raise ConnectionError("the connector died after the write")
        if self.evidence:
            ap.report(cmd.key, {"online": True, "last_fed_at": time.time(), "last_fed_portions": cmd.value},
                      command=cmd, sampled_at=time.time())
        return ap.Accepted()


class Loopback:
    """``supervisor.dispatch`` for the execute transport: hands the S4 body to the connector as the SDK
    runtime does and answers its result. A connector that dies mid-call is the supervisor's 502."""

    def __init__(self, connector):
        self.connector = connector
        self.calls = []
        #: The digest the "container" runs (``BDH_IMAGE_DIGEST``); None: whatever the fence names.
        self.running = None

    def __call__(self, app_id, image, method, path, headers, body, timeout):
        b = json.loads(body)
        cmd = ap.Command.from_dict(b["command"])
        self.calls.append({"app_id": app_id, "image": image, "path": path, "command": cmd, "fence": b.get("fence")})
        if self.running is not None and (b.get("fence") or {}).get("image") != self.running:
            # The SDK runtime checks the fence before any handler runs: another build answers 403.
            return (403, "application/json", b'{"error": "fence_mismatch"}', image, "fp1")
        try:
            with ap.execute_scope(cmd):
                out = self.connector.execute(cmd)
        except Exception:  # noqa: BLE001 - the app process died: the supervisor saw no answer
            raise supervisor.SupervisorError("bad gateway", 502) from None
        if isinstance(out, ap.Refused):
            data = {"result": "refused", "reason": out.reason}
        elif isinstance(out, dict):
            data = out  # a raw answer (a 0.67 ``confirmed``) the hub's SDK pin has no class for
        else:
            data = {"result": "accepted"}
        return (200, "application/json", json.dumps(data).encode(), image, "fp1")


class Seam:
    """One wired seam for a test: ``seam.send(cmd)`` dispatches through it (optionally on a thread)."""

    def __init__(self, test, install, connector=None, vendor=None):
        self.vendor = vendor or Vendor()
        self.connector = connector or PetKit(self.vendor)
        self.loop = Loopback(self.connector)
        self.broker = Broker(install)
        self.transport = execute.ExecuteTransport(dispatch=self.loop, tokens=lambda _i: [("tok", 1)])
        prev = ap._backend
        ap.set_backend(self.broker)
        test.addCleanup(ap.set_backend, prev if not isinstance(prev, ap.MemoryAppliancesBackend) else None)
        pipeline.set_transport(common.EXECUTE, self.transport)
        test.addCleanup(pipeline.set_transport, common.EXECUTE, None)
        self.threads = []
        test.addCleanup(self.join)

    def send(self, cmd):
        return pipeline.dispatch(cmd.pk if hasattr(cmd, "pk") else cmd, self.transport)

    def send_async(self, cmd):
        """Dispatch on another thread; returns once the connector is parked in its vendor read (when
        ``vendor.park()`` was called first) or the thread ended."""
        out = {}

        def run():
            try:
                out["attempt"] = self.send(cmd)
            except BaseException as exc:  # noqa: BLE001 - reported by join()
                out["error"] = exc
            finally:
                connection.close()

        t = threading.Thread(target=run, daemon=True)
        t.start()
        self.threads.append((t, out))
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline and t.is_alive() and not self.vendor.parked.is_set():
            time.sleep(0.01)
        return out

    def join(self):
        self.vendor.release()
        for t, out in self.threads:
            t.join(30)
            if t.is_alive():
                raise AssertionError("a dispatch thread is still running")
            if "error" in out:
                raise out["error"]
        self.threads = []

    def permits(self, cmd):
        return Command.objects.filter(pk=cmd.pk, permit_attempt__isnull=False).count()


def accept_feed(feeder, admin, value=1, **kw):
    """A direct hub-screen feed as ``appliances/views.py`` submits it (``via="screen"``, no install), after the
    hub's own sheet confirmed it (``confirmation_id``)."""
    kw.setdefault("confirmation_id", uuid.uuid4())
    return pipeline.accept(Appliance.objects.get(pk=feeder.pk), "feed", value, user=admin,
                           principal_class=common.ADMIN, via="screen", origin="ui", **kw)


def states(cmd):
    c = Command.objects.get(pk=cmd.pk)
    a = CommandAttempt.objects.filter(command_id=cmd.pk).order_by("-n").first()
    return c.state, c.reason, (a.outcome if a is not None else None)


def now():
    return timezone.now()
