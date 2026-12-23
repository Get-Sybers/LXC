# 07 — GitLab mirror

Keep a private, offline-usable GitLab copy of every repository you depend on, with full history, refreshed once a week. The pool is what
your GitHub account owns (with the organisations you administer), what you have starred, what each account you follow owns or has
starred, and every repository any of those names in its text, manifests, submodules or imports.

GitLab Community Edition runs **natively in a hardened Debian LXC** from GitLab's own package, with no Docker and no SSH. A sync service
inside the same container does the mirroring, because GitLab's pull mirroring is a paid feature. The service is `gitlab-mirror-sync`,
and it makes every GitHub call through the `gh` CLI. The template bake installs both ([`templates/gitlab-mirror`](../../templates/gitlab-mirror/README.md));
the node creates the CT, with its persistent data on a separate mount, and does nothing but configure GitLab, create the bot, store the
tokens and arm the weekly timer. What the service does on each run is [`doc/reference/gitlab-mirror-sync.md`](../reference/gitlab-mirror-sync.md).

## Moving parts

| Piece | What it is |
| --- | --- |
| `templates/gitlab-mirror` + `.github/workflows/templates.yml` | The released template: Debian 13 with `gitlab-ce` (not configured), `gh`, `git-lfs`, the sync program, its user and units, the baseline; published as `ghcr.io/<owner>/lxc/gitlab-mirror:v<version>` ([build-a-template.md](build-a-template.md)). |
| `lxc_guest` role | Pulls the image, creates the CT (unprivileged, ownership-marked) with the persistent data as mount point `mp0`, reaches it over `pct exec`, re-asserts the baseline. |
| `lxc_gitlab_mirror` role + `deploy-gitlab-mirror.yml` | `server` writes `gitlab.rb`, reconfigures, creates the `mirror` group and its bot through GitLab's API, stores both tokens and arms `gitlab-mirror-sync.timer`. |
| `sync-gitlab-mirror.yml` | Starts a dry run, a full run or one repository by hand. |
| `inventory/group_vars/all/gitlab_mirror.yml` | The placement: CT id, `net0`, the external URL, the allowed sources, the data directory or volume, the budget, the schedule, the include and exclude lists. |
| `inventory/secrets/gitlab-mirror.yml` (vaulted) | GitLab's initial administrator password, the read-only GitHub token, an optional certificate. |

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

The mirror uses this one token and no other. A fine-grained token reads the private repositories of one owner, your account, so the
public repositories of the organisations you administer are mirrored and their private ones are listed as failing in the report.

## Step 2 — Fill in the vaulted secrets file

```bash
cd inventory/secrets
cat > gitlab-mirror.yml <<'YAML'
---
lxc_gitlab_mirror_root_password: "<GitLab's initial administrator password, 12 characters or more>"
lxc_gitlab_mirror_github_token: "<the token from step 1>"
YAML
ansible-vault encrypt gitlab-mirror.yml
```

Without a certificate in the file, `server` generates a self-signed one for the external URL's host (ten years). Clients then need that
certificate (`pct exec <vmid> -- cat /etc/gitlab-mirror/gitlab-ca.pem`) in their trust store or in `http.sslCAInfo`. A certificate from
your own CA goes in the same file as `lxc_gitlab_mirror_tls_cert`, `_key` and, if Debian does not trust its issuer, `_ca`
([`inventory/secrets/README.md`](../../inventory/secrets/README.md)).

## Step 3 — Deploy the GitLab mirror LXC

Run it **on the node** that will host the CT, with a free CT id:

```bash
export PROXMOX_TOKEN_ID='root@pam!ansible' PROXMOX_TOKEN_SECRET='…'
ansible-playbook playbooks/deploy-gitlab-mirror.yml -e lxc_gitlab_mirror_vmid=<id> \
  -e @inventory/secrets/gitlab-mirror.yml --ask-vault-pass
```

The play creates the CT with its data mount, re-asserts the baseline, and writes `/etc/gitlab/gitlab.rb`. It then runs the first
`gitlab-ctl reconfigure`, which takes several minutes. After that it creates the `mirror` group and the `mirror-bot` account and issues
the bot's token. Last, it stores the GitHub token, writes the sync configuration and arms the weekly timer. It verifies GitLab's
readiness, the bot's access, that GitHub accepts the token, and the timer. A second run reports `changed=0`.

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

The first run takes days at the default concurrency. It can be interrupted (a reboot, `systemctl stop`) and resumes where it stopped,
because every mirrored repository is recorded as it finishes. While it runs, the weekly timer does not start a second one. One
repository, and what it names, can be mirrored at any time with
`-e lxc_gitlab_mirror_sync_action=repo -e lxc_gitlab_mirror_sync_repo=github.com/<owner>/<name>`.

## Step 5 — Use it

- **Browse and search:** `https://<host>/mirror`, signed in as `root` (or an account you add to the `mirror` group as *Reporter*, which
  is read-only). Every project is private.
- **Clone and build offline:** the `gitconfig` file in the `mirror/reports` project holds the `url.<mirror>.insteadOf` lines that point
  `github.com` (and every other mirrored host) at the mirror, including the few repositories whose GitLab path had to be escaped. Include it
  from your `~/.gitconfig` (`[include] path = …`). From then on, `git clone https://github.com/<owner>/<name>` fetches from the mirror.
- **The weekly report:** `mirror/reports`, `latest.md` and `reports/<date>.md`: repositories added, updated, unchanged, failed, gone and
  skipped, storage and growth, unresolved references (`unresolved.txt`), token expiry. A failed run, integrity errors, an expiring token
  or too many failures also open an issue there. GitLab mails it to the group's members once outgoing email is set up
  (`lxc_gitlab_mirror_gitlab_rb_extra`), and `lxc_gitlab_mirror_notify_webhook` receives it as JSON.

## Verify

- From the node: `pct exec <vmid> -- gitlab-ctl status` shows every service `run:`, and
  `pct exec <vmid> -- systemctl list-timers gitlab-mirror-sync.timer` shows the next run.
- Restore test (R6), with the CT's egress cut (`pct exec <vmid> -- nft add rule inet filter output tcp dport 443 ip daddr != 127.0.0.1 drop`,
  or the node's firewall): on a client with the `gitconfig` included and no internet, clone a chosen repository and build it. Then lift
  the block (`pct exec <vmid> -- systemctl reload nftables`).
- `pct exec <vmid> -- gitlab-mirror-sync why github.com/<owner>/<name>` explains why a repository is in the mirror, and
  `… dependents github.com/<owner>/<name>` lists what names it.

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

`lxc_guest` refuses without the confirmation, refuses a CT without its marker, and refuses one whose hostname is not `gitlab-mirror`.
**A data volume is destroyed with the CT**, and every mirrored repository goes with it. A data directory
(`lxc_gitlab_mirror_data_host_dir`) stays, and the next deploy over it brings back the same GitLab: projects, administrator password,
certificate and sync state. Deploy with the same GitLab version or the next one on its upgrade path.
