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


def test_the_action_uses_no_other_action_and_a_token_only_to_comment():
    assert "uses:" not in ACTION
    lines = [line.strip() for line in ACTION.splitlines()]
    comment = lines.index("- id: comment")
    assert [n for n, line in enumerate(lines) if "github.token" in line] == [comment + 4]
    assert lines[comment + 4] == "GH_TOKEN: ${{ github.token }}"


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


VARIABLES = {"allow": "PLANGUARD_ALLOW", "comment": "PLANGUARD_COMMENT"}


def step(runner, tmp_path, environment=None, **inputs):
    """Run the action's check step with `inputs` (by input name) and the job's `environment`,
    from the work folder. The result's returncode is the action's: the step's own, or the
    status that it hands to the last step."""
    for name in ("output", "summary.md"):
        (tmp_path / name).unlink(missing_ok=True)
    values = {"config": "planguard.toml", "comment": "false"} | inputs
    env = runner | {"PLANGUARD_PYTHON": sys.executable} | (environment or {})
    env["PLANGUARD_COMMENT_FILE"] = str(tmp_path / "comment.md")
    for name, value in values.items():
        env[VARIABLES.get(name, "PLANGUARD_INPUT_" + name.upper().replace("-", "_"))] = value
    result = bash(scripts(ACTION)["check"], env, tmp_path / "work")
    found = outputs(tmp_path / "output")
    if result.returncode == 0:
        result.returncode = int(found.pop("status"))
    summary = tmp_path / "summary.md"
    return result, found, summary.read_text() if summary.exists() else ""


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


def test_the_last_step_exits_with_the_status():
    assert list(scripts(ACTION).values())[-1] == 'exit "$PLANGUARD_STATUS"\n'
    lines = ACTION.splitlines()
    assert lines[-3:-1] == [
        "      env:",
        "        PLANGUARD_STATUS: ${{ steps.check.outputs.status }}",
    ]


def test_the_report_for_a_comment_is_the_job_summary(runner, tmp_path, work):
    (tmp_path / "comment.md").write_text("a report from an earlier use of the action")
    result, found, summary = step(runner, tmp_path, **{"plan-json": "plan.json"})
    assert result.returncode == 1, result.stderr
    assert "comment" not in found
    assert not (tmp_path / "comment.md").exists()
    result, found, summary = step(runner, tmp_path, **{"plan-json": "plan.json", "comment": "true"})
    assert result.returncode == 1, result.stderr
    assert found["comment"] == "true"
    assert re.fullmatch(r"[0-9a-f]{16}", found["key"])
    assert (tmp_path / "comment.md").read_text() == summary
    assert summary.startswith("## planguard: 2 changes to protected resources blocked")


def test_no_comment_when_the_check_fails(runner, tmp_path, work):
    (tmp_path / "comment.md").write_text("a report from an earlier use of the action")
    (work / "plan.json").write_text("not json")
    result, found, _ = step(runner, tmp_path, **{"plan-json": "plan.json", "comment": "true"})
    assert result.returncode == 2
    assert found == {}
    assert not (tmp_path / "comment.md").exists()


def test_each_job_folder_workspace_and_plan_has_its_own_comment(runner, tmp_path, work):
    def key(environment=None, **inputs):
        inputs = {"plan-json": "plan.json", "comment": "true"} | inputs
        _, found, _ = step(runner, tmp_path, environment, **inputs)
        return found["key"]

    (work / "other.json").write_bytes((work / "plan.json").read_bytes())
    runner |= {"GITHUB_WORKFLOW": "Plan", "GITHUB_JOB": "plan"}
    keys = [
        key(),
        key({"GITHUB_JOB": "plan-eu"}),
        key({"TF_WORKSPACE": "prod"}),
        key(workspace="prod", config="planguard.toml"),
        key(**{"plan-json": "other.json"}),
    ]
    assert len(set(keys)) == 4  # the workspace from TF_WORKSPACE or the input is one workspace
    assert keys[2] == keys[3]
    assert key() == keys[0]


def test_the_comment_step_runs_only_after_a_report_was_written():
    lines = ACTION.splitlines()
    start = lines.index("    - id: comment")
    assert lines[start + 1] == (
        "      if: steps.check.outputs.comment == 'true' && github.event_name == 'pull_request'"
    )
    # Compared without case, as `if:` compares, so `True` is true for both.
    assert "        PLANGUARD_COMMENT: ${{ inputs.comment == 'true' }}" in lines


GH = """#!{python}
import json, os, subprocess, sys
args = sys.argv[1:]
entry = {{"args": args, "marker": os.environ.get("PLANGUARD_MARKER")}}
for arg in args:
    if arg.startswith("body=@"):
        entry["body"] = open(arg[6:]).read()
with open(os.environ["FAKE_GH_LOG"], "a") as log:
    log.write(json.dumps(entry) + "\\n")
listing = "--paginate" in args
if os.environ.get("FAKE_GH_FAIL") == ("list" if listing else "write"):
    sys.exit(1)
if listing:  # gh applies --jq to the response; this runs the same filter with jq
    jq = args[args.index("--jq") + 1]
    comments = os.environ["FAKE_GH_COMMENTS"]
    sys.exit(subprocess.run([os.environ["FAKE_GH_JQ"], jq, comments]).returncode)
"""


def comment(runner, tmp_path, blocked="1", allowed="0", comments=(), fail=""):
    """Run the action's comment step with a stand-in for gh that lists `comments`, and return
    its result and calls."""
    jq = shutil.which("jq")
    assert jq, "these tests run the comment filter with jq, which GitHub-hosted runners have"
    (tmp_path / "comments.json").write_text(json.dumps(list(comments)))
    gh = Path(runner["PATH"].split(os.pathsep)[0]) / "gh"
    gh.write_text(GH.format(python=sys.executable))
    gh.chmod(0o755)
    log = tmp_path / "gh.jsonl"
    log.unlink(missing_ok=True)
    (tmp_path / "comment.md").write_text("## planguard\n")
    env = runner | {
        "GITHUB_REPOSITORY": "octo/repo",
        "RUNNER_TEMP": str(tmp_path),
        "GH_TOKEN": "token",
        "PLANGUARD_PR": "7",
        "PLANGUARD_KEY": "0123456789abcdef",
        "PLANGUARD_BLOCKED": blocked,
        "PLANGUARD_ALLOWED": allowed,
        "PLANGUARD_COMMENT_FILE": str(tmp_path / "comment.md"),
        "FAKE_GH_LOG": str(log),
        "FAKE_GH_COMMENTS": str(tmp_path / "comments.json"),
        "FAKE_GH_JQ": jq,
        "FAKE_GH_FAIL": fail,
    }
    result = bash(scripts(ACTION)["comment"], env, tmp_path)
    calls = [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []
    return result, calls


MARKER = "<!-- planguard 0123456789abcdef -->"
BOT = {"login": "github-actions[bot]"}
OTHERS = [
    {"id": 1, "user": {"login": "mallory"}, "body": f"{MARKER}\nwritten by someone else"},
    {"id": 2, "user": BOT, "body": "<!-- planguard ffffffffffffffff -->\nanother check"},
    {"id": 4, "user": BOT, "body": "a comment from another workflow"},
    {"id": 5, "user": BOT, "body": f"quoting {MARKER}"},
]
OURS = [{"id": 3, "user": BOT, "body": f"{MARKER}\nold"}, {"id": 6, "user": BOT, "body": MARKER}]


def test_comment_is_posted_when_changes_are_blocked_or_allowed(runner, tmp_path):
    for blocked, allowed in (("1", "0"), ("0", "2")):
        result, calls = comment(runner, tmp_path, blocked, allowed)
        assert result.returncode == 0, result.stderr
        listing, post = calls
        assert listing["args"][:3] == ["api", "--paginate", "repos/octo/repo/issues/7/comments"]
        assert "startswith(env.PLANGUARD_MARKER)" in listing["args"][-1]
        assert listing["marker"] == MARKER
        assert post["args"][:4] == ["api", "--method", "POST", "repos/octo/repo/issues/7/comments"]
        assert post["body"] == f"{MARKER}\n## planguard\n"


def test_comment_edits_only_this_checks_latest_comment(runner, tmp_path):
    comments = [OURS[0], *OTHERS[1:], OURS[1], OTHERS[0]]  # the last one is someone else's
    result, calls = comment(runner, tmp_path, "0", "0", comments=comments)
    assert result.returncode == 0, result.stderr
    assert calls[1]["args"][:4] == ["api", "--method", "PATCH", "repos/octo/repo/issues/comments/6"]


def test_other_comments_are_never_edited(runner, tmp_path):
    result, calls = comment(runner, tmp_path, comments=OTHERS)
    assert result.returncode == 0, result.stderr
    assert calls[1]["args"][:4] == ["api", "--method", "POST", "repos/octo/repo/issues/7/comments"]


def test_no_comment_without_protected_changes_or_an_earlier_comment(runner, tmp_path):
    result, calls = comment(runner, tmp_path, "0", "0", comments=OTHERS)
    assert result.returncode == 0, result.stderr
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("fail", "message"),
    [
        ("list", "could not read the pull request's comments"),
        ("write", "the job needs pull-requests: write, which runs from forks do not get"),
    ],
)
def test_a_comment_that_cannot_be_posted_is_a_warning(runner, tmp_path, fail, message):
    result, _ = comment(runner, tmp_path, fail=fail)
    assert result.returncode == 0
    assert "::warning title=planguard::" in result.stdout
    assert message in result.stdout
