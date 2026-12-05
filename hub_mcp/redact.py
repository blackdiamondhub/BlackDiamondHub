"""Server-side redaction for everything MCP sends out or records (§9 of the design).

A. Known secret values (env, vault, app tokens, the presented MCP token) are
   replaced by ``«secret:<label>»`` in every output.
B. Secret-shaped patterns are scrubbed from log lines, audit args and error
   strings (not from tool results, so admin-intended output survives).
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
