# lxc_gitlab_mirror

Deploy a **GitLab Community Edition mirror of every repository a GitHub account depends on** in a hardened Debian LXC. The pool is the
account's own repositories (and those of the organisations it administers), every repository it has starred, every public repository
that an account it follows owns or has starred, and every repository any of those names in its text, manifests, submodules or imports. Each one is a
private GitLab project with all branches, all tags and the full history, fetched again once a week. Nothing is ever pruned or removed.

GitLab's pull mirroring is a paid feature, so a sync service inside the container does the work: `gitlab-mirror-sync`, a standard-library
Python program that makes every GitHub call through the `gh` CLI, runs as the unprivileged `gitlab-mirror` user under a sandboxed
`systemd` unit, and writes to GitLab only as a bot that owns the `mirror` group and nothing else. Its contract (the pool, the path rule,
the statuses, the report, the queries) is [`doc/reference/gitlab-mirror-sync.md`](../../doc/reference/gitlab-mirror-sync.md).

The image is baked, not installed: `bake` runs inside a build rootfs (from [`templates/gitlab-mirror`](../../templates/gitlab-mirror/README.md)
via `playbooks/bake-template.yml`) and puts GitLab, `gh`, `git-lfs`, the sync program and its units into the released template. The
container itself is not this role's business: `container`, `connect` and `remove` hand the placement, with the persistent data as
mount point `mp0`, to [`lxc_guest`](../lxc_guest/README.md). `server` runs in the booted CT, refuses a guest without the baseline marker
or without the `gitlab-mirror` template marker at this role's version, and does only the site-specific rest.

- **Privilege:** `container`/`connect`/`remove` run as root on the Proxmox node; `server` and `sync` run as root inside the CT (over
  `community.proxmox.proxmox_pct_remote`). The sync service runs as `gitlab-mirror`, with both tokens handed to it as `systemd` credentials.
- **Collections:** `community.proxmox` (through `lxc_guest`) and `ansible.builtin`.
- **Idempotent:** yes. `server` reports `changed=0` on a settled guest: GitLab is reconfigured only when `gitlab.rb`, the certificate or
  the version changed, and the bot's token is reissued only when it is missing, revoked or within `lxc_gitlab_mirror_bot_token_renew_days`
  of expiry. `bake` is run once per release into a fresh rootfs.
- **Platforms:** Debian trixie CT on **Proxmox VE**. **Min ansible:** 2.19.

## Entry points

| `tasks_from` | Where it runs | What it does |
| --- | --- | --- |
| `bake` | the build rootfs (chroot) | `gh`, `git`, `git-lfs`, `python3`, `openssl` from Debian; a local empty package that provides `openssh-server`; GitLab's repository signed-by its key after the fingerprint check; `gitlab-ce` at the pinned version, not configured; the sync program (its self-test must pass), its user, its units and the timer's wants link; no configuration, no start |
| `container` | node (`localhost`/`local`) | `lxc_guest` ensure path with this role's placement, the persistent data (`mp0`), the template URL and checksum; the CT joins `gitlab_mirror` |
| `connect` | node | add the running CT to `gitlab_mirror` through `lxc_guest` (no ensure path) |
| `server` | inside the CT | assert the markers, the baked programs, the inputs and that the data path is a mount point; open HTTPS to the allowed sources; place or generate the certificate; write `gitlab.rb` and reconfigure when it changed; create the `mirror` group, its bot and the bot's token through GitLab's REST API; store the GitHub token; write `config.json` and the schedule; verify GitLab, both tokens and the timer |
| `sync` | inside the CT | start `run`, `dry-run` or `repo` (one repository) through `gitlab-mirror-sync@.service` |
| `remove` | node | `lxc_guest` `remove` with this role's placement (needs `-e lxc_guest_confirm_destroy=true`); a data volume goes with it, a node directory stays |

## Inputs (selected — full list in `meta/argument_specs.yml`)

| Variable | Default | Description |
| --- | --- | --- |
| `lxc_gitlab_mirror_vmid` | `0` (refused) | CT id; `-e` or the inventory sets it. |
| `lxc_gitlab_mirror_external_url` | `""` (refused) | The `https://` URL people reach GitLab at; its host resolves on the LAN to the CT. |
| `lxc_gitlab_mirror_allowed_sources` | `[]` (any) | Source CIDRs allowed to reach HTTPS; set the LAN's prefix to keep it LAN-only. |
| `lxc_gitlab_mirror_rootfs_gb` / `_cores` / `_memory_mb` | `64` / `4` / `8192` | GitLab itself on the rootfs; 4 vCPU and 8 GB with the bundled monitoring off. |
| `lxc_gitlab_mirror_data_host_dir` | `""` | A node directory mounted at the data path, for data that outlives the CT. Empty: the volume below. |
| `lxc_gitlab_mirror_data_storage` / `_data_gb` / `_data_path` | `{{ lxc_storage }}` / `4096` / `/srv/gitlab-mirror` | Without a node directory, the data volume (`mp0`): local SSD or ZFS, never NFS; grow it with `pct resize`. |
| `lxc_gitlab_mirror_gitlab_version` | `19.7.0` | GitLab CE release the image carries; `server` refuses a template that carries another. Set in `templates/gitlab-mirror/template.yml` for the bake. |
| `lxc_gitlab_mirror_apt_key_fingerprint` | GitLab's package repository signing key | The bake refuses a key with any other fingerprint. |
| `lxc_gitlab_mirror_schedule` | `Sun *-*-* 03:00:00` | When the weekly run starts; a missed run starts at the next boot. |
| `lxc_gitlab_mirror_budget_gb` | `0` (none) | No budget by default: the volume, less the free-space reserve, is the limit. A number caps new repositories; existing ones keep updating. |
| `lxc_gitlab_mirror_free_reserve_percent` | `15` | Free space kept for repacking; a run stops before free space falls under half of it. |
| `lxc_gitlab_mirror_max_repo_gb` / `_size_allow` | `0` (none) / `[]` | One repository above the limit is skipped and reported, unless allowed. |
| `lxc_gitlab_mirror_reference_depth` | `1` | Levels references are followed from the seed; `0` follows them to the end. |
| `lxc_gitlab_mirror_scan_workflows` | `false` | Whether a repository named only by a GitHub Actions workflow counts as a reference. |
| `lxc_gitlab_mirror_include` / `_exclude` / `_release_include` | `[]` | `host/owner/name` (globs allowed): always mirrored / never mirrored / release files copied too. |
| `lxc_gitlab_mirror_concurrency` | `2` | Clones and fetches at once. |
| `lxc_gitlab_mirror_root_password` | `""` | **Secret, required.** GitLab's initial administrator password. |
| `lxc_gitlab_mirror_github_token` | `""` | **Secret, required.** The read-only GitHub token. |
| `lxc_gitlab_mirror_tls_cert` / `_key` / `_ca` | `""` | A certificate for the host (PEM); empty generates a self-signed one the sync service trusts. |

## Dependencies

None declared. `lxc_guest` is composed at the point of need (`container.yml`, `connect.yml`, `remove.yml`). PVE API auth is supplied by
the playbook through the `group/community.proxmox.proxmox` module-defaults group reading the documented `PROXMOX_*` environment variables.

## Usage

[`playbooks/deploy-gitlab-mirror.yml`](../../playbooks/deploy-gitlab-mirror.yml) wires the three plays together, and
[`playbooks/sync-gitlab-mirror.yml`](../../playbooks/sync-gitlab-mirror.yml) starts a dry run, a run or one repository by hand; the
operator procedure is [`doc/howto/deploy-gitlab-mirror.md`](../../doc/howto/deploy-gitlab-mirror.md).

## Behaviour and security

- **No SSH daemon.** `gitlab-ce` depends on `openssh-server`; the bake satisfies that with a local empty package that provides it and
  conflicts with the real one, and asserts afterwards that `/usr/sbin/sshd` does not exist. Git is served over HTTPS only and
  `gitlab_sshd` stays off.
- **Persistent data.** The repositories, GitLab's database and the sync state live under `lxc_gitlab_mirror_data_path`, owned by accounts
  with fixed ids (`lxc_gitlab_mirror_uids`), and `server` keeps a copy there of `gitlab-secrets.json` and the certificate. With
  `lxc_gitlab_mirror_data_host_dir` set, a CT destroyed and deployed again comes back as the same GitLab, its projects, administrator
  password and certificate included. `server` refuses to start over a database whose keys are gone.
- **Tokens.** The GitHub token and the bot's GitLab token are root-only files (`0600`) handed to the sync unit with `LoadCredential=`;
  the program passes them to `gh` through `GH_TOKEN` and to `git` through `GIT_CONFIG_*` environment variables, never in an argument list,
  a URL or a log line. Every task that carries one is `no_log`. The bot is not an administrator, may not create personal projects or
  top-level groups, and is Owner of the `mirror` group only. `server` reaches GitLab's administrator API with a token that lives one day,
  issued by `gitlab-rails runner` straight into a `no_log` task, never a file, and revoked at the end of `bot.yml` whatever happens.
- **The administrator password** is passed to the first `gitlab-ctl reconfigure` in the environment (`GITLAB_ROOT_PASSWORD`) and is not
  kept in `gitlab.rb` or in `/etc/gitlab/initial_root_password`. Change it in GitLab afterwards; the role never rewrites it.
- **Sandbox.** The sync unit runs with no capabilities, `NoNewPrivileges`, a read-only root with only its state directory writable,
  private `/tmp` and devices, the kernel protections and the `@system-service` syscall filter. GitLab's own supervisor
  (`gitlab-runsvdir`) starts every GitLab service as root and each drops to its own user, so it keeps its capabilities; a drop-in takes
  away what it never needs (private `/tmp`, no `/home`, kernel modules, logs and clock, realtime, personality).
- **Firewall.** Inbound HTTPS only, restricted to `lxc_gitlab_mirror_allowed_sources` when that is set; egress is open (GitHub, deps.dev
  and every public git host a reference points to).
- **Upgrades** are deliberate: apt pins `gitlab-ce` to the baked version and `skip-auto-reconfigure` stops a package upgrade from
  reconfiguring; a new GitLab release is a new template release, deployed after a container snapshot.

The `gitlab_mirror_negative` Molecule scenario proves `server` stops at the baseline assertion on a guest that carries no marker, before
any change. The `gitlab_mirror_sync` scenario runs the sync program's self-test on the Debian substrate: the parsers, the path rule, and
a round trip on local repositories proving that a branch deleted upstream is kept, that a force-push, a moved tag and a branch replaced
by a directory of branches keep their old tips, and that a reference is mirrored but not followed further.
