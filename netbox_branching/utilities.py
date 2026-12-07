import datetime
import json
import logging
from collections import defaultdict, namedtuple
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from functools import cache, cached_property

from asgiref.local import Local
from django.apps import apps
from django.contrib import messages
from django.core.exceptions import FieldDoesNotExist, ObjectDoesNotExist
from django.core.serializers.json import DjangoJSONEncoder
from django.db import connection, connections
from django.db.models import ForeignKey, ManyToManyField, UniqueConstraint
from django.urls import reverse
from django.utils import timezone
from django.utils.translation import gettext as _

from core.choices import JobStatusChoices, ObjectChangeActionChoices
from netbox.plugins import get_plugin_config
from netbox.utils import register_request_processor

from .constants import (
    _FILE_NOT_FOUND_EXCEPTIONS,
    BRANCH_HEADER_META,
    COOKIE_NAME,
    EXEMPT_MODELS,
    EXEMPT_PATHS,
    INCLUDE_MODELS,
    QUERY_PARAM,
)
from .contextvars import active_branch

logger = logging.getLogger(__name__)

# Sentinel returned when RQ has no record of a job at all: the job has been dropped from Redis
# without its NetBox Job record ever being terminated.
RQ_JOB_MISSING = 'missing'

# RQ statuses which indicate that a job will not run (or run again)
RQ_DEAD_STATUSES = ('failed', 'stopped', 'canceled')

# RQ statuses which indicate that a job is waiting for a worker, and so is not abandoned
RQ_PENDING_STATUSES = ('queued', 'deferred', 'scheduled')

# Thread-local storage for tracking branch connection aliases (matches Django's approach)
# Note: Aliases are tracked once and never removed, matching Django's pattern where
# DATABASES.keys() is static. Memory overhead is negligible (string references only).
_branch_connections_tracker = Local(thread_critical=False)

__all__ = (
    'DELETED',
    'ActiveBranchContextManager',
    'BranchActionIndicator',
    'BranchNotReady',
    'ChangeSummary',
    'DynamicSchemaDict',
    'ListHandler',
    'UniqueValueReleaser',
    'activate_branch',
    'clear_mptt_fields',
    'close_old_branch_connections',
    'deactivate_branch',
    'diff_for_merge',
    'full_clean_with_file_check',
    'get_active_branch',
    'get_branchable_object_types',
    'get_branches_for_user',
    'get_sql_results',
    'get_tables_to_replicate',
    'is_api_request',
    'is_job_abandoned',
    'record_applied_change',
    'register_branching_resolver',
    'register_objectchange_field_migrator',
    'resolve_changes_summary',
    'strip_schema_local_references',
    'supports_branching',
    'track_branch_connection',
    'update_object',
)


def _get_tracked_branch_aliases():
    """Get set of tracked branch aliases for current thread."""
    if not hasattr(_branch_connections_tracker, 'aliases'):
        _branch_connections_tracker.aliases = set()
    return _branch_connections_tracker.aliases


def track_branch_connection(alias):
    """Register a branch connection alias for cleanup tracking."""
    _get_tracked_branch_aliases().add(alias)


class DynamicSchemaDict(dict):
    """
    Behaves like a normal dictionary, except for keys beginning with "schema_". Any lookup for
    "schema_*" will return the default configuration extended to include the search_path option.
    """

    @cached_property
    def main_schema(self):
        return get_plugin_config('netbox_branching', 'main_schema')

    def __getitem__(self, item):
        if type(item) is str and item.startswith('schema_') and (schema := item.removeprefix('schema_')):
            track_branch_connection(item)

            default_config = super().__getitem__('default')
            return {
                **default_config,
                'OPTIONS': {
                    **default_config.get('OPTIONS', {}),
                    'options': f'-c search_path={schema},{self.main_schema}',
                },
            }
        return super().__getitem__(item)

    def __contains__(self, item):
        if type(item) is str and item.startswith('schema_'):
            return True
        return super().__contains__(item)


def close_old_branch_connections(**kwargs):
    """
    Close branch database connections that have exceeded their maximum age.

    This function complements Django's close_old_connections() by handling
    dynamically-created branch connections. It tracks branch connection aliases
    in thread-local storage and closes them when they exceed CONN_MAX_AGE.

    Django's close_old_connections() only closes connections for database aliases
    found in DATABASES.keys(). Since branch aliases are generated dynamically and
    not present in that iteration (to avoid test isolation issues), they would never
    be cleaned up, causing connection leaks.

    This function is connected to request_started and request_finished signals,
    matching Django's cleanup timing.
    """

    for alias in _get_tracked_branch_aliases():
        conn = connections[alias]
        conn.close_if_unusable_or_obsolete()


@contextmanager
def activate_branch(branch):
    """
    A context manager for activating a Branch.
    """
    token = active_branch.set(branch)
    try:
        yield
    finally:
        active_branch.reset(token)


@contextmanager
def deactivate_branch():
    """
    A context manager for temporarily deactivating the active Branch (if any). This is a
    convenience function for `activate_branch(None)`.
    """
    token = active_branch.set(None)
    try:
        yield
    finally:
        active_branch.reset(token)


def get_branchable_object_types():
    """
    Return all object types which are branch-aware; i.e. those which support change logging.
    """
    from core.models import ObjectType

    return ObjectType.objects.with_feature('branching')


_branching_resolvers = []
_objectchange_field_migrators = []


def register_objectchange_field_migrator(migrator):
    """
    Register a callable that rewrites field-name keys in an ObjectChange data
    dict before the dict is applied or compared.

    Signature: ``migrator(model, data) -> dict | None``.  Returning a dict
    replaces ``data`` for subsequent processing; returning ``None`` defers to
    the next registered migrator.  The first non-``None`` return wins.

    Internal extension point.  Not part of the public plugin API and subject
    to change without notice; external plugins should not rely on it.
    """
    if not callable(migrator):
        raise TypeError('ObjectChange field migrator must be callable')
    _objectchange_field_migrators.append(migrator)


def resolve_objectchange_field_migration(model, data):
    """
    Apply the first registered migrator that claims ``model`` and return the
    (possibly translated) ``data`` dict.  When no migrator claims the model,
    ``data`` is returned unchanged.

    Internal helper; not part of the public API.
    """
    if data is None or model is None:
        return data
    for migrator in _objectchange_field_migrators:
        try:
            result = migrator(model, data)
        except Exception:
            logger.exception('objectchange field migrator %r raised; treating as None', migrator)
            continue
        if result is not None:
            return result
    return data


def register_branching_resolver(resolver):
    """
    Register a callable that determines branching support for a model.

    Resolvers run after the explicit ``INCLUDE_MODELS`` check and before the
    default ``ChangeLoggingMixin`` heuristic.  Used by plugins whose models
    don't follow the standard NetBox change-logging mixin pattern but still
    need to be routed to the active branch's schema — e.g. dynamically-
    generated M2M through models that share a parent's branchable status
    but are themselves plain ``models.Model`` subclasses.

    Signature: ``resolver(model) -> bool | None``
        True  — model is branchable, route to active branch
        False — model is not branchable, route to main
        None  — defer to next resolver / default heuristic

    The first non-``None`` return wins.
    """
    if not callable(resolver):
        raise TypeError('Branching resolver must be callable')
    _branching_resolvers.append(resolver)


def supports_branching(model):
    """
    Returns True if branching is supported for the given model; otherwise False.
    """
    from django.apps import apps as live_apps

    from netbox.models.features import ChangeLoggingMixin

    label = f'{model._meta.app_label}.{model._meta.model_name}'
    wildcard_label = f'{model._meta.app_label}.*'

    # Check for explicitly supported models
    if label in INCLUDE_MODELS:
        return True

    # Plugin-registered resolvers — let plugins extend branching to their
    # non-ChangeLoggingMixin models when appropriate.
    for resolver in _branching_resolvers:
        try:
            result = resolver(model)
        except Exception:
            logger.exception('branching resolver %r raised; treating as None', resolver)
            continue
        if result is not None:
            if not result:
                return False
            # True: still apply the exempt-models filter below.
            break
    else:
        # RunPython data migrations receive historical models from the migration's
        # StateApps. Those don't inherit ChangeLoggingMixin even when the live
        # model does, so the issubclass() check would mis-classify them and the
        # router would send branch-aware queries to main. Resolve to the live
        # registry for an accurate class-hierarchy check.
        try:
            resolved_model = live_apps.get_model(model._meta.app_label, model._meta.model_name)
        except LookupError:
            resolved_model = model

        # Exclude models which do not support change logging
        if not issubclass(resolved_model, ChangeLoggingMixin):
            return False

    # TODO: Make this more efficient
    # Check for exempted models
    exempt_models = [
        *EXEMPT_MODELS,
        *get_plugin_config('netbox_branching', 'exempt_models', []),
    ]
    return label not in exempt_models and wildcard_label not in exempt_models


def strip_schema_local_references(model, data):
    """
    Return a copy of serialized object data without FKs to branched but non-change-logged models (e.g. CablePath),
    whose row IDs are local to the schema that recorded them. (#684)
    """
    from netbox.models.features import ChangeLoggingMixin

    data = dict(data)
    for field in model._meta.concrete_fields:
        related_model = field.related_model if field.many_to_one else None
        if (
            related_model is not None
            and not issubclass(related_model, ChangeLoggingMixin)
            and supports_branching(related_model)
        ):
            data.pop(field.name, None)
    return data


def strip_counter_cache_fields(model, data):
    """
    Return a copy of serialized object data without counter cache fields, which the destination's counter signals
    maintain as the related objects are replayed.
    """
    from utilities.fields import CounterCacheField

    if data is None:
        return None
    if model is None:
        return dict(data)
    counters = {field.name for field in model._meta.concrete_fields if isinstance(field, CounterCacheField)}
    return {k: v for k, v in data.items() if k not in counters}


def get_tables_to_replicate():
    """
    Return an ordered list of database tables to replicate when provisioning a new schema.

    Tables which don't exist in main are skipped (with a warning), since there is nothing to copy. A model can
    resolve without having a table in main, e.g. one a plugin created in a branch which hasn't been merged.
    """
    tables = set()
    missing_tables = set()
    existing_tables = set(connection.introspection.table_names())

    def add_table(db_table):
        if db_table in existing_tables:
            tables.add(db_table)
        else:
            missing_tables.add(db_table)

    branch_aware_models = [ot.model_class() for ot in get_branchable_object_types() if ot.model_class() is not None]
    for model in branch_aware_models:
        # Capture the model's table
        add_table(model._meta.db_table)

        # Capture any M2M fields which reference other replicated models
        for m2m_field in model._meta.local_many_to_many:
            if hasattr(m2m_field, 'through'):
                # Field is actually a manager
                m2m_table = m2m_field.through._meta.db_table
            else:
                m2m_table = m2m_field._get_m2m_db_table(model._meta)
            add_table(m2m_table)

    # A model that a plugin's resolver makes branchable without change logging has no branching
    # feature, but the router sends its queries to the branch, so the branch needs its table too.
    if _branching_resolvers:
        from netbox.models.features import ChangeLoggingMixin

        for model in apps.get_models(include_auto_created=True):
            meta = model._meta
            if (
                meta.db_table not in tables
                and meta.db_table in existing_tables
                and meta.managed
                and not meta.proxy
                and not issubclass(model, ChangeLoggingMixin)
                and supports_branching(model)
            ):
                tables.add(meta.db_table)

                # M2M writes follow the instance's database, so the branch needs the through tables too
                for m2m_field in meta.local_many_to_many:
                    if hasattr(m2m_field, 'through'):
                        m2m_table = m2m_field.through._meta.db_table
                    else:
                        m2m_table = m2m_field._get_m2m_db_table(meta)
                    add_table(m2m_table)

    if missing_tables:
        logger.warning('Not replicating tables missing from main: %s', ', '.join(sorted(missing_tables)))

    return sorted(tables)


class ListHandler(logging.Handler):
    """
    A logging handler which appends log messages to list passed on initialization.
    """

    def __init__(self, *args, queue, **kwargs):
        super().__init__(*args, **kwargs)
        self.queue = queue

    def emit(self, record):
        self.queue.append(self.format(record))


@dataclass
class ChangeSummary:
    """
    A record indicating the number of changes which were made between a start and end time.
    """

    start: datetime.datetime
    end: datetime.datetime
    count: int


def full_clean_with_file_check(instance, logger):
    """
    Calls instance.full_clean(), suppressing _FILE_NOT_FOUND_EXCEPTIONS for genuinely missing
    files. For BotocoreClientError, only 403/404 responses are suppressed — S3 can return 403
    for missing objects when the bucket policy denies s3:ListBucket.
    """
    try:
        instance.full_clean()
    except _FILE_NOT_FOUND_EXCEPTIONS as e:
        if hasattr(e, 'response'):
            status = e.response.get('ResponseMetadata', {}).get('HTTPStatusCode')
            if status not in (403, 404):
                raise
        logger.warning(f'Ignoring missing file: {e}')


def clear_mptt_fields(instance):
    """
    Reset the MPTT-managed tree fields (lft/rght/level/tree_id) on an instance to None
    so that MPTT will recompute them when the instance is next saved via Model.save().
    """
    opts = instance._mptt_meta
    for attr in (opts.left_attr, opts.right_attr, opts.level_attr, opts.tree_id_attr):
        setattr(instance, attr, None)


class _DeletedKey:
    """
    Sentinel marking a dict key that should be removed (rather than set to None)
    during a deep merge. See ``diff_for_merge``.
    """

    __slots__ = ()

    def __repr__(self):
        return '<DELETED>'


# Singleton sentinel instance, compared by identity.
DELETED = _DeletedKey()


def diff_for_merge(source, destination, top_level=True):
    """
    Compute the partial-update payload that transforms ``source`` into ``destination``
    when deep-merged onto a target via ``update_object`` / ``_deep_merge_dict``.

    This mirrors the "added" side of NetBox's ``deep_compare_dict`` — only differing
    keys are returned, and nested dicts yield only their changed keys so that keys the
    branch never touched are preserved on the target schema (#588) — with one critical
    difference: a key present in ``source`` but absent from ``destination`` *within a
    nested dict* is represented with the ``DELETED`` sentinel instead of being dropped.

    ``deep_compare_dict`` reads nested values with ``dict.get()``, so it cannot tell
    "key removed" apart from "key set to None" and silently omits removals. Replaying
    that diff would leave stale keys behind inside JSON fields (e.g. a key deleted from
    a JSON custom field's value, or from ``local_context_data``) on the main schema
    after a merge or revert. Tracking removals explicitly lets the merge drop them. (#592)

    Top-level removals are represented with the value ``None`` (matching prior behaviour),
    since those flow through ``setattr`` rather than a deep merge; nested removals use the
    ``DELETED`` sentinel. ``top_level`` distinguishes the two and is set to ``False`` on
    the recursive calls — callers should not pass it.
    """
    delta = {}
    for key in sorted(source.keys() | destination.keys()):
        in_source = key in source
        in_destination = key in destination
        src_val = source.get(key)
        dst_val = destination.get(key)
        if in_source and in_destination and src_val == dst_val:
            # Key present on both sides with an identical value — unchanged.
            continue
        if isinstance(src_val, dict) and isinstance(dst_val, dict):
            # Recurse; unequal dicts always yield at least one nested change.
            delta[key] = diff_for_merge(src_val, dst_val, top_level=False)
        elif not in_destination and not top_level:
            # Removed from a nested dict. Detected via key membership, not value
            # equality, so a key whose value was None is still recognised as a
            # deletion rather than treated as unchanged.
            delta[key] = DELETED
        else:
            delta[key] = dst_val
    return delta


def _strip_deleted(value):
    """
    Return a copy of ``value`` with any ``DELETED``-sentinel keys removed (recursively).
    Used when a partial JSON update has no existing dict to merge into, so deletion
    markers must simply be dropped rather than written to the field.
    """
    if not isinstance(value, dict):
        return value
    return {k: _strip_deleted(v) for k, v in value.items() if v is not DELETED}


def _deep_merge_dict(target, source):
    """
    Recursively merge ``source`` into ``target`` in place. Nested dicts are
    merged key-by-key; the ``DELETED`` sentinel removes the key from ``target``;
    all other values are replaced.
    """
    for key, value in source.items():
        if value is DELETED:
            target.pop(key, None)
        elif isinstance(value, dict) and isinstance(target.get(key), dict):
            _deep_merge_dict(target[key], value)
        else:
            # No dict to merge into (target slot is None/scalar/missing). Strip any
            # nested DELETED sentinels so they never reach the field — a _DeletedKey
            # is not JSON-serializable and would crash on save(). _strip_deleted is a
            # no-op on non-dicts, so this is safe for all values.
            target[key] = _strip_deleted(value)
    return target


def update_object(instance, data, using, released_values=None):
    """
    Set an attribute on an object depending on the type of model field.

    ``data`` is passed through any registered ObjectChange field migrators
    once at the top of the function, so stale field-name keys can be
    rewritten to the model's current attribute names before the apply loop
    runs.  When no migrator claims the model, ``data`` is used as-is.

    The migrator hook is internal and subject to change; external plugins
    should not rely on it.

    ``released_values`` holds unique values UniqueValueReleaser NULLed in the row; the snapshot logs them instead.
    """
    # Avoid AppRegistryNotReady exception
    from taggit.managers import TaggableManager

    logger = logging.getLogger('netbox_branching.utilities.update_object')
    instance.snapshot()
    if released_values:
        instance._prechange_snapshot.update(released_values)
    m2m_assignments = {}

    data = resolve_objectchange_field_migration(type(instance), data)

    for attr, value in data.items():
        # Account for custom field data
        if attr == 'custom_fields':
            attr = 'custom_field_data'

        try:
            model_field = instance._meta.get_field(attr)
            field_cls = model_field.__class__
        except FieldDoesNotExist:
            field_cls = None

        if field_cls and issubclass(field_cls, ForeignKey):
            # Direct value assignment for ForeignKeys must be done by the field's concrete name
            setattr(instance, f'{attr}_id', value)
        elif field_cls and issubclass(field_cls, (ManyToManyField, TaggableManager)):
            # Use M2M manager for ManyToMany assignments
            m2m_manager = getattr(instance, attr)
            m2m_assignments[m2m_manager] = value
        elif isinstance(value, dict):
            # JSON fields like custom_field_data and local_context_data arrive as partial
            # dicts (via diff_for_merge) containing only the keys the change touched, with
            # removed keys carrying the DELETED sentinel. Merge into the existing dict so
            # keys the branch never modified are preserved on the target schema (#588) and
            # removed keys are dropped (#592). If there's no dict to merge into, materialize
            # the partial dict, discarding deletion markers so the sentinel never reaches
            # the field.
            current = getattr(instance, attr, None)
            if isinstance(current, dict):
                _deep_merge_dict(current, value)
            else:
                setattr(instance, attr, _strip_deleted(value))
        else:
            setattr(instance, attr, value)

    full_clean_with_file_check(instance, logger)
    instance.save(using=using)

    for m2m_manager, value in m2m_assignments.items():
        m2m_manager.set(value)


@cache
def _nullable_unique_fields(model):
    """
    Return (field, constraint) for each nullable field of the model's UniqueConstraints whose NULLs are distinct.
    """
    return tuple(
        (field, constraint)
        for constraint in model._meta.constraints
        if isinstance(constraint, UniqueConstraint) and constraint.fields and constraint.nulls_distinct is not False
        for field in (model._meta.get_field(name) for name in constraint.fields)
        if field.null
    )


class UniqueValueReleaser:
    """
    Replays the unlogged step that lets a group of UPDATEs hand unique values between objects (e.g. swapping
    positions): before an UPDATE writes a value held by another object whose own later UPDATE in the group moves
    it away, that object's field is NULLed with a queryset update, skipping validation and signals as the source
    did. Each change is validated on its own, so replaying the UPDATEs alone would collide. Replay order is never
    changed; with ``per_request``, only a later UPDATE from the same request counts as moving the value away.
    """

    def __init__(self, changes, reverse=False, per_request=False):
        self.changes = changes
        self.per_request = per_request
        self.targets = {}  # index -> (moved unique field values, full target snapshot)
        self.pending = defaultdict(list)  # (model, pk) -> [(index, moved unique field values)]
        for index, change in enumerate(changes):
            if change.action != ObjectChangeActionChoices.ACTION_UPDATE:
                continue
            model = change.changed_object_type.model_class()
            # Raw snapshots: the cached *_clean views must not be built before apply() runs data migrators
            source, target = change.prechange_data or {}, change.postchange_data or {}
            if reverse:
                source, target = target, source
            moved = {
                field.name: target[field.name]
                for field, _ in _nullable_unique_fields(model)
                if field.name in target and target[field.name] != source.get(field.name)
            }
            if moved:
                self.targets[index] = (moved, target)
                self.pending[(model, change.changed_object_id)].append((index, moved))

    def _moves_away(self, model, pk, field_name, value, index):
        request_id = self.changes[index].request_id
        return any(
            i > index
            and field_name in moved
            and moved[field_name] != value
            and (not self.per_request or self.changes[i].request_id == request_id)
            for i, moved in self.pending.get((model, pk), ())
        )

    def release(self, index, change, using, logger):
        """
        Free the unique values the UPDATE at ``index`` writes, before it is applied.
        """
        if index not in self.targets:
            return
        moved, target = self.targets[index]
        model = change.changed_object_type.model_class()
        manager = model._base_manager.using(using)
        for field, constraint in _nullable_unique_fields(model):
            if (value := moved.get(field.name)) is None:
                continue
            fields = [model._meta.get_field(name) for name in constraint.fields]
            lookup = {f.attname: target[f.name] for f in fields if f.name in target}
            if missing := [f.attname for f in fields if f.attname not in lookup]:
                if (current := manager.filter(pk=change.changed_object_id).values(*missing).first()) is None:
                    continue
                lookup.update(current)
            if None in lookup.values():
                continue
            holders = manager.filter(**lookup).exclude(pk=change.changed_object_id)
            if constraint.condition is not None:
                holders = holders.filter(constraint.condition)
            for pk, original in holders.values_list('pk', field.attname):
                if self._moves_away(model, pk, field.name, value, index):
                    logger.debug(f'Releasing {field.name}={value!r} from {model._meta.verbose_name} {pk}')
                    manager.filter(pk=pk).update(**{field.attname: None})
                    self._keep_original(model, pk, field.name, original, index)

    def _keep_original(self, model, pk, field_name, original, index):
        # The holder's next change snapshots the NULLed row, so hand it the released value to log as prechange
        original = json.loads(json.dumps(original, cls=DjangoJSONEncoder))  # as the change log serializes it
        for change in self.changes[index + 1 :]:
            if change.changed_object_type.model_class() is model and change.changed_object_id == pk:
                if change.released_values is None:
                    change.released_values = {}
                change.released_values.setdefault(field_name, original)
                return


def record_applied_change(instance, branch, **kwargs):
    """
    Create a new AppliedChange instance mapping an applied ObjectChange to its Branch.
    """
    from .models import AppliedChange

    AppliedChange.objects.update_or_create(change=instance, defaults={'branch': branch})


def is_api_request(request):
    """
    Returns True if the given request is a REST or GraphQL API request.
    """
    if not hasattr(request, 'path_info'):
        return False

    return request.path_info.startswith(reverse('api-root')) or request.path_info.startswith(reverse('graphql'))


class BranchNotReady(Exception):
    """
    Raised by get_active_branch() when the request names a branch which exists but is not ready for
    use. Returning the branch would let queries run against a schema which may be mid-sync, mid-merge
    or gone entirely, so the request has to be refused: BranchMiddleware translates this into an HTTP
    400. Callers which cannot refuse the request (such as request processors) must treat it as "no
    branch" rather than activating one.
    """


def get_branches_for_user(user, action='view'):
    """
    Return the Branches on which the given user has been granted the specified permission. Honors any
    object-level constraints defined for the permission, so an administrator can scope branches to their
    owner (e.g. {"owner": "$user"}) or to any other attribute.
    """
    from .models import Branch

    return Branch.objects.restrict(user, action)


def _get_request_user(request):
    """
    Return the user making the request. REST framework authenticates an API token only once the view
    runs, so a token is checked here first, as NetBox's GraphQL view does. A rejected token leaves the
    user anonymous, and the view reports the failure. request.user is left untouched: REST framework's
    SessionAuthentication would otherwise treat the request as a session login and enforce CSRF.

    The result is cached on the request: the active branch is resolved more than once per request (by
    the request processor and again by BranchMiddleware), and authenticating a token costs database
    queries, plus a directory lookup where LDAP group permissions are in use.
    """
    if not is_api_request(request) or request.user.is_authenticated:
        return request.user

    if (user := getattr(request, '_branching_token_user', None)) is None:
        from rest_framework.exceptions import AuthenticationFailed

        from netbox.api.authentication import TokenAuthentication

        user = request.user
        try:
            if auth := TokenAuthentication().authenticate(request):
                user = auth[0]
        except AuthenticationFailed:
            pass
        request._branching_token_user = user
    return user


def _get_permitted_branch(request, schema_id):
    """
    Return the Branch identified by schema_id if the requesting user may view it, raising
    Branch.DoesNotExist otherwise. An API request with missing or rejected credentials gets None
    instead, so that the view reports the authentication failure rather than an invalid branch.
    """
    user = _get_request_user(request)
    try:
        return get_branches_for_user(user).get(schema_id=schema_id)
    except ObjectDoesNotExist:
        if is_api_request(request) and not user.is_authenticated:
            return None
        raise


def get_active_branch(request):
    """
    Return the active Branch, or None if no branch is active. Only branches which the requesting
    user is permitted to view are eligible for activation.

    Raises BranchNotReady if an API request names a branch which exists but is not usable, and
    Branch.DoesNotExist if an API request names a branch which does not exist or which the user may
    not view. A UI request naming such a branch, or one which is not ready, gets an error message
    instead, and remains in the branch selected by its cookie (if any). Always returns a Branch or
    None otherwise; never a response object, as callers install the return value as the active
    branch. Callers which cannot refuse the request must treat both exceptions as "no branch".
    """
    # The active Branch may be specified by HTTP header for REST & GraphQL API requests.
    # A background job receives a NetBoxFakeRequest, which has no headers attribute (#675).
    if is_api_request(request) and BRANCH_HEADER_META in request.META:
        if (branch := _get_permitted_branch(request, request.META[BRANCH_HEADER_META])) is None:
            return None  # Leave the view to report the missing or rejected credentials
        if not branch.ready:
            raise BranchNotReady(f'Branch {branch} is not ready for use (status: {branch.status})')
        return branch

    # Branch activated/deactivated by URL query parameter
    # Requests from background jobs have no message storage (#675).
    if QUERY_PARAM in request.GET:
        if schema_id := request.GET.get(QUERY_PARAM):
            try:
                branch = _get_permitted_branch(request, schema_id)
            except ObjectDoesNotExist:
                if is_api_request(request):
                    raise
                # A missing branch and one the user may not view are reported alike, so that the response
                # doesn't reveal which branches exist.
                if not getattr(request, '_branch_activation_notified', False):
                    messages.error(
                        request,
                        _('The requested branch does not exist or you do not have permission to view it.'),
                        fail_silently=True,
                    )
                    request._branch_activation_notified = True
                # Leave the user in whichever branch they were already working in. Moving them to main
                # would make it easy to apply their next change there by mistake.
                return _get_cookie_branch(request)
            if branch is None:
                return None  # Leave the view to report the missing or rejected credentials
            if branch.ready:
                if schema_id != request.COOKIES.get(COOKIE_NAME) and not getattr(
                    request, '_branch_activation_notified', False
                ):
                    messages.success(request, _('Activated branch {branch}').format(branch=branch), fail_silently=True)
                    request._branch_activation_notified = True
                return branch
            if is_api_request(request):
                raise BranchNotReady(f'Branch {branch} is not ready for use (status: {branch.status})')
            if not getattr(request, '_branch_activation_notified', False):
                messages.error(
                    request,
                    _('Branch {branch} is not ready for use (status: {status})').format(
                        branch=branch, status=branch.status
                    ),
                    fail_silently=True,
                )
                request._branch_activation_notified = True
            # As above, remain in the branch already active rather than moving to main
            return _get_cookie_branch(request)
        if not getattr(request, '_branch_activation_notified', False):
            messages.success(request, _('Deactivated branch'), fail_silently=True)
            request._branch_activation_notified = True
        request.COOKIES.pop(COOKIE_NAME, None)  # Delete cookie if set
        return None

    # Branch set by cookie
    return _get_cookie_branch(request)


def _get_cookie_branch(request):
    """
    Return the Branch selected by the request's cookie, or None if no cookie is set or it names a
    branch which is not available to the user.
    """
    if schema_id := request.COOKIES.get(COOKIE_NAME):
        try:
            if (branch := _get_permitted_branch(request, schema_id)) and branch.ready:
                return branch
        except ObjectDoesNotExist:
            pass
    return None


def resolve_changes_summary(stored):
    """
    Convert a stored changes summary (with 'app_label.model' string keys) into a display-ready
    dict keyed by ContentType objects. Used by views to render job report data.
    """
    from django.contrib.contenttypes.models import ContentType

    def _resolve(d):
        result = {}
        for key, count in d.items():
            app_label, model = key.split('.', 1)
            try:
                ct = ContentType.objects.get_by_natural_key(app_label, model)
                result[ct] = count
            except ContentType.DoesNotExist:
                pass
        return result

    return {
        'creates': _resolve(stored.get('creates', {})),
        'creates_total': stored.get('creates_total', 0),
        'updates': _resolve(stored.get('updates', {})),
        'updates_total': stored.get('updates_total', 0),
        'deletes': _resolve(stored.get('deletes', {})),
        'deletes_total': stored.get('deletes_total', 0),
    }


def get_sql_results(cursor):
    """
    Return the results of the most recent SQL query as a list of named tuples.
    """
    Result = namedtuple('Result', [col[0] for col in cursor.description])
    return [Result(*row) for row in cursor.fetchall()]


# Register at module import, not in AppConfig.ready(), so this processor wraps event_tracking.
# event_tracking serializes event data on exit, and the branch must still be active then.
@register_request_processor
def ActiveBranchContextManager(request):
    """
    Activate a branch if indicated by the request (except for exempt paths).
    """
    if not request or request.path in EXEMPT_PATHS:
        return nullcontext()

    # This module can load when the plugin is not installed, and the models import then fails (#649).
    # The check is here because apps.is_installed() raises before the app registry is ready.
    if not apps.is_installed('netbox_branching'):
        return nullcontext()

    # This runs ahead of BranchMiddleware (plugin middleware is appended after NetBox's
    # CoreMiddleware, which applies the request processors), so it is reached even for requests
    # the middleware is about to refuse with a 400 — whether the branch named is unready
    # (BranchNotReady) or absent entirely (ObjectDoesNotExist). Leave the branch inactive and let
    # the middleware refuse the request.
    #
    # Caught explicitly rather than left to apply_request_processors(), whose blanket
    # `except Exception` would also stop the branch being activated but would report this
    # expected refusal as a failed request processor on every such request.
    try:
        branch = get_active_branch(request)
    except (BranchNotReady, ObjectDoesNotExist):
        return nullcontext()

    if branch:
        return activate_branch(branch)
    return nullcontext()


@dataclass
class BranchActionIndicator:
    """
    An indication of whether a particular branch action is permitted. If not, an explanatory message must be provided.
    """

    permitted: bool
    message: str = ''

    def __bool__(self):
        return self.permitted


def _get_rq_job_status(job):
    """
    Return the RQ status of the RQ job backing a NetBox `Job`, the string ``'missing'`` if RQ no
    longer knows about it, or None if RQ could not be consulted (e.g. Redis is unreachable).
    """
    # Both imports must stay nested: this module is imported by AppConfig, and so by NetBox's
    # settings module while it is still executing, whereas django_rq reads Django settings at
    # import time (and utilities.rqworker imports django_rq). Hoisting either one pulls that read
    # into a window where django.conf.settings is only half-built.
    import django_rq

    from utilities.rqworker import get_queue_for_model

    try:
        # Fall back to the queue for the job's object type, matching Job.delete()'s handling of
        # legacy jobs recorded before Job.queue_name was introduced (NetBox 4.5.2).
        queue_name = job.queue_name or get_queue_for_model(job.object_type.model if job.object_type else None)
        rq_job = django_rq.get_queue(queue_name).fetch_job(str(job.job_id))
    except Exception as e:
        logger.debug(f'Unable to retrieve RQ job for job {job.pk}: {e}')
        return None

    if rq_job is None:
        return RQ_JOB_MISSING
    try:
        return rq_job.get_status()
    except Exception as e:
        logger.debug(f'Unable to read RQ status for job {job.pk}: {e}')
        return RQ_JOB_MISSING


def is_job_abandoned(job, grace_period=0):
    """
    Return True if `job` is recorded as still enqueued or running, but is not in fact being
    executed by any worker. A worker which is killed outright (e.g. SIGKILL from an OOM killer
    or a container eviction) has no opportunity to update the job, so its record — and the state
    of whatever it was operating on — is left frozen indefinitely. See issue #622.

    Args:
        job: The `Job` to evaluate.
        grace_period: Seconds to add to the configured `job_timeout` before a running job whose
                      liveness cannot be confirmed via RQ is presumed dead.
    """
    # A job which has already terminated is definitionally not still running.
    if job.status in JobStatusChoices.TERMINAL_STATE_CHOICES:
        return True

    rq_status = _get_rq_job_status(job)
    if rq_status == RQ_JOB_MISSING or rq_status in RQ_DEAD_STATUSES:
        return True
    if rq_status in RQ_PENDING_STATUSES:
        # The job is still waiting for a worker to pick it up.
        return False

    # Either RQ reports the job as started, or RQ could not be consulted. Fall back to elapsed
    # time: RQ enforces job_timeout by killing the job, so a job which has outlived its timeout
    # while its record still reads "running" can only mean that nothing is left to kill it.
    if job.status != JobStatusChoices.STATUS_RUNNING:
        return False
    job_timeout = get_plugin_config('netbox_branching', 'job_timeout') or 0
    deadline = (job.started or job.created) + datetime.timedelta(seconds=job_timeout + (grace_period or 0))
    return timezone.now() > deadline
