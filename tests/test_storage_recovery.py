"""Exercise storage retries with a temporary fstab and simulated volumes."""
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

LOCAL = Path(__file__).resolve().parents[1] / "stick/root/usr/local"
STORAGE = (LOCAL / "lib/t3os/storage.sh").read_text()
FIRSTBOOT = (LOCAL / "sbin/t3os-firstboot").read_text()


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
        script = script.replace("/home/.", "./home/.").replace("/swap.img", "swap.img")
        mocks = """
set -euo pipefail
state=$PWD uid=1000 user=tester
awk() { /usr/bin/awk "$@"; }
grep() { /usr/bin/grep "$@"; }
mountpoint() { return 0; }
findmnt() { echo "$mounted"; }
mount() { echo "unexpected mount" >>actions; return 1; }
"""
        return subprocess.run(["/bin/bash", "-c", script + mocks + body], text=True, capture_output=True,
                              cwd=self.root, timeout=30, env={"PATH": "/nonexistent", "mounted": "volume", **env})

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

    def test_completed_storage_still_needs_all_its_mounts_on_a_retry(self):
        body = r"""
tr() { /usr/bin/tr "$@"; }
step() { [[ -e $state/$1.done ]]; }
lvs() {
  case "$*" in
    *vg_name*) echo "  installed" ;;
    *lv_name*) printf '  ubuntu-lv\n  home\n'; if [[ $separate == yes ]]; then echo "  t3"; fi; return "$probe" ;;
    *) return 5 ;;
  esac
}
check_mount() { echo "$1 $2"; [[ $2 != "$missing" ]]; }
""" + FIRSTBOOT[FIRSTBOOT.index("step storage "):FIRSTBOOT.index("step name ")] + '\necho "start services"'
        (self.root / "storage.done").touch()
        for missing in ("", "/home", "/var/lib/t3", "/home/tester/.t3/userdata", "/home/tester/.t3/runtime"):
            for separate in ("yes", "no"):
                with self.subTest(missing=missing, separate=separate):
                    result = self.run_storage(body, missing=missing, separate=separate, probe="0")
                    safe = not missing or (separate == "no" and missing != "/home")
                    self.assertEqual("start services" in result.stdout, safe, result.stderr)
                    if safe:
                        self.assertIn("/dev/installed/home /home", result.stdout)
        failed = self.run_storage(body, missing="", separate="yes", probe="5")
        self.assertNotEqual(failed.returncode, 0)
        self.assertNotIn("start services", failed.stdout)

    def test_a_partial_volume_list_never_starts_allocation(self):
        body = r"""
tr() { /usr/bin/tr "$@"; }
id() { echo 1000; }
lvs() {
  if [[ $* == *vg_name* ]]; then echo installed; return; fi
  echo home
  return 5
}
make_swap() { echo allocating; return 1; }
storage
"""
        result = self.run_storage(body)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("allocating", result.stdout)

    def test_retry_copies_only_missing_files_and_unmounts_even_on_error(self):
        source = self.root / "home"
        target = self.root / "data"
        target.mkdir()
        (source / "config").write_text("before")
        (source / "missing").write_text("preserved")
        (target / "config").write_text("changed")
        body = r"""
vg=installed
mktemp() { echo "$PWD/data"; }
mount() { :; }
umount() { echo unmounted; }
rmdir() { :; }
rsync() { "$copier" "$@"; }
copy_home
echo published
"""
        failed = self.run_storage(body, copier="false")
        self.assertNotEqual(failed.returncode, 0)
        self.assertEqual(failed.stdout.splitlines(), ["unmounted"], failed.stderr)
        self.assertEqual((target / "config").read_text(), "changed")
        rsync = shutil.which("rsync")
        if not rsync:
            self.skipTest("requires rsync")
        probe = subprocess.run(
            [rsync, "-n", "-aHAX", "--ignore-existing", f"{source}/.", f"{target}/"],
            capture_output=True, timeout=30,
        )
        if probe.returncode == 1:
            self.skipTest("requires rsync with -aHAX support")
        copied = self.run_storage(body, copier=rsync)
        self.assertEqual(copied.returncode, 0, copied.stderr)
        self.assertEqual(copied.stdout.splitlines(), ["unmounted", "published"])
        self.assertEqual((target / "config").read_text(), "changed")
        self.assertEqual((target / "missing").read_text(), "preserved")

    def test_only_a_blank_unclaimed_volume_can_be_formatted(self):
        body = r"""
vg=installed
wipefs() { echo "$kind"; return "$probe"; }
mountpoint() { return 1; }
mkfs.xfs() { echo "$*"; return "$rc"; }
xfs_repair() { echo "$*"; return "$rc"; }
sync() { echo sync; }
touch() { : >"$1"; }
make_xfs home /home
"""
        stamp = self.root / "home.formatted"
        for kind, probe, rc in [("ext4", "0", "0"), ("", "1", "0"), ("xfs", "0", "1"), ("", "0", "1")]:
            result = self.run_storage(body, kind=kind, probe=probe, rc=rc)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(stamp.exists())
            if kind or probe != "0":
                self.assertNotIn("-L home", result.stdout)
        created = self.run_storage(body, kind="", probe="0", rc="0")
        self.assertEqual(created.returncode, 0, created.stderr)
        self.assertTrue(stamp.exists())
        self.assertEqual(created.stdout.splitlines(), ["-m reflink=1 -L home /dev/installed/home", "sync"])
        lost = self.run_storage(body, kind="", probe="0", rc="0")
        self.assertNotEqual(lost.returncode, 0)
        self.assertFalse(lost.stdout)
        stamp.unlink()
        resumed = self.run_storage(body, kind="xfs", probe="0", rc="0")
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        self.assertTrue(stamp.exists())
        self.assertIn("-n /dev/installed/home", resumed.stdout)
        self.assertNotIn("-L home", resumed.stdout)

    def test_existing_swap_counts_its_actual_size(self):
        body = r"""
vg=installed volumes=home
awk() { echo 16; }
vg_gib() { echo 128; }
root_gib() { echo 64; }
wipefs() { echo "$kind"; return "$probe"; }
stat() { echo "$file_size"; }
mkswap() { echo formatting; }
make_swap
echo "$in_root"
"""
        (self.root / "swap.img").touch()
        for size in (2, 8, 24):
            result = self.run_storage(body, file_size=str(size * 2**30), kind="swap", probe="0")
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), str(size))
        for kind, probe, size in (("xfs", "0", "100"), ("", "1", "100"), ("swap", "0", "")):
            result = self.run_storage(body, file_size=size, kind=kind, probe=probe)
            self.assertNotEqual(result.returncode, 0)
            self.assertNotIn("formatting", result.stdout)
