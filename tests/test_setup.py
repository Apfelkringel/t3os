"""Run setup scripts with simulated disks, network and services."""
import fcntl
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

STICK = Path(__file__).resolve().parents[1] / "stick"


class FlashTests(unittest.TestCase):
    def flash(self, scenario, expected="USB 16G", built=False, system="Linux"):
        # No system binaries in PATH. The fake block device is an ordinary file.
        script = (STICK / "flash.sh").read_text().replace("-b /dev/$disk", "-f $disk")
        disk = "disk999" if system == "Darwin" else "test"
        mocks = r"""
dirname() { echo .; }
date() { :; }
mkdir() { :; }
python3() { "$python" "$@"; }
cat() { /bin/cat "$@"; }
uname() { echo "$system"; }
grep() { /usr/bin/grep "$@"; }
sed() { /usr/bin/sed "$@"; }
tr() { /usr/bin/tr "$@"; }
diskutil() {
    case "$1" in
      info)
        name=USB bytes=10
        if [[ $scenario == changed && -e queried ]]; then name=Other; fi
        if [[ $scenario == unknown ]]; then bytes=unknown; fi
        : >queried
        printf '   %s\n' "Device / Media Name:  $name" "Protocol:  USB" "Device Location:  External" \
                "Disk Size:  16G ($bytes Bytes)"
        if [[ $scenario == failed && -e unmounted ]]; then return 1; fi ;;
      unmountDisk) : >unmounted ;;
      eject) [[ $scenario != eject ]] ;;
    esac
}
tee() { read -r line; echo "$line" >"$1"; }
lsblk() {
    case "$2" in
      TRAN,TYPE*)
        if [[ $scenario == changed && -z $mounted ]]; then echo "usb disk Other 16G"
        else echo "usb disk USB 16G"; fi ;;
      SIZE)
        case "$scenario" in
          small) echo 9 ;; unknown) return 1 ;; failed) echo 10; return 1 ;; *) echo 10 ;;
        esac ;;
      MODEL,SIZE) echo "USB          16G" ;;
      NAME,SIZE,LABEL*) echo "test 16G PHOTOS" ;;
      NAME,TYPE,MOUNTPOINTS)
        echo "/dev/test disk"
        if [[ $scenario == probe ]]; then return 1; fi
        if [[ $scenario == root ]]; then echo "/dev/test1 part /"; return; fi
        if [[ $scenario == holder ]]; then echo "/dev/dm-0 crypt"; return; fi
        echo "/dev/test1 part ${mounted:-}"
        ;;
      *) return 1 ;;
    esac
}
sudo() {
    echo "$1"
    if [[ $scenario == replaced && ( $1 == -v || $1 == -n ) ]]; then
        /bin/mv replacement image
    fi
    if [[ $1 == umount ]]; then
        [[ $scenario != busy ]] || return 1
        if [[ $scenario != remounted ]]; then mounted=; fi
    elif [[ $1 == bash || $1 == python3 ]]; then
        case "$scenario" in
          replaced) /bin/cat ;;
          INT|HUP|TERM)
            printf '4 bytes\r'
            until [[ $(<.cache/flash.status) == writing* ]]; do :; done
            kill -s "$scenario" 0 ;; # like a terminal, to the script and all it started
        esac
    elif [[ $1 == eject ]]; then
        [[ $scenario != eject ]]
    fi
}
mounted=/media/usb
PATH=/nonexistent
"""
        with tempfile.TemporaryDirectory() as tmp:
            Path(tmp, ".cache").mkdir()
            Path(tmp, "test").touch()
            Path(tmp, ".cache/t3os-0.0.1-alpha-67b8cca.iso" if built else "image").write_bytes(b"first iso\n")
            Path(tmp, "replacement").write_bytes(b"other image\n")
            if scenario == "two":
                Path(tmp, ".cache/t3os-second.iso").write_bytes(b"second")
            if scenario == "incomplete":
                Path(tmp, ".cache/building").touch()
            args = [expected] if expected else []
            # Non-interactive bash cannot trap signals that were ignored on entry
            # (such as SIGHUP under nohup or agent runners), so restore default
            # handlers before execing bash without fork/preexec_fn.
            bash = shutil.which("bash") or "bash"
            cmd = [
                sys.executable, "-S", "-c",
                "import os, signal, sys;"
                " [signal.signal(s, signal.SIG_DFL) for s in (signal.SIGINT, signal.SIGHUP, signal.SIGTERM)];"
                " os.execvp(sys.argv[1], sys.argv[1:])",
                bash, "-c", mocks + script, "flash", disk, *args,
            ]
            env = {"scenario": scenario, "system": system, "ISO": "" if built else "image", "python": sys.executable}
            with Path(tmp, ".cache/flash.lock").open("a") as lock:
                if scenario == "writing":
                    fcntl.flock(lock, fcntl.LOCK_EX)
                    Path(tmp, ".cache/flash.status").write_text("writing: 22%")
                result = subprocess.run(cmd, cwd=tmp, env=env, stdin=subprocess.DEVNULL, capture_output=True,
                                        text=True, start_new_session=True, timeout=10)
            status = Path(tmp, ".cache/flash.status").read_text()
            if scenario == "writing":
                self.assertEqual(status, "writing: 22%")
            else:
                self.assertTrue(status.startswith("wrote and verified" if result.returncode == 0 else "failed:"))
            return result

    def test_write_only_after_verified_unmount(self):
        result = self.flash("ok")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("umount\npython3", result.stdout)
        for case in ("busy", "remounted", "probe", "root", "holder", "changed", "small"):
            with self.subTest(case=case):
                result = self.flash(case)
                self.assertNotEqual(result.returncode, 0)
                self.assertNotIn("python3", result.stdout)

    def test_the_status_file_follows_the_write_and_the_check(self):
        text = (STICK / "flash.sh").read_text()
        progress = text[text.index("progress() {"):text.index("\n}\n", text.index("progress() {")) + 3]
        # What dd prints on Linux and on macOS, with half of 4.1 GB done, and then all of it.
        linux = "\r2050000000 bytes (2.1 GB, 1.9 GiB) copied, 1 s, 41 MB/s", "\n19+1 records in\n4100000000 bytes (4.1 GB) copied, 2 s"
        macos = "  2050000000 bytes (2.1 GB, 1.9 GiB) transferred 1.0s, 41 MB/s\r", "\n19+1 records out\n4100000000 bytes transferred in 2.0 secs"
        for half, full in (linux, macos):
            for said, last in ((half, "writing: 50% of 4.1 GB"), (half + full, "writing: 100% of 4.1 GB"),
                               (half + full + "\nt3os: checking\n" + half, "checking: 50% of 4.1 GB")):
                with self.subTest(said=said), tempfile.TemporaryDirectory() as tmp:
                    subprocess.run(["bash", "-c", f"set -euo pipefail\nstatus={tmp}/status\n{progress}progress 4100000000"],
                                   input=said, text=True, check=True, capture_output=True)
                    self.assertEqual(Path(tmp, "status").read_text(), last + "\n")

    def test_only_write_the_drive_that_was_confirmed_at_its_known_size(self):
        for system in ("Darwin", "Linux"):
            for case in ("changed", "failed", "unknown"):
                with self.subTest(system=system, case=case):
                    result = self.flash(case, system=system)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertNotIn("bash", result.stdout)
                    self.assertNotIn("python3", result.stdout)

    def test_a_stopped_write_ends_the_status_file(self):  # flash() reads the file
        for system in ("Linux", "Darwin"):
            for case in ("INT", "HUP", "TERM"):
                with self.subTest(system=system, case=case):
                    self.assertNotEqual(self.flash(case, system=system).returncode, 0)

    def test_a_hup_stop_works_when_the_runner_ignores_sighup(self):
        previous = signal.signal(signal.SIGHUP, signal.SIG_IGN)
        try:
            for system in ("Linux", "Darwin"):
                with self.subTest(system=system):
                    self.assertNotEqual(self.flash("HUP", system=system).returncode, 0)
        finally:
            signal.signal(signal.SIGHUP, previous)

    def test_a_closed_terminal_stops_the_write(self):  # even when dd gets no signal
        text = (STICK / "flash.sh").read_text()
        progress = text[text.index("progress() {"):text.index("\n}\n", text.index("progress() {")) + 3]
        write = "for _ in 1 2 3 4 5; do printf '4 bytes\\r'; sleep 0.1; done; echo >finished"
        with tempfile.TemporaryDirectory() as tmp:
            terminal, stdout = os.openpty()
            os.close(terminal)
            try:
                result = subprocess.run(["bash", "-c", f"set -o pipefail\nstatus=status\n{progress}{{ {write}; }} | progress 10"],
                                        cwd=tmp, stdout=stdout, stderr=subprocess.DEVNULL)
            finally:
                os.close(stdout)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse(Path(tmp, "finished").exists())

    def test_a_failed_eject_does_not_fail_a_verified_drive(self):
        for system in ("Linux", "Darwin"):
            with self.subTest(system=system):
                self.assertEqual(self.flash("eject", system=system).returncode, 0)

    def test_the_confirmed_image_stays_open_even_when_another_build_replaces_it(self):
        for system in ("Linux", "Darwin"):
            result = self.flash("replaced", system=system)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("first iso", result.stdout)
            self.assertNotIn("other image", result.stdout)

    def test_verify_reads_the_whole_drive_after_flushing_it(self):
        code = (STICK / "flash.sh").read_text().split("<<'PYTHON'", 1)[1].split("\n", 1)[1].split("\nPYTHON\n", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            image, drive = Path(tmp, "image"), Path(tmp, "drive")
            image.write_bytes(b"a" * 8192)
            damage_last = 'if [ "$damage" = yes ]; then printf X | /bin/dd of=drive bs=1 seek=8191 conv=notrunc; fi'
            for tool, body in (("dd", "cat"), ("blockdev", damage_last)):
                script = f'#!/bin/sh\necho "{tool} $*" >>log\n' + body
                Path(tmp, tool).write_text(script)
                Path(tmp, tool).chmod(0o755)
            for damage, size in (("no", 8192), ("yes", 8192), ("no", 4096)):
                drive.write_bytes(b"untouched")
                with image.open("rb") as source:
                    result = subprocess.run([sys.executable, "-c", code, str(drive), str(drive),
                                             str(size), str(image.stat().st_mtime_ns)],
                                            cwd=tmp, stdin=source, env={"PATH": f"{tmp}:/usr/bin:/bin", "damage": damage},
                                            capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, damage == "no" and size == 8192, result.stderr)
                if size != 8192:
                    self.assertEqual(drive.read_bytes(), b"untouched")
            log = Path(tmp, "log").read_text()
        self.assertRegex(log, r"^dd .*\nblockdev --flushbufs \S+/drive\ndd ")

    def test_finds_the_iso_that_build_made(self):
        result = self.flash("ok", built=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_an_active_write_keeps_its_progress(self):
        result = self.flash("writing")
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("umount", result.stdout)

    def test_does_not_guess_between_images(self):
        result = self.flash("two", built=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("umount", result.stdout)

    def test_an_incomplete_build_requires_an_explicit_image(self):
        self.assertNotEqual(self.flash("incomplete", built=True).returncode, 0)
        self.assertEqual(self.flash("incomplete").returncode, 0)

    def test_no_write_without_a_yes_to_this_disk(self):
        for expected in ("", "Backup Plus 8T"):
            with self.subTest(expected=expected):
                result = self.flash("ok", expected)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("test 16G PHOTOS", result.stdout)
                self.assertNotIn("umount", result.stdout)
                self.assertNotIn("python3", result.stdout)


class NetworkTests(unittest.TestCase):
    def test_bad_wifi_never_reaches_netplan_at_boot(self):
        script = (STICK / "root/usr/local/sbin/t3os-wifi").read_text()
        script = script.replace("/sys/class/", "./").replace("/etc/t3os/", "./")
        script = script.replace("file=/etc/netplan/", "file=./")
        mocks = r"""
udevadm() { :; }
netplan() {
    echo "$1"
    if [ "$1" = generate ]; then
        [ "$2" = --root-dir ] && grep -q 'long enough' "$3/etc/netplan/61-t3os-wifi.yaml"
    elif [ "$1" = apply ]; then
        [ ! -e offline ] || return 5
        # Netplan requests 0640 for root:systemd-network files, subject to the caller's umask.
        python3 -c 'import os; os.close(os.open("lan.network", os.O_CREAT | os.O_WRONLY, 0o640))'
    fi
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            def boot(password, success=True):
                Path(tmp, "wifi.yaml").write_text(
                    f'      access-points:\n        "Home":\n          password: "{password}"\n')
                result = subprocess.run(["sh", "-c", mocks + script], cwd=tmp, capture_output=True, text=True)
                self.assertEqual(result.returncode == 0, success, result.stderr)
                return result.stdout.splitlines()

            Path(tmp, "net/wlan0").mkdir(parents=True)
            live = Path(tmp, "61-t3os-wifi.yaml")
            self.assertEqual(boot("short77", False), ["generate"])
            self.assertFalse(live.exists())
            self.assertEqual(boot("long enough"), ["generate", "apply"])
            self.assertEqual(live.stat().st_mode & 0o777, 0o600)
            self.assertEqual(Path(tmp, "lan.network").stat().st_mode & 0o777, 0o640)
            good = live.read_text()
            self.assertEqual(boot("long enough"), [])
            self.assertEqual(boot("short77", False), ["generate"])
            self.assertEqual(live.read_text(), good)
            offline = Path(tmp, "offline")
            offline.touch()
            self.assertEqual(boot("long enough again", False), ["generate", "apply"])
            self.assertEqual(live.read_text(), good)
            offline.unlink()
            self.assertEqual(boot("long enough"), ["generate", "apply"])
            self.assertEqual(boot("long enough"), [])
            self.assertEqual(boot("long enough again"), ["generate", "apply"])

    def test_filtered_ping_and_prolonged_outage(self):
        script = (STICK / "root/usr/local/sbin/net-watchdog").read_text()
        script = script.replace("/run/net-watchdog.count", "count")
        mocks = r"""
ip() { echo 'default via 192.0.2.1'; }
ping() { return 1; }
curl() { test "$https" = up; }
resolvectl() { :; }
timeout() { shift; "$@"; }
tailscale() { echo "{\"BackendState\": \"${state:-Running}\"}"; }
logger() { :; }
systemctl() { if [ "$1" = -q ]; then [ -z "$disabled" ]; else echo "$*"; fi; }
netplan() { echo "$*"; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            def check(https, state="Running", disabled=""):
                return subprocess.check_output(["sh", "-c", mocks + script], cwd=tmp,
                                               env={"https": https, "state": state, "disabled": disabled}, text=True)
            Path(tmp, "count").write_text("1")
            self.assertEqual(check("up"), "")
            self.assertEqual(Path(tmp, "count").read_text().strip(), "0")
            for state in ("NeedsLogin", "NeedsMachineAuth", "Stopped"):  # `tailscale down` is Stopped
                self.assertEqual(check("up", state), "", state)
            self.assertEqual(check("up", "NoState"), "restart tailscaled\n")
            self.assertEqual(check("up", "NoState", disabled="yes"), "")
            off = "".join(check("down", disabled="yes") for _ in range(8))
            self.assertEqual(off.count("apply"), 3)
            self.assertNotIn("tailscaled", off)
            Path(tmp, "count").write_text("0")
            actions = "".join(check("down") for _ in range(10))
            self.assertEqual(actions.count("apply"), 4)
            self.assertNotIn("reboot", actions)

    def test_gateway_choice_and_repair_failures(self):
        script = (STICK / "root/usr/local/sbin/net-watchdog").read_text().replace("/run/net-watchdog.count", "count")
        mocks = r"""
ip() { if [ "$1" = -6 ]; then echo "$v6"; else echo "$v4"; fi; }
ping() { echo "$3" >>pings; [ "$3" = "$alive" ]; }
curl() { return 1; }
logger() { :; }
timeout() { echo "$reply"; }
systemctl() { [ "$1" = -q ] || { echo "$*"; return 5; }; }
netplan() { echo "$*"; return "$netplan_rc"; }
"""
        def check(v4="", v6="", alive="1.1.1.1", reply='{"BackendState":"Running"}', n=0, apply=0):
            with tempfile.TemporaryDirectory() as tmp:
                Path(tmp, "count").write_text(str(n))
                result = subprocess.run(["sh", "-c", mocks + script], cwd=tmp, capture_output=True, text=True,
                                        env={"PATH": os.environ["PATH"], "v4": v4, "v6": v6, "alive": alive,
                                             "reply": reply, "netplan_rc": str(apply)})
                return result.returncode, result.stdout.splitlines(), Path(tmp, "pings").read_text().splitlines()

        self.assertEqual(check("default dev ppp0", "default dev wg0"), (0, [], ["1.1.1.1"]))
        for via in ("fe80::1", "inet6 fe80::1"):
            self.assertEqual(check("default via 192.0.2.1", f"default via {via} dev eth0", "fe80::1%eth0"),
                             (0, [], ["192.0.2.1", "fe80::1%eth0"]))
        self.assertEqual(check(v6="default via 2001:db8::1 dev eth0", alive="2001:db8::1"), (0, [], ["2001:db8::1"]))
        self.assertEqual(check(reply='{"BackendState": "Starting"}')[:2], (0, []))
        bad = '{"BackendState":"NoState","peer":{"BackendState": "Running"}}'
        self.assertEqual(check(reply=bad)[:2], (5, ["restart tailscaled"]))
        self.assertEqual(check(alive="", n=3)[:2], (5, ["apply", "restart tailscaled"]))
        self.assertEqual(check(alive="", n=1, apply=7)[:2], (7, ["apply"]))

    def test_a_tailscaled_that_hangs_is_restarted(self):
        script = (STICK / "root/usr/local/sbin/net-watchdog").read_text()
        script = script.replace("/run/net-watchdog.count", "count")
        mocks = r"""
ip() { echo 'default via 192.0.2.1'; }
ping() { :; }
logger() { :; }
timeout() { return 124; }
tailscale() { sleep 60; }
systemctl() { [ "$1" = -q ] || echo "$*"; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            out = subprocess.check_output(["sh", "-c", mocks + script], cwd=tmp, text=True, timeout=10)
        self.assertEqual(out, "restart tailscaled\n")

    def test_dns_failure_while_gateway_is_up_flushes_and_restarts_resolved(self):
        script = (STICK / "root/usr/local/sbin/net-watchdog").read_text()
        script = script.replace("/run/net-watchdog.count", "count")
        mocks = r"""
ip() { echo 'default via 192.0.2.1'; }
ping() { return 0; }
timeout() { shift; "$@"; }
tailscale() { echo '{"BackendState":"Running"}'; }
logger() { :; }
resolvectl() {
  if [ "$1" = query ]; then [ "$dns" = up ]; else echo "resolvectl $*" >>actions; fi
}
systemctl() {
  if [ "$1" = -q ]; then return 0; fi
  echo "systemctl $*" >>actions
}
netplan() { echo "netplan $*" >>actions; }
"""
        with tempfile.TemporaryDirectory() as tmp:
            def run_once(dns):
                log = Path(tmp, "actions")
                log.write_text("")
                out = subprocess.check_output(["sh", "-c", mocks + script], cwd=tmp,
                                              env={"dns": dns}, text=True)
                self.assertEqual(out, "")
                return log.read_text()

            self.assertEqual(run_once("down"), "")
            self.assertEqual(Path(tmp, "count.dns").read_text().strip(), "1")
            self.assertEqual(run_once("down"), "resolvectl flush-caches\n")
            self.assertEqual(run_once("down"), "resolvectl flush-caches\n")
            self.assertEqual(run_once("down"), "resolvectl flush-caches\nsystemctl try-restart systemd-resolved\n")
            self.assertEqual(run_once("up"), "")
            self.assertEqual(Path(tmp, "count.dns").read_text().strip(), "0")

    def test_wifi_that_is_soft_blocked_gets_unblocked_at_every_boot(self):
        script = (STICK / "root/usr/local/sbin/t3os-wifi").read_text()
        for path in ("/sys/class", "/etc/t3os", "file=/etc"):
            script = script.replace(path, path.replace("/", "./", 1))
        with tempfile.TemporaryDirectory() as tmp:
            for folder in ("sys/class/net/wlp2s0", "etc/t3os", "etc/netplan"):
                Path(tmp, folder).mkdir(parents=True)
            Path(tmp, "etc/t3os/wifi.yaml").write_text("      access-points: {}\n")
            radios = {"rfkill0": "wlan", "rfkill1": "wlan", "rfkill2": "bluetooth"}
            for applied in ("generate\napply\n", ""):  # the second boot changes no file
                for radio, kind in radios.items():
                    folder = Path(tmp, "sys/class/rfkill", radio)
                    folder.mkdir(parents=True, exist_ok=True)
                    (folder / "type").write_text(kind + "\n")
                    (folder / "soft").write_text("1\n")
                out = subprocess.check_output(["sh", "-c", 'udevadm() { :; }\nnetplan() { echo "$1"; }\n' + script], cwd=tmp, text=True)
                self.assertEqual(out, applied)
                soft = [Path(tmp, "sys/class/rfkill", radio, "soft").read_text().strip() for radio in radios]
                self.assertEqual(soft, ["0", "0", "1"])


class HardwareWatchdogTests(unittest.TestCase):
    def test_cpu_service_reports_a_failed_core_but_sets_the_others(self):
        unit = (STICK / "root/etc/systemd/system/cpu-performance.service").read_text()
        command = re.search(r"^ExecStart=/bin/sh -c '(.*)'$", unit, re.M).group(1)
        with tempfile.TemporaryDirectory() as tmp:
            files = [Path(tmp, f"cpu{i}/cpufreq/scaling_governor") for i in range(2)]
            for f in files:
                f.parent.mkdir(parents=True)
            for broken in (None, 0, 1):
                for i, f in enumerate(files):
                    if f.is_dir():
                        f.rmdir()
                    f.unlink(missing_ok=True)
                    if broken == i:
                        f.mkdir()
                    else:
                        f.write_text("powersave")
                result = subprocess.run(["sh", "-c", command.replace("/sys/devices/system/cpu", ".")],
                                        cwd=tmp, capture_output=True)
                self.assertEqual(result.returncode == 0, broken is None, result.stderr)
                self.assertTrue(all(f.read_text() == "performance\n" for f in files if f.is_file()))

    def test_a_watchdog_that_restarts_the_pc_is_not_loaded_again(self):
        unit = (STICK / "root/etc/systemd/system/hw-watchdog-load.service").read_text()
        with tempfile.TemporaryDirectory() as tmp:
            state = str(Path(tmp, "t3os"))  # a PC with only /var/lib/t3box/done
            def commands(name):
                return "".join(f"{line} || exit\n" for line in re.findall(rf"^{name}=-?(.*)$", unit, re.M))
            script = commands("ExecCondition") + commands("ExecStartPre") + commands("ExecStart")
            stop = commands("ExecStop").replace("/var/lib/t3os", state)
            for name, code in (("modprobe", "echo loaded"), ("sleep", ":"), ("sync", ":")):
                Path(tmp, name).write_text(f"#!/bin/sh\n{code}\n")
                Path(tmp, name).chmod(0o755)

            def start():
                return subprocess.run(["sh", "-c", script.replace("/var/lib/t3os", state)], text=True, stdout=subprocess.PIPE,
                                      env={"PATH": f"{tmp}:{os.environ['PATH']}"}).stdout
            self.assertEqual(start(), "loaded\n")
            self.assertEqual(start(), "")  # the PC restarted before ExecStop
            note = Path(state, "watchdog-try")
            os.utime(note, (note.stat().st_mtime + 400 * 86400,) * 2)  # written with a wrong clock
            self.assertEqual(start(), "")
            os.utime(note, (note.stat().st_mtime - 432 * 86400,) * 2)
            self.assertEqual(start(), "loaded\n")
            subprocess.run(["sh", "-c", stop], check=True)
            self.assertEqual(start(), "loaded\n")


class KernelCheckTests(unittest.TestCase):
    def test_finds_a_crash_of_the_running_kernel_with_any_flags(self):
        for flags, found in (("Not tainted 7.3.0-15-generic", True),
                             ("Tainted: G        W           7.3.0-15-generic", True),
                             ("Tainted: P           OE      7.3.0-15-generic", True),
                             ("Tainted: G        W           7.3.0-9-generic", False)):
            with self.subTest(flags=flags), tempfile.TemporaryDirectory() as tmp:
                log = Path(tmp, "var/lib/systemd/pstore/1766200000/000/dmesg.txt")
                log.parent.mkdir(parents=True)
                log.write_text(f"<1>BUG: kernel NULL pointer dereference\n<4>CPU: 3 PID: 9 Comm: sh {flags} #15-Ubuntu\n")
                subprocess.run(["bash", STICK / "root/usr/local/sbin/t3os-kernel-check", tmp, "7.3.0-15-generic"],
                               capture_output=True)
                self.assertEqual(Path(tmp, "run/t3os-kernel-error").exists(), found)


class ConfigTests(unittest.TestCase):
    def test_a_hash_sign_inside_a_value_is_no_comment(self):
        script, stop, _ = (STICK / "build.sh").read_text().partition("# After the settings, because")
        self.assertTrue(stop)
        code = script.rsplit("<<'PY'\n", 1)[1].split("\nPY\n")[0]

        def read(line):
            with tempfile.TemporaryDirectory() as tmp:
                config = Path(tmp, "build.env")
                config.write_text(line + "\n")
                result = subprocess.run([sys.executable, "-c", code, config], env={"HOME": tmp}, text=True, capture_output=True)
                return result.stdout.rstrip("\n") if result.returncode == 0 else None

        for line, setting in (("WIFI_PASS=secret#1234", "WIFI_PASS=secret#1234"), ("WIFI_SSID=Office#5G # don't", "WIFI_SSID=Office#5G"),
                              ("WIFI_SSID='a #b'#c", "WIFI_SSID=a #b#c"), ("WIFI_SSID=a #b", "WIFI_SSID=a"),
                              ("  # WIFI_SSID=don't", ""), ("", ""), ("WIFI_SSID=a b", None), ("WIFI_SSID='a", None), ('""', None)):
            with self.subTest(line=line):
                self.assertEqual(read(line), setting)

    def test_settings_are_literal_and_environment_wins(self):
        # Stop before fetching or preparing the ISO.
        script, stop, _ = (STICK / "build.sh").read_text().partition("\nfetch_iso\n")
        self.assertTrue(stop)
        script += '\nprintf "%s\\n" "$WIFI_SSID" "$user" "$T3OS_NAME"'
        name = """Joe's "PC" #1"""
        with tempfile.TemporaryDirectory() as tmp:
            # With `bash -c`, the script takes the current folder for stick/.
            for item in ("bin", "docs", "README.md", "UPDATING.md"):
                Path(tmp, item).symlink_to(STICK.parent / item)
            Path(tmp, "VERSION").write_text(f"version=0.0.1\nstage=alpha\ncommit={'a' * 40}\n")
            stick = Path(tmp, "stick")
            stick.mkdir()
            Path(stick, "build.env").write_text(
                'WIFI_SSID="Café $5 $(touch executed)"\nT3OS_USER=other\n'
                f'T3OS_NAME={shlex.quote(name)} # comment')
            result = subprocess.check_output(
                ["bash", "-c", script], cwd=stick, text=True,
                env={"HOME": tmp, "T3OS_CONFIG": "build.env", "T3OS_USER": "example",
                     "T3OS_TIMEZONE": "UTC"})
            self.assertEqual(result.splitlines(), ["Café $5 $(touch executed)", "example", name])
            self.assertFalse(Path(stick, "executed").exists())

            script = script.rpartition("\n")[0] + '\necho "${!1:-},${!2:-}"'
            pairs = (("SSH_KEYS_FILE", "GITHUB_USER"), ("T3OS_HOSTNAME", "T3OS_HOSTNAME_PREFIX"),
                     ("WIFI_PASS_FILE", "WIFI_PASS"), ("TS_AUTHKEY_FILE", "TS_AUTHKEY"))
            for key, other in (*pairs, *(pair[::-1] for pair in pairs)):
                value, winner = ("/dev/null" if name.endswith("_FILE") else "example" for name in (key, other))
                Path(stick, "build.env").write_text(f"{key}={value}\n")
                for env, expected in (({other: winner}, f",{winner}"), ({other: ""}, f"{value},")):
                    with self.subTest(key=key, env=env):
                        result = subprocess.check_output(
                            ["bash", "-c", script, "build.sh", key, other], cwd=stick, text=True,
                            env={"HOME": tmp, "T3OS_CONFIG": "build.env", "T3OS_USER": "example",
                                 "T3OS_TIMEZONE": "UTC", **env})
                        self.assertEqual(result.strip(), expected)


    def test_no_wifi_name_is_longer_than_32_bytes(self):
        code = (STICK / "build.sh").read_text().split("wifi.yaml\" <<'PY'\n")[1].split("\nPY\n")[0]

        def names(ssid):
            result = subprocess.run(["bash", "-c", 'python3 -c "$0" "$1" 3<<<password', code, ssid],
                                    text=True, capture_output=True)
            return re.findall(r'^        "(.*)":$', result.stdout, re.M)

        self.assertEqual(names("Sam's Wi-Fi"), ["Sam's Wi-Fi", "Sam’s Wi-Fi"])
        self.assertEqual(names("Grandma and Grandpa's House 2.4G"), ["Grandma and Grandpa's House 2.4G"])
        self.assertEqual(names("x" * 33), [])


class SecretTests(unittest.TestCase):
    def test_a_mistyped_account_email_is_not_saved(self):
        # Whoever owns the address can control the PC.
        good = "sam@example.com"
        for typed, saved in ((f"{good}\n{good}\n", good), (f"{good}\nsma@example.com\n", None),
                             ("sam\nsam\n", None), ("\n\n", None)):
            with self.subTest(typed=typed), tempfile.TemporaryDirectory() as tmp:
                result = subprocess.run(["bash", str(STICK / "secret.sh"), "t3-email"], input=typed, text=True,
                                        capture_output=True, env={"PATH": "/usr/bin:/bin", "HOME": tmp})
                file = Path(tmp, ".config/t3os/secrets/t3-email")
                self.assertEqual(file.read_text() if file.exists() else None, saved)
                self.assertEqual(result.returncode == 0, saved is not None)
                self.assertNotIn("example.com", result.stdout + result.stderr)


class WaitTests(unittest.TestCase):
    """One answer per try, and optionally a second PC that always gives the same answer."""

    def wait(self, *answers, args=("box", "-i", "key"), second="", find=""):
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            (tmp / "second").write_text(second)
            for number, answer in enumerate(answers):
                (tmp / f"answer{number}").write_text(answer)
            mocks = """
cd "$TMP"
dirname() { echo "$TMP"; }
sleep() { ((SECONDS += 200)); }
"""
            (tmp / "ssh").write_text("""#!/bin/bash
[[ " $* " == *" -i key "* || $NO_KEY ]] || exit 1
address=${*: -2:1}
if [[ -s second && $address == "sam@$(sed -n 1p second)" ]]; then sed 1d second; exit; fi
n=$(cat n 2>/dev/null || echo 0)
[[ -s answer$n ]] || { echo $((n + 1)) >n; exit 255; }
[[ $address == "sam@$(sed -n 1p "answer$n")" ]] || exit 255
echo $((n + 1)) >n
sed 1d "answer$n"
""")
            (tmp / "ssh").chmod(0o755)
            (tmp / "find.sh").write_text('#!/bin/bash\n' + find + '\nsed -n "1s/$/ lan/p" "$TMP/answer$(cat "$TMP/n" 2>/dev/null || echo 0)"\n'
                                         'sed -n "1s/$/ lan/p" "$TMP/second"\n')
            (tmp / "find.sh").chmod(0o755)
            script = mocks + (STICK / "wait.sh").read_text()
            return subprocess.run(["bash", "-c", script, "wait", "sam", "build-1", *args],
                                  env={"NO_KEY": "" if "key" in args else "1", "TMP": str(tmp), "HOME": str(tmp), "PATH": f"{tmp}:{os.environ['PATH']}"}, capture_output=True, text=True)

    def test_only_a_temporary_search_failure_gets_retried(self):
        answer = "192.0.2.5\nbuild-1\nbox\nready: x\nrestarted\n"
        result = self.wait(answer, find='[ -f searched ] || { touch searched; exit 1; }')
        self.assertEqual(result.returncode, 0, result.stderr)
        failed = self.wait(answer, find='echo "no host key" >&2; exit 2')
        self.assertNotEqual(failed.returncode, 0)
        self.assertIn("no host key", failed.stderr)
        self.assertNotIn("90 minutes", failed.stderr)

    def test_it_follows_the_steps_and_a_new_address_until_the_last_restart(self):
        result = self.wait("192.0.2.5\nbuild-1\nt3os\nfirst boot pending\n", "192.0.2.5\nbuild-1\nbox\ninstalling packages\n",
                           "192.0.2.5\nbuild-1\nbox\nready: ssh sam@box\n", "", "", "",
                           "192.0.2.9\nbuild-1\nbox\nready: ssh sam@box\n", "192.0.2.9\nbuild-1\nbox\nready: ssh sam@box\nrestarted\n")
        self.assertEqual(result.returncode, 0, result.stderr)
        said = [line.split("min  ")[-1] for line in result.stdout.splitlines()]
        for text in ("first boot pending", "installing packages", "ready: ssh sam@box"):
            self.assertEqual(said.count(text), 1, said)
        self.assertEqual(said[-1], "ready: 192.0.2.9")

    def test_it_says_when_something_is_missing(self):
        for step, code in (("ready: ssh sam@box (no Tailscale key on the stick: local network only)", 0),
                           ("ready: ssh sam@box (Tailscale not joined: invalid key)", 2), ("", 2),
                           ("dev tools incomplete (see tools.log): ssh sam@box", 2), ("installing Codex", 2)):
            with self.subTest(step=step):
                answer = f"192.0.2.5\nbuild-1\nbox\n{step}\nrestarted\n"
                result = self.wait(answer)
                self.assertEqual(result.returncode, code, result.stdout)
                self.assertIn(step, result.stdout.splitlines()[-2])
                self.assertEqual(result.stdout.splitlines()[-1], "ready: 192.0.2.5")

    def test_a_pc_can_be_called_t3os(self):
        answer = "192.0.2.5\nbuild-1\nt3os\nready: x\nrestarted\n"
        self.assertEqual(self.wait(answer, answer, args=("t3os", "-i", "key")).returncode, 0)

    def test_a_pc_still_called_t3os_does_not_hide_the_named_pc(self):
        pending = "192.0.2.5\nbuild-1\nt3os\nfirst boot pending\n"
        ready = "192.0.2.9\nbuild-1\nbox\nready: ssh sam@box\nrestarted\n"
        result = self.wait(*[pending] * 30, second=ready)
        self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.9"), result.stdout)

    def test_an_already_ready_pc_after_a_temporary_name_is_still_skipped(self):
        new = "192.0.2.5\nbuild-1\nt3os\nfirst boot pending\n"
        ready = "192.0.2.5\nbuild-1\nbox\nready: ssh sam@box\nrestarted\n"
        old = "192.0.2.9\nbuild-1\nother\nready: ssh sam@other\nearlier\nrestarted\n"
        silent = "192.0.2.5\n"  # Still discovered, but no reply until it has a name.
        result = self.wait(new, *[silent] * 4, ready, second=old, args=())
        self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.5"), result.stdout)

    def test_the_name_and_the_ssh_options_can_be_left_out(self):
        for args in ((), ("box",), ("-i", "key"), ("", "-i", "key")):
            with self.subTest(args=args):
                result = self.wait("192.0.2.5\nbuild-1\nbox\ninstalling\n", *["192.0.2.5\nbuild-1\nbox\nready: x\nrestarted\n"] * 2, args=args)
                self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.5"), result.stdout + result.stderr)

    def test_without_a_name_it_does_not_take_a_pc_that_was_ready_before(self):
        silent = "192.0.2.5\n"  # found, but too busy to answer
        old = "192.0.2.5\nbuild-1\nbox-1\nready: x\nearlier\nrestarted\n"
        new = "192.0.2.9\nbuild-1\nbox-2\nready: x\nrestarted\n"
        for answers in ((old, old, new.replace("restarted\n", ""), new), (silent, old, new), (silent, silent, old, old, new)):
            with self.subTest(answers=answers):
                result = self.wait(*answers, args=("-i", "key"))
                self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.9"), result.stdout)
                self.assertIn("skipping box-1 (already ready)", result.stdout)
        # One that restarts while we wait is ours, also when it was silent until then. A name always counts.
        for answers, args in (((silent, silent, new.replace(".9", ".5")), ()), ((silent, old), ("box-1",))):
            with self.subTest(answers=answers, args=args):
                result = self.wait(*answers, args=args)
                self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.5"), result.stdout)

    def test_the_pc_says_when_its_last_restart_was(self):
        ask = (STICK / "wait.sh").read_text().split('"$user@$address" \'\n', 1)[1].split("' </dev/null", 1)[0]
        with tempfile.TemporaryDirectory() as tmp:
            for name, text in {"etc/t3os/build-id": "build-1\n", "etc/issue": "Ubuntu\n  t3os: ready: x\n",
                               "var/lib/t3os/done": "", "proc/uptime": "300.25 1200.50\n"}.items():
                Path(tmp, name).parent.mkdir(parents=True, exist_ok=True)
                Path(tmp, name).write_text(text)
            for waited, condition, age, end in ((269, "no", 60, "earlier\nrestarted\n"), (270, "no", 60, "restarted\n"),
                                                 (269, "yes", 60, ""), (270, "no", 3600, "earlier\nrestarted\n")):
                with self.subTest(waited=waited, condition=condition, age=age):
                    code = re.sub(r"/(etc|var|proc)/", rf"{tmp}/\1/", ask.replace("""'"$((SECONDS + 30))"'""", str(waited + 30)))
                    mocks = f"systemctl() {{ echo {condition}; }}; hostname() {{ echo box; }}\nstat() {{ echo $(($(date +%s) - {age})); }}\n"
                    result = subprocess.run(["bash", "-c", mocks + code],
                                            capture_output=True, text=True)
                    self.assertEqual(result.stdout, "build-1\nbox\nready: x\n" + end, result.stderr)
            Path(tmp, "etc/issue.d").mkdir()
            Path(tmp, "etc/issue.d/t3os.issue").write_text("  t3os: incomplete\n")
            result = subprocess.run(["bash", "-c", mocks + code], capture_output=True, text=True)
            self.assertEqual(result.stdout, "build-1\nbox\nincomplete\n" + end, result.stderr)

    def test_it_leaves_a_pc_that_gets_another_name(self):
        # Two PCs from one stick. The first one found is not the one that we wait for.
        first, second = "192.0.2.5\nbuild-1\n", "192.0.2.9\nbuild-1\nbox\nready: x\nrestarted\n"
        # Without a name, it stays with the first one that it sees, also when another PC gets the address.
        result = self.wait(first + "box\ninstalling\n", first + "box\ninstalling\n", *[first + "other\nready\nrestarted\n"] * 4,
                           second, second, args=("-i", "key"))
        self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.9"), result.stdout)
        result = self.wait(first + "t3os\nfirst boot pending\n", *[first + "other\nready\nrestarted\n"] * 4, second, second)
        self.assertEqual((result.returncode, result.stdout.splitlines()[-1]), (0, "ready: 192.0.2.9"), result.stdout)

    def test_it_does_not_take_another_pc(self):
        for answer in ("192.0.2.5\nbuild-0\nbox\nready: x\nrestarted\n", "192.0.2.5\nbuild-1\nother\nready\nrestarted\n",
                       "192.0.2.5\nbuild-1\nt3os\nready: x\nrestarted\n"):
            with self.subTest(answer=answer):
                result = self.wait(*[answer] * 40)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("192.0.2.5", result.stdout)


class DesktopTests(unittest.TestCase):
    def test_only_a_proven_missing_group_can_restart_the_user_manager(self):
        body = (STICK / "desktop.sh").read_text()
        script = body[body.index("# One VNC password"):body.index("\n# Older versions set DISPLAY")]
        mocks = r"""
set -eo pipefail
id() { echo 1000; }
systemctl() {
    case "$*" in
        show*) echo 700; [[ $scenario != nopid ]] ;;
        "--user daemon-reload") echo reload ;;
        "--user start t3os-spaced") echo start ;;
        *) return 1 ;;
    esac
}
ps() { echo "$groups"; [[ $scenario != unknown ]]; }
sudo() { echo restarted; }
t3os-space() { [[ $1 == when-idle ]] && shift && echo reserve && "$@"; }
sleep() { :; }
r() {
    case "$1" in
        "test -s "*vncpasswd) return 1 ;;
        *"vncpasswd -f"*) echo password ;;
        *) (eval "$1") ;;
    esac
}
"""
        for scenario, groups in (("ready", "audio,video,render,kvm"), ("video", "render,kvm"),
                                 ("kvm", "render,video"), ("render", "audio,video,kvm"), ("force", "render,kvm"),
                                 ("unknown", "audio"), ("nopid", "audio"), ("empty", "")):
            with self.subTest(scenario=scenario), tempfile.TemporaryDirectory() as home:
                env = {"scenario": scenario, "groups": groups, "T3OS_HOME": home, "FORCE": "1" if scenario == "force" else ""}
                Path(home, "vnc-password").write_text("temporary")
                result = subprocess.run(["bash", "-c", mocks + script], env=env, text=True, capture_output=True)
                self.assertEqual(result.returncode == 0, scenario not in ("unknown", "nopid", "empty"), result.stderr)
                expected = ["password"]
                if scenario in ("video", "kvm", "render"):
                    expected += ["reload", "start", "reserve", "restarted"]
                elif scenario == "force":
                    expected.append("restarted")
                self.assertEqual(result.stdout.splitlines(), expected)

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib, which the PC has")
    def test_codex_must_report_an_enabled_desktop(self):
        setup = (STICK / "desktop.sh").read_text().split('echo "== $name: desktop checks"\n')[1]
        with tempfile.TemporaryDirectory() as home:
            config = Path(home) / ".codex/config.toml"
            config.parent.mkdir()
            codex = Path(home) / "codex"
            codex.write_text('#!/bin/sh\necho "$reply"\nexit "$rc"\n')
            codex.chmod(0o755)
            for enabled, reply, rc, ready in ((True, True, 0, True), (False, True, 0, False),
                                             (True, False, 0, False), (True, True, 1, False)):
                config.write_text(f'[mcp_servers.desktop]\nenabled = {str(enabled).lower()}\n'
                                  'command = "/usr/bin/python3"\ndefault_tools_approval_mode = "approve"\n')
                env = {"HOME": home, "PATH": home + os.pathsep + os.environ["PATH"],
                       "reply": json.dumps({"enabled": reply}), "rc": str(rc)}
                command = 'r() { bash -c "$1"; }\n' + setup[setup.rfind("\nr '"):]
                with self.subTest(enabled=enabled, reply=reply, rc=rc):
                    result = subprocess.run(["bash", "-c", command], env=env, text=True, capture_output=True)
                    self.assertEqual(result.returncode == 0, ready, result.stderr)
                    self.assertEqual("codex desktop MCP: ok" in result.stdout, ready)

    def test_claude_keeps_the_old_registration_when_the_new_one_fails(self):
        script = (STICK / "desktop.sh").read_text().split("# Migrate the old Claude registration", 1)[1]
        setup = script[script.index("\nr '"):script.index("\n# Codex")]
        mock = r"""#!/bin/sh
    case "$2" in
        remove) mv desktop old ;;
        add) exit 7 ;;
        add-json) cat >desktop ;;
        *) exit 98 ;;
    esac
"""
        with tempfile.TemporaryDirectory() as home:
            claude = Path(home, "claude")
            claude.write_text(mock)
            claude.chmod(0o755)
            old = {"type": "stdio", "command": "/opt/t3os/desktop-mcp/bin/python",
                   "args": ["/usr/local/lib/t3os/desktop_mcp.py"], "env": {"TEST": "kept"}}
            config = Path(home, ".claude.json")
            config.write_text(json.dumps({"mcpServers": {"desktop": old}}))
            entry = Path(home, "desktop")
            entry.write_text(json.dumps(old))
            setup = setup.replace("bash -lc", "bash -c")
            result = subprocess.run(["bash", "-c", 'r() { bash -c "$1"; }\n' + setup], cwd=home, capture_output=True,
                                    text=True, env={"HOME": home, "PATH": home + os.pathsep + os.environ["PATH"]})
            self.assertNotEqual(result.returncode, 0)
            self.assertTrue(Path(home, "old").exists(), result.stderr)
            self.assertEqual(json.loads(entry.read_text()), old)

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib, which the PC has")
    def test_codex_setup_keeps_edits_and_survives_a_full_disk(self):
        setup = (STICK / "desktop.sh").read_text()
        writer = setup.split("r 'python3 -' <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        edit = r'''
from pathlib import Path
def concurrent(read):
    def first(p, *args, **kwargs):
        text = read(p, *args, **kwargs)
        if p.name == "config.toml" and not Path("saved").exists():
            p.write_text('model = "new"\n')
            Path("saved").touch()
        return text
    return first
Path.read_text = concurrent(Path.read_text)
Path.read_bytes = concurrent(Path.read_bytes)
'''
        full = """
import resource, signal
signal.signal(signal.SIGXFSZ, signal.SIG_IGN)
resource.setrlimit(resource.RLIMIT_FSIZE, (128, 128))
"""
        old = 'model = "old"\n' + "# existing settings\n" * 20
        for prefix, saved in ((edit, 'model = "new"\n'), (full, old)):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                config.write_text(old)
                done = subprocess.run([sys.executable, "-B", "-c", prefix + writer], cwd=home, env={"HOME": home},
                                      capture_output=True, text=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertEqual(config.read_text(), saved)
                self.assertEqual(list(config.parent.iterdir()), [config])

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib, which the PC has")
    def test_an_empty_or_old_desktop_table_gets_a_working_command(self):
        import tomllib
        setup = (STICK / "desktop.sh").read_text()
        writer = setup.split("r 'python3 -' <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        old = "/opt/t3os/desktop-mcp/bin/python"
        for body in ("", f"command='{old}'\n", f'"command" = "{old}" # keep\n',
                     'command = "/usr/bin/python3"\n', 'url = "https://example.test/"\n', 'command = "custom"\n'):
            with self.subTest(body=body), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                config.write_text(f'[mcp_servers.other]\ncommand = "{old}"\n[mcp_servers.desktop]\n' + body)
                subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                servers = tomllib.loads(config.read_text())["mcp_servers"]
                self.assertEqual(servers["other"]["command"], old)
                entry = servers["desktop"]
                self.assertEqual(entry.pop("default_tools_approval_mode"), "approve")
                if "url" in body or "custom" in body:
                    self.assertEqual(entry, tomllib.loads(body))
                else:
                    self.assertEqual(entry, {"command": "/usr/bin/python3",
                                             "args": ["/usr/local/lib/t3os/desktop_mcp.py"],
                                             "env_vars": ["T3OS_DISPLAY"]})

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib, which the PC has")
    def test_codex_passes_the_chosen_display_only_to_our_desktop(self):
        import tomllib
        writer = (STICK / "desktop.sh").read_text().split("r 'python3 -' <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        script = "/usr/local/lib/t3os/desktop_mcp.py"
        example = 'notes = """\nenv_vars = ["example"]\n"""\n'
        other = '[mcp_servers.other]\nenv_vars = ["KEEP"]\n'
        for args, setting, expected in (
            ([script], 'env_vars = []', ["T3OS_DISPLAY"]),
            (["-u", script], '"env_vars" = [ # first\n  "OTHER",\n]', ["T3OS_DISPLAY", "OTHER"]),
            ([script], "env_vars = ['OTHER', 'T3OS_DISPLAY']", ["OTHER", "T3OS_DISPLAY"]),
            ([script], 'env_vars = [{name="T3OS_DISPLAY"}]', [{"name": "T3OS_DISPLAY"}]),
            (["custom.py"], 'env_vars = ["OTHER"]', ["OTHER"]),
        ):
            with self.subTest(setting=setting, args=args), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                body = f'[mcp_servers.desktop]\ncommand = "/usr/bin/python3"\nargs = {json.dumps(args)}\n'
                config.write_text(body + example + setting + " # keep\n" + other)
                for _ in range(2):
                    subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                    text = config.read_text()
                    self.assertIn(example, text)
                    self.assertIn(other, text)
                    self.assertIn(" # keep", text)
                    if "# first" in setting:
                        self.assertIn("# first", text)
                    self.assertEqual(tomllib.loads(text)["mcp_servers"]["desktop"]["env_vars"], expected)

    def test_failed_screen_probe_never_permits_restart(self):
        # Stop at the first write. The preflight must also work with the old client.
        mocks = r"""
ssh() {
    case "${!#}" in
        hostname) echo box ;;
        *ActiveState*) bash -c "${!#}" ;;
        *) echo "started update"; return 1 ;;
    esac
}
systemctl() {
    case "$screens" in
        fresh) echo inactive ;;
        failed) echo failed ;;
        *) echo active ;;
    esac
}
t3os-space() {
    if [[ $1 == list ]]; then
        [[ $screens != live ]] || echo "1 :101"
        [[ $screens != unknown ]]
        return
    fi
    [[ "$*" == "when-idle true" ]] || return 99
    [[ $screens != old_client ]] || return 2
    [[ $screens == idle ]]
}
export -f systemctl t3os-space
tar() { return 1; }
"""
        script = mocks + (STICK / "desktop.sh").read_text()
        for screens in ("fresh", "idle", "live", "unknown", "failed", "old_client", "old_daemon", "starting"):
            for force in ("", "1"):
                with self.subTest(screens=screens, force=force):
                    result = subprocess.run(["bash", "-c", script, "desktop", "box"],
                                            env={"screens": screens, "FORCE": force}, text=True, capture_output=True)
                    allowed = force == "1" or screens in ("fresh", "idle")
                    self.assertEqual("started update" in result.stdout, allowed, result.stderr)
                    if not allowed:
                        self.assertNotEqual(result.returncode, 0)
                        self.assertIn("FORCE=1", result.stderr)
                        self.assertIn("close live apps", result.stderr)

    def test_the_main_screen_does_not_replace_a_forward_of_the_user(self):
        share = (STICK / "desktop.sh").read_text().split("restart t3os-panel t3os-spaced'\n", 1)[1] \
            .split("\n# Migrate the old Claude registration", 1)[0]
        mocks = """
r() { bash -c "$1"; }
tailscale() { if [[ $* == "serve status --json" ]]; then echo "$forwards"; else echo "$*" >&2; fi; }
export -f tailscale
"""
        for forward, command, message in ((None, "serve --bg --tcp 5999 tcp://localhost:5999\n", ""),
                                          ("localhost:5999", "", ""),
                                          ("localhost:8080", "", "VNC not shared: this box already forwards port 5999")):
            other = {"TCPForward": "localhost:5999"}  # the main screen on another port
            forwards = {"TCP": {"5914": other, "5999": {"TCPForward": forward}, "6000": other}} if forward else {}
            with self.subTest(forward=forward):
                result = subprocess.run(["bash", "-c", mocks + share], text=True, capture_output=True, check=True,
                                        env={"forwards": json.dumps(forwards, indent=2), "PATH": os.environ["PATH"]})
                self.assertEqual(result.stderr, command)
                self.assertTrue(result.stdout.startswith(message) and bool(result.stdout) == bool(message), result.stdout)

    @unittest.skipIf(sys.version_info < (3, 11), "needs tomllib, which the PC has")
    def test_codex_keeps_one_desktop_table(self):
        import tomllib
        writer = (STICK / "desktop.sh").read_text().split("r 'python3 -' <<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        old, new = 'command = "/opt/t3os/desktop-mcp/bin/python"\n', 'command = "/usr/bin/python3"\n'
        key = 'default_tools_approval_mode = "approve"'
        for header in ("", "[mcp_servers.desktop]\n", "[mcp_servers.desktop] # desktop\n", "  [mcp_servers.desktop]\n",
                       '[mcp_servers.desktop] # was command = "/opt/t3os/desktop-mcp/bin/python"\n',
                       '[mcp_servers."desktop"]\n', "[mcp_servers . desktop]\n", """ [ "mcp_servers"\t.'desktop' ] # desktop\n"""):
            with self.subTest(header=header), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                config.write_text(header and header + "  " + old)
                for _ in range(2):
                    subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                text = config.read_text()
                self.assertEqual(text.count("[mcp_servers.desktop]"), 1, text)
                self.assertEqual(text.count(key), 1, text)
                self.assertIn(header.partition("#")[2], text)
                self.assertIn(("\n  " if header else "\n") + new, text)
                self.assertEqual(tomllib.loads(text)["mcp_servers"]["desktop"]["command"], "/usr/bin/python3")
                # The setting of another server does not count.
                config.write_text(f"[mcp_servers.desktop]\n  [mcp_servers.x]\n  {key}\n")
                subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                self.assertEqual(config.read_text().count(key), 2)
        # Only the desktop server gets the setting, also after a comment with its name, and at the end of the file.
        for text in (f'[mcp_servers.x]\n{key.replace("approve", "ask")}\n# [mcp_servers.desktop]\n[mcp_servers."desktop"]\ncommand = "y"\n',
                     '[mcp_servers.x]\n# [mcp_servers.desktop]\n', 'model = "m"\n[mcp_servers.desktop.env]\nA = "1"\n[mcp_servers.desktop]'):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                config.write_text(text)
                subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                before, after = tomllib.loads(text), tomllib.loads(config.read_text())
                self.assertEqual(after["mcp_servers"].pop("desktop")["default_tools_approval_mode"], "approve")
                before["mcp_servers"].pop("desktop", None)
                self.assertEqual(after, before)
        for quote in ('"""', "'''"):
            example = f'instructions = {quote}\n[mcp_servers.desktop]\n{old}{quote}\n'
            for real in ("", "[mcp_servers.desktop]\n" + old,
                         "[mcp_servers.desktop]\nnotes = " + quote + "\n" + old + quote + "\n" + old):
                with self.subTest(real=real, quote=quote), tempfile.TemporaryDirectory() as home:
                    config = Path(home) / ".codex/config.toml"
                    config.parent.mkdir()
                    config.write_bytes((example + real).replace("\n", "\r\n").encode())
                    subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, check=True)
                    after = config.read_bytes().decode()
                    self.assertTrue(after.startswith(example.replace("\n", "\r\n")))
                    server = tomllib.loads(after)["mcp_servers"]["desktop"]
                    self.assertEqual(server["command"], "/usr/bin/python3")
                    self.assertEqual(server["default_tools_approval_mode"], "approve")
                    if "notes" in server:
                        self.assertEqual(server["notes"], old)
        for text in ('[mcp_servers]\ndesktop = { command = "x" }\n', '[mcp_servers.desktop]\n[mcp_servers."desktop"]\n',
                     'mcp_servers = "wrong"\n', 'mcp_servers.desktop = false\n', 'instructions = """unfinished'):
            with self.subTest(text=text), tempfile.TemporaryDirectory() as home:
                config = Path(home) / ".codex/config.toml"
                config.parent.mkdir()
                config.write_text(text)
                done = subprocess.run([sys.executable, "-c", writer], env={"HOME": home}, capture_output=True)
                self.assertNotEqual(done.returncode, 0)
                self.assertNotIn(b"Traceback", done.stderr)
                self.assertEqual(config.read_text(), text)

    def test_desktop_restores_the_main_screen_after_each_viewer_resize(self):
        script = (STICK / "desktop.sh").read_text()
        setup = script[script.index("r 'systemctl --user daemon-reload &&\n"):script.index("\n# Tailscale would")]
        # As Xvnc does after a viewer changed the size: the name 1440x900 is in use, but not on VNC-0.
        # A mode of our own stays, and a second --addmode works.
        mocks = r"""
r() { eval "$1"; }
restart() { eval "$1"; }
systemctl() { if [[ $2 == restart ]]; then echo restarted; fi; }
openbox() { :; }
xdpyinfo() { echo "  dimensions:    $size pixels (264x174 millimeters)"; }
xrandr() {
    case "$1" in
        --newmode) [[ $2 != 1440x900 && $2 != "$ours" ]] && ours=$2 ;;
        --addmode) [[ $2 == VNC-0 && $3 == "$ours" ]] ;;
        --output) [[ $2 == VNC-0 && $4 == "$ours" ]] && echo restored ;;
    esac
}
"""
        for size, output in (("1000x660", ["restored", "restarted"] * 2), ("1440x900", ["restarted"] * 2)):
            with self.subTest(size=size):
                result = subprocess.run(["bash", "-c", mocks + setup + " &&\n" + setup], env={"size": size},
                                        text=True, capture_output=True)
                self.assertEqual((result.returncode, result.stdout.splitlines()), (0, output), result.stderr)

    def test_desktop_reconfigures_running_openbox_without_restarting_wm(self):
        script = (STICK / "desktop.sh").read_text()
        restart_fn = script[script.index("restart() {\n"):script.index("\n# Setup adds the user")]
        refresh = script[script.index("r 'systemctl --user daemon-reload &&\n"):script.index("\n# Tailscale would")]
        mocks = r"""
set -euo pipefail
r() { (eval "$1"); }
systemctl() {
    case "$*" in
        "--user -q is-active t3os-wm") [[ $wm_state == active ]] ;;
        "--user -q is-active dbus") return 1 ;;
        "--user show-environment") ;;
        "--user set-environment BASH_ENV=/usr/local/lib/t3os/agent-shell.sh") echo "set-env:BASH_ENV" ;;
        "--user enable --now "*) shift 3; echo "enable:$*" ;;
        "--user restart "*) shift 2; echo "restart:$*" ;;
        "--user daemon-reload") ;;
        *) return 1 ;;
    esac
}
t3os-space() {
    [[ $1 == when-idle ]] || return 99
    shift
    echo "when-idle"
    "$@"
}
xdpyinfo() { echo "  dimensions:    1440x900 pixels"; }
openbox() {
    echo "openbox:$DISPLAY:$*"
    [[ $ob_rc == 0 ]]
}
"""
        cases = (
            ("rerun", "active", "", "0", 0,
             ["set-env:BASH_ENV",
              "enable:t3os-display t3os-wm t3os-panel t3os-spaced",
              "openbox::99:--reconfigure",
              "when-idle",
              "restart:t3os-panel t3os-spaced"]),
            ("fresh", "inactive", "", "0", 0,
             ["set-env:BASH_ENV",
              "enable:t3os-display t3os-wm t3os-panel t3os-spaced",
              "when-idle",
              "restart:t3os-panel t3os-spaced"]),
            ("rerun_force", "active", "1", "0", 0,
             ["set-env:BASH_ENV",
              "enable:t3os-display t3os-wm t3os-panel t3os-spaced",
              "openbox::99:--reconfigure",
              "restart:t3os-panel t3os-spaced"]),
            ("reconfigure_fails", "active", "", "1", 1,
             ["set-env:BASH_ENV",
              "enable:t3os-display t3os-wm t3os-panel t3os-spaced",
              "openbox::99:--reconfigure"]),
        )
        for name, wm_state, force, ob_rc, rc, expected in cases:
            with self.subTest(case=name):
                result = subprocess.run(
                    ["bash", "-c", mocks + restart_fn + "\n" + refresh],
                    env={"wm_state": wm_state, "FORCE": force, "ob_rc": ob_rc},
                    text=True, capture_output=True,
                )
                self.assertEqual(result.returncode, rc, result.stderr)
                self.assertEqual(result.stdout.splitlines(), expected, result.stderr)

    def test_desktop_updates_user_manager_path_only_when_local_bin_is_missing(self):
        script = (STICK / "desktop.sh").read_text()
        restart_fn = script[script.index("restart() {\n"):script.index("\n# Setup adds the user")]
        refresh = script[script.index("r 'systemctl --user daemon-reload &&\n"):script.index("\n# Tailscale would")]
        mocks = r"""
set -euo pipefail
r() { (eval "$1"); }
systemctl() {
    case "$*" in
        "--user -q is-active t3os-wm") return 1 ;;
        "--user -q is-active dbus") return 1 ;;
        "--user show-environment")
            printf 'BASH_ENV=/usr/local/lib/t3os/agent-shell.sh\nPATH=%s\n' "$mgr_path" ;;
        "--user set-environment PATH="*) echo "set-env:${3#PATH=}" ;;
        "--user enable --now "*|"--user restart "*|"--user daemon-reload") ;;
        *) return 1 ;;
    esac
}
t3os-space() { shift; "$@"; }
xdpyinfo() { echo "  dimensions:    1440x900 pixels"; }
"""
        missing = subprocess.run(
            ["bash", "-c", mocks + restart_fn + "\n" + refresh],
            env={"HOME": "/home/tester", "mgr_path": "/usr/bin:/bin", "FORCE": "1"},
            text=True, capture_output=True,
        )
        self.assertEqual(missing.returncode, 0, missing.stderr)
        self.assertIn("set-env:/home/tester/.local/bin:", missing.stdout)
        self.assertTrue(missing.stdout.strip().endswith(":/usr/bin:/bin"))

        partial = subprocess.run(
            ["bash", "-c", mocks + restart_fn + "\n" + refresh],
            env={"HOME": "/home/tester", "mgr_path": "/home/tester/.local/bin:/usr/bin", "FORCE": "1"},
            text=True, capture_output=True,
        )
        self.assertEqual(partial.returncode, 0, partial.stderr)
        new_path = partial.stdout.strip().removeprefix("set-env:")
        parts = new_path.split(":")
        self.assertEqual(parts.count("/home/tester/.local/bin"), 1)
        self.assertIn("/home/tester/.local/share/vite-plus/bin", parts)
        self.assertIn("/home/tester/.bun/bin", parts)

        all_dirs = ":".join([
            "/home/tester/.local/bin", "/home/tester/.cargo/bin", "/home/tester/go/bin",
            "/home/tester/.local/share/vite-plus/bin", "/home/tester/.local/share/pnpm/bin",
            "/home/tester/.bun/bin", "/home/tester/.opencode/bin", "/home/tester/.vite-plus/bin",
            "/usr/bin",
        ])
        present = subprocess.run(
            ["bash", "-c", mocks + restart_fn + "\n" + refresh],
            env={"HOME": "/home/tester", "mgr_path": all_dirs, "FORCE": "1"},
            text=True, capture_output=True,
        )
        self.assertEqual(present.returncode, 0, present.stderr)
        self.assertEqual(present.stdout.strip(), "")

        # Quoted PATH from systemd (spaces in custom directories) must be unquoted without keeping quotes.
        for quoted, expected_tail in (
            ('"/home/tester/my tools:/home/tester/.local/bin:/usr/bin"', '/home/tester/my tools:/home/tester/.local/bin:/usr/bin'),
            ("'/home/tester/my tools:/home/tester/.local/bin:/usr/bin'", '/home/tester/my tools:/home/tester/.local/bin:/usr/bin'),
            ("$'/home/tester/my\\'s tools:/home/tester/.local/bin:/usr/bin'", "/home/tester/my's tools:/home/tester/.local/bin:/usr/bin"),
        ):
            with self.subTest(quoted=quoted):
                spaced = subprocess.run(
                    ["bash", "-c", mocks + restart_fn + "\n" + refresh],
                    env={"HOME": "/home/tester", "mgr_path": quoted, "FORCE": "1"},
                    text=True, capture_output=True,
                )
                self.assertEqual(spaced.returncode, 0, spaced.stderr)
                out_path = spaced.stdout.strip().removeprefix("set-env:")
                self.assertTrue(out_path.endswith(":" + expected_tail), out_path)
                self.assertEqual(out_path.split(":").count("/home/tester/.local/bin"), 1)
                self.assertNotIn('"', out_path)

        # Malformed quoting or invalid \x escapes must fail closed without calling set-environment.
        for bad_quoted in ('"/unclosed', "$'\\x1'", "$'\\xZZ'", "$'\\u12'"):
            with self.subTest(bad_quoted=bad_quoted):
                bad = subprocess.run(
                    ["bash", "-c", mocks + restart_fn + "\n" + refresh],
                    env={"HOME": "/home/tester", "mgr_path": bad_quoted, "FORCE": "1"},
                    text=True, capture_output=True,
                )
                self.assertNotEqual(bad.returncode, 0)
                self.assertNotIn("set-env:", bad.stdout)

        # If systemctl --user show-environment fails, never overwrite PATH with defaults.
        fail_mocks = mocks.replace(
            'printf \'BASH_ENV=/usr/local/lib/t3os/agent-shell.sh\\nPATH=%s\\n\' "$mgr_path" ;;',
            'return 1 ;;',
        )
        failed_env = subprocess.run(
            ["bash", "-c", fail_mocks + restart_fn + "\n" + refresh],
            env={"HOME": "/home/tester", "FORCE": "1"},
            text=True, capture_output=True,
        )
        self.assertNotEqual(failed_env.returncode, 0)
        self.assertNotIn("set-env:", failed_env.stdout)


class GitHubSetupTests(unittest.TestCase):
    def test_final_checks_fail_without_a_login_or_the_authentication_message(self):
        # Run the final remote command with simulated replies from GitHub.
        mocks = r"""
gh() { :; }
ssh() {
    case "${!#}" in
        hostname) echo box ;;
        *known_hosts*) cat >/dev/null ;;
        *"gh api user"*) bash -c '
            gh() { [[ $gh_code == 0 ]] && echo octocat || { echo "gh: Bad credentials (HTTP 401)" >&2; return 1; }; }
            git() { :; }
            ssh() { echo "$ssh_reply" >&2; return "$ssh_code"; }
        '"${!#}" ;;
    esac
}
"""
        script = mocks + (STICK / "github.sh").read_text()
        greeting = "Hi octocat! You've successfully authenticated, but GitHub does not provide shell access."
        for gh_code, ssh_code, ssh_reply, error in ((0, 1, greeting, None),
                                                    (0, 255, "Permission denied (publickey).", "Permission denied (publickey)."),
                                                    (1, 1, greeting, "gh: Bad credentials (HTTP 401)")):
            with self.subTest(gh_code=gh_code, ssh_code=ssh_code):
                env = {"GIT_NAME": "Tester", "GIT_EMAIL": "tester@example.org", "gh_code": str(gh_code),
                       "ssh_reply": ssh_reply, "ssh_code": str(ssh_code)}
                result = subprocess.run(["bash", "-c", script, "github", "box"], env=env, text=True, capture_output=True)
                if error:
                    self.assertNotEqual(result.returncode, 0, result.stdout)
                    self.assertIn(error, result.stderr)
                else:
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertIn("successfully authenticated", result.stdout)

    STUBS = {
        "ssh": """[ "$HOME" = "$BOX" ] || HOME=$BOX exec bash -c "${!#}"
echo "$SSH"; exit 1""",
        "hostname": "echo box",
        "gh": """case "$1 $2" in
"api meta") echo "github.com ssh-ed25519 AAAA" ;;
"api user/ssh_signing_keys") [ -n "$SCOPE" ] || { echo "gh: Not Found (HTTP 404)" >&2; exit 1; } ;;
"api user") [ -n "$LOGIN" ] || { echo "gh: Bad credentials" >&2; exit 1; }; echo "$LOGIN" ;;
esac""",
    }

    def setup_box(self, **env):
        """Runs github.sh. Returns its result, the git config of the box, and the temporary files that are left."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp = Path(tmp)
            for name in ("bin", "box", "here", "tmp"):
                (tmp / name).mkdir()
            for name, text in self.STUBS.items():
                (tmp / "bin" / name).write_text(f"#!/bin/bash\n{text}\n")
                (tmp / "bin" / name).chmod(0o755)
            result = subprocess.run(["bash", str(STICK / "github.sh"), "box"], text=True, capture_output=True, env={
                "PATH": f"{tmp}/bin:{os.environ['PATH']}", "HOME": str(tmp / "here"), "BOX": str(tmp / "box"), "TMPDIR": str(tmp / "tmp"),
                "GIT_NAME": "Octo Cat", "GIT_EMAIL": "octo@example.com", "LOGIN": "octocat", "SCOPE": "yes",
                "SSH": "Hi octocat! You've successfully authenticated, but GitHub does not provide shell access.", **env})
            config, key = tmp / "box/.gitconfig", tmp / "box/.ssh/id_ed25519.pub"
            return result, config.read_text() if config.exists() else "", key.exists(), list((tmp / "tmp").iterdir())

    def test_signing_gets_its_key_when_github_works_with_another_one(self):
        result, config, key, _ = self.setup_box(SIGN="1")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("gpgsign = true", config)
        self.assertTrue(key)

    def test_a_failure_leaves_no_temporary_file(self):
        result, config, _, left = self.setup_box(SIGN="1", SCOPE="")
        self.assertNotEqual(result.returncode, 0)
        self.assertEqual(left, [])
        self.assertNotIn("gpgsign = true", config)

    def test_existing_signing_key_is_not_readded_under_pipefail(self):
        # When `gh api user/ssh_signing_keys` emits more than a pipe buffer, `grep -qF`
        # closes the pipe after matching the first line and `gh` exits with SIGPIPE (141).
        # Under `set -o pipefail`, piping directly to `grep -qF` would treat that as a miss.
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            added = Path(tmp, "added")
            key_body = "AAAAC3NzaC1lZDI1NTE5AAAAITestSigningKeyBody"
            (bin_dir / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                'cmd=${!#}\n'
                'case "$cmd" in\n'
                '  hostname) echo box ;;\n'
                '  *known_hosts*) cat >/dev/null ;;\n'  # an early exit gives `gh api meta` a SIGPIPE
                '  *"cat ~/.ssh/id_ed25519.pub"*) echo "ssh-ed25519 ' + key_body + ' box@test" ;;\n'
                '  *"git config --global gpg.format"*) echo "gh: octocat"; echo "successfully authenticated"; echo "signing: ssh key, commits true" ;;\n'
                '  *) exit 0 ;;\n'
                'esac\n'
            )
            (bin_dir / "gh").write_text(
                "#!/usr/bin/env bash\n"
                'case "$1 $2" in\n'
                '  "auth token") echo token ;;\n'
                '  "api meta") echo "github.com ssh-ed25519 AAAA" ;;\n'
                '  "api user/ssh_signing_keys")\n'
                '    printf "ssh-ed25519 ' + key_body + '\\n"\n'
                '    python3 -c \'import signal; signal.signal(signal.SIGPIPE, signal.SIG_DFL); print(("ssh-ed25519 " + "A"*100 + "\\n") * 2000)\'\n'
                '    ;;\n'
                '  "ssh-key add")\n'
                '    echo "$*" >> "' + str(added) + '"\n'
                '    exit 1\n'
                '    ;;\n'
                'esac\n'
            )
            (bin_dir / "ssh").chmod(0o755)
            (bin_dir / "gh").chmod(0o755)
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GIT_NAME": "Octo Cat",
                "GIT_EMAIL": "octo@example.com",
                "SIGN": "1",
            }
            result = subprocess.run(["bash", str(STICK / "github.sh"), "box"], env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertFalse(added.exists(), "existing signing key should not be added again")

    def test_missing_signing_key_is_added(self):
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp, "bin")
            bin_dir.mkdir()
            added = Path(tmp, "added")
            key_body = "AAAAC3NzaC1lZDI1NTE5AAAAIMissingSigningKeyBody"
            (bin_dir / "ssh").write_text(
                "#!/usr/bin/env bash\n"
                'cmd=${!#}\n'
                'case "$cmd" in\n'
                '  hostname) echo box ;;\n'
                '  *known_hosts*) cat >/dev/null ;;\n'  # an early exit gives `gh api meta` a SIGPIPE
                '  *"cat ~/.ssh/id_ed25519.pub"*) echo "ssh-ed25519 ' + key_body + ' box@test" ;;\n'
                '  *"git config --global gpg.format"*) echo "gh: octocat"; echo "successfully authenticated"; echo "signing: ssh key, commits true" ;;\n'
                '  *) exit 0 ;;\n'
                'esac\n'
            )
            (bin_dir / "gh").write_text(
                "#!/usr/bin/env bash\n"
                'case "$1 $2" in\n'
                '  "auth token") echo token ;;\n'
                '  "api meta") echo "github.com ssh-ed25519 AAAA" ;;\n'
                '  "api user/ssh_signing_keys") echo "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOtherKey" ;;\n'
                '  "ssh-key add") echo "$*" >> "' + str(added) + '" ;;\n'
                'esac\n'
            )
            (bin_dir / "ssh").chmod(0o755)
            (bin_dir / "gh").chmod(0o755)
            env = {
                "PATH": f"{bin_dir}:{os.environ['PATH']}",
                "GIT_NAME": "Octo Cat",
                "GIT_EMAIL": "octo@example.com",
                "SIGN": "1",
            }
            result = subprocess.run(["bash", str(STICK / "github.sh"), "box"], env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertIn("--type signing", added.read_text())

    def test_github_checks_ignore_forwarded_keys(self):
        # Ask ssh for the effective options of both GitHub probes without connecting.
        mocks = r"""
gh() { :; }
ssh() {
    case "${!#}" in
        hostname) echo box ;;
        *known_hosts*) cat >/dev/null ;;
        *"-T git@github.com"*) command ssh -G -F "$config" "$@" | grep -E '^(forwardagent|controlpath) ' ;;
    esac
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp, "ssh_config")
            config.write_text("Host *\n  ForwardAgent yes\n  ControlMaster auto\n  ControlPath /tmp/box-shared\n")
            env = {"config": str(config), "GIT_NAME": "Tester", "GIT_EMAIL": "tester@example.org"}
            script = mocks + (STICK / "github.sh").read_text()
            result = subprocess.run(["bash", "-c", script, "github", "box"], env=env, text=True, capture_output=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.count("forwardagent no"), 2, result.stdout)
            self.assertNotIn("/tmp/box-shared", result.stdout)
