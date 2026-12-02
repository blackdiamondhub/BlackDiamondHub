"""What an appliance is (brand, model, serial...): reported by the device, known by its connector, or
entered by staff. Staff only; never shown to guests. Nothing is guessed: an unknown field stays blank.
"""
from bdh_sdk import appliances as ap

MAX = ap.MAX_STR_VALUE
REPORTABLE = getattr(ap, "IDENTITY_FIELDS", ("brand", "model", "serial", "size", "firmware"))  # bdh-sdk >= 0.60

# (field, label), in display order. The SDK's IDENTITY_FIELDS come from the device or connector;
# "interface" is the board the hub reads (ESPHome DeviceInfo); the rest only staff can know.
FIELDS = (
    ("brand", "Brand"),
    ("model", "Model"),
    ("size", "Size"),
    ("serial", "Serial number"),
    ("firmware", "Firmware"),
    ("installed", "Installed"),
    ("installer", "Installed by"),
    ("interface", "Interface"),
)
NAMES = tuple(name for name, _ in FIELDS)
HEADER = ("brand", "model", "size")
MASKED = ("serial",)

REPORTED, CONNECTOR, STAFF = "reported", "connector", "staff"


def _clean(value):
    return str(value).strip()[:MAX] if isinstance(value, (str, int, float)) and not isinstance(value, bool) else ""


def interface_text(info):
    """``esphome-econet v3.0.2 · esp32-s3-devkitc-1 · ESPHome 2025.7.4`` from a board's DeviceInfo dict."""
    if not isinstance(info, dict):
        return ""
    project = _clean(info.get("project_name"))
    project = project.split(".", 1)[1] if "." in project else project  # ESPHome's "<author>.<name>"
    version = _clean(info.get("project_version"))
    parts = [" ".join(p for p in (project, version) if p), _clean(info.get("model"))]
    esphome = _clean(info.get("esphome_version"))
    if esphome:
        parts.append(f"ESPHome {esphome}")
    return " · ".join(p for p in parts if p)[:MAX]


def _known(appliance):
    """``{field: (value, source)}`` before staff edits."""
    mapping = getattr(appliance, "mapping", None)
    out = {}
    spec = (mapping.spec or {}) if mapping is not None else {}
    for name, value in ((spec.get("identity") if isinstance(spec, dict) else None) or {}).items():
        if name in NAMES and _clean(value):
            out[name] = (_clean(value), CONNECTOR)
    for name, value in (appliance.identity or {}).items():
        if name in NAMES and _clean(value):
            out[name] = (_clean(value), REPORTED)
    interface = interface_text(mapping.device_info) if mapping is not None else ""
    if interface:
        out["interface"] = (interface, REPORTED)
    return out


def fields(appliance):
    """Every field: ``{name, label, value, source, known, masked}``; ``known`` is the value without staff edits."""
    known = _known(appliance)
    staff = appliance.identity_staff or {}
    rows = []
    for name, label in FIELDS:
        value, source = known.get(name, ("", ""))
        row = {"name": name, "label": label, "known": value, "known_source": source, "masked": name in MASKED}
        if name in staff:
            value, source = _clean(staff[name]), STAFF
        rows.append({**row, "value": value, "source": source if value else ""})
    return rows


def header(appliance):
    """Brand, model and size where known, for the card's header line."""
    by_name = {f["name"]: f["value"] for f in fields(appliance)}
    return [by_name[n] for n in HEADER if by_name.get(n)]


def edit(appliance, posted, reset=()):
    """Staff edits from a form: ``posted`` ``{field: text}``; ``reset`` drops edits. Returns the new staff dict.

    A value equal to what's known isn't pinned, so a later report still updates it; anything else
    (blank included) is.
    """
    known = _known(appliance)
    staff = {k: v for k, v in (appliance.identity_staff or {}).items() if k in NAMES}
    for name in NAMES:
        if name in reset:
            staff.pop(name, None)
            continue
        if name not in posted:
            continue
        value = _clean(posted[name])
        if value == known.get(name, ("", ""))[0]:
            staff.pop(name, None)
        else:
            staff[name] = value
    return staff


def merge_reported(current, reported):
    """``current`` updated with a decode's non-blank identity (a blank one says nothing new); None if unchanged."""
    merged = dict(current or {})
    for name, value in (reported or {}).items():
        if name in REPORTABLE and _clean(value):
            merged[name] = _clean(value)
    return None if merged == (current or {}) else merged
