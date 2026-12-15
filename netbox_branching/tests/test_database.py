"""
Unit tests for the routing primitives that make branch isolation work:

  * DynamicSchemaDict — the dict subclass installed as DATABASES that fabricates
    a per-branch config (with the right search_path) on every "schema_*" lookup
  * BranchAwareRouter — the database router that returns the active branch's
    connection alias for branchable models
  * close_old_branch_connections / track_branch_connection — tracking and
    cleanup for dynamically-created branch connections (issue #358)

These are exercised indirectly by every branching test, but failures there
surface as confusing routing errors. The tests here pin down the contracts of
each primitive in isolation so regressions can be diagnosed quickly.
"""

from unittest.mock import patch

from django.db import connections, migrations, models
from django.db.migrations.executor import MigrationExecutor
from django.db.migrations.state import ProjectState
from django.test import TestCase, override_settings

from dcim.models import Site
from netbox_branching.contextvars import active_branch
from netbox_branching.database import BranchAwareRouter
from netbox_branching.models import Branch
from netbox_branching.models.branches import _fake_for_branch
from netbox_branching.utilities import (
    DynamicSchemaDict,
    _get_tracked_branch_aliases,
    activate_branch,
    close_old_branch_connections,
    track_branch_connection,
    tracking_model_operations,
)


class DynamicSchemaDictTestCase(TestCase):
    """
    DynamicSchemaDict fabricates a per-branch DATABASE config for any
    "schema_*" key, and claims membership for those keys so Django's
    ConnectionHandler will dispatch them through __getitem__.
    """

    def _make(self):
        return DynamicSchemaDict(
            {
                'default': {
                    'ENGINE': 'django.db.backends.postgresql',
                    'NAME': 'netbox',
                    'OPTIONS': {'connect_timeout': 10},
                }
            }
        )

    def test_schema_key_returns_dynamic_config(self):
        config = self._make()['schema_branch_abc123']
        self.assertEqual(config['ENGINE'], 'django.db.backends.postgresql')
        self.assertEqual(config['NAME'], 'netbox')
        self.assertEqual(config['OPTIONS']['connect_timeout'], 10)
        self.assertIn('search_path=branch_abc123', config['OPTIONS']['options'])

    def test_default_key_returns_underlying_config(self):
        databases = self._make()
        self.assertEqual(databases['default']['NAME'], 'netbox')

    def test_contains_lies_about_schema_keys(self):
        """
        ConnectionHandler uses `alias in DATABASES` to decide whether to call
        __getitem__. DynamicSchemaDict must claim membership for any schema_*
        key, even ones never seen before.
        """
        databases = self._make()
        self.assertIn('schema_branch_unseen', databases)
        self.assertIn('default', databases)
        self.assertNotIn('something_else', databases)

    def test_lookup_registers_alias_for_cleanup_tracking(self):
        """
        Branch aliases are not in DATABASES.keys(), so close_old_connections()
        would miss them. DynamicSchemaDict registers each accessed alias so
        close_old_branch_connections() can find them later.
        """
        alias = 'schema_branch_track_test'
        _get_tracked_branch_aliases().discard(alias)
        self._make()[alias]
        try:
            self.assertIn(alias, _get_tracked_branch_aliases())
        finally:
            _get_tracked_branch_aliases().discard(alias)


class BranchAwareRouterTestCase(TestCase):
    """
    BranchAwareRouter consults the active_branch ContextVar to decide whether
    queries should be routed to a branch schema. The router is purely a Python
    object — it can be unit-tested without provisioning a real schema, as long
    as a Branch instance with a valid schema_name is available (auto-generated
    in Branch.__init__).
    """

    def setUp(self):
        self.router = BranchAwareRouter()
        self.branch = Branch(name='Router Test Branch')

    def _activate(self, branch):
        """Set active_branch and register a cleanup that restores it."""
        token = active_branch.set(branch)
        self.addCleanup(active_branch.reset, token)

    # db_for_read / db_for_write -----------------------------------------------

    def test_db_for_read_returns_none_without_active_branch(self):
        self.assertIsNone(self.router.db_for_read(Site))

    def test_db_for_read_returns_branch_alias_when_active(self):
        self._activate(self.branch)
        expected = f'schema_{self.branch.schema_name}'
        self.assertEqual(self.router.db_for_read(Site), expected)

    def test_db_for_write_mirrors_db_for_read(self):
        self._activate(self.branch)
        expected = f'schema_{self.branch.schema_name}'
        self.assertEqual(self.router.db_for_write(Site), expected)

    def test_db_for_read_returns_none_for_non_branchable_model(self):
        """
        Models without the 'branching' feature (e.g. the plugin's own Branch
        model) must never be routed to a branch schema, even when one is active.
        """
        self._activate(self.branch)
        self.assertIsNone(self.router.db_for_read(Branch))
        self.assertIsNone(self.router.db_for_write(Branch))

    @override_settings(
        PLUGINS_CONFIG={
            'netbox_branching': {'exempt_models': ['dcim.site']},
        }
    )
    def test_exempt_model_routes_to_main_even_when_branch_active(self):
        """
        exempt_models is read dynamically by supports_branching() on every
        query, so adding a model to the list must immediately stop the router
        from sending it to the branch — even for a branch that was provisioned
        before the model was exempted. Without this guarantee, exempting a
        model in a running NetBox process wouldn't take effect until restart.
        """
        self._activate(self.branch)
        self.assertIsNone(self.router.db_for_write(Site))
        self.assertIsNone(self.router.db_for_read(Site))

    def test_object_change_always_routes_to_active_branch(self):
        """
        The changelog (core.ObjectChange) is special-cased in db_for_read:
        when a branch is active it must be read from the branch schema, even
        though ObjectChange is not branchable in the supports_branching sense.
        """
        from core.models import ObjectChange

        self.assertIsNone(self.router.db_for_read(ObjectChange))
        self._activate(self.branch)
        self.assertEqual(
            self.router.db_for_read(ObjectChange),
            f'schema_{self.branch.schema_name}',
        )

    # allow_relation -----------------------------------------------------------

    def test_allow_relation_always_true(self):
        """FKs between branch schema and main schema must be permitted."""
        site_a = Site(name='A')
        site_b = Site(name='B')
        self.assertTrue(self.router.allow_relation(site_a, site_b))

    # allow_migrate ------------------------------------------------------------

    def test_allow_migrate_returns_none_for_non_branch_db(self):
        self.assertIsNone(self.router.allow_migrate('default', 'dcim', 'site'))

    def test_allow_migrate_disallows_plugin_models_in_branches(self):
        """The plugin's own tables must live in main, never in a branch schema."""
        self.assertFalse(self.router.allow_migrate('schema_branch_xxx', 'netbox_branching', 'branch'))

    def test_allow_migrate_allows_object_change(self):
        """core.ObjectChange is replicated to every branch schema."""
        self.assertTrue(self.router.allow_migrate('schema_branch_xxx', 'core', 'objectchange'))

    def test_allow_migrate_disallows_non_branchable_models(self):
        """auth.User has no 'branching' feature, so it must stay in main only."""
        self.assertFalse(self.router.allow_migrate('schema_branch_xxx', 'auth', 'user'))


class BranchConnectionTrackingTestCase(TestCase):
    """
    track_branch_connection() records aliases for close_old_branch_connections()
    to clean up later. Integration with real connections is covered by
    test_connection_lifecycle.py — this just pins the tracker contract.
    """

    def test_track_branch_connection_adds_alias(self):
        alias = 'schema_branch_tracker_unit'
        _get_tracked_branch_aliases().discard(alias)
        track_branch_connection(alias)
        try:
            self.assertIn(alias, _get_tracked_branch_aliases())
        finally:
            _get_tracked_branch_aliases().discard(alias)

    def test_close_old_branch_connections_no_error_when_tracker_empty(self):
        """
        close_old_branch_connections runs on every request via signal hookups,
        so it must be safe to call when nothing has been tracked yet. The set
        is module-global, so save/restore around the test.
        """
        saved = set(_get_tracked_branch_aliases())
        _get_tracked_branch_aliases().clear()
        try:
            close_old_branch_connections()  # must not raise
        finally:
            _get_tracked_branch_aliases().clear()
            _get_tracked_branch_aliases().update(saved)


class RemovedModelMigrationTestCase(TestCase):
    """
    A model created and later deleted within an app's migration history is absent from the live
    registry and has no ObjectType. Migrating a branch must create, use and drop its table in the
    branch schema, just as on main.
    """

    def setUp(self):
        self.branch = Branch(name='Removed Model Branch')
        self.connection = connections[self.branch.connection_name]
        self.addCleanup(self.connection.close)
        # The branch connection sits outside the test transaction, so drop the schema explicitly
        with self.connection.cursor() as cursor:
            cursor.execute(f'CREATE SCHEMA "{self.branch.schema_name}"')
        self.addCleanup(self._drop_schema)

    def _drop_schema(self):
        with self.connection.cursor() as cursor:
            cursor.execute(f'DROP SCHEMA IF EXISTS "{self.branch.schema_name}" CASCADE')

    def _table_exists(self, qualified_name):
        with self.connection.cursor() as cursor:
            cursor.execute('SELECT to_regclass(%s)', [qualified_name])
            return cursor.fetchone()[0] is not None

    @staticmethod
    def _removed_model_state(name):
        """Return a ProjectState holding a dcim model absent from the live registry."""
        fields = [('id', models.BigAutoField(primary_key=True)), ('name', models.CharField(max_length=100))]
        state = ProjectState()
        migrations.CreateModel(name=name, fields=fields).state_forwards('dcim', state)
        return state

    def _apply(self, migration, state):
        with (
            activate_branch(self.branch),
            tracking_model_operations(),
            self.connection.schema_editor() as schema_editor,
        ):
            return migration.apply(state, schema_editor)

    def test_removed_model_lives_in_branch_schema(self):
        schema = self.branch.schema_name
        seen = {}

        def copy_rows(apps, schema_editor):
            model = apps.get_model('dcim', 'TransientModel')
            first, second = model.objects.create(name='Row 1'), model.objects.create(name='Row 2')
            first.peers.add(second)
            seen['db'] = model.objects.db
            seen['through_db'] = model.peers.through.objects.db
            with self.connection.cursor() as cursor:
                cursor.execute(f'SELECT name FROM "{schema}".dcim_transientmodel ORDER BY name')
                seen['rows'] = cursor.fetchall()
                cursor.execute(f'SELECT count(*) FROM "{schema}".dcim_transientmodel_peers')
                seen['peers'] = cursor.fetchone()[0]

        # A plain (not change-logged) model with an auto-created M2M table
        migration = migrations.Migration('9999_transient', 'dcim')
        migration.operations = [
            migrations.CreateModel(
                name='TransientModel',
                fields=[
                    ('id', models.BigAutoField(primary_key=True)),
                    ('name', models.CharField(max_length=100)),
                    ('peers', models.ManyToManyField(to='dcim.transientmodel', symmetrical=False)),
                ],
            ),
            migrations.RunPython(copy_rows, migrations.RunPython.noop),
            migrations.DeleteModel(name='TransientModel'),
        ]
        self._apply(migration, ProjectState())

        self.assertEqual(seen['db'], self.branch.connection_name)
        self.assertEqual(seen['through_db'], self.branch.connection_name)
        self.assertEqual(seen['rows'], [('Row 1',), ('Row 2',)])
        self.assertEqual(seen['peers'], 1)
        self.assertFalse(self._table_exists(f'"{schema}".dcim_transientmodel'))
        self.assertFalse(self._table_exists('public.dcim_transientmodel'))

    def test_removed_model_already_in_branch(self):
        schema = self.branch.schema_name
        seen = {}
        # Same-named tables in both schemas; search_path would resolve either
        with self.connection.cursor() as cursor:
            for table, row in ((f'"{schema}".dcim_oldmodel', 'Branch'), ('public.dcim_oldmodel', 'Main')):
                cursor.execute(f'CREATE TABLE {table} (id bigserial PRIMARY KEY, name varchar(100))')
                cursor.execute(f'INSERT INTO {table} (name) VALUES (%s)', [row])
        self.addCleanup(self._drop_public_table, 'dcim_oldmodel')

        def read_rows(apps, schema_editor):
            model = apps.get_model('dcim', 'OldModel')
            seen['rows'] = list(model.objects.values_list('name', flat=True))

        migration = migrations.Migration('9999_old', 'dcim')
        migration.operations = [
            migrations.RunPython(read_rows, migrations.RunPython.noop),
            migrations.DeleteModel(name='OldModel'),
        ]
        self._apply(migration, self._removed_model_state('OldModel'))

        self.assertEqual(seen['rows'], ['Branch'])
        self.assertFalse(self._table_exists(f'"{schema}".dcim_oldmodel'))
        self.assertTrue(self._table_exists('public.dcim_oldmodel'))

    def test_removed_model_absent_from_branch_is_not_migrated(self):
        # Created before the branch was provisioned but never copied into it; main has already dropped it
        migration = migrations.Migration('9999_absent', 'dcim')
        migration.operations = [migrations.DeleteModel(name='AbsentModel')]
        state = self._removed_model_state('AbsentModel')
        model = state.apps.get_model('dcim', 'AbsentModel')
        self.assertFalse(
            BranchAwareRouter().allow_migrate(
                self.branch.connection_name, 'dcim', model_name='absentmodel', model=model
            )
        )
        self._apply(migration, state)

    def test_removed_model_deleted_before_create_in_one_migration(self):
        # Each operation is decided on its own: the first delete has no table to drop
        schema = self.branch.schema_name
        migration = migrations.Migration('9999_reused', 'dcim')
        migration.operations = [
            migrations.DeleteModel(name='ReusedModel'),
            migrations.CreateModel(name='ReusedModel', fields=[('id', models.BigAutoField(primary_key=True))]),
            migrations.DeleteModel(name='ReusedModel'),
        ]
        self._apply(migration, self._removed_model_state('ReusedModel'))

        self.assertFalse(self._table_exists(f'"{schema}".dcim_reusedmodel'))

    def test_removed_model_renamed_before_use(self):
        schema = self.branch.schema_name
        seen = {}

        def read_rows(apps, schema_editor):
            model = apps.get_model('dcim', 'RenamedModel')
            model.objects.create(name='Row 1')
            seen['db'] = model.objects.db
            with self.connection.cursor() as cursor:
                cursor.execute(f'SELECT name FROM "{schema}".dcim_renamed_custom')
                seen['rows'] = cursor.fetchall()

        migration = migrations.Migration('9999_renamed', 'dcim')
        migration.operations = [
            migrations.CreateModel(
                name='OriginalModel',
                fields=[('id', models.BigAutoField(primary_key=True)), ('name', models.CharField(max_length=100))],
            ),
            migrations.RenameModel(old_name='OriginalModel', new_name='RenamedModel'),
            migrations.AlterModelTable(name='RenamedModel', table='dcim_renamed_custom'),
            migrations.RunPython(read_rows, migrations.RunPython.noop),
            migrations.DeleteModel(name='RenamedModel'),
        ]
        self._apply(migration, ProjectState())

        self.assertEqual(seen['db'], self.branch.connection_name)
        self.assertEqual(seen['rows'], [('Row 1',)])
        for table in ('dcim_originalmodel', 'dcim_renamedmodel', 'dcim_renamed_custom'):
            self.assertFalse(self._table_exists(f'"{schema}".{table}'))

    def test_removed_model_in_app_without_branchable_models_stays_on_main(self):
        # Writes from its data migrations would reach main's non-branchable tables, so it must fail there as before
        state = self._removed_model_state('OldModel')
        migrations.CreateModel(
            name='LegacyModel', fields=[('id', models.BigAutoField(primary_key=True))]
        ).state_forwards('core', state)
        router = BranchAwareRouter()
        legacy_model = state.apps.get_model('core', 'LegacyModel')
        with activate_branch(self.branch):
            self.assertIsNone(router.db_for_write(legacy_model))
            self.assertEqual(router.db_for_write(state.apps.get_model('dcim', 'OldModel')), self.branch.connection_name)
        self.assertFalse(
            router.allow_migrate(self.branch.connection_name, 'core', model_name='legacymodel', model=legacy_model)
        )

    def test_branch_migrate_drops_table_left_by_faked_delete(self):
        schema = self.branch.schema_name
        create = migrations.Migration('0005_create', 'dcim')
        create.operations = [
            migrations.CreateModel(name='GoneModel', fields=[('id', models.BigAutoField(primary_key=True))])
        ]
        delete = migrations.Migration('0006_delete', 'dcim')
        delete.operations = [migrations.DeleteModel(name='GoneModel')]
        self._migrate_branch([(create, False), (delete, False)], ProjectState(), fake={delete})

        self.assertFalse(self._table_exists(f'"{schema}".dcim_gonemodel'))

    def test_branch_migrate_removed_model_deleted_then_recreated(self):
        # The first delete must skip the absent table even though a later migration creates it again
        schema = self.branch.schema_name
        delete = migrations.Migration('0005_delete', 'dcim')
        delete.operations = [migrations.DeleteModel(name='ReusedModel')]
        create = migrations.Migration('0006_create', 'dcim')
        create.operations = [
            migrations.CreateModel(name='ReusedModel', fields=[('id', models.BigAutoField(primary_key=True))])
        ]
        delete_again = migrations.Migration('0008_delete', 'dcim')
        delete_again.operations = [migrations.DeleteModel(name='ReusedModel')]
        plan = [(delete, False), (create, False), (delete_again, False)]
        self._migrate_branch(plan, self._removed_model_state('ReusedModel'))

        self.assertFalse(self._table_exists(f'"{schema}".dcim_reusedmodel'))
        with self.connection.cursor() as cursor:
            cursor.execute(f'SELECT name FROM "{schema}".django_migrations ORDER BY name')
            self.assertEqual([row[0] for row in cursor.fetchall()], ['0005_delete', '0006_create', '0008_delete'])

    def test_migration_creating_removed_model_is_still_faked(self):
        # Running it would also run its RunPython/RunSQL against main's non-branchable tables
        alter = migrations.AlterField(model_name='job', name='name', field=models.CharField(max_length=200))
        create = migrations.CreateModel(name='GoneModel', fields=[('id', models.BigAutoField(primary_key=True))])
        migration = migrations.Migration('9999_gone', 'core')
        migration.operations = [create, alter, migrations.RunPython(migrations.RunPython.noop)]
        self.assertTrue(_fake_for_branch(migration))

    def _migrate_branch(self, plan, state, fake=()):
        """Run Branch.migrate() over the given plan, faking the migrations in fake."""
        self.branch.save(provision=False)
        # Keep the recorder from falling back to main's django_migrations via search_path
        with self.connection.cursor() as cursor:
            cursor.execute(
                f'CREATE TABLE "{self.branch.schema_name}".django_migrations '
                f'(LIKE public.django_migrations INCLUDING ALL)'
            )
        with (
            patch.object(MigrationExecutor, 'migration_plan', return_value=plan),
            patch.object(MigrationExecutor, '_create_project_state', return_value=state),
            patch('netbox_branching.models.branches._fake_for_branch', side_effect=lambda m: m in fake),
        ):
            self.branch.migrate(user=None)

    def _drop_public_table(self, table):
        with self.connection.cursor() as cursor:
            cursor.execute(f'DROP TABLE IF EXISTS public.{table}')
