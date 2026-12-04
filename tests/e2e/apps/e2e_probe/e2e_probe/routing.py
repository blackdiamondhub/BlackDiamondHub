"""The probe's websocket: echoes what it gets, with who the hub says is asking.

stack_test.py opens it as a guest through the hub's app port (#469): refused
while the probe is hidden from guests, answered once it is shared, and closed
by the hub when it is hidden again.
"""
from channels.generic.websocket import AsyncWebsocketConsumer
from django.urls import path


class Echo(AsyncWebsocketConsumer):
    async def connect(self):
        await self.accept()

    async def receive(self, text_data=None, bytes_data=None):
        await self.send(text_data=f"{self.scope.get('bdh_mode', '?')}:{text_data or ''}")


websocket_urlpatterns = [path("e2e_probe/echo", Echo.as_asgi())]
