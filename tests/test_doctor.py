"""Tests for the pure parsers in bin/t3os-doctor. Run: python3 -m unittest discover tests"""

import importlib.machinery
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

_path = Path(__file__).resolve().parent.parent / "bin/t3os-doctor"
_loader = importlib.machinery.SourceFileLoader("t3os_doctor", str(_path))
_spec = importlib.util.spec_from_loader("t3os_doctor", _loader)
doctor = importlib.util.module_from_spec(_spec)
_loader.exec_module(doctor)


class RunTests(unittest.TestCase):
    def test_a_timeout_of_a_command_that_cannot_be_killed_is_only_a_timeout(self):
        real, started = doctor.subprocess.Popen, []

        def popen(*args, **more):
            started.append(real(*args, **more))
            self.addCleanup(started[-1].wait, timeout=3)
            self.addCleanup(started[-1].kill)
            return started[-1]

        with mock.patch.object(doctor.os, "killpg", side_effect=PermissionError(1, "Operation not permitted")), \
                mock.patch.object(doctor.subprocess, "Popen", popen):
            before = time.monotonic()
            result = doctor.run(["sleep", "20"], timeout=0.1)
        self.assertEqual(result, (None, "", "timed out after 0.1s"))
        self.assertLess(time.monotonic() - before, 10)
        self.assertTrue(started[0].stdout.closed and started[0].stderr.closed)

class UnlockTests(unittest.TestCase):
    def test_an_unknown_encryption_state_is_not_a_clean_boot(self):
        for linux, reply in ((True, (None, "", "timeout")), (True, (0, "", "")), (True, (0, "crypt\n", "")),
                             (True, (1, "disk sda\n", "")), (False, (1, "", "error")), (False, (0, "unknown", ""))):
            with self.subTest(reply=reply), mock.patch.object(doctor, "run", return_value=reply):
                self.assertEqual(doctor.boot_unlock(mock.Mock(linux=linux))[0], doctor.WARN)

    def test_an_unreadable_mount_table_does_not_hide_a_second_disk_that_waits(self):
        box = mock.Mock(linux=True, home=Path("/home/user"), fs=lambda path: ("ext4", "/"))
        for other, expected in (("", doctor.WARN), ("crypt second\n", doctor.FAIL)):
            replies = [(0, "crypt first\n" + other, ""), (1, "", ""), (0, "/\n", "")]
            with mock.patch.object(doctor, "run", side_effect=replies), mock.patch.object(doctor, "read", return_value=""):
                self.assertEqual(doctor.boot_unlock(box)[0], expected)

    def test_only_a_disk_that_asks_at_boot_fails(self):
        box = mock.Mock(linux=True, home=Path("/home/user"), fs=lambda path: ("btrfs", "/home"))
        for crypttab, mounts, status in (
                ("", "/media/user/backup\n", doctor.OK),  # a backup drive that somebody opened
                ("", "\n/\n", doctor.FAIL),
                ("", "/home\n", doctor.FAIL),
                ("disk UUID=abc none luks", "/var\n", doctor.FAIL),
                ("disk UUID=abc", "", doctor.FAIL),
                ("disk UUID=abc none luks,noauto", "/mnt\n", doctor.OK),
                ("disk UUID=abc - nofail", "/mnt\n", doctor.OK),
                ("disk UUID=abc none nofail", "/home\n", doctor.FAIL),
                ("disk UUID=abc none noauto", "/srv\n", doctor.FAIL),  # fstab needs it
                ("disk UUID=abc /etc/keys/home#1.key luks", "/home\n", doctor.OK),
                ("disk UUID=abc none luks,tpm2-device=auto", "/\n", doctor.OK),
                ("other UUID=def none tpm2-device=auto\ndisk UUID=abc none luks", "/\n", doctor.FAIL),
                ("# disk UUID=abc none tpm2-device=auto", "/\n", doctor.FAIL)):
            def run(cmd):
                return 0, mounts if "MOUNTPOINTS" in cmd else "disk sda\npart sda1\ncrypt disk\nlvm vg-root\n", ""
            files = {"/etc/crypttab": crypttab, "/etc/fstab": "# /dev/x /mnt ext4 defaults 0 2\n/dev/mapper/disk /srv ext4 defaults 0 2\n"
                                                              "/dev/mapper/disk /mnt ext4 noauto 0 2\n"}
            with self.subTest(crypttab=crypttab, mounts=mounts), mock.patch.object(doctor, "run", side_effect=run), \
                    mock.patch.object(doctor, "read", side_effect=files.get):
                self.assertEqual(doctor.boot_unlock(box)[0], status)


class TimeTests(unittest.TestCase):
    def test_synchronization_is_independent_of_the_http_clock_offset(self):
        for rc, value, expected in ((0, "no\n", doctor.WARN), (0, "yes\n", doctor.OK),
                                    (0, "", doctor.SKIP), (None, "", doctor.SKIP)):
            with self.subTest(value=value), mock.patch.object(doctor, "run", return_value=(rc, value, "")) as run:
                self.assertEqual(doctor.boot_time_sync(None)[0], expected)
                run.assert_called_once_with(["timedatectl", "show", "-p", "NTPSynchronized", "--value"], timeout=3)

    def test_invalid_time_data_falls_back_to_next_source(self):
        good = "HTTP/2 200\ndate: Thu, 01 Jan 2026 00:00:00 GMT\n\nT3TIMING 0.1 0.3\n"
        bad_sources = (
            ("cached", good.replace("HTTP/2 200", "HTTP/2 200\nAge: 60")),
            ("duplicate", good.replace("HTTP/2 200", "HTTP/2 200\ndate: Thu, 01 Jan 2026 10:00:00 GMT")),
            ("malformed_date", "HTTP/2 200\ndate: not-a-date\n\nT3TIMING 0.1 0.3\n"),
            ("out_of_range_date", "HTTP/2 200\ndate: Thu, 99 Jan 2026 00:00:00 GMT\n\nT3TIMING 0.1 0.3\n"),
            ("naive_date", "HTTP/2 200\ndate: Thu, 01 Jan 2026 00:00:00\n\nT3TIMING 0.1 0.3\n"),
            ("malformed_timing", "HTTP/2 200\ndate: Thu, 01 Jan 2026 00:00:00 GMT\n\nT3TIMING 1.2.3 0.3\n"),
        )
        for name, bad in bad_sources:
            with self.subTest(case=name), \
                    mock.patch.object(doctor.time, "time", return_value=1767225600.3), \
                    mock.patch.object(doctor, "run", side_effect=[(0, bad, ""), (0, good, "")]) as run:
                self.assertEqual(doctor.boot_clock(None), (doctor.OK, "+0.0s"))
                self.assertEqual(run.call_count, 2)

        with mock.patch.object(doctor.time, "time", return_value=1767225600.3), \
                mock.patch.object(doctor, "run", side_effect=[(0, bad_sources[0][1], ""), (0, bad_sources[0][1], "")]):
            self.assertEqual(doctor.boot_clock(None), (doctor.WARN, "no time reference reachable"))


class DnsTests(unittest.TestCase):
    def test_resolved_dns_parser_tracks_section_and_resets(self):
        self.assertFalse(doctor.resolved_has_resilient_dns("[Resolve]\n#DNS=1.1.1.1\n"))
        self.assertFalse(doctor.resolved_has_resilient_dns("[Resolve]\nFallbackDNS=1.1.1.1\n"))
        self.assertFalse(doctor.resolved_has_resilient_dns("[Other]\nDNS=1.1.1.1\n"))
        self.assertFalse(doctor.resolved_has_resilient_dns("[Resolve]\nDNS=1.1.1.1\nDNS=\n"))
        self.assertTrue(doctor.resolved_has_resilient_dns("[Resolve]\nDNS=1.1.1.1 9.9.9.9\n"))

    def test_boot_dns_checks_resolution_and_t3os_global_dns(self):
        box = mock.Mock(linux=True, env={})
        with mock.patch.object(doctor, "run", side_effect=[(1, "", "err"), (1, "", "err")]):
            self.assertEqual(doctor.boot_dns(box)[0], doctor.WARN)
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp, "AGENTS.md")
            manifest.write_text("box")
            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "run", side_effect=[(0, "ok\n", ""), (0, "[Resolve]\nFallbackDNS=1.1.1.1\n", "")]):
                status, detail = doctor.boot_dns(box)
                self.assertEqual(status, doctor.WARN)
                self.assertIn("DNS=", detail)
            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "run", side_effect=[(0, "ok\n", ""), (0, "[Resolve]\nDNS=1.1.1.1\n", "")]):
                self.assertEqual(doctor.boot_dns(box), (doctor.OK, "github.com resolved"))

    def test_boot_wifi_checks_iwlmvm_and_mt7925e_power_settings(self):
        box = mock.Mock(linux=True)
        for files, expected_status, needle in (
            ({}, doctor.SKIP, "no iwlmvm"),
            ({"/sys/module/iwlmvm/parameters/power_scheme": "1\n"}, doctor.OK, "iwlmvm active"),
            ({"/sys/module/iwlmvm/parameters/power_scheme": "2\n"}, doctor.WARN, "options iwlmvm power_scheme=1"),
            ({"/sys/module/iwlmvm/parameters/power_scheme": "2\n",
              "/etc/modprobe.d/90-t3os-iwlwifi.conf": "options iwlmvm power_scheme=1\n"},
             doctor.WARN, "reboot to apply"),
            ({"/sys/module/mt7925e/parameters/disable_aspm": "Y\n"}, doctor.OK, "mt7925e ASPM off"),
            ({"/sys/module/mt7925e/parameters/disable_aspm": "N\n"}, doctor.WARN, "disable_aspm=N"),
        ):
            with self.subTest(files=files), mock.patch.object(doctor, "read", side_effect=lambda p, d="": files.get(str(p), d)):
                st, detail = doctor.boot_wifi(box)
                self.assertEqual(st, expected_status)
                self.assertIn(needle, detail)


class TailscaleTests(unittest.TestCase):
    def test_bad_status_or_expiry_never_reports_a_healthy_connection(self):
        box = self._box(linux=True)
        for value in (None, [], {"BackendState": "Running", "Self": [1]},
                      {"BackendState": "Running", "Self": {"DNSName": 42}},
                      {"BackendState": "Running", "Self": {"KeyExpiry": "unknown"}},
                      {"BackendState": "Running", "Self": {"KeyExpiry": 123}}):
            with self.subTest(value=value), mock.patch.object(box, "which", return_value="/usr/bin/tailscale"), \
                    mock.patch.object(doctor, "run", return_value=(0, json.dumps(value), "")):
                self.assertIn(doctor.boot_tailscale(box)[0], (doctor.WARN, doctor.FAIL))

    def test_fractional_expiry_and_offset_are_read_together(self):
        box = self._box(linux=True)
        reply = json.dumps({"BackendState": "Running", "Self": {"KeyExpiry": "2032-01-15T00:00:00.123456789+02:00"}})
        with mock.patch.object(box, "which", return_value="/usr/bin/tailscale"), \
                mock.patch.object(doctor, "run", return_value=(0, reply, "")), \
                mock.patch.object(doctor, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2032, 1, 1, tzinfo=timezone.utc)
            result, detail = doctor.boot_tailscale(box)
            self.assertEqual(result, doctor.FAIL)
            self.assertIn("13 days", detail)

    def _box(self, linux: bool, path: str = "") -> doctor.Box:
        box = object.__new__(doctor.Box)
        box.linux = linux
        box.path = path
        box.env = {"PATH": path} if path else {}
        return box

    def test_a_rejected_tag_has_a_way_to_join_without_the_tag(self):
        box = self._box(linux=True)
        reply = json.dumps({"BackendState": "NeedsLogin", "HaveNodeKey": False})
        with mock.patch.object(box, "which", return_value="/usr/bin/tailscale"), \
                mock.patch.object(doctor, "run", return_value=(1, reply, "")), mock.patch.object(Path, "exists", return_value=True):
            result, detail = doctor.boot_tailscale(box)
        self.assertEqual(result, doctor.FAIL)
        self.assertIn("--advertise-tags=", detail)

    def test_missing_tailscale_on_linux_does_not_probe_macos_app(self):
        missing = (None, "", "[Errno 2] No such file or directory: \x27/Applications/Tailscale.app/Contents/MacOS/Tailscale\x27")
        with mock.patch.object(doctor, "run", return_value=missing) as run:
            self.assertEqual(doctor.boot_tailscale(self._box(linux=True)), (doctor.FAIL, "tailscale not installed"))
            run.assert_not_called()

    def test_missing_tailscale_on_macos_uses_app_bundle_only_when_present(self):
        app = "/Applications/Tailscale.app/Contents/MacOS/Tailscale"
        missing = (None, "", f"[Errno 2] No such file or directory: {app!r}")
        with mock.patch.object(doctor.os.path, "isfile", return_value=False), \
                mock.patch.object(doctor, "run", return_value=missing) as run:
            self.assertEqual(doctor.boot_tailscale(self._box(linux=False)), (doctor.FAIL, "tailscale not installed"))
            run.assert_not_called()

        reply = json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.your-tailnet.ts.net."}})
        with mock.patch.object(doctor.os.path, "isfile", side_effect=lambda p: p == app), \
                mock.patch.object(doctor, "run", return_value=(0, reply, "")) as run:
            self.assertEqual(doctor.boot_tailscale(self._box(linux=False)), (doctor.OK, "box.your-tailnet.ts.net"))
            run.assert_called_once_with([os.path.realpath(app), "status", "--json"], env={})

    def test_tailscale_on_path_resolves_symlink(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real = base / "tailscale-real"
            real.write_text("#!/bin/sh\n")
            real.chmod(0o755)
            link = base / "tailscale"
            link.symlink_to(real)
            reply = json.dumps({"BackendState": "Running", "Self": {"DNSName": "host.your-tailnet.ts.net."}})
            with mock.patch.object(doctor, "run", return_value=(0, reply, "")) as run:
                self.assertEqual(doctor.boot_tailscale(self._box(linux=True, path=tmp)),
                                 (doctor.OK, "host.your-tailnet.ts.net"))
                run.assert_called_once_with([os.path.realpath(str(link)), "status", "--json"], env={"PATH": tmp})

    def test_tailscale_operator_mismatch_warns_without_leaking_username(self):
        class FakeUser:
            def __init__(self, pw_name, pw_uid):
                self.pw_name = pw_name
                self.pw_uid = pw_uid

        status_ok = json.dumps({"BackendState": "Running", "Self": {"DNSName": "box.your-tailnet.ts.net."}})
        status_exp = json.dumps({
            "BackendState": "Running",
            "Self": {"DNSName": "box.your-tailnet.ts.net.", "KeyExpiry": "2032-01-14T00:00:00Z"},
        })
        status_warn_exp = json.dumps({
            "BackendState": "Running",
            "Self": {"DNSName": "box.your-tailnet.ts.net.", "KeyExpiry": "2032-01-20T00:00:00Z"},
        })

        def check_with(status_json, prefs_reply, pw_name="tester", pw_uid=1000):
            box = self._box(linux=True)
            box.user = FakeUser(pw_name, pw_uid)
            def fake_run(cmd, env=None):
                if cmd[1:] == ["status", "--json"]:
                    return (0, status_json, "")
                if cmd[1:] == ["debug", "prefs"]:
                    return prefs_reply
                raise AssertionError(f"unexpected cmd: {cmd}")
            with mock.patch.object(box, "which", return_value="/usr/bin/tailscale"), \
                    mock.patch.object(doctor, "run", side_effect=fake_run):
                return doctor.boot_tailscale(box)

        self.assertEqual(check_with(status_ok, (0, json.dumps({"OperatorUser": "tester"}), "")),
                         (doctor.OK, "box.your-tailnet.ts.net"))
        level, detail = check_with(status_ok, (0, json.dumps({"OperatorUser": "wronguser"}), ""))
        self.assertEqual(level, doctor.WARN)
        self.assertIn("sudo tailscale set --operator=$USER", detail)
        self.assertNotIn("wronguser", detail)
        for val in ("", None):
            level, detail = check_with(status_ok, (0, json.dumps({"OperatorUser": val}), ""))
            self.assertEqual(level, doctor.WARN)
            self.assertIn("operator is not set", detail)
        self.assertEqual(check_with(status_ok, (0, json.dumps({"OperatorUser": "tester"}), ""), "root", 0),
                         (doctor.OK, "box.your-tailnet.ts.net"))
        self.assertEqual(check_with(status_ok, (1, "", "unsupported")),
                         (doctor.OK, "box.your-tailnet.ts.net"))
        with mock.patch.object(doctor, "datetime", wraps=datetime) as clock:
            clock.now.return_value = datetime(2032, 1, 1, tzinfo=timezone.utc)
            level, detail = check_with(status_exp, (0, json.dumps({"OperatorUser": "wronguser"}), ""))
            self.assertEqual(level, doctor.FAIL)
            self.assertIn("13 days", detail)
            self.assertIn("sudo tailscale set --operator=$USER", detail)
            level, detail = check_with(status_warn_exp, (0, json.dumps({"OperatorUser": "wronguser"}), ""))
            self.assertEqual(level, doctor.WARN)
            self.assertIn("19 days", detail)
            self.assertIn("sudo tailscale set --operator=$USER", detail)


class LidTests(unittest.TestCase):
    def test_a_lid_setting_with_a_hyphen_is_named(self):
        box = object.__new__(doctor.Box)
        box.linux, box.laptop = True, True
        for values, expected in (
                (("suspend-then-hibernate", "", "hybrid-sleep"),
                 (doctor.FAIL, "lid close does something: HandleLidSwitch=suspend-then-hibernate, "
                               "HandleLidSwitchDocked=hybrid-sleep")),
                (("ignore", "", "ignore"), (doctor.OK, "lid close ignored")),
                ((None, "ignore", "ignore"), (doctor.FAIL, "lid close does something: HandleLidSwitch=unknown"))):
            replies = [(1, "", "") if value is None else (0, f's "{value}"\n', "") for value in values]
            with self.subTest(values=values), mock.patch.object(doctor, "run", side_effect=replies):
                self.assertEqual(doctor.boot_lid(box), expected)


class VncTests(unittest.TestCase):
    def test_the_managed_screen_needs_a_password_even_when_listening(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "run") as run, \
                mock.patch.object(doctor, "MANIFEST", Path(tmp, "AGENTS.md")):
            box = object.__new__(doctor.Box)
            box.linux, box.home = True, Path(tmp)
            password = box.home / ".config/t3os/vncpasswd"
            run.return_value = (0, "LISTEN 0 5 127.0.0.1:5999 0.0.0.0:*", "")
            self.assertEqual(doctor.screen_vnc(box), (doctor.OK, "VNC on 5999"))  # other Linux host
            doctor.MANIFEST.touch()
            for state in ("missing", "empty"):
                with self.subTest(state=state):
                    if state == "empty":
                        password.parent.mkdir(parents=True)
                        password.touch()
                    status, detail = doctor.screen_vnc(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("stick/desktop.sh", detail)
            password.write_bytes(b"12345678")
            self.assertEqual(doctor.screen_vnc(box), (doctor.OK, "VNC on 5999"))

    def test_other_vnc_listeners_and_mac_screen_sharing_do_not_need_the_file(self):
        box = object.__new__(doctor.Box)
        with mock.patch.object(doctor, "run", return_value=(0, "LISTEN 0 5 127.0.0.1:5900 *:*", "")), \
                mock.patch.object(doctor, "MANIFEST", _path):
            box.linux = True
            self.assertEqual(doctor.screen_vnc(box), (doctor.OK, "VNC on 5900"))
            box.linux = False
            self.assertEqual(doctor.screen_vnc(box), (doctor.OK, "Screen Sharing on"))

    def test_t3os_does_not_warn_about_unrelated_listeners(self):
        box = object.__new__(doctor.Box)
        box.linux = True
        with mock.patch.object(doctor, "MANIFEST", _path), mock.patch.object(doctor, "run") as run:
            for port in (5900, 5910, 5951, 5984):  # 5984 is CouchDB
                with self.subTest(port=port):
                    run.return_value = (0, f"LISTEN 0 5 0.0.0.0:{port} 0.0.0.0:*\n", "")
                    self.assertEqual(doctor.screen_vnc(box)[0], doctor.OK)

    def test_t3os_warns_when_vnc_listens_outside_loopback(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "run") as run, \
                mock.patch.object(doctor, "MANIFEST", Path(tmp, "AGENTS.md")):
            box = object.__new__(doctor.Box)
            box.linux, box.home = True, Path(tmp)
            password = box.home / ".config/t3os/vncpasswd"
            password.parent.mkdir(parents=True)
            password.write_bytes(b"12345678")

            # Other Linux hosts may intentionally expose VNC on LAN.
            run.return_value = (0, "LISTEN 0 5 0.0.0.0:5999 0.0.0.0:*\n", "")
            self.assertEqual(doctor.screen_vnc(box), (doctor.OK, "VNC on 5999"))

            doctor.MANIFEST.touch()
            tailnet_ip = "100." + "64.0.1"
            for ss_out, expected in (
                ("LISTEN 0 5 127.0.0.1:5999 0.0.0.0:*\nLISTEN 0 5 [::1]:5999 [::]:*\n"
                 f"LISTEN 0 5 {tailnet_ip}%tailscale0:5999 0.0.0.0:*\n"
                 "LISTEN 0 5 [2001:db8::1]%tailscale0:5914 [::]:*\n"
                 "LISTEN 0 5 [2001:db8::1%tailscale0]:5915 [::]:*\n"
                 "LISTEN 0 5 127.0.0.1%lo:5911 0.0.0.0:*\nLISTEN 0 5 [::1]%lo:5912 [::]:*\n"
                 "LISTEN 0 5 [::ffff:127.0.0.1]:5913 [::]:*\n"
                 "LISTEN 0 5 0.0.0.0:22 0.0.0.0:*\nLISTEN 0 5 *:15999 *:*\n",
                 (doctor.OK, "VNC on 5911, 5912, 5913, 5914, 5915, 5999")),
                ("LISTEN 0 5 0.0.0.0:5999 0.0.0.0:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5999")),
                ("LISTEN 0 5 *:5984 *:*\nLISTEN 0 5 [::]:5950 [::]:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5950")),
                ("LISTEN 0 5 *:5911 *:*\nLISTEN 0 5 [::]:5999 [::]:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5911, 5999")),
                ("LISTEN 0 5 127.0.0.1:5999 0.0.0.0:*\nLISTEN 0 5 [::]:5999 [::]:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5999")),
                ("LISTEN 0 5 192.0.2.10:5911 0.0.0.0:*\nLISTEN 0 5 127.0.0.1:5999 0.0.0.0:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5911")),
                ("LISTEN 0 5 [::ffff:192.0.2.10]:5911 [::]:*\n",
                 (doctor.WARN, "VNC listens outside loopback and tailnet on 5911")),
            ):
                with self.subTest(ss_out=ss_out):
                    run.return_value = (0, ss_out, "")
                    self.assertEqual(doctor.screen_vnc(box), expected)

            # Both issues surface together when 5999 is exposed and has no password.
            password.unlink()
            run.return_value = (0, "LISTEN 0 5 0.0.0.0:5999 0.0.0.0:*\n", "")
            status, detail = doctor.screen_vnc(box)
            self.assertEqual(status, doctor.WARN)
            self.assertIn("outside loopback and tailnet on 5999", detail)
            self.assertIn("stick/desktop.sh", detail)

    def test_screen_agent_browser_verifies_cdp_json_and_blocks_external_exposure(self):
        import http.server
        import socket
        import threading

        box = mock.Mock(linux=True)
        # External exposure on Linux must FAIL immediately.
        with mock.patch.object(doctor, "run", return_value=(0, f"LISTEN 0 5 0.0.0.0:{doctor.CDP_PORT} 0.0.0.0:*\n", "")):
            status, detail = doctor.screen_agent_browser(box)
            self.assertEqual(status, doctor.FAIL)
            self.assertIn("outside loopback", detail)

        payload = {"data": {"Browser": "Chrome/159.0", "webSocketDebuggerUrl": "ws://127.0.0.1/devtools/browser/1"}}

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.end_headers()
                self.wfile.write(json.dumps(payload["data"]).encode())

            def log_message(self, *_):
                pass

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        self.addCleanup(srv.server_close)
        self.addCleanup(srv.shutdown)

        with mock.patch.object(doctor, "CDP_PORT", port), \
                mock.patch.object(doctor, "run", return_value=(0, f"LISTEN 0 5 127.0.0.1:{port} 0.0.0.0:*\n", "")):
            status, detail = doctor.screen_agent_browser(box)
            self.assertEqual(status, doctor.OK)
            self.assertIn("Chrome/159.0", detail)

            # Non-CDP JSON on the port warns instead of reporting OK.
            payload["data"] = {"ok": True}
            self.assertEqual(doctor.screen_agent_browser(box)[0], doctor.WARN)

        srv.shutdown()
        srv.server_close()
        with mock.patch.object(doctor, "CDP_PORT", port), \
                mock.patch.object(doctor, "run", return_value=(0, "", "")):
            status, detail = doctor.screen_agent_browser(box)
            self.assertEqual(status, doctor.WARN)
            self.assertIn("t3os browser start", detail)

        class ChunkedHandler(http.server.BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_GET(self):
                body = json.dumps({"Browser": "Chrome/160.0"}).encode()
                self.send_response(200)
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(f"{len(body):x}\r\n".encode() + body + b"\r\n0\r\n\r\n")

            def log_message(self, *_):
                pass

        csrv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), ChunkedHandler)
        cport = csrv.server_address[1]
        threading.Thread(target=csrv.serve_forever, daemon=True).start()
        self.addCleanup(csrv.server_close)
        self.addCleanup(csrv.shutdown)
        with mock.patch.object(doctor, "CDP_PORT", cport), \
                mock.patch.object(doctor, "run", return_value=(0, f"LISTEN 0 5 127.0.0.1:{cport} 0.0.0.0:*\n", "")):
            status, detail = doctor.screen_agent_browser(box)
            self.assertEqual(status, doctor.OK)
            self.assertIn("Chrome/160.0", detail)

        release_keepalive = threading.Event()
        keepalive_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        keepalive_sock.bind(("127.0.0.1", 0))
        keepalive_sock.listen(1)
        kport = keepalive_sock.getsockname()[1]

        def serve_keepalive():
            try:
                conn, _ = keepalive_sock.accept()
                with conn:
                    conn.recv(4096)
                    body = json.dumps({"Browser": "Chrome/161.0"}).encode()
                    conn.sendall(
                        f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n".encode()
                        + body
                    )
                    release_keepalive.wait(timeout=5)
            finally:
                keepalive_sock.close()

        kt = threading.Thread(target=serve_keepalive, daemon=True)
        kt.start()
        self.addCleanup(release_keepalive.set)
        with mock.patch.object(doctor, "CDP_PORT", kport), \
                mock.patch.object(doctor, "run", return_value=(0, f"LISTEN 0 5 127.0.0.1:{kport} 0.0.0.0:*\n", "")):
            status, detail = doctor.screen_agent_browser(box)
            self.assertEqual(status, doctor.OK)
            self.assertIn("Chrome/161.0", detail)
        release_keepalive.set()
        kt.join(timeout=5)

    def test_parse_http_date_and_run_parallel(self):
        dt = doctor.parse_http_date("Sat, 02 Jan 2027 11:55:00 GMT")
        self.assertEqual((dt.year, dt.month, dt.day, dt.hour, dt.minute, dt.second), (2027, 1, 2, 11, 55, 0))
        self.assertEqual(dt.utcoffset().total_seconds(), 0)
        dt2 = doctor.parse_http_date("Sat, 02 Jan 2027 11:55:00 +0000")
        self.assertEqual(dt2, dt)
        with self.assertRaises(ValueError):
            doctor.parse_http_date("not-a-date")

        self.assertEqual(doctor.run_parallel([], lambda x: x, 4), [])
        self.assertEqual(doctor.run_parallel([1, 2, 3, 4], lambda x: x * 10, 3), [10, 20, 30, 40])
        caught = doctor.run_parallel([1, 0, 2], lambda x: 10 // x, 2, catch=True)
        self.assertEqual((caught[0], caught[2]), ((True, 10), (True, 5)))
        self.assertFalse(caught[1][0])
        self.assertIsInstance(caught[1][1], ZeroDivisionError)
        with self.assertRaises(ZeroDivisionError):
            doctor.run_parallel([1, 0], lambda x: 10 // x, 2)

        for good in ("127.0.0.1", "[::1]", "::1", "[::ffff:127.0.0.1]", "127.0.0.2"):
            self.assertTrue(doctor.loopback_host(good), good)
        for bad in ("0.0.0.0", "::", "192.0.2.5", "not-an-ip"):
            self.assertFalse(doctor.loopback_host(bad), bad)

    def test_probe_starts_early_network_checks_before_box_init_finishes(self):
        import threading

        early_started = threading.Event()
        allow_box_finish = threading.Event()

        def fake_clock(_box):
            early_started.set()
            allow_box_finish.wait(timeout=2)
            return (doctor.OK, "+0.0s")

        def fake_version(_box):
            raise RuntimeError("boom")

        def fake_regular(_box):
            return (doctor.OK, "regular")

        class SlowBox:
            def __init__(self, plain=None):
                self.saw_early = early_started.wait(timeout=2)
                allow_box_finish.set()
                self.system = "Linux"
                self.linux = True
                self.user = mock.Mock(pw_name="agent")

        created_boxes = []

        def make_box(plain=None):
            b = SlowBox(plain=plain)
            created_boxes.append(b)
            return b

        checks = [
            ("boot", "clock", fake_clock),
            ("manifest", "version", fake_version),
            ("boot", "regular", fake_regular),
        ]
        with mock.patch.object(doctor, "CHECKS", checks), \
                mock.patch.object(doctor, "Box", side_effect=make_box), \
                mock.patch.object(doctor, "MANIFEST", Path("/nonexistent-manifest")):
            result = doctor.probe(plain={})
        self.assertTrue(created_boxes[0].saw_early)
        self.assertEqual(result["checks"]["boot.clock"], {"status": doctor.OK, "detail": "+0.0s"})
        self.assertEqual(result["checks"]["manifest.version"]["status"], doctor.FAIL)
        self.assertIn("check crashed", result["checks"]["manifest.version"]["detail"])
        self.assertEqual(result["checks"]["boot.regular"], {"status": doctor.OK, "detail": "regular"})


class OomTests(unittest.TestCase):
    def test_oomd_query_failure_warns_but_an_empty_journal_is_ok(self):
        with mock.patch.object(doctor, "run") as run:
            for rc in (None, 1):
                with self.subTest(rc=rc):
                    run.side_effect = [(1, "", ""), (0, "", ""), (rc, "", "unavailable")]
                    status, detail = doctor.jobs_oom(None)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("systemd-oomd journal unavailable", detail)
            run.side_effect = [(1, "", ""), (0, "", ""), (0, "", "")]
            self.assertEqual(doctor.jobs_oom(None), (doctor.OK, "no OOM kills in 30 days"))

    def test_a_task_blocked_in_io_wait_is_reported(self):
        kernel = "INFO: task jbd2/dm-0-8:512 blocked in I/O wait for more than 122 seconds.\n"
        def run(cmd, **kwargs):
            if "_TRANSPORT=kernel" not in cmd:
                return 0, "", ""
            # journalctl ignores case only when the pattern has no capital letter.
            pattern = cmd[cmd.index("--grep") + 1]
            self.assertEqual(pattern, pattern.lower())
            return (0, kernel, "") if re.search(pattern, kernel, re.I) else (1, "", "")
        with mock.patch.object(doctor, "run", side_effect=run):
            status, detail = doctor.jobs_oom(None)
        self.assertEqual(status, doctor.WARN)
        self.assertIn("jbd2/dm-0-8 blocked for over 122s", detail)

    def test_silent_nonzero_kernel_journal_lookup_warns_while_empty_success_is_ok(self):
        def fake_run(grep_reply, plain_reply, oomd_reply=(0, "", "")):
            def run(cmd, **kwargs):
                if "systemd-oomd" in cmd:
                    return oomd_reply
                if "--grep" in cmd:
                    return grep_reply
                return plain_reply
            return run

        for name, grep_reply, plain_reply, expected in (
            ("silent_rc1", (1, "", ""), (1, "", ""), doctor.WARN),
            ("silent_rc2", (2, "", ""), (0, "", ""), doctor.WARN),
            ("fallback_silent_rc1", (1, "", "Compiled without PCRE2"), (1, "", ""), doctor.WARN),
            ("empty_grep_success", (1, "", ""), (0, "", ""), doctor.OK),
            ("empty_fallback_success", (1, "", "Compiled without PCRE2"), (0, "", ""), doctor.OK),
        ):
            with self.subTest(case=name), mock.patch.object(doctor, "run", side_effect=fake_run(grep_reply, plain_reply)):
                status, detail = doctor.jobs_oom(None)
                self.assertEqual(status, expected, detail)
                if expected == doctor.WARN:
                    self.assertIn("kernel journal unavailable", detail)


class WatchdogTests(unittest.TestCase):
    def test_a_watchdog_that_systemd_wants_but_does_not_have_is_not_ok(self):
        for device, result, expected in (("/dev/watchdog0", "success", "watchdog 30s"), ("", "success", "no hardware watchdog found"),
                                         ("", "exec-condition", "delete /var/lib/t3os/watchdog-try")):
            answers = {"RuntimeWatchdogUSec": "30s", "WatchdogDevice": device, "Result": result}
            with self.subTest(expected), mock.patch.object(doctor, "read", return_value="10\n"), \
                    mock.patch.object(doctor, "run", side_effect=lambda cmd: (0, answers[cmd[3]] + "\n", "")):
                status, detail = doctor.boot_watchdog(None)
                self.assertEqual(status, doctor.OK if device else doctor.WARN)
                self.assertIn(expected, detail)


class OrphanTests(unittest.TestCase):
    def test_a_failed_process_scan_is_not_a_clean_result(self):
        for rc, err in ((None, "timed out after 10s"), (1, "ps failed")):
            with self.subTest(err=err), mock.patch.object(doctor, "run", return_value=(rc, "", err)):
                self.assertEqual(doctor.jobs_orphans(None), (doctor.WARN, "cannot read the process list"))

    def test_a_service_of_its_own_is_not_an_orphan(self):
        units = {"11": "app.slice/run-u5.service", "12": "app.slice/t3code.service", "13": "session-4.scope"}
        rows = ["10 1 9-00:00:00 /usr/lib/systemd/systemd --user", *(f"{pid} 10 2-00:00:00 node vite" for pid in units)]

        def orphans(*pids):
            cgroups = {f"/proc/{pid}/cgroup": f"0::/user.slice/{units[pid]}\n" for pid in pids}
            text = "\n".join([rows[0], *(row for row in rows[1:] if row.split()[0] in pids)])
            with mock.patch.object(doctor, "run", return_value=(0, text, "")), \
                    mock.patch.object(doctor, "read", side_effect=lambda path: cgroups[path]):
                return doctor.jobs_orphans(None)
        self.assertEqual(orphans("11")[0], doctor.OK)
        self.assertEqual(orphans("11", "12", "13"), (doctor.WARN, "2 orphan dev servers, oldest 2 days"))

    def test_a_tmux_or_screen_session_with_a_dev_server_is_not_an_orphan(self):
        for args, status in (("tmux new-session -d -s web pnpm dev", doctor.OK),
                             ("/usr/bin/tmux -L work new -d python3 -m http.server", doctor.OK),
                             ("SCREEN -dmS web pnpm dev", doctor.OK),
                             ("node /srv/tmux vite", doctor.WARN)):
            with self.subTest(args=args), \
                    mock.patch.object(doctor, "run", return_value=(0, f"13 1 2-00:00:00 {args}\n", "")), \
                    mock.patch.object(doctor, "read", return_value="0::/user.slice/session-4.scope\n"):
                self.assertEqual(doctor.jobs_orphans(None)[0], status)

    def test_a_program_that_only_reads_a_vite_log_is_not_a_dev_server(self):
        for args, status in (("tail -f /tmp/build.log", doctor.OK), ("tail -f /tmp/vite.log", doctor.OK),
                             ("node /srv/vite-app/worker.js", doctor.OK), ("node /srv/.bin/vitest", doctor.OK),
                             ("node /srv/my-vite", doctor.OK), ("npm exec vite@latest", doctor.WARN),
                             ("node /srv/vite/bin/vite.js --host", doctor.WARN), ("vite --port 1", doctor.WARN),
                             ("node vite", doctor.WARN), ("pnpm dev", doctor.WARN),
                             ("python3 -m http.server", doctor.WARN)):
            with self.subTest(args=args):
                row = f"13 1 2-00:00:00 {args}\n"
                with mock.patch.object(doctor, "run", return_value=(0, row, "")), \
                        mock.patch.object(doctor, "read", return_value="0::/user.slice/session-4.scope\n"):
                    self.assertEqual(doctor.jobs_orphans(None)[0], status)

    def test_the_folder_of_vite_plus_does_not_make_a_program_a_dev_server(self):
        home = "/home/tester/.local/share/vite-plus"
        node, pnpm = f"{home}/js_runtime/node/26.15.1/bin/node", f"{home}/package_manager/pnpm/12.31.0/pnpm/bin/pnpm.native"
        for args, status in ((f"{node} bot.js", doctor.OK), (f"{pnpm} start", doctor.OK),
                             (f"{node} bot.js /dev/ttyUSB0", doctor.OK), (f"{node} bot.js dev-tool", doctor.OK),
                             (f"tail -f {home}/logs/build.log dev", doctor.OK), (f"{pnpm} run dev:web", doctor.WARN),
                             (f"{pnpm} --filter web dev", doctor.WARN), (f"{pnpm} -r run dev", doctor.WARN),
                             (f"{node} /srv/app/node_modules/.bin/vite", doctor.WARN),
                             (f"{node} /srv/app/node_modules/vite-plus/dist/bin.js dev", doctor.WARN),
                             (f"{pnpm} dev", doctor.WARN),
                             (f"node {home}/package_manager/pnpm/10.20.0/pnpm/bin/pnpm.cjs dev", doctor.WARN),
                             (f"node {home}/package_manager/yarn/1.22.22/yarn/bin/yarn.js dev", doctor.WARN),
                             (f"{node} /srv/app/node_modules/astro/bin/astro.mjs dev --json", doctor.WARN)):
            with self.subTest(args=args), \
                    mock.patch.object(doctor, "run", return_value=(0, f"13 1 2-00:00:00 {args}\n", "")), \
                    mock.patch.object(doctor, "read", return_value="0::/user.slice/session-4.scope\n"):
                self.assertEqual(doctor.jobs_orphans(None)[0], status)


class DiskMountTests(unittest.TestCase):
    def test_device_and_bind_must_match_their_mountpoints(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp, "user")
            home.mkdir()
            (home / "AGENTS.md").touch()
            box = mock.Mock(home=home, t3=home / ".t3", linux=True)
            bind = f"{home}/.t3/userdata"
            files = {"/etc/fstab": "/dev/vg/home /home xfs nofail 0 0\n"
                                   f"/var/lib/t3/userdata {bind} none bind,nofail 0 0\n",
                     "/proc/self/mountinfo": f"1 0 1:1 / /home rw - xfs /dev/dm-1 rw\n2 1 1:2 /userdata {bind} rw - xfs /dev/dm-2 rw\n"}

            def findmnt(cmd):
                matches = (cmd[cmd.index("--source") + 1], cmd[cmd.index("--mountpoint") + 1]) == (dev, "/home")
                return (0, fsroot, "") if matches else (1, "", "")

            fsroot = "/\n"
            for dev, correct_bind, expected in (("/dev/vg/home", True, doctor.OK), ("/dev/wrong", True, doctor.FAIL),
                                                ("/dev/vg/home", False, doctor.FAIL)):
                with self.subTest(dev=dev, bind=correct_bind), mock.patch.object(doctor, "MANIFEST", home / "AGENTS.md"), \
                        mock.patch.object(doctor, "read", side_effect=files.get), \
                        mock.patch.object(doctor, "run", side_effect=findmnt), \
                        mock.patch.object(doctor.os.path, "samefile", return_value=correct_bind) as same, \
                        mock.patch.object(doctor.shutil, "disk_usage", return_value=mock.Mock(total=100, free=80)):
                    status, detail = doctor.limits_disk(box)
                    self.assertEqual(status, expected, detail)
                    if dev == "/dev/vg/home":
                        same.assert_called_with("/var/lib/t3/userdata", bind)
            files["/etc/fstab"] = "/dev/vg/home /home btrfs subvol=@home 0 0\n"
            with mock.patch.object(doctor, "MANIFEST", home / "AGENTS.md"), \
                    mock.patch.object(doctor, "read", side_effect=files.get), \
                    mock.patch.object(doctor, "run", side_effect=findmnt), \
                    mock.patch.object(doctor.shutil, "disk_usage", return_value=mock.Mock(total=100, free=80)):
                for fsroot, expected in (("/@home", doctor.OK), ("/@root", doctor.FAIL)):
                    self.assertEqual(doctor.limits_disk(box)[0], expected)


    def test_failed_filesystem_query_for_tmp_warns_instead_of_ok(self):
        box = object.__new__(doctor.Box)
        box.linux = True
        with tempfile.TemporaryDirectory() as empty_tmp, mock.patch.object(doctor, "TMP_DIR", Path(empty_tmp)):
            for reply in ((1, "", "findmnt failed"), (None, "", "missing"), (0, "", ""), (1, "ext4 /tmp\n", "err")):
                with self.subTest(reply=reply), mock.patch.object(doctor, "run", return_value=reply):
                    status, detail = doctor.limits_tmp(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertNotEqual(detail, "?")
            with mock.patch.object(doctor, "run", return_value=(0, "ext4 /tmp\n", "")):
                self.assertEqual(doctor.limits_tmp(box), (doctor.OK, "ext4"))

    def test_limits_tmp_warns_on_bloated_tmp(self):
        box = object.__new__(doctor.Box)
        box.linux = True
        with tempfile.TemporaryDirectory() as tmp_dir:
            root = Path(tmp_dir)
            (root / "secret-proj-big.bin").write_bytes(b"x" * 2048)
            with mock.patch.object(doctor, "TMP_DIR", root), \
                    mock.patch.object(doctor, "run", return_value=(0, "ext4 /tmp\n", "")):
                with mock.patch.object(doctor, "TMP_WARN_BYTES", 1024):
                    status, detail = doctor.limits_tmp(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("outside t3os clean prefixes", detail)
                    self.assertNotIn("secret-proj", detail)
                with mock.patch.object(doctor, "TMP_WARN_BYTES", 10**9), \
                        mock.patch.object(doctor, "TMP_WARN_ENTRIES", 1):
                    status, detail = doctor.limits_tmp(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("1 entries", detail)
                    self.assertNotIn("0 B", detail)
                (root / "com.google.Chrome.abc123").mkdir()
                with mock.patch.object(doctor, "TMP_WARN_BYTES", 1024):
                    status, detail = doctor.limits_tmp(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("1 browser/test scratch, 1 other", detail)
                    self.assertIn("run: t3os clean or inspect /tmp", detail)
                (root / "secret-proj-big.bin").unlink()
                (root / "com.google.Chrome.abc123/blob").write_bytes(b"z" * 2048)
                with mock.patch.object(doctor, "TMP_WARN_BYTES", 1024):
                    status, detail = doctor.limits_tmp(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("run: t3os clean", detail)
                    self.assertNotIn("other", detail)
            (root / "sub").mkdir()
            (root / "sub/file.bin").write_bytes(b"y" * 16)
            with mock.patch.object(doctor, "TMP_DIR", root), \
                    mock.patch.object(doctor, "run", return_value=(0, "ext4 /tmp\n", "")), \
                    mock.patch.object(doctor.time, "monotonic", side_effect=[0.0, 5.0]):
                status, detail = doctor.limits_tmp(box)
                self.assertEqual(status, doctor.WARN)
                self.assertIn("timed out", detail)
            with mock.patch.object(doctor, "TMP_WARN_ENTRIES", 2):
                real_scandir = doctor.os.scandir
                stat_calls = []

                class CountingEntry:
                    def __init__(self, inner):
                        self._inner = inner
                        self.name = inner.name
                        self.path = inner.path

                    def stat(self, *args, **kwargs):
                        stat_calls.append(self.name)
                        return self._inner.stat(*args, **kwargs)

                class CountingScandir:
                    def __init__(self, path):
                        self._cm = real_scandir(path)

                    def __enter__(self):
                        return (CountingEntry(e) for e in self._cm.__enter__())

                    def __exit__(self, *args):
                        return self._cm.__exit__(*args)

                with mock.patch.object(doctor.os, "scandir", CountingScandir):
                    entries, cleanable, total, hit_limit, timed_out = doctor.tmp_usage(root)
                self.assertGreaterEqual(entries, 2)
                self.assertEqual((cleanable, total, hit_limit, timed_out), (1, 0, False, False))
                self.assertEqual(stat_calls, [])
        for sample in ("pymp-abc", "miniflare-123", "tsx-1000", "v8-compile-cache-1000", "t3os-npm-cache-99"):
            self.assertTrue(doctor.is_cleanable_tmp_entry(sample), sample)


class GitPackTests(unittest.TestCase):
    def test_a_pack_renamed_during_the_scan_does_not_hide_other_packs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "CODE_ROOTS", ("code",)):
            box = mock.Mock(home=Path(tmp))
            packs = box.home / "code/project/.git/objects/pack"
            packs.mkdir(parents=True)
            files = [packs / f"tmp_pack_{name}" for name in ("one", "gone", "two")]
            files[0].touch()
            files[2].touch()
            with mock.patch.object(Path, "glob", return_value=files):
                self.assertEqual(doctor.limits_git_tmp_packs(box), (doctor.OK, "2 leftover packs"))


class ShellTests(unittest.TestCase):
    def test_node_on_the_path_can_fail_to_start(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = object.__new__(doctor.Box)
            box.home, box.path, box.env = Path(tmp), tmp, {"PATH": tmp}
            node = box.home / "node"
            node.write_text("#!/bin/sh\necho 'no runtime selected'\nexit 1\n")
            node.chmod(0o755)
            self.assertEqual(doctor.shell_node(box), (doctor.FAIL, "node --version failed"))

            node.write_text("#!/bin/sh\necho v22.0.0\n")
            self.assertEqual(doctor.shell_node(box), (doctor.OK, "v22.0.0"))


    def test_shell_service_path_checks_dropin_and_live_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            manifest = home / "AGENTS.md"
            dropin = home / "99-t3os-path.conf"
            vite_bin = home / ".local/share/vite-plus/bin"
            vite_bin.mkdir(parents=True)
            box = mock.Mock(home=home, env={}, t3_env=[], label=lambda p: str(p).replace(str(home), "~"))
            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "PATH_ENV_DROPIN", dropin):
                self.assertEqual(doctor.shell_service_path(box)[0], doctor.SKIP)
                manifest.write_text("# t3os\n")
                with mock.patch.object(doctor, "run", return_value=(0, "PATH=/usr/bin:/bin\n", "")):
                    status, detail = doctor.shell_service_path(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("drop-in missing", detail)
                    self.assertIn("~/.local/bin", detail)
                    self.assertIn("~/.local/share/vite-plus/bin", detail)
                dropin.write_text("PATH=${HOME}/.local/bin:${PATH}\n")
                # Failed systemctl query must warn, never return OK.
                for bad_rc in (1, None):
                    with mock.patch.object(doctor, "run", return_value=(bad_rc, "", "dbus error")):
                        status, detail = doctor.shell_service_path(box)
                        self.assertEqual(status, doctor.WARN)
                        self.assertIn("cannot read systemd --user environment", detail)
                # Having only ~/.local/bin still warns when installed vite-plus/bin is missing.
                with mock.patch.object(doctor, "run", return_value=(0, f"PATH={home}/.local/bin:/usr/bin\n", "")):
                    status, detail = doctor.shell_service_path(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("~/.local/share/vite-plus/bin", detail)
                full_path = f"{home}/.local/bin:{vite_bin}:/usr/bin"
                box.t3_env = ["PATH=/usr/bin:/bin"]
                with mock.patch.object(doctor, "run", return_value=(0, f"PATH={full_path}\n", "")):
                    status, detail = doctor.shell_service_path(box)
                    self.assertEqual(status, doctor.WARN)
                    self.assertIn("restart t3code.service", detail)
                box.t3_env = [f"PATH={full_path}"]
                with mock.patch.object(doctor, "run", return_value=(0, f"PATH={full_path}\n", "")):
                    self.assertEqual(doctor.shell_service_path(box)[0], doctor.OK)
                # Quoted PATH values from systemd (e.g. directories with spaces) must be unquoted cleanly.
                for quoted in (
                    f'PATH="{home}/my tools:{full_path}"\n',
                    f"PATH='{home}/my tools:{full_path}'\n",
                    f"PATH=$'{home}/my\\'s tools:{full_path}'\n",
                ):
                    with self.subTest(quoted=quoted), \
                            mock.patch.object(doctor, "run", return_value=(0, quoted, "")):
                        self.assertEqual(doctor.shell_service_path(box)[0], doctor.OK)
                for bad_quoted in ('PATH="/unclosed\n', "PATH=$'\\x1'\n", "PATH=$'\\xZZ'\n", "PATH=$'\\u12'\n"):
                    with self.subTest(bad_quoted=bad_quoted), \
                            mock.patch.object(doctor, "run", return_value=(0, bad_quoted, "")):
                        status, detail = doctor.shell_service_path(box)
                        self.assertEqual(status, doctor.WARN)
                        self.assertIn("cannot parse", detail)


class ScreenControlTests(unittest.TestCase):
    def test_mac_needs_at_least_one_approved_app(self):
        for data, expected in (([], doctor.WARN), (None, doctor.WARN), ([""], doctor.WARN), (["app.id"], doctor.OK)):
            with mock.patch.object(doctor, "read", return_value=json.dumps({"approvedBundleIdentifiers": data})):
                self.assertEqual(doctor.screen_control(mock.Mock(linux=False))[0], expected)

    def test_older_headless_shell_does_not_hide_the_newer_browser(self):
        with tempfile.TemporaryDirectory() as tmp:
            box = mock.Mock(home=Path(tmp), env={}, linux=True)
            box.which.return_value = None
            cache = box.home / ".cache/ms-playwright"
            for name in ("chromium_headless_shell-100/chrome-headless-shell-linux64/chrome-headless-shell",
                         "chromium-101/chrome-linux64/chrome"):
                exe = cache / name
                exe.parent.mkdir(parents=True)
                exe.touch(mode=0o755)
            with mock.patch.object(doctor, "browser_click", side_effect=lambda cmd, env: "failed" if cmd[0] == str(exe) else ""):
                status, detail = doctor.screen_browser(box)
                self.assertEqual(status, doctor.FAIL)
                self.assertIn("101", detail)

    def test_a_degraded_user_manager_is_visible_in_the_summary(self):
        box = mock.Mock(user=mock.Mock(pw_name="sam"), env={})
        with mock.patch.object(Path, "exists", return_value=True), \
                mock.patch.object(doctor, "run", return_value=(1, "degraded\n", "")):
            status, detail = doctor.jobs_user_services(box)
        self.assertEqual(status, doctor.WARN)
        self.assertIn("degraded", detail)
        failed_out = "a.service loaded failed failed A\nb.service loaded failed failed B\nc.service loaded failed failed C\nd.service loaded failed failed D\n"
        with mock.patch.object(Path, "exists", return_value=True), \
                mock.patch.object(doctor, "run", side_effect=[(1, "degraded\n", ""), (0, failed_out, "")]):
            status, detail = doctor.jobs_user_services(box)
        self.assertEqual(status, doctor.WARN)
        self.assertEqual(detail, "user manager degraded (failed: a.service, b.service, c.service (+1 more))")

    def test_tools_python_single_probe_reports_missing_modules_and_failures(self):
        box = mock.Mock(env={})
        box.which.return_value = None
        self.assertEqual(doctor.tools_python(box), (doctor.FAIL, "no python3"))
        box.which.return_value = "/usr/bin/python3"
        for reply, expected in (
            ((0, "[]\n", ""), (doctor.OK, "pip and venv")),
            ((0, '["pip"]\n', ""), (doctor.WARN, "python3 has no pip")),
            ((0, '["pip", "venv"]\n', ""), (doctor.WARN, "python3 has no pip or venv")),
            ((1, "", "boom"), (doctor.WARN, "python3 failed to check pip and venv")),
            ((0, "not-json", ""), (doctor.WARN, "python3 failed to check pip and venv")),
        ):
            with self.subTest(reply=reply), mock.patch.object(doctor, "run", return_value=reply):
                self.assertEqual(doctor.tools_python(box), expected)
        with tempfile.TemporaryDirectory() as tmp:
            pkg = Path(tmp) / "pip"
            pkg.mkdir()
            (pkg / "__init__.py").write_text("")
            real_box = mock.Mock(env={**os.environ, "PYTHONPATH": tmp})
            real_box.which.return_value = sys.executable
            level, detail = doctor.tools_python(real_box)
            self.assertEqual(level, doctor.WARN)
            self.assertIn("pip", detail)

    def test_connect_tunnel_fast_path_and_doctor_cli_parser(self):
        self.assertEqual(doctor.parse_cli([]), (False, False, False, []))
        self.assertEqual(doctor.parse_cli(["--json", "box1", "box2"]), (True, False, False, ["box1", "box2"]))
        self.assertEqual(doctor.parse_cli(["--share"]), (False, True, False, []))
        self.assertEqual(doctor.parse_cli(["--probe"]), (False, False, True, []))
        self.assertEqual(doctor.parse_cli(["--", "--weird-host"]), (False, False, False, ["--weird-host"]))
        with tempfile.TemporaryDirectory() as tmp:
            t3_dir = Path(tmp) / ".t3"
            (t3_dir / "userdata/logs").mkdir(parents=True)
            log = t3_dir / "userdata/logs/boot-service.log"
            log.write_text("T3 Connect is reachable from other devices\n")
            rt = t3_dir / "userdata/server-runtime.json"
            rt.write_text(json.dumps({
                "pid": os.getpid(),
                "connectTunnel": {"pid": os.getpid(), "hostname": "box.t3.codes", "unreachable": False},
            }))
            box = object.__new__(doctor.Box)
            box.t3 = t3_dir
            box.env = {}
            manifest = Path(tmp) / "AGENTS.md"
            manifest.write_text("# box\n")
            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "connect_tunnel_live", return_value=True), \
                    mock.patch.object(doctor, "run", side_effect=AssertionError("t3 status should be skipped")):
                self.assertEqual(doctor.jobs_t3_connect_log(box), (doctor.OK, "last logged T3 Connect state was reachable"))
            rt.write_text(json.dumps({"pid": os.getpid(), "connectTunnel": None}))
            self.assertFalse(doctor.connect_tunnel_live(t3_dir))
            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "run", return_value=(0, json.dumps({"connect": {"enabled": False}}), "")) as run_mock:
                self.assertEqual(doctor.jobs_t3_connect_log(box), (doctor.SKIP, "T3 Connect off"))
                run_mock.assert_called_once()
        env = doctor.shell_env([sys.executable, "-c", "import sys; sys.stdout.buffer.write(b'noise\\x00T3ENV\\x00A=1\\x00B=2=3\\x00')"])
        self.assertEqual(env, {"A": "1", "B": "2=3"})
        with tempfile.TemporaryDirectory() as tmp:
            (Path(tmp) / "json.py").write_text("raise RuntimeError('shadowed')\n")
            prev = os.getcwd()
            seen_cwd = []

            def fake_probe(plain=None):
                seen_cwd.append(os.getcwd())
                rc, _, _ = doctor.run([sys.executable, "-c", "import json"])
                self.assertEqual(rc, 0)
                return {"hostname": "box", "os": "Linux 6", "user": "u", "checks": {"boot.ok": {"status": doctor.OK, "detail": ""}}}

            os.chdir(tmp)
            try:
                with mock.patch.object(doctor.platform, "system", return_value="Linux"), \
                        mock.patch.object(doctor, "local_plain_env", return_value={"PATH": "/usr/bin:/bin"}), \
                        mock.patch.object(doctor, "probe", side_effect=fake_probe), \
                        mock.patch.object(doctor.sys, "argv", ["t3os-doctor", "--json"]), \
                        mock.patch("builtins.print"):
                    self.assertEqual(doctor.main(), 0)
                self.assertEqual(os.path.realpath(os.getcwd()), os.path.realpath(tmp))
            finally:
                os.chdir(prev)
            self.assertEqual(seen_cwd, ["/"])

    def test_t3os_needs_the_commands_the_desktop_server_runs(self):
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "MANIFEST", Path(tmp, "AGENTS.md")):
            box = object.__new__(doctor.Box)
            box.linux, box.path = True, tmp
            for name in ("ydotool", "scrot"):
                Path(tmp, name).symlink_to(sys.executable)
            self.assertEqual(doctor.screen_control(box), (doctor.OK, ""))  # other Linux host

            doctor.MANIFEST.touch()
            self.assertEqual(doctor.screen_control(box), (doctor.WARN, "missing xdotool, import"))
            Path(tmp, "xdotool").symlink_to(sys.executable)
            self.assertEqual(doctor.screen_control(box), (doctor.WARN, "missing import"))
            Path(tmp, "import").symlink_to(sys.executable)
            self.assertEqual(doctor.screen_control(box), (doctor.OK, ""))
            Path(tmp, "xdotool").unlink()
            self.assertEqual(doctor.screen_control(box), (doctor.WARN, "missing xdotool"))


class DesktopMcpTests(unittest.TestCase):
    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_codex_settings_are_checked_even_when_claude_works(self):
        script = "/usr/local/lib/t3os/desktop_mcp.py"
        settings = ('[mcp_servers.desktop]\ndefault_tools_approval_mode="approve"\n'
                    f'command = "/usr/bin/python3"\nargs = ["{script}"]\n')
        box = object.__new__(doctor.Box)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "mcp_tools") as probe:
            probe.return_value = (["screenshot"], "")
            box.home, box.env = Path(tmp), {}
            server = {"command": "/usr/bin/python3", "args": [script]}
            (box.home / ".claude.json").write_text(json.dumps({"mcpServers": {"desktop": server}}))
            (box.home / ".codex").mkdir()
            for text, status, detail, started in (
                (settings, doctor.OK, "Claude Code and Codex", 1),
                (settings.replace("[mcp_servers.desktop]", '[mcp_servers . "desktop"]'), doctor.OK, "Claude Code and Codex", 1),
                (settings.replace("default_tools_approval_mode", '"default_tools_approval_mode"'), doctor.OK, "Claude Code and Codex", 1),
                (settings.replace("/usr/bin/", ""), doctor.FAIL, "Codex must start", 1),
                (settings.replace("default_", "  default_").replace('["', '["-u", "'), doctor.OK, "Claude Code and Codex", 2),
                ("", doctor.FAIL, "not set up in Codex", 1),
                (settings.replace("default_", "# default_"), doctor.FAIL, "Codex asks", 1),
                (settings + "enabled = false\n", doctor.FAIL, "disabled in Codex", 1),
                (settings + "enabled = \n", doctor.FAIL, "Codex cannot read", 1),
                (settings + settings, doctor.FAIL, "Codex cannot read", 1),
                (settings.replace("[mcp", "  [mcp"), doctor.OK, "Claude Code and Codex", 1),
                (settings.replace('"approve"', "'approve'"), doctor.OK, "Claude Code and Codex", 1),
                (settings.replace("default_", "# default_") + '  [mcp_servers.other]\n  default_tools_approval_mode = "approve"\n',
                 doctor.FAIL, "Codex asks", 1),
                (settings.replace(f'["{script}"]', "[1]"), doctor.FAIL, "Codex must start", 1),
                (settings.replace(f'["{script}"]', f'"{script}"'), doctor.FAIL, "Codex must start", 1),
                (settings.replace("/usr/bin/", "/tmp/"), doctor.FAIL, "Codex must start", 1),
                (settings.replace(script, "/other.py"), doctor.FAIL, "Codex must start", 1),
                (settings.replace("python3", "touch"), doctor.FAIL, "Codex must start", 1),
            ):
                with self.subTest(text=text):
                    (box.home / ".codex/config.toml").write_text(text)
                    probe.reset_mock()
                    result = doctor.screen_desktop_mcp(box)
                    self.assertEqual(result[0], status)
                    self.assertIn(detail, result[1])
                    self.assertEqual(probe.call_count, started)

    def test_claude_settings_must_also_match_the_desktop_server_allowlist(self):
        script = "/usr/local/lib/t3os/desktop_mcp.py"
        box = object.__new__(doctor.Box)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "mcp_tools", return_value=(["screenshot"], "")) as probe:
            box.home, box.env = Path(tmp), {}
            (box.home / ".codex").mkdir()
            (box.home / ".codex/config.toml").write_text("")
            for payload, detail, started in (
                ({"mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": ["-u", script]}}}, "not set up in Codex", 1),
                ({"mcpServers": {"desktop": {"command": "/usr/bin/touch", "args": ["/tmp/x"]}}}, "Claude Code must start", 0),
                ({"mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": ["/other.py"]}}}, "Claude Code must start", 0),
                ({"mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": [1]}}}, "Claude Code must start", 0),
                ({"mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": script}}}, "Claude Code must start", 0),
                ({"mcpServers": {"desktop": {"command": "/usr/bin/python3 -u", "args": [script]}}}, "Claude Code must start", 0),
                ({"mcpServers": {"desktop": "broken"}}, "Claude Code must start", 0),
                ([], "not set up in Claude Code", 0),
            ):
                with self.subTest(payload=payload):
                    (box.home / ".claude.json").write_text(json.dumps(payload))
                    probe.reset_mock()
                    status, message = doctor.screen_desktop_mcp(box)
                    self.assertEqual(status, doctor.FAIL)
                    self.assertIn(detail, message)
                    self.assertEqual(probe.call_count, started)

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib")
    def test_matching_unallowed_commands_in_claude_and_codex_are_both_rejected(self):
        box = object.__new__(doctor.Box)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "mcp_tools") as probe:
            box.home, box.env = Path(tmp), {}
            (box.home / ".claude.json").write_text(json.dumps(
                {"mcpServers": {"desktop": {"command": "/usr/bin/touch", "args": ["/tmp/x"]}}}))
            (box.home / ".codex").mkdir()
            (box.home / ".codex/config.toml").write_text(
                '[mcp_servers.desktop]\ndefault_tools_approval_mode = "approve"\n'
                'command = "/usr/bin/touch"\nargs = ["/tmp/x"]\n')
            status, message = doctor.screen_desktop_mcp(box)
            self.assertEqual(status, doctor.FAIL)
            self.assertIn("Claude Code must start", message)
            self.assertIn("Codex must start", message)
            self.assertEqual(probe.call_count, 0)

    def test_example_desktop_header_in_multiline_codex_instructions_is_ignored(self):
        script = "/usr/local/lib/t3os/desktop_mcp.py"
        real = ('[mcp_servers.desktop]\ndefault_tools_approval_mode = "approve"\n'
                f'command = "/usr/bin/python3"\nargs = ["{script}"]\n')
        box = object.__new__(doctor.Box)
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "mcp_tools", return_value=(["screenshot"], "")):
            box.home, box.env = Path(tmp), {}
            server = {"command": "/usr/bin/python3", "args": [script]}
            (box.home / ".claude.json").write_text(json.dumps({"mcpServers": {"desktop": server}}))
            (box.home / ".codex").mkdir()
            for quote in ('"""', "'''"):
                example = f'developer_instructions = {quote}\n[mcp_servers.desktop]\ncommand = "echo"\n{quote}\n'
                with self.subTest(quote=quote, has_real=False):
                    (box.home / ".codex/config.toml").write_text(example)
                    self.assertEqual(doctor.screen_desktop_mcp(box), (doctor.FAIL, "not set up in Codex"))
                with self.subTest(quote=quote, has_real=True):
                    (box.home / ".codex/config.toml").write_text(example + "\n" + real)
                    self.assertEqual(doctor.screen_desktop_mcp(box), (doctor.OK, "Claude Code and Codex"))


    def test_mcp_tools_rejects_failed_initialize_or_nonzero_exit_despite_tools_list(self):
        init_ok = json.dumps({"jsonrpc": "2.0", "id": 0, "result": {"protocolVersion": "2025-06-18"}})
        init_err = json.dumps({"jsonrpc": "2.0", "id": 0, "error": {"code": -32600, "message": "unsupported protocol"}})
        tools_ok = json.dumps({"jsonrpc": "2.0", "id": 1, "result": {"tools": [{"name": "screenshot"}]}})
        tools_err = json.dumps({"jsonrpc": "2.0", "id": 1, "error": {"code": -32000, "message": "tools failed"}})

        for name, rc, stdout, stderr, expected_tools, expected_err in (
            ("valid", 0, f"{init_ok}\n{tools_ok}\n", "", ["screenshot"], ""),
            ("init_error", 0, f"{init_err}\n{tools_ok}\n", "", [], "unsupported protocol"),
            ("missing_init", 0, f"{tools_ok}\n", "", [], "initialize"),
            ("bad_init", 0, '{"id":0,"result":{}}\n' + tools_ok, "", [], "initialize"),
            ("bad_tools", 0, init_ok + '\n{"id":1,"result":{"tools":[null]}}', "", [], "tools/list"),
            ("nonzero_exit", 1, f"{init_ok}\n{tools_ok}\n", "crashed on shutdown\n", [], "crashed on shutdown"),
            ("nonzero_exit_no_stderr", 2, f"{init_ok}\n{tools_ok}\n", "", [], "exit 2"),
            ("tools_error", 0, f"{init_ok}\n{tools_err}\n", "", [], "tools failed"),
        ):
            proc = subprocess.CompletedProcess(["/usr/bin/python3", doctor.DESKTOP_MCP], rc, stdout, stderr)
            with self.subTest(case=name), mock.patch.object(doctor.subprocess, "run", return_value=proc):
                tools, error = doctor.mcp_tools(["/usr/bin/python3", doctor.DESKTOP_MCP], {})
                self.assertEqual(tools, expected_tools)
                if expected_err:
                    self.assertIn(expected_err, error)
                else:
                    self.assertEqual(error, "")


class ConfigProbeTests(unittest.TestCase):
    def test_t3os_accepts_the_installed_cli_defaults_without_granting_more_access(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / ".codex").mkdir()
            config = home / ".codex/config.toml"
            config.write_text('[mcp_servers.desktop]\ncommand = "python3"\n')
            box = mock.Mock(home=home, claude={"hooks": {}})
            with mock.patch.object(doctor, "MANIFEST", home / "AGENTS.md"):
                self.assertEqual(doctor.sandbox_harness(box)[0], doctor.WARN)
                doctor.MANIFEST.touch()
                status, detail = doctor.sandbox_harness(box)
                if sys.version_info >= (3, 11):
                    self.assertEqual(status, doctor.OK)
                    self.assertIn("T3 Code", detail)
                else:
                    self.assertEqual(status, doctor.WARN)
                self.assertIn("default", detail)
                self.assertEqual(config.read_text(), '[mcp_servers.desktop]\ncommand = "python3"\n')
                self.assertEqual(box.claude, {"hooks": {}})
                config.unlink()
                self.assertEqual(doctor.sandbox_harness(box)[0], doctor.OK)
                (home / ".claude").mkdir()
                (home / ".claude/settings.json").write_text("{")
                box.claude = None
                self.assertEqual(doctor.sandbox_harness(box)[0], doctor.WARN)

    def test_cli_defaults_do_not_hide_an_override_or_a_broken_setting(self):
        full = 'sandbox_mode = "danger-full-access"\napproval_policy = "never"\n'
        cases = [
            ({"defaultMode": "plan"}, 'model = "x"', doctor.WARN),
            ({}, 'sandbox_mode = "workspace-write"', doctor.WARN),
            ({}, 'approval_policy = "never"', doctor.WARN),
            ({}, 'approval_policy = 2', doctor.WARN),
            ({}, 'approval_policy = { reject = { sandbox_approval = true } }', doctor.WARN),
            ({}, '[approval_policy]\nreject = true', doctor.WARN),
            ({}, 'approval_policy.reject = true', doctor.WARN),
            ({}, 'sandbox_mode = "broken', doctor.WARN),
            ({}, "sandbox_mode = '''read-only'''", doctor.WARN),
            ({}, 'profile = "safe"\n[profiles.safe]\nsandbox_mode = "read-only"', doctor.WARN),
            ({}, 'default_permissions = ":read-only"', doctor.WARN),
            (None, 'model = "x"', doctor.WARN),
            ({"defaultMode": []}, 'model = "x"', doctor.WARN),
            ({}, full, doctor.WARN),
            ({"defaultMode": "bypassPermissions"}, 'model = "x"', doctor.WARN),
            ({"defaultMode": "bypassPermissions"}, full, doctor.OK),
        ]
        with tempfile.TemporaryDirectory() as tmp, mock.patch.object(doctor, "MANIFEST", Path(__file__)):
            box = mock.Mock(home=Path(tmp))
            (box.home / ".codex").mkdir()
            config = box.home / ".codex/config.toml"
            for permissions, codex, expected in cases:
                box.claude = {"permissions": permissions}
                config.write_text(codex)
                with self.subTest(permissions=permissions, codex=codex):
                    self.assertEqual(doctor.sandbox_harness(box)[0], expected)
            box.claude = {}
            config.write_bytes(b'#\xff')
            self.assertEqual(doctor.sandbox_harness(box)[0], doctor.WARN)
            config.unlink()
            config.mkdir()
            self.assertEqual(doctor.sandbox_harness(box)[0], doctor.WARN)

    def test_only_active_hooks_in_the_right_sections_count(self):
        box = mock.Mock(plain={}, env={}, t3_env=[])
        hook = doctor.AGENT_SHELL
        cmd = f'echo \'. {hook}\' >> "$CLAUDE_ENV_FILE"'
        good = f'[features]\nshell_snapshot = false\n[shell_environment_policy.set]\nBASH_ENV = "{hook}"\nT3OS_AGENT = "codex"\n'
        other = f"features.shell_snapshot=false\n[shell_environment_policy]\nset={{BASH_ENV='{hook}',T3OS_AGENT='codex'}}\n"
        cases = [
            (cmd, good, doctor.OK), ("# " + hook, good, doctor.WARN), (hook + ".disabled", good, doctor.WARN),
            (cmd, "# " + good.replace("\n", "\n# "), doctor.WARN),
            (cmd, 'developer_instructions = """\n' + good + '"""\n', doctor.WARN),
            (cmd, good.replace("[features]", "[other]"), doctor.WARN),
        ]
        if sys.version_info >= (3, 11):
            cases.append((cmd, other, doctor.OK))
        for command, text, expected in cases:
            data = {"hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": command}]}]}}
            with self.subTest(command=command, settings=text), mock.patch.object(doctor.os.path, "isfile", return_value=True), \
                    mock.patch.object(doctor, "read", side_effect=[json.dumps(data), text]):
                status, detail = doctor.screen_agent_shell(box)
                self.assertEqual(status, expected, detail)
        for broken in ("{", "[]", '{"hooks":{"SessionStart":4}}'):
            with mock.patch.object(doctor.os.path, "isfile", return_value=True), \
                    mock.patch.object(doctor, "read", side_effect=[broken, good]):
                self.assertEqual(doctor.screen_agent_shell(box)[0], doctor.WARN)

    def test_a_reference_to_a_missing_manifest_is_not_a_loaded_copy(self):
        box = mock.Mock(home=Path("/home/tester"))
        with mock.patch.object(doctor, "read", side_effect=lambda p: "" if p == doctor.MANIFEST else str(doctor.MANIFEST)):
            self.assertEqual(doctor.manifest_linked(box)[0], doctor.WARN)

    def test_quoted_keys_and_non_object_settings(self):
        text = '"sandbox_mode" = "workspace-write"\n\'approval_policy\' = "\\u006eever"\n'
        self.assertEqual(doctor.toml_top(text, "sandbox_mode"), "workspace-write")
        self.assertEqual(doctor.toml_top(text, "approval_policy"), "never")
        with tempfile.TemporaryDirectory() as tmp:
            box = mock.Mock(home=Path(tmp), claude=[])
            self.assertEqual(doctor.sandbox_harness(box)[0], doctor.SKIP)
            self.assertEqual(doctor.shell_claude(box)[0], doctor.SKIP)


class ParserTests(unittest.TestCase):
    def test_parse_etime(self):
        self.assertEqual(doctor.parse_etime("05:09"), 309)
        self.assertEqual(doctor.parse_etime("02:05:09"), 7509)
        self.assertEqual(doctor.parse_etime("21-02:05:09"), 21 * 86400 + 7509)

    def test_pmset_values_reads_the_leading_number(self):
        text = " sleep                1 (sleep prevented by Amphetamine, powerd)\n SleepDisabled\t\t1\n womp 0\n"
        self.assertEqual(doctor.pmset_values(text), {"sleep": 1, "SleepDisabled": 1, "womp": 0})

    def test_sleep_needs_a_state_for_each_target(self):
        box = object.__new__(doctor.Box)
        box.linux = True
        # is-enabled exits nonzero even when every target is masked.
        for rc, states, status in ((None, "", doctor.WARN), (1, "masked\n" * 3, doctor.WARN),
                                   (1, "masked\n" * 4, doctor.OK), (0, "masked\n" * 3 + "static\n", doctor.WARN)):
            with self.subTest(states=states), mock.patch.object(doctor, "run", return_value=(rc, states, "")):
                self.assertEqual(doctor.boot_sleep(box)[0], status)

    def test_toml_top_ignores_keys_inside_sections(self):
        text = 'model = "x"\nsandbox_mode = "danger-full-access"\n[profiles.safe]\napproval_policy = "never"\n'
        self.assertEqual(doctor.toml_top(text, "sandbox_mode"), "danger-full-access")
        self.assertIsNone(doctor.toml_top(text, "approval_policy"))

    def test_toml_top_reads_single_quoted_codex_settings(self):
        text = "sandbox_mode = 'danger-full-access'\napproval_policy = 'never' # no prompts\n"
        self.assertEqual(doctor.toml_top(text, "sandbox_mode"), "danger-full-access")
        self.assertEqual(doctor.toml_top(text, "approval_policy"), "never")
        self.assertIsNone(doctor.toml_top("approval_policy = 'never\"", "approval_policy"))

    def test_toml_top_ignores_examples_in_multiline_strings(self):
        for quotes in ("'''", '"""'):
            with self.subTest(quotes=quotes):
                text = (f"# Example using {quotes}\n"
                        f"developer_instructions = {quotes}\n"
                        'An escaped quote: \\"""\n'
                        "approval_policy = 'never'\n[example]\n"
                        f"{quotes}\nsandbox_mode = 'workspace-write'\n")
                self.assertIsNone(doctor.toml_top(text, "approval_policy"))
                self.assertEqual(doctor.toml_top(text, "sandbox_mode"), "workspace-write")

    def test_snapper_subvolumes(self):
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, "root").write_text('SUBVOLUME="/"\nFSTYPE="btrfs"\n')
            Path(tmp, "home").write_text('SUBVOLUME="/home"\n')
            self.assertEqual(doctor.snapper_subvolumes(Path(tmp)), ["/home", "/"])

    def test_parse_vdo_pools_skips_pools_without_a_value(self):
        out = "  workpool  41.27\n  other\n"
        self.assertEqual(doctor.parse_vdo_pools(out), ({"workpool": 41.27}, False))

    def test_vdo_fullness_keeps_same_lv_name_across_volume_groups_in_any_order(self):
        rows = [("vg0", "workpool", "95.00"), ("vg1", "workpool", "10.00")]

        def fake_lvs(order):
            def run(cmd, **kwargs):
                cols = cmd[cmd.index("-o") + 1].split(",")
                fields = {"vg_name": 0, "lv_name": 1, "data_percent": 2}
                lines = []
                for row in order:
                    vals = [f"{row[0]}/{row[1]}" if col == "lv_full_name" else row[fields[col]] for col in cols]
                    lines.append("  " + "  ".join(vals))
                return 0, "\n".join(lines) + "\n", ""
            return run

        for order in (rows, list(reversed(rows))):
            with self.subTest(order=order), mock.patch.object(doctor, "run", side_effect=fake_lvs(order)):
                status, detail = doctor.limits_vdo(None)
                self.assertEqual(status, doctor.FAIL)
                self.assertIn("vg0/workpool 95%", detail)
                self.assertIn("vg1/workpool 10%", detail)

        self.assertEqual(doctor.parse_vdo_pools("workpool 95.0\nworkpool 10.0\n"), ({"workpool": 95.0}, False))
        self.assertEqual(doctor.parse_vdo_pools("workpool 10.0\nworkpool 95.0\n"), ({"workpool": 95.0}, False))

    def test_unreadable_vdo_values_never_report_clean_or_hide_full_pools(self):
        def check(out, expected, detail=""):
            with self.subTest(out=out), mock.patch.object(doctor, "run", return_value=(0, out, "")):
                result, message = doctor.limits_vdo(None)
                self.assertEqual(result, expected, message)
                if detail:
                    self.assertIn(detail, message)

        check("", doctor.SKIP)
        check("   \n", doctor.SKIP)
        check("  vg0/pool 41.27\n  vg1/other\n", doctor.OK, "vg0/pool 41.27%")
        full = "vg1/pool 95.00\n"
        for value in ("broken", "nan", "inf", "-inf", "-1", "100.1", "10.00 extra"):
            bad = f"vg0/pool {value}\n"
            check(bad, doctor.WARN)
            check(bad + "vg1/pool 10.00\n", doctor.WARN, "vg1/pool 10%")
            check(bad + full, doctor.FAIL, "vg1/pool 95%")
            check(full + bad, doctor.FAIL, "vg1/pool 95%")
        check("vg0/pool nan\nvg0/pool 95.00\n", doctor.FAIL, "vg0/pool 95%")
        check("vg0/pool 10.00\nvg0/pool broken\n", doctor.WARN, "vg0/pool 10%")
        for pct, expected in ((0, doctor.OK), (79.9, doctor.OK), (80, doctor.WARN),
                              (89.9, doctor.WARN), (90, doctor.FAIL), (100, doctor.FAIL)):
            check(f"vg0/pool {pct}\n", expected, f"vg0/pool {pct}%")

    def test_open_ports_reads_lists_and_skips_an_empty_set(self):
        tcp = "\tset public_tcp {\n\t\ttype inet_service\n\t\telements = { 22, 80,\n\t\t\t     3000-3010 }\n\t}\n"
        udp = "\tset public_udp {\n\t\ttype inet_service\n\t}\n"
        private = "\tset private4 {\n\t\telements = { 198.51.100.0/24 }\n\t}\n"
        self.assertEqual(doctor.open_ports(tcp + udp + private), "TCP 22, 80, 3000-3010")

    def test_parse_dimm_bytes_skips_empty_slots_and_module_limits(self):
        text = "\tSize: 64 GB\n\tSize: No Module Installed\n\tSize: 512 MB\n\tVolatile Size: 64 GB\n"
        self.assertEqual(doctor.parse_dimm_bytes(text), 64 * 2**30 + 512 * 2**20)

    def test_swap_target_is_what_storage_sh_makes(self):
        gb = 2**30
        for group, ram, size in ((61, 8, 7), (126, 8, 15), (500, 16, 32), (500, 64, 62), (1800, 64, 64)):
            self.assertEqual(doctor.swap_target(ram * gb, group * gb + 5) // gb, size)
        self.assertEqual(doctor.swap_target(64 * gb, None), 64 * gb)

    def test_limits_swap_reports_zswap_status_on_t3os(self):
        meminfo = "MemTotal:       8388608 kB\nSwapTotal:     33554432 kB\n"
        with tempfile.TemporaryDirectory() as tmp:
            manifest = Path(tmp, "AGENTS.md")
            manifest.write_text("box")
            for enabled, comp, expected_status, needle in (
                ("Y\n", "lz4\n", doctor.OK, "zswap on (lz4)"),
                ("N\n", "lzo\n", doctor.WARN, "zswap off"),
                ("", "", doctor.OK, "swap"),
            ):
                files = {"/proc/meminfo": meminfo, "/sys/module/zswap/parameters/enabled": enabled,
                         "/sys/module/zswap/parameters/compressor": comp}
                with self.subTest(enabled=enabled.strip()), \
                        mock.patch.object(doctor, "MANIFEST", manifest), \
                        mock.patch.object(doctor, "read", side_effect=lambda p, d="": files.get(str(p), d)), \
                        mock.patch.object(doctor, "run", side_effect=[(0, "/dev/root\n", ""), (0, "", "")]):
                    status, detail = doctor.limits_swap(mock.Mock())
                    self.assertEqual(status, expected_status)
                    self.assertIn(needle, detail)

    def test_limits_git_locks_warns_only_for_stale_unheld_locks(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "Code/app"
            (repo / ".git/worktrees/wt1").mkdir(parents=True)
            lock = repo / ".git/index.lock"
            wt_lock = repo / ".git/worktrees/wt1/index.lock"
            lock.write_text("")
            wt_lock.write_text("")
            box = mock.Mock(home=home, t3=home / ".t3", label=lambda p: str(p).replace(str(home), "~"))

            # Fresh locks are OK.
            with mock.patch.object(doctor, "git_process_running", return_value=False):
                self.assertEqual(doctor.limits_git_locks(box)[0], doctor.OK)

            old = time.time() - 600
            os.utime(lock, (old, old))
            os.utime(wt_lock, (old, old))
            # While git is running, old locks do not warn.
            with mock.patch.object(doctor, "git_process_running", return_value=True):
                self.assertEqual(doctor.limits_git_locks(box)[0], doctor.OK)
            # With no git running, both stale locks warn.
            with mock.patch.object(doctor, "git_process_running", return_value=False):
                status, detail = doctor.limits_git_locks(box)
                self.assertEqual(status, doctor.WARN)
                self.assertIn("2 stale git index.lock", detail)

            # Repo working trees are not descended into (prevents 10s timeouts on large worktree pools).
            deep = repo / "packages/sub/deep"
            deep.mkdir(parents=True)
            scandir, visited = os.scandir, []
            with mock.patch.object(doctor, "git_process_running", return_value=False), \
                    mock.patch.object(doctor.os, "scandir", side_effect=lambda p: visited.append(str(p)) or scandir(p)):
                doctor.limits_git_locks(box)
            self.assertNotIn(str(repo), visited)
            self.assertNotIn(str(repo / "packages"), visited)

    def test_antigravity_desktop_mcp_and_manifest_are_checked_when_installed(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            manifest = home / "etc-AGENTS.md"
            manifest.write_text("# t3os\n")
            (home / ".claude.json").write_text(json.dumps({
                "mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": [doctor.DESKTOP_MCP]}}
            }))
            (home / ".codex").mkdir()
            (home / ".codex/config.toml").write_text(
                '[mcp_servers.desktop]\ncommand = "/usr/bin/python3"\n'
                f'args = ["{doctor.DESKTOP_MCP}"]\ndefault_tools_approval_mode = "approve"\n'
            )
            ag = home / ".gemini/config"
            ag.mkdir(parents=True)
            (ag / "mcp_config.json").write_text("")
            provider_cfg = home / ".t3/userdata/providers/antigravity/abc/config"
            provider_cfg.mkdir(parents=True)
            box = mock.Mock(home=home, t3=home / ".t3", env={}, linux=True)

            with mock.patch.object(doctor, "MANIFEST", manifest), \
                    mock.patch.object(doctor, "CLAUDE_MANAGED", home / "claude-managed"), \
                    mock.patch.object(doctor, "CODEX_REQUIREMENTS", home / "codex-req"), \
                    mock.patch.object(doctor, "CODEX_MANAGED", home / "codex-managed"), \
                    mock.patch.object(doctor, "mcp_tools", return_value=(["screenshot"], "")):
                (home / "claude-managed").mkdir()
                (home / "claude-managed/CLAUDE.md").write_text("# t3os\n")
                (home / ".codex/AGENTS.md").write_text("# t3os\n")

                # Missing Antigravity MCP and manifest both report clearly.
                status, detail = doctor.screen_desktop_mcp(box)
                self.assertEqual(status, doctor.FAIL)
                self.assertIn("Antigravity", detail)
                m_status, m_detail = doctor.manifest_linked(box)
                self.assertEqual(m_status, doctor.WARN)
                self.assertIn("Antigravity", m_detail)

                # Once configured, both pass.
                (ag / "mcp_config.json").write_text(json.dumps({
                    "mcpServers": {"desktop": {"command": "/usr/bin/python3", "args": [doctor.DESKTOP_MCP]}}
                }))
                rule = ag / "plugins/t3os-box/rules/AGENTS.md"
                rule.parent.mkdir(parents=True)
                rule.symlink_to(manifest)
                p_plugins = provider_cfg / "plugins"
                p_plugins.mkdir()
                (p_plugins / "t3os-box").symlink_to(ag / "plugins/t3os-box")

                self.assertEqual(doctor.screen_desktop_mcp(box), (doctor.OK, "Claude Code, Codex and Antigravity"))
                self.assertEqual(doctor.manifest_linked(box), (doctor.OK, ""))

                # screen.agent-shell checks Antigravity BASH_ENV + profile.d + live T3 env.
                claude_cfg = json.dumps({"hooks": {"SessionStart": [{"hooks": [
                    {"type": "command", "command": f"echo '. {doctor.AGENT_SHELL}' >> \"$CLAUDE_ENV_FILE\""}
                ]}]}})
                (home / "claude-managed/managed-settings.json").write_text(claude_cfg)
                (home / "codex-managed").write_text(
                    f'[features]\nshell_snapshot = false\n[shell_environment_policy.set]\n'
                    f'BASH_ENV = "{doctor.AGENT_SHELL}"\nT3OS_AGENT = "codex"\n'
                )
                env_dropin = home / "90-t3os-agent-shell.conf"
                prof_dropin = home / "90-t3os-agent-shell.sh"
                box.plain = {}
                box.t3_env = ["PATH=/usr/bin"]
                with mock.patch.object(doctor.os.path, "isfile", return_value=True), \
                        mock.patch.object(doctor, "AGENT_ENV_DROPIN", env_dropin), \
                        mock.patch.object(doctor, "AGENT_PROFILE_DROPIN", prof_dropin):
                    st, det = doctor.screen_agent_shell(box)
                    self.assertEqual(st, doctor.WARN)
                    self.assertIn("BASH_ENV drop-in missing", det)
                    self.assertIn("login-shell hook missing", det)
                    self.assertIn("T3 server does not inherit BASH_ENV", det)
                    env_dropin.write_text(f"BASH_ENV=${{BASH_ENV:-{doctor.AGENT_SHELL}}}\n")
                    prof_dropin.write_text(f". {doctor.AGENT_SHELL}\n")
                    box.t3_env = ["PATH=/usr/bin", f"BASH_ENV={doctor.AGENT_SHELL}"]
                    self.assertEqual(doctor.screen_agent_shell(box),
                                     (doctor.OK, "Claude, Codex and Antigravity hooks configured"))
                    # A user's custom BASH_ENV does not trigger a permanent false restart warning.
                    box.t3_env = ["PATH=/usr/bin", "BASH_ENV=/home/tester/custom-env.sh"]
                    self.assertEqual(doctor.screen_agent_shell(box),
                                     (doctor.OK, "Claude, Codex and Antigravity hooks configured"))

    def test_connect_reports_the_last_transition(self):
        up = "T3 Connect is reachable from other devices. Tunnel connected\n"
        down = "✕ T3 Connect is NOT reachable from other devices\n  cause: dns_failed\n"
        status, detail = doctor.connect_log_status(up + down)
        self.assertEqual(status, doctor.WARN)
        self.assertIn("DNS", detail)
        self.assertEqual(doctor.connect_log_status(down + up)[0], doctor.OK)

    def test_codex_needs_the_current_manifest_or_a_user_link(self):
        box = object.__new__(doctor.Box)
        box.home = Path("/home/tester")
        notes = 'See "agent notes" 🙂 é \x7f\n'
        setting = "developer_instructions = " + json.dumps(notes, ensure_ascii=False).replace("\x7f", "\\u007f")
        files = {doctor.MANIFEST: notes, doctor.CLAUDE_MANAGED / "CLAUDE.md": notes}
        with mock.patch.object(doctor, "read", side_effect=lambda path: files.get(path, "")):
            for config in ("# " + setting, 'developer_instructions = ""', 'developer_instructions = "old"',
                           "[features]\n" + setting, 'developer_instructions = "unfinished'):
                with self.subTest(config=config):
                    files[doctor.CODEX_MANAGED] = config
                    self.assertEqual(doctor.manifest_linked(box), (doctor.WARN, "the manifest is not loaded in Codex"))
            files[doctor.CODEX_MANAGED] = "# Managed\n" + setting + "\n[features]\nshell_snapshot = false\n"
            self.assertEqual(doctor.manifest_linked(box)[0], doctor.OK)
            files[doctor.CODEX_MANAGED] = ""
            for value, expected in (("additional_" + setting, doctor.OK),
                                    ('additional_developer_instructions = "old"', doctor.WARN)):
                files[Path("/etc/codex/requirements.toml")] = value
                self.assertEqual(doctor.manifest_linked(box)[0], expected)
            files[box.home / ".codex/AGENTS.md"] = f"An old file was {doctor.MANIFEST}"
            self.assertEqual(doctor.manifest_linked(box)[0], doctor.WARN)
            files[box.home / ".codex/AGENTS.md"] = str(doctor.MANIFEST)
            self.assertEqual(doctor.manifest_linked(box)[0], doctor.OK)

    def test_version_points_to_the_newest_release(self):
        def status(*lines, newest="version=0.0.10\nstage=alpha\ncommit=" + "b" * 40):
            return doctor.version_status("\n".join(map(json.dumps, lines)), newest)

        old = {"version": "0.0.9", "commit": "a" * 40, "modified": False}
        new = {"version": "0.0.10", "commit": "b" * 40, "modified": False}
        self.assertEqual(status(new)[0], doctor.OK)
        self.assertEqual(status(old)[0], doctor.WARN)
        self.assertEqual(status({"version": None, "commit": None})[0], doctor.WARN)
        self.assertEqual(status()[0], doctor.WARN)
        self.assertEqual(status(old, newest="")[0], doctor.SKIP)
        result, detail = status(old, new)
        self.assertEqual(result, doctor.OK)
        self.assertIn("installed as 0.0.9 (aaaaaaa)", detail)
        self.assertIn("not a released build", status({**new, "modified": True})[1])
        for withdrawn in ({**new, "version": "0.0.11", "commit": "c" * 40}, {**new, "version": "0.1.0", "modified": True}):
            result, detail = status(withdrawn)
            self.assertEqual(result, doctor.WARN)
            self.assertIn("withdrawn or never released", detail)

    def test_shared_results_have_no_private_names(self):
        host = {"name": "octocat@attic-pc", "hostname": "attic-pc", "user": "octocat", "os": "Linux 7.3.0-15-generic",
                "checks": {name: {"status": "FAIL", "detail": detail} for name, detail in {
                    "boot.tailscale": "attic-pc.your-tailnet.ts.net",
                    "boot.kernel": "7.3.0-15-generic",
                    "sandbox.kvm": "no access: sudo usermod -aG kvm octocat, then reboot",
                    "limits.disk": "not mounted: /home/octocat/.t3/userdata, /home/octocat/.t3/runtime",
                    "screen.browser": "error in '/home/octocat/.cache/x' from 192.0.2.20 or 2001:db8:0:1::3",
                    "jobs.user-services": "user manager degraded (failed: secret-client-sync.service, t3os-browser.service, t3os-space-1-client-acme.service (+1 more))",
                }.items()}}
        shared = doctor.mask(host, 1)
        for private in ("octocat", "attic", "your-tailnet", "192.0.2", "2001", "secret-client-sync", "acme"):
            self.assertNotIn(private, str(shared))
        self.assertEqual(shared["checks"]["jobs.user-services"]["detail"],
                         "user manager degraded (failed: [redacted], t3os-browser.service, [redacted] (+1 more))")
        self.assertEqual(
            doctor.mask_user_services_detail("user manager degraded (failed: t3os-space-1.slice, t3os-space-2-x-a1b2c3d4.service)"),
            "user manager degraded (failed: t3os-space-1.slice, t3os-space-2-x-a1b2c3d4.service)",
        )
        self.assertEqual(shared["checks"]["boot.kernel"]["detail"], "7.3.0-15-generic")
        error = doctor.mask({"name": "octocat@attic-pc", "error": "octocat@attic-pc: Permission denied (publickey).",
                             "checks": {}}, 2)["error"]
        self.assertEqual(error, "USER@box2: Permission denied (publickey).")

    def test_the_host_name_behind_an_ssh_alias_is_not_shared(self):
        for error, expected in (
                ("ssh: Could not resolve hostname attic-pc.smithfamily.example: Name or service not known",
                 "ssh: Could not resolve hostname box1: Name or service not known"),
                ("ssh: connect to host attic-pc.local port 22: Connection refused",
                 "ssh: connect to host box1 port 22: Connection refused"),
                ("ssh: connect to host 192.0.2.20 port 22: Connection timed out",
                 "ssh: connect to host box1 port 22: Connection timed out"),
                ("ssh: Could not resolve hostname host-192.0.2.20.smithfamily.example: Name or service not known",
                 "ssh: Could not resolve hostname box1: Name or service not known"),
                ("ssh: Could not resolve hostname name: Name or service not known",
                 "ssh: Could not resolve hostname box1: Name or service not known"),
                ("no answer after 75s", "no answer after 75s")):
            self.assertEqual(doctor.mask({"name": "agents", "error": error, "checks": {}}, 1)["error"], expected)

    def test_the_names_in_an_ssh_error(self):
        def error(name, text):
            return doctor.mask({"name": name, "error": text, "checks": {}}, 1)["error"]
        for text, expected in (
                ("Host key for secret-pc.corp.example has changed and you have requested strict checking.",
                 "Host key for box1 has changed and you have requested strict checking."),
                ("Host key for [secret-pc.corp.example]:2222 has changed", "Host key for box1 has changed"),
                ("The authenticity of host 'secret-pc.corp.example (192.0.2.7)' can't be established.",
                 "The authenticity of host 'box1 (IP)' can't be established."),
                ("No ED25519 host key is known for secret-pc.corp.example and you have requested strict checking.",
                 "No ED25519 host key is known for box1 and you have requested strict checking."),
                ("Offending ED25519 key in /home/octocat/.ssh/known_hosts:12", "Offending ED25519 key in ~/.ssh/known_hosts:12"),
                ("Offending key for secret-pc in /etc/hosts:1", "Offending key for box1 in /etc/hosts:1"),
                ("Connection closed by secret-pc port 22", "Connection closed by box1 port 22"),
                ("kex_exchange_identification: Connection closed by remote host",
                 "kex_exchange_identification: Connection closed by remote host")):
            self.assertEqual(error("agents", text), expected)
        self.assertEqual(error("octocat@mybox.corp.example", "Invalid user octocat on mybox"), "Invalid user USER on box1")
        self.assertEqual(error("octocat@192.0.2.7", "192 of 198.51.100.7"), "192 of IP")

    def test_no_part_of_a_dotted_host_name_is_left(self):
        # The order of a set changes with the hash seed, so one run can pass by luck.
        code = """if True:
            import importlib.machinery, importlib.util, sys
            loader = importlib.machinery.SourceFileLoader("doctor", sys.argv[1])
            doctor = importlib.util.module_from_spec(importlib.util.spec_from_loader("doctor", loader))
            loader.exec_module(doctor)
            text = "attic-pc.smithfamily.example attic-pc Attic-PC.local: on attic-pc. Next, attic-pc-2 and Attic Net 5G"
            for names in ({"attic-pc.smithfamily.example", "attic-pc"}, {"attic-pc"}):
                print(doctor.masker("box", names, "octocat", ["Attic Net", "Attic Net 5G"])(text))
        """
        for seed in range(8):
            out = subprocess.run([sys.executable, "-B", "-c", code, str(_path)], env={**os.environ, "PYTHONHASHSEED": str(seed)},
                                 capture_output=True, text=True, check=True).stdout
            self.assertEqual(out.splitlines(), ["box box box: on box. Next, attic-pc-2 and [redacted]"] * 2, seed)

    def test_authorization_headers_and_keys_with_a_slash(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        aws = "example/part" * 3
        for text, expected in (
                ("Authorization: Basic " + "example/part==", "Authorization: Basic [redacted]"),
                ("curl -H 'authorization: bearer " + "abc123_def' https://example.com", "curl -H 'authorization: bearer [redacted]' https://example.com"),
                ('{"Authorization": "Bearer ' + 'a.b~c"}', '{"Authorization": "Bearer [redacted]"}'),
                ("AWS_SECRET_ACCESS_KEY=" + aws, "AWS_SECRET_ACCESS_KEY=[redacted]"),
                ('"secretAccessKey": "' + aws + '"', '"secretAccessKey": "[redacted]"'),
                ("aws_secret_access_key = " + aws, "aws_secret_access_key = [redacted]"),
                ("key " + "sample/part" * 4 + "=", "key [redacted]")):
            with self.subTest(expected=expected):
                self.assertEqual(clean(text), expected)

    def test_paths_and_branches_are_not_keys(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        for text in ("/usr/local/lib/python3/dist-packages/t3os/DesktopServer2/ToolRunner", "origin/feature/v2/fix-the-T3-Code-panel-on-26-04",
                     "/Library/Application/Support/Xcode15/DerivedData/ModuleCache", "node/lib/node_modules/T3Code/server/WebSocket2/dist",
                     "Authorization failed: the bearer of the key is unknown"):
            self.assertEqual(clean(text), text)

    def test_mask_hides_private_keys_also_when_cut_off(self):
        clean = doctor.masker("box", {"attic"}, "octocat")
        mark = "-" * 5
        for kind in ("PRIVATE KEY", "OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            begin, end = f"{mark}BEGIN {kind}{mark}", f"{mark}END {kind}{mark}"
            lines = [begin, "Comment: my backup", "", "MIIEpAIBAAKCAQEA/1234/5678", "Abcdefghijkl", "AQI", "=abcd", end]
            for prefix in ("", "    ", "web-1  | ", "Dec 27 12:00:01 attic sshd[123]: "):
                for newline in ("\n", "\r\n", "\\n", "\\r\\n"):
                    with self.subTest(kind=kind, prefix=prefix, newline=newline):
                        key = newline.join(prefix + line for line in lines)
                        self.assertEqual(clean(f"before {key} between {key} after"),
                                         f"before {clean(prefix)}[redacted] between {clean(prefix)}[redacted] after")
                        start, stop = key.index(begin) + len(begin), key.index(end)
                        for cut in range(start, stop):
                            self.assertEqual(clean("before " + key[:cut]), f"before {clean(prefix)}[redacted]")
                            self.assertEqual(clean(key[cut:] + " after"), "[redacted] after")

        cut = f"{mark}BEGIN PRIVATE KEY{mark}\nMIIE/1234\n"
        self.assertEqual(clean(f"{cut}{cut}{mark}END PRIVATE KEY{mark}\nok"), "[redacted][redacted]\nok")
        public = (f"{mark}BEGIN PUBLIC KEY{mark}\nMIIBIjAN/1234\n{mark}END PUBLIC KEY{mark}\n"
                  f"{mark}BEGIN CERTIFICATE{mark}\nMIID/5678\n{mark}END CERTIFICATE{mark}")
        self.assertEqual(clean(public), public)

    def test_t3_home_follows_the_service(self):
        home = Path("/home/octocat")
        self.assertEqual(doctor.t3_home(["PATH=/bin", "T3CODE_HOME=/srv/t3"], home), Path("/srv/t3"))
        self.assertEqual(doctor.t3_home(["PATH=/bin", "T3CODE_HOME="], home), home / ".t3")

    def test_another_t3_folder_keeps_its_name_private(self):
        box = object.__new__(doctor.Box)
        box.home = Path("/home/octocat")
        for t3, shown in (("/srv/acme", "$T3CODE_HOME"), ("/home/octocat/acme", "$T3CODE_HOME"), ("/home/octocat/.t3", "~/.t3")):
            box.t3 = Path(t3)
            self.assertEqual(box.label(box.t3 / "worktrees"), f"{shown}/worktrees")

    def test_worst_ignores_skips(self):
        self.assertEqual(doctor.worst([doctor.SKIP, doctor.OK, doctor.WARN]), doctor.WARN)
        self.assertEqual(doctor.worst([doctor.SKIP]), doctor.SKIP)
        self.assertEqual(doctor.worst([]), doctor.SKIP)

    def test_every_check_belongs_to_a_known_group(self):
        groups = {group for group, _, _ in doctor.CHECKS}
        self.assertEqual(groups, set(doctor.GROUPS))


class MultiHostTests(unittest.TestCase):
    def test_the_host_name_follows_the_end_of_ssh_options(self):
        command = doctor.probe_command("-test-box")
        self.assertEqual(command[-3:-1], ["--", "-test-box"])

    def test_malformed_or_truncated_ssh_reply_does_not_break_other_hosts(self):
        good_payload = json.dumps({
            "hostname": "good-box",
            "os": "Linux 6.12",
            "user": "tester",
            "checks": {"boot.clock": {"status": "ok", "detail": "+0.0s"}},
        })
        bad_replies = (
            ("truncated_json", 'T3RESULT {"hostname": "bad", "checks": {"boot.clock":', "Connection closed"),
            ("non_dict_json", "T3RESULT [1, 2, 3]\n", ""),
            ("missing_checks", 'T3RESULT {"hostname": "bad"}\n', ""),
            ("no_checks", 'T3RESULT {"checks": {}}\n', ""),
            ("wrong_type", 'T3RESULT {"checks":{"x":{"status":[],"detail":"test"}}}\n', ""),
            ("bad_check_entry", 'T3RESULT {"hostname": "bad", "checks": {"boot.clock": "ok"}}\n', ""),
            ("bad_status", 'T3RESULT {"hostname": "bad", "checks": {"boot.clock": {"status": "bogus", "detail": ""}}}\n', ""),
        )
        for case, bad_stdout, bad_stderr in bad_replies:
            def fake_subproc(cmd, **kwargs):
                if "host-bad" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, bad_stdout, bad_stderr)
                return subprocess.CompletedProcess(cmd, 0, "T3RESULT " + good_payload + "\n", "")

            with self.subTest(case=case), \
                    mock.patch.object(doctor.subprocess, "run", side_effect=fake_subproc), \
                    mock.patch.object(doctor.sys, "argv", ["t3os-doctor", "--json", "host-a", "host-bad", "host-b"]):
                buf = []
                with mock.patch("builtins.print", side_effect=lambda *a, **kw: buf.append(" ".join(map(str, a)))):
                    rc = doctor.main()
                self.assertEqual(rc, 1)
                report = json.loads("\n".join(buf))
                self.assertEqual([h["name"] for h in report], ["host-a", "host-bad", "host-b"])
                self.assertNotIn("error", report[0])
                self.assertIn("error", report[1])
                self.assertEqual(report[1]["checks"], {})
                self.assertNotIn("error", report[2])
                rendered = doctor.render(report, False)
                self.assertIn("host-a", rendered)
                self.assertIn("host-bad", rendered)
                self.assertIn("host-b", rendered)
                masked = [doctor.mask(h, i) for i, h in enumerate(report, 1)]
                self.assertIn("error", masked[1])

        with mock.patch.object(doctor.subprocess, "run", return_value=subprocess.CompletedProcess(
                [], 1, "T3RESULT " + good_payload, "connection lost")):
            self.assertIn("error", doctor.check_host("box", ""))
        with mock.patch.object(doctor.subprocess, "run", side_effect=OSError("could not start ssh")):
            self.assertIn("error", doctor.check_host("box", ""))


class GitTmpPacksTests(unittest.TestCase):
    def _box(self, home: Path):
        box = object.__new__(doctor.Box)
        box.home = home
        return box

    def _add_pack(self, repo: Path, name: str, size: int) -> None:
        pack_dir = repo / ".git/objects/pack"
        pack_dir.mkdir(parents=True, exist_ok=True)
        with open(pack_dir / name, "wb") as f:
            f.truncate(size)

    def test_repo_working_tree_is_deferred_and_does_not_starve_sibling_repos(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            huge = home / "code/aaa-huge-repo"
            (huge / ".git/objects/pack").mkdir(parents=True)
            for i in range(250):
                (huge / f"sub_{i:03d}").mkdir()
            # Depth-3 repo sits behind huge's depth-2 subdirs in both DFS and unpruned BFS.
            self._add_pack(home / "code/zzz-org/team/broken-repo", "tmp_pack_leftover", 2 * 10**9)

            ticks = iter([i * 0.05 for i in range(10_000)])
            tick = lambda: next(ticks)
            with mock.patch.object(doctor.time, "time", side_effect=tick), \
                    mock.patch.object(doctor.time, "monotonic", side_effect=tick):
                status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual(status, doctor.WARN)
        self.assertIn("1 leftover git tmp_pack files", detail)

    def test_finds_packs_up_to_depth_4_and_skips_hidden_node_modules_and_duplicates(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            # Depths 0, 1, and 4 are scanned; depth 5, hidden dirs, and node_modules are skipped.
            self._add_pack(home / "code", "tmp_pack_root", 100)
            self._add_pack(home / "code/one", "tmp_pack_d1", 200)
            self._add_pack(home / "code/a/b/c/d4", "tmp_pack_d4", 300)
            self._add_pack(home / "code/a/b/c/d/d5", "tmp_pack_d5", 2 * 10**9)
            self._add_pack(home / "code/.hidden/repo", "tmp_pack_hid", 2 * 10**9)
            self._add_pack(home / "code/node_modules/pkg", "tmp_pack_nm", 2 * 10**9)
            # On case-sensitive filesystems, symlink Code -> code to model APFS ~/code == ~/Code.
            if not (home / "Code").exists():
                (home / "Code").symlink_to(home / "code")
            status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual((status, detail), (doctor.OK, "3 leftover packs"))

    def test_deadline_stops_scanning_later_code_roots(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._add_pack(home / "code", "tmp_pack_early", 100)
            (home / "code/repo").mkdir(parents=True)
            self._add_pack(home / "src", "tmp_pack_late", 2 * 10**9)
            # Deadline expires while scanning code/; src/ must not be entered.
            ticks = iter([0.0, 0.1, 0.2, 11.0, 12.0, 13.0])
            tick = lambda: next(ticks)
            with mock.patch.object(doctor.time, "time", side_effect=tick), \
                    mock.patch.object(doctor.time, "monotonic", side_effect=tick):
                status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual(status, doctor.WARN)
        self.assertIn("1 leftover", detail)
        self.assertIn("incomplete", detail)

    def test_deadline_before_the_first_repo_never_reports_a_clean_scan(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._add_pack(home / "code", "tmp_pack_leftover", 100)
            with mock.patch.object(doctor.time, "monotonic", side_effect=[0, 11, 12]):
                status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual(status, doctor.WARN)
        self.assertIn("incomplete", detail)

    def test_last_level_folders_are_not_listed_even_when_they_are_repositories(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._add_pack(home / "code/a/b/c/repo", "tmp_pack_x", 100)
            plain = home / "code/a/b/c/plain"
            plain.mkdir()
            scandir, read = os.scandir, []
            with mock.patch.object(doctor.os, "scandir", side_effect=lambda path: read.append(str(path)) or scandir(path)):
                status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual((status, detail), (doctor.OK, "1 leftover packs"))
        self.assertIn(str(plain.parent), read)
        self.assertNotIn(str(plain), read)
        self.assertNotIn(str(plain.parent / 'repo'), read)

    def test_nested_repo_inside_a_repo_is_still_found_when_time_allows(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            (home / "code/parent/.git/objects/pack").mkdir(parents=True)
            self._add_pack(home / "code/parent/child", "tmp_pack_nested", 55 * 10**9)
            (home / "code/parent/link").symlink_to("child")  # the same repo, not a second one
            status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual(status, doctor.FAIL)
        self.assertIn("1 leftover git tmp_pack files", detail)

    def test_large_leftover_packs_trigger_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self._add_pack(home / "code/huge", "tmp_pack_giant", 55 * 10**9)
            status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual(status, doctor.FAIL)
        self.assertIn("1 leftover git tmp_pack files", detail)

    def test_a_shortcut_to_a_repo_does_not_count_the_same_pack_twice(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            repo = home / "code/project"
            self._add_pack(repo, "tmp_pack_shared", 26 * 10**9)
            (home / "src").symlink_to(repo, target_is_directory=True)
            status, detail = doctor.limits_git_tmp_packs(self._box(home))
        self.assertEqual((status, detail), (doctor.WARN, "1 leftover git tmp_pack files, 26 GB"))


if __name__ == "__main__":
    unittest.main()
