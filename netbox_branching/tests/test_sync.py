"""
Tests for Branch sync functionality.

Sync takes changes from the main schema and applies them to the branch schema,
keeping the branch up-to-date with changes made in main since the branch was
provisioned (or last synced). This is the opposite of merge, which takes branch
changes and applies them to main.

Unlike merge, there are no different strategies for sync — changes are always
applied iteratively in chronological order.
"""

import logging
import uuid
from unittest import mock

from django.apps.registry import Apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import connections, models
from django.db.models.signals import pre_delete
from django.test import RequestFactory
from django.urls import reverse
from django.utils.dateparse import parse_datetime

from core.models import ObjectChange as CoreObjectChange
from dcim.choices import CableProfileChoices
from dcim.models import (
    Cable,
    CablePath,
    Device,
    DeviceRole,
    DeviceType,
    FrontPort,
    Interface,
    InterfaceTemplate,
    Manufacturer,
    Platform,
    PortMapping,
    RearPort,
    Region,
    Site,
    VirtualChassis,
)
from extras.models import Tag
from netbox.context_managers import event_tracking
from netbox_branching.choices import BranchMergeStrategyChoices, BranchStatusChoices
from netbox_branching.models import Branch, ChangeDiff
from netbox_branching.tests.utils import CableTestMixin, FastTeardownTransactionTestCase, provision_branch
from netbox_branching.utilities import activate_branch
from utilities.exceptions import AbortTransaction

User = get_user_model()


class SyncTestCase(CableTestMixin, FastTeardownTransactionTestCase):
    """
    Test cases for Branch sync functionality.

    Sync applies changes from the main schema to the branch schema. Only
    ObjectChange records created in main AFTER the branch was provisioned
    (or after the last sync) are applied.
    """

    serialized_rollback = True

    def setUp(self):
        """Set up common test data."""
        self.user = User.objects.create_user(username='testuser')

        # Create a shared request context for event tracking
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user
        self.request = request

        # Create base objects in main needed for device-related tests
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

    def _create_and_provision_branch(self, name='Test Branch', merge_strategy=BranchMergeStrategyChoices.SQUASH):
        """Helper to create and provision a branch."""
        return provision_branch(user=self.user, name=name, merge_strategy=merge_strategy)

    # -------------------------------------------------------------------------
    # No-op scenario
    # -------------------------------------------------------------------------

    def test_sync_no_changes(self):
        """
        Test sync when there are no new changes in main to apply.
        Sync: exits early without modifying the branch; last_sync is not updated.
        """
        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # No changes made in main after provisioning
        self.assertEqual(branch.get_unsynced_changes().count(), 0)

        # Sync (should be a no-op)
        branch.sync(user=self.user, commit=True)

        # Branch still READY and last_sync unchanged (sync returned early)
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        self.assertEqual(branch.last_sync, initial_last_sync)

    # -------------------------------------------------------------------------
    # CRUD scenarios
    # -------------------------------------------------------------------------

    def test_sync_crud_in_main(self):
        """
        Test that sync applies create, update, and delete changes from main
        to the branch in chronological order.
        """
        # Create some sites in main before branch provisioning
        with event_tracking(self.request):
            site_to_update = Site.objects.create(name='Update Me', slug='update-me', description='Original')
            site_to_delete = Site.objects.create(name='Delete Me', slug='delete-me')
        update_id = site_to_update.id
        delete_id = site_to_delete.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Make multiple changes in main AFTER branch provisioning
        with event_tracking(self.request):
            # Create a new site
            new_site = Site.objects.create(name='Brand New', slug='brand-new')
            new_id = new_site.id

            # Update an existing site
            site_to_update = Site.objects.get(id=update_id)
            site_to_update.snapshot()
            site_to_update.description = 'Updated in main'
            site_to_update.save()

            # Delete the other existing site
            Site.objects.get(id=delete_id).delete()

        # Sync branch
        branch.sync(user=self.user, commit=True)

        # Verify all three changes applied to branch
        with activate_branch(branch):
            # New site now exists in branch
            self.assertTrue(Site.objects.filter(id=new_id).exists())
            self.assertEqual(Site.objects.get(id=new_id).name, 'Brand New')

            # Updated site reflects main's change
            self.assertEqual(Site.objects.get(id=update_id).description, 'Updated in main')

            # Deleted site is gone from branch
            self.assertFalse(Site.objects.filter(id=delete_id).exists())

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_create_populates_last_updated(self):
        """A CREATE synced from main, whose change data has no last_updated by default, is dated in the branch."""
        branch = self._create_and_provision_branch()

        with event_tracking(self._make_request()):
            site = Site.objects.create(name='Brand New', slug='brand-new')
        change = branch.get_unsynced_changes().get(changed_object_id=site.pk, action='create')
        self.assertNotIn('last_updated', change.postchange_data)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            synced = Site.objects.get(pk=site.pk)
        self.assertEqual(synced.created, parse_datetime(change.postchange_data['created']))
        self.assertEqual(synced.last_updated, change.time)

    def test_sync_counter_cache_in_create(self):
        """A CREATE whose recorded data already counts its children doesn't double the counter when synced."""
        branch = self._create_and_provision_branch()
        tag = Tag.objects.create(name='Counter Tag', slug='counter-tag')

        # Tagging in the same request rewrites the CREATE's postchange_data with the current counter value.
        with event_tracking(self._make_request()):
            device_type = DeviceType.objects.create(manufacturer=self.manufacturer, model='DT2', slug='dt2')
            InterfaceTemplate.objects.create(device_type=device_type, name='eth0', type='1000base-t')
            device_type = DeviceType.objects.get(pk=device_type.pk)
            device_type.tags.add(tag)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertEqual(DeviceType.objects.get(pk=device_type.pk).interface_template_count, 1)

    # -------------------------------------------------------------------------
    # Conflict / concurrent modification scenarios
    # -------------------------------------------------------------------------

    def test_sync_delete_in_main_while_updated_in_branch(self):
        """
        Test sync when an object was updated in branch, but then deleted in main.
        Sync: applies the deletion from main, removing the object from branch even
        though branch had modified it. Main's deletion takes precedence.
        """
        # Create site in main before branch provisioning
        with event_tracking(self.request):
            site = Site.objects.create(name='Contested Site', slug='contested-site', description='Original')
            site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # In branch: update the site
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'Updated in branch'
            branch_site.save()

        # Verify branch has the updated site
        with activate_branch(branch):
            self.assertEqual(Site.objects.get(id=site_id).description, 'Updated in branch')

        # In main: delete the site
        with event_tracking(self.request):
            Site.objects.get(id=site_id).delete()

        # Verify the ChangeDiff has conflicts populated (branch updated, main deleted)
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIsNotNone(diff.conflicts)
        self.assertIn('description', diff.conflicts)

        # Sync branch: applies the deletion from main
        branch.sync(user=self.user, commit=True)

        # Site is deleted from branch (main's delete wins on sync)
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def _run_sync_conflict_merge_scenario(self, merge_strategy):
        """
        Reproduce issue #28 against a specific merge strategy: branch and main both
        modify site.status, the branch is synced (accepting main's value), and the
        branch is then merged. Merging must preserve main's synced value.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name=f'Conflict Site {merge_strategy}',
                slug=f'conflict-site-{merge_strategy}',
                status='active',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(
            name=f'Conflict Branch {merge_strategy}',
            merge_strategy=merge_strategy,
        )

        # Main: active → staging
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        # Branch: active → planned
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.status = 'planned'
            branch_site.save()

        # ChangeDiff records a conflict on status
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIn('status', diff.conflicts or [])

        # Sync: main's value (staging) overwrites the branch's value (planned)
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertEqual(Site.objects.get(id=site_id).status, 'staging')

        # The acknowledged conflict should no longer appear on the ChangeDiff
        diff.refresh_from_db()
        self.assertIsNone(diff.conflicts)

        # Merge: main must keep the synced value, not revert to the branch's pre-sync value
        branch.merge(user=self.user, commit=True)
        self.assertEqual(Site.objects.get(id=site_id).status, 'staging')

    def test_sync_conflict_resolution_preserved_on_merge_squash(self):
        """Regression test for issue #28 against the squash merge strategy."""
        self._run_sync_conflict_merge_scenario(BranchMergeStrategyChoices.SQUASH)

    def test_sync_conflict_resolution_preserved_on_merge_iterative(self):
        """Regression test for issue #28 against the iterative merge strategy."""
        self._run_sync_conflict_merge_scenario(BranchMergeStrategyChoices.ITERATIVE)

    def _run_sync_partial_field_overlap_scenario(self, merge_strategy):
        """
        Branch and main edit the same object but different fields (no field-level conflict).
        Sync must not let main's edit silently overwrite the branch's unrelated edit, and
        merge must carry both changes through to main.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name=f'Partial Site {merge_strategy}',
                slug=f'partial-site-{merge_strategy}',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(
            name=f'Partial Branch {merge_strategy}',
            merge_strategy=merge_strategy,
        )

        # Main: status active → staging (description unchanged)
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        # Branch: description original → branch-desc (status unchanged)
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'branch-desc'
            branch_site.save()

        # No field-level conflict: branch and main touched different fields
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIsNone(diff.conflicts)

        branch.sync(user=self.user, commit=True)

        # After sync, branch carries main's status and its own description
        with activate_branch(branch):
            synced = Site.objects.get(id=site_id)
            self.assertEqual(synced.status, 'staging')
            self.assertEqual(synced.description, 'branch-desc')

        branch.merge(user=self.user, commit=True)

        # After merge, main keeps its synced status and gains the branch's description
        merged = Site.objects.get(id=site_id)
        self.assertEqual(merged.status, 'staging')
        self.assertEqual(merged.description, 'branch-desc')

    def test_sync_partial_field_overlap_squash(self):
        """Branch and main edit different fields on the same object (squash)."""
        self._run_sync_partial_field_overlap_scenario(BranchMergeStrategyChoices.SQUASH)

    def test_sync_partial_field_overlap_iterative(self):
        """Branch and main edit different fields on the same object (iterative)."""
        self._run_sync_partial_field_overlap_scenario(BranchMergeStrategyChoices.ITERATIVE)

    def _run_sync_branch_deleted_main_updated_scenario(self, merge_strategy):
        """
        Branch deletes an object that main subsequently updates. Sync must apply main's
        update against a branch that no longer has the row (exercising the DoesNotExist
        path in _apply_sync_update) without raising or writing a synthetic ObjectChange.
        Merge must carry the branch's DELETE through to main.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name=f'Deleted Site {merge_strategy}',
                slug=f'deleted-site-{merge_strategy}',
                status='active',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(
            name=f'Deleted Branch {merge_strategy}',
            merge_strategy=merge_strategy,
        )

        # Branch: delete the site
        with activate_branch(branch), event_tracking(self.request):
            Site.objects.get(id=site_id).delete()

        # Main: update the site (after the branch's delete)
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        # Capture the branch's ObjectChange count for this site before sync so we can
        # assert that the early-return path did not write a synthetic ObjectChange.
        content_type = ContentType.objects.get_for_model(Site)
        pre_sync_change_count = (
            CoreObjectChange.objects.using(branch.connection_name)
            .filter(
                changed_object_type=content_type,
                changed_object_id=site_id,
            )
            .count()
        )

        # Sync should not raise; main's update lands on a branch row that no longer exists
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

        # No synthetic ObjectChange should have been written for this object during sync
        post_sync_change_count = (
            CoreObjectChange.objects.using(branch.connection_name)
            .filter(
                changed_object_type=content_type,
                changed_object_id=site_id,
            )
            .count()
        )
        self.assertEqual(post_sync_change_count, pre_sync_change_count)

        # Merge: branch's DELETE wins on main
        branch.merge(user=self.user, commit=True)
        self.assertFalse(Site.objects.filter(id=site_id).exists())

    def test_sync_branch_deleted_main_updated_squash(self):
        """Branch deletes an object that main later updates (squash)."""
        self._run_sync_branch_deleted_main_updated_scenario(BranchMergeStrategyChoices.SQUASH)

    def test_sync_branch_deleted_main_updated_iterative(self):
        """Branch deletes an object that main later updates (iterative)."""
        self._run_sync_branch_deleted_main_updated_scenario(BranchMergeStrategyChoices.ITERATIVE)

    def _run_sync_multi_field_conflict_scenario(self, merge_strategy):
        """
        Branch and main both edit the conflicting field (status), and the branch
        additionally edits a non-conflicting field (description). Sync accepts main's
        status; merge must preserve both main's synced status and the branch's
        description change.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name=f'MultiField Site {merge_strategy}',
                slug=f'multifield-site-{merge_strategy}',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(
            name=f'MultiField Branch {merge_strategy}',
            merge_strategy=merge_strategy,
        )

        # Main: status active → staging
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        # Branch: status active → planned AND description original → branch-desc
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.status = 'planned'
            branch_site.description = 'branch-desc'
            branch_site.save()

        # Conflict is limited to status; description is only changed in the branch
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIn('status', diff.conflicts or [])
        self.assertNotIn('description', diff.conflicts or [])

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            synced = Site.objects.get(id=site_id)
            self.assertEqual(synced.status, 'staging')
            self.assertEqual(synced.description, 'branch-desc')

        # The acknowledged conflict on status should be cleared
        diff.refresh_from_db()
        self.assertIsNone(diff.conflicts)

        branch.merge(user=self.user, commit=True)

        # Main retains its synced status (not 'planned') and gains the branch's description
        merged = Site.objects.get(id=site_id)
        self.assertEqual(merged.status, 'staging')
        self.assertEqual(merged.description, 'branch-desc')

    def test_sync_multi_field_conflict_squash(self):
        """End-to-end multi-field sync + merge (squash)."""
        self._run_sync_multi_field_conflict_scenario(BranchMergeStrategyChoices.SQUASH)

    def test_sync_multi_field_conflict_iterative(self):
        """End-to-end multi-field sync + merge (iterative)."""
        self._run_sync_multi_field_conflict_scenario(BranchMergeStrategyChoices.ITERATIVE)

    def _run_sync_baseline_advance_scenario(self, merge_strategy):
        """
        Regression test for issue #640: a branch which syncs main's change and *then*
        edits the same field must not be reported as conflicting. Sync advances the
        conflict baseline to main's state, so main's absorbed change no longer reads
        as divergence.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name=f'Baseline Site {merge_strategy}',
                slug=f'baseline-site-{merge_strategy}',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(
            name=f'Baseline Branch {merge_strategy}',
            merge_strategy=merge_strategy,
        )

        # Branch: description original → branch-desc (status untouched)
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'branch-desc'
            branch_site.save()

        # Main: status active → staging
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        branch.sync(user=self.user, commit=True)

        # The baseline now holds main's synced state, not the branch's pre-change state
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertEqual(diff.original['status'], 'staging')
        self.assertEqual(diff.original['description'], 'original')
        self.assertIsNone(diff.conflicts)

        # Branch edits the synced field *after* the sync: not a conflict, main has not
        # changed it since.
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.status = 'planned'
            branch_site.save()

        diff.refresh_from_db()
        self.assertIsNone(diff.conflicts)

        # Merge carries both the branch's post-sync status and its description to main
        branch.merge(user=self.user, commit=True)
        merged = Site.objects.get(id=site_id)
        self.assertEqual(merged.status, 'planned')
        self.assertEqual(merged.description, 'branch-desc')

    def test_sync_baseline_advance_squash(self):
        """Post-sync branch edit of a synced field is not a conflict (squash)."""
        self._run_sync_baseline_advance_scenario(BranchMergeStrategyChoices.SQUASH)

    def test_sync_baseline_advance_iterative(self):
        """Post-sync branch edit of a synced field is not a conflict (iterative)."""
        self._run_sync_baseline_advance_scenario(BranchMergeStrategyChoices.ITERATIVE)

    def test_sync_baseline_advance_preserves_real_conflict(self):
        """
        Advancing the baseline (#640) must not mask a genuine conflict: a change main
        makes *after* the sync, to a field the branch has also changed, is still flagged.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name='Real Conflict Site',
                slug='real-conflict-site',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(name='Real Conflict Branch')

        # Branch: description original → branch-desc
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'branch-desc'
            branch_site.save()

        # Main: status active → staging, then sync
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        branch.sync(user=self.user, commit=True)

        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIsNone(diff.conflicts)

        # Main now changes the description too — neither side saw the other's value
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.description = 'main-desc'
            main_site.save()

        diff.refresh_from_db()
        self.assertEqual(diff.conflicts, ['description'])

    def test_sync_baseline_not_advanced_for_branch_deleted_object(self):
        """
        An object the branch has deleted is never buffered during sync, so its baseline
        must stay put and its conflicts must survive the sync (#640).
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name='Deleted Baseline Site',
                slug='deleted-baseline-site',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(name='Deleted Baseline Branch')

        # Branch: delete the site
        with activate_branch(branch), event_tracking(self.request):
            Site.objects.get(id=site_id).delete()

        # Main: update the site afterward
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        original_before_sync = diff.original

        branch.sync(user=self.user, commit=True)

        diff.refresh_from_db()
        self.assertEqual(diff.original, original_before_sync)
        self.assertIn('status', diff.conflicts or [])

    def test_sync_baseline_advance_preserves_conflict_on_resynced_field(self):
        """
        The issue #640 step-8 case: after the sync has advanced the baseline for a
        field, the branch edits that same field and main then changes it again. The
        two sides diverged from the advanced baseline without seeing each other, so
        the field must still be flagged. Advancing the baseline must not amount to
        exempting synced fields from conflict detection.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name='Resynced Field Site',
                slug='resynced-field-site',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(name='Resynced Field Branch')

        # Branch: description original → branch-desc (gives the object a ChangeDiff)
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'branch-desc'
            branch_site.save()

        # Main: status active → staging, then sync (baseline status becomes 'staging')
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        branch.sync(user=self.user, commit=True)

        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertEqual(diff.original['status'], 'staging')
        self.assertIsNone(diff.conflicts)

        # Branch edits the field the sync just advanced
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.status = 'planned'
            branch_site.save()

        # Main moves the same field somewhere else again, after the sync
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'decommissioning'
            main_site.save()

        diff.refresh_from_db()
        self.assertEqual(diff.conflicts, ['status'])

    def test_sync_baseline_not_advanced_on_dry_run(self):
        """
        The baseline advance (#640) runs inside sync()'s atomic block, so a dry run
        must leave ``original`` exactly as it was — otherwise previewing a sync would
        permanently alter how conflicts are detected for the branch.
        """
        with event_tracking(self.request):
            site = Site.objects.create(
                name='Dry Run Baseline Site',
                slug='dry-run-baseline-site',
                status='active',
                description='original',
            )
            site_id = site.id

        branch = self._create_and_provision_branch(name='Dry Run Baseline Branch')

        # Branch: description original → branch-desc
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.description = 'branch-desc'
            branch_site.save()

        # Main: status active → staging
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.status = 'staging'
            main_site.save()

        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        original_before_sync = diff.original
        conflicts_before_sync = diff.conflicts
        self.assertEqual(original_before_sync['status'], 'active')

        with self.assertRaises(AbortTransaction):
            branch.sync(user=self.user, commit=False)

        diff.refresh_from_db()
        self.assertEqual(diff.original, original_before_sync)
        self.assertEqual(diff.conflicts, conflicts_before_sync)

        # A real sync afterward still advances it
        branch.sync(user=self.user, commit=True)
        diff.refresh_from_db()
        self.assertEqual(diff.original['status'], 'staging')

    def test_sync_m2m_tags_concurrent_changes(self):
        """
        Test sync with concurrent many-to-many (tag) changes in both main and branch.
        Sync applies main's ObjectChange to the branch, so the branch ends up with
        main's post-change tag state regardless of what the branch changed.

        Scenario:
          1. Create site in main with tags {tag1, tag2}
          2. Create branch (branch inherits {tag1, tag2})
          3. In branch: change tags to {tag1, tag3} (remove tag2, add tag3)
          4. In main:   change tags to {tag2, tag4} (remove tag1, add tag4)
          5. Sync: main's tag update is applied to branch
          6. Branch ends up with {tag2, tag4} (main's post-change state)
        """
        # Create tags in main
        tag1 = Tag.objects.create(name='Tag 1', slug='tag-1')
        tag2 = Tag.objects.create(name='Tag 2', slug='tag-2')
        tag3 = Tag.objects.create(name='Tag 3', slug='tag-3')
        tag4 = Tag.objects.create(name='Tag 4', slug='tag-4')

        # Create site with initial tags {tag1, tag2}
        with event_tracking(self.request):
            site = Site.objects.create(name='Tagged Site', slug='tagged-site')
            site.tags.add(tag1, tag2)
        site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Verify branch inherited the initial tags
        with activate_branch(branch):
            self.assertEqual(set(Site.objects.get(id=site_id).tags.all()), {tag1, tag2})

        # In branch: remove tag2, add tag3 → branch has {tag1, tag3}
        with activate_branch(branch), event_tracking(self.request):
            branch_site = Site.objects.get(id=site_id)
            branch_site.snapshot()
            branch_site.tags.remove(tag2)
            branch_site.tags.add(tag3)
            branch_site.save()

        with activate_branch(branch):
            self.assertEqual(set(Site.objects.get(id=site_id).tags.all()), {tag1, tag3})

        # In main: remove tag1, add tag4 → main has {tag2, tag4}
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.tags.remove(tag1)
            main_site.tags.add(tag4)
            main_site.save()

        self.assertEqual(set(Site.objects.get(id=site_id).tags.all()), {tag2, tag4})

        # Sync branch: applies main's tag change to branch schema
        branch.sync(user=self.user, commit=True)

        # Branch should now have main's post-change tags: {tag2, tag4}
        with activate_branch(branch):
            self.assertEqual(set(Site.objects.get(id=site_id).tags.all()), {tag2, tag4})

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    # -------------------------------------------------------------------------
    # FK reference / cascade scenarios
    # -------------------------------------------------------------------------

    def test_sync_delete_in_main_with_branch_fk_reference(self):
        """
        Test sync when a region is deleted in main while both:
          - The branch has modified that region
          - The branch has created a site that references that region

        Scenario:
          1. Create Region R in main
          2. Create branch
          3. In branch: update Region R, and create Site S with region=R
          4. In main: delete Region R
          5. Sync: Region R deletion applied to branch.
                   Site S's region field is SET to NULL (on_delete=SET_NULL cascade).
        """
        # Create region in main before branch provisioning
        with event_tracking(self.request):
            region = Region.objects.create(name='Region R', slug='region-r')
            region_id = region.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # In branch: update Region R and create Site S referencing it
        with activate_branch(branch), event_tracking(self.request):
            branch_region = Region.objects.get(id=region_id)
            branch_region.snapshot()
            branch_region.description = 'Updated in branch'
            branch_region.save()

            branch_site = Site.objects.create(
                name='Branch Site', slug='branch-site', region=Region.objects.get(id=region_id)
            )
            branch_site_id = branch_site.id

        # Verify the branch state before sync
        with activate_branch(branch):
            self.assertTrue(Region.objects.filter(id=region_id).exists())
            self.assertEqual(Site.objects.get(id=branch_site_id).region_id, region_id)

        # In main: delete Region R
        with event_tracking(self.request):
            Region.objects.get(id=region_id).delete()

        self.assertFalse(Region.objects.filter(id=region_id).exists())

        # Sync branch: applies Region R deletion to branch schema
        branch.sync(user=self.user, commit=True)

        # Region R is gone from branch; Site S still exists but region is NULL (SET_NULL)
        with activate_branch(branch):
            self.assertFalse(Region.objects.filter(id=region_id).exists())
            self.assertTrue(Site.objects.filter(id=branch_site_id).exists())
            synced_site = Site.objects.get(id=branch_site_id)
            self.assertIsNone(synced_site.region_id)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_create_with_fk_dependency_in_main(self):
        """
        Test sync when a device and its interface are created in main after the
        branch was provisioned. Both the device and interface should appear in
        the branch after sync.
        """
        # Create site in main before branch provisioning
        with event_tracking(self.request):
            site = Site.objects.create(name='Device Site', slug='device-site')
            site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Create device and interface in main AFTER branch provisioning
        with event_tracking(self.request):
            device = Device.objects.create(
                name='Main Device',
                site=Site.objects.get(id=site_id),
                device_type=self.device_type,
                role=self.device_role,
            )
            device_id = device.id

            interface = Interface.objects.create(device=device, name='eth0', type='1000base-t')
            interface_id = interface.id

        # Sync branch
        branch.sync(user=self.user, commit=True)

        # Both device and interface should now exist in branch
        with activate_branch(branch):
            self.assertTrue(Device.objects.filter(id=device_id).exists())
            self.assertTrue(Interface.objects.filter(id=interface_id).exists())
            synced_device = Device.objects.get(id=device_id)
            self.assertEqual(synced_device.name, 'Main Device')
            synced_interface = Interface.objects.get(id=interface_id)
            self.assertEqual(synced_interface.device_id, device_id)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    # -------------------------------------------------------------------------
    # MPTT tree scenarios
    # -------------------------------------------------------------------------

    def test_sync_mptt_create_in_main(self):
        """
        Test sync when a new MPTT node is added in main after branch provisioning.
        Sync: the new node appears in the branch with correct hierarchy.
        """
        # Create root region in main before branch provisioning
        with event_tracking(self.request):
            root = Region.objects.create(name='Root Region', slug='root-region')
            root_id = root.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Verify root exists in branch but no child yet
        with activate_branch(branch):
            self.assertTrue(Region.objects.filter(id=root_id).exists())
            self.assertEqual(Region.objects.get(id=root_id).get_children().count(), 0)

        # Add a child region in main AFTER branch provisioning
        with event_tracking(self.request):
            child = Region.objects.create(
                name='Child Region', slug='child-region', parent=Region.objects.get(id=root_id)
            )
            child_id = child.id

        # Sync branch
        branch.sync(user=self.user, commit=True)

        # Child region should now exist in branch under root
        with activate_branch(branch):
            self.assertTrue(Region.objects.filter(id=child_id).exists())
            branch_child = Region.objects.get(id=child_id)
            self.assertEqual(branch_child.parent_id, root_id)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_mptt_delete_in_main_with_branch_extension(self):
        """
        Test sync with MPTT tree where main deletes an ancestor while the branch
        has extended the tree with an additional child node.

        Scenario:
          1. Create 2-level Region tree in main: Root → Child
          2. Create branch
          3. In branch: add Grandchild (Root → Child → Grandchild)
          4. In main: delete Root (CASCADE to Child via MPTT parent FK)
          5. Sync: Root and Child deletions are applied to branch. The cascade
                   from deleting Child also removes Grandchild from the branch.
        """
        # Create 2-level region hierarchy in main before branch provisioning
        with event_tracking(self.request):
            root = Region.objects.create(name='Root Region', slug='root-region')
            child = Region.objects.create(name='Child Region', slug='child-region', parent=root)
        root_id = root.id
        child_id = child.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # In branch: add a grandchild (third level)
        with activate_branch(branch), event_tracking(self.request):
            grandchild = Region.objects.create(
                name='Grandchild Region', slug='grandchild-region', parent=Region.objects.get(id=child_id)
            )
            grandchild_id = grandchild.id

        # Verify the full 3-level hierarchy exists in branch
        with activate_branch(branch):
            self.assertTrue(Region.objects.filter(id=root_id).exists())
            self.assertTrue(Region.objects.filter(id=child_id).exists())
            self.assertTrue(Region.objects.filter(id=grandchild_id).exists())
            gc = Region.objects.get(id=grandchild_id)
            self.assertEqual(gc.parent_id, child_id)

        # In main: delete Root (CASCADE deletes Child via MPTT parent FK)
        with event_tracking(self.request):
            Region.objects.get(id=root_id).delete()

        # Root and Child are gone from main
        self.assertFalse(Region.objects.filter(id=root_id).exists())
        self.assertFalse(Region.objects.filter(id=child_id).exists())

        # Sync branch: applies Root and Child deletions from main
        branch.sync(user=self.user, commit=True)

        # After sync: Root and Child gone from branch, and Grandchild cascade-deleted
        # because its parent (Child) was deleted from the branch schema
        with activate_branch(branch):
            self.assertFalse(Region.objects.filter(id=root_id).exists())
            self.assertFalse(Region.objects.filter(id=child_id).exists())
            self.assertFalse(Region.objects.filter(id=grandchild_id).exists())

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_mptt_update_in_main(self):
        """
        Test sync with an MPTT node that is updated in main (e.g. reparented).
        Sync: the node's updated parent relationship appears in branch.
        """
        # Create a 2-level tree and a sibling root in main before branch provisioning
        with event_tracking(self.request):
            root_a = Region.objects.create(name='Root A', slug='root-a')
            root_b = Region.objects.create(name='Root B', slug='root-b')
            child = Region.objects.create(name='Child', slug='child', parent=root_a)
        root_a_id = root_a.id
        root_b_id = root_b.id
        child_id = child.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Verify child is under root_a in branch
        with activate_branch(branch):
            self.assertEqual(Region.objects.get(id=child_id).parent_id, root_a_id)

        # In main: reparent child to root_b
        with event_tracking(self.request):
            child = Region.objects.get(id=child_id)
            child.snapshot()
            child.parent = Region.objects.get(id=root_b_id)
            child.save()

        # Sync branch
        branch.sync(user=self.user, commit=True)

        # Child should now be under root_b in branch
        with activate_branch(branch):
            branch_child = Region.objects.get(id=child_id)
            self.assertEqual(branch_child.parent_id, root_b_id)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_mptt_create_new_parent_then_reparent_in_main(self):
        """
        Reproducer for #531.

        Scenario:
          1. Create Platform "Windows Server OS" in main
          2. Create branch (do not activate)
          3. In main: rename to "Windows Server"
          4. In main: create new Platform "Windows" (root)
          5. In main: set "Windows Server".parent = "Windows"
          6. Sync branch — should not raise
                 "Cannot assign self or child platform as parent."
        """
        with event_tracking(self.request):
            p = Platform.objects.create(name='Windows Server OS', slug='windows-server-os')
            p_id = p.id

        branch = self._create_and_provision_branch()

        with event_tracking(self.request):
            p = Platform.objects.get(id=p_id)
            p.snapshot()
            p.name = 'Windows Server'
            p.slug = 'windows-server'
            p.save()

            windows = Platform.objects.create(name='Windows', slug='windows')
            windows_id = windows.id

            ws = Platform.objects.get(id=p_id)
            ws.snapshot()
            ws.parent = Platform.objects.get(id=windows_id)
            ws.save()

        # Sync branch — must not raise
        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            ws_in_branch = Platform.objects.get(id=p_id)
            self.assertEqual(ws_in_branch.name, 'Windows Server')
            self.assertEqual(ws_in_branch.parent_id, windows_id)

            # ltree tree consistency: the path must have been recomputed against the
            # branch's local state (child descends from its new parent), not carried
            # over from main. Under ltree this is maintained by the branch schema's
            # replicated triggers. (#531, #617)
            windows_in_branch = Platform.objects.get(id=windows_id)
            self.assertEqual(windows_in_branch.level, 0)
            self.assertEqual(ws_in_branch.level, 1)
            self.assertTrue(str(ws_in_branch.path).startswith(f'{windows_in_branch.path}.'))
            self.assertEqual(list(ws_in_branch.get_ancestors()), [windows_in_branch])

    def test_sync_mptt_branch_and_main_extend_tree(self):
        """
        Test sync when both branch and main independently add children to the
        same parent. After sync, the branch should contain children from both
        sources.

        Scenario:
          1. Create root Region in main
          2. Create branch
          3. In branch: add Child-Branch under root
          4. In main: add Child-Main under root
          5. Sync: Child-Main is synced into branch; branch retains Child-Branch
        """
        # Create root in main before branch provisioning
        with event_tracking(self.request):
            root = Region.objects.create(name='Root', slug='root')
            root_id = root.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # In branch: add a child
        with activate_branch(branch), event_tracking(self.request):
            child_branch = Region.objects.create(
                name='Child Branch', slug='child-branch', parent=Region.objects.get(id=root_id)
            )
            child_branch_id = child_branch.id

        # In main: add a different child
        with event_tracking(self.request):
            child_main = Region.objects.create(
                name='Child Main', slug='child-main', parent=Region.objects.get(id=root_id)
            )
            child_main_id = child_main.id

        # Sync branch
        branch.sync(user=self.user, commit=True)

        # Branch should now have both children: one from branch, one from main
        with activate_branch(branch):
            self.assertTrue(Region.objects.filter(id=child_branch_id).exists())
            self.assertTrue(Region.objects.filter(id=child_main_id).exists())

            root_in_branch = Region.objects.get(id=root_id)
            children = list(root_in_branch.get_children())
            self.assertEqual(len(children), 2)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    # -------------------------------------------------------------------------
    # M2M false conflict detection
    # -------------------------------------------------------------------------

    def test_sync_m2m_no_false_conflict(self):
        """
        Test that making M2M changes in a branch does not produce a false conflict
        in ChangeDiff, and that syncing subsequent main M2M changes is applied
        correctly to the branch.

        The bug (#298) caused ChangeDiff.current to be serialized from the branch
        schema rather than main, yielding an incorrect conflict record. Sync then
        applies main's change, verifying the full flow works end-to-end.
        Refs: #298
        """
        tag1 = Tag.objects.create(name='Tag A', slug='tag-a')
        tag2 = Tag.objects.create(name='Tag B', slug='tag-b')
        tag3 = Tag.objects.create(name='Tag C', slug='tag-c')
        tag4 = Tag.objects.create(name='Tag D', slug='tag-d')

        # Create site with tag1+tag2 in main
        with event_tracking(self.request):
            site = Site.objects.create(name='Tagged Site', slug='tagged-site')
            site.tags.add(tag1, tag2)
        site_id = site.id

        # Create branch
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # In branch: replace tag2 with tag3 (site now has {tag1, tag3})
        with activate_branch(branch), event_tracking(self.request):
            site = Site.objects.get(id=site_id)
            site.snapshot()
            site.tags.remove(tag2)
            site.tags.add(tag3)
            site.save()

        # Verify no false conflict — ChangeDiff.current must reflect main ({tag1, tag2}),
        # not the branch schema ({tag1, tag3}). This is the #298 regression check.
        content_type = ContentType.objects.get_for_model(Site)
        diff = ChangeDiff.objects.get(branch=branch, object_type=content_type, object_id=site_id)
        self.assertIsNone(diff.conflicts, f'False conflict detected before sync: {diff.conflicts}')

        # In main: add tag4 (tags become {tag1, tag2, tag4})
        with event_tracking(self.request):
            main_site = Site.objects.get(id=site_id)
            main_site.snapshot()
            main_site.tags.add(tag4)
            main_site.save()

        # Sync: applies main's tag update to branch schema
        branch.sync(user=self.user, commit=True)

        # After sync: branch has main's post-change tag state
        with activate_branch(branch):
            branch_tags = set(Site.objects.get(id=site_id).tags.all())
            self.assertIn(tag4, branch_tags)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    # -------------------------------------------------------------------------
    # Virtual chassis scenarios
    # -------------------------------------------------------------------------

    def test_sync_virtual_chassis_dissociation(self):
        """
        Test sync when a virtual chassis is fully dissociated in main.

        The safe dissociation order (remove non-master member → clear master
        designation → remove former master) must be respected when applying those
        changes to the branch via sync.
        Refs: #293, #349
        """
        # Create VC with master and member in main before branch provisioning
        with event_tracking(self.request):
            site = Site.objects.create(name='VC Site', slug='vc-site')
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

        # Create branch (inherits VC state from main)
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        # Verify branch inherited the VC assignments
        with activate_branch(branch):
            self.assertEqual(Device.objects.get(id=device1_id).virtual_chassis_id, vc_id)
            self.assertEqual(Device.objects.get(id=device2_id).virtual_chassis_id, vc_id)
            self.assertEqual(VirtualChassis.objects.get(id=vc_id).master_id, device1_id)

        # In main: dissociate all devices in safe order
        with event_tracking(self.request):
            # Step 1: remove the non-master member
            device2_obj = Device.objects.get(id=device2_id)
            device2_obj.snapshot()
            device2_obj.virtual_chassis = None
            device2_obj.vc_position = None
            device2_obj.save()

            # Step 2: clear master designation so device1 can be safely removed
            vc_obj = VirtualChassis.objects.get(id=vc_id)
            vc_obj.snapshot()
            vc_obj.master = None
            vc_obj.save()

            # Step 3: remove the former master (safe — VC has no master)
            device1_obj = Device.objects.get(id=device1_id)
            device1_obj.snapshot()
            device1_obj.virtual_chassis = None
            device1_obj.vc_position = None
            device1_obj.save()

        # Verify main state after dissociation
        self.assertIsNone(Device.objects.get(id=device1_id).virtual_chassis_id)
        self.assertIsNone(Device.objects.get(id=device2_id).virtual_chassis_id)
        self.assertIsNone(VirtualChassis.objects.get(id=vc_id).master_id)

        # Sync: applies all VC dissociation changes from main to branch
        branch.sync(user=self.user, commit=True)

        # After sync: branch should reflect main's dissociated state
        with activate_branch(branch):
            self.assertIsNone(Device.objects.get(id=device1_id).virtual_chassis_id)
            self.assertIsNone(Device.objects.get(id=device2_id).virtual_chassis_id)
            self.assertIsNone(VirtualChassis.objects.get(id=vc_id).master_id)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_virtual_chassis_position_swap(self):
        """
        Members swapping positions in main the way the virtual chassis edit view does it: the positions are freed
        by an unlogged queryset update, so main's changelog holds only two UPDATEs that collide with each other.
        """
        with event_tracking(self.request):
            site = Site.objects.create(name='VC Site', slug='vc-site')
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
        with event_tracking(request):
            members = list(Device.objects.filter(pk__in=(device1.pk, device2.pk)).order_by('pk'))
            for member, position in zip(members, (2, 1), strict=True):
                member.snapshot()
                member.vc_position = position
            Device.objects.filter(pk__in=[m.pk for m in members]).update(vc_position=None)
            for member in members:
                member.save()

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertEqual(Device.objects.get(pk=device1.pk).vc_position, 2)
            self.assertEqual(Device.objects.get(pk=device2.pk).vc_position, 1)

    def test_sync_virtual_chassis_position_swap_touched_member(self):
        """
        Members the branch has edited are freed by the replayed swap; the synthetic sync changes must still log their
        original positions, so the branch merges and reverts cleanly.
        """
        with event_tracking(self.request):
            site = Site.objects.create(name='VC Site', slug='vc-site')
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

        branch = self._create_and_provision_branch(merge_strategy=BranchMergeStrategyChoices.ITERATIVE)
        with activate_branch(branch), event_tracking(self.request):
            for member in Device.objects.filter(pk__in=(device1.pk, device2.pk)):
                member.snapshot()
                member.description = 'Edited in branch'
                member.save()

        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = self.user
        with event_tracking(request):
            members = list(Device.objects.filter(pk__in=(device1.pk, device2.pk)).order_by('pk'))
            for member, position in zip(members, (2, 1), strict=True):
                member.snapshot()
                member.vc_position = position
            Device.objects.filter(pk__in=[m.pk for m in members]).update(vc_position=None)
            for member in members:
                member.save()

        branch.sync(user=self.user, commit=True)

        device_type = ContentType.objects.get_for_model(Device)
        for device, pre, post in ((device1, 1, 2), (device2, 2, 1)):
            sync_change = (
                CoreObjectChange.objects.using(branch.connection_name)
                .filter(changed_object_type=device_type, changed_object_id=device.pk)
                .latest('pk')
            )
            self.assertEqual(sync_change.prechange_data['vc_position'], pre)
            self.assertEqual(sync_change.postchange_data['vc_position'], post)

        branch.merge(user=self.user, commit=True)
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual((device1.vc_position, device2.vc_position), (2, 1))
        self.assertEqual(device2.description, 'Edited in branch')

        # Undoing the synthetic sync changes restores the positions the branch had before the sync
        branch.revert(user=self.user, commit=True)
        device1.refresh_from_db()
        device2.refresh_from_db()
        self.assertEqual((device1.vc_position, device2.vc_position), (1, 2))
        self.assertEqual(device2.description, '')

    # -------------------------------------------------------------------------
    # Cable path scenarios
    # -------------------------------------------------------------------------

    def test_sync_cable_create(self):
        """
        Sync a cable created in main into the branch.

        Sync applies changes iteratively, so the Cable CREATE → CableTermination CREATEs →
        Cable UPDATE sequence from main is replayed in the branch, allowing trace_paths to fire
        and create the CablePath records. Refs: #150
        """
        ports = self._create_interfaces()
        branch = self._create_and_provision_branch()
        initial_last_sync = branch.last_sync

        cable = self._connect([ports.a1], [ports.b1])
        with activate_branch(branch):
            self.assertEqual(CablePath.objects.count(), 0)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self._assert_connected(cable, ports.a1, ports.b1)
            self.assertEqual(CablePath.objects.count(), 2)

        branch.refresh_from_db()
        self.assertGreater(branch.last_sync, initial_last_sync)

    def test_sync_cable_delete(self):
        """Sync the deletion of a cable from main into the branch."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        self._delete_cable(cable)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertFalse(Cable.objects.filter(id=cable.id).exists())
            self._assert_terminations(cable)
            self._assert_endpoint(ports.a1)
            self._assert_endpoint(ports.b1)
            self.assertEqual(CablePath.objects.count(), 0)

    def test_sync_cable_move_both_ends(self):
        """Sync the move of both ends of a cable to other interfaces from main into the branch."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        self._edit_cable(cable, a_terminations=[ports.a2], b_terminations=[ports.b2])

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self._assert_connected(cable, ports.a2, ports.b2)
            self._assert_endpoint(ports.a1)
            self._assert_endpoint(ports.b1)
            self.assertEqual(CablePath.objects.count(), 2)

    def test_sync_cable_clear_end(self):
        """Sync the detachment of one end of a cable from main into the branch."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        self._edit_cable(cable, b_terminations=[])

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self._assert_terminations(cable, a=[(ports.a1, None, None)])
            self._assert_endpoint(ports.a1, cable=cable, end='A', peers=[])
            self._assert_endpoint(ports.b1)
            self.assertEqual(CablePath.objects.count(), 1)

    def test_sync_cable_set_profile(self):
        """Sync the assignment of a profile to an existing cable from main into the branch."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1], [ports.b1])
        branch = self._create_and_provision_branch()

        self._edit_cable(cable, profile=CableProfileChoices.SINGLE_1C1P)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertEqual(Cable.objects.get(id=cable.id).profile, CableProfileChoices.SINGLE_1C1P)
            self._assert_connected(cable, ports.a1, ports.b1, connector=1, positions=[1])
            self.assertEqual(CablePath.objects.count(), 2)

    def test_sync_cable_reorder_terminations(self):
        """Sync the swap of a 2C1P trunk cable's A-end terminations from main into the branch."""
        ports = self._create_interfaces()
        cable = self._connect([ports.a1, ports.a2], [ports.b1, ports.b2], profile=CableProfileChoices.TRUNK_2C1P)
        branch = self._create_and_provision_branch()

        self._edit_cable(cable, a_terminations=[ports.a2, ports.a1])

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self._assert_trunk(cable, [ports.a2, ports.a1], [ports.b1, ports.b2])
            self.assertEqual(CablePath.objects.count(), 4)

    # -------------------------------------------------------------------------
    # Front/rear port mapping scenario
    # -------------------------------------------------------------------------

    def test_sync_front_rear_port_mapping_from_main(self):
        """
        Test that a front/rear port mapping created in main after provisioning is pulled
        into the branch on sync.

        The association lives in the dcim.PortMapping junction model, which only became
        change-logged in NetBox 4.6.6. Before that it emitted no ObjectChange, so sync —
        which replays ObjectChange records only — never saw it. Being listed in
        INCLUDE_MODELS replicates the table at provisioning time, which does not help for
        rows created afterwards.
        Refs: #611
        """
        site = Site.objects.create(name='Test Site', slug='test-site')
        device = Device.objects.create(
            name='Device A',
            site=site,
            device_type=self.device_type,
            role=self.device_role,
        )

        branch = self._create_and_provision_branch()

        # In main, after provisioning: create a front/rear port pair and map them
        with event_tracking(self.request):
            rear_port = RearPort.objects.create(device=device, name='rear', type='8p8c', positions=4)
            front_port = FrontPort.objects.create(device=device, name='front', type='8p8c', positions=4)
            PortMapping.objects.create(
                front_port=front_port,
                rear_port=rear_port,
                front_port_position=2,
                rear_port_position=3,
            )
            front_port_id = front_port.id
            rear_port_id = rear_port.id

        # The branch has not seen any of this yet
        with activate_branch(branch):
            self.assertEqual(PortMapping.objects.filter(front_port_id=front_port_id).count(), 0)

        branch.sync(user=self.user, commit=True)

        with activate_branch(branch):
            self.assertTrue(FrontPort.objects.filter(id=front_port_id).exists())
            mappings = PortMapping.objects.filter(front_port_id=front_port_id)
            self.assertEqual(mappings.count(), 1, 'Port mapping created in main was not synced into branch (#611)')
            synced_mapping = mappings.first()
            self.assertEqual(synced_mapping.rear_port_id, rear_port_id)
            self.assertEqual(synced_mapping.rear_port_position, 3)

    # -------------------------------------------------------------------------
    # Double-delete scenario
    # -------------------------------------------------------------------------

    def test_sync_delete_already_deleted_in_branch(self):
        """
        Test sync when an object was deleted in the branch AND also deleted in main.

        The branch's own DELETE ChangeDiff causes get_unsynced_changes() to exclude
        main's DELETE for the same object, so sync is a no-op for that object. The
        branch must remain READY with the object still absent from its schema.
        Refs: #422
        """
        # Create site in main before branch provisioning
        with event_tracking(self.request):
            site = Site.objects.create(name='Doomed Site', slug='doomed-site')
        site_id = site.id

        # Create branch (inherits the site)
        branch = self._create_and_provision_branch()

        # In branch: delete the site
        with activate_branch(branch), event_tracking(self.request):
            Site.objects.get(id=site_id).delete()

        # Verify site is gone from branch schema
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Site still exists in main at this point
        self.assertTrue(Site.objects.filter(id=site_id).exists())

        # In main: also delete the site
        with event_tracking(self.request):
            Site.objects.get(id=site_id).delete()
        self.assertFalse(Site.objects.filter(id=site_id).exists())

        # Sync: no errors thrown; branch remains READY
        branch.sync(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        # Object remains gone from branch schema
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

    def test_sync_update_in_main_while_deleted_in_branch(self):
        """
        Test sync when an object was deleted in branch, but then updated in main.
        The UPDATE from main is skipped gracefully; the branch deletion stands.
        Refs: #426
        """
        # Create site in main before branch provisioning
        with event_tracking(self.request):
            site = Site.objects.create(name='Contested Site', slug='contested-site', description='Original')
            site_id = site.id

        # Create branch (inherits the site)
        branch = self._create_and_provision_branch()

        # In branch: delete the site
        with activate_branch(branch), event_tracking(self.request):
            Site.objects.get(id=site_id).delete()

        # Verify site is gone from branch schema
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

        # In main: update the site
        with event_tracking(self.request):
            site_in_main = Site.objects.get(id=site_id)
            site_in_main.snapshot()
            site_in_main.description = 'Updated in main'
            site_in_main.save()

        # Sync should succeed — the UPDATE from main is skipped since object is gone from branch
        branch.sync(user=self.user, commit=True)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        # Object remains absent from branch schema (branch deletion stands)
        with activate_branch(branch):
            self.assertFalse(Site.objects.filter(id=site_id).exists())

    # -------------------------------------------------------------------------
    # Dry-run (commit=False)
    # -------------------------------------------------------------------------

    def test_sync_commit_false_rolls_back_and_preserves_status(self):
        """
        sync(commit=False) raises AbortTransaction inside the atomic block to
        roll back any work, and the outer handler restores the branch status
        to READY. The exception then propagates so the caller can distinguish
        a dry-run from a successful commit. This is the contract users rely on
        when previewing a sync before committing.
        """
        # Create a change in main AFTER provisioning so sync has work to do
        branch = self._create_and_provision_branch()

        with event_tracking(self.request):
            Site.objects.create(name='Pending Site', slug='pending-site-dryrun')

        with self.assertRaises(AbortTransaction):
            branch.sync(user=self.user, commit=False)

        # Status restored
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        # The site was NOT pulled into the branch schema
        with activate_branch(branch):
            self.assertFalse(
                Site.objects.filter(slug='pending-site-dryrun').exists(),
                msg='commit=False must not persist the synced change into the branch schema',
            )

    def test_sync_delete_records_cascade_through_another_class_of_a_model(self):
        """
        A plugin that builds model classes at runtime may delete a branch's object through a
        class built after the sync started. The cascade is recorded all the same, as the
        model is recognised by its label.
        """
        branch = provision_branch(user=self.user)

        class Meta:
            app_label = 'dcim'
            apps = Apps()
            db_table = Site._meta.db_table

        rebuilt_site = type('Site', (models.Model,), {'__module__': Site.__module__, 'Meta': Meta})
        instance = rebuilt_site(pk=424242)

        # A replayed deletion of a region which cascades to a site only the branch has
        change = mock.Mock(changed_object_type=ContentType.objects.get_for_model(Region), changed_object_id=1)
        change.apply.side_effect = lambda *args, **kwargs: pre_delete.send(
            sender=rebuilt_site, instance=instance, using=branch.connection_name
        )

        branch._handle_sync_delete(change, {'dcim.region', 'dcim.site'}, self.user, logging.getLogger(__name__))

        recorded = CoreObjectChange.objects.using(branch.connection_name).filter(
            changed_object_type=ContentType.objects.get_for_model(Site),
            changed_object_id=424242,
            action='delete',
        )
        self.assertEqual(recorded.count(), 1)
