# gitlab-mirror-sync

The sync service of the GitLab mirror ([`lxc_gitlab_mirror`](../../roles/lxc_gitlab_mirror/README.md)): what one run does, which
repositories are in the pool, where each one lands in GitLab, what is kept, and what the report says. The program is
[`roles/lxc_gitlab_mirror/files/gitlab_mirror_sync.py`](../../roles/lxc_gitlab_mirror/files/gitlab_mirror_sync.py). It uses the Python
standard library and the `gh`, `git` and `git-lfs` commands the template carries.

## A run

`gitlab-mirror-sync.timer` starts `gitlab-mirror-sync@run.service` once a week (`lxc_gitlab_mirror_schedule`; `Persistent=true`, so a
run missed while the host was off starts at the next boot). A run takes a lock, so two never overlap, and a run longer than a week
finishes before the next starts. It does five things, in order:

1. **Refresh the seed** from GitHub with `gh api`: `user/repos` (owned), the repositories of every organisation where the account's
   membership is `admin` (owned), `user/starred`, and `users/<login>/repos` and `users/<login>/starred` for every account in
   `user/following`. An account that no longer answers is reported and does not stop the run.
2. **Fetch every mirrored repository.** One that finished within `skip_recent_hours` (72) is skipped, so a run that was cut off and
   started again resumes rather than starting over.
3. **Discover references** in every repository within `reference_depth` of the seed whose default branch moved since it was last scanned.
4. **Mirror the new repositories**, and scan those still within `reference_depth`.
5. **Write the report.**

Steps 2 to 4 share one priority queue, ordered by tier then depth (below). `concurrency` workers clone and scan while the main thread
owns the queue and the state.

## The pool and its tiers

| Tier | What | Order dropped when the budget fills |
| --- | --- | --- |
| owned | repositories the account owns, its organisations' included; the include list | last |
| starred | starred by the account | |
| dependencies of owned | named directly by an owned repository | |
| owned or starred by followed | owned or starred by an account it follows | |
| other dependencies | every other reference | first |

A repository's tier and depth are the lowest any of its reasons gives it, and every reason is recorded (S4): `owned`, `starred`,
`owned-by <login>`, `starred-by <login>`, `referenced <repository>` at a depth, `include`, `manual`. The include list (`lxc_gitlab_mirror_include`) is always
mirrored, whatever the size or the budget. The exclude list is never mirrored. Nothing is removed automatically (S3): an unstar or an
unfollow leaves the mirror copy in place.

## References

A mirrored repository's default branch is read from the local clone, so scanning costs no GitHub API requests (D1). A reference is any
of these (D2):

| Source | Read from |
| --- | --- |
| Submodules | `.gitmodules` (relative URLs resolved against the repository's own) |
| CI (only with `scan_workflows`) | `.github/workflows/*.yml`, and `uses: owner/repo@ref` in them and in `action.yml` |
| Manifests and lockfiles | `package.json`, `package-lock.json`, `requirements*.txt`, `pyproject.toml`, `Pipfile`, `poetry.lock`, `uv.lock`, `go.mod`, `Cargo.toml`, `Cargo.lock`, `Gemfile`, `Gemfile.lock`, `*.gemspec`, `*.csproj`/`*.fsproj`/`*.vbproj`, `packages.config`, `Directory.Packages.props`, `pom.xml`, `build.gradle(.kts)`, `Package.swift`, `Package.resolved`, Ansible's `requirements.yml` and `galaxy.yml` |
| Imports | Go, Python and JavaScript/TypeScript source. The standard library and the repository's own modules are left out. A Java, C#, Rust or Ruby import does not lead to a package, so those are read from their manifests |
| Any text file | every bare forge path (`github.com/<owner>/<name>`) and every URL naming a repository: on GitHub, GitLab, Bitbucket, Codeberg, sourcehut, Gitea, Salsa, Framagit, Gitee or SourceForge, as `https://<forge>/<owner>/<name>`; on any other host only with a `.git` suffix or in a git context, so a documentation link is never taken for a repository |

Binary files are skipped, and so are text files over `max_scan_file_kb` (1024) or manifests over `max_manifest_kb` (16384). A package
name is resolved to its source repository through [deps.dev](https://deps.dev) (npm, PyPI, Go, Cargo, Maven, NuGet, RubyGems), and the
answer is cached for `deps_cache_days` (30) (D3). An Ansible collection or role is resolved through [Galaxy](https://galaxy.ansible.com).
An index that does not answer is asked again by the next run, never recorded as "no repository". Go modules and Swift packages that name their repository are used directly. A
reference that resolves to nothing is listed in `unresolved.txt` beside the report (D4). References are followed to any public HTTPS git
host, or only to `reference_hosts` when that is set (D8). An IP address or a private name (`.lan`, `.internal`, …) is never followed, so
a mirrored text cannot point the service at the network it runs in.

`reference_depth` says how far: `1`, the default, mirrors what the seed names and does not follow what those name in turn; `0` follows
to the end, which in practice is most of public GitHub. A dead reference is asked about again once in `deps_cache_days`.

## Identity and the GitLab path

A repository's identity is `host/owner/name`, lower-cased (D6). For GitHub it is the canonical name `gh api repos/<owner>/<name>`
returns. A rename is recorded as a redirect, and the old identity's status becomes `renamed`. Forks are separate repositories.

Each repository is the private project `mirror/<host>/<owner>/<name>` (M2). **The escape rule:** a path segment GitLab accepts as it is
stays as it is. GitLab accepts a segment that is lower-case `[a-z0-9]` with single `.`, `_` or `-` between them, does not end in `.git`
or `.atom`, and is not one of GitLab's reserved project routes. Any other segment becomes its characters outside `[a-z0-9]` collapsed to
`-`, trimmed, then `-` and the first 8 hex digits of the SHA-256 of the lower-cased original. So `.github` becomes `github-<8 hex>`,
and two different names never meet. The `gitconfig` file in `mirror/reports` lists the per-repository `insteadOf` line for each escaped
name, beside one line per host for all the rest (M5).

## What is kept

- **Everything, always** (M1): all branches, all tags, full history. The service fetches upstream into a scratch namespace, moves each
  local branch and tag to its upstream tip, and pushes `refs/heads/*` and `refs/tags/*` to GitLab.
- **Nothing is pruned** (M3). (When upstream replaces a branch `a` with branches `a/…`, git cannot hold both: `a` stays as its backup tag.) A branch or tag deleted upstream stays. A branch that moves other than fast-forward (a force-push), and any
  tag that moves, keeps its old tip as the tag `mirror-backup/<UTC time>/heads/<branch>` or `…/tags/<tag>`.
- **Git LFS objects** of a repository whose `.gitattributes` uses LFS are fetched and pushed with it. Objects upstream has lost are a
  warning in the report, and the git history is mirrored without them. **Release files** are copied, as
  GitLab generic packages (`release/<tag>/<file>`), for repositories on `release_include` only. Wikis, issues and pull requests are not
  copied (M7).
- Each repository is worked on in a transient clone that is filled from GitLab, then from upstream, and deleted afterwards. Set
  `keep_work_clones` to keep them, at the cost of a second copy of everything.

## Storage

The budget (`budget_gb`, `0` by default: none) and the free-space reserve (`free_reserve_percent`, room for repacking) stop **new** repositories. Existing ones
keep updating, and each skipped repository is reported (ST2, ST6). A run stops before free space falls under half the reserve. One
repository over `max_repo_gb` (`0` by default: no limit) is skipped unless it matches `size_allow` (ST4). A new repository's size is the one GitHub reports
before the clone, or the clone's own size for other hosts.

## Status (R2)

| Status | Meaning |
| --- | --- |
| `pending` | known, not mirrored yet |
| `current` | mirrored and fetched by the last run |
| `failing` | failed in `failing_after_runs` (2) runs in a row; each run tries `attempts` (3) times with backoff (R1) |
| `upstream-gone` | upstream answers that the repository does not exist; the copy stays |
| `access-lost` | a private repository the token can no longer read; the copy stays |
| `renamed` | renamed upstream; the new name is mirrored |
| `skipped-size` / `skipped-budget` | not added: over the per-repository limit, or the budget or the reserve |
| `excluded` | on the exclude list |

## The report (R3, R4, R5, ST5, A6)

Each run commits `latest.md`, `reports/<date>.md`, `unresolved.txt` and `gitconfig` to `mirror/reports`. The report gives counts of
repositories added, updated, unchanged, failed, gone upstream, dead references, skipped and renamed. It also shows storage by tier,
growth since the last run, the budget and free space, every failure and integrity error, the token's expiry, and the GitHub API calls
made. A failed run, an integrity error, an expiring token or a failure ratio over `notify_failure_ratio` opens an issue in the same
project. `notify_webhook` also receives it, if set. Every repository is checked with `git fsck` once in `fsck_period_weeks` (4) weeks, on
the copy GitLab serves.

## Rate limits and tokens (A1 to A6)

Every GitHub call is `gh api --include`. The service reads `x-ratelimit-remaining` and `x-ratelimit-reset`, sleeps until the window resets
below 100 remaining, and honours `Retry-After` on a secondary limit. Mirrored repositories are fetched without an API call; the API
explains a fetch that fails. A rejected GitHub or GitLab token fails the run loudly. Both tokens reach the unit as `systemd` credentials,
`gh` through `GH_TOKEN`, and `git` through `GIT_CONFIG_*` environment variables, so neither appears in an argument list, a URL or a log line.

## Commands

Run inside the CT (`pct exec <vmid> -- …`). A run or one repository goes through its unit, so it runs as the service user with its
credentials; the queries read the state database.

| Command | Does |
| --- | --- |
| `systemctl start gitlab-mirror-sync@run.service` | a full run now |
| `systemctl start gitlab-mirror-sync@dry-run.service` | the dry run: the seed per tier with GitHub's sizes, and what earlier runs found per depth; clones nothing, writes nothing to GitLab (S6, ST1). The list is in `<state dir>/dry-run.md` |
| `systemctl start "gitlab-mirror-sync@$(systemd-escape repo=github.com/<owner>/<name>).service"` | one repository, and what it names |
| `gitlab-mirror-sync why <host/owner/name>` | the chain of reasons that put it in the mirror (D7, upwards) |
| `gitlab-mirror-sync dependents <host/owner/name>` | what names it (D7, downwards) |
| `gitlab-mirror-sync status [<status>]` | repositories by status, with the last error |
| `gitlab-mirror-sync gitconfig` | the `insteadOf` lines |
| `gitlab-mirror-sync self-test` | the parsers, the path rule, and a git round trip on local repositories |

`playbooks/sync-gitlab-mirror.yml` starts the first three from the node.
