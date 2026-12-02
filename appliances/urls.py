from django.urls import path

from . import views

urlpatterns = [
    path("", views.appliances_page, name="appliances"),
    path("incidents/<int:pk>/acknowledge/", views.acknowledge, name="appliances_ack"),
    path("incidents/<int:pk>/howto/", views.howto_info, name="appliances_howto"),
    path("incidents/<int:pk>/howto/<int:page>/", views.howto_page, name="appliances_howto_page"),
    path("connectors/", views.connectors, name="appliances_connectors"),
    path("connectors/<slug:app_id>/new/", views.appliance_new, name="appliances_new"),
    path("<slug:key>/mapping/", views.mapping_page, name="appliances_mapping"),
    path("<slug:key>/details/", views.details_page, name="appliances_details"),
    path("<slug:key>/delete/", views.appliance_delete, name="appliances_delete"),
]
