"""Fail a Terraform or OpenTofu plan that deletes or replaces protected resources.

`planguard check` reads a plan in the JSON format of `terraform show -json` and `tofu show -json`,
and the rules in planguard.toml: which resources to protect, by address pattern or resource type,
in every workspace or only in some. It fails when the plan would delete or replace a protected
resource, unless that change is allowed for one run (PLANGUARD_ALLOW) or in a reviewed
planguard-allow.toml. A rule can also protect named arguments from changes in place. Of the plan
it uses only addresses, types, actions and the reasons given for them, and compares the values of
arguments without keeping them: values, which can hold secrets, are never printed.
"""

import argparse
import contextlib
import functools
import io
import json
import os
import re
import secrets
import signal
import stat
import subprocess
import sys
import tempfile
import tomllib
import traceback
from argparse import Namespace
from collections import Counter
from collections.abc import Callable, Generator, Iterable
from dataclasses import dataclass, field
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, TextIO

FORMAT = 1  # of the --json output
MAX_PLAN = 512 * 2**20  # bytes of plan JSON that are read
MAX_CONFIG = 2**20  # bytes of planguard.toml and planguard-allow.toml
MAX_NAME = 200  # characters of a name in the Markdown report
MAX_ROWS = 100  # per table in the Markdown report
MAX_ANNOTATIONS = 10  # GitHub shows no more error annotations per step
TIMEOUT = 300  # seconds that `terraform show` may take
ACTIONS = ("delete", "replace", "update")  # what a rule can forbid
ORDER = ("create", "update", "replace", "delete", "forget")  # of the counts in the report
KNOWN = ("no-op", "create", "read", "update", "delete", "forget")  # actions a plan can list
ALLOW_VARIABLE = "PLANGUARD_ALLOW"
ALLOW_FILE = "planguard-allow.toml"
# An instance key in a resource address: [0], or ["key"] quoted with backslash escapes. A key can
# hold dots, brackets, spaces and commas.
KEY = r'\[(?:[0-9]+|"(?:[^"\\]|\\.)*")\]'
# An address in PLANGUARD_ALLOW: anything but separators, quotes and brackets outside its keys.
ENTRY = rf'(?:[^\s,\["]|{KEY})+'
REASONS = {
    "replace_because_tainted": "it is tainted",
    "replace_because_cannot_update": "an argument changed that cannot change in place",
    "replace_by_request": "-replace asked for it",
    "replace_by_triggers": "replace_triggered_by asked for it",
    "delete_because_no_resource_config": "its resource block was removed, and prevent_destroy "
    "goes with it",
    "delete_because_no_module": "its module was removed, and prevent_destroy goes with it",
    "delete_because_wrong_repetition": "its index or key no longer fits count or for_each",
    "delete_because_count_index": "count no longer includes its index",
    "delete_because_each_key": "for_each no longer includes its key",
    "delete_because_no_move_target": "a moved block moves it to an address with no resource block",
}


class Failure(Exception):
    """Stops the command with exit status 2."""


def display(text: str) -> str:
    """`text` with control and other non-printable characters escaped, so a name cannot start a
    new line in the log or send escape sequences to the terminal."""
    return "".join(char if char.isprintable() else repr(char)[1:-1] for char in text)


def code(text: str) -> str:
    """`text` as a Markdown code span, also in a table cell: it cannot add HTML, links or table
    columns, and GitHub turns no @name or #number in it into a mention or an issue link."""
    text = display(text)
    if len(text) > MAX_NAME:
        text = text[:MAX_NAME] + "…"
    fence = "`" * (max(map(len, re.findall("`+", text)), default=0) + 1)
    return f"{fence} {text.replace('|', '\\|')} {fence}"  # even in code, "|" ends a table cell


def escape(text: str) -> str:
    """Escape the message of a GitHub workflow command."""
    return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")


@contextlib.contextmanager
def verbatim(github: bool, file: TextIO) -> Generator[None]:
    """In GitHub mode, stop the runner from reading lines printed in the block as workflow
    commands: `::cmd::` at the start of a line, or `##[cmd]` anywhere in it, could come from a
    resource address."""
    if not github:
        yield
        return
    token = secrets.token_hex(16)
    print(f"::stop-commands::{token}", file=file, flush=True)
    try:
        yield
    finally:
        print(f"::{token}::", file=file, flush=True)


def count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


@dataclass(frozen=True)
class Text:
    """A message with names in it: addresses, types and patterns. Each output format shows the
    names its own way, escaped in text and as code in Markdown."""

    template: str  # with a {} for each name; names never become part of it
    names: tuple[str, ...] = ()

    def render(self, name: Callable[[str], str]) -> str:
        return self.template.format(*map(name, self.names))


def join(texts: Iterable[Text], separator: str = "; ") -> Text:
    texts = [text for text in texts if text.template]
    return Text(separator.join(t.template for t in texts), tuple(n for t in texts for n in t.names))


def listing(names: tuple[str, ...], word: str = "or") -> str:
    return f" {word} ".join(["{}"] * len(names))


@functools.cache
def glob(pattern: str) -> re.Pattern[str]:
    """`pattern` as a regular expression in which `*` matches any characters, dots included, and
    everything else matches itself."""
    return re.compile(".*".join(map(re.escape, pattern.split("*"))), re.DOTALL)


@functools.cache
def address_glob(pattern: str) -> re.Pattern[str]:
    """Like glob(), and after a name that the pattern gives no instance key for, any key may
    follow or none: `aws_instance.web` matches `aws_instance.web[0]`, and `module.app.*` matches
    `module.app["prod"].aws_instance.web`. A module address matches everything in the module,
    nested modules included. All as -target would."""
    regex, parts = "", re.split(f"({KEY})", pattern)  # text, key, text, key, ..., text
    for number, part in enumerate(parts):
        if number % 2:
            regex += glob(part).pattern
            continue
        pieces = part.split(".")
        for index, piece in enumerate(pieces):
            regex += r"\." * (index > 0) + glob(piece).pattern
            if index < len(pieces) - 1 or number == len(parts) - 1:
                regex += f"(?:{KEY})?"
    names = re.sub(KEY, "", pattern).split(".")
    if len(names) % 2 == 0 and set(names[::2]) == {"module"}:
        regex += r"\..+"
    return re.compile(regex, re.DOTALL)


@dataclass(frozen=True)
class Rule:
    """A [[protect]] table: resources that match all of its patterns that are given."""

    addresses: tuple[str, ...]
    types: tuple[str, ...]
    actions: frozenset[str]
    reason: str
    arguments: tuple[str, ...] = ()  # top-level arguments that an update must not change

    def covers(self, address: str, kind: str) -> bool:
        return (
            not self.addresses or any(address_glob(p).fullmatch(address) for p in self.addresses)
        ) and (not self.types or any(glob(p).fullmatch(kind) for p in self.types))

    def forbids(self, change: "Change") -> bool:
        if change.action == "update":  # only rules that forbid updates have arguments
            return not set(self.arguments).isdisjoint(change.changed)
        return change.action in self.actions

    def label(self) -> Text:
        parts = [
            Text(f"{word} {listing(patterns)}", patterns)
            for word, patterns in (("address", self.addresses), ("type", self.types))
            if patterns
        ]
        rule = join(parts, " and ")
        return join([rule, Text("{}", (self.reason,))], ": ") if self.reason else rule


@dataclass(frozen=True)
class Allowance:
    """An exception for one exact address, from planguard-allow.toml or PLANGUARD_ALLOW."""

    address: str
    actions: frozenset[str]
    source: str
    reason: str = ""

    def label(self) -> Text:
        if self.reason:
            return Text("{}: {}", (self.source, self.reason))
        return Text("{}", (self.source,))


@dataclass(frozen=True)
class Change:
    """One entry of the plan's resource_changes: only what planguard reads of it."""

    address: str
    type: str
    managed: bool
    actions: tuple[str, ...]
    previous: str = ""  # the address before a moved block
    deposed: str = ""  # the key of a deposed object
    reason: str = ""  # action_reason
    attributes: tuple[str, ...] = ()  # top-level arguments that force a replacement
    changed: tuple[str, ...] = ()  # top-level arguments that an update changes
    arguments: frozenset[str] = frozenset()  # names of the top-level arguments in its values
    module: str = ""  # the module instance it is in; "" for the root module

    @property
    def action(self) -> str:
        """replace for delete and create in either order, and for a create that forgets the old
        object instead of deleting it; else the plan's own action."""
        if "create" in self.actions and ("delete" in self.actions or "forget" in self.actions):
            return "replace"
        return "delete" if "delete" in self.actions else "+".join(self.actions)

    def why(self) -> Text:
        parts = []
        if self.deposed:
            parts.append(
                Text("deposed object {}, left by an unfinished replacement", (self.deposed,))
            )
        if self.previous:
            parts.append(Text("moved from {}", (self.previous,)))
        if self.attributes:
            template = f"{listing(self.attributes, 'and')} cannot change in place"
            parts.append(Text(template, self.attributes))
        elif self.reason in REASONS:
            parts.append(Text(REASONS[self.reason]))
        elif self.reason:  # one that this version does not know yet
            parts.append(Text("{}", (self.reason,)))
        return join(parts)


@dataclass
class Finding:
    change: Change
    rule: Rule
    allowance: Allowance | None = None

    def arguments(self) -> tuple[str, ...]:
        """The protected arguments that an update changes."""
        if self.change.action != "update":
            return ()
        return tuple(name for name in self.change.changed if name in self.rule.arguments)

    def why(self) -> Text:
        why, names = self.change.why(), self.arguments()
        if not names:
            return why
        verb = "changes" if len(names) == 1 else "change"
        return join([why, Text(f"{listing(names, 'and')} {verb}", names)])

    def detail(self) -> Text:
        if self.allowance:
            source = join([Text("allowed by "), self.allowance.label()], "")
        else:
            source = join([Text("protected by "), self.rule.label()], "")
        return join([self.why(), source])


@dataclass
class Result:
    workspace: str | None
    counts: Counter[str] = field(default_factory=Counter)
    protected: int = 0
    blocked: list[Finding] = field(default_factory=list)
    allowed: list[Finding] = field(default_factory=list)
    warnings: list[Text] = field(default_factory=list)
    modules: dict[str, Counter[str]] = field(default_factory=dict)  # counts by module


def read(path: Path, limit: int) -> bytes:
    """The bytes of the regular file at `path`, which must not be larger than `limit`."""
    # O_NONBLOCK: opening a FIFO must not wait for a writer; it is refused below anyway.
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError as exc:
        raise Failure(f"{path} cannot be read: {exc.strerror}") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise Failure(f"{path} is not a regular file")
        with os.fdopen(fd, "rb", closefd=False) as file:
            data = file.read(limit + 1)
    finally:
        os.close(fd)
    if len(data) > limit:
        raise Failure(f"{path} is larger than {limit // 2**20} MiB")
    return data


def load_toml(path: Path) -> dict[str, Any]:
    try:
        return tomllib.loads(read(path, MAX_CONFIG).decode("utf-8"))
    except UnicodeDecodeError:
        raise Failure(f"{path} is not UTF-8 text") from None
    except tomllib.TOMLDecodeError as exc:
        raise Failure(f"{path}: {exc}") from None


def unknown(table: dict[str, Any], keys: set[str], where: str) -> None:
    if extra := sorted(set(table) - keys):
        raise Failure(f"{where}: unknown key {extra[0]}; the keys are {', '.join(sorted(keys))}")


def tables(value: object, name: str, where: str) -> list[dict[str, Any]]:
    if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
        raise Failure(f"{where}: {name} must be written as [[{name}]] tables")
    return value


def strings(table: dict[str, Any], key: str, where: str) -> tuple[str, ...]:
    """The string or list of strings under `key`, or () if it is missing."""
    if key not in table:
        return ()
    value = table[key]
    values = [value] if isinstance(value, str) else value
    if not (isinstance(values, list) and values and all(isinstance(v, str) for v in values)):
        raise Failure(f"{where}: {key} must be a string or a list of strings")
    if bad := [v for v in values if not v or v != v.strip()]:
        raise Failure(f"{where}: {key} {bad[0]!r} is empty or has spaces around it")
    return tuple(values)


def actions(table: dict[str, Any], where: str, default: tuple[str, ...]) -> frozenset[str]:
    found = strings(table, "actions", where) or default
    if bad := sorted(set(found) - set(ACTIONS)):
        raise Failure(f"{where}: actions can be delete, replace and update, not {bad[0]}")
    return frozenset(found)


def rules(table: dict[str, Any], where: str) -> list[Rule]:
    found = []
    for number, entry in enumerate(tables(table.get("protect", []), "protect", where), 1):
        name = f"{where}, [[protect]] number {number}"
        unknown(entry, {"address", "type", "actions", "reason", "arguments"}, name)
        addresses, types = strings(entry, "address", name), strings(entry, "type", name)
        if not addresses and not types:
            raise Failure(f"{name}: needs an address, a type or both")
        if dotted := [t for t in types if "." in t]:
            raise Failure(
                f"{name}: type {dotted[0]} is an address; type takes resource types such as "
                "aws_s3_bucket, and address takes addresses"
            )
        for address in addresses:
            parts = re.sub(KEY, "", address).split(".")
            if "" in parts:
                raise Failure(f"{name}: address {address} has an empty part")
            if len(parts) == 1 and "*" not in address:
                raise Failure(
                    f"{name}: address {address} has no resource name; to protect every resource "
                    "of a type, use type"
                )
            rest = parts  # after the modules
            while len(rest) > 1 and rest[0] == "module":
                rest = rest[2:]
            if rest[:1] == ["data"]:
                raise Failure(
                    f"{name}: address {address} is a data source, which a plan never deletes"
                )
            if "*" not in address and len(rest) not in (0, 2):
                raise Failure(
                    f"{name}: address {address} is neither a resource address, such as "
                    "module.db.aws_db_instance.main, nor a module address, such as module.db"
                )
        reason = entry.get("reason", "")
        if not isinstance(reason, str):
            raise Failure(f"{name}: reason must be a string")
        arguments = strings(entry, "arguments", name)
        if dotted := [a for a in arguments if "." in a]:
            raise Failure(
                f"{name}: argument {dotted[0]} has a dot; arguments are top-level names such as "
                "engine_version"
            )
        forbidden = actions(entry, name, ACTIONS if arguments else ACTIONS[:2])
        if ("update" in forbidden) != bool(arguments):
            raise Failure(
                f"{name}: arguments and the action update go together: update forbids changing "
                "the arguments in place"
            )
        found.append(Rule(addresses, types, forbidden, reason, arguments))
    return found


def load_rules(path: Path, workspace: str | None) -> list[Rule]:
    """The rules in planguard.toml that apply in `workspace`."""
    config = load_toml(path)
    unknown(config, {"protect", "workspaces"}, str(path))
    sections = config.get("workspaces", {})
    if not isinstance(sections, dict) or not all(isinstance(s, dict) for s in sections.values()):
        raise Failure(f"{path}: workspaces must be written as [workspaces.NAME] tables")
    shared = rules(config, str(path))
    by_workspace = {}
    for name, section in sections.items():
        where = f"{path} [workspaces.{name}]"
        unknown(section, {"protect"}, where)
        by_workspace[name] = rules(section, where)
    if not shared and not any(by_workspace.values()):
        raise Failure(f"{path} protects nothing: it has no [[protect]] table")
    if not by_workspace:
        return shared
    if workspace is None:
        raise Failure(
            f"{path} has rules for some workspaces, so name the workspace with --workspace or "
            "TF_WORKSPACE"
        )
    matched = [name for name in by_workspace if glob(name).fullmatch(workspace)]
    if not matched:
        raise Failure(
            f"{path} has no [workspaces] section for the workspace {workspace}; add one, which "
            "may be empty if the rules outside [workspaces] are enough"
        )
    return shared + [rule for name in matched for rule in by_workspace[name]]


def exact(address: str, where: str) -> str:
    if "*" in re.sub(KEY, "", address):
        raise Failure(f"{where}: {address} is a pattern; exceptions name exact addresses")
    return address


def load_allowances(path: Path, workspace: str | None) -> list[Allowance]:
    """The exceptions in planguard-allow.toml that apply in `workspace`."""
    config = load_toml(path)
    unknown(config, {"allow"}, str(path))
    found = []
    for number, entry in enumerate(tables(config.get("allow", []), "allow", str(path)), 1):
        name = f"{path}, [[allow]] number {number}"
        unknown(entry, {"address", "actions", "reason", "workspace"}, name)
        addresses = [exact(address, name) for address in strings(entry, "address", name)]
        if not addresses:
            raise Failure(f"{name}: needs an address")
        reason = entry.get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise Failure(f"{name}: needs a reason, for the people who review it")
        scope = strings(entry, "workspace", name)
        if len(scope) > 1:
            raise Failure(f"{name}: workspace must be one string")
        if scope and (workspace is None or not glob(scope[0]).fullmatch(workspace)):
            continue
        allowed = actions(entry, name, ACTIONS)
        found += [Allowance(address, allowed, str(path), reason) for address in addresses]
    return found


def variable_allowances(text: str) -> list[Allowance]:
    """The exact addresses in PLANGUARD_ALLOW, separated by spaces, commas or lines."""
    if not re.fullmatch(rf"[\s,]*(?:{ENTRY}(?:[\s,]+{ENTRY})*)?[\s,]*", text):
        raise Failure(
            f"{ALLOW_VARIABLE} must list exact resource addresses, separated by spaces or commas"
        )
    return [
        Allowance(exact(address, ALLOW_VARIABLE), frozenset(ACTIONS), ALLOW_VARIABLE)
        for address in re.findall(ENTRY, text)
    ]


def absolute_path() -> list[str]:
    """The absolute folders on PATH: a relative entry, such as `.`, would run a program from the
    folder being checked."""
    return [entry for entry in os.environ.get("PATH", "").split(os.pathsep) if os.path.isabs(entry)]


def find(name: str) -> str | None:
    filename = name + (".exe" if os.name == "nt" else "")
    for folder in absolute_path():
        path = os.path.join(folder, filename)
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def show(plan: Path, tool: str | None, github: bool) -> bytes:
    """The plan file `plan` as JSON, from `terraform show -json` or `tofu show -json`."""
    names = (tool,) if tool else ("terraform", "tofu")
    found = next(((name, path) for name in names if (path := find(name))), None)
    if found is None:
        raise Failure(f"found no {' or '.join(names)} in the absolute folders on PATH")
    name, program = found
    # An absolute path, so a file name that starts with - is not read as an option.
    argv = [program, "show", "-json", os.path.abspath(plan)]
    env = os.environ | {"PATH": os.pathsep.join(absolute_path())}
    with tempfile.TemporaryFile() as out, verbatim(github, sys.stderr):
        try:
            process = subprocess.Popen(
                argv, stdin=subprocess.DEVNULL, stdout=out, env=env, start_new_session=True
            )
        except OSError as exc:
            raise Failure(f"could not run {program}: {exc.strerror or exc}") from exc
        try:
            status = process.wait(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            raise Failure(f"{name} show did not finish in {TIMEOUT} seconds") from None
        finally:
            # The whole process group, so no provider that it started keeps running.
            with contextlib.suppress(OSError):
                if hasattr(os, "killpg"):
                    os.killpg(process.pid, signal.SIGKILL)
                else:
                    process.kill()
            process.wait()
        if status:
            raise Failure(f"{name} show -json {plan} failed with exit status {status}")
        out.seek(0)
        return out.read(MAX_PLAN + 1)


def parse(data: bytes, source: str) -> object:
    if len(data) > MAX_PLAN:
        raise Failure(f"{source} is larger than {MAX_PLAN // 2**20} MiB")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise Failure(f"{source} is not UTF-8 text") from None
    try:
        return json.loads(text)
    except RecursionError:
        raise Failure(f"{source} is nested too deeply to be a plan") from None
    except json.JSONDecodeError as exc:
        hint = ""
        if text.startswith("[command]"):
            hint = (
                "; it starts with a line from the setup-terraform wrapper, which "
                "terraform_wrapper: false turns off"
            )
        raise Failure(
            f"{source} is not valid JSON (line {exc.lineno}, column {exc.colno}){hint}"
        ) from None


def unknown_until_apply(value: object) -> bool:
    """Whether an after_unknown value marks anything as known only after apply."""
    stack = [value]
    while stack:
        item = stack.pop()
        if item is True:
            return True
        if isinstance(item, dict):
            stack += item.values()
        elif isinstance(item, list):
            stack += item
    return False


def changed(change: dict[str, Any], where: str) -> tuple[str, ...]:
    """The top-level arguments whose value an update changes or leaves unknown until apply. Only
    their names are kept."""
    before, after, unknown = (change.get(key) for key in ("before", "after", "after_unknown"))
    before = before if isinstance(before, dict) else {}
    after = after if isinstance(after, dict) else {}
    unknown = unknown if isinstance(unknown, dict) else {}
    try:
        names = {
            name for name in before.keys() | after.keys() if before.get(name) != after.get(name)
        }
    except RecursionError:
        raise Failure(f"{where} is nested too deeply") from None
    names |= {name for name, value in unknown.items() if unknown_until_apply(value)}
    return tuple(sorted(names))


def optional(entry: dict[str, Any], key: str, where: str) -> str:
    value = entry.get(key) or ""
    if not isinstance(value, str):
        raise Failure(f"{where}: {key} is not a string")
    return value


def changes(plan: object, source: str) -> list[Change]:
    """The resource changes in a plan. Attribute values are never used: an error names the entry
    and the field, never what is in it."""
    if not isinstance(plan, dict) or not {"planned_values", "resource_changes"} & plan.keys():
        raise Failure(
            f"{source} is not a plan: save one with `plan -out=FILE`, then give planguard the "
            "output of `show -json FILE`"
        )
    format_version = plan.get("format_version")
    if not isinstance(format_version, str) or format_version.split(".")[0] != "1":
        raise Failure(f"{source} has a plan format other than 1.x, which planguard cannot read")
    if plan.get("errored") is True:
        raise Failure(f"{source} is a plan that errored, so it may not list every change")
    entries = plan.get("resource_changes", [])
    if not isinstance(entries, list):
        raise Failure(f"{source}: resource_changes is not a list")
    found = []
    for number, entry in enumerate(entries):
        where = f"{source}: resource_changes[{number}]"
        if not isinstance(entry, dict):
            raise Failure(f"{where} is not an object")
        names = [entry.get(key) for key in ("address", "type", "mode")]
        if not all(isinstance(name, str) and name for name in names):
            raise Failure(f"{where} has no address, type or mode")
        change = entry.get("change")
        acts = change.get("actions") if isinstance(change, dict) else None
        if not (isinstance(acts, list) and acts and all(isinstance(a, str) for a in acts)):
            raise Failure(f"{where} has no list of actions")
        if not set(acts) <= set(KNOWN):  # a new action may destroy something; never guess
            raise Failure(
                f"{where} has an action other than {', '.join(KNOWN)}, which this version of "
                "planguard cannot judge"
            )
        paths = change.get("replace_paths") if isinstance(change, dict) else None
        # The first step of a path is always the name of an argument or block in the provider's
        # schema; later steps can be map keys from the configuration, so they are left out.
        attributes = [
            path[0]
            for path in (paths if isinstance(paths, list) else [])
            if isinstance(path, list) and path and isinstance(path[0], str)
        ]
        address, kind, mode = names
        found.append(
            Change(
                address=str(address),
                type=str(kind),
                managed=mode != "data",
                actions=tuple(acts),
                previous=optional(entry, "previous_address", where),
                deposed=optional(entry, "deposed", where),
                reason=optional(entry, "action_reason", where),
                module=optional(entry, "module_address", where),
                attributes=tuple(dict.fromkeys(attributes)),
                changed=changed(change, where) if acts == ["update"] else (),
                arguments=frozenset(
                    name
                    for key in ("before", "after", "after_unknown")
                    if isinstance(values := change.get(key), dict)
                    for name in values
                ),
            )
        )
    return found


def evaluate(
    plan: list[Change], rules: list[Rule], allowances: list[Allowance], workspace: str | None
) -> Result:
    result, used, protected, matched = Result(workspace), set(), set(), set()
    arguments: dict[Rule, set[str]] = {}  # the argument names of the resources each rule covers
    managed = [change for change in plan if change.managed]
    for change in managed:
        if change.action != "no-op":
            result.counts[change.action] += 1
            result.modules.setdefault(change.module, Counter())[change.action] += 1
        names = [change.address, change.previous] if change.previous else [change.address]
        covering = [rule for rule in rules if any(rule.covers(n, change.type) for n in names)]
        if covering:
            protected.add(change.address)
            matched.update(covering)
        for rule in covering:
            if rule.arguments:
                arguments.setdefault(rule, set()).update(change.arguments)
        # Protected only by the address before a moved block.
        if covering and not any(rule.covers(change.address, change.type) for rule in rules):
            result.warnings.append(
                Text(
                    "{} moved from {}, which is protected, to an address that no rule protects",
                    (change.address, change.previous),
                )
            )
        if change.action == "forget" and covering:
            result.warnings.append(
                Text(
                    "{} is protected and leaves the state without being deleted, so "
                    "planguard will no longer see what happens to it",
                    (change.address,),
                )
            )
        rule = next((rule for rule in covering if rule.forbids(change)), None)
        if rule is None:
            continue
        allowing = [
            a for a in allowances if a.address == change.address and change.action in a.actions
        ]
        used.update(allowing)
        if allowing:
            result.allowed.append(Finding(change, rule, allowing[0]))
        else:
            result.blocked.append(Finding(change, rule))
    result.protected = len(protected)
    for rule, names in arguments.items():
        # A misspelled name would protect nothing, so it is an error rather than a pass.
        if names and (missing := [name for name in rule.arguments if name not in names]):
            mistake = Text(
                " names the argument {}, which no resource it covers in this plan has; check "
                "the spelling",
                (missing[0],),
            )
            raise Failure(join([Text("the rule for "), rule.label(), mistake], "").render(str))
    for rule in rules:
        if managed and rule not in matched:
            label = join([Text("no resource in this plan matches the rule for "), rule.label()], "")
            result.warnings.append(join([label, Text("check its patterns")]))
    for allowance in allowances:
        if allowance not in used:
            result.warnings.append(
                Text(
                    "{} allows {}, but this plan makes no protected change to it that the "
                    "allowance covers",
                    (allowance.source, allowance.address),
                )
            )
    return result


def ordered(counts: Counter[str]) -> list[tuple[str, int]]:
    rank = {action: number for number, action in enumerate(ORDER)}
    return sorted(counts.items(), key=lambda item: (rank.get(item[0], len(ORDER)), item[0]))


def summary(counts: Counter[str]) -> str:
    return ", ".join(f"{n} {action}" for action, n in ordered(counts))


def modules(result: Result) -> list[tuple[str, Counter[str]]]:
    """The changes in each module, the root module first, when they are in more than one."""
    if len(result.modules) < 2:
        return []
    return sorted(result.modules.items())  # "" sorts first


def overview(result: Result, name: Callable[[str], str]) -> str:
    protected = count(result.protected, "protected resource")
    text = f"{summary(result.counts) or 'no resource changes'}; {protected} in the plan"
    if result.workspace is not None:
        text += f", workspace {name(result.workspace)}"
    return text


def verdict(result: Result) -> str:
    if result.blocked:
        return f"{count(len(result.blocked), 'change')} to protected resources blocked."
    allowed = f" ({len(result.allowed)} allowed)" if result.allowed else ""
    return f"No protected resource is deleted or replaced{allowed}."


def text_report(result: Result) -> str:
    lines = [f"planguard: {overview(result, display)}"]
    for title, findings in (("Blocked", result.blocked), ("Allowed", result.allowed)):
        if findings:
            lines.append(f"{title}:")
            for finding in findings:
                action, address = finding.change.action, finding.change.address
                lines.append(f"  {display(action):<7}  {display(address)}")
                lines.append(f"           {finding.detail().render(display)}")
    if result.warnings:
        lines.append("Warnings:")
        lines += [f"  {warning.render(display)}" for warning in result.warnings]
    if by_module := modules(result):
        names = [display(module) or "(root)" for module, _ in by_module]
        width = max(map(len, names))
        lines.append("By module:")
        lines += [
            f"  {n:<{width}}  {summary(c)}" for n, (_, c) in zip(names, by_module, strict=True)
        ]
    return "\n".join([*lines, "", verdict(result)]) + "\n"


def markdown_report(result: Result) -> str:
    title, summary = verdict(result).rstrip("."), overview(result, code)
    lines = [
        f"## planguard: {title[0].lower()}{title[1:]}",
        "",
        f"{summary[0].upper()}{summary[1:]}.",
    ]
    for heading, findings, column in (
        ("Blocked", result.blocked, "Protected by"),
        ("Allowed", result.allowed, "Allowed by"),
    ):
        if not findings:
            continue
        lines += ["", f"### {heading}", "", f"| Resource | Action | Why | {column} |"]
        lines.append("| --- | --- | --- | --- |")
        for finding in findings[:MAX_ROWS]:
            change = finding.change
            source = finding.allowance.label() if finding.allowance else finding.rule.label()
            why = finding.why().render(code)
            cells = [code(change.address), display(change.action), why, source.render(code)]
            lines.append(f"| {' | '.join(cells)} |")
        lines += more(len(findings))
    if result.warnings:
        lines += ["", "### Warnings", ""]
        lines += [f"- {warning.render(code)}" for warning in result.warnings[:MAX_ROWS]]
        lines += more(len(result.warnings))
    if by_module := modules(result):
        actions = [action for action, _ in ordered(result.counts)]
        lines += ["", "### Changes by module", "", f"| Module | {' | '.join(actions)} |"]
        lines.append(f"| --- |{' ---: |' * len(actions)}")
        for module, counts in by_module[:MAX_ROWS]:
            cells = [code(module) if module else "(root)"]
            cells += [str(counts[action]) if counts[action] else "" for action in actions]
            lines.append(f"| {' | '.join(cells)} |")
        lines += more(len(by_module))
    return "\n".join(lines) + "\n"


def more(number: int) -> list[str]:
    return ["", f"And {number - MAX_ROWS} more, listed in the log."] if number > MAX_ROWS else []


def json_report(result: Result) -> str:
    def finding(item: Finding) -> dict[str, object]:
        change = item.change
        return {
            "address": change.address,
            "previous_address": change.previous or None,
            "deposed": change.deposed or None,
            "type": change.type,
            "action": change.action,
            "actions": list(change.actions),
            "action_reason": change.reason or None,
            "replace_attributes": list(change.attributes),
            "changed_arguments": list(item.arguments()),
            "why": item.why().render(str),
            "rule": {
                "address": list(item.rule.addresses),
                "type": list(item.rule.types),
                "arguments": list(item.rule.arguments),
                "reason": item.rule.reason,
            },
            "allowed_by": item.allowance.source if item.allowance else None,
            "allow_reason": item.allowance.reason if item.allowance else None,
        }

    report = {
        "planguard": FORMAT,
        "workspace": result.workspace,
        "changes": dict(ordered(result.counts)),
        "modules": {
            module: dict(ordered(counts)) for module, counts in sorted(result.modules.items())
        },
        "protected": result.protected,
        "blocked": [finding(item) for item in result.blocked],
        "allowed": [finding(item) for item in result.allowed],
        "warnings": [warning.render(str) for warning in result.warnings],
    }
    return json.dumps(report, indent=1) + "\n"


def github_files(result: Result) -> None:
    """Write the step's outputs and job summary, and annotate the blocked changes."""
    if path := os.environ.get("GITHUB_OUTPUT"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(f"blocked={len(result.blocked)}\nallowed={len(result.allowed)}\n")
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(path, "a", encoding="utf-8") as file:
            file.write(markdown_report(result))
    for item in result.blocked[:MAX_ANNOTATIONS]:
        action = {"replace": "replaced", "update": "changed in place"}.get(
            item.change.action, "deleted"
        )
        message = f"{display(item.change.address)} would be {action}; it is protected"
        print(f"::error title=planguard::{escape(message)}", file=sys.stderr, flush=True)


def check(args: Namespace) -> int:
    workspace = args.workspace or None
    rules = load_rules(args.config, workspace)
    allow_file = args.allow_file or args.config.parent / ALLOW_FILE
    allowances = []
    if args.allow_file or os.path.lexists(allow_file):
        allowances += load_allowances(allow_file, workspace)
    allowances += variable_allowances(os.environ.get(ALLOW_VARIABLE, ""))
    if args.plan:
        source = f"the output of show -json {args.plan}"
        data = show(args.plan, args.tool, args.github)
    elif args.plan_json == "-":
        source = "standard input"
        data = sys.stdin.buffer.read(MAX_PLAN + 1)
    else:
        source = args.plan_json
        data = read(Path(args.plan_json), MAX_PLAN)
    result = evaluate(changes(parse(data, source), source), rules, allowances, workspace)
    report = {"json": json_report, "markdown": markdown_report}.get(args.format, text_report)
    with verbatim(args.github, sys.stdout):
        print(report(result), end="", flush=True)
    if args.github:
        github_files(result)
    return 1 if result.blocked else 0


def package_version() -> str:
    try:
        return version("isumitjha-planguard")
    except PackageNotFoundError:  # run straight from a checkout, as the action does
        return "unknown"


EXIT_STATUS = (
    "Exit status: 0 when the plan makes no change that planguard.toml protects against, or only "
    "allowed ones; 1 when it would; 2 on usage errors and on missing, unreadable or invalid plans "
    "and configuration."
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="planguard",
        description="Fail a Terraform or OpenTofu plan that deletes or replaces protected "
        "resources. Attribute values in the plan are never printed.",
        epilog=EXIT_STATUS,
    )
    parser.add_argument("--version", action="version", version=package_version())
    commands = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")
    checker = commands.add_parser(
        "check",
        help="check a plan against planguard.toml",
        description="Check a plan against the rules in planguard.toml, and fail when it would "
        "delete or replace a protected resource, or change one of its protected arguments, and "
        "no exception allows it.",
        epilog=f"{EXIT_STATUS} {ALLOW_VARIABLE}: exact resource addresses, separated by spaces "
        "or commas, whose protected changes this run may make.",
    )
    checker.add_argument(
        "plan_json",
        nargs="?",
        metavar="PLAN_JSON",
        help="the plan as JSON, from `terraform show -json FILE` or `tofu show -json FILE`; - "
        "reads it from standard input",
    )
    checker.add_argument(
        "--plan",
        type=Path,
        metavar="FILE",
        help="a plan file saved with `plan -out`, which planguard reads with `show -json` in the "
        "current folder",
    )
    checker.add_argument(
        "--tool",
        choices=("terraform", "tofu"),
        help="the program that reads --plan (default: terraform if it is on PATH, else tofu)",
    )
    checker.add_argument(
        "--config",
        type=Path,
        default=Path("planguard.toml"),
        metavar="FILE",
        help="the rules (default: planguard.toml)",
    )
    checker.add_argument(
        "--allow-file",
        type=Path,
        metavar="FILE",
        help=f"reviewed exceptions (default: {ALLOW_FILE} next to the rules, if it exists)",
    )
    checker.add_argument(
        "--workspace",
        default=os.environ.get("TF_WORKSPACE"),
        metavar="NAME",
        help="the workspace or environment whose [workspaces] rules apply (default: $TF_WORKSPACE)",
    )
    formats = checker.add_mutually_exclusive_group()
    formats.add_argument(
        "--json",
        dest="format",
        action="store_const",
        const="json",
        default="text",
        help="print JSON instead of text",
    )
    formats.add_argument(
        "--markdown",
        dest="format",
        action="store_const",
        const="markdown",
        help="print Markdown instead of text, for a pull request or job summary",
    )
    checker.add_argument(
        "--github",
        action="store_true",
        help="for GitHub Actions: print with workflow commands stopped, annotate blocked "
        "changes, and write the job summary and the outputs blocked and allowed",
    )
    args = parser.parse_args(argv)
    if (args.plan is None) == (args.plan_json is None):
        checker.error("give the plan as JSON or with --plan, not both")
    for stream in (sys.stdout, sys.stderr):
        if isinstance(stream, io.TextIOWrapper):  # a name the terminal cannot show is escaped
            stream.reconfigure(errors="backslashreplace")
    try:
        return check(args)
    except (Failure, OSError) as exc:
        message = str(exc) if isinstance(exc, Failure) else f"{exc.strerror or exc}"
        with verbatim(args.github, sys.stderr):
            print(f"planguard: {display(message)}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("planguard: interrupted", file=sys.stderr)
        return 130
    except Exception as exc:  # noqa: BLE001 - a bug must not exit with 1, which means "blocked"
        # The stack, but not the exception's message, which could quote the plan.
        with verbatim(args.github, sys.stderr):
            print("planguard: unexpected error; please report it with this:", file=sys.stderr)
            print("".join(traceback.format_tb(exc.__traceback__)), end="", file=sys.stderr)
            print(type(exc).__name__, file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
