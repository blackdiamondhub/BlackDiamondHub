"""Every hub file that renders a hold button (data-bdh-hold), and the browser
case in test_holds_ui.py that proves its holds cancel on slide-off and on
pointercancel. test_holds.py fails when a file with a hold isn't listed here,
or a listed case has no test, so a new hold can't ship untested (#474).

Paths are relative to the repo root; values name a ``case_<name>`` method
on test_holds_ui.HoldCancelTests.
"""

HOLD_PAGES = {
    "hub_settings/templates/hub_settings/app_manage.html": "manage",
    "hub_settings/templates/hub_settings/_leftover_card.html": "leftover",
    "hub_settings/templates/hub_settings/apps.html": "leftover",
    "appliances/templates/appliances/connectors.html": "connectors",
    "hub_settings/templates/hub_settings/ha.html": "home_assistant",
    "hub/static/hub/home_edit.js": "home_edit",
    "wallscreens/templates/wallscreens/_row.html": "wall_screens",
    "wallscreens/static/wallscreens/settings.js": "wall_screens",
}
