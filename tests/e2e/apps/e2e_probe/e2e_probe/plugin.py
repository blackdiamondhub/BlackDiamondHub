import dataclasses
import json
import os
from importlib import resources

from bdh_sdk.plugins import LIFECYCLE_ON_DEMAND, NETWORK_NONE, PluginSpec, Tile
from bdh_sdk.provides import SAVER, SaverSource


def _variant():
    try:
        return json.loads(resources.files(__package__).joinpath("variant.json").read_text())
    except FileNotFoundError:
        return None


# variants.py builds other identities from this package with a variant.json.
VARIANT = _variant()

if VARIANT is None:
    # A websocket (an echo) when the runtime's SDK takes app websockets.
    ws_hooks = {}
    if "websocket_routes" in {f.name for f in dataclasses.fields(PluginSpec)}:
        ws_hooks = {"websocket_routes": "e2e_probe.routing.websocket_urlpatterns"}
    # No background work, wake_every or status hooks: past the SDK runtime's one
    # events.subscribe at boot the app never calls the broker, which would refresh
    # the hub's trust window and hide the bug the lifecycle test looks for.
    # min_hub 1: the supervisor then fences it, asking the hub GET /_broker/level
    # every pass while it runs, so the lifecycle test's quiet spell covers apps
    # that need a hub level (issue #613).
    spec = PluginSpec(
        **ws_hooks,
        id="e2e_probe",
        app="e2e_probe.apps.E2eProbeConfig",
        urls="e2e_probe.urls",
        provides={SAVER: "e2e_probe.provides.saver"},
        saver_sources=(SaverSource("cam", "Probe Cam"),),
        tiles=(Tile(title="Probe Viewer", url_name="e2e_probe_index", icon="e2e_probe/icon.svg",
                    section="mountain", subtitle="stack-e2e fixture"),),
        api_version=2,
        min_hub=1,
        permissions=(),
        network=NETWORK_NONE,
        lifecycle=LIFECYCLE_ON_DEMAND,
        memory_mb=96,
    )
else:
    V = VARIANT
    broker = os.environ.get("BDH_BROKER_URL", "")
    # An unhealthy release: it dies on the hub, but passes the builder's smoke
    # test (whose broker is on 127.0.0.1).
    if V.get("crash") and broker and "127.0.0.1" not in broker:
        raise SystemExit(f"{V['id']} {V['version']}: crashing on purpose")
    tiles = ()
    if V.get("title"):
        tiles = (Tile(title=V["title"], url_name="e2e_probe_index", icon="e2e_probe/icon.svg",
                      section="mountain", subtitle=V["id"]),)
    # Assistant tools need an SDK (in the runtime the probe is built on) that has them.
    extra = {}
    if V.get("tools") and "run_tool" in {f.name for f in dataclasses.fields(PluginSpec)}:
        extra = {"tools": "e2e_probe.views.tools", "run_tool": "e2e_probe.views.run_tool"}
    if V.get("min_hub"):
        # Scoped ha.call grants need it (the SDK refuses the spec without it).
        extra["min_hub"] = V["min_hub"]
    spec = PluginSpec(
        **extra,
        id=V["id"],
        app="e2e_probe.apps.E2eProbeConfig",
        urls="e2e_probe.urls",
        tiles=tiles,
        status="e2e_probe.views.status" if V.get("status") else None,
        api_version=2,
        permissions=tuple(V.get("permissions", ())),
        network=V.get("network", NETWORK_NONE),
        lifecycle=V.get("lifecycle", LIFECYCLE_ON_DEMAND),
        memory_mb=96,
        companions=tuple(V.get("companions", ())),
        shares=tuple(V.get("shares", ())),
        reads=tuple(V.get("reads", ())),
    )
    if V.get("wake_every"):
        # Below the SDK's 300 s minimum, so the test doesn't wait minutes.
        object.__setattr__(spec, "wake_every", V["wake_every"])