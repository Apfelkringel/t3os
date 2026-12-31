"""First-boot steps run with simulated services, downloads and package tools."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

SBIN = Path(__file__).resolve().parents[1] / "stick/root/usr/local/sbin"
BOOT = (SBIN / "t3os-firstboot").read_text()


def section(start, end):
    return BOOT[BOOT.index(start):BOOT.index(end, BOOT.index(start))]


class BootRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bin = self.root / "bin"
        self.bin.mkdir()
        for name in ("sh", "bash", "env", "mkdir", "cat", "grep", "touch", "head", "tail", "rm"):
            (self.bin / name).symlink_to(shutil.which(name))

    def tool(self, name, script):
        dest = self.bin / name
        dest.write_text("#!/bin/sh\n" + script + "\n")
        dest.chmod(0o755)

    def boot(self, body, **env):
        return subprocess.run(
            ["/bin/bash", "-c", "set -Eeuo pipefail\nstate=$PWD user=sam\n" + body],
            text=True, capture_output=True, timeout=30, cwd=self.root,
            env={"PATH": str(self.bin), "HOME": str(self.root), "T3CODE_CHANNEL": "stable", **env},
        )

    def installer(self, name, **env):
        # Skip runuser and the login profile, but keep the exact user command.
        code = section("tool_path=", "# T3OS_HOSTNAME, else") + r"""
id() { echo 1000; }
env() { /bin/bash -c "systemctl() { :; }; t3() { echo started; }; ${!#}"; }
apt=(true)
tailscale() { :; }
timeout() { shift; "$@"; }
systemctl() { :; }
""" + section("tailscale_join() {", "# Two steps install packages")
        return self.boot(code + "\n" + name, **env)

    def test_only_complete_nonempty_downloads_run(self):
        self.tool("curl", r"""
echo "$*" >>request
[ "$empty" = yes ] || echo 'echo ran >>ran'
exit "$rc"
""")
        for name in ("tailscale_join", "claude", "codex", "t3code"):
            for rc, empty in (("18", "no"), ("0", "yes"), ("0", "no")):
                with self.subTest(name=name, rc=rc, empty=empty):
                    marker = self.root / "ran"
                    marker.unlink(missing_ok=True)
                    r = self.installer(name, rc=rc, empty=empty)
                    expected = rc == "0" and empty == "no"
                    self.assertEqual(marker.exists(), expected, r.stderr)
                    self.assertEqual(r.returncode == 0, expected, r.stderr)
                    request = (self.root / "request").read_text().splitlines()[-1]
                    self.assertRegex(request, r"--max-time [1-9]\d*")
