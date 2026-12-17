# Plugin Development Guide

This guide is for authors of NetBox plugins who want their models to work correctly within branches.

## Model Compatibility

### What Just Works

Any model that inherits from NetBox's `ChangeLoggingMixin` — directly or via a base class — will automatically participate in branching. No additional code is required in your plugin.

This includes models that use any of these base classes from `netbox.models`:

| Base class | Includes change logging |
|---|---|
| `NetBoxModel` | Yes |
| `PrimaryModel` | Yes |
| `OrganizationalModel` | Yes |
| `NestedGroupModel` | Yes |
| `ChangeLoggingMixin` directly | Yes |

Branching works by replaying NetBox's `ObjectChange` audit log. When a user creates, updates, or deletes one of your models inside a branch, NetBox records the change as an `ObjectChange`. The branching plugin's sync and merge machinery then replays those records into main. As long as your models emit `ObjectChange` records (which all `ChangeLoggingMixin`-derived models do automatically), they will be fully supported.

### What Won't Work

Models that do **not** use `ChangeLoggingMixin` are ineligible for branching support and are automatically excluded. This typically includes:

- Configuration-style or singleton models
- Junction/through tables managed entirely by many-to-many fields
- Models you explicitly register as exempt (see below)

These models are still accessible from within a branch, but changes to them made inside a branch are **not isolated** — they affect the main schema immediately, just as if no branch were active.

**Multi-table inheritance is not supported.** Models that use Django's [multi-table inheritance](https://docs.djangoproject.com/en/6.0/topics/db/models/#multi-table-inheritance) are not compatible with NetBox Branching. Each model in a branch must map to a single, self-contained table. Attempting to provision a branch when such models are present will result in a provisioning error.

### Models That Should Not Be Branched

Even if a model uses `ChangeLoggingMixin`, not all models are appropriate candidates for branching. The key question to ask is: _does it make sense to stage changes to this data in isolation before merging it to main?_

Models that represent **network inventory or topology** — devices, sites, prefixes, circuits, and similar — are the primary use case for branching. Models that represent **system-level or administrative state** generally should not be branched. These are records that need to take effect immediately and globally, where isolating changes in a branch would be confusing or counterproductive. Examples include:

- User accounts, API tokens, and permissions
- Plugin configuration or feature-flag style settings
- Schema-defining records where branching the schema independently of the data it governs would cause inconsistencies

If your plugin includes models in this category that happen to use `ChangeLoggingMixin`, consider registering them in `exempt_models` so they behave as global records regardless of whether a branch is active.

### Referring to Branched Objects

A model which is not branched — because it is exempt, or because it does not use `ChangeLoggingMixin` — may still refer to branched objects such as devices or sites, through a foreign key or a many-to-many field. Its rows exist only in main, and such a reference always means the object as it is in main:

- Deleting the object it refers to inside a branch leaves the row, and its `CASCADE`, `SET_NULL` and many-to-many relations to that object, untouched in main.
- A `PROTECT` or `RESTRICT` reference to the object itself still prevents deleting it inside the branch. One that the deletion would reach only through a cascade into such a row (for example, a row which protects a row that would be deleted along with the object) is not checked until the branch is merged, where it makes the merge fail.
- The row follows the object when the object is deleted in main, whether directly or by merging a branch.
- A row cannot refer to an object which exists only in a branch until that branch has been merged.

!!! note
    Deleting the referenced object inside a branch leaves these rows untouched only on NetBox v4.7.8 or later. On earlier releases, the deletion's `CASCADE`, `SET_NULL` and many-to-many actions change the rows in main at once, before the branch is merged.

What a merge does to these rows is not one of the branch's changes, so reverting the merge restores the object but not the rows deleted along with it, the foreign keys cleared by `SET_NULL` or `SET_DEFAULT`, or the many-to-many links removed.

A generic foreign key, such as a bookmark's, has no database constraint. It may refer to an object which exists only in a branch, and is left pointing at nothing if the branch is deleted without being merged. It follows the object when the object is deleted in main only if the object's model declares a matching `GenericRelation`.

Don't create rows of such a model while a branch is active. The row is written to main at once, but its change record can go to the branch, and merging the branch then replays the creation in main, where the row already exists.

The opposite direction needs more care. A branched object may refer to a row of a model which is not branched, but deleting that row (whether in main or inside a branch) applies its `CASCADE` and `SET_NULL` actions to the branched objects in main only. Copies of those objects in open branches keep referring to a row which no longer exists.

## Opting Out: `exempt_models`

If your plugin includes models that technically use `ChangeLoggingMixin` but you explicitly don't want branching support for them, use the `exempt_models` configuration setting:

```python
PLUGINS_CONFIG = {
    'netbox_branching': {
        'exempt_models': [
            'my_plugin.mymodel',
        ],
    }
}
```

You can also exempt all models in your plugin at once:

```python
exempt_models = ['my_plugin.*']
```

An exempt model may refer to branched objects; see [Referring to Branched Objects](#referring-to-branched-objects) for how such references behave.

See [Configuration: `exempt_models`](./configuration.md#exempt_models) for full details.

## Opting In: `register_branching_resolver`

Some plugins have models that are not `ChangeLoggingMixin` subclasses but still need to participate in branching — most commonly **dynamically-generated M2M through tables** that store relationships involving branchable parent objects.

The default branching heuristic excludes any model that does not inherit `ChangeLoggingMixin`, on the assumption that such models are configuration-style records (singletons, choice sets, etc.) that should remain global. For a through table, that assumption is wrong: relationship rows for a branch-only parent must live in the branch schema, not in main, or foreign-key constraints will fail and the relationship will leak across branches.

NetBox Branching ships with a static list (`INCLUDE_MODELS`) covering its own through tables (`extras.taggeditem`, `dcim.portmapping`, etc.). For plugin models — especially when the model name isn't known until runtime — you can register a callable that decides on each query whether a given model should be branchable.

### Resolver Signature

A resolver is a plain function that takes a model class and returns `True`, `False`, or `None`:

```python
def my_resolver(model) -> bool | None:
    ...
```

| Return value | Meaning |
|---|---|
| `True`  | Model is branchable; route queries to the active branch, and give new branches their own copy of its table and its M2M through tables (still subject to the `exempt_models` filter). |
| `False` | Model is not branchable; always route to main. |
| `None`  | Defer to the next resolver, or to the default `ChangeLoggingMixin` heuristic. |

Resolvers are evaluated in registration order. The first non-`None` result wins. Returning `None` for models you don't care about is important — it lets other plugins' resolvers, and the default heuristic, run normally.

### Registration

Register from your `PluginConfig.ready()`. Wrap the import in `try/except ImportError` so your plugin still works when `netbox-branching` is not installed:

```python
# my_plugin/__init__.py
from netbox.plugins import PluginConfig


class MyPluginConfig(PluginConfig):
    name = 'my_plugin'
    # ...

    def ready(self):
        super().ready()
        try:
            from netbox_branching.utilities import register_branching_resolver
            from .branching import my_resolver
            register_branching_resolver(my_resolver)
        except ImportError:
            pass  # netbox-branching not installed; nothing to register
```

`ready()` runs once per worker process at startup, so registration happens exactly once and the resolver list does not need to be deduplicated.

### Example: Dynamically-generated through table

A plugin that creates M2M through tables at runtime — for example `through_my_plugin_<n>_<field>` — can mark them branchable based on a name pattern:

```python
# my_plugin/branching.py

def supports_branching_resolver(model):
    """Mark dynamically-generated M2M through tables as branchable."""
    meta = getattr(model, '_meta', None)
    if meta is None or meta.app_label != 'my_plugin':
        return None
    if (meta.model_name or '').startswith('through_my_plugin_'):
        return True
    return None
```

Registered as above, this routes all matching through-table queries to the active branch's schema. Without it, the through-row INSERT would land in main and fail on the foreign-key constraint to a branch-only parent row.

### When to use it

- A model lacks `ChangeLoggingMixin` but **must** be branchable because it stores relationships or denormalized state for branchable parent objects.
- The model name or app label can be matched dynamically (a name pattern, a class attribute, etc.) and so can't be expressed as a static entry in `INCLUDE_MODELS`.

### When *not* to use it

- The model already inherits `ChangeLoggingMixin`. Branching support is automatic in that case.
- The model is a singleton / configuration record that should remain global. Leave it alone — the default heuristic will keep it in main.
- You only need to bypass branching for a single specific model. Use `exempt_models` instead; it's simpler and more discoverable.

### Interaction with `exempt_models`

A resolver returning `True` does **not** override the `exempt_models` filter. After a resolver opts a model in, `supports_branching` still applies the configured exempt list. So you can use the two together: register a resolver that includes a whole class of plugin models, then exempt specific ones via `PLUGINS_CONFIG`.

## Custom Validators

NetBox Branching supports pluggable validator functions that run before each branch action (`sync`, `merge`, `migrate`, `revert`, `archive`). This allows you or other plugin authors to enforce business rules — for example, preventing a branch from being merged if it has unresolved issues in an external system.

### Validator Signature

A validator is a plain Python callable that accepts a single `Branch` instance and returns a `BranchActionIndicator`:

```python
from netbox_branching.utilities import BranchActionIndicator

def my_merge_validator(branch) -> BranchActionIndicator:
    if some_condition(branch):
        return BranchActionIndicator(permitted=False, message="Cannot merge: reason here.")
    return BranchActionIndicator(permitted=True)
```

`BranchActionIndicator` is a simple dataclass with two fields:

| Field | Type | Description |
|---|---|---|
| `permitted` | `bool` | Whether the action is allowed |
| `message` | `str` | Explanation shown to the user if `permitted=False` |

### Registering Validators via Configuration

The simplest way to register validators is via the plugin configuration. Each action has its own list of validator import paths:

```python
PLUGINS_CONFIG = {
    'netbox_branching': {
        'sync_validators': [
            'my_plugin.validators.require_sync_approval',
        ],
        'merge_validators': [
            'my_plugin.validators.check_external_ticket',
        ],
        'migrate_validators': [],
        'revert_validators': [],
        'archive_validators': [],
    }
}
```

Validators are loaded and registered at startup. If an import path cannot be resolved, NetBox will raise an `ImproperlyConfigured` error on startup.

### Registering Validators Programmatically

You can also register validators from your plugin's `AppConfig.ready()` method using `Branch.register_preaction_check()`:

```python
# my_plugin/__init__.py
from netbox.plugins import PluginConfig

class MyPluginConfig(PluginConfig):
    name = 'my_plugin'
    # ...

    def ready(self):
        super().ready()
        from netbox_branching.models import Branch
        from .validators import check_external_ticket
        Branch.register_preaction_check(check_external_ticket, 'merge')
```

The `action` argument must be one of `sync`, `merge`, `migrate`, `revert`, or `archive`.

!!! note
    Validators registered programmatically are equivalent to those registered via configuration. Both approaches are supported; use whichever fits your plugin's architecture.

## Lifecycle Signals

The plugin exposes pre- and post-event Django signals for every branch lifecycle operation. These provide a low-friction integration point for plugins that need to react to branch state changes — for example, to update an external ticketing system, refresh a cache, or audit who merged what.

The following signals are defined in `netbox_branching.signals`:

| Operation     | Pre-event signal   | Post-event signal   |
|---------------|--------------------|---------------------|
| Provisioning  | `pre_provision`    | `post_provision`    |
| Deprovisioning| `pre_deprovision`  | `post_deprovision`  |
| Syncing       | `pre_sync`         | `post_sync`         |
| Migrating     | `pre_migrate`      | `post_migrate`      |
| Merging       | `pre_merge`        | `post_merge`        |
| Reverting     | `pre_revert`       | `post_revert`       |

Each signal is sent with `sender=Branch`, the affected `branch` instance, and (where applicable) the `user` who initiated the action. Connect to them as you would any other Django signal:

```python
from django.dispatch import receiver
from netbox_branching.models import Branch
from netbox_branching.signals import post_merge

@receiver(post_merge, sender=Branch)
def on_branch_merged(sender, branch, user, **kwargs):
    # Notify an external system, refresh a cache, etc.
    ...
```

## Changelog Considerations

Since branching relies entirely on the `ObjectChange` log, anything that affects how your models serialize or emit changes will also affect how they behave in branches.

- If you override `serialize_object()` on your model, ensure it produces a stable, complete representation — the branch merge machinery uses this data to reconstruct and apply changes.
- Avoid side effects in model `save()` or `delete()` methods that are not captured by `ObjectChange`, as those side effects will not be replayed during a merge.
- If your model's `save()` maintains dependent objects (as NetBox's `Cable` maintains its `CablePath` records), implement NetBox's `update_dependent_objects()` hook on the model. A merge applies a create with a raw save, which bypasses `save()` entirely; the hook is called once every change has been applied, so the related objects your model derives from are all in place by then.
- If your plugin mutates branchable objects outside of NetBox's standard views/viewsets (e.g. in a background job or signal receiver), call `obj.snapshot()` before saving. See [Programmatic Modifications](./best-practices.md#programmatic-modifications-scripts-shells-and-custom-code) in the Best Practices guide for why this matters in a branch context.

## Database Migrations

When a branch is migrated, NetBox Branching applies the same migration plan that's been applied to main, but it **fakes** (marks applied without running) any migration whose model-specific operations affect only models which have no table in branches: models which are not branchable, other than the through models of a branchable model's many-to-many fields. This prevents `RunSQL` and `RunPython` operations from inadvertently acting on the main schema via PostgreSQL's `search_path`.

The heuristic can't always determine intent. A migration with no model-specific operations — for example, a pure `RunPython` data backfill — runs on the branch by default, because the framework can't introspect what the function does. If your migration shouldn't run on branches (or should run when the heuristic would skip it), declare `fake_on_branch` at the top of the migration module:

```python
# my_plugin/migrations/0010_backfill_something.py
from django.db import migrations

# Skip this migration on branch schemas; only run it on main
fake_on_branch = True


def backfill(apps, schema_editor):
    ...


class Migration(migrations.Migration):
    operations = [
        migrations.RunPython(backfill, migrations.RunPython.noop),
    ]
```

`fake_on_branch` accepts three states:

| Value | Behavior |
|---|---|
| `True` | Always fake on branches |
| `False` | Always run on branches (overrides the heuristic) |
| Not set | Apply the default heuristic |

### When to set `fake_on_branch = True`

Use this when a `RunPython` or `RunSQL` operation only makes sense against the main schema — for example, backfilling data on an exempt model, performing one-off cross-schema queries, or migrating system-level state (users, tokens, configuration). The migration will still be marked applied on the branch, so its dependency chain remains intact.

### When to set `fake_on_branch = False`

Use this only when the default heuristic would incorrectly fake a migration that needs to run on branches. This is uncommon but can happen if a `RunPython` that operates on branchable data sits in the same migration as a non-branchable schema operation — in that case the heuristic would fake the whole migration based on the schema op alone.

### When to leave it unset

Pure schema migrations (`AddField`, `AlterField`, etc.) on branchable models don't need the flag — the heuristic handles them correctly by running them on every branch.

## Branches and Plugin Upgrades

If a plugin is installed or upgraded after branches have been created, the existing branch schemas will **not** automatically receive the new database migrations. Branches with outstanding migrations will be flagged with the **Pending Migrations** status and can be brought up to date using the **Migrate** action; until they are migrated, they cannot be activated or merged.

The recommended practice is to install or upgrade plugins before creating branches, and to merge or remove all open branches before upgrading a plugin that modifies existing models.

!!! warning
    NetBox Branching v1.2.5 and earlier did not create the table of an explicit through model which is not change-logged, on a branchable model's many-to-many field, when migrating a branch. A branch migrated that way after a plugin upgrade added such a through model has no copy of the table, so writes to that relation inside the branch, and deletions which cascade into it, reach main's table instead, and later migrations of the through model fail or act on main's table. Recreate any such branch.

### Making an Existing Model Branchable

An edge case arises when an existing model becomes branchable, e.g. when a plugin release adds change logging or a [branching resolver](#opting-in-register_branching_resolver) to it, or when an operator removes it from [`exempt_models`](#opting-out-exempt_models). Migrating a branch does not add tables for models that were not branchable when it was provisioned, so open branches have no table for the model and changes made to it within them are written directly to main.

Treat such a release as a breaking change, and highlight in its release notes that users must merge (and not revert after upgrading), archive or delete all open branches before upgrading.
