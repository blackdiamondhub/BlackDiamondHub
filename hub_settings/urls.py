from django.urls import include, path

from egress import views as egress_views
from wallscreens.urls import settings_urlpatterns as wallscreen_urls

from . import (
    apps_views, assistant_views, guests_views, ha_views, mcp_views, phone_views, prefs_views, speech_views, views,
)

urlpatterns = [
    path("", views.index, name="hub_settings"),
    path("location/", views.location_settings, name="hub_settings_location"),
    path("location/search/", views.location_search, name="hub_settings_location_search"),
    path("home/", views.home_layout, name="hub_settings_home"),
    path("quick/", views.quick_actions, name="hub_settings_quick"),
    path("home-assistant/", ha_views.ha_settings, name="hub_settings_ha"),
    path("home-assistant/test/", ha_views.ha_test, name="hub_settings_ha_test"),
    path("home-assistant/status/", ha_views.ha_status, name="hub_settings_ha_status"),
    path("speech/", speech_views.speech_settings, name="hub_settings_speech"),
    path("speech/preview/", speech_views.speech_preview, name="hub_settings_speech_preview"),
    path("speech/test/", speech_views.speech_test, name="hub_settings_speech_test"),
    path("speech/voice/", speech_views.speech_voice_preview, name="hub_settings_speech_voice"),
    path("speech/speaker/", speech_views.speaker_enabled, name="hub_settings_speaker_enabled"),
    path("phone/", phone_views.phone_settings, name="hub_settings_phone"),
    path("phone/test/", phone_views.phone_test, name="hub_settings_phone_test"),
    path("voice-assistant/", assistant_views.assistant, name="hub_settings_assistant"),
    path("preferences/", prefs_views.preferences, name="hub_settings_prefs"),
    path("apps/", apps_views.installed, name="hub_settings_apps"),
    path("guests/", guests_views.guests, name="hub_settings_guests"),
    path("apps/live/", apps_views.installed_live, name="hub_settings_apps_live"),
    path("apps/budget/", apps_views.memory_budget, name="hub_settings_apps_budget"),
    path("apps/update-all/", apps_views.update_all, name="hub_settings_apps_update_all"),
    path("apps/leftover/", apps_views.leftover, name="hub_settings_apps_leftover"),
    path("apps/leftover/<str:app_id>/delete/", apps_views.leftover_delete, name="hub_settings_leftover_delete"),
    path("apps/store/", apps_views.store, name="hub_settings_store"),
    path("apps/store/<str:app_id>/", apps_views.store_app, name="hub_settings_store_app"),
    path("apps/<str:app_id>/manage/", apps_views.manage, name="hub_settings_app_manage"),
    path("apps/<str:app_id>/restart/", apps_views.manage_restart, name="hub_settings_app_restart"),
    path("apps/<str:app_id>/update/", apps_views.manage_update, name="hub_settings_app_update"),
    path("apps/<str:app_id>/auto-update/", apps_views.manage_auto_update, name="hub_settings_app_auto_update"),
    path("apps/<str:app_id>/permissions/", apps_views.manage_permissions, name="hub_settings_app_permissions"),
    path("apps/<str:app_id>/share-grant/", apps_views.manage_share_grant, name="hub_settings_app_share_grant"),
    path("apps/<str:app_id>/manage/talks-to/fine/", egress_views.fine, name="hub_settings_app_egress_fine"),
    path("apps/<str:app_id>/manage/talks-to/undo/", egress_views.undo, name="hub_settings_app_egress_undo"),
    path("apps/connection-reports/", egress_views.reporting, name="hub_settings_egress_reporting"),
    path("apps/<str:app_id>/uninstall/", apps_views.manage_uninstall, name="hub_settings_app_uninstall"),
    path("app/<str:app_id>/", views.app_settings, name="hub_settings_app"),
    path("push/", views.push_stats, name="hub_settings_push"),
    path("away-home/", views.occupancy_page, name="hub_settings_occupancy"),
    path("wall-screens/", include(wallscreen_urls)),
    path("mcp/", mcp_views.mcp, name="hub_settings_mcp"),
    path("mcp/activity/", mcp_views.mcp_activity, name="hub_settings_mcp_activity"),
]
