"""Appliance control: commands from the hub UI and from apps, through the connector, to the device
(docs/apps-and-connectors-design.md §5, §14.3; the seam is bdh-sdk docs/appliance-seam.md, ``seam: 1``).

- :mod:`.gate`: the device write gate (``BDH_DEVICE_WRITE_HOSTS``); closed on every deployed hub.
- :mod:`.rate`: class quotas and the physical-send caps.
- :mod:`.epoch`: S15's ``binding_gen`` and ``auth_epoch``.
- :mod:`.policy`: who may command what, re-checked at accept, claim and the final check.
- :mod:`.transport`: how a command reaches the device (in-hub ESPHome).
- :mod:`.pipeline`: accept, translate, claim, final check and handoff; the startup sweep.
- :mod:`.observe`: matching readings to commands; timeouts, overrides and incidents.
- :mod:`.results`: state and reason to plain words (``bdh_sdk.appliances.result_text``).
"""
