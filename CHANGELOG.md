# Changelog

Notable changes to this project. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.2.0]

### Added

- `arguments` in a `[[protect]]` rule names top-level arguments, such as `deletion_protection` or `engine_version`, that an update in place must not change. Such an update is blocked like a deletion, and an argument whose value is known only after apply counts as changed. The values are compared, never printed: the report names the arguments. An argument name that no resource the rule covers has in the plan is an error. `update` is a new action for rules and exceptions.
- The action input `comment` posts the report on the pull request when the plan has blocked or allowed changes, and edits that comment in later runs. It needs `pull-requests: write`; without it, as on pull requests from forks, the step logs a warning and its result does not change.
- When a plan changes resources in more than one module, the report counts the changes in each module instance, as text and as a Markdown table. The JSON report always has these counts, under `modules`.

### Changed

- An exception without `actions`, in `planguard-allow.toml` or `PLANGUARD_ALLOW`, allows every protected change to its address, including updates of protected arguments.

## [0.1.0]

### Added

- `planguard check` reads a plan as JSON, from `terraform show -json` or `tofu show -json` in a file or on standard input, or a saved plan file with `--plan`, which it reads with `show -json`. It fails with exit code 1 when the plan would delete or replace a resource that `planguard.toml` protects.
- `planguard.toml` protects resources by address pattern and resource type, against deletion, replacement or both, in every workspace or in `[workspaces.NAME]` sections chosen with `--workspace` or `TF_WORKSPACE`. In patterns, `*` is the only wildcard; as with `-target`, a name without an instance key matches every instance, and a module address covers everything in the module. Unknown keys, patterns that cannot match a resource and other mistakes, a missing workspace and a workspace without a section are errors.
- A plan with an action that planguard does not know is an error, not a pass.
- Replacements in either order, deposed objects, resources moved with a `moved` block (by their old address too), and resources whose block or module was removed from the configuration are all checked. Data sources are skipped.
- Exceptions for exact addresses: for one run in `PLANGUARD_ALLOW`, or reviewed in `planguard-allow.toml` with a required reason, optionally for one action or workspace.
- A report with the number of changes by action, each blocked and allowed change with why the plan makes it and which rule or exception applies, and warnings for protected resources moved to an unprotected address or forgotten, exceptions that allow nothing, and each rule that matches nothing. Text, `--json` or `--markdown`.
- Attribute values in the plan are never used or printed; errors in a plan name the entry and field, never their content.
- A composite GitHub Action that writes the report to the job summary, annotates blocked changes and sets the outputs `blocked` and `allowed`. It needs no token, uses no other action and installs nothing: it runs with Python 3.13 or later from `PATH` or the runner's tool cache.
- `--plan` runs `terraform` or `tofu` from absolute `PATH` entries only, without a shell, and stops it with everything it started after 300 seconds.
- Exit codes for scripts: 0 when nothing protected is deleted or replaced, 1 when something is, 2 on usage errors and on missing, unreadable or invalid plans and configuration.
