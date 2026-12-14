"""
Iterative merge strategy implementation.
"""

from collections import defaultdict

from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS

from core.choices import ObjectChangeActionChoices
from netbox.context_managers import event_tracking

from ..error_report import annotate_validation_error
from ..utilities import UniqueValueReleaser, get_private_field_data
from .strategy import MergeStrategy

__all__ = ('IterativeMergeStrategy',)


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

        # Unique values handed between objects within one request are freed first, as the source did
        changes = list(changes)
        self._refresh_private_fields(branch, changes)
        releaser = UniqueValueReleaser(changes, per_request=True)
        for index, change in enumerate(changes):
            model_class = change.changed_object_type.model_class()
            models.add(model_class)
            if change.action != ObjectChangeActionChoices.ACTION_DELETE:
                applied_pks_by_model.setdefault(model_class, []).append(change.changed_object_id)
            releaser.release(index, change, DEFAULT_DB_ALIAS, logger)
            with event_tracking(request):
                request.id = change.request_id
                request.user = change.user
                try:
                    change.apply(branch, using=DEFAULT_DB_ALIAS, logger=logger)
                except ValidationError as e:
                    annotate_validation_error(e, model_class, change.changed_object_id, change.changed_object_type_id)
                    raise

        # Run outside event_tracking(): this reconciles derived state, and is not itself a change
        self._update_dependent_objects(applied_pks_by_model, logger)

        self._clean(models)

    @staticmethod
    def _refresh_private_fields(branch, changes):
        """
        Take each CREATE's logged private fields from its current row in the branch, before the destination's own
        signals recompute them. FKs to objects main lacks keep their logged value; replaying that object refreshes them.
        """
        creates = defaultdict(dict)
        for change in changes:
            if change.action == ObjectChangeActionChoices.ACTION_CREATE:
                creates[change.changed_object_type.model_class()][change.changed_object_id] = change

        for model, changes_by_pk in creates.items():
            rows = get_private_field_data(model, branch.connection_name, changes_by_pk)
            for field in model._meta.concrete_fields:
                if not (field.many_to_one and field.name.startswith('_')):
                    continue
                targets = {row[field.name] for row in rows.values() if row.get(field.name) is not None}
                if not targets:
                    continue
                existing = set(
                    field.related_model._base_manager.using(DEFAULT_DB_ALIAS)
                    .filter(pk__in=targets)
                    .values_list('pk', flat=True)
                )
                for row in rows.values():
                    if row.get(field.name) is not None and row[field.name] not in existing:
                        del row[field.name]
            for pk, values in rows.items():
                change = changes_by_pk[pk]
                data = change.postchange_data
                change.postchange_data = {**data, **{name: value for name, value in values.items() if name in data}}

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
