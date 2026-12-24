#!/usr/bin/env bash
# Exercise fresh setup and reload without changing any host network rules.
set -euo pipefail
rules=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../infra" && pwd)/firewall.nft
exec unshare --net bash -euo pipefail -s -- "$rules" <<'LAB'
nft add table inet unrelated
nft -f "$1"
nft 'add element inet workshop guests { "wks-removed" }'
nft -f "$1"
guests=$(nft list set inet workshop guests)
if [[ $guests == *wks-removed* || $guests != *wks1* ]]; then
    echo "Reload failed to restore the configured guest set." >&2
    exit 1
fi
nft list table inet unrelated >/dev/null
nft list chain inet workshop forward >/dev/null
nft list chain bridge workshop forward >/dev/null
LAB
