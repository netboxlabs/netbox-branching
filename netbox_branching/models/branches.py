import importlib
import logging
import math
import uuid
from collections import defaultdict
from datetime import timedelta
from functools import cached_property, partial

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.contrib.postgres.fields import ArrayField
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.db import DEFAULT_DB_ALIAS, models, transaction
from django.db.models.signals import post_save, pre_delete
from django.test import RequestFactory
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext_lazy as _

from core.choices import JobStatusChoices, ObjectChangeActionChoices
from core.models import ObjectChange as ObjectChange_
from netbox.config import get_config
from netbox.context import current_request
from netbox.models import PrimaryModel
from netbox.models.features import JobsMixin
from netbox.plugins import get_plugin_config
from netbox_branching.backends import get_branching_backend
from netbox_branching.choices import BranchEventTypeChoices, BranchMergeStrategyChoices, BranchStatusChoices
from netbox_branching.constants import BRANCH_ACTIONS
from netbox_branching.contextvars import active_branch
from netbox_branching.merge_strategies import get_merge_strategy
from netbox_branching.signals import *
from netbox_branching.utilities import (
    BranchActionIndicator,
    ChangeSummary,
    UniqueValueReleaser,
    activate_branch,
    get_branchable_object_types,
    is_job_abandoned,
    record_applied_change,
)
from utilities.exceptions import AbortRequest, AbortTransaction
from utilities.querysets import RestrictedQuerySet
from utilities.serialization import serialize_object

from .changes import ChangeDiff, ObjectChange

__all__ = (
    'Branch',
    'BranchEvent',
)


def _serialize_for_sync(obj):
    """
    Serialize an object for sync-time pre/post snapshots, matching the format
    record_change_diff expects on ObjectChange.postchange_data_clean.

    Defensive: every branchable model inherits ChangeLoggingMixin.serialize_object,
    so the utility-function fallback should not be reached in practice.
    """
    if hasattr(obj, 'serialize_object'):
        return obj.serialize_object(exclude=['created', 'last_updated'])
    return serialize_object(obj, exclude=['created', 'last_updated'])


class Branch(JobsMixin, PrimaryModel):
    name = models.CharField(verbose_name=_('name'), max_length=100, unique=True)
    owner = models.ForeignKey(
        to=get_user_model(), on_delete=models.SET_NULL, blank=True, null=True, related_name='branches'
    )
    backend_id = models.CharField(
        max_length=255,
        unique=True,
        blank=True,
        null=True,
        verbose_name=_('backend ID'),
        editable=False,
        help_text=_('Unique identifier assigned by the branching backend during provisioning'),
    )
    status = models.CharField(
        verbose_name=_('status'),
        max_length=50,
        choices=BranchStatusChoices,
        default=BranchStatusChoices.NEW,
        editable=False,
    )
    provisioned = models.BooleanField(
        verbose_name=_('provisioned'),
        default=False,
        editable=False,
        help_text=_('A live dataset backing this branch exists and can be connected to'),
    )
    applied_migrations = ArrayField(
        verbose_name=_('applied migrations'),
        base_field=models.CharField(max_length=200),
        blank=True,
        default=list,
    )
    last_sync = models.DateTimeField(blank=True, null=True, editable=False)
    merged_time = models.DateTimeField(verbose_name=_('merged time'), blank=True, null=True)
    merged_by = models.ForeignKey(
        to=get_user_model(), on_delete=models.SET_NULL, blank=True, null=True, related_name='+'
    )
    merge_strategy = models.CharField(
        verbose_name=_('merge strategy'),
        max_length=50,
        choices=BranchMergeStrategyChoices,
        blank=True,
        null=True,
        default=None,
        help_text=_('Strategy used to merge this branch'),
    )
    connection_params = models.JSONField(
        verbose_name=_('connection parameters'),
        blank=True,
        null=True,
        editable=False,
        help_text=_('Backend-specific parameters for connecting to this branch'),
    )

    _preaction_validators = {
        'sync': set(),
        'migrate': set(),
        'merge': set(),
        'revert': set(),
        'archive': set(),
    }

    class Meta:
        ordering = ('name',)
        constraints = [
            models.CheckConstraint(
                name='%(app_label)s_%(class)s_provisioned_requires_backend_id',
                condition=models.Q(provisioned=False) | models.Q(backend_id__isnull=False),
            ),
        ]
        permissions = [
            ('sync', 'Synchronize branch with main schema'),
            ('merge', 'Merge branch changes into main'),
            ('migrate', 'Apply pending migrations to branch'),
            ('revert', 'Revert a merged branch'),
            ('archive', 'Archive a merged branch'),
        ]
        verbose_name = _('branch')
        verbose_name_plural = _('branches')

    def __str__(self):
        return self.name

    def get_absolute_url(self):
        return reverse('plugins:netbox_branching:branch', args=[self.pk])

    def get_status_color(self):
        return BranchStatusChoices.colors.get(self.status)

    def get_status_description(self):
        return BranchStatusChoices.DESCRIPTIONS.get(self.status, '')

    @cached_property
    def is_active(self):
        return self == active_branch.get()

    @property
    def ready(self):
        """
        Whether the branch is usable: its status is "ready" *and* a dataset backing it
        actually exists. Both halves matter. A branch whose dataset has gone missing out of
        band still reports status "ready", and nothing about backend_id says otherwise — it
        outlives the dataset. Activating such a branch would route every query to a
        connection with nothing behind it, which for the schema backend means silently
        reading and writing main. See #618.
        """
        return self.status == BranchStatusChoices.READY and self.provisioned

    @property
    def merged(self):
        return self.status == BranchStatusChoices.MERGED

    @cached_property
    def backend(self):
        """
        The configured branching backend, which owns the mechanism by which this branch's
        dataset is isolated from main. See netbox_branching.backends.BranchingBackend.
        """
        return get_branching_backend()

    @cached_property
    def connection_name(self):
        return self.backend.get_connection_alias(self)

    def clean(self):
        super().clean()

        # Enforce the maximum number of total branches
        if not self.pk and (max_branches := get_plugin_config('netbox_branching', 'max_branches')):
            total_branch_count = Branch.objects.exclude(status=BranchStatusChoices.ARCHIVED).count()
            if total_branch_count >= max_branches:
                raise ValidationError(
                    _(
                        'The configured maximum number of non-archived branches ({max}) cannot be exceeded. One or '
                        'more existing branches must be deleted before a new branch may be created.'
                    ).format(max=max_branches)
                )

        # Enforce the maximum number of active branches
        if not self.pk and (max_working_branches := get_plugin_config('netbox_branching', 'max_working_branches')):
            working_branch_count = Branch.objects.filter(status__in=BranchStatusChoices.WORKING).count()
            if working_branch_count >= max_working_branches:
                raise ValidationError(
                    _(
                        'The configured maximum number of working branches ({max}) cannot be exceeded. One or more '
                        'working branches must be merged or archived before a new branch may be created.'
                    ).format(max=max_working_branches)
                )

    def serialize_object(self, exclude=None):
        return super().serialize_object(exclude=[*(exclude or []), 'connection_params'])

    # Fields owned by background jobs and by the branching backend; excluded from save() by default to
    # avoid clobbering.
    LIFECYCLE_FIELDS = (
        'status',
        'provisioned',
        'last_sync',
        'merged_time',
        'merged_by',
        'applied_migrations',
        'backend_id',
        'connection_params',
    )

    def save(self, provision=True, update_merge_sync_fields=False, *args, **kwargs):
        """
        Args:
            provision: If True, automatically enqueue a background Job to provision the Branch. (Set this
                       to False if you will call provision() on the instance manually.)
            update_merge_sync_fields: If True, the caller intends to write lifecycle fields and the
                       pre-save exclusion is skipped. Used by internal lifecycle methods
                       (sync/migrate/merge/revert).
        """
        from netbox_branching.jobs import ProvisionBranchJob

        _provision = provision and self.pk is None
        _shield_lifecycle = self.pk and not update_merge_sync_fields and 'update_fields' not in kwargs

        if _shield_lifecycle:
            kwargs['update_fields'] = [
                f.name for f in self._meta.concrete_fields if f.name not in self.LIFECYCLE_FIELDS and not f.primary_key
            ]

        super().save(*args, **kwargs)

        if _shield_lifecycle:
            # Refresh excluded fields so callers (notably DRF response serializers) see current state.
            self.refresh_from_db(fields=self.LIFECYCLE_FIELDS)

        if _provision:
            # Enqueue a background job to provision the Branch
            request = current_request.get()
            ProvisionBranchJob.enqueue(instance=self, user=request.user if request else None)

    def delete(self, *args, **kwargs):
        if active_branch.get() == self:
            raise AbortRequest(_('The active branch cannot be deleted.'))

        pk = self.pk
        result = super().delete(*args, **kwargs)

        # Destroy the branch's dataset only once the row's deletion has been committed. A
        # failure is logged rather than raised, so it cannot skip other branches' cleanup.
        transaction.on_commit(partial(self._deprovision_deleted, pk), robust=True)

        return result

    def _deprovision_deleted(self, pk):
        """
        Deprovision a branch whose row has been deleted. The pk is restored for the duration,
        since post_deprovision receivers (such as the event rule handler) serialize the branch.
        """
        self.pk = pk
        try:
            self.deprovision()
        finally:
            self.pk = None

    def set_backend_id(self, backend_id):
        """
        Assign and persist this Branch's backend identifier. Called by the branching
        backend during provisioning.

        A branch's identifier is immutable once assigned: it is what addresses the
        branch's isolated dataset, so changing it would orphan the data the branch
        already holds. Re-assigning the value already in place is permitted, as it
        changes nothing, so a backend may call this without first checking whether
        the identifier is set.
        """
        if self.backend_id and self.backend_id != backend_id:
            raise ValueError(
                f"Branch {self} already has a backend ID ({self.backend_id}); a branch's backend ID cannot be changed."
            )

        self.backend_id = backend_id

        # Only reachable for a backend whose get_connection_alias() tolerates a missing
        # identifier, and which may therefore have cached an alias derived from None.
        # SchemaBranchingBackend raises instead, and cached_property does not cache a
        # raised exception.
        self.__dict__.pop('connection_name', None)

        # Scoped to the one column, so this cannot write back the stale in-memory status
        # over the transition Branch.provision() applied with a queryset update().
        self.save(update_fields=['backend_id'])

    @classmethod
    def register_preaction_check(cls, func, action):
        """
        Register a validator to run before a specific branch action (i.e. sync or merge).
        """
        if action not in BRANCH_ACTIONS:
            raise ValueError(f'Invalid branch action: {action}')
        cls._preaction_validators[action].add(func)

    def get_changes(self):
        """
        Return a queryset of all ObjectChange records created within the Branch.
        """
        if not self.provisioned:
            # No branch dataset exists, so there is nothing to read
            return ObjectChange.objects.none()
        return ObjectChange.objects.using(self.connection_name)

    def get_unsynced_changes(self):
        """
        Return a queryset of all ObjectChange records created in main since the Branch was last synced or created.
        """
        # Unlike its siblings this reads main, not the branch schema, so it is keyed on status
        # alone; whether a dataset exists says nothing about what main has recorded since the
        # last sync. sync() checks for the dataset it would apply these changes to.
        #
        # TODO: Remove this fallback logic in a future release
        # Backward compatibility for branches created before v0.5.6, which did not have last_sync set automatically
        # upon provisioning. Defaults to the branch creation time.
        last_sync = self.last_sync or self.created
        if self.status == BranchStatusChoices.READY:
            return (
                ObjectChange.objects.using(DEFAULT_DB_ALIAS)
                .exclude(application__branch=self)
                .filter(changed_object_type__in=get_branchable_object_types(), time__gt=last_sync)
            )
        return ObjectChange.objects.none()

    def get_unmerged_changes(self):
        """
        Return a queryset of all unmerged ObjectChange records within the Branch schema.
        """
        if self.status == BranchStatusChoices.READY and self.provisioned:
            return ObjectChange.objects.using(self.connection_name)
        return ObjectChange.objects.none()

    def get_merged_changes(self):
        """
        Return a queryset of all merged ObjectChange records for the Branch.
        """
        if self.status in (BranchStatusChoices.MERGED, BranchStatusChoices.ARCHIVED):
            return ObjectChange.objects.using(DEFAULT_DB_ALIAS).filter(application__branch=self)
        return ObjectChange.objects.none()

    def get_event_history(self):
        history = []
        last_time = timezone.now()
        for event in self.events.all():
            if change_count := self.get_changes().filter(time__gte=event.time, time__lt=last_time).count():
                summary = ChangeSummary(start=event.time, end=last_time, count=change_count)
                history.append(summary)
            history.append(event)
            last_time = event.time
        return history

    def _days_until_stale(self):
        """
        Return the number of days remaining until the branch becomes stale, or None if indeterminate
        (branch not yet provisioned or changelog retention is disabled). Returns a negative number if
        the branch is already stale.
        """
        if self.last_sync is None:
            return None
        if not (changelog_retention := get_config().CHANGELOG_RETENTION):
            return None
        stale_at = self.last_sync + timedelta(days=changelog_retention)
        return math.ceil((stale_at - timezone.now()).total_seconds() / 86400)

    @property
    def is_stale(self):
        """
        Indicates whether the branch is too far out of date to be synced.
        """
        days = self._days_until_stale()
        return days is not None and days < 0

    @property
    def stale_warning(self):
        """
        Return the number of days remaining until the branch becomes stale if within the warning
        window, else None.
        """
        days = self._days_until_stale()
        if days is None or days <= 0:
            return None
        threshold = get_plugin_config('netbox_branching', 'stale_warning_threshold')
        if not threshold or days > threshold:
            return None
        return days

    #
    # Migration handling
    #

    @cached_property
    def pending_migrations(self):
        """
        Return a list of database migrations which have been applied in main but not in the branch.
        """
        if not self.provisioned:
            # No branch dataset exists, so nothing can be outstanding
            return []
        return self.backend.get_pending_migrations(self)

    @cached_property
    def migrators(self):
        """
        Return a dictionary mapping object types to a list of migrators to be run when syncing, merging, or
        reverting a Branch.
        """
        migrators = defaultdict(list)
        for migration in self.applied_migrations:
            app_label, name = migration.split('.')

            try:
                module = importlib.import_module(f'{app_label}.migrations.{name}')
            except ModuleNotFoundError:
                logger = logging.getLogger('netbox_branching.branch')
                logger.warning(f'Failed to load module for migration {migration}; skipping.')
                continue

            for object_type, migrator in getattr(module, 'objectchange_migrators', {}).items():
                migrators[object_type].append(migrator)
        return migrators

    #
    # Branch action indicators
    #

    def _can_do_action(self, action):
        """
        Execute any validators configured for the specified branch
        action. Return False if any fail; otherwise return True.
        """
        if action not in BRANCH_ACTIONS:
            raise Exception(f'Unrecognized branch action: {action}')

        # Run any pre-action validators
        for func in self._preaction_validators[action]:
            if not (indicator := func(self)):
                # Backward compatibility for pre-v0.6.0 validators
                if type(indicator) is not BranchActionIndicator:
                    return BranchActionIndicator(False, _('Validation failed for %s: %s') % (action, func))
                return indicator

        return BranchActionIndicator(True)

    @cached_property
    def can_sync(self):
        """
        Indicates whether the branch can be synced.
        """
        return self._can_do_action('sync')

    @cached_property
    def can_migrate(self):
        """
        Indicates whether the branch can be migrated.
        """
        return self._can_do_action('migrate')

    @cached_property
    def can_merge(self):
        """
        Indicates whether the branch can be merged.
        """
        return self._can_do_action('merge')

    @cached_property
    def can_revert(self):
        """
        Indicates whether the branch can be reverted.
        """
        return self._can_do_action('revert')

    @cached_property
    def can_archive(self):
        """
        Indicates whether the branch can be archived.
        """
        return self._can_do_action('archive')

    #
    # Interrupted operation recovery
    #

    def check_stuck(self):
        """
        Return a ``(job, is_stuck)`` tuple describing whether this branch is stuck in a transitional
        status — that is, whether the job responsible for the status is no longer running. `job` is
        the Job which owns the status, or None if no such job record exists. See issue #622.

        A branch operation writes its transitional status to the database before it starts and clears
        it from within the worker process, so a worker which is killed outright (an OOM kill, an
        evicted container, `kill -9`) leaves the branch in that status permanently. The job which
        should have cleared it is identified by the status itself; it is considered no longer running
        if it has already terminated, or if RQ and its elapsed runtime agree that nothing is executing
        it any more.

        A branch whose operation was invoked directly rather than through the job queue has no job to
        report on; because a transitional status must otherwise be cleared by a job, such a branch is
        reported as stuck (with `None` for the job) once no matching job is enqueued for it.
        """
        from netbox_branching.jobs import get_job_class_for_status

        if self.status not in BranchStatusChoices.TRANSITIONAL:
            return None, False

        job_class = get_job_class_for_status(self.status)
        job = self.jobs.filter(name=job_class.Meta.name).order_by('created').last() if job_class else None
        if job is None:
            # No job record survives for this operation (it was purged, or the operation was never
            # queued), so nothing is going to clear the status.
            return None, True

        grace_period = get_plugin_config('netbox_branching', 'stuck_job_grace_period') or 0
        return job, is_job_abandoned(job, grace_period)

    @property
    def is_stuck(self):
        """
        Indicates that the branch is in a transitional status which no running job will ever clear.
        """
        _, stuck = self.check_stuck()
        return stuck

    def recover(self, user=None, retry=False):
        """
        Reset a branch which is stuck in a transitional status, returning the status it was reset to.
        Returns None if the branch is not stuck. Any orphaned job record is marked as failed so that
        it no longer appears to be running.

        Args:
            retry: Re-enqueue the interrupted operation once the status has been reset, so that the
                   operator does not have to initiate it again. Honoured only for the statuses in
                   `BranchStatusChoices.RECOVERY_RETRYABLE`.
        """
        logger = logging.getLogger('netbox_branching.branch.recover')

        job, stuck = self.check_stuck()
        if not stuck:
            return None

        return self._reset_status(job, user, logger, retry=retry)

    recover.alters_data = True

    def force_recover(self, user=None, retry=False):
        """
        Reset a branch in a transitional status regardless of whether its job still appears to be
        running. Intended for the explicit, operator-initiated recovery of a branch whose job records
        are no longer available; prefer recover() everywhere else.
        """
        logger = logging.getLogger('netbox_branching.branch.recover')

        if self.status not in BranchStatusChoices.TRANSITIONAL:
            return None

        job, _ = self.check_stuck()
        return self._reset_status(job, user, logger, retry=retry)

    force_recover.alters_data = True

    def _reset_status(self, job, user, logger, retry=False):
        """
        Perform the status reset for recover()/force_recover(), optionally re-enqueueing the
        interrupted operation. Assumes the branch has already been determined to be in a
        transitional status.
        """
        from netbox_branching.jobs import get_job_class_for_status

        interrupted_status = self.status
        new_status = BranchStatusChoices.RECOVERY_STATUS[interrupted_status]
        logger.warning(
            f"Recovering branch {self} from status '{interrupted_status}': resetting to '{new_status}' "
            f'(requested by {user or "system"})'
        )

        # Claim the reset before acting on it. The conditional update succeeds for exactly one
        # caller, so two concurrent recoveries of the same branch — two API calls with force=true,
        # or the watchdog racing an operator — cannot each terminate the job and enqueue a retry,
        # leaving two sync or migrate jobs running against the same branch.
        claimed = Branch.objects.filter(pk=self.pk, status=interrupted_status).update(status=new_status)
        self.status = new_status
        if not claimed:
            logger.info(f'Branch {self} was already recovered by another caller; nothing further to do')
            return new_status

        # Terminate the orphaned job record so it no longer reports itself as running. Jobs which
        # have already terminated are left as they are, to preserve their recorded outcome.
        if job is not None and job.status not in JobStatusChoices.TERMINAL_STATE_CHOICES:
            job.terminate(
                status=JobStatusChoices.STATUS_FAILED,
                error=str(
                    _(
                        'The job did not complete. Its worker is no longer running; the branch has been '
                        "reset to '{status}'."
                    )
                ).format(status=new_status),
            )

        # Pick the interrupted operation back up rather than leaving the operator to re-initiate it
        # from the reset status. Only the branch-local operations are retried — see RECOVERY_RETRYABLE
        # for why merges, reverts and provisioning are not.
        if retry and interrupted_status in BranchStatusChoices.RECOVERY_RETRYABLE:
            job_class = get_job_class_for_status(interrupted_status)
            logger.info(f'Re-enqueueing {job_class.Meta.name} for branch {self}')
            job_class.enqueue(instance=self, user=user)

        return new_status

    #
    # Branch actions
    #

    def _apply_sync_update(self, change, logger, touched_object_keys, sync_buffer):
        """
        Apply a non-DELETE change from main and, when the branch has also touched the
        same object, buffer the pre/post state so a single synthetic ObjectChange can
        be written per object after the sync loop completes (#28).

        ``touched_object_keys`` is a set of ``(content_type_id, object_id)`` tuples
        for which the branch has at least one ChangeDiff. It is pre-fetched once by
        the caller to avoid an N+1 query inside the sync loop.

        ``sync_buffer`` is a dict keyed by ``(content_type_id, object_id)``. Sequential
        main changes to the same object collapse into a single buffered entry: the
        first prechange is preserved and postchange is overwritten on each hit. Both
        merge strategies replay to the same end state with or without this
        consolidation, so dropping the intermediate synthetic rows is a no-op for
        correctness while reducing ChangeDiff write traffic at flush time.
        """
        content_type_id = change.changed_object_type_id
        object_id = change.changed_object_id

        # If the branch has not touched this object, no merge-time conflict is possible
        if (content_type_id, object_id) not in touched_object_keys:
            change.apply(self, using=self.connection_name, logger=logger, skip_missing=True)
            return

        model_class = change.changed_object_type.model_class()
        key = (content_type_id, object_id)

        # Capture the branch's state before applying main's change
        try:
            before = model_class.objects.using(self.connection_name).get(pk=object_id)
            prechange_data = _serialize_for_sync(before)
            prechange_data.update(change.released_values or {})
        except model_class.DoesNotExist:
            # Branch already removed the object; let apply() handle it via skip_missing
            change.apply(self, using=self.connection_name, logger=logger, skip_missing=True)
            return

        # Apply the change from main onto the branch
        change.apply(self, using=self.connection_name, logger=logger, skip_missing=True)

        # Capture the branch's state after applying main's change
        try:
            after = model_class.objects.using(self.connection_name).get(pk=object_id)
        except model_class.DoesNotExist:
            # Apply turned this into a delete (shouldn't happen for non-DELETE actions,
            # but be defensive). Drop any prior buffered entry for this object.
            sync_buffer.pop(key, None)
            return
        postchange_data = _serialize_for_sync(after)

        # main_postchange_data is main's own state at this change, which becomes the
        # object's new conflict baseline once the sync commits (see
        # _advance_sync_baselines). Like postchange_data it is overwritten on each
        # hit, so the last change replayed wins -- that is main's state at sync time.
        main_postchange_data = change.postchange_data_clean or None

        if key in sync_buffer:
            # Consolidate: preserve the original prechange, overwrite postchange.
            entry = sync_buffer[key]
            entry['postchange_data'] = postchange_data
            entry['main_postchange_data'] = main_postchange_data
            entry['object_repr'] = str(after)
            if change.user_name and change.user_name not in entry['user_names']:
                entry['user_names'].append(change.user_name)
        else:
            sync_buffer[key] = {
                'content_type_id': content_type_id,
                'object_id': object_id,
                'model_class': model_class,
                'object_repr': str(after),
                'prechange_data': prechange_data,
                'postchange_data': postchange_data,
                'main_postchange_data': main_postchange_data,
                'user_names': [change.user_name] if change.user_name else [],
            }

    def _flush_sync_buffer(self, sync_buffer, user, request_id, logger):
        """
        Write the consolidated synthetic ObjectChanges from the sync loop to the
        branch schema. Each save fires record_change_diff, which updates ChangeDiff
        on the default DB — keeping these writes batched at the end of sync
        confines the ChangeDiff row locks to a brief flush window instead of
        holding them across the entire sync loop.

        ``record_change_diff`` is registered on the core ObjectChange model, so
        rows must be created via ``ObjectChange_`` rather than the branch-aware
        proxy (Django dispatches proxy post_save with the proxy as sender).
        """
        if not sync_buffer:
            return

        user_name = user.username if user else ''
        message_max_length = ObjectChange_._meta.get_field('message').max_length

        for entry in sync_buffer.values():
            # Drop entries whose consolidated net change is a no-op (e.g. main
            # toggled a value and then toggled it back during this sync window).
            if entry['prechange_data'] == entry['postchange_data']:
                continue

            originals = ', '.join(entry['user_names']) or 'system'
            sync_message = (f'Synced from main (originally by {originals})')[:message_max_length]

            ObjectChange_.objects.using(self.connection_name).create(
                action=ObjectChangeActionChoices.ACTION_UPDATE,
                changed_object_type_id=entry['content_type_id'],
                changed_object_id=entry['object_id'],
                object_repr=entry['object_repr'],
                prechange_data=entry['prechange_data'],
                postchange_data=entry['postchange_data'],
                user=user,
                user_name=user_name,
                request_id=request_id,
                message=sync_message,
            )
            logger.debug(
                f'Recorded sync-applied change to {entry["model_class"]._meta.verbose_name} '
                f'{entry["object_repr"]} (supersedes prior branch change on conflicting fields)'
            )

    def _advance_sync_baselines(self, sync_buffer, logger):
        """
        Move the conflict baseline of each synced object to main's state at sync time (#640).

        ``ChangeDiff.original`` is the common ancestor ``_update_conflicts()`` compares
        against, and it is otherwise written only once -- when the branch first changes
        the object. Leaving it behind means a change the branch has already absorbed by
        syncing keeps reading as divergence, so any later branch edit to that field is
        reported as a conflict for the life of the branch.

        Only objects in ``sync_buffer`` are advanced: an object whose change from main
        could not be applied (e.g. one the branch has deleted) is never buffered, and
        moving its baseline would hide a real conflict.
        """
        if not sync_buffer:
            return

        # Fetch every relevant ChangeDiff in one query rather than one per buffered
        # object. The paired __in filters form a cross product, so this can return
        # diffs for pairs not in the buffer; they are simply never looked up. The
        # over-fetch is bounded by the branch's own ChangeDiff count.
        diffs = {}
        for diff in ChangeDiff.objects.filter(
            branch=self,
            object_type_id__in={key[0] for key in sync_buffer},
            object_id__in={key[1] for key in sync_buffer},
        ):
            # setdefault preserves the "most recently updated wins" semantics of the
            # per-object .first() this replaced (ChangeDiff orders by -last_updated).
            diffs.setdefault((diff.object_type_id, diff.object_id), diff)

        for key, entry in sync_buffer.items():
            if not (baseline := entry['main_postchange_data']):
                continue
            diff = diffs.get(key)
            if diff is None or diff.action != ObjectChangeActionChoices.ACTION_UPDATE or diff.original is None:
                # A CREATE diff has no baseline, and a branch DELETE against a main update
                # is a genuine conflict that must survive the sync.
                continue
            diff.original = baseline
            # 'conflicts' is listed because ChangeDiff.save() recomputes it from the new
            # baseline; without it in update_fields the recomputed value would not be
            # written. object_repr is excluded because save() would recompute it from the
            # GenericForeignKey, which resolves against the branch schema here.
            diff.save(update_fields=('original', 'conflicts', 'last_updated'))
            logger.debug(
                f'Advanced conflict baseline for {entry["model_class"]._meta.verbose_name} '
                f"{entry['object_repr']} to main's synced state"
            )

    def _handle_sync_delete(self, change, branchable_labels, user, logger, request_id=None):
        """
        Apply a DELETE change to the branch schema and record ObjectChange entries for any
        branch-originated objects that are cascade-deleted as a side effect.

        When a parent object is deleted in main and synced to the branch, child objects that
        exist only in the branch (no record in main) are cascade-deleted at the DB level with
        no corresponding changelog entry. This method captures those deletions via a temporary
        pre_delete signal handler and writes a synthetic DELETE ObjectChange for each one.

        Models are matched by label (``app_label.model``), not by class: a plugin that builds
        its model classes at runtime may delete through a class built after the sync started.
        """
        cascade_targets = {}  # keyed by (model label, pk) to deduplicate repeated pre_delete signals
        primary_label = '.'.join(change.changed_object_type.natural_key())
        primary_pk = change.changed_object_id

        def _capture_cascade(
            sender,
            instance,
            using,
            _conn=self.connection_name,
            _primary_label=primary_label,
            _primary_pk=primary_pk,
            _targets=cascade_targets,
            **kwargs,
        ):
            label = sender._meta.label_lower
            if using != _conn or (label == _primary_label and instance.pk == _primary_pk):
                return
            if label not in branchable_labels:
                return
            key = (label, instance.pk)
            if key in _targets:
                return
            if not sender.objects.using(DEFAULT_DB_ALIAS).filter(pk=instance.pk).exists():
                prechange_data = (
                    instance.serialize_object() if hasattr(instance, 'serialize_object') else serialize_object(instance)
                )
                # Capture pk, repr, and model as values now — Django sets instance.pk = None
                # after deletion, so reading them from the instance later would give wrong results.
                _targets[key] = (sender, instance.pk, str(instance), prechange_data)

        uid = f'_capture_cascade_{id(_capture_cascade)}'
        pre_delete.connect(_capture_cascade, weak=False, dispatch_uid=uid)
        try:
            change.apply(self, using=self.connection_name, logger=logger, skip_missing=True)
        finally:
            pre_delete.disconnect(_capture_cascade, dispatch_uid=uid)

        cascade_models = set()
        for model_class, obj_pk, obj_repr, prechange_data in cascade_targets.values():
            cascade_models.add(model_class)
            ct = ContentType.objects.get_for_model(model_class)
            ObjectChange.objects.using(self.connection_name).create(
                action=ObjectChangeActionChoices.ACTION_DELETE,
                changed_object_type=ct,
                changed_object_id=obj_pk,
                object_repr=obj_repr,
                prechange_data=prechange_data,
                postchange_data=None,
                user=user,
                user_name=user.username if user else '',
                request_id=request_id or uuid.uuid4(),
            )
            logger.debug(
                f'Recorded cascade deletion of {model_class._meta.verbose_name} {obj_repr} (branch-originated)'
            )

        return cascade_models

    def sync(self, user, commit=True):
        """
        Apply changes from the main schema onto the Branch's schema.
        """
        logger = logging.getLogger('netbox_branching.branch.sync')
        logger.info(f'Syncing branch {self}')

        if self.status != BranchStatusChoices.READY:
            raise Exception(f'Branch {self} is not ready to sync')
        if self.is_stale:
            raise Exception(f'Branch {self} is stale and can no longer be synced')
        if commit and not self.can_sync:
            raise Exception('Syncing this branch is not permitted.')
        if not self.provisioned:
            raise Exception(f'Branch {self} has no dataset provisioned')

        # Emit pre-sync signal
        pre_sync.send(sender=self.__class__, branch=self, user=user)

        # Watermark the sync where the change set is read: get_unsynced_changes() filters on
        # time__gt=last_sync, so storing the completion time would skip anything main committed
        # while this sync was running.
        sync_started = timezone.now()

        # Retrieve unsynced changes before we update the Branch's status
        if changes := self.get_unsynced_changes().order_by('time'):
            logger.info(f'Found {len(changes)} changes to sync')
        else:
            logger.info('No changes found; aborting.')
            return

        # Update Branch status
        logger.debug(f'Setting branch status to {BranchStatusChoices.SYNCING}')
        Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.SYNCING)

        # Generate a request ID for correlating ObjectChange records from this sync
        request_id = uuid.uuid4()

        try:
            # The outer DEFAULT_DB_ALIAS atomic exists so that ChangeDiff updates
            # (written via record_change_diff when synthetic ObjectChanges are saved
            # during _flush_sync_buffer) roll back together with the branch-schema
            # writes if AbortTransaction is raised (e.g. commit=False). It costs
            # essentially nothing during the loop itself: no main-DB writes happen
            # until the flush, so no row locks are held on the default DB until then.
            with (
                activate_branch(self),
                transaction.atomic(using=DEFAULT_DB_ALIAS),
                transaction.atomic(using=self.connection_name),
            ):
                models = set()
                branchable_labels = {f'{ot.app_label}.{ot.model}' for ot in get_branchable_object_types()}

                # Pre-fetch the set of objects the branch has touched so _apply_sync_update
                # can do an in-memory check instead of a per-change ChangeDiff.exists() query.
                # _apply_sync_update never creates a new ChangeDiff (it only updates
                # existing ones via record_change_diff), so the set is stable for the loop.
                touched_object_keys = set(
                    ChangeDiff.objects.filter(branch=self).values_list('object_type_id', 'object_id')
                )

                # Buffer synthetic ObjectChange writes during the loop and flush in
                # one batch at the end. Keyed by (content_type_id, object_id) so
                # multiple main updates to the same object collapse to one entry.
                sync_buffer = {}

                # Apply each change from the main schema, freeing unique values handed between objects per request
                changes = list(changes)
                releaser = UniqueValueReleaser(changes, per_request=True)
                for index, change in enumerate(changes):
                    model_class = change.changed_object_type.model_class()
                    models.add(model_class)
                    if change.action == ObjectChangeActionChoices.ACTION_DELETE:
                        cascade_models = self._handle_sync_delete(
                            change, branchable_labels, user, logger, request_id=request_id
                        )
                        models.update(cascade_models)
                        # A buffered synthetic UPDATE is invalidated by a later DELETE.
                        sync_buffer.pop((change.changed_object_type_id, change.changed_object_id), None)
                    else:
                        releaser.release(index, change, self.connection_name, logger)
                        self._apply_sync_update(change, logger, touched_object_keys, sync_buffer)

                # Flush buffered synthetic ObjectChanges. This is where
                # record_change_diff actually fires and writes to the default DB.
                self._flush_sync_buffer(sync_buffer, user, request_id, logger)

                # Now that the branch holds main's changes, move each affected object's
                # conflict baseline forward to match (#640).
                self._advance_sync_baselines(sync_buffer, logger)

                if not commit:
                    raise AbortTransaction()

                # Perform cleanup tasks
                strategy_class = get_merge_strategy(self.merge_strategy)
                strategy_class()._clean(models)

        except Exception as e:
            if err_message := str(e):
                logger.error(err_message)
            # Restore original branch status
            Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.READY)
            raise

        # Record the branch's last_synced time & update its status
        logger.debug(f'Setting branch status to {BranchStatusChoices.READY}')
        self.last_sync = sync_started
        self.status = BranchStatusChoices.READY
        self.save(update_merge_sync_fields=True)

        # Record a branch event for the sync
        logger.debug(f'Recording branch event: {BranchEventTypeChoices.SYNCED}')
        BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.SYNCED)

        # Emit post-sync signal
        post_sync.send(sender=self.__class__, branch=self, user=user)

        logger.info('Syncing completed')

    sync.alters_data = True

    def migrate(self, user):
        """
        Apply any pending database migrations to the branch schema.
        """
        logger = logging.getLogger('netbox_branching.branch.migrate')
        logger.info(f'Migrating branch {self}')

        if not self.provisioned:
            raise Exception(f'Branch {self} has no dataset provisioned')

        def migration_progress_callback(action, migration=None, fake=False):
            if action == 'apply_start':
                if fake:
                    logger.debug(f'Faking migration {migration} (no branchable models affected)')
                else:
                    logger.info(f'Applying migration {migration}')
            elif action == 'apply_success' and migration is not None:
                self.applied_migrations.append(migration)
                # Persist after each migration rather than only at the end. A migration is applied
                # in its own transaction, so one which has succeeded stays applied even if the job
                # is interrupted; recording it immediately keeps applied_migrations consistent with
                # the branch schema when the job never reaches its final save(). See issue #622.
                Branch.objects.filter(pk=self.pk).update(applied_migrations=self.applied_migrations)

        # Emit pre-migration signal
        pre_migrate.send(sender=self.__class__, branch=self, user=user)

        # Set Branch status
        logger.debug(f'Setting branch status to {BranchStatusChoices.MIGRATING}')
        Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.MIGRATING)

        # Generate migration plan & apply any migrations
        try:
            self.backend.apply_migrations(self, progress_callback=migration_progress_callback)
        except Exception as e:
            if err_message := str(e):
                logger.error(err_message)
            # Mark the branch as failed so it cannot be activated in a partially-migrated
            # state. Migrations already applied have been persisted by the progress callback.
            Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.FAILED)
            self.status = BranchStatusChoices.FAILED
            raise

        # Reset Branch status to ready
        logger.debug(f'Setting branch status to {BranchStatusChoices.READY}')
        self.status = BranchStatusChoices.READY
        self.save(update_merge_sync_fields=True)

        # Record a branch event for the migration
        logger.debug(f'Recording branch event: {BranchEventTypeChoices.MIGRATED}')
        BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.MIGRATED)

        # Emit post-migration signal
        post_migrate.send(sender=self.__class__, branch=self, user=user)

        logger.info('Migration completed')

    migrate.alters_data = True

    def merge(self, user, commit=True):
        """
        Apply all changes in the Branch to the main schema by replaying them in
        chronological order.
        """
        logger = logging.getLogger('netbox_branching.branch.merge')
        logger.info(f'Merging branch {self}')

        if self.status != BranchStatusChoices.READY:
            raise Exception(f'Branch {self} is not ready to merge')
        if commit and not self.can_merge:
            raise Exception('Merging this branch is not permitted.')
        if not self.provisioned:
            raise Exception(f'Branch {self} has no dataset provisioned')

        # Emit pre-merge signal
        pre_merge.send(sender=self.__class__, branch=self, user=user)

        # Retrieve staged changes before we update the Branch's status
        if changes := self.get_unmerged_changes().order_by('time'):
            logger.info(f'Found {len(changes)} changes to merge')
        else:
            logger.info('No changes found; aborting.')
            return

        # Update Branch status
        logger.debug(f'Setting branch status to {BranchStatusChoices.MERGING}')
        Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.MERGING)

        # Create a dummy request for the event_tracking() context manager
        request = RequestFactory().get(reverse('home'))

        # Prep & connect the signal receiver for recording AppliedChanges
        handler = partial(record_applied_change, branch=self)
        post_save.connect(handler, sender=ObjectChange_, weak=False)

        try:
            with transaction.atomic():
                # Get and execute the appropriate merge strategy
                strategy_class = get_merge_strategy(self.merge_strategy)
                logger.debug(f'Merging using {self.merge_strategy} strategy')
                strategy_class().merge(self, changes, request, logger, user)

                if not commit:
                    raise AbortTransaction()

        except Exception as e:
            if err_message := str(e):
                logger.error(err_message)
            # Restore original branch status
            Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.READY)
            raise
        finally:
            post_save.disconnect(handler, sender=ObjectChange_)

        # Update the Branch's status to "merged"
        logger.debug(f'Setting branch status to {BranchStatusChoices.MERGED}')
        self.status = BranchStatusChoices.MERGED
        self.merged_time = timezone.now()
        self.merged_by = user
        self.save(update_merge_sync_fields=True)

        # Record a branch event for the merge
        logger.debug(f'Recording branch event: {BranchEventTypeChoices.MERGED}')
        BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.MERGED)

        # Emit post-merge signal
        post_merge.send(sender=self.__class__, branch=self, user=user)

        logger.info('Merging completed')

    merge.alters_data = True

    def revert(self, user, commit=True):
        """
        Undo all changes associated with a previously merged Branch in the main schema by replaying them in
        reverse order and calling undo() on each.
        """
        logger = logging.getLogger('netbox_branching.branch.revert')
        logger.info(f'Reverting branch {self}')

        if not self.merged:
            raise Exception('Only merged branches can be reverted.')
        if commit and not self.can_revert:
            raise Exception('Reverting this branch is not permitted.')
        if not self.provisioned:
            raise Exception(f'Branch {self} has no dataset provisioned')

        # Emit pre-revert signal
        pre_revert.send(sender=self.__class__, branch=self, user=user)

        # Get the merge strategy to determine the correct ordering for changes
        strategy_class = get_merge_strategy(self.merge_strategy)

        # Retrieve applied changes before we update the Branch's status
        if changes := self.get_changes().order_by(strategy_class.revert_changes_ordering):
            logger.info(f'Found {len(changes)} changes to revert')
        else:
            logger.info('No changes found; aborting.')
            return

        # Update Branch status
        logger.debug(f'Setting branch status to {BranchStatusChoices.REVERTING}')
        Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.REVERTING)

        # Create a dummy request for the event_tracking() context manager
        request = RequestFactory().get(reverse('home'))

        # Prep & connect the signal receiver for recording AppliedChanges
        handler = partial(record_applied_change, branch=self)
        post_save.connect(handler, sender=ObjectChange_, weak=False)

        try:
            with transaction.atomic():
                # Execute the revert strategy
                logger.debug(f'Reverting using {self.merge_strategy} strategy')
                strategy_class().revert(self, changes, request, logger, user)

                if not commit:
                    raise AbortTransaction()

        except Exception as e:
            if err_message := str(e):
                logger.error(err_message)
            # Restore original branch status
            Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.MERGED)
            raise
        finally:
            post_save.disconnect(handler, sender=ObjectChange_)

        # Update the Branch's status to "ready"
        logger.debug(f'Setting branch status to {BranchStatusChoices.READY}')
        self.status = BranchStatusChoices.READY
        self.merged_time = None
        self.merged_by = None
        self.merge_strategy = None
        self.save(update_merge_sync_fields=True)

        # Record a branch event for the merge
        logger.debug(f'Recording branch event: {BranchEventTypeChoices.REVERTED}')
        BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.REVERTED)

        # Emit post-revert signal
        post_revert.send(sender=self.__class__, branch=self, user=user)

        logger.info('Reversion completed')

    revert.alters_data = True

    def provision(self, user):
        """
        Create the isolated dataset backing this branch by delegating to the configured
        branching backend. On failure the branch is marked FAILED; the backend is
        responsible for cleaning up any partial state it created.
        """
        logger = logging.getLogger('netbox_branching.branch.provision')
        logger.info(f'Provisioning branch {self}')

        # Emit pre-provision signal
        pre_provision.send(sender=self.__class__, branch=self, user=user)

        # Update Branch status
        Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.PROVISIONING)

        try:
            self.backend.provision(self, user)

            # Assigning the branch's identifier is part of provision()'s contract (see
            # BranchingBackend.provision). Without one, recording the branch as provisioned
            # would violate the CHECK constraint below — after the dataset exists and
            # outside the cleanup path, stranding the branch mid-transition. Fail the
            # provision instead; whatever the backend created is unreachable either way,
            # there being no identifier to address it by.
            if not self.backend_id:
                raise ImproperlyConfigured(
                    f'{type(self.backend).__name__}.provision() returned without assigning a '
                    f'backend ID to branch {self}.'
                )
        except Exception:
            # The backend cleans up whatever partial dataset it created, but it may already
            # have committed this branch's identifier, so record that no dataset is left.
            Branch.objects.filter(pk=self.pk).update(
                status=BranchStatusChoices.FAILED,
                provisioned=False,
            )
            self.provisioned = False
            raise

        # Record the branch's dataset & update its status. This must happen before the
        # post-provision signal is emitted: receivers see the branch as it now is, with a
        # schema they can query, and the serialized branch attached to the resulting event
        # reports the state that the event announces.
        logger.debug(f'Setting branch status to {BranchStatusChoices.READY}')
        now = timezone.now()
        self.status = BranchStatusChoices.READY
        self.provisioned = True
        self.last_sync = now
        Branch.objects.filter(pk=self.pk).update(
            status=BranchStatusChoices.READY,
            provisioned=True,
            last_sync=now,
        )

        # Record a branch event for the provision
        logger.debug(f'Recording branch event: {BranchEventTypeChoices.PROVISIONED}')
        BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.PROVISIONED)

        # Emit post-provision signal
        post_provision.send(sender=self.__class__, branch=self, user=user)

        logger.info('Provisioning completed')

    provision.alters_data = True

    def archive(self, user):
        """
        Deprovision the Branch and set its status to "archived."
        """
        if not self.can_archive:
            raise Exception('Archiving this branch is not permitted.')

        with transaction.atomic():
            Branch.objects.filter(pk=self.pk).update(status=BranchStatusChoices.ARCHIVED)
            BranchEvent.objects.create(branch=self, user=user, type=BranchEventTypeChoices.ARCHIVED)

            # Destroy the branch's dataset only once its archival has been committed. A
            # failure is logged rather than raised, so it cannot skip other branches' cleanup.
            transaction.on_commit(self.deprovision, robust=True)

    archive.alters_data = True

    def deprovision(self):
        """
        Destroy the isolated dataset backing this branch by delegating to the configured
        branching backend.
        """
        logger = logging.getLogger('netbox_branching.branch.provision')
        logger.info(f'Deprovisioning branch {self}')

        # Emit pre-deprovision signal
        pre_deprovision.send(sender=self.__class__, branch=self)

        # Discarding the branch's connection parameters is the backend's own
        # responsibility, via invalidate_connection() — see BranchingBackend.deprovision().
        # Doing it here meant reading self.connection_name, and so calling the backend's
        # get_connection_alias(), at the one moment the branch's dataset is expected to be
        # gone. For a backend which reaches its dataset to name it, that raised, leaving
        # archived and failed branches impossible to delete.
        self.backend.deprovision(self)

        # The dataset is gone; the branch must say so, even though backend_id is deliberately
        # retained. Matches no row when delete() deprovisions after the row is gone.
        self.provisioned = False
        Branch.objects.filter(pk=self.pk).update(provisioned=False)

        # Emit post-deprovision signal
        post_deprovision.send(sender=self.__class__, branch=self)

        logger.info('Deprovisioning completed')

    deprovision.alters_data = True


class BranchEvent(models.Model):
    time = models.DateTimeField(auto_now_add=True, editable=False)
    branch = models.ForeignKey(to='netbox_branching.branch', on_delete=models.CASCADE, related_name='events')
    user = models.ForeignKey(
        to=get_user_model(), on_delete=models.SET_NULL, blank=True, null=True, related_name='branch_events'
    )
    type = models.CharField(verbose_name=_('type'), max_length=50, choices=BranchEventTypeChoices, editable=False)

    objects = RestrictedQuerySet.as_manager()

    class Meta:
        ordering = ('-time',)
        verbose_name = _('branch event')
        verbose_name_plural = _('branch events')

    def get_type_color(self):
        return BranchEventTypeChoices.colors.get(self.type)
