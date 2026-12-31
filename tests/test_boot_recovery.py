"""First-boot steps run with simulated services, downloads and package tools."""
import email.message
import importlib.util
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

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
        code = section("tool_path=", "# T3OS_HOSTNAME, else") + r"""
id() { echo 1000; }
env() { /bin/bash -c "systemctl() { :; }; t3() { echo started; }; ${!#}"; }
apt=(true)
tailscale() { :; }
timeout() { shift; "$@"; }
systemctl() { :; }
""" + section("tailscale_join() {", "# Two steps install packages")
        return self.boot(code + "\n" + name, **env)

    def test_tailnet_keeps_retrying_only_when_another_try_can_help(self):
        (self.bin / "python3").symlink_to(shutil.which("python3"))
        (self.root / "settings").write_text("T3OS_USER=tester\n")
        (self.root / "tailscale-tags").write_text("tag:box\n")
        key = self.root / "tailscale-authkey"
        code = (SBIN / "t3os-tailscale-join").read_text().replace("/etc/t3os/", "./")
        self.tool("timeout", 'shift; exec "$@"')
        self.tool("tailscale", r"""
echo "$1" >>calls
case $1 in
  status) printf '{"BackendState":"%s"}\n' "$state" ;;
  up) [ -z "$error" ] || { echo "$error" >&2; exit 1; } ;;
esac
""")
        for state, error, retry in (
                ("Running", "", False), ("NeedsLogin", "", False),
                ("NeedsLogin", "requested tags [tag:box] are invalid or not permitted", False),
                ("NeedsLogin", "invalid key", False), ("NeedsLogin", "authkey has expired", False),
                ("NeedsLogin", "invalid_client: rejected", False),
                ("NeedsLogin", "connect: operation not permitted", True),
                ("NeedsLogin", "x509: certificate has expired or is not yet valid", True)):
            with self.subTest(state=state, error=error):
                key.write_text("test-only\n")
                calls = self.root / "calls"
                calls.write_text("")
                result = subprocess.run(["sh", "-c", code], cwd=self.root, timeout=5, text=True, capture_output=True,
                                        env={"PATH": str(self.bin), "state": state, "error": error})
                self.assertEqual(result.returncode, int(retry), result.stderr)
                self.assertEqual(key.exists(), retry)
                expected = ["status"] if state == "Running" else ["status", "up"] if error else ["status", "up", "set"]
                self.assertEqual(calls.read_text().splitlines(), expected)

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

    def test_packages_refresh_their_own_lists_before_purge(self):
        body = r"""
apt=(pkg)
unwanted_packages=(unused)
base_packages=(standard)
kernel_package=linux
pkg() {
  echo "$1"
  case $1 in update) touch lists ;; purge) [[ -f lists ]] ;; esac
}
add_github_source() { :; }
update-grub() { :; }
ln() { :; }
""" + section("packages() {", "# A PATH") + "packages"
        result = self.boot(body)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), ["update", "purge", "full-upgrade", "install", "install"])

    def test_old_step_stamps_do_not_hide_unrepaired_packages(self):
        body = r"""
apt=(pkg)
pkg() { [[ $1 == check ]] && return "$check"; return 100; }
dpkg() { [[ $1 == --audit ]] || return 1; echo "$message"; return "$rc"; }
dpkg-query() { :; }
paste() { cat; }
sort() { cat; }
awk() { cat; }
""" + section("repair_packages() {", "# Tells us") + "repair_packages\n" + section(
            'if wait "$tools"', "# Try the failed steps").split("\n", 1)[1] + "echo finished"
        (self.root / "packages.done").touch()
        for message, rc, check in (("", "0", "0"), ("broken", "0", "0"), ("", "2", "0"), ("", "0", "100")):
            with self.subTest(message=message, rc=rc, check=check):
                result = self.boot(body, rc=rc, check=check, message=message)
                ok = not message and rc == check == "0"
                self.assertEqual(result.returncode == 0, ok, result.stderr)
                self.assertEqual("finished" in result.stdout, ok)

    def test_prepare_user_sets_the_path_once_and_bounds_the_wait(self):
        body = r"""
id() { echo 1000; }
runuser() { shift 3; "$@"; }
loginctl() { :; }
systemctl() { [[ $service == failed ]]; }
sleep() { echo wait; ((++tries < 90)) || exit 91; }
tries=0
""" + section("prepare_user() {", "# Each of these").replace(
            "/home/$user/", "").replace("/run/user/", "./") + "prepare_user\nprepare_user"
        rc = self.root / ".bashrc"
        for service in ("failed", "stuck", "ready"):
            rc.write_text("")
            if service == "ready":
                (self.root / "1000").mkdir()
            result = self.boot(body, tool_path="export PATH=tools", service=service)
            self.assertEqual(result.returncode, 0 if service == "ready" else 1, result.stderr)
            self.assertEqual(rc.read_text(), "export PATH=tools\n")
            if service != "ready":
                self.assertIn("user@1000.service", result.stderr)
                self.assertEqual(result.stdout.count("wait"), 0 if service == "failed" else 60)

    def test_t3_never_starts_with_an_empty_settings_file(self):
        self.tool("curl", "echo true")
        settings = self.root / ".t3/userdata/settings.json"
        first = self.installer("t3code")
        self.assertIn("started", first.stdout, first.stderr)
        self.assertIn('"keepAwakeWhileAgentsWork":false', settings.read_text())
        settings.write_text("")
        empty = self.installer("t3code")
        self.assertNotEqual(empty.returncode, 0)
        self.assertNotIn("started", empty.stdout)
        settings.write_text('{"custom":true}')
        self.assertIn("started", self.installer("t3code").stdout)
        self.assertEqual(settings.read_text(), '{"custom":true}')

    def finish(self, before="", **env):
        body = r"""
failed=()
hostname() { echo box; }
status() { echo "$*"; return "$display"; }
systemctl() { echo "$*"; return "$reboot"; }
count_install() { :; }
sync() { :; }
apt-get() { :; }
timeout() { echo local; }
find() { :; }
""" + before + "\n" + BOOT[BOOT.index("# Timers that started"):].replace("/var/cache/t3os", "./cache")
        return self.boot(body, **{"display": "0", "reboot": "0", **env})

    def test_completion_requires_a_written_status_and_an_accepted_reboot(self):
        (self.root / "tools.log").touch()
        (self.root / "tools.failed").touch()
        for key in ("display", "reboot"):
            result = self.finish(**{key: "1"})
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((self.root / "done").exists(), result.stdout)
            if key == "display":
                self.assertNotIn("reboot", result.stdout)
        done = self.finish()
        self.assertEqual(done.returncode, 0, done.stderr)
        self.assertIn("ready: ssh", done.stdout)
        self.assertTrue((self.root / "done").exists())

    def test_dev_tool_status_is_independent_of_the_log_text(self):
        before = section("try_tool_install() {", "# The agent screen:") + r"""
as_user() { printf 'partial'; return "$failure"; }
one_apt() { ( "$@" ); }
sleep() { :; }
tools >tools.log
"""
        broken = self.finish(before, failure="1")
        self.assertIn("dev tools incomplete", broken.stdout, broken.stderr)
        self.assertIn("Playwright dependencies", (self.root / "tools.failed").read_text())
        fixed = self.finish(before, failure="0")
        self.assertIn("ready: ssh", fixed.stdout, fixed.stderr)
        (self.root / "tools.log").write_text("t3os: something failed\n")
        self.assertIn("ready: ssh", self.finish().stdout)
        (self.root / "tools.log").unlink()
        self.assertNotIn("ready: ssh", self.finish().stdout)


class ClockTests(unittest.TestCase):
    def test_only_a_single_uncached_date_within_the_certificate_counts(self):
        spec = importlib.util.spec_from_file_location("clock", SBIN.parent / "lib/t3os/clock.py")
        clock = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(clock)
        date = "Thu, 31 Dec 2026 12:00:00 GMT"

        def sample(dates, ages):
            headers = email.message.Message()
            for value in dates:
                headers["Date"] = value
            for value in ages:
                headers["Age"] = value
            with mock.patch.object(clock.http.client, "HTTPSConnection") as factory, \
                    mock.patch.object(clock.time, "time", return_value=1798718410.5):
                conn = factory.return_value
                conn.sock.getpeercert.return_value = {"notBefore": "Jan  1 00:00:00 2026 GMT",
                                                      "notAfter": "Jan  1 00:00:00 2028 GMT"}
                conn.getresponse.return_value.headers = headers
                return clock.clock_error("time.test")

        for ages in ([], ["0"], [" 0 "]):
            self.assertEqual(sample([date], ages), 10)
        for ages in (["1"], ["3600"], ["-1"], [""], ["abc"], ["1.5"], ["0", "0"]):
            with self.subTest(ages=ages), self.assertRaises(ValueError):
                sample([date], ages)
        for dates in ([], [date, date], [""], ["bad"], [date[:-4]], [date[:-3] + "+0200"], [date.replace("2026", "2020")]):
            with self.subTest(dates=dates), self.assertRaises(ValueError):
                sample(dates, [])
