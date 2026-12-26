# 07 — GitLab mirror

Keep a private, offline-usable GitLab copy of every repository you depend on, with full history, refreshed once a week. The pool is what
your GitHub account owns (with the organisations you administer), what you have starred, what each account you follow owns or has
starred, and every repository any of those names in its text, manifests, submodules or imports.

GitLab Community Edition runs **natively in a hardened Debian LXC** from GitLab's own package, with no Docker and no SSH. GitLab does the
fetching itself, with the code of its own importers: its pull mirroring is a paid feature, so a small service inside GitLab asks it to. A
second service, `gitlab-mirror-sync`, decides what is due and when. It asks GitHub what is new once a week, always with your token, at a
modest pace. **Nothing is ever pushed to GitHub.** The template bake installs both ([`templates/gitlab-mirror`](../../templates/gitlab-mirror/README.md));
the node creates the CT, with its persistent data on a separate mount, and does nothing but configure GitLab, create the bot, store the
tokens and arm the weekly timer. What the services do is [`doc/reference/gitlab-mirror-sync.md`](../reference/gitlab-mirror-sync.md).

## Moving parts

| Piece | What it is |
| --- | --- |
| `templates/gitlab-mirror` + `.github/workflows/release.yml` | The released template: Debian 13 with `gitlab-ce` (not configured), `gh`, the two mirror programs, their user and units, the baseline; published as `ghcr.io/<owner>/lxc/gitlab-mirror:v<version>` ([build-a-template.md](build-a-template.md)). |
| `lxc_guest` role | Pulls the image, creates the CT (unprivileged, ownership-marked) with the persistent data as mount point `mp0`, reaches it over `pct exec`, re-asserts the baseline. |
| `lxc_gitlab_mirror` role + `deploy-gitlab-mirror.yml` | `secrets` reads the credentials from 1Password; `server` writes `gitlab.rb`, reconfigures, creates the `mirror` group and its bot through GitLab's API, stores both tokens, starts `gitlab-mirror-fetch.service` and arms `gitlab-mirror-sync.timer`. |
| `sync-gitlab-mirror.yml` | Starts a dry run, a full run or one repository by hand. |
| `issue-gitlab-mirror-reader.yml` | Issues a token that only reads the mirror, for a program that searches it. |
| `inventory/group_vars/all/gitlab_mirror.yml` | The placement: CT id, `net0`, the external URL, the allowed sources, the data directory or volume, the 1Password items, the schedule, the include and exclude lists. |
| `inventory/secrets/onepassword.yml` (vaulted) | The access to your 1Password Connect server. The credentials themselves stay in 1Password. |

## Prerequisites (node side)

- The site configuration in place: `make config`, then `playbooks/preflight.yml`, then replace every `CHANGE-ME` in
  `inventory/group_vars/all/gitlab_mirror.yml` (the external URL and, to stay LAN-only, the allowed sources).
- A DNS name on your LAN for the mirror (e.g. `gitlab-mirror.example.test`) that resolves to the CT's address. Give the CT a fixed address
  in `lxc_gitlab_mirror_net0`, or a DHCP reservation for its MAC (`lxc_guest` derives it from the CT id).
- Local storage with room for the repositories, on local SSD or a local ZFS pool, never NFS. The dry run (step 4) gives the seed's size;
  what the seed names comes on top and can be several times that. Give it either
  a directory on the node (`lxc_gitlab_mirror_data_host_dir`), which outlives the CT, or a volume (`lxc_gitlab_mirror_data_storage` and
  `_data_gb`), which Proxmox creates with the CT, can grow later, and destroys with it.
- The node can reach `ghcr.io` once to pull the image; the CT needs outbound HTTPS to `github.com`, `api.github.com`, `api.deps.dev`, `galaxy.ansible.com` and
  any public git host a reference points to.
- An admin PVE API credential in the environment (`PROXMOX_TOKEN_ID` + `PROXMOX_TOKEN_SECRET`, or `PROXMOX_PASSWORD`).

## Step 1 — Issue the read-only GitHub token

On GitHub: **Settings → Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**.

- **Resource owner:** your account. **Repository access:** All repositories.
- **Repository permissions:** *Contents* read-only and *Metadata* read-only. Nothing with write access.
- **Account permissions:** *Starring* read-only and *Followers* read-only. Together these let the token list your stars and the accounts
  you follow.
- **Expiration:** your choice. The weekly report warns `lxc_gitlab_mirror_token_warn_days` (14) days before it expires, and a rejected
  token fails the run with an issue in `mirror/reports`.

The mirror uses this one token and no other, for every request to GitHub. A fine-grained token reads the private repositories of one owner,
your account, so the public repositories of the organisations you administer are mirrored and their private ones are listed as failing in the
report. It can write nothing.

## Step 2 — Keep the credentials in 1Password

Put the token in an item of the vault your [Connect server](deploy-onepassword-connect.md) serves, and GitLab's initial administrator password
(12 characters or more) in another. Name both items in `inventory/group_vars/all/gitlab_mirror.yml`:

```yaml
lxc_gitlab_mirror_github_token_item: "<the item that holds the token>"
lxc_gitlab_mirror_root_password_item: "<the item that holds GitLab's administrator password>"
```

Each is read from the item's `password` field (`lxc_gitlab_mirror_github_token_field` and `_root_password_field` name another). Ansible reads
them when the play runs, through the access in the vaulted `inventory/secrets/onepassword.yml`, and keeps them in memory; the token reaches the
container as a file only root can read. The vaulted file needs `onepassword_host`, `onepassword_vault_id`, `onepassword_token` and
`onepassword_validate_certs` for this, nothing else ([`inventory/secrets/README.md`](../../inventory/secrets/README.md)).

**To renew the token,** change it in its 1Password item and run the deploy play again.

Without 1Password, pass the values themselves from a vaulted file (`inventory/secrets/README.md` shows it). Without a certificate, `server`
generates a self-signed one for the external URL's host (ten years). Clients then need that certificate
(`pct exec <vmid> -- cat /etc/gitlab-mirror/gitlab-ca.pem`) in their trust store or in `http.sslCAInfo`. A certificate from your own CA goes in
a vaulted file as `lxc_gitlab_mirror_tls_cert`, `_key` and, if Debian does not trust its issuer, `_ca`.

## Step 3 — Deploy the GitLab mirror LXC

Run it **on the node** that will host the CT, with a free CT id:

```bash
export PROXMOX_TOKEN_ID='root@pam!ansible' PROXMOX_TOKEN_SECRET='…'
ansible-playbook playbooks/deploy-gitlab-mirror.yml -e lxc_gitlab_mirror_vmid=<id> \
  -e @inventory/secrets/onepassword.yml --ask-vault-pass
```

The play reads the credentials, creates the CT with its data mount, re-asserts the baseline, and writes `/etc/gitlab/gitlab.rb`. It then runs
the first `gitlab-ctl reconfigure`, which takes several minutes. After that it creates the `mirror` group and the `mirror-bot` account and
issues the bot's token. Last, it stores the GitHub token, writes the configuration, starts the fetch service and arms the weekly timer. It
verifies GitLab's readiness, the bot's access, that GitHub accepts the token, that GitLab can fetch, and the timer. A second run reports
`changed=0`.

### How big to make it

The defaults are small on purpose: two cores and 6144 MB, with what GitLab asks for on a
[memory-constrained machine](https://docs.gitlab.com/omnibus/settings/memory_constrained_envs/): one Puma process, and Ruby and Gitaly
handing freed memory back at once. They were measured on a live mirror of about 19,000 repositories. The figures are the container's memory
use as Proxmox graphs it. That leaves out file cache and the database's shared memory (0.2 to 1 GiB), which the limit has to hold as well.

| Measured | Memory use |
| --- | --- |
| GitLab up with the defaults, nothing fetching | 3.3 GiB |
| The same, a repository of 23 GB coming in beside many small ones, for almost an hour | 4.1 GiB, never over 4.5 |
| The same, one of 67 GB coming in beside small ones, after an hour and still growing | 5.6 GiB |
| The same with two Puma workers and without the memory lines | 4.0 GiB |
| Fetching with room to spare (eight cores, 16 GB, two Puma workers), on average | 5.6 GiB |
| Fetching: nine minutes in ten stayed under | 6.2 to 6.5 GiB |
| Fetching: the highest minute of a day | 6.9 GiB |
| Fetching: the highest half hour of a day and a half | 8.6 GiB |

- **4096 MB is too little.** GitLab was at the limit within ten minutes of fetching. The kernel then killed the fetch service ten times in
  23 minutes, and the run ended because the service had not answered for 15 minutes. Nothing was lost: a fetch that is cut off is asked again.
- **Two cores are enough.** The mirror used half a core on average, fetching included. More cores shorten the bursts.
- **6144 MB carries two repositories at once, but not of every size.** One of 23 GB came in beside many small ones without trouble. While one of
  67 GB came in, memory grew steadily, by about 1 GiB in an hour, until the kernel killed the fetch service and the run ended.
- **One that large stays out, or needs more memory.** Name it in `lxc_gitlab_mirror_exclude`, or set `lxc_gitlab_mirror_max_repo_gb`, which skips
  and reports every repository above it. Where memory is not short, set `lxc_gitlab_mirror_memory_mb` to 8192 or more; how much one of 67 GB
  needs to the end is not measured. The limit is a ceiling, not a reservation: what the mirror does not use stays with the node.
- **Fetching one at a time (`lxc_gitlab_mirror_concurrency`) is no way around it.** Repositories come in by tier and size, so one that does not get
  through would then hold up everything behind it.
- **A changed size is applied to the running container** by the next run of the deploy play, without a restart. A changed GitLab setting
  (`lxc_gitlab_mirror_puma_workers`, `lxc_gitlab_mirror_gitlab_rb_extra`) also reconfigures GitLab, which restarts the services it touches.

## Step 4 — Dry run, then the first run

A dry run lists the seed (what you own, what you starred, what the accounts you follow own and starred) per tier, with the sizes GitHub
reports and the largest repositories. It clones nothing and writes nothing to GitLab:

```bash
ansible-playbook playbooks/sync-gitlab-mirror.yml
```

Size the storage from what it reports: there is no budget by default, so the disk, less the 15% kept free for repacking,
is the limit. A volume is grown on the node with `pct resize <vmid> mp0 +1T`; set `lxc_gitlab_mirror_budget_gb` only to cap it lower. Then start the first run now rather than waiting for the schedule:

```bash
ansible-playbook playbooks/sync-gitlab-mirror.yml -e lxc_gitlab_mirror_sync_action=run
pct exec <vmid> -- journalctl -fu 'gitlab-mirror-sync@*'
```

The first run takes days at the default pace, on purpose (below). It can be interrupted (a reboot, `systemctl stop`): started again, it goes on
where it stopped, because every mirrored repository is recorded as it finishes. While it runs, the weekly timer does not start a second one.
One repository, and what it names, can be mirrored at any time with
`-e lxc_gitlab_mirror_sync_action=repo -e lxc_gitlab_mirror_sync_repo=github.com/<owner>/<name>`.

From then on it keeps itself up to date: once a week it asks GitHub what is new, and has GitLab fetch that and nothing else. A repository you
star, one that an account you follow creates, a push, and a dependency that a push adds all come in with the next run. `pct exec <vmid> --
gitlab-mirror-sync changes` lists what the last one brought.

**The pace** is set to be a good guest on GitHub and on your own line: 20 git requests a minute to any one host
(`lxc_gitlab_mirror_requests_per_minute`), two repositories at once (`lxc_gitlab_mirror_concurrency`), one of the large ones. To cap the
bandwidth too, add `rate=<megabytes a second>` to `lxc_gitlab_mirror_net0`.

## Step 5 — Use it

- **Browse and search:** `https://<host>/mirror`, signed in as `root` (or an account you add to the `mirror` group as *Reporter*, which
  is read-only). Every project is private.
- **Clone and build offline:** the `gitconfig` file in the `mirror/reports` project holds the `url.<mirror>.insteadOf` lines that point
  `github.com` (and every other mirrored host) at the mirror, including the few repositories whose GitLab path had to be escaped. Include it
  from your `~/.gitconfig` (`[include] path = …`). From then on, `git clone https://github.com/<owner>/<name>` fetches from the mirror.
- **The weekly report:** `mirror/reports`, `latest.md` and `reports/<date>.md`: repositories added and why, updated, failed, gone and
  skipped, storage, unresolved references (`unresolved.txt`), forks (`forks.txt`), token expiry. A failed run, a damaged repository, an expiring token
  or too many failures also open an issue there. GitLab mails it to the group's members once outgoing email is set up
  (`lxc_gitlab_mirror_gitlab_rb_extra`, after the memory lines its default carries), and `lxc_gitlab_mirror_notify_webhook` receives it
  as JSON.

## Let a program search it

A program that searches the mirror, an AI agent for example, gets a token of its own that reads and does not write. Name the 1Password item
to put it in, in `inventory/group_vars/all/gitlab_mirror.yml`; the play makes the item when there is none:

```yaml
lxc_gitlab_mirror_reader_item: "<a title for the item>"
```

```bash
ansible-playbook playbooks/issue-gitlab-mirror-reader.yml -e @inventory/secrets/onepassword.yml --ask-vault-pass
```

The Connect token in `onepassword.yml` needs write access to the vault for this. Without an item name the token stays in the container, in
`/etc/gitlab-mirror/reader-token`, which only root can read. The play changes nothing else in the mirror, and a second run reports `changed=0`.

- **The token** is an access token of the `mirror` group with the scope `read_api` and the role *Reporter*. It is in the item's field
  `credential`, beside the URL and its last day. It reads every project of the group, **your private repositories among them**, so give it
  only to a program that may see those.
- **The certificate** to verify GitLab with is written to `inventory/secrets/gitlab-mirror.crt`, unless it is one Debian trusts. It is no secret.
- **The firewall:** the program's address has to be in `lxc_gitlab_mirror_allowed_sources`, when that is set.
- **It lives a year.** Run the play again in its last month and it issues the next one; the old one works until its own end. To end one at
  once, revoke it in GitLab, in the `mirror` group under **Settings → Access tokens**; the next run of the play issues a new one.

GitLab's free edition [searches code](https://docs.gitlab.com/api/search/) in one project at a time, so a program first finds the project by its
path, name or description, and then searches in it.

## Verify

- From the node: `pct exec <vmid> -- gitlab-ctl status` shows every service `run:`, and
  `pct exec <vmid> -- systemctl list-timers gitlab-mirror-sync.timer` shows the next run.
- Restore test (R6), with the CT's egress cut (`pct exec <vmid> -- nft add rule inet filter output tcp dport 443 ip daddr != 127.0.0.1 drop`,
  or the node's firewall): on a client with the `gitconfig` included and no internet, clone a chosen repository and build it. Then lift
  the block (`pct exec <vmid> -- systemctl reload nftables`).
- `pct exec <vmid> -- gitlab-mirror-sync why github.com/<owner>/<name>` explains why a repository is in the mirror, and
  `… dependents github.com/<owner>/<name>` lists what names it, `… forks github.com/<owner>/<name>` its forks. `… tiers` shows how far
  a run is, in the order things are fetched.

## Backups and upgrades

- **Backups:** `vzdump` covers the CT and, with `backup=1` (the default), a data volume. It does not cover a data directory: that is the
  node's own storage to snapshot or copy, and it holds everything needed to deploy the same GitLab again. The second copy belongs on an offline
  disk rotated on a routine. GitLab's own `gitlab-backup create` writes to `<data path>/backups` when an application-level backup is wanted.
- **Upgrades** are deliberate. Snapshot the CT first (`pct snapshot <vmid> pre-upgrade`; ZFS or LVM-thin storage). Then raise the GitLab
  version in `templates/gitlab-mirror/template.yml` along GitLab's upgrade path, publish the template, and redeploy.

## Tear down

```bash
ansible-playbook playbooks/deploy-gitlab-mirror.yml --tags destroy -e lxc_guest_confirm_destroy=true -e lxc_gitlab_mirror_vmid=<id>
```

`lxc_guest` refuses without the confirmation, refuses a CT without its marker, and refuses one whose hostname is not `gitlab-mirror`. It
shuts the CT down before it destroys it, so GitLab closes its database, and stops it by force only when that takes longer than five minutes.
**A data volume is destroyed with the CT**, and every mirrored repository goes with it. A data directory
(`lxc_gitlab_mirror_data_host_dir`) stays, and the next deploy over it brings back the same GitLab: projects, administrator password,
certificate and sync state. Deploy with the same GitLab version or the next one on its upgrade path.
