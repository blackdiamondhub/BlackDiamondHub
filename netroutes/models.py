from django.conf import settings
from django.db import models


class RouteConfig(models.Model):
    """What an admin pinned for one ``[network_routes.<name>]`` route (Settings -> Network routes).

    ``cfg_version`` goes up on every change here or to a TV's clients, so an action ticket minted before
    it no longer matches. ``state_seq`` goes up with every write the hub makes to the route; a status
    carries the value read *before* its UniFi reads, so the page can drop an answer older than one it
    already shows. ``writes_enabled`` is the stop fence: only "Allow changes again" sets it back.
    """

    name = models.CharField(max_length=40, primary_key=True)
    route_id = models.CharField(max_length=64, blank=True)
    iface_id = models.CharField(max_length=64, blank=True)
    vlan_route_id = models.CharField(max_length=64, blank=True)
    vlan_network_id = models.CharField(max_length=64, blank=True)
    cert_sha256 = models.CharField(max_length=64, blank=True)
    cfg_version = models.PositiveIntegerField(default=1)
    state_seq = models.PositiveBigIntegerField(default=0)
    writes_enabled = models.BooleanField(default=True)
    # "", "stopping", "disabled" (read back), "unconfirmed" (the disable wasn't proven).
    stop_state = models.CharField(max_length=16, blank=True)
    # The RouteOp of the stop in flight: only that stop may record its outcome.
    stop_op = models.IntegerField(null=True, blank=True)
    # The one non-TV client the disabled route keeps (UniFi refuses an empty target list); set at pin.
    placeholder_mac = models.CharField(max_length=17, blank=True)
    updated_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")
    updated_at = models.DateTimeField(auto_now=True)


class RouteTv(models.Model):
    """The UniFi clients (lowercase MACs) an admin picked for one TV of a route."""

    route = models.ForeignKey(RouteConfig, on_delete=models.CASCADE, related_name="tvs")
    key = models.CharField(max_length=40)
    macs = models.JSONField(default=list)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["route", "key"], name="netroutes_tv_unique")]


class RouteOp(models.Model):
    """One change the hub made or tried: a TV toggle, a stop, a Settings change. Written (with the
    ticket's spend) before any UniFi call, finished with its outcome."""

    route = models.CharField(max_length=40)
    kind = models.CharField(max_length=12)  # set, stop, resume, pin, map, key
    tv = models.CharField(max_length=40, blank=True)
    on = models.BooleanField(null=True)
    user_id = models.IntegerField(null=True)
    app_id = models.CharField(max_length=64, blank=True)
    install_pk = models.IntegerField(null=True)
    generation = models.CharField(max_length=80, blank=True)
    request_id = models.CharField(max_length=64, blank=True)
    cfg_version = models.PositiveIntegerField(null=True)
    # spent -> running -> confirmed | unchanged | unconfirmed | refused | failed
    state = models.CharField(max_length=12)
    outcome = models.CharField(max_length=40, blank=True)
    created = models.DateTimeField(auto_now_add=True)
    finished = models.DateTimeField(null=True)

    class Meta:
        indexes = [models.Index(fields=["route", "-created"], name="netroutes_op_route_created")]
