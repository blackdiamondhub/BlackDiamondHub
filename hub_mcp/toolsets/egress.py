"""The connection report's hub-wide switch (design section 8.2): read it, or turn reports off and on.

Off stops storing new connection rows (the gateway is told to pause and
resend nothing), stops the Apps-list markers and the daily phone push; what
was stored stays visible on each app's Talks to card. Every call is in the MCP
audit trail like any other tool.
"""
from django.db import transaction
from django.utils import timezone

from ..registry import Tool, register
from ..tokens import APPS_WRITE


def _state():
    from egress.models import EgressState

    st = EgressState.get()
    return {"reporting": "on" if st.reporting else "off",
            "changed": st.reporting_changed.isoformat() if st.reporting_changed else None,
            "name_lookup_check": st.dns_state}


def connection_reports(args):
    want = args.get("set")
    if want in ("on", "off"):
        from egress.models import EgressState

        with transaction.atomic():
            st = EgressState.objects.select_for_update().get(pk=EgressState.get().pk)
            if st.reporting != (want == "on"):
                st.reporting, st.reporting_changed, st.reporting_by = want == "on", timezone.now(), "(mcp)"
                st.save(update_fields=["reporting", "reporting_changed", "reporting_by"])
        from django.core.cache import cache

        cache.delete("egress:marked")
    return _state()


register(Tool(
    name="connection_reports", title="Connection reports", scope=APPS_WRITE, handler=connection_reports,
    read_only=False, destructive=False, idempotent=True,
    input_schema={"type": "object", "properties": {"set": {"type": "string", "enum": ["on", "off"]}},
                  "additionalProperties": False},
    description="Whether this hub keeps connection reports (what each app talks to on the internet). "
                "With set=off the hub stops storing new reports, the Apps-list markers and the daily "
                "phone push; what was stored stays. set=on resumes. Without set, just reads the state."))
