from django.db import connection, migrations

from netbox_branching.choices import BranchStatusChoices
from netbox_branching.migrations._utilities import get_schema_config


def copy_table(apps, schema_editor):
    """
    Create a copy of the extras_tag_object_types table in each active branch.
    """
    Branch = apps.get_model('netbox_branching', 'Branch')

    table = 'extras_tag_object_types'
    schema_prefix = get_schema_config('schema_prefix')

    with connection.cursor() as cursor:
        main_table = f'public.{table}'

        for branch in Branch.objects.filter(status=BranchStatusChoices.READY):
            print(f'\n    Copying {table} for branch {branch.name} ({branch.schema_id})... ', end='')
            schema_name = f'{schema_prefix}{branch.schema_id}'
            schema_table = f'{schema_name}.{table}'

            # Abort if the table already exists (somehow)
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM pg_tables WHERE schemaname=%s AND tablename=%s)",
                [schema_name, table]
            )
            if cursor.fetchone()[0]:
                print('Skipping; table already exists.', end='')
                continue

            # Copy the extras_tag_object_types table to the branch schema
            cursor.execute(f"CREATE TABLE {schema_table} ( LIKE {main_table} INCLUDING INDEXES )")

            # Copy table data
            cursor.execute(f"INSERT INTO {schema_table} SELECT * FROM {main_table}")

            # Set the default value for the ID column to the sequence associated with the source table
            cursor.execute(
                f"ALTER TABLE {schema_table} ALTER COLUMN id SET DEFAULT nextval('extras_tag_object_types_id_seq')"
            )

            # Copied index names follow the column name, which extras.0131 renames to contenttype_id
            cursor.execute(
                "SELECT EXISTS (SELECT 1 FROM information_schema.columns "
                "WHERE table_schema=%s AND table_name=%s AND column_name='contenttype_id')",
                [schema_name, table]
            )
            column = 'contenttype_id' if cursor.fetchone()[0] else 'objecttype_id'

            # Rename indexes
            cursor.execute(
                f"ALTER INDEX {schema_name}.extras_tag_object_types_{column}_idx "
                f"RENAME TO extras_tag_object_types_contenttype_id_c1b220c3"
            )
            cursor.execute(
                f"ALTER INDEX {schema_name}.extras_tag_object_types_tag_id_idx "
                f"RENAME TO extras_tag_object_types_tag_id_2e1aab29"
            )
            cursor.execute(
                f"ALTER INDEX {schema_name}.extras_tag_object_types_tag_id_{column}_key "
                f"RENAME TO extras_tag_object_types_tag_id_contenttype_id_2ff9910c_uniq"
            )

            # If main has applied extras.0131 but the branch has not, restore the column name the branch expects
            cursor.execute(
                f"SELECT EXISTS (SELECT 1 FROM {schema_name}.django_migrations "
                f"WHERE app='extras' AND name='0131_concrete_objecttype')"
            )
            if column == 'contenttype_id' and not cursor.fetchone()[0]:
                cursor.execute(f"ALTER TABLE {schema_table} RENAME COLUMN contenttype_id TO objecttype_id")

            print('Success.', end='')

    print('\n ', end='')  # Padding for final "OK"


class Migration(migrations.Migration):

    dependencies = [
        ('netbox_branching', '0005_branch_applied_migrations'),
    ]

    operations = [
        migrations.RunPython(
            code=copy_table,
            reverse_code=migrations.RunPython.noop
        ),
    ]
