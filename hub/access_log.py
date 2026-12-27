"""Daphne's access log without signatures.

Daphne writes every request line, query string included, to stdout (the hub's
``docker logs``). Signed links such as the wall-screen speech clips
(``/speech/clip/<hash>.mp3?exp=..&sig=..``) carry their key in the query, and a log
line must never be a working link. :func:`install` makes the access log drop the
query string of every request it writes; the path stays, so the log is still useful.
"""

import re

_QUERY = re.compile(r"\?[^\s\"]*")


def redact(request_line):
    """``request_line`` ("GET /path?query") with the query string replaced by ``?…``."""
    return _QUERY.sub("?…", request_line or "")


def install():
    """Patch daphne's access logger (idempotent; a no-op without daphne)."""
    try:
        from daphne.access import AccessLogGenerator
    except ImportError:  # pragma: no cover - the hub always ships daphne
        return
    if getattr(AccessLogGenerator.write_entry, "_bdh_redacted", False):
        return
    original = AccessLogGenerator.write_entry

    def write_entry(self, host, date, request, *args, **kwargs):
        return original(self, host, date, redact(request), *args, **kwargs)

    write_entry._bdh_redacted = True
    AccessLogGenerator.write_entry = write_entry
