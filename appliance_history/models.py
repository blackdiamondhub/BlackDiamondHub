"""The history database (design §7.1). Appliances are referenced by their stable key, not a foreign key:
the rows live in another database and must survive a restore of either one."""
from django.db import models

LIVE = "live"
BACKFILL = "backfill"


class Series(models.Model):
    appliance_key = models.CharField(max_length=64)
    sensor = models.CharField(max_length=64)
    kind = models.CharField(max_length=8)  # num, bool, str, list
    unit = models.CharField(max_length=16, blank=True)
    mapping_version = models.PositiveIntegerField(default=0)
    created = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance_key", "sensor", "kind", "unit", "mapping_version"],
                                               name="one_series_per_identity")]

    def __str__(self):
        return f"{self.appliance_key}.{self.sensor} (v{self.mapping_version})"


class Obs(models.Model):
    """A source observation as received (a change or a heartbeat)."""
    series = models.ForeignKey(Series, on_delete=models.CASCADE, related_name="obs")
    observed_at = models.DateTimeField()
    value = models.JSONField(null=True)
    num = models.FloatField(null=True)  # the value as a number, for aggregates (bools are 0/1)
    source = models.CharField(max_length=16, blank=True)
    provenance = models.CharField(max_length=10, default=LIVE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["series", "observed_at"], name="one_obs_per_instant")]
        indexes = [models.Index(fields=["observed_at"], name="obs_observed_at")]


class Agg(models.Model):
    """Time-weighted aggregate of one series over one bucket. Only numeric series are aggregated."""
    series = models.ForeignKey(Series, on_delete=models.CASCADE)
    bucket = models.DateTimeField()
    mean = models.FloatField()
    min = models.FloatField()
    max = models.FloatField()
    last = models.FloatField()
    coverage = models.PositiveIntegerField()  # seconds of the bucket with a known value
    gap = models.BooleanField(default=False)  # part of the bucket had no known value
    low_res = models.BooleanField(default=False)  # from HA hourly statistics (backfill)

    class Meta:
        abstract = True


class Agg1m(Agg):
    class Meta:
        constraints = [models.UniqueConstraint(fields=["series", "bucket"], name="one_agg1m_per_bucket")]
        indexes = [models.Index(fields=["bucket"], name="agg1m_bucket")]


class Agg15m(Agg):
    class Meta:
        constraints = [models.UniqueConstraint(fields=["series", "bucket"], name="one_agg15m_per_bucket")]


class Event(models.Model):
    appliance_key = models.CharField(max_length=64)
    kind = models.CharField(max_length=40)
    observed_at = models.DateTimeField()
    data = models.JSONField(default=dict)
    source = models.CharField(max_length=16, blank=True)
    provenance = models.CharField(max_length=10, default=LIVE)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["appliance_key", "kind", "observed_at"],
                                               name="one_event_per_instant")]
        indexes = [models.Index(fields=["appliance_key", "observed_at"], name="event_appliance_at")]
