from django.urls import path

from . import views

# The only URL conf daphne-mcp serves (hub_mcp.asgi); the main hub never mounts it.
urlpatterns = [
    path("mcp", views.endpoint, name="mcp"),
]
