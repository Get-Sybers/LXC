# gitlab-mirror

The GitLab mirror template: Debian 13 with [GitLab Community Edition](https://about.gitlab.com/install/) installed from GitLab's own
package repository (signed-by its pinned key) but not configured, the `gh` CLI and `git` from Debian, the `gitlab-mirror-sync` program with
its unprivileged `gitlab-mirror` user, the `gitlab-mirror-fetch` program that runs inside GitLab, their `systemd` units (the fetch service and
the weekly timer enabled, waiting for the configuration), no SSH server, and the `lxc_guest` baseline marker. Nothing site-specific is in it: the external URL, the certificate,
`gitlab.rb` and the first `gitlab-ctl reconfigure`, the administrator password, the bot account and both tokens, the sync configuration
and its schedule happen on the node, in `lxc_gitlab_mirror`'s `server` entry point.

`gitlab-ce` depends on `openssh-server`, which the baseline purges and refuses. The bake installs a local, empty package,
`get-sybers-lxc-no-sshd`, that provides `openssh-server` and conflicts with the real one, so the dependency holds and no SSH daemon is
ever installed. Git is served over HTTPS only; GitLab's own SSH server stays off.

| | |
| --- | --- |
| Release tag | `gitlab-mirror/v<template release>` (`gitlab-mirror/v0.3.1`; the GitLab version is in the marker's `service=`) |
| Artifact | `debian-13-gitlab-mirror_<version>_<arch>.tar.zst` + `.sha256`, cosign bundle, provenance attestation |
| Base | `debian-13-standard_13.6-1_amd64.tar.zst` from `download.proxmox.com` |
| Bake steps | `lxc_guest` `baseline`, then `lxc_gitlab_mirror` `bake` |
| Consumed by | `inventory/group_vars/all/gitlab_mirror.yml`, `inventory/secrets/gitlab-mirror.yml`, `playbooks/deploy-gitlab-mirror.yml` |

To raise the GitLab version: change `lxc_gitlab_mirror_gitlab_version` and `lxc_gitlab_mirror_gitlab_package_version` here and in the
role's defaults, and raise `lxc_template_version` (the Version Gate requires it for every change to the image), open a PR, then run the
Templates workflow for `gitlab-mirror` with *publish* on. GitLab supports upgrades along its upgrade path only, so step through the
required stops one release at a time, snapshot the container first (`pct snapshot`), and redeploy with the new release. `gitlab-mirror-fetch` relies on
GitLab's internal interfaces, so a new release is proven on a live node first: the program names what it misses when it starts. If GitLab
rotates its package signing key, the bake refuses the old fingerprint: pin the new one here.
