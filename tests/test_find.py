"""Run find.sh with simulated Tailscale peers, routes and SSH host keys."""
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

STICK = Path(__file__).resolve().parents[1] / "stick"

MOCKS = {
    "uname": 'echo "$SYSTEM"',
    "tailscale": """echo '{"Peer":{"a":{"Online":true,"HostName":"box","TailscaleIPs":["198.51.100.8"]}}}'""",
    # Linux asks ip for the route. A Mac asks route for the interface and ipconfig for its address.
    "ip": '[ "$ROUTE" = yes ] || exit 2\necho "1.1.1.1 via 192.0.2.1 dev eth0 src 192.0.2.2"',
    "route": '[ "$ROUTE" = yes ] || exit 1\necho "  interface: en7"',
    "ipconfig": '[ "$2" = en7 ] || exit 1\necho 192.0.2.2',
    "ssh-keyscan": 'cat >"$T3OS_HOME/asked"\nfor ip in ${FOUND:-198.51.100.8}; do echo "$ip ssh-ed25519 $KEY"; done',
}


class FindTests(unittest.TestCase):
    def find(self, system, route="yes", key="MATCH", tailscale=None, found=""):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        tmp = Path(folder.name)
        (tmp / "bin").mkdir()
        for name, body in {**MOCKS, "tailscale": tailscale or MOCKS["tailscale"]}.items():
            (tmp / "bin" / name).write_text("#!/bin/sh\n" + body + "\n")
            (tmp / "bin" / name).chmod(0o755)
        (tmp / "ssh_host_ed25519_key.pub").write_text("ssh-ed25519 MATCH\n")
        env = dict(HOME=str(tmp), T3OS_HOME=str(tmp), PATH=f"{tmp}/bin:{os.environ['PATH']}",
                   SYSTEM=system, ROUTE=route, KEY=key, FOUND=found)
        result = subprocess.run(["bash", str(STICK / "find.sh")], env=env, capture_output=True, text=True, timeout=15)
        asked = (tmp / "asked").read_text().split() if (tmp / "asked").exists() else None
        return result, asked

    def test_finds_a_tailscale_peer_and_scans_the_lan(self):
        for system in ("Linux", "Darwin"):
            with self.subTest(system):
                result, asked = self.find(system)
                self.assertEqual((result.returncode, result.stdout), (0, "198.51.100.8 tailscale box\n"))
                self.assertEqual(len(asked), 254)
                self.assertIn("192.0.2.1", asked)
                self.assertNotIn("192.0.2.2", asked)

    def test_finds_a_tailscale_peer_without_a_route(self):
        for system in ("Linux", "Darwin"):
            with self.subTest(system):
                result, asked = self.find(system, route="no")
                self.assertEqual((result.returncode, result.stdout), (0, "198.51.100.8 tailscale box\n"))
                self.assertEqual(asked, ["198.51.100.8"])

    def test_a_stopped_or_stuck_tailscale_does_not_stop_the_scan(self):
        for body in ("exit 1", "echo no JSON", "echo null", """echo '{"Peer":[1]}'""", "exec sleep 60"):
            with self.subTest(body):
                result, _ = self.find("Linux", tailscale=body, found="192.0.2.7")
                self.assertEqual((result.returncode, result.stdout, result.stderr), (0, "192.0.2.7 lan\n", ""))

    def test_a_name_or_an_address_that_contains_another_address_is_no_match(self):
        peers = {"a": ("lab-192.0.2.7", "198.51.100.8"), "b": ("box", "2001:db8::1"), "c": ("other", "2001:db8::1:2")}
        status = {"Peer": {key: {"Online": True, "HostName": name, "TailscaleIPs": [ip]} for key, (name, ip) in peers.items()}}
        result, _ = self.find("Linux", tailscale=f"echo '{json.dumps(status)}'", found="192.0.2.7 2001:db8::1")
        self.assertEqual(sorted(result.stdout.splitlines()), ["192.0.2.7 lan", "2001:db8::1 tailscale box"])

    def test_rejects_another_host_key_without_a_route(self):
        result, asked = self.find("Linux", route="no", key="OTHER")
        self.assertEqual((result.returncode, result.stdout), (1, ""))
        self.assertEqual(asked, ["198.51.100.8"])
        self.assertIn("no t3os box yet", result.stderr)


if __name__ == "__main__":
    unittest.main()
