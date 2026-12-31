#!/usr/bin/env bash
# Finds t3os boxes built on this machine: hosts whose SSH host key is the one
# build.sh put on the stick. Asks the Tailscale peers and every address in this
# machine's /24 LAN for their SSH host key. Prints one line per box: address, then
# how it was found (tailscale <name>, or lan). Exits 1 when it finds none.
#   stick/find.sh            tailnet, then LAN
#   stick/find.sh --lan      LAN only
# Then: ssh -o UserKnownHostsFile=~/.config/t3os/known_hosts <user>@<address>
# (find.sh writes that file: it trusts the build's host key for any address).
set -euo pipefail
keys=${T3OS_HOME:-$HOME/.config/t3os}
pub=$keys/ssh_host_ed25519_key.pub
[[ -s $pub ]] || { echo "find: no $pub; build a stick first" >&2; exit 2; }
want=$(awk '{ print $2 }' "$pub")
echo "* ssh-ed25519 $want" >"$keys/known_hosts"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT

# Address and label of every candidate, one per line.
# The macOS app has the CLI inside it, and does not put it in PATH.
ts=$(command -v tailscale || echo /Applications/Tailscale.app/Contents/MacOS/Tailscale)
if [[ ${1:-} != --lan && -x $ts ]] && command -v python3 >/dev/null; then
  python3 - "$ts" >>"$tmp/candidates" <<'PY'
import ipaddress, json, subprocess, sys
try:
    reply = subprocess.run([sys.argv[1], "status", "--json"], capture_output=True, timeout=5, check=True)
    state = json.loads(reply.stdout)
except (OSError, ValueError, subprocess.SubprocessError):
    sys.exit()
peers = state.get("Peer") if isinstance(state, dict) else None
if isinstance(peers, dict):
    for peer in peers.values():
        if not isinstance(peer, dict) or not peer.get("Online"):
            continue
        ips = peer.get("TailscaleIPs")
        if isinstance(ips, list) and ips and isinstance(ips[0], str):
            try:
                ipaddress.ip_address(ips[0])
            except ValueError:
                continue
            print(ips[0], "tailscale", " ".join(str(peer.get("HostName", "?")).split()))
PY
fi
# Without a route there is no LAN to ask, but the Tailscale peers are still candidates.
if [[ $(uname -s) == Darwin ]]; then
  ifc=$(route -n get default 2>/dev/null | awk '/interface:/ { print $2 }') || true
  me=$(ipconfig getifaddr "${ifc:-en0}" 2>/dev/null || true)
else
  me=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{ for (i = 1; i < NF; i++) if ($i == "src") print $(i + 1) }') || true
fi
if [[ -n ${me:-} ]]; then
  seq 1 254 | sed "s/^/${me%.*}./" | grep -vxF "$me" | sed 's/$/ lan/' >>"$tmp/candidates"
fi
[[ -s $tmp/candidates ]] || { echo "find: this machine has no network" >&2; exit 1; }

# Ask every candidate for its ed25519 host key and keep the matches. The addresses go
# through a pipe, because Ubuntu 26.04 does not let ssh-keyscan open files (AppArmor).
awk '{ print $1 }' "$tmp/candidates" | sort -u |
  ssh-keyscan -T 3 -t ed25519 -f - 2>/dev/null | awk -v k="$want" '$3 == k { print $1 }' |
  sort -u >"$tmp/found" || true # it fails when no host answers
[[ -s $tmp/found ]] || { echo "find: no t3os box yet. The box's screen shows its address; try ssh <user>@<address>" >&2; exit 1; }
awk 'NR == FNR { found[$1]; next } $1 in found { print; matched=1 } END { exit !matched }' \
  "$tmp/found" "$tmp/candidates" | sort -u -k1,1
