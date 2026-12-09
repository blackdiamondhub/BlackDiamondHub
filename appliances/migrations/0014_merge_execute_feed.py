"""Joins M5 H2's 0013_execute with main's 0013_merge_feed_register (M8 app view + feed). No operations:
the two touch different columns and tables."""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0013_execute"),
        ("appliances", "0013_merge_feed_register"),
    ]

    operations = []
