"""gitlab-mirror-sync: keep a GitLab CE copy of every repository a GitHub account depends on.

Baked into the gitlab-mirror template by get_sybers.lxc.lxc_gitlab_mirror (tasks/bake.yml) and run by
the gitlab-mirror-sync@.service units the role installs. Standard library only (Python 3.11+), plus the
`gh`, `git` and `git-lfs` commands the template carries.

The pool, rebuilt at the start of every run:

  seed        every repository the token's account owns (its own and those of the organisations it
              administers), every repository it has starred, and, for each account it follows, every
              public repository that account owns and every one it has starred. Discovery uses the
              gh CLI (`gh api`).
  references  every repository a pool repository names at its default branch: submodules, package
              manifests and lockfiles, source imports (Go, Python, JavaScript/TypeScript), and any
              repository URL or bare forge path (github.com/owner/name) in any text file. Package
              names are resolved to a source repository through deps.dev and Ansible Galaxy.
              Followed reference_depth levels from the seed (1: what the seed itself names; 0: to
              the end). GitHub Actions workflows are not read unless scan_workflows is set.

Each repository becomes a private GitLab project at mirror/<host>/<owner>/<name> with every branch,
every tag and the full history. Nothing is ever removed or pruned: an overwritten branch or tag tip is
kept as a tag under mirror-backup/<UTC time>/, and a repository that disappears upstream stays where
it is with its status recorded. GitHub identity (renames, redirects, privacy) and private fetches go
through gh (`gh api`, `gh auth git-credential`).

Commands (`gitlab-mirror-sync <command>`):

  run                 the weekly run: seed, update, discover, mirror new, report (takes the lock)
  dry-run             list what a run would mirror, per tier and depth, with sizes; clones nothing
  repo <id>           mirror and scan one repository now (host/owner/name), then follow what it names
  why <id>            why a repository is in the mirror (D7, upwards)
  dependents <id>     what names a repository (D7, downwards)
  status [<status>]   repositories by status
  gitconfig           the url.insteadOf lines that point a git client at the mirror
  unit <instance>     the systemd template unit's entry: run | dry-run | repo=<id>
  self-test           the offline unit tests of the parsing and path rules

Configuration: /etc/gitlab-mirror/config.json (written by the role's server entry point). The GitHub
and GitLab tokens are read from $CREDENTIALS_DIRECTORY (systemd LoadCredential=) or, for a run by
hand as root, from the files the configuration names. Tokens never appear in an argument list, a URL
or a log line: git receives them through GIT_CONFIG_* environment variables, gh through GH_TOKEN.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import fcntl
import fnmatch
import hashlib
import heapq
import http.client
import json
import os
import re
import shutil
import sqlite3
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tomllib
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("GITLAB_MIRROR_CONFIG", "/etc/gitlab-mirror/config.json"))
EX_TEMPFAIL = 75

# --- Tiers (ST3): the order a full budget drops repositories in, last first -----------------------
TIER_INCLUDE = 0      # the manual include list
TIER_OWNED = 0        # repositories the account owns
TIER_STARRED = 1      # starred by the account
TIER_OWNED_DEP = 2    # named directly by an owned repository
TIER_FOLLOWED = 3     # owned or starred by an account it follows
TIER_DEEP = 4         # every other reference
TIER_NAMES = {0: "owned", 1: "starred", 2: "dependencies of owned", 3: "owned or starred by followed", 4: "other dependencies"}

# The counters of a run's report, in its table's order (R3).
REPORT_COUNTS = ("added", "updated", "unchanged", "failed", "gone", "dead", "skipped", "renamed", "corrupt")

# Repository status (R2). A repository is never deleted; its status says what happened to it.
STATUSES = ("pending", "current", "failing", "upstream-gone", "access-lost", "renamed",
            "skipped-size", "skipped-budget", "excluded")

DEFAULTS = {
    "gitlab_url": "",
    "gitlab_ca_file": "",
    "group": "mirror",
    "reports_project": "reports",
    "state_dir": "/srv/gitlab-mirror/sync",
    "storage_path": "/srv/gitlab-mirror",
    "github_token_file": "/etc/gitlab-mirror/github-token",
    "gitlab_token_file": "/etc/gitlab-mirror/gitlab-token",
    "budget_gb": 0,
    "max_repo_gb": 0,
    "size_allow": [],
    "include": [],
    "exclude": [],
    "release_include": [],
    "reference_hosts": [],
    "reference_depth": 1,
    "scan_workflows": False,
    "concurrency": 2,
    "max_scan_file_kb": 1024,
    "max_manifest_kb": 16384,
    "fsck_period_weeks": 4,
    "free_reserve_percent": 15,
    "failing_after_runs": 2,
    "attempts": 3,
    "notify_failure_ratio": 0.05,
    "notify_webhook": "",
    "token_warn_days": 14,
    "keep_work_clones": False,
    "skip_recent_hours": 72,
    "deps_dev_url": "https://api.deps.dev/v3",
    "galaxy_url": "https://galaxy.ansible.com",
    "deps_cache_days": 30,
    "lfs": True,
}

# --- Repository identity and the GitLab path (D6, M2) ----------------------------------------------
# Forges whose URLs are owner/name: a bare https://<forge>/<owner>/<name> link names a repository.
# Any other host counts only in a git context (a submodule, a manifest's git URL) or with a .git
# suffix, so a documentation link to https://example.org/docs/intro is never taken for a repository.
FORGES = {"github.com", "gitlab.com", "bitbucket.org", "codeberg.org", "git.sr.ht", "gitea.com",
          "salsa.debian.org", "framagit.org", "gitee.com", "sourceforge.net"}
# Forges whose repositories may sit in nested groups (host/group/subgroup/name).
NESTED_FORGES = {"gitlab.com", "salsa.debian.org", "framagit.org"}
# The first path segment after a nested forge's repository path, when a link goes deeper than the repository.
FORGE_PAGES = {"-", "blob", "tree", "raw", "commit", "commits", "issues", "merge_requests", "wikis", "tags", "releases",
               "blame", "archive", "compare", "branches", "graphs", "network", "pipelines", "badges", "jobs", "uploads"}
HOST_ALIASES = {"www.github.com": "github.com", "raw.githubusercontent.com": "github.com",
                "raw.github.com": "github.com", "codeload.github.com": "github.com",
                "www.gitlab.com": "gitlab.com", "www.bitbucket.org": "bitbucket.org"}
# First path segments of github.com that are site pages, not accounts.
GITHUB_RESERVED = {
    "about", "account", "apps", "blog", "codespaces", "collections", "contact", "customer-stories", "enterprise",
    "events", "explore", "features", "issues", "join", "login", "logout", "marketplace", "new", "notifications",
    "orgs", "organizations", "pricing", "pulls", "readme", "search", "security", "settings", "site", "sponsors",
    "topics", "trending", "users", "watching", "stars", "dashboard", "team", "teams", "copilot", "solutions",
    "resources", "premium-support", "git-guides", "mobile", "signup", "sessions", "password_reset", "assets",
    "user-attachments", "advisories", "github-copilot", "edu", "nonprofit", "open-source", "partners", "newsroom",
}
GITHUB_OWNER = re.compile(r"^[a-z0-9][a-z0-9_-]{0,38}$")
# Names that are never a public git host: a repository's text must not be able to point the mirror at the LAN.
PRIVATE_TLDS = {"local", "localdomain", "localhost", "lan", "home", "internal", "intranet", "corp", "private", "arpa",
                "test", "example", "invalid"}
EXAMPLE_HOSTS = {"example.com", "example.org", "example.net"}
# Project paths GitLab refuses inside a group (its reserved routes).
GITLAB_RESERVED_PROJECT = {"badges", "blame", "blob", "builds", "commits", "create", "create_dir", "edit", "files",
                           "find_file", "new", "preview", "raw", "refs", "tree", "update", "wikis", "-"}
SEGMENT = re.compile(r"^[a-z0-9](?:[a-z0-9]|[._-](?=[a-z0-9]))*$")
URL_RE = re.compile(
    r"(?:(?:https?|git|ssh|git\+https|git\+ssh)://(?:[A-Za-z0-9_.%-]+@)?|git@)"
    r"(?P<host>[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+)(?::\d+)?[/:]"
    r"(?P<owner>~?[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+)(?P<rest>[^\s\"'`<>()\[\]{}|\\^]*)")
# A forge path written without a scheme, as a Go import or a sentence does: github.com/owner/name.
BARE_RE = re.compile(
    r"(?<![A-Za-z0-9_.@/%-])(?:www\.)?(?P<host>github\.com|gitlab\.com|bitbucket\.org|codeberg\.org)/"
    r"(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+)(?P<rest>[^\s\"'`<>()\[\]{}|\\^]*)")
SHORTHAND = re.compile(r"^(?:(?P<forge>github|gitlab|bitbucket):)?(?P<owner>[A-Za-z0-9_.-]+)/(?P<name>[A-Za-z0-9_.-]+?)(?:\.git)?(?:#.*)?$")


def public_host(host: str) -> bool:
    """A host name that can be a public git host: not an address, not a private or documentation name."""
    labels = host.split(".")
    if len(labels) < 2 or not re.search(r"[a-z]", labels[-1]) or labels[-1] in PRIVATE_TLDS:
        return False
    return ".".join(labels[-2:]) not in EXAMPLE_HOSTS


def canonical(host: str, owner: str, name: str) -> str | None:
    """host/owner/name lower-cased, or None when it cannot be a repository."""
    host = HOST_ALIASES.get(host.lower(), host.lower())
    owner = owner.lower()
    name = name.lower()
    if name.endswith(".git"):
        name = name[:-4]
    name = name.rstrip(".")
    if not owner or not name or owner in (".", "..") or name in (".", ".."):
        return None
    if not public_host(host):
        return None
    if host == "github.com" and (owner in GITHUB_RESERVED or not GITHUB_OWNER.match(owner)):
        return None
    return f"{host}/{owner}/{name}"


def parse_url(text: str, git_context: bool = False) -> str | None:
    """The repository a single URL names, or None."""
    m = URL_RE.search(text.strip())
    if not m:
        return None
    return _from_match(m, git_context)


def _from_match(m: re.Match, git_context: bool) -> str | None:
    host = HOST_ALIASES.get(m["host"].lower(), m["host"].lower())
    name, rest = m["name"], m["rest"] or ""
    if host == "api.github.com":
        # api.github.com/repos/<owner>/<name>
        seg = rest.lstrip("/").split("/", 1)[0].split("?", 1)[0]
        return canonical("github.com", name, seg) if m["owner"] == "repos" and seg else None
    if host not in FORGES and not git_context and not name.lower().endswith(".git"):
        return None
    if host in NESTED_FORGES and not name.lower().endswith(".git"):
        for seg in re.split(r"[?#]", rest, maxsplit=1)[0].strip("/").split("/"):
            seg = seg.rstrip(".,;:!*")
            if not seg or seg.lower() in FORGE_PAGES or not re.fullmatch(r"[A-Za-z0-9_.-]+", seg):
                break
            name = f"{name}/{seg}"
            if seg.lower().endswith(".git"):
                break
    if host == "sourceforge.net":
        # sourceforge.net/p/<project>/<repo> is the git layout; anything else is a page.
        if m["owner"] != "p":
            return None
        seg = rest.lstrip("/").split("/", 1)[0]
        if not seg:
            return None
        return canonical(host, name, seg)
    return canonical(host, m["owner"], name)


def find_urls(text: str) -> set[str]:
    """Every repository a text file names (D2: README links, doc pages, comments, anything)."""
    found = set()
    for rx in (URL_RE, BARE_RE):
        for m in rx.finditer(text):
            rid = _from_match(m, git_context=False)
            if rid:
                found.add(rid)
    return found


def parse_spec(spec: str) -> str | None:
    """A dependency value that names a repository directly: a git URL or a forge shorthand."""
    spec = spec.strip()
    if "://" in spec or spec.startswith("git@"):
        return parse_url(spec, git_context=True)
    m = SHORTHAND.match(spec)
    if m and (m["forge"] or "/" in spec) and not spec.startswith(("@", ".", "/", "~")):
        host = {"github": "github.com", "gitlab": "gitlab.com", "bitbucket": "bitbucket.org", None: "github.com"}[m["forge"]]
        return canonical(host, m["owner"], m["name"])
    return None


def escape_segment(seg: str) -> str:
    """The one escape rule (M2): a segment GitLab accepts as it is stays as it is; any other becomes its
    characters outside [a-z0-9] collapsed to '-', trimmed, plus '-' and the first 8 hex digits of the
    sha256 of the lower-cased original, so two different names can never meet."""
    seg = seg.lower()
    ok = SEGMENT.match(seg) and not seg.endswith((".git", ".atom")) and seg not in GITLAB_RESERVED_PROJECT
    if ok:
        return seg
    stem = re.sub(r"[^a-z0-9]+", "-", seg).strip("-") or "x"
    return f"{stem}-{hashlib.sha256(seg.encode()).hexdigest()[:8]}"


def gitlab_path(group: str, rid: str) -> str:
    return "/".join([group] + [escape_segment(s) for s in rid.split("/")])


def upstream_url(rid: str) -> str:
    host, owner, name = rid.split("/", 2)
    if host == "sourceforge.net":
        return f"https://git.code.sf.net/p/{owner}/{name}"
    return f"https://{host}/{owner}/{name}.git" if host != "git.sr.ht" else f"https://{host}/{owner}/{name}"


def glob_match(rid: str, patterns) -> bool:
    return any(fnmatch.fnmatchcase(rid, p.lower()) for p in patterns)


# --- Manifest parsers (D2, D3) -----------------------------------------------------------------------
# Each returns (repositories named directly, packages as (system, name) for deps.dev to resolve).
PEP508 = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")


def _pep508(req: str, repos: set, pkgs: set) -> None:
    req = req.split("#", 1)[0].strip() if not req.strip().startswith(("git+", "-e")) else req.strip()
    if not req or req.startswith(("-r", "-c", "--")):
        return
    if req.startswith("-e"):
        req = req[2:].strip()
    if "@" in req and "://" in req.split("@", 1)[1]:
        rid = parse_url(req.split("@", 1)[1].strip(), git_context=True)
        if rid:
            repos.add(rid)
        return
    if req.startswith(("git+", "http://", "https://")):
        rid = parse_url(req, git_context=True)
        if rid:
            repos.add(rid)
        return
    m = PEP508.match(req)
    if m:
        pkgs.add(("PYPI", re.sub(r"[-_.]+", "-", m[1]).lower()))


def _toml(text: str) -> dict:
    try:
        return tomllib.loads(text)
    except (tomllib.TOMLDecodeError, ValueError):
        return {}


def _json(text: str):
    try:
        return json.loads(text)
    except ValueError:
        return None


def parse_package_json(text: str, repos: set, pkgs: set) -> None:
    data = _json(text)
    if not isinstance(data, dict):
        return
    for section in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
        deps = data.get(section)
        if not isinstance(deps, dict):
            continue
        for name, spec in deps.items():
            spec = spec if isinstance(spec, str) else ""
            if spec.startswith(("file:", "link:", "workspace:", "portal:", "patch:")):
                continue
            if spec.startswith("npm:"):
                alias = spec[4:].rsplit("@", 1)[0] if spec[4:].count("@") > (1 if spec[4:].startswith("@") else 0) else spec[4:]
                pkgs.add(("NPM", alias))
                continue
            rid = parse_spec(spec) if spec else None
            if rid:
                repos.add(rid)
            else:
                pkgs.add(("NPM", name))


def parse_package_lock(text: str, repos: set, pkgs: set) -> None:
    data = _json(text)
    if not isinstance(data, dict):
        return
    for key, meta in (data.get("packages") or {}).items():
        if "node_modules/" in key:
            pkgs.add(("NPM", key.rsplit("node_modules/", 1)[1]))
        resolved = meta.get("resolved", "") if isinstance(meta, dict) else ""
        if resolved.startswith("git"):
            rid = parse_url(resolved, git_context=True)
            if rid:
                repos.add(rid)

    def walk(deps):
        for name, meta in (deps or {}).items():
            pkgs.add(("NPM", name))
            if isinstance(meta, dict):
                walk(meta.get("dependencies"))
    walk(data.get("dependencies") if data.get("lockfileVersion", 1) == 1 else None)


def parse_requirements(text: str, repos: set, pkgs: set) -> None:
    for line in text.splitlines():
        _pep508(line, repos, pkgs)


def parse_pyproject(text: str, repos: set, pkgs: set) -> None:
    data = _toml(text)
    project = data.get("project", {})
    reqs = list(project.get("dependencies", []))
    for group in (project.get("optional-dependencies") or {}).values():
        reqs += group
    for group in (data.get("dependency-groups") or {}).values():
        reqs += [r for r in group if isinstance(r, str)]
    for req in reqs:
        if isinstance(req, str):
            _pep508(req, repos, pkgs)
    poetry = data.get("tool", {}).get("poetry", {})
    tables = [poetry.get("dependencies", {}), poetry.get("dev-dependencies", {})]
    tables += [g.get("dependencies", {}) for g in (poetry.get("group") or {}).values()]
    for table in tables:
        for name, spec in table.items():
            if name.lower() == "python":
                continue
            if isinstance(spec, dict) and spec.get("git"):
                rid = parse_url(spec["git"], git_context=True)
                if rid:
                    repos.add(rid)
            elif not (isinstance(spec, dict) and spec.get("path")):
                pkgs.add(("PYPI", re.sub(r"[-_.]+", "-", name).lower()))


def parse_pipfile(text: str, repos: set, pkgs: set) -> None:
    data = _toml(text)
    for section in ("packages", "dev-packages"):
        for name, spec in (data.get(section) or {}).items():
            if isinstance(spec, dict) and spec.get("git"):
                rid = parse_url(spec["git"], git_context=True)
                if rid:
                    repos.add(rid)
            else:
                pkgs.add(("PYPI", re.sub(r"[-_.]+", "-", name).lower()))


def parse_toml_lock(system: str):
    def parse(text: str, repos: set, pkgs: set) -> None:
        for pkg in _toml(text).get("package", []):
            if not isinstance(pkg, dict) or not pkg.get("name"):
                continue
            source = pkg.get("source")
            src = source if isinstance(source, str) else (source or {}).get("url", "") if isinstance(source, dict) else ""
            if src.startswith("git+"):
                rid = parse_url(src, git_context=True)
                if rid:
                    repos.add(rid)
                continue
            name = pkg["name"]
            pkgs.add((system, re.sub(r"[-_.]+", "-", name).lower() if system == "PYPI" else name))
    return parse


def go_module(path: str, repos: set, pkgs: set) -> None:
    parts = path.strip().split("/")
    if len(parts) >= 3 and parts[0] in ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org"):
        rid = canonical(parts[0], parts[1], parts[2])
        if rid:
            repos.add(rid)
    elif "." in parts[0]:
        pkgs.add(("GO", path.strip()))


def parse_go_mod(text: str, repos: set, pkgs: set) -> None:
    block = None
    for raw in text.splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if line.endswith("(") and line.split()[0] in ("require", "replace"):
            block = line.split()[0]
            continue
        if line == ")":
            block = None
            continue
        words = line.split()
        if words[0] in ("require", "replace") and len(words) > 1:
            block_kind, words = words[0], words[1:]
        elif block:
            block_kind = block
        else:
            continue
        if block_kind == "require":
            go_module(words[0], repos, pkgs)
        elif "=>" in words:
            target = words[words.index("=>") + 1:]
            if target and not target[0].startswith((".", "/")):
                go_module(target[0], repos, pkgs)


def parse_cargo_toml(text: str, repos: set, pkgs: set) -> None:
    data = _toml(text)
    tables = [data.get(k, {}) for k in ("dependencies", "dev-dependencies", "build-dependencies")]
    tables.append(data.get("workspace", {}).get("dependencies", {}))
    for target in (data.get("target") or {}).values():
        tables += [target.get(k, {}) for k in ("dependencies", "dev-dependencies", "build-dependencies")]
    for table in tables:
        for name, spec in table.items():
            if isinstance(spec, dict):
                if spec.get("git"):
                    rid = parse_url(spec["git"], git_context=True)
                    if rid:
                        repos.add(rid)
                    continue
                if spec.get("path") or spec.get("workspace"):
                    continue
                name = spec.get("package", name)
            pkgs.add(("CARGO", name))


GEM_LINE = re.compile(r"""^\s*gem\s+['"]([^'"]+)['"](.*)$""")
GEMSPEC_DEP = re.compile(r"""add_(?:runtime_|development_)?dependency[\s(]+['"]([^'"]+)['"]""")


def parse_gemfile(text: str, repos: set, pkgs: set) -> None:
    for line in text.splitlines():
        m = GEM_LINE.match(line)
        if not m:
            continue
        opts = m[2]
        source = re.search(r"""(?:git|github)\s*(?::|=>)\s*['"]([^'"]+)['"]""", opts)
        if source:
            rid = parse_url(source[1], git_context=True) if "://" in source[1] or source[1].startswith("git@") else parse_spec(source[1])
            if rid:
                repos.add(rid)
        elif "path:" not in opts:
            pkgs.add(("RUBYGEMS", m[1]))


def parse_gemfile_lock(text: str, repos: set, pkgs: set) -> None:
    section = ""
    for line in text.splitlines():
        if line and not line.startswith(" "):
            section = line.strip()
            continue
        if section == "GIT" and line.strip().startswith("remote:"):
            rid = parse_url(line.split(":", 1)[1].strip(), git_context=True)
            if rid:
                repos.add(rid)
        m = re.match(r"^    ([A-Za-z0-9_.-]+) \(", line)
        if section == "GEM" and m:
            pkgs.add(("RUBYGEMS", m[1]))


def parse_gemspec(text: str, _repos: set, pkgs: set) -> None:
    for m in GEMSPEC_DEP.finditer(text):
        pkgs.add(("RUBYGEMS", m[1]))


NUGET_REF = re.compile(r"""<Package(?:Reference|Version)\b[^>]*?\b(?:Include|Update)\s*=\s*"([^"$]+)\"""", re.I)
NUGET_CONFIG = re.compile(r"""<package\b[^>]*?\bid\s*=\s*"([^"]+)\"""", re.I)


def parse_nuget(text: str, _repos: set, pkgs: set) -> None:
    for rx in (NUGET_REF, NUGET_CONFIG):
        for m in rx.finditer(text):
            pkgs.add(("NUGET", m[1].lower()))


MAVEN_DEP = re.compile(r"<(?:dependency|plugin)>(.*?)</(?:dependency|plugin)>", re.S)
GRADLE_DEP = re.compile(r"""['"]([A-Za-z0-9_.-]+):([A-Za-z0-9_.-]+):[^'"\s]+['"]""")


def parse_pom(text: str, _repos: set, pkgs: set) -> None:
    for block in MAVEN_DEP.findall(text):
        group = re.search(r"<groupId>\s*([^<$]+?)\s*</groupId>", block)
        artifact = re.search(r"<artifactId>\s*([^<$]+?)\s*</artifactId>", block)
        if group and artifact:
            pkgs.add(("MAVEN", f"{group[1]}:{artifact[1]}"))


def parse_gradle(text: str, _repos: set, pkgs: set) -> None:
    for m in GRADLE_DEP.finditer(text):
        pkgs.add(("MAVEN", f"{m[1]}:{m[2]}"))


def parse_swift_resolved(text: str, repos: set, _pkgs: set) -> None:
    data = _json(text) or {}
    pins = data.get("pins") or (data.get("object") or {}).get("pins") or []
    for pin in pins:
        url = pin.get("location") or pin.get("repositoryURL") or ""
        rid = parse_url(url, git_context=True)
        if rid:
            repos.add(rid)


def parse_swift_package(text: str, repos: set, _pkgs: set) -> None:
    for m in re.finditer(r"""\.package\s*\([^)]*?url\s*:\s*"([^"]+)\"""", text):
        rid = parse_url(m[1], git_context=True)
        if rid:
            repos.add(rid)


USES = re.compile(r"""^\s*-?\s*uses\s*:\s*['"]?([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+)(?:/[^@\s'"]*)?@""", re.M)


def parse_actions(text: str, repos: set, _pkgs: set) -> None:
    for m in USES.finditer(text):
        rid = canonical("github.com", m[1], m[2])
        if rid:
            repos.add(rid)


def parse_gitmodules(text: str, repos: set, _pkgs: set, base: str = "") -> None:
    for m in re.finditer(r"^\s*url\s*=\s*(\S+)", text, re.M):
        url = m[1]
        if url.startswith(("../", "./")) and base:
            url = urllib.parse.urljoin(base.rstrip("/") + "/", url)
        rid = parse_url(url, git_context=True)
        if rid:
            repos.add(rid)


# --- Source imports (D2) -------------------------------------------------------------------------------
# An import names a package, not a repository, so it is resolved like a manifest's entry. Go, Python and
# JavaScript/TypeScript are read because their import names lead to a package; a Java, C#, Rust or Ruby import
# does not, and those languages' manifests are read instead.
GO_IMPORT_BLOCK = re.compile(r"^import\s*\((.*?)^\)", re.M | re.S)
GO_IMPORT_LINE = re.compile(r"""^import\s+(?:[\w.]+\s+)?"([^"\s]+)\"""", re.M)
PY_IMPORT = re.compile(r"^[ \t]*(?:from[ \t]+([A-Za-z_]\w*)[\w.]*[ \t]+import\b|import[ \t]+([A-Za-z_][\w., \t]*))", re.M)
JS_IMPORT = re.compile(r"""(?:\bfrom\s*|\brequire\(\s*|\bimport\(\s*|\bimport\s+)['"]([^'"\s]+)['"]""")
NPM_NAME = re.compile(r"^(?:@[a-z0-9~-][a-z0-9._~-]*/)?[a-z0-9~-][a-z0-9._~-]*$")
JS_SUFFIXES = (".js", ".mjs", ".cjs", ".jsx", ".ts", ".mts", ".cts", ".tsx", ".vue", ".svelte")
NODE_BUILTINS = {
    "assert", "async_hooks", "buffer", "child_process", "cluster", "console", "constants", "crypto", "dgram", "dns",
    "domain", "events", "fs", "http", "http2", "https", "inspector", "module", "net", "os", "path", "perf_hooks",
    "process", "punycode", "querystring", "readline", "repl", "stream", "string_decoder", "sys", "timers", "tls",
    "trace_events", "tty", "url", "util", "v8", "vm", "wasi", "worker_threads", "zlib"}
# Python 2's standard library and other names that are never a PyPI package.
PY_NOT_PACKAGES = set(sys.stdlib_module_names) | {
    "BaseHTTPServer", "ConfigParser", "Cookie", "HTMLParser", "Queue", "SimpleHTTPServer", "SocketServer", "StringIO",
    "Tkinter", "__builtin__", "cPickle", "cStringIO", "commands", "cookielib", "distutils", "httplib", "imp", "md5",
    "sets", "sha", "thread", "tkMessageBox", "ttk", "urllib2", "urlparse", "xmlrpclib", "asyncore", "asynchat", "smtpd",
    "google", "setup", "tests", "test", "utils", "config", "main"}
# Imports whose PyPI name differs.
PY_IMPORT_NAMES = {
    "Crypto": "pycryptodome", "Cryptodome": "pycryptodomex", "Evtx": "python-evtx", "Levenshtein": "levenshtein",
    "MySQLdb": "mysqlclient", "OpenGL": "pyopengl", "OpenSSL": "pyopenssl", "PIL": "pillow", "Registry": "python-registry",
    "attr": "attrs", "bs4": "beautifulsoup4", "cv2": "opencv-python", "dateutil": "python-dateutil",
    "discord": "discord-py", "dns": "dnspython", "docx": "python-docx", "dotenv": "python-dotenv",
    "elftools": "pyelftools", "fitz": "pymupdf", "gi": "pygobject", "git": "gitpython", "github": "pygithub",
    "jose": "python-jose", "jwt": "pyjwt", "kafka": "kafka-python", "ldap": "python-ldap", "magic": "python-magic",
    "mpl_toolkits": "matplotlib", "multipart": "python-multipart", "nacl": "pynacl", "pkg_resources": "setuptools",
    "pptx": "python-pptx", "pylab": "matplotlib", "pythoncom": "pywin32", "pywintypes": "pywin32",
    "rest_framework": "djangorestframework", "ruamel": "ruamel-yaml", "serial": "pyserial", "skimage": "scikit-image",
    "sklearn": "scikit-learn", "slugify": "python-slugify", "socks": "pysocks", "telegram": "python-telegram-bot",
    "usb": "pyusb", "websocket": "websocket-client", "win32api": "pywin32", "win32com": "pywin32", "win32con": "pywin32",
    "win32file": "pywin32", "wx": "wxpython", "yaml": "pyyaml", "yara": "yara-python", "zmq": "pyzmq"}


def go_imports(text: str, repos: set, pkgs: set) -> None:
    paths = GO_IMPORT_LINE.findall(text)
    for block in GO_IMPORT_BLOCK.findall(text):
        paths += re.findall(r'"([^"\s]+)"', block)
    for path in paths:
        if "." in path.split("/", 1)[0] and "/" in path:
            go_module(path, repos, pkgs)


def python_imports(text: str) -> set[str]:
    """The top-level modules a Python file imports; the caller drops the repository's own."""
    found = set()
    for m in PY_IMPORT.finditer(text):
        names = [m[1]] if m[1] else [part.split()[0].split(".")[0] for part in m[2].split(",") if part.split()]
        found |= {n for n in names if n and n not in PY_NOT_PACKAGES and not n.startswith("_")}
    return found


def js_imports(text: str, pkgs: set) -> None:
    for spec in JS_IMPORT.findall(text):
        name = "/".join(spec.split("/")[:2 if spec.startswith("@") else 1])
        if ":" not in spec and NPM_NAME.match(name) and name not in NODE_BUILTINS and not name.startswith(("~", "-")):
            pkgs.add(("NPM", name))


GALAXY_NAME = re.compile(r"""^\s*(?:-\s*)?(?:(name|src|role)\s*:\s*)?['"]?([A-Za-z0-9_-]+\.[A-Za-z0-9_-]+)['"]?\s*(:.*)?(?:\s#.*)?$""")


def parse_ansible_requirements(text: str, _repos: set, pkgs: set) -> None:
    """requirements.yml (collections and roles) and galaxy.yml's dependencies. Read by line, since the standard
    library has no YAML; a git URL in either is found by the URL scan every text file gets."""
    section = "roles"
    for line in text.splitlines():
        top = re.match(r"^([A-Za-z_]+)\s*:", line)
        if top:
            section = top[1]
            continue
        m = GALAXY_NAME.match(line)
        if not m or section not in ("collections", "roles", "dependencies"):
            continue
        mapping = m[3] is not None
        if mapping != (section == "dependencies") or not (mapping or m[1] or line.lstrip().startswith("-")):
            continue
        pkgs.add(("GALAXY-ROLE" if section == "roles" else "GALAXY", m[2].lower() if section != "roles" else m[2]))


def manifest_parser(path: str):
    """The parser for a file by its path, or None for a file only the URL scan reads."""
    name = path.rsplit("/", 1)[-1]
    low = name.lower()
    if path.startswith(".github/workflows/") and low.endswith((".yml", ".yaml")) or low in ("action.yml", "action.yaml"):
        return parse_actions
    table = {
        "package.json": parse_package_json, "package-lock.json": parse_package_lock,
        "npm-shrinkwrap.json": parse_package_lock, "pyproject.toml": parse_pyproject, "pipfile": parse_pipfile,
        "poetry.lock": parse_toml_lock("PYPI"), "uv.lock": parse_toml_lock("PYPI"), "cargo.toml": parse_cargo_toml,
        "cargo.lock": parse_toml_lock("CARGO"), "go.mod": parse_go_mod, "gemfile": parse_gemfile,
        "gemfile.lock": parse_gemfile_lock, "packages.config": parse_nuget, "directory.packages.props": parse_nuget,
        "pom.xml": parse_pom, "build.gradle": parse_gradle, "build.gradle.kts": parse_gradle,
        "package.resolved": parse_swift_resolved, "package.swift": parse_swift_package,
        "requirements.yml": parse_ansible_requirements, "requirements.yaml": parse_ansible_requirements,
        "galaxy.yml": parse_ansible_requirements,
    }
    if low in table:
        return table[low]
    if re.match(r"^(requirements|constraints)([-_.].*)?\.(txt|in)$", low) or path.startswith("requirements/") and low.endswith(".txt"):
        return parse_requirements
    if low.endswith((".csproj", ".fsproj", ".vbproj")):
        return parse_nuget
    if low.endswith(".gemspec"):
        return parse_gemspec
    return None


def is_workflow(path: str) -> bool:
    return path.startswith(".github/workflows/")


# --- Small helpers ------------------------------------------------------------------------------------
def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def printable(text: str) -> str:
    """text with any byte git reported that is not UTF-8 replaced: the journal and the database take UTF-8 only."""
    return text.encode("utf-8", "replace").decode("utf-8")


def log(msg: str) -> None:
    print(printable(msg), flush=True)


def human(nbytes: float) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if abs(nbytes) < 1024 or unit == "TB":
            return f"{nbytes:.1f} {unit}" if unit != "B" else f"{int(nbytes)} B"
        nbytes /= 1024
    return f"{nbytes:.1f} TB"


def budget_text(cfg: dict) -> str:
    budget = float(cfg["budget_gb"])
    return f"{budget:g} GB" if budget else f"none (the disk, less the {cfg['free_reserve_percent']}% reserve)"


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    if CONFIG_PATH.exists():
        cfg.update(json.loads(CONFIG_PATH.read_text(encoding="utf-8")))
    return cfg


def read_secret(name: str, fallback: str) -> str:
    cred_dir = os.environ.get("CREDENTIALS_DIRECTORY")
    for path in ([Path(cred_dir) / name] if cred_dir else []) + [Path(fallback)]:
        with contextlib.suppress(OSError):
            value = path.read_text(encoding="utf-8").strip()
            if value:
                return value
    raise SystemExit(f"gitlab-mirror-sync: the {name} credential is missing ({fallback}); run the role's server entry point")


class RunError(Exception):
    """A failure that stops the whole run (A6: a rejected token fails it loudly)."""


class HTTPStatusError(RunError):
    """GitHub answered a listing with something other than 200."""


class LookupUnavailable(Exception):
    """A package index did not answer: the name is neither resolved nor known to have no repository."""


# --- State (S4, D7, R2): one SQLite database ----------------------------------------------------------
SCHEMA = """
CREATE TABLE IF NOT EXISTS repos (
  id TEXT PRIMARY KEY, gitlab_path TEXT, project_id INTEGER, status TEXT NOT NULL DEFAULT 'pending',
  tier INTEGER NOT NULL DEFAULT 4, depth INTEGER NOT NULL DEFAULT 0, private INTEGER NOT NULL DEFAULT 0,
  upstream_kb INTEGER, stored_bytes INTEGER NOT NULL DEFAULT 0, default_branch TEXT, scanned_commit TEXT,
  renamed_to TEXT, first_seen TEXT, last_ok TEXT, last_attempt TEXT, fail_runs INTEGER NOT NULL DEFAULT 0,
  last_error TEXT);
CREATE TABLE IF NOT EXISTS reasons (repo TEXT, kind TEXT, via TEXT, depth INTEGER, last_seen TEXT,
  PRIMARY KEY (repo, kind, via));
CREATE TABLE IF NOT EXISTS edges (src TEXT, dst TEXT, kind TEXT, PRIMARY KEY (src, dst, kind));
CREATE INDEX IF NOT EXISTS edges_dst ON edges (dst);
CREATE TABLE IF NOT EXISTS unresolved (src TEXT, ref TEXT, first_seen TEXT, last_seen TEXT, PRIMARY KEY (src, ref));
CREATE TABLE IF NOT EXISTS redirects (alias TEXT PRIMARY KEY, canonical TEXT);
CREATE TABLE IF NOT EXISTS pkgcache (system TEXT, name TEXT, repo TEXT, fetched TEXT, PRIMARY KEY (system, name));
CREATE TABLE IF NOT EXISTS releases (repo TEXT, tag TEXT, PRIMARY KEY (repo, tag));
CREATE TABLE IF NOT EXISTS runs (id INTEGER PRIMARY KEY, mode TEXT, started TEXT, finished TEXT,
  ok INTEGER, stored_bytes INTEGER, stats TEXT);
"""


class State:
    def __init__(self, path: Path, readonly: bool = False):
        uri = f"file:{path}?mode=ro" if readonly else f"file:{path}"
        self.db = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        if not readonly:
            self.db.execute("PRAGMA journal_mode=WAL")
            self.db.executescript(SCHEMA)

    def q(self, sql: str, args=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.db.execute(sql, args).fetchall()

    def x(self, sql: str, args=()) -> None:
        with self.lock:
            self.db.execute(sql, args)

    def repo(self, rid: str):
        rows = self.q("SELECT * FROM repos WHERE id = ?", (rid,))
        return rows[0] if rows else None

    def resolve_alias(self, rid: str) -> str:
        for _hop in range(10):
            rows = self.q("SELECT canonical FROM redirects WHERE alias = ?", (rid,))
            if not rows:
                break
            rid = rows[0]["canonical"]
        return rid

    def add_repo(self, rid: str, tier: int, depth: int) -> bool:
        """Insert a repository or lower its tier/depth; True when it is new."""
        existing = self.repo(rid)
        if existing is None:
            self.x("INSERT INTO repos (id, tier, depth, first_seen) VALUES (?, ?, ?, ?)", (rid, tier, depth, now()))
            return True
        if (tier, depth) < (existing["tier"], existing["depth"]):
            self.x("UPDATE repos SET tier = ?, depth = ? WHERE id = ?", (tier, depth, rid))
        return False

    def reason(self, rid: str, kind: str, via: str, depth: int) -> None:
        self.x("INSERT INTO reasons (repo, kind, via, depth, last_seen) VALUES (?, ?, ?, ?, ?) "
               "ON CONFLICT (repo, kind, via) DO UPDATE SET last_seen = excluded.last_seen, depth = MIN(depth, excluded.depth)",
               (rid, kind, via, depth, now()))

    def update(self, rid: str, **cols) -> None:
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            self.x(f"UPDATE repos SET {sets} WHERE id = ?", (*cols.values(), rid))

    def stored_total(self) -> int:
        return int(self.q("SELECT COALESCE(SUM(stored_bytes), 0) AS n FROM repos WHERE project_id IS NOT NULL")[0]["n"])


# --- GitHub through the gh CLI (A1, A3) ---------------------------------------------------------------
class GitHub:
    """Every GitHub API call goes through `gh api`. The rate limit headers of each answer are read; below
    the floor the client sleeps until the window resets, and a secondary limit's Retry-After is honoured."""

    FLOOR = 100

    def __init__(self, token: str, config_dir: Path):
        self.env = dict(os.environ, GH_TOKEN=token, GH_HOST="github.com", GH_PROMPT_DISABLED="1", NO_COLOR="1",
                        GH_NO_UPDATE_NOTIFIER="1", GH_CONFIG_DIR=str(config_dir))
        self.lock = threading.Lock()
        self.calls = 0
        self.token_expiry = ""

    def api(self, path: str) -> tuple[int, dict, object]:
        for attempt in range(6):
            proc = subprocess.run(["gh", "api", "--include", "-H", "Accept: application/vnd.github+json", path],
                                  env=self.env, capture_output=True, text=True, check=False)
            with self.lock:
                self.calls += 1
            status, headers, body = self._split(proc.stdout)
            if status == 0 or status >= 500:
                # An outage at GitHub or on the way there: wait it out before giving up on a run of days.
                if attempt < 5:
                    time.sleep(10 * 2 ** attempt)
                    continue
                if status == 0:
                    raise RunError(f"gh api {path} gave no answer: {proc.stderr.strip()[:300]}")
            if status == 401:
                raise RunError("GitHub rejected the token (HTTP 401); renew it in the vaulted secrets file and re-run the server entry point")
            retry_after = int(headers.get("retry-after", "0") or 0)
            remaining = headers.get("x-ratelimit-remaining")
            limited = status in (403, 429) and (retry_after or remaining == "0")
            if limited:
                self._sleep_for(headers, retry_after, attempt)
                continue
            if remaining is not None and int(remaining) < self.FLOOR:
                self._sleep_for(headers, 0, attempt)
            if "github-authentication-token-expiration" in headers:
                self.token_expiry = headers["github-authentication-token-expiration"]
            return status, headers, body
        raise RunError(f"gh api {path}: still rate limited after six waits")

    @staticmethod
    def _split(out: str) -> tuple[int, dict, object]:
        head, _sep, body = out.replace("\r\n", "\n").partition("\n\n")
        lines = head.splitlines()
        if not lines or not lines[0].startswith("HTTP/"):
            return 0, {}, None
        status = int(lines[0].split()[1])
        headers = {}
        for line in lines[1:]:
            key, _sep, value = line.partition(":")
            headers[key.strip().lower()] = value.strip()
        return status, headers, _json(body) if body.strip() else None

    @staticmethod
    def _sleep_for(headers: dict, retry_after: int, attempt: int) -> None:
        if retry_after:
            delay = retry_after
        else:
            reset = int(headers.get("x-ratelimit-reset", "0") or 0)
            delay = max(reset - int(time.time()), 0) + 5 if reset else 60 * (attempt + 1)
        log(f"github: rate limit reached, waiting {delay}s")
        time.sleep(min(delay, 3700))

    def pages(self, path: str):
        # The Link header says whether a page follows: GitHub filters blocked repositories out after it cuts
        # the pages, so a page may hold fewer than 100 entries and not be the last.
        sep = "&" if "?" in path else "?"
        page = 1
        while True:
            status, headers, body = self.api(f"{path}{sep}per_page=100&page={page}")
            if status != 200 or not isinstance(body, list):
                if status != 200:
                    raise HTTPStatusError(f"gh api {path}: HTTP {status}")
                return
            yield from body
            if 'rel="next"' not in headers.get("link", ""):
                return
            page += 1


# --- GitLab REST API (A5) ------------------------------------------------------------------------------
class GitLab:
    def __init__(self, url: str, token: str, ca_file: str):
        self.base = url.rstrip("/") + "/api/v4"
        self.token = token
        self.ctx = ssl.create_default_context(cafile=ca_file or None)

    def call(self, method: str, path: str, data: dict | None = None, ok=(200, 201, 202, 204)):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers={"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=120) as resp:
                    raw = resp.read()
                    return resp.status, (_json(raw.decode()) if raw else None)
            except urllib.error.HTTPError as err:
                raw = err.read().decode(errors="replace")
                if err.code == 401:
                    raise RunError("GitLab rejected the bot token (HTTP 401); re-run the role's server entry point to issue a new one") from err
                if err.code in (429, 502, 503, 504) and attempt < 4:
                    time.sleep(int(err.headers.get("Retry-After", "0") or 0) or 5 * (attempt + 1))
                    continue
                if err.code in ok:
                    return err.code, _json(raw)
                return err.code, _json(raw) or {"message": raw[:300]}
            except (urllib.error.URLError, TimeoutError, ConnectionError) as err:
                if attempt == 4:
                    raise RunError(f"GitLab at {self.base} is unreachable: {err}") from err
                time.sleep(5 * (attempt + 1))
        raise RunError(f"GitLab {method} {path} kept failing")

    @staticmethod
    def enc(path: str) -> str:
        return urllib.parse.quote(path, safe="")

    def group(self, full_path: str, cache: dict, lock: threading.Lock) -> int:
        with lock:
            if full_path in cache:
                return cache[full_path]
            status, body = self.call("GET", f"/groups/{self.enc(full_path)}")
            if status == 200:
                cache[full_path] = body["id"]
                return body["id"]
            parent, _sep, leaf = full_path.rpartition("/")
            if not parent:
                raise RunError(f"the top-level group {full_path} is missing; re-run the role's server entry point")
        parent_id = self.group(parent, cache, lock)
        with lock:
            status, body = self.call("POST", "/groups", {"name": leaf, "path": leaf, "parent_id": parent_id, "visibility": "private"})
            if status not in (200, 201):
                status, body = self.call("GET", f"/groups/{self.enc(full_path)}")
                if status != 200:
                    raise RunError(f"cannot create the group {full_path}: {body}")
            cache[full_path] = body["id"]
            return body["id"]

    def project(self, path: str):
        status, body = self.call("GET", f"/projects/{self.enc(path)}?statistics=true")
        return body if status == 200 else None

    def create_project(self, path: str, namespace_id: int, description: str):
        leaf = path.rsplit("/", 1)[1]
        status, body = self.call("POST", "/projects", {
            "name": leaf, "path": leaf, "namespace_id": namespace_id, "visibility": "private",
            "description": description[:2000], "lfs_enabled": True, "issues_access_level": "disabled",
            "merge_requests_access_level": "disabled", "wiki_access_level": "disabled", "builds_access_level": "disabled",
            "snippets_access_level": "disabled", "container_registry_access_level": "disabled",
            "pages_access_level": "disabled", "environments_access_level": "disabled",
            "analytics_access_level": "disabled", "packages_enabled": True, "initialize_with_readme": False,
        })
        if status not in (200, 201):
            raise RuntimeError(f"cannot create the GitLab project {path}: {body}")
        return body


# --- Package resolution: deps.dev and Ansible Galaxy (D3) ---------------------------------------------
class DepsDev:
    WORKERS = 8

    def __init__(self, base: str, state: State, cache_days: int, galaxy: str = DEFAULTS["galaxy_url"]):
        self.base = base.rstrip("/")
        self.galaxy = galaxy.rstrip("/")
        self.state = state
        self.cache_days = cache_days
        self.ctx = ssl.create_default_context()

    def _get(self, url: str):
        """The JSON at url, None when the index says there is none. An index that does not answer raises: the
        caller must not record that as 'this package has no repository'."""
        for attempt in range(4):
            try:
                with urllib.request.urlopen(url, context=self.ctx, timeout=60) as resp:
                    return _json(resp.read().decode())
            except urllib.error.HTTPError as err:
                if err.code not in (429, 500, 502, 503, 504):
                    return None
            except (OSError, http.client.HTTPException, ValueError):
                pass
            time.sleep(5 * (attempt + 1))
        raise LookupUnavailable(url)

    def resolve_all(self, pkgs: set[tuple[str, str]]) -> tuple[set[str], set[str], bool]:
        """(repositories, names without one, whether every name got an answer)."""
        found: set[str] = set()
        unresolved: set[str] = set()
        complete = True

        def one(pkg: tuple[str, str]):
            try:
                return pkg, self.resolve(*pkg)
            except LookupUnavailable:
                return pkg, None
        with ThreadPoolExecutor(max_workers=self.WORKERS) as pool:
            for (system, name), repo in pool.map(one, sorted(pkgs)):
                if repo:
                    found.add(repo)
                else:
                    unresolved.add(f"{system.lower()}:{name}" + (" (no answer; tried again next run)" if repo is None else ""))
                    complete = complete and repo is not None
        return found, unresolved, complete

    def resolve(self, system: str, name: str) -> str | None:
        """host/owner/name of a package's source repository, '' for none, cached locally."""
        rows = self.state.q("SELECT repo, fetched FROM pkgcache WHERE system = ? AND name = ?", (system, name))
        if rows:
            fetched = dt.datetime.strptime(rows[0]["fetched"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            if dt.datetime.now(dt.timezone.utc) - fetched < dt.timedelta(days=self.cache_days):
                return rows[0]["repo"]
        repo = self._lookup(system, name)
        self.state.x("INSERT OR REPLACE INTO pkgcache (system, name, repo, fetched) VALUES (?, ?, ?, ?)",
                     (system, name, repo, now()))
        return repo

    def _lookup(self, system: str, name: str) -> str:
        if system == "GALAXY":
            return self._collection(*name.split(".", 1))
        if system == "GALAXY-ROLE":
            return self._role(*name.split(".", 1))
        if system == "GO":
            # An import path may go deeper than its module: golang.org/x/net/http2 is in golang.org/x/net.
            parts = name.split("/")
            return next((repo for end in range(len(parts), 1, -1) if (repo := self._package(system, "/".join(parts[:end])))), "")
        return self._package(system, name)

    def _collection(self, namespace: str, name: str) -> str:
        info = self._get(f"{self.galaxy}/api/v3/plugin/ansible/content/published/collections/index/{namespace}/{name}/")
        version = ((info or {}).get("highest_version") or {}).get("version")
        if not version:
            return ""
        detail = self._get(f"{self.galaxy}/api/v3/plugin/ansible/content/published/collections/index/{namespace}/{name}/versions/{version}/")
        return parse_url(((detail or {}).get("metadata") or {}).get("repository") or "", git_context=True) or ""

    def _role(self, owner: str, name: str) -> str:
        query = urllib.parse.urlencode({"owner__username": owner, "name": name})
        found = (self._get(f"{self.galaxy}/api/v1/roles/?{query}") or {}).get("results") or []
        if not found or not found[0].get("github_user") or not found[0].get("github_repo"):
            return ""
        return canonical("github.com", found[0]["github_user"], found[0]["github_repo"]) or ""

    def _package(self, system: str, name: str) -> str:
        pkg = urllib.parse.quote(name, safe="")
        info = self._get(f"{self.base}/systems/{system}/packages/{pkg}")
        versions = (info or {}).get("versions") or []
        if not versions:
            return ""
        default = next((v for v in versions if v.get("isDefault")), versions[-1])
        version = urllib.parse.quote(default["versionKey"]["version"], safe="")
        detail = self._get(f"{self.base}/systems/{system}/packages/{pkg}/versions/{version}") or {}
        for proj in detail.get("relatedProjects") or []:
            if proj.get("relationType") == "SOURCE_REPO":
                parts = proj.get("projectKey", {}).get("id", "").split("/", 2)
                if len(parts) == 3:
                    return canonical(*parts) or ""
        for link in detail.get("links") or []:
            if link.get("label") == "SOURCE_REPO":
                return parse_url(link.get("url", ""), git_context=True) or ""
        return ""


# --- Git ------------------------------------------------------------------------------------------------
def git(args: list[str], cwd: Path | None, env: dict, check: bool = True, timeout: int = 6 * 3600) -> subprocess.CompletedProcess:
    # Paths and ref names are bytes: one that is not UTF-8 passes through instead of failing the repository.
    proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, encoding="utf-8", errors="surrogateescape",
                          check=False, timeout=timeout)
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {proc.stderr.strip()[-600:]}")
    return proc


def refs_of(git_dir: Path, env: dict, prefix: str) -> dict[str, str]:
    out = git(["for-each-ref", "--format=%(objectname) %(refname)", prefix], git_dir, env).stdout
    return {line.split(" ", 1)[1]: line.split(" ", 1)[0] for line in out.splitlines() if " " in line}


def scan_tree(git_dir: Path, env: dict, commit: str, base_url: str, max_text: int, max_manifest: int, workflows: bool = False):
    """Every repository and package the tree at commit names (D1, D2). Reads the local clone only.
    GitHub Actions workflows, and what an action.yml uses, are left out unless workflows is set."""
    repos: set[str] = set()
    pkgs: set[tuple[str, str]] = set()
    modules: set[str] = set()
    own_modules: set[str] = set()
    listing = git(["ls-tree", "-r", "-l", "-z", "--full-tree", commit], git_dir, env).stdout
    wanted = []
    for entry in listing.split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, sha, size = meta.split()
        if kind != "blob" or mode == "120000" or size == "-" or (is_workflow(path) and not workflows):
            continue
        # A Python import of the repository's own module or package is not a dependency.
        if path.endswith(".py"):
            own_modules.update(path[:-3].split("/"))
        parser = manifest_parser(path)
        if parser is parse_actions and not workflows:
            parser = None
        limit = max_manifest if parser or path == ".gitmodules" else max_text
        if int(size) <= limit:
            wanted.append((path, sha, parser))
    if not wanted:
        return repos, pkgs
    with subprocess.Popen(["git", "cat-file", "--batch"], cwd=git_dir, env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE) as cat:
        for path, sha, parser in wanted:
            cat.stdin.write(sha.encode() + b"\n")
            cat.stdin.flush()
            header = cat.stdout.readline().split()
            if len(header) < 3 or header[1] != b"blob":
                continue
            data = cat.stdout.read(int(header[2]))
            cat.stdout.read(1)
            if b"\0" in data[:8000]:
                continue
            text = data.decode("utf-8", errors="replace")
            repos |= find_urls(text)
            if path == ".gitmodules":
                parse_gitmodules(text, repos, pkgs, base_url)
            elif parser:
                try:
                    parser(text, repos, pkgs)
                except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as err:
                    # A manifest with an unexpected shape loses its package names only; its URLs are in already.
                    log(f"{base_url}: {path} not read as a manifest: {err}")
            elif path.endswith(".py"):
                modules |= python_imports(text)
            elif path.endswith(".go"):
                go_imports(text, repos, pkgs)
            elif path.endswith(JS_SUFFIXES) and "node_modules/" not in path:
                js_imports(text, pkgs)
        cat.stdin.close()
    pkgs |= {("PYPI", PY_IMPORT_NAMES.get(m, re.sub(r"[-_.]+", "-", m).lower())) for m in modules - own_modules}
    return repos, pkgs


@dataclasses.dataclass
class Result:
    rid: str
    status: str
    error: str = ""
    canonical: str = ""
    added: bool = False
    changed: bool = False
    refs: set = dataclasses.field(default_factory=set)
    unresolved: set = dataclasses.field(default_factory=set)
    stored_bytes: int = 0
    fsck_error: str = ""
    scanned_commit: str = ""
    warning: str = ""
    meta: dict = dataclasses.field(default_factory=dict)


# --- The engine ----------------------------------------------------------------------------------------
class Engine:
    def __init__(self, cfg: dict, dry: bool = False):
        self.cfg = cfg
        self.dry = dry
        self.state_dir = Path(cfg["state_dir"])
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state = State(self.state_dir / "state.sqlite3")
        self.gh = GitHub(read_secret("github-token", cfg["github_token_file"]), self.state_dir / "gh")
        self.gl = None if dry else GitLab(cfg["gitlab_url"], read_secret("gitlab-token", cfg["gitlab_token_file"]), cfg["gitlab_ca_file"])
        self.deps = DepsDev(cfg["deps_dev_url"], self.state, int(cfg["deps_cache_days"]), cfg["galaxy_url"])
        self.groups: dict[str, int] = {}
        self.group_lock = threading.Lock()
        self.stats = {k: 0 for k in REPORT_COUNTS}
        self.skipped: list[str] = []
        self.failures: list[str] = []
        self.corrupt: list[str] = []
        self.warnings: list[str] = []
        self.week = dt.date.today().isocalendar()[1]
        self.login = ""
        self.halt_new = False

    # Seed (S1, S2) ---------------------------------------------------------------------------------
    def seed(self) -> dict[str, tuple[int, int | None, list[tuple[str, str]]]]:
        """id -> (tier, upstream size KB, [(reason kind, via)]) for the three seed sets."""
        status, _headers, user = self.gh.api("user")
        if status != 200 or not isinstance(user, dict):
            raise RunError(f"gh api user: HTTP {status}")
        self.login = user["login"]
        seed: dict[str, tuple[int, int | None, list]] = {}

        def add(item: dict, tier: int, kind: str, via: str) -> None:
            rid = canonical("github.com", *item["full_name"].split("/", 1))
            if not rid:
                return
            old = seed.get(rid)
            reasons = (old[2] if old else []) + [(kind, via)]
            seed[rid] = (min(tier, old[0]) if old else tier, item.get("size"), reasons)

        for item in self.gh.pages("user/repos?affiliation=owner&visibility=all"):
            add(item, TIER_OWNED, "owned", self.login)
        for membership in self.gh.pages("user/memberships/orgs?state=active"):
            if membership.get("role") == "admin":
                org = membership["organization"]["login"]
                for item in self.gh.pages(f"orgs/{org}/repos?type=all"):
                    add(item, TIER_OWNED, "owned", org)
        for item in self.gh.pages("user/starred"):
            add(item, TIER_STARRED, "starred", self.login)
        for followed in [f["login"] for f in self.gh.pages("user/following")]:
            for kind, path in (("owned-by", f"users/{followed}/repos?type=owner"), ("starred-by", f"users/{followed}/starred")):
                try:
                    for item in self.gh.pages(path):
                        add(item, TIER_FOLLOWED, kind, followed)
                except HTTPStatusError as err:
                    # One suspended or renamed account does not stop the run; what is mirrored from it stays.
                    self.warnings.append(f"{followed}: {err}")
                    log(f"seed: {followed}: {err}")
        log(f"seed: {len(seed)} repositories from {self.login}, its organisations, its stars, and the repositories and "
            "stars of the accounts it follows")
        return seed

    # One repository ---------------------------------------------------------------------------------
    def git_env(self) -> dict:
        gl_url = self.cfg["gitlab_url"].rstrip("/") + "/"
        auth = base64.b64encode(f"mirror-bot:{self.gl.token}".encode()).decode()
        pairs = [
            (f"http.{gl_url}.extraHeader", f"Authorization: Basic {auth}"),
            ("credential.https://github.com.helper", ""),
            ("credential.https://github.com.helper", "!gh auth git-credential"),
            # A host that stops sending does not hold a worker for the whole timeout.
            ("http.lowSpeedLimit", "1000"),
            ("http.lowSpeedTime", "300"),
            ("core.askPass", "true"),
            ("protocol.file.allow", "never"),
        ]
        if self.cfg["gitlab_ca_file"]:
            pairs.append((f"http.{gl_url}.sslCAInfo", self.cfg["gitlab_ca_file"]))
        env = dict(self.gh.env, GIT_TERMINAL_PROMPT="0", GIT_LFS_SKIP_SMUDGE="1", GIT_CONFIG_NOSYSTEM="1",
                   HOME=str(self.state_dir), GIT_CONFIG_COUNT=str(len(pairs)))
        for i, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        return env

    def github_meta(self, rid: str) -> tuple[int, dict]:
        owner, name = rid.split("/", 2)[1:]
        status, _headers, body = self.gh.api(f"repos/{owner}/{name}")
        return status, body if isinstance(body, dict) else {}

    def classify_missing(self, row) -> str:
        return "access-lost" if row and row["private"] else "upstream-gone"

    def mirror_one(self, rid: str) -> Result:
        last = ""
        for attempt in range(int(self.cfg["attempts"])):
            if attempt:
                time.sleep(min(30 * 2 ** (attempt - 1), 600))
            try:
                return self._mirror_one(rid)
            except subprocess.TimeoutExpired:
                last = "timed out"
            except HTTPStatusError as err:
                last = str(err)
            except RunError:
                raise
            except Exception as err:  # noqa: BLE001 - whatever one repository does, the run goes on
                last = f"{type(err).__name__}: {err}"
        return Result(rid, "failing", error=printable(last[-600:]))

    def _mirror_one(self, rid: str) -> Result:
        row = self.state.repo(rid)
        host = rid.split("/", 1)[0]
        url = upstream_url(rid)
        meta: dict = {}
        default_branch = row["default_branch"] if row else None
        new = not (row and row["project_id"])
        gl_path = row["gitlab_path"] if row and row["gitlab_path"] else gitlab_path(self.cfg["group"], rid)
        if new:
            # A project already in GitLab (state lost, or a run cut off after the create) is fetched
            # first like any mirrored one, so its history and backup tags survive the force push.
            existing = self.gl.project(gl_path)
            if existing:
                self.state.update(rid, gitlab_path=gl_path, project_id=existing["id"])
                row = self.state.repo(rid)
                new = False
        # Until a repository has been mirrored once, GitHub is asked about it first.
        first = new or not row["last_ok"]
        if host == "github.com" and first:
            status, meta = self.github_meta(rid)
            if status in (404, 451) or status == 403 and "block" in meta:
                return Result(rid, "upstream-gone", error=f"GitHub answers HTTP {status} (a dead or taken-down reference)")
            if status == 403:
                # An organisation may refuse fine-grained tokens in the API, for its public repositories too.
                # Git asks for no token there, so the clone goes ahead without what the API would have said.
                meta = {}
            elif status != 200:
                raise RuntimeError(f"GitHub answered HTTP {status} for {rid}")
            canon = canonical("github.com", *meta["full_name"].split("/", 1)) if meta else None
            if canon and canon != rid:
                return Result(rid, "renamed", canonical=canon, meta=meta)
            default_branch = meta.get("default_branch") or default_branch
            skip = self.fits(rid, int(meta.get("size") or 0) * 1024) if new else ""
            if skip:
                return Result(rid, skip, error=f"{human(int(meta.get('size') or 0) * 1024)} as GitHub reports it", meta=meta)
        env = self.git_env()
        if host != "github.com" and new:
            # A link to another host is often dead: one quick look decides, before any clone and any retry.
            try:
                probe = git(["ls-remote", "--symref", url, "HEAD"], None, env, check=False, timeout=90)
                dead = probe.stderr.strip()[-300:] if probe.returncode != 0 else ""
            except subprocess.TimeoutExpired:
                dead = "no answer within 90 seconds"
            if dead:
                return Result(rid, "upstream-gone", error=f"not a readable git repository: {dead}")
        work_root = self.state_dir / "work"
        work_root.mkdir(exist_ok=True)
        git_dir = work_root / (hashlib.sha256(rid.encode()).hexdigest()[:20] + ".git")
        try:
            if not git_dir.exists():
                git(["init", "--bare", "--quiet", str(git_dir)], None, env)
            gl_url = f"{self.cfg['gitlab_url'].rstrip('/')}/{gl_path}.git"
            fsck_error = ""
            if not new:
                git(["fetch", "--quiet", "--no-tags", gl_url, "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"], git_dir, env)
                if int(hashlib.sha256(rid.encode()).hexdigest(), 16) % max(int(self.cfg["fsck_period_weeks"]), 1) == self.week % max(
                        int(self.cfg["fsck_period_weeks"]), 1):
                    fsck = git(["fsck", "--no-dangling", "--no-progress"], git_dir, env, check=False)
                    if fsck.returncode != 0:
                        fsck_error = fsck.stderr.strip()[-400:] or "git fsck failed"
            before = refs_of(git_dir, env, "refs/")
            fetched = git(["fetch", "--quiet", "--no-tags", "--prune", url,
                           "+refs/heads/*:refs/up/heads/*", "+refs/tags/*:refs/up/tags/*"], git_dir, env, check=False)
            if fetched.returncode != 0:
                if host == "github.com":
                    status, meta = self.github_meta(rid)
                    if status == 451:
                        return Result(rid, "upstream-gone", error="taken down upstream (HTTP 451)")
                    if status == 404:
                        return Result(rid, self.classify_missing(row), error=fetched.stderr.strip()[-300:])
                    canon = canonical("github.com", *meta["full_name"].split("/", 1)) if status == 200 else None
                    if canon and canon != rid:
                        return Result(rid, "renamed", canonical=canon, meta=meta)
                elif "not found" in fetched.stderr.lower() or "repository" in fetched.stderr.lower() and "exist" in fetched.stderr.lower():
                    return Result(rid, "upstream-gone" if not new else "pending", error=fetched.stderr.strip()[-300:])
                raise RuntimeError(f"git fetch {url}: {fetched.stderr.strip()[-400:]}")
            if not default_branch:
                sym = git(["ls-remote", "--symref", url, "HEAD"], git_dir, env, check=False).stdout
                m = re.search(r"^ref: refs/heads/(\S+)\s+HEAD", sym, re.M)
                default_branch = m[1] if m else None
            upstream = refs_of(git_dir, env, "refs/up/")
            if not upstream:
                return Result(rid, "pending" if new else "current", error="the upstream repository is empty")
            changed, replaced = self._apply(git_dir, env, before, upstream)
            for ref in upstream:
                git(["update-ref", "-d", ref], git_dir, env)
            if new:
                size = sum(f.stat().st_size for f in git_dir.rglob("*") if f.is_file())
                skip = self.fits(rid, size)
                if skip:
                    return Result(rid, skip, error=f"{human(size)} after the clone")
                project = self.ensure_project(gl_path, rid, meta)
            else:
                project = {"id": row["project_id"]}
            # LFS objects go first: GitLab refuses a push whose LFS pointers have no object.
            warning = ""
            if self.cfg["lfs"] and shutil.which("git-lfs") and default_branch and (changed or first):
                warning = self._lfs(git_dir, env, url, gl_url, default_branch)
            if changed or first:
                self._push(git_dir, env, gl_url, project["id"], replaced)
            if default_branch and first:
                self.gl.call("PUT", f"/projects/{project['id']}", {"default_branch": default_branch})
            refs: set[str] = set()
            unresolved: set[str] = set()
            commit = refs_of(git_dir, env, f"refs/heads/{default_branch}").get(f"refs/heads/{default_branch}") if default_branch else None
            scanned = ""
            row = self.state.repo(rid) or row
            if commit and self.follows(row["depth"] if row else 0) and (row is None or row["scanned_commit"] != commit):
                refs, pkgs = scan_tree(git_dir, env, commit, url, int(self.cfg["max_scan_file_kb"]) * 1024,
                                       int(self.cfg["max_manifest_kb"]) * 1024, bool(self.cfg["scan_workflows"]))
                found, unresolved, complete = self.deps.resolve_all(pkgs)
                refs |= found
                refs.discard(rid)
                scanned = commit if complete else ""
            if glob_match(rid, self.cfg["release_include"]) and host == "github.com":
                self._releases(rid, project["id"])
            stats = (self.gl.project(gl_path) or {}).get("statistics") or {}
            stored = int(stats.get("repository_size", 0)) + int(stats.get("lfs_objects_size", 0))
            if not stored:
                stored = sum(f.stat().st_size for f in git_dir.rglob("*") if f.is_file())
            res = Result(rid, "current", added=new, changed=changed, refs=refs, unresolved=unresolved,
                         stored_bytes=stored, fsck_error=fsck_error, scanned_commit=scanned, warning=warning, meta=meta)
            self.state.update(rid, gitlab_path=gl_path, project_id=project["id"], default_branch=default_branch,
                              private=int(bool(meta.get("private", row["private"] if row else 0))),
                              upstream_kb=meta.get("size", row["upstream_kb"] if row else None))
            return res
        finally:
            if not self.cfg["keep_work_clones"]:
                shutil.rmtree(git_dir, ignore_errors=True)

    def follows(self, depth: int) -> bool:
        """Whether what a repository at this depth names joins the pool (reference_depth; 0: always)."""
        limit = int(self.cfg["reference_depth"])
        return not limit or depth < limit

    def _apply(self, git_dir: Path, env: dict, before: dict, upstream: dict) -> tuple[bool, list[str]]:
        """Move local branches and tags to the upstream tips (M1), never dropping one, and keep every
        overwritten tip as a mirror-backup/<UTC time>/<heads|tags>/<name> tag (M3). Git cannot hold both a
        and a/b, so when upstream replaces one with the other the old name lives on as its backup tag only;
        those names are returned, for the push to delete."""
        stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        changed = False
        wanted = {f"refs/{ref[len('refs/up/'):]}" for ref in upstream}
        parents = {ref[:i] for ref in wanted for i, char in enumerate(ref) if char == "/"}
        replaced = []
        for ref, old in before.items():
            if not ref.startswith(("refs/heads/", "refs/tags/")) or ref in wanted or ref.startswith("refs/tags/mirror-backup/"):
                continue
            segments = ref.split("/")
            if ref in parents or any("/".join(segments[:n]) in wanted for n in range(3, len(segments))):
                git(["update-ref", f"refs/tags/mirror-backup/{stamp}/{ref[len('refs/'):]}", old], git_dir, env)
                git(["update-ref", "-d", ref], git_dir, env)
                replaced.append(ref)
                changed = True
        for up_ref, new in upstream.items():
            kind, name = up_ref[len("refs/up/"):].split("/", 1)
            local = f"refs/{kind}/{name}"
            old = before.get(local)
            if old == new:
                continue
            changed = True
            if old:
                ff = kind == "heads" and git(["merge-base", "--is-ancestor", old, new], git_dir, env, check=False).returncode == 0
                if not ff:
                    git(["update-ref", f"refs/tags/mirror-backup/{stamp}/{kind}/{name}", old], git_dir, env)
            git(["update-ref", local, new], git_dir, env)
        return changed, replaced

    def _push(self, git_dir: Path, env: dict, gl_url: str, project_id: int, replaced: list[str]) -> None:
        if replaced:
            # Their backup tags first, so no moment exists at which GitLab holds neither.
            git(["push", "--quiet", "--force", gl_url, "refs/tags/mirror-backup/*:refs/tags/mirror-backup/*"], git_dir, env)
            git(["push", "--quiet", gl_url, *[f":{ref}" for ref in replaced]], git_dir, env)
        args = ["push", "--quiet", "--force", gl_url, "refs/heads/*:refs/heads/*", "refs/tags/*:refs/tags/*"]
        pushed = git(args, git_dir, env, check=False)
        if pushed.returncode != 0 and "protected" in pushed.stderr.lower():
            _status, branches = self.gl.call("GET", f"/projects/{project_id}/protected_branches")
            for branch in branches or []:
                self.gl.call("PATCH", f"/projects/{project_id}/protected_branches/{GitLab.enc(branch['name'])}",
                             {"allow_force_push": True})
            pushed = git(args, git_dir, env, check=False)
        if pushed.returncode != 0 and "lfs objects are missing" in pushed.stderr.lower():
            # Upstream itself has lost LFS objects its history points at. The history is what matters:
            # push it with the project's LFS check off, then turn LFS on again for the objects there are.
            self.gl.call("PUT", f"/projects/{project_id}", {"lfs_enabled": False})
            try:
                pushed = git(args, git_dir, env, check=False)
            finally:
                self.gl.call("PUT", f"/projects/{project_id}", {"lfs_enabled": True})
        if pushed.returncode != 0:
            raise RuntimeError(f"git push to GitLab: {pushed.stderr.strip()[-400:]}")

    def _lfs(self, git_dir: Path, env: dict, url: str, gl_url: str, branch: str) -> str:
        """Copy the LFS objects; what went wrong, or ''. Missing objects (an owner's LFS quota is spent, a file
        was removed) are reported, never a reason to leave the git history out."""
        attrs = git(["show", f"refs/heads/{branch}:.gitattributes"], git_dir, env, check=False).stdout
        if "filter=lfs" not in attrs:
            return ""
        problems = []
        for args in (["lfs", "fetch", "--all", url], ["lfs", "push", "--all", gl_url]):
            done = git(args, git_dir, env, check=False)
            if done.returncode != 0:
                problems.append(f"git {args[0]} {args[1]}: {done.stderr.strip()[-300:]}")
        return "; ".join(problems)

    def _releases(self, rid: str, project_id: int) -> None:
        """Release files of an include-listed repository (M7), as GitLab generic packages."""
        owner, name = rid.split("/", 2)[1:]
        done = {r["tag"] for r in self.state.q("SELECT tag FROM releases WHERE repo = ?", (rid,))}
        for release in self.gh.pages(f"repos/{owner}/{name}/releases"):
            tag = release.get("tag_name", "")
            if not tag or tag in done or not release.get("assets"):
                continue
            version = re.sub(r"[^A-Za-z0-9._+-]", "-", tag)
            with tempfile.TemporaryDirectory(dir=self.state_dir) as tmp:
                proc = subprocess.run(["gh", "release", "download", tag, "-R", f"{owner}/{name}", "-D", tmp],
                                      env=self.gh.env, capture_output=True, text=True, check=False)
                if proc.returncode != 0:
                    raise RuntimeError(f"gh release download {tag}: {proc.stderr.strip()[-300:]}")
                for asset in sorted(Path(tmp).iterdir()):
                    target = f"{self.gl.base}/projects/{project_id}/packages/generic/release/{version}/{urllib.parse.quote(asset.name)}"
                    req = urllib.request.Request(target, data=asset.read_bytes(), method="PUT", headers={"PRIVATE-TOKEN": self.gl.token})
                    with urllib.request.urlopen(req, context=self.gl.ctx, timeout=3600):
                        pass
            self.state.x("INSERT OR IGNORE INTO releases (repo, tag) VALUES (?, ?)", (rid, tag))

    def ensure_project(self, gl_path: str, rid: str, meta: dict) -> dict:
        project = self.gl.project(gl_path)
        if project:
            return project
        namespace = gl_path.rsplit("/", 1)[0]
        ns_id = self.gl.group(namespace, self.groups, self.group_lock)
        desc = f"Read-only mirror of {upstream_url(rid)}. " + (meta.get("description") or "")
        return self.gl.create_project(gl_path, ns_id, desc)

    # Budget (ST2, ST4, ST6) ---------------------------------------------------------------------------
    def fits(self, rid: str, size: int) -> str:
        """'' when a new repository of this size may be added, else the status that skips it. The
        include list always fits; the per-repository limit has its own allow list; the budget and
        the free-space reserve (room for git repacking) stop new repositories, never updates."""
        if glob_match(rid, self.cfg["include"]):
            return ""
        limit = float(self.cfg["max_repo_gb"]) * 2 ** 30
        if limit and size > limit and not glob_match(rid, self.cfg["size_allow"]):
            return "skipped-size"
        if self.halt_new:
            return "skipped-budget"
        budget = float(self.cfg["budget_gb"]) * 2 ** 30
        if budget and self.state.stored_total() + size > budget:
            return "skipped-budget"
        disk = shutil.disk_usage(self.cfg["storage_path"])
        if disk.free - size <= disk.total * float(self.cfg["free_reserve_percent"]) / 100:
            return "skipped-budget"
        return ""

    def disk_check(self) -> None:
        disk = shutil.disk_usage(self.cfg["storage_path"])
        reserve = disk.total * float(self.cfg["free_reserve_percent"]) / 100
        if disk.free < reserve and not self.halt_new:
            self.halt_new = True
            log(f"storage: {human(disk.free)} free is below the {self.cfg['free_reserve_percent']}% reserve; adding no new repositories")
        if disk.free < reserve / 2:
            raise RunError(f"storage: only {human(disk.free)} left on {self.cfg['storage_path']}; stopping before the disk fills")

    # The run (W1) ------------------------------------------------------------------------------------
    def tier_of_child(self, parent_tier: int, parent_depth: int) -> int:
        return TIER_OWNED_DEP if parent_tier == TIER_OWNED and parent_depth == 0 else TIER_DEEP

    def enqueue_seed(self, seed: dict, heap: list) -> None:
        for rid, (tier, size, reasons) in seed.items():
            rid = self.state.resolve_alias(rid)
            if glob_match(rid, self.cfg["exclude"]):
                self.state.add_repo(rid, tier, 0)
                self.state.update(rid, status="excluded")
                continue
            self.state.add_repo(rid, tier, 0)
            if size is not None:
                self.state.update(rid, upstream_kb=size)
            for kind, via in reasons:
                self.state.reason(rid, kind, via, 0)
        for pattern in self.cfg["include"]:
            if "*" not in pattern and pattern.count("/") >= 2:
                rid = self.state.resolve_alias(pattern.lower())
                self.state.add_repo(rid, TIER_INCLUDE, 0)
                self.state.reason(rid, "include", "include list", 0)
        # M6: a run that was cut off and started again does not fetch what it already finished; a weekly
        # run, a week after the last, fetches everything.
        recent = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=float(self.cfg["skip_recent_hours"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
        # A dead reference costs a request each time it is asked about: once in deps_cache_days is enough.
        stale = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=float(self.cfg["deps_cache_days"]))).strftime("%Y-%m-%dT%H:%M:%SZ")
        for row in self.state.q("SELECT * FROM repos WHERE status NOT IN ('renamed', 'excluded')"):
            if row["status"] == "upstream-gone" and not row["project_id"] and (row["last_attempt"] or "") >= stale:
                continue
            if row["depth"] and int(self.cfg["reference_depth"]) and row["depth"] > int(self.cfg["reference_depth"]) and not row["project_id"]:
                continue
            if row["status"] == "current" and row["last_ok"] and row["last_ok"] >= recent:
                self.stats["unchanged"] += 1
                continue
            heapq.heappush(heap, (row["tier"], row["depth"], row["id"]))

    def process(self, heap: list) -> None:
        """Mirror in priority order (tier, depth), recursing into what each repository names (D5)
        until the queue is empty. Workers clone and scan; this thread owns the queue and the state."""
        seen: set[str] = set()
        running: dict[Future, str] = {}
        with ThreadPoolExecutor(max_workers=max(int(self.cfg["concurrency"]), 1)) as pool:
            while heap or running:
                while heap and len(running) < max(int(self.cfg["concurrency"]), 1):
                    rid = heapq.heappop(heap)[2]
                    if rid in seen:
                        continue
                    seen.add(rid)
                    row = self.state.repo(rid)
                    if row is None or row["status"] in ("renamed", "excluded"):
                        continue
                    if glob_match(rid, self.cfg["exclude"]):
                        self.state.update(rid, status="excluded")
                        continue
                    skip = "" if row["project_id"] or row["upstream_kb"] is None else self.fits(rid, int(row["upstream_kb"]) * 1024)
                    if skip:
                        self.record(Result(rid, skip, error=f"{human(int(row['upstream_kb']) * 1024)} as GitHub reports it"), heap)
                        continue
                    self.disk_check()
                    running[pool.submit(self.mirror_one, rid)] = rid
                if not running:
                    continue
                done = wait(list(running), return_when=FIRST_COMPLETED).done
                for fut in done:
                    running.pop(fut)
                    self.record(fut.result(), heap)

    def record(self, res: Result, heap: list) -> None:
        row = self.state.repo(res.rid)
        stamp = now()
        if res.status == "renamed":
            self.state.x("INSERT OR REPLACE INTO redirects (alias, canonical) VALUES (?, ?)", (res.rid, res.canonical))
            self.state.update(res.rid, status="renamed", renamed_to=res.canonical, last_attempt=stamp)
            self.state.add_repo(res.canonical, row["tier"], row["depth"])
            for reason in self.state.q("SELECT kind, via, depth FROM reasons WHERE repo = ?", (res.rid,)):
                self.state.reason(res.canonical, reason["kind"], reason["via"], reason["depth"])
            heapq.heappush(heap, (row["tier"], row["depth"], res.canonical))
            self.stats["renamed"] += 1
            log(f"{res.rid}: renamed upstream to {res.canonical}")
            return
        if res.status == "failing":
            fail_runs = row["fail_runs"] + 1
            status = "failing" if fail_runs >= int(self.cfg["failing_after_runs"]) or not row["project_id"] else row["status"]
            self.state.update(res.rid, status=status, fail_runs=fail_runs, last_error=res.error, last_attempt=stamp)
            self.stats["failed"] += 1
            self.failures.append(f"{res.rid}: {res.error}")
            log(f"{res.rid}: FAILED: {res.error}")
            return
        if res.status in ("upstream-gone", "access-lost", "skipped-size", "skipped-budget", "pending"):
            self.state.update(res.rid, status=res.status, last_error=res.error, last_attempt=stamp)
            mirrored = bool(row["project_id"])
            key = ("gone" if mirrored else "dead") if res.status in ("upstream-gone", "access-lost") else \
                "skipped" if res.status.startswith("skipped") else None
            if key:
                self.stats[key] += 1
            if res.status.startswith("skipped"):
                self.skipped.append(f"{res.rid} ({res.status}: {res.error})")
            log(f"{res.rid}: {res.status} {res.error}".rstrip())
            return
        self.state.update(res.rid, status="current", fail_runs=0, last_error=res.warning or None, last_ok=stamp,
                          last_attempt=stamp, stored_bytes=res.stored_bytes)
        if res.warning:
            self.warnings.append(f"{res.rid}: {res.warning}")
        self.stats["added" if res.added else "updated" if res.changed else "unchanged"] += 1
        if res.fsck_error:
            self.stats["corrupt"] += 1
            self.corrupt.append(f"{res.rid}: {res.fsck_error}")
        log(f"{res.rid}: {'added' if res.added else 'updated' if res.changed else 'unchanged'}")
        if res.refs or res.unresolved:
            self.state.x("DELETE FROM edges WHERE src = ?", (res.rid,))
        for ref in sorted(res.refs):
            ref = self.state.resolve_alias(ref)
            if ref == res.rid:
                continue
            host = ref.split("/", 1)[0]
            if self.cfg["reference_hosts"] and host not in self.cfg["reference_hosts"]:
                self.state.x("INSERT INTO unresolved (src, ref, first_seen, last_seen) VALUES (?, ?, ?, ?) "
                             "ON CONFLICT (src, ref) DO UPDATE SET last_seen = excluded.last_seen", (res.rid, f"host not followed: {ref}", stamp, stamp))
                continue
            self.state.x("INSERT OR IGNORE INTO edges (src, dst, kind) VALUES (?, ?, 'reference')", (res.rid, ref))
            tier = self.tier_of_child(row["tier"], row["depth"])
            depth = row["depth"] + 1
            self.state.add_repo(ref, tier, depth)
            self.state.reason(ref, "referenced", res.rid, depth)
            target = self.state.repo(ref)
            if target["status"] in ("pending", "skipped-budget", "skipped-size") and not target["project_id"]:
                heapq.heappush(heap, (target["tier"], target["depth"], ref))
        for ref in res.unresolved:
            self.state.x("INSERT INTO unresolved (src, ref, first_seen, last_seen) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT (src, ref) DO UPDATE SET last_seen = excluded.last_seen", (res.rid, ref, stamp, stamp))
        # Last: a run cut off before this line scans the repository again instead of losing what it names.
        if res.scanned_commit:
            self.state.update(res.rid, scanned_commit=res.scanned_commit)

    def run(self, only: str | None = None) -> int:
        started = now()
        before = self.state.stored_total()
        run_id = None
        ok = False
        error = ""
        try:
            self.state.x("INSERT INTO runs (mode, started) VALUES (?, ?)", ("repo" if only else "run", started))
            run_id = self.state.q("SELECT MAX(id) AS id FROM runs")[0]["id"]
            if not self.cfg["keep_work_clones"]:
                # What a run that was killed left behind may be half-written; the run lock says nobody is using it.
                shutil.rmtree(self.state_dir / "work", ignore_errors=True)
            heap: list = []
            if only:
                rid = self.state.resolve_alias(only.lower())
                self.state.add_repo(rid, TIER_INCLUDE, 0)
                self.state.reason(rid, "manual", "gitlab-mirror-sync repo", 0)
                heapq.heappush(heap, (TIER_INCLUDE, 0, rid))
            else:
                self.enqueue_seed(self.seed(), heap)
            self.process(heap)
            ok = True
        except RunError as err:
            error = str(err)
            log(f"run: FAILED: {error}")
        finally:
            after = self.state.stored_total()
            if run_id is not None:
                self.state.x("UPDATE runs SET finished = ?, ok = ?, stored_bytes = ?, stats = ? WHERE id = ?",
                             (now(), int(ok), after, json.dumps(self.stats), run_id))
            self.report(started, before, after, ok, error)
        return 0 if ok else 1

    # Report (R3, R4, ST5, A6) --------------------------------------------------------------------------
    def report(self, started: str, before: int, after: int, ok: bool, error: str) -> None:
        counts = {r["status"]: r["n"] for r in self.state.q("SELECT status, COUNT(*) AS n FROM repos GROUP BY status")}
        unresolved = self.state.q("SELECT src, ref FROM unresolved WHERE last_seen >= ? ORDER BY ref", (started,))
        tiers = self.state.q("SELECT tier, COUNT(*) AS n, COALESCE(SUM(stored_bytes), 0) AS bytes FROM repos "
                             "WHERE project_id IS NOT NULL GROUP BY tier ORDER BY tier")
        prev = self.state.q("SELECT stored_bytes FROM runs WHERE ok = 1 AND finished IS NOT NULL AND started < ? "
                            "ORDER BY id DESC LIMIT 1", (started,))
        growth = after - (prev[0]["stored_bytes"] if prev else before)
        disk = shutil.disk_usage(self.cfg["storage_path"])
        lines = [
            f"# Mirror run {started}", "",
            f"Result: **{'completed' if ok else 'FAILED'}**" + (f" — {error}" if error else ""), "",
            "| Added | Updated | Unchanged | Failed | Gone upstream | Dead references | Skipped | Renamed | Corrupt |",
            "| --- | --- | --- | --- | --- | --- | --- | --- | --- |",
            "| " + " | ".join(str(self.stats[k]) for k in REPORT_COUNTS) + " |",
            "", "## Storage", "",
            f"- Stored: {human(after)} (growth since the last run: {human(growth)})",
            f"- Budget: {budget_text(self.cfg)}; disk free: {human(disk.free)} of {human(disk.total)}",
            "", "| Tier | Repositories | Stored |", "| --- | --- | --- |",
            *[f"| {TIER_NAMES.get(r['tier'], r['tier'])} | {r['n']} | {human(r['bytes'])} |" for r in tiers],
            "", "## Repositories by status", "", "| Status | Count |", "| --- | --- |",
            *[f"| {s} | {counts.get(s, 0)} |" for s in STATUSES],
            "", "## Tokens", "",
            f"- GitHub token expires: {self.gh.token_expiry or 'never (or not reported)'}{self.expiry_warning()}",
            f"- GitHub API calls this run: {self.gh.calls}",
        ]
        for title, items in (("Failures", self.failures), ("Integrity check failures", self.corrupt),
                             ("Mirrored with warnings", self.warnings), ("Skipped", self.skipped)):
            if items:
                lines += ["", f"## {title}", "", *[f"- {i}" for i in items[:500]]]
                if len(items) > 500:
                    lines.append(f"- … and {len(items) - 500} more")
        lines += ["", "## Unresolved references", "", f"{len(unresolved)} reference(s) did not resolve to a repository; "
                  "the full list is in unresolved.txt beside this report."]
        text = "\n".join(lines) + "\n"
        (self.state_dir / "last-report.md").write_text(text, encoding="utf-8")
        log(text)
        if self.dry or self.gl is None:
            return
        try:
            self.publish(started, text, "\n".join(f"{r['src']}\t{r['ref']}" for r in unresolved) + "\n", ok)
        except (RunError, urllib.error.URLError, OSError, KeyError, TypeError) as err:
            log(f"report: could not publish to GitLab: {err}")

    def expiry_warning(self) -> str:
        if not self.gh.token_expiry:
            return ""
        with contextlib.suppress(ValueError):
            expires = dt.datetime.strptime(self.gh.token_expiry[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
            left = (expires - dt.datetime.now(dt.timezone.utc)).days
            if left <= int(self.cfg["token_warn_days"]):
                return f" — **WARNING: {left} day(s) left; renew it**"
        return ""

    def publish(self, started: str, text: str, unresolved: str, ok: bool) -> None:
        group_id = self.gl.group(self.cfg["group"], self.groups, self.group_lock)
        path = f"{self.cfg['group']}/{self.cfg['reports_project']}"
        project = self.gl.project(path) or self.gl.create_project(path, group_id, "Weekly gitlab-mirror-sync reports")
        pid = project["id"]
        if project.get("issues_access_level") != "private":
            # The failure notification is an issue here: GitLab mails it to the group's members.
            self.gl.call("PUT", f"/projects/{pid}", {"issues_access_level": "private"})
        day = started[:10]
        files = {f"reports/{day}.md": text, "latest.md": text, "unresolved.txt": unresolved,
                 "gitconfig": self.gitconfig_text()}
        actions = []
        for name, content in files.items():
            status = self.gl.call("GET", f"/projects/{pid}/repository/files/{GitLab.enc(name)}?ref=main")[0]
            actions.append({"action": "update" if status == 200 else "create", "file_path": name, "content": content})
        self.gl.call("POST", f"/projects/{pid}/repository/commits",
                     {"branch": "main", "commit_message": f"Mirror run {started}", "actions": actions})
        total = sum(self.stats[k] for k in ("added", "updated", "unchanged", "failed")) or 1
        ratio = self.stats["failed"] / total
        if not ok or ratio > float(self.cfg["notify_failure_ratio"]) or self.corrupt or self.expiry_warning():
            title = f"Mirror run {started}: " + ("failed" if not ok else f"{self.stats['failed']} failure(s), {len(self.corrupt)} integrity error(s)")
            self.gl.call("POST", f"/projects/{pid}/issues", {"title": title, "description": text[:900000]})
            if self.cfg["notify_webhook"]:
                req = urllib.request.Request(self.cfg["notify_webhook"], method="POST", headers={"Content-Type": "application/json"},
                                             data=json.dumps({"text": title, "report": f"{self.cfg['gitlab_url'].rstrip('/')}/{path}"}).encode())
                with contextlib.suppress(urllib.error.URLError, OSError):
                    urllib.request.urlopen(req, timeout=30).close()

    def gitconfig_text(self) -> str:
        return gitconfig_lines(self.cfg, self.state)


def gitconfig_lines(cfg: dict, state: State) -> str:
    """M5: url.insteadOf lines. One per host for every name the escape rule leaves alone, one per
    repository for the names it changed."""
    base = cfg["gitlab_url"].rstrip("/") + "/" + cfg["group"]
    hosts = sorted({r["id"].split("/", 1)[0] for r in state.q("SELECT id FROM repos WHERE project_id IS NOT NULL")})
    out = ["# git config --global --add the lines below (or include this file) to fetch from the mirror"]
    for row in state.q("SELECT id, gitlab_path FROM repos WHERE project_id IS NOT NULL ORDER BY id"):
        if row["gitlab_path"] != gitlab_path(cfg["group"], row["id"]) or any(escape_segment(s) != s for s in row["id"].split("/")):
            out += [f'[url "{cfg["gitlab_url"].rstrip("/")}/{row["gitlab_path"]}.git"]',
                    f"\tinsteadOf = {upstream_url(row['id'])}", f"\tinsteadOf = https://{row['id']}"]
    for host in hosts:
        out += [f'[url "{base}/{escape_segment(host)}/"]', f"\tinsteadOf = https://{host}/"]
    return "\n".join(out) + "\n"


# --- Dry run (S6, ST1) -----------------------------------------------------------------------------------
def dry_run(cfg: dict) -> int:
    eng = Engine(cfg, dry=True)
    seed = eng.seed()
    rows = {r["id"]: r for r in eng.state.q("SELECT * FROM repos")}
    per_tier: dict[int, list[int]] = {}
    for rid, (tier, size, _reasons) in seed.items():
        if glob_match(rid, cfg["exclude"]):
            continue
        per_tier.setdefault(tier, [0, 0])
        per_tier[tier][0] += 1
        per_tier[tier][1] += int(size or 0) * 1024
    per_depth: dict[int, list[int]] = {}
    for rid, row in rows.items():
        if rid in seed or row["status"] in ("renamed", "excluded"):
            continue
        per_depth.setdefault(row["depth"], [0, 0])
        per_depth[row["depth"]][0] += 1
        per_depth[row["depth"]][1] += int(row["upstream_kb"] or 0) * 1024 or int(row["stored_bytes"] or 0)
    lines = ["# Dry run", "", "Nothing was cloned and nothing was written to GitLab. Sizes are as GitHub reports them.", "",
             "| Part | Repositories | Size |", "| --- | --- | --- |"]
    for tier in sorted(per_tier):
        lines.append(f"| seed: {TIER_NAMES[tier]} | {per_tier[tier][0]} | {human(per_tier[tier][1])} |")
    for depth in sorted(per_depth):
        lines.append(f"| references, depth {depth} (known from earlier runs) | {per_depth[depth][0]} | {human(per_depth[depth][1])} |")
    total = sum(v[1] for v in per_tier.values()) + sum(v[1] for v in per_depth.values())
    lines += ["", f"Total: {human(total)}; budget: {budget_text(cfg)}.",
              f"References are followed {cfg['reference_depth'] or 'without a limit on'} level(s) from the seed. They are found by scanning "
              "mirrored repositories, so they appear here once a run has scanned them.",
              f"GitHub API calls: {eng.gh.calls}."]
    largest = sorted(((int(size or 0), rid) for rid, (_tier, size, _reasons) in seed.items()), reverse=True)[:25]
    lines += ["", "## Largest in the seed", "", *[f"- {rid}: {human(size * 1024)}" for size, rid in largest]]
    text = "\n".join(lines) + "\n"
    (Path(cfg["state_dir"]) / "dry-run.md").write_text(text, encoding="utf-8")
    print(text)
    return 0


# --- Queries (D7) -------------------------------------------------------------------------------------------
def query(cfg: dict, what: str, arg: str | None) -> int:
    state = State(Path(cfg["state_dir"]) / "state.sqlite3", readonly=True)
    rid = state.resolve_alias(arg.lower()) if arg else None
    if what == "why":
        for _hop in range(64):
            row = state.repo(rid)
            if row is None:
                print(f"{rid}: not in the mirror")
                return 1
            reasons = state.q("SELECT kind, via, depth FROM reasons WHERE repo = ? ORDER BY depth, kind", (rid,))
            print(f"{rid} [{row['status']}, tier {TIER_NAMES.get(row['tier'])}, depth {row['depth']}]")
            for r in reasons:
                print(f"  {r['kind']} by {r['via']} (depth {r['depth']})")
            parent = next((r["via"] for r in reasons if r["kind"] == "referenced" and r["depth"] == row["depth"]), None)
            if not parent:
                return 0
            rid = parent
            print("  ↑")
        return 0
    if what == "dependents":
        for r in state.q("SELECT src FROM edges WHERE dst = ? ORDER BY src", (rid,)):
            print(r["src"])
        return 0
    if what == "status":
        sql = "SELECT id, status, last_error FROM repos" + (" WHERE status = ?" if arg else "") + " ORDER BY status, id"
        for r in state.q(sql, (arg,) if arg else ()):
            print(f"{r['status']:<15} {r['id']}" + (f"  ({r['last_error']})" if r["last_error"] else ""))
        return 0
    if what == "gitconfig":
        print(gitconfig_lines(cfg, state), end="")
        return 0
    return 2


# --- Self-test ------------------------------------------------------------------------------------------------
def self_test() -> int:
    bad = 0

    def check(label, got, want):
        nonlocal bad
        if got != want:
            bad += 1
            print(f"BAD  {label}: got {got!r}, want {want!r}")
        else:
            print(f"ok   {label}")

    check("github https", parse_url("https://github.com/Owner/Repo.git"), "github.com/owner/repo")
    check("github ssh", parse_url("git@github.com:owner/repo.git"), "github.com/owner/repo")
    check("github blob link", find_urls("see https://github.com/a/b/blob/main/x.md."), {"github.com/a/b"})
    check("github reserved", find_urls("https://github.com/features/actions https://github.com/sponsors/x"), set())
    check("raw host", parse_url("https://raw.githubusercontent.com/o/r/main/f"), "github.com/o/r")
    check("doc link on other host ignored", find_urls("https://example.org/docs/intro"), set())
    check("other host .git kept", find_urls("https://git.kernel.org/team/tool.git"), {"git.kernel.org/team/tool"})
    check("other host in git context", parse_url("https://git.kernel.org/team/tool", git_context=True), "git.kernel.org/team/tool")
    check("bare forge path", find_urls("Based on github.com/o/r, see (www.github.com/a/b)."), {"github.com/o/r", "github.com/a/b"})
    check("bare path inside a URL counts once", find_urls("https://proxy.io/github.com/o/r"), set())
    check("api and archive URLs", find_urls("https://api.github.com/repos/o/r/releases https://codeload.github.com/a/b/zip/main"),
          {"github.com/o/r", "github.com/a/b"})
    check("nested gitlab group", find_urls("https://gitlab.com/g/sub/proj https://gitlab.com/a/b/-/tree/main https://gitlab.com/c/d/blob/x/y.md"),
          {"gitlab.com/g/sub/proj", "gitlab.com/a/b", "gitlab.com/c/d"})
    check("LAN and example hosts refused", find_urls("https://192.0.2.1/a/b.git https://git.lan/a/b.git https://git.example.com/a/b.git"), set())
    check("impossible github owner", find_urls("https://github.com/$owner/x https://github.com/a.b/x"), set())
    check("sentence dot", find_urls("Fork of https://github.com/o/r."), {"github.com/o/r"})
    check("shorthand", parse_spec("github:o/r#v1"), "github.com/o/r")
    check("npm user/repo", parse_spec("o/r"), "github.com/o/r")
    check("npm semver", parse_spec("^1.2.3"), None)
    check("scoped npm name", parse_spec("@scope/pkg"), None)
    check("escape plain", escape_segment("Repo-Name"), "repo-name")
    check("escape dot-leading", escape_segment(".github").startswith("github-"), True)
    check("escape .git suffix", escape_segment("x.git").startswith("x-git-"), True)
    check("escape reserved", escape_segment("tree").startswith("tree-"), True)
    check("escape double special", escape_segment("a__b").startswith("a-b-"), True)
    check("escape distinct", escape_segment("a__b") != escape_segment("a..b"), True)
    check("path", gitlab_path("mirror", "github.com/o/r"), "mirror/github.com/o/r")
    r, p = set(), set()
    parse_package_json(json.dumps({"dependencies": {"left-pad": "^1", "x": "github:o/x", "y": "file:../y", "z": "npm:@s/z@^2"},
                                   "devDependencies": {"@types/node": "^20"}}), r, p)
    check("package.json repos", r, {"github.com/o/x"})
    check("package.json pkgs", p, {("NPM", "left-pad"), ("NPM", "@types/node"), ("NPM", "@s/z")})
    r, p = set(), set()
    parse_requirements("requests>=2\n# c\n-r other.txt\ngit+https://github.com/o/p.git@v1#egg=p\nFoo_Bar==1 ; python_version<'3'\n", r, p)
    check("requirements", (r, p), ({"github.com/o/p"}, {("PYPI", "requests"), ("PYPI", "foo-bar")}))
    r, p = set(), set()
    parse_go_mod("module x\n\nrequire (\n\tgithub.com/A/B v1.0.0\n\tgolang.org/x/net v0.1.0 // indirect\n)\nrequire gitlab.com/g/h v1\n"
                 "replace example.com/a => github.com/c/d v1\n", r, p)
    check("go.mod repos", r, {"github.com/a/b", "gitlab.com/g/h", "github.com/c/d"})
    check("go.mod pkgs", p, {("GO", "golang.org/x/net")})
    r, p = set(), set()
    parse_cargo_toml('[dependencies]\nserde = "1"\nfoo = { git = "https://github.com/o/foo" }\nbar = { path = "../bar" }\n'
                     'baz = { package = "real-baz", version = "1" }\n[target.\'cfg(unix)\'.dependencies]\nlibc = "0.2"\n', r, p)
    check("cargo", (r, p), ({"github.com/o/foo"}, {("CARGO", "serde"), ("CARGO", "real-baz"), ("CARGO", "libc")}))
    r, p = set(), set()
    parse_gemfile("source 'https://rubygems.org'\ngem 'rails', '~> 7'\ngem 'x', github: 'o/x'\ngem 'y', path: '../y'\n", r, p)
    check("gemfile", (r, p), ({"github.com/o/x"}, {("RUBYGEMS", "rails")}))
    r, p = set(), set()
    parse_actions("steps:\n  - uses: actions/checkout@v4\n  - uses: ./local\n  - uses: o/r/sub/path@sha\n  - uses: docker://alpine\n", r, p)
    check("actions", r, {"github.com/actions/checkout", "github.com/o/r"})
    r, p = set(), set()
    parse_gitmodules('[submodule "a"]\n\tpath = a\n\turl = ../sibling.git\n[submodule "b"]\n\turl = git@gitlab.com:g/b.git\n',
                     r, p, "https://github.com/o/main")
    check("gitmodules", r, {"github.com/o/sibling", "gitlab.com/g/b"})
    r, p = set(), set()
    parse_nuget('<ItemGroup><PackageReference Include="Newtonsoft.Json" Version="13" /></ItemGroup>', r, p)
    check("nuget", p, {("NUGET", "newtonsoft.json")})
    r, p = set(), set()
    parse_pom("<dependency><groupId>org.x</groupId><artifactId>y</artifactId></dependency>", r, p)
    check("maven", p, {("MAVEN", "org.x:y")})
    r, p = set(), set()
    parse_swift_resolved(json.dumps({"pins": [{"location": "https://github.com/apple/swift-nio.git"}]}), r, p)
    check("swift", r, {"github.com/apple/swift-nio"})
    r, p = set(), set()
    go_imports('package x\n\nimport "fmt"\nimport (\n\t"os"\n\tnh "golang.org/x/net/http2"\n\t"github.com/o/r/pkg"\n)\n', r, p)
    check("go imports", (r, p), ({"github.com/o/r"}, {("GO", "golang.org/x/net/http2")}))
    check("python imports", python_imports("import os, yaml\nfrom requests.adapters import X\n  import numpy as np\nfrom . import y\nimport urllib2\n"),
          {"yaml", "requests", "numpy"})
    p = set()
    js_imports("import a from 'left-pad/x'\nconst b = require('@s/pkg/sub')\nimport './local'\nimport fs from 'node:fs'\nrequire('path')\n", p)
    check("javascript imports", p, {("NPM", "left-pad"), ("NPM", "@s/pkg")})
    r, p = set(), set()
    parse_ansible_requirements("---\ncollections:\n  - name: community.general\n    version: 1.2.3\n  - ansible.posix\n"
                               "roles:\n  - src: geerlingguy.docker\n  - name: https://github.com/o/r\n", r, p)
    check("ansible requirements", p, {("GALAXY", "community.general"), ("GALAXY", "ansible.posix"), ("GALAXY-ROLE", "geerlingguy.docker")})
    r, p = set(), set()
    parse_ansible_requirements('namespace: a\nname: b.c\ndependencies:\n  community.proxmox: ">=2.0.0"\nrepository: x.y\n', r, p)
    check("galaxy.yml dependencies", p, {("GALAXY", "community.proxmox")})
    check("parser by path", manifest_parser(".github/workflows/ci.yml"), parse_actions)
    check("parser requirements-dev", manifest_parser("requirements-dev.txt"), parse_requirements)
    check("no parser for README", manifest_parser("README.md"), None)
    status, headers, body = GitHub._split(  # pylint: disable=protected-access
        "HTTP/2.0 200 OK\r\nX-Ratelimit-Remaining: 42\r\n\r\n[1]")
    check("gh --include split", (status, headers.get("x-ratelimit-remaining"), body), (200, "42", [1]))
    if shutil.which("git"):
        bad += git_round_trip(check)
    else:
        print("skip git round trip (no git)")
    print("self-test " + ("FAILED" if bad else "passed"))
    return 1 if bad else 0


class _FakeGitLab:
    """Stands in for GitLab in the round trip: projects are bare repositories in a directory."""
    token = "t"
    base = "fake"

    def __init__(self, root: Path):
        self.root = root
        self.projects: dict[str, int] = {}

    def project(self, path: str):
        return {"id": self.projects[path], "statistics": {}} if path in self.projects else None

    def group(self, *_args) -> int:
        return 1

    def create_project(self, path: str, _ns: int, _desc: str) -> dict:
        self.projects[path] = len(self.projects) + 1
        subprocess.run(["git", "init", "-q", "--bare", str(self.root / f"{path}.git")], check=True)
        return {"id": self.projects[path]}

    def call(self, *_args, **_kwargs):
        return 200, []


def git_round_trip(check) -> int:
    """M1/M3 end to end on local repositories: a branch deleted upstream stays, a force-pushed branch and
    a moved tag keep their old tips as mirror-backup/ tags, an unchanged repository pushes nothing, and
    the references in the tree are found (D2)."""
    global upstream_url  # pylint: disable=global-statement
    before_bad = 0
    real_upstream = upstream_url
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=tmp, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@invalid", GIT_TERMINAL_PROMPT="0")

        def sh(*args, cwd=None):
            return subprocess.run(list(args), cwd=cwd, env=env, check=True, capture_output=True, text=True).stdout

        work = root / "wt"
        sh("git", "init", "-q", "-b", "main", str(work))
        (work / "README.md").write_text("Uses https://github.com/acme/lib and https://example.org/docs\n", encoding="utf-8")
        (work / "go.mod").write_text("module x\n\nrequire github.com/acme/dep v1.0.0\n", encoding="utf-8")
        (work / "pyproject.toml").write_text('[project]\ndependencies = 3\n', encoding="utf-8")
        (work / "own.py").write_text("import own\nimport thirdparty\n", encoding="utf-8")
        (work / ".github" / "workflows").mkdir(parents=True)
        (work / ".github" / "workflows" / "ci.yml").write_text("steps:\n  - uses: acme/only-in-ci@v1\n", encoding="utf-8")
        with open(os.fsencode(work) + b"/caf\xe9.txt", "wb") as handle:
            handle.write(b"github.com/acme/latin1\n")
        sh("git", "add", "-A", cwd=work)
        sh("git", "commit", "-qm", "one", cwd=work)
        sh("git", "branch", "feature", cwd=work)
        sh("git", "tag", "v1", cwd=work)
        sh("git", "clone", "-q", "--bare", str(work), str(root / "upstream.git"))
        (root / "gitlab").mkdir()
        (root / "state").mkdir()
        for name in ("github-token", "gitlab-token"):
            (root / name).write_text("unused", encoding="utf-8")
        cfg = dict(DEFAULTS, gitlab_url=f"file://{root / 'gitlab'}", state_dir=str(root / "state"), storage_path=tmp, lfs=False,
                   attempts=1, github_token_file=str(root / "github-token"), gitlab_token_file=str(root / "gitlab-token"),
                   budget_gb=0, free_reserve_percent=0)

        def local_upstream(_rid: str) -> str:
            return str(root / "upstream.git")
        upstream_url = local_upstream
        try:
            eng = Engine(cfg)
            eng.gl = _FakeGitLab(root / "gitlab")
            eng.github_meta = lambda _rid: (200, {"full_name": "acme/app", "default_branch": "main", "private": False, "size": 1})
            eng.git_env = lambda: env
            asked = []
            eng.deps.resolve = lambda system, name: asked.append((system, name)) or ""
            rid = "github.com/acme/app"
            eng.state.add_repo(rid, TIER_OWNED, 0)
            first = eng.mirror_one(rid)
            eng.record(first, [])
            check("round trip: first run adds", (first.status, first.added), ("current", True))
            check("round trip: references found, workflows left out", first.refs,
                  {"github.com/acme/lib", "github.com/acme/dep", "github.com/acme/latin1"})
            check("round trip: only the third-party import is looked up", asked, [("PYPI", "thirdparty")])
            sh("git", "commit", "-q", "--amend", "-m", "rewritten", cwd=work)
            sh("git", "tag", "-f", "v1", cwd=work)
            sh("git", "push", "-q", "--force", str(root / "upstream.git"), "main", "refs/tags/v1", cwd=work)
            sh("git", "push", "-q", str(root / "upstream.git"), "--delete", "feature", cwd=work)
            sh("git", "push", "-q", str(root / "upstream.git"), "main:refs/heads/topic", cwd=work)
            second = eng.mirror_one(rid)
            eng.record(second, [])
            refs = sh("git", "for-each-ref", "--format=%(refname)", cwd=root / "gitlab" / "mirror/github.com/acme/app.git").split()
            check("round trip: second run updates", (second.status, second.changed), ("current", True))
            check("round trip: deleted branch kept", "refs/heads/feature" in refs, True)
            check("round trip: overwritten main kept", any(r.startswith("refs/tags/mirror-backup/") and r.endswith("/heads/main") for r in refs), True)
            check("round trip: moved tag kept", any(r.startswith("refs/tags/mirror-backup/") and r.endswith("/tags/v1") for r in refs), True)
            third = eng.mirror_one(rid)
            check("round trip: third run unchanged", (third.status, third.changed), ("current", False))
            child = eng.state.repo("github.com/acme/lib")
            check("round trip: reference queued as a dependency of owned", (child["tier"], child["depth"]), (TIER_OWNED_DEP, 1))
            check("round trip: a reference is mirrored, not followed", (eng.follows(0), eng.follows(1)), (True, False))
            sh("git", "push", "-q", str(root / "upstream.git"), "--delete", "topic", cwd=work)
            sh("git", "push", "-q", str(root / "upstream.git"), "main:refs/heads/topic/a", cwd=work)
            fourth = eng.mirror_one(rid)
            refs = sh("git", "for-each-ref", "--format=%(refname)", cwd=root / "gitlab" / "mirror/github.com/acme/app.git").split()
            check("round trip: a branch replaced by a directory of branches", (fourth.status, "refs/heads/topic/a" in refs,
                  any(r.startswith("refs/tags/mirror-backup/") and r.endswith("/heads/topic") for r in refs)), ("current", True, True))
            eng.github_meta = lambda _rid: (403, {"message": "the organization forbids fine-grained tokens"})
            eng.state.add_repo("github.com/acme/guarded", TIER_STARRED, 0)
            guarded = eng.mirror_one("github.com/acme/guarded")
            check("round trip: a repository the API refuses is cloned all the same", (guarded.status, guarded.added), ("current", True))
            eng.github_meta = lambda _rid: (403, {"message": "Repository access blocked", "block": {"reason": "tos"}})
            check("round trip: a blocked repository is gone", eng.mirror_one("github.com/acme/blocked").status, "upstream-gone")
        except (RuntimeError, OSError, subprocess.CalledProcessError) as err:
            check("round trip ran", str(err), "")
            before_bad += 1
        finally:
            upstream_url = real_upstream
    return before_bad


# --- Entry -----------------------------------------------------------------------------------------------------
@contextlib.contextmanager
def run_lock(state_dir: Path):
    """W2: one run at a time. A second run exits EX_TEMPFAIL (the unit treats it as success)."""
    state_dir.mkdir(parents=True, exist_ok=True)
    with open(state_dir / "run.lock", "w", encoding="utf-8") as handle:
        try:
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("another gitlab-mirror-sync run holds the lock; not starting a second one")
            sys.exit(EX_TEMPFAIL)
        yield


def main(argv: list[str]) -> int:
    if not argv or argv[0] in ("-h", "--help", "help"):
        print(__doc__)
        return 0
    cmd, rest = argv[0], argv[1:]
    if cmd == "unit":
        instance = rest[0] if rest else ""
        if instance.startswith("repo="):
            cmd, rest = "repo", [instance[5:]]
        elif instance in ("run", "dry-run"):
            cmd, rest = instance, []
        else:
            print(f"unknown unit instance {instance!r}: run | dry-run | repo=<host/owner/name>", file=sys.stderr)
            return 2
    if cmd == "self-test":
        return self_test()
    cfg = load_config()
    if cmd in ("why", "dependents", "status", "gitconfig"):
        return query(cfg, cmd, rest[0] if rest else None)
    if cmd == "dry-run":
        return dry_run(cfg)
    if cmd in ("run", "repo"):
        if cmd == "repo" and (not rest or rest[0].count("/") < 2):
            print("repo needs host/owner/name, e.g. github.com/owner/name", file=sys.stderr)
            return 2
        with run_lock(Path(cfg["state_dir"])):
            return Engine(cfg).run(only=rest[0] if cmd == "repo" else None)
    print(f"unknown command {cmd!r}; see --help", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
