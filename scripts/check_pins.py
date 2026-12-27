"""ansible-standards §2/§3/§13 pin check.
Fails (exit 1) unless:
- every requirements.yml collection comes from its GitHub repository (type:
    git), never from Ansible Galaxy;
- every one of them points at a release tag or a full commit SHA, never a
    branch or a range; with --resolve-git the ref is checked with `git ls-remote`;
- every galaxy.yml dependency has such an entry, and its tag lies inside the
    galaxy.yml bound (the collection's name is read from the repository's);
- meta/runtime.yml declares one requires_ansible floor, and every role's
    meta/main.yml min_ansible_version agrees with it;
- no role meta/main.yml dependency carries its own version literal.
Usage: scripts/check_pins.py [--resolve-git] [--root DIR]
Needs: pyyaml, packaging (pinned in .pre-commit-config.yaml).
"""
from __future__ import annotations
import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path
import yaml
from packaging.specifiers import InvalidSpecifier, SpecifierSet
from packaging.version import InvalidVersion, Version
TAG = re.compile(r"^v?\d+\.\d+\.\d+$")
SHA = re.compile(r"^([0-9a-f]{40}|[0-9a-f]{64})$")
GITHUB = re.compile(r"^(git\+)?https://github\.com/[\w.-]+/[\w.-]+\.git(#/[\w./-]*)?$")
# The collections whose repository has another name.
NAMED = {
    "ansible-onepasswordconnect-collection": "onepassword.connect",
    "community.library_inventory_filtering": "community.library_inventory_filtering_v1",
    "lxc": "get_sybers.lxc",
    "proxmaxxing": "get_sybers.cluster",
}
errors: list[str] = []


def err(msg: str) -> None:
    errors.append(msg)
    print(f"check_pins: {msg}", file=sys.stderr)


def load(path: Path) -> dict:
    if not path.is_file():
        err(f"{path}: missing")
        return {}
    with path.open(encoding="utf-8") as fh:
        data = yaml.safe_load(fh) or {}
    return data if isinstance(data, dict) else {}


def floor_of(spec: SpecifierSet) -> Version | None:
    floors = [Version(s.version) for s in spec if s.operator in (">=", "==", "~=")]
    return min(floors) if floors else None


def check_requirements(root: Path, resolve_git: bool) -> tuple[dict[str, str], set[str]]:
    """Return ({fqcn: exact_version}, {fqcn pinned by commit SHA}).

    A tag is the version that the galaxy.yml bound is held to. A commit SHA names
    none, so it only records that the collection is pinned.
    """
    req = load(root / "requirements.yml")
    pins: dict[str, str] = {}
    sha_pinned: set[str] = set()
    collections = req.get("collections") or []
    if not isinstance(collections, list):
        err("requirements.yml: 'collections' must be a list")
        return pins, sha_pinned
    for entry in collections:
        if isinstance(entry, str):
            err(f"requirements.yml: '{entry}' has no version pin (bare string entry)")
            continue
        name = str(entry.get("name", ""))
        version = entry.get("version")
        if entry.get("type") != "git" or not GITHUB.match(name):
            err(f"requirements.yml: {name} does not come from GitHub; name its repository "
                "(https://github.com/<owner>/<repository>.git) with type: git")
            continue
        if version is None:
            err(f"requirements.yml: {name} has no 'version' (standards §2: exact pins only)")
            continue
        version = str(version)
        fqcn = git_fqcn(name)
        if SHA.match(version):
            if resolve_git:
                check_git_sha(name, version)
            sha_pinned.add(fqcn)
        elif TAG.match(version):
            if resolve_git:
                check_git_tag(name, version)
            pins[fqcn] = version.lstrip("v")
        else:
            err(f"requirements.yml: {name} version '{version}' is a branch or range; pin a tag or commit SHA")
    return pins, sha_pinned


def git_url(name: str) -> str:
    url = name[4:] if name.startswith("git+") else name
    return url.split("#", 1)[0]


def git_fqcn(name: str) -> str:
    """The name of the collection a repository holds, read from the repository's own:
    .../ansible-collections/community.proxmox.git -> community.proxmox."""
    repository = git_url(name).rstrip("/").rsplit("/", 1)[-1].removesuffix(".git").lower()
    return NAMED.get(repository, repository)


def check_git_tag(name: str, tag: str) -> None:
    url = git_url(name)
    out = subprocess.run(
        ["git", "ls-remote", "--tags", "--refs", url, f"refs/tags/{tag}"],
        capture_output=True,
        text=True,
        check=False,
    )
    if out.returncode != 0 or not out.stdout.strip():
        err(f"requirements.yml: tag {tag} not found at {url} ({out.stderr.strip() or 'no such ref'})")


def check_git_sha(name: str, sha: str) -> None:
    url = git_url(name)
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["git", "init", "-q", tmp], check=True)
        out = subprocess.run(
            ["git", "-C", tmp, "fetch", "--quiet", "--depth", "1", url, sha],
            capture_output=True,
            text=True,
            check=False,
        )
    if out.returncode != 0:
        err(f"requirements.yml: commit {sha} not fetchable from {url} ({out.stderr.strip()})")


def check_galaxy(root: Path, pins: dict[str, str], sha_pinned: set[str]) -> None:
    galaxy = load(root / "galaxy.yml")
    deps = galaxy.get("dependencies") or {}
    if not isinstance(deps, dict):
        err("galaxy.yml: 'dependencies' must be a mapping")
        return
    for fqcn, spec_text in deps.items():
        spec_text = str(spec_text)
        if spec_text.strip() in ("*", ""):
            err(f"galaxy.yml: {fqcn} is unbounded ('*'); use >=x.y.z,<next-major (§2)")
            continue
        try:
            spec = SpecifierSet(spec_text)
        except InvalidSpecifier:
            err(f"galaxy.yml: {fqcn} spec '{spec_text}' is not a valid specifier")
            continue
        if not any(s.operator == "<" for s in spec):
            err(f"galaxy.yml: {fqcn} spec '{spec_text}' has no upper bound (<next-major)")
        pin = pins.get(fqcn)
        if pin is None:
            if fqcn in sha_pinned:
                print(f"check_pins: note: {fqcn} is git-pinned by commit SHA; galaxy.yml bound not numerically verified", file=sys.stderr)
            else:
                err(f"requirements.yml: no exact pin for galaxy.yml dependency {fqcn}")
            continue
        if not spec.contains(Version(pin), prereleases=False):
            err(f"requirements.yml: {fqcn} pin {pin} is outside the galaxy.yml bound '{spec_text}'")
    for fqcn in list(pins) + sorted(sha_pinned):
        if fqcn not in deps:
            print(f"check_pins: note: {fqcn} is pinned but not a galaxy.yml dependency (test-only?)", file=sys.stderr)


def check_runtime_and_roles(root: Path) -> None:
    runtime = load(root / "meta" / "runtime.yml")
    spec_text = str(runtime.get("requires_ansible", "")).strip()
    if not spec_text:
        err("meta/runtime.yml: requires_ansible is missing")
        return
    try:
        spec = SpecifierSet(spec_text)
    except InvalidSpecifier:
        err(f"meta/runtime.yml: requires_ansible '{spec_text}' is not a valid specifier")
        return
    floor = floor_of(spec)
    if floor is None:
        err(f"meta/runtime.yml: requires_ansible '{spec_text}' has no floor (>=x.y.z)")
        return
    for meta in sorted(root.glob("roles/*/meta/main.yml")):
        data = load(meta)
        info = data.get("galaxy_info") or {}
        mav = str(info.get("min_ansible_version", "")).strip()
        if not mav:
            err(f"{meta}: galaxy_info.min_ansible_version missing (§2/§3)")
        else:
            try:
                if Version(mav) != floor:
                    err(f"{meta}: min_ansible_version {mav} != requires_ansible floor {floor}")
            except InvalidVersion:
                err(f"{meta}: min_ansible_version '{mav}' is not a version")
        if "dependencies" not in data:
            err(f"{meta}: explicit 'dependencies:' list required, even if empty (§3)")
            continue
        for dep in data.get("dependencies") or []:
            if isinstance(dep, dict) and "version" in dep:
                err(f"{meta}: dependency {dep.get('role') or dep.get('name')} carries a version literal; pin in requirements.yml (§2)")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--resolve-git", action="store_true", help="verify git refs with git ls-remote / fetch")
    parser.add_argument("--root", default=".", help="collection root (default: .)")
    args = parser.parse_args()
    root = Path(args.root)
    pins, sha_pinned = check_requirements(root, args.resolve_git)
    check_galaxy(root, pins, sha_pinned)
    check_runtime_and_roles(root)
    if errors:
        print(f"check_pins: FAIL ({len(errors)} problem(s))", file=sys.stderr)
        return 1
    print("check_pins: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main())
