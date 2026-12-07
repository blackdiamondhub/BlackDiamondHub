"""Regenerate ``payloads.json``: what the real connector decoders answer the hub for snapshots that carry no
reading of the appliance's state (only settings or link state). The hub tests feed these bodies through the
hub's own decode path (``connector.decode`` -> ``apply`` -> ``rules``), so a decoder that emits a flag or
an empty list for missing inputs can't make an appliance look judged.

Not run by the test suite (the connectors run as containers, not inside the hub). To regenerate, with the
hub's pinned bdh-sdk installed and both connector repos checked out at the shas recorded in the file::

    PYTHONPATH=<bdh-connector-rheem-hpwh>:<bdh-connector-arctic> \\
        python appliances/tests/decoder_payloads/make.py <rheem sha> <arctic sha> > payloads.json
"""
import importlib
import json
import sys
from importlib.metadata import version

from bdh_sdk import appliances as ap

T0 = 1796600000.0

CASES = {
    # The board answers, but only the settings arrived: the climate entity (target, preset), the
    # vacation select and the "Mode" text. No tank probe, no hot water estimate, no power.
    "rheem_settings_only": ("rheem_hpwh.connector", "water_heater/1", ap.Snapshot(ap.ESPHOME, {
        "water_heater": ap.RoleState("heat_pump", {"target_temperature": 125.0, "unit_of_measurement": "°F",
                                                   "preset_mode": "Energy Saver"}, T0),
        "vacation": ap.RoleState("Off", {}, T0),
        "mode": ap.RoleState("Energy Saver", {}, T0),
        "microcontroller_connected": ap.RoleState(True, {}, T0),
    }, ("water_heater", "vacation", "mode", "microcontroller_connected"))),
    # Home Assistant fallback with the hass-macon link, mode, operation and setpoint entities, and neither
    # fault input (fault_code, active_error) received.
    "arctic_ha_no_faults": ("arctic.connector", "heat_pump/1", ap.Snapshot(ap.HA, {
        "connected": ap.RoleState("on", {}, T0),
        "unit_power": ap.RoleState("on", {}, T0),
        "working_mode": ap.RoleState("heating", {}, T0),
        "operation": ap.RoleState("idle", {}, T0),
        "active_setpoint": ap.RoleState("45.0", {"unit_of_measurement": "°C"}, T0),
    }, ("connected", "working_mode", "operation", "active_setpoint"))),
}


def main(rheem_sha, arctic_sha):
    out = {"_provenance": {"generator": "appliances/tests/decoder_payloads/make.py",
                           "bdh-sdk": version("bdh-sdk"),
                           "bdh-connector-rheem-hpwh": rheem_sha, "bdh-connector-arctic": arctic_sha}}
    for name, (module, type_id, snapshot) in CASES.items():
        decoded = importlib.import_module(module).decode(ap.ApplianceRef("unit", type_id, "Unit"), snapshot)
        out[name] = {"type": type_id, "snapshot": snapshot.to_dict(), "body": decoded.to_dict()}
    json.dump(out, sys.stdout, indent=2, sort_keys=True, ensure_ascii=False)
    sys.stdout.write("\n")


if __name__ == "__main__":
    main(*sys.argv[1:3])
