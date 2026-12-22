from django.db import models

from netbox.models import ChangeLoggedModel

__all__ = (
    'BranchedRecord',
    'BranchedRecordSite',
    'GlobalRecord',
)


class GlobalRecord(ChangeLoggedModel):
    """
    A change-logged model which testing/configuration.py exempts from branching, so its tables exist only in main,
    while it refers to branched objects.
    """

    name = models.CharField(max_length=100)
    site = models.ForeignKey(to='dcim.Site', on_delete=models.CASCADE, related_name='+')
    region = models.ForeignKey(to='dcim.Region', on_delete=models.SET_NULL, null=True, blank=True, related_name='+')
    manufacturer = models.ForeignKey(
        to='dcim.Manufacturer', on_delete=models.PROTECT, null=True, blank=True, related_name='+'
    )
    platform = models.ForeignKey(to='dcim.Platform', on_delete=models.RESTRICT, null=True, blank=True, related_name='+')
    tenants = models.ManyToManyField(to='tenancy.Tenant', related_name='+', blank=True)

    def __str__(self):
        return self.name


class BranchedRecord(ChangeLoggedModel):
    """
    A branched model whose many-to-many field has an explicit through model that is not change-logged.
    """

    name = models.CharField(max_length=100)
    sites = models.ManyToManyField(to='dcim.Site', through='BranchedRecordSite', related_name='+', blank=True)

    def __str__(self):
        return self.name


class BranchedRecordSite(models.Model):
    """
    The through model of BranchedRecord.sites. Branching copies its table into each branch because it belongs to a
    many-to-many field of a branched model.
    """

    record = models.ForeignKey(to=BranchedRecord, on_delete=models.CASCADE, related_name='+')
    site = models.ForeignKey(to='dcim.Site', on_delete=models.CASCADE, related_name='+')
