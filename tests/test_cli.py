import io
import json
import os
import re
import sys
import time
from importlib.metadata import version
from pathlib import Path

import pytest

from planguard import cli
from planguard.cli import main

FIXTURES = Path(__file__).parent / "fixtures"
SECRET = "CANARY"  # in every value of the test plans; it must never be printed


def resource(address, actions, mode="managed", change=None, **fields):
    """A resource_changes entry as `terraform show -json` writes it, with a secret in its values."""
    kind = re.sub(cli.KEY, "", address).split(".")[-2]
    values = {"password": f"{SECRET}-{address}", "tags": {"owner": f"{SECRET}-owner"}}
    return {
        "address": address,
        "mode": mode,
        "type": kind,
        "name": "x",
        "provider_name": "registry.terraform.io/hashicorp/aws",
        "change": {
            "actions": actions,
            "before": None if actions == ["create"] else values,
            "after": None if "delete" in actions and "create" not in actions else values,
            "after_unknown": {},
            "before_sensitive": {"password": True},
            "after_sensitive": {"password": True},
        }
        | (change or {}),
    } | fields


def plan(*entries, **fields):
    return {
        "format_version": "1.2",
        "terraform_version": "1.9.8",
        "variables": {"password": {"value": f"{SECRET}-variable"}},
        "planned_values": {"root_module": {}},
        "resource_changes": list(entries),
        "errored": False,
    } | fields


def planguard(capsys, *args):
    try:
        code = main([str(arg) for arg in args])
    except SystemExit as exc:
        code = exc.code
    out, err = capsys.readouterr()
    return code, out, err


@pytest.fixture
def check(tmp_path, capsys, monkeypatch):
    """Check a plan with `entries` against `rules`, in a clean folder and environment."""
    monkeypatch.chdir(tmp_path)
    for name in ("TF_WORKSPACE", "PLANGUARD_ALLOW", "GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY"):
        monkeypatch.delenv(name, raising=False)

    def run(rules, *entries, args=(), raw=None):
        """`raw` is the plan file's text or bytes instead of a plan with `entries`."""
        (tmp_path / "planguard.toml").write_text(rules)
        path = tmp_path / "plan.json"
        raw = json.dumps(plan(*entries)) if raw is None else raw
        path.write_bytes(raw if isinstance(raw, bytes) else raw.encode())
        saved = any(str(arg).startswith("--plan") for arg in args)
        return planguard(capsys, "check", *args, *([] if saved else [path]))

    return run


DATABASES = '[[protect]]\ntype = "aws_db_instance"\n'
FORMATS = [[], ["--json"], ["--markdown"], ["--github"], ["--github", "--json"]]


@pytest.mark.parametrize(
    ("actions", "action"),
    [
        (["delete"], "delete"),
        (["delete", "create"], "replace"),
        (["create", "delete"], "replace"),
        (["update", "delete"], "delete"),  # a combination no version writes yet still counts
    ],
)
def test_delete_and_replace_in_either_order_are_blocked(check, actions, action):
    code, out, err = check(DATABASES, resource("aws_db_instance.main", actions))
    assert code == 1, err
    assert f"  {action:<7}  aws_db_instance.main\n" in out
    assert "1 change to protected resources blocked." in out


@pytest.mark.parametrize("actions", [["create"], ["update"], ["no-op"]])
def test_other_actions_pass(check, actions):
    code, out, err = check(DATABASES, resource("aws_db_instance.main", actions))
    assert code == 0, err
    assert "No protected resource is deleted or replaced." in out


def test_a_rule_can_forbid_only_delete_or_only_replace(check):
    entries = [
        resource("aws_s3_bucket.a", ["delete"]),
        resource("aws_s3_bucket.b", ["create", "delete"]),
    ]
    code, out, _ = check('[[protect]]\ntype = "aws_s3_bucket"\nactions = ["delete"]\n', *entries)
    assert code == 1
    assert "aws_s3_bucket.a" in out
    assert "aws_s3_bucket.b" not in out
    code, out, _ = check('[[protect]]\ntype = "aws_s3_bucket"\nactions = "replace"\n', *entries)
    assert code == 1
    assert "aws_s3_bucket.a" not in out
    assert "  replace  aws_s3_bucket.b" in out


def test_a_create_that_forgets_the_old_object_is_a_replace(check):
    code, out, _ = check(DATABASES, resource("aws_db_instance.main", ["create", "forget"]))
    assert code == 1
    assert "  replace  aws_db_instance.main" in out


def test_a_forgotten_resource_is_not_blocked_but_warned_about(check):
    """A `removed` block with `destroy = false` leaves the object where it is."""
    code, out, _ = check(DATABASES, resource("aws_db_instance.main", ["forget"]))
    assert code == 0
    assert "1 forget; 1 protected resource in the plan" in out
    assert "aws_db_instance.main is protected and leaves the state without being deleted" in out


def test_data_sources_are_never_protected(check):
    entries = [
        resource("data.aws_db_instance.main", ["read"], mode="data"),
        resource("data.aws_db_instance.old", ["delete"], mode="data"),
        resource("aws_s3_bucket.other", ["create"]),
    ]
    code, out, _ = check('[[protect]]\naddress = "*"\n', *entries)
    assert code == 0
    assert out.startswith("planguard: 1 create; 1 protected resource in the plan\n")


def test_a_deposed_object_is_protected_too(check):
    entry = resource("aws_db_instance.main", ["delete"], deposed="1a2b3c4d")
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert "deposed object 1a2b3c4d, left by an unfinished replacement" in out


def test_a_resource_removed_from_the_configuration_is_blocked_and_explained(check):
    entry = resource(
        "aws_db_instance.main", ["delete"], action_reason="delete_because_no_resource_config"
    )
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert (
        "its resource block was removed, and prevent_destroy goes with it; protected by type "
        "aws_db_instance\n" in out
    )


def test_a_module_removed_from_the_configuration_is_blocked(check):
    entry = resource(
        "module.db.aws_db_instance.main", ["delete"], action_reason="delete_because_no_module"
    )
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert "its module was removed, and prevent_destroy goes with it" in out


def test_a_replacement_names_the_arguments_but_not_map_keys(check):
    entry = resource(
        "aws_db_instance.main",
        ["delete", "create"],
        change={"replace_paths": [["engine"], ["tags", f"{SECRET}-key"], ["engine"], [0], []]},
        action_reason="replace_because_cannot_update",
    )
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert "engine and tags cannot change in place" in out
    assert SECRET not in out


def test_an_unknown_action_reason_is_shown_as_it_is(check):
    entry = resource("aws_db_instance.main", ["delete"], action_reason="delete_because_{0}_new")
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert "delete_because_{0}_new; protected by" in out


def test_a_moved_resource_is_protected_by_its_old_address(check):
    rules = '[[protect]]\naddress = "aws_db_instance.old"\n'
    entry = resource(
        "module.db.aws_db_instance.new",
        ["delete", "create"],
        previous_address="aws_db_instance.old",
    )
    code, out, _ = check(rules, entry)
    assert code == 1
    assert "moved from aws_db_instance.old; protected by address aws_db_instance.old" in out


def test_moving_a_resource_out_of_protection_is_a_warning(check):
    rules = '[[protect]]\naddress = "aws_db_instance.old"\n'
    entry = resource(
        "module.db.aws_db_instance.new", ["no-op"], previous_address="aws_db_instance.old"
    )
    code, out, _ = check(rules, entry)
    assert code == 0
    assert (
        "module.db.aws_db_instance.new moved from aws_db_instance.old, which is protected, to an "
        "address that no rule protects" in out
    )
    code, out, _ = check(rules + 'address = ["aws_db_instance.old", "module.db.*"]\n', entry)
    assert "Warnings" not in out


ARGUMENTS = """\
[[protect]]
type = "aws_db_instance"
arguments = ["deletion_protection", "engine_version", "backup"]
reason = "Production database"
"""


def update(address, before, after, unknown=None):
    """An update in place from `before` to `after`, with a secret that changes too. As in a real
    plan, the values hold every argument of the resource type, null or not."""
    schema = dict.fromkeys(("deletion_protection", "engine_version", "backup"))
    secrets = {"password": f"{SECRET}-old"}, {"password": f"{SECRET}-new"}
    change = {"before": schema | before | secrets[0], "after": schema | after | secrets[1]}
    return resource(address, ["update"], change=change | {"after_unknown": unknown or {}})


def test_an_update_that_changes_a_protected_argument_is_blocked(check):
    entries = [
        update("aws_db_instance.a", {"deletion_protection": True}, {"deletion_protection": False}),
        update("aws_db_instance.b", {"engine_version": "16.4"}, {"engine_version": "17.1"}),
        update("aws_db_instance.c", {"deletion_protection": True}, {"deletion_protection": True}),
        update(
            "aws_db_instance.d",
            {"engine_version": "16", "deletion_protection": True},
            {"engine_version": "17", "deletion_protection": False},
        ),
    ]
    code, out, err = check(ARGUMENTS, *entries)
    assert code == 1, err
    assert out.count("  update ") == 3
    assert (
        "  update   aws_db_instance.a\n           deletion_protection changes; protected by type "
        "aws_db_instance: Production database\n" in out
    )
    assert "  update   aws_db_instance.b\n           engine_version changes;" in out
    assert "aws_db_instance.c" not in out  # only its password changes
    assert "deletion_protection and engine_version change;" in out
    assert "password" not in out
    assert SECRET not in out + err


def test_an_argument_known_only_after_apply_counts_as_changed(check):
    """The plan leaves unknown values out of `after`: only `after_unknown` shows that a value
    that was null will change."""
    entries = [
        update("aws_db_instance.a", {"engine_version": None}, {}, {"engine_version": True}),
        update("aws_db_instance.b", {"backup": [{}]}, {"backup": [{}]}, {"backup": [{"w": True}]}),
        update("aws_db_instance.c", {"tags": None}, {}, {"tags": True, "backup": [{}]}),
    ]
    code, out, _ = check(ARGUMENTS, *entries)
    assert code == 1
    assert "aws_db_instance.a\n           engine_version changes;" in out
    assert "aws_db_instance.b\n           backup changes;" in out
    assert "aws_db_instance.c" not in out


def test_a_misspelled_argument_is_an_error(check):
    entry = update(
        "aws_db_instance.a", {"deletion_protection": True}, {"deletion_protection": False}
    )
    rules = '[[protect]]\ntype = "aws_db_instance"\narguments = ["deletion_protecton"]\n'
    code, out, err = check(rules, entry, resource("aws_db_instance.b", ["no-op"]))
    assert code == 2
    assert out == ""
    assert (
        "the rule for type aws_db_instance names the argument deletion_protecton, which no "
        "resource it covers in this plan has; check the spelling" in err
    )
    assert SECRET not in err


def test_each_argument_needs_only_one_covered_resource_that_has_it(check):
    """A rule for several types may name arguments that only some of them have."""
    entries = [
        update("aws_db_instance.a", {"deletion_protection": True}, {"deletion_protection": False}),
        resource("aws_s3_bucket.b", ["update"], change={"before": {"force_destroy": False}}),
    ]
    rules = """\
[[protect]]
type = ["aws_db_instance", "aws_s3_bucket"]
arguments = ["deletion_protection", "force_destroy"]
"""
    code, out, _ = check(rules, *entries)
    assert code == 1
    assert "aws_db_instance.a\n           deletion_protection changes;" in out


def test_arguments_add_update_to_the_actions_of_a_rule(check):
    entries = [
        resource("aws_db_instance.a", ["delete"]),
        update("aws_db_instance.b", {"engine_version": "16"}, {"engine_version": "17"}),
    ]
    code, out, _ = check(ARGUMENTS, *entries)
    assert "2 changes to protected resources blocked." in out
    code, out, _ = check(ARGUMENTS + 'actions = ["update"]\n', *entries)
    assert code == 1
    assert "1 change to protected resources blocked." in out
    assert "aws_db_instance.a" not in out
    code, out, _ = check(DATABASES, *entries)
    assert "  update " not in out  # without arguments, updates pass as before


def test_exceptions_allow_updates(check, tmp_path, monkeypatch):
    entry = update("aws_db_instance.a", {"engine_version": "16"}, {"engine_version": "17"})
    allow = tmp_path / "planguard-allow.toml"
    allow.write_text('[[allow]]\naddress = "aws_db_instance.a"\nreason = "Planned upgrade"\n')
    code, out, _ = check(ARGUMENTS, entry)
    assert code == 0
    assert "engine_version changes; allowed by planguard-allow.toml: Planned upgrade" in out
    allow.write_text(allow.read_text() + 'actions = ["delete", "replace"]\n')
    code, out, _ = check(ARGUMENTS, entry)
    assert code == 1
    allow.unlink()
    monkeypatch.setenv("PLANGUARD_ALLOW", "aws_db_instance.a")
    code, out, _ = check(ARGUMENTS, entry)
    assert code == 0


def test_updates_are_reported_in_json_and_annotations(check, tmp_path):
    entry = update("aws_db_instance.a", {"engine_version": "16"}, {"engine_version": "17"})
    code, out, err = check(ARGUMENTS, entry, args=["--json", "--github"])
    assert code == 1
    blocked = json.loads(out.split("\n", 1)[1].rsplit("\n", 2)[0])["blocked"][0]
    assert blocked["action"] == "update"
    assert blocked["changed_arguments"] == ["engine_version"]
    assert blocked["rule"]["arguments"] == ["deletion_protection", "engine_version", "backup"]
    assert "aws_db_instance.a would be changed in place; it is protected" in err


@pytest.mark.parametrize("args", FORMATS, ids=" ".join)
def test_no_value_of_an_update_is_printed(tmp_path, capsys, monkeypatch, args):
    monkeypatch.delenv("PLANGUARD_ALLOW", raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    rules = tmp_path / "planguard.toml"
    rules.write_text(
        '[[protect]]\ntype = ["aws_ecs_service", "aws_s3_bucket"]\narguments = ["task_definition", "tags"]\n'
    )
    code, out, err = planguard(capsys, "check", *args, "--config", rules, FIXTURES / "plan.json")
    assert code == 1, err
    written = [
        path.read_text() for path in (tmp_path / "output", tmp_path / "summary.md") if path.exists()
    ]
    for text in [out, err, *written]:
        assert SECRET not in text
    assert "task_definition" in out


def test_deeply_nested_values_never_crash_the_comparison(check):
    entry = update("aws_db_instance.a", {"backup": "DEEP"}, {"backup": ["DEEP"]})
    raw = json.dumps(plan(entry)).replace('"DEEP"', "[" * 50_000 + "]" * 50_000)
    code, _, err = check(ARGUMENTS, raw=raw)
    assert code in (1, 2)  # depending on how deep this Python's JSON parser goes
    assert "unexpected error" not in err


@pytest.mark.parametrize(
    ("pattern", "address", "matches"),
    [
        ("aws_instance.web", "aws_instance.web", True),
        ("aws_instance.web", "aws_instance.web[0]", True),
        ("aws_instance.web", 'aws_instance.web["a.b"]', True),
        ("aws_instance.web", "aws_instance.webserver", False),
        ("aws_instance.web", "module.x.aws_instance.web", False),
        ("aws_instance.web[0]", "aws_instance.web[0]", True),
        ("aws_instance.web[0]", "aws_instance.web[1]", False),
        ("aws_instance.web[0]", "aws_instance.web0", False),  # brackets are not a character set
        ("aws_instance.web[*]", 'aws_instance.web["a.b"]', True),
        ("aws_instance.we?", "aws_instance.web", False),  # only * is a wildcard
        ("AWS_instance.web", "aws_instance.web", False),
        ("aws_s3_bucket.*", "aws_s3_bucket.logs", True),
        ("aws_s3_bucket.*", "aws_s3_bucket_policy.logs", False),
        ("module.db.*", "module.db.aws_db_instance.main", True),
        ("module.db.*", "module.db[0].aws_db_instance.main", True),
        ("module.db.*", 'module.db["eu"].module.inner.aws_db_instance.main', True),
        ("module.db.*", "module.dbx.aws_db_instance.main", False),
        ("module.*.aws_db_instance.main", "module.a.module.b.aws_db_instance.main", True),
        ("module.db", "module.db.aws_db_instance.main", True),
        ("module.db", 'module.db[0].module.inner["a"].aws_s3_bucket.x', True),
        ("module.db", "module.dbx.aws_db_instance.main", False),
        ("module.db", "aws_db_instance.db", False),
        ('module.app["prod"]', 'module.app["prod"].module.x.aws_s3_bucket.y', True),
        ('module.app["prod"]', 'module.app["staging"].aws_s3_bucket.y', False),
        ("module.app.module.db", 'module.app["prod"].module.db.aws_db_instance.x', True),
        ("module.app.module.db", "module.app.aws_db_instance.x", False),
        ("module.app.aws_instance.web[0]", 'module.app["prod"].aws_instance.web[0]', True),
        ("module.app.aws_instance.web[0]", 'module.app["prod"].aws_instance.web[1]', False),
        ('module.app["prod"].*', 'module.app["prod"].aws_instance.web', True),
        ('module.app["prod"].*', 'module.app["staging"].aws_instance.web', False),
        ('module.app["prod-*"].*', 'module.app["prod-eu"].aws_instance.web', True),
        ('aws_s3_bucket.site["a.b"]', 'aws_s3_bucket.site["a.b"]', True),
        ('aws_s3_bucket.site["a.b"]', 'aws_s3_bucket.site["aXb"]', False),  # a dot is a dot
        ('aws_s3_bucket.site["a\\"]b"]', 'aws_s3_bucket.site["a\\"]b"]', True),
        ("*", 'module.x["y"].aws_s3_bucket.z[0]', True),
    ],
)
def test_address_patterns(pattern, address, matches):
    assert bool(cli.address_glob(pattern).fullmatch(address)) == matches


@pytest.mark.parametrize(
    ("pattern", "kind", "matches"),
    [
        ("aws_db_instance", "aws_db_instance", True),
        ("aws_db_instance", "aws_db_instance_automated_backups_replication", False),
        ("aws_db_*", "aws_db_instance", True),
        ("*_db_instance", "aws_db_instance", True),
        ("aws_db_*", "aws_rds_cluster", False),
    ],
)
def test_type_patterns(pattern, kind, matches):
    assert bool(cli.glob(pattern).fullmatch(kind)) == matches


def test_a_type_rule_covers_every_module_and_instance(check):
    entries = [
        resource('module.app["prod"].module.db.aws_db_instance.main[0]', ["delete"]),
        resource("aws_db_instance.main", ["delete"]),
        resource("aws_rds_cluster.main", ["delete"]),
    ]
    code, out, _ = check(DATABASES, *entries)
    assert code == 1
    assert '  delete   module.app["prod"].module.db.aws_db_instance.main[0]\n' in out
    assert "  delete   aws_db_instance.main\n" in out
    assert "aws_rds_cluster" not in out


def test_address_and_type_in_one_rule_must_both_match(check):
    rules = '[[protect]]\naddress = "module.prod.*"\ntype = ["aws_db_instance", "aws_s3_bucket"]\n'
    entries = [
        resource("module.prod.aws_db_instance.main", ["delete"]),
        resource("module.prod.aws_instance.web", ["delete"]),
        resource("module.dev.aws_db_instance.main", ["delete"]),
    ]
    code, out, _ = check(rules, *entries)
    assert code == 1
    assert "1 change to protected resources blocked." in out
    assert "protected by address module.prod.* and type aws_db_instance or aws_s3_bucket\n" in out


def test_each_rule_that_matches_nothing_in_the_plan_is_a_warning(check):
    rules = DATABASES + '[[protect]]\naddress = "module.databse.*"\nreason = "typo"\n'
    code, out, _ = check(rules, resource("aws_db_instance.a", ["create"]))
    assert code == 0
    assert out.split("Warnings:\n")[1].split("\n\n")[0] == (
        "  no resource in this plan matches the rule for address module.databse.*: typo; check "
        "its patterns"
    )
    code, out, _ = check(rules, raw=json.dumps({"format_version": "1.2", "planned_values": {}}))
    assert "Warnings" not in out  # a plan without resources


def test_a_module_address_protects_everything_in_the_module(check):
    entries = [
        resource("module.db.aws_db_instance.main", ["delete"]),
        resource('module.db[0].module.backup.aws_s3_bucket.b["x"]', ["delete"]),
        resource('module.app["prod"].aws_s3_bucket.a', ["delete"]),
        resource('module.app["staging"].aws_s3_bucket.a', ["delete"]),
        resource("module.dbx.aws_db_instance.main", ["delete"]),
    ]
    code, out, _ = check('[[protect]]\naddress = ["module.db", \'module.app["prod"]\']\n', *entries)
    assert code == 1
    blocked = [line.split()[1] for line in out.splitlines() if line.startswith("  delete ")]
    assert blocked == [
        "module.db.aws_db_instance.main",
        'module.db[0].module.backup.aws_s3_bucket.b["x"]',
        'module.app["prod"].aws_s3_bucket.a',
    ]


@pytest.mark.parametrize("actions", [["destroy"], ["delete", "\x1b[2J@admin <b>x</b>"], ["Delete"]])
def test_an_unknown_action_is_an_error(check, actions):
    """A new kind of action may destroy something, and its name could hold anything."""
    code, out, err = check(DATABASES, resource("aws_s3_bucket.a", actions))
    assert code == 2
    assert out == ""
    assert "has an action other than no-op, create, read, update, delete, forget" in err
    assert "\x1b" not in err
    assert "@admin" not in err


WORKSPACES = """\
[[protect]]
type = "aws_db_instance"

[workspaces.prod]
[[workspaces.prod.protect]]
type = "aws_s3_bucket"

[workspaces."pr-*"]

[workspaces.staging]
"""


def test_workspace_rules_apply_only_in_their_workspace(check, monkeypatch):
    entries = [
        resource("aws_db_instance.main", ["delete"]),
        resource("aws_s3_bucket.logs", ["delete"]),
    ]
    code, out, _ = check(WORKSPACES, *entries, args=["--workspace", "prod"])
    assert code == 1
    assert "2 changes to protected resources blocked." in out
    assert "workspace prod" in out
    code, out, _ = check(WORKSPACES, *entries, args=["--workspace", "staging"])
    assert "1 change to protected resources blocked." in out
    assert "aws_s3_bucket.logs" not in out
    monkeypatch.setenv("TF_WORKSPACE", "pr-42")
    code, out, _ = check(WORKSPACES, *entries)
    assert "1 change to protected resources blocked." in out
    assert "workspace pr-42" in out
    code, out, _ = check(WORKSPACES, *entries, args=["--workspace", "prod"])
    assert "2 changes to protected resources blocked." in out


def test_a_config_with_workspaces_needs_one(check):
    code, out, err = check(WORKSPACES, resource("aws_db_instance.main", ["delete"]))
    assert code == 2
    assert out == ""
    assert "has rules for some workspaces, so name the workspace with --workspace or" in err


def test_an_empty_workspace_is_no_workspace(check, monkeypatch):
    monkeypatch.setenv("TF_WORKSPACE", "")
    code, _, err = check(WORKSPACES)
    assert code == 2
    assert "name the workspace with --workspace or TF_WORKSPACE" in err


def test_a_workspace_without_a_section_is_refused(check):
    code, _, err = check(WORKSPACES, args=["--workspace", "prdo"])
    assert code == 2
    assert "has no [workspaces] section for the workspace prdo" in err


def test_without_sections_the_workspace_is_only_reported(check):
    code, out, _ = check(
        DATABASES, resource("aws_db_instance.main", ["create"]), args=["--workspace", "dev"]
    )
    assert code == 0
    assert "workspace dev" in out


def test_the_variable_allows_exact_addresses_for_one_run(check, monkeypatch):
    entries = [
        resource("aws_db_instance.main", ["delete"]),
        resource("aws_db_instance.web[0]", ["delete"]),
        resource('aws_db_instance.site["a, b"]', ["delete", "create"]),
    ]
    monkeypatch.setenv(
        "PLANGUARD_ALLOW",
        ' aws_db_instance.main,aws_db_instance.web\n aws_db_instance.site["a, b"] ',
    )
    code, out, _ = check(DATABASES, *entries)
    assert code == 1
    blocked, allowed = out.split("Allowed:")
    assert "aws_db_instance.web[0]" in blocked  # not allowed by aws_db_instance.web
    assert "aws_db_instance.main\n           allowed by PLANGUARD_ALLOW\n" in allowed
    assert 'aws_db_instance.site["a, b"]\n           allowed by PLANGUARD_ALLOW' in allowed
    assert (
        "PLANGUARD_ALLOW allows aws_db_instance.web, but this plan makes no protected change to it"
        in out
    )
    assert "allows aws_db_instance.main" not in out


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ('aws_s3_bucket.b["unterminated', "PLANGUARD_ALLOW must list exact resource addresses"),
        ("aws_db_instance.*", "PLANGUARD_ALLOW: aws_db_instance.* is a pattern"),
        ("a " * 20000 + '"', "PLANGUARD_ALLOW must list exact resource addresses"),
    ],
)
def test_the_variable_must_hold_exact_addresses(check, monkeypatch, value, message):
    monkeypatch.setenv("PLANGUARD_ALLOW", value)
    code, _, err = check(DATABASES)
    assert code == 2
    assert message in err


def test_the_variable_may_name_a_key_with_a_star(check, monkeypatch):
    monkeypatch.setenv("PLANGUARD_ALLOW", 'aws_db_instance.x["*"]')
    code, out, _ = check(DATABASES, resource('aws_db_instance.x["*"]', ["delete"]))
    assert code == 0
    assert "allowed by PLANGUARD_ALLOW" in out


ALLOW = """\
[[allow]]
address = ["aws_db_instance.main", "aws_db_instance.gone"]
actions = ["replace"]
reason = "Engine upgrade, see the migration plan"

[[allow]]
address = "aws_db_instance.dev"
workspace = "dev-*"
reason = "Rebuilt every week"
"""


def test_the_allow_file_allows_only_its_actions_and_workspace(check, tmp_path):
    (tmp_path / "planguard-allow.toml").write_text(ALLOW)
    entries = [
        resource("aws_db_instance.main", ["create", "delete"]),
        resource("aws_db_instance.dev", ["delete"]),
    ]
    code, out, _ = check(DATABASES, *entries)
    assert code == 1
    assert "  delete   aws_db_instance.dev\n" in out.split("Allowed:")[0]
    assert (
        "  replace  aws_db_instance.main\n           allowed by planguard-allow.toml: Engine "
        "upgrade, see the migration plan\n" in out
    )
    assert "planguard-allow.toml allows aws_db_instance.gone, but this plan makes no" in out
    code, out, _ = check(DATABASES, *entries, args=["--workspace", "dev-1"])
    assert code == 0
    assert "No protected resource is deleted or replaced (2 allowed)." in out
    code, out, _ = check(DATABASES, resource("aws_db_instance.main", ["delete"]))
    assert code == 1  # replace is allowed, delete is not


def test_the_allow_file_is_found_next_to_the_rules(check, tmp_path, capsys):
    folder = tmp_path / "infra"
    folder.mkdir()
    (folder / "planguard.toml").write_text(DATABASES)
    (folder / "planguard-allow.toml").write_text(
        '[[allow]]\naddress = "aws_db_instance.main"\nreason = "r"\n'
    )
    (tmp_path / "plan.json").write_text(
        json.dumps(plan(resource("aws_db_instance.main", ["delete"])))
    )
    code, out, _ = planguard(
        capsys, "check", "--config", folder / "planguard.toml", tmp_path / "plan.json"
    )
    assert code == 0
    assert "allowed by " in out
    other = tmp_path / "other.toml"
    other.write_text('[[allow]]\naddress = "aws_s3_bucket.x"\nreason = "r"\n')
    code, out, _ = planguard(
        capsys,
        "check",
        "--config",
        folder / "planguard.toml",
        "--allow-file",
        other,
        tmp_path / "plan.json",
    )
    assert code == 1


def test_a_missing_allow_file_is_an_error_only_when_named(check):
    code, _, err = check(DATABASES, args=["--allow-file", "missing.toml"])
    assert code == 2
    assert "missing.toml cannot be read" in err


@pytest.mark.parametrize(
    ("allow", "message"),
    [
        ('[[allow]]\naddress = "aws_db_instance.main"\n', "needs a reason"),
        ('[[allow]]\naddress = "aws_db_instance.main"\nreason = " "\n', "needs a reason"),
        ('[[allow]]\nreason = "r"\n', "needs an address"),
        ('[[allow]]\naddress = "aws_db_instance.*"\nreason = "r"\n', "is a pattern"),
        ('[[allow]]\naddress = "a.b"\nreason = "r"\nexpires = 2027-01-01\n', "unknown key expires"),
        ('[[allow]]\naddress = "a.b"\nreason = "r"\nactions = ["destroy"]\n', "not destroy"),
        ('[[allow]]\naddress = "a.b"\nreason = "r"\nworkspace = ["a", "b"]\n', "one string"),
        ('allow = "aws_db_instance.main"\n', "allow must be written as [[allow]] tables"),
        ('[[alow]]\naddress = "a.b"\n', "unknown key alow"),
    ],
)
def test_invalid_allow_files_are_refused(check, tmp_path, allow, message):
    (tmp_path / "planguard-allow.toml").write_text(allow)
    code, out, err = check(DATABASES, resource("aws_db_instance.main", ["delete"]))
    assert code == 2
    assert out == ""
    assert message in err


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ("", "protects nothing"),
        ("[workspaces.prod]\n", "protects nothing"),
        ('[[protect]]\nadress = "aws_db_instance.main"\n', "unknown key adress"),
        ('[[protect]]\nreason = "r"\n', "needs an address, a type or both"),
        ('[[protect]]\ntype = "aws_db_instance.main"\n', "type aws_db_instance.main is an address"),
        ('[[protect]]\naddress = "data.aws_iam_policy.x"\n', "is a data source"),
        ('[[protect]]\naddress = "module.x.data.aws_iam_policy.x"\n', "is a data source"),
        ('[[protect]]\naddress = "module.db.aws_db_instance"\n', "is neither a resource address"),
        ('[[protect]]\naddress = "aws_s3_bucket.a.b"\n', "nor a module address, such as module.db"),
        ('[[protect]]\naddress = "aws_s3_bucket"\n', "has no resource name; to protect every"),
        ('[[protect]]\naddress = "module.db."\n', "address module.db. has an empty part"),
        ("[[protect]]\naddress = 'module..x[\"a..b\"]'\n", "has an empty part"),
        ('[[protect]]\ntype = "aws_db_instance"\nactions = ["destroy"]\n', "not destroy"),
        ('[[protect]]\ntype = "a"\nactions = ["update"]\n', "arguments and the action update go"),
        ('[[protect]]\ntype = "a"\narguments = "b"\nactions = "delete"\n', "update go together"),
        ('[[protect]]\ntype = "a"\narguments = ["backup.window"]\n', "backup.window has a dot"),
        ('[[protect]]\ntype = "aws_db_instance"\nactions = []\n', "actions must be a string"),
        ('[[protect]]\ntype = ""\n', "type '' is empty"),
        ('[[protect]]\naddress = " aws_s3_bucket.a"\n', "has spaces around it"),
        ('[[protect]]\naddress = ["a.b", 1]\n', "address must be a string or a list"),
        ('[[protect]]\ntype = "aws_db_instance"\nreason = 1\n', "reason must be a string"),
        ('protect = "aws_db_instance"\n', "protect must be written as [[protect]] tables"),
        ('workspaces = "prod"\n', "workspaces must be written as [workspaces.NAME] tables"),
        ('[workspaces.prod]\ntype = "aws_s3_bucket"\n', "[workspaces.prod]: unknown key type"),
        ('[[protect]\ntype = "x"\n', "planguard.toml: "),
        ("[[protect]]\ntype = 'x\n", "planguard.toml: "),
    ],
)
def test_invalid_rules_are_refused(check, rules, message):
    code, out, err = check(rules, resource("aws_db_instance.main", ["delete"]))
    assert code == 2
    assert out == ""
    assert message in err


def test_a_missing_config_is_an_error(check, tmp_path):
    code, _, err = check(DATABASES, args=["--config", tmp_path / "nowhere.toml"])
    assert code == 2
    assert "nowhere.toml cannot be read" in err


def test_a_config_that_is_not_utf8_is_an_error(check, tmp_path):
    other = tmp_path / "latin1.toml"
    other.write_bytes('[[protect]]\ntype = "caf\xe9"\n'.encode("latin-1"))
    code, _, err = check(DATABASES, args=["--config", other])
    assert code == 2
    assert "latin1.toml is not UTF-8 text" in err


@pytest.mark.parametrize(
    ("raw", "message"),
    [
        ("", "is not valid JSON (line 1, column 1)"),
        ('{"format_version": "1.2", "planned_values": {', "is not valid JSON"),
        (b'{"format_version": "\xff"}', "is not UTF-8 text"),
        ("[]", "is not a plan: save one with `plan -out=FILE`"),
        ('{"format_version": "1.0", "values": {}}', "is not a plan"),
        ('{"planned_values": {}}', "has a plan format other than 1.x"),
        ('{"format_version": "2.0", "planned_values": {}}', "has a plan format other than 1.x"),
        ('{"format_version": 1, "planned_values": {}}', "has a plan format other than 1.x"),
        (
            '{"format_version": "1.2", "planned_values": {}, "errored": true}',
            "is a plan that errored, so it may not list every change",
        ),
        ('{"format_version": "1.2", "resource_changes": {}}', "resource_changes is not a list"),
        (
            '{"format_version": "1.2", "resource_changes": [1]}',
            "resource_changes[0] is not an object",
        ),
        (
            "[command]/home/runner/work/_temp/terraform-bin show -json plan.out\n{}",
            "it starts with a line from the setup-terraform wrapper",
        ),
        ("[" * 10**6 + "]" * 10**6, "is nested too deeply to be a plan"),
    ],
)
def test_invalid_plans_are_refused(check, raw, message):
    code, out, err = check(DATABASES, raw=raw)
    assert code == 2
    assert out == ""
    assert message in err


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"mode": "managed", "type": "t", "change": {"actions": ["delete"]}}, "has no address"),
        ({"address": "t.a", "mode": "managed", "type": "t"}, "has no list of actions"),
        ({"address": "t.a", "mode": "managed", "type": "t", "change": {"actions": []}}, "actions"),
        (
            {"address": "t.a", "mode": "managed", "type": "t", "change": {"actions": "delete"}},
            "actions",
        ),
        (
            {
                "address": "t.a",
                "mode": "managed",
                "type": "t",
                "change": {"actions": ["delete"]},
                "previous_address": 1,
            },
            "previous_address is not a string",
        ),
        (
            {
                "address": "t.a",
                "mode": "managed",
                "type": "t",
                "change": {"actions": ["delete"]},
                "module_address": ["module.db"],
            },
            "module_address is not a string",
        ),
    ],
)
def test_invalid_resource_changes_are_refused(check, entry, message):
    """A plan that planguard cannot read in full fails the check instead of passing it."""
    good = resource("aws_s3_bucket.a", ["create"])
    code, out, err = check(DATABASES, raw=json.dumps(plan(good, entry)))
    assert code == 2
    assert out == ""
    assert "resource_changes[1]" in err
    assert message in err


def test_a_plan_without_changes_passes(check):
    code, out, _ = check(DATABASES, raw=json.dumps({"format_version": "1.2", "planned_values": {}}))
    assert code == 0
    assert out.startswith("planguard: no resource changes; 0 protected resources in the plan\n")
    assert "Warnings" not in out
    code, out, _ = check(DATABASES, resource("data.aws_db_instance.a", ["read"], mode="data"))
    assert "Warnings" not in out


def test_a_plan_with_a_byte_order_mark_is_read(check):
    raw = "﻿" + json.dumps(plan(resource("aws_db_instance.main", ["delete"])))
    code, _, _ = check(DATABASES, raw=raw.encode())
    assert code == 1


def test_a_plan_larger_than_the_limit_is_refused(check, monkeypatch):
    monkeypatch.setattr(cli, "MAX_PLAN", 2**20)
    code, out, err = check(DATABASES, raw=json.dumps(plan(padding="x" * 2**20)))
    assert code == 2
    assert out == ""
    assert "plan.json is larger than 1 MiB" in err


def test_a_large_plan_is_checked_in_full(check):
    entries = [
        resource(f'module.m[{n % 50}].aws_db_instance.db["k{n}"]', ["no-op"]) for n in range(20_000)
    ]
    entries.append(resource('module.m[7].aws_db_instance.db["last"]', ["delete"]))
    rules = DATABASES + '[[protect]]\naddress = "module.m.aws_s3_bucket.*"\n'
    started = time.monotonic()
    code, out, _ = check(rules, *entries)
    assert code == 1
    assert "1 delete; 20001 protected resources in the plan" in out
    assert time.monotonic() - started < 60


def test_the_plan_can_come_from_standard_input(check, capsys, monkeypatch):
    check(DATABASES)
    document = json.dumps(plan(resource("aws_db_instance.main", ["delete"])))
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(document.encode())))
    code, out, _ = planguard(capsys, "check", "-")
    assert code == 1
    assert "aws_db_instance.main" in out
    monkeypatch.setattr(cli, "MAX_PLAN", 100)
    monkeypatch.setattr(sys, "stdin", io.TextIOWrapper(io.BytesIO(document.encode())))
    code, _, err = planguard(capsys, "check", "-")
    assert code == 2
    assert "standard input is larger than 0 MiB" in err


def test_only_regular_files_are_read(check, tmp_path, capsys):
    check(DATABASES)
    os.mkfifo(tmp_path / "fifo")  # opening it for reading would wait for a writer
    for args in (
        ["fifo"],
        ["."],
        ["--allow-file", "fifo", "plan.json"],
        ["--config", ".", "plan.json"],
    ):
        code, _, err = planguard(capsys, "check", *args)
        assert code == 2
        assert "is not a regular file" in err


def test_a_config_larger_than_the_limit_is_refused(check):
    code, _, err = check(DATABASES + "# " + "x" * 2**20 + "\n")
    assert code == 2
    assert "planguard.toml is larger than 1 MiB" in err


@pytest.mark.parametrize("args", FORMATS, ids=" ".join)
def test_no_value_from_the_plan_is_ever_printed(tmp_path, capsys, monkeypatch, args):
    for name in ("TF_WORKSPACE", "PLANGUARD_ALLOW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    document = (FIXTURES / "plan.json").read_text()
    assert document.count(SECRET) > 20
    code, out, err = planguard(
        capsys, "check", *args, "--config", FIXTURES / "planguard.toml", FIXTURES / "plan.json"
    )
    assert code == 1, err
    written = [path.read_text() for path in tmp_path.iterdir()]
    for text in [out, err, *written]:
        assert SECRET not in text
        for value in ("postgres", "mysql", "hunter2", "eu-west-1", "10.0.0.0/16"):
            assert value not in text
    assert "module.db.aws_db_instance.main" in out


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps(plan(resource("a.b", ["delete"]) | {"address": [f"{SECRET}-address"]})),
        json.dumps(plan(resource("a.b", ["delete"]) | {"type": {SECRET: 1}})),
        json.dumps(plan(resource("a.b", [f"{SECRET}-action", 1]))),
        json.dumps(plan(resource("a.b", ["delete"], deposed=[SECRET]))),
        json.dumps(plan(resource("a.b", ["delete"], action_reason={SECRET: SECRET}))),
        json.dumps(plan(format_version=f"{SECRET}-format")),
        json.dumps(plan(resource_changes=f"{SECRET}-changes")),
        json.dumps(plan(resource_changes=[f"{SECRET}-entry"])),
        '{"format_version": "1.2", "variables": {"p": {"value": "' + SECRET + '-x"}}, ]',
        b'{"format_version": "1.2", "variables": {"p": "' + SECRET.encode() + b'\xff"}}',
    ],
)
def test_no_value_is_printed_when_the_plan_is_invalid(check, raw):
    code, out, err = check(DATABASES, raw=raw)
    assert code == 2
    assert SECRET not in out + err


def test_an_unexpected_error_prints_no_message(check, monkeypatch):
    def broken(*_args):
        raise ValueError(f"{SECRET}-in-a-message")

    monkeypatch.setattr(cli, "evaluate", broken)
    code, out, err = check(DATABASES, resource("aws_db_instance.main", ["delete"]))
    assert code == 2
    assert "planguard: unexpected error; please report it with this:" in err
    assert err.endswith("ValueError\n")
    assert SECRET not in out + err


@pytest.fixture
def tools(tmp_path, monkeypatch):
    """Stand-in terraform and tofu programs in an absolute folder on PATH. Each one writes its
    arguments to <name>.args and prints <name>.json, or does what <name>.sh says."""
    folder = tmp_path / "bin"
    folder.mkdir()

    def install(name, script=None):
        program = folder / name
        program.write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > "{tmp_path}/{name}.args"\n'
            + (script or f'cat "{tmp_path}/{name}.json"\n')
        )
        program.chmod(0o755)
        (tmp_path / f"{name}.json").write_text(
            json.dumps(plan(resource(f"aws_db_instance.{name}", ["delete"])))
        )

    monkeypatch.setenv("PATH", f"{folder}{os.pathsep}/usr/bin{os.pathsep}/bin")
    return install


def test_a_saved_plan_is_read_with_show(check, tools, tmp_path):
    tools("terraform")
    code, out, err = check(DATABASES, args=["--plan=-plan.out"])
    assert code == 1, err
    assert "aws_db_instance.terraform" in out
    # A file name that starts with - reaches show as an absolute path, never as an option.
    assert (tmp_path / "terraform.args").read_text().splitlines() == [
        "show",
        "-json",
        str(tmp_path / "-plan.out"),
    ]


def test_tofu_is_used_when_terraform_is_missing_or_asked_for(check, tools, tmp_path):
    tools("tofu")
    for args, used in ([[], "tofu"], [["--tool", "tofu"], "tofu"], [[], "terraform"]):
        code, out, _ = check(DATABASES, args=["--plan", "plan.out", *args])
        assert code == 1
        assert f"aws_db_instance.{used}" in out
        tools("terraform")


def test_programs_in_relative_path_entries_are_never_run(check, tools, tmp_path, monkeypatch):
    tools("terraform")
    monkeypatch.setenv("PATH", f"bin{os.pathsep}.{os.pathsep}{os.pathsep}/nonexistent")
    code, _, err = check(DATABASES, args=["--plan", "plan.out"])
    assert code == 2
    assert "found no terraform or tofu in the absolute folders on PATH" in err
    assert not (tmp_path / "terraform.args").exists()


def test_a_failing_show_is_an_error(check, tools):
    tools(
        "terraform",
        "echo 'Error: Failed to read the given file as a state or plan file' >&2\nexit 1\n",
    )
    code, out, err = check(DATABASES, args=["--plan", "plan.out"])
    assert code == 2
    assert out == ""
    assert "terraform show -json plan.out failed with exit status 1" in err


def test_show_output_that_is_not_json_is_an_error(check, tools):
    tools("terraform", "echo 'not json'\n")
    code, _, err = check(DATABASES, args=["--plan", "plan.out"])
    assert code == 2
    assert "the output of show -json plan.out is not valid JSON" in err


def test_a_slow_show_is_stopped_with_everything_it_started(check, tools, tmp_path, monkeypatch):
    monkeypatch.setattr(cli, "TIMEOUT", 1)
    tools("terraform", f'sleep 60 &\necho $! > "{tmp_path}/child"\nwait\n')
    started = time.monotonic()
    code, _, err = check(DATABASES, args=["--plan", "plan.out"])
    assert code == 2
    assert "terraform show did not finish in 1 seconds" in err
    assert time.monotonic() - started < 30
    child = int((tmp_path / "child").read_text())
    for _ in range(50):  # until init has reaped it
        try:
            os.kill(child, 0)
        except ProcessLookupError:
            break
        time.sleep(0.1)
    else:
        pytest.fail("the program that show started is still running")


def test_github_mode_writes_outputs_summary_and_annotations(tmp_path, capsys, monkeypatch):
    for name in ("TF_WORKSPACE", "PLANGUARD_ALLOW"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    code, out, err = planguard(
        capsys, "check", "--github", "--config", FIXTURES / "planguard.toml", FIXTURES / "plan.json"
    )
    assert code == 1
    assert (tmp_path / "output").read_text() == "blocked=3\nallowed=1\n"
    summary = (tmp_path / "summary.md").read_text()
    assert summary.startswith("## planguard: 3 changes to protected resources blocked\n")
    assert (
        "| ` module.db.aws_db_instance.main ` | replace | ` engine ` cannot change in place "
        "| type ` aws_db_instance `: ` Customer data ` |" in summary
    )
    assert (
        '| ` aws_s3_bucket.site["docs.example.com"] ` | delete |' in summary.split("### Allowed")[1]
    )
    lines = out.splitlines()
    token = lines[0].removeprefix("::stop-commands::")
    assert lines[-1] == f"::{token}::"
    assert lines.index(f"::{token}::") > lines.index("Blocked:")
    assert err.splitlines() == [
        "::error title=planguard::module.db.aws_db_instance.main would be replaced; it is protected",
        "::error title=planguard::module.db.aws_db_instance.replica[0] would be replaced; it is protected",
        "::error title=planguard::aws_s3_bucket.audit would be deleted; it is protected",
    ]


def test_names_cannot_add_workflow_commands_or_markdown(check, tmp_path, monkeypatch):
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    entry = resource('aws_db_instance.x["\n::warning::a | b ` %0A\x1b[31m"]', ["delete"])
    code, out, err = check(DATABASES, entry, args=["--github"])
    assert code == 1
    lines = out.splitlines()
    assert lines[-1] == f"::{lines[0].removeprefix('::stop-commands::')}::"
    annotation = err.splitlines()
    assert len(annotation) == 1
    assert annotation[0].startswith("::error title=planguard::")
    assert "%250A" in annotation[0]  # the % of the key is escaped in the annotation
    assert "\x1b" not in out + err
    assert "\n::warning" not in out + err
    summary = (tmp_path / "summary.md").read_text()
    row = next(line for line in summary.splitlines() if line.startswith("| ``"))
    assert len(re.findall(r"(?<!\\)\|", row)) == 5  # four cells: the key's pipe is escaped


def test_text_output_escapes_control_characters(check):
    entry = resource('aws_db_instance.x["a\x1b[2Jb\tc"]', ["delete"])
    code, out, _ = check(DATABASES, entry)
    assert code == 1
    assert '  delete   aws_db_instance.x["a\\x1b[2Jb\\tc"]\n' in out


def test_json_output(check):
    entries = [
        resource(
            "aws_db_instance.main", ["delete", "create"], change={"replace_paths": [["engine"]]}
        ),
        resource("aws_s3_bucket.a", ["create"]),
        resource("aws_s3_bucket.b", ["update"]),
    ]
    code, out, _ = check(DATABASES, *entries, args=["--json", "--workspace", "prod"])
    assert code == 1
    report = json.loads(out)
    assert report == {
        "planguard": 1,
        "workspace": "prod",
        "changes": {"create": 1, "update": 1, "replace": 1},
        "modules": {"": {"create": 1, "update": 1, "replace": 1}},
        "protected": 1,
        "blocked": [
            {
                "address": "aws_db_instance.main",
                "previous_address": None,
                "deposed": None,
                "type": "aws_db_instance",
                "action": "replace",
                "actions": ["delete", "create"],
                "action_reason": None,
                "replace_attributes": ["engine"],
                "changed_arguments": [],
                "why": "engine cannot change in place",
                "rule": {"address": [], "type": ["aws_db_instance"], "arguments": [], "reason": ""},
                "allowed_by": None,
                "allow_reason": None,
            }
        ],
        "allowed": [],
        "warnings": [],
    }


def test_markdown_lists_at_most_100_rows_per_table(check):
    entries = [resource(f"aws_db_instance.db[{n}]", ["delete"]) for n in range(105)]
    code, out, err = check(DATABASES, *entries, args=["--markdown", "--github"])
    assert code == 1
    assert out.count("| delete |") == 100
    assert "And 5 more, listed in the log." in out
    assert err.count("::error title=planguard::") == 10  # as many as GitHub shows


def test_the_readme_example_is_what_planguard_prints(tmp_path, capsys, monkeypatch):
    readme = (Path(__file__).parent.parent / "README.md").read_text()
    example = re.search(
        r"```console\n\$ planguard check --plan plan.out\n(.*?)```", readme, re.DOTALL
    )
    assert example
    for name in ("plan.json", "planguard.toml", "planguard-allow.toml"):
        (tmp_path / name).write_bytes((FIXTURES / name).read_bytes())
    monkeypatch.chdir(tmp_path)
    for name in ("TF_WORKSPACE", "PLANGUARD_ALLOW"):
        monkeypatch.delenv(name, raising=False)
    code, out, _ = planguard(capsys, "check", "plan.json")
    assert code == 1
    assert out == example[1]


@pytest.mark.parametrize(
    "args", [[], ["plan.json", "--plan", "plan.out"]], ids=["no plan", "two plans"]
)
def test_the_plan_is_given_once(capsys, args):
    code, _, err = planguard(capsys, "check", *args)
    assert code == 2
    assert "give the plan as JSON or with --plan, not both" in err


def test_version(capsys):
    code, out, _ = planguard(capsys, "--version")
    assert code == 0
    assert out.strip() == version("isumitjha-planguard")


def in_module(module, address, actions, **fields):
    return resource(f"{module}.{address}", actions, module_address=module, **fields)


def test_changes_are_counted_by_module(check):
    entries = [
        resource("aws_s3_bucket.a", ["create"]),
        resource("aws_s3_bucket.b", ["delete"]),
        in_module('module.app["prod"]', "aws_ecs_service.api", ["update"]),
        in_module('module.app["prod"]', "aws_ecs_service.worker", ["delete", "create"]),
        in_module('module.app["x\ny"]', "aws_ecs_service.api", ["update"]),
        in_module("module.db", "aws_db_instance.main", ["delete"]),
        in_module("module.idle", "aws_s3_bucket.c", ["no-op"]),
        in_module("module.data", "data.aws_iam_policy_document.d", ["read"], mode="data"),
    ]
    code, out, _ = check(DATABASES, *entries)
    assert code == 1
    assert out.split("By module:\n")[1].split("\n\n")[0] == (
        "  (root)              1 create, 1 delete\n"
        '  module.app["prod"]  1 update, 1 replace\n'
        '  module.app["x\\ny"]  1 update\n'
        "  module.db           1 delete"
    )
    code, out, _ = check(DATABASES, *entries, args=["--markdown"])
    assert out.split("### Changes by module\n\n")[1] == (
        "| Module | create | update | replace | delete |\n"
        "| --- | ---: | ---: | ---: | ---: |\n"
        "| (root) | 1 |  |  | 1 |\n"
        '| ` module.app["prod"] ` |  | 1 | 1 |  |\n'
        '| ` module.app["x\\ny"] ` |  | 1 |  |  |\n'
        "| ` module.db ` |  |  |  | 1 |\n"
    )
    code, out, _ = check(DATABASES, *entries, args=["--json"])
    assert json.loads(out)["modules"] == {
        "": {"create": 1, "delete": 1},
        'module.app["prod"]': {"update": 1, "replace": 1},
        'module.app["x\ny"]': {"update": 1},
        "module.db": {"delete": 1},
    }


def test_a_plan_that_changes_one_module_has_no_module_summary(check):
    entries = [
        in_module("module.db", "aws_db_instance.main", ["delete"]),
        resource("aws_s3_bucket.a", ["no-op"]),
    ]
    for args, absent in ([], "By module"), (["--markdown"], "### Changes by module"):
        code, out, _ = check(DATABASES, *entries, args=args)
        assert code == 1
        assert absent not in out
    _, out, _ = check(DATABASES, *entries, args=["--json"])
    assert json.loads(out)["modules"] == {"module.db": {"delete": 1}}


def test_markdown_lists_at_most_100_modules(check):
    entries = [in_module(f"module.m[{n}]", "aws_s3_bucket.b", ["create"]) for n in range(103)]
    code, out, _ = check(DATABASES, *entries, args=["--markdown"])
    assert code == 0
    table = out.split("### Changes by module\n\n")[1]
    assert table.count("| ` module.m[") == 100
    assert table.endswith("\nAnd 3 more, listed in the log.\n")
