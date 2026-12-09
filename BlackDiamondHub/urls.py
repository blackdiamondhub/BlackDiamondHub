"""
URL configuration for BlackDiamondHub project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.1/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import path, include, re_path
from django.conf import settings
from django.contrib.auth import views as auth_views
from django.views.static import serve as serve_media

from . import views
from appliances.control import confirm as appliance_confirm
from broker import ticket_views
from hub import views as hub_views

urlpatterns = [
    path('admin/', admin.site.urls),
    path('accounts/', include('django.contrib.auth.urls')),
    path('', views.landing_page, name='landing_page'),
    path('og-image.png', hub_views.og_image, name='og_image'),
    path('hub/api/', include('hub.urls')),
    path('auth/', include('social_django.urls', namespace='social')),
    # Container apps: the hub's shell around each app's own origin.
    path('apps/', include('broker.urls')),
    # Appliances read by connector apps (appliances/), and their settings.
    path('appliances/', include('appliances.urls')),
    # Wall screens: the BDH Display kiosk app's native calls (remote sign-in).
    path('wall-screens/', include('wallscreens.urls')),
    # Page tickets for app pages (seam S5), asked for by the shell (broker/static/broker/embed-host.js).
    path('_bdh/tickets/page', ticket_views.page, name='ticket_page'),
    path('_bdh/tickets/read', ticket_views.read, name='ticket_read'),
    path('_bdh/tickets/action', ticket_views.action, name='ticket_action'),
    # Screen confirmation (seam S14): the hub's own hold sheet for a confirm: "screen" control.
    path('_bdh/confirm/prepare', appliance_confirm.prepare, name='confirm_prepare'),
    path('_bdh/confirm/<uuid:conf_id>/redeem', appliance_confirm.redeem, name='confirm_redeem'),
    path('_bdh/confirm/<uuid:conf_id>/cancel', appliance_confirm.cancel, name='confirm_cancel'),
]

# Hub apps are mounted from their PluginSpec (see settings.HUB_PLUGINS).
urlpatterns += [
    path(spec.prefix, include(spec.urls))
    for spec in settings.HUB_PLUGINS
    if spec.urls
]

# Uploaded files (inventory photos). Served by Django in production too:
# there is no separate web server in front of the app.
urlpatterns += [
    re_path(r'^media/(?P<path>.*)$', serve_media, {'document_root': settings.MEDIA_ROOT}),
]