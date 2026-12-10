"""What a consumer app may see and command (seam S6, S11, S13; plan §6).

Visibility of an appliance to install ``X`` for an op:

- a grant: ``appliances.read:<contract|*>`` (state, next_allowed, open_commands),
  ``appliances.history:<contract|*>`` (history), ``appliances.control:<contract>[.<control|*>]`` (commands,
  and it reads too). ``*`` never covers a contract whose sensitivity isn't ``normal``;
- or X's own active binding (S13): read and command, never history.

**The guest cap.** When X itself is usable by guests (in-process, or on the guest list: read from the
database, never a cache, and on the list counts even before it is verified: a cap only narrows), what
it sees and commands is cut, after grants and the own binding are combined, to appliances whose bound
connector install has the separate appliance-data opt-in (``GuestShares.appliance_connectors``: its pk and
verified publisher; :func:`connector_shared`) and whose sensitivity is ``normal``. A connector's own pages
on the guest list share none of its appliance data. A guest-usable connector doesn't see
its own sensitive appliance.

Every function reads fresh rows: the callers are the broker ops (no lock) and the command's accept
(under the locks plan §2 names).
"""
from bdh_sdk.plugins import appliance_permission_covers, parse_appliance_permission

from ..models import Appliance, Binding
from .common import contract_of

READ, HISTORY, CONTROL = "read", "history", "control"
NORMAL = "normal"


def perms(install):
    """The appliance grants in force: granted and still requested (as ``install.grants`` in the broker)."""
    requested = set(getattr(install, "requested_permissions", None) or ())
    return [p for p in (getattr(install, "granted_permissions", None) or ()) if isinstance(p, str) and p in requested]


def _contract(appliance):
    return contract_of(appliance)


def granted(permissions, op, appliance, control=None):
    """Whether ``permissions`` cover ``op`` on ``appliance`` (``control``: the one control, for commands)."""
    contract = _contract(appliance)
    if contract is None:
        return False  # a type this hub doesn't know: nothing covers it
    sensitivity = getattr(contract, "sensitivity", NORMAL) or NORMAL
    for p in permissions:
        if op == CONTROL:
            if appliance_permission_covers(p, CONTROL, contract.id, control, sensitivity):
                return True
            continue
        if appliance_permission_covers(p, op, contract.id, None, sensitivity):
            return True
        if op == READ:
            parsed = parse_appliance_permission(p)
            if parsed is not None and parsed[0] == CONTROL and parsed[1] == contract.id:
                return True  # a control grant reads too
    return False


def control_grants(permissions):
    return sorted(p for p in permissions if (parse_appliance_permission(p) or ("",))[0] == CONTROL)


def grantable(perm):
    """Whether an admin can grant ``perm``: anything that isn't an appliance grant, or one whose contract
    this hub knows (``*`` for read and history)."""
    parsed = parse_appliance_permission(perm) if isinstance(perm, str) and perm.startswith("appliances.") else None
    if parsed is None:
        return True
    _op, cid, control = parsed
    if cid == "*":
        return True
    contract = _contract(cid)
    if contract is None:
        return False
    return control in (None, "*") or control in (getattr(contract, "controls", None) or {})


def own_bound(install_pk):
    """The pks of the appliances install ``install_pk`` is the active connector of."""
    return set(Binding.objects.filter(install_id=install_pk, until__isnull=True)
               .values_list("appliance_id", flat=True))


def cover(permissions):
    """The pks of the appliances any ``appliances.control:`` grant in ``permissions`` covers (any control)."""
    grants = control_grants(permissions)
    if not grants:
        return set()
    out = set()
    for appliance in Appliance.objects.only("pk", "type"):
        contract = _contract(appliance)
        if contract is None:
            continue
        for p in grants:
            _op, cid, _ctl = parse_appliance_permission(p)
            if cid == contract.id:
                out.add(appliance.pk)
                break
    return out


def commandable(install_pk, permissions):
    """What install ``install_pk`` could command: its own bound appliances and its grants' cover. Every
    change of its identity bumps these epochs (``bindings.lock_identity``)."""
    return own_bound(install_pk) | cover(permissions)


class Shares(frozenset):
    """The guest list as saved: the app ids guests can use (the set itself, for the app-level cap) and,
    apart from it, ``connectors``: the ``(install pk, publisher)`` pairs whose appliance data guests may
    see (M8 plan §2.5). Sharing a connector's own pages with guests (its app id in the set) is never
    consent to share its appliances. A plain frozenset shares no connector (fail closed)."""

    connectors = frozenset()

    def __new__(cls, apps=(), connectors=()):
        obj = super().__new__(cls, apps)
        obj.connectors = frozenset(connectors)
        return obj


def parse_connectors(raw):
    """``GuestShares.appliance_connectors`` as ``{(install pk, publisher)}``: malformed entries, or ones with
    no publisher, are dropped (a connector the hub can't vouch for is never shared)."""
    if isinstance(raw, str):
        import json

        try:
            raw = json.loads(raw)
        except ValueError:
            return frozenset()
    out = set()
    for e in raw if isinstance(raw, (list, tuple)) else ():
        if (isinstance(e, (list, tuple)) and len(e) == 2 and isinstance(e[0], int) and not isinstance(e[0], bool)
                and isinstance(e[1], str) and e[1]):
            out.add((e[0], e[1]))
    return frozenset(out)


def shares_of(apps, connectors):
    if isinstance(apps, str):
        import json

        apps = json.loads(apps)
    return Shares((a for a in apps or () if isinstance(a, str)), parse_connectors(connectors))


def shared_list():
    """The guest list as saved (no cache): a :class:`Shares`."""
    from hub_settings.models import GuestShares

    row = GuestShares.objects.filter(pk=1).values("apps", "appliance_connectors").first()
    return shares_of(row["apps"], row["appliance_connectors"]) if row else Shares()


#: The ``AppInstall`` fields :func:`connector_shared` reads (``lock_installs`` reads them too).
SHARE_FIELDS = ("pk", "runtime", "publisher", "manifest_image", "admitted_image")


def connector_shared(install, shares):
    """Whether guests may see the appliance data of connector ``install`` (an ``AppInstall``, or a locked
    row dict with :data:`SHARE_FIELDS`): its own opt-in names this very install and the publisher the hub
    verified for the build it runs. Not inherited: a reinstall (new pk), a publisher change or a rebind
    to another connector isn't shared until an admin shares it again."""
    from broker.models import AppInstall

    from ..bindings import trusted_publisher

    if install is None:
        return False
    if isinstance(install, dict):
        install = AppInstall(**{f: install.get(f) for f in SHARE_FIELDS})
    publisher = trusted_publisher(install)
    return bool(publisher) and (install.pk, publisher) in getattr(shares, "connectors", ())


def capped(app_id, shares=None):
    """Whether app ``app_id`` is usable by guests, so its view is capped (module docstring)."""
    from hub import guest_access

    if app_id in guest_access.local_ids():
        return True
    return app_id in (shared_list() if shares is None else shares)


def connector_of(appliance_pk):
    """``(install pk, app id)`` of the appliance's active binding, or ``(None, "")``."""
    row = (Binding.objects.filter(appliance_id=appliance_pk, until__isnull=True)
           .values_list("install_id", "app_id").first())
    return (row[0], row[1] or "") if row else (None, "")


def guest_target(appliance, shares):
    """S11: an appliance a guest may reach: normal sensitivity, and its active binding's connector install
    has the appliance-data opt-in (:func:`connector_shared`), never just its pages on the guest list."""
    from broker.models import AppInstall

    contract = _contract(appliance)
    if contract is None or (getattr(contract, "sensitivity", NORMAL) or NORMAL) != NORMAL:
        return False
    pk, _app_id = connector_of(appliance.pk)
    if pk is None or not getattr(shares, "connectors", None):
        return False
    return connector_shared(AppInstall.objects.filter(pk=pk).first(), shares)


#: Base types a guest may never command, shared or not (M8 ruling (a)), nor any extension of them.
GUEST_CONTROL_FORBIDDEN = frozenset({"water_heater"})
GUEST_P, ADMIN_P = "guest", "admin"


def _base_name(type_id):
    return (type_id or "").partition("/")[0]


def guest_control_forbidden(appliance_or_contract):
    """Whether a guest may never command this appliance or contract (M8 plan §2.6): a water heater, or
    anything that extends one. Hard, whatever the guest list or the grants say."""
    contract = appliance_or_contract if hasattr(appliance_or_contract, "controls") else _contract(appliance_or_contract)
    if contract is None:
        return True  # unknown: nothing a guest can command
    names = {_base_name(contract.id), _base_name(getattr(contract, "extends", None))}
    return bool(names & GUEST_CONTROL_FORBIDDEN)


def visible(install, op, appliance, *, shares=None, control=None, principal=None):
    """Whether ``install`` may ``op`` (read, history, control) ``appliance``, the guest cap applied.

    ``principal`` (M8 plan §2.1) is who a ticket says is asking: None keeps the app's own view (capped when
    the app is guest-usable); ``"guest"`` always applies the guest cap, and for control the hard
    no-water-heater rule; ``"admin"`` lifts only the app-level cap. Grants are checked the same way for all
    three: a ticket never adds a grant."""
    ok = granted(perms(install), op, appliance, control)
    if not ok and op in (READ, CONTROL):
        # Its own connector, implicitly: only once an admin connected it (a row an older hub image added
        # during a rollback has approved_at NULL and gets no implicit grant until Connect).
        ok = (connector_of(appliance.pk)[0] == install.pk
              and Appliance.objects.filter(pk=appliance.pk, approved_at__isnull=False).exists())
    if not ok:
        return False
    if principal == ADMIN_P:
        return True
    shares = shared_list() if shares is None else shares
    if principal == GUEST_P:
        if op == CONTROL and guest_control_forbidden(appliance):
            return False
        return guest_target(appliance, shares)
    if principal is not None:
        return False
    if capped(install.app_id, shares):
        return guest_target(appliance, shares)
    return True


def control_principal(cls):
    """The ``principal`` a control seam passes to :func:`visible` for a verified principal class ``cls``.

    An admin (a signed-in admin's session, or a ticket or confirmation minted for one) lifts the app-level
    guest cap: the admin at the screen gets the admin view, as ``view`` and ``history`` already do. A guest,
    or no verified person, keeps the app's own view (None), so each seam's own guest checks after it answer
    exactly as before; ``GUEST_P`` here would refuse a guest's water heater earlier, in other words."""
    return ADMIN_P if cls == ADMIN_P else None


def normal(appliance):
    contract = _contract(appliance)
    return contract is not None and (getattr(contract, "sensitivity", NORMAL) or NORMAL) == NORMAL


def lock_installs(pks):
    """``AppInstall`` rows ``pks`` ``FOR SHARE`` in pk order (plan §2: installs before the appliance), then
    ``{pk: row}`` read under those locks (the fields ``guest_access._info`` reads, and the grants)."""
    from django.db import connection

    from broker.models import AppInstall
    from hub.guest_access import INFO_FIELDS

    pks = sorted({int(p) for p in pks if p is not None})
    if not pks:
        return {}
    with connection.cursor() as cur:
        marks = ",".join(["%s"] * len(pks))
        cur.execute(f"SELECT id FROM {AppInstall._meta.db_table} WHERE id IN ({marks}) ORDER BY id FOR SHARE", pks)
        cur.fetchall()
    rows = AppInstall.objects.filter(pk__in=pks).values(
        "pk", "generation", "previous_generation", "settings_pending", "granted_permissions",
        "requested_permissions", *INFO_FIELDS, *(f for f in SHARE_FIELDS if f not in INFO_FIELDS and f != "pk"))
    return {r["pk"]: r for r in rows}
