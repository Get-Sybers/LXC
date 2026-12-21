# inventory/ — the single config home

Everything site-specific the `get_sybers.lxc` plays and roles consume lives in this directory and nowhere else: no play carries a `vars:`
block, no role default names a host, a storage, a CT id or an address. `ansible.cfg` points here, so a play needs no `-i`.

The repository keeps only the **template** of that configuration, `inventory/example/`. The real files are created from it by
`make config` and are untracked (`.gitignore`), so a node name, a subnet or a CT id never enters version control:

```text
inventory/
├── README.md
├── example/                       # the template — the only configuration the repository carries
│   ├── hosts.yml                  #   the declared localhost (and a standalone node, if any); no node names to type
│   └── group_vars/all/
│       ├── default.yml            #   As-Is skeleton — FILLED BY playbooks/preflight.yml: the node, its cluster, LAN, bridges, storages, guest ids
│       ├── lxc.yml                #   the collection variables: lxc_node, lxc_storage, lxc_bridge (pointing at default.yml), templates, markers
│       ├── proxmox_api.yml        #   admin PVE API credential (read from PROXMOX_* env vars, never stored)
│       ├── onepassword.yml        #   1Password Connect LXC placement (secrets stay in secrets/)
│       ├── distrobuilder.yml      #   distrobuilder build-box LXC placement and image definitions
│       ├── semaphore.yml          #   Semaphore UI LXC placement (secrets stay in secrets/)
│       ├── velociraptor.yml       #   Velociraptor DFIR server LXC placement (secrets stay in secrets/)
│       ├── lxc_ghost9.yml         #   GHOSTS (ghost9) server LXC placement (secrets stay in secrets/)
│       └── gitlab_mirror.yml      #   GitLab mirror LXC placement, its repository volume and the sync settings (secrets stay in secrets/)
├── hosts.yml                      # untracked — your copy
├── group_vars/all/*.yml           # untracked — your copies; default.yml is rewritten by preflight.yml
├── discovered/                    # untracked — the proposal preflight.yml writes with -e lxc_preflight_write=additional; never loaded
└── secrets/                       # vaulted -e files (see secrets/README.md); never loaded as inventory
```

## First run

```sh
make config                                # copies example/ into place without overwriting what is already there
ansible-playbook playbooks/preflight.yml   # on the node: gate, read its facts, fill group_vars/all/default.yml, list what is left
ansible-playbook playbooks/deploy-<service>.yml -e lxc_<service>_vmid=<a free CT id>   # the CT id is a run-time input
```

The preflight play fills the node's own values and prints the ids in use and the next free one; a container's CT id is given at
run time with `-e`, or set in its placement file to make it this site's default. Run the preflight play
again after a node change (a new storage, a new bridge, a new cluster member); a second run is `changed=0`. `ansible.cfg` ignores
`example/`, `discovered/` and `secrets/` as inventory sources, so the template and a proposal are never loaded by mistake.

## Shared with `get_sybers.cluster`

This is the **same inventory** the sibling `get_sybers.cluster` collection
(the `proxmaxxing` repository) consumes — one config home both collections run
against, not two. `get_sybers.cluster` owns the host set and the Proxmox-cluster
facts: its `hosts.yml` declares the `proxmox_cluster` nodes (and the
`proxmox_master`), its `host_vars/<master>/proxmox_config.yml` is the single
master of the Proxmox-owned facts, and `group_vars/all/proxmox_api.yml` (the PVE
API credential) is identical in both templates. This collection layers its own
`group_vars/all/` files on top — the `lxc_*` placement files and the discovered
`lxc_site` record. To keep the two composable in one directory:

- the node group is **`proxmox_cluster`** (the name `get_sybers.cluster` uses),
  so `lxc_preflight`/`lxc_ghost9_range` admit nodes from the shared host set;
- this collection's service-placement file for GHOSTS is **`lxc_ghost9.yml`**
  (its vars are `lxc_ghost9_*`), so it does not collide with
  `get_sybers.cluster`'s own `ghost9.yml` (the `g9_*` PVE-token identity) in a
  shared `group_vars/all/`.

`lxc.yml` **projects from that `proxmox_config` master**: `lxc_node` reads
`proxmox_config.node` and `lxc_bridge` reads `proxmox_config.interface`, each
falling back to the discovered `lxc_site` record (below) when the cluster
collection is not present. `proxmox_config` is a `host_var` of the master and
the deploy plays run on `localhost`, so it is read as a fact of that host
(`hostvars[cluster_master_node]`). `lxc_storage` is deliberately left on the
node's recorded rootfs storage rather than the cluster's guest pool
(`proxmox_config.vm_storage_pool`). Used on its own, without the cluster
collection, the fallbacks apply and the template still stands alone.

## Groups

| Group | Members | Meaning |
| --- | --- | --- |
| `proxmox_cluster` | empty by default | a clustered node is admitted by `pvecm nodes`; list a standalone node here so `lxc_preflight` admits it. Same group name `get_sybers.cluster` uses, so the two collections share one host set |
| `controller` | `localhost` | the node-side plays (run on the node) and the API-client plays; declared so they receive `group_vars/all` |

## As-Is versus desired state

`group_vars/all/default.yml` is **discovered state**, written by [`playbooks/preflight.yml`](../playbooks/preflight.yml): one mapping,
`lxc_site`, with the node's name and cluster, its management network (the interface carrying the default route, address, prefix,
gateway, resolvers), the bridges, the storages that hold container rootfs (and the one proposed as the default) and templates, the
cached templates, and the guest ids in use cluster-wide with the next free one. The template ships it as a skeleton so the keys exist
before the first run. Every other file is **desired state**, written by hand; `lxc.yml` resolves `lxc_node` and `lxc_bridge` from the
shared `proxmox_config` master (falling back to this record) and points `lxc_storage` at the record, and is where another storage or
bridge is chosen. Never edit the record: re-run the play.

```sh
ansible-playbook playbooks/preflight.yml                                    # fill or refresh the record in place
ansible-playbook playbooks/preflight.yml --check --diff                     # what would change, nothing written
ansible-playbook playbooks/preflight.yml -e lxc_preflight_write=additional  # a proposal under discovered/ — diff, then adopt
```

## Adding a container

1. Add its role's placement file to `example/group_vars/all/<service>.yml` (the template, with `CHANGE-ME` placeholders) and copy it
   into your `group_vars/all/`.
2. Nothing else: the node, template, storage and bridge come from `lxc.yml` unless the service overrides them.
