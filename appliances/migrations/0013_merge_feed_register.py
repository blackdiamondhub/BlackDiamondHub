"""Joins M8a-1's 0011_app_view/0012_feed and M5's 0011_contracts/0012_register (made on parallel branches).

No operations: the two pairs touch different things. 0011_contracts and 0012_register add new tables plus
Appliance columns and a backfill UPDATE, which the 0012_feed row triggers treat like any other write (when
0012_feed runs first, the backfill's touches fold at that migration's commit). A hub that already runs M5
applies the M8a-1 pair, then this.
"""
from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [
        ("appliances", "0012_feed"),
        ("appliances", "0012_register"),
    ]

    operations = []
