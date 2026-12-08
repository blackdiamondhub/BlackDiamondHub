"""The execute transport (M5, seam S4): the connector makes the write.

The hub sends one signed ``POST /_bdh/appliances/execute`` per attempt, pinned to the admitted build
through the supervisor (``supervisor.dispatch``: forwarded only while that build runs). The connector's
``execute`` calls ``appliances.preflight`` right before its one vendor write; that takes the command's
write permit (:mod:`appliances.connector_ops`). So the hub never holds the appliance's lock while it
waits here (the preflight needs it): the pipeline's execute branch commits the attempt as ``sending``
first, then calls :meth:`ExecuteTransport.execute` (M5 H2 wires it).

Exactly one send per attempt, and every failure is classified once:

- :class:`~appliances.control.transport.NotSent` only when nothing can have reached the connector's
  handler: the supervisor was never reached or refused before forwarding (another build runs, the app
  isn't running, a supervisor too old to pin), the hub has no token to sign with, or the app's answer
  says so (a 4xx: the handler didn't run; a 200 ``refused`` with a connector reason).
- :class:`Outcome` ``uncertain`` for everything else: a lost or unreadable reply, a 502 (the app didn't
  answer: it may have been mid-write), any 5xx, a malformed 200. Never retried: a retry is a second
  write.
- :class:`Outcome` ``accepted`` for the connector's ``accepted``; ``confirmed`` for its ``confirmed`` (SDK
  0.67, §13.4: the vendor positively confirmed the write). Only a generation that declared
  ``execute_results: 2`` at the attempt's preflight may settle a class-C command with it
  (``execute_path.record``); for anyone else it counts as ``accepted``.
"""
import json
import logging
from dataclasses import dataclass

from bdh_sdk import appliances as ap

from .common import EXECUTE
from .transport import NotSent, Transport

log = logging.getLogger(__name__)

PATH = "/_bdh/appliances/execute"
#: The longest the supervisor may wait for the connector's answer, past the attempt's send-by.
ANSWER_GRACE = 10.0
MIN_TIMEOUT, MAX_TIMEOUT = 2.0, 30.0

ACCEPTED, REFUSED, UNCERTAIN, CONFIRMED = "accepted", "refused", "uncertain", "confirmed"


@dataclass(frozen=True)
class Outcome:
    result: str  # accepted | confirmed | refused | uncertain
    reason: str = ""
    message: str = ""
    served: tuple = ()  # (image, token fingerprint) of the container that answered, per the supervisor


def fence(install, image, binding_pk):
    """The S4 fence the SDK checks against its container's environment (``BDH_IMAGE_DIGEST``,
    ``BDH_APP_VERSION``) and its binding."""
    digest = (image or "").rpartition("@")[2] if "@" in (image or "") else (image or "")
    return {"image": digest, "version": install.version or "", "binding": int(binding_pk)}


def body(install, image, appliance, binding, command, authority=None):
    """The request body: ``{"seam": 1, "appliance", "command", "fence"}``. ``command`` is the S2/S4
    envelope (``bdh_sdk.appliances.Command``); ``binding`` the active binding (its contract names an
    extension, when the connector declared one)."""
    from bdh_sdk import appliance_contracts as contracts

    extends = binding.contract if contracts.is_extension_id(binding.contract) else None
    ref = ap.ApplianceRef(appliance.key, appliance.type, appliance.name, extends=extends,
                          local_id=appliance.local_id).to_dict()
    if not isinstance(command, ap.Command):
        raise TypeError("command must be a bdh_sdk.appliances.Command")
    cmd = command.to_dict()
    if authority:
        # §12: the admitted authority the command was accepted under. SDKs before the fence ignore it
        # (``Command.from_dict`` reads only its own fields); the fenced SDK checks preflight's echo of it.
        cmd["authority"] = authority
    return {"seam": 1, "appliance": ref, "command": cmd, "fence": fence(install, image, binding.pk)}


def classify(status, data):
    """The connector's answer as an :class:`Outcome`; raises :class:`NotSent` for one that says the
    handler didn't run. Anything unreadable is ``uncertain``."""
    if 400 <= status < 500:
        raise NotSent("fence_mismatch" if status in (401, 403) else "connector_changed",
                      f"the connector answered HTTP {status}")
    if status != 200:
        return Outcome(UNCERTAIN, "send_error", f"HTTP {status}")
    try:
        answer = json.loads(data.decode("utf-8")) if isinstance(data, (bytes, bytearray)) else json.loads(data)
    except (ValueError, UnicodeDecodeError, AttributeError, TypeError):
        return Outcome(UNCERTAIN, "send_error", "the answer isn't JSON")
    if not isinstance(answer, dict):
        return Outcome(UNCERTAIN, "send_error", "the answer isn't an object")
    result = answer.get("result")
    if result == ACCEPTED:
        return Outcome(ACCEPTED)
    if result == CONFIRMED:
        return Outcome(CONFIRMED)
    if result == REFUSED:
        reason = answer.get("reason")
        if reason in ap.CONNECTOR_REASONS:
            raise NotSent(reason, str(answer.get("message") or "")[:200])
        return Outcome(UNCERTAIN, "send_error", f"unknown refusal {reason!r}")
    if result == UNCERTAIN:
        return Outcome(UNCERTAIN, "send_error", "the connector couldn't say")
    return Outcome(UNCERTAIN, "send_error", f"unknown result {result!r}")


class ExecuteTransport(Transport):
    """The connector writes. There is no translate stage (:meth:`prepare`/:meth:`snapshot`): the hub sends
    the command itself, checked against the contract at accept."""

    name = EXECUTE

    def __init__(self, dispatch=None, tokens=None):
        self._dispatch = dispatch  # tests: (app_id, image, method, path, headers, body, timeout) -> tuple
        self._tokens = tokens  # tests: install -> [(token, generation)]

    def snapshot(self, appliance_pk, ticket):
        return None

    def prepare(self, appliance_pk, ticket, commands, now_ts):
        raise NotSent("invalid_translation", "the execute transport takes the command as it is")

    def send(self, appliance_pk, ticket, translated, send_by_ts, wait=None):
        raise NotSent("invalid_translation", "the execute transport is called through execute()")

    def execute(self, install, image, appliance, binding, command, now_ts, authority=None):
        """Send ``command`` (one attempt) to ``install`` pinned to ``image``. Returns an :class:`Outcome`;
        raises :class:`NotSent` only when nothing can have reached the handler. Called with no
        transaction open (the connector's preflight takes the appliance's lock)."""
        from django.db import connection

        from broker import supervisor
        from broker.remote import auth_rejected, signed_headers
        from broker.tokens import confirm_token, signing_tokens

        if connection.in_atomic_block:
            raise RuntimeError("execute() must not run inside a transaction: the preflight needs the lock")
        if not image:
            raise NotSent("not_admitted", "no admitted build to pin the call to")
        payload = json.dumps(body(install, image, appliance, binding, command, authority),
                             separators=(",", ":")).encode()
        timeout = max(MIN_TIMEOUT, min(MAX_TIMEOUT, float(command.send_by) - now_ts + ANSWER_GRACE))
        tokens = (self._tokens or signing_tokens)(install)
        if not tokens:
            raise NotSent("not_admitted", "no token to sign with")
        dispatch = self._dispatch or supervisor.dispatch

        def send(token):
            headers = signed_headers(token, "POST", PATH, body=payload)
            headers["Content-Type"] = "application/json"
            return dispatch(install.app_id, image, "POST", PATH, headers, payload, timeout)

        try:
            reply = send(tokens[0][0])
            # While a token change is pending the previous token signs first; the runtime's auth refusal
            # comes before any handler runs, so one retry with the next token can't be a second write
            # (as remote.send_signed). Any other answer is final.
            if len(tokens) > 1 and auth_rejected(reply[0], _text(reply[2])):
                reply = send(tokens[1][0])
                if reply[0] < 400:
                    confirm_token(install, tokens[1][1])
            status, _ctype, data, served, token_fp = reply
        except (supervisor.Unsupported, supervisor.SupervisorDisabled, supervisor.DeadlineSpent) as exc:
            raise NotSent("not_admitted", str(exc)) from None
        except supervisor.Conflict as exc:
            if exc.kind in ("image_mismatch", "not_running"):
                raise NotSent("connector_changed" if exc.kind == "image_mismatch" else "offline",
                              exc.kind) from None
            log.warning("execute %s: supervisor conflict %s", command.attempt_id, exc.kind)
            return Outcome(UNCERTAIN, "send_error", f"supervisor: {exc.kind}")
        except supervisor.NotSent as exc:
            raise NotSent("hub_unreachable", f"supervisor: {exc}") from None
        except supervisor.SupervisorError as exc:  # 502 (the app didn't answer), no reply, anything else
            log.warning("execute %s: outcome unknown (%s)", command.attempt_id, exc)
            return Outcome(UNCERTAIN, "send_error", "no answer from the connector")
        from broker.services import _same_build

        if not _same_build(served, image):
            # Another build answered: whatever it did, this attempt can't be called not sent.
            return Outcome(UNCERTAIN, "send_error", "answered by another build", (served, token_fp))
        out = classify(status, data)
        return Outcome(out.result, out.reason, out.message, (served, token_fp))


def _text(data):
    try:
        return (data or b"").decode("utf-8", "replace")
    except AttributeError:
        return str(data or "")
