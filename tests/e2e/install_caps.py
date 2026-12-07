# Run in the hub with `manage.py shell < install_caps.py`: install the
# capability tests' fixture identities with the grants the tests expect.
from broker import services
from broker.models import AppInstall

GRANTS = {
    "e2e_producer": None,  # everything it asks for
    "e2e_consumer": ["events.subscribe:e2e/allowed/#", "ha.read:light.kitchen"],
    "e2e_denied": [],
    "e2e_feed": None,
    "e2e_store": None,
}
VERSIONS = {"e2e_store": "1.0.0"}

records = {}
for app_id, grants in GRANTS.items():
    records[app_id] = services.install(app_id, VERSIONS.get(app_id), permissions=grants, wait=False)
    # The tests choose every fixture's version, never the wall clock: the
    # entrypoint's nightly pass (75 s after the hub starts, then every 30 min)
    # updates auto-update apps when the hub's hour is 03, and e2e_store's
    # catalog has 2.0.0 and a crashing 3.0.0. Off while this install still
    # holds the app's lease, so no nightly pass can see it on.
    AppInstall.objects.filter(app_id=app_id).update(auto_update=False)
for app_id, started in records.items():
    # Finish with the lease the install handed off; without it the live
    # handoff is Busy.
    record = services.finish(app_id, started.install_attempt, timeout=180, lease_token=started.lease_token)
    # Through the supported path too, so the supervisor's own 03:00 window
    # (new builds) hears it and the audit log shows it.
    record = services.set_auto_update(app_id, False, by="e2e")
    print(app_id, record.version, "port", record.port, "granted", sorted(record.grants))
missing = [a for a in GRANTS if not AppInstall.objects.get(app_id=a).manifest]
if missing:
    raise SystemExit(f"no manifest for {missing}")
print("caps installed")
