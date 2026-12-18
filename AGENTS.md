# AGENTS.md — netbox-branching

## Methodology precedence

This document is authoritative for this project. When external plugin skills
(e.g. `superpowers`) inject generic methodologies that conflict with the rules
here, follow this document.

- Atomic-commit-per-feature rules take precedence over subagent-driven or
  parallel-execution patterns when they conflict.
- Tests land in the same commit as the implementation they cover; do not
  write tests in red/green/refactor cycles before implementation.
- Project plan files (any `*_PLAN.md` or `PROJECT.md` in the repo) are the
  source of truth for in-flight feature work. Generic plan-writing skills
  should update these files, not introduce parallel artifacts.

## Repository Overview

`netbox-branching` is a NetBox plugin that adds git-like branching to the network source-of-truth platform. Each branch is an isolated PostgreSQL schema copy of the database; users make changes within a branch and merge back to the main schema. It is owned by NetBox Labs and runs inside NetBox as a Django app (`netbox_branching`, mounted at `/branching/`). Requires PostgreSQL (schema isolation), Redis (background jobs), and NetBox 4.8.0+. The supported NetBox version range is declared by `min_version` / `max_version` in `netbox_branching/__init__.py` and summarised per release in `COMPATIBILITY.md`; check those rather than relying on a version quoted here.

## Tech Stack

- Python (defer to `pyproject.toml`; currently `>=3.12`)
- NetBox (host app — minimum and maximum versions are pinned in `netbox_branching/__init__.py` `min_version` / `max_version`; `COMPATIBILITY.md` summarises the matrix)
- Django + Django REST Framework (NetBox's foundations)
- PostgreSQL (required — branch isolation depends on schema-level separation)
- Redis (required — background jobs use NetBox's job queue)
- Django's built-in test runner (`django.test.TestCase`-based, run via `manage.py test`)
- ruff for lint + format, plus djlint, codespell, yamllint and django-upgrade, all driven by
  pre-commit (`.pre-commit-config.yaml`; tool config lives in `pyproject.toml`, except yamllint's,
  which lives in `.yamllint`)
- Zensical for user-facing docs (reads `mkdocs.yml`; NetBox core made the same move in 4.6)

Defer all version pins to `pyproject.toml` and `netbox_branching/__init__.py`.

## Repository Map

```text
.
├── netbox_branching/          — The Django app.
│   ├── __init__.py            — PluginConfig (name, version, min/max NetBox); validates settings in ready().
│   ├── choices.py             — ChoiceSet subclasses (branch status, merge strategy, event type).
│   ├── constants.py           — BRANCH_ACTIONS list.
│   ├── contextvars.py         — active_branch ContextVar (propagates through async automatically).
│   ├── database.py            — BranchAwareRouter — custom Django database router.
│   ├── error_report.py        — Error reporting helpers.
│   ├── events.py              — BranchEvent creation and management.
│   ├── filtersets.py          — BranchFilterSet, BranchEventFilterSet, ChangeDiffFilterSet.
│   ├── jobs.py                — AsyncJob subclasses: Provision, Sync, Merge, Revert, Migrate.
│   ├── middleware.py          — BranchMiddleware: per-request branch context activation.
│   ├── navigation.py          — Plugin menu definition.
│   ├── object_actions.py      — ObjectAction subclasses for object-level buttons (branch operations).
│   ├── pk_allocation.py       — Primary key allocator for objects created in a branch.
│   ├── search.py              — SearchIndex registrations.
│   ├── signal_receivers.py    — Django signal handlers (post_save, pre_delete, etc.).
│   ├── signals.py             — Pre/post branch operation signals (pre_sync, post_merge, etc.).
│   ├── template_content.py    — PluginTemplateExtension registrations.
│   ├── urls.py                — Top-level URL routing.
│   ├── utilities.py           — DynamicSchemaDict, branch activation helpers, change replay.
│   ├── views.py               — All UI views.
│   ├── webhook_callbacks.py   — Webhook/event rule integration.
│   ├── backends/
│   │   ├── __init__.py        — get_branching_backend() — resolves & caches the configured backend.
│   │   ├── base.py            — BranchingBackend ABC (the branch-isolation contract).
│   │   └── schema.py          — SchemaBranchingBackend (default; PostgreSQL schema replication).
│   ├── api/
│   │   ├── serializers.py
│   │   ├── urls.py            — NetBoxRouter registrations.
│   │   └── views.py           — BranchViewSet (with sync/merge/revert/migrate actions).
│   ├── forms/
│   │   ├── bulk_edit.py
│   │   ├── bulk_import.py
│   │   ├── filtersets.py      — Filter forms for list views.
│   │   ├── misc.py
│   │   └── model_forms.py
│   ├── merge_strategies/
│   │   ├── strategy.py        — Abstract MergeStrategy base class.
│   │   ├── iterative.py       — IterativeMergeStrategy (default).
│   │   └── squash.py          — SquashMergeStrategy.
│   ├── migrations/            — Django schema migrations (0001–0012).
│   ├── models/
│   │   ├── __init__.py        — Star-imports every submodule.
│   │   ├── branches.py        — Branch, BranchEvent.
│   │   └── changes.py         — ObjectChange (proxy), ChangeDiff, AppliedChange.
│   ├── tables/
│   │   ├── columns.py
│   │   └── tables.py
│   ├── templatetags/
│   │   ├── branch_buttons.py
│   │   └── branch_filters.py
│   ├── templates/netbox_branching/
│   │   ├── attrs/             — Templates for custom ObjectAttribute renderers.
│   │   ├── buttons/
│   │   ├── inc/
│   │   └── panels/            — Templates for the declarative-layout panels in ui/.
│   ├── ui/
│   │   ├── attrs.py           — ObjectAttribute subclasses used by the Branch panel.
│   │   └── panels.py          — Panel subclasses for the branch, change diff and merge report layouts.
│   └── tests/
│       ├── utils.py                    — Shared test utilities.
│       ├── test_api.py
│       ├── test_backends.py
│       ├── test_branches.py
│       ├── test_changediff.py
│       ├── test_config.py
│       ├── test_connection_lifecycle.py
│       ├── test_events.py
│       ├── test_filtersets.py
│       ├── test_iterative_merge.py
│       ├── test_non_branched_models.py
│       ├── test_pk_allocation.py
│       ├── test_query.py
│       ├── test_related_models.py
│       ├── test_request.py
│       ├── test_squash_merge.py
│       ├── test_sync.py
│       └── test_views.py
├── docs/                      — Zensical docs site.
│   ├── models/                — Per-model documentation.
│   ├── using-branches/        — User guides.
│   ├── development/           — Contributing (includes CONTRIBUTING.md) and releasing guides.
│   └── releases.md            — Change log.
├── testing/
│   └── configuration.py       — NetBox config used by the test workflow.
├── scripts/                   — Packaging verification scripts run by release.yaml.
│   ├── verify_release_tag.py  — Tag ↔ pyproject ↔ AppConfig ↔ wheel version consistency.
│   └── verify_wheel_contents.py — Wheel ships templates/migrations, not tests or bytecode.
├── .github/
│   ├── workflows/             — test.yml, release.yaml, claude-review.yml, enforce-milestone.yml,
│   │                              no-blank-issue.yml.
│   ├── ISSUE_TEMPLATE/        — Issue forms.
│   ├── labels.yml             — Canonical NBL issue label set (applied with `gh label clone`).
│   └── pull_request_template.md
├── .copier-answers.yml        — Scaffold tracking; see "Scaffold" below. Never hand-edit.
├── .pre-commit-config.yaml    — Lint/format hook stack.
├── .yamllint                  — YAML lint rules for the yamllint hook.
├── AGENTS.md                  — This file.
├── CLAUDE.md                  — Shim that pulls in this file.
├── COMPATIBILITY.md           — Plugin → NetBox version matrix.
├── CONTRIBUTING.md            — Contribution guide (scaffold-rendered; included by docs/development/contributing.md).
├── mkdocs.yml                 — Docs config (read by Zensical).
└── pyproject.toml             — Plugin metadata, dependencies, and all tool config.
```

## Architecture

### Database Isolation

The isolation *mechanism* lives behind a pluggable seam (`backends/`); everything above it — change tracking, merge strategies, status transitions, signals — is backend-agnostic.

- **`BranchingBackend`** (`backends/base.py`): The ABC. Four abstract methods (`provision`, `deprovision`, `get_connection_alias`, `get_connection_config`) plus overridable defaults, notably `owns_connection_alias`, `routes_model`, `allow_migrate`, `allocate_pks`, `get_pending_migrations`, `apply_migrations`, `validate_configuration`, `get_detail_fields` and `get_api_fields`. Subclasses also declare a `connection_alias_prefix`. Its docstring states the four invariants an implementation must satisfy (global PK allocation, empty changelog on a fresh branch, non-branched models staying current, and branch identity assigned at provisioning time — `provision()` must assign `Branch.backend_id`).
- **`get_branching_backend()`** (`backends/__init__.py`): Resolves `PLUGINS_CONFIG['netbox_branching']['backend']`, caching one instance per import path and clearing the cache on Django's `setting_changed`.
- **`SchemaBranchingBackend`** (`backends/schema.py`): The default and only shipped backend. Gives each branch its own PostgreSQL schema (e.g. `branch_abc123`) populated by replicating main's branchable tables, addressed by a `schema_<schema name>` connection alias whose `search_path` is `<branch>,<main>`. `generate_branch_id()` mints the short random identifier that names the schema; the 63-byte PostgreSQL identifier limit is enforced in `provision()`.

`pk_allocation.py` registers a NetBox primary key allocator (`allocate_branch_pks`) which hands every object the ORM inserts over a branch connection to `backend.allocate_pks()`. The default draws the key from main's sequence for the table, which upholds global PK allocation for any table a branch shares with main, including ones created after provisioning.

Two components sit on top of the seam and must be configured in the host NetBox instance:

- **`DynamicSchemaDict`** (`utilities.py`): A `dict` subclass wrapping `DATABASES`. Any lookup the backend claims via `owns_connection_alias()` is handed to `get_connection_config()`; anything else falls through to `dict.__getitem__`. Both methods resolve the backend lazily and no-op while `settings.configured` is False, because NetBox's settings module reads `DATABASES['default']` while still executing.
- **`BranchAwareRouter`** (`database.py`): A Django database router that intercepts all queries, checks the current `active_branch` context variable, and returns `backend.get_connection_alias(branch)` for any model the backend `routes_model()`. Its `allow_migrate()` establishes that the alias belongs to the configured backend and then defers to `backend.allow_migrate()`, so which migrations run inside a branch is backend policy.

`AppConfig.ready()` calls `get_branching_backend().validate_configuration()`, which for the schema backend raises `ImproperlyConfigured` if `DATABASES` is not a `DynamicSchemaDict`, if `BranchAwareRouter` is absent from `DATABASE_ROUTERS`, or if `provision_workers` is invalid.

Note the split contract on the two connection methods: `get_connection_alias(branch)` always has a `Branch` row in hand and *may* query the database (it is where a backend reads `Branch.connection_params`); `get_connection_config(alias, default_config)` runs inside Django's connection-creation path and **must not**, since that recurses. `BranchingBackend` provides an `asgiref.local.Local`-backed registry (`register_connection_params` / `get_registered_connection_params`) to bridge the two, and `invalidate_connection(alias)` to discard an entry along with the connection built from it — which a backend calls from its own `deprovision()`, and whenever an endpoint moves.

### Context Management

- `contextvars.py`: Holds `active_branch` as a `ContextVar` — propagates through async code automatically.
- `middleware.py`: `BranchMiddleware` reads the active branch from cookies/query params and sets the context variable for each request, then restores it on teardown.
- `utilities.py`: `activate_branch()` / `deactivate_branch()` provide programmatic context switching used by jobs and tests.

### Branch Lifecycle

```
NEW → PROVISIONING → READY → (SYNCING / MIGRATING / MERGING / REVERTING) → MERGED or ARCHIVED
```

Transitional statuses (`PROVISIONING`, `SYNCING`, `MIGRATING`, `MERGING`, `REVERTING`) indicate a background job is in progress. `PENDING_MIGRATIONS` and `FAILED` are additional terminal-adjacent states.

Branch operations run as background jobs in `jobs.py`:

| Job class | Operation |
|---|---|
| `ProvisionBranchJob` | Create the schema and copy the database |
| `SyncBranchJob` | Pull changes from main into the branch |
| `MergeBranchJob` | Apply branch changes to main |
| `RevertBranchJob` | Undo a merged branch's changes |
| `MigrateBranchJob` | Apply outstanding Django migrations to the branch schema |

### Merge Strategies (`merge_strategies/`)

Pluggable strategy pattern with an abstract base in `strategy.py`. Selected per-branch via `Branch.merge_strategy`:

- **`IterativeMergeStrategy`** (default): Replays `ObjectChange` log entries in chronological order, one at a time.
- **`SquashMergeStrategy`**: Collapses all per-object changes into a single create/update/delete operation before applying. Handles dependency ordering via `CollapsedChange`.

Both strategies work by replaying NetBox's built-in `ObjectChange` audit trail. The abstract base provides `_clean()` post-merge cleanup; subclasses implement `merge()` and `revert()`.

### Change Tracking (`models/changes.py`)

- **`ObjectChange`** — Proxy of NetBox's built-in `ObjectChange` model. Adds `apply()`, `undo()`, and `migrate()` methods used by merge strategies.
- **`ChangeDiff`** — Tracks per-object diffs between a branch and main. Used for conflict detection: a conflict exists when the same object is modified in both main and the branch since the last sync.
- **`AppliedChange`** — Records which changes have been applied to branch schemas, enabling idempotent sync/migrate operations.

### Signals (`signals.py`)

The plugin exposes pre/post signals for every branch lifecycle operation, enabling integration by third-party code:

`pre_provision` / `post_provision`, `pre_deprovision` / `post_deprovision`, `pre_sync` / `post_sync`, `pre_migrate` / `post_migrate`, `pre_merge` / `post_merge`, `pre_revert` / `post_revert`

### Branch Action Validators

Callable validators can be registered for each action (`sync`, `merge`, `migrate`, `revert`, `archive`) via `PLUGINS_CONFIG`. These are loaded in `AppConfig.ready()` via `Branch.register_preaction_check()` and called before the corresponding job is enqueued. See `docs/plugin-development.md` for the validator signature.

### Key Files

| File | Role |
|---|---|
| `netbox_branching/__init__.py` | Plugin AppConfig, settings validation, signal registration |
| `netbox_branching/backends/base.py` | `BranchingBackend` ABC — the branch-isolation contract and its invariants |
| `netbox_branching/backends/schema.py` | `SchemaBranchingBackend` — default backend: schema provisioning, migration, connection config |
| `netbox_branching/database.py` | `BranchAwareRouter` — branch connection routing |
| `netbox_branching/middleware.py` | Request-level branch activation |
| `netbox_branching/utilities.py` | `DynamicSchemaDict`, branch activation helpers, change replay |
| `netbox_branching/models/branches.py` | `Branch` and `BranchEvent` models |
| `netbox_branching/models/changes.py` | `ObjectChange` proxy, `ChangeDiff`, `AppliedChange` |
| `netbox_branching/merge_strategies/` | Pluggable merge implementations |
| `netbox_branching/jobs.py` | Background AsyncJob subclasses |
| `netbox_branching/signal_receivers.py` | Django ORM signal handlers |
| `testing/configuration.py` | Test NetBox configuration |

## Commands

There is no Justfile/Makefile in this repo; commands are raw. Run the `manage.py` ones from the root of a NetBox checkout that has this plugin installed in editable mode, with this repo's `testing/configuration.py` loaded via `NETBOX_CONFIGURATION=configuration` and `PYTHONPATH=<this repo>/testing` — the same way CI does it. The rest run from this repo.

| Command | What it does |
|---|---|
| `pip install -e '.[dev,test,docs]'` (from this repo) | Install the plugin in editable mode with all extras |
| `pre-commit install` | Install the git hooks (one time) |
| `pre-commit run --all-files` | Run the full lint/format stack |
| `python netbox/manage.py test netbox_branching.tests --keepdb` | Run the full test suite |
| `python netbox/manage.py test netbox_branching.tests.test_branches --keepdb` | Run a single test module |
| `ruff check` | Lint only (also runs via pre-commit) |
| `ruff format` | Format only (also runs via pre-commit) |
| `python netbox/manage.py makemigrations netbox_branching` | Generate Django migrations after model changes |
| `python netbox/manage.py migrate` | Apply migrations |
| `python netbox/manage.py runserver` | Start NetBox locally with the plugin loaded |
| `zensical serve` | Preview the user docs |
| `zensical build --strict` | Build static docs site |
| `python -m build` | Build sdist + wheel (matches the release workflow) |

## Development

NetBox plugins must run inside a NetBox checkout. The reproducible setup mirrors what CI does (`.github/workflows/test.yml`):

1. Clone NetBox alongside this repo: `git clone https://github.com/netbox-community/netbox.git`
2. Point NetBox at this repo's `testing/configuration.py` without touching the NetBox checkout:
   ```
   export NETBOX_CONFIGURATION=configuration
   export PYTHONPATH="$PWD/netbox-branching/testing"
   ```
   (Symlinking the file into `netbox/netbox/netbox/configuration.py` also works, but it overwrites
   whatever configuration that checkout already has.)
3. Install NetBox's requirements: `pip install -r netbox/requirements.txt`
4. Install this plugin in editable mode: `pip install -e '.[dev,test,docs]'`
5. Provision PostgreSQL (`netbox` / `netbox` / `netbox`) and Redis on localhost (default ports)
6. Run migrations and start the dev server

The `testing/configuration.py` sets `PLUGINS = ['netbox_branching']`, configures `DATABASES` as a `DynamicSchemaDict`, and adds `BranchAwareRouter` to `DATABASE_ROUTERS`.

After model changes, generate a migration with `python netbox/manage.py makemigrations netbox_branching`
(`testing/configuration.py` sets `DEVELOPER = True`, which NetBox requires for it). Generate migrations
against a NetBox 4.8.0 checkout, so every core migration they depend on exists at the declared floor.

## Testing

- Tests use `django.test.TestCase`, **not** pytest. Suites live in `netbox_branching/tests/`.
- `tests/plugin_testing.py` provides plugin-namespace-aware bases (`PluginTestCases`,
  `PluginAPIViewTestCases`) that route `reverse()` through `plugins:` / `plugins-api:`.
  Use these instead of re-implementing `_get_base_url()` per test case.
- Run via NetBox's test runner: `python netbox/manage.py test netbox_branching.tests --keepdb`. The `--keepdb` flag preserves the test database and branch schemas between runs, which is important for speed.
- The runner uses NetBox's settings and creates a real PostgreSQL test database — branch schema provisioning and teardown happen against a real database. Do not mock the database.
- `testing/configuration.py` uses Redis databases 15 (tasks) and 14 (cache) instead of NetBox's default 0 and 1, so tests never share queues or cache with a NetBox that uses them.
- **Query-count baselines.** View and REST API list tests assert each model's SQL query count against a
  baseline in `netbox_branching/tests/query_counts.json`. After you add or change a model with a list view,
  regenerate it by running the suite once with `UPDATE_QUERY_COUNTS=1` (serially; the recorder rejects
  `--parallel`), then commit the updated file:

  ```
  UPDATE_QUERY_COUNTS=1 python netbox/manage.py test netbox_branching.tests --keepdb
  ```
- Test modules:

| Module | Coverage area |
|---|---|
| `test_api.py` | REST API endpoints (CRUD, sync/merge/revert/migrate actions) |
| `test_backends.py` | Branching backend resolution, the schema backend's connection addressing and config validation, and delegation from `Branch`/`BranchAwareRouter` |
| `test_branches.py` | Branch model operations and lifecycle |
| `test_changediff.py` | `ChangeDiff` conflict detection |
| `test_config.py` | Plugin configuration validation |
| `test_connection_lifecycle.py` | Database connection management |
| `test_events.py` | `BranchEvent` creation |
| `test_filtersets.py` | Filterset functionality |
| `test_iterative_merge.py` | Iterative merge strategy (comprehensive) |
| `test_non_branched_models.py` | Branch references to, and reads of, non-branched rows main gained after provisioning |
| `test_pk_allocation.py` | Primary keys of objects created in a branch |
| `test_query.py` | Branch-aware query routing |
| `test_related_models.py` | Related model handling across schemas |
| `test_request.py` | Request-level branch context |
| `test_squash_merge.py` | Squash merge strategy (comprehensive) |
| `test_sync.py` | Branch sync operations (comprehensive) |
| `test_views.py` | Web views |

### Reporting test results

When reporting test results to a human reviewer, include:

- The exact command run.
- The working directory.
- Pass/fail count.
- The full failure output for any failing test.

Do not claim a test passed without running it.

## CI/CD

GitHub Actions workflows in `.github/workflows/`:

- **`test.yml`** — Runs on every PR. Two jobs, the second gated on the first:
  - *Lint*: Python 3.12, runs the full `pre-commit` stack (which includes `zensical build`).
  - *Test*: Matrix of Python 3.12, 3.13, 3.14 against NetBox `main` only (a pinned release would break on features gated on unreleased NetBox changes), each split into three shards that run on separate runners (`merge-squash`, `merge-iterative`, and `rest`; the module lists live in `TEST_SHARDS` in the workflow, and `rest` runs every module the other two don't claim). Each shard spins up PostgreSQL + Redis services, installs the plugin editable, loads `testing/configuration.py` via `NETBOX_CONFIGURATION` + `PYTHONPATH` (no symlink), and runs `python netbox/manage.py test <shard modules> --keepdb`. It can be pointed at another ref with a `test-against:<ref>` PR label. There is no `workflow_dispatch` trigger: running a caller-chosen ref in the default branch's context lets it write to the Actions cache (CodeQL `actions/cache-poisoning`). The Python 3.14 shards collect coverage, which the `coverage` job combines into one report. The suite is not run with `--parallel`: provisioning serialises on PostgreSQL DDL, so in-runner workers barely help.
  - *Coverage report*: combines the per-shard coverage data files and prints the report.
- **`release.yaml`** — Driven by pushing a `v*` tag, not by publishing a GitHub release, so pre-releases follow the same automated path as final releases. Builds sdist + wheel with `python -m build`, runs `twine check --strict` (a warning fails the run), verifies the tag against the version declared in `pyproject.toml`, `AppConfig.version` and the wheel metadata (`scripts/verify_release_tag.py`), verifies the wheel's contents (`scripts/verify_wheel_contents.py`), rebuilds a wheel from the sdist, and smoke-tests a clean `--no-deps` install whose installed tree is held to the same content checks as the wheel. Only then does it publish to PyPI using OIDC trusted publishing and attach the artifacts to the GitHub release, drafting an empty one (marked as a pre-release when PEP 440 says the version is one) if the tag doesn't already have a release. Release notes are never generated — they are written by hand. Also runs — build and verification only, no publish — on pull requests that touch packaging inputs, which catches a version bump applied to only one of the two declaration sites. A `workflow_dispatch` from a `v*` tag publishes to Test PyPI instead, as an opt-in rehearsal.
- **`claude-review.yml`** — Claude Code automation hook; triggers on issue/PR comments mentioning `@claude`.

## Scaffold

This repo is tracked against [`netbox-plugin-scaffold`](https://github.com/netboxlabs/netbox-plugin-scaffold)
via `.copier-answers.yml`. Pull scaffold improvements with:

```
copier update --trust
```

`.copier-answers.yml` is generated — change the answers by re-running Copier, not by editing it:
`copier update --trust --defaults --vcs-ref=:current: --data <answer>=<value>` from a clean tree.

This plugin is source-available, so `commercial` must stay `false`: it selects the NetBox Limited
Use License in `LICENSE.md`, `CONTRIBUTING.md` (and its docs page) and the bug report's volunteer
checkbox. With `true`, an update relicenses the plugin as proprietary.

A few surfaces are deliberately divergent and any `copier update` that touches them must be
resolved in this repo's favour:

| Surface | Why it diverges |
|---|---|
| `.github/workflows/release.yaml` | Publishes on a `v*` tag push rather than a published GitHub release, runs the `scripts/` tag and wheel checks, rehearses on Test PyPI from a tag, and drafts the GitHub release when the tag has none. Keep the `.yaml` name, which the PyPI trusted publisher is registered against; reject the scaffold's `release.yml`. |
| `docs/development/releasing.md` | Documents the `release.yaml` flow above. |
| `.github/workflows/test.yml` | Tests NetBox `main` only (the scaffold's `netbox_test_min_ref` / `netbox_test_max_ref` legs break as soon as a feature depends on unreleased NetBox changes), splits each Python version into shards, caches the test database, takes a `test-against:<ref>` PR label, pins PostgreSQL, checks out with `persist-credentials: false`, and combines coverage in a separate job. |
| `pyproject.toml` `[project].name` | Must stay `netboxlabs-netbox-branching`; the scaffold derives it from `repo_slug`. |
| `pyproject.toml` `[tool.setuptools]` | Kept as-is because `scripts/verify_wheel_contents.py` asserts against this exact packaging shape. |
| `pyproject.toml` `[tool.check-manifest]` | Also ignores `docs/using-branches/`, `docs/media/`, `scripts/` and `.github/workflows/*.yaml` (for `release.yaml`), none of which the scaffold has. |
| `pyproject.toml` `[tool.codespell]` | Ignores `ot`, the conventional loop variable for a NetBox `ObjectType`. |
| `pyproject.toml` `[tool.coverage.run]` | Omits the scaffold's `concurrency`, `parallel` and `sigterm` settings; the suite never runs with `--parallel` (see CI/CD). |
| `pyproject.toml` `[tool.djlint]` | Also ignores `H021`, `T002` and `T003`, matching NetBox core's template style. |
| `netbox_branching/__init__.py` | Keeps the scaffold's header and `AppConfig` attributes through `max_version`, which Copier updates; everything after them is hand-maintained. |
| `testing/configuration.py` | Wraps `DATABASES` in `DynamicSchemaDict` and adds `BranchAwareRouter`, which branching requires. |
| `README.md` | Plugin-specific content; keeps the scaffold's Support and License sections. |
| `AGENTS.md`, `COMPATIBILITY.md`, `docs/index.md`, `docs/configuration.md` | Plugin-specific content; the scaffold's placeholders are rejected. |
| `docs/features.md`, `docs/quickstart.md` | Intentionally omitted; the plugin's own pages cover them. |
| `mkdocs.yml` | Plugin nav, plus its own theme features, palette, emoji and Mermaid settings. |
| `CONTRIBUTING.md` | Runs the tests with `--keepdb`, points to the `DynamicSchemaDict` / `BranchAwareRouter` settings, and notes that PRs are squash-merged. |
| `.gitignore` | Also ignores `sdist-wheel/` (release workflow output) and local agent state. |
| `.pre-commit-config.yaml` | Excludes `tests/utils.py` from the test-naming hook and adds the Zensical build hook. |

The scaffold's `graphql/` package is intentionally omitted; this plugin has no GraphQL surface. The `ui/` package is
maintained by hand (see below), so reject the scaffold's stub for it too.

## Common Tasks

### Add a new model

1. Add the model to `models/branches.py` or `models/changes.py` (or a new module imported from `models/__init__.py`). Use NetBox's `PrimaryModel` for full features or `BaseModel` for auxiliary tables.
2. Run `python netbox/manage.py makemigrations netbox_branching`.
3. Wire up the rest of the surface area: `filtersets.py`, `forms/model_forms.py`, `forms/filtersets.py`, `tables/tables.py`, `api/serializers.py`, `api/urls.py`, `urls.py`, `navigation.py`, and a per-model template under `templates/netbox_branching/`.
4. Register a `SearchIndex` in `search.py` if the model should appear in NetBox's global search.
5. Add tests covering model logic, API, filtersets, and views.

### Add a REST API endpoint

1. Add the serializer to `api/serializers.py` — `NetBoxModelSerializer` for `PrimaryModel`.
2. Add the viewset to `api/views.py`. For custom actions (sync, merge, etc.) use `@action(detail=True, methods=['post'])`.
3. Register the route in `api/urls.py` via the `NetBoxRouter`.
4. Ensure a corresponding `FilterSet` exists in `filtersets.py`; add explicit `<field>_id = ModelMultipleChoiceFilter(field_name='<field>', ...)` for FK filters.
5. Add an integration test in `tests/test_api.py`.

### Add a branch action validator

1. Write a callable with signature `def my_validator(branch, user, **kwargs)` that raises `ValidationError` to block the action.
2. Users configure it in `PLUGINS_CONFIG['netbox_branching']['<action>_validators'] = ['myapp.validators.my_validator']`.
3. The plugin loads and registers validators in `AppConfig.ready()` — no code changes required in the plugin itself.
4. Document the validator contract in `docs/plugin-development.md`.

### Bump the supported NetBox version

1. Record the new range with Copier from a clean tree, e.g.
   `copier update --trust --defaults --vcs-ref=:current: --data netbox_max_version=X.Y.99 --data netbox_test_max_ref=vX.Y.Z`
   (raise the floor with `netbox_min_version`, `netbox_test_min_ref` and `django_version`). Copier updates
   `min_version` / `max_version` in `netbox_branching/__init__.py`. It conflicts in `README.md`,
   `docs/index.md` and `AGENTS.md`, where the scaffold's placeholder text meets this plugin's own content:
   keep the plugin content, and update any NetBox versions it mentions to the new range.
2. Update `COMPATIBILITY.md`.
3. Run the suite locally against the new version.
4. Drop any shims and version-gated tests that exist only for the now-unsupported NetBox versions.
5. Note any compatibility changes or breaking changes in `docs/releases.md`.

### Cut a release

Follow the release checklist in [`docs/development/releasing.md`](./docs/development/releasing.md). Its version bump
is one Copier command, run from a clean working tree:

```
copier update --trust --defaults --vcs-ref=:current: --data version=X.Y.Z
```

## Where to Fix Bugs

Before writing a fix, decide whether it belongs in this plugin, in NetBox, or in both. Read the
NetBox checkout next to this repo. Don't stop at what the plugin can see.

- **ObjectChange ordering or gaps usually point to NetBox.** Merge, sync and revert replay NetBox's
  change log. If a bug comes from records that are out of order, missing, duplicated, or carry an
  empty or stale `prechange_data` / `postchange_data`, find where NetBox writes them (signal
  handlers, `snapshot()`, `save()` / `delete()` overrides) and fix it there. Don't paper over a bad
  log in the merge strategies. Handle logs that already exist in the plugin only when they have to
  keep working, and say so in the PR.
- **Keep the plugin model-agnostic.** Don't special-case NetBox models (`if model is Cable`,
  `isinstance(obj, Interface)`, checks on `app_label` / `model_name`, lists of model names). Fix the
  general class of problem by relying on things any model can have: field types, FK and generic
  relations, change-log semantics, `ObjectType.features`, DB constraints and triggers. If the plugin
  doesn't have enough information to do this, add a generic hook or fix the behaviour in NetBox
  (or both) rather than hard-coding the model here. If a model-specific check really can't be
  avoided, flag it in the PR as a known compromise and point to the NetBox issue that would remove
  it.

## Conventions and Patterns

- **Plugin code stays in the plugin package.** Don't monkey-patch NetBox.
- **Use NetBox's mixins and base classes** (`PrimaryModel`, `BaseModel`, `NetBoxModelSerializer`, `NetBoxModelFilterSet`) rather than re-implementing behaviour.
- **All UI views use `@register_model_view`** from `utilities.views`. All views live in `views.py`.
- **Detail views use declarative layouts.** `BranchView`, `ChangeDiffView` and `BranchJobReportView` declare a
  `layout` built from `netbox.ui` panels plus the plugin's own `Panel` subclasses in `ui/panels.py`; the
  per-model templates only override blocks the layout cannot express (alerts, extra control buttons, title).
- **FK filters** must declare an explicit `<field>_id = ModelMultipleChoiceFilter(field_name='<field>', ...)` in the filterset; do not rely on `Meta.fields` to auto-generate `_id` variants.
- **Signal receivers** for Django ORM events (`post_save`, `pre_delete`, etc.) live in `signal_receivers.py` and are imported in `AppConfig.ready()`.
- **Branch operation signals** (pre/post lifecycle events) are defined in `signals.py` and documented for third-party use.
- **Object-level buttons** are `ObjectAction` subclasses in `object_actions.py`, paired with templates in
  `templates/netbox_branching/buttons/`.
- **Cross-model UI extensions** live in `template_content.py`.
- **Search registration** lives in `search.py`.
- **Permissions** use NetBox's standard model permissions (`netbox_branching.view_branch`, etc.).
- **Exempt models.** Plugin models that should not be branched must be listed in `PLUGINS_CONFIG['netbox_branching']['exempt_models']`. Other plugin authors are responsible for configuring this for their own models.
- **Migrations.** No squashing has been done; migrations are sequential (0001–0012). Write data migrations using `apps.get_model(...)` and `get_or_create` — ContentType rows may not exist at migration time.
- **Connection cleanup.** Branch database aliases are dynamically created and not in `DATABASES.keys()`, so Django's built-in `close_old_connections()` misses them. `close_old_branch_connections()` in `utilities.py` is connected to `request_started`/`request_finished` signals to plug this leak (see issue #358).
- **Linting.** All tool config lives in `pyproject.toml` except yamllint's (`.yamllint`); there is deliberately no `ruff.toml`. Ruff runs with `preview = true`, line length 120, single quotes, LF endings, and the scaffold's rule set (pycodestyle, pyflakes, isort, pyupgrade, comprehensions, return, simplify, pathlib, bugbear and logging subsets). Ignored: `F403`, `F405`, `RET504`, `SIM102`, `SIM114`, `UP032`. NetBox core apps and `netbox_branching` are both treated as first-party for import sorting. Run everything with `pre-commit run --all-files` rather than invoking the tools individually.
- **Backwards compatibility for one minor.** Breaking API changes get at least one minor release's worth of
  deprecation warning before removal.
- **Generated files.** Deleting or renaming a file that Copier generated stops its scaffold updates. To take one back, see
  [Taking back a declined file](https://github.com/netboxlabs/netbox-plugin-scaffold/blob/main/docs/maintainer-guide.md#taking-back-a-declined-file).

## Branch and PR Conventions

- Branch naming for issue-linked changes: `<issue-number>-short-description` (for example `1234-cleared-fields`).
- Ask the user for the issue number when it is not given. Never pick one yourself.

### PR descriptions

Follow [the PR template](./.github/pull_request_template.md). Summarize what changes and the resulting behavior, usually
in one or two short paragraphs. Include only the context needed to understand the change, and leave the full problem
statement in the linked issue. Avoid repeating the issue, narrating the diff, or listing every test. Include design
decisions, compatibility notes, and meaningful validation results where they help reviewers.

### Commit messages and PR titles

For issue-linked changes, follow the traditional [Git commit-message guidelines](https://cbea.ms/git-commit/) with
NetBox's issue-prefixed subject format:

- Use `Fixes #<issue-id>: <summary>` for bug fixes and `Closes #<issue-id>: <summary>` for all other issue types, such
  as features, housekeeping, and documentation. Use the same wording for the PR title and final commit subject (PRs are
  squash-merged, so the title becomes the commit subject).
- Write the summary in the imperative, starting with a capital letter and without a trailing period. It should work as
  a release note entry. Aim for about 50 characters for the whole subject, including the issue prefix, while keeping
  the meaning clear.
- When a body is needed, separate it from the subject with a blank line. Briefly explain what changes and why, rather
  than walking through the implementation. Wrap prose at 72 characters.
- Omit a duplicate `Fixes` or `Closes` reference from the commit footer. Keep the required `Closes: #<issue-id>` line in
  the PR description.
- When applicable, add a `Co-authored-by: Name <email>` trailer for each co-author, using their preferred attribution
  details. Separate the trailer block from the body with a blank line.

For example:

```text
Fixes #1234: Keep cleared fields empty on refresh

Refreshing an edit form restored the saved value of any field the user
had cleared, discarding that edit. Cleared fields now stay empty.
```

## Troubleshooting

- **`DATABASES must be a DynamicSchemaDict instance`** — Raised by `SchemaBranchingBackend.validate_configuration()`: the host NetBox configuration has not wrapped `DATABASES` with `DynamicSchemaDict`. See the README installation instructions.
- **`DATABASE_ROUTERS must contain 'netbox_branching.database.BranchAwareRouter'`** — Also raised by `SchemaBranchingBackend.validate_configuration()`. Add the router string to `DATABASE_ROUTERS` in the NetBox configuration.
- **`backend not found: <path>`** / **`is not a subclass of ... BranchingBackend`** — The `backend` config parameter names an unimportable path or a class that doesn't subclass `BranchingBackend`. Raised at startup by `get_branching_backend()`.
- **Branch stuck in a transitional status** — A background job likely failed. Check the job log in the NetBox UI or database. The job timeout is configurable via `job_timeout` (default 3600 s).
- **Conflict detected on merge** — `ChangeDiff` found that the same object was modified in both main and the branch since the last sync. Sync the branch first to incorporate main's changes, then re-attempt the merge.
- **`PENDING_MIGRATIONS` status** — The branch schema is missing Django migrations that have been applied to main. Run `MigrateBranchJob` (or use the Migrate button in the UI) to apply them.
- **Tests fail with connection errors** — Ensure PostgreSQL and Redis are running and accessible. The test config in `testing/configuration.py` expects both on localhost default ports, with Redis databases 15 and 14.
- **Branch connections leak over time** — Likely missing the `request_started`/`request_finished` signal hookup for `close_old_branch_connections`. This is registered automatically in `AppConfig.ready()`; confirm the plugin loaded correctly.

## References

- Plugin README: [`README.md`](./README.md)
- Compatibility matrix: [`COMPATIBILITY.md`](./COMPATIBILITY.md)
- User docs (Zensical): [`docs/`](./docs/)
- Plugin development guide: [`docs/plugin-development.md`](./docs/plugin-development.md)
- NetBox plugin docs: <https://netboxlabs.com/docs/netbox/plugins/>
- Project scaffold: <https://github.com/netboxlabs/netbox-plugin-scaffold>
