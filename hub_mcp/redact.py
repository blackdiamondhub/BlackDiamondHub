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
# tests/fixtures/logredact_vectors.json are a byte copy of the SDK's). It is anchored on
# names, not on URL structure:
# - a name is a run of ``A-Z a-z 0-9 . _ ~ + -`` and percent escapes other than
#   ``%3D %3F %26 %23 %2F %3B``; it counts when it follows a boundary (start, whitespace,
#   ``? & # ; / ! " ' ( , =``, or ``%3F %26 %23 %2F %3B`` in any case) and is followed by
#   ``=`` or ``%3D``;
# - a name is secret if, percent-decoded, it is in QUERY_EXACT or one of its words
#   (split on ``_ - . ~ +`` and camelCase) is in QUERY_WORDS: ``api_key``, ``X-Amz-Signature``
#   are, ``keyboard``, ``author`` are not;
# - after ``=`` a value runs to a raw ``&``, ``#``, whitespace, ``"``, ``'``, ``<``, ``>`` or
#   the end (a ``%26``, ``;``, ``?`` or backslash in it is part of it); after ``%3D`` it also
#   stops at ``%26`` and ``%23``; a non-secret value is scanned on, so nested targets count.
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
_Q_CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_Q_SPLIT = re.compile(r"[_.~+-]+")
_Q_NAME_CHARS = frozenset("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789._~+-")
_Q_HEX = frozenset("0123456789ABCDEFabcdef")
_Q_BOUNDARY = frozenset("?&#;/!\"'(,=")
_Q_BOUNDARY_ENC = frozenset({"%3f", "%26", "%23", "%2f", "%3b"})
_Q_NOT_NAME_ENC = _Q_BOUNDARY_ENC | {"%3d"}
_Q_VALUE_STOPS = frozenset("&#\"'<>")
_Q_VALUE_STOPS_ENC = frozenset({"%26", "%23"})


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


def _q_boundary(text, i):
    if i == 0:
        return True
    c = text[i - 1]
    return c.isspace() or c in _Q_BOUNDARY or (i >= 3 and text[i - 3:i].lower() in _Q_BOUNDARY_ENC)


def _q_name_end(text, i):
    j, n = i, len(text)
    while j < n:
        c = text[j]
        if c in _Q_NAME_CHARS:
            j += 1
        elif (c == "%" and j + 2 < n and text[j + 1] in _Q_HEX and text[j + 2] in _Q_HEX
              and text[j:j + 3].lower() not in _Q_NOT_NAME_ENC):
            j += 3
        else:
            break
    return j


def _q_value_end(text, j, enc):
    n = len(text)
    while j < n:
        c = text[j]
        if c.isspace() or c in _Q_VALUE_STOPS or (enc and c == "%" and text[j:j + 3].lower() in _Q_VALUE_STOPS_ENC):
            break
        j += 1
    return j


def query_secrets(text, mark=QUERY_MARK):
    """``(text, n)``: ``text`` with ``n`` secret-looking query values replaced by ``mark``."""
    if "=" not in text and "%3d" not in text.lower():
        return text, 0
    out, last, count, i, n = [], 0, 0, 0, len(text)
    while i < n:
        if not _q_boundary(text, i):
            i += 1
            continue
        j = _q_name_end(text, i)
        if j == i:
            i += 1
            continue
        if text.startswith("=", j):
            v, enc = j + 1, False
        elif text[j:j + 3].lower() == "%3d":
            v, enc = j + 3, True
        else:
            i = j
            continue
        if not query_secret_name(text[i:j]):
            i = v  # scan on inside a non-secret value (a nested redirect target)
            continue
        e = _q_value_end(text, v, enc)
        if e > v and text[v:e] != mark:
            out.append(text[last:v])
            out.append(mark)
            last = e
            count += 1
        i = max(e, v)
    if not count:
        return text, 0
    out.append(text[last:])
    return "".join(out), count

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
