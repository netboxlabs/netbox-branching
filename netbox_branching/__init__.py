__author__ = 'NetBox Labs'
__email__ = 'support@netboxlabs.com'
__version__ = '1.2.5'

from django.core.exceptions import ImproperlyConfigured
from django.utils.module_loading import import_string

from netbox.plugins import PluginConfig, get_plugin_config
from netbox.utils import register_model_feature

from .constants import BRANCH_ACTIONS, PLUGIN_NAME
from .utilities import supports_branching


class AppConfig(PluginConfig):
    """NetBox Branching configuration."""

    name = PLUGIN_NAME
    label = 'netbox_branching'
    verbose_name = 'NetBox Branching'
    description = 'A git-like branching implementation for NetBox'
    version = __version__
    author = __author__
    author_email = __email__
    base_url = 'branching'
    min_version = '4.8.0'
    max_version = '4.8.99'

    # Remember to update COMPATIBILITY.md when modifying the minimum/maximum supported NetBox versions.
    # NetBox 4.8 added the primary key allocator hook, which gives objects created in a branch primary keys
    # that main and other branches won't hand out; see pk_allocation.py.

    middleware = ('netbox_branching.middleware.BranchMiddleware',)
    default_settings = {
        # The branching backend, which implements the mechanism by which each branch's data
        # is isolated from main. Must be a dotted path to a BranchingBackend subclass.
        'backend': 'netbox_branching.backends.SchemaBranchingBackend',
        # Configuration for the backend named above. Its contents are the configured
        # backend's business: a backend declares its own parameters and their defaults in
        # BranchingBackend.default_config and reads them with get_config().
        #
        # The schema backend's 'main_schema', 'schema_prefix' and 'provision_workers' are
        # therefore absent from this dict, and not only because defaulting them here would
        # make every alternative backend's configuration a superset of the shipped one's:
        # PluginConfig.validate() merges these defaults into PLUGINS_CONFIG in place, so a
        # default here would be indistinguishable from an operator having set the parameter
        # at the root, and check_deprecated_config() would warn on every startup.
        'backend_config': {},
        # The maximum number of working branches (excludes merged & archived branches)
        'max_working_branches': None,
        # The maximum number of branches which can be provisioned simultaneously
        'max_branches': None,
        # Models from other plugins which should be excluded from branching support
        'exempt_models': [],
        # Job timeout in seconds for long-running operations (sync, merge, revert)
        'job_timeout': 3600,
        # Branch action validators
        'sync_validators': [],
        'merge_validators': [],
        'migrate_validators': [],
        'revert_validators': [],
        'archive_validators': [],
        # Number of days before staleness at which to display a stale warning
        'stale_warning_threshold': 7,
        # Automatically archive branches merged more than this many days ago (via a daily job).
        # Set to an integer number of days to enable automatic archival.
        'auto_archive_days': None,
        # Automatically reset branches left in a transitional status (e.g. "migrating") by a
        # background job whose worker died before it could complete. Checked hourly.
        'auto_recover_stuck_branches': True,
        # Seconds added to `job_timeout` before a job which still reports itself as running is
        # presumed dead. Allows for clock skew and for a worker shutting down gracefully.
        'stuck_job_grace_period': 300,
    }

    def ready(self):
        super().ready()
        from django.core.signals import request_finished, request_started

        from netbox.models import register_pk_allocator

        from . import constants, events, jobs, search, signal_receivers, webhook_callbacks  # noqa: F401
        from .backends import get_branching_backend
        from .models import Branch
        from .pk_allocation import allocate_branch_pks
        from .utilities import close_old_branch_connections

        # Validate backend_config up front. get_config() cannot raise on a malformed one —
        # it is reached from inside Django's connection-creation path and from data
        # migrations — so anything but a dict would be quietly ignored there, leaving every
        # backend parameter at its default and the operator's settings with no effect.
        backend_config = get_plugin_config('netbox_branching', 'backend_config')
        if type(backend_config) is not dict:
            raise ImproperlyConfigured(
                "netbox_branching: 'backend_config' must be a dict of parameters for the configured branching backend."
            )

        # Validate any host configuration required by the configured branching backend. This
        # resolves the 'backend' parameter as a side effect, so an unimportable backend path
        # surfaces here rather than on the first branch-aware query.
        backend = get_branching_backend()
        backend.validate_configuration()

        # Warn about any of the backend's own parameters set at the root of the plugin's
        # configuration rather than under 'backend_config'. They still take effect; this is
        # the only notice an operator gets before that fallback goes away.
        backend.check_deprecated_config()

        # Validate auto_archive_days up front so a misconfigured value surfaces at startup rather
        # than as an opaque timedelta error the first time the daily archival job runs.
        auto_archive_days = get_plugin_config('netbox_branching', 'auto_archive_days')
        if auto_archive_days is not None:
            if type(auto_archive_days) is not int:
                raise ImproperlyConfigured("netbox_branching: 'auto_archive_days' must be an integer or None.")
            if auto_archive_days < 1:
                raise ImproperlyConfigured(
                    "netbox_branching: 'auto_archive_days' must be greater than or equal to 1 (if enabled)."
                )

        # Validate stuck_job_grace_period up front so a misconfigured value cannot cause the
        # recovery job to either fire prematurely or silently never fire at all.
        grace_period = get_plugin_config('netbox_branching', 'stuck_job_grace_period')
        if type(grace_period) is not int or grace_period < 0:
            raise ImproperlyConfigured("netbox_branching: 'stuck_job_grace_period' must be a non-negative integer.")

        # Register cleanup handler for branch connections (#358)
        # This ensures branch connections are closed when they exceed CONN_MAX_AGE,
        # preventing connection leaks. Django's built-in close_old_connections()
        # only handles connections in DATABASES.keys(), which doesn't include
        # dynamically-created branch aliases.
        request_started.connect(close_old_branch_connections)
        request_finished.connect(close_old_branch_connections)

        # Register the "branching" model feature
        register_model_feature('branching', supports_branching)

        # Give objects created in a branch primary keys that neither main nor another branch hands out
        register_pk_allocator(allocate_branch_pks)

        # Validate & register configured branch action validators
        for action in BRANCH_ACTIONS:
            for validator_path in get_plugin_config('netbox_branching', f'{action}_validators'):
                try:
                    func = import_string(validator_path)
                except ImportError:
                    raise ImproperlyConfigured(f'Branch {action} validator not found: {validator_path}')
                Branch.register_preaction_check(func, action)


config = AppConfig
