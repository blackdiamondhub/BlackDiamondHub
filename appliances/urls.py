from django.urls import path

from . import views

urlpatterns = [
    path("", views.appliances_page, name="appliances"),
    path("incidents/<int:pk>/acknowledge/", views.acknowledge, name="appliances_ack"),
    path("incidents/<int:pk>/howto/", views.howto_info, name="appliances_howto"),
    path("incidents/<int:pk>/howto/<int:page>/", views.howto_page, name="appliances_howto_page"),
    path("connectors/", views.connectors, name="appliances_connectors"),
    path("connectors/<slug:app_id>/new/", views.appliance_new, name="appliances_new"),
    path("connectors/<slug:app_id>/guests/", views.connector_guests, name="appliances_connector_guests"),
    path("connectors/found/<int:pk>/connect/", views.proposal_connect, name="appliances_found_connect"),
    path("connectors/found/<int:pk>/ignore/", views.proposal_ignore, name="appliances_found_ignore"),
    path("connectors/ignored/<int:pk>/forget/", views.ignored_forget, name="appliances_ignored_forget"),
    path("connectors/notes/<int:pk>/dismiss/", views.settle_note_dismiss, name="appliances_settle_note_dismiss"),
    path("<slug:key>/approve/", views.appliance_approve, name="appliances_approve"),
    path("<slug:key>/mapping/", views.mapping_page, name="appliances_mapping"),
    path("<slug:key>/details/", views.details_page, name="appliances_details"),
    path("<slug:key>/delete/", views.appliance_delete, name="appliances_delete"),
    path("<slug:key>/delete/retry/", views.appliance_retry_remove, name="appliances_delete_retry"),
    path("<slug:key>/connect/", views.connect_page, name="appliances_connect"),
    path("<slug:key>/controls.json", views.controls_json, name="appliances_controls"),
    path("<slug:key>/controls/send/", views.controls_send, name="appliances_controls_send"),
    path("<slug:key>/controls/keep/", views.controls_keep, name="appliances_controls_keep"),
    path("<slug:key>/changes.json", views.changes_json, name="appliances_changes"),
    path("<slug:key>/control/allow/", views.control_allow, name="appliances_control_allow"),
    path("<slug:key>/control/off/", views.control_off, name="appliances_control_off"),
]
