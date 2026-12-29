# Run in the hub with `manage.py shell < install_caps.py`: install the
# capability tests' fixture identities with the grants the tests expect.
import inspect

from broker import services
from broker.models import AppInstall

# The fixtures must be created with auto-update off (below). A hub older than the
# install(auto_update=...) parameter (hub_ref / hub_image pointing before it) can't
# do that; creating them on and flipping the switch afterwards races the nightly
# pass, so stop with a clear reason instead.
if "auto_update" not in inspect.signature(services.install).parameters:
    raise SystemExit(
        "install_caps: this hub's services.install() has no auto_update parameter, so the caps fixtures "
        "can't be created with auto-update off. The caps-life suites need a hub at or after "
        "BlackDiamondHub 62d1019 (fix/caps-life-store-state: services.install(auto_update=...)); "
        "point hub_ref / hub_image at a newer hub.")
from broker.models import AppInstall

GRANTS = {
    "e2e_producer": None,  # everything it asks for
    "e2e_consumer": ["events.subscribe:e2e/allowed/#", "ha.read:light.kitchen"],
    "e2e_denied": [],
    "e2e_feed": None,
    "e2e_store": None,
    "e2e_scoped": None,  # its picks are the test's (capabilities_test.py)
}
VERSIONS = {"e2e_store": "1.0.0"}

records = {}
for app_id, grants in GRANTS.items():
    # The tests choose every fixture's version, never the wall clock: the
    # entrypoint's nightly pass (75 s after the hub starts, then every 30 min)
    # updates auto-update apps when the hub's hour is 03, and e2e_store's
    # catalog has 2.0.0 and a crashing 3.0.0. Created with auto-update off
    # (and the supervisor told so in the install itself), so no pass ever sees it on.
    records[app_id] = services.install(app_id, VERSIONS.get(app_id), permissions=grants, wait=False,
                                       auto_update=False)
    assert AppInstall.objects.get(app_id=app_id).auto_update is False, app_id
for app_id, started in records.items():
    # Finish with the lease the install handed off; without it the live
    # handoff is Busy.
    record = services.finish(app_id, started.install_attempt, timeout=180, lease_token=started.lease_token)
    # Through the supported switch too, so the audit log shows it.
    record = services.set_auto_update(app_id, False, by="e2e")
    print(app_id, record.version, "port", record.port, "granted", sorted(record.grants))
missing = [a for a in GRANTS if not AppInstall.objects.get(app_id=a).manifest]
if missing:
    raise SystemExit(f"no manifest for {missing}")
print("caps installed")
