from django.apps.registry import Apps
from django.contrib.auth import get_user_model
from django.db import DEFAULT_DB_ALIAS, connection, connections, models, transaction

from dcim.models import Site
from netbox_branching.backends import get_branching_backend
from netbox_branching.pk_allocation import allocate_branch_pks
from netbox_branching.tests.utils import FastTeardownTransactionTestCase, provision_branch
from netbox_branching.utilities import activate_branch

User = get_user_model()


def table_model(db_table):
    """A model for `db_table`, kept out of the app registry."""

    class Meta:
        app_label = 'netbox_branching'
        apps = Apps()

    Meta.db_table = db_table
    return type('TableModel', (models.Model,), {'__module__': __name__, 'Meta': Meta})


def main_sequence_value(table):
    """The last value main's sequence for `table` handed out."""
    with connection.cursor() as cursor:
        cursor.execute("SELECT pg_sequence_last_value(pg_get_serial_sequence(%s, 'id')::regclass)", [table])
        return cursor.fetchone()[0]


class PrimaryKeyAllocationTestCase(FastTeardownTransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        self.user = User.objects.create_user(username='testuser')
        self.branch = provision_branch(user=self.user)
        self.backend = get_branching_backend()
        self.alias = self.branch.connection_name

    def test_writes_to_main_are_left_to_the_database(self):
        with self.assertNumQueries(0):
            self.assertIsNone(allocate_branch_pks(Site, 1, DEFAULT_DB_ALIAS))
            self.assertIsNone(allocate_branch_pks(Site, 1, None))

    def test_keys_are_drawn_from_mains_sequence(self):
        Site.objects.create(name='Main Site', slug='main-site')
        before = main_sequence_value('dcim_site')

        pks = allocate_branch_pks(Site, 3, self.alias)

        self.assertEqual(pks, [before + 1, before + 2, before + 3])
        self.assertEqual(main_sequence_value('dcim_site'), before + 3)

    def test_table_gained_after_provisioning_takes_mains_keys(self):
        """
        A table the branch created for itself, as a sync or a migration does for a table main
        has gained, numbers from its own sequence by default. Objects created in it must
        still take main's keys.
        """
        Site.objects.create(name='Main Site', slug='main-site')
        with connections[self.alias].cursor() as cursor:
            cursor.execute('SELECT quote_ident(current_schema())')
            schema = cursor.fetchone()[0]
            cursor.execute(f'CREATE SEQUENCE {schema}.late_site_id_seq')
            cursor.execute(f'ALTER TABLE {schema}.dcim_site ALTER COLUMN id DROP IDENTITY IF EXISTS')
            cursor.execute(
                f'ALTER TABLE {schema}.dcim_site ALTER COLUMN id SET DEFAULT nextval(%s)',
                [f'{schema}.late_site_id_seq'],
            )
        before = main_sequence_value('dcim_site')

        with activate_branch(self.branch):
            site = Site.objects.create(name='Branch Site', slug='branch-site')

        self.assertEqual(site.pk, before + 1)
        self.assertEqual(main_sequence_value('dcim_site'), before + 1)
        with connections[self.alias].cursor() as cursor:
            cursor.execute(f'SELECT is_called FROM {schema}.late_site_id_seq')
            self.assertFalse(cursor.fetchone()[0])

    def test_table_main_lacks_is_left_to_the_branch(self):
        model = table_model('netbox_branching_no_such_table')
        # Looking for the table must not fail main's open transaction
        with transaction.atomic():
            self.assertIsNone(self.backend.allocate_pks(model, 2, self.alias))
            self.assertTrue(Site.objects.count() >= 0)

    def test_exempt_table_is_left_to_the_branch(self):
        model = table_model('django_migrations')
        with self.assertNumQueries(0):
            self.assertIsNone(self.backend.allocate_pks(model, 1, self.alias))
