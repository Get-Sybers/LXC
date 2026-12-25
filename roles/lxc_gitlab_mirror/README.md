# lxc_gitlab_mirror

Deploy a **GitLab Community Edition mirror of every repository a GitHub account depends on** in a hardened Debian LXC. The pool is the
account's own repositories (and those of the organisations it administers), every repository it has starred, every public repository
that an account it follows owns or has starred, and every repository any of those names in its text, manifests, submodules or imports. Each one is a
private GitLab project with all branches, all tags and the full history, fetched again once a week. Nothing is ever pruned or removed.

GitLab does the fetching itself, with the code its own importers use. Keeping a repository up to date is what it charges for, so
`gitlab-mirror-fetch.service`, a small Ruby program run inside GitLab, asks it to. `gitlab-mirror-sync`, a standard-library Python program
under an unprivileged user, decides what is due: once a week it asks GitHub what is new, with the token and at a modest pace, has that
fetched, and looks into it for repositories the mirror does not have yet. **Nothing is ever pushed to an upstream.** The contract of both
(the pool, the path rule, the pace, the statuses, the report, the queries) is
[`doc/reference/gitlab-mirror-sync.md`](../../doc/reference/gitlab-mirror-sync.md).

The image is baked, not installed: `bake` runs inside a build rootfs (from [`templates/gitlab-mirror`](../../templates/gitlab-mirror/README.md)
via `playbooks/bake-template.yml`) and puts GitLab, `gh`, the two programs and their units into the released template. The
container itself is not this role's business: `container`, `connect` and `remove` hand the placement, with the persistent data as
mount point `mp0`, to [`lxc_guest`](../lxc_guest/README.md). `server` runs in the booted CT, refuses a guest without the baseline marker
or without the `gitlab-mirror` template marker at this role's version, and does only the site-specific rest.

- **Privilege:** `secrets`/`container`/`connect`/`remove` run on the Proxmox node, the last three as root; `server` and `sync` run as root
  inside the CT (over `community.proxmox.proxmox_pct_remote`). The sync service runs as `gitlab-mirror`, the fetch service as GitLab's own
  `git`; both get the GitHub token as a `systemd` credential.
- **Collections:** `community.proxmox` (through `lxc_guest`), `onepassword.connect` (through `lxc_onepassword_item`) and `ansible.builtin`.
- **Idempotent:** yes. `server` reports `changed=0` on a settled guest: GitLab is reconfigured only when `gitlab.rb`, the certificate or
  the version changed, and the bot's token is reissued only when it is missing, revoked or within `lxc_gitlab_mirror_bot_token_renew_days`
  of expiry. `bake` is run once per release into a fresh rootfs.
- **Platforms:** Debian trixie CT on **Proxmox VE**. **Min ansible:** 2.19.

## Entry points

| `tasks_from` | Where it runs | What it does |
| --- | --- | --- |
| `bake` | the build rootfs (chroot) | `gh`, `git`, `python3`, `openssl` from Debian; a local empty package that provides `openssh-server`; GitLab's repository signed-by its key after the fingerprint check; `gitlab-ce` at the pinned version, not configured; the two programs (the sync program's self-test must pass, GitLab's own Ruby must read the other), the service user, the units and their wants links; no configuration, no start |
| `secrets` | node | read the GitHub token and GitLab's administrator password from the 1Password items the inventory names, through `lxc_onepassword_item`'s `read`; in memory only |
| `container` | node (`localhost`/`local`) | `lxc_guest` ensure path with this role's placement, the persistent data (`mp0`), the template URL and checksum; the CT joins `gitlab_mirror` |
| `connect` | node | add the running CT to `gitlab_mirror` through `lxc_guest` (no ensure path) |
| `server` | inside the CT | assert the markers, the baked programs, the inputs and that the data path is a mount point; open HTTPS to the allowed sources; place or generate the certificate; write `gitlab.rb` and reconfigure when it changed; create the `mirror` group, its bot and the bot's token through GitLab's REST API; store the GitHub token; write `config.json` and the schedule; start the fetch service and the timer; verify GitLab, both tokens, the fetch service and the timer |
| `sync` | inside the CT | start `run`, `dry-run` or `repo` (one repository) through `gitlab-mirror-sync@.service` |
| `reader` | inside the CT | have the bot issue an access token of the `mirror` group that reads and does not write (scope `read_api`, role Reporter), when there is none, it is revoked or it expires soon; keep it root-only; check what it may do |
| `reader_keep` | node | put that token in the 1Password item the inventory names, through `lxc_onepassword_item`, and GitLab's certificate in `inventory/secrets/gitlab-mirror.crt` |
| `remove` | node | `lxc_guest` `remove` with this role's placement (needs `-e lxc_guest_confirm_destroy=true`); a data volume goes with it, a node directory stays |

## Inputs (selected — full list in `meta/argument_specs.yml`)

| Variable | Default | Description |
| --- | --- | --- |
| `lxc_gitlab_mirror_vmid` | `0` (refused) | CT id; `-e` or the inventory sets it. |
| `lxc_gitlab_mirror_external_url` | `""` (refused) | The `https://` URL people reach GitLab at; its host resolves on the LAN to the CT. |
| `lxc_gitlab_mirror_allowed_sources` | `[]` (any) | Source CIDRs allowed to reach HTTPS; set the LAN's prefix to keep it LAN-only. |
| `lxc_gitlab_mirror_rootfs_gb` / `_cores` / `_memory_mb` | `64` / `2` / `6144` | GitLab itself on the rootfs. Small on purpose: 4096 MB is too little to fetch in, and 8192 or more keeps the largest repositories clear of the limit ([how big to make it](../../doc/howto/deploy-gitlab-mirror.md#how-big-to-make-it)). |
| `lxc_gitlab_mirror_puma_workers` / `_sidekiq_concurrency` / `_gitlab_rb_extra` | `0` / `10` / GitLab's memory lines | What GitLab asks for on a memory-constrained machine: one Puma process, and Ruby and Gitaly handing freed memory back at once. Lines of your own in `_gitlab_rb_extra` replace its default; repeat the default's lines to keep them. |
| `lxc_gitlab_mirror_data_host_dir` | `""` | A node directory mounted at the data path, for data that outlives the CT. Empty: the volume below. |
| `lxc_gitlab_mirror_data_storage` / `_data_gb` / `_data_path` | `{{ lxc_storage }}` / `4096` / `/srv/gitlab-mirror` | Without a node directory, the data volume (`mp0`): local SSD or ZFS, never NFS; grow it with `pct resize`. |
| `lxc_gitlab_mirror_gitlab_version` | `19.7.0` | GitLab CE release the image carries; `server` refuses a template that carries another. Set in `templates/gitlab-mirror/template.yml` for the bake. |
| `lxc_gitlab_mirror_apt_key_fingerprint` | GitLab's package repository signing key | The bake refuses a key with any other fingerprint. |
| `lxc_gitlab_mirror_schedule` | `Sun *-*-* 03:00:00` | When the weekly run starts, in UTC unless a time zone is named at its end; a missed run starts at the next boot. |
| `lxc_gitlab_mirror_requests_per_minute` / `_concurrency` / `_large_repo_gb` | `20` / `2` / `2` | The pace: git requests to any one host, repositories at once, and the size from which one is fetched at a time. |
| `lxc_gitlab_mirror_budget_gb` | `0` (none) | No budget by default: the volume, less the free-space reserve, is the limit. A number caps new repositories; existing ones keep updating. |
| `lxc_gitlab_mirror_free_reserve_percent` | `15` | Free space kept for repacking; a run stops before free space falls under half of it. |
| `lxc_gitlab_mirror_max_repo_gb` / `_size_allow` | `0` (none) / `[]` | One repository above the limit is skipped and reported, unless allowed. |
| `lxc_gitlab_mirror_reference_depth` | `1` | Levels references are followed from the seed; `0` follows them to the end. |
| `lxc_gitlab_mirror_long_list` | `1000` | Links in its text above which a repository is a long list. What only long lists link to is fetched last. |
| `lxc_gitlab_mirror_scan_workflows` | `false` | Whether a repository named only by a GitHub Actions workflow counts as a reference. |
| `lxc_gitlab_mirror_reference_ignore_sources` | `[]` | Repositories mirrored without looking at what they name (a data set that lists tens of thousands). |
| `lxc_gitlab_mirror_lfs_without_token` / `_lfs_max_gb` | `false` / `10` | Whether LFS files GitHub refuses the token (other accounts' repositories) are asked for without it, and the size from which one repository's are left out. |
| `lxc_gitlab_mirror_include` / `_exclude` / `_release_include` | `[]` | `host/owner/name` (globs allowed): always mirrored / never mirrored / release files copied too. |
| `lxc_gitlab_mirror_github_token_item` / `_root_password_item` | `""` | The 1Password items that hold the read-only GitHub token and GitLab's initial administrator password; `_field` names another field than `password`. |
| `lxc_gitlab_mirror_github_token` / `_root_password` | `""` | **Secret.** The values themselves, from a vaulted file, for a site without 1Password. |
| `lxc_gitlab_mirror_reader_item` | `""` | The 1Password item that gets the token `playbooks/issue-gitlab-mirror-reader.yml` issues. Empty: it stays in the CT. |
| `lxc_gitlab_mirror_reader_name` / `_token_days` / `_token_renew_days` | `mirror-reader` / `364` / `30` | What GitLab lists that token as, how long it lives, and from how many days before its end the play issues the next. |
| `lxc_gitlab_mirror_tls_cert` / `_key` / `_ca` | `""` | A certificate for the host (PEM); empty generates a self-signed one the sync service trusts. |

## Dependencies

None declared. `lxc_guest` (`container.yml`, `connect.yml`, `remove.yml`) and `lxc_onepassword_item` (`secrets.yml`, `reader_keep.yml`) are composed at the point of need. PVE API auth is supplied by
the playbook through the `group/community.proxmox.proxmox` module-defaults group reading the documented `PROXMOX_*` environment variables.

## Usage

[`playbooks/deploy-gitlab-mirror.yml`](../../playbooks/deploy-gitlab-mirror.yml) wires the three plays together, and
[`playbooks/sync-gitlab-mirror.yml`](../../playbooks/sync-gitlab-mirror.yml) starts a dry run, a run or one repository by hand;
[`playbooks/issue-gitlab-mirror-reader.yml`](../../playbooks/issue-gitlab-mirror-reader.yml) issues a read-only token; the operator procedure is [`doc/howto/deploy-gitlab-mirror.md`](../../doc/howto/deploy-gitlab-mirror.md).

## Behaviour and security

- **No SSH daemon.** `gitlab-ce` depends on `openssh-server`; the bake satisfies that with a local empty package that provides it and
  conflicts with the real one, and asserts afterwards that `/usr/sbin/sshd` does not exist. Git is served over HTTPS only and
  `gitlab_sshd` stays off.
- **Persistent data.** The repositories, GitLab's database and the sync state live under `lxc_gitlab_mirror_data_path`, owned by accounts
  with fixed ids (`lxc_gitlab_mirror_uids`), and `server` keeps a copy there of `gitlab-secrets.json` and the certificate. With
  `lxc_gitlab_mirror_data_host_dir` set, a CT destroyed and deployed again comes back as the same GitLab, its projects, administrator
  password and certificate included. `server` refuses to start over a database whose keys are gone.
- **Tokens.** The GitHub token stays in 1Password; Ansible reads it when the play runs and stores it in the CT as a root-only file (`0600`),
  which reaches the two units with `LoadCredential=`. The sync program passes it to `gh` through `GH_TOKEN`; the fetch program hands it to
  GitLab as a header for one fetch at a time, and GitLab does not store it. Neither it nor the bot's token appears in an argument list, a URL
  or a log line, and every task that carries one is `no_log`. The bot is not an administrator, may not create personal projects or top-level
  groups, is Owner of the `mirror` group only, and its token cannot write to a repository. `server` reaches GitLab's administrator API with a
  token that lives one day, issued by `gitlab-rails runner` straight into a `no_log` task, never a file, and revoked at the end of `bot.yml`
  whatever happens.
- **A token for others to read with.** The bot's token stays in the CT. A program that searches the mirror gets one of its own from the
  `reader` entry point, which the deploy play never runs. It reads every project of the `mirror` group, your private repositories among
  them, through the API and over `git clone`; it writes to none. The bot issues it, so no administrator token is made for it.
- **Read-only towards the world.** Neither program has a command that writes to an upstream, the GitHub token has read permissions only, and
  `server` switches GitLab's own push mirroring off for the whole instance.
- **GitLab's internals.** The fetch program calls the methods GitLab's importers call, which are not a public API. The image pins the GitLab
  release they were tested with, and the program checks for each by name when it starts.
- **The administrator password** is passed to the first `gitlab-ctl reconfigure` in the environment (`GITLAB_ROOT_PASSWORD`) and is not
  kept in `gitlab.rb` or in `/etc/gitlab/initial_root_password`. Change it in GitLab afterwards; the role never rewrites it.
- **Sandbox.** The sync unit runs with no capabilities, `NoNewPrivileges`, a read-only root with only its state directory writable,
  private `/tmp` and devices, the kernel protections and the `@system-service` syscall filter. The fetch unit runs under the same, with
  GitLab's data directories writable and the sync service's state out of its sight; it answers on a Unix socket only the sync service's group
  can open. GitLab's own supervisor (`gitlab-runsvdir`) starts every GitLab service as root and each drops to its own user, so it keeps its
  capabilities; a drop-in takes away what it never needs (private `/tmp`, no `/home`, kernel modules, logs and clock, realtime, personality).
- **Firewall.** Inbound HTTPS only, restricted to `lxc_gitlab_mirror_allowed_sources` when that is set; egress is open (GitHub, deps.dev
  and every public git host a reference points to).
- **Upgrades** are deliberate: apt pins `gitlab-ce` to the baked version and `skip-auto-reconfigure` stops a package upgrade from
  reconfiguring; a new GitLab release is a new template release, deployed after a container snapshot.

The `gitlab_mirror_negative` Molecule scenario proves `server` stops at the baseline assertion on a guest that carries no marker, before
any change. The `gitlab_mirror_sync` scenario runs the sync program's self-test on the Debian substrate: the parsers, the path rule, and
a rehearsal of weekly runs on local repositories proving that a new star, a change and the dependency a change adds come in by themselves,
that nothing unchanged is fetched, and that a failed or interrupted fetch is made up for. The `gitlab_mirror_reader` scenario runs
`playbooks/issue-gitlab-mirror-reader.yml` whole, with the configuration template and stand-ins for `pct` and for the three GitLab calls it
takes: what is asked for, that a second run asks for nothing, and that a revoked or expiring token is replaced. GitLab's side is proven on a live node.
