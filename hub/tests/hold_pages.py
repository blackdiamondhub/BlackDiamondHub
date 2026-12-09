"""Every hub file that renders a hold button (data-bdh-hold), and the browser
cases in test_holds_ui.py that prove its holds cancel on slide-off and on
pointercancel. test_holds.py fails when a file with a hold isn't listed here,
when a file renders more holds than it lists cases for, or when a listed case has
no method, so a new hold can't ship untested (#474), even in a file that already
has one.

Paths are relative to the repo root; values are the ``case_<name>`` methods on
test_holds_ui.HoldCancelTests that press that file's holds, at least one per hold
the file renders (a ``data-bdh-hold`` attribute it writes; a selector doesn't count).
"""

HOLD_PAGES = {
    "hub_settings/templates/hub_settings/app_manage.html": ("manage",),
    "hub_settings/templates/hub_settings/_leftover_card.html": ("leftover",),
    "appliances/templates/appliances/connectors.html": ("connectors", "connectors_no_connector",
                                                        "connectors_allow_control"),
    "hub_settings/templates/hub_settings/ha.html": ("home_assistant",),
    "broker/templates/broker/_confirm_sheet.html": ("confirm_sheet",),
    "hub_settings/templates/hub_settings/_ha_mode.html": ("ha_limits_off",),
    "hub/static/hub/home_edit.js": ("home_edit",),
    "wallscreens/templates/wallscreens/_row.html": ("wall_screen_sign_in", "wall_screens"),
    "wallscreens/static/wallscreens/settings.js": ("wall_screen_sign_in", "wall_screens"),
}
