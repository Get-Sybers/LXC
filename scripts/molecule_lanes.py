"""Decide what CI runs for a change, and name what it cannot run (docs/04 §1).

Prints GitHub Actions outputs, one ``key=value`` per line:

  heavy=true|false   run the collection gate (ansible-lint, pins, sanity, changelog, build)
  scenarios=<json>   the molecule scenarios the change can affect
  lanes=<json>       those scenarios split into balanced lanes, each lane one
                     string of scenario names separated by spaces ([] when none)
  bake=<json>        the templates the change can affect, each built without
                     being published ([] when none)

On a pull request the files changed between the base and head commits decide.
On every other event (push to main, the nightly schedule, workflow_dispatch)
everything runs. When the diff cannot be computed, everything runs: the only
safe failure mode is "too much".

Every changed file gets one answer, and "nothing runs" is never an answer
given by default:

  documentation   never needs the heavy gates
  tested          a molecule scenario or a template build runs for it
  gate            a gate job runs with it on the pull request (a lint or tool
                  configuration, a gate's own script): that job is its test
  nothing to run  takes effect in git or on GitHub, not in a job
  not run by CI   CI has no means to run it: a play that needs a Proxmox node
                  and that no scenario runs with stand-ins for one,
                  a workflow that starts on main or on a schedule. ``--report``
                  fails on these and names them, so a pull request never shows
                  them as tested
  no rule         the plan itself fails: a file this script cannot place is a
                  file somebody has to decide about, here

Scenario selection keeps no hand-written table. A scenario is affected when a
file under it changed, or when a role it drives changed — the roles are found
by scanning the scenario's playbooks for ``get_sybers.lxc.<role>`` references
and following the same references through those roles' task files (so a change
to ``lxc_guest`` selects every scenario that includes it). It is affected as
well when a play it imports whole changed, or a file of the configuration
template it loads: naming either in a message or a comment does not count. A
change to anything every scenario shares — the molecule base config and
Dockerfile, the collection metadata, the pins, this script, the workflow —
selects every scenario. A role that no scenario drives has no rule: it needs a
scenario first.

A template is built when a file that decides its image changed: the files the
Version Gate watches (scripts/check_template_pins.py), so the two never
disagree about what a template is made of. A change to the bake play, or to
anything every build shares, builds every template.

The collection is the repository root (no monorepo subdirectory), so every
path below is repository-relative with no prefix.

Usage: python3 scripts/molecule_lanes.py --event pull_request --base <sha> --head <sha> [--lanes 4]
       python3 scripts/molecule_lanes.py --event pull_request --base <sha> --head <sha> --report [--summary FILE]
       python3 scripts/molecule_lanes.py --event push
       python3 scripts/molecule_lanes.py --self-test
Needs: python3 and git only.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import NamedTuple

sys.path.insert(0, str(Path(__file__).resolve().parent))
from check_template_pins import touched, watched_paths  # noqa: E402  pylint: disable=wrong-import-position

COLLECTION = Path(__file__).resolve().parent.parent
REPO = COLLECTION
ROLE_REF = re.compile(r"get_sybers\.lxc\.([a-z][a-z0-9_]*)")
# A play a scenario runs, and a file of the configuration template it loads: the value of the key that does it, on its line.
PLAY_RUN = re.compile(r"^[ -]*(?:ansible\.builtin\.)?import_playbook:.*?\b(playbooks/[\w-]+\.yml)", re.M)
CONFIG_LOADED = re.compile(r"^[ -]*(?:file|(?:ansible\.builtin\.)?include_vars):.*?\b(inventory/example/[\w./-]+\.yml)", re.M)

# A change under any of these (repo-relative; a trailing slash means a tree)
# affects every scenario and every template build.
SHARED = (
    "plugins/",
    "meta/",
    "galaxy.yml",
    "requirements.yml",
    "ansible.cfg",
    "scripts/molecule_lanes.py",
    "scripts/check_template_pins.py",
    ".github/workflows/ci.yml",
)
# ... every scenario, and no template build.
EVERY_SCENARIO = (
    "extensions/molecule/config.yml",
    "extensions/molecule/Dockerfile",
    "test-requirements.txt",
)
# ... every template build, and no scenario.
EVERY_TEMPLATE = (
    "playbooks/bake-template.yml",
    "playbooks/group_vars/",
)
# A change that only touches these never needs the heavy gates.
LIGHT = re.compile(r"(\.md$|^doc/|^changelogs/fragments/|^(AUTHORS|MAINTAINERS)$)")

# The rest is said outright, first match first. A file that matches nothing
# below and that no scenario or template build covers has no rule.
#
# Run by a job on the pull request that changes them: a gate job, which runs
# on every pull request that is not documentation only, or a workflow that
# starts for the file's own path. The job named runs with the file as the pull
# request has it, and is its test.
GATE = (
    (".pre-commit-config.yaml", "lint"),
    (".yamllint", "lint"),
    (".editorconfig", "lint"),
    (".editorconfig-checker.json", "lint"),
    (".markdownlint-cli2.yaml", "docs"),
    ("lychee.toml", "docs"),
    (".lycheeignore", "docs"),
    (".sccignore", "lint"),
    (".gitleaks.toml", "lint"),
    (".gitleaksignore", "lint"),
    (".shellcheckrc", "lint"),
    (".pinact.yaml", "lint"),
    (".github/zizmor.yml", "lint"),
    (".github/dependabot.yml", "lint"),
    ("scripts/check_lxc_boundary.py", "boundary"),
    (".ansible-lint", "ansible"),
    ("Makefile", "ansible"),
    ("tox-ansible.ini", "ansible"),
    ("requirements.txt", "ansible"),
    ("test-requirements.in", "ansible"),
    ("scripts/requirements.in", "ansible"),
    ("changelogs/config.yaml", "ansible"),
    ("changelogs/changelog.yaml", "ansible"),
    ("scripts/check_pins.py", "ansible"),
    (".github/workflows/release.yml", "release"),
    (".github/workflows/version-gate.yml", "lxc-template-pin"),
    (".github/workflows/update.yml", "update"),
    (".github/workflows/links.yml", "links"),
    (".github/workflows/scorecard.yml", "scorecard"),
    ("scripts/upgrade_pins.py", "update"),
    ("scripts/requirements.txt", "update"),
)
# Nothing runs these: what they say takes effect in git, on GitHub or, for the
# last one, on bestpractices.dev.
NOTHING_TO_RUN = (
    "LICENSE",
    ".gitignore",
    ".gitattributes",
    "inventory/secrets/.gitignore",
    ".github/CODEOWNERS",
    ".bestpractices.json",
)
# CI has no means to run these, and why. A pull request that changes one is
# not tested in that part, and --report says so by failing.
NOT_RUN = (
    (".github/workflows/", "a workflow that does not run on a pull request"),
    (".github/rulesets/", "takes effect only once it is applied on GitHub, and nothing checks that it was"),
    ("playbooks/", "a play that runs against a Proxmox node: its proof is the run on a live node"),
    ("inventory/", "the site configuration template: only the plays read it, on a node"),
    ("scripts/base_template_checksum.py", "reads a Proxmox node's signed index, so it runs on a node only"),
    ("tox.ini", "a local shortcut to the lint hooks, which CI calls itself"),
)

DOCUMENTATION = "documentation"
TESTED = "tested"
BY_GATE = "gate"
NO_RUN = "nothing to run"
UNTESTED = "not run by CI"
NO_RULE = "no rule"
REMOVED = "removed"


class Placed(NamedTuple):
    """What CI does for one changed file."""

    kind: str
    scenarios: list[str]
    templates: list[str]
    note: str


class Repo:
    """What the checkout holds that decides coverage: scenarios, roles, manifests."""

    def __init__(self, scenario_roles_by_name: dict[str, set[str]], roles: set[str],
                 manifests: dict[str, str], gone: frozenset[str] | None = None, used: dict[str, set[str]] | None = None):
        self.driven = scenario_roles_by_name   # scenario -> the roles it drives, through role-to-role references
        self.scenarios = sorted(scenario_roles_by_name)
        self.roles = roles                     # every role directory
        self.manifests = manifests             # template name -> manifest text
        self.used = used or {}                 # scenario -> the plays it runs and the configuration it loads
        self.gone = gone                       # None: ask the working tree; a set: exactly these paths are absent

    @classmethod
    def read(cls) -> Repo:
        roles, graph = role_graph()
        return cls({s: scenario_roles(s, roles, graph) for s in scenarios()}, roles, manifests(),
                   used={s: scenario_files(s) for s in scenarios()})

    def exists(self, path: str) -> bool:
        if self.gone is not None:
            return path not in self.gone
        return (REPO / path).exists()

    def templates_of(self, path: str) -> list[str]:
        """The templates whose image the file decides, as the Version Gate reads it."""
        return sorted(name for name, text in self.manifests.items() if touched([path], watched_paths(name, text)))


def scenarios() -> list[str]:
    root = COLLECTION / "extensions" / "molecule"
    return sorted(p.parent.name for p in root.glob("*/molecule.yml"))


def manifests() -> dict[str, str]:
    root = COLLECTION / "templates"
    return {p.parent.name: p.read_text(encoding="utf-8") for p in sorted(root.glob("*/template.yml"))}


def refs_in(paths) -> set[str]:
    found: set[str] = set()
    for path in paths:
        try:
            found.update(ROLE_REF.findall(path.read_text(encoding="utf-8")))
        except (OSError, UnicodeDecodeError):
            continue
    return found


def role_graph() -> tuple[set[str], dict[str, set[str]]]:
    roles = {p.name for p in (COLLECTION / "roles").iterdir() if p.is_dir()}
    graph = {}
    for role in roles:
        graph[role] = {r for r in refs_in((COLLECTION / "roles" / role).rglob("*.yml")) if r in roles and r != role}
    return roles, graph


def closure(start: set[str], graph: dict[str, set[str]]) -> set[str]:
    seen: set[str] = set()
    stack = list(start)
    while stack:
        role = stack.pop()
        if role in seen:
            continue
        seen.add(role)
        stack.extend(graph.get(role, ()))
    return seen


def scenario_roles(name: str, roles: set[str], graph: dict[str, set[str]]) -> set[str]:
    direct = {r for r in refs_in((COLLECTION / "extensions" / "molecule" / name).rglob("*.yml")) if r in roles}
    return closure(direct, graph)


def files_used(text: str) -> set[str]:
    return set(PLAY_RUN.findall(text)) | set(CONFIG_LOADED.findall(text))


def scenario_files(name: str) -> set[str]:
    """The plays a scenario runs and the files of the configuration template it loads."""
    found: set[str] = set()
    for path in (COLLECTION / "extensions" / "molecule" / name).rglob("*.yml"):
        found |= files_used(path.read_text(encoding="utf-8"))
    return found


def changed_files(base: str, head: str) -> list[str] | None:
    # --no-renames: a moved file counts where it was and where it is now.
    try:
        out = subprocess.run(
            ["git", "diff", "--name-only", "--no-renames", f"{base}...{head}"],
            cwd=REPO, check=True, capture_output=True, text=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError) as exc:
        print(f"molecule_lanes: cannot diff {base}...{head} ({exc}); running everything", file=sys.stderr)
        return None
    return [line.strip() for line in out.splitlines() if line.strip()]


def under(path: str, prefix: str) -> bool:
    return path.startswith(prefix) if prefix.endswith("/") else path == prefix


def first(path: str, table) -> str | None:
    """The text beside the first entry of a (prefix, text) table the path is under."""
    return next((text for prefix, text in table if under(path, prefix)), None)


def tests_for(path: str, repo: Repo) -> tuple[list[str], list[str], str]:
    """(scenarios, templates, note): what runs because this path changed."""
    every = list(repo.scenarios)
    names = sorted(repo.manifests)
    parts = path.split("/")
    if any(under(path, p) for p in SHARED):
        return every, names, ""
    if any(under(path, p) for p in EVERY_TEMPLATE):
        return [], names, ""
    built = repo.templates_of(path)
    if any(under(path, p) for p in EVERY_SCENARIO):
        return every, built, ""
    if parts[0] == "roles" and len(parts) >= 3:
        if parts[1] not in repo.roles:
            return every, built, f"the role {parts[1]} is gone, so every scenario runs"
        return [s for s in every if parts[1] in repo.driven[s]], built, ""
    if path.startswith("extensions/molecule/"):
        if len(parts) >= 4 and parts[2] in repo.driven:
            return [parts[2]], built, ""
        return every, built, "under extensions/molecule and in no scenario, so every scenario runs"
    using = [s for s in every if path in repo.used.get(s, ())]
    return using, built, "with stand-ins for the node: a live node is still its proof" if using else ""


def place(path: str, repo: Repo) -> Placed:
    """What CI does for one changed path."""
    picked, built, note = tests_for(path, repo)
    if LIGHT.search(path):
        return Placed(DOCUMENTATION, picked, built, note)
    if picked or built:
        return Placed(TESTED, picked, built, note)
    parts = path.split("/")
    job = first(path, GATE)
    if parts[0] == "roles" and len(parts) >= 3:
        kind, note = NO_RULE, f"no molecule scenario drives the role {parts[1]}: add one under extensions/molecule/"
    elif job is not None:
        kind, note = BY_GATE, f"the {job} job runs with it"
    elif any(under(path, p) for p in NOTHING_TO_RUN):
        kind, note = NO_RUN, "takes effect in git or on GitHub, not in a job"
    else:
        why = first(path, NOT_RUN)
        kind, note = (UNTESTED, why) if why is not None else (
            NO_RULE, "scripts/molecule_lanes.py has no rule for this file: say there what runs for it")
    if kind in (UNTESTED, NO_RULE) and not repo.exists(path):
        return Placed(REMOVED, [], [], "this change removes it")
    return Placed(kind, [], [], note)


class Plan(NamedTuple):
    """What a change needs, and what of it nothing runs."""

    heavy: bool
    scenarios: list[str]
    bake: list[str]
    rows: list[tuple[str, Placed]]

    def of(self, kind: str) -> list[tuple[str, Placed]]:
        return [(path, placed) for path, placed in self.rows if placed.kind == kind]


def plan(changed: list[str] | None, repo: Repo) -> Plan:
    if changed is None:
        return Plan(True, list(repo.scenarios), sorted(repo.manifests), [])
    rows = [(path, place(path, repo)) for path in changed]
    picked = [s for s in repo.scenarios if any(s in placed.scenarios for _path, placed in rows)]
    built = sorted({name for _path, placed in rows for name in placed.templates})
    heavy = any(placed.kind != DOCUMENTATION for _path, placed in rows)
    return Plan(heavy or bool(picked), picked, built, rows)


def lanes_of(names: list[str], count: int) -> list[str]:
    count = max(1, min(count, len(names))) if names else 0
    return [" ".join(names[i::count]) for i in range(count)] if count else []


def annotation(path: str, title: str, message: str) -> str:
    """A GitHub Actions error annotation on a file; a path cannot break out of it."""
    def data(text: str) -> str:
        return text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    return f"::error file={data(path).replace(':', '%3A').replace(',', '%2C')},title={title}::{data(message)}"


def what_runs(placed: Placed, repo: Repo) -> str:
    parts = []
    if placed.scenarios:
        parts.append("molecule: " + ("every scenario" if len(placed.scenarios) == len(repo.scenarios) else ", ".join(placed.scenarios)))
    if placed.templates:
        parts.append("template build: " + ("every template" if len(placed.templates) == len(repo.manifests) else ", ".join(placed.templates)))
    if placed.note:
        parts.append(placed.note)
    return "; ".join(parts)


def report(decided: Plan, changed: list[str] | None, repo: Repo, summary: Path | None, pull_request: bool) -> int:
    """Say what runs for every changed file; 1 when a changed file is one no CI job runs."""
    if changed is None:
        # Without the list of changed files nothing can be said about them: on a pull request that is a failure.
        print("molecule_lanes: " + ("the changed files cannot be read, so what CI does not run among them is unknown"
                                    if pull_request else "not a pull request: every scenario and every template build runs"))
        return int(pull_request)
    runs = {path: what_runs(placed, repo) for path, placed in decided.rows}
    lines = [f"{placed.kind:<15} {path}" + (f"  ({runs[path]})" if runs[path] else "") for path, placed in decided.rows]
    print(f"molecule_lanes: {len(changed)} changed file(s)")
    print("\n".join("  " + line for line in lines))
    bad = decided.of(UNTESTED) + decided.of(NO_RULE)
    for path, placed in bad:
        print(annotation(path, "Not run by CI" if placed.kind == UNTESTED else "No rule", placed.note))
    if bad:
        print(f"molecule_lanes: {len(bad)} changed file(s) that no CI job runs. What the checks on this pull request "
              "prove does not include them: say in the pull request how they were proven.")
    else:
        print("molecule_lanes: a CI job runs for every changed file that can be run")
    if summary is not None:
        table = ["| | file | what runs for it |", "| --- | --- | --- |"]
        table += [f"| {placed.kind} | `{path}` | {runs[path]} |" for path, placed in decided.rows]
        head = (f"**{len(bad)} changed file(s) that no CI job runs.**" if bad else "A CI job runs for every changed file that can be run.")
        with summary.open("a", encoding="utf-8") as out:
            out.write(head + "\n\n" + "\n".join(table) + "\n")
    return int(bool(bad))


def self_test() -> int:
    manifest = ("lxc_template_bake:\n  - role: get_sybers.lxc.lxc_guest\n    tasks_from: baseline\n"
                "  - role: get_sybers.lxc.lxc_x\n    tasks_from: bake\n")
    repo = Repo(
        {"default": {"lxc_guest"}, "x_negative": {"lxc_x", "lxc_guest"}},
        {"lxc_guest", "lxc_x", "lxc_orphan"},
        {"x": manifest, "y": manifest.replace("lxc_x", "lxc_y")},
        gone=frozenset({"playbooks/deploy-old.yml", "roles/lxc_x/tasks/old.yml"}),
        used={"x_negative": {"playbooks/sync-x.yml", "inventory/example/group_vars/all/x.yml"}},
    )
    both, alone = ["default", "x_negative"], ["x_negative"]
    cases = [
        ("README.md", DOCUMENTATION, [], []),
        ("doc/howto/index.md", DOCUMENTATION, [], []),
        ("changelogs/fragments/a.yml", DOCUMENTATION, [], []),
        ("roles/lxc_x/README.md", DOCUMENTATION, alone, []),              # a role's page still runs the role's scenarios
        ("templates/x/README.md", DOCUMENTATION, [], []),                 # describes the image and is not in it
        ("roles/lxc_x/tasks/server.yml", TESTED, alone, []),
        ("roles/lxc_x/tasks/bake.yml", TESTED, alone, ["x"]),
        ("roles/lxc_x/tasks/old.yml", TESTED, alone, []),                 # removed from a role that stays
        ("roles/lxc_guest/tasks/baseline.yml", TESTED, both, ["x", "y"]),
        ("roles/lxc_guest/tasks/create.yml", TESTED, both, []),
        ("roles/lxc_gone/tasks/main.yml", TESTED, both, []),              # a role that is gone: everything
        ("roles/lxc_orphan/tasks/main.yml", NO_RULE, [], []),             # a role no scenario drives
        ("extensions/molecule/default/converge.yml", TESTED, ["default"], []),
        ("extensions/molecule/config.yml", TESTED, both, []),
        ("extensions/molecule/was_here/verify.yml", TESTED, both, []),    # a scenario that is gone: everything
        ("test-requirements.txt", TESTED, both, []),
        ("templates/x/template.yml", TESTED, [], ["x"]),
        ("playbooks/bake-template.yml", TESTED, [], ["x", "y"]),
        ("playbooks/group_vars/all/x.yml", TESTED, [], ["x", "y"]),       # variables every play loads, the bake too
        ("requirements.yml", TESTED, both, ["x", "y"]),
        (".github/workflows/ci.yml", TESTED, both, ["x", "y"]),
        ("scripts/molecule_lanes.py", TESTED, both, ["x", "y"]),
        (".yamllint", BY_GATE, [], []),
        (".github/workflows/release.yml", BY_GATE, [], []),
        (".github/workflows/version-gate.yml", BY_GATE, [], []),
        (".github/workflows/update.yml", BY_GATE, [], []),
        (".github/workflows/scorecard.yml", BY_GATE, [], []),
        ("scripts/upgrade_pins.py", BY_GATE, [], []),
        ("LICENSE", NO_RUN, [], []),
        ("inventory/secrets/.gitignore", NO_RUN, [], []),
        ("playbooks/deploy-x.yml", UNTESTED, [], []),
        ("playbooks/sync-x.yml", TESTED, alone, []),                      # a play a scenario runs
        ("inventory/example/group_vars/all/x.yml", TESTED, alone, []),    # configuration a scenario loads
        ("playbooks/deploy-old.yml", REMOVED, [], []),
        (".github/workflows/links.yml", BY_GATE, [], []),
        (".github/workflows/no-such-workflow.yml", UNTESTED, [], []),
        (".github/rulesets/main.json", UNTESTED, [], []),
        ("inventory/example/hosts.yml", UNTESTED, [], []),
        ("scripts/new_tool.py", NO_RULE, [], []),
        ("zz/unknown.cfg", NO_RULE, [], []),
    ]
    bad = 0
    for path, kind, picked, built in cases:
        got = place(path, repo)
        good = (got.kind, got.scenarios, got.templates) == (kind, picked, built)
        print(("ok  " if good else "BAD ") + f"{path}: {got.kind} {got.scenarios} {got.templates}")
        bad |= not good
    plans = [
        (["README.md"], (False, [], [], 0)),
        (["playbooks/bake-template.yml", "changelogs/fragments/a.yml"], (True, [], ["x", "y"], 0)),
        (["playbooks/deploy-x.yml", "roles/lxc_x/tasks/server.yml"], (True, alone, [], 1)),
        (["roles/lxc_x/README.md"], (True, alone, [], 0)),
        (["templates/x/template.yml", "roles/lxc_x/tasks/bake.yml"], (True, alone, ["x"], 0)),
        (["zz/unknown.cfg"], (True, [], [], 1)),
        (None, (True, both, ["x", "y"], 0)),
    ]
    for changed, expect in plans:
        got = plan(changed, repo)
        seen = (got.heavy, got.scenarios, got.bake, len(got.of(UNTESTED) + got.of(NO_RULE)))
        print(("ok  " if seen == expect else "BAD ") + f"{changed}: {seen}")
        bad |= seen != expect
    # Run or loaded counts; named in a message, a comment or another key does not.
    named = ("- name: Run the play\n  ansible.builtin.import_playbook: ../../../playbooks/a.yml\n"
             "        file: \"{{ playbook_dir }}/../../../inventory/example/group_vars/all/b.yml\"\n"
             "# import_playbook: playbooks/c.yml\n    fail_msg: Run playbooks/d.yml first\n    src: inventory/example/e.yml\n")
    if files_used(named) != {"playbooks/a.yml", "inventory/example/group_vars/all/b.yml"}:
        print(f"BAD files used: {sorted(files_used(named))}")
        bad = 1
    if lanes_of(["a", "b", "c", "d", "e"], 2) != ["a c e", "b d"] or lanes_of([], 4) != [] or lanes_of(["a"], 4) != ["a"]:
        print("BAD lanes")
        bad = 1
    if annotation("a,b:c\nd", "t", "50%\nmore") != "::error file=a%2Cb%3Ac%0Ad,title=t::50%25%0Amore":
        print("BAD annotation")
        bad = 1
    # This repository itself: every tracked file has a rule.
    here = Repo.read()
    tracked = subprocess.run(["git", "ls-files"], cwd=REPO, check=True, capture_output=True, text=True).stdout.splitlines()
    for path in tracked:
        got = place(path, here)
        if got.kind == NO_RULE:
            print(f"BAD {path}: {got.note}")
            bad = 1
    print(f"{len(tracked)} tracked files, {len(here.scenarios)} scenarios, {len(here.manifests)} templates")
    print("self-test " + ("FAILED" if bad else "passed"))
    return int(bad)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--event", help="the GitHub event name")
    parser.add_argument("--base", default="", help="base commit (pull_request only)")
    parser.add_argument("--head", default="", help="head commit (pull_request only)")
    parser.add_argument("--lanes", type=int, default=4, help="how many parallel molecule lanes at most")
    parser.add_argument("--report", action="store_true", help="say what runs for every changed file; fail when nothing does")
    parser.add_argument("--summary", type=Path, help="with --report: also append the table to this file as Markdown")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    if not args.event:
        parser.error("--event is required (or --self-test)")
    changed = changed_files(args.base, args.head) if args.event == "pull_request" and args.base and args.head else None
    repo = Repo.read()
    decided = plan(changed, repo)
    if args.report:
        return report(decided, changed, repo, args.summary, args.event == "pull_request")
    if changed is not None:
        print(f"molecule_lanes: {len(changed)} changed file(s); heavy={decided.heavy}; "
              f"scenarios={decided.scenarios or 'none'}; bake={decided.bake or 'none'}", file=sys.stderr)
    # The outputs go to stdout and nothing else does: the workflow appends stdout to $GITHUB_OUTPUT.
    for path, placed in decided.of(NO_RULE):
        print(annotation(path, "No rule", placed.note), file=sys.stderr)
    print(f"heavy={'true' if decided.heavy else 'false'}")
    print(f"scenarios={json.dumps(decided.scenarios)}")
    print(f"lanes={json.dumps(lanes_of(decided.scenarios, args.lanes))}")
    print(f"bake={json.dumps(decided.bake)}")
    return int(bool(decided.of(NO_RULE)))


if __name__ == "__main__":
    sys.exit(main())
