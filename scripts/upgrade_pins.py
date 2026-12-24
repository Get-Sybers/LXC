"""ansible-standards §13 `upgrade`: raise every requirements.yml pin to the
highest release its bound allows, editing the file in place and keeping its
comments.
- Galaxy collections: versions come from the Galaxy v3 API; the ceiling is
    the galaxy.yml bound for that dependency, or ">=current,<next-major" when
    galaxy.yml does not list it (test-only collections).
- git collections: the newest tag (same v-prefix style, same major).
Exit 0 whether or not anything changed; the caller diffs the file. Run
`scripts/check_pins.py` (or `make conform`) afterwards.
Usage: scripts/upgrade_pins.py [--root DIR] [--dry-run]
       scripts/upgrade_pins.py --self-test
Needs: pyyaml, packaging.
"""
from __future__ import annotations
import argparse
import json
import re
import subprocess
import sys
import tempfile
import urllib.request
from pathlib import Path
import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
GALAXY = "https://galaxy.ansible.com"
TAG = re.compile(r"^(v?)(\d+\.\d+\.\d+)$")


def load(path: Path) -> dict:
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def galaxy_versions(fqcn: str, server: str) -> list[Version]:
    ns, name = fqcn.split(".", 1)
    url = f"{server.rstrip('/')}/api/v3/plugin/ansible/content/published/collections/index/{ns}/{name}/versions/?limit=100"
    found: list[Version] = []
    while url:
        with urllib.request.urlopen(url, timeout=30) as resp:
            page = json.load(resp)
        for item in page.get("data", []):
            try:
                found.append(Version(item["version"]))
            except (InvalidVersion, KeyError):
                continue
        nxt = (page.get("links") or {}).get("next")
        url = f"{server.rstrip('/')}{nxt}" if nxt and nxt.startswith("/") else nxt
    return found


def git_tags(url: str) -> list[tuple[str, Version]]:
    out = subprocess.run(["git", "ls-remote", "--tags", "--refs", url], capture_output=True, text=True, check=True)
    tags: list[tuple[str, Version]] = []
    for line in out.stdout.splitlines():
        ref = line.split("\t", 1)[1].removeprefix("refs/tags/")
        m = TAG.match(ref)
        if m:
            tags.append((ref, Version(m.group(2))))
    return tags


def best(versions: list[Version], spec: SpecifierSet) -> Version | None:
    allowed = [v for v in versions if not v.is_prerelease and spec.contains(v)]
    return max(allowed) if allowed else None


def same_major(current: Version) -> SpecifierSet:
    return SpecifierSet(f">={current},<{current.major + 1}.0.0")


def rewrite(path: Path, updates: dict[str, str]) -> None:
    """Replace `version:` lines inside the entries named in updates, keeping comments and each pin's own quoting."""
    lines = path.read_text(encoding="utf-8").splitlines(keepends=True)
    current: str | None = None
    out: list[str] = []
    for line in lines:
        m = re.match(r"^\s*-\s+name:\s*(\S+)\s*$", line)
        if m:
            current = m.group(1).strip("'\"")
        v = re.match(r"^(\s*)version:\s*(['\"]?)\S+?\2\s*$", line)
        if v and current in updates:
            line = f"{v.group(1)}version: {v.group(2)}{updates[current]}{v.group(2)}\n"
        out.append(line)
    path.write_text("".join(out), encoding="utf-8")


def self_test() -> int:
    """The parts that need no network: which release is picked, and what a rewrite leaves alone."""
    before = ("---\n# a comment that stays\ncollections:\n  - name: a.one\n    version: \"1.2.0\"\n    source: https://galaxy.ansible.com\n"
              "  - name: a.two\n    version: '3.0.1'\n  - name: https://example.org/three.git\n    type: git\n    version: v0.1.0  \n"
              "  - name: a.four\n    version: \"9.9.9\"\n")
    after = (before.replace('"1.2.0"', '"1.4.2"').replace("'3.0.1'", "'3.2.0'").replace("version: v0.1.0  \n", "version: v0.3.0\n"))
    bad = 0
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "requirements.yml"
        path.write_text(before, encoding="utf-8")
        rewrite(path, {"a.one": "1.4.2", "a.two": "3.2.0", "https://example.org/three.git": "v0.3.0"})
        got = path.read_text(encoding="utf-8")
    if got != after:
        print(f"BAD rewrite:\n{got}")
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
    updates: dict[str, str] = {}
    for entry in req.get("collections") or []:
        if not isinstance(entry, dict) or "version" not in entry:
            continue
        name = str(entry["name"])
        current_text = str(entry["version"])
        kind = entry.get("type") or ("git" if name.endswith(".git") or "://" in name else "galaxy")
        if kind == "git":
            m = TAG.match(current_text)
            if not m:
                print(f"upgrade_pins: {name}: '{current_text}' is not a tag; left alone", file=sys.stderr)
                continue
            prefix, current = m.group(1), Version(m.group(2))
            versions = [v for ref, v in git_tags(name[4:] if name.startswith("git+") else name) if ref.startswith(prefix)]
            candidate = best(versions, same_major(current))
            if candidate and candidate > current:
                updates[name] = f"{prefix}{candidate}"
            continue
        try:
            current = Version(current_text)
        except InvalidVersion:
            print(f"upgrade_pins: {name}: '{current_text}' is not a version; left alone", file=sys.stderr)
            continue
        try:
            spec = SpecifierSet(bounds[name]) if name in bounds else same_major(current)
        except InvalidSpecifier:
            print(f"upgrade_pins: {name}: galaxy.yml bound '{bounds[name]}' invalid; left alone", file=sys.stderr)
            continue
        candidate = best(galaxy_versions(name, str(entry.get("source") or GALAXY)), spec)
        if candidate and candidate > current:
            updates[name] = str(candidate)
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
