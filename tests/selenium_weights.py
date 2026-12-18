"""Seconds per Selenium test module in CI (#515), from recent green runs.

tests/selenium_shards.py balances the CI shards with these. Refresh them from
the shard jobs' summaries when a module grows; a module not listed here
counts as selenium_shards.DEFAULT_WEIGHT.
"""
WEIGHTS = {
    "hub.tests.test_home_edit_ui": 252,
    "hub.tests.test_home_sections_ui": 60,
    "hub.tests.test_kiosk_blur": 146,
    "hub.tests.test_kiosk_keyboard": 8,  # measured on builder.mi; refresh from CI
    "hub.tests.test_phone_layout_selenium": 40,  # 112 before the scroll-hint wait
    "hub.tests.test_holds_ui": 110,
    "hub.tests.test_guest_selenium": 65,
    "display.tests": 45,
    "hub.tests.test_scrollhint": 90,  # 30 before #105's snow-page sweeps
    "hub.tests.test_shared_ui_ui": 27,
    "hub.tests.test_alerts": 22,
    "BlackDiamondHub.tests": 20,
    "broker.tests.test_share_blob_selenium": 7,
    "hub_settings.test_manage_header_ui": 6,
    "hub_settings.test_text_setting_ui": 35,  # measured on builder.mi; refresh from CI
    "hub_settings.test_home_layout_drag_ui": 63,  # measured on builder.mi; refresh from CI
    "hub_settings.test_apps_resources_ui": 4,
    "hub.tests.test_reveal": 4,
    "hub_settings.test_mcp": 2,
    "hub.tests.test_remote": 2,
    "hub_settings.test_speech_layout": 2,
}