"""The composite action's own scripts, run with bash as a GitHub runner would run them."""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).parent.parent
FIXTURES = ROOT / "tests" / "fixtures"
ACTION = (ROOT / "action.yml").read_text()
WORKFLOWS = {path.name: path.read_text() for path in (ROOT / ".github" / "workflows").glob("*.yml")}
FILES = {"action.yml": ACTION} | WORKFLOWS
BASH = shutil.which("bash") or "bash"


def scripts(text):
    """The `run:` scripts in a workflow or action file, by step id (or line number)."""
    found, lines, step = {}, text.splitlines(), ""
    for number, line in enumerate(lines):
        if re.match(r"\s*- ", line):
            step = str(number)
        if match := re.match(r"\s*-? ?id: (\S+)$", line):
            step = match[1]
        if match := re.match(r"(\s*)run: \|$", line):
            indent = len(match[1]) + 2
            body = []
            for next_line in lines[number + 1 :]:
                if next_line.strip() and not next_line.startswith(" " * indent):
                    break
                body.append(next_line[indent:])
            found[step] = "\n".join(body).strip() + "\n"
        elif match := re.match(r"\s*(?:- )?run: (.+)$", line):
            found[step] = match[1] + "\n"
    return found


@pytest.mark.parametrize("text", FILES.values(), ids=FILES.keys())
def test_scripts_never_contain_expressions(text):
    """Inputs and event data reach scripts as environment variables: an expression in a script
    would paste its value into the code, and a crafted value could run commands."""
    found = scripts(text)
    assert found
    assert [step for step, script in found.items() if "${{" in script] == []


@pytest.mark.parametrize("text", WORKFLOWS.values(), ids=WORKFLOWS.keys())
def test_actions_are_pinned_to_a_full_commit_with_its_version(text):
    uses = re.findall(r"uses: (\S+)(.*)", text)
    assert uses
    for action, comment in uses:
        if action.startswith("./"):
            continue
        assert re.fullmatch(r"[\w.-]+/[\w./-]+@[0-9a-f]{40}", action), action
        assert re.fullmatch(r" # v\d+\.\d+\.\d+", comment), action


def test_the_action_uses_no_other_action_and_no_token():
    assert "uses:" not in ACTION
    assert "token" not in ACTION.lower()


def test_every_workflow_reads_only_contents():
    for text in WORKFLOWS.values():
        assert re.search(r"^permissions:\n  contents: read\n\n", text, re.MULTILINE)


def bash(script, env, cwd):
    """Run `script` as the runner does (`bash --noprofile --norc -eo pipefail`)."""
    return subprocess.run(
        [BASH, "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        env=env,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )


def outputs(path):
    return (
        dict(line.split("=", 1) for line in path.read_text().splitlines()) if path.exists() else {}
    )


@pytest.fixture
def runner(tmp_path):
    """A GitHub runner's environment for the action's steps, without any real GitHub."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "python3").symlink_to(sys.executable)
    (tmp_path / "work").mkdir()
    return {
        "PATH": f"{bin_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
        "HOME": str(tmp_path),
        "GITHUB_EVENT_NAME": "pull_request",
        "GITHUB_ACTION_PATH": str(ROOT),
        "GITHUB_OUTPUT": str(tmp_path / "output"),
        "GITHUB_STEP_SUMMARY": str(tmp_path / "summary.md"),
        "RUNNER_TOOL_CACHE": str(tmp_path / "toolcache"),
    }


def test_setup_finds_python(runner, tmp_path):
    result = bash(scripts(ACTION)["python"], runner, tmp_path)
    assert result.returncode == 0, result.stderr
    assert os.path.samefile(outputs(tmp_path / "output")["path"], sys.executable)


def test_setup_fails_without_python(runner, tmp_path):
    result = bash(scripts(ACTION)["python"], runner | {"PATH": "/nonexistent"}, tmp_path)
    assert result.returncode == 2
    assert "found no Python 3.13 or later" in result.stdout


def step(runner, tmp_path, environment=None, **inputs):
    """Run the action's check step with `inputs` (by input name) and the job's `environment`,
    from the work folder."""
    for name in ("output", "summary.md"):
        (tmp_path / name).unlink(missing_ok=True)
    values = {"config": "planguard.toml"} | inputs
    env = runner | {"PLANGUARD_PYTHON": sys.executable} | (environment or {})
    for name, value in values.items():
        variable = "PLANGUARD_ALLOW" if name == "allow" else "PLANGUARD_INPUT_" + name.upper()
        env[variable.replace("-", "_")] = value
    result = bash(scripts(ACTION)["check"], env, tmp_path / "work")
    summary = tmp_path / "summary.md"
    return result, outputs(tmp_path / "output"), summary.read_text() if summary.exists() else ""


def test_the_fixture_plan_is_blocked_as_the_self_test_expects(runner, tmp_path):
    result, found, summary = step(
        runner,
        tmp_path,
        **{"plan-json": str(FIXTURES / "plan.json"), "config": str(FIXTURES / "planguard.toml")},
    )
    assert result.returncode == 1, result.stderr
    expected = re.search(
        r'test "\$BLOCKED" = (\d+) && test "\$ALLOWED" = (\d+)', WORKFLOWS["self-test.yml"]
    )
    assert expected
    assert found == {"blocked": expected[1], "allowed": expected[2]}
    assert summary.startswith(f"## planguard: {expected[1]} changes to protected resources blocked")
    assert result.stdout.startswith("::stop-commands::")


def write_plan(path, *addresses):
    entries = [
        {
            "address": address,
            "mode": "managed",
            "type": address.split(".")[-2],
            "name": address.split(".")[-1],
            "change": {"actions": ["delete"], "before": {"secret": "CANARY"}, "after": None},
        }
        for address in addresses
    ]
    path.write_text(
        json.dumps({"format_version": "1.2", "planned_values": {}, "resource_changes": entries})
    )


@pytest.fixture
def work(tmp_path):
    folder = tmp_path / "work"
    (folder / "planguard.toml").write_text('[[protect]]\ntype = "aws_db_instance"\n')
    write_plan(folder / "plan.json", "aws_db_instance.a", "aws_db_instance.b")
    return folder


def test_the_allow_input_allows_exact_addresses(runner, tmp_path, work):
    result, found, _ = step(
        runner,
        tmp_path,
        **{"plan-json": "plan.json", "allow": "aws_db_instance.a\naws_db_instance.b"},
    )
    assert result.returncode == 0, result.stderr
    assert found == {"blocked": "0", "allowed": "2"}
    assert "allowed by PLANGUARD_ALLOW" in result.stdout


def test_the_workspace_and_allow_file_inputs(runner, tmp_path, work):
    (work / "planguard.toml").write_text(
        '[workspaces.prod]\n[[workspaces.prod.protect]]\ntype = "aws_db_instance"\n'
    )
    (work / "reviewed.toml").write_text('[[allow]]\naddress = "aws_db_instance.a"\nreason = "r"\n')
    inputs = {"plan-json": "plan.json", "workspace": "prod", "allow-file": "reviewed.toml"}
    result, found, _ = step(runner, tmp_path, **inputs)
    assert result.returncode == 1, result.stderr
    assert found == {"blocked": "1", "allowed": "1"}
    assert "workspace prod" in result.stdout
    result, _, _ = step(runner, tmp_path, **inputs | {"workspace": ""})
    assert result.returncode == 2
    assert "name the workspace with --workspace or TF_WORKSPACE" in result.stderr
    result, found, _ = step(
        runner, tmp_path, {"TF_WORKSPACE": "prod"}, **inputs | {"workspace": ""}
    )
    assert result.returncode == 1, result.stderr
    assert found == {"blocked": "1", "allowed": "1"}


@pytest.mark.parametrize("inputs", [{}, {"plan": "plan.out", "plan-json": "plan.json"}])
def test_the_plan_is_given_in_exactly_one_input(runner, tmp_path, work, inputs):
    result, found, _ = step(runner, tmp_path, **inputs)
    assert result.returncode == 2
    assert "::error title=planguard::give the plan in one input: plan or plan-json" in result.stdout
    assert found == {}


def test_the_plan_input_runs_show_from_path(runner, tmp_path, work):
    fake = tmp_path / "bin" / "tofu"
    fake.write_text(f'#!/bin/sh\necho "Warning: reading $3" >&2\ncat "{work / "plan.json"}"\n')
    fake.chmod(0o755)
    result, found, _ = step(runner, tmp_path, plan="plan.out", tool="tofu")
    assert result.returncode == 1, result.stderr
    assert found == {"blocked": "2", "allowed": "0"}
    # What the program writes to stderr reaches the log, with workflow commands stopped.
    assert f"Warning: reading {work / 'plan.out'}" in result.stderr
    assert result.stderr.startswith("::stop-commands::")


def test_inputs_are_data_never_code(runner, tmp_path, work):
    payload = '$(touch pwned) `touch pwned` "; touch pwned; "'
    for name in ("plan-json", "config", "allow-file", "workspace", "tool", "allow"):
        result, _, _ = step(runner, tmp_path, **{"plan-json": "plan.json", name: payload})
        assert result.returncode == (1 if name == "workspace" else 2), name
        if name != "allow":  # whose error names no address
            assert payload in result.stdout + result.stderr, name
    assert not list(tmp_path.rglob("pwned"))


def test_a_plan_path_that_looks_like_an_option_is_a_path(runner, tmp_path, work):
    (work / "plan.json").rename(work / "--help")
    result, found, _ = step(runner, tmp_path, **{"plan-json": "--help"})
    assert result.returncode == 1, result.stderr
    assert found["blocked"] == "2"


def test_working_directory_is_where_the_step_runs():
    assert re.search(
        r"- id: check\n      shell: bash\n      working-directory: \$\{\{ inputs.working-directory \}\}\n",
        ACTION,
    )
