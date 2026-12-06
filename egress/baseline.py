"""What each app normally talks to: the catalog's ``egress-baseline.json``.

The file sits next to ``catalog.json`` (``{"v": 1, "apps": {"<id>":
{"domains": [...], "note": "..."}}}``) and is app-level, so it covers every
version at both hubs. The hub fetches it at most hourly from the waker tick
(ETag; a missing or bad file keeps the last copy) and keeps it in
``EgressState``. An app with an entry is *seeded*: a domain it hasn't listed
is New and can reach the daily push. An app without one is *unseeded*: the
hub records its domains and still shows mismatches in the hub, but pushes
nothing for it.
"""
import json
import logging
import time

import httpx
from django.db import transaction
from django.utils import timezone

from . import names as N
from . import psl
from .models import CATALOG, NEW, NEW_DOMAIN, UNSEEDED, EgressDomain, EgressNotice, EgressState

log = logging.getLogger(__name__)

FILE = "egress-baseline.json"
MAX_BYTES = 1024 * 1024
MAX_AGE = 3600
TIMEOUT = httpx.Timeout(10.0, connect=5.0)
transport = None  # tests


def url():
    from broker import catalog

    return catalog.url().rsplit("/", 1)[0] + "/" + FILE


def parse(data):
    """``{app_id: frozenset(domains)}`` from the file, or ValueError. Entries
    are canonicalised and grouped the way the hub groups what it sees."""
    return {app: frozenset(psl.domain_of(h) for h in hosts) for app, hosts in parse_hosts(data).items()}


def parse_hosts(data):
    """``{app_id: frozenset(names)}``: the file's names, canonical but not
    grouped (kept, so a new Public Suffix List can group them again)."""
    if not isinstance(data, dict) or data.get("v") != 1 or not isinstance(data.get("apps"), dict):
        raise ValueError("not a v1 baseline")
    out = {}
    for app_id, entry in data["apps"].items():
        if not N.valid_app(app_id) or app_id in N.APP_SENTINELS or not isinstance(entry, dict):
            raise ValueError("bad app entry")
        domains = entry.get("domains")
        if not isinstance(domains, list) or len(domains) > 2000:
            raise ValueError("bad domains")
        group = set()
        for d in domains:
            host = N.canonical_host(d) if isinstance(d, str) else None
            if host is None:
                raise ValueError("bad domain")
            group.add(host)
        out[app_id] = frozenset(group)
    return out


def current():
    """The baseline this hub has: ``{app_id: frozenset(domains)}`` ({} if none yet)."""
    raw = EgressState.get().baseline or {}
    return {app: frozenset(domains) for app, domains in (raw.get("apps") or {}).items()}


def status_for(app_id, domain, base=None):
    base = current() if base is None else base
    if app_id not in base:
        return UNSEEDED
    return CATALOG if domain in base[app_id] else NEW


def refresh(force=False, now=None):
    """Fetch the file if the copy is older than MAX_AGE; apply it when it
    changed. Returns "updated", "unchanged", "fresh" or "failed"."""
    now = now or timezone.now()
    state = EgressState.get()
    if not force and state.baseline_fetched and (now - state.baseline_fetched).total_seconds() < MAX_AGE:
        return "fresh"
    headers = {"Accept": "application/json"}
    etag = (state.baseline or {}).get("etag") or ""
    if etag:
        headers["If-None-Match"] = etag
    try:
        with httpx.Client(transport=transport, timeout=TIMEOUT, follow_redirects=True) as client:
            resp = client.get(url(), headers=headers)
    except httpx.HTTPError as exc:
        log.info("baseline not fetched: %s", type(exc).__name__)
        return _fetched(state, now, "failed")
    if resp.status_code == 304:
        return _fetched(state, now, "unchanged")
    if resp.status_code != 200 or len(resp.content) > MAX_BYTES:
        log.info("baseline not fetched: HTTP %s", resp.status_code)
        return _fetched(state, now, "failed")
    try:
        hosts = parse_hosts(json.loads(resp.content))
    except ValueError:
        log.warning("baseline file is malformed; keeping the last copy")
        return _fetched(state, now, "failed")
    from . import regroup

    regroup.ensure()  # bounded; a big regroup carries on next tick
    if not regroup.done():
        # The stored rows are still being regrouped for a new list: settle
        # against the new file once they are (the next tick fetches again).
        return "deferred"
    parsed = {app: frozenset(psl.domain_of(h) for h in names) for app, names in hosts.items()}
    apply(parsed, etag=resp.headers.get("etag", ""), now=now, hosts=hosts)
    return "updated"


def _fetched(state, now, outcome):
    EgressState.objects.filter(pk=state.pk).update(baseline_fetched=now)
    return outcome


@transaction.atomic
def apply(parsed, etag="", now=None, hosts=None):
    """Store ``parsed`` and settle each app's domains against it.

    - unseeded domains of a newly listed app: listed ones become ``catalog``;
      unlisted ones become ``new`` with ``from_seed`` and an in-hub notice that
      never reaches the phone (seeding mustn't flood it);
    - a ``new`` domain the list now has becomes ``catalog`` and its open
      notices are settled;
    - nothing else changes (a domain dropped from the list keeps its status).
    """
    from . import notices, regroup

    now = now or timezone.now()
    state = EgressState.objects.select_for_update().get(pk=EgressState.get().pk)
    regroup.prepare(state)  # the baseline's own names on the list in use (refresh waits for the rows)
    hosts = parsed if hosts is None else hosts
    state.baseline = {"etag": etag, "apps": {a: sorted(d) for a, d in parsed.items()},
                      "hosts": {a: sorted(h) for a, h in hosts.items()}, "psl": regroup.list_sha()}
    state.baseline_fetched = now
    state.save(update_fields=["baseline", "baseline_fetched"])
    for app_id, listed in parsed.items():
        for dom in EgressDomain.objects.filter(app_id=app_id, status=UNSEEDED):
            if dom.domain in listed:
                dom.status = CATALOG
                dom.save(update_fields=["status"])
            else:
                dom.status, dom.from_seed = NEW, True
                dom.save(update_fields=["status", "from_seed"])
                notices.raise_new_domain(app_id, dom.domain, pushable=False, now=now)
        listed_new = EgressDomain.objects.filter(app_id=app_id, status=NEW, domain__in=listed)
        for dom in listed_new:
            EgressNotice.objects.filter(app_id=app_id, kind=NEW_DOMAIN, domain=dom.domain,
                                        acked_at__isnull=True).update(acked_at=now, acked_by="(list)")
        listed_new.update(status=CATALOG)


def age_seconds():
    fetched = EgressState.get().baseline_fetched
    return None if fetched is None else time.time() - fetched.timestamp()
