import logging
from collections import defaultdict
from functools import cached_property

from django.contrib.contenttypes.fields import GenericForeignKey
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ValidationError
from django.db import DEFAULT_DB_ALIAS, models
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _
from mptt.models import MPTTModel

from core.choices import ObjectChangeActionChoices
from core.models import ObjectChange as ObjectChange_
from netbox_branching.choices import BranchStatusChoices
from netbox_branching.utilities import (
    clear_mptt_fields,
    diff_for_merge,
    full_clean_with_file_check,
    resolve_objectchange_field_migration,
    strip_counter_cache_fields,
    strip_schema_local_references,
    update_object,
)
from utilities.querysets import RestrictedQuerySet
from utilities.serialization import deserialize_object

__all__ = (
    'AppliedChange',
    'ChangeDiff',
    'ObjectChange',
)


def _populate_pre_save_fields(instance, data, time, using=None, modified=None):
    """
    Set the fields which rely on pre_save() on a replayed INSERT: the recorded value, else `time`, else pre_save().
    Pass `using` once the row is saved to also write them to it with update(); a missing value is never nulled.
    `modified` dates the auto_now fields in place of their recorded value.
    pre_save() is only called on empty fields whose class overrides it; a malformed recorded timestamp falls back to
    `time`.
    """
    data = data or {}
    values = {}
    for field in instance._meta.concrete_fields:
        # Reading a generated field on an unsaved instance queries for a row which does not exist yet
        if field.generated:
            continue
        current = getattr(instance, field.attname)
        if modified and getattr(field, 'auto_now', False):
            value = field.to_python(modified)
        elif getattr(field, 'auto_now', False) or getattr(field, 'auto_now_add', False):
            try:
                value = field.to_python(data.get(field.name) or time)
            except ValidationError:
                value = field.to_python(time)
        elif current in field.empty_values and type(field).pre_save is not models.Field.pre_save:
            value = field.pre_save(instance, add=True)
        else:
            continue
        if value not in field.empty_values and value != current:
            values[field.attname] = value
    if values and using is not None:
        type(instance)._base_manager.using(using).filter(pk=instance.pk).update(**values)
    for attname, value in values.items():
        setattr(instance, attname, value)


class ObjectChange(ObjectChange_):
    """
    Proxy model for NetBox's ObjectChange.
    """

    # Set by the squash strategy, see get_merge_data()
    replay_fields = ()
    # Set by the merge strategies: fields left to main, see ChangeDiff.get_superseded_fields()
    skip_fields = ()
    # Set by UniqueValueReleaser: {field name: value} NULLed in the row before this change replays
    released_values = None

    class Meta:
        proxy = True

    def migrate(self, branch, revert=False):
        """
        Run all applicable change data migrators for the given Branch, in sequence. This ensures that changes made prior
        to the application of a database migration can be successfully applied to (or reverted from) the main schema.
        """
        object_type = '.'.join(self.changed_object_type.natural_key())
        for migrator in branch.migrators.get(object_type, []):
            migrator(self, revert)

    def get_merge_data(self, reverse=False):
        """
        Build a deletion-aware partial-update payload for replaying this change's UPDATE
        onto another schema. By default the payload transforms the pre-change state into
        the post-change state (used by ``apply()``); with ``reverse=True`` it goes the
        other way (post -> pre), used by ``undo()``.

        This is intentionally separate from ``diff()``: ``diff()`` is display-oriented
        (rendered in the change-log tables) and represents a removed key as ``None``,
        whereas merging needs to drop removed nested JSON keys entirely. ``diff_for_merge``
        tracks those removals with the ``DELETED`` sentinel so ``update_object`` can apply
        them rather than leave stale ``None`` values behind. (#588, #592)

        Fields in ``replay_fields`` are written from the target snapshot even when net unchanged, since a side effect
        replayed earlier may have reset them; dicts are left to the nested diff to preserve sibling keys. (#688)
        Counter cache fields are dropped; the destination's counter signals maintain them.
        Fields in ``skip_fields`` are dropped too, unless UniqueValueReleaser NULLed them in the destination.
        """
        source, target = self.prechange_data_clean, self.postchange_data_clean
        if reverse:
            source, target = target, source
        data = diff_for_merge(source, target)
        for field in self.replay_fields:
            if field not in data and field in target and not isinstance(target[field], dict):
                data[field] = target[field]
        if skip := set(self.skip_fields) - set(self.released_values or ()):
            data = {k: v for k, v in data.items() if k not in skip}
        return strip_counter_cache_fields(self.changed_object_type.model_class(), data)

    def _get_update_data(self, logger, reverse=False):
        """
        Return get_merge_data(), or None if skip_fields left nothing to write, so the object isn't saved unchanged.
        """
        data = self.get_merge_data(reverse=reverse)
        if data or self.released_values or not self.skip_fields:
            return data
        logger.debug(f'Skipping change {self.pk}: main has since changed every field it sets')
        return None

    def apply(self, branch, using=DEFAULT_DB_ALIAS, logger=None, skip_missing=False):
        """
        Apply the change using the specified database connection.
        """
        logger = logger or logging.getLogger('netbox_branching.models.ObjectChange.apply')
        model = self.changed_object_type.model_class()
        logger.info(f'Applying change {self.pk} using {using} ({self})')

        # Run data migrators
        self.migrate(branch)

        # Creating a new object
        if self.action == ObjectChangeActionChoices.ACTION_CREATE:
            # Rows of schema-local models are rebuilt in the destination, so the source's IDs are meaningless there.
            # UPDATE and restore replay *_clean data, which drops private fields such as _path; only CREATE needs this.
            data = strip_counter_cache_fields(model, strip_schema_local_references(model, self.postchange_data))
            if hasattr(model, 'deserialize_object'):
                instance = model.deserialize_object(data, pk=self.changed_object_id)
            else:
                instance = deserialize_object(model, data, pk=self.changed_object_id)
            full_clean_with_file_check(instance.object, logger)

            # A merge changes the row in main now; a sync copies a row which main has already dated
            time = self.time or timezone.now()
            modified = timezone.now() if using == DEFAULT_DB_ALIAS else None

            # For MPTT models, clear the tree fields and bypass the raw save path so
            # MPTT recomputes them against the local tree state. The values captured in
            # postchange_data come from the source schema, where MPTT may have renumbered
            # other rows (e.g. due to order_insertion_by) — those side-effects aren't in
            # the changelog, so reusing the source's tree fields would leave the
            # destination tree inconsistent and break later parent updates. (#531)
            #
            # force_insert is required because the deserialized instance carries a preset
            # PK. Without it, MPTT's _is_saved() can report the node as already existing
            # (e.g. ModuleBay's save() repopulates tree_id, so tree_id is no longer None)
            # and route it through the "move existing node" path, which forces an UPDATE
            # with update_fields that matches zero rows and raises NotUpdated. Applying a
            # CREATE change is always an INSERT, so force_insert is correct here. (#610)
            if isinstance(instance.object, MPTTModel):
                clear_mptt_fields(instance.object)
                instance.object.save(using=using, force_insert=True)
                for accessor_name, object_list in (instance.m2m_data or {}).items():
                    getattr(instance.object, accessor_name).set(object_list)
                # A real save() re-dates the object, so correct the saved row
                _populate_pre_save_fields(instance.object, data, time, using, modified=modified)
            else:
                # The raw save skips pre_save() and writes attribute values as-is, so set them first
                _populate_pre_save_fields(instance.object, data, time, modified=modified)
                instance.save(using=using)

        # Modifying an object
        elif self.action == ObjectChangeActionChoices.ACTION_UPDATE:
            try:
                instance = model.objects.using(using).get(pk=self.changed_object_id)
                logger.debug(f'Updating {model._meta.verbose_name} {instance}')
                # Use a deletion-aware payload (pre -> post) rather than diff()['post'],
                # which cannot represent removed nested JSON keys. (#592)
                if (data := self._get_update_data(logger)) is not None:
                    update_object(instance, data, using=using, released_values=self.released_values)
            except model.DoesNotExist:
                if skip_missing:
                    logger.debug(f'{model._meta.verbose_name} ID {self.changed_object_id} already deleted; skipping')
                else:
                    raise

        # Deleting an object
        elif self.action == ObjectChangeActionChoices.ACTION_DELETE:
            try:
                instance = model.objects.get(pk=self.changed_object_id)
                logger.debug(f'Deleting {model._meta.verbose_name} {instance}')
                instance.delete(using=using)
            except model.DoesNotExist:
                logger.debug(f'{model._meta.verbose_name} ID {self.changed_object_id} already deleted; skipping')

    apply.alters_data = True

    def undo(self, branch, using=DEFAULT_DB_ALIAS, logger=None):
        """
        Revert a previously applied change using the specified database connection.
        """
        logger = logger or logging.getLogger('netbox_branching.models.ObjectChange.undo')
        model = self.changed_object_type.model_class()
        logger.info(f'Undoing change {self.pk} using {using} ({self})')

        # Run data migrators
        self.migrate(branch, revert=True)

        # Deleting a previously created object
        if self.action == ObjectChangeActionChoices.ACTION_CREATE:
            try:
                instance = model.objects.get(pk=self.changed_object_id)
                logger.debug(f'Undoing creation of {model._meta.verbose_name} {instance}')
                instance.delete(using=using)
            except model.DoesNotExist:
                logger.debug(f'{model._meta.verbose_name} ID {self.changed_object_id} does not exist; skipping')

        # Reverting a modification to an object
        elif self.action == ObjectChangeActionChoices.ACTION_UPDATE:
            instance = model.objects.using(using).get(pk=self.changed_object_id)
            # Reverse direction (post -> pre); keys the branch added are removed. (#592)
            if (data := self._get_update_data(logger, reverse=True)) is not None:
                update_object(instance, data, using=using, released_values=self.released_values)

        # Restoring a deleted object
        elif self.action == ObjectChangeActionChoices.ACTION_DELETE:
            data = strip_counter_cache_fields(model, self.prechange_data_clean)
            deserialized = deserialize_object(model, data, pk=self.changed_object_id)
            instance = deserialized.object
            logger.debug(f'Restoring {model._meta.verbose_name} {instance}')

            # Restore GenericForeignKey fields
            for field in instance._meta.private_fields:
                if isinstance(field, GenericForeignKey):
                    ct_field = getattr(instance, field.ct_field)
                    fk_field = getattr(instance, field.fk_field)
                    if ct_field and fk_field:
                        setattr(instance, field.name, ct_field.get_object_for_this_type(pk=fk_field))

            instance.full_clean()

            # Restoring a deleted object is an INSERT, so it hits the same MPTT hazard as
            # applying a create: the preset PK (and, for models like ModuleBay whose save()
            # repopulates tree_id, a non-null tree_id) makes MPTT treat the row as existing
            # and force a zero-row UPDATE. Clear the tree fields and force the insert so MPTT
            # recomputes them against the local tree. force_insert requires saving the raw
            # instance, which bypasses DeserializedObject's M2M handling, so — exactly as the
            # MPTT create path above does — reassign the M2M data explicitly. (#531, #610)
            #
            # Every other model is restored the same way: through the model's own save(),
            # with M2M data and change-log timestamps reapplied afterward. Must NOT go
            # through DeserializedObject.save() -- it calls Model.save_base(..., raw=True),
            # bypassing any model-defined save() (e.g. schema DDL a save() override applies)
            # and skipping auto_now/auto_now_add. But a real save() on an adding instance
            # re-triggers auto_now/auto_now_add itself, overwriting created/last_updated
            # with the current time -- restore the values recorded in the raw prechange_data
            # afterward (diff_exclude_fields() strips them from prechange_data_clean, which
            # `instance` was deserialized from). A value that was not recorded, as
            # last_updated is not by default, keeps the time set by save().
            if isinstance(instance, MPTTModel):
                clear_mptt_fields(instance)
                instance.save(using=using, force_insert=True)
            else:
                instance.save(using=using)
            for accessor_name, object_list in (deserialized.m2m_data or {}).items():
                getattr(instance, accessor_name).set(object_list)
            _populate_pre_save_fields(instance, self.prechange_data, None, using)

    undo.alters_data = True


class ChangeDiff(models.Model):
    branch = models.ForeignKey(to='netbox_branching.Branch', on_delete=models.CASCADE)
    last_updated = models.DateTimeField(auto_now=True)
    object_type = models.ForeignKey(to='contenttypes.ContentType', on_delete=models.PROTECT, related_name='+')
    object_id = models.PositiveBigIntegerField()
    object = GenericForeignKey(ct_field='object_type', fk_field='object_id')
    object_repr = models.CharField(max_length=200, editable=False)
    action = models.CharField(verbose_name=_('action'), max_length=50, choices=ObjectChangeActionChoices)
    original = models.JSONField(blank=True, null=True)
    modified = models.JSONField(blank=True, null=True)
    current = models.JSONField(blank=True, null=True)
    conflicts = ArrayField(base_field=models.CharField(max_length=100), editable=False, blank=True, null=True)

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ('-last_updated',)
        indexes = (models.Index(fields=('object_type', 'object_id')),)
        verbose_name = _('change diff')
        verbose_name_plural = _('change diffs')

    def __str__(self):
        return f'{self.get_action_display()} {self.object_type.name} {self.object_repr} ({self.object_id})'

    def get_absolute_url(self):
        return reverse('plugins:netbox_branching:changediff', args=[self.pk])

    def save(self, *args, **kwargs):
        self._update_conflicts()
        # Resolving the object (a GenericForeignKey) and rendering it as a string can require several
        # queries, so skip it entirely when object_repr is not among the fields being saved.
        update_fields = kwargs.get('update_fields')
        if (update_fields is None or 'object_repr' in update_fields) and self.object:
            self.object_repr = str(self.object)

        super().save(*args, **kwargs)

    def get_action_color(self):
        return ObjectChangeActionChoices.colors.get(self.action)

    @classmethod
    def resolve_objects(cls, diffs):
        """
        Look up the changed object of each ChangeDiff in main, making one query per object type. An object created in
        the branch isn't in main (nor, for a type also created there, is its table) until the branch is merged, so
        until then it is left as None.
        """
        diffs = [diff for diff in diffs if not hasattr(diff, '_changed_object')]
        branch_model = cls._meta.get_field('branch').related_model
        uncached_branch_ids = {diff.branch_id for diff in diffs if not cls.branch.is_cached(diff)}
        branches = branch_model.objects.in_bulk(uncached_branch_ids) if uncached_branch_ids else {}

        merged_statuses = (BranchStatusChoices.MERGED, BranchStatusChoices.ARCHIVED)
        groups = defaultdict(list)
        for diff in diffs:
            branch = diff.branch if cls.branch.is_cached(diff) else branches[diff.branch_id]
            diff._changed_object = None
            if diff.action == ObjectChangeActionChoices.ACTION_CREATE and branch.status not in merged_statuses:
                continue
            groups[diff.object_type_id].append(diff)

        for object_type_id, group in groups.items():
            model = ContentType.objects.get_for_id(object_type_id).model_class()
            if model is None:
                continue
            objects = model._base_manager.using(DEFAULT_DB_ALIAS).in_bulk({diff.object_id for diff in group})
            for diff in group:
                diff._changed_object = objects.get(diff.object_id)

    def get_object(self):
        """
        Return the changed object as it is in main (see resolve_objects()), or None if it isn't there.
        """
        if not hasattr(self, '_changed_object'):
            self.resolve_objects([self])
        return self._changed_object

    def get_object_url(self):
        """
        Return the URL of the changed object in main, if it is there and has one.
        """
        obj = self.get_object()
        if obj is None or not hasattr(obj, 'get_absolute_url'):
            return None
        return obj.get_absolute_url()

    def get_superseded_fields(self):
        """
        Return the fields the branch left net unchanged but main has since changed. Merge and revert leave these
        to main: replaying the branch's intermediate changes to them would overwrite main's edit for no net effect.
        """
        if self.action != ObjectChangeActionChoices.ACTION_UPDATE or not self.original or not self.current:
            return frozenset()
        modified = self.modified or {}
        fields = {
            k
            for k, v in self.original.items()
            if k in modified and k in self.current and v == modified[k] and v != self.current[k]
        }
        if not fields:
            return frozenset()
        # A change may carry a field under its recorded or its migrated name
        migrated = resolve_objectchange_field_migration(self.object_type.model_class(), dict.fromkeys(fields))
        return frozenset(fields | set(migrated))

    def _update_conflicts(self):
        """
        Record any conflicting changes between the modified and current object data.

        ``original``, ``modified``, and ``current`` are each passed through any
        registered ObjectChange field migrators before comparison so that a
        rename in one snapshot doesn't appear as a divergent key set.  Models
        without a registered migrator are compared as-is. Counter cache fields
        are ignored for updates, since merge doesn't write them, but kept for
        deletes, where a moved counter means main changed the children the
        delete will cascade to.

        The migrator hook is internal and subject to change; external plugins
        should not rely on it.
        """
        if self.original is None:
            return
        model = self.object_type.model_class()
        original, modified, current = (
            resolve_objectchange_field_migration(model, data) for data in (self.original, self.modified, self.current)
        )
        if self.action == ObjectChangeActionChoices.ACTION_UPDATE:
            original, modified, current = (strip_counter_cache_fields(model, d) for d in (original, modified, current))
        conflicts = None
        if self.action == ObjectChangeActionChoices.ACTION_UPDATE:
            if current is None:
                # Object was deleted in main; all branch modifications are in conflict
                conflicts = [k for k, v in original.items() if v != modified.get(k)]
            else:
                conflicts = [
                    k
                    for k, v in original.items()
                    if v != modified.get(k) and v != current.get(k) and modified.get(k) != current.get(k)
                ]
        elif self.action == ObjectChangeActionChoices.ACTION_DELETE:
            if current is None:
                # Object was also deleted in main; no conflict
                return
            conflicts = [k for k, v in original.items() if v != current.get(k)]
        self.conflicts = conflicts or None

    # The cached properties below intentionally compare raw (un-migrated) dicts.
    # ``views.py`` indexes into ``original``/``modified``/``current`` using the
    # keys these properties return, so the key set must match the raw dicts.
    @cached_property
    def altered_in_modified(self):
        """
        Return the set of attributes altered in the branch schema.
        """
        if self.original is None or self.modified is None:
            return set()
        return {k for k, v in self.modified.items() if k in self.original and v != self.original[k]}

    @cached_property
    def altered_in_current(self):
        """
        Return the set of attributes altered in the main schema.
        """
        if self.current is None:
            return set()
        return {k for k, v in self.current.items() if k in self.original and v != self.original[k]}

    @cached_property
    def altered_fields(self):
        """
        Return an ordered list of attributes which have been modified in either the branch or main schema.
        """
        return sorted([*self.altered_in_modified, *self.altered_in_current])

    @cached_property
    def diff(self):
        """
        Provides a three-way summary of modified data, comparing the original, modified (branch), and current states.
        """
        return {
            'original': self.original_diff,
            'modified': self.modified_diff,
            'current': self.current_diff,
        }

    @cached_property
    def original_diff(self):
        """
        Return a key-value mapping of all attributes in the original state which have been modified.
        """
        if self.original is None:
            return {}
        return {k: v for k, v in self.original.items() if k in self.altered_fields}

    @cached_property
    def modified_diff(self):
        """
        Return a key-value mapping of all attributes which have been modified within the branch.
        """
        if self.modified is None:
            return {}
        return {k: v for k, v in self.modified.items() if k in self.altered_fields}

    @cached_property
    def current_diff(self):
        """
        Return a key-value mapping of all attributes which have been modified outside the branch.
        """
        if self.current is None:
            return {}
        return {k: v for k, v in self.current.items() if k in self.altered_fields}


class AppliedChange(models.Model):
    """
    Maps an applied ObjectChange to a Branch.
    """

    change = models.OneToOneField(to='core.ObjectChange', on_delete=models.CASCADE, related_name='application')
    branch = models.ForeignKey(to='netbox_branching.Branch', on_delete=models.CASCADE, related_name='applied_changes')

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ('branch', 'change')
        verbose_name = _('applied change')
        verbose_name_plural = _('applied changes')
