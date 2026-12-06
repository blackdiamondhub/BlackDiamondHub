"""What the Talks to card shows (plain data; the template only lays it out).

Words follow the UX spec: no "egress", "gateway", "DNS", "port" and so on;
"names" for hosts, "Sent" / "Received" for bytes, decimal sizes, rule-16
times in the hub's zone. ``api.report`` hands the same data to later readers
(the Inspector) without the wording.
"""
from collections import defaultdict
from datetime import timedelta

from django.db.models import Max, Q, Sum
from django.utils import timezone

from hub import quiet_hours

from . import baseline, psl
from . import names as N
from .models import (
    MISMATCH, NEW, NEW_DOMAIN, OK, REVIEWED, THROTTLED, EgressDomain, EgressHost, EgressMismatchClear, EgressNotice,
    EgressState, GatewayGap, GatewayReport,
)

RANGES = (7, 30, 90)
DEFAULT_RANGE = 30
PAGE = 20
NAMES_SHOWN = 3
NAMES_MAX = 50
DIDNT_MAX = 100
STALE = timedelta(minutes=15)

REASONS = {
    "refused_none": "No internet access for this app",
    "blocked_port": "Only web connections are allowed",
    "private_addr": "Local addresses aren't allowed",
    "unresolved": "Name not found",
    "connect_failed": "No answer",
    "bad_request": "Not a valid name",
}
DIDNT = tuple(REASONS)


# --- words ---------------------------------------------------------------------

def size(n):
    """Decimal bytes: "310 B", "2.1 KB", "48 KB", "4.2 MB" (one decimal below 10)."""
    n = int(n or 0)
    if n < 1000:
        return f"{n} B"
    for unit in ("KB", "MB", "GB", "TB"):
        n /= 1000.0
        if n < 1000 or unit == "TB":
            if n < 10:
                text = f"{n:.1f}"
                return f"{text[:-2] if text.endswith('.0') else text} {unit}"
            return f"{round(n):,} {unit}"
    return f"{n} B"


def count(n, one, many):
    return f"{n:,} {one if n == 1 else many}"


def clock(local):
    return local.strftime("%I:%M %p").lstrip("0")


def when(dt, now=None, tz=None):
    """"Today, 3:12 PM", "Yesterday, 6:15 PM", "Mon, Nov 30, 5:05 PM" (rule 16)."""
    if dt is None:
        return ""
    tz = tz or quiet_hours.site_tz()
    now = now or timezone.now()
    local, here = dt.astimezone(tz), now.astimezone(tz)
    days = (here.date() - local.date()).days
    if days == 0:
        text = "Today, " + clock(local)
    elif days == 1:
        text = "Yesterday, " + clock(local)
    else:
        text = f"{local.strftime('%a, %b')} {local.day}, {clock(local)}"
    if local.utcoffset() != here.utcoffset():
        abbr = local.strftime("%Z")
        if abbr.isalpha():
            text += " " + abbr
    return text


def tz_note(now=None, tz=None):
    from wallscreens.views import tz_note as note

    return note(tz or quiet_hours.site_tz(), now)


def label(host):
    if host == N.OTHER:
        return "Other (not itemised)"
    if host == N.INVALID:
        return "(Not a valid name)"
    if host in (N.NONE, N.UNKNOWN):
        return "(No name)"
    return host


# --- data ----------------------------------------------------------------------

def freshness(now):
    last = GatewayReport.objects.aggregate(t=Max("received"))["t"]
    return {"at": last, "stale": last is None or now - last > STALE, "ever": last is not None}


def _no_gateway():
    from . import auth

    return auth.gateway_info() is None


def _rows(app_id, since_day):
    qs = EgressHost.objects.filter(app_id=app_id, outcome=OK)
    return qs if since_day is None else qs.filter(day__gte=since_day)


def card(app_id, app_name, network, days=DEFAULT_RANGE, show_all=False, now=None):
    """Everything the Talks to card needs, as display-ready values."""
    now = now or timezone.now()
    tz = quiet_hours.site_tz()
    days = days if days in RANGES else DEFAULT_RANGE
    state = EgressState.get()
    out = {"app": app_name, "range": days, "ranges": RANGES, "network": network, "reporting": state.reporting,
           "tz_note": tz_note(now, tz), "rows": [], "didnt": [], "more": 0, "total": 0}
    if network == "lan":
        out["state"] = "lan"
        return out
    fresh = freshness(now)
    if not fresh["ever"] and not EgressHost.objects.filter(app_id=app_id).exists() and _no_gateway():
        out["state"] = "unsupported"  # an app manager with no connection reports (404)
        return out
    out["state"] = network if network in ("none", "outbound") else "outbound"
    out["updated"] = when(fresh["at"], now, tz) if fresh["at"] else ""
    out["stale"] = fresh["stale"] and state.reporting
    out["stale_since"] = clock(fresh["at"].astimezone(tz)) if fresh["at"] else ""
    out["seeded"] = app_id in baseline.current()
    since = (now - timedelta(days=days - 1)).astimezone(tz).date()

    domains = {d.domain: d for d in EgressDomain.objects.filter(app_id=app_id)}
    open_notices = list(EgressNotice.objects.filter(app_id=app_id, acked_at__isnull=True))
    open_new = {n.domain for n in open_notices if n.kind == NEW_DOMAIN}
    open_pairs = {(n.host, n.sni) for n in open_notices if n.kind == MISMATCH}
    cleared = set(EgressMismatchClear.objects.filter(app_id=app_id).values_list("host", "sni"))

    flagged = {d for d, rec in domains.items() if rec.status == NEW and d in open_new}
    flagged |= {psl.domain_of(h) for h, _ in open_pairs}
    agg = defaultdict(lambda: {"conns": 0, "up": 0, "down": 0, "last": None, "names": {}, "pairs": {},
                               "ech": False})
    in_range = _rows(app_id, since)
    always = _rows(app_id, None).filter(domain__in=flagged)  # flagged rows show whatever the range
    seen_ids = set()
    for qs in (in_range, always):
        for h in qs.only("id", "host", "sni", "domain", "conns", "up", "down", "last_seen", "mismatch", "ech"):
            if h.id in seen_ids:
                continue
            seen_ids.add(h.id)
            key = h.host if h.host == N.OTHER else h.domain
            a = agg[key]
            a["conns"] += h.conns
            a["up"] += h.up
            a["down"] += h.down
            a["last"] = h.last_seen if a["last"] is None else max(a["last"], h.last_seen)
            if h.host != N.OTHER:
                a["names"][h.host] = max(a["names"].get(h.host, h.last_seen), h.last_seen)
            if h.mismatch and (h.host, h.sni) not in cleared and h.sni not in N.SENTINELS:
                pair = a["pairs"].setdefault((h.host, h.sni), h.last_seen)
                a["pairs"][(h.host, h.sni)] = max(pair, h.last_seen)
                a["ech"] = a["ech"] or h.ech

    rows = []
    for dom, a in agg.items():
        rec = domains.get(dom)
        new = bool(out["seeded"] and rec is not None and rec.status == NEW and dom in open_new)
        mism = any(p in open_pairs for p in a["pairs"])
        names = sorted(a["names"], key=lambda n: a["names"][n], reverse=True)
        if names == [dom]:
            names = []
        ip = N.is_ip(dom)
        row = {
            "domain": label(dom), "key": dom, "ip": ip, "other": dom == N.OTHER,
            "badge": "new" if new else ("mismatch" if mism else ""),
            "names": names[:NAMES_SHOWN], "rest": names[NAMES_SHOWN:NAMES_MAX],
            "hidden": max(0, len(names) - NAMES_MAX), "more": max(0, min(len(names), NAMES_MAX) - NAMES_SHOWN),
            "seen": f"Last {when(a['last'], now, tz)}",
            "facts": [count(a["conns"], "connection", "connections"), f"Sent {size(a['up'])}",
                      f"Received {size(a['down'])}"],
            "pairs": [{"host": h, "sni": s, "at": when(t, now, tz)}
                      for (h, s), t in sorted(a["pairs"].items(), key=lambda kv: kv[1], reverse=True)
                      if (h, s) in open_pairs][:NAMES_MAX],
            "ech": a["ech"] and mism,
            "last": a["last"],
            "reviewed": "",
        }
        if rec is not None and rec.status == REVIEWED and rec.reviewed_at:
            who = rec.reviewed_by or "an admin"
            row["reviewed"] = f"Marked fine by {who}, {when(rec.reviewed_at, now, tz)}"
        rows.append(row)
    rows.sort(key=lambda r: (0 if r["badge"] else 1, -r["last"].timestamp()))
    out["total"] = len(rows)
    out["rows"] = rows if show_all else rows[:PAGE]
    out["more"] = 0 if show_all else max(0, len(rows) - PAGE)
    out["ever"] = EgressHost.objects.filter(app_id=app_id).exists()

    didnt = (EgressHost.objects.filter(app_id=app_id, outcome__in=DIDNT, day__gte=since)
             .values("host", "outcome").annotate(n=Sum("conns"), last=Max("last_seen")).order_by("-last")[:DIDNT_MAX])
    out["didnt"] = [{"name": label(d["host"]), "reason": REASONS[d["outcome"]],
                     "times": count(d["n"], "time", "times"), "last": when(d["last"], now, tz)} for d in didnt]
    slowed = EgressHost.objects.filter(app_id=app_id, outcome=THROTTLED, day__gte=since).aggregate(
        n=Sum("conns"))["n"] or 0
    out["slowed"] = count(slowed, "time", "times") if slowed else ""
    start = now - timedelta(days=days)
    gaps = GatewayGap.objects.filter(end__gte=start).filter(Q(app_id="") | Q(app_id=app_id))
    out["overflow"] = gaps.filter(kind="overflow").exists()
    restart = gaps.exclude(kind="overflow").order_by("-end").first()
    out["gap_at"] = when(restart.start, now, tz) if restart else ""
    items = [n for n in open_notices if n.kind in (NEW_DOMAIN, MISMATCH)]
    out["check"] = len(items) if state.reporting else 0
    if len(items) == 1 and items[0].kind == NEW_DOMAIN:
        out["check_note"] = (f"{app_name} contacted {items[0].domain} for the first time "
                             f"({when(items[0].created, now, tz)}).")
    elif items:
        n = len(items)
        out["check_note"] = f"{app_name} has {n} {'thing' if n == 1 else 'things'} to check in Talks to."
    return out
