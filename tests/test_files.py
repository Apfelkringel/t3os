"""Syntax checks for the files that only a real install would load.
Run: python3 -m unittest discover tests"""

import ipaddress
import json
import os
import pwd
import re
import shutil
import socket
import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

STICK = Path(__file__).resolve().parents[1] / "stick"
ROOT = STICK / "root"

try:
    import yaml
except ImportError:
    yaml = None


class FileTests(unittest.TestCase):
    def test_ipv4_first_preserves_the_order_of_the_ipv6_fallbacks(self):
        rules = (ROOT / "etc/gai.conf").read_text().splitlines()
        table = {ipaddress.ip_network(prefix): int(priority) for line in rules if line.startswith("precedence ")
                 for _, prefix, priority in [line.split()]}

        def precedence(address):
            matches = [net for net in table if ipaddress.ip_address(address) in net]
            return table[max(matches, key=lambda net: net.prefixlen)] if matches else 0
        addresses = ["::ffff:192.0.2.2", "::1", "2001:db8:1::2", "2002:c000:201::2", "::192.0.2.2"]
        self.assertEqual(sorted(reversed(addresses), key=precedence, reverse=True), addresses)

    def test_resolved_dns_and_fallback_are_valid_public_ipv4(self):
        text = (ROOT / "etc/systemd/resolved.conf.d/90-t3os.conf").read_text()
        self.assertIn("[Resolve]", text)
        for key in ("DNS", "FallbackDNS"):
            match = re.search(rf"(?m)^{key}=(.+)$", text)
            self.assertIsNotNone(match, key)
            servers = match.group(1).split()
            self.assertGreaterEqual(len(servers), 2, key)
            for server in servers:
                addr = ipaddress.ip_address(server)
                self.assertTrue(addr.is_global, (key, server))

    def test_wifi_and_ssh_tuning_configs_are_valid_and_scoped(self):
        iwl = (ROOT / "etc/modprobe.d/90-t3os-iwlwifi.conf").read_text()
        self.assertRegex(iwl, r"(?m)^options iwlmvm power_scheme=1$")
        ssh = (ROOT / "etc/ssh/sshd_config.d/10-t3os-tuning.conf").read_text()
        for key in ("ClientAliveInterval", "ClientAliveCountMax", "MaxSessions", "MaxStartups"):
            self.assertRegex(ssh, rf"(?m)^{key}\s+\S+$")
        for forbidden in ("PasswordAuthentication", "PermitRootLogin", "KbdInteractiveAuthentication", "HostKey"):
            self.assertNotIn(forbidden, ssh)

    def test_apparmor_who_override_allows_only_readonly_nss_files(self):
        rules = [line.strip() for line in (ROOT / "etc/apparmor.d/local/who").read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(rules, ["/etc/nsswitch.conf r,", "/etc/passwd r,"])

    def test_json_and_xml_parse(self):
        json.loads((ROOT / "etc/claude-code/managed-settings.json").read_text())
        ET.parse(ROOT / "etc/xdg/t3os/openbox-menu.xml")

    @unittest.skipUnless(yaml, "needs PyYAML")
    def test_yaml_parses_and_every_placeholder_is_filled_in(self):
        text = (STICK / "autoinstall.yaml").read_text()
        filled = set(re.findall(r'"(@[A-Z_]+@)"', (STICK / "build.sh").read_text()))
        filled |= set(re.findall(r"@[A-Z_]+@", (STICK / "early.sh").read_text()))
        self.assertLessEqual(set(re.findall(r"@[A-Z_]+@", text)), filled)
        config = yaml.safe_load(re.sub(r"@[A-Z_]+@", "x", text))
        self.assertEqual(config["version"], 1)
        yaml.safe_load((ROOT / "etc/cloud/cloud.cfg.d/99-t3os.cfg").read_text())

    @unittest.skipUnless(shutil.which("systemd-analyze"), "needs systemd")
    def test_systemd_accepts_the_units(self):
        for scope in ("system", "user"):
            with self.subTest(scope=scope), tempfile.TemporaryDirectory() as tmp:
                # /bin/true stands in for programs that only a box has.
                for unit in (ROOT / "etc/systemd" / scope).glob("*.*"):
                    if unit.is_file():
                        Path(tmp, unit.name).write_text(re.sub(
                            r"^(Exec\w+=-?)/usr/(local/s?bin|local/lib/t3os|s?bin)/\S+", r"\1/bin/true", unit.read_text(), flags=re.M))
                units = sorted(map(str, Path(tmp).iterdir()))
                result = subprocess.run(["systemd-analyze", f"--{scope}", "verify", "--man=no", *units],
                                        capture_output=True, text=True)
                ours = [line for line in result.stderr.splitlines() if tmp in line or
                        any(line.startswith(Path(u).name + ":") for u in units)]
                self.assertEqual(ours, [])

    def test_only_a_vm_turns_off_with_the_power_key(self):
        """A host stops a VM with this key (#96). On a PC, a short press must do nothing."""
        name, folder = "t3os-vm-power-key.service", "/run/systemd/logind.conf.d"
        unit = (ROOT / "etc/systemd/system" / name).read_text()
        self.assertRegex(unit, r"(?m)^ConditionVirtualization=vm$")
        self.assertRegex(unit, r"(?m)^Before=systemd-logind\.service$")
        self.assertRegex((STICK / "late.sh").read_text(), rf"systemctl enable (?:[^\n]*\\\n)*[^\n]*{re.escape(name)}")
        [script] = re.findall(r"^ExecStart=/bin/sh -c '(.*)'$", unit, flags=re.M)
        self.assertIn(folder, script)
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["sh", "-c", script.replace(folder, f"{tmp}/run")], check=True)
            [vm] = Path(tmp, "run").iterdir()
            self.assertEqual(vm.read_text(), "[Login]\nHandlePowerKey=poweroff\n")
        [base] = (ROOT / "etc/systemd/logind.conf.d").iterdir()
        [condition] = re.findall(r"^ExecCondition=/bin/sh -c '(.*)'$", unit, flags=re.M)
        for more, runs in (("", True), ("HandlePowerKey=reboot\n", False), (" HandlePowerKey\t= reboot\n", False),
                           ("#HandlePowerKey=reboot\n", True)):
            shell = condition.replace("systemd-analyze cat-config systemd/logind.conf", "cat")
            done = subprocess.run(["sh", "-c", shell], input=base.read_text() + more, text=True)
            self.assertEqual(done.returncode == 0, runs, more)  # a changed value stays
        self.assertLess(base.name, vm.name)  # logind sorts by name, in /etc and /run together. The last one wins.

    def test_zswap_service_enables_lz4_when_available_and_falls_back_cleanly(self):
        name = "t3os-zswap.service"
        unit = (ROOT / "etc/systemd/system" / name).read_text()
        self.assertRegex(unit, r"(?m)^ConditionPathIsReadWrite=/sys/module/zswap/parameters/enabled$")
        self.assertRegex((STICK / "late.sh").read_text(), rf"systemctl enable (?:[^\n]*\\\n)*[^\n]*{re.escape(name)}")
        [script] = re.findall(r"^ExecStart=/bin/sh -c '(.*)'$", unit, flags=re.M)
        for crypto, expected_comp in (("name : lz4\n", "lz4"), ("name : lzo\n", "lzo")):
            with self.subTest(expected_comp=expected_comp), tempfile.TemporaryDirectory() as tmp:
                params = Path(tmp, "params")
                params.mkdir()
                (params / "compressor").write_text("lzo\n")
                (params / "max_pool_percent").write_text("10\n")
                (params / "shrinker_enabled").write_text("N\n")
                (params / "enabled").write_text("N\n")
                proc_crypto = Path(tmp, "crypto")
                proc_crypto.write_text(crypto)
                cmd = script.replace("/sys/module/zswap/parameters", str(params)).replace("/proc/crypto", str(proc_crypto))
                subprocess.run(["sh", "-c", cmd], check=True)
                self.assertEqual((params / "compressor").read_text().strip(), expected_comp)
                self.assertEqual((params / "max_pool_percent").read_text().strip(), "20")
                self.assertEqual((params / "shrinker_enabled").read_text().strip(), "Y")
                self.assertEqual((params / "enabled").read_text().strip(), "Y")

    def test_browser_service_binds_cdp_to_loopback_and_cleans_only_dead_locks(self):
        unit = (ROOT / "etc/systemd/user/t3os-browser.service").read_text()
        self.assertIn("--remote-debugging-address=127.0.0.1", unit)
        self.assertIn("--remote-debugging-port=9222", unit)
        self.assertIn("--user-data-dir=%h/.local/share/t3os/browser", unit)
        self.assertRegex(unit, r"(?m)^MemoryMax=\S+$")
        self.assertIn("t3os-browser.service", (STICK / "desktop.sh").read_text())
        self.assertIn("t3os-browser.service", (ROOT / "usr/local/sbin/t3os-desktop-setup").read_text())
        [pre] = re.findall(r"^ExecStartPre=/bin/sh -c '(.*)'$", unit, flags=re.M)
        with tempfile.TemporaryDirectory(dir="/tmp", prefix="t3b-") as tmp, socket.socket(socket.AF_UNIX) as x99:
            base = Path(tmp)
            x99_sock = base / "X99"
            x99.bind(str(x99_sock))
            prof = base / ".local/share/t3os/browser"
            prof.mkdir(parents=True)
            real_sock = base / "live.sock"
            real_sock.touch()
            (prof / "SingletonSocket").symlink_to(real_sock)
            (prof / "SingletonLock").write_text("box-1")
            proc_unix = base / "unix"
            # When SingletonSocket is listed in /proc/net/unix, locks stay untouched.
            proc_unix.write_text(f"Num RefCount Protocol Flags Type St Inode Path\n0: 2 0 10000 1 1 99 {real_sock.resolve()}\n")
            cmd = (pre.replace("$$", "$")
                   .replace("%h", str(base))
                   .replace("/tmp/.X11-unix/X99", str(x99_sock))
                   .replace("/proc/net/unix", str(proc_unix)))
            subprocess.run(["sh", "-c", cmd], check=True)
            self.assertTrue((prof / "SingletonLock").exists())
            self.assertEqual(prof.stat().st_mode & 0o777, 0o700)
            # When /proc/net/unix does not list the socket, stale locks are cleared.
            proc_unix.write_text("Num RefCount Protocol Flags Type St Inode Path\n")
            subprocess.run(["sh", "-c", cmd], check=True)
            self.assertFalse((prof / "SingletonLock").exists())
            self.assertFalse((prof / "SingletonSocket").is_symlink())
        # ExecStart adds ANGLE/Vulkan flags only when both a render node and hardware Vulkan GPU exist.
        [start] = re.findall(r"^ExecStart=/bin/sh -c '(.*)'$", unit, flags=re.M)
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            dri = base / "dri"
            dri.mkdir()
            fakebin = base / "bin"
            fakebin.mkdir()
            (fakebin / "google-chrome-stable").write_text("#!/bin/sh\nprintf '%s\\n' \"$@\"\n")
            (fakebin / "google-chrome-stable").chmod(0o755)
            (fakebin / "timeout").write_text("#!/bin/sh\nshift\nexec \"$@\"\n")
            (fakebin / "timeout").chmod(0o755)
            (fakebin / "vulkaninfo").write_text("#!/bin/sh\nprintf '%s\\n' \"$VK_OUT\"\n")
            (fakebin / "vulkaninfo").chmod(0o755)
            start_cmd = (start.replace("$$", "$")
                         .replace("%h", str(base))
                         .replace("/dev/dri/renderD*", f"{dri}/renderD*")
                         .replace("/usr/bin/google-chrome-stable", str(fakebin / "google-chrome-stable")))
            env_base = {"PATH": f"{fakebin}:{os.environ['PATH']}"}
            # Without render node: no Vulkan flags.
            args_no_dri = subprocess.check_output(
                ["sh", "-c", start_cmd], text=True,
                env={**env_base, "VK_OUT": "deviceType = PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU"},
            ).splitlines()
            self.assertNotIn("--use-angle=vulkan", args_no_dri)
            self.assertEqual(args_no_dri[-1], "about:blank")
            # With render node + software llvmpipe only: no Vulkan flags.
            (dri / "renderD128").touch()
            args_sw = subprocess.check_output(
                ["sh", "-c", start_cmd], text=True,
                env={**env_base, "VK_OUT": "deviceType = PHYSICAL_DEVICE_TYPE_CPU"},
            ).splitlines()
            self.assertNotIn("--use-angle=vulkan", args_sw)
            # With render node + integrated/discrete Vulkan GPU: enables ANGLE/Vulkan.
            args_hw = subprocess.check_output(
                ["sh", "-c", start_cmd], text=True,
                env={**env_base, "VK_OUT": "deviceType = PHYSICAL_DEVICE_TYPE_INTEGRATED_GPU"},
            ).splitlines()
            self.assertIn("--use-gl=angle", args_hw)
            self.assertIn("--use-angle=vulkan", args_hw)
            self.assertIn("--enable-features=Vulkan", args_hw)
            self.assertEqual(args_hw[-1], "about:blank")

    def test_wait_online_dropins_use_any_and_bounded_timeout(self):
        expected = (
            ("systemd-networkd-wait-online.service.d/90-t3os.conf", "ExecStart", "/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=30"),
            ("apt-daily.service.d/90-t3os.conf", "ExecStartPre", "-/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=30"),
            ("apt-daily-upgrade.service.d/90-t3os.conf", "ExecStartPre", "-/usr/lib/systemd/systemd-networkd-wait-online --any --timeout=30"),
        )
        for rel, key, value in expected:
            with self.subTest(rel=rel):
                text = (ROOT / "etc/systemd/system" / rel).read_text()
                self.assertIn("[Service]", text)
                self.assertRegex(text, rf"(?m)^{key}=$")
                self.assertRegex(text, rf"(?m)^{key}={re.escape(value)}$")

    def test_the_login_screen_leaves_the_file_of_ubuntu_alone(self):
        """/etc/issue is a config file of base-files. When we change it, its next version stops apt with a question."""
        ours = [path for path in [STICK / "late.sh", *ROOT.rglob("*")] if path.is_file() and
                re.search(r"[>|] */etc/issue(?!\.d/)|sed -i.* /etc/issue(?!\.d/)", path.read_text(errors="ignore"))]
        self.assertEqual(ours, [])

    def test_the_screen_services_run_only_in_the_account_of_t3os(self):
        me = pwd.getpwuid(os.getuid()).pw_name
        other = next(user.pw_name for user in pwd.getpwall() if user.pw_name != me)
        for unit in ("display", "wm", "panel", "spaced", "browser"):
            text = (ROOT / f"etc/systemd/user/t3os-{unit}.service").read_text()
            [script] = re.findall(r"^ExecCondition=/bin/sh -c '(.*)'$", text, re.M)
            for owner, runs in ((f"T3OS_USER={me}\n", True), (f"T3OS_USER={other}\n", False),
                                ("T3OS_USER=no-such-user\n", True), (None, True)):  # a renamed account, an old server
                with self.subTest(unit=unit, owner=owner), tempfile.TemporaryDirectory() as tmp:
                    if owner:
                        Path(tmp, "settings").write_text(owner)
                    command = script.replace("$$", "$").replace("%u", me).replace("/etc/t3os", tmp)
                    done = subprocess.run(["sh", "-c", command], capture_output=True)
                    self.assertEqual(done.returncode == 0, runs)

    def test_programs_are_executable_in_git(self):
        """late.sh sets the modes at the install, but an update takes them from Git (UPDATING.md)."""
        for folder in ("usr/local/bin", "usr/local/sbin", "etc/networkd-dispatcher/routable.d", "etc/update-motd.d"):
            for path in (ROOT / folder).iterdir():
                self.assertTrue(path.stat().st_mode & 0o100, path)

    def test_private_check_catches_capitalized_paths_and_limits_exemptions(self):
        repo = STICK.parent
        with tempfile.TemporaryDirectory() as tmp:
            t = Path(tmp)
            subprocess.run(["git", "init", "-q"], cwd=t, check=True)
            (t / "tests").mkdir()
            shutil.copy2(repo / "tests/private-check.sh", t / "tests/private-check.sh")
            (t / "leak.txt").write_text(
                "/" + "Users/Alice/code\n"
                "/" + "home/user-bob/code\n"
                "box.TailNet." + "ts.net\n"
                "/" + "home/user.name/code\n"
                "/" + "Users/you/code\n"
                "box.example." + "ts.net\n"
            )
            subprocess.run(["git", "add", "."], cwd=t, check=True)
            res = subprocess.run([str(t / "tests/private-check.sh")], cwd=t, capture_output=True, text=True,
                                 env={**os.environ, "PRIVATE_TERMS": ""})
            self.assertEqual(res.returncode, 1, res.stdout + res.stderr)
            self.assertIn("home folder: leak.txt:1", res.stdout)
            self.assertIn("home folder: leak.txt:2", res.stdout)
            self.assertIn("tailnet name: leak.txt:3", res.stdout)
            self.assertIn("home folder: leak.txt:4", res.stdout)
            self.assertNotIn("leak.txt:5", res.stdout)
            self.assertNotIn("leak.txt:6", res.stdout)

    def test_private_check_fails_when_git_grep_errors(self):
        repo = STICK.parent
        result = subprocess.run([str(repo / "tests/private-check.sh")], cwd=repo,
                                env={**os.environ, "PRIVATE_TERMS": "(unclosed"},
                                capture_output=True, text=True)
        self.assertGreater(result.returncode, 1)
        self.assertNotIn("private-check: ok", result.stdout)

    @unittest.skipUnless(shutil.which("systemd-tmpfiles"), "needs systemd")
    def test_the_folder_of_the_screens_goes_only_at_a_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "tmp/t3os-spaces")
            Path(folder, "by-key").mkdir(parents=True)
            for boot, stays in (([], True), (["--boot"], False)):
                subprocess.run(["systemd-tmpfiles", f"--root={tmp}", "--create", "--remove", *boot,
                                ROOT / "etc/tmpfiles.d/t3os-spaces.conf"], check=True)
                self.assertEqual(folder.exists(), stays)

    @unittest.skipUnless(shutil.which("systemd-tmpfiles"), "needs systemd")
    def test_chrome_can_still_hand_links_to_a_running_browser_after_cleanup(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as listener:
            rules = Path(tmp, "tmp.conf")
            rules.write_text("d /tmp - - - 0\n")
            folder = Path(tmp, "tmp/com.google.Chrome.bPC7tw")
            folder.mkdir(parents=True)
            listener.bind(str(folder / "SingletonSocket"))
            listener.listen()
            cookie = folder / "SingletonCookie"
            cookie.symlink_to("placeholder")
            (folder / "other").touch()
            unrelated = folder.parent / "other/SingletonCookie"
            unrelated.parent.mkdir()
            unrelated.symlink_to("placeholder")
            for action, keep in ((["--clean"], True), (["--remove"], True), (["--remove", "--boot"], False)):
                subprocess.run(["systemd-tmpfiles", f"--root={tmp}", *action, rules,
                                ROOT / "etc/tmpfiles.d/t3os-spaces.conf"], check=True)
                self.assertEqual(cookie.is_symlink(), keep)
                self.assertTrue((folder / "SingletonSocket").is_socket())
                self.assertFalse((folder / "other").exists())
                self.assertFalse(unrelated.is_symlink())

    @unittest.skipUnless(shutil.which("systemd-tmpfiles"), "needs systemd")
    def test_running_screens_keep_their_lock_until_reboot(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp, "tmp")
            folder.mkdir()
            # Clean immediately. The boot rule comes from Ubuntu's x11.conf.
            rules = Path(tmp, "tmp.conf")
            rules.write_text("d /tmp - - - 0\nr! /tmp/.X[0-9]*-lock\n")
            live = {99, *range(101, 141)}
            for n in live | {98, 100, 141}:
                (folder / f".X{n}-lock").touch()
            for action, expected in ((["--clean"], live), (["--remove"], live), (["--remove", "--boot"], set())):
                subprocess.run(["systemd-tmpfiles", f"--root={tmp}", *action, rules,
                                ROOT / "etc/tmpfiles.d/t3os-spaces.conf"], check=True)
                self.assertEqual({p.name for p in folder.iterdir()}, {f".X{n}-lock" for n in expected})

    @unittest.skipUnless(shutil.which("systemd-tmpfiles"), "needs systemd")
    def test_ssh_from_ghostty_and_kitty_finds_the_terminal(self):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["systemd-tmpfiles", f"--root={tmp}", "--create", ROOT / "etc/tmpfiles.d/t3os-terminals.conf"], check=True)
            links = {path.name: str(path.readlink()) for path in Path(tmp, "usr/share/terminfo/x").iterdir()}
        self.assertEqual(links, {"xterm-ghostty": "/usr/share/terminfo/g/ghostty", "xterm-kitty": "/usr/share/terminfo/k/kitty"})

    def test_journald_config_bounds_disk_usage_and_retention(self):
        text = (ROOT / "etc/systemd/journald.conf.d/90-t3os.conf").read_text()
        self.assertIn("[Journal]", text)
        self.assertRegex(text, r"(?m)^SystemMaxUse=\d+[MG]$")
        self.assertRegex(text, r"(?m)^MaxRetentionSec=\d+day$")

    @unittest.skipUnless(shutil.which("systemd-tmpfiles"), "needs systemd")
    def test_cleanup_tmpfiles_keeps_spaces_and_chrome_cookies(self):
        with tempfile.TemporaryDirectory() as tmp:
            spaces = Path(tmp, "tmp/t3os-spaces")
            spaces.mkdir(parents=True)
            (spaces / "ctl.sock").touch()
            chrome = Path(tmp, "tmp/com.google.Chrome.abc123")
            chrome.mkdir(parents=True)
            (chrome / "SingletonCookie").symlink_to("placeholder")
            scratch = Path(tmp, "tmp/pytest-of-tester/run1")
            scratch.mkdir(parents=True)
            pw_artifacts = Path(tmp, "tmp/playwright-artifacts-abc/trace.zip")
            pw_artifacts.parent.mkdir(parents=True)
            pw_artifacts.touch()
            pw_download = Path(tmp, "tmp/playwright-download-abc/file.bin")
            pw_download.parent.mkdir(parents=True)
            pw_download.touch()
            pup_profile = Path(tmp, "tmp/puppeteer_dev_profile-abc/cache")
            pup_profile.parent.mkdir(parents=True)
            pup_profile.touch()
            pymp = Path(tmp, "tmp/pymp-xyz/sock")
            pymp.parent.mkdir(parents=True)
            pymp.touch()
            miniflare = Path(tmp, "tmp/miniflare-abc/data")
            miniflare.parent.mkdir(parents=True)
            miniflare.touch()
            npm_iso = Path(tmp, "tmp/t3os-npm-cache-123/index")
            npm_iso.parent.mkdir(parents=True)
            npm_iso.touch()
            pw_work = Path(tmp, "tmp/playwright-work/notes.txt")
            pw_work.parent.mkdir(parents=True)
            pw_work.write_text("keep me")
            # First run the real 2d/1d config: fresh files stay and syntax must pass.
            subprocess.run(["systemd-tmpfiles", f"--root={tmp}", "--clean",
                            ROOT / "etc/tmpfiles.d/t3os-spaces.conf",
                            ROOT / "etc/tmpfiles.d/90-t3os-cleanup.conf"], check=True)
            self.assertTrue(scratch.exists())
            self.assertTrue(pw_artifacts.exists())
            self.assertTrue(pw_download.exists())
            self.assertTrue(pup_profile.exists())
            self.assertTrue(pymp.exists())
            self.assertTrue(miniflare.exists())
            self.assertTrue(npm_iso.exists())
            # Simulate elapsed age (systemd checks ctime too, which utime cannot backdate).
            aged = Path(tmp, "90-t3os-cleanup-aged.conf")
            aged.write_text(re.sub(r"\b\d+d$", "0", (ROOT / "etc/tmpfiles.d/90-t3os-cleanup.conf").read_text(), flags=re.M))
            subprocess.run(["systemd-tmpfiles", f"--root={tmp}", "--clean",
                            ROOT / "etc/tmpfiles.d/t3os-spaces.conf", aged], check=True)
            self.assertTrue((spaces / "ctl.sock").exists())
            self.assertTrue((chrome / "SingletonCookie").is_symlink())
            self.assertTrue(pw_work.exists())
            self.assertFalse(scratch.exists())
            self.assertFalse(pw_artifacts.exists())
            self.assertFalse(pw_download.exists())
            self.assertFalse(pup_profile.exists())
            self.assertFalse(pymp.exists())
            self.assertFalse(miniflare.exists())
            self.assertFalse(npm_iso.exists())

    @unittest.skipUnless(shutil.which("tmux"), "needs tmux")
    def test_a_job_in_tmux_does_not_get_the_agent_that_started_the_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            person = {"PATH": os.environ["PATH"], "HOME": tmp, "TMUX_TMPDIR": tmp, "SHELL": "/bin/sh"}
            agent = dict.fromkeys(("T3OS_AGENT", "T3OS_SCREEN", "T3OS_DISPLAY",
                                   "CLAUDE_CODE_SESSION_ID", "CODEX_THREAD_ID", "ANTIGRAVITY_CONVERSATION_ID"), "/dev/null")
            agent["BASH_ENV"] = "/usr/local/lib/t3os/agent-shell.sh"
            tmux = ["tmux", "-f", str(ROOT / "etc/tmux.conf")]
            # The last one has a server of its own, and a BASH_ENV that is not from t3os.
            try:
                for name, server, env, kept in (("agent", "shared", person | agent, {"T3OS_SCREEN"}),
                                                ("person", "shared", person, set()),
                                                ("own", "own", person | {"BASH_ENV": "/dev/null"}, {"BASH_ENV"})):
                    call = [*tmux, "-L", server]
                    subprocess.run([*call, "new-session", "-d", "-s", name, f"env >'{tmp}/{name}'; tmux wait-for -S {name}; sleep 60"],
                                   env=env, check=True, timeout=10)
                    subprocess.run([*call, "wait-for", name], env=person, check=True, timeout=10)
                    found = {line.split("=", 1)[0] for line in Path(tmp, name).read_text().splitlines()}
                    self.assertIn("HOME", found)
                    self.assertEqual(found & set(agent), kept)
            finally:
                for server in ("shared", "own"):
                    subprocess.run([*tmux, "-L", server, "kill-server"], env=person, capture_output=True)

    def test_background_job_command_keeps_shell_variables(self):
        # Without the option, systemd empties ${VAR} before the shell of the job sees it.
        commands = re.findall(r"`(systemd-run [^`]*)`", (ROOT / "etc/t3os/AGENTS.md").read_text())
        self.assertTrue(commands)
        for command in commands:
            self.assertIn("--expand-environment=no", command.split())

    @unittest.skipUnless(shutil.which("apt-get"), "needs apt")
    def test_kernel_updates_bring_only_the_installed_nvidia_driver(self):
        # Simulate a full upgrade from 26.04 with the kernel and its modules already in 26.10.
        def package(name, version=2, depends="", installed=False):
            fields = "Status: install ok installed\n" if installed else f"Filename: {name}.deb\nSize: 1\n"
            if depends:
                fields += f"Depends: {depends}\n"
            return f"Package: {name}\nVersion: {version}\nArchitecture: amd64\n{fields}\n"

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lists = root / "var/lib/apt/lists"
            lists.mkdir(parents=True)
            config = root / "apt.conf"
            config.write_text(f'Dir "{root}";\nDir::Etc::preferencesparts "{ROOT}/etc/apt/preferences.d";\n'
                              f'Dir::Etc::sourceparts "{ROOT}/etc/apt/sources.list.d";\nDir::State::status "{root}/status";\n'
                              'APT::Architecture "amd64";\nDir::Bin::dpkg "/bin/false";\n')
            # The same kernel can also be available in 26.04, with a different package version.
            (root / "etc/apt").mkdir(parents=True)
            (root / "etc/apt/sources.list").write_text("deb http://archive.ubuntu.com/ubuntu resolute-security restricted\n")
            source = "archive.ubuntu.com_ubuntu_dists_stonking-security_"
            native = source.replace("stonking", "resolute")
            (lists / (source + "Release")).write_text("Suite: stonking-security\nCodename: stonking\n")
            (lists / (native + "Release")).write_text("Suite: resolute-security\nCodename: resolute\n")
            kernel = "linux-image-generic-hwe-26.04-edge"
            image = "linux-image-7.3.0-27-generic"
            (lists / (source + "main_binary-amd64_Packages")).write_text(package(kernel, depends=image) + package(image))
            modules = {}
            keep = ["nvidia-driver-580", "linux-modules-nvidia-615-open-generic-hwe-26.04-edge",
                    "linux-modules-nvidia-580-7.3.0-23-generic"]
            restricted = "".join(package(name) for name in keep)
            local = ""
            for driver in ("580", "620-open"):
                meta = f"linux-modules-nvidia-{driver}-generic-hwe-26.04-edge"
                module = f"linux-modules-nvidia-{driver}-7.3.0-27-generic"
                extra = ["linux-objects-nvidia-580-7.3.0-27-generic", "linux-signatures-nvidia-7.3.0-27-generic"]
                deps = extra if driver == "580" else []
                modules[meta] = [module, *deps]
                restricted += package(meta, depends=module + " (= 2)") + package(module, depends=", ".join([image, *deps]))
                restricted += "".join(package(name) for name in deps)
                local += package(meta, "2~26.04", module + " (= 2~26.04)") + package(module, "2~26.04")
            (lists / (source + "restricted_binary-amd64_Packages")).write_text(restricted)
            (lists / (native + "restricted_binary-amd64_Packages")).write_text(local)
            for meta in (None, *modules):
                with self.subTest(meta=meta):
                    installed = [kernel, *keep, meta] if meta else [kernel]
                    (root / "status").write_text("".join(package(name, 1, installed=True) for name in installed))
                    result = subprocess.run(["apt-get", "-s", "--no-remove", "dist-upgrade"], capture_output=True,
                                            text=True, env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "APT_CONFIG": str(config)})
                    self.assertEqual(result.returncode, 0, result.stderr)
                    expected = [kernel, image] + ([meta, *modules[meta]] if meta else [])
                    self.assertCountEqual(re.findall(r"^Inst (\S+)", result.stdout, re.M), expected, result.stdout)

    @unittest.skipUnless(shutil.which("apt-get"), "needs apt")
    def test_apt_get_waits_for_another_agent_to_finish_installing(self):
        import fcntl
        import os
        import select
        import time

        tools = ["apt-get"] + (["apt"] if shutil.which("apt") else [])
        for tool in tools:
            with self.subTest(tool=tool), tempfile.TemporaryDirectory() as tmp:
                for folder in ("var/lib/dpkg/updates", "var/lib/apt/lists/partial", "var/cache/apt/archives/partial"):
                    Path(tmp, folder).mkdir(parents=True)
                dpkg = Path(tmp, "var/lib/dpkg")
                (dpkg / "status").write_text("Package: t3os-test\nStatus: install ok installed\n"
                                             "Architecture: all\nVersion: 1\n\n")
                conf = Path(tmp, "apt.conf")
                conf.write_text(f'Dir "{tmp}";\nDir::Etc::parts "{ROOT}/etc/apt/apt.conf.d";\n'
                                f'Dir::State::status "{dpkg}/status";\nDir::Bin::dpkg "/bin/false";\n')
                with (dpkg / "lock-frontend").open("w") as lock:
                    fcntl.lockf(lock, fcntl.LOCK_EX)
                    proc = subprocess.Popen(
                        [tool, "-o", "quiet=0", "install", "-y", "t3os-test"],
                        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                        env={"PATH": "/usr/bin:/bin", "LC_ALL": "C", "APT_CONFIG": str(conf)})
                    self.addCleanup(proc.communicate)
                    self.addCleanup(proc.kill)
                    # apt/apt-get prints the lock path while waiting, without a newline.
                    deadline = time.monotonic() + 5
                    progress = b""
                    while os.fsencode(lock.name) not in progress:
                        remaining = deadline - time.monotonic()
                        if remaining <= 0 or not select.select([proc.stdout], [], [], remaining)[0]:
                            self.fail(f"{tool} did not report waiting for the lock within 5 seconds")
                        chunk = proc.stdout.read1(4096)
                        self.assertTrue(chunk, f"{tool} exited without reporting a lock wait")
                        progress += chunk
                    self.assertIn(b"Waiting for cache lock:", progress)
                out, _ = proc.communicate(timeout=10)
                self.assertEqual(proc.returncode, 0, out.decode(errors="replace"))

    def test_needrestart_apt_lock_scope_timeout_and_playwright_guidance(self):
        nr = (ROOT / "etc/needrestart/conf.d/90-t3os.conf").read_text()
        self.assertRegex(nr, r"(?m)^\$nrconf\{restart\}\s*=\s*'l';\s*$")
        self.assertNotIn("/run/t3os-firstboot", nr)
        if shutil.which("perl"):
            res = subprocess.run(["perl", "-c", str(ROOT / "etc/needrestart/conf.d/90-t3os.conf")],
                                 capture_output=True, text=True)
            self.assertEqual(res.returncode, 0, res.stderr)

        lock_cfg = (ROOT / "etc/apt/apt.conf.d/55t3os-lock").read_text()
        self.assertIn('Binary::apt::DPkg::Lock::Timeout "600";', lock_cfg)
        self.assertIn('Binary::apt-get::DPkg::Lock::Timeout "600";', lock_cfg)

        scope_cfg = (ROOT / "etc/systemd/user/t3code-.scope.d/10-t3os.conf").read_text()
        self.assertRegex(scope_cfg, r"(?m)^TimeoutStopSec=15s$")

        sysctl_cfg = (ROOT / "etc/sysctl.d/90-t3os.conf").read_text()
        self.assertRegex(sysctl_cfg, r"(?m)^vm\.page-cluster\s*=\s*0$")
        self.assertRegex(sysctl_cfg, r"(?m)^net\.core\.default_qdisc\s*=\s*fq$")
        self.assertRegex(sysctl_cfg, r"(?m)^net\.ipv4\.tcp_congestion_control\s*=\s*bbr$")

        bbr_modules = (ROOT / "etc/modules-load.d/90-t3os-bbr.conf").read_text()
        self.assertRegex(bbr_modules, r"(?m)^sch_fq$")
        self.assertRegex(bbr_modules, r"(?m)^tcp_bbr$")

        agents_md = (ROOT / "etc/t3os/AGENTS.md").read_text()
        self.assertIn('channel: "chrome"', agents_md)
        self.assertIn("--no-remove", agents_md)

    def test_every_link_to_this_repo_is_the_right_one(self):
        """Runtime tools stay on upstream releases; only fork install docs link the fork."""
        repo, owners = STICK.parent, {}
        expected = {
            "README.md": {"pingdotgg", "Apfelkringel"},
            "docs/setup-by-hand.md": {"pingdotgg", "Apfelkringel"},
            "site/public/index.html": {"pingdotgg", "Apfelkringel"},
            "tests/test_site.py": {"Apfelkringel"},
        }
        for path in repo.rglob("*"):
            name = path.relative_to(repo)
            if path.is_file() and not {".git", ".cache", "__pycache__", ".audit"} & set(name.parts):
                found = re.findall(r"github(?:usercontent)?\.com[/:](?:repos/)?([\w-]+)/t3os\b", path.read_text(errors="ignore"))
                if found:
                    owners[str(name)] = set(found)
        unexpected = {name: who for name, who in owners.items() if who != expected.get(name, {"pingdotgg"})}
        self.assertEqual(unexpected, {})
        for name in ("README.md", "docs/setup-by-hand.md", "site/public/index.html", "bin/t3os-doctor", "stick/root/usr/local/bin/t3os"):
            self.assertIn(name, owners)

    def test_every_release_says_what_an_installed_box_needs(self):
        """An agent updates a box from these notes (UPDATING.md)."""
        text = (STICK.parent / "CHANGELOG.md").read_text()
        releases = re.split(r"^## (?=v\d)", text, flags=re.M)[1:]
        self.assertTrue(releases)
        for release in releases:
            version = release.split()[0]
            part = re.search(r"^### On a box you already have\n+(.*?)(?=^#|\Z)", release, flags=re.M | re.S)
            self.assertTrue(part, version)
            if part[1].strip() == "Nothing.":
                continue
            items = re.split(r"^\*\*(?=[a-z0-9-]+: )", part[1], flags=re.M)
            self.assertEqual(items[0].strip(), "", version)
            for item in items[1:]:
                for field in ("Why", "Do", "Restarts", "Check"):
                    self.assertRegex(item, rf"(?m)^- {field}: \S", f"{version} {item.splitlines()[0]}")


if __name__ == "__main__":
    unittest.main()
