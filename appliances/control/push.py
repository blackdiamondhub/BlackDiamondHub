"""Result pushes (M3 PR2, plan §9): a command an app submitted tells that app when its state changes.

Every path that writes a command's state calls :func:`changed` inside its transaction (accept, the
dispatched update, :func:`pipeline.settle`, which refusals, supersedes, sweeps and readbacks all go
through). After the commit the S9 result is queued for the install that submitted it, pinned to the
generation it was submitted with (``broker.events_bridge.send_to_install``). Hub-UI commands (no install)
aren't pushed. A push is best effort: the app can always read ``command_status``.
"""
import logging

from django.db import transaction

log = logging.getLogger(__name__)

#: The topic prefix. Apps can't publish under ``_``.
TOPIC = "_appliances/commands/"


def changed(cmd_id):
    """Push ``cmd_id``'s result once the current transaction commits."""
    transaction.on_commit(lambda: _queue(cmd_id))


def _queue(cmd_id):
    from broker import events_bridge

    from ..models import Command
    from .consumer import reasons_for
    from .results import wire

    try:
        cmd = Command.objects.filter(pk=cmd_id).first()
        if cmd is None or cmd.install_id is None or not cmd.install_gen:
            return
        events_bridge.send_to_install(cmd.install_id, cmd.install_gen, f"{TOPIC}{cmd.command_id}",
                                     wire(cmd, reasons_for(cmd.install_id, cmd.install_gen)))
    except Exception:  # noqa: BLE001 - never fail the write that settled it
        log.exception("appliances: result push for %s not queued", cmd_id)
