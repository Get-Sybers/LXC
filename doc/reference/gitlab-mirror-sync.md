# gitlab-mirror-sync

The two services of the GitLab mirror ([`lxc_gitlab_mirror`](../../roles/lxc_gitlab_mirror/README.md)): what a weekly run does, which
repositories are in the pool, where each one lands in GitLab, what is kept, and what the report says.

| Service | Runs as | Does |
| --- | --- | --- |
| `gitlab-mirror-sync@.service` | `gitlab-mirror`, unprivileged | Decides **what** is mirrored and **when**: asks GitHub what is new, looks into repositories for what they name, keeps the queue, the pace and the report. [`gitlab_mirror_sync.py`](../../roles/lxc_gitlab_mirror/files/gitlab_mirror_sync.py), standard library only, with the `gh` and `git` the template carries. |
| `gitlab-mirror-fetch.service` | `git`, GitLab's own user | Has **GitLab** fetch one repository when the first service asks for it. [`gitlab_mirror_fetch.rb`](../../roles/lxc_gitlab_mirror/files/gitlab_mirror_fetch.rb), run inside GitLab by `gitlab-rails runner`. |

**Nothing is ever pushed to an upstream.** Neither program has a command that writes to one, the GitHub token is read-only, and GitLab's own
push mirroring is switched off for the whole instance.

## Why GitLab does the fetching

GitLab Community Edition imports a repository but does not keep it up to date: pull mirroring and the GitHub importer's continuous sync need
a Premium licence, and that importer takes classic tokens only. The code that fetches is in the free edition all the same, so
`gitlab-mirror-fetch` does for every change what GitLab's importers do once, with what they use: `Repository#fetch_as_mirror` for the branches
and tags, the LFS import services for LFS objects, the housekeeping service and the caches afterwards. Gitaly reads from the upstream straight
into the project. It takes the objects into quarantine, checks each one, and moves all branches and tags at once. There is no second copy of a
repository and nothing to hand over.

These are GitLab's internal interfaces, not its public API. The image pins the GitLab release they were tested with, and the service checks for
each of them by name when it starts: a release that lacks one is refused then, not in the middle of a run.

## A run

`gitlab-mirror-sync.timer` starts `gitlab-mirror-sync@run.service` once a week (`lxc_gitlab_mirror_schedule`; `Persistent=true`, so a
run missed while the host was off starts at the next boot). A run takes a lock, so two never overlap. It does five things:

1. **Ask GitHub what is new.** The seed is listed with `gh api`: `user/repos` (owned), the repositories of every organisation where the
   account's membership is `admin` (owned), `user/starred`, and `users/<login>/repos` and `users/<login>/starred` for every account in
   `user/following`. The listing says when each repository was last pushed to. Every other GitHub repository in the mirror is asked about a
   hundred to a request (GraphQL). An account that no longer answers is reported and does not stop the run.
2. **Enter every name in the web** (below), and ask GitHub about the ones it was never asked about.
3. **Fetch what moved, and what is not there yet.** A repository on GitHub whose last push the mirror has is not touched, and neither is one
   whose last push was made before the last fetch began: that push came with it. A repository on another host is fetched by every run, since
   only a fetch tells whether it changed; one with nothing new costs one request.
4. **Look into it.** Within `reference_depth` of the seed, a repository whose default branch moved is searched for what it names. What it
   names joins the web at once, so a new dependency comes in with the change that names it.
5. **Report.**

Steps 2 to 4 go on side by side. The queue of what is to be fetched is ordered by tier, then depth (below), then size, the smallest first: a
few giants take up most of a pool, so a disk that does not hold all of it holds nearly all of its repositories this way. A run that was cut off
and is started again goes on where it stopped, because every repository is recorded as it finishes. It does not ask about a name again that
was answered, and a repository on another host that came in less than a day ago is left for the next run.

## The web

Everything the mirror knows of is in one web: the repositories, what puts each one in the pool, what names what, which name leads to which
repository, and which repository was made from which. The web is what feeds the queue. A name has to go through it before anything is fetched
for it, so the queue holds each repository once, however many texts name it and whatever they call it:

| In the web | Is |
| --- | --- |
| a repository | what GitHub knows under this very name, or a repository on another host. It is what is fetched |
| another name | a link to the repository. GitHub says so for one that was renamed or moved; the rest are ways of writing: capitals, a `.git` or `.wiki.git` at the end, another host of the same forge, `gopkg.in/<owner>/<name>.v2` for `github.com/<owner>/<name>` |
| a dead name | nothing is there. It is asked about again once in `deps_cache_days` |

**Forks.** The web notes of every fork what it is a fork of, and that is all it does with that. A fork is mirrored when it is in the pool, like
any other repository: the account or one it follows has it or has starred it, or a repository of the pool names it. It brings in neither its
original nor other forks of the same repository; those come in when they are in the pool themselves. `forks.txt` beside the report lists the
forks, what each is a fork of, and whether the mirror has that too.

GitHub is asked about new names fifty to a request, while repositories are being fetched, and about fewer when nothing else is left to do or
when one of them is more wanted than what waits. When a release reads names otherwise than the one before, its first run puts the names in line
that are in the web already, and looks into the repositories the mirror has once more, beside everything else and without fetching them. Until
then, what they name waits in the last tier.

## The pool and its tiers

| | Tier | What |
| --- | --- | --- |
| 1 | owned | repositories the account owns, its organisations' included; the include list |
| 2 | starred | starred by the account |
| 3 | named by owned | everything an owned repository names |
| 4 | owned or starred by followed | owned or starred by an account it follows |
| 5 | dependencies | what a repository of these needs: a submodule, a requirement, an import |
| 6 | links | what the text of one links to, a README for instance |
| 7 | links only long lists have | what nothing else in the pool names |

The tiers are the order in which repositories are fetched, and everything in the pool is. Should the disk fill up, the last tiers are what
stays out.

A **long list** is a repository whose text links to more than `long_list` (1000) others: a data set, a package index, a collection of links. A
handful of them can name more repositories than everything else together, which is why what only they have comes last. A list is mirrored
like any other repository, and what it links to moves up as soon as something else names it.

A repository's tier and depth are the lowest any of its reasons gives it, and every reason is recorded (S4): `owned`, `starred`,
`owned-by <login>`, `starred-by <login>`, `needed by <repository>`, `linked by <repository>` or `listed by <repository>` (a long list) at a
depth, `include`, `manual`. The include list (`lxc_gitlab_mirror_include`) is always mirrored, whatever the size or the budget. The exclude
list is never mirrored. Nothing is removed automatically (S3): an unstar or an unfollow leaves the mirror copy in place.

## References

The files at a repository's default branch are read back from GitLab, so looking into one costs GitHub nothing (D1). A reference is any of
these (D2). The first three are dependencies, the last two are links; what a repository names both ways is a dependency:

| Source | Read from |
| --- | --- |
| Submodules | `.gitmodules` (relative URLs resolved against the repository's own) |
| Manifests and lockfiles | `package.json`, `package-lock.json`, `requirements*.txt`, `pyproject.toml`, `Pipfile`, `poetry.lock`, `uv.lock`, `go.mod`, `Cargo.toml`, `Cargo.lock`, `Gemfile`, `Gemfile.lock`, `*.gemspec`, `*.csproj`/`*.fsproj`/`*.vbproj`, `packages.config`, `Directory.Packages.props`, `pom.xml`, `build.gradle(.kts)`, `Package.swift`, `Package.resolved`, Ansible's `requirements.yml` and `galaxy.yml` |
| Imports | Go, Python and JavaScript/TypeScript source. The standard library and the repository's own modules are left out. A Java, C#, Rust or Ruby import does not lead to a package, so those are read from their manifests |
| Any text file | every bare forge path (`github.com/<owner>/<name>`) and every URL naming a repository: on GitHub, GitLab, Bitbucket, Codeberg, sourcehut, Gitea, Salsa, Framagit, Gitee or SourceForge, as `https://<forge>/<owner>/<name>`; on any other host only with a `.git` suffix or in a git context, so a documentation link is never taken for a repository |
| CI (only with `scan_workflows`) | `.github/workflows/*.yml`, whose text counts then, and `uses: owner/repo@ref` in them and in `action.yml`, which is a dependency |

Binary files are skipped, and so are text files over `max_scan_file_kb` (1024) or manifests over `max_manifest_kb` (16384). A package
name is resolved to its source repository through [deps.dev](https://deps.dev) (npm, PyPI, Go, Cargo, Maven, NuGet, RubyGems), and the
answer is cached for `deps_cache_days` (30) (D3). Where the index has no source repository for a package, its issue tracker or home page is
taken when that is on a forge. A Go import path is looked up from its full length to its first part, and what a shorter path leads to is
remembered for every package below it; `golang.org/x/<name>` and `gopkg.in/…` are the GitHub repositories they stand for, and the repository's
own module is not looked up. An Ansible collection or role is resolved through [Galaxy](https://galaxy.ansible.com).
An index that does not answer is asked again by the next run, never recorded as "no repository". A package name that leads nowhere is listed
in `unresolved.txt` beside the report (D4). References are followed to any public HTTPS git host, or only to `reference_hosts` when that is
set (D8).

`reference_depth` says how far: `1`, the default, mirrors what the seed names and does not follow what those name in turn; `0` follows
to the end, which in practice is most of public GitHub. A dead reference is asked about again once in `deps_cache_days`.

A repository on `reference_ignore_sources` is mirrored without looking at what it names. That is for data sets: one that lists every project
with a security advisory names tens of thousands that nothing else in the pool has to do with.

An IP address or a private name (`.lan`, `.internal`, …) is never followed, and a name that leads into a private network is refused by GitLab's
own check when it fetches, so a mirrored text cannot point the mirror at the network it runs in.

## Identity and the GitLab path

A repository's identity is `host/owner/name`, lower-cased (D6). For GitHub it is the name GitHub answers with. A rename is recorded as a
redirect, and the old identity's status becomes `renamed`. When the mirror has the repository already, its GitLab project moves to the new
path with everything it holds, and GitLab redirects the old one. Forks are separate repositories.

Each repository is the private project `mirror/<host>/<owner>/<name>` (M2). **The escape rule:** a path segment GitLab accepts as it is
stays as it is. GitLab accepts a segment that is lower-case `[a-z0-9]` with single `.`, `_` or `-` between them, does not end in `.git`
or `.atom`, and is not one of GitLab's reserved project routes. Any other segment becomes its characters outside `[a-z0-9]` collapsed to
`-`, trimmed, then `-` and the first 8 hex digits of the SHA-256 of the lower-cased original. So `.github` becomes `github-<8 hex>`,
and two different names never meet. The `gitconfig` file in `mirror/reports` lists the per-repository `insteadOf` line for each escaped
name, beside one line per host for all the rest (M5).

The project's description names the upstream and repeats GitHub's description, with the brackets of `[[words]]` and `[wiki_page:words]` put
apart. GitLab reads both as a link to a wiki page. In the free edition a group has no wiki, and GitLab makes no project for such a description.

## What is kept

- **Everything, always** (M1): all branches, all tags, full history.
- **Nothing is pruned** (M3). A branch or tag deleted upstream stays. A branch that moves other than fast-forward (a force-push) keeps its old
  tip as the tag `mirror-backup/<UTC time>/heads/<branch>`, and a tag that moves keeps its own as `…/tags/<tag>` unless a branch still has
  that commit. Git cannot hold both `a` and `a/b`: when upstream replaces one with the other, the old one lives on as its backup tag. Branches
  that dependency bots rewrite all the time (`backup_skip_branches`) keep no old tips.
- **Either object format.** A repository in git's newer SHA-256 format is mirrored in it. (GitLab still calls its support for that format an
  experiment: browsing one may have rough edges, cloning it does not.)
- **Git LFS objects** of a repository whose `.gitattributes` uses LFS are fetched too. The history is mirrored whether or not they can be had.
  What the mirror lacks of them is in the report, and is asked for again by the next run, with two exceptions. GitHub refuses a fine-grained
  token the LFS files of every repository its account does not own, public or not. They stay out, and are counted in the report, unless
  `lfs_without_token` allows those files, and nothing else, to be asked for without the token. The files of one repository are left out when
  they are over `lfs_max_gb` (10), unless the account owns it or it is on the include list, and until that is raised: GitHub does not count
  them in the size it reports.
- **Release files** are copied, as GitLab generic packages (`release/<tag>/<file>`), for repositories on `release_include` only. Wikis, issues
  and pull requests are not copied (M7). GitHub Actions workflows are part of the history and are mirrored with it; GitLab runs nothing.

## Pace

The mirror is in no hurry, and the account it reads GitHub with has other uses:

- GitHub is always asked with the token, for public repositories too. An organisation that refuses the token has its repositories reported, not
  fetched anonymously. (`lfs_without_token`, off by default, is the one exception: LFS files, above.)
- `requests_per_minute` (20) to any one host for git, one request a second at most to GitHub's API. After a query about many repositories,
  GitHub is asked nothing for as long as it took to answer.
- `concurrency` (2) repositories at once; of those over `large_repo_gb` (2), one.
- 1000 of the token's 5000 API requests an hour are left alone. Below that, everything waits until the hour is over; a `Retry-After` is honoured.
- A host that answers "too many requests" is left alone for 15 minutes.
- Bandwidth is capped where Proxmox does it best, on the container's interface: `rate=<megabytes a second>` in `lxc_gitlab_mirror_net0`.

## Storage

The free-space reserve (`free_reserve_percent`, room for git to repack) and the budget (`budget_gb`, `0` by default: none) stop **new**
repositories. Existing ones keep updating, and each skipped repository is reported (ST2, ST6). A run stops before free space falls under half
the reserve. One repository over `max_repo_gb` (`0` by default: no limit) is skipped unless it matches `size_allow` (ST4). A new repository's
size is the one GitHub reports before the fetch; another host does not say.

## Status (R2)

| Status | Meaning |
| --- | --- |
| `pending` | known, not mirrored yet |
| `current` | mirrored, and up to date as of the last run |
| `failing` | failed in `failing_after_runs` (2) runs in a row; each run tries `attempts` (3) times with a pause between (R1) |
| `upstream-gone` | upstream answers that the repository does not exist, or never did; a copy stays |
| `access-lost` | a private repository the token can no longer read; the copy stays |
| `renamed` | another name of a repository, which is mirrored under its own |
| `skipped-size` / `skipped-budget` | not added: over the per-repository limit, or no room; added once there is |
| `excluded` | on the exclude list |

## The report (R3, R4, R5, ST5, A6)

Each run commits `latest.md`, `reports/<date>.md`, `unresolved.txt`, `forks.txt` and `gitconfig` to `mirror/reports`. The report gives counts of
repositories added, updated, unchanged, failed, gone upstream, dead references, skipped and renamed, and names them, each new one with the
reason it is there. It also shows how far each tier is and what it takes, the budget and free space, the token's expiry, and the GitHub API
requests made. A failed
run, an expiring token, a failure ratio over `notify_failure_ratio` or a damaged repository opens an issue in the same project; while that
issue is open, the next one is a comment on it. `notify_webhook` also receives it, if set.

Integrity is GitLab's own repository check: it verifies every repository object by object once a month, and the report names each one it
found damaged.

## Tokens (A1 to A6)

The GitHub token is a root-only file that reaches both units as a `systemd` credential: `gh` gets it through `GH_TOKEN`, and GitLab gets it
for one fetch at a time, as a header, and does not store it. The bot's GitLab token may use the API and read repositories, and is Owner of the
`mirror` group only. Neither appears in an argument list, a URL or a log line. A rejected token fails the run loudly.

## Commands

Run inside the CT (`pct exec <vmid> -- …`). A run or one repository goes through its unit, so it runs as the service user with its
credentials; the queries read the state database.

| Command | Does |
| --- | --- |
| `systemctl start gitlab-mirror-sync@run.service` | a full run now |
| `systemctl start gitlab-mirror-sync@dry-run.service` | the dry run: the seed per tier with GitHub's sizes, and what a run would add and update; fetches nothing, writes nothing to GitLab (S6, ST1). The list is in `<state dir>/dry-run.md` |
| `systemctl start "gitlab-mirror-sync@$(systemd-escape repo=github.com/<owner>/<name>).service"` | one repository, and what it names |
| `gitlab-mirror-sync changes [<day>]` | what came in, moved or failed since a day (since the last run began, when left out) |
| `gitlab-mirror-sync why <host/owner/name>` | the chain of reasons that put it in the mirror (D7, upwards) |
| `gitlab-mirror-sync dependents <host/owner/name>` | what needs it, links to it or lists it (D7, downwards) |
| `gitlab-mirror-sync tiers` | how far each tier is: mirrored, waiting, stored |
| `gitlab-mirror-sync forks [<host/owner/name>]` | the forks in the pool (or those of one repository), and whether the mirror has the original too |
| `gitlab-mirror-sync status [<status>]` | repositories by status, with the last error |
| `gitlab-mirror-sync gitconfig` | the `insteadOf` lines |
| `gitlab-mirror-sync check` | whether GitLab's fetch service answers, and this GitLab has what it needs |
| `gitlab-mirror-sync self-test` | the parsers, the path rule, and a rehearsal of runs on local repositories |

`playbooks/sync-gitlab-mirror.yml` starts the first three from the node.
