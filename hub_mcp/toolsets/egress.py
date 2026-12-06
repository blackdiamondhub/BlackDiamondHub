"""Read-only connection report over MCP (design section 8.2).

What each app talks to on the internet, grouped by domain, for support and
the Inspector. It only reads: the hub-wide on/off switch is in the web UI
(Settings, admin) and has no MCP tool. Output is bounded (at most DOMAINS
domains per app, APPS apps) and carries domains only, never the raw names or
the asked-for / connected pairs an app chose; those stay on the hub page.
"""
from datetime import timedelta

from django.db.models import Count, Max, Q, Sum
from django.utils import timezone

from ..registry import Tool, register
from ..tokens import SUPPORT_READ

DOMAINS = 100
APPS = 100
RANGES = (7, 30, 90)


def _app(record, since, now):
    from egress import report
    from egress.models import MISMATCH, OK, THROTTLED, EgressDomain, EgressHost, EgressNotice

    net = report.effective_network(record)
    out = {"app": record.app_id, "network": net}
    if net == "lan":
        out["visible"] = False  # host networking: its connections bypass the hub
        return out
    out["visible"] = True
    rows = EgressHost.objects.filter(app_id=record.app_id, day__gte=since)
    grouped = (rows.filter(outcome=OK).values("domain")
               .annotate(conns=Sum("conns"), up=Sum("up"), down=Sum("down"), last=Max("last_seen"),
                         mismatches=Count("id", filter=Q(mismatch=True)))
               .order_by("-last", "domain"))
    out["domains_total"] = rows.filter(outcome=OK).values("domain").distinct().count()
    top = list(grouped[:DOMAINS])
    status = dict(EgressDomain.objects.filter(app_id=record.app_id, domain__in=[g["domain"] for g in top])
                  .values_list("domain", "status"))
    out["domains"] = [{"domain": g["domain"], "status": status.get(g["domain"], ""),
                       "connections": g["conns"] or 0, "sent_bytes": g["up"] or 0,
                       "received_bytes": g["down"] or 0, "last_seen": g["last"].isoformat(),
                       "mismatch_rows": g["mismatches"]} for g in top]
    out["didnt_connect"] = (rows.exclude(outcome__in=(OK, THROTTLED)).aggregate(n=Sum("conns"))["n"] or 0)
    out["slowed_down"] = (rows.filter(outcome=THROTTLED).aggregate(n=Sum("conns"))["n"] or 0)
    notices = EgressNotice.objects.filter(app_id=record.app_id, acked_at__isnull=True)
    out["open_checks"] = {"new_names": notices.exclude(kind=MISMATCH).count(),
                          "mismatches": notices.filter(kind=MISMATCH).count()}
    return out


def connection_report(args):
    from broker.models import AppInstall
    from egress import report
    from egress.models import EgressState
    from hub import quiet_hours

    days = args.get("days", 30)
    if days not in RANGES:
        days = 30
    now = timezone.now()
    since = (now - timedelta(days=days - 1)).astimezone(quiet_hours.site_tz()).date()
    apps = AppInstall.objects.filter(runtime=AppInstall.CONTAINER).order_by("app_id")
    if args.get("app"):
        apps = apps.filter(app_id=args["app"])
    state = EgressState.get()
    fresh = report.freshness(now)
    return {
        "reporting": "on" if state.reporting else "off",
        "last_report": fresh["at"].isoformat() if fresh["at"] else None,
        "name_lookup_check": state.dns_state,
        "days": days,
        "apps": [_app(r, since, now) for r in apps[:APPS]],
    }


register(Tool(
    name="connection_report", title="Connection report", scope=SUPPORT_READ, handler=connection_report,
    read_only=True, destructive=False, idempotent=True,
    input_schema={"type": "object", "properties": {
        "app": {"type": "string", "pattern": "^[a-z0-9_-]{1,64}$"},
        "days": {"type": "integer", "enum": list(RANGES)}},
        "additionalProperties": False},
    description="What each app talks to on the internet, by domain, over the last 7, 30 or 90 days "
                "(default 30): connections, bytes sent and received, last seen, its review status, and "
                "counts of failed and slowed-down connections. Apps with local network access aren't "
                "visible (visible=false). Read only; reports are switched on and off in Settings."))
