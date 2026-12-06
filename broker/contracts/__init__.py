"""Typed datasets apps share with each other (docs/app-data-sharing-design.md).

A contract is a hub-defined, versioned JSON schema, e.g. ``calendar.upcoming/1``.
Its allowed providers publish it as an ``application/json`` share declaring
``contract``; an app reads it with the permission ``reads:<contract id>``,
granted on its install screen like any other permission. This registry is
authoritative: adding a contract, a field or a provider is a hub change.
"""
import json
import re
from dataclasses import dataclass

from . import calendar_upcoming
from .schema import SchemaError, validate

__all__ = ["Contract", "SchemaError", "REGISTRY", "ID_RE", "READS", "MAX_BYTES", "get", "permission",
           "contract_of", "grantable", "personal", "readable", "check"]

ID_RE = re.compile(r"^[a-z][a-z0-9_]*(\.[a-z0-9_]+)+/[0-9]+$")
READS = "reads:"
PERSONAL, GENERAL = "personal", "general"
MAX_WHY = 120


@dataclass(frozen=True)
class Contract:
    id: str
    title: str
    description: str
    schema: dict
    max_bytes: int
    sensitivity: str
    allowed_providers: tuple

    def allows(self, app_id):
        return app_id in self.allowed_providers


def _build(*modules):
    out = {}
    for module in modules:
        contract = Contract(**module.FIELDS)
        assert ID_RE.match(contract.id) and contract.sensitivity in (PERSONAL, GENERAL), contract.id
        out[contract.id] = contract
    return out


REGISTRY = _build(calendar_upcoming)
MAX_BYTES = max(c.max_bytes for c in REGISTRY.values())


def get(contract_id):
    return REGISTRY.get(contract_id) if isinstance(contract_id, str) else None


def permission(contract_id):
    return READS + contract_id


def contract_of(perm):
    """The contract id a ``reads:<id>`` permission names (registered or not), else None."""
    if isinstance(perm, str) and perm.startswith(READS) and ID_RE.match(perm[len(READS):]):
        return perm[len(READS):]
    return None


def is_read(perm):
    return isinstance(perm, str) and perm.startswith(READS)


def grantable(perm):
    """Whether the admin can grant ``perm``: any ``reads:`` must name a registered contract.
    ``gateway.*`` is the hub gateway's own channel and never an app's."""
    if isinstance(perm, str) and perm.startswith("gateway."):
        return False
    return not is_read(perm) or get(contract_of(perm)) is not None


def personal(perm):
    contract = get(contract_of(perm))
    return contract is not None and contract.sensitivity == PERSONAL


def readable(install):
    """The registered contract ids ``install`` holds ``reads:`` for (granted and requested)."""
    out = set()
    for perm in install.grants if install else ():
        cid = contract_of(perm)
        if cid in REGISTRY:
            out.add(cid)
    return out


def manifest_reads(manifest):
    """``{contract id: why}`` for the ``{"contract", "why"}`` entries of a manifest's ``reads``."""
    entries = (manifest or {}).get("reads") if isinstance(manifest, dict) else None
    out = {}
    for entry in entries if isinstance(entries, list) else ():
        if isinstance(entry, dict) and isinstance(entry.get("contract"), str) and ID_RE.match(entry["contract"]):
            why = entry.get("why")
            out[entry["contract"]] = why[:MAX_WHY] if isinstance(why, str) else ""
    return out


def check(contract, data):
    """Parse and strictly validate ``data`` (bytes) against ``contract``; raises ValueError."""
    if len(data) > contract.max_bytes:
        raise ValueError(f"{contract.id} is at most {contract.max_bytes} bytes")
    try:
        value = json.loads(data.decode("utf-8"), parse_constant=_no_constant)
    except (UnicodeDecodeError, ValueError, RecursionError) as exc:
        raise ValueError(f"not UTF-8 JSON: {exc}") from None
    validate(contract.schema, value)
    return value


def _no_constant(name):
    raise ValueError(f"{name} isn't JSON")
