#!/bin/sh
# Stands in for Proxmox's pct: container 999 runs, and a command for it runs here.
set -eu
[ "$2" = 999 ] || {
  echo "Configuration file 'nodes/molecule/lxc/$2.conf' does not exist" >&2
  exit 2
}
case "$1 ${4:-}" in
  "status ") echo "status: running" ;;
  "exec systemctl") echo running ;; # the substrate has no systemd
  exec\ *)
    shift 3
    exec "$@"
    ;;
  *)
    echo "pct stand-in: no answer for: $*" >&2
    exit 1
    ;;
esac
