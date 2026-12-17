import warnings

from django.apps import apps
from django.db import DEFAULT_DB_ALIAS

from netbox.registry import registry

from .contextvars import active_branch
from .utilities import model_has_branch_table, supports_branching

__all__ = ('BranchAwareRouter',)


def _model_is_live(model):
    """
    Return True if the model is the class in the app registry, rather than a historical model from a migration's state.
    """
    if model is None:
        return False
    try:
        return apps.get_registered_model(model._meta.app_label, model._meta.model_name) is model
    except LookupError:
        return False


class BranchAwareRouter:
    """
    A Django database router that returns the appropriate connection/schema for
    the active branch (if any).
    """

    connection_prefix = 'schema_'

    def _get_connection(self, branch):
        return f'{self.connection_prefix}{branch.schema_name}'

    def _get_db(self, model, **hints):
        # Warn & exit if branching support has not yet been initialized
        if 'branching' not in registry['model_features']:
            warnings.warn(f'Routing database query for {model} before branching support is initialized.')
            return None

        # Bail if the model does not support branching
        if not supports_branching(model):
            return None

        # Return the schema for the active branch (if any)
        if branch := active_branch.get():
            return self._get_connection(branch)
        return None

    def db_for_read(self, model, **hints):

        # Always use the active branch (if any) when retrieving changelog records
        if model._meta.label == 'core.ObjectChange':
            if branch := active_branch.get():
                return self._get_connection(branch)
            return None

        return self._get_db(model, **hints)

    def db_for_write(self, model, **hints):
        return self._get_db(model, **hints)

    def allow_relation(self, obj1, obj2, **hints):
        # Permit relations from the branch schema to the main schema
        return True

    def allow_migrate(self, db, app_label, model_name=None, **hints):
        # This router has no opinion on non-branch connections
        if not db.startswith(self.connection_prefix):
            return None

        # Disallow migrations for models from the plugin itself within a branch
        if app_label == 'netbox_branching':
            return False

        # Disallow migrations for models which don't support branching
        if model_name:
            # Permit migrations for the ObjectChange model
            if app_label == 'core' and model_name == 'objectchange':
                return True

            # Asked about a live model class (as by a deletion, which keeps its referential actions to the tables of
            # this database), rather than by a migration (which passes a historical model, if any), answer from the
            # model itself. Unlike the ObjectType check below, this also covers the through models of a branchable
            # model's many-to-many fields, which have no ObjectType but are copied into each branch.
            if _model_is_live(model := hints.get('model')):
                return model_has_branch_table(model)

            from core.models import ObjectType

            if (
                not ObjectType.objects.using(DEFAULT_DB_ALIAS)
                .filter(
                    app_label=app_label,
                    model=model_name,
                    features__contains=['branching'],
                )
                .exists()
            ):
                return False
        return None
