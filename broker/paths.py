"""Strict paths from container apps, for URLs the hub builds on its own origin.

An app names its own pages and media by path (tile and card links, alert
popups, saver images, assistant ``show``/``open``). The hub puts them under
``/apps/<app>/`` and a browser then resolves them, so anything a browser would
normalise (``..`` segments, raw or percent-encoded, backslashes, tabs and
newlines it strips, ``//`` that turns into a host) could land the screen on a
hub page or another app. :func:`app_path` refuses all of that rather than
trying to repair it, and :func:`app_url` re-checks the joined URL.
"""
import posixpath
import re
from urllib.parse import parse_qsl, quote, unquote, urlencode, urlsplit

MAX_LEN = 512

# Printable ASCII without space, backslash, '#' or what a browser would
# percent-encode in a path ("<>`{}): everything else is refused (control
# characters, whitespace the URL parser strips, non-ASCII look-alikes).
_CHARS = re.compile(r"^[\x21-\x7e]*$")
_ENCODED_BY_BROWSERS = re.compile(r'["<>`{}]')
_PCT = re.compile(r"%(?![0-9A-Fa-f]{2})")
# Encoded dots and separators, '%' itself (double encoding) and control characters.
_BAD_PCT = re.compile(r"%(2e|2f|5c|25|[01][0-9a-f]|7f)", re.I)
_APP_ID = re.compile(r"^[A-Za-z0-9][\w-]{0,63}$")


def app_path(path):
    """``path`` as a canonical path within an app (``/x/y?q=1``), or None.

    The first segment can't start with ``_``: those are the hub's own routes
    under ``/apps/<app>/`` (``_bare``, ``_raw``, ``_bdh``) and the broker's
    (``_nav``). The query is re-encoded; fragments aren't allowed.
    """
    if not isinstance(path, str) or not path or len(path) > MAX_LEN:
        return None
    if not _CHARS.match(path) or "\\" in path or "#" in path or _ENCODED_BY_BROWSERS.search(path):
        return None
    if not path.startswith("/") or path.startswith("//"):
        return None
    if _PCT.search(path) or _BAD_PCT.search(path):
        return None
    raw, sep, query = path.partition("?")
    if "//" in raw:
        return None
    segments = raw.split("/")[1:]
    if segments[0].startswith("_"):
        return None
    for seg in segments:
        if unquote(seg) in (".", ".."):
            return None
    if posixpath.normpath(raw).rstrip("/") != raw.rstrip("/"):
        return None
    if sep:
        pairs = parse_qsl(query, keep_blank_values=True)
        query = urlencode(pairs, quote_via=quote, safe="")
    return raw + ("?" + query if query else "")


def app_url(app_id, path, route=""):
    """``/apps/<app_id><route><path>`` for a strict :func:`app_path`, or None.

    ``route`` is one of the hub's own routes (``/_bare``, ``/_raw``). The
    result is parsed again and must still be inside ``/apps/<app_id>/``.
    """
    clean = app_path(path)
    if clean is None or not isinstance(app_id, str) or not _APP_ID.match(app_id) \
            or route not in ("", "/_bare", "/_raw"):
        return None
    base = f"/apps/{app_id}"
    url = base + route + clean
    parts = urlsplit(url)
    if parts.scheme or parts.netloc or parts.fragment:
        return None
    if not (parts.path + "/").startswith(base + route + "/"):
        return None
    if posixpath.normpath(parts.path).rstrip("/") != parts.path.rstrip("/"):
        return None
    return url


def is_app_url(url, app_id):
    """Whether ``url`` is exactly what :func:`app_url` builds for ``app_id``'s pages."""
    if not isinstance(url, str) or not url.startswith(f"/apps/{app_id}/"):
        return False
    return app_url(app_id, url[len(f"/apps/{app_id}"):]) == url
