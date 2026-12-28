"""ansible-standards §13 `upgrade`: raise every requirements.yml pin to the
highest release its bound allows, editing the file in place and keeping its
comments.
Every collection comes from its GitHub repository, so its releases are the
repository's tags, and a pin is the commit of one, with the release as a comment.
The ceiling is the galaxy.yml bound for that dependency, or
">=current,<next-major" when galaxy.yml does not list it (test-only collections).
A pin without that comment is left alone.
Exit 0 whether or not anything changed; the caller diffs the file. Run
`scripts/check_pins.py` (or `make conform`) afterwards.
Usage: scripts/upgrade_pins.py [--root DIR] [--dry-run]
       scripts/upgrade_pins.py --self-test
Needs: pyyaml, packaging.
"""
from __future__ import annotations
import argparse
import re
import subprocess
import sys
import tempfile
from collections.abc import Iterable
from pathlib import Path
import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import Version

from check_pins import git_fqcn, git_url, releases_of
TAG = re.compile(r"^(v?)(\d+\.\d+\.\d+)$")


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def tagged(listing: str, prefix: str) -> dict[Version, str]:
    """The commit of each release in what `git ls-remote --tags` says. An annotated tag is listed twice, and its commit comes second."""
    found: dict[Version, str] = {}
    for line in listing.splitlines():
        commit, ref = line.split("\t", 1)
        m = TAG.match(ref.removeprefix("refs/tags/").removesuffix("^{}"))
        if m and m.group(1) == prefix:
            found[Version(m.group(2))] = commit
    return found


def releases(url: str, prefix: str) -> dict[Version, str]:
    """The versions that a repository has a tag for, written the way the present pin is, each with its commit."""
    out = subprocess.run(["git", "ls-remote", "--tags", url], capture_output=True, text=True, check=True)
    return tagged(out.stdout, prefix)


def best(versions: Iterable[Version], spec: SpecifierSet) -> Version | None:
    allowed = [v for v in versions if not v.is_prerelease and spec.contains(v)]
    return max(allowed) if allowed else None


def same_major(current: Version) -> SpecifierSet:
    return SpecifierSet(f">={current},<{current.major + 1}.0.0")


def rewrite(path: Path, updates: dict[str, str]) -> None:
    """Replace `version:` lines inside the entries named in updates, each by a commit and its release, keeping every other line."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    current: str | None = None
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*-\s+name:\s*(\S+)\s*$", line)
        if m:
            current = m.group(1).strip("'\"")
        v = re.match(r"^(\s*)version:\s*\S+.*$", line)
        if v and current in updates:
            line = f"{v.group(1)}version: {updates[current]}\n"
        out.append(line)
    path.write_text("".join(out), encoding="utf-8")


def self_test() -> int:
    """The parts that need no network: which release is picked, and what a rewrite leaves alone."""
    one, two, three = (f"https://github.com/a/{name}.git" for name in ("a.one", "two", "a.three"))
    old, new = "a" * 40, "b" * 40
    before = (f"---\n# a comment that stays\ncollections:\n  - name: {one}\n    type: git\n    version: {old} # 1.2.0\n"
              f"  - name: {two}\n    type: git\n    version: \"{old}\"  # v0.1.0\n  - name: {three}\n    type: git\n    version: {old}\n")
    after = (before.replace(f"{old} # 1.2.0", f"{new} # 1.4.2").replace(f'"{old}"  # v0.1.0', f"{new} # v0.3.0"))
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "requirements.yml"
        path.write_text(before, encoding="utf-8")
        rewrite(path, {one: f"{new} # 1.4.2", two: f"{new} # v0.3.0"})
        got = path.read_text(encoding="utf-8")
        noted = releases_of(Path(tmp))
    if got != after or noted != {new: "v0.3.0"}:
        print(f"BAD rewrite:\n{got}{noted}")
        bad = 1
    listing = f"{old}\trefs/tags/1.0.0\n{old}\trefs/tags/1.1.0\n{new}\trefs/tags/1.1.0^{{}}\n{old}\trefs/tags/v2.0.0\n{old}\trefs/tags/x/1.2.0\n"
    if tagged(listing, "") != {Version("1.0.0"): old, Version("1.1.0"): new} or tagged(listing, "v") != {Version("2.0.0"): old}:
        print(f"BAD tags: {tagged(listing, '')}")
        bad = 1
    versions = [Version(v) for v in ("1.2.0", "1.4.2", "1.5.0rc1", "2.0.0")]
    picks = [
        (best(versions, same_major(Version("1.2.0"))), Version("1.4.2")),    # the newest of the same major, no pre-release
        (best(versions, SpecifierSet(">=1.0.0,<1.3.0")), Version("1.2.0")),  # the bound decides
        (best(versions, SpecifierSet(">=3.0.0")), None),                     # nothing inside the bound
    ]
    for got_pick, want in picks:
        if got_pick != want:
            print(f"BAD pick: {got_pick}, expected {want}")
            bad = 1
    print("self-test " + ("FAILED" if bad else "passed"))
    return bad


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--root", default=".")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--self-test", action="store_true")
    args = parser.parse_args()
    if args.self_test:
        return self_test()
    root = Path(args.root)
    galaxy = load(root / "galaxy.yml")
    bounds = {k: str(v) for k, v in (galaxy.get("dependencies") or {}).items()}
    req_path = root / "requirements.yml"
    req = load(req_path)
    noted = releases_of(root)
    updates: dict[str, str] = {}
    for entry in req.get("collections") or []:
        if not isinstance(entry, dict) or "version" not in entry:
            continue
        name = str(entry["name"])
        m = TAG.match(noted.get(str(entry["version"]), ""))
        if not m:
            print(f"upgrade_pins: {name}: {entry['version']} names no release; left alone", file=sys.stderr)
            continue
        prefix, current, fqcn = m.group(1), Version(m.group(2)), git_fqcn(name)
        try:
            spec = SpecifierSet(bounds[fqcn]) if fqcn in bounds else same_major(current)
        except InvalidSpecifier:
            print(f"upgrade_pins: {name}: galaxy.yml bound '{bounds[fqcn]}' invalid; left alone", file=sys.stderr)
            continue
        there = releases(git_url(name), prefix)
        candidate = best(there, spec)
        if candidate and candidate > current:
            updates[name] = f"{there[candidate]} # {prefix}{candidate}"
    if not updates:
        print("upgrade_pins: everything is at the ceiling")
        return 0
    for name, version in updates.items():
        print(f"upgrade_pins: {name} -> {version}")
    if not args.dry_run:
        rewrite(req_path, updates)
    return 0


if __name__ == "__main__":
    sys.exit(main())
