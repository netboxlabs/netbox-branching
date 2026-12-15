import re
import uuid
from datetime import timedelta

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db import IntegrityError, connection, transaction
from django.test import RequestFactory, SimpleTestCase, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify

from core.models import ObjectChange
from dcim.models import Manufacturer, Site
from extras.models import ConfigContext
from extras.validators import CustomValidator
from netbox.context_managers import event_tracking
from netbox_branching.backends import get_branching_backend
from netbox_branching.choices import BranchStatusChoices
from netbox_branching.constants import SKIP_INDEXES
from netbox_branching.forms import BranchForm
from netbox_branching.models import AppliedChange, Branch
from netbox_branching.provisioning import quote_ident
from netbox_branching.signals import post_deprovision, post_merge, post_revert, pre_deprovision
from netbox_branching.tests.utils import (
    DEFAULT_HOST_CONFIG,
    FastTeardownTransactionTestCase,
    fetchall,
    fetchone,
    provision_branch,
)
from netbox_branching.utilities import BranchActionIndicator, activate_branch, get_tables_to_replicate
from utilities.exceptions import AbortRequest

# A branchable model and one of its M2M through tables, renamed by the tests below so they're missing from main
MISSING_TABLES = (ConfigContext._meta.db_table, ConfigContext.sites.through._meta.db_table)


def _rename_tables(tables, suffix_from, suffix_to):
    with connection.cursor() as cursor:
        for table in tables:
            cursor.execute(f'ALTER TABLE {quote_ident(table + suffix_from)} RENAME TO {quote_ident(table + suffix_to)}')


class BranchTestCase(FastTeardownTransactionTestCase):
    serialized_rollback = True

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_create_branch(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        self.assertFalse(branch.provisioned)

        branch.provision(user=None)

        # A dataset now exists. provision() writes the row with queryset .update(), but
        # mirrors the new state onto the instance too. See #665.
        self.assertTrue(branch.provisioned)
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        branch.refresh_from_db()
        self.assertTrue(branch.provisioned)
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        main_schema = get_branching_backend().get_config('main_schema')
        branch_schema = branch.backend.get_schema_name(branch.backend_id)
        tables_to_replicate = get_tables_to_replicate()

        with connection.cursor() as cursor:
            # Check that the schema was created in the database
            cursor.execute('SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s', [branch_schema])
            row = cursor.fetchone()
            self.assertIsNotNone(row)

            # Check that all expected tables exist in the schema
            cursor.execute('SELECT * FROM information_schema.tables WHERE table_schema=%s', [branch_schema])
            tables_expected = {*tables_to_replicate, 'core_objectchange', 'django_migrations'}
            tables_found = {row.table_name for row in fetchall(cursor)}
            self.assertSetEqual(tables_expected, tables_found)

            # Check that all indexes were renamed to match the main schema
            cursor.execute(
                'SELECT idx_a.schemaname, idx_a.tablename, idx_a.indexname '
                'FROM pg_indexes idx_a '
                'WHERE idx_a.schemaname=%s '
                'AND NOT EXISTS ('
                '    SELECT 1 FROM pg_indexes idx_b '
                '    WHERE idx_b.schemaname=%s AND idx_b.indexname=idx_a.indexname'
                ') ORDER BY idx_a.indexname',
                [branch_schema, main_schema],
            )
            # Omit skipped indexes
            # TODO: Remove in v0.6.0
            found_indexes = [idx for idx in fetchall(cursor) if idx.indexname not in SKIP_INDEXES]
            self.assertListEqual(found_indexes, [], 'Found indexes with unique names in branch schema.')

            # Check that object counts match the main schema for each table
            for table_name in tables_to_replicate:
                cursor.execute(f'SELECT COUNT(id) FROM {main_schema}.{table_name}')
                main_count = fetchone(cursor).count
                cursor.execute(f'SELECT COUNT(id) FROM {branch_schema}.{table_name}')
                branch_count = fetchone(cursor).count
                self.assertEqual(
                    main_count, branch_count, msg=f'Table {table_name} object count differs from main schema'
                )

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_delete_branch(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        branch.provision(user=None)
        branch.delete()

        with connection.cursor() as cursor:
            # Check that the schema no longer exists in the database
            cursor.execute(
                'SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            row = fetchone(cursor)
            self.assertIsNone(row)

    def test_delete_unprovisioned_branch(self):
        """
        A Branch whose provisioning never ran has no backend ID and therefore no
        schema; deleting it must not attempt a DROP SCHEMA.
        """
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        self.assertIsNone(branch.backend_id)

        branch_pk = branch.pk
        branch.delete()

        self.assertFalse(Branch.objects.filter(pk=branch_pk).exists())

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_branch_backend_id(self):
        """
        The backend ID is assigned by the branching backend during provisioning, not
        when the Branch is created, and is stable thereafter.
        """
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        branch.refresh_from_db()
        self.assertIsNone(branch.backend_id, msg='Backend ID was set before provisioning')

        branch.provision(user=None)
        branch.refresh_from_db()
        self.assertIsNotNone(branch.backend_id, msg='Backend ID has not been set')
        self.assertIsNotNone(re.match(r'^[a-z0-9]{8}$', branch.backend_id), msg='Backend ID does not conform')
        backend_id = branch.backend_id

        branch.save()
        branch.refresh_from_db()
        self.assertEqual(branch.backend_id, backend_id, msg='Backend ID was changed during save()')

    def test_backend_id_cannot_be_changed(self):
        """
        The backend ID addresses the branch's isolated dataset, so reassigning it would
        orphan the data the branch already holds.
        """
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        branch.set_backend_id('abcd1234')

        # Re-assigning the same value is permitted, so a retried provision need not
        # special-case an identifier it already assigned
        branch.set_backend_id('abcd1234')

        with self.assertRaises(ValueError):
            branch.set_backend_id('wxyz5678')

        branch.refresh_from_db()
        self.assertEqual(branch.backend_id, 'abcd1234')

    @override_settings(
        PLUGINS_CONFIG={
            'netbox_branching': {
                'max_working_branches': 2,
            }
        }
    )
    def test_max_working_branches(self):
        """
        Verify that the max_working_branches config parameter is enforced.
        """
        Branch.objects.bulk_create(
            (
                Branch(name='Branch 1', status=BranchStatusChoices.MERGED),
                Branch(name='Branch 2', status=BranchStatusChoices.READY),
            )
        )

        # Second active branch should be permitted (merged branches don't count)
        branch = Branch(name='Branch 3')
        branch.full_clean()
        branch.save()

        # Attempting to create a third active branch should fail
        branch = Branch(name='Branch 4')
        with self.assertRaises(ValidationError):
            branch.full_clean()

    @override_settings(
        PLUGINS_CONFIG={
            'netbox_branching': {
                'max_branches': 2,
            }
        }
    )
    def test_max_branches(self):
        """
        Verify that the max_branches config parameter is enforced.
        """
        Branch.objects.bulk_create(
            (
                Branch(name='Branch 1', status=BranchStatusChoices.ARCHIVED),
                Branch(name='Branch 2', status=BranchStatusChoices.READY),
            )
        )

        # Creating a second non-archived Branch should succeed
        branch = Branch(name='Branch 3')
        branch.full_clean()
        branch.save(provision=False)

        # Creating a third non-archived Branch should fail
        branch = Branch(name='Branch 4')
        with self.assertRaises(ValidationError):
            branch.full_clean()

    @override_settings(
        CUSTOM_VALIDATORS={
            'netbox_branching.branch': [
                CustomValidator({'name': {'min_length': 5}}),
            ],
        }
    )
    def test_custom_validators_invoked(self):
        """
        Verify that CUSTOM_VALIDATORS configured against the Branch model are
        invoked during full_clean(). Regression test for issue #530.
        """
        # A name that violates the configured validator should fail
        branch = Branch(name='x')
        with self.assertRaises(ValidationError):
            branch.full_clean()

        # A name that satisfies the validator should pass
        branch = Branch(name='valid-name')
        branch.full_clean()

    @override_settings(CHANGELOG_RETENTION=10)
    def test_is_stale(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)

        # Set creation time to 9 days in the past
        branch.last_sync = timezone.now() - timedelta(days=9)
        branch.save(update_merge_sync_fields=True)
        self.assertFalse(branch.is_stale)

        # Set creation time to 11 days in the past
        branch.last_sync = timezone.now() - timedelta(days=11)
        branch.save(update_merge_sync_fields=True)
        self.assertTrue(branch.is_stale)

    @override_settings(CHANGELOG_RETENTION=10)
    def test_stale_warning(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)

        # Not yet in warning window (2 days ago, 8 days remaining > 7-day default threshold)
        branch.last_sync = timezone.now() - timedelta(days=2)
        branch.save(update_merge_sync_fields=True)
        self.assertIsNone(branch.stale_warning)

        # Within warning window (4 days ago, 6 days remaining <= 7-day default threshold)
        branch.last_sync = timezone.now() - timedelta(days=4)
        branch.save(update_merge_sync_fields=True)
        self.assertEqual(branch.stale_warning, 6)

        # Already stale (11 days ago) — warning should not show
        branch.last_sync = timezone.now() - timedelta(days=11)
        branch.save(update_merge_sync_fields=True)
        self.assertIsNone(branch.stale_warning)

    @override_settings(CHANGELOG_RETENTION=7)
    def test_stale_warning_threshold_equals_retention(self):
        """When stale_warning_threshold equals CHANGELOG_RETENTION, warning shows for all non-stale branches."""
        branch = Branch(name='Branch 1')
        branch.save(provision=False)

        branch.last_sync = timezone.now() - timedelta(days=6)
        branch.save(update_merge_sync_fields=True)
        self.assertEqual(branch.stale_warning, 1)

    def test_edit_form_preserves_lifecycle_fields(self):
        """
        Regression test for issue #445: editing a Branch through the form must not
        overwrite lifecycle fields (status, last_sync, etc.) that may have been
        updated by a background job after the form's instance was loaded.
        """
        # Carries the backend ID provisioning would have assigned, since the update below
        # marks the branch provisioned and a CHECK constraint requires the two agree.
        branch = Branch(name='Branch 1', backend_id='branch01')
        branch.save(provision=False)

        # Simulate a form instance loaded while status was still NEW
        stale_instance = Branch.objects.get(pk=branch.pk)
        self.assertEqual(stale_instance.status, BranchStatusChoices.NEW)

        # Concurrently, a background job updates lifecycle state
        sync_time = timezone.now() - timedelta(minutes=1)
        Branch.objects.filter(pk=branch.pk).update(
            status=BranchStatusChoices.READY,
            provisioned=True,
            last_sync=sync_time,
        )

        # The user submits the edit form against the stale instance
        form = BranchForm(
            data={'name': 'Renamed Branch', 'description': '', 'comments': ''},
            instance=stale_instance,
        )
        self.assertTrue(form.is_valid(), msg=form.errors)
        form.save()

        # The name change persisted, lifecycle fields were not clobbered
        updated = Branch.objects.get(pk=branch.pk)
        self.assertEqual(updated.name, 'Renamed Branch')
        self.assertEqual(updated.status, BranchStatusChoices.READY)
        self.assertTrue(updated.provisioned)
        self.assertEqual(updated.last_sync, sync_time)

    def test_edit_form_preserves_backend_fields(self):
        """
        The branch's identity is assigned asynchronously by the provisioning job, so an
        instance loaded before provisioning completes carries a null backend_id. Saving
        that instance must not write the null back over the assigned value: doing so
        orphans the branch's dataset, leaving it unreachable and undeprovisionable.
        """
        branch = Branch(name='Branch 1')
        branch.save(provision=False)

        # Simulate a form instance loaded before provisioning assigned an identifier
        stale_instance = Branch.objects.get(pk=branch.pk)
        self.assertIsNone(stale_instance.backend_id)

        # Concurrently, the provisioning job assigns the branch's identity
        connection_params = {'HOST': 'replica.example.com'}
        Branch.objects.filter(pk=branch.pk).update(
            backend_id='abc123',
            connection_params=connection_params,
        )

        # The user submits the edit form against the stale instance
        form = BranchForm(
            data={'name': 'Renamed Branch', 'description': '', 'comments': ''},
            instance=stale_instance,
        )
        self.assertTrue(form.is_valid(), msg=form.errors)
        form.save()

        # The name change persisted, the backend's fields were not clobbered
        updated = Branch.objects.get(pk=branch.pk)
        self.assertEqual(updated.name, 'Renamed Branch')
        self.assertEqual(updated.backend_id, 'abc123')
        self.assertEqual(updated.connection_params, connection_params)

        # And the saved instance reflects the current state
        self.assertEqual(stale_instance.backend_id, 'abc123')
        self.assertEqual(stale_instance.connection_params, connection_params)

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_delete_transitional_branch_preserves_schema(self):
        """
        Regression test for issue #445: a delete attempt against a Branch in a
        transitional state must be blocked AND must not deprovision the schema.
        """
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        branch.provision(user=None)

        # Move the branch into a transitional state, as a background job would
        Branch.objects.filter(pk=branch.pk).update(status=BranchStatusChoices.PROVISIONING)
        branch.refresh_from_db()

        with self.assertRaises(AbortRequest):
            branch.delete()

        # The branch row must still exist
        self.assertTrue(Branch.objects.filter(pk=branch.pk).exists())

        # The schema must still exist
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            self.assertIsNotNone(cursor.fetchone(), msg='Schema was unexpectedly dropped on blocked delete')

    def _schema_exists(self, schema_name):
        with connection.cursor() as cursor:
            cursor.execute('SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s', [schema_name])
            return cursor.fetchone() is not None

    def _provisioned_branch(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        branch.provision(user=None)

        # Capture identifiers up front: Django's Collector sets instance.pk to None
        # after running the DELETE, and that mutation is not undone by rollback.
        return branch, branch.pk, branch.backend.get_schema_name(branch.backend_id)

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_delete_deprovisions_only_once_committed(self):
        """
        A backend's dataset need not live in main's database, so the row delete and the
        dataset's destruction cannot be atomic. The dataset goes only once the row's
        deletion has been committed, so a failure can orphan a dataset but never leave a
        branch whose dataset is gone.
        """
        branch, branch_pk, schema_name = self._provisioned_branch()

        with transaction.atomic():
            branch.delete()
            self.assertTrue(self._schema_exists(schema_name), msg='Schema dropped before the delete committed')

        self.assertFalse(Branch.objects.filter(pk=branch_pk).exists())
        self.assertFalse(self._schema_exists(schema_name), msg='Schema not dropped after the delete committed')

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_delete_rolled_back_preserves_dataset(self):
        """
        A deletion which is rolled back must leave the branch's dataset untouched.
        """
        branch, branch_pk, schema_name = self._provisioned_branch()

        with self.assertRaises(RuntimeError), transaction.atomic():
            branch.delete()
            raise RuntimeError('simulated failure after the row delete')

        self.assertTrue(Branch.objects.filter(pk=branch_pk).exists())
        self.assertTrue(self._schema_exists(schema_name), msg='Schema dropped by a rolled-back delete')

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_deprovision_failure_leaves_row_deleted(self):
        """
        A failure to deprovision is logged rather than raised, and cannot resurrect the
        branch: its row is already gone, and the dataset is left orphaned.
        """
        branch, branch_pk, schema_name = self._provisioned_branch()

        def boom(sender, **kwargs):
            raise RuntimeError('simulated deprovision failure')

        pre_deprovision.connect(boom, sender=Branch, weak=False)
        try:
            with self.assertLogs('django.db.backends.base', level='ERROR'):
                branch.delete()
        finally:
            pre_deprovision.disconnect(boom, sender=Branch)

        try:
            self.assertFalse(Branch.objects.filter(pk=branch_pk).exists())
            self.assertTrue(self._schema_exists(schema_name))
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS {quote_ident(schema_name)} CASCADE')

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_deprovision_receivers_see_a_branch_with_its_pk(self):
        """
        post_deprovision receivers (notably the event-rule handler, which serializes the
        branch) must not be handed a pk-less instance, though the row is already deleted.
        """
        branch, branch_pk, _ = self._provisioned_branch()

        seen = []

        def record(sender, branch, **kwargs):
            seen.append((branch.pk, branch.tags.count()))

        post_deprovision.connect(record, sender=Branch, weak=False)
        try:
            branch.delete()
        finally:
            post_deprovision.disconnect(record, sender=Branch)

        self.assertEqual(seen, [(branch_pk, 0)])
        self.assertIsNone(branch.pk)

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_deprovision_failure_does_not_skip_other_deletions(self):
        """
        Deleting several branches in one transaction, as the bulk delete view does, queues
        a deprovision for each. One which fails must not keep the rest from running.
        """
        branches = []
        for name in ('Branch 1', 'Branch 2'):
            branch = Branch(name=name)
            branch.save(provision=False)
            branch.provision(user=None)
            branches.append((branch, branch.backend.get_schema_name(branch.backend_id)))
        (failing, failing_schema), (other, other_schema) = branches

        def boom(sender, branch, **kwargs):
            if branch is failing:
                raise RuntimeError('simulated deprovision failure')

        pre_deprovision.connect(boom, sender=Branch, weak=False)
        try:
            with self.assertLogs('django.db.backends.base', level='ERROR'), transaction.atomic():
                failing.delete()
                other.delete()
        finally:
            pre_deprovision.disconnect(boom, sender=Branch)

        try:
            self.assertFalse(Branch.objects.exists())
            self.assertTrue(self._schema_exists(failing_schema))
            self.assertFalse(self._schema_exists(other_schema), msg='A failed deprovision skipped the next')
        finally:
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS {quote_ident(failing_schema)} CASCADE')

    def _merged_branch(self):
        branch, branch_pk, schema_name = self._provisioned_branch()
        Branch.objects.filter(pk=branch_pk).update(status=BranchStatusChoices.MERGED)
        branch.refresh_from_db()
        return branch, branch_pk, schema_name

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_archive_deprovisions_only_once_committed(self):
        """
        As for delete(): the dataset goes only once the branch's archival has been
        committed, so a failure can never leave an unarchived branch whose dataset is gone.
        """
        branch, _, schema_name = self._merged_branch()

        with transaction.atomic():
            branch.archive(user=None)
            self.assertTrue(self._schema_exists(schema_name), msg='Schema dropped before the archive committed')

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.ARCHIVED)
        self.assertFalse(branch.provisioned)
        self.assertFalse(self._schema_exists(schema_name), msg='Schema not dropped after the archive committed')

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_archive_rolled_back_preserves_dataset(self):
        branch, _, schema_name = self._merged_branch()

        with self.assertRaises(RuntimeError), transaction.atomic():
            branch.archive(user=None)
            raise RuntimeError('simulated failure after archival')

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.MERGED)
        self.assertTrue(branch.provisioned)
        self.assertTrue(self._schema_exists(schema_name), msg='Schema dropped by a rolled-back archive')

    @override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
    def test_archive_deprovision_failure_is_cleaned_up_by_delete(self):
        """
        A failure to deprovision leaves the branch archived but still flagged as
        provisioned, which is the truth: its dataset still exists. Deleting the branch
        then retries the cleanup.
        """
        branch, branch_pk, schema_name = self._merged_branch()

        def boom(sender, **kwargs):
            raise RuntimeError('simulated deprovision failure')

        pre_deprovision.connect(boom, sender=Branch, weak=False)
        try:
            with self.assertLogs('django.db.backends.base', level='ERROR'):
                branch.archive(user=None)
        finally:
            pre_deprovision.disconnect(boom, sender=Branch)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.ARCHIVED)
        self.assertTrue(branch.provisioned)
        self.assertTrue(self._schema_exists(schema_name))

        branch.delete()
        self.assertFalse(Branch.objects.filter(pk=branch_pk).exists())
        self.assertFalse(self._schema_exists(schema_name))

    def _create_site(self, user, name, branch=None):
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = user
        with activate_branch(branch), event_tracking(request):
            Site.objects.create(name=name, slug=slugify(name))

    def test_failing_post_merge_and_post_revert_receivers_disconnect_recorder(self):
        """
        A raising post_merge/post_revert receiver must not leave the branch recording later changes in main.
        """
        user = get_user_model().objects.create_user(username='testuser')
        branch = provision_branch(user=user)
        self._create_site(user, 'Branch Site', branch=branch)

        def boom(sender, **kwargs):
            raise RuntimeError('receiver failed')

        for signal, action in ((post_merge, branch.merge), (post_revert, branch.revert)):
            with self.subTest(signal=action.__name__):
                applied = AppliedChange.objects.filter(branch=branch).count()
                signal.connect(boom, sender=Branch, weak=False)
                try:
                    with self.assertRaisesMessage(RuntimeError, 'receiver failed'):
                        action(user=user)
                finally:
                    signal.disconnect(boom, sender=Branch)
                self.assertEqual(AppliedChange.objects.filter(branch=branch).count(), applied + 1)

                self._create_site(user, f'Main Site {action.__name__}')
                self.assertEqual(AppliedChange.objects.filter(branch=branch).count(), applied + 1)

    # -------------------------------------------------------------------------
    # Lifecycle action guards
    #
    # sync/merge/revert all check the branch's status, (for sync) staleness, and
    # the existence of a dataset before doing any work. The checks fire before
    # pre_X signals, so a wrong status raises an exception immediately. These
    # tests pin down the guards so a refactor of the lifecycle methods cannot
    # silently relax them.
    # -------------------------------------------------------------------------

    def test_sync_raises_when_branch_not_ready(self):
        branch = Branch(name='Branch 1', status=BranchStatusChoices.FAILED)
        branch.save(provision=False)
        with self.assertRaisesRegex(Exception, 'not ready to sync'):
            branch.sync(user=None)

    def test_merge_raises_when_branch_not_ready(self):
        branch = Branch(name='Branch 1', status=BranchStatusChoices.SYNCING)
        branch.save(provision=False)
        with self.assertRaisesRegex(Exception, 'not ready to merge'):
            branch.merge(user=None)

    def test_revert_raises_when_branch_not_merged(self):
        branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
        branch.save(provision=False)
        with self.assertRaisesRegex(Exception, 'Only merged branches can be reverted'):
            branch.revert(user=None)

    def test_lifecycle_actions_raise_when_branch_has_no_dataset(self):
        """
        Status and `provisioned` should never disagree, but if they do, every action which
        reads or writes the branch schema must say so. sync/merge/revert would otherwise find
        no changes — the branch's ObjectChange records are unreachable — and return quietly,
        reporting a successful no-op rather than the missing dataset. See #665.

        migrate() fails rather than no-ops, but only once the backend is asked to name a schema
        for a branch with no identifier; by then the branch has been flipped to MIGRATING and the
        handler leaves it FAILED carrying an opaque error. Guarding up front keeps it consistent
        with its siblings and reports the actual problem.
        """
        for status, action in (
            (BranchStatusChoices.READY, 'sync'),
            (BranchStatusChoices.READY, 'merge'),
            (BranchStatusChoices.MERGED, 'revert'),
            (BranchStatusChoices.PENDING_MIGRATIONS, 'migrate'),
        ):
            with self.subTest(action=action):
                branch = Branch(name=f'Branch {action}', status=status)
                branch.save(provision=False)
                self.assertFalse(branch.provisioned)
                with self.assertRaisesRegex(Exception, 'has no dataset provisioned'):
                    getattr(branch, action)(user=None)

    @override_settings(CHANGELOG_RETENTION=10)
    def test_sync_raises_when_branch_is_stale(self):
        """
        is_stale is tested as a property elsewhere; this test confirms sync()
        enforces it as a precondition. Without this test, a refactor could
        accidentally drop the guard and let a stale branch attempt to apply
        changes whose ObjectChange rows have already been garbage-collected
        out of the main schema.
        """
        branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
        branch.save(provision=False)
        # Push last_sync past the CHANGELOG_RETENTION window
        Branch.objects.filter(pk=branch.pk).update(
            last_sync=timezone.now() - timedelta(days=11),
        )
        branch.refresh_from_db()
        self.assertTrue(branch.is_stale)
        with self.assertRaisesRegex(Exception, 'stale and can no longer be synced'):
            branch.sync(user=None)

    # -------------------------------------------------------------------------
    # Pre-action validators
    #
    # PLUGINS_CONFIG can register validators (e.g. sync_validators) that gate
    # the corresponding lifecycle action. The mechanism is loaded once in
    # AppConfig.ready(), but the underlying registration API is exposed for
    # direct use too. These tests cover the registration API; the AppConfig
    # path is exercised in production whenever the plugin loads.
    # -------------------------------------------------------------------------

    def test_preaction_validator_returning_false_blocks_action(self):
        def blocker(branch):
            return BranchActionIndicator(False, 'blocked by test')

        Branch.register_preaction_check(blocker, 'sync')
        try:
            branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
            branch.save(provision=False)
            indicator = branch.can_sync
            self.assertFalse(indicator)
            self.assertEqual(indicator.message, 'blocked by test')
        finally:
            Branch._preaction_validators['sync'].discard(blocker)

    def test_preaction_validator_blocks_sync_call_with_message(self):
        """can_sync gates sync(); a blocking validator must surface there too."""

        def blocker(branch):
            return BranchActionIndicator(False, 'blocked by test')

        Branch.register_preaction_check(blocker, 'sync')
        try:
            branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
            branch.save(provision=False)
            with self.assertRaisesRegex(Exception, 'not permitted'):
                branch.sync(user=None)
        finally:
            Branch._preaction_validators['sync'].discard(blocker)

    def test_preaction_validator_returning_falsy_non_indicator_is_wrapped(self):
        """
        Backwards compatibility: pre-v0.6.0 validators returned plain bools.
        _can_do_action wraps a falsy non-indicator return as
        BranchActionIndicator(False, ...). This protects integrations that
        still use the old contract.
        """

        def legacy_blocker(branch):
            return False

        Branch.register_preaction_check(legacy_blocker, 'merge')
        try:
            branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
            branch.save(provision=False)
            indicator = branch.can_merge
            self.assertFalse(indicator)
            self.assertIsInstance(indicator, BranchActionIndicator)
        finally:
            Branch._preaction_validators['merge'].discard(legacy_blocker)

    def test_register_preaction_check_rejects_unknown_action(self):
        def noop(branch):
            return BranchActionIndicator(True)

        with self.assertRaisesRegex(ValueError, 'Invalid branch action'):
            Branch.register_preaction_check(noop, 'not_a_real_action')


class TablesToReplicateTestCase(TestCase):
    def test_tables_missing_from_main_are_skipped(self):
        tables = get_tables_to_replicate()
        for table in MISSING_TABLES:
            self.assertIn(table, tables)

        _rename_tables(MISSING_TABLES, '', '_hidden')
        with self.assertLogs('netbox_branching.utilities', level='WARNING') as cm:
            tables = get_tables_to_replicate()
        for table in MISSING_TABLES:
            self.assertNotIn(table, tables)
            self.assertIn(table, cm.output[0])
        # The model's other M2M tables are still in main, so they're still replicated
        self.assertIn(ConfigContext.regions.through._meta.db_table, tables)


class BranchStatusDescriptionTestCase(SimpleTestCase):
    def test_descriptions_cover_all_statuses(self):
        # Every status choice must have a description, and vice versa.
        choice_values = {value for value, _ in BranchStatusChoices()}
        description_keys = set(BranchStatusChoices.DESCRIPTIONS)
        self.assertEqual(choice_values, description_keys)

    def test_get_status_description(self):
        branch = Branch(name='Branch 1', status=BranchStatusChoices.READY)
        self.assertEqual(branch.get_status_description(), BranchStatusChoices.DESCRIPTIONS[BranchStatusChoices.READY])

    def test_get_status_description_unknown_status(self):
        branch = Branch(name='Branch 1', status='not-a-real-status')
        self.assertEqual(branch.get_status_description(), '')


class BranchProvisionedStateTestCase(SimpleTestCase):
    """
    Branch.provisioned gates every code path which reaches for a branch connection.

    The gate is the recorded flag alone, deliberately independent of both other candidates.
    backend_id outlives the dataset: archive() drops the schema but keeps the identifier,
    and a provision which fails part-way drops the schema it had begun building while
    keeping the identifier it had already committed. Status cannot stand in either, because
    FAILED spans a provision which left no dataset and a migrate which left one intact.

    get_changes() and pending_migrations are what the branch detail page reads, so an
    ungated one resolves a search_path naming a schema that is gone — and reads main.
    """

    def _branch(self, status, provisioned):
        return Branch(name='Branch 1', status=status, backend_id='branch1', provisioned=provisioned)

    def test_archived_branch_asks_for_no_connection(self):
        branch = self._branch(BranchStatusChoices.ARCHIVED, provisioned=False)
        self.assertEqual(branch.get_changes().count(), 0)
        self.assertEqual(branch.get_unmerged_changes().count(), 0)
        self.assertEqual(branch.pending_migrations, [])

    def test_failed_provision_asks_for_no_connection(self):
        """
        The regression this flag exists for. Such a branch's connection would name a schema
        which no longer exists, so its search_path falls through to main and the query
        returns main's entire changelog dressed up as the branch's own.
        """
        branch = self._branch(BranchStatusChoices.FAILED, provisioned=False)
        self.assertEqual(branch.get_changes().count(), 0)
        self.assertEqual(branch.get_unmerged_changes().count(), 0)
        self.assertEqual(branch.pending_migrations, [])

    def test_a_branch_with_no_dataset_is_not_ready_for_use(self):
        """
        `ready` is the gate on activation, in get_active_branch() and in the branch
        selector, and on the sync and merge API endpoints. Status alone cannot answer it:
        a branch whose dataset went missing out of band keeps both its READY status and the
        identifier an alias is built from, so everything downstream would accept it.
        """
        self.assertFalse(self._branch(BranchStatusChoices.READY, provisioned=False).ready)
        self.assertTrue(self._branch(BranchStatusChoices.READY, provisioned=True).ready)

    def test_failed_migration_still_reads_its_own_dataset(self):
        """
        The other half of FAILED: migrate() marks a branch FAILED without touching its
        dataset, which is still there and still worth reading. Pins that the gate is the
        flag and not the status — widening the set of statuses meaning "no dataset" would
        silently blind the branch detail page to this branch's changes.
        """
        branch = self._branch(BranchStatusChoices.FAILED, provisioned=True)
        changes = branch.get_changes()
        self.assertFalse(changes.query.is_empty(), msg='get_changes() short-circuited to none()')
        self.assertEqual(changes.db, branch.connection_name)


class BranchProvisionedConstraintTestCase(TestCase):
    """
    A branch which claims a dataset must have the identifier that dataset is addressed by.

    The invariant is held by a database CHECK constraint rather than by clean(), because
    provision() and deprovision() write the flag with queryset update()s — which bypass
    model validation, and are exactly the writes worth guarding.
    """

    def test_claiming_a_dataset_without_an_identifier_is_rejected(self):
        branch = Branch(name='No Identifier')
        branch.save(provision=False)
        self.assertIsNone(branch.backend_id)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Branch.objects.filter(pk=branch.pk).update(provisioned=True)

    def test_dropping_the_identifier_of_a_claimed_dataset_is_rejected(self):
        branch = Branch(name='Has Identifier', backend_id='branch01')
        branch.save(provision=False)
        Branch.objects.filter(pk=branch.pk).update(provisioned=True)

        with self.assertRaises(IntegrityError), transaction.atomic():
            Branch.objects.filter(pk=branch.pk).update(backend_id=None)

    def test_an_unprovisioned_branch_may_have_no_identifier(self):
        # The common case: a branch exists in status NEW before provisioning assigns one.
        branch = Branch(name='Brand New')
        branch.save(provision=False)
        self.assertFalse(Branch.objects.get(pk=branch.pk).provisioned)


class BranchSerializationTestCase(TestCase):
    """
    Branch is change-logged, so whatever serialize_object() returns is persisted in
    ObjectChange data, readable by anyone permitted to view the changelog. The backend's
    connection parameters may carry credentials, and must never get there.
    """

    def test_connection_params_excluded_from_serialization(self):
        branch = Branch(name='Branch 1', connection_params={'PASSWORD': 'secret'})
        branch.save(provision=False)
        self.assertNotIn('connection_params', branch.serialize_object())
        self.assertNotIn('connection_params', branch.serialize_object(exclude=['description']))

    def test_connection_params_excluded_from_changelog(self):
        branch = Branch(name='Branch 1')
        branch.save(provision=False)
        Branch.objects.filter(pk=branch.pk).update(connection_params={'PASSWORD': 'secret'})

        request = RequestFactory().get('/')
        request.id = uuid.uuid4()
        request.user = get_user_model().objects.create_user(username='user1')

        with event_tracking(request):
            branch = Branch.objects.get(pk=branch.pk)
            branch.snapshot()
            branch.description = 'Updated'
            branch.save()

        objectchange = ObjectChange.objects.get(request_id=request.id)
        self.assertEqual(objectchange.postchange_data['description'], 'Updated')
        self.assertNotIn('connection_params', objectchange.prechange_data)
        self.assertNotIn('connection_params', objectchange.postchange_data)


@override_settings(PLUGINS_CONFIG=DEFAULT_HOST_CONFIG)
class BranchProvisionPipelineTestCase(FastTeardownTransactionTestCase):
    """
    Targeted coverage of the parallel provisioning pipeline. The end-to-end
    happy path is exercised by BranchTestCase.test_create_branch; these tests
    pin down the specific guarantees Phase 1+2 changes make:
      * indexes on every replicated table are reproduced under their main-schema names
      * snapshot import is actually performed (not silently skipped)
      * worker failures cause schema cleanup and a FAILED branch
    """

    serialized_rollback = True

    def setUp(self):
        # Phase 1 of provision() commits the CREATE SCHEMA outside the test's
        # transaction, so TransactionTestCase rollback can't undo it. Track
        # any schemas these tests create and drop them in tearDown so --keepdb
        # runs don't accumulate orphans.
        super().setUp()
        self._provisioned_branches = []

    def tearDown(self):
        for branch in self._provisioned_branches:
            if not branch.backend_id:
                # Never got as far as being assigned an identifier, so no schema exists
                continue
            schema = branch.backend.get_schema_name(branch.backend_id)
            with connection.cursor() as cursor:
                cursor.execute(f'DROP SCHEMA IF EXISTS {quote_ident(schema)} CASCADE')
        super().tearDown()

    def _track(self, branch):
        """
        Register a Branch whose schema must be dropped in tearDown. The schema name is
        not known until provisioning assigns the branch a backend ID, so hold the Branch
        itself and resolve the name lazily.
        """
        self._provisioned_branches.append(branch)
        return branch

    def test_deprovision_clears_provisioned_flag(self):
        """
        Deprovisioning drops the schema, so the flag must be cleared. This is the case status
        alone cannot express: an archived branch and a failed-to-provision branch both have no
        dataset, but so does a branch whose migrate failed with its schema fully intact.
        """
        branch = self._track(Branch(name='DeprovisionedFlag'))
        branch.save(provision=False)
        branch.provision(user=None)
        self.assertTrue(branch.provisioned)

        branch.deprovision()

        self.assertFalse(branch.provisioned)
        branch.refresh_from_db()
        self.assertFalse(branch.provisioned)

    def test_archive_clears_provisioned_flag(self):
        """
        archive() deprovisions the branch, so it must clear the flag too.
        """
        branch = self._track(Branch(name='ArchivedFlag'))
        branch.save(provision=False)
        branch.provision(user=None)
        Branch.objects.filter(pk=branch.pk).update(status=BranchStatusChoices.MERGED)
        branch.refresh_from_db()

        branch.archive(user=None)

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.ARCHIVED)
        self.assertFalse(branch.provisioned)

    def test_provision_preserves_every_main_schema_index(self):
        branch = self._track(Branch(name='IndexParity'))
        branch.save(provision=False)
        branch.provision(user=None)

        main_schema = get_branching_backend().get_config('main_schema')
        relevant_tables = {*get_tables_to_replicate(), 'core_objectchange', 'django_migrations'}

        with connection.cursor() as cursor:
            # Pull all main indexes for the relevant tables, modulo SKIP_INDEXES.
            cursor.execute(
                'SELECT tablename, indexname FROM pg_indexes WHERE schemaname=%s',
                [main_schema],
            )
            expected = {
                (tbl, idx) for tbl, idx in cursor.fetchall() if tbl in relevant_tables and idx not in SKIP_INDEXES
            }

            cursor.execute(
                'SELECT tablename, indexname FROM pg_indexes WHERE schemaname=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            found = set(cursor.fetchall())

        missing = expected - found
        self.assertFalse(
            missing,
            msg=f'Branch schema is missing {len(missing)} indexes that exist on main: {sorted(missing)[:5]}',
        )

    def test_provision_skips_tables_missing_from_main(self):
        """
        A branchable model whose table doesn't exist in main (e.g. one a plugin created in an unmerged branch)
        doesn't stop a branch from being provisioned.
        """
        _rename_tables(MISSING_TABLES, '', '_hidden')
        try:
            branch = self._track(Branch(name='MissingTables'))
            branch.save(provision=False)
            branch.provision(user=None)
        finally:
            _rename_tables(MISSING_TABLES, '_hidden', '')

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT table_name FROM information_schema.tables WHERE table_schema=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            branch_tables = {row[0] for row in cursor.fetchall()}
        self.assertIn(Manufacturer._meta.db_table, branch_tables)
        for table in MISSING_TABLES:
            self.assertNotIn(table, branch_tables)

    def test_provision_imports_exported_snapshot(self):
        """
        Phase 2 must call parallel_copy_tables with a non-empty snapshot token
        of the format pg_export_snapshot() returns.
        """
        from netbox_branching.backends import schema as schema_backend

        captured = {}
        original = schema_backend.parallel_copy_tables

        def spy(*, tables, snapshot_token, schema, main_schema, workers):
            captured['token'] = snapshot_token
            captured['tables'] = list(tables)
            captured['workers'] = workers
            return original(
                tables=tables,
                snapshot_token=snapshot_token,
                schema=schema,
                main_schema=main_schema,
                workers=workers,
            )

        schema_backend.parallel_copy_tables = spy
        try:
            branch = self._track(Branch(name='SnapshotImport'))
            branch.save(provision=False)
            branch.provision(user=None)
        finally:
            schema_backend.parallel_copy_tables = original

        self.assertIn('token', captured, msg='parallel_copy_tables was never invoked')
        # pg_export_snapshot() returns digits and dashes (occasionally hex).
        self.assertRegex(captured['token'], r'\A[A-Fa-f0-9\-]+\Z')
        self.assertGreater(len(captured['tables']), 0)

    def test_provision_failure_drops_schema_and_marks_branch_failed(self):
        """
        Any exception out of the parallel pipeline must trigger DROP SCHEMA
        CASCADE and a FAILED branch status — matching the rollback semantics
        of the previous single-transaction implementation. No dataset survives,
        so the branch must not be left claiming one (#665).
        """
        from netbox_branching.backends import schema as schema_backend

        original = schema_backend.parallel_copy_tables

        def boom(*, tables, snapshot_token, schema, main_schema, workers):
            raise RuntimeError('simulated worker failure')

        schema_backend.parallel_copy_tables = boom
        try:
            branch = self._track(Branch(name='FailureCleanup'))
            branch.save(provision=False)
            with self.assertRaisesRegex(RuntimeError, 'simulated worker failure'):
                branch.provision(user=None)
        finally:
            schema_backend.parallel_copy_tables = original

        self.assertFalse(branch.provisioned)
        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.FAILED)
        self.assertFalse(
            branch.provisioned,
            msg='Branch still claims a dataset after its schema was dropped',
        )

        # The (partial) schema must have been dropped.
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            self.assertIsNone(cursor.fetchone(), msg='Partial schema was not cleaned up')

    def test_provision_phase3_failure_drops_schema_and_marks_branch_failed(self):
        """
        A failure in Phase 3 (constraint/index build) must hit the same cleanup
        path as a Phase 2 failure: DROP SCHEMA CASCADE + FAILED status. Phase 3
        runs after the schema and table data have already been committed, so this
        pins down that the outer except block cleans up a fully-populated schema —
        not just the empty-schema state a Phase 2 failure leaves behind.
        """
        from netbox_branching.backends import schema as schema_backend

        original = schema_backend.parallel_build_indexes

        def boom(**kwargs):
            raise RuntimeError('simulated index build failure')

        schema_backend.parallel_build_indexes = boom
        try:
            branch = self._track(Branch(name='Phase3FailureCleanup'))
            branch.save(provision=False)
            with self.assertRaisesRegex(RuntimeError, 'simulated index build failure'):
                branch.provision(user=None)
        finally:
            schema_backend.parallel_build_indexes = original

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.FAILED)
        self.assertFalse(
            branch.provisioned,
            msg='Branch still claims a dataset after its schema was dropped',
        )

        # The committed-then-populated schema must have been dropped.
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            self.assertIsNone(cursor.fetchone(), msg='Populated schema was not cleaned up')

    def test_deprovision_clears_the_provisioned_flag(self):
        """
        backend_id is deliberately retained when a branch is deprovisioned, so the recorded
        flag is the only thing left saying the dataset is gone. archive() and delete() both
        route through deprovision(), so clearing it there covers both.
        """
        branch = self._track(Branch(name='DeprovisionFlag'))
        branch.save(provision=False)
        branch.provision(user=None)
        self.assertTrue(Branch.objects.get(pk=branch.pk).provisioned)

        branch.deprovision()

        self.assertFalse(branch.provisioned, msg='In-memory instance still claims a dataset')
        reloaded = Branch.objects.get(pk=branch.pk)
        self.assertIsNotNone(reloaded.backend_id, msg='backend_id must be retained by deprovisioning')
        self.assertFalse(reloaded.provisioned, msg='Persisted branch still claims a dataset')

    def test_provision_analyze_failure_is_non_fatal(self):
        """
        Phase 4 (ANALYZE) is statistics-only and best-effort: a failure analyzing
        one table must not abort the others or fail the provision. The branch must
        still end up READY with its schema intact — a missing-statistics cold start
        is preferable to discarding an otherwise-complete provision.
        """
        from netbox_branching.backends import schema as schema_backend

        original = schema_backend.parallel_analyze_tables

        def analyze_with_a_bad_table(*, tables, schema, workers):
            # Append a table that does not exist in the branch schema so its ANALYZE
            # raises inside a worker; make_analyze_task's per-table handler must
            # swallow it rather than letting _run_pool re-raise and fail the branch.
            return original(tables=[*tables, 'this_table_does_not_exist'], schema=schema, workers=workers)

        schema_backend.parallel_analyze_tables = analyze_with_a_bad_table
        try:
            branch = self._track(Branch(name='AnalyzeFailure'))
            branch.save(provision=False)
            # Must NOT raise despite the failing ANALYZE.
            branch.provision(user=None)
        finally:
            schema_backend.parallel_analyze_tables = original

        branch.refresh_from_db()
        self.assertEqual(branch.status, BranchStatusChoices.READY)

        # The schema must still be present (provision was not rolled back).
        with connection.cursor() as cursor:
            cursor.execute(
                'SELECT schema_name FROM information_schema.schemata WHERE schema_name=%s',
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            self.assertIsNotNone(cursor.fetchone(), msg='Schema was wrongly dropped')

    def test_provision_preserves_pk_and_unique_constraints(self):
        """
        Branch tables must end up with real PRIMARY KEY / UNIQUE / EXCLUDE
        constraints in pg_constraint, not just the underlying unique indexes.
        Future migrations that DROP CONSTRAINT by name depend on this.
        """
        branch = self._track(Branch(name='ConstraintParity'))
        branch.save(provision=False)
        branch.provision(user=None)

        main_schema = get_branching_backend().get_config('main_schema')
        relevant_tables = {*get_tables_to_replicate(), 'core_objectchange', 'django_migrations'}

        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT cls.relname, con.conname, con.contype
                FROM pg_constraint con
                JOIN pg_class cls ON cls.oid = con.conrelid
                JOIN pg_namespace ns ON ns.oid = cls.relnamespace
                WHERE ns.nspname = %s AND con.contype IN ('p', 'u', 'x')
                """,
                [main_schema],
            )
            expected = {(tbl, name, ctype) for tbl, name, ctype in cursor.fetchall() if tbl in relevant_tables}

            cursor.execute(
                """
                SELECT cls.relname, con.conname, con.contype
                FROM pg_constraint con
                JOIN pg_class cls ON cls.oid = con.conrelid
                JOIN pg_namespace ns ON ns.oid = cls.relnamespace
                WHERE ns.nspname = %s AND con.contype IN ('p', 'u', 'x')
                """,
                [branch.backend.get_schema_name(branch.backend_id)],
            )
            found = set(cursor.fetchall())

        missing = expected - found
        self.assertFalse(
            missing,
            msg=f'Branch schema is missing {len(missing)} PK/UNIQUE/EXCLUDE constraints: {sorted(missing)[:5]}',
        )

    def test_provision_preserves_generated_columns(self):
        """
        Generated columns must stay generated on the branch (#711): existing rows copy over and
        rows written inside the branch get computed values rather than NULL or stale copies.
        """
        main_schema = get_branching_backend().get_config('main_schema')
        main_table = f'{quote_ident(main_schema)}.dcim_manufacturer'
        with connection.cursor() as cursor:
            cursor.execute(
                f'ALTER TABLE {main_table} ADD COLUMN IF NOT EXISTS _test_upper_name text '
                f'GENERATED ALWAYS AS (upper(name)) STORED'
            )
        self.addCleanup(self._drop_test_generated_column, main_table)
        Manufacturer.objects.create(name='Existing', slug='existing')

        branch = self._track(Branch(name='GeneratedColumns'))
        branch.save(provision=False)
        branch.provision(user=None)

        with activate_branch(branch):
            Manufacturer.objects.create(name='New', slug='new')
            existing = Manufacturer.objects.get(slug='existing')
            existing.name = 'Renamed'
            existing.save()

        branch_table = f'{quote_ident(branch.backend.get_schema_name(branch.backend_id))}.dcim_manufacturer'
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT attgenerated FROM pg_attribute WHERE attrelid = %s::regclass AND attname = '_test_upper_name'",
                [branch_table],
            )
            self.assertEqual(fetchone(cursor)[0], 's')
            cursor.execute(f'SELECT slug, _test_upper_name FROM {branch_table} ORDER BY slug')
            self.assertEqual(cursor.fetchall(), [('existing', 'RENAMED'), ('new', 'NEW')])

    @staticmethod
    def _drop_test_generated_column(main_table):
        with connection.cursor() as cursor:
            cursor.execute(f'ALTER TABLE {main_table} DROP COLUMN IF EXISTS _test_upper_name')

    def test_cancel_backends_does_not_disturb_caller_connection(self):
        """
        _cancel_backends must operate on its own connection. The Phase 2
        coordinator's snapshot-exporting transaction lives on the main
        thread's connection while parallel_copy_tables runs; if cancellation
        closed that connection it would invalidate the snapshot before in-
        flight workers had a chance to observe their own failures, masking
        the original error.
        """
        from netbox_branching.provisioning import _cancel_backends

        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            before_pid = cursor.fetchone()[0]

        # PID 0 is never a real backend; pg_cancel_backend returns false
        # without raising, exercising the cancellation path end-to-end.
        _cancel_backends([0])

        with connection.cursor() as cursor:
            cursor.execute('SELECT pg_backend_pid()')
            after_pid = cursor.fetchone()[0]

        self.assertEqual(
            before_pid,
            after_pid,
            msg="_cancel_backends closed the caller's connection (PID changed)",
        )


class SnapshotTokenValidationTestCase(SimpleTestCase):
    """
    The Phase 2 snapshot token is interpolated directly into SET TRANSACTION
    SNAPSHOT because that utility statement does not accept bind parameters.
    The regex gate in parallel_copy_tables() is what keeps that interpolation
    safe; these tests pin the accepted character set so a future tweak can't
    accidentally widen it without someone noticing.
    """

    def test_regex_accepts_real_snapshot_tokens(self):
        from netbox_branching.provisioning import _SNAPSHOT_TOKEN_RE

        # Tokens of the shape pg_export_snapshot() actually returns.
        self.assertIsNotNone(_SNAPSHOT_TOKEN_RE.match('00000003-000000DC-1'))
        self.assertIsNotNone(_SNAPSHOT_TOKEN_RE.match('abc-def-123'))
        self.assertIsNotNone(_SNAPSHOT_TOKEN_RE.match('0'))

    def test_regex_rejects_injection_attempts(self):
        from netbox_branching.provisioning import _SNAPSHOT_TOKEN_RE

        for hostile in (
            '',
            'abc def',  # whitespace
            "abc'; DROP TABLE foo; --",  # SQL injection
            "' OR 1=1 --",
            'abc\ndef',  # newline
            'abç-def',  # non-ASCII
            'abc/def',  # path separator
        ):
            self.assertIsNone(
                _SNAPSHOT_TOKEN_RE.match(hostile),
                msg=f'Regex unexpectedly accepted {hostile!r}',
            )

    def test_parallel_copy_tables_refuses_bad_token(self):
        from netbox_branching.provisioning import parallel_copy_tables

        with self.assertRaisesRegex(ValueError, 'unexpected snapshot token format'):
            parallel_copy_tables(
                tables=['some_table'],
                snapshot_token="'; DROP TABLE foo; --",
                schema='branch_xxx',
                main_schema='public',
                workers=1,
            )
