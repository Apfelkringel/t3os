"""Run the fork update against two local repositories, without network access."""

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


class ForkSyncTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        home = Path(tmp.name).resolve()
        self.upstream = home / "upstream"
        self.fork = home / "fork"
        self.latest = home / "latest"
        self.env = dict(os.environ, HOME=str(home), PATH=f"{home}:{os.environ['PATH']}",
                        GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1", GIT_ALLOW_PROTOCOL="file",
                        GIT_AUTHOR_NAME="tester", GIT_COMMITTER_NAME="tester",
                        GIT_AUTHOR_EMAIL="tester@example.invalid", GIT_COMMITTER_EMAIL="tester@example.invalid")
        curl = home / "curl"
        curl.write_text('#!/bin/sh\ncat "$HOME/latest"\n')
        curl.chmod(0o755)
        self.git(home, "init", "-q", "-b", "main", str(self.upstream))
        self.base = self.release("0.0.9")
        self.git(home, "clone", "-q", "--no-tags", str(self.upstream), str(self.fork))
        self.git(self.fork, "config", f"url.{self.upstream.as_uri()}.insteadOf", "https://github.com/pingdotgg/t3os.git")
        (self.fork / "bin").mkdir()
        shutil.copy2(Path(__file__).resolve().parents[1] / "bin/fork-sync", self.fork / "bin")
        (self.fork / "local").write_text("our fix")
        self.head = self.commit(self.fork, "fork")

    def git(self, repo, *args):
        return subprocess.run(["git", *args], cwd=repo, env=self.env, check=True, text=True,
                              capture_output=True).stdout.strip()

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-qm", message)
        return self.git(repo, "rev-parse", "HEAD")

    def release(self, version):
        text = f"version={version}\nstage=alpha\ncommit=$Format:%H$\n"
        (self.upstream / "VERSION").write_text(text)
        rev = self.commit(self.upstream, version)
        self.git(self.upstream, "tag", "-a", "-m", version, f"v{version}")
        self.latest.write_text(text.replace("$Format:%H$", rev))
        return rev

    def sync(self, *args, rc=0):
        result = subprocess.run([sys.executable, self.fork / "bin/fork-sync", *args], cwd=self.fork,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, rc, result.stdout + result.stderr)
        self.assertEqual(self.git(self.fork, "rev-parse", "HEAD"), self.head)
        self.assertFalse(self.git(self.fork, "status", "--porcelain"))
        return result.stdout + result.stderr

    def branches(self):
        return self.git(self.fork, "for-each-ref", "--format=%(refname:short)", "refs/heads")

    def test_current_even_without_local_tags(self):
        self.assertIn("0.0.9", self.sync("--check"))
        self.sync()
        self.assertEqual(self.branches(), "main")

    def test_check_then_prepare_one_repeatable_merge(self):
        (self.upstream / "new").write_text("their fix")
        target = self.release("0.0.10")
        self.assertIn("0.0.10", self.sync("--check", rc=3))
        self.assertEqual(self.branches(), "main")
        branch = "sync/v0.0.10"
        self.assertIn(branch, self.sync())
        prepared = self.git(self.fork, "rev-parse", branch)
        self.assertEqual(self.git(self.fork, "show", "-s", "--format=%P", branch), f"{self.head} {target}")
        for name, value in (("local", "our fix"), ("new", "their fix")):
            self.assertEqual(self.git(self.fork, "show", f"{branch}:{name}"), value)
        self.assertIn(branch, self.sync())
        self.assertEqual(self.git(self.fork, "rev-parse", branch), prepared)
        self.git(self.fork, "merge", "--ff-only", branch)
        self.head = prepared
        self.sync("--check")

    def test_conflict_leaves_no_merge_or_new_branch(self):
        (self.upstream / "local").write_text("their change")
        self.release("0.0.10")
        self.assertIn("local", self.sync(rc=1))
        self.assertEqual(self.branches(), "main")

    def test_preserve_existing_work_on_the_candidate_branch(self):
        self.release("0.0.10")
        self.git(self.fork, "branch", "sync/v0.0.10")
        self.sync(rc=1)
        self.assertEqual(self.git(self.fork, "rev-parse", "sync/v0.0.10"), self.head)

    def test_head_changed_during_the_download(self):
        self.release("0.0.10")
        (self.latest.parent / "curl").write_text(
            '#!/bin/sh\ngit commit --allow-empty -qm concurrent && cat "$HOME/latest"\n')
        result = subprocess.run([sys.executable, self.fork / "bin/fork-sync"], cwd=self.fork,
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertEqual(self.git(self.fork, "log", "-1", "--format=%s"), "concurrent")
        self.assertEqual(self.branches(), "main")

    def test_a_republished_version_is_not_an_update(self):
        self.git(self.upstream, "commit", "--allow-empty", "-qm", "replacement")
        self.git(self.upstream, "tag", "-f", "v0.0.9", "HEAD")
        rev = self.git(self.upstream, "rev-parse", "HEAD")
        self.latest.write_text(self.latest.read_text().replace(self.base, rev))
        self.sync(rc=1)
        self.assertEqual(self.branches(), "main")

    def test_uncommitted_work_is_neither_included_nor_replaced(self):
        self.release("0.0.10")
        (self.fork / "local").write_text("staged change")
        self.git(self.fork, "add", "local")
        (self.fork / "local").write_text("unstaged change")
        subprocess.run([sys.executable, self.fork / "bin/fork-sync"], cwd=self.fork,
                       env=self.env, check=True, capture_output=True)
        self.assertEqual(self.git(self.fork, "show", "sync/v0.0.10:local"), "our fix")
        self.assertEqual(self.git(self.fork, "show", ":local"), "staged change")
        self.assertEqual((self.fork / "local").read_text(), "unstaged change")

    def test_reject_retraction_retag_and_malformed_download(self):
        original = self.latest.read_text()
        self.release("0.0.8")
        self.sync(rc=1)
        self.latest.write_text(original)
        self.git(self.upstream, "tag", "-f", "v0.0.9", "HEAD")
        self.sync(rc=1)
        for text in (original + "version=0.0.8\n", "not a version\n", original.replace(self.base, "bad")):
            self.latest.write_text(text)
            self.sync(rc=1)
        self.assertEqual(self.branches(), "main")

    def test_tag_and_released_files_must_agree(self):
        target = self.release("0.0.10")
        advertised = self.latest.read_text()
        self.latest.write_text(advertised.replace(target, self.base))
        self.sync(rc=1)
        self.latest.write_text(advertised.replace("alpha", "beta"))
        self.sync(rc=1)
        self.assertEqual(self.branches(), "main")

    def test_unrelated_release_line_cannot_replace_the_fork(self):
        self.git(self.upstream, "switch", "--orphan", "other")
        self.release("0.0.10")
        self.sync(rc=1)
        self.assertEqual(self.branches(), "main")
