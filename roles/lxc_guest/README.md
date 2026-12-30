# lxc_guest

The one lifecycle every container in this collection goes through, and the single place the hardened premise
([`doc/reference/hardened-lxc-premise.md`](../../doc/reference/hardened-lxc-premise.md)) is enforced. A service role never calls `pct`, `pvesh` or
`community.proxmox.proxmox` itself: it hands its placement to this role (host side), runs its own tasks inside the guest after this role's
`baseline` (guest side), and the boundary check (`scripts/check_lxc_boundary.py`) refuses anything else.

- **Privilege:** host-side entry points run as root on the Proxmox node (`pct` and `/etc/pve` are node-local); the calls to the Proxmox API are made from `lxc_guest_api_delegate_to`; `baseline` runs as root inside the
  guest over `community.proxmox.proxmox_pct_remote` (`pct exec`).
- **Collections:** `community.proxmox` (`proxmox` to create, start, stop and destroy, `proxmox_vm_info` and `proxmox_storage_contents_info` to read, the
  `proxmox_pct_remote` connection) and
  `ansible.builtin`.
- **API calls** are made from `lxc_guest_api_delegate_to`, by default the host the play runs for. That host needs `proxmoxer`, and a node does
  not have it by itself: a play that delegates the node's part to a node sets it to the host it is started on.
- **Idempotent:** yes. The CT is `state: present` with `update: true` (community.proxmox ≥ 1.0 semantics, pinned explicitly): an absent CT
  is created, an existing one has its config (description, cores, memory, features, net0, net1, onboot, …) reconciled, and a settled one is
  `changed=0`; `baseline` is `changed=0` on a settled guest. `unprivileged` cannot change on an existing CT, so `postcheck` asserts it.
- **Platforms:** Debian (bookworm, trixie) CT on **Proxmox VE**. **Min ansible:** 2.19.

## Entry points

| `tasks_from` | Where it runs | Writes? | What it does |
| --- | --- | --- | --- |
| `main` | node | yes | template → facts → preflight → create (+ start, connect) → postcheck: the ensure path |
| `template` | node | yes | fetch the released template into the `local` cache by its pinned `sha256:` when it is not there; refuses a fetch without the pin |
| `facts` | node | no | node name, `pct`, the template on its storage, the bridge, the CT id's status/config/ownership and the node that has it, the containers of the node; stops when Proxmox does not answer |
| `preflight` | node | no | every precondition below; refuses a privileged request outright |
| `create` | node | **yes** | `community.proxmox.proxmox` create-or-reconcile (`update: true`), the stop signal its systemd shuts down on, the start, `connect`, then the [packet size](#packet-size) of its interfaces |
| `connect` | node | no | asserts the CT is running, waits for its init and boot, `add_host`s it into `lxc_guest_group` over `proxmox_pct_remote`, unless the inventory lists it in that group already |
| `postcheck` | node | no | re-reads the config from the Proxmox API and asserts ownership, hostname, unprivileged, both interfaces' bridge and MAC (and that there is no second one when none is asked for), the packet size where one is named, features, every bind mount and whether it is read-only, onboot |
| `baseline` | **guest** | yes | purges `openssh-server` and any mail server, refuses an SSH daemon or container runtime, writes the baseline marker |
| `remove` | node | **yes** | opt-in destroy: refuses without `lxc_guest_confirm_destroy`, refuses a CT without our marker or with another hostname, gives the CT `lxc_guest_create_timeout` seconds to shut down cleanly first |

## What preflight refuses

- a missing node, a zero CT id, an empty hostname, a template that is not `storage:vztmpl/<file>`, a `net0` without `bridge=`;
- `lxc_guest_unprivileged` overridden to `false` (it is a `vars/` constant; an extra-var can still override it, which is exactly the override
  this assertion exists to catch);
- no `pct` on this host, or a play executing on a node other than `lxc_guest_node` (`pct` is node-local, so every other check would have been
  made against the wrong node);
- a template storage that cannot be listed, or a template that is not on it (nothing here downloads one);
- a bridge that has no interface on this node (a CT on a nonexistent bridge boots looking healthy with no network);
- a `net1` without `bridge=`, or with the name or the MAC of `net0`, and a gateway on both interfaces;
- a bind mount without an absolute source and path, or with a key it does not know (a mistyped `read_only` would mount writable);
- a CT id that exists without this collection's ownership marker, or that is held by a guest on another node.

Ownership is read from the Proxmox API, never with `pct config`, which URL-encodes the description so a marker containing `:` can
never match. A container created before this collection existed carries neither marker and is replaced, not adopted
([deploy-onepassword-connect.md](../../doc/howto/deploy-onepassword-connect.md#a-container-the-cluster-collection-created)).

## Inputs (selected — full list in `meta/argument_specs.yml`)

| Variable | Default | Description |
| --- | --- | --- |
| `lxc_guest_node` | `{{ lxc_node }}` | Proxmox node the CT is created on; the play must run on it. |
| `lxc_guest_vmid` | `0` (refused) | CT id. |
| `lxc_guest_hostname` | `""` (refused) | Hostname of the CT; also its name in the play inventory. |
| `lxc_guest_purpose` | `""` | Free text appended to the description after the marker. |
| `lxc_guest_template` | `{{ lxc_template }}` | `storage:vztmpl/<file>` of a released template. |
| `lxc_guest_template_url` | `{{ lxc_template_url }}` | Where to fetch it when it is not in the cache (empty: never fetch). |
| `lxc_guest_template_checksum` | `{{ lxc_template_checksum }}` | The release's `sha256:`; a fetch is refused without it. |
| `lxc_guest_storage` | `{{ lxc_storage }}` | Rootfs storage (the shared Ceph pool for HA). |
| `lxc_guest_net0` | DHCP on `{{ lxc_bridge }}` | Full Proxmox `net0`; must carry `bridge=`. A `hwaddr=` in it is kept. |
| `lxc_guest_hwaddr` | `""` | The guest's MAC, what the DHCP server leases the address to. Empty: derived from the CT id under the collection's locally administered prefix (`02:4C:58:<id>`), so a recreated guest keeps its lease without anyone recording a value; `postcheck` asserts it from Proxmox. |
| `lxc_guest_net1` | `""` | Full Proxmox `net1`, for a guest on [two networks](#two-networks). Empty: one interface, and a `net1` the CT still has is removed. |
| `lxc_guest_mounts` | `{}` | Extra volumes as Proxmox mount points (`mpN` → `storage:size-in-GB,mp=/path[,backup=1]`), created with the CT and kept across reconciles. |
| `lxc_guest_bind_mounts` | `{}` | Node directories mounted into the guest (`mpN` → `source`, `path`, optional `options`, `read_only`, `keep_owner`), for data that must outlive the CT; never touched by `remove`. See [Directories of the node](#directories-of-the-node). |
| `lxc_guest_features` | `[]` | e.g. `["nesting=1"]` — Debian 13's systemd 257 needs it; the CT stays unprivileged. |
| `lxc_guest_group` | `lxc_guests` | Play-inventory group `connect` adds the CT to. |
| `lxc_guest_baseline_marker` | `{{ lxc_baseline_marker_path }}` | Marker path inside the guest; service roles assert it. |
| `lxc_guest_confirm_destroy` | `false` | `remove` refuses without it. |

The collection variables (`lxc_node`, `lxc_template`, `lxc_template_url`, `lxc_template_checksum`, `lxc_template_cache_dir`,
`lxc_template_release_base`, `lxc_storage`, `lxc_bridge`, `lxc_baseline_marker_path`, `lxc_template_marker_path`) are defined once in
[`inventory/group_vars/all/lxc.yml`](../../inventory/example/group_vars/all/lxc.yml). The constants of the premise — the marker text, `unprivileged`,
the purge list and the forbidden binaries — live in `vars/main.yml` and are not inputs.

## Two networks

```yaml
lxc_guest_net0: "name=eth0,bridge=vmbr0,ip=192.0.2.10/25,gw=192.0.2.1"
lxc_guest_net1: "name=eth1,bridge=vmbr1,ip=192.0.2.150/25"
```

The bridge may be the same one with another `tag=`. `net1` gets a MAC of its own from the CT id (`02:4C:59:<id>`), unless a `hwaddr=` in it
names one. A guest has one default route, so a gateway on both is refused; two DHCP networks that each hand out a gateway cannot be told
apart from here and are yours to avoid. A `net1` that is added, changed or removed takes effect on the running CT.

The guest does not route between the two: the baseline's firewall drops everything that would be forwarded, whatever the node's own
`ip_forward` is. A service's `/etc/nftables.d/` drop-in opens its port on both interfaces unless the rule names one (`iifname "eth1"`).

Taking a part out of `net1`, its gateway for example, is not something `create` reconciles; `postcheck` stops at it and prints the
`pct set` that does it.

## Packet size

A VXLAN zone carries 1450 bytes on a 1500-byte network, and its bridge drops larger packets without a word: connections open, and the first
large answer hangs. Name the size in the interface (`mtu=1450` in `lxc_guest_net0` or `lxc_guest_net1`).

Proxmox sets it from outside, but the ifupdown2 of its Debian template puts every interface back to 1500 at boot. `create` therefore writes the
sizes to ifupdown2's policy in the guest (`/etc/network/ifupdown2/policy.d/lxc-guest.json`) and applies them, and `postcheck` reads them back from
the guest. An interface without an `mtu=` stays at 1500, whatever its bridge carries. A guest that uses ifupdown instead keeps Proxmox's value and
gets no file.

## Directories of the node

| Entry | The directory on the node | In the guest |
| --- | --- | --- |
| `source`, `path` | created if absent; owned by the guest's root as the node maps it, `0755`, on every run | writable |
| … with `keep_owner: true` | must exist; owner, group and mode stay as they are | writable for whoever the owner is in the guest |
| … with `read_only: true` | as `keep_owner`, unless `keep_owner: false` says otherwise | read-only for everyone, the guest's root included |

```yaml
lxc_guest_bind_mounts:
  mp0: {source: /tank/library, path: /srv/library, options: "nodev;noexec;nosuid", read_only: true}
  mp1: {source: /tank/exchange, path: /srv/exchange, keep_owner: true}
```

An unprivileged guest's user 1000 is the node's user 101000: a directory another guest's service writes belongs to such an id, and one
that belongs to an id outside the guest's range (the node's own root) shows up as `nobody` and is reachable as far as its mode lets others.
On a read-only mount Proxmox applies `nodev`, `noexec` and `nosuid` and ignores other `options`. A mount that is added or changed takes a
restart, which `create` does.

## Dependencies

None declared. PVE API auth for the `community.proxmox.proxmox` tasks is supplied by the playbook through the
`group/community.proxmox.proxmox` module-defaults group reading the documented `PROXMOX_*` environment variables
([`inventory/group_vars/all/proxmox_api.yml`](../../inventory/example/group_vars/all/proxmox_api.yml)).

## Usage

A service role wraps the host-side entry points with its own placement (see `lxc_onepassword_connect`'s `container.yml` and `remove.yml`);
the play sequences node side, baseline, service:

```yaml
- name: Create the guest on the node
  hosts: localhost
  connection: local
  gather_facts: false
  module_defaults:
    group/community.proxmox.proxmox:
      api_host: "{{ pve_api_host }}"
      # … PROXMOX_* as in inventory/group_vars/all/proxmox_api.yml …
  tasks:
    - ansible.builtin.include_role:
        name: get_sybers.lxc.lxc_preflight
    - ansible.builtin.include_role:
        name: get_sybers.lxc.lxc_onepassword_connect
        tasks_from: container        # -> lxc_guest with the Connect placement

- name: Harden the guest baseline
  hosts: onepassword_connect
  gather_facts: false
  tasks:
    - ansible.builtin.include_role:
        name: get_sybers.lxc.lxc_guest
        tasks_from: baseline

- name: Configure the service
  hosts: onepassword_connect
  gather_facts: false
  tasks:
    - ansible.builtin.include_role:
        name: get_sybers.lxc.lxc_onepassword_connect
        tasks_from: server           # asserts the baseline marker first
```

## Testing

- `default` (positive, hermetic): `prepare` installs `openssh-server` into the Debian substrate, `converge` runs `baseline`, `verify` asserts
  `sshd` is gone and the marker says `baseline=1`; the idempotence step proves a second run is `changed=0`.
- `guest_negative`: the ensure path off a Proxmox node stops at the `pct` preflight assertion, never in the `proxmox` module, and a
  placement that cannot be what was meant (`net1`, the bind mounts) stops at the assertion that says why.
- `guest_placement` (positive, hermetic): what `facts` makes of `net0` and `net1`, and what `bind_mounts` does to the node's directories and
  writes to a CT's config; the idempotence step proves a second run is `changed=0`.

Everything that needs a real node (`create`, `connect`, `postcheck`, `remove`) is exercised by the plays against a live node, not faked.
