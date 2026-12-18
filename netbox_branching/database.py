import warnings

from django.db import DEFAULT_DB_ALIAS

from netbox.registry import registry

from .backends import get_branching_backend
from .contextvars import active_branch
from .utilities import supports_branching

OBJECTCHANGE_LABEL = 'core.ObjectChange'

__all__ = ('BranchAwareRouter',)


class BranchAwareRouter:
    """
    A Django database router that returns the appropriate connection for the
    active branch (if any). The connection alias and the set of models routed to
    it are both determined by the configured branching backend.
    """

    @property
    def backend(self):
        return get_branching_backend()

    def _get_connection(self, branch):
        # Branch.connection_name is a cached_property wrapping this same backend call, so
        # going through it asks the backend once per Branch instance rather than once per
        # query -- and get_connection_alias() is permitted to hit the database.
        return branch.connection_name

    def _get_db(self, model, **hints):
        # Warn & exit if branching support has not yet been initialized
        if 'branching' not in registry['model_features']:
            warnings.warn(f'Routing database query for {model} before branching support is initialized.')
            return None

        # Return the connection for the active branch (if any), provided the backend
        # routes this model to the branch rather than to main
        if branch := active_branch.get():
            if not self.backend.routes_model(model, branch):
                return self._get_main(model, **hints)
            return self._get_connection(branch)
        return self._get_main(model, **hints)

    def _get_main(self, model, instance=None, **hints):
        # With no opinion from a router, Django follows the related object's own database.
        # For one loaded from a branch that is the branch's connection, which only reaches
        # main's rows for a model no branch holds if the backend happens to fall through.
        db = getattr(getattr(instance, '_state', None), 'db', None)
        if db is None or not self.backend.owns_connection_alias(db) or self._held_by_branches(model):
            return None
        return DEFAULT_DB_ALIAS

    @staticmethod
    def _held_by_branches(model):
        """
        Whether branches hold their own rows for the model: a branched model, the changelog,
        or the many-to-many table of a branched model.
        """
        if supports_branching(model) or model._meta.label == OBJECTCHANGE_LABEL:
            return True
        related = {field.related_model for field in model._meta.fields if field.related_model}
        return any(
            m2m.remote_field.through is model
            for owner in related
            if not isinstance(owner, str) and supports_branching(owner)
            for m2m in owner._meta.local_many_to_many
        )

    def db_for_read(self, model, **hints):

        # Always use the active branch (if any) when retrieving changelog records
        if model._meta.label == OBJECTCHANGE_LABEL:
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
        # This router has no opinion on non-branch connections — nor on anything at all when
        # the plugin is disabled, since DATABASE_ROUTERS is host configuration that outlives
        # PLUGINS.
        backend = get_branching_backend(required=False)
        if backend is None or not backend.owns_connection_alias(db):
            return None

        # Which migrations may be applied within a branch depends on what the branch's
        # dataset actually contains, which is the backend's business.
        return backend.allow_migrate(db, app_label, model_name=model_name, **hints)
