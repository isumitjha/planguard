# planguard

[![CI](https://github.com/isumitjha/planguard/actions/workflows/ci.yml/badge.svg)](https://github.com/isumitjha/planguard/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

Terraform's `prevent_destroy` is the built-in way to stop a plan from deleting a resource, and people have asked for years to close three gaps in it. It takes no variables, so it cannot differ between environments ([hashicorp/terraform#3874](https://github.com/hashicorp/terraform/issues/3874), 495 thumbs-up since 2015). It lives in the resource block, so deleting the block deletes the protection along with the resource ([#22544](https://github.com/hashicorp/terraform/issues/22544), 471 since 2019). And it cannot be lifted for one deliberate run ([#30957](https://github.com/hashicorp/terraform/issues/30957), 262). OpenTofu users ask for the same ([opentofu/opentofu#1329](https://github.com/opentofu/opentofu/issues/1329), 180). Policy engines such as OPA with conftest can check a plan, once you have written the policy in Rego.

`planguard` keeps the protection outside the resource blocks, in a `planguard.toml` of address patterns and resource types, for every workspace or per workspace. It reads the plan as JSON from `terraform show -json` or `tofu show -json` and fails when the plan would delete or replace a protected resource, also one whose resource block was removed, or change an argument you protect, such as `deletion_protection`. A one-off environment variable, or a reviewed `planguard-allow.toml`, lets a deliberate change through. It prints a summary of the plan for the job summary, and never prints attribute values, which in a plan include secrets.

## Usage

```yaml
name: Plan

on:
  pull_request:

permissions:
  contents: read

jobs:
  plan:
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@3d3c42e5aac5ba805825da76410c181273ba90b1 # v7.0.1
        with:
          persist-credentials: false
      - uses: hashicorp/setup-terraform@<commit-sha>
        with:
          terraform_wrapper: false
      - run: terraform init -input=false
      - run: terraform plan -input=false -out=plan.out
      - uses: isumitjha/planguard@<commit-sha> # v0.1.0
        with:
          plan: plan.out
```

with a `planguard.toml` next to the configuration:

```toml
[[protect]]
type = ["aws_db_instance", "aws_rds_cluster"]
reason = "Customer data"

[[protect]]
address = "module.storage.aws_s3_bucket.*"
```

Replace each `<commit-sha>` with the full commit SHA of the release you reviewed, as for any third-party action: a tag can be moved to other code, a commit cannot.

- The job needs whatever credentials your plan already uses. planguard itself needs no network, and no token unless it [comments on the pull request](#pull-request-comment).
- `terraform_wrapper: false` matters: the wrapper adds lines to what `terraform show` prints, so its output is no longer JSON. With `opentofu/setup-opentofu`, set `tofu_wrapper: false` and give planguard `tool: tofu`.
- planguard reads a saved plan file with `terraform show -json` in `working-directory`, so it runs in the same job as the plan. To check a plan made elsewhere, save the output of `show -json` to a file and give that as `plan-json`.
- Apply the plan file that was checked (`terraform apply plan.out`), not a new plan.
- Linux and macOS runners are supported. The action runs its script with Python 3.13 or later from `PATH` or from the runner's tool cache, which has it on GitHub-hosted runners; it installs nothing and leaves the job's Python and `PATH` as they are.

### Inputs

| Input | Default | Meaning |
| ----- | ------- | ------- |
| `plan` | | Plan file saved with `plan -out`, read with `terraform show -json` or `tofu show -json`. Give this or `plan-json` |
| `plan-json` | | The plan as JSON, saved from `terraform show -json` or `tofu show -json`. Give this or `plan` |
| `tool` | `terraform` if it is on `PATH`, else `tofu` | The program that reads `plan` |
| `config` | `planguard.toml` | The rules |
| `allow-file` | `planguard-allow.toml` in the folder of `config`, if it exists | [Reviewed exceptions](#allowing-a-deliberate-change) |
| `allow` | | Exact addresses, separated by spaces, commas or lines, that this run may delete or replace |
| `workspace` | `TF_WORKSPACE` | Workspace or environment whose [`[workspaces]` rules](#workspaces-and-environments) apply |
| `working-directory` | `.` | Folder that the other paths are relative to, and where `plan` is read |
| `comment` | `false` | `true` to post the report on the pull request; see [Pull request comment](#pull-request-comment) |

### Outputs

| Output | Meaning |
| ------ | ------- |
| `blocked` | Number of changes to protected resources that nothing allows |
| `allowed` | Number of changes to protected resources that an exception allows |

The step fails with exit code 1 when a change is blocked, and with 2 when the plan or the configuration is missing or invalid. The first 10 blocked changes also become error annotations, as many as GitHub shows for a step, and the job summary shows the report as tables.

### Pull request comment

With `comment: true`, a run on a pull request whose plan has blocked or allowed changes posts the report as a comment, so reviewers see what the plan does to protected resources without opening the job. Later runs of the pull request edit that comment, also when nothing is blocked any more, instead of adding new ones. Each job, folder, workspace and plan has its own comment. Posting needs `pull-requests: write`:

```yaml
permissions:
  contents: read
  pull-requests: write

jobs:
  plan:
    steps:
      # ...
      - uses: isumitjha/planguard@<commit-sha> # v0.1.0
        with:
          plan: plan.out
          comment: true
```

Runs from forks get a token that cannot write, so they post nothing; the step logs a warning and its result does not change. The same happens if `gh`, which GitHub-hosted runners have, is missing. The comment shows what the job summary shows: addresses, actions and rules, never values.

## planguard.toml

Each `[[protect]]` table is a rule:

| Key | Meaning |
| --- | ------- |
| `address` | Address pattern, or a list of them: `aws_s3_bucket.logs`, `aws_instance.web[0]`, `module.db` |
| `type` | Resource type, or a list of them: `aws_db_instance`, `google_sql_*`. A type matches in every module |
| `actions` | What the rule forbids: `delete`, `replace` and, with `arguments`, `update`. Default: all of them |
| `arguments` | Top-level arguments that an update in place must not change, such as `deletion_protection`; see [Protecting arguments](#protecting-arguments) |
| `reason` | Shown with each change the rule blocks |

A rule needs an address, a type or both; with both, a resource must match both. Rules match managed resources only, since a plan never deletes a data source.

Patterns have one wildcard: `*` matches any characters, dots included, so `module.db.*` also matches resources in modules inside `module.db`. Everything else matches itself; brackets and quotes are not special. As with `-target`, where a pattern gives no instance key after a name any key may follow, and a module address covers everything in that module, nested modules included:

| Pattern | Matches | Does not match |
| ------- | ------- | -------------- |
| `aws_instance.web` | `aws_instance.web`, `aws_instance.web[2]`, `aws_instance.web["a"]` | `aws_instance.webserver`, `module.x.aws_instance.web` |
| `aws_instance.web[0]` | `aws_instance.web[0]` | `aws_instance.web[1]` |
| `module.app` | `module.app.aws_s3_bucket.x`, `module.app["prod"].module.db.aws_db_instance.main` | `module.apps.aws_s3_bucket.x` |
| `module.app["prod"]` | `module.app["prod"].aws_s3_bucket.x` | `module.app["staging"].aws_s3_bucket.x` |
| `module.*.aws_db_instance.main` | `module.a.aws_db_instance.main`, `module.a.module.b.aws_db_instance.main` | `aws_db_instance.main` |
| `aws_s3_bucket.*` | `aws_s3_bucket.logs` | `aws_s3_bucket_policy.logs` |

planguard checks a resource's address and, after a `moved` block, its address before the move, so moving a resource does not take its protection away in the same plan.

Mistakes are errors (exit code 2) rather than rules that quietly protect nothing: an unknown key such as `adress`, an `address` without a resource name such as `aws_s3_bucket` (that is a `type`), an address that is neither a resource nor a module such as `module.db.aws_db_instance`, a `type` with a dot in it, a pattern with an empty part or spaces around it, an action other than delete, replace or update, `update` without `arguments`, or a file without any `[[protect]]` table. A rule that matches no resource in the plan gets a warning that names it, since that usually means a typo in a pattern.

### Protecting arguments

Some changes in place are as dangerous as a deletion, or are the first step towards one: turning off `deletion_protection` so that a later plan can delete the database, or a major engine upgrade that cannot be rolled back. `arguments` names the top-level arguments that an update must not change:

```toml
[[protect]]
type = "aws_db_instance"
arguments = ["deletion_protection", "engine_version", "backup_retention_period"]
```

An update that changes any of them is blocked, and the report says which: `deletion_protection changes`. An update that changes other arguments passes, and so does one that sets them to the values they have. An argument whose new value is known only after apply counts as changed, and a nested block, such as `backup` in `arguments = ["backup"]`, counts as changed when anything in it changes. planguard compares the old and new values in the plan and never prints them. A name that none of the resources the rule covers has in the plan, such as `deletion_protecton`, is an error (exit code 2), since it would protect nothing.

### Workspaces and environments

Rules outside `[workspaces]` apply everywhere. A `[workspaces.NAME]` section adds rules for one workspace:

```toml
[[protect]]
type = "aws_db_instance"

[[workspaces.prod.protect]]
type = ["aws_s3_bucket", "aws_dynamodb_table"]

# Workspaces with no rules of their own
[workspaces.staging]
[workspaces."preview-*"]
```

planguard takes the workspace from `--workspace` (the action's `workspace` input) or else `TF_WORKSPACE`. Section names may use `*`, and every section that matches applies. Once the file has sections, a missing workspace, or one without a section, is an error, so a typo such as `prdo` cannot leave production unprotected; give workspaces with no rules of their own an empty section, as above. With one folder per environment instead of workspaces, pass the environment's name as the workspace.

## Allowing a deliberate change

Exceptions name exact addresses, as planguard prints them, never patterns. There are two kinds:

- **For one run**: the environment variable `PLANGUARD_ALLOW`, or the action's `allow` input, lists addresses separated by spaces, commas or lines. Every protected change to them is allowed in this run.

  ```sh
  PLANGUARD_ALLOW='module.db.aws_db_instance.main' planguard check --plan plan.out
  ```

- **Reviewed in the pull request**: `planguard-allow.toml`, next to `planguard.toml`, so the exception shows in the diff and is reviewed with the change.

  ```toml
  [[allow]]
  address = "module.db.aws_db_instance.main"
  actions = ["replace"]  # default: delete, replace and update
  reason = "Postgres 17 upgrade; the data is restored from the snapshot"
  workspace = "staging"  # optional: only in this workspace, which may use *
  ```

  `reason` is required. Unknown keys are errors, as in `planguard.toml`.

Allowed changes are listed in the report, with the exception that allowed them. An exception that allows nothing in the plan gets a warning, so one left over after its change was applied is easy to spot; remove it in a later pull request.

## How it works

1. planguard reads `resource_changes` from the plan: for each resource its address, the address before a `moved` block, its type, mode and actions, the reason the plan gives for them, and the names of the top-level arguments that force a replacement. For an update in place, it compares each top-level argument before and after, and keeps the names of those that change. Nothing else in the plan is used, no variables, outputs, prior state or configuration, and no value is kept or printed.
2. Data sources are skipped. An action that this version does not know, which could destroy something, makes the check fail with exit code 2 rather than pass. A resource is **deleted** when its actions are `delete`, and **replaced** when they are `delete` and `create` in either order, which covers `create_before_destroy`. A `create` that forgets the old object instead of deleting it counts as a replacement too, since the resource then points at a new object. Deposed objects, left behind by a replacement that did not finish, are checked like any other.
3. A change is **blocked** when a rule matches the resource and forbids the change: a delete, a replace, or an update that changes one of the rule's `arguments`. An exception that names the resource's address and allows that action lets it through.
4. Each blocked or allowed change says why the plan makes it, from the plan's `action_reason`: its resource block or module was removed from the configuration (where `prevent_destroy` would have gone with the block), its index or key left `count` or `for_each`, it is tainted, `-replace` or `replace_triggered_by` asked for it, or the named arguments cannot change in place.
5. When the plan changes resources in more than one module, the report counts the changes in each module instance, so a reviewer sees where they are before reading the plan.
6. Warnings, which do not fail the check: a protected resource moved to an address that no rule protects; a protected resource that leaves the state without being deleted (a `removed` block with `destroy = false`), so planguard no longer sees what happens to it; an exception that allows nothing in the plan; a rule that matches no resource in the plan.

```console
$ planguard check --plan plan.out
planguard: 1 create, 2 update, 2 replace, 3 delete, 1 forget; 7 protected resources in the plan
Blocked:
  replace  module.db.aws_db_instance.main
           engine cannot change in place; protected by type aws_db_instance: Customer data
  replace  module.db.aws_db_instance.replica[0]
           replace_triggered_by asked for it; protected by type aws_db_instance: Customer data
  delete   aws_s3_bucket.audit
           its resource block was removed, and prevent_destroy goes with it; protected by address aws_s3_bucket.*
Allowed:
  delete   aws_s3_bucket.site["docs.example.com"]
           for_each no longer includes its key; allowed by planguard-allow.toml: The docs site moved to the new bucket
Warnings:
  module.network.aws_vpc.main moved from aws_vpc.main, which is protected, to an address that no rule protects
By module:
  (root)              1 create, 1 update, 3 delete, 1 forget
  module.app["prod"]  1 update
  module.db           2 replace

3 changes to protected resources blocked.
```

`--markdown` prints the same report as Markdown tables, as the action writes to the job summary, and `--json` as JSON, where `modules` always has the counts by module.

## Security

- **Secrets in the plan.** A plan holds attribute values in clear text, sensitive ones included, as well as variables and outputs. planguard prints none of them: it compares the values of top-level arguments in updates, to name the ones that change, and uses no other value. An invalid plan is reported by the entry and field that is wrong, never by what is in it, and an unexpected error prints where it happened without its message. The tests put a marker in every value of a plan and check that it appears nowhere in any output format, the job summary, the step outputs or the error messages.
- **Who controls the rules.** `planguard.toml` and `planguard-allow.toml` come from the checkout, so a pull request can change them like any other file. Protect them with `CODEOWNERS`, so that a change to the rules or a new exception needs the owners' review. The report lists every allowed change.
- **No script injection.** Inputs reach the action's scripts only as environment variables, never as text in them, and paths are passed as separate arguments, never through a shell. The action uses no other action.
- **Permissions.** The action needs no permission of its own, and `pull-requests: write` with `comment: true`. Only the comment uses `GITHUB_TOKEN` and the GitHub API, to list the pull request's comments and to post or edit its own: one written by `github-actions[bot]` that starts with this check's marker.
- **Running `show`.** With `--plan`, planguard runs `terraform` or `tofu` from the absolute folders on `PATH` only, never from a relative entry such as `.`, with a list of arguments and no shell. It stops the program, and anything the program started, after 300 seconds.
- **Output.** Addresses are printed with control characters escaped. In the action, workflow commands are stopped while the report is printed, so a resource address with `::error::` or `##[add-mask]` in a `for_each` key cannot add annotations or other commands. In the job summary and the pull request comment, names are shown as code, so they cannot add HTML, links or table columns, and GitHub turns no `@name` or `#1` in them into a mention or an issue link.
- **Size.** Plans over 512 MiB, and configuration files over 1 MiB, are refused.

## Limits

- planguard sees what the plan does. Resources deleted in the provider's console, by a `destroy` that skips CI, or dropped with `state rm` are outside it; it protects the path through CI.
- Rules match addresses. After a `moved` block takes a resource to an address that no rule matches, it is unprotected from then on; planguard warns in that plan.
- A plan made with `-target` lists only the targeted resources, so the warning about rules that match nothing can be wrong for it. A rule outside `[workspaces]` that protects resources some workspaces do not have gets the same warning there; move it into the sections of the workspaces that have them.

## Running it locally

```sh
uv tool install git+https://github.com/isumitjha/planguard
terraform plan -out=plan.out
planguard check --plan plan.out
terraform show -json plan.out | planguard check -
```

`--plan` reads the plan file with `terraform show -json`, or `tofu show -json` with `--tool tofu`, in the current folder. `--config` and `--allow-file` name other files, and `planguard check --help` lists every option.

| Exit code | Meaning |
| --------- | ------- |
| 0 | The plan makes no protected change, or only ones that an exception allows |
| 1 | The plan would delete or replace a protected resource, or change a protected argument |
| 2 | Invalid options; a plan or configuration that is missing, unreadable, too large or invalid; an argument in a rule that no resource it covers has; a missing workspace; `show` failing or taking too long; or an unexpected error |

## Development

```sh
uv sync
uv run ruff check . && uv run ruff format --check . && uv run ty check
uv run pytest
```

The tests run offline, on hand-written plans in the format of `terraform show -json`. The tests for `--plan` use stand-in `terraform` and `tofu` scripts, and the action's scripts run with bash against a stand-in runner environment. The pull request comment's tests run the comment step's filter with `jq`, which GitHub-hosted runners have. See [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).

## License

[MIT](LICENSE)
