# get_sybers.lxc

The hardened LXC tier of the Get-Sybers lab. One role builds every container the same way — unprivileged, no SSH daemon, no container
runtime, reached only through `pct exec` from the Proxmox node — and each service that lives in such a container gets a build role and, where
operators need to put data into it, an API-client role. A container is touched only through the API it serves or through the roles in this
collection: the premise is [`doc/reference/hardened-lxc-premise.md`](doc/reference/hardened-lxc-premise.md), and `scripts/check_lxc_boundary.py` is its
detector.

This content moved here from the cluster collection (`get_sybers.cluster`, [get-sybers/proxmaxxing](https://github.com/get-sybers/proxmaxxing)),
which keeps the node-level operations (Ceph, SDN, the credential vault, Ludus) this tier builds on.

Licence: `AGPL-3.0-only` (see [`LICENSE`](LICENSE), declared in [`galaxy.yml`](galaxy.yml)).

## Install

Everything comes from GitHub: this collection is not on Ansible Galaxy, and nothing it needs has to come from there. Name it in
your own `requirements.yml` as a git source, beside the entries for `community.proxmox` and `onepassword.connect` in this
repository's [`requirements.yml`](requirements.yml):

```yaml
---
collections:
  - name: https://github.com/Get-Sybers/LXC.git
    type: git
    version: v0.1.0
```

```sh
ansible-galaxy collection install --offline -r requirements.yml
```

`--offline` asks no Galaxy server, and names a collection that is needed and not listed.

[`requirements.yml`](requirements.yml) pins what this repository itself runs with; the `galaxy.yml` bounds are what
[`scripts/upgrade_pins.py`](scripts/upgrade_pins.py) raises within.

## Contents

### Roles

| Role | Tier | Purpose |
| --- | --- | --- |
| `lxc_preflight` | node | Admission gate every node-side play includes first: running as root, on a Proxmox VE node, with `pct` present. Its `facts` and `record` entry points read the node (name, cluster, management LAN, bridges, storages, cached templates, guest ids) and write the inventory's As-Is record, `group_vars/all/default.yml`, that the desired-state files point at. |
| `lxc_guest` | node + guest | The one lifecycle: facts, preflight (refuses a privileged request, a foreign CT id, a missing template or bridge), create via `community.proxmox.proxmox`, connect over `proxmox_pct_remote`, post-check from Proxmox; `baseline` inside the guest (purge `sshd`, refuse container runtimes, write the marker); opt-in `remove`. |
| `lxc_onepassword_connect` | build | `bake` puts the `connect-api`/`connect-sync` binaries, units and service user into the template (extracted from the pinned official images; no Docker/OCI); `container` hands the placement and the released template to `lxc_guest`; `server` installs the credentials and starts the units, refusing a guest without the baseline and template markers. |
| `lxc_onepassword_item` | API client | Upsert one item into the Connect vault via `onepassword.connect.generic_item`, under `no_log` — the credential-mirror primitive; `read` reads one field of an item for a play that hands it to a service. |
| `lxc_semaphore` | build | `bake` puts the official Semaphore UI package (verified against the release's checksum), the tools its tasks shell out to, the service user and the unit into the template; `container` hands the placement and the released template to `lxc_guest`; `server` writes `config.json` (SQLite), migrates, creates the administrator and starts the unit, refusing a guest without the baseline and template markers. |
| `lxc_distrobuilder` | build | `bake` builds the pinned distrobuilder release from the Go module (checksum-database verified) into the template beside `debootstrap`, the archive keys and the compressors; `container`/`connect`/`remove` hand the placement to `lxc_guest`; `server` asserts the markers and places the image definitions; `build` runs `distrobuilder build-lxc` on one definition and pulls the tarballs onto the node. |
| `lxc_velociraptor` | build | `bake` unpacks the official Velociraptor release binary (verified against its pinned checksum) and puts it, the service user and the unit into the template; `container` hands the placement and the released template to `lxc_guest`; `server` opens the GUI and frontend ports in the in-guest firewall, generates the self-signed configuration, creates the administrator and starts the unit, refusing a guest without the baseline and template markers. |
| `lxc_ghost9` | build | `bake` builds the GHOSTS server (CERT/SEI NPC/user simulation) from pinned source and installs it as native systemd services (PostgreSQL, the .NET API, the Angular UI on nginx, n8n, Grafana — no Docker); `container` hands the placement and the released template to `lxc_guest`; `server` creates the Postgres role/db, writes the site config, starts all five services, provisions n8n and verifies, refusing a guest without the baseline and template markers. |
| `lxc_gitlab_mirror` | build | `bake` puts GitLab CE (from GitLab's repository, signed-by its pinned key; a local package stands in for its `openssh-server` dependency so no SSH daemon is installed), `gh` and the two mirror services into the template; `secrets` reads the GitHub token from 1Password; `container` hands the placement, with the persistent data (a node directory or a volume) as mount point `mp0`, to `lxc_guest`; `server` writes `gitlab.rb`, reconfigures, creates the `mirror` group and its bot through GitLab's API, stores the tokens and arms the weekly run, refusing a guest without the baseline and template markers; `sync` starts a dry run, a run or one repository by hand; `reader` issues a read-only token for a program that searches the mirror and `reader_keep` puts it in 1Password. Once a week, GitLab itself fetches what is new of everything a GitHub account owns and stars, what the accounts it follows own and star, and every repository those name; nothing is ever pushed to GitHub ([reference](doc/reference/gitlab-mirror-sync.md)). |
| `lxc_ghost9_range` | range | `container`, `baseline`, `server` and `remove` place `lxc_ghost9`'s entry points on one Ludus range's VNet (`r<N>`, the VLAN tag, `10.<N>.<vlan>.<octet>/24`, the bridge's MTU) after the range checks `lxc_guest` does not make and before a placement postcheck through the PVE API; every input is a role default (`lxc_ghost9_range_*`). |

Each role ships `meta/argument_specs.yml` (typed, described inputs), `defaults/main.yml`, a `README.md` stating its contract, and Molecule
coverage under [`extensions/molecule/`](extensions/molecule) (see [Testing](#testing)).

### Templates

Every container is created from a template built here and published as a signed OCI image in GHCR ([`doc/howto/build-a-template.md`](doc/howto/build-a-template.md)).
One directory per template under [`templates/`](templates/README.md):

| Template | Release tag | Carries |
| --- | --- | --- |
| [`op-connect`](templates/op-connect/README.md) | `op-connect/v<template release>` | Debian 13, the `connect-api`/`connect-sync` binaries and units, `opuser`, the baseline (no `sshd`) |
| [`semaphore`](templates/semaphore/README.md) | `semaphore/v<template release>` | Debian 13, the `semaphore` package and unit, `git`/`openssh-client`/`sshpass`/`rsync`/`ansible-core`, the `semaphore` user, the baseline (no `sshd`) |
| [`distrobuilder`](templates/distrobuilder/README.md) | `distrobuilder/v<template release>` | Debian 13, `distrobuilder` built from the Go module, `debootstrap` + the Debian/Ubuntu keys, `gpg`/`dirmngr`, `rsync`, the compressors, the baseline (no `sshd`) |
| [`velociraptor`](templates/velociraptor/README.md) | `velociraptor/v<template release>` | Debian 13, the `velociraptor` binary and `systemd` unit, the `velociraptor` user, the baseline (no `sshd`) |
| [`gitlab-mirror`](templates/gitlab-mirror/README.md) | `gitlab-mirror/v<template release>` | Debian 13, `gitlab-ce` (installed, not configured), `gh`, `git`, the `gitlab-mirror-sync` and `gitlab-mirror-fetch` programs, their user, units and weekly timer, the baseline (no `sshd`) |
| [`ghost9`](templates/ghost9/README.md) | `ghost9/v<template release>` | Debian 13, the GHOSTS stack (PostgreSQL, the .NET API, the Angular UI on nginx, n8n, Grafana) built from source as native `systemd` services, the baseline (no `sshd`) |

[`playbooks/bake-template.yml`](playbooks/bake-template.yml) bakes a manifest into an artifact; [`.github/workflows/release.yml`](.github/workflows/release.yml)
runs it on demand through BalrogsGate's release workflow, which asks the owner every time, and publishes the scanned, signed, attested OCI image
`ghcr.io/<owner>/lxc/<name>:v<version>` in GHCR, tagging `<name>/v<version>` in git (no GitHub Release).
On the node, `lxc_guest` pulls the image into the cache with Proxmox's OCI support (the checksum-pinned tarball is the fallback).

### Playbooks

| Play | Runs on | Does |
| --- | --- | --- |
| [`preflight.yml`](playbooks/preflight.yml) | the node (`localhost`) | `lxc_preflight` gate → read the node's facts → write `inventory/group_vars/all/default.yml` (in place; `-e lxc_preflight_write=additional` for a proposal under `inventory/discovered/`) → list every `CHANGE-ME` left. Needs the credential of the Proxmox API, as a deploy does. Run first on a fresh checkout and after a node change; a second run is `changed=0`. |
| [`deploy-onepassword-connect.yml`](playbooks/deploy-onepassword-connect.yml) | the node (`localhost`) | `lxc_preflight` → ensure the CT → `lxc_guest` baseline inside it → install and verify Connect; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy-semaphore.yml`](playbooks/deploy-semaphore.yml) | the node (`localhost`) | `lxc_preflight` → ensure the CT → `lxc_guest` baseline inside it → configure, migrate, create the administrator, start and verify Semaphore; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy-distrobuilder.yml`](playbooks/deploy-distrobuilder.yml) | the node (`localhost`) | `lxc_preflight` → ensure the CT → `lxc_guest` baseline inside it → assert the baked tools and place the image definitions; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy-velociraptor.yml`](playbooks/deploy-velociraptor.yml) | the node (`localhost`) | `lxc_preflight` → ensure the CT → `lxc_guest` baseline inside it → open the firewall, generate the configuration, create the administrator, start and verify Velociraptor; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy-ghost9.yml`](playbooks/deploy-ghost9.yml) | the node (`localhost`) | `lxc_preflight` → ensure the CT → `lxc_guest` baseline inside it → create the Postgres role/db, write the site config, start all five GHOSTS services, provision n8n and verify; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy_ghost9_range.yml`](playbooks/deploy_ghost9_range.yml) | the node that hosts the Ludus server (`localhost`) | `lxc_ghost9_range` `container` → `baseline` inside the CT → `server`: the same stack as `deploy-ghost9.yml`, placed on one Ludus range's VNet; a consumer runs it by name with every `lxc_ghost9_range_*` input in one vars file (`ansible-playbook get_sybers.lxc.deploy_ghost9_range -e @<vars file>`); `-t destroy -e lxc_guest_confirm_destroy=true` tears it down. |
| [`deploy-gitlab-mirror.yml`](playbooks/deploy-gitlab-mirror.yml) | the node (`localhost`) | `lxc_preflight` → the credentials from 1Password → ensure the CT and its data mount → `lxc_guest` baseline inside it → certificate, `gitlab.rb`, reconfigure, the `mirror` group, its bot and both tokens, the weekly sync, verify; `--tags destroy -e lxc_guest_confirm_destroy=true` tears it down; a data volume goes with it, a data directory stays. |
| [`sync-gitlab-mirror.yml`](playbooks/sync-gitlab-mirror.yml) | the node (`localhost`) | `lxc_preflight` → reach the running CT → start a dry run (the default), a full run (`-e lxc_gitlab_mirror_sync_action=run`) or one repository (`=repo`) through its unit. |
| [`issue-gitlab-mirror-reader.yml`](playbooks/issue-gitlab-mirror-reader.yml) | the node (`localhost`) | `lxc_preflight` → reach the running CT → have the mirror's bot issue a token that only reads the mirror, when there is none or it expires soon → put it in the 1Password item the inventory names, and GitLab's certificate in `inventory/secrets/`. |
| [`build-distrobuilder-image.yml`](playbooks/build-distrobuilder-image.yml) | the node (`localhost`) | `lxc_preflight` → reach the running CT → `distrobuilder build-lxc` on one definition inside it, `SHA256SUMS`, pull the tarballs onto the node. |
| [`reflect-onepassword-credentials.yml`](playbooks/reflect-onepassword-credentials.yml) | anywhere that reaches the Connect API | Read the vaulted [`inventory/secrets/onepassword.yml`](inventory/secrets/onepassword.yml.example) and upsert each credential; idempotent. |
| [`bake-template.yml`](playbooks/bake-template.yml) | a build host, as root (a release, or CI) | Bake `templates/<name>/template.yml` into a sealed `.tar.zst` + `.sha256`; never touches a node. |

The plays carry no configuration of their own: every site-specific value — the node, storage, bridge, CT ids, addresses, the released
template checksums — lives in [`inventory/`](inventory), which `ansible.cfg` points at so no `-i` is needed. The repository carries only
the template of that configuration, [`inventory/example/`](inventory/example); `make config` copies it into place and the copies are
untracked, so no node name, subnet or CT id is ever committed. [`playbooks/preflight.yml`](playbooks/preflight.yml) fills the node's own
values (the node, its storages, bridges and management LAN, the guest ids in use) into the untracked As-Is record
`inventory/group_vars/all/default.yml`, which `lxc.yml` points at; a container's CT id is a run-time input (`-e lxc_<service>_vmid=<id>`),
or a default set in its placement file. The node-side plays run **on**
the Proxmox node as root (`pct` is node-local); PVE API auth comes from the `PROXMOX_*` environment variables
([`inventory/group_vars/all/proxmox_api.yml`](inventory/example/group_vars/all/proxmox_api.yml)).

### Documentation

[`doc/index.md`](doc/index.md) is the entry point: [how-to guides](doc/howto/index.md) (deploy 1Password Connect, Semaphore UI, distrobuilder,
Velociraptor, GHOSTS or the GitLab mirror, build and release a template, add a service) and [reference](doc/reference/index.md) (the hardened-LXC premise and what enforces each rule, the template
manifest, the roles).

## Repository layout

```text
.
├── doc/                  # documentation: index.md, howto/, reference/
├── templates/            # one directory per LXC template: the manifest and its README
├── roles/                # lxc_preflight, lxc_guest, lxc_onepassword_connect, lxc_onepassword_item, lxc_semaphore, lxc_distrobuilder, lxc_ghost9_range, lxc_velociraptor, lxc_ghost9, lxc_gitlab_mirror
├── playbooks/            # preflight, deploy-*, build-*, sync-*, issue-*, reflect-*, bake-template
├── inventory/            # the single config home (hosts, group_vars, secrets examples)
├── extensions/molecule/  # the test scenarios and their Debian substrate
├── scripts/              # check_lxc_boundary, check_pins, upgrade_pins, molecule_lanes, base_template_checksum
├── changelogs/           # antsibull-changelog fragments and the generated changelog
├── meta/, galaxy.yml     # the collection manifest
├── Makefile              # make conform: the local gate CI runs
├── AUTHORS, MAINTAINERS, CONTRIBUTING.md, CODE_OF_CONDUCT.md, SECURITY.md, LICENSE
└── .github/              # workflows (CI, Templates, Release, Links, Update pins, Scorecard), rulesets, issue and PR templates
```

## Development

```sh
make deps        # install pinned collections + test tooling
make config      # copy the configuration template into inventory/ (untracked)
ansible-playbook playbooks/preflight.yml   # gate the node, record its facts in inventory/group_vars/all/default.yml, list what is left
prek install     # git hooks (lint, secrets, commit-msg)
make conform     # the full local gate: lint, pins, boundary, sanity, molecule, changelog, build
make upgrade     # raise every pin to its galaxy.yml ceiling, then re-run conform
```

Every Monday the `Update pins` workflow raises the pins that can be raised, the pre-commit hook revisions and the collection pins, and
opens one pull request with the raise, which the checks then judge like any other. It opens it with a personal access token of the
repository's owner, because a pull request opened with a workflow's own token starts no CI run. The token is a fine-grained one for this
repository, with read and write access to contents and pull requests. It is the secret `UPDATE_PINS_TOKEN` of the environment
`update-pins`, which only the default branch may use, and the job that is given it runs nothing but the runner's own `gh` and `jq`.

### Testing

Molecule drives every role against a throwaway, digest-pinned Debian 13 container (the `community.docker` driver — a Proxmox node and a
Debian CT are both Debian), configured once in [`extensions/molecule/config.yml`](extensions/molecule/config.yml); each scenario overrides
only its own playbooks. The container is disposable test scaffolding — it is not a Proxmox node and never touches the cluster.

- **`default`** (positive): `lxc_guest`'s `baseline` against a substrate that `prepare` gave an SSH server — converge removes it, verify
  proves it, idempotence proves a second run is `changed=0`.
- **`preflight_record`** (positive): `lxc_preflight`'s `record` renders the As-Is record from a committed fixture into a scratch inventory;
  verify reads it back, idempotence proves a second run is `changed=0`. `preflight_facts_negative` proves `facts` refuses to run before the gate.
- **A negative scenario for every role** (`*_negative`): run without the role's live dependency, each role must stop at its own labelled
  assertion — never crash or silently proceed. `onepassword_connect_negative`, `semaphore_negative`, `distrobuilder_negative`, `velociraptor_negative` and `ghost9_negative` are the premise's rule 5 in action:
  `server` refuses a guest without the baseline marker.
- **Roles that mutate a live Proxmox node** (`lxc_guest` create/connect/postcheck/remove) keep their positive path on a real node (the plays
  themselves); the container tier proves their refusal behaviour, and `ansible-lint --profile production` covers the rest.

Run the whole suite with `make molecule` (`molecule test --all`), or one scenario with `molecule test -s <scenario>`.

### CI lanes

The pull-request workflow runs only what a change can affect ([`scripts/molecule_lanes.py`](scripts/molecule_lanes.py) reads the diff): a
docs-only change skips the collection gate and molecule; a role change runs the scenarios that drive that role (so a change to `lxc_guest`
runs every scenario that includes it); a change to what decides a template's image (the files the Version Gate watches) builds that
template with the steps of a release and publishes nothing; a change to anything they all share, the bake play among it, runs
them all. Push to `main`, the nightly schedule and a manual dispatch always run everything. The boundary check runs on every event.

A job that does not run is shown as skipped, and a skipped job proves nothing, so two checks say what the others mean:

- **`all_green`**, which a merge requires, holds every job to what the plan asked of it: a job the plan asked for has to have succeeded,
  and only a job it did not ask for may be skipped.
- **`every changed file is tested`** names each changed file that no CI job runs at all, and fails when there is one: a deploy play (it
  needs a Proxmox node), the release workflow, a workflow that starts on `main` or on a schedule, the configuration template, a ruleset
  file. It does not block a merge, because CI has no means to run those files; it keeps a pull request from looking tested where it is
  not. Such a file is proven on a live node, and the pull request says how.

The planner has a rule for every file in the repository and fails on one it cannot place, so a new kind of file gets its rule, or its
test, in the pull request that adds it.

Every change that touches a plugin needs a fragment in [`changelogs/fragments/`](changelogs/fragments). Releases follow standard 04: merge the
changelog, tag a GitHub release `v<galaxy.yml version>`, the git ref consumers pin; nothing goes to Ansible Galaxy.
