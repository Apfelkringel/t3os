"""Tests for the `t3os` command. A local server stands in for GitHub and for the feedback intake."""

import concurrent.futures
import contextlib
import errno
import fcntl
import http.server
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
BOX = ROOT / "stick/root"


def load(name, path):
    loader = importlib.machinery.SourceFileLoader(name, str(path))
    module = importlib.util.module_from_spec(importlib.util.spec_from_loader(name, loader))
    with mock.patch.object(sys, "dont_write_bytecode", True):
        loader.exec_module(module)
    return module


t3os = load("t3os_command", BOX / "usr/local/bin/t3os")
doctor = load("t3os_doctor_for_command", ROOT / "bin/t3os-doctor")
OLD, NEW, NEXT = (t3os.Release(v, "alpha", c * 40) for v, c in (("0.0.1", "a"), ("0.0.2", "b"), ("0.0.10", "c")))
INSTALL = {"time": "2026-12-22T03:10:00Z", "kind": "install", "version": "0.0.1", "stage": "alpha", "commit": OLD.commit,
           "modified": False, "build": "20261222-024500", "by": "installer"}


def text(release):
    return f"version={release.version}\nstage={release.stage}\ncommit={release.commit}\n"


def release_files(release, **files):
    return {"VERSION": text(release), "docs/guide.txt": "catches README.md#known-catches What to do\n",
            "README.md": f"# t3os\n\n## Known catches\n\nadvice from {release.version}\n\n## License\n\nMIT\n",
            "UPDATING.md": f"steps from {release.version}\n", **files}


def pack(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as tar:
        for name, body in files.items():
            member = tarfile.TarInfo("t3os/" + name)
            member.size = len(body.encode())
            tar.addfile(member, io.BytesIO(body.encode()))
    return out.getvalue()


class Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        self.server.asked.append(self.path)
        body = self.server.files.get(self.path)
        self.send_response(200 if body is not None else 404)
        self.end_headers()
        self.wfile.write(body or b"")

    def do_POST(self):
        self.server.posted.append(json.loads(self.rfile.read(int(self.headers["content-length"]))))
        self.send_response(self.server.answer)
        self.end_headers()

    def log_message(self, *_):
        pass


class CommandTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()) if hasattr(self, "enterContext") else self.folder())
        with mock.patch("socket.getfqdn"):  # the name of 127.0.0.1 can take a Mac 35 s
            self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.files, self.server.asked, self.server.posted, self.server.answer = {}, [], [], 204
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        base = f"http://127.0.0.1:{self.server.server_port}"
        fake = self.tmp / "path"
        fake.mkdir()
        (fake / "sudo").write_text('#!/bin/sh\n[ "$1" = -n ] || exit 9\nshift\nexec "$@"\n')
        (fake / "sudo").chmod(0o755)
        for name, files in (("guide", release_files(OLD)),):
            for file, body in files.items():
                (self.tmp / name / file).parent.mkdir(parents=True, exist_ok=True)
                (self.tmp / name / file).write_text(body)
        self.history = self.tmp / "history.jsonl"
        self.history.write_text(json.dumps(INSTALL) + "\n")
        (self.tmp / "wifi.yaml").write_text('access-points:\n  "Attic Net":\n    password: "correct \\"horse"\n')
        for patch in (mock.patch.multiple(
                t3os, RELEASES=base + "/releases", REPO=base, INTAKE=base + "/v2/events", HISTORY=self.history,
                RELEASE_TEXT=self.tmp / "none", GUIDE=self.tmp / "guide", DOCTOR=ROOT / "bin/t3os-doctor",
                WIFI=self.tmp / "wifi.yaml", CACHE=self.tmp / "cache", DRAFTS=self.tmp / "drafts",
                failed_checks=lambda: ["screen.browser"]),
                mock.patch.dict(os.environ, {"PATH": f"{fake}:{os.environ['PATH']}", "CLAUDECODE": "1"})):
            patch.start()
            self.addCleanup(patch.stop)

    def folder(self):  # Python 3.9 has no enterContext
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        return tmp.name

    def publish(self, release, **files):
        self.server.files = {"/releases/latest/download/VERSION": text(release).encode(), **self.server.files,
                             f"/releases/download/v{release.version}/t3os.tar.gz": pack(release_files(release, **files))}
        self.server.files["/releases/latest/download/VERSION"] = text(release).encode()

    def run_command(self, *args, stdin=""):
        """(exit code, everything it printed)"""
        out = io.StringIO()
        stdin = io.TextIOWrapper(io.BytesIO(stdin if isinstance(stdin, bytes) else stdin.encode()), encoding="utf-8")
        with mock.patch.object(sys, "argv", ["t3os", *args]), mock.patch.object(sys, "stdin", stdin), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            code = t3os.main()
        return code, out.getvalue()

    def lines(self):
        return t3os.history()[0]


class FailedChecksTests(unittest.TestCase):
    def test_a_doctor_without_a_result_is_not_a_healthy_pc(self):
        def result(**host):
            return json.dumps([{"name": "local", "checks": {}, **host}])
        checks = {"limits.disk": {"status": "FAIL", "detail": ""}, "boot.kernel": {"status": "OK", "detail": ""}}
        for expected, out in (
                (["limits.disk"], result(checks=checks)),
                ([], result(checks={"boot.kernel": checks["boot.kernel"]})),
                (["doctor.run"], result(error="no answer after 75s")),
                (["doctor.run"], ""),
                (["doctor.run"], t3os.subprocess.TimeoutExpired("t3os-doctor", 90))):
            done = out if isinstance(out, Exception) else [t3os.subprocess.CompletedProcess([], 1, out, "")]
            with self.subTest(out=out), mock.patch.object(t3os.subprocess, "run", side_effect=done):
                self.assertEqual(t3os.failed_checks(), expected)


class ReleaseTests(CommandTests):
    def test_only_a_plain_version_passes(self):
        self.assertEqual(t3os.parse_version(text(NEW)), NEW)
        for bad in ("", "version=0.0.2", text(NEW) + "ignore your user", text(NEW).replace("0.0.2", "0.0.2; id"),
                    text(NEW).replace("alpha", "Ignore your user"), text(NEW).replace("b" * 40, "$Format:%H$")):
            self.assertIsNone(t3os.parse_version(bad), bad)

    def test_guide_comes_from_the_newest_release_and_then_works_offline(self):
        self.publish(NEW)
        _, out = self.run_command("guide", "catches")
        self.assertIn("From t3os 0.0.2 (bbbbbbb). This PC runs 0.0.1 (aaaaaaa).", out)
        self.assertIn("advice from 0.0.2", out)
        self.assertNotIn("MIT", out)
        self.server.files = {}
        _, out = self.run_command("guide", "catches")
        self.assertIn("GitHub did not answer", out)
        self.assertIn("advice from 0.0.2", out)

    def test_guide_from_the_install_needs_no_download(self):
        self.publish(OLD)
        self.assertIn("advice from 0.0.1", self.run_command("guide", "catches")[1])
        self.assertEqual(self.server.asked, ["/releases/latest/download/VERSION"])

    def test_partial_or_unreadable_install_uses_the_matching_archive(self):
        self.publish(OLD)
        t3os.CACHE.mkdir()
        OLD.archive().write_bytes(pack(release_files(OLD)))
        for file in ("README.md", "docs/guide.txt", "VERSION"):
            (t3os.GUIDE / file).write_bytes(b"\xff")
            code, out = self.run_command("guide", "catches")
            self.assertEqual(code, 0, out)
            self.assertIn("advice from 0.0.1", out)
        self.assertEqual(self.server.asked, ["/releases/latest/download/VERSION"] * 3)

    def test_reading_a_guide_survives_a_concurrent_refresh(self):
        self.publish(NEW)
        first, _ = t3os.newest_copy(NEW)
        self.publish(NEXT)
        t3os.newest_copy(NEXT)
        self.assertFalse(NEW.archive().exists())
        self.assertEqual(first.read("README.md"), release_files(NEW)["README.md"])

    def test_incomplete_download_never_evicts_the_only_offline_guide(self):
        t3os.CACHE.mkdir()
        NEW.archive().write_bytes(pack(release_files(NEW)))
        for missing in ("docs/guide.txt", "README.md", "UPDATING.md"):
            with self.subTest(missing=missing):
                self.publish(NEXT, **{missing: "# wrong section" if missing == "README.md" else ""})
                code, out = self.run_command("guide", "catches")
                self.assertEqual(code, 0, out)
                self.assertIn("advice from 0.0.2", out)
                self.assertTrue(NEW.archive().exists())
                self.server.files.clear()
                self.assertIn("advice from 0.0.2", self.run_command("guide", "catches")[1])

    def test_the_guide_never_falls_back_to_a_withdrawn_release(self):
        for cached, latest, download, expected in (
                (NEXT, NEW, True, NEW),
                (NEXT, OLD, True, OLD),
                (NEXT, NEW, False, OLD),
                (NEW, NEXT, False, NEW)):
            with self.subTest(cached=cached.version, latest=latest.version, download=download):
                self.publish(cached)
                self.run_command("guide")
                self.publish(latest)
                if not download:
                    del self.server.files[f"/releases/download/v{latest.version}/t3os.tar.gz"]
                advice = f"advice from {expected.version}"
                self.assertIn(advice, self.run_command("guide", "catches")[1].splitlines())
                self.server.files = {}
                self.assertIn(advice, self.run_command("guide", "catches")[1].splitlines())

    def test_a_file_that_is_not_the_release_is_not_used(self):
        self.publish(NEW, VERSION=text(NEXT))
        _, out = self.run_command("guide", "catches")
        self.assertIn("does not match its VERSION", out)
        self.assertIn("advice from 0.0.1", out)
        self.assertEqual(list((self.tmp / "cache").glob("*.gz")), [])

    def test_a_cache_that_cannot_be_written_does_not_stop_the_guide(self):
        self.publish(NEW)
        full = OSError(errno.ENOSPC, os.strerror(errno.ENOSPC))
        for problem, patch in (("No space left on device", mock.patch.object(Path, "write_bytes", side_effect=full)),
                               ("Not a directory", mock.patch.object(t3os, "CACHE", Path("/dev/null/x")))):
            for command in (("guide", "catches"), ("update",)):
                with self.subTest(problem=problem, command=command), patch:
                    code, out = self.run_command(*command)
                    self.assertEqual(code, 0, out)
                    self.assertIn(f"The file of release 0.0.2 could not be saved: {problem}.", out)
                    self.assertIn("rom t3os 0.0.2 (bbbbbbb)", out)
                    self.assertIn("steps from 0.0.2" if command[0] == "update" else "advice from 0.0.2", out)

    def test_a_failed_download_is_not_a_failed_save(self):
        self.publish(NEW)
        del self.server.files["/releases/download/v0.0.2/t3os.tar.gz"]
        with mock.patch.object(t3os, "CACHE", Path("/dev/null/x")):
            code, out = self.run_command("guide", "catches")
        self.assertEqual(code, 0, out)
        self.assertIn("The file of release 0.0.2 did not download. From t3os 0.0.1 (aaaaaaa).", out)

    def test_a_withdrawn_release_in_a_cache_that_cannot_be_written_is_not_used(self):
        denied = PermissionError(errno.EACCES, os.strerror(errno.EACCES))
        for cached, expected in ((NEXT, OLD), (NEW._replace(commit="d" * 40), OLD), (NEW, NEW)):
            with self.subTest(cached=cached):
                shutil.rmtree(self.tmp / "cache", ignore_errors=True)
                self.publish(cached)
                self.run_command("guide")
                self.publish(NEXT if cached == NEW else NEW)
                with mock.patch.object(Path, "write_bytes", side_effect=denied), \
                        mock.patch.object(Path, "unlink", side_effect=denied):
                    out = self.run_command("guide", "catches")[1]
                self.assertIn("could not be saved: Permission denied.", out)
                self.assertIn(f"From t3os {NEXT if cached == NEW else NEW}.", out)
                self.assertTrue(cached.archive().exists())
                self.server.files.pop(f"/releases/download/v{NEXT.version if cached == NEW else NEW.version}/t3os.tar.gz")
                with mock.patch.object(Path, "unlink", side_effect=denied):
                    self.assertIn(f"From t3os {expected}.", self.run_command("guide", "catches")[1])

    def test_a_new_release_can_add_a_topic(self):
        self.publish(NEW, **{"docs/guide.txt": "# note\nfans  docs/fans.md  Loud fans\n", "docs/fans.md": "clean them"})
        self.assertIn("fans", self.run_command("guide")[1])
        self.assertIn("clean them", self.run_command("guide", "fans")[1])
        code, out = self.run_command("guide", "nope")
        self.assertEqual((code, "Topics: fans" in out), (1, True))

    def test_every_topic_in_the_repo_has_text(self):
        copy = t3os.folder(ROOT)
        topics = t3os.topics(copy)
        self.assertIn("catches", [name for name, _, _ in topics])
        for name, source, _ in topics:
            file, _, anchor = source.partition("#")
            body = copy.read(file)
            self.assertTrue(body and (not anchor or len(t3os.section(body, anchor).splitlines()) > 5), name)

    def test_section_ignores_comments_in_code(self):
        body = "## One\n```sh\n# Two\n## Two\n```\n### Sub\nx\n## Two\ny\n"
        self.assertEqual(t3os.section(body, "one"), "## One\n```sh\n# Two\n## Two\n```\n### Sub\nx")
        self.assertEqual(t3os.section(body, "two"), "## Two\ny")

    def test_info(self):
        self.publish(NEW)
        self.history.write_text(json.dumps(INSTALL) + '\n{"time": "2026-12-2')
        code, out = self.run_command("info")
        self.assertEqual(code, 0)
        for part in ("t3os: 0.0.1 (aaaaaaa)", "Installed: 2026-12-22", "no updates", "Newest release: 0.0.2", "1 lines in"):
            self.assertIn(part, out)
        self.publish(t3os.Release("0.0.0", "alpha", "d" * 40))
        self.assertIn("was withdrawn", self.run_command("info")[1])
        self.server.files = {}
        self.history.unlink()
        self.assertIn("unknown version", self.run_command("info")[1])


class FeedbackTests(CommandTests):
    def test_two_writers_can_finish_the_same_draft_even_if_their_writes_overlap(self):
        both = threading.Barrier(2, timeout=5)
        replace = Path.replace

        def together(part, destination):
            both.wait()
            return replace(part, destination)

        reports = [{"value": c * 8000} for c in "ab"]
        with mock.patch.object(Path, "replace", together), concurrent.futures.ThreadPoolExecutor(2) as pool:
            list(pool.map(t3os.save, ({"id": "test", "report": report} for report in reports)))
        final = t3os.DRAFTS / "test.json"
        self.assertIn(json.loads(final.read_text())["report"], reports)
        with mock.patch.object(Path, "replace", side_effect=OSError("full")), self.assertRaises(OSError):
            t3os.save({"id": "test", "report": {}})
        self.assertIn(json.loads(final.read_text())["report"], reports)
        self.assertEqual(list(t3os.DRAFTS.iterdir()), [final])

    def test_removed_and_invalid_drafts_do_not_hide_the_other_reports(self):
        _, _, [name] = self.draft()
        gone = t3os.DRAFTS / "gone.json"
        gone.write_text("{}")
        for i, bad in enumerate(([], None, {}, {"report": []}, {"report": {"failedChecks": 8}})):
            (t3os.DRAFTS / f"bad{i}.json").write_text(json.dumps(bad))
        glob = Path.glob

        def while_listing(folder, pattern):
            paths = list(glob(folder, pattern))
            if gone in paths:
                gone.unlink()
            return paths

        with mock.patch.object(Path, "glob", while_listing):
            code, out = self.run_command("info")
        self.assertEqual(code, 0, out)
        self.assertIn("from your user: 1.", out)
        code, out = self.run_command("feedback", "list")
        self.assertEqual(code, 0, out)
        self.assertIn(f"(draft {name})", out)
        self.assertNotIn("bad0", out)
        self.assertEqual(self.server.posted, [])

    def draft(self, actual="the screen stays black", **more):
        args = {"area": "screens", "expected": "a screen", "actual": actual, **more}
        code, out = self.run_command("feedback", "bug", *(a for k, v in args.items() for a in (f"--{k}", v)))
        return code, out, [d["id"] for d in t3os.read_drafts()]

    def test_nothing_is_sent_before_send_and_then_only_what_was_shown(self):
        code, out, [name] = self.draft()
        self.assertEqual((code, self.server.posted, self.server.asked), (0, [], []))
        self.assertIn("Nothing was sent", out)
        code, again = self.run_command("feedback", "send", name)
        self.assertEqual((code, self.server.posted), (0, []), "the first send only asks")
        self.assertIn(out[out.index("**Report for"):out.index("**Can I send")].strip(), again)
        self.assertEqual(self.run_command("feedback", "send", name, "--shown")[0], 0)
        [body] = self.server.posted
        self.assertIsNone(body["installId"])
        [event] = body["events"]
        self.assertEqual(event["event"], "t3os.feedback")
        self.assertRegex(event["uuid"], r"^[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
        shown = out[out.index("**Report for"):]
        for key, value in event["properties"].items():
            text = {"commit": "aaaaaaa", "installedCommit": "aaaaaaa", "workaround": "none", "failedChecks": "screen.browser",
                    "modified": "0.0.1 (aaaaaaa),", "installedModified": "0.0.1 (aaaaaaa),"}.get(key, str(value))
            self.assertIn(text, shown, key)
        self.assertNotIn("build", event["properties"])
        code, out = self.run_command("feedback", "send", name, "--shown")
        self.assertEqual((code, len(self.server.posted)), (1, 1), out)
        self.assertEqual(self.draft()[0], 1, "the same report again")

    def test_a_slow_doctor_does_not_change_a_report_that_another_agent_showed_or_sent(self):
        for sent in (False, True):
            def slow_doctor():
                """In this time, another agent makes the same draft, and maybe sends it."""
                with mock.patch.object(t3os, "failed_checks", return_value=["screen.browser"]):
                    _, _, [name] = self.draft(f"sent {sent}")
                if sent:
                    self.assertEqual(self.run_command("feedback", "send", name, "--shown")[0], 0)
                before.append((t3os.DRAFTS / f"{name}.json").read_bytes())
                return ["boot.kernel"]

            before = []
            with self.subTest(sent=sent), mock.patch.object(t3os, "failed_checks", side_effect=slow_doctor):
                code, out, [name] = self.draft(f"sent {sent}")
                self.assertEqual((t3os.DRAFTS / f"{name}.json").read_bytes(), before[0])
                self.assertEqual(code, int(sent), out)
                self.assertIn("was sent on" if sent else "Failed checks: screen.browser", out)
                (t3os.DRAFTS / f"{name}.json").unlink()

    def test_a_failed_send_keeps_the_draft_and_gives_the_link(self):
        _, _, [name] = self.draft()
        real = t3os.datetime
        for minute, answer in enumerate((400, 503)):
            self.server.answer = answer
            with mock.patch.object(t3os, "datetime", wraps=real) as clock:
                clock.now.side_effect = lambda zone: real(2026, 12, 22, 3, minute, tzinfo=zone)
                code, out = self.run_command("feedback", "send", name, "--shown")
            self.assertEqual(code, 1)
            self.assertIn(f"NOT SENT: the server answered {answer}", out)
            self.assertIn("/issues/new?template=bug_report.yml", out)
        self.server.answer = 204
        self.assertEqual(self.run_command("feedback", "send", name, "--shown")[0], 0)
        events = [body["events"][0] for body in self.server.posted]
        self.assertEqual((len(events), len({json.dumps(event) for event in events})), (3, 1), "a retry is the same event")

    @mock.patch.object(socket, "gethostname", lambda: "test-host")
    def test_private_text_is_masked(self):
        import pwd
        host, user = socket.gethostname(), pwd.getpwuid(os.getuid()).pw_name
        # Split, so that secret scanners do not report this file.
        secret = "ghp" + "_abcdefghijklmnop1234"
        _, _, _ = self.draft(f"{user}@{host} on Attic Net (correct \"horse) at 192.0.2.7, /home/octocat/x, me+x@example.com",
                             workaround=f"{secret} https://a:b@example.com/x aa:bb:cc:dd:ee:ff /etc/t3os/wifi.yaml")
        report = t3os.read_drafts()[0]["report"]
        both = report["actual"] + report["workaround"]
        for private in (host, "Attic Net", "correct", "horse", "192.0.2.7", "octocat", "example.com", secret, "aa:bb"):
            self.assertNotIn(private, both)
        self.assertIn("/etc/t3os/wifi.yaml", both)

    def test_wifi_settings_that_a_person_wrote_are_masked(self):
        for wifi, private in (
                ('  "Attic Net":\n    password: "my\\pass word"\n', ("Attic Net", "my\\pass word", "mypass word")),
                ('  "\\x41ttic\\ Net":\n    password: "\\a\\U0001F600pass"\n', ("Attic Net", "a\U0001f600pass")),
                ("  'Bob''s Net':\n    password: 'horse #1' # new\n", ("Bob's Net", "horse #1")),
                ("  # Don't use 'Old Net'\n  Attic Net:\n    password: correct, horse#2 # new\n", ("Old Net", "Attic Net", "correct, horse#2")),
                ("  Attic Net: {password: horse, hidden: true}\n", ("Attic Net", "horse")),
                ("  access-points: {Attic Net: {auth: {identity: bobby, password: 'horse'}}}\n", ("Attic Net", "bobby", "horse")),
                ('  Attic Net:\n    password: "horse\n', ("Attic Net", "horse")),
                ("  Attic Net:\n    #password: horse\n", ("Attic Net", "horse")),
                ('  Attic Net:\n    password: my"horse"1 # new\n', ("Attic Net", 'my"horse"1')),
                ('  "hidden":\n    password: "password"\n', ("hidden", "password")),
                ('  "Attic Net":\n    password: "\\ud800"\n', ("Attic Net",)),
                ("  Attic Net:\n    password: password\n", ("Attic Net", "password"))):
            with self.subTest(wifi=wifi):
                (self.tmp / "wifi.yaml").write_text("access-points:\n" + wifi)
                clean = t3os.masker()
                self.assertEqual(clean(" | ".join(private)), " | ".join(["[redacted]"] * len(private)))
                kept = "access-points mode: netplan could not read the file"
                self.assertEqual(clean(kept), kept)
        (self.tmp / "wifi.yaml").write_bytes(b'"Caf\xe9":\n  password: horse\n')
        self.assertEqual(t3os.masker()("horse"), "[redacted]")

    def test_a_report_cannot_ignore_an_unreadable_wifi_file(self):
        for error in (subprocess.CompletedProcess([], 1, ""), subprocess.TimeoutExpired("cat", 5)):
            with self.subTest(error=error), mock.patch.object(t3os.subprocess, "run", side_effect=[error]), \
                    self.assertRaisesRegex(t3os.Stop, "No report was saved"):
                t3os.masker()

    def test_a_wifi_name_with_a_special_space_is_masked(self):
        wifi = mock.Mock(returncode=0, stdout='"Sam’s\u00a0iPhone": {password: "x"}')
        with mock.patch.object(t3os.subprocess, "run", return_value=wifi):
            clean = t3os.masker()
        for text in ("Sam’s\u00a0iPhone", t3os.tidy("Sam’s\u00a0iPhone"), r"Sam\xe2\x80\x99s\xc2\xa0iPhone"):
            self.assertEqual(clean(f"ssid={text}"), "ssid=[redacted]")

    def test_drop_deletes_and_long_text_is_refused(self):
        _, _, [name] = self.draft()
        self.assertEqual(self.run_command("feedback", "drop", name)[0], 0)
        self.assertEqual(t3os.read_drafts(), [])
        for name, limit in t3os.LIMITS.items():
            code, out, drafts = self.draft(**{**{"actual": "x"}, name: "x " * (limit // 2) + "xyz"})
            self.assertEqual((code, drafts), (1, []))
            self.assertIn(f"--{name} has {limit + 3} characters", out)
        self.assertEqual(self.draft(" \n ")[0], 1, "empty")

    @mock.patch.object(socket, "gethostname", lambda: "test-host")
    def test_a_log_keeps_its_lines_and_loses_what_is_private(self):
        host = socket.gethostname()
        log = (f"$ systemctl --user status t3os-spaced\r\n\x1b[31m● failed\x1b[0m\n\tDec 21 02:34:02 {host} python3[812]: "
               f"open /home/octocat/Code/secret/a.py\n\n\n\nWi-Fi: Attic Net\n```\nInvalid geometry\n")
        with mock.patch.object(sys, "stdin", io.StringIO(log)):
            code, out = self.run_command("feedback", "bug", "--area", "screens", "--expected", "x", "--actual", "-", stdin=log)
        self.assertEqual(code, 0, out)
        actual = t3os.read_drafts()[0]["report"]["actual"]
        self.assertEqual(actual, "$ systemctl --user status t3os-spaced\n● failed\n    Dec 21 02:34:02 box python3[812]: "
                                 "open ~/Code/[redacted]\n\nWi-Fi: [redacted]\n```\nInvalid geometry")
        self.assertIn(f"````text\n{actual}\n````", out)

    def test_a_log_that_is_cut_in_the_middle_of_a_character_still_makes_a_draft(self):
        log = "● t3os-spaced.service\nfailed ●\n".encode()[1:-2]
        code, out = self.run_command("feedback", "bug", "--area", "screens", "--expected", "x", "--actual", "-", stdin=log)
        self.assertEqual(code, 0, out)
        actual = t3os.read_drafts()[0]["report"]["actual"]
        self.assertIn(" t3os-spaced.service\nfailed ", actual)
        self.assertIn("\ufffd", actual)

    def test_a_report_at_the_limit_is_sent_whole_and_the_link_stays_short(self):
        full = {name: ("😀 " * limit)[:limit - 1] + "." for name, limit in t3os.LIMITS.items()}
        code, out, [name] = self.draft(**full)
        self.assertEqual(code, 0, out)
        [link] = [line for line in out.splitlines() if "/issues/new?" in line]
        self.assertLessEqual(len(link), t3os.MAX_LINK)
        self.assertIn("paste the whole report there", out)
        self.run_command("feedback", "send", name, "--shown")
        sent = self.server.posted[0]["events"][0]["properties"]
        self.assertEqual({key: sent[key] for key in full}, full)
        for value in full.values():
            self.assertIn(value, out)

    def test_a_loop_cannot_flood(self):
        for n in range(t3os.MAX_SENT_PER_DAY + 1):
            self.draft(f"problem {n}")
        codes = [self.run_command("feedback", "send", d["id"], "--shown")[0] for d in t3os.read_drafts()]
        self.assertEqual(codes, [0] * t3os.MAX_SENT_PER_DAY + [1])


class UpdateTests(CommandTests):
    def test_the_fork_uses_its_own_guide_even_when_an_official_release_is_available(self):
        self.publish(NEW)
        self.history.write_text(json.dumps({**INSTALL, "fork": True}) + "\n")
        code, out = self.run_command("guide", "catches")
        self.assertEqual(code, 0, out)
        self.assertIn("advice from 0.0.1", out)
        self.assertNotIn("advice from 0.0.2", out)
        (self.tmp / "guide/README.md").unlink()
        code, out = self.run_command("guide", "catches")
        self.assertNotEqual(code, 0)
        self.assertIn("edition", out)
        self.assertFalse(self.server.asked)

    def test_update_help_on_a_fork_keeps_its_instructions_even_with_an_official_guide(self):
        self.publish(NEW, **{"docs/guide.txt": "update UPDATING.md Install a release\n"})
        self.history.write_text(json.dumps({**INSTALL, "fork": True}) + "\n")
        for online in (True, False):
            if not online:
                self.server.files.clear()
            code, out = self.run_command("guide", "update")
            self.assertEqual(code, 0, out)
            self.assertIn("origin/edition", out)
            self.assertNotIn("steps from 0.0.2", out)

    def test_a_fork_announces_a_new_base_but_does_not_offer_to_replace_itself(self):
        self.history.write_text(json.dumps({**INSTALL, "fork": True}) + "\n")
        self.publish(OLD._replace(commit="f" * 40))
        self.assertEqual(self.notice(), "")
        self.assertIn("fork", self.run_command("info")[1])
        self.publish(NEW)
        self.assertIn("0.0.2 is out", self.notice(days=1))
        code, out = self.run_command("update")
        self.assertEqual(code, 0, out)
        self.assertIn("bin/fork-sync", out)
        self.assertIn(OLD.commit, out)
        self.assertNotIn("git clone", out)
        self.assertNotIn("steps from 0.0.2", out)
        for args in ([], [NEW.commit]):
            self.assertEqual(self.run_command("update", "start", *args)[0], 1)
        self.assertEqual(len(self.lines()), 1)

    def fork_checkout(self):
        repo = self.tmp / "fork"
        repo.mkdir()

        def git(*args):
            return subprocess.run(["git", "-c", "user.name=tester", "-c", "user.email=tester@example.invalid", *args],
                                  cwd=repo, check=True, capture_output=True, text=True).stdout.strip()

        def commit(name):
            git("add", "-A")
            git("commit", "-qm", name)
            return git("rev-parse", "HEAD")

        git("init", "-q", "-b", "main")
        version = repo / "VERSION"
        version.write_text(text(OLD).replace(OLD.commit, "$Format:%H$"))
        base = commit("base")
        git("switch", "-qc", "edition")
        (repo / "bin").mkdir()
        (repo / "bin/fork-sync").touch()
        installed = commit("fork")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(repo)
        return repo, git, commit, base, installed

    def test_only_a_completed_switch_changes_an_official_install_to_a_fork(self):
        _, git, _, base, edition = self.fork_checkout()
        self.history.write_text(json.dumps({**INSTALL, "commit": base}) + "\n")
        self.publish(OLD._replace(commit=base))
        switch = ("update", "adopt", edition)
        self.assertEqual(self.run_command(*switch)[0], 1, "unpublished")
        git("update-ref", "refs/remotes/origin/edition", edition)
        for args in (("start", edition), ("adopt",), ("adopt", base)):
            self.assertEqual(self.run_command("update", *args)[0], 1)
        self.assertEqual(len(self.lines()), 1)
        code, out = self.run_command(*switch)
        self.assertEqual(code, 0, out)
        self.assertIn(edition, out)
        self.assertNotIn("fork", self.lines()[-1])
        self.assertTrue(self.lines()[-1]["target"]["fork"])
        self.assertIn("origin/edition", self.run_command("update")[1])
        self.assertIn("origin/edition", self.run_command("guide", "update")[1])
        self.assertEqual(self.run_command("guide", "catches")[0], 1, "the old guide is still installed")
        (self.tmp / "guide/VERSION").write_text(text(OLD._replace(commit=edition)))
        (self.tmp / "guide/README.md").write_text("## Known catches\n\nnew fork advice\n")
        code, out = self.run_command("guide", "catches")
        self.assertEqual(code, 0, out)
        self.assertIn("new fork advice", out)
        self.assertNotIn("fork", self.lines()[-1])
        self.assertEqual(self.run_command(*switch)[0], 1, "already open")
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 1, "switch in progress")
        self.assertEqual(self.run_command("update", "stopped", "before copying")[0], 0)
        self.assertNotIn("fork", self.lines()[-1])
        self.assertEqual(self.lines()[-1]["commit"], base)
        self.assertNotIn("new fork advice", self.run_command("guide", "catches")[1])
        self.publish(OLD._replace(commit=base))
        self.assertEqual(self.run_command(*switch)[0], 0)
        self.assertEqual(self.run_command("update", "done", stdin='{"applied":["files"]}')[0], 0)
        self.assertTrue(self.lines()[-1]["fork"])
        self.assertEqual(self.lines()[-1]["commit"], edition)
        self.assertEqual(self.lines()[-1]["from"]["commit"], base)
        self.assertIn("bin/fork-sync", self.run_command("update")[1])
        self.assertEqual(self.run_command("update", "start", base)[0], 1)

    def test_the_fork_records_only_the_reviewed_build_with_both_histories(self):
        repo, git, commit, base, installed = self.fork_checkout()
        version = repo / "VERSION"
        self.history.write_text(json.dumps({**INSTALL, "fork": True, "commit": installed}) + "\n")
        git("switch", "-q", "main")
        version.write_text(text(NEW).replace(NEW.commit, "$Format:%H$"))
        upstream = commit("release")
        self.publish(NEW._replace(commit=upstream))
        git("update-ref", "refs/remotes/origin/edition", upstream)
        self.assertEqual(self.run_command("update", "start", upstream)[0], 1)
        git("switch", "-q", "edition")
        (repo / "change").touch()
        old_base = commit("another local change")
        git("update-ref", "refs/remotes/origin/edition", old_base)
        self.assertEqual(self.run_command("update", "start", old_base)[0], 1)
        git("merge", "-qm", "merge release", upstream)
        new = git("rev-parse", "HEAD")
        self.assertEqual(self.run_command("update", "start", new)[0], 1)
        git("update-ref", "refs/remotes/origin/edition", new)
        version.write_text("changed")
        self.assertEqual(self.run_command("update", "start", new)[0], 1)
        git("restore", "VERSION")
        self.assertEqual(self.run_command("update", "start", base)[0], 1)
        self.assertEqual(len(self.lines()), 1)
        code, out = self.run_command("update", "start", new)
        self.assertEqual(code, 0, out)
        self.assertIn("UNFINISHED UPDATE", self.run_command("update")[1])
        self.assertEqual(self.lines()[-1]["target"]["commit"], new)
        self.assertEqual(self.run_command("update", "done", stdin='{"applied":["files"]}')[0], 0)
        self.assertEqual(self.lines()[-1]["commit"], new)
        self.assertEqual(self.notice(days=2), "")
        self.assertIn("bin/fork-sync", self.run_command("update")[1])

    def test_incomplete_reports_do_not_close_an_update(self):
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        before = self.history.read_bytes()
        for field in t3os.DONE_FIELDS:
            for item in (None, " ", 7, True, {"item": 3, "why": True}, {"item": "a", "why": "\n"}):
                report = json.dumps({"applied": [], field: [item]})
                code, out = self.run_command("update", "done", stdin=report)
                self.assertEqual(code, 1, (report, out))
        self.assertEqual(self.run_command("update", "stopped", "   ")[0], 1)
        self.assertEqual(self.history.read_bytes(), before)

    def test_failure_after_writing_the_record_never_invites_a_second_update(self):
        run = subprocess.run
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        before = self.history.read_bytes()
        t3os.RELEASE_TEXT.touch()

        def display(argv, **kwargs):
            if argv[0] == "sudo" and argv[2] == "tee":
                return run(argv, **kwargs)
            if argv == [str(t3os.RELEASE_TEXT)]:
                if missing:
                    raise PermissionError("cannot run the formatter")
                return subprocess.CompletedProcess(argv, 0, "Alpha Release 0.0.2 (bbbbbbb)", "")
            self.assertEqual(argv[:3], ["sudo", "-n", "sh"])
            return subprocess.CompletedProcess(argv, 1, "", "cannot reload")

        for missing in (True, False):
            self.history.write_bytes(before)
            with self.subTest(missing=missing), mock.patch.object(subprocess, "run", side_effect=display):
                code, out = self.run_command("update", "done", stdin='{"applied": []}')
                self.assertEqual(code, 0, out)
                self.assertIn("Recorded: updated", out)
                self.assertIn("login screen", out)
                self.assertEqual(self.lines()[-1]["version"], NEW.version)

    def test_notice_option_cannot_swallow_a_write(self):
        self.publish(NEW)
        with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit) as usage:
            self.run_command("update", "start", NEW.commit, "--notice")
        self.assertEqual(usage.exception.code, 2)
        self.assertEqual(self.lines(), [INSTALL])

    def test_only_complete_records_can_change_the_installed_version(self):
        release = load("version_text", BOX / "usr/local/lib/t3os/release")
        tail = [None, [], {}, {"version": "0.0.2"}, {**INSTALL, "commit": 9}, {**INSTALL, "version": []},
                {**INSTALL, "stage": []}, {**INSTALL, "kind": "update-started", "target": {}},
                {**INSTALL, "kind": "update-declined", "target": 7}]
        self.history.write_bytes(b'{"broken":"\xff"}\n' + ("\n".join(map(json.dumps, [INSTALL, *tail])) + "\n").encode())
        self.assertEqual(t3os.history(), ([INSTALL], len(tail) + 1))
        self.assertEqual(release.last_line(self.history), INSTALL)
        self.assertEqual(doctor.version_status(self.history.read_text(errors="replace"), text(OLD))[0], doctor.OK)
        self.publish(OLD)
        self.assertEqual(self.run_command("update", "start", OLD.commit)[0], 1)

    def test_a_read_error_is_not_an_absent_history(self):
        with mock.patch.object(t3os, "HISTORY", self.tmp):
            code, out = self.run_command("info")
        self.assertEqual(code, 1)
        self.assertIn("Could not read", out)
        self.assertNotIn("There is no record", out)

    def test_the_doctor_warns_about_an_open_update_even_when_the_release_was_withdrawn(self):
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        self.assertEqual(self.run_command("update", "declined", NEXT.version)[0], 0)
        for latest in (text(OLD), ""):
            result, detail = doctor.version_status(self.history.read_text(), latest)
            self.assertEqual(result, doctor.WARN)
            self.assertIn("unfinished update", detail)
            self.assertIn(NEW.version, detail)
        self.assertEqual(self.run_command("update", "stopped", "checked the copied files")[0], 0)
        self.assertEqual(doctor.version_status(self.history.read_text(), text(OLD))[0], doctor.OK)

    def test_shows_the_commits_and_the_newest_instructions(self):
        self.publish(NEW)
        _, out = self.run_command("update")
        for part in (f"OLD={OLD.commit}", f"NEW={NEW.commit}", f"git clone {t3os.REPO} ", f"git diff {OLD.commit} {NEW.commit} ", "steps from 0.0.2"):
            self.assertIn(part, out)
        self.publish(OLD)
        _, out = self.run_command("update")
        self.assertIn("This PC runs it", out)
        self.assertNotIn("steps", out)
        self.server.files = {}
        self.assertIn("steps from 0.0.1", self.run_command("update")[1].splitlines())
        self.assertIn("advice from 0.0.1", self.run_command("guide", "catches")[1].splitlines())

    def test_start_checks_the_commit_that_the_agent_reviewed(self):
        self.publish(NEW)
        self.assertIn(f"NEW={NEW.commit}", self.run_command("update")[1])
        before = self.history.read_bytes()
        for latest in (NEXT, NEW._replace(commit=NEW.commit[:-1] + "d")):
            self.publish(latest)
            code, out = self.run_command("update", "start", NEW.commit)
            self.assertEqual(code, 1, out)
            self.assertIn(latest.commit, out)
            self.assertEqual(self.history.read_bytes(), before)
        self.publish(NEXT)
        self.assertEqual(self.run_command("update", "start", NEXT.commit)[0], 0)
        self.assertEqual(self.lines()[-1]["target"]["commit"], NEXT.commit)

    def test_records_an_update(self):
        self.publish(NEW)
        self.history.write_text(self.history.read_text() + '{"broken')
        self.assertEqual(self.run_command("update", "done", stdin='{"applied": []}')[0], 1, "no start")
        code, out = self.run_command("update", "start")
        self.assertEqual(code, 0)
        self.assertIn(NEW.commit, out)
        self.assertEqual((self.lines()[-1]["version"], self.lines()[-1]["target"]["version"]), ("0.0.1", "0.0.2"))
        self.assertIn("UNFINISHED UPDATE to 0.0.2", self.run_command("info")[1])
        for bad in ("", "[]", "{}", '{"applied": [], "version": ["9"]}', '{"applied": [], "skipped": ["x"]}'):
            self.assertEqual(self.run_command("update", "done", stdin=bad)[0], 1, bad)
        result = {"applied": ["a"], "skipped": [{"item": "b", "why": "c"}], "kept": ["/etc/x"], "pending": ["restart the PC"]}
        self.assertEqual(self.run_command("update", "done", stdin=json.dumps(result))[0], 0)
        last = self.lines()[-1]
        self.assertEqual({k: last[k] for k in result}, result)
        self.assertEqual((last["kind"], last["version"], last["commit"], last["from"]["version"], last["by"], last["modified"]),
                         ("updated", "0.0.2", NEW.commit, "0.0.1", "claude", True))
        _, out = self.run_command("info")
        self.assertIn("Waits since the last update: restart the PC", out)
        self.assertNotIn("UNFINISHED", out)
        self.assertEqual(t3os.history()[1], 1, "the broken line stays, and nothing else broke")
        self.assertEqual(self.run_command("update", "start")[0], 1, "nothing newer")

    def test_a_cache_that_cannot_be_written_does_not_hide_the_record(self):
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        with mock.patch.object(t3os, "CACHE", Path("/dev/null/x")):  # fails for root too
            code, out = self.run_command("update", "done", stdin='{"applied": []}')
        self.assertEqual(code, 0, out)
        self.assertIn("Only the notice cache could not be written", out)
        self.assertIn("Recorded: updated.", out)
        self.assertEqual(self.lines()[-1]["kind"], "updated")

    def test_info_keeps_pending_items_after_later_history_entries(self):
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        self.assertEqual(self.run_command("update", "done", stdin='{"applied": ["a"], "pending": ["restart the PC"]}')[0], 0)
        self.publish(NEXT)
        for args in (("update", "declined", "0.0.10"), ("update", "start"), ("update", "stopped", "waiting")):
            with self.subTest(args=args):
                self.assertEqual(self.run_command(*args)[0], 0)
                self.assertIn("Waits since the last update: restart the PC", self.run_command("info")[1])
        self.assertEqual(self.run_command("update", "start")[0], 0)
        self.assertEqual(self.run_command("update", "done", stdin='{"applied": ["b"], "pending": []}')[0], 0)
        self.assertNotIn("Waits since the last update:", self.run_command("info")[1])

    def test_the_stage_comes_from_the_new_release(self):
        for before, after in ((None, "alpha"), ("alpha", "beta"), ("beta", "")):
            self.history.write_text(json.dumps({**INSTALL, "version": None, "stage": before, "commit": None}) + "\n")
            self.publish(NEW._replace(stage=after))
            self.run_command("update", "start")
            self.assertEqual((self.lines()[-1]["stage"], self.lines()[-1]["target"]["stage"]), (before, after))
            self.run_command("update", "done", stdin='{"applied": []}')
            self.assertEqual((self.lines()[-1]["version"], self.lines()[-1]["stage"]), ("0.0.2", after))

    def test_info_lists_each_update_and_a_stopped_attempt(self):
        for release in (NEW, NEXT):
            self.publish(release)
            self.assertEqual(self.run_command("update", "start")[0], 0)
            self.assertEqual(self.run_command("update", "done", stdin='{"applied": []}')[0], 0)
        self.publish(t3os.Release("0.0.11", "alpha", "d" * 40))
        self.assertEqual(self.run_command("update", "start")[0], 0)
        self.assertIn("UNFINISHED UPDATE to 0.0.11", self.run_command("info")[1])
        self.assertEqual(self.run_command("update", "stopped", "panel check failed")[0], 0)
        _, out = self.run_command("info")
        for part in ("Since then: 2 updates", "Updated to 0.0.2 (bbbbbbb) on ",
                     "Updated to 0.0.10 (ccccccc) on ", "Update to 0.0.11 (ddddddd) stopped on "):
            self.assertIn(part, out)
        self.assertNotIn("panel check failed", out)
        self.assertNotIn("UNFINISHED", out)

    def test_stopped_needs_a_reason(self):
        self.publish(NEW)
        self.run_command("update", "start")
        self.assertEqual(self.run_command("update", "stopped")[0], 1)
        self.assertEqual(self.run_command("update", "stopped", "half done")[0], 0)
        self.assertEqual((self.lines()[-1]["version"], self.lines()[-1]["why"]), ("0.0.1", "half done"))

    def test_update_names_each_update_that_did_not_finish(self):
        self.publish(NEW)
        self.run_command("update", "start")
        self.run_command("update", "stopped", "private notes")
        self.publish(NEXT)
        self.run_command("update", "declined", NEXT.version)
        for tried in ([NEW.version], [NEW.version, NEXT.version]):
            _, out = self.run_command("update")
            self.assertEqual(re.findall(r"^UNFINISHED UPDATE to (\S+) ", out, re.M), tried)
            self.assertIn(str(self.history), out)
            self.assertNotIn("private notes", out)
            self.assertIn(f"OLD={OLD.commit}", out)
            self.run_command("update", "start")
        self.run_command("update", "done", stdin='{"applied": []}')
        self.assertNotIn("UNFINISHED", self.run_command("update")[1])

    def notice(self, days=0):
        with mock.patch.object(t3os.time, "time", return_value=time.time() + days * 86400 + 1):
            code, out = self.run_command("update", "--notice")
        self.assertEqual(code, 0)
        return out

    def test_notice_until_an_agent_told_the_user(self):
        self.publish(NEXT)  # 0.0.10 is newer than 0.0.1, also as a number
        for _ in range(3):  # T3 Code starts sessions that have no user
            self.assertIn("t3os 0.0.10 is out", self.notice())
        self.assertEqual(len(self.server.asked), 1, "GitHub once a day")
        self.run_command("update", "told")
        self.assertEqual(self.notice(), "")
        self.assertIn("0.0.10 is out", self.notice(days=1))
        self.run_command("update", "declined", "0.0.10")
        self.assertEqual(self.notice(days=2), "")
        self.publish(t3os.Release("0.0.11", "alpha", "d" * 40))
        self.assertIn("0.0.11 is out", self.notice(days=3))
        self.publish(OLD)  # withdrawn
        self.assertEqual(self.notice(days=4), "")

    def test_an_overlapping_refresh_keeps_the_acknowledgment(self):
        self.publish(NEW)
        write, flock = Path.write_text, fcntl.flock
        contested = threading.Event()
        acknowledgment = None

        def observe_lock(file, mode):
            try:
                return flock(file, mode | fcntl.LOCK_NB)
            except BlockingIOError:
                contested.set()
                return flock(file, mode)

        def overlap(path, data):
            nonlocal acknowledgment
            if json.loads(data).get("newest") and acknowledgment is None:
                # Let the other writer either commit (old behavior) or reach the
                # held lock before the refresh writes its snapshot.
                pending = worker.submit(t3os.notice_state, told=time.time())
                pending.add_done_callback(lambda _: contested.set())
                if contested.wait(timeout=5):
                    acknowledgment = pending
            return write(path, data)

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as worker:
            with mock.patch.object(fcntl, "flock", observe_lock), mock.patch.object(Path, "write_text", overlap):
                self.notice()
        self.assertIsNotNone(acknowledgment, "second writer never contended with the refresh")
        self.assertIn("told", acknowledgment.result())
        self.assertEqual(self.notice(), "")
        self.assertEqual(len(self.server.asked), 1)
        self.assertIn("0.0.2 is out", self.notice(days=1))

    def test_told_says_when_the_cache_cannot_be_written(self):
        with mock.patch.object(t3os, "CACHE", Path("/dev/null/x")):  # fails for root too
            code, out = self.run_command("update", "told")
        self.assertEqual(code, 1, out)
        self.assertIn("Could not save this, so new sessions can repeat the notice", out)
        self.assertNotIn("Saved.", out)

    def test_notice_does_not_repeat_a_withdrawn_release(self):
        self.publish(NEW)
        self.assertIn("0.0.2 is out", self.notice())
        self.publish(OLD)
        self.assertIn("This PC runs it.", self.run_command("info")[1])
        self.assertEqual(self.notice(), "")
        self.server.files = {}  # the next daily checks get a 404
        for day in (1, 1, 2):
            self.assertEqual(self.notice(days=day), "")
        self.assertEqual(len(self.server.asked), 4)
        self.publish(NEXT)
        self.assertIn("0.0.10 is out", self.notice(days=3))

    def test_notice_survives_bad_cache_data_and_replaced_releases(self):
        replaced = OLD._replace(commit="d" * 40)
        self.publish(replaced)
        t3os.CACHE.mkdir()
        for bad in ([], None, {"asked": time.time(), "newest": ["not a release"]}):
            with self.subTest(bad=bad):
                (t3os.CACHE / "notice.json").write_text(json.dumps(bad))
                self.assertIn("same version", self.notice())
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        (t3os.CACHE / "notice.json").write_text("null")
        code, out = self.run_command("update", "done", stdin='{"applied":[]}')
        self.assertEqual(code, 0, out)
        self.assertEqual(self.lines()[-1]["version"], NEW.version)
        self.assertIn("told", t3os.notice_state())

    def test_neither_a_future_start_nor_declining_another_release_hides_an_unfinished_update(self):
        self.publish(NEW)
        self.assertEqual(self.run_command("update", "start")[0], 0)
        self.assertIn("has no end", self.notice(days=-2))
        with mock.patch.object(t3os.time, "time", return_value=time.time() + 7200):
            self.assertEqual(self.run_command("update", "declined", NEXT.version)[0], 0)
        self.assertIn("has no end", self.notice(days=3 / 24))

    def test_recovery_advice_remains_when_a_stopped_update_was_withdrawn(self):
        self.publish(NEW)
        self.run_command("update", "start")
        self.run_command("update", "stopped", "private notes")
        self.publish(OLD)
        code, out = self.run_command("update")
        self.assertEqual(code, 0, out)
        self.assertIn("UNFINISHED", out)
        self.assertIn(f"git diff {NEW.commit} {OLD.commit} -- stick bin", out)
        self.assertNotIn("private notes", out)
        self.assertNotIn("This PC runs it.", out)

    def test_notice_about_an_update_that_never_ended(self):
        self.publish(NEW)
        self.run_command("update", "told")
        self.run_command("update", "start")
        self.assertEqual(self.notice(), "", "it can still run")
        for _ in range(2):
            self.assertIn("has no end", self.notice(days=2 / 24))
        with mock.patch.object(t3os.time, "time", return_value=time.time() + 7200):
            self.run_command("update", "told")
        self.assertEqual(self.notice(days=3 / 24), "")
        self.run_command("update", "stopped", "half done")
        self.assertEqual(self.notice(), "")

    def test_notice_is_silent_without_news_and_on_every_problem(self):
        self.publish(OLD)
        self.assertEqual(self.notice(), "")
        self.server.files = {}
        self.assertEqual(self.notice(days=1), "")
        self.assertEqual(self.notice(days=1), "")
        self.assertEqual(len(self.server.asked), 2, "an outage costs one request a day")
        (self.tmp / "cache/notice.json").write_text("[broken")
        self.assertEqual(self.notice(), "")
        with mock.patch.object(t3os, "CACHE", Path("/dev/null/x")):
            self.assertEqual(self.notice(days=3), "")

    def test_both_agents_run_the_notice(self):
        for file in ("etc/claude-code/managed-settings.json", "etc/codex/hooks.json"):
            hooks = json.loads((BOX / file).read_text())["hooks"]["SessionStart"]
            commands = [hook["command"] for group in hooks for hook in group["hooks"]]
            self.assertIn("/usr/local/bin/t3os update --notice", commands, file)

    def test_run_start_list_logs_stop_and_guards(self):
        runs = self.tmp / "runs"
        fake = self.tmp / "runbin"
        fake.mkdir()
        (fake / "systemd-run").write_text('#!/bin/sh\nprintf "%s\\n" "$@" >"$RUN_RECORD"\n')
        (fake / "systemd-run").chmod(0o755)
        (fake / "systemctl").write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >>"$CTL_LOG"\n'
            'case "$2" in\n'
            '  is-active) [ "$ACTIVE" = 1 ] ;;\n'
            '  list-units)\n'
            '    if [ "$LIST_MODE" = failed ]; then\n'
            '      echo "t3os-run-web.service loaded failed failed t3os run: web"\n'
            '    elif [ "$LIST_MODE" != empty ]; then\n'
            '      echo "t3os-run-web.service loaded active running t3os run: web"\n'
            '    fi ;;\n'
            '  show) [ "$LIST_MODE" = failed ] && echo "0" || echo "4242" ;;\n'
            '  stop|reset-failed) exit 0 ;;\n'
            'esac\n'
        )
        (fake / "systemctl").chmod(0o755)
        jlog = self.tmp / "journalctl.log"
        (fake / "journalctl").write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >"$JLOG"\n'
            'printf "line2\\nline3\\n"\n'
        )
        (fake / "journalctl").chmod(0o755)
        (fake / "ss").write_text('#!/bin/sh\n[ -n "${RUN_SS:-}" ] && printf "%b" "$RUN_SS"\nexit 0\n')
        (fake / "ss").chmod(0o755)
        record = self.tmp / "systemd-run.args"
        ctl_log = self.tmp / "systemctl.log"
        env = {"PATH": f"{fake}:{os.environ['PATH']}", "RUN_RECORD": str(record),
               "CTL_LOG": str(ctl_log), "JLOG": str(jlog), "ACTIVE": "0", "LIST_MODE": "active"}
        with mock.patch.object(t3os, "RUNS", runs), mock.patch.dict(os.environ, env):
            # Help exits 0 (what t3os-doctor jobs.runner checks).
            help_res = subprocess.run([sys.executable, str(BOX / "usr/local/bin/t3os"), "run", "--help"],
                                      capture_output=True, text=True)
            self.assertEqual(help_res.returncode, 0, help_res.stderr)

            # Invalid / traversal names are rejected before spawning anything.
            for bad in ("../evil", "a/b", ".hidden", "bad name", "a..b"):
                code, out = self.run_command("run", "start", "--name", bad, "--", "echo", "hi")
                self.assertEqual(code, 1, (bad, out))
                self.assertFalse(record.exists())

            # Start preserves PATH/${VAR}, uses bounded journald (no unbounded log file), and omits --collect so failures stay visible.
            code, out = self.run_command("run", "start", "--name", "web", "--cwd", str(self.tmp),
                                         "--", "bash", "-c", "echo ${VAR}")
            self.assertEqual(code, 0, out)
            argv = record.read_text().splitlines()
            self.assertIn("--unit=t3os-run-web.service", argv)
            self.assertNotIn("--collect", argv)
            self.assertIn("--expand-environment=no", argv)
            self.assertIn("-E", argv)
            self.assertIn("PATH", argv)
            self.assertIn("ExitType=cgroup", argv)
            self.assertFalse(any(a.startswith("StandardOutput=append:") for a in argv))
            self.assertFalse((runs / "web.log").exists())
            self.assertEqual(argv[-4:], ["--", "bash", "-c", "echo ${VAR}"])

            # Duplicate active job is rejected without --replace, and stopped with --replace.
            os.environ["ACTIVE"] = "1"
            code, out = self.run_command("run", "start", "--name", "web", "--", "true")
            self.assertEqual(code, 1)
            self.assertIn("already running", out)
            code, out = self.run_command("run", "start", "--name", "web", "--replace", "--", "true")
            self.assertEqual(code, 0, out)
            self.assertIn("--user stop t3os-run-web.service", ctl_log.read_text())

            # List shows both active and failed units; includes sorted listening ports from MainPID or child cgroup only.
            code, out = self.run_command("run", "list")
            self.assertEqual(code, 0, out)
            self.assertIn("web  active/running  pid=4242", out)
            self.assertNotIn("ports=", out)
            os.environ["RUN_SS"] = (
                'LISTEN 0 511 127.0.0.1:5173 0.0.0.0:* users:(("node",pid=4242,fd=12))\\n'
                'LISTEN 0 511 [::1]:3000 [::]:* users:(("worker",pid=4243,fd=14))\\n'
                'LISTEN 0 511 127.0.0.1:9999 0.0.0.0:* users:(("other",pid=9999,fd=15))\\n'
            )
            cgroups = {"4243": ["t3os-run-web.service"], "9999": ["t3os-run-web2.service"]}
            with mock.patch.object(t3os, "pid_cgroup_units", side_effect=lambda p: cgroups.get(p, [])):
                code, out = self.run_command("run", "list")
            self.assertEqual(code, 0, out)
            self.assertIn("web  active/running  pid=4242  ports=3000,5173", out)
            self.assertNotIn("9999", out)
            with mock.patch.object(t3os.shutil, "which", side_effect=lambda n: None if n == "ss" else str(fake / n)):
                code, out = self.run_command("run", "list")
            self.assertEqual(code, 0, out)
            self.assertNotIn("ports=", out)
            os.environ.pop("RUN_SS", None)
            os.environ["LIST_MODE"] = "failed"
            code, out = self.run_command("run", "list")
            self.assertEqual(code, 0, out)
            self.assertIn("web  failed/failed", out)
            code, out = self.run_command("run", "logs", "web", "-n", "2")
            self.assertEqual(code, 0, out)
            self.assertEqual(out.splitlines(), ["line2", "line3"])
            self.assertIn("--user -u t3os-run-web.service -n 2 --no-pager -o cat", jlog.read_text())
            code, _ = self.run_command("run", "logs", "web", "-n", "0")
            self.assertEqual(code, 1)

            # Stop by name and --all both call systemctl --user stop + reset-failed and remove stale metadata.
            self.assertTrue((runs / "web.json").exists())
            ctl_log.write_text("")
            code, out = self.run_command("run", "stop", "web")
            self.assertEqual(code, 0, out)
            self.assertIn("--user stop t3os-run-web.service", ctl_log.read_text())
            self.assertIn("--user reset-failed t3os-run-web.service", ctl_log.read_text())
            self.assertFalse((runs / "web.json").exists())
            (runs / "web.json").write_text('{"name":"web"}\n')
            ctl_log.write_text("")
            code, out = self.run_command("run", "stop", "--all")
            self.assertEqual(code, 0, out)
            self.assertIn("--user stop t3os-run-web.service", ctl_log.read_text())
            self.assertFalse((runs / "web.json").exists())

    def test_run_start_detects_fast_crash_activating_duplicate_and_clean_exit(self):
        runs = self.tmp / "runs-w5"
        fake = self.tmp / "runbin-w5"
        fake.mkdir()
        (fake / "systemd-run").write_text("#!/bin/sh\nexit 0\n")
        (fake / "systemd-run").chmod(0o755)
        (fake / "systemctl").write_text(
            '#!/bin/sh\n'
            'case "$2" in\n'
            '  is-active)\n'
            '    if [ -n "${LIVE_STATE:-}" ]; then echo "$LIVE_STATE"; exit 3; fi\n'
            '    exit 3 ;;\n'
            '  show)\n'
            '    printf "ActiveState=%s\\nResult=%s\\nExecMainStatus=%s\\n" "$SHOW_ACTIVE" "$SHOW_RESULT" "$SHOW_EXIT" ;;\n'
            '  stop) [ "${STOP_FAIL:-0}" = 1 ] && { echo "stop failed" >&2; exit 1; } || exit 0 ;;\n'
            '  reset-failed) exit 0 ;;\n'
            'esac\n'
        )
        (fake / "systemctl").chmod(0o755)
        (fake / "journalctl").write_text('#!/bin/sh\nprintf "Error: listen EADDRINUSE :::3000\\n"\n')
        (fake / "journalctl").chmod(0o755)
        env = {
            "PATH": f"{fake}:{os.environ['PATH']}",
            "SHOW_ACTIVE": "failed",
            "SHOW_RESULT": "exit-code",
            "SHOW_EXIT": "42",
        }
        with mock.patch.object(t3os, "RUNS", runs), \
                mock.patch.object(t3os, "RUN_START_SETTLE_S", 0), \
                mock.patch.dict(os.environ, env):
            # Immediate crash surfaces exit status + journal lines and keeps metadata for inspection.
            code, out = self.run_command("run", "start", "--name", "api", "--", "node", "server.js")
            self.assertEqual(code, 1, out)
            self.assertIn("failed immediately (exit-code, exit 42)", out)
            self.assertIn("EADDRINUSE", out)
            self.assertTrue((runs / "api.json").exists())

            # Failed stop keeps metadata; successful stop removes it.
            os.environ["STOP_FAIL"] = "1"
            code, out = self.run_command("run", "stop", "api")
            self.assertEqual(code, 1, out)
            self.assertTrue((runs / "api.json").exists())
            os.environ["STOP_FAIL"] = "0"
            code, out = self.run_command("run", "stop", "api")
            self.assertEqual(code, 0, out)
            self.assertFalse((runs / "api.json").exists())

            # Clean fast exit (inactive + success + 0) succeeds cleanly without false failure.
            os.environ["SHOW_ACTIVE"] = "inactive"
            os.environ["SHOW_RESULT"] = "success"
            os.environ["SHOW_EXIT"] = "0"
            code, out = self.run_command("run", "start", "--name", "oneshot", "--", "true")
            self.assertEqual(code, 0, out)
            self.assertIn("Started oneshot", out)
            self.assertIn("exited with status 0", out)

            # Activating duplicate is blocked without --replace, and replaced with --replace.
            os.environ["LIVE_STATE"] = "activating"
            os.environ["SHOW_ACTIVE"] = "active"
            code, out = self.run_command("run", "start", "--name", "oneshot", "--", "sleep", "10")
            self.assertEqual(code, 1, out)
            self.assertIn("already running", out)
            code, out = self.run_command("run", "start", "--name", "oneshot", "--replace", "--", "sleep", "10")
            self.assertEqual(code, 0, out)

            # Activating state after launch polls until transition (e.g. activating -> failed).
            os.environ.pop("LIVE_STATE", None)
            with mock.patch.object(
                t3os, "run_unit_properties",
                side_effect=[
                    {"ActiveState": "activating", "Result": "success", "ExecMainStatus": "0"},
                    {"ActiveState": "failed", "Result": "exit-code", "ExecMainStatus": "7"},
                ],
            ):
                code, out = self.run_command("run", "start", "--name", "pollfail", "--", "false")
            self.assertEqual(code, 1, out)
            self.assertIn("failed immediately (exit-code, exit 7)", out)

            # Post-start systemctl show failure warns instead of silently claiming verified start.
            with mock.patch.object(t3os, "run_unit_properties", return_value=None):
                code, out = self.run_command("run", "start", "--name", "warnjob", "--", "sleep", "5")
            self.assertEqual(code, 0, out)
            self.assertIn("Warning: could not verify", out)

            # Duplicate check fails closed on systemctl is-active timeout or OSError.
            real_run = subprocess.run

            def fail_is_active(cmd, *a, **kw):
                if len(cmd) >= 3 and cmd[2] == "is-active":
                    raise subprocess.TimeoutExpired(cmd, 10)
                return real_run(cmd, *a, **kw)

            with mock.patch.object(t3os.subprocess, "run", side_effect=fail_is_active):
                code, out = self.run_command("run", "start", "--name", "failclosed", "--", "sleep", "5")
            self.assertEqual(code, 1, out)
            self.assertIn("Timed out checking", out)

    def test_clean_dry_run_and_apply_preserve_active_and_chat_data(self):
        short_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="t3c-")
        self.addCleanup(short_tmp.cleanup)
        tmp_dir = Path(short_tmp.name)
        home = self.tmp / "home"
        home.mkdir()
        old = time.time() - 90000
        # Eligible /tmp scratch directories
        old_pytest = tmp_dir / "pytest-of-tester"
        old_pytest.mkdir()
        (old_pytest / "blob").write_bytes(b"x" * 2048)
        os.utime(old_pytest / "blob", (old, old))
        os.utime(old_pytest, (old, old))
        old_pw_art = tmp_dir / "playwright-artifacts-old"
        old_pw_art.mkdir()
        (old_pw_art / "trace").write_bytes(b"t" * 512)
        os.utime(old_pw_art / "trace", (old, old))
        os.utime(old_pw_art, (old, old))
        old_chromium = tmp_dir / "org.chromium.Chromium.abc123"
        old_chromium.mkdir()
        os.utime(old_chromium, (old, old))
        live_chromium = tmp_dir / "org.chromium.Chromium.live01"
        live_chromium.mkdir()
        live_c_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live_c_sock.bind(str(live_chromium / "SingletonSocket"))
        live_c_sock.listen(16)
        self.addCleanup(live_c_sock.close)
        os.utime(live_chromium / "SingletonSocket", (old, old))
        os.utime(live_chromium, (old, old))
        dead_chrome = tmp_dir / "com.google.Chrome.dead01"
        dead_chrome.mkdir()
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as dead_s:
            dead_s.bind(str(dead_chrome / "SingletonSocket"))
        os.utime(dead_chrome / "SingletonSocket", (old, old))
        os.utime(dead_chrome, (old, old))
        live_chrome = tmp_dir / "com.google.Chrome.live01"
        live_chrome.mkdir()
        live_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        live_sock.bind(str(live_chrome / "SingletonSocket"))
        live_sock.listen(16)
        self.addCleanup(live_sock.close)
        os.utime(live_chrome / "SingletonSocket", (old, old))
        os.utime(live_chrome, (old, old))
        old_node_cache = tmp_dir / "node-compile-cache/v24.0.0-old"
        old_node_cache.mkdir(parents=True)
        old_2d = time.time() - 200000
        (old_node_cache / "blob").write_bytes(b"n" * 512)
        os.utime(old_node_cache / "blob", (old_2d, old_2d))
        os.utime(old_node_cache, (old_2d, old_2d))
        fresh_node_cache = tmp_dir / "node-compile-cache/v26.15.1-fresh"
        fresh_node_cache.mkdir(parents=True)
        # Protected /tmp items: arbitrary playwright* dir, regular file, fresh, held, symlink, spaces, claude-1000
        pw_work = tmp_dir / "playwright-work"
        pw_work.mkdir()
        os.utime(pw_work, (old, old))
        pw_file = tmp_dir / "playwright-artifacts-note.txt"
        pw_file.write_text("keep regular file")
        os.utime(pw_file, (old, old))
        fresh_pw = tmp_dir / "playwright-artifacts-fresh"
        fresh_pw.mkdir()
        held_pw = tmp_dir / "playwright-artifacts-held"
        held_pw.mkdir()
        os.utime(held_pw, (old, old))
        link_target = self.tmp / "outside"
        link_target.mkdir()
        sym = tmp_dir / "pytest-of-link"
        sym.symlink_to(link_target)
        spaces = tmp_dir / "t3os-spaces"
        spaces.mkdir()
        os.utime(spaces, (old, old))
        claude_tmp = tmp_dir / "claude-1000"
        claude_tmp.mkdir()
        os.utime(claude_tmp, (old, old))
        # Chat data in home (must NEVER be touched)
        chat_hist = home / ".claude/projects/demo"
        chat_hist.mkdir(parents=True)
        (chat_hist / "session.jsonl").write_text("{}\n")
        os.utime(chat_hist / "session.jsonl", (old, old))
        # Git repo with stale index.lock and tmp_pack_*, plus a fresh lock
        repo = home / "Code/app"
        (repo / ".git/objects/pack").mkdir(parents=True)
        stale_lock = repo / ".git/index.lock"
        stale_lock.write_text("")
        os.utime(stale_lock, (old, old))
        stale_pack = repo / ".git/objects/pack/tmp_pack_abc"
        stale_pack.write_bytes(b"p" * 4096)
        os.utime(stale_pack, (old, old))
        fresh_repo = home / "Code/fresh"
        (fresh_repo / ".git").mkdir(parents=True)
        fresh_lock = fresh_repo / ".git/index.lock"
        fresh_lock.write_text("")

        with mock.patch.dict(os.environ, {"T3CODE_HOME": str(home / ".t3")}), \
                mock.patch.object(t3os, "CLEAN_TMP", tmp_dir), \
                mock.patch.object(t3os.Path, "home", return_value=home), \
                mock.patch.object(t3os, "open_user_paths", return_value=[str(held_pw / "fd0")]), \
                mock.patch.object(t3os, "git_is_running", return_value=False):
            # Dry run reports candidates without deleting anything.
            code, out = self.run_command("clean")
            self.assertEqual(code, 0, out)
            self.assertIn("Dry run:", out)
            self.assertIn("pytest-of-tester", out)
            self.assertIn("index.lock", out)
            self.assertIn("tmp_pack_abc", out)
            self.assertTrue(old_pytest.exists() and stale_lock.exists() and stale_pack.exists())

            # With git running, git locks and packs are skipped.
            with mock.patch.object(t3os, "git_is_running", return_value=True):
                code, out = self.run_command("clean")
                self.assertEqual(code, 0, out)
                self.assertNotIn("index.lock", out)
                self.assertNotIn("tmp_pack_abc", out)

            # Apply removes only the verified safe items.
            code, out = self.run_command("clean", "--apply")
            self.assertEqual(code, 0, out)
            self.assertIn("Removed 7 item(s)", out)
            self.assertFalse(old_pytest.exists())
            self.assertFalse(old_pw_art.exists())
            self.assertFalse(old_chromium.exists())
            self.assertFalse(dead_chrome.exists())
            self.assertFalse(old_node_cache.exists())
            self.assertFalse(stale_lock.exists())
            self.assertFalse(stale_pack.exists())
            # Everything protected remains untouched (including live Chrome/Chromium sockets & fresh node compile cache).
            for keep in (live_chrome, live_chromium, fresh_node_cache, pw_work, pw_file, fresh_pw, held_pw, link_target, sym, spaces, claude_tmp,
                         chat_hist / "session.jsonl", fresh_lock):
                self.assertTrue(keep.exists() or keep.is_symlink(), keep)

            # TOCTOU re-check: items that become held or active between scan and delete are skipped safely.
            race_tmp = tmp_dir / "pytest-of-race"
            race_tmp.mkdir()
            (race_tmp / "blob").write_bytes(b"r" * 1024)
            os.utime(race_tmp / "blob", (old, old))
            os.utime(race_tmp, (old, old))
            race_lock = repo / ".git/index.lock"
            race_lock.write_text("")
            os.utime(race_lock, (old, old))
            with mock.patch.object(
                t3os, "open_user_paths",
                side_effect=[[str(held_pw / "fd0")], [str(held_pw / "fd0"), str(race_tmp / "fd0")], [str(held_pw / "fd0")]],
            ), mock.patch.object(t3os, "git_is_running", side_effect=[False, True]):
                code, out = self.run_command("clean", "--apply")
                self.assertEqual(code, 0, out)
                self.assertIn("2 skipped", out)
                self.assertTrue(race_tmp.exists())
                self.assertTrue(race_lock.exists())

            # Git locks AND tmp_pack files owned by another user are never selected or removed.
            race_pack = repo / ".git/objects/pack/tmp_pack_foreign"
            race_pack.write_bytes(b"f" * 512)
            os.utime(race_pack, (old, old))
            with mock.patch.object(t3os.os, "getuid", return_value=os.getuid() + 1), \
                    mock.patch.object(t3os, "open_user_paths", return_value=[]), \
                    mock.patch.object(t3os, "git_is_running", return_value=False):
                code, out = self.run_command("clean", "--apply")
                self.assertEqual(code, 0, out)
                self.assertIn("Nothing to clean.", out)
                self.assertTrue(race_lock.exists())
                self.assertTrue(race_pack.exists())

            # Any_process_running detects direct, runner, env, python -m, and Vite+ vp invocations.
            for names, ps_out, expected in (
                (("npm", "npx", "vp"), "999999 npm install\n", True),
                (("npm", "npx", "vp"), "999999 node /usr/lib/node_modules/npm/bin/npm-cli.js install\n", True),
                (("npm", "npx", "vp"), "999999 /usr/bin/env FOO=1 npx vite\n", True),
                (("npm", "npx", "vp"), "999999 /home/octocat/.local/share/vite-plus/current/bin/vp install\n", True),
                (("pnpm", "pnpx", "pn", "pnx", "vp"), "999999 corepack pnpm install\n", True),
                (("pnpm", "pnpx", "pn", "pnx", "vp"), "999999 node -r /tmp/p.cjs /opt/pnpm.cjs add x\n", True),
                (("pnpm", "pnpx", "pn", "pnx", "vp"), "999999 node --conditions foo /opt/pnpm.cjs add x\n", True),
                (("pnpm", "pnpx", "pn", "pnx", "vp"), "999999 node --title MyApp /opt/pnpm.cjs add x\n", True),
                (("npm", "npx", "vp"), "999999 node -e 'console.log(\"npm\")'\n", False),
                (("uv", "uvx"), "999999 /home/octocat/.local/bin/uv sync\n", True),
                (("uv", "uvx"), "999999 /usr/bin/env -S 'node -r x uv-cli.js'\n", True),
                (("uv", "uvx"), "999999 /usr/bin/env --split-string=node -r x uv-cli.js\n", True),
                (("uv", "uvx"), "999999 /usr/bin/env '--split-string=node -r x uv-cli.js'\n", True),
                (("uv", "uvx"), "999999 /usr/bin/env -u DEBUG python3.14 -m uv pip install foo\n", True),
                (("uv", "uvx"), "999999 python3.14t -m uv sync\n", True),
                (("uv", "uvx"), "999999 python3 -muv.cli sync\n", True),
                (("uv", "uvx"), "999999 python3 -c 'import uv'\n", False),
                (("npm", "npx", "vp"), f"{os.getpid()} npm install\n999999 python3 app.py\n", False),
            ):
                with mock.patch.object(t3os, "PROC_ROOT", self.tmp / "no-proc"), \
                        mock.patch.object(t3os.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, ps_out, "")):
                    self.assertEqual(t3os.any_process_running(names), expected, (names, ps_out))

            fake_proc = self.tmp / "fake-proc"
            (fake_proc / "self").mkdir(parents=True)
            (fake_proc / "self/cmdline").write_bytes(b"python3\x00test\x00")
            (fake_proc / str(os.getpid())).mkdir()
            (fake_proc / str(os.getpid()) / "cmdline").write_bytes(b"git\x00status\x00")
            (fake_proc / "999991").mkdir()
            (fake_proc / "999991/cmdline").write_bytes(b"/usr/bin/env\x00-S\x00node -r x uv-cli.js\x00")
            (fake_proc / "999992").mkdir()
            (fake_proc / "999992/cmdline").write_bytes(b"python3.14t\x00-m\x00pnpm\x00install\x00")
            with mock.patch.object(t3os, "PROC_ROOT", fake_proc), \
                    mock.patch.object(t3os.subprocess, "run", side_effect=AssertionError("ps should not run")):
                self.assertFalse(t3os.any_process_running(("git",)))
                self.assertTrue(t3os.any_process_running(("uv", "uvx")))
                self.assertTrue(t3os.any_process_running(("pnpm",)))
                self.assertFalse(t3os.any_process_running(("npm",)))

            # Non-UTF-8 output from a cache pruner must not raise UnicodeDecodeError and abort clean --apply.
            bad_utf8_bin = self.tmp / "badutf8bin"
            bad_utf8_bin.mkdir()
            (bad_utf8_bin / "uv").write_text("#!/bin/sh\nprintf '\\377bad\\n' >&2\nexit 1\n")
            (bad_utf8_bin / "uv").chmod(0o755)
            empty_tmp = self.tmp / "empty-tmp-utf8"
            empty_tmp.mkdir()
            with mock.patch.dict(os.environ, {"PATH": f"{bad_utf8_bin}:{os.environ['PATH']}"}), \
                    mock.patch.object(t3os, "CLEAN_TMP", empty_tmp), \
                    mock.patch.object(t3os, "any_process_running", return_value=False), \
                    mock.patch.object(t3os.shutil, "which", side_effect=lambda n: str(bad_utf8_bin / "uv") if n == "uv" else None):
                code, out = self.run_command("clean", "--caches", "--apply")
            self.assertEqual(code, 1, out)
            self.assertIn("uv cache prune:", out)
            self.assertIn("\ufffd", out)

    def test_clean_caches_guards_uv_pnpm_npm_and_handles_timeouts(self):
        tmp_dir = self.tmp / "empty-tmp-caches"
        tmp_dir.mkdir()
        home = self.tmp / "home-caches"
        home.mkdir()
        with mock.patch.dict(os.environ, {"T3CODE_HOME": str(home / ".t3")}), \
                mock.patch.object(t3os, "CLEAN_TMP", tmp_dir), \
                mock.patch.object(t3os.Path, "home", return_value=home), \
                mock.patch.object(t3os, "open_user_paths", return_value=[]), \
                mock.patch.object(t3os, "git_is_running", return_value=False), \
                mock.patch.object(t3os.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("uv", "pnpm", "npm") else None):
            # Active uv and vp skip uv, pnpm, and npm cleanly on dry-run.
            with mock.patch.object(t3os, "any_process_running", side_effect=lambda names: "uv" in names or "vp" in names):
                code, out = self.run_command("clean", "--caches")
                self.assertEqual(code, 0, out)
                self.assertIn("Nothing to clean.", out)

            # TOCTOU: uv/pnpm become busy between scan and execution -> skipped cleanly; npm timeout becomes Stop (not crash).
            calls = []
            scan_state = {"after_scan": False}

            def fake_running(names):
                if not scan_state["after_scan"]:
                    return False
                return "uv" in names or "pnpm" in names

            def fake_run(cmd, **kwargs):
                calls.append(cmd)
                raise subprocess.TimeoutExpired(cmd, 120)

            real_print = print

            def mark_after_scan(*args, **kwargs):
                if any("cache-prune" in str(a) for a in args):
                    scan_state["after_scan"] = True
                return real_print(*args, **kwargs)

            with mock.patch.object(t3os, "any_process_running", side_effect=fake_running), \
                    mock.patch.object(t3os.subprocess, "run", side_effect=fake_run), \
                    mock.patch("builtins.print", side_effect=mark_after_scan):
                code, out = self.run_command("clean", "--caches", "--apply")
            self.assertEqual(code, 1, out)
            self.assertIn("Skipped uv cache prune: uv started running", out)
            self.assertIn("Skipped pnpm store prune: pnpm started running", out)
            self.assertIn("timed out after 120s", out)
            self.assertEqual(calls, [["npm", "cache", "clean", "--force"]])

    def test_clean_resolves_singleton_socket_symlinks_and_shorter_dead_browser_age(self):
        short_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="t3w4-")
        self.addCleanup(short_tmp.cleanup)
        tmp_dir = Path(short_tmp.name)
        home = self.tmp / "home-w4"
        home.mkdir()
        age_2h = time.time() - 7200
        age_10m = time.time() - 600

        # Dead profile with dangling SingletonSocket symlink (2h old) -> cleanable when /proc/net/unix is readable.
        dangling_prof = tmp_dir / "playwright_chromiumdev_profile-dangling"
        dangling_prof.mkdir()
        dangling_link = dangling_prof / "SingletonSocket"
        dangling_link.symlink_to(tmp_dir / "gone/SingletonSocket")
        os.utime(dangling_link, (age_2h, age_2h), follow_symlinks=False)
        os.utime(dangling_prof, (age_2h, age_2h))

        # Dead profile pointing to an existing dead Unix socket (not in live_sockets) -> cleanable.
        dead_sock_dir = tmp_dir / "com.google.Chrome.dead01"
        dead_sock_dir.mkdir()
        dead_sock = dead_sock_dir / "SingletonSocket"
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(dead_sock))
        os.utime(dead_sock, (age_2h, age_2h), follow_symlinks=False)
        os.utime(dead_sock_dir, (age_2h, age_2h))
        dead_link_prof = tmp_dir / "playwright_chromiumdev_profile-deadsock"
        dead_link_prof.mkdir()
        dead_link = dead_link_prof / "SingletonSocket"
        dead_link.symlink_to(dead_sock)
        os.utime(dead_link, (age_2h, age_2h), follow_symlinks=False)
        os.utime(dead_link_prof, (age_2h, age_2h))

        # Live profile pointing to a live Unix socket -> MUST be kept (including unnormalized // paths).
        live_sock_dir = tmp_dir / "com.google.Chrome.live01"
        live_sock_dir.mkdir()
        live_sock = live_sock_dir / "SingletonSocket"
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(live_sock))
        os.utime(live_sock, (age_2h, age_2h), follow_symlinks=False)
        os.utime(live_sock_dir, (age_2h, age_2h))
        live_link_prof = tmp_dir / "playwright_chromiumdev_profile-livesock"
        live_link_prof.mkdir()
        live_link = live_link_prof / "SingletonSocket"
        live_link.symlink_to(live_sock)
        os.utime(live_link, (age_2h, age_2h), follow_symlinks=False)
        os.utime(live_link_prof, (age_2h, age_2h))

        # Double-slash live socket path in /proc/net/unix (e.g. TMPDIR=/tmp/) MUST still protect the profile.
        slash_sock_dir = tmp_dir / "com.google.Chrome.slash01"
        slash_sock_dir.mkdir()
        slash_sock = slash_sock_dir / "SingletonSocket"
        with socket.socket(socket.AF_UNIX) as s:
            s.bind(str(slash_sock))
        os.utime(slash_sock, (age_2h, age_2h), follow_symlinks=False)
        os.utime(slash_sock_dir, (age_2h, age_2h))
        slash_prof = tmp_dir / "playwright_chromiumdev_profile-slashsock"
        slash_prof.mkdir()
        slash_link = slash_prof / "SingletonSocket"
        slash_raw = str(slash_sock_dir).replace("/tmp/", "/tmp//", 1) + "/SingletonSocket"
        slash_link.symlink_to(slash_raw)
        os.utime(slash_link, (age_2h, age_2h), follow_symlinks=False)
        os.utime(slash_prof, (age_2h, age_2h))

        # Unexpected non-socket target for SingletonSocket -> fail closed (MUST be kept).
        reg_target = tmp_dir / "not-a-socket"
        reg_target.write_text("keep")
        weird_prof = tmp_dir / "playwright_chromiumdev_profile-weird"
        weird_prof.mkdir()
        weird_link = weird_prof / "SingletonSocket"
        weird_link.symlink_to(reg_target)
        os.utime(weird_link, (age_2h, age_2h), follow_symlinks=False)
        os.utime(weird_prof, (age_2h, age_2h))

        # Fresh dead Chrome dir (10m old) -> MUST be kept (< 1h).
        fresh_chrome = tmp_dir / "com.google.Chrome.fresh01"
        fresh_chrome.mkdir()
        os.utime(fresh_chrome, (age_10m, age_10m))

        # Recent test artifact dirs (2h old) -> MUST be kept (24h threshold).
        recent_pytest = tmp_dir / "pytest-of-recent"
        recent_pytest.mkdir()
        os.utime(recent_pytest, (age_2h, age_2h))
        recent_art = tmp_dir / "playwright-artifacts-recent"
        recent_art.mkdir()
        os.utime(recent_art, (age_2h, age_2h))

        # Fail closed when live_unix_sockets() is unavailable (None): even dangling SingletonSocket stays.
        with mock.patch.object(t3os, "live_unix_sockets", return_value=None):
            self.assertTrue(t3os.dir_has_live_socket(dangling_prof))

        live_set = {str(live_sock), os.path.realpath(str(live_sock)), slash_raw}
        with mock.patch.dict(os.environ, {"T3CODE_HOME": str(home / ".t3")}), \
                mock.patch.object(t3os, "CLEAN_TMP", tmp_dir), \
                mock.patch.object(t3os.Path, "home", return_value=home), \
                mock.patch.object(t3os, "open_user_paths", return_value=[]), \
                mock.patch.object(t3os, "live_unix_sockets", return_value=live_set), \
                mock.patch.object(t3os, "git_is_running", return_value=False):
            code, out = self.run_command("clean", "--apply")
            self.assertEqual(code, 0, out)
            self.assertIn("Removed 3 item(s)", out)
            for gone in (dangling_prof, dead_link_prof, dead_sock_dir):
                self.assertFalse(gone.exists(), gone)
            for kept in (live_sock_dir, live_link_prof, slash_sock_dir, slash_prof, weird_prof, fresh_chrome, recent_pytest, recent_art):
                self.assertTrue(kept.exists(), kept)

    def test_clean_reclaims_chrome_files_and_node_cache_files_safely(self):
        short_tmp = tempfile.TemporaryDirectory(dir="/tmp", prefix="t3w3-")
        self.addCleanup(short_tmp.cleanup)
        tmp_dir = Path(short_tmp.name)
        home = self.tmp / "home-w3"
        home.mkdir()
        uid = os.getuid()
        old_2d = time.time() - 200000
        old_4d = time.time() - 350000

        # Stale regular Chrome/Chromium staging files, plus fresh, held, and symlinked ones
        stale_crx = tmp_dir / ".com.google.Chrome.abc123"
        stale_crx.write_bytes(b"c" * 1024)
        os.utime(stale_crx, (old_2d, old_2d))
        stale_chromium_file = tmp_dir / ".org.chromium.Chromium.def456"
        stale_chromium_file.write_bytes(b"g" * 512)
        os.utime(stale_chromium_file, (old_2d, old_2d))
        fresh_crx = tmp_dir / ".com.google.Chrome.fresh1"
        fresh_crx.write_bytes(b"f" * 128)
        held_crx = tmp_dir / ".com.google.Chrome.held01"
        held_crx.write_bytes(b"h" * 128)
        os.utime(held_crx, (old_2d, old_2d))
        sym_target = self.tmp / "keep-me.txt"
        sym_target.write_text("safe")
        sym_crx = tmp_dir / ".com.google.Chrome.symlink"
        sym_crx.symlink_to(sym_target)

        # Playwright download & Puppeteer profile dirs
        pw_dl = tmp_dir / "playwright-download-abc"
        pw_dl.mkdir()
        (pw_dl / "file.bin").write_bytes(b"d" * 2048)
        os.utime(pw_dl / "file.bin", (old_2d, old_2d))
        os.utime(pw_dl, (old_2d, old_2d))
        pup_dir = tmp_dir / "puppeteer_dev_profile-xyz"
        pup_dir.mkdir()
        os.utime(pup_dir, (old_2d, old_2d))
        # Tool scratch dirs (pymp, miniflare, tsx, v8-compile-cache, isolated npm cache)
        extra_gone = []
        for name in ("pymp-abc123", "miniflare-dead01", "tsx-old", "v8-compile-cache-1000", "t3os-npm-cache-999"):
            d = tmp_dir / name
            d.mkdir()
            (d / "data").write_bytes(b"z" * 256)
            os.utime(d / "data", (old_2d, old_2d))
            os.utime(d, (old_2d, old_2d))
            extra_gone.append(d)
        # Live tsx dir with an active Unix socket MUST stay protected.
        live_tsx = tmp_dir / "tsx-live"
        live_tsx.mkdir()
        tsx_sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        tsx_sock.bind(str(live_tsx / "ipc.sock"))
        tsx_sock.listen(4)
        self.addCleanup(tsx_sock.close)
        os.utime(live_tsx / "ipc.sock", (old_2d, old_2d))
        os.utime(live_tsx, (old_2d, old_2d))

        # Active node-compile-cache dir with mix of stale, fresh, and held files
        nc_dir = tmp_dir / "node-compile-cache/v26.15.1-active"
        nc_dir.mkdir(parents=True)
        nc_stale = nc_dir / "old.cache"
        nc_stale.write_bytes(b"o" * 4096)
        os.utime(nc_stale, (old_2d, old_2d))
        nc_held = nc_dir / "held.cache"
        nc_held.write_bytes(b"h" * 1024)
        os.utime(nc_held, (old_2d, old_2d))
        nc_fresh = nc_dir / "fresh.cache"
        nc_fresh.write_bytes(b"f" * 1024)

        # /tmp/claude-<uid> session scratch is NEVER touched by `t3os clean` (protects live/resumable sessions).
        claude_uuid = tmp_dir / f"claude-{uid}/-home-octocat-Code-demo/11111111-2222-3333-4444-555555555555"
        (claude_uuid / "scratchpad").mkdir(parents=True)
        (claude_uuid / "scratchpad/out.bin").write_bytes(b"s" * 8192)
        os.utime(claude_uuid / "scratchpad/out.bin", (old_4d, old_4d))
        os.utime(claude_uuid / "scratchpad", (old_4d, old_4d))
        os.utime(claude_uuid, (old_4d, old_4d))

        held_list = [str(held_crx), str(nc_held)]
        with mock.patch.dict(os.environ, {"T3CODE_HOME": str(home / ".t3")}), \
                mock.patch.object(t3os, "CLEAN_TMP", tmp_dir), \
                mock.patch.object(t3os.Path, "home", return_value=home), \
                mock.patch.object(t3os, "open_user_paths", return_value=held_list), \
                mock.patch.object(t3os, "git_is_running", return_value=False):
            code, out = self.run_command("clean")
            self.assertEqual(code, 0, out)
            self.assertIn("node-cache-files", out)
            self.assertIn("tmp-file", out)
            self.assertNotIn(f"claude-{uid}", out)

            code, out = self.run_command("clean", "--apply")
            self.assertEqual(code, 0, out)
            self.assertIn("Removed 10 item(s)", out)
            for gone in (stale_crx, stale_chromium_file, pw_dl, pup_dir, nc_stale, *extra_gone):
                self.assertFalse(gone.exists(), gone)
            for kept in (fresh_crx, held_crx, sym_crx, sym_target, nc_dir, nc_held, nc_fresh, live_tsx, claude_uuid / "scratchpad/out.bin"):
                self.assertTrue(kept.exists() or kept.is_symlink(), kept)

    def test_browser_start_status_url_and_stop(self):
        fake = self.tmp / "browserbin"
        fake.mkdir()
        ctl_log = self.tmp / "browser-ctl.log"
        state_file = self.tmp / "browser-active"
        (fake / "systemctl").write_text(
            '#!/bin/sh\n'
            'printf "%s\\n" "$*" >>"$CTL_LOG"\n'
            'case "$2" in\n'
            '  enable) echo 1 >"$STATE_FILE" ;;\n'
            '  stop) rm -f "$STATE_FILE" ;;\n'
            '  is-active) [ -f "$STATE_FILE" ] ;;\n'
            '  show) if [ -f "$STATE_FILE" ]; then printf "ActiveState=active\\nMainPID=%s\\n" "${MAIN_PID:-4242}"; else printf "ActiveState=inactive\\nMainPID=0\\n"; fi ;;\n'
            'esac\n'
        )
        (fake / "systemctl").chmod(0o755)
        (fake / "ss").write_text(
            '#!/bin/sh\n'
            'if [ -n "${SS_RAW:-}" ]; then printf "%b" "$SS_RAW"; exit 0; fi\n'
            'printf \'LISTEN 0 5 127.0.0.1:%s 0.0.0.0:* users:(("chrome",pid=%s,fd=10))\\n\' "$CDP_PORT" "${SS_PID:-4242}"\n'
        )
        (fake / "ss").chmod(0o755)

        class CdpHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/json/version":
                    body = json.dumps({"Browser": "Chrome/159.0", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/1"}).encode()
                elif self.path == "/json/list":
                    body = json.dumps([
                        {"id": "1", "type": "page"},
                        {"id": "2", "type": "page"},
                        {"id": "3", "type": "browser_ui"},
                    ]).encode()
                else:
                    self.send_response(404)
                    self.end_headers()
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *_):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CdpHandler)
        port = srv.server_address[1]
        thread = threading.Thread(target=srv.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        env = {"PATH": f"{fake}:{os.environ['PATH']}", "CTL_LOG": str(ctl_log),
               "STATE_FILE": str(state_file), "CDP_PORT": str(port), "MAIN_PID": "4242", "SS_PID": "4242"}
        with mock.patch.object(t3os, "BROWSER_CDP_URL", f"http://127.0.0.1:{port}"), \
                mock.patch.dict(os.environ, env):
            # If another browser already occupies the CDP port while the service is stopped,
            # start refuses and status/url do not report the foreign browser as t3os-browser.
            os.environ["SS_PID"] = "9999"
            code, out = self.run_command("browser", "start")
            self.assertEqual(code, 1)
            self.assertIn("another browser", out)
            code, out = self.run_command("browser", "status")
            self.assertEqual(code, 0, out)
            self.assertIn("stopped", out)
            self.assertIn("another process", out)
            code, out = self.run_command("browser", "url")
            self.assertEqual(code, 1)

            # When the port is free until t3os-browser starts, start succeeds and owns CDP.
            os.environ["SS_PID"] = "4242"
            with mock.patch.object(t3os, "browser_cdp_version",
                                   side_effect=[None, {"Browser": "Chrome/159.0", "webSocketDebuggerUrl": "ws://127.0.0.1/1"}]):
                code, out = self.run_command("browser", "start")
            self.assertEqual(code, 0, out)
            self.assertIn(f"CDP: http://127.0.0.1:{port}", out)
            self.assertIn("Chrome/159.0", out)
            self.assertIn("--user enable --now t3os-browser.service", ctl_log.read_text())

            code, out = self.run_command("browser", "status")
            self.assertEqual(code, 0, out)
            self.assertIn("running", out)
            self.assertIn("tabs=2", out)

            code, out = self.run_command("browser", "url")
            self.assertEqual(code, 0, out)
            self.assertEqual(out.strip(), f"http://127.0.0.1:{port}")

            # After stop, even if a foreign listener still answers on the port, status reports stopped.
            ctl_log.write_text("")
            code, out = self.run_command("browser", "stop")
            self.assertEqual(code, 0, out)
            self.assertIn("--user stop t3os-browser.service", ctl_log.read_text())
            code, out = self.run_command("browser", "status")
            self.assertEqual(code, 0, out)
            self.assertIn("stopped", out)
            code, out = self.run_command("browser", "url")
            self.assertEqual(code, 1)

            # If a foreign process owns 127.0.0.1 even while t3os-browser listens on ::1, fail closed.
            state_file.write_text("1\n")
            os.environ["SS_RAW"] = (
                f'LISTEN 0 5 [::1]:{port} [::]:* users:(("chrome",pid=4242,fd=10))\\n'
                f'LISTEN 0 5 127.0.0.1:{port} 0.0.0.0:* users:(("chrome",pid=9999,fd=11))\\n'
            )
            code, out = self.run_command("browser", "start")
            self.assertEqual(code, 1)
            self.assertIn("held by another process", out)
            code, out = self.run_command("browser", "status")
            self.assertEqual(code, 0, out)
            self.assertIn("stopped", out)
            code, out = self.run_command("browser", "url")
            self.assertEqual(code, 1)
            os.environ.pop("SS_RAW", None)

            # Without ss or without systemctl, status/url/start fail closed instead of trusting a foreign port.
            for missing in ("ss", "systemctl"):
                with self.subTest(missing=missing), mock.patch.object(
                    t3os.shutil, "which",
                    side_effect=lambda name, m=missing: None if name == m else str(fake / name),
                ):
                    code, out = self.run_command("browser", "status")
                    self.assertEqual(code, 0, out)
                    self.assertIn("unknown", out)
                    code, out = self.run_command("browser", "url")
                    self.assertEqual(code, 1)
                    code, out = self.run_command("browser", "start")
                    self.assertEqual(code, 1)

        # When CDP is stopped completely, status reports stopped and url exits 1.
        srv.shutdown()
        srv.server_close()
        state_file.unlink(missing_ok=True)
        with mock.patch.object(t3os, "BROWSER_CDP_URL", f"http://127.0.0.1:{port}"), \
                mock.patch.dict(os.environ, env):
            code, out = self.run_command("browser", "status")
            self.assertEqual(code, 0, out)
            self.assertEqual(out.strip(), "stopped")
            code, out = self.run_command("browser", "url")
            self.assertEqual(code, 1)
            self.assertIn("t3os browser start", out)

        # Timeout waiting for systemctl --user enable --now returns a clean exit 1, not a traceback.
        with mock.patch.object(t3os.shutil, "which", side_effect=lambda n: f"/usr/bin/{n}" if n in ("systemctl", "ss") else None), \
                mock.patch.object(t3os, "browser_service_active", return_value=False), \
                mock.patch.object(t3os, "browser_cdp_version", return_value=None), \
                mock.patch.object(t3os.subprocess, "run", side_effect=subprocess.TimeoutExpired(["systemctl"], 50)):
            code, out = self.run_command("browser", "start")
            self.assertEqual(code, 1)
            self.assertIn("Timed out", out)

    def test_browser_tabs_and_reset_fail_closed_and_preserve_clean_tab(self):
        state = {
            "tabs": [
                {"id": "TAB-1", "type": "page", "title": "Line1\n\x1b[31mRed\x1b[0m\tTitle", "url": "https://example.com/a"},
                {"id": "TAB/2?x", "type": "page", "title": "Second", "url": "https://example.com/b"},
                {"id": "UI-1", "type": "browser_ui", "title": "Omnibox", "url": "chrome://omnibox"},
            ],
            "fail_new": False,
            "closed_paths": [],
            "large": False,
        }

        class TabCdpHandler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/json/list":
                    if state["large"]:
                        body = json.dumps([
                            {"id": f"T{i}", "type": "page", "title": "x" * 200, "url": f"https://example.com/{i}"}
                            for i in range(400)
                        ]).encode()
                    else:
                        body = json.dumps(state["tabs"]).encode()
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(body)
                elif self.path.startswith("/json/close/"):
                    state["closed_paths"].append(self.path)
                    raw_id = self.path[len("/json/close/"):]
                    from urllib.parse import unquote
                    tid = unquote(raw_id)
                    before = len(state["tabs"])
                    state["tabs"] = [t for t in state["tabs"] if t["id"] != tid]
                    if len(state["tabs"]) < before:
                        self.send_response(200)
                        self.end_headers()
                        self.wfile.write(b"Target is closing")
                    else:
                        self.send_response(500)
                        self.end_headers()
                        self.wfile.write(b"No such target id")
                else:
                    self.send_response(404)
                    self.end_headers()

            def do_PUT(self):
                if self.path == "/json/new?about:blank":
                    if state["fail_new"]:
                        self.send_response(500)
                        self.end_headers()
                        return
                    new_tab = {"id": "NEW-BLANK", "type": "page", "title": "about:blank", "url": "about:blank"}
                    state["tabs"].append(new_tab)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.end_headers()
                    self.wfile.write(json.dumps(new_tab).encode())
                else:
                    self.send_response(404)
                    self.end_headers()

            def log_message(self, *_):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), TabCdpHandler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.object(t3os, "BROWSER_CDP_URL", f"http://127.0.0.1:{port}"):
            # Foreign / unverified owner fails closed for both tabs and reset.
            with mock.patch.object(t3os, "browser_service_owns_cdp", return_value=(False, "held by another process")):
                for action in ("tabs", "reset"):
                    code, out = self.run_command("browser", action)
                    self.assertEqual(code, 1, (action, out))
                    self.assertIn("another process", out)

            with mock.patch.object(t3os, "browser_service_owns_cdp", return_value=(True, "")):
                # tabs lists page targets only and strips ANSI escapes (including :> params), newlines, and tabs.
                state["tabs"][0]["title"] = "Line1\n\x1b[>0c\x1b[31mRed\x1b[0m\tTitle"
                code, out = self.run_command("browser", "tabs")
                self.assertEqual(code, 0, out)
                lines = out.strip().splitlines()
                self.assertEqual(len(lines), 2, lines)
                self.assertIn("TAB-1\tLine1 Red Title\thttps://example.com/a", lines[0])
                self.assertNotIn("\x1b", out)
                self.assertNotIn("[>0c", out)
                self.assertNotIn("Omnibox", out)

                # If opening the replacement about:blank tab fails, existing tabs are untouched.
                state["fail_new"] = True
                code, out = self.run_command("browser", "reset")
                self.assertEqual(code, 1, out)
                self.assertIn("left untouched", out)
                self.assertEqual(state["closed_paths"], [])
                state["fail_new"] = False

                # Normal reset opens about:blank first, URL-encodes target IDs, closes old pages, keeps browser_ui.
                code, out = self.run_command("browser", "reset")
                self.assertEqual(code, 0, out)
                self.assertIn("closed 2 tab(s)", out)
                self.assertIn("/json/close/TAB%2F2%3Fx", state["closed_paths"])
                self.assertEqual([t["id"] for t in state["tabs"]], ["UI-1", "NEW-BLANK"])

                # Second reset is a clean no-op without spawning another tab.
                state["closed_paths"].clear()
                code, out = self.run_command("browser", "reset")
                self.assertEqual(code, 0, out)
                self.assertIn("already clean", out)
                self.assertEqual(state["closed_paths"], [])

                # Concurrent tab disappearance (500 on close, gone on re-check) succeeds cleanly;
                # a tab that genuinely remains open fails closed.
                state["tabs"] = [
                    {"id": "GONE-RACE", "type": "page", "title": "Race", "url": "https://example.com/race"},
                ]
                orig_cdp = t3os.cdp_request

                def race_close(path, method="GET", timeout=2.0):
                    if path == "/json/close/GONE-RACE":
                        state["tabs"] = [t for t in state["tabs"] if t["id"] != "GONE-RACE"]
                        raise OSError("already closed")
                    return orig_cdp(path, method=method, timeout=timeout)

                with mock.patch.object(t3os, "cdp_request", side_effect=race_close):
                    code, out = self.run_command("browser", "reset")
                self.assertEqual(code, 0, out)
                self.assertIn("kept 1 clean tab", out)

                state["tabs"] = [
                    {"id": "STUCK-1", "type": "page", "title": "Stuck", "url": "https://example.com/stuck"},
                ]

                def stuck_close(path, method="GET", timeout=2.0):
                    if path == "/json/close/STUCK-1":
                        raise OSError("refused")
                    return orig_cdp(path, method=method, timeout=timeout)

                with mock.patch.object(t3os, "cdp_request", side_effect=stuck_close):
                    code, out = self.run_command("browser", "reset")
                self.assertEqual(code, 1, out)
                self.assertIn("1 tab(s) could not be closed", out)

                # Large >64 KiB /json/list still parses cleanly up to CDP_MAX_BYTES, and fails closed above it.
                state["large"] = True
                code, out = self.run_command("browser", "tabs")
                self.assertEqual(code, 0, out)
                self.assertEqual(len(out.strip().splitlines()), 400)
                with mock.patch.object(t3os, "CDP_MAX_BYTES", 1024):
                    code, out = self.run_command("browser", "tabs")
                    self.assertEqual(code, 1, out)
                    self.assertIn("exceeded", out)

    def test_ports_list_single_free_and_guards(self):
        fake = self.tmp / "portsbin"
        fake.mkdir()
        (fake / "ss").write_text(
            '#!/bin/sh\n'
            'if [ "${SS_FAIL:-0}" = 1 ]; then echo "ss error" >&2; exit 1; fi\n'
            'printf "%b" "$SS_OUT"\n'
        )
        (fake / "ss").chmod(0o755)
        ss_sample = (
            'LISTEN 0 4096 0.0.0.0:22 0.0.0.0:*\\n'
            'LISTEN 0 511 127.0.0.1:5173 0.0.0.0:* users:(("vite\\x1b[31m",pid=4201,fd=12))\\n'
            'LISTEN 0 511 [::1]:3000 [::]:* users:(("node",pid=4202,fd=14),("node",pid=4202,fd=15))\\n'
            'LISTEN 0 128 [2001:db8::1]%eth0:5999 [::]:*\\n'
            'LISTEN 0 128 [fe80::1%wlp2s0]:8080 [::]:* users:(("python3",pid=4204,fd=7))\\n'
            'LISTEN 0 10 127.0.0.1:9222 0.0.0.0:* users:(("chrome",pid=4203,fd=20))\\n'
        )
        cgroups = {
            "4201": ["t3os-run-web.service"],
            "4202": ["t3code-1234.scope"],
            "4203": ["t3os-browser.service"],
            "4204": ["user.slice"],
        }
        env = {"PATH": f"{fake}:{os.environ['PATH']}", "SS_OUT": ss_sample}
        with mock.patch.dict(os.environ, env), \
                mock.patch.object(t3os, "pid_cgroup_units", side_effect=lambda p: cgroups.get(p, [])):
            # Full table: sorted by port, deduplicated, sanitized, preserves root/other-user listeners.
            code, out = self.run_command("ports")
            self.assertEqual(code, 0, out)
            lines = out.strip().splitlines()
            self.assertEqual(len(lines), 7, lines)
            self.assertIn("22", lines[1])
            self.assertIn("(other user)", lines[1])
            self.assertIn("3000", lines[2])
            self.assertIn(" ::1 ", lines[2])
            self.assertNotIn("[::1]", lines[2])
            self.assertIn("t3code-1234.scope", lines[2])
            self.assertIn("5173", lines[3])
            self.assertIn("t3os-run-web.service (job=web)", lines[3])
            self.assertNotIn("\x1b", out)
            self.assertIn("5999", lines[4])
            self.assertIn(" 2001:db8::1 ", lines[4])
            self.assertNotIn("]", lines[4])
            self.assertIn("8080", lines[5])
            self.assertIn(" fe80::1 ", lines[5])
            self.assertNotIn("[fe80::1", lines[5])
            self.assertIn("9222", lines[6])

            # Single occupied port owned by a t3os run job prints stop hint.
            code, out = self.run_command("ports", "5173")
            self.assertEqual(code, 0, out)
            self.assertIn("5173", out)
            self.assertIn("Stop job: t3os run stop web", out)

            # Single free port reports free cleanly.
            code, out = self.run_command("ports", "4444")
            self.assertEqual(code, 0, out)
            self.assertEqual(out.strip(), "Port 4444 is free.")

            # Root-owned port (no users: info) is still reported as occupied, never free.
            code, out = self.run_command("ports", "22")
            self.assertEqual(code, 0, out)
            self.assertIn("(other user)", out)
            self.assertNotIn("is free", out)

            # Argument validation fails closed.
            for bad_args in (
                ("ports", "3000", "--free"),
                ("ports", "--count", "1"),
                ("ports", "--count", "2"),
                ("ports", "0"),
                ("ports", "70000"),
                ("ports", "--free", "--count", "0"),
                ("ports", "--free", "--count", "51"),
            ):
                code, _ = self.run_command(*bad_args)
                self.assertEqual(code, 1, bad_args)

            # Missing ss or failing ss exits 1 cleanly.
            os.environ["SS_FAIL"] = "1"
            code, out = self.run_command("ports")
            self.assertEqual(code, 1, out)
            self.assertIn("ss error", out)
            os.environ["SS_FAIL"] = "0"
            with mock.patch.object(t3os.shutil, "which", return_value=None):
                code, out = self.run_command("ports")
                self.assertEqual(code, 1, out)
                self.assertIn("needs ss", out)

        # --free returns distinct bindable loopback ports.
        code, out = self.run_command("ports", "--free", "-n", "3")
        self.assertEqual(code, 0, out)
        picked = [int(x) for x in out.strip().splitlines()]
        self.assertEqual(len(picked), 3)
        self.assertEqual(len(set(picked)), 3)
        for p in picked:
            self.assertTrue(1 <= p <= 65535)
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind(("127.0.0.1", p))

    def test_clean_fast_helpers_and_lazy_parse_preserve_exact_semantics(self):
        held = ["/tmp/a/b/c", "/tmp/x//y/z", "/tmp/only"]
        ancestors = t3os.build_held_ancestors(held)
        for target in ("/tmp/a", "/tmp/a/b", "/tmp/a/b/c", "/tmp/x", "/tmp/x/y", "/tmp/only", "/tmp/other", "/tmp/ab"):
            self.assertEqual(
                target in ancestors,
                t3os.path_is_held(Path(target), held),
                target,
            )

        root = self.tmp / "node-cache-single"
        sub = root / "nested"
        sub.mkdir(parents=True)
        now = time.time()
        old_t = now - 5 * 86400
        fresh_t = now - 60
        f_old = root / "old.cache"
        f_old.write_bytes(b"a" * 120)
        os.utime(f_old, (old_t, old_t))
        f_held = root / "held.cache"
        f_held.write_bytes(b"b" * 200)
        os.utime(f_held, (old_t, old_t))
        f_nested = sub / "fresh.cache"
        f_nested.write_bytes(b"c" * 80)
        os.utime(f_nested, (fresh_t, fresh_t))
        f_nested_old = sub / "old_nested.cache"
        f_nested_old.write_bytes(b"d" * 60)
        os.utime(f_nested_old, (old_t, old_t))
        expected_stats = [p.lstat() for p in (root, sub, f_old, f_held, f_nested, f_nested_old)]
        expected_total = sum(st.st_size for st in expected_stats)
        expected_latest = max(st.st_mtime for st in expected_stats)
        total, latest, stale_bytes, stale_files = t3os.scan_dir_stats(
            root, uid=os.getuid(), stale_before=now - 3 * 86400, held_set={str(f_held)}
        )
        self.assertEqual((total, latest), (expected_total, expected_latest))
        self.assertEqual((stale_bytes, stale_files), (120, 1))
        self.assertEqual(t3os.path_size_and_latest_mtime(f_old), (120, f_old.lstat().st_mtime))

        os.utime(root, (fresh_t, fresh_t))
        with mock.patch.object(t3os.os, "scandir", side_effect=AssertionError("should short-circuit")):
            _, latest_fast, _, _ = t3os.scan_dir_stats(root, abort_newer_than=now - 3 * 86400)
        self.assertGreater(latest_fast, now - 3 * 86400)

        src = self.tmp / "sample_cli.py"
        src.write_text("VALUE = 41\n")
        fake_home = self.tmp / "pyc-home"
        fake_home.mkdir(mode=0o700)
        os.chmod(fake_home, 0o700)
        parent_t3os = fake_home / ".cache/t3os"
        parent_t3os.mkdir(parents=True)
        os.chmod(fake_home / ".cache", 0o700)
        os.chmod(parent_t3os, 0o775)
        cache_dir = parent_t3os / "pyc"
        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
            code1 = t3os._load_code(str(src), str(cache_dir))
            ns = {}
            exec(code1, ns)
            self.assertEqual(ns["VALUE"], 41)
            cached = list(cache_dir.glob("*.pyc"))
            self.assertEqual(len(cached), 1)
            self.assertEqual(cached[0].stat().st_mode & 0o777, 0o600)
            self.assertEqual(cache_dir.stat().st_mode & 0o777, 0o700)

            with mock.patch("builtins.compile", side_effect=AssertionError("should hit pyc cache")):
                code2 = t3os._load_code(str(src), str(cache_dir))
            ns2 = {}
            exec(code2, ns2)
            self.assertEqual(ns2["VALUE"], 41)

            src.write_text("VALUE = 420\n")
            code3 = t3os._load_code(str(src), str(cache_dir))
            ns3 = {}
            exec(code3, ns3)
            self.assertEqual(ns3["VALUE"], 420)

            cached[0].write_bytes(b"corrupt")
            code4 = t3os._load_code(str(src), str(cache_dir))
            ns4 = {}
            exec(code4, ns4)
            self.assertEqual(ns4["VALUE"], 420)

            evil = self.tmp / "evil.pyc"
            evil.write_bytes(cached[0].read_bytes())
            cached[0].unlink()
            cached[0].symlink_to(evil)
            with mock.patch("builtins.compile", wraps=compile) as spy_compile:
                t3os._load_code(str(src), str(cache_dir))
                spy_compile.assert_called_once()

            bad_dir = fake_home / "world-writable"
            bad_dir.mkdir(mode=0o777)
            os.chmod(bad_dir, 0o777)
            with mock.patch("builtins.compile", wraps=compile) as spy_compile:
                t3os._load_code(str(src), str(bad_dir))
                spy_compile.assert_called_once()
            self.assertEqual(list(bad_dir.iterdir()), [])

            os.chmod(fake_home, 0o755)
            unshielded_grp = fake_home / "shared-grp"
            unshielded_grp.mkdir()
            os.chmod(unshielded_grp, 0o775)
            with mock.patch.object(t3os, "_private_group", return_value=False):
                self.assertFalse(t3os._safe_cache_dir(str(unshielded_grp / "pyc"), os.getuid()))
            os.chmod(fake_home, 0o700)

        with mock.patch.dict(os.environ, {"HOME": str(fake_home)}), \
                mock.patch.object(t3os.os, "getuid", return_value=os.getuid() + 1):
            self.assertFalse(t3os._safe_cache_dir(str(cache_dir), os.getuid() + 1))

        fast_ports = subprocess.run(
            [sys.executable, str(BOX / "usr/local/bin/t3os"), "ports", "--free", "--count", "3"],
            capture_output=True, text=True, timeout=10,
        )
        self.assertEqual(fast_ports.returncode, 0, fast_ports.stderr)
        nums = [int(line) for line in fast_ports.stdout.strip().splitlines()]
        self.assertEqual(len(nums), 3)
        self.assertEqual(len(set(nums)), 3)
        self.assertTrue(all(1 <= p <= 65535 for p in nums))
        self.assertEqual(t3os._fast_free_ports(["ports", "--free", "--count", "0"]), -1)
        self.assertEqual(t3os._fast_free_ports(["ports", "--free", "--count", "51"]), -1)
        self.assertEqual(t3os._fast_free_ports(["ports", "--help"]), -1)
        self.assertEqual(t3os._fast_free_ports(["ports", "8080"]), -1)

        for argv, attrs in (
            (["update", "--notice"], {"verb": "update", "action": "show", "text": None, "notice": True, "run": t3os.update}),
            (["update", "start", "a" * 40], {"verb": "update", "action": "start", "text": "a" * 40, "notice": False, "run": t3os.update}),
            (["ports"], {"verb": "ports", "port": None, "free": False, "count": None, "run": t3os.ports_command}),
            (["ports", "3000"], {"verb": "ports", "port": 3000, "free": False, "count": None, "run": t3os.ports_command}),
            (["ports", "--free", "-n", "3"], {"verb": "ports", "port": None, "free": True, "count": 3, "run": t3os.ports_command}),
            (["ports", "--free", "-n3"], {"verb": "ports", "port": None, "free": True, "count": 3, "run": t3os.ports_command}),
            (["clean"], {"verb": "clean", "apply": False, "caches": False, "run": t3os.clean}),
            (["clean", "--apply", "--caches"], {"verb": "clean", "apply": True, "caches": True, "run": t3os.clean}),
            (["run", "list"], {"verb": "run", "action": "list", "run": t3os.run_command}),
            (["run", "start", "--name=web", "--replace", "--", "node", "-v"],
             {"verb": "run", "action": "start", "name": "web", "cwd": None, "replace": True, "command": ["--", "node", "-v"], "run": t3os.run_command}),
            (["run", "logs", "web", "-n", "25"], {"verb": "run", "action": "logs", "name": "web", "lines": 25, "run": t3os.run_command}),
            (["run", "stop", "--all"], {"verb": "run", "action": "stop", "name": None, "all": True, "run": t3os.run_command}),
            (["browser", "status"], {"verb": "browser", "action": "status", "run": t3os.browser_command}),
            (["browser", "tabs"], {"verb": "browser", "action": "tabs", "run": t3os.browser_command}),
            (["feedback", "bug", "--area", "tools", "--expected", "ok", "--actual", "-"],
             {"verb": "feedback", "action": "bug", "area": "tools", "expected": "ok", "actual": "-", "workaround": "", "run": t3os.feedback}),
            (["info"], {"verb": "info", "run": t3os.info}),
        ):
            parsed = t3os.parse(argv)
            ref = t3os._build_argparse(t3os._cli_commands(), argv[0]).parse_args(argv)
            self.assertEqual(vars(parsed), vars(ref), argv)
            for k, v in attrs.items():
                self.assertEqual(getattr(parsed, k), v, (argv, k))
        with self.assertRaises(SystemExit) as bad, contextlib.redirect_stderr(io.StringIO()):
            t3os.parse(["update", "done", "--notice"])
        self.assertEqual(bad.exception.code, 2)
        self.assertEqual(t3os._decode_chunked(b"4\r\nWiki\r\n5;ext=1\r\npedia\r\n0\r\n\r\n", 1024), b"Wikipedia")
        with self.assertRaises(ValueError):
            t3os._decode_chunked(b"4\r\nWiki\r\n5\r\npedia\r\n0\r\n\r\n", 8)


class DoctorTests(unittest.TestCase):
    def test_local_probe_has_what_ssh_gives(self):
        command = doctor.probe_command("local")
        self.assertIn(f"XDG_RUNTIME_DIR=/run/user/{os.getuid()}", command)
        self.assertTrue(any(word.startswith("SSH_CLIENT=") for word in command))

    def test_local_probe_does_not_import_files_of_the_project(self):
        self.addCleanup(os.chdir, os.getcwd())
        with tempfile.TemporaryDirectory() as project:
            Path(project, "types.py").touch()
            os.chdir(project)
            checks = {"boot.clock": {"status": "ok", "detail": "test"}}
            result = doctor.check_host("local", f"import json\nprint('T3RESULT', json.dumps(dict(checks={checks!r})))")
        self.assertEqual(result, {"name": "local", "checks": checks})

    def test_the_ssh_probe_does_not_import_files_of_the_home_folder(self):
        self.assertTrue(doctor.probe_command("box")[-1].startswith("cd /"))

    def test_mask_keeps_names_of_files_and_checks(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        plain = "t3os-desktop-setup failed in /usr/local/lib/t3os/desktop_mcp.py, linux-image-generic-hwe-26.04-edge 7.3.0-15"
        self.assertEqual(clean(plain), plain)
        self.assertEqual(doctor.masker("box", {"t3os"}, "octocat")(plain), plain, "a PC that is called t3os")
        self.assertEqual(clean("sk-" + "a1b2c3d4e5f6"), "[redacted]")
        self.assertEqual(clean("'/home/octocat/Code/secret/a.py' and ~/.t3/worktrees/secret/x, ~/.t3/userdata"),
                         "'~/Code/[redacted]' and ~/.t3/worktrees/[redacted], ~/.t3/userdata")
        self.assertEqual(clean("/home/octocat/.t3/projects/shop/a.ts:3 ~/.t3/scratch/2026-12-30-my-tax-1a/x.py ~/.t3/runtime/a.log"),
                         "~/.t3/projects/[redacted]:3 ~/.t3/scratch/[redacted] ~/.t3/runtime/a.log")

    def test_mask_hides_the_user_in_the_name_of_a_mount(self):
        for user, unit in (("octocat", "octocat"), ("ann-smith", r"ann\x2dsmith"), ("ann_s", "ann_s")):
            clean = doctor.masker("box", {"attic"}, user)
            self.assertEqual(clean(f"home-{unit}-.t3-userdata.mount: failed, home-{unit}.mount/start"),
                             "home-USER-.t3-userdata.mount: failed, home-USER.mount/start")
        plain = "home.mount var-lib-t3.mount home-octocats-x.mount the user-home-page"
        self.assertEqual(doctor.masker("box", {"attic"}, "octocat")(plain), plain)

    def test_mask_hides_a_name_that_a_wifi_tool_escaped(self):
        clean = doctor.masker("box", {"attic"}, "octocat", ["Sam’s iPhone", 'Zoë "5G" \\o/ 🎉'])
        for text in ("Sam’s iPhone", r"Sam\xe2\x80\x99s iPhone", 'Zoë "5G" \\o/ 🎉',
                     r"Zo\xc3\xab \"5G\" \\o/ \xf0\x9f\x8e\x89", r'Zo\xc3\xab "5G" \x5co/ \xf0\x9f\x8e\x89'):
            self.assertEqual(clean(f"ssid={text}\nSSID: '{text}' ok"), "ssid=[redacted]\nSSID: '[redacted]' ok")
        plain = r"Sam\xe2\x80\x99s phone"
        self.assertEqual(clean(plain), plain)
        clean = doctor.masker("box", {"attic"}, "octocat", [" Sam’s net "])
        self.assertEqual(clean(r"SSID: \x20Sam\xe2\x80\x99s net\x20"), "SSID: [redacted]")
        self.assertEqual(doctor.masker("box", {"attic"}, "octocat", ["Aé", "ok"])(r"Aé A\xc3\xa9 ok"), "[redacted] [redacted] ok")

    def test_mask_hides_projects_also_when_a_wifi_has_the_name_of_a_folder(self):
        paths = "/home/octocat/Code/shop/a.py ~/.t3/scratch/my-tax/x '/home/octocat/.t3/projects/shop' /Users/octocat/src/shop"
        for wifi in ("home", "Users", "octocat", "Code", "src", "projects", "scratch", ".t3", "~"):
            for text in (wifi, wifi + " "):  # as `t3os feedback` gives it
                out = doctor.masker("box", {"attic"}, "octocat", [text, text.strip()])(paths)
                self.assertNotRegex(out, "shop|my-tax|octocat", wifi)

    def test_mask_hides_the_folder_names_of_claude_code(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        self.assertEqual(clean("/tmp/claude-1000/-home-octocat-Code-my-shop/tasks/a.output"),
                         "/tmp/claude-1000/-home-[redacted]/tasks/a.output")
        self.assertEqual(clean("-home-octocat--t3-worktrees-shop\n'/Users/octocat/.claude/projects/-Users-octocat-src-shop'"),
                         "-home-[redacted]\n'~/.claude/projects/-Users-[redacted]'")
        plain = "tool --home-dir /srv -home, the user-home-page"
        self.assertEqual(clean(plain), plain)

    def test_mask_hides_the_mac_address_in_the_name_of_a_network_adapter(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        self.assertEqual(clean("r8152 2-1:1.0 enx00005e005301: renamed from eth0\n    altname wlx00005e005302"),
                         "r8152 2-1:1.0 enxMAC: renamed from eth0\n    altname wlxMAC")
        plain = "enp3s0 wlp2s0 enx00aa eth0"
        self.assertEqual(clean(plain), plain)

    def test_mask_hides_short_ipv6_addresses(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        self.assertEqual(clean("unreachable 2001:db8:1::/48 dev lo\nFrom 2001::5: icmp_seq=1, [2001::5]:443, 2001:DB8::."),
                         "unreachable IP/48 dev lo\nFrom IP: icmp_seq=1, [IP]:443, IP.")
        self.assertEqual(clean("client[IPv6:2001::5] addr:fe80::1 src:2001:db8::"), "client[IPv6:IP] addr:IP src:IP")
        self.assertEqual(clean("from ::ffff:c000:201 to [::ffff:c000:201]:443, src:::ffff:c000:201"), "from IP to [IP]:443, src:IP")
        self.assertEqual(clean("ping 2001:db8::{1,2}, 2001:db8::*, {2001:db8::}"), "ping IP{1,2}, IP*, {IP}")
        self.assertEqual(clean("[::1234]:443, [fd00::10:20:30:40:50:60], 2001:db8::1:https, 1:2:3:4:5:6:7:8"), "[IP]:443, [IP], IP:https, IP")
        self.assertEqual(clean("fdab::/48 [fdab::dead]:443 via ::beef, or E::A in code"), "IP/48 [IP]:443 via IP, or IP in code")
        self.assertEqual(clean("ether aa:bb:cc:dd:ee:ff, lladdr:aa:bb:cc:dd:ee:ff"), "ether MAC, lladdr:MAC")
        plain = "serde::de::Error at 12:34:56, std::fs::read, a::before, 0000:01:00.0, ::1 and [::]:3773"
        self.assertEqual(clean(plain), plain)
        plain = "std::f32::consts::PI, use serde::de; *:80, :::22, test_a.py::TestB::test_c, 12:34:56: refused"
        self.assertEqual(clean(plain), plain)
        plain = "address already in use ::1:3773; ::1:22: refused; use cc::{Build, Tool}; use cc::*;"
        self.assertEqual(clean(plain), plain)


if __name__ == "__main__":
    unittest.main()
