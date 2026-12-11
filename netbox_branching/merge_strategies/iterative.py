"""
Iterative merge strategy implementation.
"""

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS

from core.choices import ObjectChangeActionChoices
from netbox.context_managers import event_tracking

from ..error_report import annotate_validation_error
from ..utilities import UniqueValueReleaser, strip_counter_cache_fields, strip_schema_local_references
from .strategy import MergeStrategy

__all__ = ('IterativeMergeStrategy',)

# Rows fetched per query when copying created objects' private fields from the branch
PRIVATE_FIELDS_CHUNK_SIZE = 1000


class IterativeMergeStrategy(MergeStrategy):
    """
    Iterative merge strategy that applies/reverts changes one at a time in chronological order.
    """

    def merge(self, branch, changes, request, logger, user):
        """
        Apply changes iteratively in chronological order.
        """
        models = set()
        applied_pks_by_model = {}
        created_pks_by_model = {}

        # Unique values handed between objects within one request are freed first, as the source did
        changes = list(changes)
        releaser = UniqueValueReleaser(changes, per_request=True)
        for index, change in enumerate(changes):
            model_class = change.changed_object_type.model_class()
            models.add(model_class)
            if change.action != ObjectChangeActionChoices.ACTION_DELETE:
                applied_pks_by_model.setdefault(model_class, []).append(change.changed_object_id)
            if change.action == ObjectChangeActionChoices.ACTION_CREATE:
                created_pks_by_model.setdefault(model_class, {})[change.changed_object_id] = None
            releaser.release(index, change, DEFAULT_DB_ALIAS, logger)
            with event_tracking(request):
                request.id = change.request_id
                request.user = change.user
                try:
                    change.apply(branch, using=DEFAULT_DB_ALIAS, logger=logger)
                except ValidationError as e:
                    annotate_validation_error(e, model_class, change.changed_object_id, change.changed_object_type_id)
                    raise

        # Run outside event_tracking(): these reconcile derived state, and are not themselves changes
        self._copy_private_fields(branch, created_pks_by_model, logger)
        self._update_dependent_objects(applied_pks_by_model, logger)

        self._clean(models)

    @staticmethod
    def _copy_private_fields(branch, pks_by_model, logger):
        """
        Copy each created object's private (underscore-prefixed) fields from its row in the branch once every change
        has been applied. These hold derived state, often kept by database triggers which log no change, so the logged
        create can be stale. Copying after the replay lets them reference objects created later in it.
        """
        for model, pks in pks_by_model.items():
            private = {field.name: None for field in model._meta.concrete_fields if field.name.startswith('_')}
            names = strip_counter_cache_fields(model, strip_schema_local_references(model, private))
            fields = [model._meta.get_field(name).attname for name in names]
            if not fields:
                continue
            main = model._base_manager.using(DEFAULT_DB_ALIAS)
            source = model._base_manager.using(branch.connection_name)
            pks = list(pks)
            for i in range(0, len(pks), PRIVATE_FIELDS_CHUNK_SIZE):
                chunk = pks[i : i + PRIVATE_FIELDS_CHUNK_SIZE]
                current = {row['pk']: row for row in main.filter(pk__in=chunk).values('pk', *fields)}
                for row in source.filter(pk__in=chunk).values('pk', *fields):
                    if row['pk'] in current and current[row['pk']] != row:
                        logger.debug(f'Copying private fields of {model._meta.verbose_name} {row["pk"]} from branch')
                        main.filter(pk=row.pop('pk')).update(**row)

    def revert(self, branch, changes, request, logger, user):
        """
        Undo changes iteratively (one at a time) in reverse chronological order.
        """
        models = set()
        restored_pks_by_model = {}

        # Undo each change from the Branch
        changes = list(changes)
        releaser = UniqueValueReleaser(changes, reverse=True, per_request=True)
        for index, change in enumerate(changes):
            model_class = change.changed_object_type.model_class()
            models.add(model_class)
            if change.action != ObjectChangeActionChoices.ACTION_CREATE:
                restored_pks_by_model.setdefault(model_class, []).append(change.changed_object_id)
            releaser.release(index, change, DEFAULT_DB_ALIAS, logger)
            with event_tracking(request):
                request.id = change.request_id
                request.user = change.user
                change.undo(branch, logger=logger)

        # Run outside event_tracking(): this reconciles derived state, and is not itself a change
        self._update_dependent_objects(restored_pks_by_model, logger)

        # Perform cleanup tasks
        self._clean(models)
