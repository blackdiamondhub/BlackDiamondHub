"""Per-process hub log files, so the MCP ``app_logs`` tool can read the hub's logs.

The hub can't read its own ``docker logs`` and its processes are separate, so
each long-running process the entrypoint starts sets ``BDH_PROCESS`` (``web``,
``mcp``, ``autoupdate``, ``siteinstall``, ``guestverify``) and writes
``<BDH_LOG_DIR>/hub-<process>.log`` (1 MB, two backups). Unset (tests,
``runserver``, one-off commands) means no file.

The files are inside the container: they're lost when it's recreated.
"""
import logging
import logging.handlers
import os
import time

from django.conf import settings

PROCESSES = ("web", "mcp", "autoupdate", "siteinstall", "guestverify")
MAX_BYTES = 1024 * 1024
BACKUPS = 2
FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
DATEFMT = "%Y-%m-%dT%H:%M:%SZ"

_installed = {"handler": None}


class _UtcFormatter(logging.Formatter):
    converter = time.gmtime


def process():
    name = os.environ.get("BDH_PROCESS", "")
    return name if name in PROCESSES else ""


def path_for(name):
    return os.path.join(settings.BDH_LOG_DIR, f"hub-{name}.log")


def install():
    """Attach the file handler to the root logger (once), when ``BDH_PROCESS`` is set."""
    name = process()
    if not name or _installed["handler"] is not None:
        return None
    try:
        os.makedirs(settings.BDH_LOG_DIR, exist_ok=True)
        handler = logging.handlers.RotatingFileHandler(path_for(name), maxBytes=MAX_BYTES,
                                                       backupCount=BACKUPS, encoding="utf-8")
    except OSError as exc:
        logging.getLogger(__name__).warning("no hub log file for %s: %s", name, exc)
        return None
    handler.setLevel(logging.INFO)
    handler.setFormatter(_UtcFormatter(FORMAT, DATEFMT))
    root = logging.getLogger()
    if not root.handlers:
        # Without a handler Python prints warnings to stderr (logging.lastResort);
        # keep doing that once the file handler is the root's first.
        console = logging.StreamHandler()
        console.setLevel(logging.WARNING)
        root.addHandler(console)
    if root.level == logging.NOTSET or root.level > logging.INFO:
        root.setLevel(logging.INFO)
    root.addHandler(handler)
    _installed["handler"] = handler
    return handler


def read(name):
    """The lines of ``name``'s log, oldest first, across the backups."""
    base = path_for(name)
    lines = []
    for path in [f"{base}.{n}" for n in range(BACKUPS, 0, -1)] + [base]:
        try:
            with open(path, encoding="utf-8", errors="replace") as fh:
                lines.extend(fh.read().splitlines())
        except OSError:
            continue
    return lines
