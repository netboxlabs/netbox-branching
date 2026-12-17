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

from branching_test_plugin.models import BranchedRecordSite, GlobalRecord
from django.apps.registry import Apps
from django.db import models
from django.test import TestCase, override_settings

from core.models import ObjectType
from dcim.models import Site
from extras.models import Bookmark, ConfigContext
from netbox_branching.contextvars import active_branch
from netbox_branching.database import BranchAwareRouter
from netbox_branching.models import Branch
from netbox_branching.utilities import (
    DynamicSchemaDict,
    _get_tracked_branch_aliases,
    close_old_branch_connections,
    track_branch_connection,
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

    def _allow_migrate_model(self, model):
        """
        Ask the router about a model the way router.allow_migrate_model() does, which reads any answer but False
        (including None, for no opinion) as allowed.
        """
        meta = model._meta
        return self.router.allow_migrate('schema_branch_xxx', meta.app_label, meta.model_name, model=model) is not False

    def test_allow_migrate_live_models(self):
        """
        Asked about a live model class (as by a deletion), the router reports whether each branch holds its own copy
        of the model's table (#778), including the through tables of a branchable model's many-to-many fields, which
        have no ObjectType.
        """
        cases = (
            (Site, True),
            # Automatic through model of a branchable model's many-to-many field
            (ConfigContext.sites.through, True),
            # Explicit through model, not change-logged, of a branchable model's many-to-many field
            (BranchedRecordSite, True),
            (Bookmark, False),
            # Exempt from branching in testing/configuration.py, as are the through tables of its many-to-many fields
            (GlobalRecord, False),
            (GlobalRecord.tenants.through, False),
        )
        for model, expected in cases:
            with self.subTest(model=model._meta.label):
                self.assertIs(self._allow_migrate_model(model), expected)

    @staticmethod
    def _historical_model(app_label, name):
        """Return a stand-in for the historical model a migration passes from its project state."""
        return type(
            name,
            (models.Model,),
            {'__module__': '__fake__', 'Meta': type('Meta', (), {'app_label': app_label, 'apps': Apps()})},
        )

    def test_allow_migrate_historical_models(self):
        """
        A historical model (as a migration passes) is answered from the model's class in the app registry, so that
        migrating a branch creates the same tables a deletion in it expects, including an explicit through model.
        """
        cases = (
            (self._historical_model('dcim', 'Site'), True),
            (self._historical_model('branching_test_plugin', 'BranchedRecordSite'), True),
            (self._historical_model('extras', 'Bookmark'), False),
            (self._historical_model('branching_test_plugin', 'GlobalRecord'), False),
        )
        for model, expected in cases:
            with self.subTest(model=model._meta.label):
                self.assertIs(self._allow_migrate_model(model), expected)

    def test_allow_migrate_removed_model_uses_object_type(self):
        """A model which is no longer in the app registry is answered from its ObjectType."""
        ObjectType.objects.create(app_label='dcim', model='removedbranched', features=['branching'])
        ObjectType.objects.create(app_label='dcim', model='removedunbranched', features=[])
        self.assertIs(self._allow_migrate_model(self._historical_model('dcim', 'RemovedBranched')), True)
        self.assertIs(self._allow_migrate_model(self._historical_model('dcim', 'RemovedUnbranched')), False)
        self.assertIs(self._allow_migrate_model(self._historical_model('dcim', 'RemovedUnknown')), False)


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
