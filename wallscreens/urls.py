from django.urls import path

from hub_settings.views import staff_page

from . import views

# /wall-screens/: the kiosk app's native calls.
urlpatterns = [
    path("device/check-in/", views.device_check_in, name="wallscreens_check_in"),
    path("device/redeem/", views.device_redeem, name="wallscreens_redeem"),
    path("device/enrol/", views.device_enrol, name="wallscreens_enrol"),
    path("device/render-key/", views.device_render_key, name="wallscreens_render_key"),
    path("device/render/", views.device_render, name="wallscreens_render"),
]

# Settings -> Wall screens (included by hub_settings.urls).
settings_urlpatterns = [
    path("", staff_page(views.page), name="hub_settings_wallscreens"),
    path("rows/", views.rows_json, name="hub_settings_wallscreens_rows"),
    path("admin-stays/", views.admin_stays, name="hub_settings_wallscreens_stays"),
    path("set-up/", views.enrol_start, name="hub_settings_wallscreens_enrol"),
    path("op/<str:op>/", views.op_status, name="hub_settings_wallscreens_op"),
    path("<str:public_id>/sign-in/", views.sign_in, name="hub_settings_wallscreens_sign_in"),
    path("<str:public_id>/sign-out/", views.sign_out, name="hub_settings_wallscreens_sign_out"),
    path("<str:public_id>/rename/", views.rename, name="hub_settings_wallscreens_rename"),
    path("<str:public_id>/remove/", views.remove, name="hub_settings_wallscreens_remove"),
]
