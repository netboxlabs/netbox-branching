"""
Tests for Branch merge functionality with common base class and iterative merge strategy.
"""

import contextlib
import hashlib
import unittest.mock
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.exceptions import ValidationError
from django.db import connections
from django.test import RequestFactory, SimpleTestCase
from django.urls import reverse
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from circuits.models import Circuit, CircuitTermination, CircuitType, Provider
from core.models import DataFile, DataSource, ObjectChange
from dcim.choices import CableProfileChoices, DeviceFaceChoices, SubdeviceRoleChoices
from dcim.models import (
    Cable,
    CablePath,
    Device,
    DeviceBay,
    DeviceRole,
    DeviceType,
    FrontPort,
    Interface,
    InterfaceTemplate,
    Location,
    MACAddress,
    Manufacturer,
    ModuleBay,
    ModuleBayTemplate,
    PortMapping,
    Rack,
    RearPort,
    Region,
    Site,
    VirtualChassis,
)
from extras.choices import CustomFieldTypeChoices
from extras.models import ConfigTemplate, CustomField, Tag
from ipam.models import IPAddress
from netbox.context_managers import event_tracking
from netbox_branching.choices import BranchMergeStrategyChoices, BranchStatusChoices
from netbox_branching.error_report import build_error_report, get_entry_message, get_merge_recommendations
from netbox_branching.models import Branch, ChangeDiff
from netbox_branching.tests.utils import CableTestMixin, FastTeardownTransactionTestCase, provision_branch
from netbox_branching.utilities import DELETED, _deep_merge_dict, _strip_deleted, activate_branch, diff_for_merge
from users.models import Owner, OwnerGroup
from utilities.exceptions import AbortTransaction
from wireless.models import WirelessLink

User = get_user_model()


class BaseMergeTests(CableTestMixin):
    """
    Mixin with common merge tests for all merge strategies.

    Subclasses should inherit from both this mixin and FastTeardownTransactionTestCase,
    and must
    define a MERGE_STRATEGY class attribute using BranchMergeStrategyChoices.

    Example:
        class IterativeMergeTestCase(BaseMergeTests, FastTeardownTransactionTestCase):
            MERGE_STRATEGY = BranchMergeStrategyChoices.ITERATIVE
    """

    MERGE_STRATEGY = None

    serialized_rollback = True

    def setUp(self):
        """Set up common test data."""
        self.user = User.objects.create_user(username='testuser')

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Create some base objects in main
        with event_tracking(request):
            self.manufacturer = Manufacturer.objects.create(name='Manufacturer 1', slug='manufacturer-1')
            self.device_type = DeviceType.objects.create(
                manufacturer=self.manufacturer, model='Device Type 1', slug='device-type-1'
            )
            self.device_role = DeviceRole.objects.create(name='Device Role 1', slug='device-role-1')

    def tearDown(self):
        """Close any branch connections that were actually opened during the test."""
        for branch in Branch.objects.all():
            if hasattr(connections._connections, branch.connection_name):
                connections[branch.connection_name].close()

    def _create_and_provision_branch(self, name='Test Branch'):
        """Helper to create and provision a branch using the subclass's merge strategy."""
        return provision_branch(user=self.user, name=name, merge_strategy=self.MERGE_STRATEGY)

    def _assert_object_changes(self, branch, model, object_id, expected_count, expected_actions=None):
        """
        Helper to verify ObjectChanges for an object in a branch.

        Args:
            branch: The Branch to check
            model: The model class (e.g., Site)
            object_id: The object's primary key
            expected_count: Expected number of changes
            expected_actions: Optional list of expected actions in order (e.g., ['create'], ['update', 'delete'])

        Returns:
            QuerySet of changes
        """
        content_type = ContentType.objects.get_for_model(model)
        changes = (
            branch.get_unmerged_changes()
            .filter(changed_object_type=content_type, changed_object_id=object_id)
            .order_by('time')
        )
        self.assertEqual(changes.count(), expected_count)

        if expected_actions:
            actual_actions = [c.action for c in changes]
            self.assertEqual(actual_actions, expected_actions)

        return changes

    def test_merge_basic_create(self):
        """
        Test basic create operation with merge and revert.
        Merge: creates object in main
        Revert: deletes the created object
        """
        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create site
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')
            site_id = site.id

        # Verify ObjectChange was created in branch
        self._assert_object_changes(branch, Site, site_id, 1, ['create'])

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify site exists in main after merge
        self.assertTrue(Site.objects.filter(id=site_id).exists())
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.name, 'Test Site')
        self.assertEqual(site.slug, 'test-site')

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify site is deleted after revert
        self.assertFalse(Site.objects.filter(id=site_id).exists())

    def test_merge_basic_update(self):
        """
        Test basic update operation with merge and revert.
        Merge: updates object in main
        Revert: restores object to original state
        """
        # Create a request context for creating the site
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Create site in main WITH event tracking (like the real app does)
        with event_tracking(request):
            site = Site.objects.create(
                name='Original Site', slug='test-site', description='Original', custom_field_data={}
            )
        site_id = site.id
        original_description = site.description

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: update site
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.description = 'Updated'
            site.save()

        # Verify ObjectChange was created in branch
        self._assert_object_changes(branch, Site, site_id, 1, ['update'])

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify site is updated in main after merge
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.description, 'Updated')

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify site is restored to original state after revert
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.description, original_description)

    def test_merge_preserves_unmodified_custom_fields(self):
        """
        Regression test for #588: a branch that modifies one custom field must not
        wipe out other custom fields that were set in main before the branch.

        NetBox 4.6 (PR #21691) switched ObjectChange.diff() to use deep_compare_dict,
        which returns only the changed keys within nested dicts. Without a merge in
        update_object(), applying that partial dict via setattr replaces the entire
        custom_field_data on the main schema and unrelated custom fields disappear.
        """
        site_ct = ContentType.objects.get_for_model(Site)
        cf1 = CustomField.objects.create(name='cf1', required=False)
        cf1.object_types.set([site_ct])
        cf2 = CustomField.objects.create(name='cf2', required=False)
        cf2.object_types.set([site_ct])

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In main: create site and set cf1
        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            site.snapshot()
            site.custom_field_data['cf1'] = 'main-value'
            site.save()
        site_id = site.id

        # Create branch (snapshots main state including cf1='main-value')
        branch = self._create_and_provision_branch()

        # In branch: set cf2 only — should leave cf1 untouched on merge
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.custom_field_data['cf2'] = 'branch-value'
            site.save()

        branch.merge(user=self.user, commit=True)

        site = Site.objects.get(id=site_id)
        self.assertEqual(site.custom_field_data, {'cf1': 'main-value', 'cf2': 'branch-value'})

        # Revert restores cf1 untouched and removes cf2 entirely. cf2 was never present in
        # main's pre-branch state, so diff_for_merge() reverses the branch's addition by
        # dropping the key rather than leaving a stale cf2=None behind. (#592)
        branch.revert(user=self.user, commit=True)

        site = Site.objects.get(id=site_id)
        self.assertEqual(site.custom_field_data, {'cf1': 'main-value'})

    def test_merge_removes_deleted_nested_json_key(self):
        """
        Regression test for #592: deleting a key from inside a JSON field's value (here a
        JSON-type custom field, but the same applies to local_context_data) must remove the
        key on the main schema when the branch is merged — not leave it behind as None.

        NetBox's deep_compare_dict reads nested values with dict.get(), so it cannot tell a
        removed key apart from a key set to None and silently drops the removal from
        ObjectChange.diff(). diff_for_merge() recovers the removal via key membership and the
        deep merge drops it, so main matches the branch's intended JSON exactly.
        """
        site_ct = ContentType.objects.get_for_model(Site)
        jsoncf = CustomField.objects.create(name='jsoncf', type=CustomFieldTypeChoices.TYPE_JSON, required=False)
        jsoncf.object_types.set([site_ct])

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In main: create site and set the JSON custom field to a three-key object
        original = {'f1': '1', 'f2': '2', 'f3': None}
        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            site.snapshot()
            site.custom_field_data['jsoncf'] = dict(original)
            site.save()
        site_id = site.id

        branch = self._create_and_provision_branch()

        # In branch: remove both 'f2' (value '2') and 'f3' (value None). The None-valued
        # deletion guards the membership check in diff_for_merge.
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.custom_field_data['jsoncf'] = {'f1': '1'}
            site.save()

        branch.merge(user=self.user, commit=True)

        # f2 and f3 must be gone — not present as {'f2': None, 'f3': None}
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.custom_field_data['jsoncf'], {'f1': '1'})

        # Revert restores the original JSON value, re-adding the deleted key
        branch.revert(user=self.user, commit=True)

        site = Site.objects.get(id=site_id)
        self.assertEqual(site.custom_field_data['jsoncf'], original)

    def _edit_site(self, request, site, branch=None, **values):
        """Apply each of ``values`` to the site as a logged change, in the branch if given."""
        with activate_branch(branch) if branch else contextlib.nullcontext(), event_tracking(request):
            site = Site.objects.get(pk=site.pk)
            site.snapshot()
            for name, value in values.items():
                setattr(site, name, value)
            site.save()

    def test_merge_and_revert_round_tripped_field(self):
        """
        A field the branch changed and changed back keeps what main set in the meantime, on merge and on
        revert, without a conflict: the branch's net change to it is nothing. Fields the branch did change
        in the same requests are still merged and reverted.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1', description='original', status='active')
        branch = self._create_and_provision_branch()

        self._edit_site(request, site, branch, description='branch', status='planned')
        self._edit_site(request, site, branch, description='original')
        self._edit_site(request, site, description='main before merge')

        diff = ChangeDiff.objects.get(branch=branch, object_id=site.pk)
        self.assertIsNone(diff.conflicts)
        self.assertEqual(diff.get_superseded_fields(), {'description'})

        branch.merge(user=self.user, commit=True)
        site.refresh_from_db()
        self.assertEqual(site.description, 'main before merge')
        self.assertEqual(site.status, 'planned')

        self._edit_site(request, site, description='main after merge')

        branch.refresh_from_db()
        branch.revert(user=self.user, commit=True)
        site.refresh_from_db()
        self.assertEqual(site.description, 'main after merge')
        self.assertEqual(site.status, 'active')

    def test_merge_round_tripped_field_alone_leaves_main_untouched(self):
        """
        When the round-tripped field is all the branch changed, merge and revert write nothing to the object.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1', description='original')
        branch = self._create_and_provision_branch()

        self._edit_site(request, site, branch, description='branch')
        self._edit_site(request, site, branch, description='original')
        self._edit_site(request, site, description='main')

        changes = ObjectChange.objects.filter(
            changed_object_type=ContentType.objects.get_for_model(Site), changed_object_id=site.pk
        )
        change_count = changes.count()

        branch.merge(user=self.user, commit=True)
        self.assertEqual(Site.objects.get(pk=site.pk).description, 'main')

        branch.refresh_from_db()
        branch.revert(user=self.user, commit=True)
        self.assertEqual(Site.objects.get(pk=site.pk).description, 'main')
        self.assertEqual(changes.count(), change_count)

    def test_merge_keeps_main_edit_made_after_sync(self):
        """
        Merge replays the change sync records for main's edit, but must not write it over a later main edit
        to the same field.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1', description='original', status='active')
        branch = self._create_and_provision_branch()

        self._edit_site(request, site, branch, status='planned')
        self._edit_site(request, site, description='main 1')
        branch.sync(user=self.user, commit=True)
        self._edit_site(request, site, description='main 2')

        branch.refresh_from_db()
        self.assertIsNone(ChangeDiff.objects.get(branch=branch, object_id=site.pk).conflicts)
        branch.merge(user=self.user, commit=True)
        site.refresh_from_db()
        self.assertEqual(site.description, 'main 2')
        self.assertEqual(site.status, 'planned')

    def test_merge_round_tripped_json_key_keeps_main_sibling(self):
        """
        A JSON field the branch changed and changed back is merged key by key, so a sibling key that
        main changed in the meantime survives. Refs: #688
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            device = Device.objects.create(
                name='Device 1',
                device_type=self.device_type,
                role=self.device_role,
                site=site,
                local_context_data={'a': '1', 'b': '1'},
            )
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            for value in ('2', '1'):
                device = Device.objects.get(pk=device.pk)
                device.snapshot()
                device.local_context_data = {'a': value, 'b': '1'}
                device.save()

        with event_tracking(request):
            device = Device.objects.get(pk=device.pk)
            device.snapshot()
            device.local_context_data = {'a': '1', 'b': '2'}
            device.save()

        branch.merge(user=self.user, commit=True)
        self.assertEqual(Device.objects.get(pk=device.pk).local_context_data, {'a': '1', 'b': '2'})

    def test_merge_removes_deleted_local_context_key(self):
        """
        Regression test for #592 covering local_context_data (the "or local context" half of
        issue #588). Deleting a key from a Device's local_context_data in a branch must remove
        the key on main when merged, and merging an unrelated key must leave siblings intact.
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In main: create a device with a three-key local context
        original = {'a': '1', 'b': '2', 'c': None}
        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            device = Device.objects.create(
                name='Device 1',
                device_type=self.device_type,
                role=self.device_role,
                site=site,
                local_context_data=dict(original),
            )
        device_id = device.id

        branch = self._create_and_provision_branch()

        # In branch: remove the 'b' key and add a new 'd' key
        with activate_branch(branch), event_tracking(request):
            device = Device.objects.get(id=device_id)
            device.snapshot()
            device.local_context_data = {'a': '1', 'c': None, 'd': '4'}
            device.save()

        branch.merge(user=self.user, commit=True)

        device = Device.objects.get(id=device_id)
        self.assertEqual(device.local_context_data, {'a': '1', 'c': None, 'd': '4'})

        # Revert restores the original context exactly: 'b' returns and 'd' is dropped
        branch.revert(user=self.user, commit=True)

        device = Device.objects.get(id=device_id)
        self.assertEqual(device.local_context_data, original)

    def test_merge_basic_delete(self):
        """
        Test basic delete operation with merge and revert.
        Merge: deletes object from main
        Revert: restores the deleted object with original values
        """
        # Create site in main
        site = Site.objects.create(name='Test Site', slug='test-site')
        site_id = site.id
        original_name = site.name
        original_slug = site.slug

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: delete site
        with activate_branch(branch), event_tracking(request):
            Site.objects.get(id=site_id).delete()

        # Verify ObjectChange was created in branch
        self._assert_object_changes(branch, Site, site_id, 1, ['delete'])

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify site is deleted in main
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify site is restored after revert
        self.assertTrue(Site.objects.filter(id=site_id).exists())
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.name, original_name)
        self.assertEqual(site.slug, original_slug)

    def test_merge_basic_create_update_delete(self):
        """
        Test create, update, then delete same object with merge and revert.
        Merge: skips object (not created in main) after collapsing
        """
        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create, update, then delete site
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.create(name='Temp Site', slug='temp-site')
            site_id = site.id

            site.snapshot()
            site.description = 'Modified'
            site.save()

            site.delete()

        # Verify 3 ObjectChanges were created in branch
        self._assert_object_changes(branch, Site, site_id, 3, ['create', 'update', 'delete'])

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify site does not exist in main (skipped during merge)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify no changes occurred (object was never created in main)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

    def test_merge_create_device_and_delete_old(self):
        """
        Test create new object, then delete old object with merge and revert.
        Merge: creates new device with interface and deletes old device with interface
        Revert: restores old device with interface and deletes new device with interface
        """
        # Create device with interface in main
        site = Site.objects.create(name='Site 1', slug='site-1')
        device_a = Device.objects.create(
            name='Device A', site=site, device_type=self.device_type, role=self.device_role
        )
        device_a_id = device_a.id
        device_a_name = device_a.name

        interface_a = Interface.objects.create(device=device_a, name='eth0', type='1000base-t')
        interface_a_id = interface_a.id
        interface_a_name = interface_a.name

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()  # Set request id for ObjectChange tracking
        request.user = self.user

        # In branch: create new device with interface, delete old device with interface
        with activate_branch(branch), event_tracking(request):
            device_b = Device.objects.create(
                name='Device B',
                site=Site.objects.first(),
                device_type=DeviceType.objects.first(),
                role=DeviceRole.objects.first(),
            )
            device_b_id = device_b.id

            # Create interface on new device
            interface_b = Interface.objects.create(device=device_b, name='eth0', type='1000base-t')
            interface_b_id = interface_b.id

            # Delete old device (cascade deletes interface_a)
            Device.objects.get(id=device_a_id).delete()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify main schema
        self.assertFalse(Device.objects.filter(id=device_a_id).exists())
        self.assertFalse(Interface.objects.filter(id=interface_a_id).exists())
        self.assertTrue(Device.objects.filter(id=device_b_id).exists())
        self.assertTrue(Interface.objects.filter(id=interface_b_id).exists())

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert restored old device/interface and deleted new ones
        self.assertTrue(Device.objects.filter(id=device_a_id).exists())
        self.assertTrue(Interface.objects.filter(id=interface_a_id).exists())
        self.assertFalse(Device.objects.filter(id=device_b_id).exists())
        self.assertFalse(Interface.objects.filter(id=interface_b_id).exists())

        device_a_restored = Device.objects.get(id=device_a_id)
        self.assertEqual(device_a_restored.name, device_a_name)

        interface_a_restored = Interface.objects.get(id=interface_a_id)
        self.assertEqual(interface_a_restored.name, interface_a_name)

    def test_merge_create_with_multiple_updates(self):
        """
        Test create object then update it multiple times with merge and revert.
        Merge: creates object with final state after collapsed updates
        Revert: deletes the created object
        """
        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()  # Set request id for ObjectChange tracking
        request.user = self.user

        # In branch: create site and update it multiple times
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.create(name='New Site', slug='new-site', description='Initial')
            site_id = site.id

            site.snapshot()
            site.description = 'Modified 1'
            site.save()

            site.snapshot()
            site.description = 'Modified 2'
            site.name = 'New Site Final'
            site.save()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify main schema - should have final state
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.name, 'New Site Final')
        self.assertEqual(site.description, 'Modified 2')
        self.assertEqual(site.slug, 'new-site')

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted the created object
        self.assertFalse(Site.objects.filter(id=site_id).exists())

    def _edit_description(self, branch, model, pk, description):
        """Edit an object in its own request, re-fetching it so the snapshot carries the current counter values."""
        with activate_branch(branch), event_tracking(self._make_request()):
            obj = model.objects.get(pk=pk)
            obj.snapshot()
            obj.description = description
            obj.save()

    def _add_interface_template(self, branch, device_type, name):
        with activate_branch(branch), event_tracking(self._make_request()):
            InterfaceTemplate.objects.create(device_type_id=device_type.pk, name=name, type='1000base-t')

    def test_merge_counter_cache_create_then_update(self):
        """Counter cache fields are recomputed in main, not copied from a later update's snapshot."""
        branch = self._create_and_provision_branch()
        with activate_branch(branch), event_tracking(self._make_request()):
            device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='DT2', slug='dt2')
        self._add_interface_template(branch, device_type, 'eth0')
        self._edit_description(branch, DeviceType, device_type.pk, 'Updated')

        branch.merge(user=self.user, commit=True)

        device_type = DeviceType.objects.get(pk=device_type.pk)
        self.assertEqual(device_type.description, 'Updated')
        self.assertEqual(device_type.interface_template_count, 1)

        branch.revert(user=self.user, commit=True)
        self.assertFalse(DeviceType.objects.filter(pk=device_type.pk).exists())

    def test_merge_counter_cache_update_existing_object(self):
        """An update straddling a counter change doesn't write the counter on top of the replayed children."""
        branch = self._create_and_provision_branch()
        self._edit_description(branch, DeviceType, self.device_type.pk, 'First')
        self._add_interface_template(branch, self.device_type, 'eth0')
        self._edit_description(branch, DeviceType, self.device_type.pk, 'Second')

        branch.merge(user=self.user, commit=True)
        device_type = DeviceType.objects.get(pk=self.device_type.pk)
        self.assertEqual(device_type.description, 'Second')
        self.assertEqual(device_type.interface_template_count, 1)

        branch.revert(user=self.user, commit=True)
        device_type = DeviceType.objects.get(pk=self.device_type.pk)
        self.assertEqual(device_type.description, '')
        self.assertEqual(device_type.interface_template_count, 0)

    def test_revert_counter_cache_restored_object(self):
        """Restoring a deleted object doesn't keep the counter its restored children add back."""
        with event_tracking(self._make_request()):
            device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='DT2', slug='dt2')
            InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
        self.assertEqual(DeviceType.objects.get(pk=device_type.pk).interface_template_count, 1)

        branch = self._create_and_provision_branch()
        with activate_branch(branch), event_tracking(self._make_request()):
            DeviceType.objects.get(pk=device_type.pk).delete()

        branch.merge(user=self.user, commit=True)
        self.assertFalse(DeviceType.objects.filter(pk=device_type.pk).exists())

        branch.revert(user=self.user, commit=True)
        self.assertEqual(DeviceType.objects.get(pk=device_type.pk).interface_template_count, 1)

    def test_merge_complex_dependency_chain(self):
        """
        Test complex scenario with multiple creates, updates, and deletes with merge and revert.
        Merge: creates new devices with interfaces, updates device, and deletes old device
        Revert: deletes all created objects in reverse order and restores deleted device
        """
        # Create initial devices in main
        site = Site.objects.create(name='Site 1', slug='site-1')
        device_a = Device.objects.create(
            name='Device A', site=site, device_type=self.device_type, role=self.device_role
        )
        device_a_id = device_a.id
        device_a_name = device_a.name

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()  # Set request id for ObjectChange tracking
        request.user = self.user

        # In branch: complex operations
        with activate_branch(branch), event_tracking(request):
            # Create new devices
            device_b = Device.objects.create(
                name='Device B',
                site=Site.objects.first(),
                device_type=DeviceType.objects.first(),
                role=DeviceRole.objects.first(),
            )
            device_b_id = device_b.id

            device_c = Device.objects.create(
                name='Device C',
                site=Site.objects.first(),
                device_type=DeviceType.objects.first(),
                role=DeviceRole.objects.first(),
            )
            device_c_id = device_c.id

            # Create interface on device_b
            interface_b1 = Interface.objects.create(device=device_b, name='eth0', type='1000base-t')
            interface_b1_id = interface_b1.id

            # Create another interface on device_b
            interface_b2 = Interface.objects.create(device=device_b, name='eth1', type='1000base-t')
            interface_b2_id = interface_b2.id

            # Update device_b
            device_b.snapshot()
            device_b.name = 'Device B Updated'
            device_b.save()

            # Delete device_a
            Device.objects.get(id=device_a_id).delete()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify main schema
        self.assertFalse(Device.objects.filter(id=device_a_id).exists())
        self.assertTrue(Device.objects.filter(id=device_b_id).exists())
        self.assertTrue(Device.objects.filter(id=device_c_id).exists())

        device_b = Device.objects.get(id=device_b_id)
        self.assertEqual(device_b.name, 'Device B Updated')
        self.assertEqual(device_b.interfaces.count(), 2)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert deleted all created objects and restored deleted device
        self.assertTrue(Device.objects.filter(id=device_a_id).exists())
        self.assertFalse(Device.objects.filter(id=device_b_id).exists())
        self.assertFalse(Device.objects.filter(id=device_c_id).exists())
        self.assertFalse(Interface.objects.filter(id=interface_b1_id).exists())
        self.assertFalse(Interface.objects.filter(id=interface_b2_id).exists())

        device_a_restored = Device.objects.get(id=device_a_id)
        self.assertEqual(device_a_restored.name, device_a_name)

    def test_merge_multiple_independent_objects(self):
        """
        Test creating, updating, and deleting multiple independent objects.
        Verifies that merge handles parallel changes to unrelated objects correctly.
        """
        # Create some objects in main
        site_a = Site.objects.create(name='Site A', slug='site-a')
        site_a_id = site_a.id
        site_c = Site.objects.create(name='Site C', slug='site-c')
        site_c_id = site_c.id

        # Create branch
        branch = self._create_and_provision_branch()

        # Create a request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: multiple independent operations
        with activate_branch(branch), event_tracking(request):
            # Create new Site B
            site_b = Site.objects.create(name='Site B', slug='site-b')
            site_b_id = site_b.id

            # Update existing Site A
            site_a = Site.objects.get(id=site_a_id)
            site_a.snapshot()
            site_a.description = 'Updated Site A'
            site_a.save()

            # Delete existing Site C
            Site.objects.get(id=site_c_id).delete()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify all operations completed correctly
        # Site B should be created
        self.assertTrue(Site.objects.filter(id=site_b_id).exists())
        site_b = Site.objects.get(id=site_b_id)
        self.assertEqual(site_b.name, 'Site B')

        # Site A should be updated
        self.assertTrue(Site.objects.filter(id=site_a_id).exists())
        site_a = Site.objects.get(id=site_a_id)
        self.assertEqual(site_a.description, 'Updated Site A')

        # Site C should be deleted
        self.assertFalse(Site.objects.filter(id=site_c_id).exists())

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify revert restores everything
        self.assertFalse(Site.objects.filter(id=site_b_id).exists())
        site_a = Site.objects.get(id=site_a_id)
        self.assertEqual(site_a.description, '')  # Back to original
        self.assertTrue(Site.objects.filter(id=site_c_id).exists())

    def test_merge_fk_nullification_before_delete(self):
        """
        Test setting FK to NULL, then deleting the referenced object.
        Verifies that merge properly orders FK cleanup before deletion.
        """
        # Create region and site in main
        region = Region.objects.create(name='Test Region', slug='test-region')
        region_id = region.id

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site', region=region)
        site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: nullify FK, then delete region
        with activate_branch(branch), event_tracking(request):
            # Update site to remove region reference
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.region = None
            site.save()

            # Delete the region
            Region.objects.get(id=region_id).delete()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify site exists with NULL region
        site = Site.objects.get(id=site_id)
        self.assertIsNone(site.region)

        # Verify region is deleted
        self.assertFalse(Region.objects.filter(id=region_id).exists())

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify region is restored and site FK is restored
        self.assertTrue(Region.objects.filter(id=region_id).exists())
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.region_id, region_id)

    def test_merge_hierarchical_mptt_structure(self):
        """
        Test updating MPTT hierarchical structures with multi-level parent/child relationships.
        Creates a deep hierarchy (4 levels) and verifies that merge correctly handles:
        - Moving subtrees (node with descendants) between parents
        - Creating new nodes at multiple levels
        - Ancestor and descendant relationships across levels
        - MPTT tree levels and structure integrity
        """
        # Create a multi-level hierarchy in main
        # Root (0)
        # ├── Parent A (1)
        # │   ├── Child A1 (2)
        # │   │   └── Grandchild A1-1 (3)
        # │   └── Child A2 (2)
        # └── Parent B (1)
        #     └── Child B1 (2)
        #         └── Grandchild B1-1 (3)

        root_region = Region.objects.create(name='Root', slug='root')

        parent_a = Region.objects.create(name='Parent A', slug='parent-a', parent=root_region)
        parent_a_id = parent_a.id

        child_a1 = Region.objects.create(name='Child A1', slug='child-a1', parent=parent_a)
        child_a1_id = child_a1.id

        grandchild_a1_1 = Region.objects.create(name='Grandchild A1-1', slug='grandchild-a1-1', parent=child_a1)
        grandchild_a1_1_id = grandchild_a1_1.id

        child_a2 = Region.objects.create(name='Child A2', slug='child-a2', parent=parent_a)
        child_a2_id = child_a2.id

        parent_b = Region.objects.create(name='Parent B', slug='parent-b', parent=root_region)
        parent_b_id = parent_b.id

        child_b1 = Region.objects.create(name='Child B1', slug='child-b1', parent=parent_b)
        child_b1_id = child_b1.id

        grandchild_b1_1 = Region.objects.create(name='Grandchild B1-1', slug='grandchild-b1-1', parent=child_b1)

        # Verify initial hierarchy levels
        self.assertEqual(root_region.level, 0)
        self.assertEqual(parent_a.level, 1)
        self.assertEqual(child_a1.level, 2)
        self.assertEqual(grandchild_a1_1.level, 3)
        self.assertEqual(grandchild_b1_1.level, 3)

        # Verify initial ancestor/descendant relationships
        self.assertEqual(list(grandchild_a1_1.get_ancestors()), [root_region, parent_a, child_a1])
        self.assertEqual(list(child_a1.get_descendants()), [grandchild_a1_1])

        # Create branch
        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: restructure the hierarchy
        with activate_branch(branch), event_tracking(request):
            # Move Child A1 (with its grandchild) from Parent A to Parent B
            child_a1 = Region.objects.get(id=child_a1_id)
            child_a1.snapshot()
            child_a1.parent = Region.objects.get(id=parent_b_id)
            child_a1.save()

            # Create a deep nested structure under Child A2 (3 new levels)
            grandchild_a2_1 = Region.objects.create(
                name='Grandchild A2-1', slug='grandchild-a2-1', parent=Region.objects.get(id=child_a2_id)
            )
            grandchild_a2_1_id = grandchild_a2_1.id

            great_grandchild = Region.objects.create(
                name='Great-Grandchild A2-1-1', slug='great-grandchild-a2-1-1', parent=grandchild_a2_1
            )
            great_grandchild_id = great_grandchild.id

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Expected hierarchy after merge:
        # Root (0)
        # ├── Parent A (1)
        # │   └── Child A2 (2)
        # │       └── Grandchild A2-1 (3)
        # │           └── Great-Grandchild A2-1-1 (4)
        # └── Parent B (1)
        #     ├── Child A1 (2) ← moved with its descendant
        #     │   └── Grandchild A1-1 (3)
        #     └── Child B1 (2)
        #         └── Grandchild B1-1 (3)

        # Verify Child A1 moved to Parent B (and brought its grandchild)
        child_a1 = Region.objects.get(id=child_a1_id)
        self.assertEqual(child_a1.parent_id, parent_b_id)
        self.assertEqual(child_a1.level, 2)

        # Verify Grandchild A1-1 moved with its parent and has correct ancestor chain
        grandchild_a1_1 = Region.objects.get(id=grandchild_a1_1_id)
        self.assertEqual(grandchild_a1_1.parent_id, child_a1_id)
        self.assertEqual(grandchild_a1_1.level, 3)
        self.assertEqual(
            list(grandchild_a1_1.get_ancestors()),
            [Region.objects.get(name='Root'), Region.objects.get(id=parent_b_id), child_a1],
        )

        # Verify Parent B now has two children
        parent_b = Region.objects.get(id=parent_b_id)
        parent_b_children = list(parent_b.get_children())
        self.assertEqual(len(parent_b_children), 2)
        self.assertIn(child_a1, parent_b_children)
        self.assertIn(Region.objects.get(id=child_b1_id), parent_b_children)

        # Verify Parent A now has only Child A2
        parent_a = Region.objects.get(id=parent_a_id)
        self.assertEqual(list(parent_a.get_children()), [Region.objects.get(id=child_a2_id)])

        # Verify new deep hierarchy under Child A2
        grandchild_a2_1 = Region.objects.get(id=grandchild_a2_1_id)
        self.assertEqual(grandchild_a2_1.level, 3)
        self.assertEqual(grandchild_a2_1.parent_id, child_a2_id)

        great_grandchild = Region.objects.get(id=great_grandchild_id)
        self.assertEqual(great_grandchild.level, 4)
        self.assertEqual(great_grandchild.parent_id, grandchild_a2_1_id)
        self.assertEqual(
            list(great_grandchild.get_ancestors()),
            [
                Region.objects.get(name='Root'),
                Region.objects.get(id=parent_a_id),
                Region.objects.get(id=child_a2_id),
                grandchild_a2_1,
            ],
        )

        # Verify Child A2's descendants
        child_a2 = Region.objects.get(id=child_a2_id)
        child_a2_descendants = list(child_a2.get_descendants())
        self.assertEqual(len(child_a2_descendants), 2)
        self.assertIn(grandchild_a2_1, child_a2_descendants)
        self.assertIn(great_grandchild, child_a2_descendants)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify original hierarchy is restored
        child_a1 = Region.objects.get(id=child_a1_id)
        self.assertEqual(child_a1.parent_id, parent_a_id)
        self.assertEqual(child_a1.level, 2)

        # Verify Child A1's grandchild is back under original hierarchy
        grandchild_a1_1 = Region.objects.get(id=grandchild_a1_1_id)
        self.assertEqual(
            list(grandchild_a1_1.get_ancestors()),
            [Region.objects.get(name='Root'), Region.objects.get(id=parent_a_id), child_a1],
        )

        # Verify Parent A has both children again
        parent_a = Region.objects.get(id=parent_a_id)
        self.assertEqual(len(list(parent_a.get_children())), 2)

        # Verify new nodes are deleted
        self.assertFalse(Region.objects.filter(id=grandchild_a2_1_id).exists())
        self.assertFalse(Region.objects.filter(id=great_grandchild_id).exists())

    def test_merge_module_bays(self):
        """
        Create a device whose device type defines module bays. NetBox instantiates a
        ModuleBay (an MPTT model) per template. Because the deserialized instances carry
        a preset PK and ModuleBay.save() repopulates tree_id, merging previously drove
        MPTT into its "move existing node" path and raised NotUpdated. Merge must insert
        the module bays into main, and revert must remove them again. (#610)
        """
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Add module bays to the device type and a site to hold the device (in main).
        with event_tracking(request):
            ModuleBayTemplate.objects.create(device_type=self.device_type, name='Module Bay 1')
            ModuleBayTemplate.objects.create(device_type=self.device_type, name='Module Bay 2')
            site = Site.objects.create(name='Site 1', slug='site-1')

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: create a device from the device type (instantiates two ModuleBays)
        with activate_branch(branch), event_tracking(request):
            device = Device.objects.create(
                name='Device 1', device_type=self.device_type, role=self.device_role, site=site
            )
            device_id = device.id
            self.assertEqual(ModuleBay.objects.filter(device=device).count(), 2)

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Device and its module bays now exist in main
        self.assertTrue(Device.objects.filter(id=device_id).exists())
        module_bays = ModuleBay.objects.filter(device_id=device_id)
        self.assertEqual(module_bays.count(), 2)
        # Both module bays must land as roots; a distinct path proves nothing under ltree,
        # where a root's path is just its own PK label (#610)
        self.assertEqual([mb.level for mb in module_bays], [0, 0])

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Device and its module bays are removed again
        self.assertFalse(Device.objects.filter(id=device_id).exists())
        self.assertEqual(ModuleBay.objects.filter(device_id=device_id).count(), 0)

    def test_merge_revert_restores_deleted_mptt_object(self):
        """
        Deleting an MPTT component (ModuleBay) in a branch and then reverting the merge
        must restore it, including its M2M relationships (e.g. tags). The restore path
        deserializes the object with its original PK, so it hits the same MPTT
        insert-vs-update hazard as a create and bypasses DeserializedObject's M2M
        handling. (#610)
        """
        tag1 = Tag.objects.create(name='Tag 1', slug='tag-1')
        tag2 = Tag.objects.create(name='Tag 2', slug='tag-2')

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In main: a device with two module bays; tag one of them.
        with event_tracking(request):
            ModuleBayTemplate.objects.create(device_type=self.device_type, name='Module Bay 1')
            ModuleBayTemplate.objects.create(device_type=self.device_type, name='Module Bay 2')
            site = Site.objects.create(name='Site 1', slug='site-1')
            device = Device.objects.create(
                name='Device 1', device_type=self.device_type, role=self.device_role, site=site
            )
            device_id = device.id
            deleted_bay = ModuleBay.objects.filter(device_id=device_id).order_by('pk').first()
            deleted_bay.tags.add(tag1, tag2)
        deleted_bay_id = deleted_bay.id
        deleted_bay_name = deleted_bay.name

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: delete the tagged module bay
        with activate_branch(branch), event_tracking(request):
            ModuleBay.objects.get(id=deleted_bay_id).delete()

        # Merge branch: the module bay is deleted in main
        branch.merge(user=self.user, commit=True)
        self.assertFalse(ModuleBay.objects.filter(id=deleted_bay_id).exists())

        # Revert branch: the module bay and its tags are restored in main
        branch.revert(user=self.user, commit=True)
        restored = ModuleBay.objects.filter(id=deleted_bay_id)
        self.assertEqual(restored.count(), 1)
        self.assertEqual(restored.first().name, deleted_bay_name)
        self.assertEqual(set(restored.first().tags.all()), {tag1, tag2})

    def test_merge_revert_restores_deleted_non_mptt_object(self):
        """Deleting a non-MPTT object in a branch and reverting the merge
        must restore it, including M2M relationships (tags)."""
        tag1 = Tag.objects.create(name='Tag 1', slug='tag-1')
        tag2 = Tag.objects.create(name='Tag 2', slug='tag-2')

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            site.tags.add(tag1, tag2)
        site_id = site.id

        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            Site.objects.get(id=site_id).delete()

        branch.merge(user=self.user, commit=True)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        branch.revert(user=self.user, commit=True)
        restored = Site.objects.filter(id=site_id)
        self.assertEqual(restored.count(), 1)
        self.assertEqual(set(restored.first().tags.all()), {tag1, tag2})

    def test_revert_restore_calls_model_save_not_raw_save_base(self):
        """Restore must call the object's own save(), not bypass it via
        DeserializedObject.save(). Site has no save()-override side effect to
        observe, so this spies on Site.save() directly; the production-shaped
        regression is covered in netbox_custom_objects' own test suite."""
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
        site_id = site.id

        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            Site.objects.get(id=site_id).delete()

        branch.merge(user=self.user, commit=True)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        original_save = Site.save
        with unittest.mock.patch.object(Site, 'save', autospec=True, side_effect=original_save) as mock_save:
            branch.revert(user=self.user, commit=True)

        self.assertTrue(
            mock_save.called,
            "Restoring a deleted object must call the model's own save(), not bypass it",
        )
        self.assertTrue(Site.objects.filter(id=site_id).exists())

    def test_revert_restore_recovers_original_created_timestamp(self):
        """undo()'s restore path calls a real save(), which re-triggers
        auto_now_add and would stamp `created` with revert time instead of the
        object's actual original creation time. The deserialized instance
        never has `created` set in the first place -- diff_exclude_fields()
        strips it from prechange_data_clean -- so the fix sources it from the
        un-cleaned prechange_data instead, which still has it."""
        import time

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
        site_id = site.id
        original_created = site.created

        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            Site.objects.get(id=site_id).delete()

        branch.merge(user=self.user, commit=True)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        time.sleep(1.5)
        branch.revert(user=self.user, commit=True)

        site = Site.objects.get(id=site_id)
        self.assertLess(abs((site.created - original_created).total_seconds()), 0.01)

    def test_revert_restore_keeps_last_updated(self):
        """Restoring a deleted object whose change data has no last_updated (the default) must not null it. (#690)"""
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            Site.objects.get(pk=site.pk).delete()
        change = self._assert_object_changes(branch, Site, site.pk, 1, ['delete']).get()
        self.assertNotIn('last_updated', change.prechange_data)

        branch.merge(user=self.user, commit=True)
        branch.revert(user=self.user, commit=True)

        restored = Site.objects.get(pk=site.pk)
        self.assertEqual(restored.created, parse_datetime(change.prechange_data['created']))
        self.assertIsNotNone(restored.last_updated)

    def test_revert_restore_uses_recorded_last_updated(self):
        """Restoring a deleted object keeps a last_updated recorded in its change data, MPTT models included. (#690)"""
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            region = Region.objects.create(name='Region 1', slug='region-1')
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(request):
            Site.objects.get(pk=site.pk).delete()
            Region.objects.get(pk=region.pk).delete()

        branch.merge(user=self.user, commit=True)

        # Record last_updated, as CHANGELOG_SKIP_EMPTY_CHANGES=False does
        last_updated = timezone.now() - timedelta(days=30)
        changes = {}
        for obj in (site, region):
            # revert() replays the branch's own changes
            change = branch.get_changes().get(
                changed_object_type=ContentType.objects.get_for_model(obj), changed_object_id=obj.pk, action='delete'
            )
            change.prechange_data['last_updated'] = last_updated.isoformat()
            type(change).objects.using(branch.connection_name).filter(pk=change.pk).update(
                prechange_data=change.prechange_data
            )
            changes[obj] = change

        branch.revert(user=self.user, commit=True)

        for obj, change in changes.items():
            restored = type(obj).objects.get(pk=obj.pk)
            self.assertEqual(restored.created, parse_datetime(change.prechange_data['created']))
            self.assertEqual(restored.last_updated, last_updated)

    def test_merge_create_populates_pre_save_fields(self):
        """
        A merged CREATE keeps the values its change data recorded, dates a missing created with the change's time and
        last_updated with the time of the merge, and recomputes any other pre_save() field left empty. (#690)
        """
        branch = self._create_and_provision_branch()
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with activate_branch(branch), event_tracking(request):
            site = Site.objects.create(name='Site 1', slug='site-1')
            region = Region.objects.create(name='Region 1', slug='region-1')
            device = Device.objects.create(
                name='Device 1', site=site, device_type=self.device_type, role=self.device_role
            )
            complete = Interface.objects.create(device=device, name='eth1', type='1000base-t')
            partial = Interface.objects.create(device=device, name='eth2', type='1000base-t')

        changes = {
            obj: self._assert_object_changes(branch, type(obj), obj.pk, 1, ['create']).get()
            for obj in (region, complete, partial)
        }
        for change in changes.values():
            self.assertNotIn('last_updated', change.postchange_data)

        # A CREATE whose data also lacks created and _name, as reported from production
        data = {k: v for k, v in changes[partial].postchange_data.items() if k not in ('created', '_name')}
        type(changes[partial]).objects.using(branch.connection_name).filter(pk=changes[partial].pk).update(
            postchange_data=data
        )

        # A last_updated recorded in the branch must not date the row in main either
        data = {**changes[complete].postchange_data, 'last_updated': (timezone.now() - timedelta(days=30)).isoformat()}
        type(changes[complete]).objects.using(branch.connection_name).filter(pk=changes[complete].pk).update(
            postchange_data=data
        )

        merge_started = timezone.now()
        branch.merge(user=self.user, commit=True)

        # Both the raw save path (Interface) and the MPTT path (Region) keep the recorded created
        for obj in (complete, region):
            merged = type(obj).objects.get(pk=obj.pk)
            self.assertEqual(merged.created, parse_datetime(changes[obj].postchange_data['created']))
            self.assertGreaterEqual(merged.last_updated, merge_started)
        self.assertEqual(Interface.objects.get(pk=complete.pk)._name, complete._name)

        merged = Interface.objects.get(pk=partial.pk)
        self.assertEqual(merged.created, changes[partial].time)
        self.assertGreaterEqual(merged.last_updated, merge_started)
        self.assertEqual(merged._name, partial._name)

    def test_merge_create_then_update_dates_created_from_create(self):
        """A created missing from the change data is dated by the CREATE, not by a later update of the object."""
        branch = self._create_and_provision_branch()
        with activate_branch(branch), event_tracking(self._make_request()):
            site = Site.objects.create(name='Site 1', slug='site-1')
        self._edit_description(branch, Site, site.pk, 'Updated')

        create, update = self._assert_object_changes(branch, Site, site.pk, 2, ['create', 'update']).order_by('time')
        changes = type(create).objects.using(branch.connection_name)
        for change in (create, update):
            data = {k: v for k, v in change.postchange_data.items() if k != 'created'}
            changes.filter(pk=change.pk).update(postchange_data=data)
        changes.filter(pk=update.pk).update(time=create.time + timedelta(hours=1))

        branch.merge(user=self.user, commit=True)

        merged = Site.objects.get(pk=site.pk)
        self.assertEqual(merged.description, 'Updated')
        self.assertEqual(merged.created, create.time)

    def test_revert_restore_ignores_malformed_timestamp(self):
        """A malformed timestamp in the change data doesn't fail the restore of a deleted object."""
        with event_tracking(self._make_request()):
            site = Site.objects.create(name='Site 1', slug='site-1')
        branch = self._create_and_provision_branch()
        with activate_branch(branch), event_tracking(self._make_request()):
            Site.objects.get(pk=site.pk).delete()

        branch.merge(user=self.user, commit=True)

        # revert() replays the branch's own changes
        change = branch.get_changes().get(changed_object_id=site.pk, action='delete')
        data = {**change.prechange_data, 'created': 'not-a-date', 'last_updated': 'not-a-date'}
        type(change).objects.using(branch.connection_name).filter(pk=change.pk).update(prechange_data=data)

        branch.revert(user=self.user, commit=True)

        restored = Site.objects.get(pk=site.pk)
        self.assertIsNotNone(restored.created)
        self.assertIsNotNone(restored.last_updated)

    def test_merge_many_to_many_tags(self):
        """
        Test adding and removing many-to-many relationships (tags on site).
        Verifies that merge handles M2M changes correctly.
        """
        # Create tags in main
        tag1 = Tag.objects.create(name='Tag 1', slug='tag-1')
        tag2 = Tag.objects.create(name='Tag 2', slug='tag-2')
        tag3 = Tag.objects.create(name='Tag 3', slug='tag-3')

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')
            site.tags.add(tag1, tag2)
        site_id = site.id

        # Verify initial tags
        self.assertEqual(set(site.tags.all()), {tag1, tag2})

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: modify tags
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.tags.remove(tag2)
            site.tags.add(tag3)
            site.save()

        # Merge branch
        branch.merge(user=self.user, commit=True)

        # Verify tags changed in main
        site = Site.objects.get(id=site_id)
        self.assertEqual(set(site.tags.all()), {tag1, tag3})

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify tags restored to original
        site = Site.objects.get(id=site_id)
        self.assertEqual(set(site.tags.all()), {tag1, tag2})

    def test_merge_m2m_replace_no_false_conflict(self):
        """
        Test that replacing M2M values (removing one, adding another) in a branch does not
        produce a false conflict in ChangeDiff. The bug caused 'current' M2M data to be
        serialized from the branch schema rather than main, yielding an incorrect conflict.
        Refs: #298
        """
        tag1 = Tag.objects.create(name='Tag A', slug='tag-a')
        tag2 = Tag.objects.create(name='Tag B', slug='tag-b')
        tag3 = Tag.objects.create(name='Tag C', slug='tag-c')

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with event_tracking(request):
            site = Site.objects.create(name='Test Site', slug='test-site')
            site.tags.add(tag1, tag2)
        site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()

        # In branch: replace tag2 with tag3
        with activate_branch(branch), event_tracking(request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.tags.remove(tag2)
            site.tags.add(tag3)
            site.save()

        # Verify no false conflict is recorded — 'current' must reflect main, not branch
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIsNone(diff.conflicts, f'False conflict detected for M2M replacement: {diff.conflicts}')

        # Merge should succeed
        branch.merge(user=self.user, commit=True)

        site = Site.objects.get(id=site_id)
        self.assertEqual(set(site.tags.all()), {tag1, tag3})

    def test_merge_virtual_chassis_dissociation(self):
        """
        Test dissociating all members from a virtual chassis in a branch.

        The required ordering is: remove non-master members first, then clear the master
        designation on the VC, then remove the former master device. Applying these changes
        out of order triggers a ValidationError because Device.clean() prevents removing a
        device from a VC while it is still designated as its master.

        VirtualChassis is the primary DCIM model with this ordering constraint. Other
        member-style relationships (Interface LAG, DeviceBay) use SET_NULL without an
        equivalent hard validation, so no additional models require this test pattern.
        Refs: #293, #349
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='Test VC')
        device1 = Device.objects.create(
            name='VC Master',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=1,
        )
        device2 = Device.objects.create(
            name='VC Member',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=2,
        )
        vc.master = device1
        vc.save()
        vc_id = vc.id
        device1_id = device1.id
        device2_id = device2.id

        # Create branch
        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: dissociate all devices in safe order
        with activate_branch(branch), event_tracking(request):
            # Step 1: remove the non-master member
            device2_branch = Device.objects.get(id=device2_id)
            device2_branch.snapshot()
            device2_branch.virtual_chassis = None
            device2_branch.vc_position = None
            device2_branch.save()

            # Step 2: clear master designation so device1 can be safely removed
            vc_branch = VirtualChassis.objects.get(id=vc_id)
            vc_branch.snapshot()
            vc_branch.master = None
            vc_branch.save()

            # Step 3: remove the former master (now safe — VC has no master)
            device1_branch = Device.objects.get(id=device1_id)
            device1_branch.snapshot()
            device1_branch.virtual_chassis = None
            device1_branch.vc_position = None
            device1_branch.save()

        # Merge should succeed without ValidationError
        branch.merge(user=self.user, commit=True)

        vc.refresh_from_db()
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertIsNone(vc.master)
        self.assertIsNone(device1.virtual_chassis)
        self.assertIsNone(device2.virtual_chassis)

        # Revert branch
        branch.revert(user=self.user, commit=True)

        # Verify original VC assignments are restored
        vc.refresh_from_db()
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.virtual_chassis_id, vc_id)
        self.assertEqual(device2.virtual_chassis_id, vc_id)
        self.assertEqual(vc.master_id, device1_id)

    def test_merge_virtual_chassis_position_swap(self):
        """
        Members swapping positions the way the virtual chassis edit view does it: the positions are freed by an
        unlogged queryset update, so the changelog holds only two UPDATEs, each colliding with the other member.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='Test VC')
        device1 = Device.objects.create(
            name='Member 1',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=1,
        )
        device2 = Device.objects.create(
            name='Member 2',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=2,
        )

        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with activate_branch(branch), event_tracking(request):
            members = list(Device.objects.filter(pk__in=(device1.pk, device2.pk)).order_by('pk'))
            for member, position in zip(members, (2, 1), strict=True):
                member.snapshot()
                member.vc_position = position
            Device.objects.filter(pk__in=[m.pk for m in members]).update(vc_position=None)
            for member in members:
                member.save()

        def assert_logged_positions(device, pre, post):
            # Main logs the original positions, not the NULL the replay freed them with
            change = ObjectChange.objects.filter(changed_object_id=device.pk, request_id=request.id).latest('pk')
            self.assertEqual(change.prechange_data['vc_position'], pre)
            self.assertEqual(change.postchange_data['vc_position'], post)

        branch.merge(user=self.user, commit=True)

        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.vc_position, 2)
        self.assertEqual(device2.vc_position, 1)
        assert_logged_positions(device1, 1, 2)
        assert_logged_positions(device2, 2, 1)

        branch.revert(user=self.user, commit=True)

        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual(device1.vc_position, 1)
        self.assertEqual(device2.vc_position, 2)
        assert_logged_positions(device1, 2, 1)
        assert_logged_positions(device2, 1, 2)

    def test_merge_rack_position_swap(self):
        """
        Devices swapping rack units through a spare one across requests. Each step is valid on its own, but squash
        collapses them into a direct swap, so the released position (a Decimal) must still be logged.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        rack = Rack.objects.create(site=site, name='Test Rack', u_height=42)
        device1, device2 = (
            Device.objects.create(
                name=f'Device {position}',
                site=site,
                rack=rack,
                position=position,
                face=DeviceFaceChoices.FACE_FRONT,
                device_type=self.device_type,
                role=self.device_role,
            )
            for position in (1, 2)
        )

        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            for device, position in ((device1, 10), (device2, 1), (device1, 2)):
                request = RequestFactory().get(reverse('home'))
                request.id = uuid.uuid4()
                request.user = self.user
                with event_tracking(request):
                    device = Device.objects.get(pk=device.pk)
                    device.snapshot()
                    device.position = position
                    device.full_clean()
                    device.save()

        def assert_positions(position1, position2):
            device1.refresh_from_db()
            device2.refresh_from_db()
            self.assertEqual((device1.position, device2.position), (position1, position2))
            # Main never logs the NULL the replay freed a position with
            for device in (device1, device2):
                change = ObjectChange.objects.filter(
                    changed_object_type=ContentType.objects.get_for_model(Device), changed_object_id=device.pk
                ).latest('pk')
                self.assertIsNotNone(change.prechange_data['position'])
                self.assertIsNotNone(change.postchange_data['position'])

        branch.merge(user=self.user, commit=True)
        assert_positions(2, 1)

        branch.revert(user=self.user, commit=True)
        assert_positions(1, 2)

    # -------------------------------------------------------------------------
    # Cable replay scenarios. Refs: #150, #469, #687
    # -------------------------------------------------------------------------

    def test_merge_cable_create(self):
        """Merge a branch which connects two existing interfaces with a new cable. Refs: #150"""
        ports = self._create_interfaces()
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            cable = self._connect([ports.a1], [ports.b1])
        self.assertEqual(CablePath.objects.count(), 0)

        branch.merge(user=self.user, commit=True)

        self._assert_connected(cable, ports.a1, ports.b1)
        self.assertEqual(CablePath.objects.count(), 2)

    def test_revert_cable_create(self):
        """Revert a merged branch which connected two existing interfaces with a new cable."""
        ports = self._create_interfaces()
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            cable = self._connect([ports.a1], [ports.b1])
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self.assertFalse(Cable.objects.filter(id=cable.id).exists())
        self._assert_terminations(cable)
        self._assert_endpoint(ports.a1)
        self._assert_endpoint(ports.b1)
        self.assertEqual(CablePath.objects.count(), 0)

    def test_merge_cable_create_with_edited_endpoint(self):
        """
        Merge a branch which creates an interface, cables it, then edits it again.

        Cabling back-fills the new interface's _path with a branch-local CablePath ID, which the
        later edit captures in its change record; the merge must not replay that ID into main.
        Refs: #684
        """
        ports = self._create_interfaces()
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            with event_tracking(self._make_request()):
                a3 = Interface.objects.create(
                    device=Device.objects.get(id=ports.a1.device_id), name='eth2', type='1000base-t'
                )
            cable = self._connect([a3], [ports.b1])
            with event_tracking(self._make_request()):
                a3 = Interface.objects.get(id=a3.id)
                a3.snapshot()
                a3.description = 'Edited after cabling'
                a3.save()
        self.assertFalse(Interface.objects.filter(id=a3.id).exists())

        branch.merge(user=self.user, commit=True)

        self.assertEqual(Interface.objects.get(id=a3.id).description, 'Edited after cabling')
        self._assert_connected(cable, a3, ports.b1)
        self.assertEqual(CablePath.objects.count(), 2)

    def test_merge_cable_delete(self):
        """Merge a branch which deletes an existing cable."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._delete_cable(cable)

        branch.merge(user=self.user, commit=True)

        self.assertFalse(Cable.objects.filter(id=cable.id).exists())
        self._assert_terminations(cable)
        self._assert_endpoint(ports.a1)
        self._assert_endpoint(ports.b1)
        self.assertEqual(CablePath.objects.count(), 0)

    def test_revert_cable_delete(self):
        """
        Revert a merged branch which deleted an existing cable.

        Restoring the Cable re-saves it with no terminations assigned in memory, so its save()
        traces nothing; the paths are recreated by update_dependent_objects() once the
        CableTerminations have been restored as well. Refs: #469
        """
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._delete_cable(cable)
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self._assert_connected(cable, ports.a1, ports.b1)
        self.assertEqual(CablePath.objects.count(), 2)

    def _merge_cable_move(self, move_a, move_b):
        """Merge a branch which moves the A and/or B end of an existing cable to another interface."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(
                cable, a_terminations=[ports.a2] if move_a else None, b_terminations=[ports.b2] if move_b else None
            )

        branch.merge(user=self.user, commit=True)

        new_a, new_b = (ports.a2 if move_a else ports.a1), (ports.b2 if move_b else ports.b1)
        self._assert_connected(cable, new_a, new_b)
        for old in {ports.a1, ports.b1} - {new_a, new_b}:
            self._assert_endpoint(old)
        self.assertEqual(CablePath.objects.count(), 2)

    def _revert_cable_move(self, move_a, move_b):
        """Revert a merged branch which moved the A and/or B end of an existing cable."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(
                cable, a_terminations=[ports.a2] if move_a else None, b_terminations=[ports.b2] if move_b else None
            )
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self._assert_connected(cable, ports.a1, ports.b1)
        self._assert_endpoint(ports.a2)
        self._assert_endpoint(ports.b2)
        self.assertEqual(CablePath.objects.count(), 2)

    def test_merge_cable_move_a_end(self):
        self._merge_cable_move(move_a=True, move_b=False)

    def test_revert_cable_move_a_end(self):
        self._revert_cable_move(move_a=True, move_b=False)

    def test_merge_cable_move_b_end(self):
        """Refs: #469"""
        self._merge_cable_move(move_a=False, move_b=True)

    def test_revert_cable_move_b_end(self):
        """Refs: #469"""
        self._revert_cable_move(move_a=False, move_b=True)

    def test_merge_cable_move_both_ends(self):
        self._merge_cable_move(move_a=True, move_b=True)

    def test_revert_cable_move_both_ends(self):
        self._revert_cable_move(move_a=True, move_b=True)

    def _merge_cable_clear(self, end):
        """Merge a branch which detaches one end of an existing cable, leaving it half-terminated."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        cleared, kept, kept_end = (ports.a1, ports.b1, 'B') if end == 'A' else (ports.b1, ports.a1, 'A')

        def assert_half_terminated():
            self._assert_terminations(cable, **{kept_end.lower(): [(kept, None, None)]})
            self._assert_endpoint(kept, cable=cable, end=kept_end, peers=[])
            self._assert_endpoint(cleared)
            self.assertEqual(CablePath.objects.count(), 1)

        with activate_branch(branch):
            self._edit_cable(cable, **{f'{end.lower()}_terminations': []})
            # NetBox traced this itself, so the merge below must reproduce it exactly
            assert_half_terminated()

        branch.merge(user=self.user, commit=True)

        assert_half_terminated()

    def _revert_cable_clear(self, end):
        """Revert a merged branch which detached one end of an existing cable."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(cable, **{f'{end.lower()}_terminations': []})
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self._assert_connected(cable, ports.a1, ports.b1)
        self.assertEqual(CablePath.objects.count(), 2)

    def test_merge_cable_clear_a_end(self):
        self._merge_cable_clear('A')

    def test_revert_cable_clear_a_end(self):
        self._revert_cable_clear('A')

    def test_merge_cable_clear_b_end(self):
        self._merge_cable_clear('B')

    def test_revert_cable_clear_b_end(self):
        self._revert_cable_clear('B')

    def test_merge_cable_set_profile(self):
        """
        Merge a branch which assigns a profile to an existing unprofiled cable.

        Changing the profile recreates both CableTerminations, so each interface's cable fields are
        cleared and then restored with a connector and positions within the branch. Refs: #688
        """
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(cable, profile=CableProfileChoices.SINGLE_1C1P)

        branch.merge(user=self.user, commit=True)

        self.assertEqual(Cable.objects.get(id=cable.id).profile, CableProfileChoices.SINGLE_1C1P)
        self._assert_connected(cable, ports.a1, ports.b1, connector=1, positions=[1])
        self.assertEqual(CablePath.objects.count(), 2)

    def test_revert_cable_set_profile(self):
        """Revert a merged branch which assigned a profile to an existing unprofiled cable. Refs: #688"""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(cable, profile=CableProfileChoices.SINGLE_1C1P)
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self.assertEqual(Cable.objects.get(id=cable.id).profile, '')
        self._assert_connected(cable, ports.a1, ports.b1)
        self.assertEqual(CablePath.objects.count(), 2)

    def test_merge_cable_reorder_terminations(self):
        """
        Merge a branch which swaps the A-end terminations of a 2C1P trunk cable.

        A termination's connector follows its position in the end's list, so the swap rewires the
        cable without changing the set of interfaces it connects.
        """
        ports = self._create_interfaces()
        cable = self._connect([ports.a1, ports.a2], [ports.b1, ports.b2], profile=CableProfileChoices.TRUNK_2C1P)
        self._assert_trunk(cable, [ports.a1, ports.a2], [ports.b1, ports.b2])
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(cable, a_terminations=[ports.a2, ports.a1])

        branch.merge(user=self.user, commit=True)

        self._assert_trunk(cable, [ports.a2, ports.a1], [ports.b1, ports.b2])
        self.assertEqual(CablePath.objects.count(), 4)

    def test_revert_cable_reorder_terminations(self):
        """Revert a merged branch which swapped the A-end terminations of a 2C1P trunk cable."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1, ports.a2], [ports.b1, ports.b2], profile=CableProfileChoices.TRUNK_2C1P)
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit_cable(cable, a_terminations=[ports.a2, ports.a1])
        branch.merge(user=self.user, commit=True)

        branch.revert(user=self.user, commit=True)

        self._assert_trunk(cable, [ports.a1, ports.a2], [ports.b1, ports.b2])
        self.assertEqual(CablePath.objects.count(), 4)

    def _create_ports(self, device):
        """Helper to create a front/rear port pair on a device, with no mapping between them."""
        rear_port = RearPort.objects.create(device=device, name='rear', type='8p8c', positions=4)
        front_port = FrontPort.objects.create(device=device, name='front', type='8p8c', positions=4)
        return front_port, rear_port

    def test_merge_front_rear_port_mapping(self):
        """
        Test that a front/rear port mapping created in a branch survives the merge.

        The association lives in the dcim.PortMapping junction model, which only became
        change-logged in NetBox 4.6.6. Before that it emitted no ObjectChange and merge —
        which replays ObjectChange records only — silently dropped the mapping.
        Refs: #611
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(
            name='Device A',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
        )
        device_id = device.id

        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: create both ports and the mapping between them
        with activate_branch(branch), event_tracking(request):
            front_port, rear_port = self._create_ports(Device.objects.get(id=device_id))
            mapping = PortMapping.objects.create(
                front_port=front_port,
                rear_port=rear_port,
                front_port_position=1,
                rear_port_position=2,
            )
            front_port_id = front_port.id
            rear_port_id = rear_port.id
            mapping_id = mapping.id

        # The mapping must be change-logged for the merge to be able to replay it
        self._assert_object_changes(branch, PortMapping, mapping_id, 1, ['create'])

        # Main is still unmapped prior to the merge
        self.assertEqual(PortMapping.objects.filter(front_port_id=front_port_id).count(), 0)

        branch.merge(user=self.user, commit=True)

        # Ports and the mapping between them must all land in main
        self.assertTrue(FrontPort.objects.filter(id=front_port_id).exists())
        self.assertTrue(RearPort.objects.filter(id=rear_port_id).exists())
        mappings = PortMapping.objects.filter(front_port_id=front_port_id)
        self.assertEqual(mappings.count(), 1, 'Front/rear port mapping was dropped on merge (#611)')
        merged_mapping = mappings.first()
        self.assertEqual(merged_mapping.rear_port_id, rear_port_id)
        self.assertEqual(merged_mapping.front_port_position, 1)
        self.assertEqual(merged_mapping.rear_port_position, 2)

    def test_merge_port_mapping_on_existing_ports(self):
        """
        Test merging a mapping added in a branch between ports which already exist in main.
        Only the PortMapping row is new, so the merge has nothing else to carry it along with.
        Refs: #611
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(
            name='Device A',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
        )
        front_port, rear_port = self._create_ports(device)
        front_port_id = front_port.id
        rear_port_id = rear_port.id

        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: map the existing front port to the existing rear port
        with activate_branch(branch), event_tracking(request):
            mapping = PortMapping.objects.create(
                front_port=FrontPort.objects.get(id=front_port_id),
                rear_port=RearPort.objects.get(id=rear_port_id),
                front_port_position=3,
                rear_port_position=4,
            )
            mapping_id = mapping.id

        # The mapping must be change-logged for the merge to be able to replay it
        self._assert_object_changes(branch, PortMapping, mapping_id, 1, ['create'])

        # Main is still unmapped prior to the merge
        self.assertEqual(PortMapping.objects.filter(front_port_id=front_port_id).count(), 0)

        branch.merge(user=self.user, commit=True)

        mappings = PortMapping.objects.filter(front_port_id=front_port_id)
        self.assertEqual(mappings.count(), 1, 'Port mapping added in branch was dropped on merge (#611)')
        self.assertEqual(mappings.first().rear_port_position, 4)

    def test_merge_port_mapping_deletion(self):
        """
        Test that deleting a front/rear port mapping in a branch removes it from main on merge.
        Refs: #611
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(
            name='Device A',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
        )
        front_port, rear_port = self._create_ports(device)
        mapping = PortMapping.objects.create(
            front_port=front_port,
            rear_port=rear_port,
            front_port_position=1,
            rear_port_position=1,
        )
        front_port_id = front_port.id
        mapping_id = mapping.id

        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # In branch: remove the mapping
        with activate_branch(branch), event_tracking(request):
            PortMapping.objects.get(front_port_id=front_port_id).delete()

        # The deletion must be change-logged for the merge to be able to replay it
        self._assert_object_changes(branch, PortMapping, mapping_id, 1, ['delete'])

        # Main still has the mapping prior to the merge
        self.assertEqual(PortMapping.objects.filter(front_port_id=front_port_id).count(), 1)

        branch.merge(user=self.user, commit=True)

        self.assertEqual(
            PortMapping.objects.filter(front_port_id=front_port_id).count(),
            0,
            'Port mapping deleted in branch was not removed from main on merge (#611)',
        )

    def test_merge_delete_after_main_delete(self):
        """
        Test that a branch delete succeeds when the object was already deleted in main.
        Refs: #422
        """
        site = Site.objects.create(name='Site 1', slug='site-1', description='Original')
        site_id = site.id

        branch = self._create_and_provision_branch()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Delete site in main before the branch merge
        site.delete()
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # In branch: delete the site (which is now already gone from main)
        with activate_branch(branch), event_tracking(request):
            site_in_branch = Site.objects.get(id=site_id)
            site_in_branch.delete()

        self._assert_object_changes(branch, Site, site_id, 1, ['delete'])

        # Merge should succeed — the DELETE is skipped gracefully when already deleted
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)

        # Revert should succeed — undo of DELETE restores the site from prechange_data
        branch.revert(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        self.assertTrue(Site.objects.filter(id=site_id).exists())
        site = Site.objects.get(id=site_id)
        self.assertEqual(site.description, 'Original')

    # -------------------------------------------------------------------------
    # Dry-run (commit=False)
    #
    # merge() and revert() both wrap their work in a transaction and raise
    # AbortTransaction when commit=False. The except block then restores the
    # branch's pre-call status and re-raises. These tests pin down that
    # contract at the model level for both merge strategies (the mixin is
    # inherited by SquashMergeTestCase too).
    # -------------------------------------------------------------------------

    def test_merge_commit_false_rolls_back_and_preserves_status(self):
        branch = self._create_and_provision_branch()
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # Make a change in the branch so merge has work to do
        with activate_branch(branch), event_tracking(request):
            Site.objects.create(name='Branch-only Site', slug='branch-only-dryrun')

        with self.assertRaises(AbortTransaction):
            branch.merge(user=self.user, commit=False)

        # Branch returned to READY (not MERGED)
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        # The site did not land in main
        self.assertFalse(
            Site.objects.filter(slug='branch-only-dryrun').exists(),
            msg='commit=False must not persist branch changes into main',
        )

    def test_revert_commit_false_rolls_back_and_preserves_merged_status(self):
        branch = self._create_and_provision_branch()
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with activate_branch(branch), event_tracking(request):
            site = Site.objects.create(name='To Revert', slug='to-revert-dryrun')
        branch.merge(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertTrue(Site.objects.filter(pk=site.pk).exists())

        with self.assertRaises(AbortTransaction):
            branch.revert(user=self.user, commit=False)

        # Branch stays MERGED; the site is still in main (revert was rolled back)
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertTrue(
            Site.objects.filter(pk=site.pk).exists(),
            msg='commit=False must not undo the previously merged change',
        )

    def _rack_collision_branch(self):
        """
        Build the #632 scenario: a branch device and a main device independently claiming rack
        unit 12. Returns (branch, branch_device).
        """
        site = Site.objects.create(name='Collision Site', slug='collision-site')
        rack = Rack.objects.create(site=site, name='Collision Rack', u_height=42)

        branch = self._create_and_provision_branch()
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        with activate_branch(branch), event_tracking(request):
            branch_device = Device.objects.create(
                name='Branch Device',
                site=site,
                rack=rack,
                device_type=self.device_type,
                role=self.device_role,
                position=12,
                face=DeviceFaceChoices.FACE_FRONT,
            )

        # Main independently takes the same slot
        Device.objects.create(
            name='Main Device',
            site=site,
            rack=rack,
            device_type=self.device_type,
            role=self.device_role,
            position=12,
            face=DeviceFaceChoices.FACE_FRONT,
        )

        return branch, branch_device

    def test_merge_rack_position_collision_reports_the_underlying_error(self):
        """
        A merge blocked by main's occupancy of the rack unit must report what actually blocked
        it, rather than swallowing the message and telling the user to fix a value that is
        already valid within the branch. (#632)
        """
        branch, branch_device = self._rack_collision_branch()

        # No conflict is detectable up front: different objects, so nothing diverges
        self.assertFalse(
            ChangeDiff.objects.filter(branch=branch).exclude(conflicts=None).exists(),
            msg='the collision is between two distinct objects, so no ChangeDiff conflict exists',
        )

        with self.assertRaises(ValidationError) as ctx:
            branch.merge(user=self.user, commit=True)

        # Compare against the error's own text rather than pinning NetBox's exact wording
        expected_detail = ctx.exception.message_dict['position'][0]

        entry = build_error_report(ctx.exception)
        self.assertEqual(entry['type'], 'validation_error')
        self.assertEqual(entry['model'], 'device')
        self.assertEqual(entry['field'], 'position')
        self.assertEqual(entry['object_id'], branch_device.pk)
        self.assertEqual(entry['detail'], expected_detail)
        self.assertIn(expected_detail, get_entry_message(entry))

        recommendations = [str(r) for r in get_merge_recommendations(entry, merge_strategy=self.MERGE_STRATEGY)]
        # The remedy may lie in main, which the branch cannot see -- the report must say so
        self.assertIn('main', recommendations[0])
        self.assertIn('position', recommendations[0])
        if self.MERGE_STRATEGY == BranchMergeStrategyChoices.SQUASH:
            self.assertEqual(len(recommendations), 1)
        else:
            self.assertIn('Squash', recommendations[1])

        # The branch survives the failed merge and can be retried
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

    def test_branch_side_fix_needs_squash_under_iterative(self):
        """
        Moving the branch device out of the contested slot only works under squash: iterative
        re-applies the original CREATE at the colliding position before reaching the UPDATE
        that moved it. This is why the report's recommendation names squash. (#632)
        """
        branch, branch_device = self._rack_collision_branch()

        with self.assertRaises(ValidationError):
            branch.merge(user=self.user, commit=True)

        # Apply the remedy: move the branch device to a free slot
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user
        with activate_branch(branch), event_tracking(request):
            device = Device.objects.get(pk=branch_device.pk)
            device.position = 21
            device.save()

        if self.MERGE_STRATEGY == BranchMergeStrategyChoices.SQUASH:
            branch.merge(user=self.user, commit=True)
            self.assertEqual(Device.objects.get(pk=branch_device.pk).position, 21)
            return

        with self.assertRaises(ValidationError) as ctx:
            branch.merge(user=self.user, commit=True)

        # The branch object is out of the contested slot, yet the replayed CREATE still carries
        # the original position -- the retry fails on a value no longer present in the branch
        with activate_branch(branch):
            self.assertEqual(Device.objects.get(pk=branch_device.pk).position, 21)

        entry = build_error_report(ctx.exception)
        self.assertEqual(entry['type'], 'validation_error')
        self.assertEqual(entry['detail'], ctx.exception.message_dict['position'][0])
        self.assertIn(
            'Squash',
            str(get_merge_recommendations(entry, merge_strategy=self.MERGE_STRATEGY)[1]),
            msg='the branch-side remedy is useless under iterative unless the report names squash',
        )

    def test_merge_invalid_branch_value_reports_the_underlying_error(self):
        """
        An ordinary bad value in the branch reports the same way: the message that blocked the
        merge is quoted and the field is named. (#632)
        """
        site = Site.objects.create(name='Invalid Site', slug='invalid-site')
        rack = Rack.objects.create(site=site, name='Invalid Rack', u_height=42)

        branch = self._create_and_provision_branch()
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user

        # objects.create() skips full_clean(), so an invalid object can still reach the branch
        with activate_branch(branch), event_tracking(request):
            Device.objects.create(
                name='Faceless Device',
                site=site,
                rack=rack,
                device_type=self.device_type,
                role=self.device_role,
                position=12,
                face='',
            )

        with self.assertRaises(ValidationError) as ctx:
            branch.merge(user=self.user, commit=True)

        entry = build_error_report(ctx.exception)
        self.assertEqual(entry['type'], 'validation_error')
        self.assertEqual(entry['field'], 'face')
        self.assertEqual(entry['detail'], ctx.exception.message_dict['face'][0])
        self.assertIn('face', str(get_merge_recommendations(entry, merge_strategy=self.MERGE_STRATEGY)[0]))

    #
    # Updates NetBox makes as a side effect of saving another object (netbox-community/netbox#23617). Each must be
    # recorded with prechange data: without it, a merge overwrites concurrent edits in main and a revert fails.
    #

    def _edit(self, obj, **attrs):
        """Apply a change-logged edit to an object in the active schema."""
        with event_tracking(self._make_request()):
            obj = type(obj).objects.get(pk=obj.pk)
            obj.snapshot()
            for name, value in attrs.items():
                setattr(obj, name, value)
            obj.save()

    def test_merge_and_revert_wireless_link_create(self):
        """Merge and revert a branch which links two existing interfaces with a new wireless link."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(name='Device', site=site, device_type=self.device_type, role=self.device_role)
        interface_a, interface_b = (
            Interface.objects.create(device=device, name=name, type='ieee802.11ac') for name in ('wlan0', 'wlan1')
        )
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            link = WirelessLink.objects.create(
                interface_a=Interface.objects.get(pk=interface_a.pk),
                interface_b=Interface.objects.get(pk=interface_b.pk),
                ssid='Link 1',
            )
        self._edit(interface_a, description='Edited in main')
        self._edit(interface_b, description='Edited in main')

        branch.merge(user=self.user, commit=True)

        for interface in (interface_a, interface_b):
            interface.refresh_from_db()
            self.assertEqual(interface.wireless_link_id, link.pk)
            self.assertEqual(interface.description, 'Edited in main')

        branch.revert(user=self.user, commit=True)

        # Deleting the link nulls wireless_link regardless, so only the descriptions show the undo kept main's edits
        self.assertFalse(WirelessLink.objects.filter(pk=link.pk).exists())
        for interface in (interface_a, interface_b):
            interface.refresh_from_db()
            self.assertIsNone(interface.wireless_link_id)
            self.assertEqual(interface.description, 'Edited in main')

    def _merge_primary_mac_assignment(self):
        """Merge a branch which creates an interface designating an existing MAC address as its primary."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(name='Device', site=site, device_type=self.device_type, role=self.device_role)
        mac = MACAddress.objects.create(mac_address='00:11:22:33:44:55')
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            interface = Interface.objects.create(
                device=device, name='eth0', type='1000base-t', primary_mac_address=MACAddress.objects.get(pk=mac.pk)
            )
        self._edit(mac, description='Edited in main')

        branch.merge(user=self.user, commit=True)

        mac.refresh_from_db()
        interface.refresh_from_db()
        self.assertEqual(mac.assigned_object, interface)
        self.assertEqual(interface.primary_mac_address, mac)
        self.assertEqual(mac.description, 'Edited in main')

        return branch, mac, interface

    def test_merge_primary_mac_assignment(self):
        self._merge_primary_mac_assignment()

    def test_revert_primary_mac_assignment(self):
        """
        Undo unassigns the MAC address while the interface which designates it as primary still exists, which
        MACAddress.clean() rejects. Refs: #739
        """
        branch, mac, interface = self._merge_primary_mac_assignment()

        branch.revert(user=self.user, commit=True)

        mac.refresh_from_db()
        self.assertFalse(Interface.objects.filter(pk=interface.pk).exists())
        self.assertIsNone(mac.assigned_object_id)
        self.assertEqual(mac.description, 'Edited in main')

    #
    # Deleting an object which other objects reference makes NetBox release those references first, recording each
    # release ahead of the deletion so a revert restores the object before re-pointing the references at it.
    #

    def test_merge_and_revert_delete_primary_and_oob_ip(self):
        """Merge and revert a branch which deletes a device's primary and out-of-band IP addresses."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(name='Device', site=site, device_type=self.device_type, role=self.device_role)
        interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
        primary_ip = IPAddress.objects.create(address='10.0.0.1/24', assigned_object=interface)
        oob_ip = IPAddress.objects.create(address='10.0.1.1/24', assigned_object=interface)
        self._edit(device, primary_ip4=primary_ip, oob_ip=oob_ip)
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            IPAddress.objects.get(pk=primary_ip.pk).delete()
            IPAddress.objects.get(pk=oob_ip.pk).delete()

        branch.merge(user=self.user, commit=True)

        device.refresh_from_db()
        self.assertFalse(IPAddress.objects.filter(pk__in=(primary_ip.pk, oob_ip.pk)).exists())
        self.assertIsNone(device.primary_ip4_id)
        self.assertIsNone(device.oob_ip_id)

        branch.revert(user=self.user, commit=True)

        device.refresh_from_db()
        for ip in (primary_ip, oob_ip):
            ip.refresh_from_db()
            self.assertEqual(ip.assigned_object, interface)
        self.assertEqual(device.primary_ip4_id, primary_ip.pk)
        self.assertEqual(device.oob_ip_id, oob_ip.pk)

    def test_merge_and_revert_delete_primary_mac(self):
        """Merge and revert a branch which deletes an interface's primary MAC address."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(name='Device', site=site, device_type=self.device_type, role=self.device_role)
        interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
        mac = MACAddress.objects.create(mac_address='00:11:22:33:44:55', assigned_object=interface)
        self._edit(interface, primary_mac_address=mac)
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            MACAddress.objects.get(pk=mac.pk).delete()

        branch.merge(user=self.user, commit=True)

        interface.refresh_from_db()
        self.assertFalse(MACAddress.objects.filter(pk=mac.pk).exists())
        self.assertIsNone(interface.primary_mac_address_id)

        branch.revert(user=self.user, commit=True)

        mac.refresh_from_db()
        interface.refresh_from_db()
        self.assertEqual(mac.assigned_object, interface)
        self.assertEqual(interface.primary_mac_address_id, mac.pk)

    def test_merge_and_revert_delete_circuit_termination(self):
        """Merge and revert a branch which deletes the A-side termination of a circuit."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        provider = Provider.objects.create(name='Provider', slug='provider')
        circuit_type = CircuitType.objects.create(name='Circuit Type', slug='circuit-type')
        circuit = Circuit.objects.create(cid='CID-1', provider=provider, type=circuit_type)
        term_a, term_z = (
            CircuitTermination.objects.create(circuit=circuit, termination=site, term_side=side) for side in 'AZ'
        )
        circuit.refresh_from_db()
        self.assertEqual(circuit.termination_a_id, term_a.pk)
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            CircuitTermination.objects.get(pk=term_a.pk).delete()

        # The circuit's release of its A termination must be logged before the termination's delete
        release = self._assert_object_changes(branch, Circuit, circuit.pk, 1, ['update']).get()
        delete = self._assert_object_changes(branch, CircuitTermination, term_a.pk, 1, ['delete']).get()
        self.assertLess(release.time, delete.time)

        branch.merge(user=self.user, commit=True)

        circuit.refresh_from_db()
        self.assertFalse(CircuitTermination.objects.filter(pk=term_a.pk).exists())
        self.assertIsNone(circuit.termination_a_id)
        self.assertEqual(circuit.termination_z_id, term_z.pk)

        branch.revert(user=self.user, commit=True)

        circuit.refresh_from_db()
        term_a.refresh_from_db()
        self.assertEqual(term_a.circuit_id, circuit.pk)
        self.assertEqual(term_a.term_side, 'A')
        self.assertEqual(circuit.termination_a_id, term_a.pk)
        self.assertEqual(circuit.termination_z_id, term_z.pk)

    def test_merge_and_revert_delete_virtual_chassis(self):
        """Merge and revert a branch which deletes a virtual chassis that has a master and another member."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='Test VC')
        master, member = (
            Device.objects.create(
                name=f'VC Device {position}',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
                virtual_chassis=vc,
                vc_position=position,
            )
            for position in (1, 2)
        )
        self._edit(vc, master=master)
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            VirtualChassis.objects.get(pk=vc.pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(VirtualChassis.objects.filter(pk=vc.pk).exists())
        for device in (master, member):
            device.refresh_from_db()
            self.assertIsNone(device.virtual_chassis_id)
            self.assertIsNone(device.vc_position)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, master.pk)
        for device, position in ((master, 1), (member, 2)):
            device.refresh_from_db()
            self.assertEqual(device.virtual_chassis_id, vc.pk)
            self.assertEqual(device.vc_position, position)

    def test_merge_and_revert_release_master_then_owner_then_delete_virtual_chassis(self):
        """
        Merge and revert a branch which clears a virtual chassis's master, removes that device from it, clears the
        chassis's owner and then deletes it, so the last reference released comes after the device leaves.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        owner = Owner.objects.create(name='Owner', group=OwnerGroup.objects.create(name='Owner Group'))
        vc = VirtualChassis.objects.create(name='Test VC', owner=owner)
        master, member = (
            Device.objects.create(
                name=f'VC Device {position}',
                site=site,
                device_type=self.device_type,
                role=self.device_role,
                virtual_chassis=vc,
                vc_position=position,
            )
            for position in (1, 2)
        )
        self._edit(vc, master=master)
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit(vc, master=None)
            self._edit(master, virtual_chassis=None, vc_position=None)
            self._edit(vc, owner=None)
            with event_tracking(self._make_request()):
                VirtualChassis.objects.get(pk=vc.pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(VirtualChassis.objects.filter(pk=vc.pk).exists())
        for device in (master, member):
            device.refresh_from_db()
            self.assertIsNone(device.virtual_chassis_id)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, master.pk)
        self.assertEqual(vc.owner_id, owner.pk)
        for device, position in ((master, 1), (member, 2)):
            device.refresh_from_db()
            self.assertEqual(device.virtual_chassis_id, vc.pk)
            self.assertEqual(device.vc_position, position)

    def test_merge_and_revert_release_master_then_delete_master_and_virtual_chassis(self):
        """
        Merge and revert a branch which clears a virtual chassis's master, removes that device from it and then
        deletes both, so each deleted object releases a reference to the other.
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='Test VC')
        master = Device.objects.create(
            name='VC Device',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            virtual_chassis=vc,
            vc_position=1,
        )
        self._edit(vc, master=master)
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit(vc, master=None)
            self._edit(master, virtual_chassis=None, vc_position=None)
            with event_tracking(self._make_request()):
                Device.objects.get(pk=master.pk).delete()
            with event_tracking(self._make_request()):
                VirtualChassis.objects.get(pk=vc.pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(VirtualChassis.objects.filter(pk=vc.pk).exists())
        self.assertFalse(Device.objects.filter(pk=master.pk).exists())

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        master.refresh_from_db()
        self.assertEqual(vc.master_id, master.pk)
        self.assertEqual(master.virtual_chassis_id, vc.pk)
        self.assertEqual(master.vc_position, 1)

    def test_merge_and_revert_unrack_then_delete_device(self):
        """Merge and revert a branch which unracks a device, clearing its position and face, and then deletes it."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        rack = Rack.objects.create(name='Test Rack', site=site)
        device = Device.objects.create(
            name='Test Device',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
            rack=rack,
            position=10,
            face=DeviceFaceChoices.FACE_FRONT,
        )
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit(device, position=None, face='')
            self._edit(device, rack=None)
            with event_tracking(self._make_request()):
                Device.objects.get(pk=device.pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(Device.objects.filter(pk=device.pk).exists())

        branch.revert(user=self.user, commit=True)

        device.refresh_from_db()
        self.assertEqual(device.rack_id, rack.pk)
        self.assertEqual(device.position, 10)
        self.assertEqual(device.face, DeviceFaceChoices.FACE_FRONT)

    def test_merge_and_revert_delete_cable_then_device(self):
        """Merge and revert a branch which deletes a cable and then one of the devices it connected."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        devices = [
            Device.objects.create(name=name, site=site, device_type=self.device_type, role=self.device_role)
            for name in ('Device A', 'Device B')
        ]
        interfaces = [Interface.objects.create(device=device, name='eth0', type='1000base-t') for device in devices]
        cable = Cable(a_terminations=[interfaces[0]], b_terminations=[interfaces[1]])
        cable.save()
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            with event_tracking(self._make_request()):
                Cable.objects.get(pk=cable.pk).delete()
            with event_tracking(self._make_request()):
                Device.objects.get(pk=devices[0].pk).delete()

        branch.merge(user=self.user, commit=True)

        self.assertFalse(Cable.objects.filter(pk=cable.pk).exists())
        self.assertFalse(Device.objects.filter(pk=devices[0].pk).exists())

        branch.revert(user=self.user, commit=True)

        self.assertTrue(Cable.objects.filter(pk=cable.pk).exists())
        for interface in interfaces:
            interface.refresh_from_db()
            self.assertEqual(interface.cable_id, cable.pk)

    def test_merge_and_revert_new_virtual_chassis_master(self):
        """Merge and revert a branch which adds a new device to an existing virtual chassis as its master."""
        site = Site.objects.create(name='Test Site', slug='test-site')
        vc = VirtualChassis.objects.create(name='VC')
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            with event_tracking(self._make_request()):
                device = Device.objects.create(
                    name='Device',
                    site=site,
                    device_type=self.device_type,
                    role=self.device_role,
                    virtual_chassis=VirtualChassis.objects.get(pk=vc.pk),
                    vc_position=1,
                )
            self._edit(vc, master=device)

        branch.merge(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertEqual(vc.master_id, device.pk)
        self.assertEqual(Device.objects.get(pk=device.pk).virtual_chassis_id, vc.pk)

        branch.revert(user=self.user, commit=True)

        vc.refresh_from_db()
        self.assertIsNone(vc.master_id)
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())

    def test_merge_and_revert_config_template_sync(self):
        """Merge and revert a branch which syncs a config template from its data file."""
        source = DataSource.objects.create(name='Data Source', type='local', source_url='file:///tmp/')
        content = b'original'
        data_file = DataFile.objects.create(
            source=source,
            path='template.j2',
            last_updated=timezone.now(),
            size=len(content),
            hash=hashlib.sha256(content).hexdigest(),
            data=content,
        )
        template = ConfigTemplate(name='Template', data_file=data_file)
        template.clean()
        template.save()
        content = b'updated'
        DataFile.objects.filter(pk=data_file.pk).update(
            size=len(content), hash=hashlib.sha256(content).hexdigest(), data=content
        )
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            ConfigTemplate.objects.get(pk=template.pk).sync(save=True)
        self._edit(template, description='Edited in main')

        branch.merge(user=self.user, commit=True)

        template.refresh_from_db()
        self.assertEqual(template.template_code, 'updated')
        self.assertEqual(template.description, 'Edited in main')

        branch.revert(user=self.user, commit=True)

        # template_code is not checked: undo's full_clean() re-syncs it from the unchanged data file
        template.refresh_from_db()
        self.assertEqual(template.description, 'Edited in main')

    def test_merge_and_revert_parent_device_move(self):
        """Merge and revert a branch which moves a parent device, and with it its child device, to another site."""
        site1 = Site.objects.create(name='Site 1', slug='site-1')
        site2 = Site.objects.create(name='Site 2', slug='site-2')
        parent_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Parent',
            slug='parent',
            subdevice_role=SubdeviceRoleChoices.ROLE_PARENT,
        )
        child_type = DeviceType.objects.create(
            manufacturer=self.manufacturer,
            model='Child',
            slug='child',
            u_height=0,
            subdevice_role=SubdeviceRoleChoices.ROLE_CHILD,
        )
        parent = Device.objects.create(name='Parent', site=site1, device_type=parent_type, role=self.device_role)
        child = Device.objects.create(name='Child', site=site1, device_type=child_type, role=self.device_role)
        DeviceBay.objects.create(device=parent, name='Bay 1', installed_device=child)
        branch = self._create_and_provision_branch()

        with activate_branch(branch):
            self._edit(parent, site=site2)
        self._edit(child, description='Edited in main')

        branch.merge(user=self.user, commit=True)

        child.refresh_from_db()
        self.assertEqual(child.site, site2)
        self.assertEqual(child.description, 'Edited in main')

        branch.revert(user=self.user, commit=True)

        child.refresh_from_db()
        self.assertEqual(child.site, site1)
        self.assertEqual(child.description, 'Edited in main')

    def _merge_component_of_moved_device(self, delete_old_location):
        """Merge a branch which creates a device with an interface, then moves the device to another location."""
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            site = Site.objects.create(name='Site 1', slug='site-1')
            location_a = Location.objects.create(site=site, name='Location A', slug='location-a')
            device = Device.objects.create(
                name='Device 1', site=site, location=location_a, device_type=self.device_type, role=self.device_role
            )
            interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
            location_b = Location.objects.create(site=site, name='Location B', slug='location-b')
        with activate_branch(branch):
            self._edit(device, location=location_b)
            if delete_old_location:
                with event_tracking(self._make_request()):
                    Location.objects.get(pk=location_a.pk).delete()

        branch.merge(user=self.user, commit=True)

        interface = Interface.objects.get(pk=interface.pk)
        self.assertEqual(interface._site_id, site.pk)
        self.assertEqual(interface._location_id, location_b.pk)
        self.assertEqual(Device.objects.get(pk=device.pk).location_id, location_b.pk)

        branch.revert(user=self.user, commit=True)
        self.assertFalse(Interface.objects.filter(pk=interface.pk).exists())
        self.assertFalse(Device.objects.filter(pk=device.pk).exists())
        self.assertFalse(Location.objects.filter(site=site).exists())

    def _merge_component_of_device_moved_in_main(self, sync):
        """Merge a branch which adds an interface to a device that main then moves to another location."""
        site = Site.objects.create(name='Site 1', slug='site-1')
        location_a = Location.objects.create(site=site, name='Location A', slug='location-a')
        device = Device.objects.create(
            name='Device 1', site=site, location=location_a, device_type=self.device_type, role=self.device_role
        )
        branch = self._create_and_provision_branch()

        with activate_branch(branch), event_tracking(self._make_request()):
            interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
        with event_tracking(self._make_request()):
            location_c = Location.objects.create(site=site, name='Location C', slug='location-c')
        self._edit(device, location=location_c)
        if sync:
            branch.sync(user=self.user, commit=True)

        branch.merge(user=self.user, commit=True)
        self.assertEqual(Interface.objects.get(pk=interface.pk)._location_id, location_c.pk)

        branch.revert(user=self.user, commit=True)
        self.assertFalse(Interface.objects.filter(pk=interface.pk).exists())
        self.assertEqual(Device.objects.get(pk=device.pk).location_id, location_c.pk)

    def test_merge_component_of_device_moved_in_main_synced(self):
        """Syncing first carries main's device move onto the branch's new component. Refs: #743"""
        self._merge_component_of_device_moved_in_main(sync=True)

    @unittest.expectedFailure
    def test_merge_component_of_device_moved_in_main_unsynced(self):
        """Cached fields are taken from the branch, so an unsynced main move is missed. Refs: #743"""
        self._merge_component_of_device_moved_in_main(sync=False)

    def test_merge_component_of_moved_device(self):
        """A component's trigger-maintained _location follows its device's move. Refs: #743"""
        self._merge_component_of_moved_device(delete_old_location=False)

    def test_merge_component_of_moved_device_old_location_deleted(self):
        """A component's stale _location must not reference a location deleted in the branch. Refs: #743"""
        self._merge_component_of_moved_device(delete_old_location=True)


class IterativeMergeTestCase(BaseMergeTests, FastTeardownTransactionTestCase):
    """Test cases for Branch merge using iterative merge strategy."""

    MERGE_STRATEGY = BranchMergeStrategyChoices.ITERATIVE

    @unittest.expectedFailure
    def test_merge_component_of_device_moved_in_main_synced(self):
        """Iterative replays the component's logged create, whose cached fields predate the sync. Refs: #743"""
        super().test_merge_component_of_device_moved_in_main_synced()


class DiffForMergeTests(SimpleTestCase):
    """
    Unit tests for the deletion-aware diff/merge helpers underpinning JSON-field merges
    (#588, #592). These exercise the pure functions directly, documenting the contract
    without the cost of a full branch round-trip.
    """

    def test_diff_nested_deletion_uses_sentinel(self):
        # A key removed from inside a nested dict is reported with the DELETED sentinel.
        source = {'custom_field_data': {'cf1': {'f1': '1', 'f2': '2', 'f3': None}}}
        dest = {'custom_field_data': {'cf1': {'f1': '1', 'f3': None}}}
        self.assertEqual(diff_for_merge(source, dest), {'custom_field_data': {'cf1': {'f2': DELETED}}})

    def test_diff_nested_deletion_of_none_valued_key(self):
        # A deleted key is detected by membership even when its value was None, so it
        # isn't mistaken for "unchanged" by the value-equality check.
        source = {'cfd': {'f1': '1', 'f3': None}}
        dest = {'cfd': {'f1': '1'}}
        self.assertEqual(diff_for_merge(source, dest), {'cfd': {'f3': DELETED}})

    def test_diff_reports_additions_and_edits(self):
        # Added/changed nested keys carry their new value; untouched keys are omitted.
        source = {'cfd': {'a': 1, 'b': 2}}
        dest = {'cfd': {'a': 9, 'b': 2, 'c': 3}}
        self.assertEqual(diff_for_merge(source, dest), {'cfd': {'a': 9, 'c': 3}})

    def test_diff_top_level_removal_is_none_not_sentinel(self):
        # Top-level removals flow through setattr, so they stay None rather than a sentinel.
        delta = diff_for_merge({'a': 1, 'b': 2}, {'a': 1})
        self.assertEqual(delta, {'b': None})
        self.assertNotIn(DELETED, delta.values())

    def test_diff_equal_dicts_yield_empty(self):
        self.assertEqual(diff_for_merge({'cfd': {'a': 1}}, {'cfd': {'a': 1}}), {})

    def test_deep_merge_applies_deletion(self):
        target = {'cf1': 'main', 'cf2': 'x'}
        _deep_merge_dict(target, {'cf2': DELETED})
        self.assertEqual(target, {'cf1': 'main'})

    def test_deep_merge_preserves_untouched_siblings(self):
        target = {'cf1': 'main-value', 'cf2': 'old'}
        _deep_merge_dict(target, {'cf2': 'branch-value'})
        self.assertEqual(target, {'cf1': 'main-value', 'cf2': 'branch-value'})

    def test_deep_merge_deletion_of_absent_key_is_noop(self):
        target = {'cf1': 'main'}
        _deep_merge_dict(target, {'cf2': DELETED})
        self.assertEqual(target, {'cf1': 'main'})

    def test_deep_merge_strips_sentinel_when_target_slot_not_dict(self):
        # When the incoming value is a sentinel-bearing dict but the target slot is not a
        # dict (None here — common for local_context_data), the merge can't recurse. The
        # DELETED marker must be stripped rather than written verbatim, since a _DeletedKey
        # is not JSON-serializable and would crash on save().
        target = {'jsoncf': None}
        _deep_merge_dict(target, {'jsoncf': {'f1': '1', 'f2': DELETED}})
        self.assertEqual(target, {'jsoncf': {'f1': '1'}})

    def test_deep_merge_strips_sentinel_when_target_key_missing(self):
        # Same as above, but the target slot is entirely absent.
        target = {}
        _deep_merge_dict(target, {'jsoncf': {'f1': '1', 'f2': DELETED}})
        self.assertEqual(target, {'jsoncf': {'f1': '1'}})

    def test_strip_deleted_removes_sentinels_recursively(self):
        value = {'a': 1, 'b': DELETED, 'c': {'d': DELETED, 'e': 2}}
        self.assertEqual(_strip_deleted(value), {'a': 1, 'c': {'e': 2}})

    def test_strip_deleted_passes_through_non_dict(self):
        self.assertEqual(_strip_deleted('scalar'), 'scalar')

    def test_apply_then_revert_round_trips_nested_dict(self):
        # apply (pre -> post) deletes a key; revert (post -> pre) restores it exactly.
        pre = {'cfd': {'cf1': {'f1': '1', 'f2': '2', 'f3': None}}}
        post = {'cfd': {'cf1': {'f1': '1', 'f3': None}}}

        merged = {'cf1': {'f1': '1', 'f2': '2', 'f3': None}}
        _deep_merge_dict(merged, diff_for_merge(pre, post)['cfd'])
        self.assertEqual(merged, {'cf1': {'f1': '1', 'f3': None}})

        _deep_merge_dict(merged, diff_for_merge(post, pre)['cfd'])
        self.assertEqual(merged, {'cf1': {'f1': '1', 'f2': '2', 'f3': None}})
