"""What the Talks to card shows (plain data; the template only lays it out).

Words follow the UX spec: no "egress", "gateway", "DNS", "port" and so on;
"names" for hosts, "Sent" / "Received" for bytes, decimal sizes, rule-16
times in the hub's zone. ``api.report`` hands the same data to later readers
(the Inspector) without the wording.
"""
from collections import defaultdict
from datetime import timedelta

from django.db.models import Case, Count, F, IntegerField, Max, Q, Sum, Value, When, Window
from django.db.models.functions import RowNumber
from django.utils import timezone

from hub import quiet_hours

from . import baseline, psl
from . import names as N
from .models import (
    GAP_DROPPED, GAP_LOST, GAP_RESTART, GAP_SPILL, GAPS_UNLISTED, LOCAL_NAME, MISMATCH, NEW, NEW_DOMAIN, OK, REVIEWED,
    THROTTLED, EgressDomain, EgressHost, EgressMismatchClear, EgressNotice, EgressPurge, EgressState, GatewayGap,
    GatewayReport,
)

RANGES = (7, 30, 90)
DEFAULT_RANGE = 30
PAGE = 20
NAMES_SHOWN = 3
NAMES_MAX = 50
DIDNT_MAX = 100
DOMAINS_MAX = 500  # "Show all" stops here (a hub-wide day caps an app's keys anyway)
NOTICES_MAX = 200
PAIRS_MAX = 200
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
LOCAL_REASON = "Pointed to your local network"
LOCAL_EXPLAIN = ("An internet name shouldn't point inside your network. The hub stopped it. "
                 "Worth a look if you don't recognise it.")
CHECK_KINDS = (NEW_DOMAIN, MISMATCH, LOCAL_NAME)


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


def since_when(dt, now=None, tz=None):
    """The stale line's time: "2:34 PM" today, else rule 16's "Yesterday, 11:40 PM"."""
    tz = tz or quiet_hours.site_tz()
    now = now or timezone.now()
    if dt.astimezone(tz).date() == now.astimezone(tz).date():
        return clock(dt.astimezone(tz))
    return when(dt, now, tz)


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


def _manager(fresh, app_id):
    """None when the card can show rows; else "unsupported" (the app manager
    positively has no connection reports) or "unavailable" (it couldn't be
    asked just now)."""
    from . import auth

    if fresh["ever"] or EgressHost.objects.filter(app_id=app_id).exists():
        return None
    status = auth.status()
    if status == auth.SUPPORTED:
        return None
    return status


def effective_network(record):
    """What the app actually runs with: the app manager's own answer when the
    hub has it, else the lesser of what was asked for and what was approved
    (``lan`` needs its own approval and is ``outbound`` without it)."""
    if record.network in NETWORKS:
        return record.network
    requested = ((record.manifest or {}).get("network") or "none") if isinstance(record.manifest, dict) else "none"
    approved = record.approved_network or "none"
    if requested not in NETWORKS:
        requested = "none"
    if approved not in NETWORKS:
        approved = "none"
    net = min(requested, approved, key=NETWORKS.index)
    if net == "lan" and not record.allow_lan:
        net = "outbound"
    return net


NETWORKS = ("none", "outbound", "lan")


def _names(rows, shown):
    """``{domain: (names newest first, how many)}`` for the shown domains
    only, at most NAMES_MAX names each, in two bounded queries."""
    named = rows.filter(domain__in=shown).exclude(host__in=N.SENTINELS)
    counts = dict(named.values("domain").annotate(n=Count("host", distinct=True)).values_list("domain", "n"))
    per = (named.values("domain", "host").annotate(last=Max("last_seen"))
           .annotate(rn=Window(RowNumber(), partition_by=[F("domain")], order_by=[F("last").desc(), F("host").asc()]))
           .filter(rn__lte=NAMES_MAX).order_by("domain", "rn"))
    out = defaultdict(list)
    for r in per:
        out[r["domain"]].append(r["host"])
    return {d: (out.get(d, []), counts.get(d, 0)) for d in shown}


def _pairs(rows, shown, open_pairs, cleared):
    """``{domain: [(host, sni, last, ech)]}``: the open Doesn't match pairs of
    the shown domains (open notices are capped, so this is too)."""
    if not open_pairs:
        return {}
    qs = (rows.filter(domain__in=shown, mismatch=True)
          .values("domain", "host", "sni")
          .annotate(last=Max("last_seen"), ech=Count("id", filter=Q(ech=True)))
          .order_by("-last")[:PAIRS_MAX])
    out = defaultdict(list)
    for r in qs:
        pair = (r["host"], r["sni"])
        if pair in open_pairs and pair not in cleared and r["sni"] not in N.SENTINELS:
            out[r["domain"]].append((r["host"], r["sni"], r["last"], r["ech"] > 0))
    return out


def card(app_id, app_name, network, days=DEFAULT_RANGE, show_all=False, now=None):
    """Everything the Talks to card needs, as display-ready values.

    Every read is a bounded query: rows are grouped by domain in the
    database, at most PAGE (or DOMAINS_MAX with "Show all") domains come
    back, and names and pairs are fetched for the shown domains only."""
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
    manager = _manager(fresh, app_id)
    if manager is not None:
        out["state"] = manager
        return out
    out["state"] = network if network in ("none", "outbound") else "outbound"
    out["updated"] = when(fresh["at"], now, tz) if fresh["at"] else ""
    out["stale"] = fresh["stale"] and state.reporting
    out["stale_since"] = since_when(fresh["at"], now, tz) if fresh["at"] else ""
    out["seeded"] = app_id in baseline.current()
    since = (now - timedelta(days=days - 1)).astimezone(tz).date()

    open_notices = list(EgressNotice.objects.filter(app_id=app_id, acked_at__isnull=True)
                        .order_by("-created")[:NOTICES_MAX])
    open_new = {n.domain for n in open_notices if n.kind == NEW_DOMAIN}
    open_pairs = {(n.host, n.sni) for n in open_notices if n.kind == MISMATCH}
    cleared = set(EgressMismatchClear.objects.filter(app_id=app_id, host__in={h for h, _ in open_pairs})
                  .values_list("host", "sni"))
    flagged = set(open_new) | {psl.domain_of(h) for h, _ in open_pairs}

    rows = EgressHost.objects.filter(app_id=app_id, outcome=OK).filter(Q(day__gte=since) | Q(domain__in=flagged))
    grouped = (rows.values("domain")
               .annotate(conns=Sum("conns"), up=Sum("up"), down=Sum("down"), last=Max("last_seen"),
                         flag=Case(When(domain__in=flagged, then=Value(0)), default=Value(1),
                                   output_field=IntegerField())))
    total = rows.values("domain").distinct().count()
    limit = DOMAINS_MAX if show_all else PAGE
    top = list(grouped.order_by("flag", "-last", "domain")[:limit])
    shown = [g["domain"] for g in top]
    statuses = {d.domain: d for d in EgressDomain.objects.filter(app_id=app_id, domain__in=shown)}
    names = _names(rows, shown)
    pairs = _pairs(rows, shown, open_pairs, cleared)

    for g in top:
        dom = g["domain"]
        rec = statuses.get(dom)
        new = bool(out["seeded"] and rec is not None and rec.status == NEW and dom in open_new)
        dom_pairs = pairs.get(dom, [])
        listed, n_names = names.get(dom, ([], 0))
        if listed == [dom] and n_names == 1:
            listed, n_names = [], 0
        row = {
            "domain": label(dom), "key": dom, "ip": N.is_ip(dom), "other": dom == N.OTHER,
            "badge": "new" if new else ("mismatch" if dom_pairs else ""),
            "names": listed[:NAMES_SHOWN], "rest": listed[NAMES_SHOWN:NAMES_MAX],
            "hidden": max(0, n_names - NAMES_MAX), "more": max(0, min(n_names, NAMES_MAX) - NAMES_SHOWN),
            "seen": f"Last {when(g['last'], now, tz)}",
            "facts": [count(g["conns"] or 0, "connection", "connections"), f"Sent {size(g['up'])}",
                      f"Received {size(g['down'])}"],
            "pairs": [{"host": h, "sni": s, "at": when(t, now, tz)} for h, s, t, _ in dom_pairs],
            "ech": any(e for *_, e in dom_pairs),
            "reviewed": "",
        }
        if rec is not None and rec.status == REVIEWED and rec.reviewed_at:
            who = rec.reviewed_by or "an admin"
            row["reviewed"] = f"Marked fine by {who}, {when(rec.reviewed_at, now, tz)}"
        out["rows"].append(row)
    out["total"] = total
    out["more"] = max(0, total - len(out["rows"]))
    out["capped"] = show_all and total > DOMAINS_MAX
    out["ever"] = EgressHost.objects.filter(app_id=app_id).exists()

    # A name that pointed to the local network, still unacknowledged, is flagged:
    # it shows whatever the range, first, with its own Looks fine.
    local_open = {n.host for n in open_notices if n.kind == LOCAL_NAME}
    didnt = (EgressHost.objects.filter(app_id=app_id, outcome__in=DIDNT)
             .filter(Q(day__gte=since) | Q(outcome="private_addr", host__in=local_open))
             .values("host", "outcome").annotate(n=Sum("conns"), last=Max("last_seen"))
             .annotate(flag=Case(When(outcome="private_addr", host__in=local_open, then=Value(0)), default=Value(1),
                                 output_field=IntegerField()))
             .order_by("flag", "-last")[:DIDNT_MAX])
    out["didnt"] = []
    for d in didnt:
        named = d["outcome"] == "private_addr" and d["host"] not in N.SENTINELS and not N.is_ip(d["host"])
        out["didnt"].append({
            "name": label(d["host"]), "key": d["host"],
            "reason": LOCAL_REASON if named else REASONS[d["outcome"]],
            "explain": LOCAL_EXPLAIN if named else "",
            "flagged": named and d["flag"] == 0,
            "times": count(d["n"], "time", "times"), "last": when(d["last"], now, tz)})
    out["didnt_flagged"] = sum(1 for d in out["didnt"] if d["flagged"])
    slowed = EgressHost.objects.filter(app_id=app_id, outcome=THROTTLED, day__gte=since).aggregate(
        n=Sum("conns"))["n"] or 0
    out["slowed"] = count(slowed, "time", "times") if slowed else ""
    start = now - timedelta(days=days)
    gaps = GatewayGap.objects.filter(end__gte=start).filter(Q(app_id="") | Q(app_id=app_id))
    # Each kind has its own line; counts are never added across kinds.
    # Connections that couldn't be listed by name get the line that matches where they went (UX spec 4.6):
    # into an (other) row the card shows, or into no row at all (the gateway's spill, a fold that didn't fit).
    # No cause is named: the same line covers a full table, a busy hour and an offline hub.
    other = (EgressHost.objects.filter(app_id=app_id, host=N.OTHER, day__gte=since)
             .exclude(outcome=THROTTLED).exists())
    nowhere = gaps.filter(kind__in=(GAP_SPILL, GAP_DROPPED)).exists()
    folded = gaps.filter(kind__in=GAPS_UNLISTED).exclude(kind=GAP_DROPPED).exists()
    out["unlisted_other"] = other
    out["unlisted_low"] = nowhere or (folded and not other)
    restart = gaps.filter(kind__in=(GAP_RESTART, GAP_LOST)).order_by("-end").first()
    out["gap_at"] = when(restart.start, now, tz) if restart else ""
    out["clearing"] = EgressPurge.objects.filter(app_id=app_id, purged_at__isnull=False, done=False).exists()
    out.update(check_summary(app_id, app_name, open_notices, state.reporting, now, tz))
    return out


def check_summary(app_id, app_name, open_notices=None, reporting=None, now=None, tz=None):
    """The top-of-page note: ``{"check": n, "check_note": text}``."""
    now = now or timezone.now()
    tz = tz or quiet_hours.site_tz()
    if reporting is None:
        reporting = EgressState.get().reporting
    if open_notices is None:
        open_notices = list(EgressNotice.objects.filter(app_id=app_id, acked_at__isnull=True)
                            .order_by("-created")[:NOTICES_MAX])
    items = [n for n in open_notices if n.kind in CHECK_KINDS]
    n = len(items) if reporting else 0
    out = {"check": n, "check_note": ""}
    if n == 1 and items[0].kind == NEW_DOMAIN:
        out["check_note"] = (f"{app_name} contacted {items[0].domain} for the first time "
                             f"({when(items[0].created, now, tz)}).")
    elif n:
        out["check_note"] = f"{app_name} has {n} {'thing' if n == 1 else 'things'} to check in Talks to."
    return out
