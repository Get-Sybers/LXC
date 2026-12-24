"""gitlab-mirror-sync: keep a GitLab CE copy of every repository a GitHub account depends on.

Baked into the gitlab-mirror template by get_sybers.lxc.lxc_gitlab_mirror (tasks/bake.yml) and run by
the gitlab-mirror-sync@.service units the role installs. Standard library only (Python 3.11+), plus the
`gh` and `git` commands the template carries.

It decides what is mirrored and when; GitLab does the mirroring. For each repository that is new or has
changed it asks gitlab-mirror-fetch.service, which runs inside GitLab, to fetch it: GitLab reads from the
upstream straight into the project, with the code of its own importers. No repository passes through this
program, and nothing is ever pushed anywhere.

The pool, looked up again by every run:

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

The web of repositories. Every name goes into one web before anything is fetched for it, and the web is
what feeds the queue. GitHub is asked about the names, fifty to a request: a repository stands in the web
once, under the name it goes by, however many texts name it and whatever they call it, and its old names
are links to it. Of a fork the web notes what it is a fork of. That decides nothing: a fork is mirrored when
it is in the pool like any other repository, and brings in neither its original nor other forks.

What is new is found by asking GitHub when each repository was last pushed to. Only what moved is fetched,
and what turns out to name something new brings that in with it. GitHub is always asked with the token,
and git at requests_per_minute.

Each repository becomes a private GitLab project at mirror/<host>/<owner>/<name> with every branch,
every tag and the full history. Nothing is ever removed or pruned: an overwritten branch or tag tip is
kept as a tag under mirror-backup/<UTC time>/, and a repository that disappears upstream stays where
it is with its status recorded.

Commands (`gitlab-mirror-sync <command>`):

  run                 the weekly run: look what is new, have it fetched, report (takes the lock)
  dry-run             list the seed per tier with sizes, and what a run would do; fetches nothing
  repo <id>           fetch and look into one repository now (host/owner/name), then what it names
  changes [<day>]     what came in, moved or failed since a day (YYYY-MM-DD, UTC; else since the last run began)
  why <id>            why a repository is in the mirror (D7, upwards)
  dependents <id>     what names a repository (D7, downwards)
  forks [<id>]        the forks in the pool (or those of one repository), and whether the mirror has the original
  tiers               how far each tier is, in the order they are fetched
  status [<status>]   repositories by status
  gitconfig           the url.insteadOf lines that point a git client at the mirror
  check               whether GitLab's fetch service answers, and this GitLab has what it needs
  unit <instance>     the systemd template unit's entry: run | dry-run | repo=<id>
  self-test           the offline unit tests

Configuration: /etc/gitlab-mirror/config.json (written by the role's server entry point). The GitHub
and GitLab tokens are read from $CREDENTIALS_DIRECTORY (systemd LoadCredential=) or, for a run by
hand as root, from the files the configuration names. Tokens never appear in an argument list, a URL
or a log line: gh receives its own through GH_TOKEN, and git the bot's through GIT_CONFIG_* variables.
"""
from __future__ import annotations

import base64
import contextlib
import dataclasses
import datetime as dt
import fcntl
import fnmatch
import functools
import hashlib
import heapq
import http.client
import json
import os
import re
import shutil
import socket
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
from collections.abc import Callable, Iterable
from concurrent.futures import FIRST_COMPLETED, Future, ThreadPoolExecutor, wait
from pathlib import Path

CONFIG_PATH = Path(os.environ.get("GITLAB_MIRROR_CONFIG", "/etc/gitlab-mirror/config.json"))
EX_TEMPFAIL = 75

# --- Tiers (ST3): the order repositories are fetched in, and a full disk leaves them out in, last first ---
TIER_INCLUDE = 0      # the manual include list
TIER_OWNED = 0        # repositories the account owns
TIER_STARRED = 1      # starred by the account
TIER_OWNED_DEP = 2    # named by an owned repository
TIER_FOLLOWED = 3     # owned or starred by an account it follows
TIER_NEEDED = 4       # a dependency of any of these: a submodule, a requirement, an import
TIER_LINKED = 5       # linked to in the text of one
TIER_LISTED = 6       # linked to by long lists only
TIER_NAMES = {0: "owned", 1: "starred", 2: "named by owned", 3: "owned or starred by followed", 4: "dependencies", 5: "links",
              6: "links only long lists have"}
# What one repository is to another that names it, and the tier it gets for that. Of several the best counts.
NAMED = {"needed": TIER_NEEDED, "linked": TIER_LINKED, "listed": TIER_LISTED}

# The counters of a run's report, in its table's order (R3).
REPORT_COUNTS = ("added", "updated", "unchanged", "failed", "gone", "dead", "skipped", "renamed")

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
    "fetch_socket": "/run/gitlab-mirror/fetch.sock",
    "budget_gb": 0,
    "max_repo_gb": 0,
    "size_allow": [],
    "include": [],
    "exclude": [],
    "release_include": [],
    "reference_hosts": [],
    "reference_depth": 1,
    "reference_ignore_sources": [],
    "long_list": 1000,
    "scan_workflows": False,
    "requests_per_minute": 20,
    "concurrency": 2,
    "large_repo_gb": 2,
    "backup_skip_branches": ["dependabot/*", "renovate/*", "pre-commit-ci-update-config"],
    "max_scan_file_kb": 1024,
    "max_manifest_kb": 16384,
    "free_reserve_percent": 15,
    "failing_after_runs": 2,
    "attempts": 3,
    "notify_failure_ratio": 0.05,
    "notify_webhook": "",
    "token_warn_days": 14,
    "deps_dev_url": "https://api.deps.dev/v3",
    "galaxy_url": "https://galaxy.ansible.com",
    "deps_cache_days": 30,
    "lfs": True,
    "lfs_without_token": False,
    "lfs_max_gb": 10,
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
                "raw.github.com": "github.com", "codeload.github.com": "github.com", "ssh.github.com": "github.com",
                "www.gitlab.com": "gitlab.com", "altssh.gitlab.com": "gitlab.com", "www.bitbucket.org": "bitbucket.org",
                "altssh.bitbucket.org": "bitbucket.org", "bitbucket.com": "bitbucket.org", "git.code.sf.net": "sourceforge.net"}
# First path segments of a forge that are site pages, not accounts.
GITLAB_PAGES = {"-", "admin", "api", "assets", "dashboard", "explore", "groups", "help", "import", "jwt", "oauth", "profile",
                "projects", "public", "search", "snippets", "unsubscribes", "uploads", "users"}
GITHUB_PAGES = {
    "about", "account", "apps", "blog", "codespaces", "collections", "contact", "customer-stories", "enterprise",
    "events", "explore", "features", "issues", "join", "login", "logout", "marketplace", "new", "notifications",
    "orgs", "organizations", "pricing", "pulls", "readme", "search", "security", "settings", "site", "sponsors",
    "topics", "trending", "users", "watching", "stars", "dashboard", "team", "teams", "copilot", "solutions",
    "resources", "premium-support", "git-guides", "mobile", "signup", "sessions", "password_reset", "assets",
    "user-attachments", "advisories", "github-copilot", "edu", "nonprofit", "open-source", "partners", "newsroom", "gist",
}
PAGES = {**dict.fromkeys(NESTED_FORGES, GITLAB_PAGES), "github.com": GITHUB_PAGES,
         "bitbucket.org": {"account", "api", "blog", "dashboard", "product", "repo", "site", "support"}}
# What a SourceForge project has under /p/<project>/ beside its repositories.
SOURCEFORGE_TOOLS = {"_list", "activity", "blog", "bugs", "discussion", "documentation", "donate", "feature-requests", "mailman",
                     "news", "patches", "reviews", "stats", "support-requests", "tickets", "wiki"}
GITHUB_OWNER = re.compile(r"^[a-z0-9][a-z0-9_-]{0,38}$")
GOPKG_VERSION = re.compile(r"\.v\d+(?:-unstable)?$")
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
    """The one name a repository goes by, however a text writes it: host/owner/name, lower-cased. None when it cannot be
    a repository."""
    host = HOST_ALIASES.get(host.lower(), host.lower())
    owner, name = owner.lower(), name.lower()
    if len(name) > 500:
        return None
    # A clone URL ends in .git and a wiki's in .wiki.git; a sentence puts a full stop behind either.
    while name.endswith((".", ".git", ".wiki")):
        name = name.rstrip(".").removesuffix(".git").removesuffix(".wiki")
    if host == "gopkg.in":
        # It hands out what GitHub has: gopkg.in/<owner>/<name>.v3 is github.com/<owner>/<name>.
        host, name = "github.com", GOPKG_VERSION.sub("", name)
    if not owner or not name or owner in (".", "..") or name == "..":
        return None
    if not public_host(host) or owner in PAGES.get(host, ()):
        return None
    if host == "github.com" and not GITHUB_OWNER.match(owner):
        return None
    if host == "sourceforge.net" and (owner == "p" or name in SOURCEFORGE_TOOLS):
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
    if name.endswith("--") and m.string[m.end("name"):m.end("name") + 1] == ">":
        name = name[:-2]    # not part of it: the end of an HTML comment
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
    """A Go module or import path: the repository when the path says which, else a name for the package index."""
    parts = path.strip().split("/")
    rid = None
    if parts[0] in ("github.com", "gitlab.com", "bitbucket.org", "codeberg.org"):
        rid = canonical(*parts[:3]) if len(parts) > 2 else None
    elif parts[0] == "gopkg.in" and len(parts) > 1:
        # gopkg.in/yaml.v3 is github.com/go-yaml/yaml.
        short = GOPKG_VERSION.sub("", parts[1])
        rid = canonical("github.com", f"go-{short}", short) if short != parts[1] else canonical(*parts[:3]) if len(parts) > 2 else None
    elif parts[:2] == ["golang.org", "x"] and len(parts) > 2:
        # The index only knows Go's own host, which names a repository without an owner. These are the same ones.
        rid = canonical("github.com", "golang", parts[2])
    elif parts[:2] == ["google.golang.org", "protobuf"]:
        rid = "github.com/protocolbuffers/protobuf-go"
    elif "." in parts[0].strip("."):
        pkgs.add(("GO", path.strip()))
    if rid:
        repos.add(rid)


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
GO_OWN_MODULE = re.compile(r"""^module\s+"?([^"\s]+)""", re.M)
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
STAMP = "%Y-%m-%dT%H:%M:%SZ"


def now() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime(STAMP)


def ago(**span) -> str:
    """The time that long ago, written as now() and GitHub write it, so that the two compare as text."""
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(**span)).strftime(STAMP)


def printable(text: str) -> str:
    """text with any byte git reported that is not UTF-8 replaced: the journal and the database take UTF-8 only."""
    return text.encode("utf-8", "replace").decode("utf-8")


def without_wiki_links(text: str) -> str:
    """text with the brackets of [[Page]] and [wiki_page:Page] put apart. GitLab reads both as a link to a wiki page and
    looks for the wiki of the project's group. In the free edition groups have none, and it fails instead of making the
    project."""
    return re.sub(r"\[(?=\[|wiki_page:)", "[ ", text)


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


class Throttled(Exception):
    """A git host asked to be left alone for a while."""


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
CREATE TABLE IF NOT EXISTS events (at TEXT, repo TEXT, what TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS events_at ON events (at);
CREATE TABLE IF NOT EXISTS facts (name TEXT PRIMARY KEY, value TEXT);
"""
# Columns of repos that a database written by an earlier release gains when it is opened.
LATER_COLUMNS = (
    "pushed_at",    # the upstream's last push, as GitHub last said
    "pulled_push",  # the push the mirror has; when the two differ there is something to fetch
    "checked_at",   # when GitHub was last asked about it; empty: never
    "description",
    "lfs_missing",  # why the mirror lacks LFS files of it: refused, too-large (and the limit) or failed; empty: it has them all
    "fork_of",      # the repository it is a fork of, for the record; empty: of none that is there. NULL: not asked yet
    "begun",        # what was pushed upstream before this came with the last fetch
    "read_as",      # how what it names was read (NAMES)
)
# How names are read. A release that reads them otherwise says so here: what an earlier one wrote down is put in line, and
# the repositories the mirror has are looked into again (Engine.reread, Engine.read_again).
NAMES = "2"
NO_ANSWER = " (no answer; tried again next run)"


class State:
    def __init__(self, path: Path, readonly: bool = False):
        uri = f"file:{path}?mode=ro" if readonly else f"file:{path}"
        self.db = sqlite3.connect(uri, uri=True, check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        if not readonly:
            self.db.execute("PRAGMA journal_mode=WAL")
            # A commit does not wait for the disk: what a power cut can lose is the last moments, never the
            # database, and the next run finds the same things to do again.
            self.db.execute("PRAGMA synchronous=NORMAL")
            self.db.executescript(SCHEMA)
            known = {column["name"] for column in self.db.execute("PRAGMA table_info(repos)")}
            for column in LATER_COLUMNS:
                if column not in known:
                    self.db.execute(f"ALTER TABLE repos ADD COLUMN {column} TEXT")
            if "lfs_missing" not in known:
                # An earlier release only said so in a warning.
                self.db.execute("UPDATE repos SET lfs_missing = CASE WHEN last_error LIKE '%Forbidden%' THEN 'refused' ELSE 'failed' END "
                                "WHERE last_ok IS NOT NULL AND last_error LIKE '%LFS%'")

    @contextlib.contextmanager
    def transaction(self):
        """Everything written inside becomes one commit; inside another, a part of that one."""
        with self.lock:
            if self.db.in_transaction:
                yield
                return
            self.db.execute("BEGIN")
            try:
                yield
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
            self.db.execute("COMMIT")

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
            self.x("UPDATE repos SET tier = ?, depth = MIN(depth, ?) WHERE id = ?", (tier, depth, rid))
        elif depth < existing["depth"]:
            self.x("UPDATE repos SET depth = ? WHERE id = ?", (depth, rid))
        return False

    def reason(self, rid: str, kind: str, via: str, depth: int) -> None:
        self.x("INSERT INTO reasons (repo, kind, via, depth, last_seen) VALUES (?, ?, ?, ?, ?) "
               "ON CONFLICT (repo, kind, via) DO UPDATE SET last_seen = excluded.last_seen, depth = MIN(depth, excluded.depth)",
               (rid, kind, via, depth, now()))

    def forget(self, rid: str) -> None:
        """Take out what was never a repository."""
        for table, column in (("repos", "id"), ("reasons", "repo"), ("edges", "dst")):
            self.x(f"DELETE FROM {table} WHERE {column} = ?", (rid,))

    def update(self, rid: str, **cols) -> None:
        if cols:
            sets = ", ".join(f"{k} = ?" for k in cols)
            self.x(f"UPDATE repos SET {sets} WHERE id = ?", (*cols.values(), rid))

    def stored_total(self) -> int:
        return int(self.q("SELECT COALESCE(SUM(stored_bytes), 0) AS n FROM repos WHERE project_id IS NOT NULL")[0]["n"])

    def fact(self, name: str) -> str:
        rows = self.q("SELECT value FROM facts WHERE name = ?", (name,))
        return rows[0]["value"] if rows else ""

    def set_fact(self, name: str, value: str) -> None:
        self.x("INSERT OR REPLACE INTO facts (name, value) VALUES (?, ?)", (name, value))


# --- GitHub through the gh CLI (A1, A3) ---------------------------------------------------------------
class GitHub:
    """Every GitHub API call goes through `gh api`, with the token, one a second at most, and after a query about many
    repositories none for as long as GitHub took to answer it. The rate limit headers of each answer are read: below the
    floor every call waits until the window resets, and a secondary limit's Retry-After is honoured."""

    # The token's limit is the account's own, shared with whatever else it does: this much an hour is left to that.
    FLOOR = 1000
    PER_MINUTE = 60
    # Repositories asked about in one GraphQL request, which costs one point of 5,000 an hour whatever their number.
    BATCH = 100
    # New names in one, of which more is asked: GitHub gives a query up after ten seconds, and a hundred of these take that.
    NEW = 50

    def __init__(self, token: str, config_dir: Path):
        self.pace = Pace(self.PER_MINUTE)
        self.env = dict(os.environ, GH_TOKEN=token, GH_HOST="github.com", GH_PROMPT_DISABLED="1", NO_COLOR="1",
                        GH_NO_UPDATE_NOTIFIER="1", GH_CONFIG_DIR=str(config_dir))
        self.lock = threading.Lock()
        self.calls = 0
        self.token_expiry = ""

    def api(self, path: str, data: dict | None = None, server_errors: int = 10) -> tuple[int, dict, object]:
        """(status, headers, body) of one request; a server error is returned after that many tries."""
        command = ["gh", "api", "--include", "-H", "Accept: application/vnd.github+json", path]
        if data is not None:
            command += ["--input", "-"]
        for attempt in range(10):
            self.pace.turn()
            try:
                proc = subprocess.run(command, input=json.dumps(data) if data is not None else None, env=self.env, capture_output=True,
                                      encoding="utf-8", errors="replace", check=False, timeout=180)
                (status, headers, body), said = self._split(proc.stdout), proc.stderr.strip()[:300]
            except subprocess.TimeoutExpired:
                status, headers, body, said = 0, {}, None, "no answer within three minutes"
            with self.lock:
                self.calls += 1
            if status >= 500 and attempt + 1 >= server_errors:
                return status, headers, body
            if status == 0 or status >= 500:
                # An outage at GitHub or on the way there: waited out for most of an hour, as the next run is a week away.
                if attempt < 9:
                    time.sleep(min(10 * 2 ** attempt, 600))
                    continue
                raise RunError(f"gh api {path} gave no answer: {said}")
            if status == 401:
                raise RunError("GitHub rejected the token (HTTP 401); renew it in the vaulted secrets file and re-run the server entry point")
            retry_after = int(headers.get("retry-after", "0") or 0)
            remaining = headers.get("x-ratelimit-remaining")
            limited = status in (403, 429) and (retry_after or remaining == "0")
            if limited:
                self._hold(headers, retry_after, attempt)
                continue
            if remaining is not None and int(remaining) < self.FLOOR:
                self._hold(headers, 0, attempt)
            if "github-authentication-token-expiration" in headers:
                self.token_expiry = headers["github-authentication-token-expiration"]
            return status, headers, body
        raise RunError(f"gh api {path}: still rate limited after ten waits")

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

    def _hold(self, headers: dict, retry_after: int, attempt: int) -> None:
        """Keep every call back until GitHub's limit has passed."""
        if retry_after:
            delay = retry_after
        else:
            reset = int(headers.get("x-ratelimit-reset", "0") or 0)
            delay = max(reset - int(time.time()), 0) + 5 if reset else 60 * (attempt + 1)
        log(f"github: close to the rate limit, waiting {delay}s")
        self.pace.pause(min(delay, 3700))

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

    def lookup(self, ids: list[str], fields: str) -> dict[str, dict | None]:
        """What GitHub knows of each repository, by GraphQL. None: it knows none of that name. One that is left out
        could not be read (an organisation that refuses the token, a query that took too long)."""
        found: dict[str, dict | None] = {}
        for start in range(0, len(ids), self.BATCH):
            found |= self._lookup(ids[start:start + self.BATCH], fields)
        return found

    def _lookup(self, ids: list[str], fields: str) -> dict[str, dict | None]:
        asked = " ".join(f"r{n}:repository(owner:{json.dumps(rid.split('/')[1])},name:{json.dumps(rid.split('/', 2)[2])}){{{fields}}}"
                         for n, rid in enumerate(ids))
        started = time.monotonic()
        status, _headers, body = self.api("graphql", {"query": f"query{{{asked}}}"}, server_errors=2)
        # It worked on that for as long as it took to answer, and gets the same time without a question.
        self.pace.pause(min(time.monotonic() - started, 30))
        answer = body if isinstance(body, dict) else {}
        data = answer.get("data")
        if status != 200 or not isinstance(data, dict):
            if len(ids) == 1:
                return {}
            # GitHub gives a query up when it takes too long: ask for half as many at a time.
            half = len(ids) // 2
            return self._lookup(ids[:half], fields) | self._lookup(ids[half:], fields)
        unknown = {error["path"][0] for error in answer.get("errors") or [] if error.get("type") == "NOT_FOUND" and error.get("path")}
        return {rid: data.get(f"r{n}") for n, rid in enumerate(ids) if data.get(f"r{n}") or f"r{n}" in unknown}


# --- GitLab REST API (A5) ------------------------------------------------------------------------------
class GitLab:
    # How often, and every how many seconds, to look whether a project has arrived where it was sent.
    LOOKS, LOOK_EVERY = 90, 2

    def __init__(self, url: str, token: str, ca_file: str):
        self.base = url.rstrip("/") + "/api/v4"
        self.token = token
        self.ctx = ssl.create_default_context(cafile=ca_file or None)

    def call(self, method: str, path: str, data: dict | None = None, ok=(200, 201, 202, 204)):
        body = json.dumps(data).encode() if data is not None else None
        req = urllib.request.Request(self.base + path, data=body, method=method,
                                     headers={"PRIVATE-TOKEN": self.token, "Content-Type": "application/json"})
        for attempt in range(9):
            try:
                with urllib.request.urlopen(req, context=self.ctx, timeout=120) as resp:
                    raw = resp.read()
                    return resp.status, (_json(raw.decode()) if raw else None)
            except urllib.error.HTTPError as err:
                raw = err.read().decode(errors="replace")
                if err.code == 401:
                    raise RunError("GitLab rejected the bot token (HTTP 401); re-run the role's server entry point to issue a new one") from err
                if err.code in (429, 502, 503, 504) and attempt < 8:
                    time.sleep(int(err.headers.get("Retry-After", "0") or 0) or min(5 * 2 ** attempt, 300))
                    continue
                if err.code in ok:
                    return err.code, _json(raw)
                return err.code, _json(raw) or {"message": raw[:300]}
            except (OSError, http.client.HTTPException) as err:
                if attempt == 8:
                    raise RunError(f"GitLab at {self.base} is unreachable: {err}") from err
                time.sleep(min(5 * 2 ** attempt, 300))
        raise RunError(f"GitLab {method} {path} kept failing")

    @staticmethod
    def enc(path: str) -> str:
        return urllib.parse.quote(path, safe="")

    def group(self, full_path: str, cache: dict, lock: threading.Lock) -> int:
        with lock:
            if full_path in cache:
                return cache[full_path]
            status, body = self.call("GET", f"/groups/{self.enc(full_path)}?with_projects=false")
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
                said = body
                status, body = self.call("GET", f"/groups/{self.enc(full_path)}?with_projects=false")
                if status != 200:
                    raise RuntimeError(f"cannot create the group {full_path}: {said}")
            cache[full_path] = body["id"]
            return body["id"]

    def project(self, path: str):
        """The project at path, or None when there is none. Any other answer is a failure, never 'none'."""
        status, body = self.call("GET", f"/projects/{self.enc(path)}?statistics=true")
        if status not in (200, 404):
            raise RuntimeError(f"GitLab answered HTTP {status} about the project {path}: {body}")
        # Asked for the path of a project that has moved, GitLab answers with that project. It is not the one at path.
        return body if status == 200 and body["path_with_namespace"].lower() == path.lower() else None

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

    def move_project(self, project_id: int, path: str, namespace_id: int, description: str) -> None:
        """Move a project to another path, with everything that is in it. GitLab redirects the old path."""
        leaf = path.rsplit("/", 1)[1]
        status, body = self.call("GET", f"/projects/{project_id}")
        if status == 200 and body["namespace"]["id"] != namespace_id:
            status, body = self.call("PUT", f"/projects/{project_id}/transfer", {"namespace": namespace_id})
            # That was the order; GitLab carries it out in the background.
            for _look in range(self.LOOKS):
                if status != 200 or body["namespace"]["id"] == namespace_id:
                    break
                time.sleep(self.LOOK_EVERY)
                status, body = self.call("GET", f"/projects/{project_id}")
        if status == 200 and body["namespace"]["id"] == namespace_id:
            status, body = self.call("PUT", f"/projects/{project_id}", {"name": leaf, "path": leaf, "description": description[:2000]})
        if status != 200 or body["path_with_namespace"] != path:
            raise RuntimeError(f"cannot move the GitLab project {project_id} to {path}: HTTP {status} {body}"[:600])


# --- Package resolution: deps.dev and Ansible Galaxy (D3) ---------------------------------------------
class DepsDev:
    SYSTEMS = ("NPM", "PYPI", "GO", "CARGO", "MAVEN", "NUGET", "RUBYGEMS", "GALAXY", "GALAXY-ROLE")
    WORKERS = 4
    PER_MINUTE = 300

    def __init__(self, base: str, state: State, cache_days: int, galaxy: str = DEFAULTS["galaxy_url"]):
        self.base = base.rstrip("/")
        self.galaxy = galaxy.rstrip("/")
        self.pace = Pace(self.PER_MINUTE)
        self.state = state
        self.cache_days = cache_days
        self.ctx = ssl.create_default_context()

    def _get(self, url: str):
        """The JSON at url, None when the index says there is none. An index that does not answer raises: the
        caller must not record that as 'this package has no repository'."""
        for attempt in range(4):
            self.pace.turn()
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
                    unresolved.add(f"{system.lower()}:{name}" + (NO_ANSWER if repo is None else ""))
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
            # An import path may go deeper than its module: k8s.io/api/core/v1 is in k8s.io/api. What was found out about
            # the path above it is remembered, so that it is not asked about again for each package below it.
            return self._package(system, name) or ("/" in name and self.resolve(system, name.rpartition("/")[0])) or ""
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
        links = {link.get("label"): link.get("url") or "" for link in reversed(detail.get("links") or [])}
        # Of many a package an index only knows the issue tracker or the home page. One on a forge is the repository's.
        return (parse_url(links.get("SOURCE_REPO", ""), git_context=True) or parse_url(links.get("ISSUE_TRACKER", ""))
                or parse_url(links.get("HOMEPAGE", "")) or parse_url(links.get("DOCUMENTATION", "")) or "")


# --- GitLab's own fetch ---------------------------------------------------------------------------------
class GitLabFetch:
    """GitLab reads an upstream repository into a project itself; gitlab-mirror-fetch.service, inside GitLab, is where
    it is asked to. Nothing of a repository passes through this program, and nothing is ever pushed anywhere."""

    def __init__(self, path: str, patience: float = 900):
        self.path = path
        self.patience = patience

    def ask(self, what: str, **details) -> dict:
        """One request and its answer. The service takes a minute to start: it is waited for."""
        give_up = time.monotonic() + self.patience
        while True:
            said = b""
            with contextlib.suppress(FileNotFoundError, ConnectionError):
                with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as line:
                    line.connect(self.path)
                    line.sendall(json.dumps({"do": what, **details}).encode() + b"\n")
                    with line.makefile("rb") as answers:
                        said = answers.readline()
            if said:
                return json.loads(said)
            if time.monotonic() > give_up:
                raise RunError(f"gitlab-mirror-fetch.service does not answer on {self.path}; see journalctl -u gitlab-mirror-fetch")
            time.sleep(min(10, self.patience))


# --- Reading a repository's tip ------------------------------------------------------------------------
def git(args: list[str], cwd: Path | None, env: dict, timeout: int = 3600) -> str:
    # Paths are bytes: one that is not UTF-8 passes through instead of failing the repository.
    proc = subprocess.run(["git", *args], cwd=cwd, env=env, capture_output=True, encoding="utf-8", errors="surrogateescape",
                          check=False, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]}: {proc.stderr.strip()[-600:]}")
    return proc.stdout


def scan_tree(git_dir: Path, env: dict, commit: str, base_url: str, max_text: int, max_manifest: int, workflows: bool = False):
    """What the tree at commit names (D1, D2): the repositories it needs (submodules, manifests, imports), the ones its text
    links to, and the packages it needs. Reads the local copy only.
    GitHub Actions workflows, and what an action.yml uses, are left out unless workflows is set."""
    needed: set[str] = set()
    linked: set[str] = set()
    pkgs: set[tuple[str, str]] = set()
    modules: set[str] = set()
    own_modules: set[str] = set()
    own_go: set[str] = set()
    wanted = []
    for entry in git(["ls-tree", "-r", "-l", "-z", "--full-tree", commit], git_dir, env).split("\0"):
        if not entry or "\t" not in entry:
            continue
        meta, path = entry.split("\t", 1)
        mode, kind, sha, size = meta.split()
        # A file too large to be read was not fetched, and has no size here.
        if kind != "blob" or mode == "120000" or not size.isdigit() or (is_workflow(path) and not workflows):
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
        return needed, linked, pkgs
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
            linked |= find_urls(text)
            if path == ".gitmodules":
                parse_gitmodules(text, needed, pkgs, base_url)
            elif parser:
                if parser is parse_go_mod:
                    own_go.update(GO_OWN_MODULE.findall(text))
                try:
                    parser(text, needed, pkgs)
                except (AttributeError, KeyError, TypeError, ValueError, RecursionError) as err:
                    # A manifest with an unexpected shape loses its package names only; its URLs are in already.
                    log(f"{base_url}: {path} not read as a manifest: {err}")
            elif path.endswith(".py"):
                modules |= python_imports(text)
            elif path.endswith(".go"):
                go_imports(text, needed, pkgs)
            elif path.endswith(JS_SUFFIXES) and "node_modules/" not in path:
                js_imports(text, pkgs)
        cat.stdin.close()
    pkgs |= {("PYPI", PY_IMPORT_NAMES.get(m, re.sub(r"[-_.]+", "-", m).lower())) for m in modules - own_modules}
    # Neither is a Go import of a package of its own: nobody has to be asked where that one is.
    pkgs = {(system, name) for system, name in pkgs
            if system != "GO" or not any(name == own or name.startswith(f"{own}/") for own in own_go)}
    own_repos: set[str] = set()
    for own in own_go:
        go_module(own, own_repos, set())
    return needed - own_repos, linked - (needed - own_repos), pkgs


@dataclasses.dataclass
class Result:
    rid: str
    status: str
    error: str = ""
    canonical: str = ""
    added: bool = False
    changed: bool = False
    needed: set = dataclasses.field(default_factory=set)
    linked: set = dataclasses.field(default_factory=set)
    unresolved: set = dataclasses.field(default_factory=set)
    # The commit that names these. None: it was not looked into; "": not all of them could be looked up.
    scanned_commit: str | None = None
    stored_bytes: int = 0
    pulled_push: str | None = None
    lfs_missing: str = ""
    begun: str = ""
    warning: str = ""


# --- Pace and order ------------------------------------------------------------------------------------
class Pace:
    """A steady rhythm towards one host, whoever asks: turn() returns when the next request may go out."""

    def __init__(self, per_minute: float):
        self.gap = 60 / per_minute if per_minute else 0.0
        self.lock = threading.Lock()
        self.free_at = 0.0

    def turn(self) -> None:
        while True:
            with self.lock:
                left = self.free_at - time.monotonic()
                if left <= 0:
                    self.free_at = time.monotonic() + self.gap
                    return
            time.sleep(min(left, 30))

    def pause(self, seconds: float) -> None:
        with self.lock:
            self.free_at = max(self.free_at, time.monotonic() + seconds)


class Queue:
    """The repositories that are due, the most wanted first. One is in it, or being worked on, only once, and moves up when
    it turns out to be more wanted than it was."""

    def __init__(self):
        self.heap: list[tuple] = []
        self.places: dict[str, tuple | None] = {}    # where each one waits. None: it is being worked on
        self.waiting = 0

    def __len__(self) -> int:
        return self.waiting

    def add(self, order: tuple, rid: str) -> None:
        if rid in self.places and (self.places[rid] is None or self.places[rid] <= order):
            return
        self.waiting += rid not in self.places
        self.places[rid] = order
        heapq.heappush(self.heap, (order, rid))

    def first(self) -> tuple[tuple, str]:
        while self.places.get(self.heap[0][1]) != self.heap[0][0]:
            heapq.heappop(self.heap)    # it has moved up since
        return self.heap[0]

    def pop(self) -> tuple[tuple, str]:
        order, rid = self.first()
        heapq.heappop(self.heap)
        self.places[rid] = None
        self.waiting -= 1
        return order, rid

    def put_back(self, order: tuple, rid: str) -> None:
        self.places[rid] = order
        self.waiting += 1
        heapq.heappush(self.heap, (order, rid))

    def finished(self, rid: str) -> None:
        self.places.pop(rid, None)


# --- The engine ----------------------------------------------------------------------------------------
class Engine:
    # What GitHub is asked about a repository the mirror does not have yet, and about one it has.
    ASK_NEW = "nameWithOwner pushedAt diskUsage isPrivate description isFork parent{nameWithOwner} defaultBranchRef{name}"
    ASK_KNOWN = "nameWithOwner pushedAt"
    THROTTLED = re.compile(r"error: 429|http 429|too many requests|rate limit", re.I)
    LEAVE_ALONE = 900    # seconds a host that says so is not asked for anything
    SETTLED = 10         # minutes after which a push is sure to be in what a fetch brings

    def __init__(self, cfg: dict, dry: bool = False):
        self.cfg = cfg
        self.dry = dry
        self.state_dir = Path(cfg["state_dir"])
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.work = self.state_dir / "work"
        self.state = State(self.state_dir / "state.sqlite3")
        self.gh = GitHub(read_secret("github-token", cfg["github_token_file"]), self.state_dir / "gh")
        self.gl = None if dry else GitLab(cfg["gitlab_url"], read_secret("gitlab-token", cfg["gitlab_token_file"]), cfg["gitlab_ca_file"])
        self.fetcher = GitLabFetch(cfg["fetch_socket"])
        self.deps = DepsDev(cfg["deps_dev_url"], self.state, int(cfg["deps_cache_days"]), cfg["galaxy_url"])
        self.groups: dict[str, int] = {}
        self.group_lock = threading.Lock()
        self.paces: dict[str, Pace] = {}
        self.pace_lock = threading.Lock()
        self.stats = {k: 0 for k in REPORT_COUNTS}
        self.skipped: list[str] = []
        self.failures: list[str] = []
        self.warnings: list[str] = []
        self.unhealthy: list[str] = []
        self.login = ""

    # Seed (S1, S2) ---------------------------------------------------------------------------------
    def seed(self) -> dict[str, dict]:
        """The seed as GitHub lists it now: id -> its tier, the reasons, and what the listing says of it."""
        status, _headers, user = self.gh.api("user")
        if status != 200 or not isinstance(user, dict):
            raise RunError(f"gh api user: HTTP {status}")
        self.login = user["login"]
        seed: dict[str, dict] = {}

        def add(item: dict, tier: int, kind: str, via: str) -> None:
            rid = canonical("github.com", *item["full_name"].split("/", 1))
            if not rid:
                return
            entry = seed.setdefault(rid, {"tier": tier, "reasons": [], "columns": {
                "upstream_kb": item.get("size"), "pushed_at": item.get("pushed_at"), "private": int(bool(item.get("private"))),
                "default_branch": item.get("default_branch"), "description": item.get("description") or ""}})
            if not item.get("fork"):
                entry["columns"]["fork_of"] = ""    # of a fork, a listing does not say what it is a fork of
            entry["tier"] = min(entry["tier"], tier)
            entry["reasons"].append((kind, via))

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
                    self.warn(f"{followed}: {err}")
        return seed

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
            log(f"warning: {text}")

    def store_seed(self, seed: dict[str, dict]) -> None:
        stamp = now()
        with self.state.transaction():
            for row in self.state.q("SELECT id, project_id FROM repos WHERE status = 'excluded'"):
                if not glob_match(row["id"], self.cfg["exclude"]):
                    self.state.update(row["id"], status="current" if row["project_id"] else "pending")
            for rid, entry in seed.items():
                self.state.add_repo(rid, entry["tier"], 0)
                row = self.state.repo(rid)
                columns = dict(entry["columns"], checked_at=stamp)
                if row["status"] in ("renamed", "upstream-gone", "access-lost"):
                    # GitHub lists it: it is back, or its old name was given to another repository.
                    self.state.x("DELETE FROM redirects WHERE alias = ?", (rid,))
                    columns |= {"status": "current" if row["project_id"] else "pending", "renamed_to": None}
                if glob_match(rid, self.cfg["exclude"]):
                    columns["status"] = "excluded"
                self.state.update(rid, **columns)
                for kind, via in entry["reasons"]:
                    self.state.reason(rid, kind, via, 0)
            for pattern in self.cfg["include"]:
                if "*" not in pattern and pattern.count("/") >= 2:
                    rid = self.state.resolve_alias(pattern.lower())
                    self.state.add_repo(rid, TIER_INCLUDE, 0)
                    self.state.reason(rid, "include", "include list", 0)

    # What is new (W1) --------------------------------------------------------------------------------
    def refresh(self) -> list[tuple[tuple, str]]:
        """Ask GitHub what is new, and return everything that is due. The seed's listings say when each of its
        repositories was last pushed to; what the mirror has beyond the seed is asked about a hundred at a time. So a
        change costs a fetch, and no change costs next to nothing."""
        seed = self.seed()
        self.store_seed(seed)
        known = [row["id"] for row in self.state.q(
            "SELECT id FROM repos WHERE id LIKE 'github.com/%' AND last_ok IS NOT NULL AND status NOT IN ('renamed', 'excluded') ORDER BY id")
            if row["id"] not in seed]
        self.ask(known, self.ASK_KNOWN)
        # A push may have come with another default branch. And what a fork is a fork of is asked once.
        rows = [self.state.repo(rid) for rid in known]
        self.ask([row["id"] for row in rows if self.pushed_since(row) or row["fork_of"] is None], self.ASK_NEW)
        self.ask([rid for rid in seed if (row := self.state.repo(rid))["last_ok"] and row["fork_of"] is None], self.ASK_NEW)
        due = self.due()
        log(f"github: {len(seed)} repositories in the seed, {len(known)} others asked about; {len(due)} to fetch")
        return due

    def ask(self, ids: list[str], fields: str) -> list[tuple[tuple, str]]:
        """Ask GitHub about these repositories and enter the answers. Returns what is to be fetched because of them."""
        found = []
        size = GitHub.BATCH if fields == self.ASK_KNOWN else GitHub.NEW
        for start in range(0, len(ids), size):
            chunk = ids[start:start + size]
            found += self.learn(chunk, self.gh.lookup(chunk, fields))
        return found

    def learn(self, ids: list[str], answers: dict[str, dict | None]) -> list[tuple[tuple, str]]:
        with self.state.transaction():
            return [due for rid in ids for due in self._learn(rid, rid in answers, answers.get(rid))]

    def _learn(self, rid: str, answered: bool, item: dict | None) -> list[tuple[tuple, str]]:
        """Enter what GitHub says about one name: the repository is there, goes by another name, or is not there."""
        row = self.state.repo(rid)
        if not answered:
            # Not readable this way (an organisation that refuses the token's kind): the fetch will tell.
            self.state.update(rid, checked_at=now(), fork_of=row["fork_of"] or "", **self.back(row))
            return self.due(rid)
        if item is None:
            self.state.update(rid, checked_at=now())
            return self.record(Result(rid, self.classify_missing(row), error="GitHub knows no repository of that name"))
        columns = {"pushed_at": item.get("pushedAt"), "checked_at": now()}
        if "diskUsage" in item:
            parent = (item.get("parent") or {}).get("nameWithOwner") or ""
            columns |= {"upstream_kb": item.get("diskUsage"), "private": int(bool(item.get("isPrivate"))),
                        "description": item.get("description") or "",
                        "default_branch": (item.get("defaultBranchRef") or {}).get("name"),
                        "fork_of": parent and canonical("github.com", *parent.split("/", 1)) or ""}
        name = canonical("github.com", *item["nameWithOwner"].split("/", 1))
        if name and name != rid:
            self.record(Result(rid, "renamed", canonical=name))
            rid, row = name, self.state.repo(name)
        self.state.update(rid, **columns, **self.back(row))
        return self.due(rid)

    @staticmethod
    def back(row) -> dict:
        """What changes for one that was gone, now that it is there."""
        return {"status": "current" if row["project_id"] else "pending"} if row["status"] in ("upstream-gone", "access-lost") else {}

    def due(self, rid: str = "") -> list[tuple[tuple, str]]:
        """Every repository there is something to do about, or this one if there is, with its place in the order."""
        room = functools.cache(self.room)
        long_ago, lately = ago(days=float(self.cfg["deps_cache_days"])), ago(days=1)
        return [(self.place(row), row["id"])
                for row in self.state.q("SELECT * FROM repos WHERE status NOT IN ('renamed', 'excluded')" + (" AND id = ?" if rid else ""),
                                        (rid,) if rid else ())
                if self.is_due(row, room, long_ago, lately)]

    @staticmethod
    def place(row) -> tuple:
        """Where a repository stands in the queue: by tier, then depth, then size, the smallest first. A few giants
        take up most of any pool, so a disk that does not hold all of it holds nearly all of the repositories this way.
        One GitHub was never asked about comes before the others of its kind: asking is how its size is learned."""
        return row["tier"], row["depth"], int(row["upstream_kb"] or 0) if row["checked_at"] else -1

    @staticmethod
    def pushed_since(row) -> bool:
        """Whether the mirror lacks a push GitHub tells of. One made before the last fetch began came with that fetch, even
        when GitHub was last asked before it: a long run goes by listings that are days old."""
        return row["pushed_at"] != row["pulled_push"] and not (row["pulled_push"] or "~") < (row["pushed_at"] or "") <= (row["begun"] or "")

    def is_due(self, row, room: Callable[[], float], long_ago: str, lately: str) -> bool:
        limit = int(self.cfg["reference_depth"])
        github = row["id"].startswith("github.com/")
        if row["status"] in ("upstream-gone", "access-lost"):
            # GitHub says itself when one that is mirrored is back; any other is looked for once in a while.
            return not (github and row["last_ok"]) and (row["last_attempt"] or "") < long_ago
        if not row["last_ok"]:
            if limit and row["depth"] > limit:
                return False
            return not row["status"].startswith("skipped") or not self.fits(row["id"], int(row["upstream_kb"] or 0) * 1024, room())
        if row["fail_runs"]:
            return True
        if not (github and row["pushed_at"]):
            # Only a fetch tells whether it changed. A run that goes on where one was cut off does not do that again.
            return row["last_ok"] < lately
        # A push the mirror does not have, LFS files it lacks, or names that were never looked up to the end: an index
        # was down, or the repository has only now joined the seed.
        return self.pushed_since(row) or self.lfs_again(row) or self.follows(row) and not row["scanned_commit"]

    def lfs_again(self, row) -> bool:
        """Whether to ask again for the LFS files the mirror lacks. Not where the answer would be the same: GitHub refuses
        the token until it is allowed to be asked without, and files over the limit stay out until that is raised."""
        why, _sep, limit = (row["lfs_missing"] or "").partition(" ")
        if not self.cfg["lfs"] or not why:
            return False
        if why == "too-large":
            return not self.cfg["lfs_max_gb"] or float(self.cfg["lfs_max_gb"]) > float(limit or 0)
        return why != "refused" or bool(self.cfg["lfs_without_token"])

    # One repository ---------------------------------------------------------------------------------
    def pace(self, host: str) -> Pace:
        with self.pace_lock:
            return self.paces.setdefault(host, Pace(float(self.cfg["requests_per_minute"])))

    def github_meta(self, rid: str) -> tuple[int, dict]:
        owner, name = rid.split("/", 2)[1:]
        status, _headers, body = self.gh.api(f"repos/{owner}/{name}")
        return status, body if isinstance(body, dict) else {}

    def classify_missing(self, row) -> str:
        return "access-lost" if row and row["private"] else "upstream-gone"

    def mirror_one(self, rid: str) -> Result:
        """Have GitLab fetch one repository, trying `attempts` times. Being throttled does not count as a try."""
        attempt = throttled = 0
        while True:
            try:
                return self._mirror_one(rid)
            except Throttled as err:
                throttled += 1
                if throttled <= 20:    # the host's pace holds the next try back
                    continue
                last = str(err)
            except HTTPStatusError as err:
                last = str(err)
            except RunError:
                raise
            except Exception as err:  # noqa: BLE001 - whatever one repository does, the run goes on
                last = f"{type(err).__name__}: {err}"
            attempt += 1
            if attempt >= int(self.cfg["attempts"]):
                return Result(rid, "failing", error=printable(last[-600:]))
            time.sleep(min(30 * 2 ** (attempt - 1), 600))

    def _mirror_one(self, rid: str) -> Result:
        row = self.state.repo(rid)
        host = rid.split("/", 1)[0]
        url = upstream_url(rid)
        path = row["gitlab_path"] or gitlab_path(self.cfg["group"], rid)
        if not row["project_id"] and self.take_over(rid, path):
            row = self.state.repo(rid)
        project_id = row["project_id"]
        if not project_id:
            if host != "github.com":
                # A link to another host is often dead: a project is made only for one that can be read.
                self.pace(host).turn()
                found = self.fetcher.ask("exists", url=url)
                if not found.get("exists"):
                    return Result(rid, "upstream-gone", error=found.get("why") or found.get("error") or "no repository can be read there")
            project_id = self.ensure_project(path, rid, row["description"] or "")["id"]
            self.state.update(rid, gitlab_path=path, project_id=project_id)
        self.pace(host).turn()
        begun = ago(minutes=self.SETTLED)
        answer = self.fetcher.ask("fetch", project_id=project_id, url=url,
                                  default_branch=row["default_branch"] if host == "github.com" else None,
                                  backup_skip_branches=self.cfg["backup_skip_branches"],
                                  lfs=("all" if row["lfs_missing"] else "new") if self.cfg["lfs"] else None,
                                  lfs_without_token=bool(self.cfg["lfs_without_token"]),
                                  lfs_max_bytes=0 if row["tier"] == TIER_OWNED else int(float(self.cfg["lfs_max_gb"]) * 2 ** 30))
        if not answer.get("ok"):
            if answer.get("gone"):
                # Someone deleted the project in GitLab: the next try makes it anew.
                self.state.update(rid, project_id=None, last_ok=None, scanned_commit=None)
                raise RuntimeError("its project was deleted in GitLab")
            return self.not_fetched(rid, row, answer.get("error") or "GitLab gave no reason")
        done = Result(rid, "current", pulled_push=row["pushed_at"], added=not row["last_ok"], changed=answer["moved"] > 0, begun=begun,
                      stored_bytes=answer["bytes"], lfs_missing=answer["lfs"], warning="; ".join(answer["warnings"]))
        if answer["lfs"] == "too-large":
            done.lfs_missing += f" {self.cfg['lfs_max_gb']}"
        if answer["empty"]:
            done.warning = "the upstream repository is empty"
        self.names(done, row, path, url, answer["commit"])
        if glob_match(rid, self.cfg["release_include"]) and host == "github.com":
            self.releases(rid, project_id)
        return done

    def not_fetched(self, rid: str, row, said: str) -> Result:
        """What it means that GitLab could not fetch: the upstream is gone, renamed, or asks for patience. Anything
        else is raised, and tried again."""
        host = rid.split("/", 1)[0]
        if self.THROTTLED.search(said):
            self.pace(host).pause(self.LEAVE_ALONE)
            log(f"{host}: asks for fewer requests; leaving it alone for 15 minutes")
            raise Throttled(f"{host} keeps asking for fewer requests")
        if host == "github.com":
            status, meta = self.github_meta(rid)
            if status == 404:
                return Result(rid, self.classify_missing(row), error="GitHub knows no repository of that name")
            if status == 451 or status == 403 and "block" in meta:
                return Result(rid, "upstream-gone", error=f"taken down by GitHub (HTTP {status})")
            if status == 403:
                raise RuntimeError(f"GitHub refuses the token for this repository: {meta.get('message', '')}")
            name = canonical("github.com", *meta["full_name"].split("/", 1)) if status == 200 else None
            if name and name != rid:
                return Result(rid, "renamed", canonical=name)
        elif row["last_ok"] and re.search(r"not found|does not exist|doesn't exist|could not read username", said, re.I):
            return Result(rid, "upstream-gone", error=said[-300:])
        raise RuntimeError(said)

    def ensure_project(self, path: str, rid: str, description: str) -> dict:
        project = self.gl.project(path)
        if project:
            return project
        namespace = self.gl.group(path.rsplit("/", 1)[0], self.groups, self.group_lock)
        return self.gl.create_project(path, namespace, self.about(rid, description))

    @staticmethod
    def about(rid: str, description: str) -> str:
        return f"Read-only mirror of {upstream_url(rid)}. {without_wiki_links(description)}"

    def take_over(self, rid: str, path: str) -> bool:
        """Have the project of a repository that was mirrored under another name move to the name it goes by now, with the
        history it has. A new one beside it would fetch all of that a second time, and both would be kept."""
        old = self.state.q("SELECT repos.* FROM redirects JOIN repos ON repos.id = redirects.alias "
                           "WHERE redirects.canonical = ? AND repos.project_id IS NOT NULL ORDER BY repos.last_ok DESC LIMIT 1", (rid,))
        if not old:
            return False
        row, new = old[0], self.state.repo(rid)
        try:
            self.gl.move_project(row["project_id"], path, self.gl.group(path.rsplit("/", 1)[0], self.groups, self.group_lock),
                                 self.about(rid, new["description"] or ""))
        except RuntimeError as err:
            self.warn(f"{row['id']} goes by {rid} now and is fetched anew under that name: {err}")
            return False
        has = ("project_id", "last_ok", "pulled_push", "begun", "scanned_commit", "read_as", "stored_bytes", "lfs_missing")
        with self.state.transaction():
            self.state.update(rid, status="current", gitlab_path=path, **{column: row[column] for column in has})
            self.state.update(row["id"], **dict.fromkeys(has) | {"stored_bytes": 0, "gitlab_path": None})
            for table, column in (("edges", "src"), ("unresolved", "src"), ("releases", "repo")):
                self.state.x(f"UPDATE OR REPLACE {table} SET {column} = ? WHERE {column} = ?", (rid, row["id"]))
        log(f"{rid}: took over the project of {row['id']}")
        return True

    def names(self, done: Result, row, path: str, url: str, commit: str) -> None:
        """Look up what the repository names at its default branch (D1), when it is near enough to the seed and that
        branch moved since the last look."""
        if not self.follows(row):
            return
        if not commit or commit == row["scanned_commit"] and row["read_as"] == NAMES:
            done.scanned_commit = commit or "none"
            return
        self.read(done, path, url, commit)

    def read(self, done: Result, path: str, url: str, commit: str) -> None:
        """Look up what a commit names. The files are read from GitLab: that commit only, and no file too large to be
        looked into."""
        env = self.git_env()
        git_dir = self.work / hashlib.sha256(done.rid.encode()).hexdigest()[:20]
        shutil.rmtree(git_dir, ignore_errors=True)
        try:
            # git's newer format names objects with 64 digits instead of 40; a repository is one or the other.
            git(["init", "--bare", "--quiet", f"--object-format={'sha256' if len(commit) == 64 else 'sha1'}", str(git_dir)], None, env)
            git(["remote", "add", "mirror", f"{self.cfg['gitlab_url'].rstrip('/')}/{path}.git"], git_dir, env)
            git(["fetch", "--quiet", "--no-tags", "--depth=1", f"--filter=blob:limit={int(self.cfg['max_manifest_kb'])}k", "mirror",
                 f"+{commit}:refs/heads/tip"], git_dir, env)
            needed, linked, pkgs = scan_tree(git_dir, env, "refs/heads/tip", url, int(self.cfg["max_scan_file_kb"]) * 1024,
                                             int(self.cfg["max_manifest_kb"]) * 1024, bool(self.cfg["scan_workflows"]))
        finally:
            shutil.rmtree(git_dir, ignore_errors=True)
        found, done.unresolved, complete = self.deps.resolve_all(pkgs)
        done.needed = (needed | found) - {done.rid}
        done.linked = linked - done.needed - {done.rid}
        done.scanned_commit = commit if complete else ""

    def unread(self) -> list[str]:
        """The repositories an earlier release looked into, the most wanted first."""
        return [row["id"] for row in self.state.q("SELECT * FROM repos WHERE last_ok IS NOT NULL AND scanned_commit IS NOT NULL "
                                                  "AND read_as IS NOT ? ORDER BY tier, depth, upstream_kb", (NAMES,)) if self.follows(row)]

    def read_again(self, rid: str) -> Result | None:
        """Look into a repository once more, at the commit that was looked into before. That is in GitLab: nothing is fetched
        for it, and the package names that led somewhere are remembered."""
        row = self.state.repo(rid)
        done = Result(rid, "current", scanned_commit="none")
        try:
            if row["scanned_commit"] != "none":
                self.read(done, row["gitlab_path"], upstream_url(rid), row["scanned_commit"])
        except Exception as err:  # noqa: BLE001 - whatever is wrong with one repository, the run goes on
            log(f"{rid}: not looked into again: {err}")
            return None
        return done

    def git_env(self) -> dict:
        """For reading from GitLab, the only host this program runs git against. It gets no token for GitHub."""
        base = self.cfg["gitlab_url"].rstrip("/") + "/"
        pairs = [(f"http.{base}.extraHeader", "Authorization: Basic " + base64.b64encode(f"mirror-bot:{self.gl.token}".encode()).decode()),
                 ("gc.auto", "0"), ("maintenance.auto", "false"), ("core.fsync", "none"), ("core.askPass", "true")]
        if self.cfg["gitlab_ca_file"]:
            pairs.append((f"http.{base}.sslCAInfo", self.cfg["gitlab_ca_file"]))
        env = dict(self.gh.env, GH_TOKEN="", GIT_TERMINAL_PROMPT="0", GIT_CONFIG_NOSYSTEM="1", GIT_NO_LAZY_FETCH="1",
                   HOME=str(self.state_dir), GIT_CONFIG_COUNT=str(len(pairs)))
        for i, (key, value) in enumerate(pairs):
            env[f"GIT_CONFIG_KEY_{i}"] = key
            env[f"GIT_CONFIG_VALUE_{i}"] = value
        return env

    def follows(self, row) -> bool:
        """Whether what a repository names joins the pool: it is near enough to the seed (reference_depth; 0: always),
        and not one that is mirrored for itself alone (reference_ignore_sources)."""
        limit = int(self.cfg["reference_depth"])
        return (not limit or row["depth"] < limit) and not glob_match(row["id"], self.cfg["reference_ignore_sources"])

    def releases(self, rid: str, project_id: int) -> None:
        """Release files of an include-listed repository (M7), as GitLab generic packages."""
        owner, name = rid.split("/", 2)[1:]
        done = {r["tag"] for r in self.state.q("SELECT tag FROM releases WHERE repo = ?", (rid,))}
        for release in self.gh.pages(f"repos/{owner}/{name}/releases"):
            tag = release.get("tag_name", "")
            if not tag or tag in done or not release.get("assets"):
                continue
            version = re.sub(r"[^A-Za-z0-9._+-]", "-", tag)
            with tempfile.TemporaryDirectory(dir=self.state_dir) as tmp:
                self.pace("github.com").turn()
                proc = subprocess.run(["gh", "release", "download", tag, "-R", f"{owner}/{name}", "-D", tmp],
                                      env=self.gh.env, capture_output=True, text=True, check=False)
                if proc.returncode != 0:
                    raise RuntimeError(f"gh release download {tag}: {proc.stderr.strip()[-300:]}")
                for asset in sorted(Path(tmp).iterdir()):
                    target = f"{self.gl.base}/projects/{project_id}/packages/generic/release/{version}/{urllib.parse.quote(asset.name)}"
                    with open(asset, "rb") as content:
                        req = urllib.request.Request(target, data=content, method="PUT", headers={
                            "PRIVATE-TOKEN": self.gl.token, "Content-Length": str(asset.stat().st_size)})
                        with urllib.request.urlopen(req, context=self.gl.ctx, timeout=3600):
                            pass
            self.state.x("INSERT OR IGNORE INTO releases (repo, tag) VALUES (?, ?)", (rid, tag))

    # Storage (ST2, ST4, ST6) ----------------------------------------------------------------------------
    def room(self) -> float:
        """The bytes new repositories may still take: what the disk has free above the reserve (room for git to
        repack), and what is left of the budget when there is one."""
        disk = shutil.disk_usage(self.cfg["storage_path"])
        room = disk.free - disk.total * float(self.cfg["free_reserve_percent"]) / 100
        budget = float(self.cfg["budget_gb"]) * 2 ** 30
        return min(room, budget - self.state.stored_total()) if budget else room

    def fits(self, rid: str, size: int, room: float | None = None) -> str:
        """'' when a new repository of this size may be added, else the status that skips it. The include list always
        fits, the per-repository limit has its own allow list, and what is mirrored already is always updated."""
        if glob_match(rid, self.cfg["include"]):
            return ""
        limit = float(self.cfg["max_repo_gb"]) * 2 ** 30
        if limit and size > limit and not glob_match(rid, self.cfg["size_allow"]):
            return "skipped-size"
        return "skipped-budget" if size >= (self.room() if room is None else room) else ""

    def disk_check(self) -> None:
        disk = shutil.disk_usage(self.cfg["storage_path"])
        if disk.free < disk.total * float(self.cfg["free_reserve_percent"]) / 200:
            raise RunError(f"storage: only {human(disk.free)} left on {self.cfg['storage_path']}; stopping before the disk fills")

    # The run (W1) ------------------------------------------------------------------------------------
    @staticmethod
    def tier_of(row, kind: str) -> int:
        """The tier of what a repository names. What yours name comes before everything of others; beyond the seed, nothing
        is wanted more than what names it."""
        if row["tier"] == TIER_OWNED and row["depth"] == 0:
            return TIER_OWNED_DEP
        return max(NAMED[kind], row["tier"])

    def unasked(self, row) -> bool:
        """Whether GitHub is to be asked about a name before anything is fetched for it."""
        return (row["id"].startswith("github.com/") and not row["last_ok"]
                and (not row["checked_at"] or row["fork_of"] is None or row["status"] == "upstream-gone"))

    def next(self, queue: Queue, large_running: bool) -> tuple[str, bool] | None:
        """The next repository to fetch, and whether it is a large one: of those one is fetched at a time."""
        held = []
        chosen = None
        while queue and chosen is None:
            order, rid = queue.pop()
            row = self.state.repo(rid)
            if row is None or row["status"] in ("renamed", "excluded"):
                queue.finished(rid)
            elif glob_match(rid, self.cfg["exclude"]):
                self.state.update(rid, status="excluded")
                queue.finished(rid)
            elif not row["last_ok"] and (skip := self.fits(rid, int(row["upstream_kb"] or 0) * 1024)):
                self.record(Result(rid, skip, error=f"{human(int(row['upstream_kb'] or 0) * 1024)} as GitHub reports it"))
                queue.finished(rid)
            else:
                large = int(row["upstream_kb"] or 0) > float(self.cfg["large_repo_gb"]) * 2 ** 20
                if large and large_running:
                    held.append((order, rid))
                else:
                    chosen = (rid, large)
        for order, rid in held:
            queue.put_back(order, rid)
        return chosen

    def process(self, due: list[tuple[tuple, str]], whole: bool = True) -> None:
        """Have everything that is due fetched, the most wanted first, and with it what each repository turns out to name
        that the mirror does not have. A name goes through the web on its way: GitHub is asked about it, fifty at a time
        while fetches run, and only a repository that is there, under its own name and for itself, is queued."""
        workers = max(int(self.cfg["concurrency"]), 1)
        web, queue = Queue(), Queue()
        fetching: dict[Future, tuple[str, bool]] = {}
        aside: dict[Future, Callable[[object], None]] = {}

        def take(found: list[tuple[tuple, str]], answered: Iterable[str] = ()) -> None:
            for order, rid in found:
                # Whatever the answer was, no name is asked about twice in a row.
                (web if rid not in answered and self.unasked(self.state.repo(rid)) else queue).add(order, rid)

        def enter(ids: list[str], answers: dict[str, dict | None]) -> None:
            for rid in ids:
                web.finished(rid)
            take(self.learn(ids, answers), answered=ids)
        # Two more than fetch: one asks GitHub, one looks again into what an earlier release looked into.
        pool = ThreadPoolExecutor(max_workers=workers + 2)
        try:
            take(due)
            asking = reading = None
            unread = self.unread() if whole else []
            while True:
                while len(fetching) < workers and (chosen := self.next(queue, any(large for _rid, large in fetching.values()))):
                    self.disk_check()
                    fetching[pool.submit(self.mirror_one, chosen[0])] = chosen
                if (asking is None or asking.done()) and self.worth_asking(web, queue, len(fetching) < workers):
                    ids = [web.pop()[1] for _name in range(min(len(web), GitHub.NEW))]
                    asking = pool.submit(self.gh.lookup, ids, self.ASK_NEW)
                    aside[asking] = functools.partial(enter, ids)
                if unread and (reading is None or reading.done()):
                    reading = pool.submit(self.read_again, unread.pop(0))
                    aside[reading] = lambda done: take(self.entered(done) if done else [])
                if not fetching and not aside:
                    return
                for done in wait([*fetching, *aside], return_when=FIRST_COMPLETED).done:
                    if done in aside:
                        aside.pop(done)(done.result())
                    else:
                        queue.finished(fetching.pop(done)[0])
                        take(self.record(done.result()))
        finally:
            # On a failure nothing that is still running is waited for: the unit's end takes it along.
            pool.shutdown(wait=False, cancel_futures=True)

    @staticmethod
    def worth_asking(web: Queue, queue: Queue, idle: bool) -> bool:
        """GitHub is asked about fifty names as soon as there are that many, and about fewer when one of them would come
        before what waits to be fetched, or nothing does."""
        return len(web) >= GitHub.NEW or bool(web) and (idle or not queue or web.first() < queue.first())

    def note(self, rid: str, what: str, detail: str = "") -> None:
        self.stats[what] += 1
        self.state.x("INSERT INTO events (at, repo, what, detail) VALUES (?, ?, ?, ?)", (now(), rid, what, printable(detail)[:600]))
        log(f"{rid}: {what}" + (f" ({detail})" if detail else ""))

    def why(self, rid: str) -> str:
        rows = self.state.q("SELECT kind, via FROM reasons WHERE repo = ? ORDER BY depth, kind = 'listed', kind = 'linked', kind LIMIT 1", (rid,))
        return f"{rows[0]['kind']} by {rows[0]['via']}" if rows else ""

    def record(self, res: Result) -> list[tuple[tuple, str]]:
        """Write down what became of a repository. Returns what is to be fetched because of it."""
        with self.state.transaction():
            return self._record(res)

    def _record(self, res: Result) -> list[tuple[tuple, str]]:
        row = self.state.repo(res.rid)
        stamp = now()
        if res.status == "renamed":
            self.state.x("INSERT OR REPLACE INTO redirects (alias, canonical) VALUES (?, ?)", (res.rid, res.canonical))
            self.state.update(res.rid, status="renamed", renamed_to=res.canonical, last_attempt=stamp)
            self.state.add_repo(res.canonical, row["tier"], row["depth"])
            for reason in self.state.q("SELECT kind, via, depth FROM reasons WHERE repo = ?", (res.rid,)):
                self.state.reason(res.canonical, reason["kind"], reason["via"], reason["depth"])
            self.note(res.rid, "renamed", f"now {res.canonical}")
            # Often enough the mirror has it already, under the name it goes by.
            return self.due(res.canonical)
        if res.status == "failing":
            self.state.update(res.rid, fail_runs=row["fail_runs"] + 1, last_error=res.error, last_attempt=stamp,
                              status="failing" if row["fail_runs"] + 1 >= int(self.cfg["failing_after_runs"]) or not row["last_ok"] else row["status"])
            self.failures.append(f"{res.rid}: {res.error}")
            self.note(res.rid, "failed", res.error)
            return []
        if res.status != "current":
            self.state.update(res.rid, status=res.status, fail_runs=0, last_error=res.error, last_attempt=stamp)
            what = "skipped" if res.status.startswith("skipped") else "gone" if row["last_ok"] else "dead"
            if what == "skipped":
                self.skipped.append(f"{res.rid} ({res.status}: {res.error})")
            if res.status != row["status"]:
                self.note(res.rid, what, res.error)
            return []
        self.state.update(res.rid, status="current", fail_runs=0, last_error=res.warning or None, last_ok=stamp, last_attempt=stamp,
                          stored_bytes=res.stored_bytes, pulled_push=res.pulled_push, begun=res.begun, lfs_missing=res.lfs_missing or None)
        if res.warning and res.warning != row["last_error"]:
            self.warnings.append(f"{res.rid}: {res.warning}")
        if res.added or res.changed:
            self.note(res.rid, "added" if res.added else "updated", self.why(res.rid) if res.added else "")
        else:
            self.stats["unchanged"] += 1
        found = self._named(res, row, stamp) if res.needed or res.linked or res.unresolved else []
        # Last: a run cut off before this looks the repository's references up again instead of losing them.
        if res.scanned_commit is not None:
            self.state.update(res.rid, scanned_commit=res.scanned_commit or None, read_as=NAMES)
        return found

    def entered(self, done: Result) -> list[tuple[tuple, str]]:
        """Enter what a repository names that was only looked into again."""
        with self.state.transaction():
            row = self.state.repo(done.rid)
            if row["read_as"] == NAMES:
                return []    # it was fetched meanwhile, and looked into then
            found = self._named(done, row, now())
            if done.scanned_commit:
                self.state.update(done.rid, read_as=NAMES)
            return found

    def _named(self, res: Result, row, stamp: str) -> list[tuple[tuple, str]]:
        """Enter what a repository names. Returns what the mirror does not have yet."""
        found = []
        unresolved = set(res.unresolved)
        self.state.x("DELETE FROM edges WHERE src = ?", (res.rid,))
        long_list = int(self.cfg["long_list"])
        entered = {res.rid}
        for names, kind in ((res.needed, "needed"), (res.linked, "listed" if 0 < long_list < len(res.linked) else "linked")):
            tier, depth = self.tier_of(row, kind), row["depth"] + 1
            for ref in sorted({self.state.resolve_alias(ref) for ref in names} - entered):
                entered.add(ref)
                if self.cfg["reference_hosts"] and ref.split("/", 1)[0] not in self.cfg["reference_hosts"]:
                    unresolved.add(f"host not followed: {ref}")
                    continue
                self.state.x("INSERT OR IGNORE INTO edges (src, dst, kind) VALUES (?, ?, ?)", (res.rid, ref, kind))
                self.state.x("DELETE FROM reasons WHERE repo = ? AND via = ? AND kind IN ('referenced', 'needed', 'linked', 'listed') AND kind <> ?",
                             (ref, res.rid, kind))
                self.state.add_repo(ref, tier, depth)
                self.state.reason(ref, kind, res.rid, depth)
                target = self.state.repo(ref)
                if target["status"] == "pending" and not target["last_ok"]:
                    found += self.due(ref)
        for ref in unresolved:
            self.state.x("INSERT INTO unresolved (src, ref, first_seen, last_seen) VALUES (?, ?, ?, ?) "
                         "ON CONFLICT (src, ref) DO UPDATE SET last_seen = excluded.last_seen", (res.rid, ref, stamp, stamp))
        self.state.x("DELETE FROM unresolved WHERE src = ? AND last_seen < ?", (res.rid, stamp))
        return found

    # What an earlier release wrote down -----------------------------------------------------------------------
    def reread(self) -> None:
        """Put what an earlier release wrote down in line with this one, once: the web is not to go on with two names for one
        repository, or with a page for one. What the pool names waits in the last tier until what names it has been
        looked into again, which tells a dependency from a link."""
        if self.state.fact("names") == NAMES:
            return
        with self.state.transaction():
            for row in self.state.q("SELECT id FROM repos WHERE last_ok IS NULL AND status <> 'renamed'"):
                name = canonical(*row["id"].split("/", 2))
                if not name:
                    self.state.forget(row["id"])
                elif name != row["id"]:
                    self.record(Result(row["id"], "renamed", canonical=name))
            self.state.x("UPDATE repos SET tier = ? WHERE tier = ? AND depth > 0", (TIER_LISTED, TIER_NEEDED))
            self.state.x("DELETE FROM pkgcache WHERE repo = '' OR repo LIKE 'gopkg.in/%'")
            self.state.set_fact("names", NAMES)

    def run(self, only: str | None = None) -> int:
        started = now()
        before = self.state.stored_total()
        run_id = None
        ok = False
        error = ""
        try:
            self.state.x("INSERT INTO runs (mode, started) VALUES (?, ?)", ("repo" if only else "run", started))
            run_id = self.state.q("SELECT MAX(id) AS id FROM runs")[0]["id"]
            shutil.rmtree(self.work, ignore_errors=True)    # what a run that was killed left behind
            self.work.mkdir()
            self.unhealthy = self.healthy_gitlab()
            self.reread()
            if only:
                rid = self.state.resolve_alias(only.lower())
                self.state.add_repo(rid, TIER_INCLUDE, 0)
                self.state.reason(rid, "manual", "gitlab-mirror-sync repo", 0)
                self.process([((TIER_INCLUDE, 0, 0), rid)], whole=False)
            else:
                self.process(self.refresh())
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

    def healthy_gitlab(self) -> list[str]:
        """The mirror's projects whose repository GitLab's own monthly check found damaged. GitLab's fetch service is
        the one asked, so a run that could fetch nothing ends here, before anything is asked of anyone else."""
        answer = self.fetcher.ask("check")
        if not answer.get("ok"):
            raise RunError(f"gitlab-mirror-fetch.service: {answer.get('error')}")
        return answer["unhealthy"]

    # Report (R3, R4, ST5, A6) --------------------------------------------------------------------------
    def report(self, started: str, before: int, after: int, ok: bool, error: str) -> None:
        """Say what the run did: in the journal, and in the reports project."""
        expiring = self.expiry_warning()
        counts = {r["status"]: r["n"] for r in self.state.q("SELECT status, COUNT(*) AS n FROM repos GROUP BY status")}
        unresolved = self.state.q("SELECT COUNT(DISTINCT ref) AS n FROM unresolved")[0]["n"]
        disk = shutil.disk_usage(self.cfg["storage_path"])
        lines = [
            f"# Mirror run {started}", "",
            f"Result: **{'completed' if ok else 'FAILED'}**" + (f" — {error}" if error else ""), "",
            "| Added | Updated | Unchanged | Failed | Gone upstream | Dead references | Skipped | Renamed |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
            "| " + " | ".join(str(self.stats[k]) for k in REPORT_COUNTS) + " |",
            "", "## Storage", "",
            f"- Stored: {human(after)} (this run: {human(after - before)})",
            f"- Budget: {budget_text(self.cfg)}; disk free: {human(disk.free)} of {human(disk.total)}",
            *self.lfs_lines(),
            "", *tier_lines(self.state),
            "", "## Repositories by status", "", "| Status | Count |", "| --- | --- |",
            *[f"| {s} | {counts.get(s, 0)} |" for s in STATUSES],
            "", "## GitHub", "",
            f"- The token expires: {self.gh.token_expiry or 'never (or GitHub does not say)'}{expiring}",
            f"- API requests this run: {self.gh.calls}",
        ]
        for title, items in (("Damaged, by GitLab's own repository check", self.unhealthy),
                             ("Mirrored with a warning", self.warnings), ("Skipped", self.skipped)):
            if items:
                lines += ["", f"## {title}", "", *[f"- {i}" for i in items[:500]]]
                if len(items) > 500:
                    lines.append(f"- … and {len(items) - 500} more")
        lines += ["", "## Unresolved references", "", f"{unresolved} package name(s) lead to no repository; they are listed in unresolved.txt."]
        lines += changes(self.state, started, 500)
        text = "\n".join(lines) + "\n"
        (self.state_dir / "last-report.md").write_text(printable(text), encoding="utf-8")
        log(text)
        if self.dry or self.gl is None:
            return
        try:
            self.publish(started, text, ok, error, expiring)
        except (RunError, RuntimeError, OSError, KeyError, TypeError) as err:
            log(f"report: could not publish to GitLab: {err}")

    def lfs_lines(self) -> list[str]:
        """What the mirror lacks of LFS files, and what would bring them in."""
        said = {"refused": "GitHub refuses the token their LFS files (lxc_gitlab_mirror_lfs_without_token)",
                "too-large": f"their LFS files are over {self.cfg['lfs_max_gb']} GB (lxc_gitlab_mirror_lfs_max_gb)",
                "failed": "fetching their LFS files went wrong; the next run tries again"}
        kinds = [r["lfs_missing"].split()[0] for r in self.state.q("SELECT lfs_missing FROM repos WHERE lfs_missing <> ''")]
        return [f"- Without their LFS files: {kinds.count(kind)} repositories, {said[kind]}" for kind in sorted(set(kinds))]

    def expiry_warning(self) -> str:
        if not self.gh.token_expiry:
            return ""
        with contextlib.suppress(ValueError):
            expires = dt.datetime.strptime(self.gh.token_expiry[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=dt.timezone.utc)
            left = (expires - dt.datetime.now(dt.timezone.utc)).days
            if left <= int(self.cfg["token_warn_days"]):
                return f" — **WARNING: {left} day(s) left; renew it**"
        return ""

    def publish(self, started: str, text: str, ok: bool, error: str, expiring: str) -> None:
        group_id = self.gl.group(self.cfg["group"], self.groups, self.group_lock)
        path = f"{self.cfg['group']}/{self.cfg['reports_project']}"
        project = self.gl.project(path) or self.gl.create_project(path, group_id, "What gitlab-mirror-sync did, and what it found")
        pid = project["id"]
        if project.get("issues_access_level") != "private":
            # The failure notification is an issue here: GitLab mails it to the group's members.
            self.gl.call("PUT", f"/projects/{pid}", {"issues_access_level": "private"})
        files = {"latest.md": text, f"reports/{started[:10]}.md": text, "unresolved.txt": self.unresolved_text(),
                 "forks.txt": forks_text(self.state), "gitconfig": gitconfig_lines(self.cfg, self.state)}
        actions = []
        for name, content in files.items():
            status = self.gl.call("GET", f"/projects/{pid}/repository/files/{GitLab.enc(name)}?ref=main")[0]
            actions.append({"action": "update" if status == 200 else "create", "file_path": name, "content": printable(content)})
        status, body = self.gl.call("POST", f"/projects/{pid}/repository/commits",
                                    {"branch": "main", "commit_message": f"Mirror run {started}", "actions": actions})
        if status not in (200, 201):
            log(f"report: GitLab did not take it: {body}")
        tried = sum(self.stats[k] for k in ("added", "updated", "unchanged", "failed")) or 1
        if not ok:
            self.notify(pid, path, "run", f"The mirror's run failed: {error[:120]}", text)
        if self.stats["failed"] >= 5 and self.stats["failed"] / tried > float(self.cfg["notify_failure_ratio"]):
            self.notify(pid, path, "failures", f"{self.stats['failed']} repositories could not be fetched", text)
        if self.unhealthy:
            self.notify(pid, path, "damage", f"GitLab's repository check found {len(self.unhealthy)} damaged repositories", text)
        if expiring:
            self.notify(pid, path, "token", "The GitHub token expires soon", text)

    def notify(self, pid: int, path: str, kind: str, title: str, text: str) -> None:
        """Say something is wrong: in the issue that is open about it already if there is one, else in a new one."""
        number = self.state.fact(f"issue {kind}")
        status, issue = self.gl.call("GET", f"/projects/{pid}/issues/{number}") if number else (404, None)
        if status == 200 and issue.get("state") == "opened":
            self.gl.call("POST", f"/projects/{pid}/issues/{number}/notes", {"body": f"{title}\n\n{text}"[:900000]})
        else:
            status, issue = self.gl.call("POST", f"/projects/{pid}/issues", {"title": title, "description": text[:900000]})
            if status == 201:
                self.state.set_fact(f"issue {kind}", str(issue["iid"]))
        if self.cfg["notify_webhook"]:
            req = urllib.request.Request(self.cfg["notify_webhook"], method="POST", headers={"Content-Type": "application/json"},
                                         data=json.dumps({"text": title, "report": f"{self.cfg['gitlab_url'].rstrip('/')}/{path}"}).encode())
            with contextlib.suppress(urllib.error.URLError, OSError):
                urllib.request.urlopen(req, timeout=30).close()

    def unresolved_text(self) -> str:
        rows = self.state.q("SELECT ref, COUNT(*) AS n, MIN(src) AS src FROM unresolved GROUP BY ref ORDER BY ref LIMIT 50000")
        return "".join(f"{r['ref']}\t{r['src']}" + (f" and {r['n'] - 1} more" if r["n"] > 1 else "") + "\n" for r in rows)


def changes(state: State, since: str, most: int) -> list[str]:
    """What happened to the mirror since a time (UTC), as Markdown lines: what came in and why, what moved, what went
    wrong. Of each kind, that many at most."""
    lines = []
    for what, title in (("failed", "Not fetched, tried again by the next run"), ("added", "Added"), ("updated", "Updated"),
                        ("renamed", "Go by another name"), ("gone", "Gone upstream, kept here"), ("skipped", "Skipped"),
                        ("dead", "Named, but no repository is there")):
        count = state.q("SELECT COUNT(*) AS n FROM events WHERE what = ? AND at >= ?", (what, since))[0]["n"]
        if count:
            lines += ["", f"## {title} ({count})", ""]
            lines += [f"- {r['repo']}" + (f" — {r['detail']}" if r["detail"] else "")
                      for r in state.q("SELECT repo, detail FROM events WHERE what = ? AND at >= ? ORDER BY rowid LIMIT ?", (what, since, most))]
            if count > most:
                lines.append(f"- … and {count - most} more: gitlab-mirror-sync changes {since[:10]}")
    return lines


def tier_lines(state: State) -> list[str]:
    """How far each tier is, in the order they are fetched."""
    rows = state.q("SELECT tier, SUM(last_ok IS NOT NULL) AS mirrored, SUM(status = 'pending') AS waiting, SUM(stored_bytes) AS bytes FROM repos "
                   "WHERE status NOT IN ('renamed', 'excluded') GROUP BY tier ORDER BY tier")
    return ["| | Tier | Mirrored | Waiting | Stored |", "| --- | --- | --- | --- | --- |",
            *[f"| {r['tier'] + 1} | {TIER_NAMES.get(r['tier'], '')} | {r['mirrored']} | {r['waiting']} | {human(r['bytes'])} |" for r in rows]]


def forks_text(state: State, original: str = "") -> str:
    """The forks in the pool (or those of one repository): what each is a fork of, and whether the mirror has that too."""
    rows = state.q("SELECT fork.id, fork.fork_of, original.last_ok FROM repos AS fork LEFT JOIN repos AS original ON original.id = fork.fork_of "
                   "WHERE fork.fork_of <> ''" + (" AND fork.fork_of = ?" if original else "") + " ORDER BY fork.fork_of, fork.id",
                   (original,) if original else ())
    return "".join(f"{r['fork_of']}\t{r['id']}\t{'original mirrored' if r['last_ok'] else 'original not mirrored'}\n" for r in rows)


def gitconfig_lines(cfg: dict, state: State) -> str:
    """M5: url.insteadOf lines. One per host for every name the escape rule leaves alone, one per
    repository for the names it changed."""
    base = cfg["gitlab_url"].rstrip("/") + "/" + cfg["group"]
    hosts = sorted({r["id"].split("/", 1)[0] for r in state.q("SELECT id FROM repos WHERE last_ok IS NOT NULL")})
    out = ["# git config --global --add the lines below (or include this file) to fetch from the mirror"]
    for row in state.q("SELECT id, gitlab_path FROM repos WHERE last_ok IS NOT NULL ORDER BY id"):
        if row["gitlab_path"] != gitlab_path(cfg["group"], row["id"]) or any(escape_segment(s) != s for s in row["id"].split("/")):
            out += [f'[url "{cfg["gitlab_url"].rstrip("/")}/{row["gitlab_path"]}.git"]',
                    f"\tinsteadOf = {upstream_url(row['id'])}", f"\tinsteadOf = https://{row['id']}"]
    for host in hosts:
        out += [f'[url "{base}/{escape_segment(host)}/"]', f"\tinsteadOf = https://{host}/"]
    return "\n".join(out) + "\n"


# --- Dry run (S6, ST1) -----------------------------------------------------------------------------------
def dry_run(cfg: dict) -> int:
    eng = Engine(cfg, dry=True)
    seed = {rid: entry for rid, entry in eng.seed().items() if not glob_match(rid, cfg["exclude"])}
    known = {r["id"]: r for r in eng.state.q("SELECT * FROM repos")}
    lines = ["# Dry run", "", "Nothing was fetched and nothing was written to GitLab. Sizes are as GitHub reports them.", "",
             "| Part | Repositories | Size |", "| --- | --- | --- |"]
    total = 0
    for tier in sorted({entry["tier"] for entry in seed.values()}):
        sizes = [int(entry["columns"]["upstream_kb"] or 0) * 1024 for entry in seed.values() if entry["tier"] == tier]
        total += sum(sizes)
        lines.append(f"| seed: {TIER_NAMES[tier]} | {len(sizes)} | {human(sum(sizes))} |")
    beyond = [r for rid, r in known.items() if rid not in seed and r["status"] not in ("renamed", "excluded", "upstream-gone", "access-lost")]
    for depth in sorted({r["depth"] for r in beyond}):
        sizes = [int(r["stored_bytes"] or 0) or int(r["upstream_kb"] or 0) * 1024 for r in beyond if r["depth"] == depth]
        total += sum(sizes)
        lines.append(f"| named by the pool, level {depth} (as far as earlier runs saw) | {len(sizes)} | {human(sum(sizes))} |")
    new = [rid for rid in seed if rid not in known or not known[rid]["last_ok"]]
    moved = [rid for rid, entry in seed.items() if rid in known and known[rid]["last_ok"] and known[rid]["pulled_push"] != entry["columns"]["pushed_at"]]
    lines += ["", f"Total: {human(total)}; budget: {budget_text(cfg)}.",
              f"A run now would add {len(new)} repositories of the seed and update {len(moved)}.",
              f"References are followed {cfg['reference_depth'] or 'without a limit on'} level(s) from the seed. They are found by looking into "
              "mirrored repositories, so they appear here once a run has done that.",
              f"Requests to GitHub's API: {eng.gh.calls}."]
    largest = sorted(((int(entry["columns"]["upstream_kb"] or 0), rid) for rid, entry in seed.items()), reverse=True)[:25]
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
            if row["fork_of"]:
                print(f"  a fork of {row['fork_of']}")
            for r in reasons:
                print(f"  {r['kind']} by {r['via']} (depth {r['depth']})")
            parent = next((r["via"] for r in reasons if r["kind"] in (*NAMED, "referenced") and r["depth"] == row["depth"]), None)
            if not parent:
                return 0
            rid = parent
            print("  ↑")
        return 0
    if what == "dependents":
        for r in state.q("SELECT DISTINCT src, kind FROM edges WHERE dst = ? OR dst IN (SELECT alias FROM redirects WHERE canonical = ?) "
                         "ORDER BY kind = 'listed', kind = 'linked', src", (rid, rid)):
            print(f"{r['kind']} by {r['src']}")
        return 0
    if what == "status":
        sql = "SELECT id, status, last_error FROM repos" + (" WHERE status = ?" if arg else "") + " ORDER BY status, id"
        for r in state.q(sql, (arg,) if arg else ()):
            print(printable(f"{r['status']:<15} {r['id']}" + (f"  ({r['last_error']})" if r["last_error"] else "")))
        return 0
    if what == "changes":
        last = state.q("SELECT started FROM runs ORDER BY id DESC LIMIT 1")
        print(printable("\n".join(changes(state, arg or (last[0]["started"] if last else ""), 10 ** 6))))
        return 0
    if what == "tiers":
        print("\n".join(tier_lines(state)))
        return 0
    if what == "forks":
        print(forks_text(state, rid or ""), end="")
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
    check("one name, however it is written", [parse_url(url) for url in (
        "https://github.com/O/R.git", "https://github.com/o/r.git.", "https://github.com/o/r.git.git", "https://github.com/o/r.wiki.git",
        "https://www.github.com/o/r/", "ssh://git@ssh.github.com:443/o/r.git")], ["github.com/o/r"] * 6)
    check("the end of an HTML comment", find_urls("<!-- https://github.com/o/r--><!--https://github.com/a/b--c-->"), {"github.com/o/r", "github.com/a/b--c"})
    urls = ("https://bitbucket.com/o/r", "https://gopkg.in/o/r.v2", "git://git.code.sf.net/p/project/code")
    check("other hosts of a forge", [parse_url(url, git_context=True) for url in urls],
          ["bitbucket.org/o/r", "github.com/o/r", "sourceforge.net/project/code"])
    check("a forge's pages", find_urls("https://gitlab.com/-/snippets/1 https://gitlab.com/api/v4/projects https://gitlab.com/users/sign_in "
                                       "https://bitbucket.org/api/1.0 https://sourceforge.net/p/project/tickets/1/ https://github.com/gist/1"), set())
    check("a name without an end", canonical("github.com", "o", "." * 10 ** 6), None)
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
    check("go.mod repos", r, {"github.com/a/b", "gitlab.com/g/h", "github.com/c/d", "github.com/golang/net"})
    check("go.mod pkgs", p, set())
    r, p = set(), set()
    for path in ("gopkg.in/yaml.v3", "gopkg.in/o/r.v2/sub", "google.golang.org/protobuf/proto", "golang.org/x/net/http2", "vanity.dev", "../sibling"):
        go_module(path, r, p)
    check("Go paths that say where they are", (r, p), (
        {"github.com/go-yaml/yaml", "github.com/o/r", "github.com/protocolbuffers/protobuf-go", "github.com/golang/net"}, {("GO", "vanity.dev")}))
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
    go_imports('package x\n\nimport "fmt"\nimport (\n\t"os"\n\tv1 "k8s.io/api/core/v1"\n\t"github.com/o/r/pkg"\n)\n', r, p)
    check("go imports", (r, p), ({"github.com/o/r"}, {("GO", "k8s.io/api/core/v1")}))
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
    check("a description's brackets", [without_wiki_links(text) for text in ("the [[Prototype]]", "[[[x]]]", "[wiki_page:home]", "[a] [b](c)")],
          ["the [ [Prototype]]", "[ [ [x]]]", "[ wiki_page:home]", "[a] [b](c)"])
    if shutil.which("git"):
        engine_rehearsal(check)
    else:
        print("skip the rehearsal (no git)")
    index_checks(check)
    queue_checks(check)
    client_checks(check)
    print("self-test " + ("FAILED" if bad else "passed"))
    return 1 if bad else 0


class _FakeGitHub:
    """Stands in for GitHub: what the account lists, and what is known of each repository."""

    def __init__(self):
        self.calls = 0
        self.token_expiry = ""
        self.env = dict(os.environ)
        self.repos: dict[str, dict] = {}
        self.renamed: dict[str, str] = {}
        self.forks: dict[str, str] = {}
        self.asked: list[int] = []
        self.lists: dict[str, list[str]] = {"user/repos": [], "user/starred": [], "users/friend/repos": [], "users/friend/starred": []}
        self.clock = 0

    def push(self, name: str) -> None:
        """The upstream was pushed to: GitHub gives it another time."""
        self.clock += 1
        self.repos.setdefault(name, {"full_name": name, "size": 1, "private": False, "default_branch": "main", "description": ""})
        # Later than any fetch that was made before.
        self.repos[name]["pushed_at"] = f"2100-01-01T{self.clock // 60:02d}:{self.clock % 60:02d}:00Z"

    def api(self, path: str, *_args, **_kwargs) -> tuple[int, dict, object]:
        self.calls += 1
        if path == "user":
            return 200, {}, {"login": "me"}
        item = self.repos.get(path.removeprefix("repos/"))
        return (200, {}, item) if item else (404, {}, {"message": "Not Found"})

    def pages(self, path: str):
        self.calls += 1
        path = path.split("?")[0]
        yield from ([{"login": "friend"}] if path == "user/following" else
                    [dict(self.repos[name], fork=name in self.forks) for name in self.lists.get(path, [])])

    def lookup(self, ids: list[str], _fields: str) -> dict[str, dict | None]:
        self.calls += 1
        self.asked.append(len(ids))
        found = {}
        for rid in ids:
            name = rid.split("/", 1)[1]
            item = self.repos.get(self.renamed.get(name, name))
            parent = self.forks.get(item["full_name"]) if item else None
            found[rid] = item and {"nameWithOwner": item["full_name"], "pushedAt": item["pushed_at"], "diskUsage": item["size"],
                                   "isPrivate": False, "description": "",
                                   "defaultBranchRef": {"name": "main"},
                                   "isFork": item["full_name"] in self.forks, "parent": {"nameWithOwner": parent} if parent in self.repos else None}
        return found


class _FakeGitLab:
    """Stands in for GitLab's API: projects are bare repositories in a directory."""
    token = "t"

    def __init__(self, root: Path):
        self.root = root
        self.projects: dict[str, int] = {}
        self.published: dict[str, str] = {}
        self.issues: list[str] = []
        self.stuck = False

    def project(self, path: str):
        return {"id": self.projects[path]} if path in self.projects else None

    def group(self, *_args) -> int:
        return 1

    def create_project(self, path: str, _namespace: int, description: str) -> dict:
        if re.search(r"\[\[(?!http)|\[wiki_page:", description):
            raise RuntimeError("undefined method `wiki' for an instance of Group")    # as GitLab's free edition says
        self.projects[path] = len(self.projects) + 1
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.root / f"{path}.git")], check=True)
        return {"id": self.projects[path]}

    def move_project(self, project_id: int, path: str, _namespace: int, _description: str) -> None:
        if self.stuck:
            raise RuntimeError("cannot move the GitLab project")
        old = next(name for name, number in self.projects.items() if number == project_id)
        self.projects[path] = self.projects.pop(old)
        (self.root / f"{path}.git").parent.mkdir(parents=True, exist_ok=True)
        (self.root / f"{old}.git").rename(self.root / f"{path}.git")

    def call(self, method: str, path: str, data: dict | None = None):
        if path.endswith("/commits"):
            self.published |= {action["file_path"]: action["content"] for action in data["actions"]}
        if method == "POST" and path.endswith("/issues"):
            self.issues.append(data["title"])
        return (201 if method == "POST" else 200), {"iid": 1, "state": "opened"}


class _FakeFetch:
    """Stands in for gitlab-mirror-fetch.service: git fetches from one directory into the other."""

    def __init__(self, gitlab: _FakeGitLab, env: dict):
        self.gitlab = gitlab
        self.env = env
        self.fetched: list[str] = []
        self.refuse: dict[str, list[str]] = {}
        self.lfs: dict[str, str] = {}
        self.lfs_asked: dict[str, str] = {}

    def ask(self, what: str, **details) -> dict:
        if what == "check":
            return {"ok": True, "gitlab": "0", "unhealthy": []}
        if what == "exists":
            return {"ok": True, "exists": Path(details["url"]).exists()}
        path = next(path for path, number in self.gitlab.projects.items() if number == details["project_id"])
        rid = path.removeprefix("mirror/")
        self.fetched.append(rid)
        self.lfs_asked[rid] = details["lfs"]
        if self.refuse.get(rid):
            return {"ok": False, "error": self.refuse[rid].pop(0)}
        git_dir = self.gitlab.root / f"{path}.git"

        def heads() -> str:
            return subprocess.run(["git", "for-each-ref"], cwd=git_dir, env=self.env, check=True, capture_output=True, text=True).stdout
        before = heads()
        if "newer" in rid and not before:
            shutil.rmtree(git_dir)
            subprocess.run(["git", "init", "-q", "--bare", "-b", "main", "--object-format=sha256", str(git_dir)], env=self.env, check=True)
        subprocess.run(["git", "fetch", "-q", details["url"], "+refs/heads/*:refs/heads/*", "+refs/tags/*:refs/tags/*"],
                       cwd=git_dir, env=self.env, check=True)
        after = heads()
        tip = subprocess.run(["git", "rev-parse", "main"], cwd=git_dir, env=self.env, check=True, capture_output=True, text=True).stdout.strip()
        return {"ok": True, "moved": int(before != after), "kept": 0, "empty": not after, "default_branch": "main", "commit": tip,
                "bytes": 1000, "lfs": self.lfs.get(rid, ""), "warnings": []}


def engine_rehearsal(check) -> None:
    """Runs one after the other, as the timer starts them, on local repositories: what is new comes in by itself, a
    new dependency with it, and nothing that did not change is fetched."""
    global upstream_url  # pylint: disable=global-statement
    real_upstream, real_log = upstream_url, globals()["log"]
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        env = dict(os.environ, GIT_CONFIG_NOSYSTEM="1", HOME=tmp, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@invalid",
                   GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@invalid", GIT_TERMINAL_PROMPT="0")
        hub = _FakeGitHub()
        lab = _FakeGitLab(root / "gitlab")
        fetch = _FakeFetch(lab, env)
        asked: list[tuple[str, str]] = []

        def commit(name: str, files: dict[str, str]) -> None:
            """Commit files to an upstream repository, made when it is not there yet."""
            work = root / "upstream" / name
            if not work.exists():
                form = "sha256" if "newer" in name else "sha1"
                subprocess.run(["git", "init", "-q", "-b", "main", f"--object-format={form}", str(work)], env=env, check=True)
            for path, text in files.items():
                (work / path).parent.mkdir(parents=True, exist_ok=True)
                (work / path).write_text(text, encoding="utf-8")
            subprocess.run(["git", "add", "-A"], cwd=work, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "--allow-empty", "-m", "x"], cwd=work, env=env, check=True)
            hub.push(name)

        for name in ("github-token", "gitlab-token"):
            (root / name).write_text("unused", encoding="utf-8")
        cfg = dict(DEFAULTS, gitlab_url=f"file://{root / 'gitlab'}", state_dir=str(root / "state"), storage_path=tmp, attempts=1,
                   github_token_file=str(root / "github-token"), gitlab_token_file=str(root / "gitlab-token"),
                   free_reserve_percent=0, requests_per_minute=0, concurrency=1, exclude=["github.com/fan/unwanted"],
                   reference_ignore_sources=["github.com/friend/catalogue"])

        def run(**changed) -> Engine:
            eng = Engine(dict(cfg, **changed))
            eng.gh, eng.gl, eng.fetcher = hub, lab, fetch
            eng.LEAVE_ALONE = 0
            eng.deps.resolve = lambda system, name: asked.append((system, name)) or ("github.com/acme/pkg" if name == "thirdparty" else "")
            fetch.fetched = []
            eng.result = eng.run()
            return eng

        def fetched() -> list[str]:
            """What the last run had fetched from GitHub. (Another host does not say whether a repository changed, so
            one there is fetched by every run.)"""
            return [rid for rid in fetch.fetched if rid.startswith("github.com/")]

        def rename(old: str, new: str) -> None:
            """The upstream goes by another name from now on, and GitHub sends whoever asks for the old one there."""
            (root / "upstream" / new).parent.mkdir(parents=True, exist_ok=True)
            (root / "upstream" / old).rename(root / "upstream" / new)
            hub.repos[new] = dict(hub.repos.pop(old), full_name=new)
            hub.renamed[old] = new
            hub.lists = {path: [new if name == old else name for name in names] for path, names in hub.lists.items()}

        def local_upstream(rid: str) -> str:
            return str(root / "upstream" / rid.split("/", 1)[1])
        upstream_url = local_upstream
        globals()["log"] = lambda _msg: None
        try:
            commit("me/app", {
                "README.md": "Uses https://github.com/acme/lib and github.com/old/name, not https://github.com/no/where\n"
                             "Also https://codeberg.org/elsewhere/kept and https://codeberg.org/elsewhere/dead\n",
                "go.mod": "module own.dev/app\n\nrequire github.com/acme/dep v1.0.0\n", "main.go": 'package main\n\nimport "own.dev/app/pkg"\n',
                "pyproject.toml": "[project]\ndependencies = 3\n",
                "own.py": "import own\nimport thirdparty\n", ".github/workflows/ci.yml": "steps:\n  - uses: acme/only-in-ci@v1\n"})
            for name in ("fan/tool", "fan/unwanted", "friend/repo", "friend/star", "acme/dep", "acme/pkg", "acme/only-in-ci",
                         "acme/renamed", "too/deep", "elsewhere/kept"):
                commit(name, {"README.md": "nothing to see\n"})
            commit("acme/lib", {"README.md": "Built on https://github.com/too/deep\n"})
            commit("friend/catalogue", {"README.md": "Everything there is: https://github.com/too/many\n"})
            hub.renamed["old/name"] = "acme/renamed"
            hub.lists |= {"user/repos": ["me/app"], "user/starred": ["fan/tool", "fan/unwanted"], "users/friend/repos": ["friend/repo", "friend/catalogue"],
                          "users/friend/starred": ["friend/star", "fan/tool"]}

            eng = run()
            have = {r["id"].split("/", 1)[1] for r in eng.state.q("SELECT id FROM repos WHERE status = 'current'")}
            check("first run: the seed, and what it names", (eng.result, have),
                  (0, {"me/app", "fan/tool", "friend/repo", "friend/catalogue", "friend/star", "acme/lib", "acme/dep", "acme/pkg", "acme/renamed",
                       "elsewhere/kept"}))
            check("first run: a renamed one goes by its new name", eng.state.resolve_alias("github.com/old/name"), "github.com/acme/renamed")
            check("first run: what you own comes first", fetch.fetched[0], "github.com/me/app")
            check("first run: each repository once", len(fetch.fetched), len(set(fetch.fetched)))
            check("first run: only the import that is not its own is looked up", asked, [("PYPI", "thirdparty")])
            for host, name in (("github.com", "no/where"), ("codeberg.org", "elsewhere/dead")):
                check(f"first run: a dead name makes no project ({host})",
                      (eng.state.repo(f"{host}/{name}")["status"], f"mirror/{host}/{name}" in lab.projects), ("upstream-gone", False))
            check("first run: what a dependency names is not followed", eng.state.repo("github.com/too/deep"), None)
            check("first run: what an ignored source names stays out", eng.state.repo("github.com/too/many"), None)
            check("first run: the excluded one stays out", eng.state.repo("github.com/fan/unwanted")["status"], "excluded")
            why = [f"acme/{name} — {kind} by github.com/me/app" for name, kind in (("lib", "linked"), ("dep", "needed"), ("pkg", "needed"))]
            check("first run: the report says why each came in", [line for line in why if line not in lab.published["latest.md"]], [])

            eng = run()
            check("nothing new: nothing is fetched from GitHub", (eng.result, fetched(), eng.stats["updated"]), (0, [], 0))

            commit("acme/fresh", {"README.md": "new here\n"})
            commit("me/app", {"README.md": "Now also https://github.com/acme/fresh\n"})
            run()
            check("a new dependency comes in with the change that names it", fetched(), ["github.com/me/app", "github.com/acme/fresh"])

            commit("me/app", {"README.md": "And https://github.com/acme/huge https://github.com/acme/tiny https://github.com/acme/middling\n"})
            for name, size in (("acme/huge", 900), ("acme/tiny", 1), ("acme/middling", 30)):
                commit(name, {"README.md": "x\n"})
                hub.repos[name]["size"] = size
            run()
            check("of a kind, the smallest comes first", fetched()[1:], ["github.com/acme/tiny", "github.com/acme/middling", "github.com/acme/huge"])

            commit("me/newer", {"README.md": "Kept in SHA-256, and uses https://github.com/acme/quiet\n"})
            commit("acme/quiet", {"README.md": "x\n"})
            hub.lists["user/repos"].append("me/newer")
            run()
            check("a repository in git's SHA-256 format is looked into like any other", fetched(), ["github.com/me/newer", "github.com/acme/quiet"])

            commit("fan/later", {"README.md": "just starred\n"})
            hub.lists["user/starred"].append("fan/later")
            run()
            check("a new star comes in", fetched(), ["github.com/fan/later"])

            commit("fan/brackets", {"README.md": "x\n"})
            hub.repos["fan/brackets"]["description"] = "Get the [[Prototype]] of an object, see [wiki_page:home]"
            hub.lists["user/starred"].append("fan/brackets")
            run()
            check("a description that reads like a link to a wiki page keeps no repository out", fetched(), ["github.com/fan/brackets"])

            commit("acme/lib", {"NEWS": "2.0\n"})
            commit("elsewhere/kept", {"NEWS": "2.0\n"})
            eng = run()
            check("a repository on another host is not fetched twice within a day", "codeberg.org/elsewhere/kept" in fetch.fetched, False)
            commit("acme/lib", {"NEWS": "2.1\n"})
            eng.state.x("UPDATE repos SET last_ok = ? WHERE id = 'codeberg.org/elsewhere/kept'", (ago(days=7),))
            eng = run()
            check("a change in a dependency comes in", (fetched(), eng.stats["updated"]), (["github.com/acme/lib"], 2))

            commit("fan/tool", {"NEWS": "2.0\n"})
            fetch.refuse["github.com/fan/tool"] = ["fatal: unable to access: The requested URL returned error: 429"]
            run()
            check("a throttled fetch is made again, and is no failure", fetched(), ["github.com/fan/tool"] * 2)

            commit("fan/tool", {"NEWS": "3.0\n"})
            fetch.refuse["github.com/fan/tool"] = ["fatal: early EOF"]
            eng = run()
            check("a failed fetch is counted", (eng.stats["failed"], eng.state.repo("github.com/fan/tool")["fail_runs"]), (1, 1))
            eng = run()
            check("a failed fetch is made up for by the next run", (fetched(), eng.state.repo("github.com/fan/tool")["fail_runs"]),
                  (["github.com/fan/tool"], 0))

            commit("acme/big", {"README.md": "x\n"})
            commit("me/app", {"README.md": "And https://github.com/acme/big\n"})
            hub.repos["acme/big"]["size"] = 5 * 2 ** 20
            eng = run(max_repo_gb=1)
            check("one that is too large is skipped", eng.state.repo("github.com/acme/big")["status"], "skipped-size")
            run(concurrency=4)
            check("a skipped one comes in once it fits", fetched(), ["github.com/acme/big"])

            commit("fan/tool", {"NEWS": "4.0\n"})
            fetch.lfs["github.com/fan/tool"] = "refused"
            run()
            eng = run()
            check("LFS files GitHub refuses the token are not asked for week after week", (fetched(), eng.lfs_lines()[0].split(", ")[0]),
                  ([], "- Without their LFS files: 1 repositories"))
            fetch.lfs["github.com/fan/tool"] = "failed"
            run(lfs_without_token=True)
            check("they are once that is allowed, all of them", (fetched(), fetch.lfs_asked["github.com/fan/tool"]), (["github.com/fan/tool"], "all"))
            del fetch.lfs["github.com/fan/tool"]
            run()
            check("what went wrong with LFS files is made up for by the next run", fetched(), ["github.com/fan/tool"])
            eng = run()
            check("and then it is over", (fetched(), eng.lfs_lines()), ([], []))
            commit("fan/tool", {"NEWS": "5.0\n"})
            fetch.lfs["github.com/fan/tool"] = "too-large"
            run()
            eng = run()
            check("LFS files over the limit are not asked for again either", (fetched(), len(eng.lfs_lines())), ([], 1))
            del fetch.lfs["github.com/fan/tool"]
            run(lfs_max_gb=20)
            check("they are once the limit is raised", fetched(), ["github.com/fan/tool"])

            eng.state.x("UPDATE repos SET last_ok = NULL WHERE id = 'github.com/friend/repo'")
            run()
            check("what a killed run left unfinished is finished", fetched(), ["github.com/friend/repo"])

            del hub.repos["acme/dep"]
            eng = run()
            check("one that is gone upstream stays", (eng.state.repo("github.com/acme/dep")["status"], "mirror/github.com/acme/dep" in lab.projects),
                  ("upstream-gone", True))
            web_rehearsal(check, hub, fetch, commit, run, fetched)

            eng.state.x("INSERT INTO unresolved (src, ref) VALUES ('github.com/fan/later', 'pypi:nowhere')")
            number = lab.projects["mirror/github.com/fan/later"]
            rename("fan/later", "fun/sooner")
            eng = run()
            old, new = eng.state.repo("github.com/fan/later"), eng.state.repo("github.com/fun/sooner")
            check("renamed after it was mirrored: the project moves along, and only what is new is fetched into it",
                  (fetched(), lab.projects.get("mirror/github.com/fun/sooner"), "mirror/github.com/fan/later" in lab.projects, eng.stats["added"],
                   new["status"], old["project_id"]), (["github.com/fun/sooner"], number, False, 0, "current", None))
            run()
            check("renamed after it was mirrored: that is all there is to do", fetched(), [])
            check("renamed after it was mirrored: what it names goes with it",
                  [r["src"] for r in eng.state.q("SELECT src FROM unresolved WHERE ref = 'pypi:nowhere' AND src LIKE '%/fan/%' OR src LIKE '%/fun/%'")],
                  ["github.com/fun/sooner"])
            commit("fun/sooner", {"NEWS": "2.0\n"})
            run()
            check("renamed after it was mirrored: updates go on under the new name", fetched(), ["github.com/fun/sooner"])
            rename("fun/sooner", "fun/soonest")
            lab.stuck = True
            eng = run()
            check("renamed after it was mirrored: fetched anew when GitLab does not move the project",
                  (fetched(), "mirror/github.com/fun/sooner" in lab.projects), (["github.com/fun/soonest"], True))
            lab.stuck = False
            source = Path(__file__).read_text(encoding="utf-8")
            check("no git command here writes to a remote", re.findall(r"git\(\[.(?:pu[s]h|send-pack)", source), [])
        finally:
            upstream_url = real_upstream
            globals()["log"] = real_log


def web_rehearsal(check, hub: _FakeGitHub, fetch: _FakeFetch, commit: Callable, run: Callable, fetched: Callable) -> None:
    """The web that feeds the queue: one entry for a repository whatever it is called, and nothing twice."""
    for name in ("origin/tool", "origin/base", "friend/tool", "friend/again", "other/tool", "acme/patched"):
        commit(name, {"README.md": "x\n"})
    hub.forks = {"friend/tool": "origin/tool", "friend/again": "origin/tool", "other/tool": "origin/tool", "acme/patched": "origin/base"}
    commit("me/app", {"README.md": "Patched: https://github.com/acme/patched\n"})
    hub.lists["users/friend/repos"] += ["friend/tool", "friend/again"]
    eng = run()
    others = [eng.state.repo(f"github.com/{name}") for name in ("origin/tool", "origin/base", "other/tool")]
    check("a fork that is in the pool comes in, and brings neither its original nor another fork", (sorted(fetched()), others),
          (["github.com/acme/patched", "github.com/friend/again", "github.com/friend/tool", "github.com/me/app"], [None] * 3))
    hub.lists["user/starred"].append("origin/tool")
    eng = run()
    check("the web notes what is a fork of what", forks_text(eng.state).splitlines(), [
        "github.com/origin/base\tgithub.com/acme/patched\toriginal not mirrored", "github.com/origin/tool\tgithub.com/friend/again\toriginal mirrored",
        "github.com/origin/tool\tgithub.com/friend/tool\toriginal mirrored"])

    hub.renamed |= {"old/lib": "acme/lib", "older/lib": "acme/lib"}
    commit("me/app", {"README.md": "Was https://github.com/old/lib, https://github.com/older/lib and https://github.com/Acme/Lib.git.\n"})
    eng = run()
    check("an old name of what the mirror has fetches nothing", (fetched(), eng.stats["renamed"]), (["github.com/me/app"], 2))
    commit("late/lib", {"README.md": "x\n"})
    commit("me/app", {"README.md": "https://github.com/late/lib\n"})
    fetch.refuse["github.com/late/lib"] = ["fatal: repository not found"]
    api, hub.api = hub.api, lambda path, *args, **more: (200, {}, {"full_name": "acme/lib"}) if path == "repos/late/lib" else api(path, *args, **more)
    run()
    check("nor does one that is renamed just before its turn", fetched(), ["github.com/me/app", "github.com/late/lib"])
    hub.api = api
    commit("me/app", {"README.md": "".join(f"https://github.com/no/where{n}\n" for n in range(150))})
    hub.asked = []
    run()
    check("new names are asked about fifty at a time", hub.asked.count(50), 3)
    hub.repos["fan/tool"]["pushed_at"] = ago(hours=1)
    eng.state.update("github.com/fan/tool", pulled_push=ago(hours=2), begun=ago(minutes=10))
    run()
    check("a push that came with the last fetch is not fetched again", fetched(), [])

    tier_rehearsal(check, hub, commit, run, fetched)


def tier_rehearsal(check, hub: _FakeGitHub, commit: Callable, run: Callable, fetched: Callable) -> None:
    """The order things come in: what the pool needs, what it links to, what only a long list has; and an upgrade, which
    has to find that out for what is in the web already."""
    listed = ("list/a", "list/b", "list/c", "list/linked", "list/needed")
    sizes = {"need/ed": 900, "link/ed": 500, "golang/text": 40, "orig/mod": 7} | {name: size for size, name in enumerate(listed, 1)}
    for name, size in sizes.items():
        commit(name, {"README.md": "x\n"})
        hub.repos[name]["size"] = size
    commit("friend/long", {"README.md": "".join(f"https://github.com/{name}\n" for name in listed)})
    commit("friend/short", {
        "README.md": "See https://github.com/link/ed and https://github.com/list/linked\n",
        "main.go": 'package main\n\nimport "github.com/orig/mod/pkg"\n',
        "go.mod": "module github.com/orig/mod\n\nrequire (\n\tgithub.com/need/ed v1.0.0\n\tgithub.com/list/needed v1.0.0\n\tgolang.org/x/text v1.0.0\n)\n"})
    hub.repos["friend/short"]["size"] = 50    # it is looked into after the list
    hub.lists["users/friend/repos"] += ["friend/long", "friend/short"]
    eng = run(long_list=4)
    check("what is needed comes before what is linked to, and what only a long list has comes last",
          [name.removeprefix("github.com/") for name in fetched()],
          ["friend/long", "friend/short", "list/needed", "golang/text", "need/ed", "list/linked", "orig/mod", "link/ed", "list/a", "list/b", "list/c"])
    check("why each came in", [eng.why(f"github.com/{name}") for name in ("list/needed", "list/linked", "list/a")],
          ["needed by github.com/friend/short", "linked by github.com/friend/short", "listed by github.com/friend/long"])
    check("how far each tier is", tier_lines(eng.state)[-3:], [
        "| 5 | dependencies | 3 | 0 | 2.9 KB |", "| 6 | links | 3 | 0 | 2.9 KB |", "| 7 | links only long lists have | 3 | 0 | 2.9 KB |"])

    def tiers() -> dict[str, int]:
        return {r["id"]: r["tier"] for r in eng.state.q("SELECT id, tier FROM repos WHERE status = 'current'")}
    before = tiers()
    eng.state.x("UPDATE reasons SET kind = 'referenced' WHERE kind IN ('needed', 'linked', 'listed')")
    eng.state.x("UPDATE repos SET read_as = NULL, tier = MIN(tier, 4)")
    eng.state.x("INSERT INTO unresolved (src, ref, last_seen) VALUES ('github.com/friend/short', 'go:golang.org/x/text', '2026-01-01T00:00:00Z')")
    eng.state.x("INSERT INTO pkgcache (system, name, repo, fetched) VALUES ('GO', 'golang.org/x/text', '', ?)", (now(),))
    eng.state.forget("github.com/golang/text")
    for rid in ("github.com/acme/lib.git", "gitlab.com/-/snippets", "gopkg.in/acme/dep.v2"):
        eng.state.add_repo(rid, 4, 1)
    eng.state.set_fact("names", "")
    eng = run(long_list=4)
    names = [eng.state.resolve_alias(rid) for rid in ("github.com/acme/lib.git", "gopkg.in/acme/dep.v2")]
    check("after an upgrade: one name for one repository", (names, eng.state.repo("gitlab.com/-/snippets")),
          (["github.com/acme/lib", "github.com/acme/dep"], None))
    check("after an upgrade: every repository is looked into again without being fetched", (fetched(), eng.unread()), (["github.com/golang/text"], []))
    check("after an upgrade: everything is in its tier", tiers(), before)
    nowhere = ("unresolved WHERE src = 'github.com/friend/short'", "pkgcache WHERE repo = ''")
    check("after an upgrade: a package that led nowhere is looked up again",
          [eng.state.q(f"SELECT COUNT(*) AS n FROM {table}")[0]["n"] for table in nowhere], [0, 0])
    check("after an upgrade: the reasons say what each one is", [
        r["kind"] for r in eng.state.q("SELECT kind FROM reasons WHERE repo = 'github.com/list/needed' ORDER BY kind")], ["listed", "needed"])


def index_checks(check) -> None:
    """The package index, with a stand-in that knows two Go modules and a gem."""
    known = {"GO/vanity.dev": ("SOURCE_REPO", "https://github.com/acme/vanity"), "GO/modules.dev/api": ("SOURCE_REPO", "https://github.com/acme/api"),
             "RUBYGEMS/gem": ("HOMEPAGE", "https://github.com/acme/gem"), "NPM/site": ("HOMEPAGE", "https://example.org/a/b")}
    asked: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        index = DepsDev("https://index.invalid", State(Path(tmp) / "state.sqlite3"), 30)

        def answer(url: str):
            system, _sep, rest = url.removeprefix("https://index.invalid/systems/").partition("/packages/")
            name, _sep, version = rest.partition("/versions/")
            package = f"{system}/{urllib.parse.unquote(name)}"
            if version:
                label, link = known[package]
                return {"links": [{"label": "ORIGIN", "url": "https://index.invalid/x/y"}, {"label": label, "url": link}]}
            asked.append(package)
            return {"versions": [{"versionKey": {"version": "v1"}}]} if package in known else None
        index._get = answer  # pylint: disable=protected-access
        paths = ("vanity.dev", "vanity.dev/util/set", "vanity.dev/util/lru", "modules.dev/api/core/v1")
        check("a Go module without a path", [index.resolve("GO", name) for name in paths],
              ["github.com/acme/vanity"] * 3 + ["github.com/acme/api"])
        check("no path is asked about twice", len(asked), len(set(asked)))
        check("a package's home page, on a forge only", [index.resolve("RUBYGEMS", "gem"), index.resolve("NPM", "site")], ["github.com/acme/gem", ""])


def queue_checks(check) -> None:
    queue = Queue()
    for order, rid in (((6, 1, 5), "a"), ((5, 1, 9), "b"), ((4, 1, 900), "a"), ((6, 1, 1), "b"), ((6, 1, 7), "c")):
        queue.add(order, rid)
    check("the queue: one entry each, in the best place it was given", (len(queue), [queue.pop() for _entry in range(3)], len(queue)),
          (3, [((4, 1, 900), "a"), ((5, 1, 9), "b"), ((6, 1, 7), "c")], 0))
    queue.add((0, 0, 0), "a")
    working = len(queue)
    queue.finished("a")
    queue.add((1, 0, 0), "a")
    check("the queue: what is being worked on is not queued again until it is done", (working, len(queue)), (0, 1))


def client_checks(check) -> None:
    """The GitHub client's batches and the pace, without a network."""
    hub = GitHub("t", Path("/nonexistent"))
    asked = []

    def answer(_path: str, data: dict, **_options) -> tuple[int, dict, object]:
        names = re.findall(r'(r\d+):repository\(owner:"([^"]+)",name:"([^"]+)"\)', data["query"])
        asked.append(len(names))
        if len(names) > 2:
            return 502, {}, None    # as GitHub does when a query takes it too long
        return 200, {}, {"data": {alias: None if name in ("dead", "refused") else {"nameWithOwner": f"{owner}/{name}"} for alias, owner, name in names},
                         "errors": [{"type": "NOT_FOUND" if name == "dead" else "FORBIDDEN", "path": [alias]}
                                    for alias, _owner, name in names if name in ("dead", "refused")]}
    hub.api = answer
    found = hub.lookup(["github.com/o/a", "github.com/o/dead", "github.com/o/refused", "github.com/o/b"], "nameWithOwner")
    check("batched lookup: there, unknown, and not readable", found,
          {"github.com/o/a": {"nameWithOwner": "o/a"}, "github.com/o/dead": None, "github.com/o/b": {"nameWithOwner": "o/b"}})
    check("batched lookup: a query that is too much is halved", asked, [4, 2, 2])
    moved = [("GET", "a/old", 1), ("PUT", "a/old", 1), ("GET", "a/old", 1), ("GET", "b/old", 2), ("PUT", "b/new", 2)]
    steps = iter(moved)

    def moves(method: str, path: str, _data: dict | None = None) -> tuple[int, dict]:
        expected, now_at, namespace = next(steps)
        check(f"moving a project: {method} {path}", method, expected)
        return 200, {"path_with_namespace": now_at, "namespace": {"id": namespace}}
    lab = GitLab("https://gitlab.invalid", "t", "")
    lab.LOOK_EVERY = 0
    lab.call = moves
    lab.move_project(7, "b/new", 2, "")
    check("moving a project: GitLab is given the time it takes", list(steps), [])
    lab.call = lambda *_args: (200, {"path_with_namespace": "b/new"})
    check("the path of a project that has moved is free", (lab.project("a/old"), lab.project("b/new") is None), (None, False))
    pace = Pace(1200)
    started = time.monotonic()
    for _turn in range(4):
        pace.turn()
    check("pace: four turns at 1200 a minute take 150 ms at least", time.monotonic() - started > 0.14, True)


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
    # Whatever the unit's locale is, the journal takes UTF-8.
    sys.stdout.reconfigure(encoding="utf-8", errors="backslashreplace")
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
    if cmd in ("why", "dependents", "forks", "tiers", "status", "changes", "gitconfig"):
        return query(cfg, cmd, rest[0] if rest else None)
    if cmd == "check":
        answer = GitLabFetch(cfg["fetch_socket"], patience=600).ask("check")
        print(f"GitLab {answer['gitlab']} fetches for the mirror" if answer.get("ok") else f"GitLab cannot fetch for the mirror: {answer.get('error')}")
        return 0 if answer.get("ok") else 1
    if cmd == "dry-run":
        return dry_run(cfg)
    if cmd in ("run", "repo"):
        if cmd == "repo" and (not rest or rest[0].count("/") < 2):
            print("repo needs host/owner/name, e.g. github.com/owner/name", file=sys.stderr)
            return 2
        with run_lock(Path(cfg["state_dir"])):
            failed = Engine(cfg).run(only=rest[0] if cmd == "repo" else None)
            if failed:
                # Threads may still be waiting for a fetch of hours. The run is over; systemd ends what is left of it.
                sys.stdout.flush()
                os._exit(failed)
            return 0
    print(f"unknown command {cmd!r}; see --help", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
