"""Keeps the history models in the ``history`` database and everything else out of it."""
from django.conf import settings

LABEL = "appliance_history"
ALIAS = "history"


def configured():
    return ALIAS in settings.DATABASES


class HistoryRouter:
    def db_for_read(self, model, **hints):
        return ALIAS if model._meta.app_label == LABEL else None

    db_for_write = db_for_read

    def allow_relation(self, obj1, obj2, **hints):
        if LABEL in (obj1._meta.app_label, obj2._meta.app_label):
            return obj1._meta.app_label == obj2._meta.app_label
        return None

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        if app_label == LABEL:
            return db == ALIAS
        if db == ALIAS:
            return False
        return None
