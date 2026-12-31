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
