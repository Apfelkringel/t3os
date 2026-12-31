"""Exercise storage retries with a temporary fstab and simulated volumes."""
import subprocess
import tempfile
import unittest
from pathlib import Path

LOCAL = Path(__file__).resolve().parents[1] / "stick/root/usr/local"
STORAGE = (LOCAL / "lib/t3os/storage.sh").read_text()


class StorageRecoveryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.table = self.root / "fstab"
        self.table.touch()
        (self.root / "home").mkdir()
        (self.root / "volume").touch()

    def run_storage(self, body, **env):
        script = STORAGE.replace("/etc/fstab", "fstab")
        # No real disk, service or mount commands in PATH.
        mocks = """
set -euo pipefail
state=$PWD uid=1000 user=sam
awk() { /usr/bin/awk "$@"; }
grep() { /usr/bin/grep "$@"; }
mountpoint() { return 0; }
findmnt() { echo "$mounted"; }
mount() { echo "unexpected mount" >>actions; return 1; }
"""
        return subprocess.run(["/bin/bash", "-c", script + mocks + body], text=True, capture_output=True,
                              cwd=self.root, timeout=5, env={"PATH": "/nonexistent", "mounted": "volume", **env})

    def test_only_complete_active_entries_count(self):
        for text in ("# old home xfs defaults 0 0\n", "volume\thome\txfs\tdefaults 0 0\n", "# no final newline"):
            self.table.write_text(text)
            result = self.run_storage("mount_storage volume home xfs noatime\n" * 2)
            self.assertEqual(result.returncode, 0, result.stderr)
            rows = [r.split() for r in self.table.read_text().splitlines() if r and not r.startswith("#")]
            self.assertEqual([r[:3] for r in rows], [["volume", "home", "xfs"]])

    def test_refuse_an_interrupted_or_conflicting_table_before_mounting(self):
        line = "volume home xfs defaults 0 0\n"
        for text in ("volume home ", "other home xfs defaults 0 0\n", "volume home ext4 defaults 0 0\n", line * 2):
            self.table.write_text(text)
            result = self.run_storage("mountpoint() { return 1; }\nmount_storage volume home xfs noatime")
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "actions").exists())
            self.assertEqual(self.table.read_text(), text)

    def test_an_active_mount_must_have_the_expected_source(self):
        (self.root / "alias").symlink_to("volume")
        (self.root / "other").touch()
        for source in ("alias", "other", ""):
            self.table.write_text("")
            result = self.run_storage("mount_storage volume home xfs noatime", mounted=source)
            self.assertEqual(result.returncode == 0, source == "alias", result.stderr)
            if source != "alias":
                self.assertEqual(self.table.read_text(), "")

    def test_check_where_the_mount_actually_landed(self):
        body = """
up=no
mountpoint() { [[ $up == yes ]]; }
mount() { up=yes; }
mount_storage volume home xfs noatime
"""
        self.assertNotEqual(self.run_storage(body, mounted="elsewhere").returncode, 0)
        self.assertEqual(self.run_storage(body).returncode, 0)
