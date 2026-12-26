# 01 — The hardened LXC premise

**Premise:** every container this collection builds is a sealed appliance. It is created unprivileged on a Proxmox node from a plain Debian
template, it runs its service natively under `systemd`, and it is touched in exactly two ways afterwards: through the API the service itself
serves, and through the Ansible roles in this collection, which reach it only by `pct exec` from the node. Nothing else gets in.

One sentence governs the rest: **a container has no door of its own — the node is the door, and the roles here hold the only key.**

## 1. The rules

| # | Rule | Enforced by |
| --- | --- | --- |
| 1 | **Unprivileged, always.** `unprivileged: 1` is a constant of `lxc_guest`, not an input. A request to create a privileged container is refused in preflight; a privileged container found in post-check fails the run. | `lxc_guest` `vars/main.yml`, `preflight.yml`, `postcheck.yml` |
| 2 | **No SSH into a guest.** The guest carries no SSH daemon (`baseline` purges `openssh-server` and refuses an `sshd` binary). Ansible reaches the guest over `community.proxmox.proxmox_pct_remote`, which is `pct exec` on the node. No play or role in this repository sets `ansible_connection: ssh` for a guest, and `raw:` is never used. | `lxc_guest` `baseline.yml`, `connect.yml`; `scripts/check_lxc_boundary.py` |
| 3 | **No container runtime inside a guest.** The service runs as native `systemd` units under an unprivileged system user. Docker, containerd, podman, nerdctl and nested LXC are refused by `baseline` — refused, not removed, because their presence means someone put them there on purpose. | `lxc_guest` `baseline.yml` |
| 4 | **Node-side mechanics live in one role.** Only `lxc_guest` calls `pct`, `pvesh` or `community.proxmox.proxmox`. A service role (`lxc_<service>`) hands its placement to `lxc_guest` and otherwise runs only inside the guest. | `scripts/check_lxc_boundary.py` |
| 5 | **A service role refuses a guest that skipped the baseline.** `baseline` writes a marker (`lxc_baseline_marker_path`); every service role's in-guest entry point asserts it before changing anything. | each `lxc_<service>` role; `scripts/check_lxc_boundary.py` |
| 6 | **The collection owns what it creates, and only that.** `create` stamps an ownership marker into the container description; `preflight` refuses a CT id that exists without it; `remove` is opt-in (`lxc_guest_confirm_destroy=true`), refuses a CT without the marker, and refuses one whose hostname is not the one described. | `lxc_guest` `create.yml`, `preflight.yml`, `remove.yml` |
| 7 | **Interaction with a running service is its API.** Writing data into a service (credentials into 1Password Connect) goes through the service's own API from an `lxc_<service>_item`-style client role, under `no_log`, never by editing files in the guest. | `lxc_onepassword_item`; the service's design |
| 8 | **Secrets and site values are supplied, never stored.** PVE API credentials come from `PROXMOX_*` environment variables; service credentials from a vaulted `inventory/secrets/` file passed with `-e`; node names, storages, CT ids and addresses from the untracked `inventory/` copied from `inventory/example/`; every secret-bearing task is `no_log` and reports shape only. | `inventory/example/`, `.gitignore`, `inventory/secrets/` |
| 9 | **A guest is created only from a released template.** Images are baked in GitHub Actions from a stock Proxmox base, published as signed, attested OCI images in GHCR, and pulled onto the node by the image digest with Proxmox's OCI support (the checksum-pinned release tarball is the fallback). Nothing unverified reaches the template cache, and a service role installs nothing into a running guest: `server` refuses a guest whose template marker is not its own. | `templates/`, `playbooks/bake-template.yml`, `.github/workflows/release.yml`, `lxc_guest` `template.yml`, each `lxc_<service>` `server` |
| 10 | **A guest is reachable only on its service port.** The baseline installs an in-guest `nftables` firewall that default-denies inbound (`policy drop`, with loopback, established/related, ICMP and DHCP allowed) and permits all egress; each service opens only its own ports (`lxc_<service>_firewall_allow`) with an `/etc/nftables.d/*.nft` drop-in. It runs entirely inside the container, so no Proxmox host or cluster firewall state is touched, and `pct exec` management is unaffected. | `lxc_guest` `baseline.yml`, `templates/nftables.conf.j2`; each `lxc_<service>` `server` |
| 11 | **A service runs least-privilege.** Every service unit is sandboxed (no new privileges, all capabilities dropped, read-only root with only its data dir writable, private tmp and devices, kernel protections, a `@system-service` syscall filter), and the container drops the capabilities a sealed appliance never needs (`lxc.cap.drop`, keeping `sys_admin` so the guest's systemd sandboxes work under nesting). | each `lxc_<service>` unit template; `lxc_guest` `create.yml` (`lxc_guest_cap_drop`), `postcheck.yml` |

## 2. What this buys

- **A small, known surface.** A guest answers on its service port and nothing else. There is no SSH key to rotate, no `authorized_keys` to
  audit, no password to leak.
- **One lifecycle.** Every container is created, verified, hardened and destroyed by the same code; a new service is a service role plus a
  placement file, never a second copy of the container mechanics.
- **Loud failure.** Each rule is an assertion with a `fail_msg` that names the fix. Config drift on an existing container is reconciled
  by `create` (`update: true`) and then proved by `postcheck` from Proxmox; what cannot be reconciled in place (a privileged container) fails
  the run.
- **An image is reviewed as an image.** A change under `templates/` or to a role's `bake` entry point is reviewed in its pull request and ships only
  through a release, which is started by hand and which the owner alone can approve; the
  node runs no install step, needs no reach to Docker Hub, and creates every container from bytes whose checksum is in version control.

## 3. What it does not claim

- **It is not a Ludus range asset.** Range containers (the GHOSTS LXC in `get_sybers.range`) are deliberately *unhardened* — that tier's
  premise is "robust, not hardened". They stay in the Ludus source tree and never come here.
- **It is not the cluster tier.** Node-level operations (Ceph, SDN, the credential vault, Ludus) stay in `get_sybers.cluster`
  (`get-sybers/proxmaxxing`). This collection needs only a node, a template, a bridge and an admin PVE API credential from that tier.
- **A guest on two networks is not a router.** `lxc_guest_net1` puts a guest that relays between two networks, a reverse proxy for one, on
  both. Only what its service passes on crosses: the guest's firewall drops every forwarded packet (rule 10), and `postcheck` fails a guest
  that has a second interface nobody asked for.
- **`nesting=1` is not a breach.** Debian 13's systemd 257 needs nested namespaces to boot; the feature is per-guest input
  (`lxc_guest_features`) and the container stays unprivileged. A *container runtime* inside the guest is the thing rule 3 refuses. The more permissive `with-nesting` AppArmor profile this selects is offset by the per-service systemd sandbox and dropped capabilities (rule 11) and the default-deny firewall (rule 10).
- **A package that provides `openssh-server` is not an SSH daemon.** GitLab's package depends on `openssh-server`; the `gitlab-mirror`
  image satisfies that with a local, empty package that provides it, and its bake asserts that no `sshd` exists. Git is served over HTTPS;
  GitLab's own SSH server stays off. Rule 2 holds: nothing in the guest accepts an SSH login.
- **An image builder is not a container runtime.** The `distrobuilder` box builds rootfs tarballs: it chroots into a rootfs it is
  assembling, it never starts a container, and the baseline's `lxc-start` refusal still holds in it. What it produces is the operator's
  artifact; a guest of this collection is still created only from a released template (rule 9).

## 4. Adding a service

The procedure is [`doc/howto/add-a-service.md`](../howto/add-a-service.md). The boundary check is the detector for rules 2, 4 and 5; a
rule with no detector is a suggestion.
