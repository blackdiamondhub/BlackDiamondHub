"""M5 hub H1: the execute transport (seam S4) through a stub ``supervisor.dispatch``. Every failure mode is
classified once: not sent only when nothing can have reached the connector's handler, uncertain otherwise,
and there is never a second send (bar the one auth retry the runtime refuses before any handler runs)."""
import json
import time
import uuid
from unittest import mock

from bdh_sdk import appliances as ap
from bdh_sdk import identity
from django.db import transaction
from django.test import SimpleTestCase, TransactionTestCase

from appliances import bindings
from appliances.control import execute
from appliances.control.transport import NotSent
from appliances.models import Appliance
from broker import supervisor
from broker.remote import AUTH_REJECTED

from .test_m5_registry import EXT_ID, FEEDER, OpsMixin

IMAGE = "ghcr.io/blackdiamondhub/petkit@sha256:" + "a" * 64
OTHER = "ghcr.io/blackdiamondhub/petkit@sha256:" + "b" * 64


def ok(answer, status=200, served=IMAGE):
    data = answer if isinstance(answer, bytes) else json.dumps(answer).encode()
    return (status, "application/json", data, served, "fp1")


class Dispatch:
    """The supervisor's dispatch: answers in order (a tuple, or an exception to raise), records each call."""

    def __init__(self, *answers):
        self.answers, self.calls = list(answers), []

    def __call__(self, app_id, image, method, path, headers, body, timeout):
        self.calls.append({"app_id": app_id, "image": image, "method": method, "path": path, "headers": headers,
                           "body": json.loads(body), "raw": body, "timeout": timeout})
        a = self.answers.pop(0)
        if isinstance(a, BaseException):
            raise a
        return a


class ExecuteBase(OpsMixin, TransactionTestCase):
    """No transaction around the test: the transport refuses to run inside one (the preflight's lock)."""

    def setUp(self):
        super().setUp()
        self.register()
        self.feeder = self.connect()
        self.binding = bindings.active(self.feeder)
        self.install.version = "0.3.0b1"
        self.confirmed = []
        self.tokens = [("tok-a", 4)]

    def command(self, send_in=20.0):
        now = time.time()
        return ap.Command(command_id=str(uuid.uuid4()), attempt_id=str(uuid.uuid4()), key=self.feeder.key,
                          contract=EXT_ID, control="feed", value=1, principal_class="admin", via="screen",
                          issued_at=now, send_by=now + send_in, binding_gen=self.binding.pk, auth_epoch=0)

    def attempt(self, *answers, cmd=None):
        d = Dispatch(*answers)
        t = execute.ExecuteTransport(dispatch=d, tokens=lambda _i: self.tokens)
        with mock.patch("broker.tokens.confirm_token", side_effect=lambda i, g: self.confirmed.append(g)):
            try:
                return t.execute(self.install, IMAGE, self.feeder, self.binding, cmd or self.command(),
                                 time.time()), d
            except NotSent as exc:
                return exc, d


class RequestTests(ExecuteBase):
    def test_one_signed_post_pinned_to_the_admitted_build(self):
        out, d = self.attempt(ok({"result": "accepted"}))
        self.assertEqual(out.result, execute.ACCEPTED)
        self.assertEqual(out.served, (IMAGE, "fp1"))
        [call] = d.calls
        self.assertEqual((call["app_id"], call["image"], call["method"], call["path"]),
                         ("petkit", IMAGE, "POST", execute.PATH))
        h = call["headers"]
        self.assertEqual(h["Content-Type"], "application/json")
        self.assertEqual(h[identity.HEADER_SIGNATURE_V2], identity.sign_v2(
            "tok-a", "POST", execute.PATH, int(h[identity.HEADER_TIME]), h[identity.HEADER_NONCE], "",
            identity.body_hash(call["raw"])))  # the body is signed, with the install's token
        b = call["body"]
        self.assertEqual(b["seam"], 1)
        self.assertEqual(b["appliance"], {"key": self.feeder.key, "type": FEEDER, "name": self.feeder.name,
                                          "extends": EXT_ID, "local_id": "d1"})
        self.assertEqual(b["fence"], {"image": "sha256:" + "a" * 64, "version": "0.3.0b1", "binding": self.binding.pk})
        self.assertEqual(ap.Command.from_dict(b["command"]).control, "feed")

    def test_the_timeout_is_the_send_by_plus_a_grace_clamped(self):
        _out, d = self.attempt(ok({"result": "accepted"}), cmd=self.command(send_in=5))
        self.assertAlmostEqual(d.calls[0]["timeout"], 15, delta=1)
        _out, d = self.attempt(ok({"result": "accepted"}), cmd=self.command(send_in=600))
        self.assertEqual(d.calls[0]["timeout"], execute.MAX_TIMEOUT)
        _out, d = self.attempt(ok({"result": "accepted"}), cmd=self.command(send_in=-60))
        self.assertEqual(d.calls[0]["timeout"], execute.MIN_TIMEOUT)

    def test_never_inside_a_transaction(self):
        """The connector's preflight takes the appliance's lock: a hub holding it here would deadlock."""
        with transaction.atomic(), self.assertRaises(RuntimeError):
            execute.ExecuteTransport(dispatch=Dispatch(), tokens=lambda _i: self.tokens).execute(
                self.install, IMAGE, self.feeder, self.binding, self.command(), time.time())

    def test_no_image_or_no_token_is_not_sent_and_nothing_dispatched(self):
        d = Dispatch()
        t = execute.ExecuteTransport(dispatch=d, tokens=lambda _i: [])
        with self.assertRaises(NotSent) as cm:
            t.execute(self.install, IMAGE, self.feeder, self.binding, self.command(), time.time())
        self.assertEqual(cm.exception.reason, "not_admitted")
        with self.assertRaises(NotSent):
            execute.ExecuteTransport(dispatch=d, tokens=lambda _i: self.tokens).execute(
                self.install, "", self.feeder, self.binding, self.command(), time.time())
        self.assertEqual(d.calls, [])

    def test_prepare_and_send_are_not_this_transports_path(self):
        t = execute.ExecuteTransport()
        self.assertIsNone(t.snapshot(1, None))
        for call in (lambda: t.prepare(1, None, [], 0), lambda: t.send(1, None, None, 0)):
            with self.assertRaises(NotSent):
                call()


#: Every way an attempt can end, and what it must be called. "not_sent:<reason>": nothing can have reached
#: the handler. "uncertain": it may have. "accepted".
MATRIX = [
    ("accepted", ok({"result": "accepted"}), "accepted"),
    ("connector refusal", ok({"result": "refused", "reason": "busy", "message": "feeding"}), "not_sent:busy"),
    ("connector fence refusal", ok({"result": "refused", "reason": "fence_mismatch"}), "not_sent:fence_mismatch"),
    ("unknown refusal reason", ok({"result": "refused", "reason": "dunno"}), "uncertain"),
    ("connector couldn't say", ok({"result": "uncertain"}), "uncertain"),
    ("unknown result", ok({"result": "done"}), "uncertain"),
    ("non-JSON 200", ok(b"<html>"), "uncertain"),
    ("truncated 200", ok(b'{"result": "acc'), "uncertain"),
    ("JSON list 200", ok([1]), "uncertain"),
    ("empty 200", ok(b""), "uncertain"),
    ("401 before the handler", ok(b"", status=401), "not_sent:fence_mismatch"),
    ("404 old runtime", ok(b"", status=404), "not_sent:connector_changed"),
    ("409 runtime fence", ok(b"", status=409), "not_sent:connector_changed"),
    ("500", ok(b"boom", status=500), "uncertain"),
    ("502 app didn't answer (via status)", ok(b"", status=502), "uncertain"),
    ("503", ok(b"", status=503), "uncertain"),
    ("answered by another build", ok({"result": "refused", "reason": "busy"}, served=OTHER), "uncertain"),
    ("4xx from another build", ok(b"", status=404, served=OTHER), "uncertain"),
    ("supervisor too old", supervisor.Unsupported("old"), "not_sent:not_admitted"),
    ("unpaired", supervisor.Unpaired("no pairing"), "not_sent:not_admitted"),
    ("supervisor disabled", supervisor.SupervisorDisabled("off"), "not_sent:not_admitted"),
    ("deadline spent before the ask", supervisor.DeadlineSpent("late"), "not_sent:not_admitted"),
    ("supervisor never reached", supervisor.NotSent("refused"), "not_sent:hub_unreachable"),
    ("another build runs", supervisor.Conflict("x", 409, {"kind": "image_mismatch"}), "not_sent:connector_changed"),
    ("app not running", supervisor.Conflict("x", 409, {"kind": "not_running"}), "not_sent:offline"),
    ("other conflict", supervisor.Conflict("x", 409, {"kind": "op_replayed"}), "uncertain"),
    ("no reply from the supervisor", supervisor.SupervisorNoReply("timeout"), "uncertain"),
    ("op replayed", supervisor.OpReplayed("replayed", 409, {"kind": "op_replayed"}), "uncertain"),
    ("502 app didn't answer (raised)", supervisor.SupervisorError("bad gateway", 502), "uncertain"),
    ("bad dispatch reply", supervisor.SupervisorError("malformed"), "uncertain"),
]


class FailureMatrixTests(ExecuteBase):
    def test_every_failure_mode(self):
        for name, answer, want in MATRIX:
            with self.subTest(name):
                out, d = self.attempt(answer)
                self.assertEqual(len(d.calls), 1, "exactly one send, never a retry")
                if want.startswith("not_sent:"):
                    self.assertIsInstance(out, NotSent)
                    self.assertEqual(out.reason, want.split(":", 1)[1])
                else:
                    self.assertIsInstance(out, execute.Outcome)
                    self.assertEqual(out.result, want)

    def test_the_matrix_covers_every_supervisor_error(self):
        """A new supervisor error class must be put in the matrix (and so classified on purpose)."""
        import inspect

        classes = {c for _n, c in inspect.getmembers(supervisor, inspect.isclass)
                   if issubclass(c, supervisor.SupervisorError) and c.__module__ == supervisor.__name__}
        covered = {type(a) for _n, a, _w in MATRIX if isinstance(a, BaseException)}
        ignored = {supervisor.SupervisorError, supervisor.SupervisorUnavailable, supervisor.NotFound,
                   supervisor.Invalid, supervisor.OpHeld}
        self.assertEqual(classes - covered - ignored, set())

    def test_every_uncertain_answer_is_never_reported_as_not_sent(self):
        for name, answer, want in MATRIX:
            if want != "uncertain":
                continue
            with self.subTest(name):
                out, _d = self.attempt(answer)
                self.assertNotIsInstance(out, NotSent)


class AuthRetryTests(ExecuteBase):
    """While a token change is pending the previous token signs first: the runtime's signature refusal
    comes before any handler runs, so exactly one retry with the next token is safe, and only for it."""

    def setUp(self):
        super().setUp()
        self.tokens = [("old", 4), ("new", 5)]

    def rejected(self):
        return ok(f"{AUTH_REJECTED}: stale".encode(), status=403)

    def test_one_retry_with_the_next_token_then_it_is_confirmed(self):
        out, d = self.attempt(self.rejected(), ok({"result": "accepted"}))
        self.assertEqual(out.result, execute.ACCEPTED)
        self.assertEqual(len(d.calls), 2)
        self.assertNotEqual(d.calls[0]["headers"], d.calls[1]["headers"])
        self.assertEqual(self.confirmed, [5])

    def test_a_second_rejection_is_not_retried_again(self):
        out, d = self.attempt(self.rejected(), self.rejected())
        self.assertIsInstance(out, NotSent)
        self.assertEqual(len(d.calls), 2)
        self.assertEqual(self.confirmed, [])

    def test_no_retry_for_anything_else(self):
        """Negative control: a retry on a lost reply or a 502 would be a second feed."""
        for answer in (supervisor.SupervisorNoReply("timeout"), ok(b"", status=502), ok(b"", status=403),
                       ok({"result": "uncertain"})):
            with self.subTest(answer=repr(answer)[:40]):
                _out, d = self.attempt(answer)
                self.assertEqual(len(d.calls), 1)

    def test_one_token_means_no_retry(self):
        self.tokens = [("only", 4)]
        out, d = self.attempt(self.rejected())
        self.assertIsInstance(out, NotSent)
        self.assertEqual(len(d.calls), 1)


class FenceTests(SimpleTestCase):
    def test_the_fence_names_the_digest_not_the_tag(self):
        install = mock.Mock(version="0.3.0b1")
        self.assertEqual(execute.fence(install, IMAGE, 7), {"image": "sha256:" + "a" * 64, "version": "0.3.0b1",
                                                            "binding": 7})
        self.assertEqual(execute.fence(mock.Mock(version=None), "sha256:x", "3")["binding"], 3)

    def test_classify_never_raises_for_garbage(self):
        for data in (None, 7, b"\xff\xfe", "{", b"null"):
            with self.subTest(data=data):
                self.assertEqual(execute.classify(200, data).result, execute.UNCERTAIN)


class BodyTests(ExecuteBase):
    def test_a_base_binding_names_no_extension(self):
        type(self.binding).objects.filter(pk=self.binding.pk).update(contract=FEEDER)
        self.binding.refresh_from_db()
        Appliance.objects.filter(pk=self.feeder.pk).update(local_id="")
        self.feeder.refresh_from_db()
        ref = execute.body(self.install, IMAGE, self.feeder, self.binding, self.command())["appliance"]
        self.assertNotIn("extends", ref)
        self.assertNotIn("local_id", ref)

    def test_only_an_sdk_command(self):
        with self.assertRaises(TypeError):
            execute.body(self.install, IMAGE, self.feeder, self.binding, {"control": "feed"})
