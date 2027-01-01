import os
import subprocess
import tempfile
import unittest
from pathlib import Path

BIN = Path(__file__).resolve().parents[1] / "stick/root/usr/local/bin"


class CommitTests(unittest.TestCase):
    def test_waits_for_the_commit_and_the_worktree_index_without_changing_git(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp).resolve()
            repo = home / "main checkout"
            work = home / "second checkout"
            env = dict(HOME=str(home), PATH=f"{home}:{BIN}:{os.environ['PATH']}", GIT_CONFIG_NOSYSTEM="1",
                       GIT_AUTHOR_NAME="test", GIT_AUTHOR_EMAIL="test@example.invalid",
                       GIT_COMMITTER_NAME="test", GIT_COMMITTER_EMAIL="test@example.invalid")

            def git(*args, expected=0, warning=None, **extra):
                result = subprocess.run(["git", *args], env=env | extra, cwd=home, capture_output=True, text=True)
                self.assertEqual(result.returncode, expected, result)
                if warning:
                    self.assertIn(warning, result.stderr)
                return result.stdout.strip()

            marker = home / "written"
            sync = home / "sync"
            sync.write_text("""#!/bin/sh
set -eu
test "$1" = -f && test "$2" = -- || exit 2
shift 2
git log -1 --format=%s >>"$HOME/written"
for dir do (cd "$dir" && pwd -P) >>"$HOME/written"; done
exit "${FAIL_SYNC:-0}"
""")
            sync.chmod(0o755)
            git("init", "-q", "-b", "main", str(repo))
            (repo / "file").write_text("one")
            git("-C", str(repo), "add", "file")
            git("-C", str(repo), "commit", "-qm", "base")
            git("-C", str(repo), "worktree", "add", "-qb", "next", str(work))
            config = (repo / ".git/config").read_bytes()
            cmd = ("-C", str(work), "t3os-commit")
            git(*cmd, "-m", "nothing", expected=1)
            self.assertFalse(marker.exists())
            (work / "file").write_text("two")
            git(*cmd, "-qam", "second version")
            self.assertEqual(git("-C", str(work), "show", "HEAD:file"), "two")
            first, *dirs = marker.read_text().splitlines()
            self.assertEqual(first, "second version")
            self.assertIn(str(repo / ".git"), dirs)
            self.assertIn(git("-C", str(work), "rev-parse", "--absolute-git-dir"), dirs)
            git(*cmd, "--allow-empty", "-qm", "saved", expected=1, FAIL_SYNC="1", warning="git log")
            self.assertEqual(git("-C", str(work), "log", "-1", "--format=%s"), "saved")
            self.assertEqual((repo / ".git/config").read_bytes(), config)

            objects = home / "other objects"
            objects.mkdir()
            index = home / "other index"
            index.mkdir()
            other = dict(GIT_INDEX_FILE=str(index / "index"), GIT_OBJECT_DIRECTORY=str(objects),
                         GIT_ALTERNATE_OBJECT_DIRECTORIES=str(repo / ".git/objects"))
            git("-C", str(work), "add", "file", **other)
            marker.unlink()
            git(*cmd, "--allow-empty", "-qm", "outside", **other)
            self.assertTrue({str(objects), str(index)} <= set(marker.read_text().splitlines()))
