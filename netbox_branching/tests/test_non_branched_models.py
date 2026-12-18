"""
Rows that non-branched models gain in main after a branch was provisioned.

A branched table may point at a non-branched one: an object's owner, the user behind a
change, a data file. Main keeps changing those tables while a branch is open, and whatever
the backend holds of them inside the branch must not get in the way. These tests find the
relations from the models and run on every backend.
"""

import uuid

from django.apps import apps
from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.db import DEFAULT_DB_ALIAS, connections
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone

from core.models import DataFile, DataSource, ObjectChange, ObjectType
from dcim.models import Site
from extras.models import ConfigTemplate, JournalEntry, Tag
from netbox.context_managers import event_tracking
from netbox.registry import registry
from netbox_branching.backends import get_branching_backend
from netbox_branching.constants import PLUGIN_NAME
from netbox_branching.tests.utils import FastTeardownTransactionTestCase, provision_branch
from netbox_branching.utilities import activate_branch, supports_branching
from users.models import Owner

User = get_user_model()

# One row per non-branched model that a branched model points at.
LATE_ROWS = {
    'users.User': lambda: User.objects.create_user(username='late-user'),
    'users.Owner': lambda: Owner.objects.create(name='Late Owner'),
    'core.DataSource': lambda: DataSource.objects.create(name='Late Source', type='local', source_url='/late'),
    'core.DataFile': lambda: DataFile.objects.create(
        source=DataSource.objects.get(name='Late Source'),
        path='late.txt',
        last_updated=timezone.now(),
        size=0,
        hash='0' * 64,
        data=b'',
    ),
    'contenttypes.ContentType': lambda: ObjectType.objects.create(app_label=PLUGIN_NAME, model='latemodel'),
}


def non_branched_targets():
    """
    Map each non-branched model that a branched model points at, by foreign key or
    many-to-many, to the fields that point at it. Other plugins' models are left out.
    """
    other_plugins = set(registry['plugins']['installed']) - {PLUGIN_NAME}
    models = [
        model
        for model in apps.get_models(include_auto_created=True)
        if not model._meta.proxy and model._meta.app_config.name not in other_plugins
    ]
    branched = {get_branching_backend().objectchange_table}
    for model in models:
        if supports_branching(model):
            branched.add(model._meta.db_table)
            branched.update(field.remote_field.through._meta.db_table for field in model._meta.local_many_to_many)

    targets = {}
    for model in models:
        if model._meta.db_table not in branched:
            continue
        for field in (*model._meta.local_fields, *model._meta.local_many_to_many):
            target = field.related_model
            if target is None or target._meta.concrete_model._meta.db_table in branched:
                continue
            targets.setdefault(target._meta.concrete_model, []).append(field)
    return targets


class NonBranchedModelsTestCase(FastTeardownTransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        self.user = User.objects.create_user(username='testuser')
        self.branch = provision_branch(user=self.user)
        self.alias = self.branch.connection_name
        # Everything below reaches main only after the branch exists.
        self.late = {label: create() for label, create in LATE_ROWS.items()}
        self.late_user = self.late['users.User']
        self.late_owner = self.late['users.Owner']
        self.late_type = self.late['contenttypes.ContentType']

    def request(self, user):
        request = RequestFactory().get(reverse('home'))
        request.id = uuid.uuid4()
        request.user = user
        return request


class NonBranchedReferencesTestCase(NonBranchedModelsTestCase):
    """A branch can refer to a row main gained after the branch was provisioned."""

    def test_every_referenced_model_is_covered(self):
        """Fails when a branched model starts pointing at a non-branched model LATE_ROWS lacks."""
        targets = {model._meta.label for model in non_branched_targets()}
        self.assertEqual(targets - set(LATE_ROWS), set(), 'Add a row for these models to LATE_ROWS')

    def test_no_constraint_in_the_branch_rejects_a_row_main_gained(self):
        """
        Wherever the branch enforces a foreign key from a branched table to a non-branched
        one, the table it checks against has the row main gained.
        """
        targets = non_branched_targets()
        late_pks = {model._meta.db_table: (model._meta.pk.column, self.late[model._meta.label].pk) for model in targets}
        referencing = sorted({field.model._meta.db_table for fields in targets.values() for field in fields})
        connection = connections[self.alias]
        with connection.cursor() as cursor:
            cursor.execute(
                """
                SELECT con.conrelid::regclass::text, con.conname, target.relname, con.confrelid::regclass::text
                FROM pg_constraint con
                JOIN pg_class source ON source.oid = con.conrelid
                JOIN pg_class target ON target.oid = con.confrelid
                WHERE con.contype = 'f'
                  AND source.relnamespace = current_schema()::regnamespace
                  AND source.relname = ANY(%s)
                  AND target.relname = ANY(%s)
                """,
                [referencing, sorted(late_pks)],
            )
            for table, constraint, target, checked in cursor.fetchall():
                column, pk = late_pks[target]
                cursor.execute(f'SELECT 1 FROM {checked} WHERE {connection.ops.quote_name(column)} = %s', [pk])
                self.assertIsNotNone(cursor.fetchone(), f'{constraint} on {table} would reject {target} {pk}')

    def test_object_created_in_branch_refers_to_late_rows(self):
        with activate_branch(self.branch):
            site = Site.objects.create(name='Branch Site', slug='branch-site', owner=self.late_owner)
            journal = JournalEntry.objects.create(assigned_object=site, created_by=self.late_user, comments='Note')
            template = ConfigTemplate.objects.create(
                name='Branch Template',
                template_code='x',
                data_source=self.late['core.DataSource'],
                data_file=self.late['core.DataFile'],
            )
            tag = Tag.objects.create(name='Branch Tag', slug='branch-tag')
            tag.object_types.add(self.late_type)

            self.assertEqual(Site.objects.get(pk=site.pk).owner, self.late_owner)
            self.assertEqual(JournalEntry.objects.get(pk=journal.pk).created_by, self.late_user)
            template = ConfigTemplate.objects.get(pk=template.pk)
            self.assertEqual(template.data_source, self.late['core.DataSource'])
            self.assertEqual(template.data_file, self.late['core.DataFile'])
            self.assertEqual(
                list(
                    Tag.object_types.through.objects.using(self.alias)
                    .filter(tag=tag)
                    .values_list(Tag.object_types.field.m2m_reverse_name(), flat=True)
                ),
                [self.late_type.pk],
            )

    def test_object_updated_in_branch_refers_to_late_row(self):
        with event_tracking(self.request(self.user)):
            site = Site.objects.create(name='Main Site', slug='main-site')
        self.branch.sync(user=self.user, commit=True)

        with activate_branch(self.branch):
            Site.objects.filter(pk=site.pk).update(owner=self.late_owner)
            self.assertEqual(Site.objects.get(pk=site.pk).owner_id, self.late_owner.pk)

    def test_change_by_late_user_is_recorded(self):
        with activate_branch(self.branch), event_tracking(self.request(self.late_user)):
            site = Site.objects.create(name='Branch Site', slug='branch-site')

        changes = ObjectChange.objects.using(self.alias).filter(changed_object_id=site.pk)
        self.assertEqual([change.user_id for change in changes], [self.late_user.pk])

    def test_merge_carries_references_into_main(self):
        with activate_branch(self.branch), event_tracking(self.request(self.late_user)):
            site = Site.objects.create(name='Branch Site', slug='branch-site', owner=self.late_owner)

        self.branch.merge(user=self.user, commit=True)

        self.assertEqual(Site.objects.get(pk=site.pk).owner, self.late_owner)

    def test_write_to_non_branched_model_in_branch_lands_in_main(self):
        with activate_branch(self.branch):
            owner = Owner.objects.create(name='Created With Branch Active')

        self.assertEqual(owner._state.db, DEFAULT_DB_ALIAS)
        self.assertTrue(Owner.objects.using(DEFAULT_DB_ALIAS).filter(pk=owner.pk).exists())


class NonBranchedReadsTestCase(NonBranchedModelsTestCase):
    """
    A query on the branch connection that reaches a non-branched table sees what main has.

    Stricter than the backend contract, which lets a backend holding a point-in-time copy
    of these tables show stale data: such a backend fails here.
    """

    def test_late_rows_are_visible_on_the_branch_connection(self):
        for label, row in self.late.items():
            with self.subTest(model=label):
                self.assertTrue(type(row)._base_manager.using(self.alias).filter(pk=row.pk).exists())

    def test_filter_and_order_across_a_late_row(self):
        with activate_branch(self.branch):
            Site.objects.create(name='Unowned Site', slug='unowned-site')
            site = Site.objects.create(name='Owned Site', slug='owned-site', owner=self.late_owner)

            self.assertEqual(list(Site.objects.filter(owner__name='Late Owner')), [site])
            self.assertEqual(Site.objects.select_related('owner').get(pk=site.pk).owner, self.late_owner)
            self.assertEqual(Site.objects.order_by('owner__name').first(), site)

    def test_rename_in_main_is_seen_in_branch(self):
        with activate_branch(self.branch):
            site = Site.objects.create(name='Owned Site', slug='owned-site', owner=self.late_owner)
        Owner.objects.filter(pk=self.late_owner.pk).update(name='Renamed Owner')

        with activate_branch(self.branch):
            self.assertEqual(list(Site.objects.filter(owner__name='Renamed Owner')), [site])
            self.assertFalse(Site.objects.filter(owner__name='Late Owner').exists())

    def test_change_log_filters_by_late_user(self):
        with activate_branch(self.branch), event_tracking(self.request(self.late_user)):
            site = Site.objects.create(name='Branch Site', slug='branch-site')

        changes = ObjectChange.objects.using(self.alias).filter(user__username='late-user')
        self.assertEqual([change.changed_object_id for change in changes], [site.pk])

    def test_many_to_many_reads_a_late_object_type(self):
        with activate_branch(self.branch):
            tag = Tag.objects.create(name='Branch Tag', slug='branch-tag')
            tag.object_types.add(self.late_type)

            self.assertEqual([object_type.pk for object_type in tag.object_types.all()], [self.late_type.pk])
            self.assertEqual(list(Tag.objects.filter(object_types=self.late_type.pk)), [tag])

    def test_generic_relation_resolves_a_late_content_type(self):
        with activate_branch(self.branch):
            site = Site.objects.create(name='Branch Site', slug='branch-site')
            journal = JournalEntry.objects.create(assigned_object=site, comments='Note')
            JournalEntry.objects.filter(pk=journal.pk).update(assigned_object_type=self.late_type.pk)

            journal = JournalEntry.objects.get(pk=journal.pk)
            self.assertEqual(journal.assigned_object_type, ContentType.objects.get(pk=self.late_type.pk))
