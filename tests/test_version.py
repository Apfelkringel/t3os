"""The version and commit on a stick, on a box and in a release.
Run: python3 -m unittest discover tests"""

import gzip
import hashlib
import json
import os
import re
import runpy
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
VERSION = dict(line.split("=", 1) for line in (ROOT / "VERSION").read_text().splitlines())
release = runpy.run_path(str(ROOT / "stick/root/usr/local/lib/t3os/release"))

# Two packages in the form of Ubuntu's index, and curl and xorriso without a network.
DEB = b"deb"
INDEX = "\n".join(f"Package: linux-{kind}-7.3.0-15-generic\nFilename: pool/{kind}.deb\n"
                  f"SHA512: {hashlib.sha512(DEB).hexdigest()}\n" for kind in ("image", "modules")) + \
    "\nPackage: linux-image-generic\nDepends: linux-image-7.3.0-15-generic, linux-modules-7.3.0-15-generic\n"
CURL = """#!/bin/sh
while [ $# -gt 1 ]; do [ "$1" = -o ] && out=$2; shift; done
case $1 in *Packages.gz) cat "$INDEX" ;; *) printf deb >"$out" ;; esac
"""
XORRISO = """#!/bin/sh
while [ $# -gt 1 ]; do [ "$1" = -outdev ] && echo iso >"$2"; shift; done
"""


class StampTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        (self.tmp / "bin").mkdir()
        for name, text in {"curl": CURL, "xorriso": XORRISO}.items():
            (self.tmp / "bin" / name).write_text(text)
            (self.tmp / "bin" / name).chmod(0o755)
        (self.tmp / "index.gz").write_bytes(gzip.compress(INDEX.encode()))
        (self.tmp / "id.pub").write_text("ssh-ed25519 AAAA test\n")
        (self.tmp / "base.iso").write_bytes(b"ubuntu")
        self.env = {"PATH": f"{self.tmp}/bin:{os.environ['PATH']}", "HOME": os.environ["HOME"], "BASE_ISO": str(self.tmp / "base.iso"),
                    "INDEX": str(self.tmp / "index.gz"), "T3OS_USER": "tester", "T3OS_TIMEZONE": "UTC",
                    "T3OS_HOME": str(self.tmp / "keys"), "SSH_KEYS_FILE": str(self.tmp / "id.pub"),
                    "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull}
        # A clone with one commit and no older history, like the public repo.
        self.clone = self.tmp / "clone"
        shutil.copytree(ROOT, self.clone, ignore=shutil.ignore_patterns(".git", ".cache", "__pycache__"))
        # These tests also run from an unpacked tarball, where the commit is filled in.
        version = self.clone / "VERSION"
        version.write_text(re.sub("(?m)^commit=.*", "commit=$Format:%H$", version.read_text()))
        self.git("init", "-q", "-b", "main")
        self.git("add", "-A")
        self.git("-c", "user.name=x", "-c", "user.email=x@example.invalid", "commit", "-qm", "one")
        self.commit = self.git("rev-parse", "HEAD").strip()

    def git(self, *args):
        return subprocess.run(["git", "-C", self.clone, *args], env=self.env, check=True,
                              capture_output=True, text=True).stdout

    def unpack(self):
        """The release tarball, unpacked."""
        layer = self.clone / "stick/.cache/t3os-packages.squashfs"
        layer.parent.mkdir(exist_ok=True)
        layer.write_bytes(DEB)  # what the curl above downloads, so build.sh accepts it
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        subprocess.run([self.clone / "bin/publish"], env=self.env, check=True, capture_output=True)
        subprocess.run(["tar", "-xzf", self.clone / "stick/.cache/t3os.tar.gz", "-C", self.tmp], check=True)
        return self.tmp / "t3os"

    def build(self, tree):
        result = subprocess.run([tree / "stick/build.sh"], env=self.env, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        line = json.loads((tree / "stick/.cache/stage/t3os/history.jsonl").read_text())
        self.assertEqual((line["kind"], line["version"], line["commit"]), ("install", VERSION["version"], self.commit))
        (iso,) = (tree / "stick/.cache").glob("*.iso")
        return line, iso.name, result.stdout

    def test_a_clone_names_its_commit(self):
        cache = self.clone / "stick/.cache"
        cache.mkdir()
        (cache / "t3os-0.0.0-1234567.iso").touch()  # flash.sh must not find an old one
        line, iso, out = self.build(self.clone)
        self.assertFalse(line["modified"])
        self.assertIs(line["fork"], True)
        self.assertEqual(iso, f"t3os-{VERSION['version']}-{VERSION['stage']}-{self.commit[:7]}.iso")
        name = f"{VERSION['stage'].capitalize()} Release {VERSION['version']}"
        self.assertIn(f"{name} ({self.commit[:7]})", out)
        self.assertEqual(line["build"], (cache / "stage/t3os/build-id").read_text().strip())
        menu = re.findall('^menuentry "(.*)"', (cache / "stage/grub.cfg").read_text(), re.M)
        self.assertEqual(menu[0], f"Install t3os on an empty disk ({name}, {self.commit[:7]})")
        self.assertTrue(all(len(entry) < 78 for entry in menu), menu)

    def test_either_variable_turns_the_install_ping_off(self):
        config = self.tmp / "build.env"
        self.env["T3OS_CONFIG"] = str(config)
        for env, line, ping in (({}, "", 1), ({"T3OS_INSTALL_PING": "0"}, "", 0), ({"DO_NOT_TRACK": "1"}, "", 0),
                                ({"DO_NOT_TRACK": "true"}, "", 0), ({"DO_NOT_TRACK": "0"}, "", 1),
                                ({"T3OS_INSTALL_PING": "1", "DO_NOT_TRACK": "1"}, "", 0),
                                ({}, "T3OS_INSTALL_PING=0", 0), ({}, "DO_NOT_TRACK=1", 0)):
            with self.subTest(env=env, line=line):
                config.write_text(line + "\n")
                result = subprocess.run([self.clone / "stick/build.sh"], env={**self.env, **env}, capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                settings = (self.clone / "stick/.cache/stage/t3os/settings").read_text()
                self.assertIn(f"\nT3OS_INSTALL_PING={ping}\n", settings)
                self.assertIn("sends one anonymous" if ping else "does not send", result.stdout)

    def test_uncommitted_changes_keep_the_commit_and_say_so(self):
        (self.clone / "CONTRIBUTING.md").write_text("not on the stick")
        self.assertFalse(self.build(self.clone)[0]["modified"])
        (self.clone / "stick/root/etc/new").touch()
        line, iso, out = self.build(self.clone)
        self.assertTrue(line["modified"])
        self.assertTrue(iso.endswith("-modified.iso"), iso)
        self.assertIn("stick/root/etc/new", out)

    def test_a_missing_kernel_says_so(self):
        for index, message in ((INDEX.replace("Package: linux-image-generic", "Package: other"), "no kernel image or modules"),
                               (INDEX.replace("Package: linux-modules-", "Package: other-"), "no file or checksum for linux-modules-7.3.0-15-generic")):
            with self.subTest(message=message):
                (self.tmp / "index.gz").write_bytes(gzip.compress(index.encode()))
                result = subprocess.run([self.clone / "stick/build.sh"], env=self.env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)

    def test_a_package_that_is_in_the_index_many_times(self):  # more than a pipe holds
        more = "\nPackage: linux-image-generic\nDepends: linux-image-7.3.0-15-generic, linux-modules-7.3.0-15-generic\n" * 5000
        (self.tmp / "index.gz").write_bytes(gzip.compress((INDEX + more).encode()))
        self.build(self.clone)

    def test_a_corrupt_cached_package_gets_replaced_on_the_next_build(self):
        package = self.clone / "stick/.cache/debs/image.deb"
        package.parent.mkdir(parents=True)
        package.write_bytes(b"partial")
        self.build(self.clone)
        self.assertEqual(package.read_bytes(), DEB)
        self.assertEqual((self.clone / "stick/.cache/stage/t3os/debs/image.deb").read_bytes(), DEB)

    def test_an_old_timestamp_does_not_hide_changed_release_contents(self):
        tree = self.unpack()
        config = tree / "stick/root/etc/gtk-3.0/settings.ini"
        before = config.read_bytes()
        stamp = (tree / "VERSION").stat().st_mtime - 60
        config.write_bytes(before + b"\n# edited\n")
        os.utime(config, (stamp, stamp))
        line, _, log = self.build(tree)
        self.assertTrue(line["modified"])
        self.assertIn(config.name, log)
        config.write_bytes(before)
        os.utime(config, (stamp, stamp))
        self.assertFalse(self.build(tree)[0]["modified"])

    def test_a_release_marks_changed_version_new_docs_and_removed_build_scripts(self):
        tree = self.unpack()
        late, version = tree / "stick/late.sh", tree / "VERSION"
        old = late.stat()

        def same_date():
            late.write_text(late.read_text() + "# edited\n")
            os.utime(late, (old.st_atime, old.st_mtime))
        for name, change in (("stick/late.sh", same_date), ("stick/layer.sh", (tree / "stick/layer.sh").unlink),
                             ("VERSION", lambda: version.write_text(version.read_text() + "\n")),
                             ("docs/new.md", (tree / "docs/new.md").touch)):
            with self.subTest(name=name):
                kept = {path: (path.read_bytes(), path.stat()) for path in (late, version, tree / "stick/layer.sh")}
                change()
                line, iso, out = self.build(tree)
                self.assertTrue(line["modified"])
                self.assertTrue(iso.endswith("-modified.iso"), iso)
                self.assertIn(f"build: changed: {name}", out)
                (tree / "docs/new.md").unlink(missing_ok=True)
                for path, (content, stat) in kept.items():
                    path.write_bytes(content)
                    path.chmod(stat.st_mode)
                    os.utime(path, (stat.st_atime, stat.st_mtime))
        self.assertFalse(self.build(tree)[0]["modified"])

    def test_a_release_has_the_same_commit_without_git(self):
        tree = self.unpack()
        self.assertFalse(self.build(tree)[0]["modified"])
        with (tree / "stick/late.sh").open("a") as file:
            file.write("# edited\n")
        self.assertTrue(self.build(tree)[0]["modified"])

    def test_removing_a_release_file_marks_the_build_modified(self):
        tree = self.unpack()
        rel = "stick/root/etc/gtk-3.0/settings.ini"
        saved = self.tmp / "saved"
        (tree / rel).rename(saved)
        line, iso, out = self.build(tree)
        self.assertTrue(line["modified"])
        self.assertTrue(iso.endswith("-modified.iso"), iso)
        self.assertIn(rel, out)
        stamp = tree / "stick/.cache/stage/t3os/root/usr/local/share/t3os/guide/VERSION"
        self.assertFalse(stamp.exists())
        saved.rename(tree / rel)
        self.assertFalse(self.build(tree)[0]["modified"])
        self.assertTrue(stamp.is_file())

    def test_a_source_download_notices_an_edited_file(self):
        archive = subprocess.run(["git", "-C", self.clone, "archive", "--prefix=source/", "HEAD"], env=self.env,
                                 check=True, capture_output=True).stdout
        subprocess.run(["tar", "-xf", "-", "-C", self.tmp], input=archive, check=True)
        tree = self.tmp / "source"
        self.assertFalse(self.build(tree)[0]["modified"])
        with (tree / "stick/late.sh").open("a") as file:
            file.write("# edited\n")
        self.assertTrue(self.build(tree)[0]["modified"])

    def test_python_caches_are_no_change_and_never_reach_the_stick(self):
        for tree in (self.unpack(), self.clone):
            with self.subTest(tree=tree.name):
                cache = tree / "stick/root/usr/local/lib/t3os/__pycache__"
                cache.mkdir()
                (cache / "a.pyc").touch()
                self.assertFalse(self.build(tree)[0]["modified"])
                self.assertEqual(list((tree / "stick/.cache/stage/t3os/root").rglob("*.pyc")), [])

    def test_finder_metadata_does_not_mark_a_release_or_clone_modified(self):
        tree = self.unpack()
        for rel in ("stick/.DS_Store", "stick/root/.DS_Store", "docs/.DS_Store"):
            (tree / rel).touch()
        self.assertFalse(self.build(tree)[0]["modified"])
        self.assertTrue((tree / "stick/.cache/stage/t3os/root/usr/local/share/t3os/guide/VERSION").is_file())
        self.assertEqual(list((tree / "stick/.cache/stage/t3os/root").rglob(".DS_Store")), [])
        (self.clone / "stick/root/.DS_Store").touch()
        self.assertFalse(self.build(self.clone)[0]["modified"])
        self.assertEqual(list((self.clone / "stick/.cache/stage/t3os/root").rglob(".DS_Store")), [])

    def test_a_release_names_the_hash_of_its_layer(self):
        tree = self.unpack()
        text = (tree / "stick/layer.sha256").read_text()
        self.assertEqual(text, f"{hashlib.sha256(DEB).hexdigest()}  t3os-packages.squashfs\n")
        # Newer than VERSION means edited.
        self.assertEqual((tree / "stick/layer.sha256").stat().st_mtime, (tree / "VERSION").stat().st_mtime)
        self.assertFalse(self.build(tree)[0]["modified"])

    def test_publish_needs_no_shasum(self):  # Fedora has none
        broken = self.tmp / "bin/shasum"
        broken.write_text("#!/bin/sh\nexit 127\n")
        broken.chmod(0o755)
        if not shutil.which("sha256sum"):
            self.skipTest("needs sha256sum")
        self.unpack()
        name, tarball = "t3os.tar.gz", self.clone / "stick/.cache/t3os.tar.gz"
        self.assertEqual((self.clone / "stick/.cache/t3os.tar.gz.sha256").read_text(),
                         f"{hashlib.sha256(tarball.read_bytes()).hexdigest()}  {name}\n")

    def test_a_missing_layer_stops_the_release(self):
        self.git("update-ref", "refs/remotes/origin/main", "HEAD")
        result = subprocess.run([self.clone / "bin/publish"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("stick/layer.sh", result.stderr)
        self.assertFalse((self.clone / "stick/.cache/t3os.tar.gz").exists())

    def test_no_commit_stops_the_build(self):
        shutil.rmtree(self.clone / ".git")
        for parent in (None, "a repo around it, such as dotfiles"):
            with self.subTest(parent=parent):
                if parent:
                    subprocess.run(["git", "init", "-q", self.tmp], env=self.env, check=True)
                result = subprocess.run([self.clone / "stick/build.sh"], env=self.env, capture_output=True, text=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("cannot tell which commit", result.stderr)

    def test_a_release_needs_a_pushed_commit(self):
        result = subprocess.run([self.clone / "bin/publish"], env=self.env, capture_output=True, text=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("not on origin/main", result.stderr)


class TextTests(unittest.TestCase):
    def test_a_damaged_byte_only_invalidates_its_own_line(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "history.jsonl")
            line = {"version": "0.0.1", "stage": "alpha", "commit": "a" * 40, "modified": False}
            path.write_bytes(b"\xff\n" + json.dumps(line).encode() + b"\nnull\n{}\n\xff\n")
            self.assertEqual(release["last_line"](path), line)

    def test_the_last_whole_line_counts(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "history.jsonl")
            line = {"version": "0.0.1", "stage": "alpha", "commit": "a" * 40, "modified": False}
            for add, text in (
                (json.dumps(line), "Alpha Release 0.0.1 (aaaaaaa)"),
                (json.dumps({**line, "modified": True}), "Alpha Release 0.0.1 (aaaaaaa + local changes)"),
                (json.dumps({**line, "version": None, "commit": None}), "unknown version, from before 0.0.1"),
                (json.dumps({**line, "target": {"version": "0.0.2"}}), "Alpha Release 0.0.1 (aaaaaaa)"),
                (json.dumps({**line, "version": "0.1.0", "stage": "", "commit": "b" * 40}), "Release 0.1.0 (bbbbbbb)"),
                ('{"time":"2026-', "Release 0.1.0 (bbbbbbb)"),
            ):
                with path.open("a") as file:
                    file.write(add + "\n")
                self.assertEqual(release["text"](release["last_line"](path)), text)

    def test_the_docs_name_this_version(self):
        name = f"{VERSION['stage'].capitalize()} Release {VERSION['version']}"
        self.assertIn(name, (ROOT / "README.md").read_text())
        self.assertIn(f"## v{VERSION['version']}\n", (ROOT / "CHANGELOG.md").read_text())
