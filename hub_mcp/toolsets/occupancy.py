"""Occupancy tools: tell participating apps the lodge is away, preparing or home
(``hub.occupancy``) and read how far along each one is."""
from hub import occupancy as occ

from ..registry import Tool, ToolError, register
from ..tokens import OCCUPANCY

APPS = {"type": "array", "description": "only these app ids (default: every participant)"}


def occupancy_status(args):
    apps = _apps(args)
    return {"participants": occ.status(apps)}


def occupancy_set(args):
    apps = _apps(args)
    try:
        results = occ.request(args["state"], args["request_id"], arrival=args.get("arrival"), apps=apps,
                              source="mcp")
    except occ.BadRequest as exc:
        raise ToolError(str(exc)) from None
    return {"state": args["state"], "request_id": args["request_id"], "results": results}


def _apps(args):
    apps = args.get("apps")
    if apps is None:
        return None
    if not all(isinstance(a, str) and 0 < len(a) <= 64 for a in apps) or len(apps) > 50:
        raise ToolError("apps must be a list of app ids")
    return apps


register(Tool(
    name="occupancy_status", title="Occupancy status", scope=OCCUPANCY, handler=occupancy_status,
    description="Every occupancy app (e.g. frame: TV photos) with the state it holds or is working toward "
                "(away/preparing/home), the request_id that asked for it and its phase "
                "(working/done/partial/failed).",
    input_schema={"type": "object", "properties": {"apps": APPS}, "additionalProperties": False}))
register(Tool(
    name="occupancy_set", title="Set occupancy", scope=OCCUPANCY, handler=occupancy_set,
    read_only=False, destructive=False, idempotent=True,
    description="Tell occupancy apps the lodge is now away, preparing (people arrive at `arrival`) or home. "
                "Each app does its own work in the background; poll occupancy_status for its phase on "
                "this request_id. Re-sending the same request_id is harmless.",
    input_schema={
        "type": "object",
        "properties": {
            "state": {"type": "string", "enum": ["away", "preparing", "home"]},
            "request_id": {"type": "string", "minLength": 1, "maxLength": 64},
            "arrival": {"type": "string", "maxLength": 40,
                        "description": "ISO-8601 with timezone; when people arrive (for preparing)"},
            "apps": APPS,
        },
        "required": ["state", "request_id"],
        "additionalProperties": False,
    }))
