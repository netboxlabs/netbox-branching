"""
Tests for deleting an object inside a branch when other models refer to it (issue #778).

A branch's connection searches the branch's schema first and main's second, so a cascade that reaches a table the
branch has no copy of would land in main. NetBox keeps a deletion's referential actions to the tables the router
reports as present in the database being deleted from; these tests check that the router answers that question
correctly in both directions:

  * Rows of a model that is not branched (bookmarks, subscriptions, the fixture plugin's GlobalRecord) are left
    alone by a deletion inside a branch, and follow the object only when it is deleted in main, by the merge.
  * Rows of a table that each branch holds its own copy of (an automatic or explicit many-to-many table of a
    branched model, tagged items) are still removed from the branch's copy, and only from it.

A PROTECT or RESTRICT reference from a model that is not branched still prevents the deletion inside the branch.
"""

import uuid
from unittest import skipUnless

from branching_test_plugin.models import BranchedRecord, BranchedRecordSite, GlobalRecord
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, connections
from django.db.models import ProtectedError, RestrictedError
from django.test import RequestFactory
from django.urls import reverse

from core.models import ObjectChange
from dcim.models import Manufacturer, Platform, Region, Site
from extras.models import Bookmark, ConfigContext, Subscription, Tag, TaggedItem
from netbox.context_managers import event_tracking
from netbox.models import deletion as netbox_deletion
from netbox_branching.models import Branch
from netbox_branching.tests.utils import FastTeardownTransactionTestCase, provision_branch
from netbox_branching.utilities import activate_branch
from tenancy.models import Tenant

User = get_user_model()

# NetBox v4.7.8 and later leave alone the related rows of a model which the router reports as absent from the database
# a deletion runs in (netbox-community/netbox#24043). Before that, a deletion inside a branch changes them in main.
NETBOX_SCOPES_DELETIONS = hasattr(netbox_deletion, 'ScopedCollector')
REQUIRES_SCOPED_DELETIONS = 'Requires NetBox v4.7.8 or later, which scopes deletions to their database'


class DeleteInBranchTestCase(FastTeardownTransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        self.user = User.objects.create_user(username='testuser')
        with event_tracking(self._make_request()):
            self.site = Site.objects.create(name='Site 1', slug='site-1')
            self.region = Region.objects.create(name='Region 1', slug='region-1')
            self.tenant = Tenant.objects.create(name='Tenant 1', slug='tenant-1')

    def tearDown(self):
        for branch in Branch.objects.all():
            if hasattr(connections._connections, branch.connection_name):
                connections[branch.connection_name].close()

    def _make_request(self):
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user
        return request

    def _create_global_record(self):
        record = GlobalRecord.objects.create(name='Record 1', site=self.site, region=self.region)
        record.tenants.add(self.tenant)
        return record

    def _assert_global_record_intact(self, record):
        record = GlobalRecord.objects.using(DEFAULT_DB_ALIAS).get(pk=record.pk)
        self.assertEqual(record.site_id, self.site.pk)
        self.assertEqual(record.region_id, self.region.pk)
        self.assertEqual(list(record.tenants.using(DEFAULT_DB_ALIAS).values_list('pk', flat=True)), [self.tenant.pk])

    @skipUnless(NETBOX_SCOPES_DELETIONS, REQUIRES_SCOPED_DELETIONS)
    def test_delete_object_leaves_unbranched_rows_in_main(self):
        """
        Deleting objects inside a branch leaves the rows of models that are not branched untouched in main: a
        cascade from a foreign key or a generic relation, a nullable foreign key, and a many-to-many relation.
        """
        Bookmark.objects.create(object=self.site, user=self.user)
        Subscription.objects.create(object=self.site, user=self.user)
        record = self._create_global_record()
        branch = provision_branch(user=self.user)

        with activate_branch(branch), event_tracking(self._make_request()):
            Site.objects.get(pk=self.site.pk).delete()
            Region.objects.get(pk=self.region.pk).delete()
            Tenant.objects.get(pk=self.tenant.pk).delete()

        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
            self.assertFalse(Region.objects.filter(pk=self.region.pk).exists())
            self.assertFalse(Tenant.objects.filter(pk=self.tenant.pk).exists())

        # Nothing has changed in main
        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())
        self.assertEqual(Bookmark.objects.filter(object_id=self.site.pk).count(), 1)
        self.assertEqual(Subscription.objects.filter(object_id=self.site.pk).count(), 1)
        self._assert_global_record_intact(record)

        # The branch did not record a change to the record, which it has no copy of
        global_record_type = ContentType.objects.get_for_model(GlobalRecord)
        self.assertFalse(
            ObjectChange.objects.using(branch.connection_name).filter(changed_object_type=global_record_type).exists()
        )

    @skipUnless(NETBOX_SCOPES_DELETIONS, REQUIRES_SCOPED_DELETIONS)
    def test_delete_queryset_leaves_unbranched_rows_in_main(self):
        """
        Deleting through a queryset inside a branch, outside of a request, leaves the rows of models that are not
        branched untouched in main.
        """
        Bookmark.objects.create(object=self.site, user=self.user)
        record = self._create_global_record()
        branch = provision_branch(user=self.user)

        with activate_branch(branch):
            Site.objects.filter(pk=self.site.pk).delete()
            Region.objects.filter(pk=self.region.pk).delete()
            Tenant.objects.filter(pk=self.tenant.pk).delete()
            self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())

        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())
        self.assertEqual(Bookmark.objects.filter(object_id=self.site.pk).count(), 1)
        self._assert_global_record_intact(record)

    def test_protect_and_restrict_prevent_deletion_in_branch(self):
        """
        A PROTECT or RESTRICT reference from a model that is not branched prevents deleting the object inside a
        branch, as it would in main, rather than only when the deletion is merged.
        """
        manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
        platform = Platform.objects.create(name='Platform 1', slug='platform-1')
        GlobalRecord.objects.create(name='Record 1', site=self.site, manufacturer=manufacturer, platform=platform)
        branch = provision_branch(user=self.user)

        with activate_branch(branch), event_tracking(self._make_request()):
            with self.assertRaises(ProtectedError):
                Manufacturer.objects.get(pk=manufacturer.pk).delete()
            with self.assertRaises(RestrictedError):
                Platform.objects.get(pk=platform.pk).delete()

        for using in (branch.connection_name, DEFAULT_DB_ALIAS):
            with self.subTest(using=using):
                self.assertTrue(Manufacturer.objects.using(using).filter(pk=manufacturer.pk).exists())
                self.assertTrue(Platform.objects.using(using).filter(pk=platform.pk).exists())

    def test_delete_object_cascades_into_branch_tables(self):
        """
        Deleting objects inside a branch still removes the related rows of the tables the branch holds its own copy
        of, and only from that copy: an automatic many-to-many table of a branched model, an explicit through table
        that is not change-logged, and tagged items.
        """
        config_context = ConfigContext.objects.create(name='Config Context 1', data={})
        config_context.sites.add(self.site)
        branched_record = BranchedRecord.objects.create(name='Branched Record 1')
        branched_record.sites.add(self.site)
        tag = Tag.objects.create(name='Tag 1', slug='tag-1')
        self.site.tags.add(tag)
        site_type = ContentType.objects.get_for_model(Site)

        branch = provision_branch(user=self.user)
        config_context_sites = ConfigContext.sites.through

        with activate_branch(branch), event_tracking(self._make_request()):
            ConfigContext.objects.get(pk=config_context.pk).delete()
            Site.objects.get(pk=self.site.pk).delete()

        for using, expected in ((branch.connection_name, 0), (DEFAULT_DB_ALIAS, 1)):
            with self.subTest(using=using):
                self.assertEqual(
                    config_context_sites.objects.using(using).filter(configcontext_id=config_context.pk).count(),
                    expected,
                )
                self.assertEqual(BranchedRecordSite.objects.using(using).filter(site_id=self.site.pk).count(), expected)
                self.assertEqual(
                    TaggedItem.objects.using(using).filter(content_type=site_type, object_id=self.site.pk).count(),
                    expected,
                )

    def test_merge_and_revert(self):
        """
        Merging a deletion made inside a branch removes the unbranched rows that refer to the object from main, and
        the merge can be reverted.
        """
        Bookmark.objects.create(object=self.site, user=self.user)
        record = self._create_global_record()
        branch = provision_branch(user=self.user)

        with activate_branch(branch), event_tracking(self._make_request()):
            Site.objects.get(pk=self.site.pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(Site.objects.filter(pk=self.site.pk).exists())
        self.assertFalse(Bookmark.objects.filter(object_id=self.site.pk).exists())
        self.assertFalse(GlobalRecord.objects.filter(pk=record.pk).exists())

        branch.revert(user=self.user, commit=True)

        self.assertTrue(Site.objects.filter(pk=self.site.pk).exists())
