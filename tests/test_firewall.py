"""Loads the firewall in a network of its own, and connects to it from each side.
Run: python3 -m unittest discover tests"""

import ipaddress
import re
import shutil
import subprocess
import unittest
from pathlib import Path

RULES = Path(__file__).resolve().parents[1] / "stick/root/etc/t3os/firewall.nft"
# New user, network and process namespaces: no root, and nothing stays behind.
ISOLATED = ["unshare", "-Urnpf", "--mount-proc"]
INTERNET = {"203.0.113.1/24": "203.0.113.2/24", "2001:db8::1/64": "2001:db8::2/64", "fe80::1/64": "fe80::2/64"}
CONTAINER = {"198.51.100.1/24": "198.51.100.2/24"}

# $1: the rules. $2 to $4: addresses of the internet, home and container links, as
# <this side>=<other side>. $5 and $6: what the internet and home try to open.
SCRIPT = r"""
set -eu
nft -f "$1"
nft -f "$1" # again, as a reload does
sysctl -qw net.ipv4.ip_forward=1 net.ipv6.conf.default.accept_dad=0
ip link set lo up
declare -A pid
at() { local name=$1; shift; nsenter -t "${pid[$name]}" -n "$@"; }
link() { # link <name> <addresses>: another network namespace behind a cable
  unshare -n sleep 60 & pid[$1]=$!
  until [[ $(readlink /proc/$!/ns/net) != "$(readlink /proc/$$/ns/net)" ]]; do sleep 0.02; done
  at "$1" sysctl -qw net.ipv6.conf.default.accept_dad=0
  ip link add "$1" type veth peer name eth0 netns "${pid[$1]}"
  ip link set "$1" up
  at "$1" ip link set eth0 up
  for pair in $2; do
    ip addr add "${pair%=*}" dev "$1"
    at "$1" ip addr add "${pair#*=}" dev eth0
  done
}
link internet "$2"
link home "$3"
link container "$4"
# What Docker does for `-p 8080:80`.
at container ip route add default via 198.51.100.1
nft 'table ip nat { chain in { type nat hook prerouting priority dstnat; tcp dport 8080 dnat to 198.51.100.2:80; }; }'
serve='import socket, sys, threading
def serve(port):
    server = socket.create_server(("", port), family=socket.AF_INET6, dualstack_ipv6=True)
    while True: server.accept()[0].close()
for port in sys.argv[1:]: threading.Thread(target=serve, args=[int(port)]).start()'
python3 -c "$serve" 22 3000 &
at container python3 -c "$serve" 80 &
until [[ $(ss -Hltn | wc -l; at container ss -Hltn | wc -l) == $'2\n1' ]]; do sleep 0.05; done
open='import socket, sys
for target in sys.argv[2].split():
    host, port = target.split("/")
    try:
        socket.create_connection((host, int(port)), 2).close()
        print(sys.argv[1], target)
    except OSError: pass'
at internet python3 -c "$open" internet "$5"
at home python3 -c "$open" home "$6"
"""


def can_isolate() -> bool:
    return all(map(shutil.which, ("unshare", "nsenter", "ip", "nft"))) and \
        subprocess.run(ISOLATED + ["nft", "list", "tables"], capture_output=True).returncode == 0


@unittest.skipUnless(can_isolate(), "needs Linux with nftables and user namespaces")
class FirewallTests(unittest.TestCase):
    def test_only_a_local_bridge_passes_the_first_dhcp_request(self):
        script = r'''
set -eu
nft -f "$1"
unshare -n sleep 30 & pid=$!
until [[ $(readlink /proc/$pid/ns/net) != "$(readlink /proc/$$/ns/net)" ]]; do sleep 0.02; done
ip link add cable type veth peer name eth0 netns "$pid"
ip link set cable up
device=cable
if [[ $2 == bridge ]]; then
  ip link add br0 type bridge
  ip link set cable master br0
  ip link set br0 up
  device=br0
fi
ip addr add 198.51.100.1/24 dev "$device"
nsenter -t "$pid" -n ip link set eth0 up
nsenter -t "$pid" -n ip route add 255.255.255.255 dev eth0
python3 - "$pid" <<'PY'
import socket, subprocess, sys
server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
server.settimeout(2)
server.bind(("", 67))
subprocess.run(["nsenter", "-t", sys.argv[1], "-n", sys.executable, "-c", """
import socket
client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
client.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
client.bind(("", 68))
client.sendto(b"DISCOVER", ("255.255.255.255", 67))
"""], check=True)
try:
    data, addr = server.recvfrom(512)
    print(data.decode(), *addr)
except socket.timeout:
    print("blocked")
PY
'''
        for link, expected in (("bridge", "DISCOVER 0.0.0.0 68"), ("direct", "blocked")):
            with self.subTest(link=link):
                run = subprocess.run(ISOLATED + ["bash", "-c", script, "bash", str(RULES), link],
                                     capture_output=True, text=True, timeout=20)
                self.assertEqual(run.returncode, 0, run.stderr)
                self.assertEqual(run.stdout.strip(), expected)

    def test_strangers_reach_only_ssh(self):
        # The first two addresses of each private network in the rules, so none is forgotten.
        sets = re.findall(r"set private[46] \{.*?elements = \{(.*?)\}", RULES.read_text())
        nets = [ipaddress.ip_network(net.strip()) for part in sets for net in part.split(",")]
        self.assertEqual(len(nets), 4)
        home = {f"{net[1]}/{net.max_prefixlen - 8}": f"{net[2]}/{net.max_prefixlen - 8}" for net in nets}

        def targets(addresses):
            hosts = [a.split("/")[0] + ("%eth0" if a.startswith("fe80") else "") for a in addresses]
            return [f"{host}/{port}" for host in hosts for port in (22, 3000, *([] if ":" in host else [8080]))]

        links = [" ".join(map("=".join, side.items())) for side in (INTERNET, home, CONTAINER)]
        run = subprocess.run(ISOLATED + ["bash", "-c", SCRIPT, "bash", str(RULES), *links,
                                         " ".join(targets(INTERNET)), " ".join(targets(home))],
                             capture_output=True, text=True, timeout=60)
        opened = [line.split(" ", 1) for line in run.stdout.splitlines()]
        self.assertEqual([t for who, t in opened if who == "home"], targets(home), run.stderr)
        self.assertEqual([t for who, t in opened if who == "internet"],
                         [t for t in targets(INTERNET) if t.endswith("/22")], run.stderr)


if __name__ == "__main__":
    unittest.main()
