from django.urls import path

from . import feedback, home_edit, remote, views

urlpatterns = [
    path("status/", views.home_status, name="hub_status"),
    path("view/", views.view, name="hub_view"),
    path("home/layout/", home_edit.layout_api, name="hub_home_layout"),
    path("home/uninstall/<str:app_id>/", home_edit.uninstall_api, name="hub_home_uninstall"),
    path("clock/", views.clock, name="hub_clock"),
    path("shortcut/<slug:plugin>/<slug:shortcut>/", views.run_shortcut, name="hub_shortcut"),
    path("action/<slug:plugin>/", views.run_action, name="hub_action"),
    path("units/", views.set_units, name="hub_units"),
    path("assistant/", views.set_assistant, name="hub_assistant"),
    path("tools/", views.tools_list, name="hub_tools"),
    path("assist/<str:ticket>/", views.assist_page, name="hub_assist_page"),
    path("alerts/test/", views.alert_test, name="hub_alert_test"),
    path("alerts/sample/", views.alert_sample, name="hub_alert_sample"),
    path("tts/", views.tts, name="hub_tts"),
    path("remote/", remote.api, name="hub_remote"),
    path("feedback/submit/", feedback.submit, name="hub_feedback_submit"),
    path("feedback/unread/", feedback.unread, name="hub_feedback_unread"),
    path("events/hook/<slug:source>/<path:topic>", views.event_hook, name="hub_event_hook"),
]
