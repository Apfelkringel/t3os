"""Exercise the VM install checks with files and simulated commands only."""
import json
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

VM = Path(__file__).with_name("vm-install.sh").read_text()


class InstallChecks(unittest.TestCase):
    def command(self, start, mocks, **env):
        body = next(cmd for cmd in re.findall(r"^box '([^']+)'", VM, re.M) if start in cmd)
        body = body.replace("/usr/sbin/policy-rc.d", "./policy-rc.d")
        return subprocess.run(["/bin/bash", "-c", mocks + "\n" + body], env={"PATH": "/nonexistent", **env},
                              text=True, capture_output=True, timeout=5).returncode

    def test_require_both_user_services(self):
        mocks = 'systemctl() { [[ $* == *"$active"* || $active == both ]]; }'
        for active in ("t3os-update-agents.timer", "t3code.service", "neither", "both"):
            result = self.command("systemctl --user is-active", mocks, active=active)
            self.assertEqual(result == 0, active == "both")

    def test_wait_for_both_managers_and_keep_diagnostics_for_degraded_units(self):
        mocks = """
timeout() { if [[ $* == *--user* ]]; then return 0; fi; return "$state"; }
systemctl() { return "$list"; }
"""
        for state, listing in (("0", "0"), ("1", "0"), ("1", "1"), ("124", "0")):
            result = self.command("is-system-running", mocks, state=state, list=listing)
            self.assertEqual(result == 0, listing == "0" and state != "124")

    def test_accept_only_one_current_ready_status(self):
        body = VM.split('echo "== status"', 1)[1].split('echo "== version"', 1)[0]
        mocks = 'work=.; box() { printf "%s\\n" "$issue"; }; fail() { exit 1; }\n'
        ready = "  t3os: ready: ssh tester@pc"
        for issue in (ready, "  t3os: incomplete\nold " + ready, "  t3os: incomplete\n" + ready):
            with tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(["/bin/bash", "-ec", mocks + body], cwd=tmp, capture_output=True,
                                        env={"PATH": "/usr/bin:/bin", "issue": issue})
                self.assertEqual(result.returncode == 0, issue == ready)

    def test_import_must_fail_promptly_without_a_display(self):
        mocks = 'timeout() { if [[ $2 == import ]]; then return "$rc"; fi; [[ $2 == xdpyinfo ]]; }'
        for display, rc in (("", "1"), (":99", "1"), ("", "124"), ("", "127"), ("", "0")):
            result = self.command("timeout 10 import", mocks, DISPLAY=display, rc=rc)
            self.assertEqual(result == 0, not display and rc == "1")

    def test_require_a_successful_empty_package_audit(self):
        layer = (Path(__file__).resolve().parents[1] / "stick/layer.sh").read_text()
        check = layer.split('go back to"', 1)[1].split("# The installer has only the ISO.")[0]
        mocks = r"""
dpkg() { printf %s "$message"; return "$rc"; }
sudo() { [[ $1 == apt-get ]]; }
dpkg-query() { return 1; }
grep() { return 1; }
fail() { exit 1; }
"""
        for rc, message in (("0", ""), ("2", ""), ("0", "incomplete")):
            env = {"rc": rc, "message": message}
            ok = rc == "0" and not message
            self.assertEqual(self.command("dpkg --audit", mocks, **env) == 0, ok)
            result = subprocess.run(["/bin/bash", "-ec", mocks + check], env={"PATH": "/nonexistent", **env})
            self.assertEqual(result.returncode == 0, ok)

    def doctor(self, *statuses):
        blocks = re.findall(r"^python3 - [^\n]*doctor\.json[^\n]*?<<'PY'.*?\n(.*?)^PY$", VM, re.M | re.S)
        with tempfile.TemporaryDirectory() as tmp:
            files = []
            for n, report in enumerate(statuses):
                path = Path(tmp, f"{n}.json")
                checks = {name: {"status": value, "detail": ""} for name, value in report.items()}
                path.write_text(json.dumps([{"checks": checks}]))
                files.append(path)
            return subprocess.run([sys.executable, "-c", blocks[len(files) - 1], *files],
                                  text=True, capture_output=True, timeout=5)

    def test_require_every_mandatory_result(self):
        names = ("boot.kernel", "sandbox.firewall", "screen.display", "screen.browser", "limits.disk", "limits.reflink")
        good = dict.fromkeys(names, "ok")
        self.assertEqual(self.doctor(good).returncode, 0)
        for value in (None, "-", "WARN", "FAIL"):
            bad = good.copy()
            del bad["limits.disk"]
            if value:
                bad["limits.disk"] = value
            with self.subTest(value=value):
                result = self.doctor(bad)
                self.assertEqual(result.returncode, 1, result.stderr)
                self.assertIn("limits.disk", result.stdout)

    def test_reports_must_agree_in_both_directions(self):
        ssh = {"boot.kernel": "ok"}
        local = {**ssh, "jobs.extra": "FAIL"}
        self.assertEqual(self.doctor(ssh, ssh).returncode, 0)
        for pair in ((ssh, local), (local, ssh)):
            result = self.doctor(*pair)
            self.assertEqual(result.returncode, 1, result.stderr)
            self.assertIn("jobs.extra", result.stdout)
