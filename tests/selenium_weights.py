"""Seconds per Selenium test module in CI (#515).

tests/selenium_shards.py balances the CI shards with these. Each is the slowest
time the module took in the selenium shard jobs of eight CI runs on 2026-12-18
(50221155925 to 50374718354): from its first test starting to the next module's
first test, as the job log timestamps show. Refresh them the same way when a
module grows or a new one lands; a module not listed here counts as
selenium_shards.DEFAULT_WEIGHT.
"""
WEIGHTS = {
    "hub.tests.test_holds_ui": 313,
    "hub.tests.test_home_edit_ui": 281,
    "hub.tests.test_kiosk_blur": 163,
    "hub.tests.test_phone_layout_selenium": 162,
    "wallscreens.tests.test_selenium": 113,
    "hub.tests.test_scrollhint": 97,
    "hub.tests.test_home_sections_ui": 87,
    "hub.tests.test_guest_selenium": 69,
    "display.tests": 62,
    "egress.tests.test_talks_to_ui": 60,
    "hub.tests.test_shared_ui_ui": 58,
    "hub_settings.test_home_layout_drag_ui": 53,
    "hub_settings.test_apps_rebuild_ui": 50,
    "hub_settings.test_leftover_data_ui": 44,
    "appliances.tests.test_consumer_browser": 40,
    "appliances.tests.test_control_browser": 32,
    "hub.tests.test_tile_rows_ui": 30,
    "hub.tests.test_alerts": 25,
    "hub_settings.test_text_setting_ui": 24,
    "BlackDiamondHub.tests": 23,
    "hub.tests.test_settings_width": 16,
    "hub_settings.test_ha_access_look": 13,
    "hub.tests.test_kiosk_keyboard": 10,
    "broker.tests.test_share_blob_selenium": 10,
    "hub.tests.test_burn_in_ui": 9,
    "hub.tests.test_reveal": 9,
    "appliances.tests.test_h2_shots": 8,
    "appliances.tests.test_connect_ui": 7,
    "hub_settings.test_manage_header_ui": 7,
    "hub_settings.test_apps_resources_ui": 6,
    "broker.tests.test_saver_message_selenium": 4,
    "hub_settings.test_ha_choose_ui": 4,
    "hub_settings.test_mcp": 3,
    "hub.tests.test_remote": 3,
    "hub_settings.test_speech_layout": 2,
}