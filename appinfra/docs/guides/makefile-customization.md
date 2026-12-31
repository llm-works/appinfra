---
title: Customizing Framework Makefiles
keywords:
  - makefile
  - make targets
  - extend
  - override
  - customize
  - APPINFRA_DEV_
  - double-colon
  - downstream
aliases:
  - makefile-extend
  - make-customize
---

# Customizing Framework Makefiles

The infra framework is designed to be extended by downstream applications. This guide explains how
to customize and extend framework targets without modifying framework files.

## Configuration Protocol

The framework uses a consistent naming convention for configuration variables:
`APPINFRA_<MODULE>_<VAR>`. The `INFRA_*` prefix belongs to config overrides; see
[Config Protocol](config-protocol.md).

### Quick Start

```makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif

# Set your configuration
APPINFRA_DEV_PKG_NAME ?= myproject
APPINFRA_DEV_CQ_STRICT ?= true

# Include what you need (selective inclusion)
include $(APPINFRA_SCRIPTS)/make/Makefile.config
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.help
include $(APPINFRA_SCRIPTS)/make/Makefile.utils
include $(APPINFRA_SCRIPTS)/make/Makefile.dev
include $(APPINFRA_SCRIPTS)/make/Makefile.install  # Optional: only if building a package
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest
include $(APPINFRA_SCRIPTS)/make/Makefile.clean
```

Or include everything:

```makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
APPINFRA_DEV_PKG_NAME ?= myproject
include $(APPINFRA_SCRIPTS)/make/Makefile.all
```

### Configuration Overrides

For local development overrides (not committed to git), use `Makefile.local`:

```makefile
# Makefile.local - Local overrides (gitignored)
APPINFRA_DEV_CQ_STRICT := false
APPINFRA_PYTEST_ARGS := -x --pdb
```

### Configuration Precedence

A setting takes its value from the first of these that sets it:

1. The command line: `make test APPINFRA_DEV_PKG_NAME=myapp`
2. The environment: `APPINFRA_DEV_PKG_NAME=myapp make test`
3. `Makefile.local`, assigned with `:=`
4. The project Makefile, assigned with `?=` before the framework include
5. The defaults in `Makefile.config`

The project Makefile uses `?=` so the environment and `Makefile.local` can override it;
`Makefile.local` uses `:=` so it replaces the project Makefile's value, and the framework still
gives an environment value precedence over it. A `:=` in the project Makefile pins the value
against the environment (make applies a makefile assignment over an environment value before the
framework runs); `Makefile.local` and the command line still override it. `make config` shows
which of these each setting came from.

`APPINFRA_SCRIPTS` is the one setting a project Makefile resolves with `:=`, guarded so the
environment and the command line still win: it locates the framework before the first include,
and a recursive `?=` would run the lookup again at every use, after `Makefile.local` may have
changed the interpreter. For the same reason `Makefile.local`, read after the first include,
cannot choose the framework copy: an `APPINFRA_SCRIPTS` that does not name the copy make loaded
stops make.

```makefile
# Project Makefile
APPINFRA_DEV_PKG_NAME ?= myproject
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
include $(APPINFRA_SCRIPTS)/make/Makefile.all
```

**Note on include order:** Always include `Makefile.config` first. It sets up framework defaults
and configuration loading.

### Target Filtering

Hide targets from `make help`. A hidden target still runs when named on the command line:

```makefile
# Hide specific targets
APPINFRA_DISABLE_TARGETS ?= pg.clean pg.clean.internal pg.server.clean pg.server.clean.internal

# Hide all targets with a prefix
APPINFRA_DISABLE_GROUPS ?= pg. examples.
```

`APPINFRA_DISABLE_TARGETS` matches names exactly. Confirm-prompt wrappers like `pg.clean` and their
no-prompt `.internal` siblings are independent targets — list both to hide both.
`APPINFRA_DISABLE_GROUPS` hides every target with a prefix.

Usage:

```bash
# Hide all postgres targets for this run
APPINFRA_DISABLE_GROUPS="pg." make help
```

## Health Check

### Project Health Check

Run `make doctor` to diagnose your project setup:

```bash
$ make doctor
Project Health Check
========================================

[ok] Python version: 3.12.3 (>= 3.11 required)
[ok] ruff: 0.8.0
[ok] pytest: 9.0.1
[ok] mypy: 1.13.0
[ok] Package name: 'myproject/' is valid Python package
[ok] Tests directory: 15 test files found

All checks passed!
```

The doctor checks:
- Python version (>= 3.11 required)
- Required tools installed (ruff, pytest, mypy)
- `APPINFRA_DEV_PKG_NAME` points to a valid Python package (run outside make, `appinfra doctor`
  takes the `[project]` name of `pyproject.toml` when the setting is not in the environment)
- `tests/` directory exists with test files

Use `--json` for machine-readable output:

```bash
make doctor ARGS="--json"
```

### Dependency Report

`make deps` checks the dependencies `make setup` installs against the releases pip can install,
then runs `pip check`; `make deps.deep` does the same for the whole dependency tree.

```
package     floor   ceil     installed  ci        available  status
hypothesis  6.0.0   <7.0.0   6.170.13   6.170.14  6.170.14   behind (patch)
rich        13.0.0  <14.0.0  13.9.4     ✓         15.0.0     capped (2 majors)
```

`ci` is the version a fresh install (as in CI) gets, `✓` when it matches the installed one;
`available` is the newest release, if newer than the installed one, in green when CI already gets
it. Releases come from `pip index versions`, so from the indexes pip is configured with. Both
targets query the index, so they are not part of `make check`. Flags such as `--include-pre` or
`--no-color` go in `APPINFRA_DEV_DEPS_ARGS`.

`floor` and `ceil` combine the ranges of every package that requires the dependency. When another
package excludes the newest release, the status names everyone who does: `capped by web (1 major)`.
A cap without a name is the project's own.

The status says what to do, and the column to change has its color:

| Status | To do | Colored |
|---|---|---|
| `✓` | nothing | |
| `behind` | upgrade with `pip install -U`; `make setup` keeps a version that fits | `installed` |
| `missing`, `out of range` | run `make setup` | `installed` |
| `capped`, `capped by myproj[gpu]` | raise the project's ceiling, or its pin | `ceil`, or `floor` for a pin |
| `capped by web` | nothing here: `web` has to allow the release first | |
| `capped by myproj, web` | raise the project's ceiling; `web` has to allow the release too | |
| `limited by web` | nothing; it says why the `ci` version has a `*`, see below | |
| `no release fits` | relax one of the ranges that exclude each other | |

`local`, `pre-release` and `unknown` only describe the package.

`ci` shows `?` when that version is not known, as for a package installed from a local path. It is
resolved for the running Python. Where CI's Python versions get different releases, that is usually
the highest of them, as releases drop old Pythons; an older local Python can show a lower one.

`ci` assumes CI installs every optional-dependency group, as `make setup` does. A project whose CI
installs fewer names them, and the packages only the other groups need show `-`:

```makefile
APPINFRA_DEV_DEPS_ARGS := --ci-extras dev,runtime
```

CI may then get a release the range shown excludes, as what sets the limit is not installed there.
Such a version is marked `*`, and the status names the package, or the project's own group:

```
package  floor  ceil  installed  ci    available  status
lib      1.0    <1.4  1.3        1.6*  1.6        capped by web (3 minors)
util     2.0    <3.0  2.9        3.1*  3.1        capped by myproj[gpu] (1 major)
```

A named group that requires the project's own extras (`client = ["myproj[gcp,saia]"]`) brings
those groups in too, as pip does.

### Dry-Run Mode

Preview what commands would run without executing them:

```bash
$ APPINFRA_DRY_RUN=1 make fmt
[DRY RUN] Would run: ruff format .

$ APPINFRA_DRY_RUN=1 make lint
[DRY RUN] Would run: ruff check .

$ APPINFRA_DRY_RUN=1 make type
[DRY RUN] Would run: mypy myproject/
```

Supported targets: `fmt`, `lint`, `type`, `cq`

### Shell Completion

Enable tab completion for the `appinfra` CLI:

```bash
# Bash - add to ~/.bashrc
eval "$(appinfra completion bash)"

# Zsh - add to ~/.zshrc
eval "$(appinfra completion zsh)"

# Show installation instructions
appinfra completion bash --install
```

### Viewing Current Configuration

`make config` shows the interpreter and where it came from, whether a `Makefile.local` exists,
every `APPINFRA_*` setting with its value and source (`environment`, `command-line`, `Makefile`,
`Makefile.local` or `default`), and the `INFRA_*` config overrides make sees:

```bash
$ make config
Configuration
=============

Python:          /home/me/.venv/bin/python (Makefile.local)
Version:         Python 3.12.13
Local overrides: /home/me/myproject/Makefile.local

Settings (APPINFRA_*):
  SETTING                              SOURCE          VALUE
  APPINFRA_CLEAN_PRESERVE              default         .data .logs .GRADING.md
  APPINFRA_CONTAINER_CMD               Makefile.local  podman
  APPINFRA_DEV_CQ_STRICT               Makefile        true
  APPINFRA_DEV_PKG_NAME                Makefile        myproject
  APPINFRA_PYTEST_WORKERS              environment     4
  ...

Config overrides (INFRA_*):
  INFRA_LOGGING_LEVEL=debug
```

## Extending Targets with Double-Colon Rules

The framework uses double-colon rules (`::`) for extensible targets, allowing you to add your own
steps to framework targets. Multiple definitions of the same target will all execute when the target
is run.

### Example: Adding Custom Cleanup

```makefile
# Your app's Makefile
include $(APPINFRA_SCRIPTS)/make/Makefile.clean

clean::
	@echo "Cleaning app-specific files..."
	rm -rf .app-cache/
	docker-compose down -v
```

When you run `make clean`, both the framework's cleanup steps and your app-specific steps will
execute.

### Example: Adding Custom Tests

```makefile
# Your app's Makefile
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

test.integration::
	@echo "Running app-specific integration tests..."
	./scripts/test-api-endpoints.sh
```

When you run `make test.integration`, both framework integration tests and your custom tests will
run.

### Example: Adding Custom Linting

```makefile
# Your app's Makefile
include $(APPINFRA_SCRIPTS)/make/Makefile.dev

lint::
	@echo "Running app-specific linting..."
	./scripts/check-api-schema.sh
	./scripts/validate-config.sh
```

## Overriding Targets Completely

Some targets can be completely replaced by your project using `APPINFRA_DEV_SKIP_TARGETS`. This is
useful when a project needs fundamentally different behavior (e.g., different mypy flags for
different directories).

**Supported targets:**
- Code quality: `fmt`, `lint`, `type`, `cq`
- Testing: `test.unit`, `test.integration`, `test.e2e`, `test.perf`, `test.security`

> **Note:** Skipping a target also skips its helper/verbose variants:
> - `fmt` → also skips `fmt.check`
> - `lint` → also skips `lint.fix`, `lint.unsafe`
> - `cq` → also skips `cq.strict`
> - `test.*` → also skips `test.*.v` (verbose variant)

### Example: Custom Type Checking

Projects with mixed dependencies (e.g., core package uses SQLAlchemy, examples import torch) may
need different mypy configurations per directory:

```makefile
# Skip the built-in type target
APPINFRA_DEV_SKIP_TARGETS ?= type

include $(APPINFRA_SCRIPTS)/make/Makefile.dev

# Define your own type target
type::
	@echo "* running type checker..."
	@$(PYTHON) -m mypy $(APPINFRA_DEV_PKG_NAME)/ --exclude 'examples/' --strict
	@$(PYTHON) -m mypy examples/ --follow-imports=skip --ignore-missing-imports
	@echo "* type checking done"
```

### Example: Multiple Overrides

```makefile
# Skip multiple targets
APPINFRA_DEV_SKIP_TARGETS ?= type lint

include $(APPINFRA_SCRIPTS)/make/Makefile.dev

type::
	@echo "* custom type checking..."
	# ... your implementation

lint::
	@echo "* custom linting..."
	# ... your implementation
```

### Example: Custom Test Configuration

Projects with special test requirements (e.g., GPU tests that OOM when run in parallel) can skip
framework test targets and provide their own. Two helper macros are available:
`APPINFRA_RUN_PYTEST` honors `APPINFRA_PYTEST_WORKERS`, while `APPINFRA_RUN_PYTEST_SERIAL` never
passes `-n` and always runs pytest in-process. Both append `APPINFRA_PYTEST_ARGS`, which rejects
worker options, and treat "no tests collected" (exit 5) as success.

```makefile
# Skip the built-in test.e2e target
APPINFRA_DEV_SKIP_TARGETS ?= test.e2e

include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

# Define custom e2e target that always runs in-process
test.e2e:: ## runs e2e tests (sequential for GPU)
	@echo "* running e2e tests (sequential)..."
	@$(call APPINFRA_RUN_PYTEST_SERIAL,tests/ -m e2e -qq --tb=short)
	@echo "* e2e tests done"

test.e2e.v:: ## runs e2e tests (verbose, sequential)
	@echo "* running e2e tests (verbose, sequential)..."
	@$(call APPINFRA_RUN_PYTEST_SERIAL,tests/ -m e2e -v)
	@echo "* e2e tests done"
```

`test.all` leaves a replaced suite out of its parallel run and runs the project's target for it
afterwards (`test.e2e.v` under `test.all.v`).

> **Note:** `APPINFRA_DEV_SKIP_TARGETS` must be set **before** the include statement.

## Overriding Variables

All framework variables use `?=` (conditional assignment), making them easy to override:

### Command Line Override

```bash
# Override PYTHON for a single command
make test PYTHON=$HOME/.venv/bin/python

# Override multiple variables
make test PYTHON=python3.12 APPINFRA_PYTEST_ARGS="-v -x --pdb"
```

### Makefile Override

```makefile
# Your app's Makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif

# Before the include; the environment and the command line still override it
PYTHON ?= /usr/local/bin/python3.12

# Include framework
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

# Now all framework targets use your Python version
```

## Available Extension Points

### Extensible Targets (Double-Colon)

These targets can be extended by defining them again in your Makefile:

**Cleanup:**
- `clean::` - Add cleanup steps

**Testing:**
- `test.unit::` - Add unit tests
- `test.integration::` - Add integration tests
- `test.e2e::` - Add end-to-end tests
- `test.perf::` - Add performance tests
- `test.security::` - Add security tests
- `test.all::` - Extends the full run: every suite but performance in one parallel pytest run,
  then `test.perf`. Additions to the per-suite targets above run with that target only.
- `test::` - Same as `test.all`
- All verbose variants (`test.*.v::`)
- All coverage targets (`test.coverage::`, etc.)

**Code Quality:**
- `fmt::` - Add formatting steps
- `lint::` - Add linting steps
- `type::` - Add type checking steps
- `examples.check::` - Add example checks (runs every script under `examples/`; a
  `# ci-requires: pg` or `# ci-requires: port:N` header skips the file with a warning when
  Postgres is unreachable or the port is in use)
- `check::` - Add quality checks
- `check.quick::` - Add quick checks

**Health Check:**
- `doctor::` - Add project health checks
- `init::` - Add initialization steps
- `deps::`, `deps.deep::` - Add steps to the dependency report

**Database:**
- `pg.clean::` - Add steps to "drop the project's databases (with confirmation)". Lists them and
  runs `areyousure` upfront; chaining destructive ops in here re-prompts.
- `pg.clean.internal::` - The no-confirmation entry point. Use this when composing
  database cleanup into a downstream higher-level target so the user is prompted
  once (at the top level), not once per layer. Mirrors `pg.server.clean.internal::`.
- `pg.server.clean.internal::` - Add steps that run after the server is removed. `pg.server.clean`
  and `clean.full` skip them when there is no server. `make pg.server.clean.internal` always runs
  them, but removes an existing server without asking.

> **Non-interactive use:** Set `APPINFRA_YES=1` (or `true`, `y`, `yes`) to bypass all
> `areyousure` prompts (intended for CI and scripts). See
> [Framework Environment Variables](environment-variables.md#framework-environment-variables).

### Non-Extensible Targets (Single-Colon)

These targets should be used as-is, not extended:

- `help` - Framework controls help generation
- `pg.server.*` - Server control operations (start/stop/reboot), except `pg.server.clean.internal`
- `pg.info`, `pg.server.repl.info` - Information display
- `pg`, `pgr` - Database connections
- `install` - Package installation

### Overridable Variables

All configuration variables follow the `APPINFRA_<MODULE>_<VAR>` naming convention, and the
`APPINFRA_` prefix belongs to appinfra: an `APPINFRA_*` name that is not one of the settings
below stops make when a Makefile, `Makefile.local` or the command line sets it, so a misspelled
setting cannot be silently ignored. From the environment, which projects on other appinfra
versions share, such a name only prints a warning. Names starting with
`_APPINFRA_` are internal to the framework and not settings. Set settings before including the
framework Makefiles: the name and type checks run when Makefile.config is read, so a setting
assigned after the include skips them (an on/off or mode value is still checked when the
framework reads it). A setting the environment or the command line sets empty stops make: unset
it or give it a value. A value from either may not contain `$` either, since make would expand
it as a reference; a URL spells `$` as `%24`. In a Makefile or `Makefile.local`, references
expand as usual.

Each setting has a type, and a value that does not fit it stops make:

| Type | Values | Settings |
|------|--------|----------|
| on/off | `true`, `1`, `y`, `yes` or `false`, `0`, `n`, `no`, any case; exported as written, and `check.sh` and Python read it by the same rule | `APPINFRA_DRY_RUN`, `APPINFRA_DEV_CQ_STRICT`, `APPINFRA_DEV_CQ_SPDX`, `APPINFRA_DEV_CHECK_EXAMPLES`, `APPINFRA_DEV_CHECK_INLINE_FAILURES`, `APPINFRA_YES`, `APPINFRA_NON_INTERACTIVE` |
| mode | `false`, `warn` or `strict`, any case | `APPINFRA_DEV_CQ_DUP`, `APPINFRA_DEV_CQ_DEAD`, `APPINFRA_DEV_TEST_HEALTH` |
| percent | a number from 0 to 100, e.g. `80` or `95.5` | `APPINFRA_DEV_DOCSTRING_THRESHOLD`, `APPINFRA_PYTEST_COVERAGE_THRESHOLD`, `APPINFRA_DEV_TEST_HEALTH_THRESHOLD` |
| integer | a whole number, 0 or more | `APPINFRA_PYTEST_HANG_DUMP_SECONDS`, `APPINFRA_DEV_TEST_HEALTH_OUTLIERS` |
| worker count | empty, `auto`, `logical` or a whole number above 0 | `APPINFRA_PYTEST_WORKERS` |
| worker share | a fraction below 1, e.g. `0.25` or `.5`, for that share of the CPUs (at least 2 workers), or a whole number above 0 for that many workers | `APPINFRA_PYTEST_CHECK_WORKERS`, `APPINFRA_PYTEST_COVERAGE_WORKERS` |
| text | anything | every other setting |

**Environment (ENV):**

| Variable | Default | Description |
|----------|---------|-------------|
| `PYTHON` | `python3` on `PATH` | Python interpreter: the standard name, with the same precedence as the `APPINFRA_*` settings |
| `APPINFRA_PYTHON_ENVS` | `$(PYTHON)` | Interpreters `make install`, `install.e`, `uninstall` and `setup` act on |
| `APPINFRA_SCRIPTS` | the framework's own directory | appinfra's scripts directory, as printed by `appinfra scripts-path`; set before the includes to locate the framework |

**Config:**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_ETC_DIR` | `$(CURDIR)/etc` | Config directory path |
| `APPINFRA_DEFAULT_CONFIG_FILE` | `infra.yaml` | Default config filename (contains all sections if specific files not set) |

**Development (DEV):**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_DEV_PKG_NAME` | `appinfra` | Package name for install, type, coverage |
| `APPINFRA_DEV_CQ_STRICT` | `false` | Code quality: `true`=30-line, `false`=50-line |
| `APPINFRA_DEV_CQ_SPDX` | `false` | `true` adds the SPDX header check to `make check` |
| `APPINFRA_DEV_CQ_EXCLUDE` | (empty) | Space-separated path patterns the code quality checks skip |
| `APPINFRA_DEV_CHECK_SCRIPT` | the framework's `check.sh` | Script `make check` runs |
| `APPINFRA_DEV_CQ_LINT_SELECT` | `C90,SIM,RET,PIE,PERF,FURB,C4` | Extra ruff rule codes the Linting check reports as warnings, never failing (`false` to turn off) |
| `APPINFRA_DEV_CQ_DUP` | `warn` | Duplicated code in the Code quality check (pylint): `false`, `warn` or `strict` |
| `APPINFRA_DEV_CQ_DEAD` | `warn` | Dead private code in the Code quality check: `false`, `warn` or `strict` |
| `APPINFRA_DEV_CQ_DEAD_KEEP_DECORATORS` | (empty) | Space-separated decorators that register what they decorate, so dead private code counts their definitions as used: a dotted name or a suffix of it (e.g. `router.get cli.command`). pydantic's validator and serializer decorators and SQLAlchemy's `validates`, `reconstructor` and `listens_for` are built in |
| `APPINFRA_DEV_TEST_HEALTH` | `false` | The Test structure health line of `make check`, for a project that loads `appinfra.pytest_suites`: off, or `warn` or `strict` on any finding ([Test suites](test-suites.md)) |
| `APPINFRA_DEV_TEST_HEALTH_THRESHOLD` | `15` | Percent of a class's tests that may belong to another suite before the Test structure health line asks to split them off |
| `APPINFRA_DEV_TEST_HEALTH_OUTLIERS` | `3` | Tests of another suite any class may hold, whatever its size, before the Test structure health line reports it |
| `APPINFRA_DEV_DOCSTRING_THRESHOLD` | `80` | Docstring coverage threshold for `make check` (0 to disable) |
| `APPINFRA_DEV_CHECK_EXAMPLES` | `false` | Run `examples.check` as a test subcheck of `make check` |
| `APPINFRA_DEV_CHECK_INLINE_FAILURES` | `false` | Print each failed check's failed tests and first `E` lines (or the end of its output) below the summary in `make check.all` too, as `make check` does; for runs whose `.build/check/` the reader cannot reach |
| `APPINFRA_DEV_PROJECT_ROOT` | `$(CURDIR)` | Project root for check.sh |
| `APPINFRA_DEV_INSTALL_EXTRAS` | (empty) | Optional extras for install (e.g., `ui,fastapi`) |
| `APPINFRA_DEV_MYPY_FLAGS` | (empty) | Extra mypy flags (e.g., `--follow-imports=skip` for large deps) |
| `APPINFRA_DEV_DEPS_ARGS` | (empty) | Extra flags for `make deps` / `make deps.deep` (e.g., `--include-pre`, `--ci-extras dev,runtime`) |
| `APPINFRA_DEV_TEST_PROFILE_ARGS` | (empty) | Runs for `make test.profile` to profile and a worker cap (e.g., `-c 1 unit`); see [Profiling the test run](framework-integration.md#profiling-the-test-run) |
| `APPINFRA_DEV_SKIP_TARGETS` | (empty) | Targets to skip so project can override (e.g., `type`, `test.e2e`, `deps`) |
| `APPINFRA_DRY_RUN` | `false` | `true` previews commands without executing them |

**Testing (PYTEST):**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_PYTEST_COVERAGE_PKG` | `$(APPINFRA_DEV_PKG_NAME)` | Package to measure coverage |
| `APPINFRA_PYTEST_COVERAGE_MARKERS` | `unit` | pytest marker expression the coverage run selects |
| `APPINFRA_PYTEST_COVERAGE_THRESHOLD` | `80` | Coverage threshold for `make check` (0 to disable) |
| `APPINFRA_PYTEST_TESTS_DIR` | `tests` | Tests directory |
| `APPINFRA_PYTEST_BOUND_SUITES` | (empty) | Suites bound to their `tests/<suite>/` directory, space-separated, e.g. `e2e security performance`. `make check` and `test.<suite>*` collect a bound suite from that directory alone, which skips importing the rest of the test tree, and report "no tests" when it holds no test files. A test of a bound suite outside its directory is an error (see the test-suites guide) |
| `APPINFRA_PYTEST_WORKERS` | `auto` | pytest-xdist worker count (`auto`, `logical`, which needs `psutil`, or N) for `test.*` targets; empty (in `Makefile.local`) runs pytest in-process. Never applied to `test.perf*`. `make check` ignores it: its suites run concurrently, with workers from `APPINFRA_PYTEST_CHECK_WORKERS` and `APPINFRA_PYTEST_COVERAGE_WORKERS` |
| `APPINFRA_PYTEST_CHECK_WORKERS` | `0.25` | Workers of each standalone suite `make check` runs: a fraction below 1 for that share of the CPUs (at least 2), or a whole number for that many. Several suites run at once, hence a quarter by default |
| `APPINFRA_PYTEST_COVERAGE_WORKERS` | `0.5` | Workers of `make check`'s coverage run, which takes in the suites its markers select and outlasts the other checks; same values as `APPINFRA_PYTEST_CHECK_WORKERS`. A project whose unit and integration tests dominate may raise it |
| `APPINFRA_PYTEST_ARGS` | (empty) | Additional pytest arguments for the `make test*` targets and `make check`'s test runs, after their own. An xdist worker option (`-n`, `--numprocesses`, `--maxprocesses`, `--dist`) is an error: `make test*` take workers from `APPINFRA_PYTEST_WORKERS`, `make check` from `APPINFRA_PYTEST_CHECK_WORKERS` and `APPINFRA_PYTEST_COVERAGE_WORKERS` |
| `APPINFRA_PYTEST_HANG_DUMP_SECONDS` | `120` | In `make check`, a test still running after this many seconds gets a row below the checklist and its process's stacks in the check's log; the test is neither stopped nor failed. `0` disables it |

**PostgreSQL (PG):**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_PG_CONFIG_FILE` | (empty) | PostgreSQL config filename (empty = use `APPINFRA_DEFAULT_CONFIG_FILE`) |
| `APPINFRA_PG_CONFIG_KEY` | `pgserver` | Config section key |

Everything else about the server, its host and user included, comes from that section, for the
`pg.*` targets as for `appinfra pg`.

A `pg.*` target loads the config file when it runs, as the application loads it: `!include`
resolves, and `INFRA_*` overrides apply, each to a path the file declares, so an override the
file does not declare stops the target. Make does not read the file while it parses.

`pg.clean` drops the databases the project creates: those of the `dbs` entries with
`create_db: true` whose URL points to the server. `appinfra pg clean --db <entry>` drops one of
them. Both work inside the server's container, which has to be running, so they reach no other
server, and need the `sql` extra (`pip install appinfra[sql]`) to read the URLs.

`pg.server.clean` (`appinfra pg erase`) removes the server with all its databases: it lists the
containers, volumes and networks that go, then asks. With no server there, it says so and does not
ask. `clean.full` runs it after `clean`, so it asks for the project's files and, if there is a
server, a second time for that.

**Container Runtime (PG):**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_CONTAINER_CMD` | `docker` | Runtime used by `pg.*` targets (`ps`, `exec`, `volume`, ...). Also exported to the `pg.sh` helper script. |
| `APPINFRA_COMPOSE_CMD` | `docker compose` | Compose orchestrator paired with `APPINFRA_CONTAINER_CMD`. |

Set both together in `Makefile.local` to run the local-dev container layer under Podman:

```make
APPINFRA_CONTAINER_CMD ?= podman
APPINFRA_COMPOSE_CMD   ?= podman compose
```

**Cleanup (CLEAN):**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_CLEAN_PRESERVE` | `.data .logs .GRADING.md` | Files/dirs to preserve |

**Target Filtering:**

| Variable | Default | Description |
|----------|---------|-------------|
| `APPINFRA_DISABLE_TARGETS` | (empty) | Space-separated targets to hide |
| `APPINFRA_DISABLE_GROUPS` | (empty) | Space-separated prefixes to hide (e.g., `pg.`) |

**Note:** When scaffolding a project with `--makefile-style=framework`, `APPINFRA_DEV_PKG_NAME` is
automatically set to your project name. `APPINFRA_PYTEST_COVERAGE_PKG` inherits from it, so you
typically only need to set `APPINFRA_DEV_PKG_NAME`.

## Complete Example

Here's a complete example of an app extending the framework:

```makefile
# Example app Makefile

# Configuration (before includes)
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
APPINFRA_DEV_PKG_NAME ?= myapp
APPINFRA_DEV_CQ_STRICT ?= true
APPINFRA_DISABLE_TARGETS ?= pg.clean pg.clean.internal  # Hide destructive targets (wrapper + internal)

# Include framework Makefiles (selectively)
include $(APPINFRA_SCRIPTS)/make/Makefile.config
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.help
include $(APPINFRA_SCRIPTS)/make/Makefile.utils
include $(APPINFRA_SCRIPTS)/make/Makefile.dev
include $(APPINFRA_SCRIPTS)/make/Makefile.install
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest
include $(APPINFRA_SCRIPTS)/make/Makefile.pg
include $(APPINFRA_SCRIPTS)/make/Makefile.clean

##@ App-Specific

# Extend framework's clean target
clean::
	@echo "* app cleanup..."
	@rm -rf .app-cache/ .tmp/
	@docker-compose -f docker-compose.app.yaml down -v

# Extend framework's lint target
lint::
	@echo "* app-specific linting..."
	@./scripts/check-api-schema.sh

# Extend framework's test targets
test.integration::
	@echo "* running app API tests..."
	@./scripts/test-api.sh

# Add completely new targets
.PHONY: deploy
deploy: test  ## Deploy application to production
	@echo "* deploying..."
	@./scripts/deploy.sh

.PHONY: db.migrate
db.migrate:  ## Run database migrations
	@$(PYTHON) -m alembic upgrade head

.PHONY: dev.up
dev.up:  ## Start development environment
	@docker-compose -f docker-compose.dev.yaml up -d
	@make pg.server.up
```

## Using Test Targets in Your Project

### Basic Usage

When you include `Makefile.pytest`, the test targets use **relative paths** that automatically point
to your project's `tests/` directory:

```makefile
# Your project's Makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
PYTHON ?= $(HOME)/.venv/bin/python
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

# Now you can run:
# make test.unit        - runs tests in YOUR_PROJECT/tests/
# make test.integration - runs integration tests
# make test.all         - runs all your tests
```

The tests run in your project's `tests/` directory, not infra's.

### Configuring Coverage

By default, coverage targets measure coverage for the package specified by `APPINFRA_DEV_PKG_NAME`.
Override this for your project:

```makefile
# Your project's Makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
APPINFRA_DEV_PKG_NAME ?= myproject
# APPINFRA_PYTEST_COVERAGE_PKG inherits from APPINFRA_DEV_PKG_NAME automatically

include $(APPINFRA_SCRIPTS)/make/Makefile.config
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

# Now make test.coverage measures YOUR project's coverage
```

### Testing with Submodules

If you use infra as a submodule (prefer pip install for most cases), you can test both your
code and the submodule:

```makefile
# Your project's Makefile (submodule approach)
APPINFRA_SCRIPTS ?= submodules/appinfra/appinfra/scripts
APPINFRA_DEV_PKG_NAME ?= myproject

include $(APPINFRA_SCRIPTS)/make/Makefile.config
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest

# Test the infra submodule
.PHONY: test.infra
test.infra:  ## Test the infra submodule
	@echo "Testing infra submodule..."
	env -i HOME="$$HOME" PATH="$$PATH" $(MAKE) -C submodules/appinfra test.all
```

The submodule runs with a clean environment: the framework exports its settings, and as
environment values they would outrank the submodule's own Makefile and `Makefile.local`. A make
of one appinfra project run inside another's make with the inherited environment stops with an
error.

Note: With pip install, there's no submodule to test - appinfra is just a dependency.

### How It Works

**Relative paths resolve to the including project:**
- `tests/` → `YOUR_PROJECT/tests/` (not `infra/tests/`)
- `$(PYTHON)` → Your Python interpreter
- `$(APPINFRA_PYTEST_COVERAGE_PKG)` → Your package name (if overridden)

**This ensures:**
- ✅ Your tests test your code
- ✅ Infra's tests test infra (run with `make -C infra test.all`)
- ✅ Clean separation of concerns
- ✅ No configuration needed for basic usage

### Example: Framework Using pip-installed appinfra

```
MyFramework/
  ├── Makefile
  ├── pyproject.toml       ← includes appinfra dependency
  ├── myframework/         ← Your code
  └── tests/
      ├── unit/            ← Your unit tests
      └── integration/     ← Your integration tests
```

```makefile
# MyFramework/Makefile
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
APPINFRA_DEV_PKG_NAME ?= myframework

include $(APPINFRA_SCRIPTS)/make/Makefile.config
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.help
include $(APPINFRA_SCRIPTS)/make/Makefile.utils
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest
include $(APPINFRA_SCRIPTS)/make/Makefile.clean

# Extend test targets if needed
test.unit::
	@echo "Running framework-specific validation..."
	./scripts/validate-framework.sh
```

When you run:
- `make test.unit` → Runs tests in `MyFramework/tests/` ✓
- `make test.coverage` → Measures coverage for `myframework` package ✓

## Best Practices

### 1. Selective Inclusion

Only include the framework Makefiles you actually need:

```makefile
# Good - include only what you use
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
include $(APPINFRA_SCRIPTS)/make/Makefile.config  # Always include first
include $(APPINFRA_SCRIPTS)/make/Makefile.env
include $(APPINFRA_SCRIPTS)/make/Makefile.pytest
include $(APPINFRA_SCRIPTS)/make/Makefile.clean

# Alternative - include everything
include $(APPINFRA_SCRIPTS)/make/Makefile.all
```

### 2. Clear Section Markers

Use `##@` comments to organize your custom targets:

```makefile
##@ App-Specific Targets

deploy: test  ## Deploy to production
	./scripts/deploy.sh

##@ Development

dev.up:  ## Start dev environment
	docker-compose up -d
```

### 3. Self-Documentation

Add `##` comments to make targets discoverable via `make help`:

```makefile
deploy: test  ## Deploy application to production (requires auth)
	./scripts/deploy.sh
```

### 4. Respect Dependencies

When extending targets with dependencies, maintain them:

```makefile
# Framework has: clean: areyousure
# Your extension should also require confirmation if destructive
clean::
	@echo "Destroying app data..."
	rm -rf /critical/data
```

## How Double-Colon Rules Work

When you define a target with `::` instead of `:`, Make allows multiple independent definitions:

```makefile
# First definition (framework)
test::
	pytest tests/unit

# Second definition (your app)
test::
	./scripts/custom-tests.sh

# When you run 'make test', BOTH execute:
# 1. pytest tests/unit
# 2. ./scripts/custom-tests.sh
```

**Important:** All definitions must use `::`. Mixing `:` and `::` for the same target will cause
errors.

## Troubleshooting

### Error: "warning: overriding recipe for target 'clean'"

**Cause:** Mixing single-colon and double-colon rules.

**Solution:** Ensure both framework and your Makefile use `::`:

```makefile
# Wrong - framework uses :: but you used :
clean:  # ERROR

# Correct - both use ::
clean::  # OK
```

### Extension Not Running

**Cause:** Framework Makefile not included, or included after your definitions.

**Solution:** Include framework Makefiles before your custom targets:

```makefile
# Correct order
ifeq ($(origin APPINFRA_SCRIPTS),undefined)
APPINFRA_SCRIPTS := $(shell appinfra scripts-path)
endif
include $(APPINFRA_SCRIPTS)/make/Makefile.clean  # Framework first

clean::  # Your extension second
	rm -rf .app-cache
```

### Variable Override Not Working

**Cause:** Setting variable after including framework.

**Solution:** Set variables before including:

```makefile
# Wrong
include $(APPINFRA_SCRIPTS)/make/Makefile.config
APPINFRA_DEV_PKG_NAME ?= myproject  # Too late

# Correct
APPINFRA_DEV_PKG_NAME ?= myproject  # Before include
include $(APPINFRA_SCRIPTS)/make/Makefile.config
```

## Using the Scaffold Tool

The infra framework includes a scaffold tool that generates complete project structures with
pre-configured Makefiles. You can choose between two Makefile styles depending on your needs.

### Basic Scaffolding

```bash
# Generate project with standalone Makefile (default)
./cli/cli.py scaffold myproject

# Generate project with framework-based Makefile
./cli/cli.py scaffold myproject --makefile-style=framework

# Add database configuration
./cli/cli.py scaffold myproject --with-db

# Add HTTP server configuration
./cli/cli.py scaffold myproject --with-server

# Specify custom path
./cli/cli.py scaffold myproject --path=/custom/location
```

### Makefile Styles Comparison

#### Standalone Makefile (Default)

**When to use:**
- Simple projects that don't need advanced features
- Projects that may not have infra installed
- Learning or prototyping
- Projects that want full control over their build system

**Features:**
- Self-contained, no external dependencies
- Basic targets: `help`, `install`, `test`, `clean`, `fmt`, `lint`, `run`
- Uses standard `unittest` for testing
- Simple and easy to understand

**Example usage:**
```bash
./cli/cli.py scaffold simple-app
cd simple-app
make help      # See available targets
make setup   # Install dependencies
make test      # Run tests with unittest
```

#### Framework Makefile

**When to use:**
- Projects that use infra as a dependency
- Need advanced testing features (test categorization, coverage)
- Want extensibility via double-colon rules
- Building on top of infra framework

**Features:**
- Includes modular framework Makefiles
- Advanced pytest targets: `test.unit`, `test.integration`, `test.coverage`, etc.
- Automatic coverage configuration for your package
- Extensible with double-colon rules
- Auto-detects infra location

**Example usage:**
```bash
./cli/cli.py scaffold advanced-app --makefile-style=framework
cd advanced-app

make help              # See all framework targets
make test.unit         # Run unit tests with pytest
make test.coverage     # Generate coverage report for advanced-app
make fmt               # Format with ruff
```

### Framework Location

When using `--makefile-style=framework`, the generated Makefile includes the framework from
`APPINFRA_SCRIPTS`, appinfra's scripts directory:

1. **Manual override** (highest priority), set in the Makefile, the environment or on the
   command line, e.g. for a submodule:
   ```makefile
   APPINFRA_SCRIPTS ?= submodules/appinfra/appinfra/scripts
   ```

2. **The installed package**: the directory `appinfra scripts-path` prints, located through
   `PYTHON`, or `python3` on `PATH` when it is not set.

3. **Error if not found**:
   ```
   Cannot locate appinfra. Install the appinfra package or set
   APPINFRA_SCRIPTS=/path/to/appinfra/scripts
   ```

### Generated Project Structure

Both styles generate the same project structure:

```
myproject/
├── Makefile              # Standalone or framework-based
├── README.md             # Project documentation
├── pyproject.toml        # Python package configuration
├── .gitignore            # Git ignore patterns
├── etc/
│   └── infra.yaml       # Application configuration
├── myproject/
│   ├── __init__.py      # Package initialization
│   └── __main__.py      # Application entry point with ExampleTool
└── tests/
    ├── __init__.py
    └── test_example.py  # Example test
```

### Working with Scaffolded Projects

#### Standalone Projects

```bash
# Basic workflow
cd myproject
make setup           # Install with pip
make test              # Run unittest
make fmt               # Format with black
make lint              # Lint with ruff
make run               # Run the application
```

#### Framework Projects

```bash
# Advanced workflow
cd myproject

# Available targets
make test.unit         # Run unit tests
make test.integration  # Run integration tests
make test.coverage     # Coverage for myproject package
make test.all          # Run all tests
make fmt               # Format with ruff
make lint              # Lint with ruff
make check             # Run all quality checks
make run               # Run the application
```

### Extending Scaffolded Framework Makefiles

Since framework-based Makefiles use double-colon rules, you can extend them:

```makefile
# myproject/Makefile (generated with --makefile-style=framework)

# ... (auto-generated content above)

##@ Custom Targets

# Extend clean to remove app-specific files
clean::
	@echo "* removing app cache..."
	@rm -rf .app-cache/

# Extend tests with custom validation
test.unit::
	@echo "* running schema validation..."
	@./scripts/validate-schema.sh

# Add completely new targets
.PHONY: deploy
deploy: test.all  ## Deploy to production
	@./scripts/deploy.sh
```

### Migration: Standalone → Framework

If you start with a standalone Makefile and want to upgrade:

1. **Regenerate with framework style:**
   ```bash
   # Back up your current Makefile
   mv Makefile Makefile.old

   # Generate framework Makefile
   cd ..
   ./cli/cli.py scaffold myproject --makefile-style=framework

   # Merge any custom targets from Makefile.old
   ```

2. **Update test imports** (if using unittest → pytest):
   ```python
   # Old (unittest)
   import unittest


   class TestExample(unittest.TestCase):
       pass


   # New (pytest, optional)
   import pytest


   def test_example():
       pass
   ```

### Best Practices

1. **Choose the right style upfront** - Standalone for simple projects, framework for advanced needs
2. **Install appinfra package** - Lets the generated Makefile locate `APPINFRA_SCRIPTS`
3. **Document custom targets** - Add `##` comments for `make help` integration
4. **Keep framework Makefiles minimal** - Extend via `::` rather than modifying generated code

## See Also

- [Framework Integration Guide](framework-integration.md) - Integration methods and troubleshooting
- [Getting Started Guide](../getting-started.md)
- [Test Naming Standards](test-naming-standards.md)
- [PostgreSQL Test Helper](pg-test-helper.md)
- [Coverage Targets](coverage-targets.md)
