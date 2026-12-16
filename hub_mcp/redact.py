"""Server-side redaction for everything MCP sends out or records (§9 of the design).

A. Known secret values (env, vault, app tokens, the presented MCP token) are
   replaced by ``«secret:<label>»`` in every output.
B. Secret-shaped patterns (and secret-looking query parameter values) are
   scrubbed from log lines, audit args and error strings (not from tool
   results, so admin-intended output survives).
C. Voice transcript text is replaced by its length, whatever the stay.
"""
import json
import os
import re
import threading
import time

from django.conf import settings

MIN_LEN = 8
CACHE_TTL = 60.0
ENV_SECRETS = ("SECRET_KEY", "DB_PASSWORD", "DB_MIGRATE_PASSWORD", "HISTORY_DB_PASSWORD", "ADMIN_PASSWORD",
               "BDH_SUPERVISOR_TOKEN", "HUB_REMOTE_TOKEN", "SPOTIFY_CLIENT_SECRET")

PATTERNS = (
    (re.compile(r"(?i)\bauthorization:\s*\S+(\s+\S+)?"), "authorization: «redacted»"),
    (re.compile(r"\bBearer\s+[A-Za-z0-9._~+/-]{16,}"), "Bearer «redacted»"),
    (re.compile(r"\beyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}\b"), "«jwt»"),
    (re.compile(r"\bbdhmcp_[0-9a-f]{8}_[\w-]{20,}"), "«mcp-token»"),
    (re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|token|secret|password|passwd|pin)\b(\s*[=:]\s*)(?!«)\S+"),
     r"\1\2«redacted»"),
    (re.compile(r"://[^/\s:@]+:[^/\s@]+@"), "://«userinfo»@"),
    (re.compile(r"\bsk-[A-Za-z0-9]{20,}\b"), "«api-key»"),
    # Postgres echoes rows and keys in constraint errors; they may hold user text.
    (re.compile(r"(Failing row contains )\(.*\)"), r"\1(«row»)"),
    (re.compile(r"(Key \([^)]*\)=)\(.*?\)( already exists| is not present| is still referenced)"),
     r"\1(«value»)\2"),
)

VOICE_PATTERNS = (
    re.compile(r"(screen \S+: (?:user|assistant|telling the user): )(.*)"),
    re.compile(r"(; heard )(.*)"),
)

# Secret-looking query parameters (bdh-app-voice#47): the value of each parameter whose name
# is credential-looking, in a URL as a log line holds it (plain or percent-encoded, nested in
# a redirect target). The same contract as bdh_sdk.logredact (tests check parity when that
# is installed); a copy so the hub needn't pin the SDK that has it, and so lines written
# before it (old container logs) are redacted on the way out.
#
# The rule, in short (bdh_sdk.logredact's docstring has it in full; the vectors in
# tests/fixtures/logredact_vectors.json are a byte copy of the SDK's):
# - a parameter list starts after a raw ``?`` or ``#`` (the fragment is its own list), or at a
#   raw ``&``/``;`` directly followed by ``name=``; pairs split on raw ``&``/``;`` only (``%26``
#   inside a value is part of it); a fragment's leading route (``#/callback?``: starts with ``/`` or ``!``, no ``=`` before the ``?``) is kept and the
#   parameters after its first ``?`` scanned; a list ends at whitespace, a quote, ``<``, ``>``, ``\``;
# - a name is secret if, percent-decoded, it is in QUERY_EXACT or one of its words
#   (split on ``_ - . ~ +`` and camelCase) is in QUERY_WORDS: ``api_key``, ``X-Amz-Signature``
#   are, ``keyboard``, ``author`` are not;
# - a non-secret value holding a raw ``?``/``#`` is scanned as its own text; encoded nesting
#   (``%3F``, ``%23``, ``%26``, ``%3B``, ``%3D``) is a second scan over the whole line.
QUERY_MARK = "«redacted»"
QUERY_EXACT = frozenset({
    "screen", "sig", "code", "pin", "otp", "session", "ticket", "pwd", "jwt", "token", "key", "secret",
    "signature", "password", "passwd", "passcode", "credential", "credentials", "auth", "hmac", "apikey",
    "accesstoken", "authtoken", "idtoken", "refreshtoken", "clientsecret", "privatekey", "sessionid",
    "jsessionid", "phpsessid",
})
QUERY_WORDS = frozenset({
    "token", "key", "secret", "signature", "sig", "password", "passwd", "pwd", "passcode", "credential",
    "credentials", "auth", "hmac", "jwt", "otp", "apikey", "sessionid",
})
_Q_NAME = re.compile(r"[A-Za-z0-9._~%+-]+\Z")
_Q_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_Q_SPLIT = re.compile(r"[_.~+-]+")
_Q_RAW_AHEAD = re.compile(r"[A-Za-z0-9._~%+-]+=")
_Q_ENC_AHEAD = re.compile(r"(?i)(?:(?!%3d|%3f|%26|%3b|%23)[A-Za-z0-9._~%+-])+%3d")
_Q_STOPS = frozenset("\"'<>\\")
_Q_RAW = (("?",), ("#",), ("&", ";"), "=")
_Q_ENC = (("%3f",), ("%23",), ("%26", "%3b"), "%3d")
ROUTE_STARTS = ("/", "!")
ROUTE_STARTS_ENC = ("/", "!", "%2f", "%21")


def query_secret_name(name):
    from urllib.parse import unquote

    for _ in range(3):
        decoded = unquote(name)
        if decoded == name:
            break
        name = decoded
    name = name.strip()
    if name.lower() in QUERY_EXACT:
        return True
    return any(w.lower() in QUERY_WORDS for w in _Q_SPLIT.split(_Q_CAMEL.sub("_", name)) if w)


class _QueryScan:
    def __init__(self, mark):
        self.mark, self.n = mark, 0

    @staticmethod
    def stop(c):
        return c.isspace() or c in _Q_STOPS

    @staticmethod
    def at(text, i, tokens, enc):
        for t in tokens:
            part = text[i:i + len(t)]
            if (part.lower() if enc else part) == t:
                return len(t)
        return 0

    @staticmethod
    def ahead(text, j, enc):
        return (_Q_ENC_AHEAD if enc else _Q_RAW_AHEAD).match(text, j) is not None

    def pair(self, pair, enc, out):
        eq = _Q_ENC[3] if enc else "="
        idx = pair.lower().find(eq) if enc else pair.find(eq)
        if idx <= 0:
            out.append(pair)
            return
        name, sep, value = pair[:idx], pair[idx:idx + len(eq)], pair[idx + len(eq):]
        if value and value != self.mark and _Q_NAME.match(name) and query_secret_name(name):
            out.append(name + sep + self.mark)
            self.n += 1
        elif not enc and ("?" in value or "#" in value):
            out.append(name + sep + self.scan(value, False))
        else:
            out.append(pair)

    def list(self, text, i, enc, frag, out):
        qstart, fstart, seps, eq = _Q_ENC if enc else _Q_RAW
        n = len(text)
        # A fragment is a route (#/callback?screen=...) only if it starts with / or ! and has no
        # = before its first ?; otherwise (#token=ab?cd) it is one parameter list.
        route = frag and self.at(text, i, ROUTE_STARTS_ENC if enc else ROUTE_STARTS, enc) > 0
        while True:
            j = i
            while j < n:
                c = text[j]
                if self.stop(c) or (enc and c in "&;#"):
                    break
                if self.at(text, j, seps, enc) or (not frag and self.at(text, j, fstart, enc)):
                    break
                if route and self.at(text, j, (eq,), enc):
                    route = False  # an assignment before the ?: a parameter list, not a route
                if route and self.at(text, j, qstart, enc):
                    break
                j += 1
            if route and j < n:
                q = self.at(text, j, qstart, enc)
                if q:
                    # keep the route and its ?; what follows is the parameter list
                    out.append(text[i:j + q])
                    i = j + q
                    route = False
                    continue
            route = False
            self.pair(text[i:j], enc, out)
            if j >= n or self.stop(text[j]):
                return j
            k = self.at(text, j, seps, enc)
            if k:
                out.append(text[j:j + k])
                i = j + k
                continue
            k = 0 if frag else self.at(text, j, fstart, enc)
            if k:
                out.append(text[j:j + k])
                return self.list(text, j + k, enc, True, out)
            return j

    def scan(self, text, enc):
        qstart, fstart, seps, _ = _Q_ENC if enc else _Q_RAW
        out, i, n = [], 0, len(text)
        if enc and self.ahead(text, 0, enc):
            i = self.list(text, 0, enc, False, out)
        while i < n:
            k = self.at(text, i, qstart, enc)
            if k:
                out.append(text[i:i + k])
                i = self.list(text, i + k, enc, False, out)
                continue
            k = self.at(text, i, fstart, enc)
            if k:
                out.append(text[i:i + k])
                i = self.list(text, i + k, enc, True, out)
                continue
            k = self.at(text, i, seps, enc)
            if k and self.ahead(text, i + k, enc):
                out.append(text[i:i + k])
                i = self.list(text, i + k, enc, False, out)
                continue
            if enc and text[i] == "=" and self.ahead(text, i + 1, enc):
                out.append("=")
                i = self.list(text, i + 1, enc, False, out)
                continue
            out.append(text[i])
            i += 1
        return "".join(out)


def query_secrets(text, mark=QUERY_MARK):
    """``(text, n)``: ``text`` with ``n`` secret-looking query values replaced by ``mark``."""
    has_enc = "%3d" in text.lower()
    if "=" not in text and not has_enc:
        return text, 0
    scan = _QueryScan(mark)
    if "=" in text:
        text = scan.scan(text, False)
    if has_enc:
        text = scan.scan(text, True)
    return text, scan.n


_lock = threading.Lock()
_known = {"at": 0.0, "values": ()}


def _length(match):
    return f"{match.group(1)}({len(match.group(2))} chars)"


def _gather():
    """``[(value, label)]``, longest first, so a secret containing another wins."""
    found = {}

    def add(value, label):
        if isinstance(value, str) and len(value) >= MIN_LEN:
            found.setdefault(value, label)

    for name in ENV_SECRETS:
        add(os.environ.get(name, ""), name)
    add(getattr(settings, "SECRET_KEY", ""), "SECRET_KEY")
    add((settings.DATABASES.get("default") or {}).get("PASSWORD", ""), "DB_PASSWORD")
    add((settings.DATABASES.get("history") or {}).get("PASSWORD", ""), "HISTORY_DB_PASSWORD")
    exempt = set(getattr(settings, "MCP_SCRUB_EXEMPT", ()) or ())
    try:
        from hub_settings import vault
        from hub_settings.models import AppSecret, AppSetting

        if vault.available():
            for row in AppSecret.objects.all():
                label = f"{row.app_id}.{row.name}"
                if label in exempt:
                    continue
                try:
                    add(vault.decrypt(row.app_id, row.name, row.key_id, row.nonce, row.ciphertext), label)
                except Exception:  # noqa: BLE001 - an undecryptable row has nothing to scrub
                    continue
        # Settings that predate the vault and may still hold a secret in plain text.
        for row in AppSetting.objects.all():
            label = f"{row.app_id}.{row.key}"
            if label not in exempt and vault.is_legacy(row.app_id, row.key):
                add(row.value, label)
    except Exception:  # noqa: BLE001 - scrub what we have rather than fail the request
        pass
    try:
        from broker.models import AppInstall
        from broker.tokens import previous_token, token_for

        for install in AppInstall.objects.all():
            add(token_for(install), f"app_token.{install.app_id}")
            add(previous_token(install), f"app_token.{install.app_id}.previous")
    except Exception:  # noqa: BLE001
        pass
    return tuple(sorted(found.items(), key=lambda item: -len(item[0])))


def known_values(now=None):
    now = time.monotonic() if now is None else now
    with _lock:
        if _known["at"] and now - _known["at"] < CACHE_TTL:
            return _known["values"]
    values = _gather()
    with _lock:
        _known.update(at=now, values=values)
    return values


def reset():
    with _lock:
        _known.update(at=0.0, values=())


class Scrubber:
    """Scrubs strings for one request; ``extra`` adds per-request secrets (the presented token)."""

    def __init__(self, extra=()):
        values = list(known_values())
        for value, label in extra:
            if isinstance(value, str) and len(value) >= MIN_LEN:
                values.append((value, label))
        self.values = sorted(values, key=lambda item: -len(item[0]))
        self.count = 0

    def known(self, text):
        for value, label in self.values:
            if value in text:
                self.count += text.count(value)
                text = text.replace(value, f"«secret:{label}»")
        return text

    def patterns(self, text):
        # First, so the broader ``token=...`` rule below doesn't swallow the rest of a URL.
        text, n = query_secrets(text)
        self.count += n
        for pattern, repl in PATTERNS:
            text, n = pattern.subn(repl, text)
            self.count += n
        return text

    def log_line(self, text, app=None):
        text = self.patterns(self.known(text))
        if app == "voice":
            for pattern in VOICE_PATTERNS:
                text, n = pattern.subn(_length, text)
                self.count += n
        return text

    def text(self, text):
        """Errors and other free text: known values and patterns."""
        return self.patterns(self.known(str(text)))

    def result(self, value):
        """Tool results: known values only, on every string in the structure."""
        if isinstance(value, str):
            return self.known(value)
        if isinstance(value, dict):
            return {self.result(k) if isinstance(k, str) else k: self.result(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [self.result(v) for v in value]
        return value

    def args(self, value, limit=2048):
        """Audit args: known values and patterns, capped at ``limit`` bytes of JSON."""
        def walk(item):
            if isinstance(item, str):
                return self.text(item)
            if isinstance(item, dict):
                return {str(k)[:60]: walk(v) for k, v in item.items()}
            if isinstance(item, (list, tuple)):
                return [walk(v) for v in item]
            return item

        cleaned = walk(value)
        text = json.dumps(cleaned, separators=(",", ":"), ensure_ascii=False, default=str)
        if len(text.encode()) <= limit:
            return cleaned
        return {"_truncated": text.encode()[:limit - 40].decode("utf-8", "ignore")}
