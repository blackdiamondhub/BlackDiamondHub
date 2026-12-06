"""Ops only the hub's gateway may call (``gateway.*``).

They are not in ``rpc.OPS``, so no app token, grant or permission can reach
them, and the gateway's credential reaches nothing else: ``views.rpc``
sends ``gateway.*`` here before any app authentication, and refuses a
gateway token on every other op.

Audit: refusals only (who tried, never what was in the body). Accepted
reports arrive about once a minute and would bury everything else in the
audit log; the report ledger (``egress.GatewayReport``) records each one.
"""
import json
import logging
import time

from django.http import JsonResponse

from egress import auth, schema
from egress import ingest as egress_ingest
from egress.ingest import Duplicate

log = logging.getLogger(__name__)

GATEWAY_OPS = frozenset({"gateway.egress_report"})
MAX_BODY = 256 * 1024
RATE = (0.5, 30.0)  # reports per second, burst: the gateway sends about one a minute
AUDIT_NAME = "(gateway)"


def _sized(resp):
    """Every gateway answer carries Content-Length. Daphne otherwise sends a
    chunked body, and the gateway reads exactly Content-Length bytes of a
    200 for its ``{"result": {"ack": <seq>}}``: without it, no answer is an
    ACK and each report is accepted, then resent and answered 409."""
    resp["Content-Length"] = str(len(resp.content))
    return resp


def _error(code, message, status, retry_after=None):
    resp = JsonResponse({"ok": False, "error": {"code": code, "message": message}}, status=status)
    if retry_after is not None:
        resp["Retry-After"] = str(retry_after)
    return _sized(resp)


class _Bucket:
    def __init__(self, rate, burst):
        self.rate, self.burst = rate, burst
        self.tokens, self.last = burst, None

    def take(self, now=None):
        now = time.monotonic() if now is None else now
        if self.last is not None:
            self.tokens = min(self.burst, self.tokens + (now - self.last) * self.rate)
        self.last = now
        if self.tokens < 1:
            return False
        self.tokens -= 1
        return True


bucket = _Bucket(*RATE)


def is_gateway_token(token):
    return bool(token) and token.startswith(auth.PREFIX)


UNKNOWN_OP = "gateway.(unknown)"


def audit_op(op):
    """The op name as it may be audited: a known one, else a fixed category
    (the path is the caller's text and is never written to the audit log)."""
    return op if op in GATEWAY_OPS else UNKNOWN_OP


def dispatch(request, op, token, audit):
    """Handle ``gateway.*``. ``audit(name, op, allowed, detail)`` records refusals."""
    op_name = audit_op(op)
    if request.method != "POST":
        return _error("invalid", "POST only", 405)
    verdict = auth.check(request.META.get("REMOTE_ADDR", ""), token)
    if verdict == auth.NO_TOKEN:
        audit(AUDIT_NAME, op_name, False, "no token")
        return _error("unauthorized", "token required", 401)
    if verdict == auth.UNAVAILABLE:
        return _error("unavailable", "try again later", 503, retry_after=auth.RETRY_AFTER)
    if verdict != auth.OK:
        audit(AUDIT_NAME, op_name, False, "refused")
        return _error("forbidden", "not the gateway", 403)
    if op not in GATEWAY_OPS:
        audit(AUDIT_NAME, op_name, False, "unknown op")
        return _error("unknown_op", "no such op", 404)
    try:
        declared = int(request.META.get("CONTENT_LENGTH") or 0)
    except ValueError:
        declared = 0
    if declared > MAX_BODY:
        return _error("too_large", "request too large", 413)
    raw = request.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        return _error("too_large", "request too large", 413)
    if not bucket.take():
        return _error("rate_limited", "slow down", 429, retry_after=2)
    try:
        env = json.loads(raw)
    except ValueError:
        return _error("invalid", "body must be JSON", 400)
    try:
        schema.envelope(env, int(time.time()))
    except schema.Invalid as exc:
        audit(AUDIT_NAME, op_name, False, f"invalid: {exc}")
        return _error("invalid", str(exc), 422)
    counts = {}
    try:
        result = egress_ingest.ingest(env, counts=counts)
    except Duplicate:
        return _error("duplicate", "already stored", 409)
    except Exception as exc:
        # The type only: a database error's message can quote the row (names).
        log.error("connection report not stored: %s", type(exc).__name__)
        return _error("error", type(exc).__name__, 500)
    if counts.get("rejected"):
        # A report the gateway can't have made (it never connects to a local
        # address): stored as a gap, and audited as a count only.
        audit(AUDIT_NAME, op_name, False, f"rows refused: {counts['rejected']} connection(s) to a non-public address")
    return _sized(JsonResponse({"ok": True, "result": result}))
