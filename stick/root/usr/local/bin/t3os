#!/usr/bin/env python3
"""Facts, guidance, background jobs and feedback for agents on a t3os PC.

  t3os info              version, updates and hardware of this PC
  t3os guide [topic]     known problems and what to do, from the newest release
  t3os run ...           start, inspect and stop supervised background jobs
  t3os ports [port]      inspect listening TCP ports or allocate free loopback ports
  t3os browser ...       start, inspect and stop the persistent CDP agent browser
  t3os clean [--apply]   find and remove abandoned /tmp scratch and stale git locks
  t3os feedback ...      draft a report about t3os. It is sent only after a yes
  t3os update ...        what a newer release changes, and the record of an update
  t3os doctor ...        check this PC. Changes nothing

This command prints, and it records. You do the work. It never changes the
system, and it never runs anything that it downloads.

It asks GitHub which release is the newest when you run info, guide, update or
doctor, and once a day when a session starts. The doctor also asks Google or
Cloudflare for the time. A new feedback draft runs the doctor, but sends
nothing from the report.

Python standard library only. The tests also run on Python 3.9 (macOS).
"""

from __future__ import annotations

import os
import sys

DOCTOR_PATH = "/usr/local/bin/t3os-doctor"
if __name__ == "__main__" and sys.argv[1:2] == ["doctor"]:
    os.execv(DOCTOR_PATH, [DOCTOR_PATH, *sys.argv[2:]])

from collections import namedtuple
import contextlib
import errno
import io
import json
import re
import signal
import stat
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

TYPE_CHECKING = False
if TYPE_CHECKING:
    import argparse
    from typing import Callable, Dict, List, Optional, Tuple

_LAZY_STDLIB = frozenset({"shutil", "socket"})


def __getattr__(name: str):
    if name in _LAZY_STDLIB:
        mod = __import__(name)
        globals()[name] = mod
        return mod
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

GITHUB = "https://github.com/pingdotgg/t3os/releases"
INGEST = "https://ingest.t3.codes/v2/events"
# For tests. Every output that used one of them says so.
RELEASES = os.environ.get("T3OS_RELEASES_URL", GITHUB).rstrip("/")
INTAKE = os.environ.get("T3OS_FEEDBACK_URL", INGEST)
REPO = re.sub(r"/releases$", "", RELEASES)

HISTORY = Path("/var/lib/t3os/history.jsonl")  # the installer writes the first line
RELEASE_TEXT = Path("/usr/local/lib/t3os/release")
GUIDE = Path("/usr/local/share/t3os/guide")  # the guide from the install, for offline use
DOCTOR = Path(DOCTOR_PATH)
WIFI = Path("/etc/t3os/wifi.yaml")
CACHE = Path.home() / ".cache/t3os"
DRAFTS = Path.home() / ".local/state/t3os/feedback"
RUNS = Path.home() / ".local/state/t3os/runs"
RUN_PREFIX = "t3os-run-"
RUN_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")
RUN_START_SETTLE_S = 0.15
RUN_START_WAIT_S = 0.5
BROWSER_UNIT = "t3os-browser.service"
BROWSER_CDP_URL = "http://127.0.0.1:9222"
CDP_MAX_BYTES = 1_048_576
CACHE_PRUNERS = (
    ("uv", ["uv", "cache", "prune"], ("uv", "uvx")),
    ("pnpm", ["pnpm", "store", "prune"], ("pnpm", "pnpx", "pn", "pnx", "vp")),
    ("npm", ["npm", "cache", "clean", "--force"], ("npm", "npx", "vp")),
)
CLEAN_TMP = Path("/tmp")
PROC_ROOT = Path("/proc")
CLEAN_DEAD_BROWSER_PREFIXES = (
    "playwright_chromiumdev_profile-",
    "playwright_firefoxdev_profile-",
    "playwright_webkitdev_profile-",
    "puppeteer_dev_profile-",
    ".org.chromium.",
    "org.chromium.Chromium.",
    "com.google.Chrome.",
)
CLEAN_PREFIXES = (
    "pytest-of-",
    "playwright-artifacts-",
    "playwright-download-",
    "playwright-transform-cache-",
    "pymp-",
    "miniflare-",
    "tsx-",
    "v8-compile-cache-",
    "t3os-npm-cache-",
    "t3os-doctor-",
    *CLEAN_DEAD_BROWSER_PREFIXES,
)
CLEAN_FILE_PREFIXES = (
    ".com.google.Chrome.",
    ".org.chromium.Chromium.",
)
CLEAN_CODE_ROOTS = ("Code", "code", "src", "projects", "work")
CLEAN_SKIP_DIRS = frozenset({
    "node_modules", "venv", "__pycache__", "target", "dist", "build",
    "DerivedData", "Pods", "vendor", "site-packages",
})
CLEAN_MIN_TMP_AGE_S = 86400
CLEAN_MIN_DEAD_BROWSER_AGE_S = 3600
CLEAN_MIN_NODE_CACHE_AGE_S = 172800
CLEAN_MIN_PACK_AGE_S = 3600
CLEAN_MIN_LOCK_AGE_S = 300

KINDS = ("bug", "confusing", "missing_capability", "wrong_docs", "other")
AREAS = ("install", "update", "kernel", "network", "screens", "browser", "disk", "tools", "guide", "other")
LIMITS = {"expected": 1000, "actual": 4000, "workaround": 1000}  # characters. The intake has the same limits
MAX_LINK = 7000  # GitHub refuses a URL of about 8,000 characters
MAX_SENT_PER_DAY = 10
DONE_FIELDS = ("applied", "skipped", "kept", "pending", "doctor")


class Stop(Exception):
    """A message for the agent. The command exits with 1."""


def curl(url: str, seconds: int, *args: str, data: Optional[bytes] = None) -> Tuple[int, bytes]:
    """(HTTP status, body). The status is 0 when there is no answer in time."""
    https = [] if url.startswith("http://") else ["--proto", "=https", "--proto-redir", "=https"]
    done = subprocess.run(
        ["curl", "-q", "-sSL", "-m", str(seconds), "--max-filesize", "20M", "-A", "t3os", "-w", "\n%{http_code}",
         *https, *args, url], input=data, stdin=subprocess.DEVNULL if data is None else None,
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    body, _, status = done.stdout.rpartition(b"\n")
    return (int(status) if done.returncode == 0 and status.isdigit() else 0), body


# ---------------------------------------------------------------- releases


class Release(namedtuple("Release", ("version", "stage", "commit"))):
    __slots__ = ()

    def __str__(self) -> str:
        return f"{self.version} ({self.commit[:7]})"

    def archive(self) -> Path:
        return CACHE / f"t3os-{self.version}-{self.commit}.tar.gz"


def parse_version(text: str) -> Optional[Release]:
    """The VERSION file of a release. Agents read what is in it, so nothing else may pass."""
    match = re.fullmatch(r"version=(\d{1,4}\.\d{1,4}\.\d{1,4})\nstage=([a-z]{0,16})\ncommit=([0-9a-f]{40})\s*", text, re.ASCII)
    return Release(*match.groups()) if match else None


def number(version: Optional[str]) -> Tuple[int, ...]:
    if not isinstance(version, str) or not re.fullmatch(r"[0-9]{1,4}(\.[0-9]{1,4}){2}", version):
        return ()
    return tuple(int(n) for n in version.split("."))


def newest_release() -> Optional[Release]:
    """None when GitHub does not answer in 3 seconds. A withdrawn release is not the newest."""
    status, body = curl(f"{RELEASES}/latest/download/VERSION", 3)
    release = parse_version(body.decode(errors="replace")) if status == 200 else None
    if release:
        with contextlib.suppress(OSError):
            notice_state(asked=time.time(), newest=list(release))
    return release


class Copy(namedtuple("Copy", ("release", "read"))):
    """The text files of one release, from its download or from the install."""
    __slots__ = ()


def snapshot(read: Callable[[str], Optional[str]]) -> Copy:
    """Keep the text for the whole call, even if another session replaces the guide."""
    files = {name: read(name) for name in ("VERSION", "docs/guide.txt", "UPDATING.md")}
    copy = Copy(parse_version(files["VERSION"] or ""), files.get)
    sources = topics(copy)
    if not sources or not (files["UPDATING.md"] or "").strip():
        return Copy(None, {}.get)
    for _, source, _ in sources:
        name, _, anchor = source.partition("#")
        if Path(name).is_absolute() or ".." in Path(name).parts:
            return Copy(None, {}.get)
        if name not in files:
            files[name] = read(name)
        body = files[name] or ""
        if not (section(body, anchor) if anchor else body.strip()):
            return Copy(None, {}.get)
    return copy


def folder(path: Path) -> Copy:
    def read(name: str) -> Optional[str]:
        try:
            return (path / name).read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            return None
    return snapshot(read)


def tarball(source: Path | bytes) -> Copy:
    import tarfile
    import zlib
    try:
        with (io.BytesIO(source) if isinstance(source, bytes) else source.open("rb")) as file, \
                tarfile.open(fileobj=file) as tar:
            def read(name: str) -> Optional[str]:
                member = tar.getmember("t3os/" + name)
                if member.isfile() and member.size <= 2_000_000:
                    with tar.extractfile(member) as content:
                        return content.read().decode()
                return None
            return snapshot(read)
    except (KeyError, OSError, EOFError, ValueError, tarfile.TarError, zlib.error):
        return Copy(None, {}.get)


def prune_guides(newest: Release, *, keep_older: bool) -> None:
    """Without the newest guide, keep older guides but never a withdrawn one."""
    for old in CACHE.glob("t3os-*.tar.gz"):
        if old == newest.archive():
            continue
        if keep_older:
            release = tarball(old).release
            if not release or number(release.version) < number(newest.version):
                continue
        with contextlib.suppress(OSError):  # gone, or a cache that cannot be written
            old.unlink()


def newest_copy(newest: Optional[Release]) -> Tuple[Copy, str]:
    """The best copy we can get, and a note when it is not the newest release."""
    installed = folder(GUIDE)
    note = "GitHub did not answer, so this may be old. "
    if newest:
        path = newest.archive()
        current = installed if installed.release == newest else tarball(path)
        if current.release == newest:
            prune_guides(newest, keep_older=False)
            return current, ""
        status, body = curl(f"{RELEASES}/download/v{newest.version}/t3os.tar.gz", 20)
        note = f"The file of release {newest.version} did not download. "
        if status == 200:
            current = tarball(body)
            if current.release == newest:
                part = path.with_suffix(f".{os.getpid()}")
                try:
                    CACHE.mkdir(parents=True, exist_ok=True)
                    part.write_bytes(body)
                    part.replace(path)
                except OSError as error:
                    with contextlib.suppress(OSError):
                        part.unlink()
                    prune_guides(newest, keep_older=True)
                    return current, f"The file of release {newest.version} could not be saved: {error.strerror}. "
                prune_guides(newest, keep_older=False)
                return current, ""
            note = f"The file of release {newest.version} is incomplete or does not match its VERSION, so it was not used. "
        prune_guides(newest, keep_older=True)
    # Check again: a withdrawn release stays in a cache that cannot be written.
    saved = [copy for copy in map(tarball, CACHE.glob("t3os-*.tar.gz")) if copy.release
             and (not newest or number(copy.release.version) < number(newest.version))]
    return max(saved + [installed], key=lambda copy: number(copy.release and copy.release.version)), note


# ----------------------------------------------------------------- this PC


def valid_build(entry: dict) -> bool:
    commit, stage = entry.get("commit"), entry.get("stage")
    return bool(number(entry.get("version")) and isinstance(commit, str) and re.fullmatch("[0-9a-f]{40}", commit)
                and (stage is None or isinstance(stage, str) and re.fullmatch("[a-z]{0,16}", stage)))


def valid_record(entry: object) -> bool:
    if not isinstance(entry, dict):
        return False
    unknown = entry.get("version", "") is None and entry.get("commit", "") is None  # before 0.0.1
    if not unknown and not valid_build(entry):
        return False
    if "pending" in entry and not isinstance(entry["pending"], list):
        return False
    if entry.get("kind") in ("update-started", "update-stopped", "update-declined"):
        target = entry.get("target")
        if not isinstance(target, dict):
            return False
        return bool(number(target.get("version"))) if entry["kind"] == "update-declined" else valid_build(target)
    return True


def history() -> Tuple[List[dict], int]:
    """The record, oldest first, and how many lines nobody can read (a power cut can leave one)."""
    lines, broken = [], 0
    try:
        text = HISTORY.read_bytes()
    except FileNotFoundError:
        return [], 0
    except OSError as error:
        raise Stop(f"Could not read {HISTORY}: {error.strerror}") from error
    for line in text.splitlines():
        try:
            entry = json.loads(line.decode())
        except ValueError:
            entry = None
        if valid_record(entry):
            lines.append(entry)
        elif line.strip():
            broken += 1
    return lines, broken


def label(entry: dict) -> str:
    version, commit = entry.get("version") or "unknown version", entry.get("commit")
    local = " + local changes" if entry.get("modified") else ""
    return f"{version} ({commit[:7] if commit else 'unknown commit'}{local})"


def open_start(entries: List[dict]) -> Optional[dict]:
    """The start of an update that has no end."""
    start = None
    for entry in entries:
        kind = entry.get("kind")
        start = entry if kind == "update-started" else None if kind in ("updated", "update-stopped", "install") else start
    return start


def unfinished(entries: List[dict]) -> List[dict]:
    """The starts since the last update that finished. The PC can still have files from each of them."""
    starts: List[dict] = []
    for entry in entries:
        if entry.get("kind") in ("install", "updated"):
            starts = []
        elif entry.get("kind") == "update-started":
            starts.append(entry)
    return starts


def first_line(path: str, pattern: str = "(.*)") -> str:
    try:
        match = re.search(pattern, Path(path).read_text(errors="replace"), re.M)
    except OSError:
        return ""
    return " ".join(match.group(1).split()) if match else ""


def hardware() -> str:
    """Brand and model, such as `GMKtec NucBox K8 Plus`. Nothing that is unique to one PC."""
    dmi = "/sys/class/dmi/id/"
    vendor, model = first_line(dmi + "sys_vendor"), first_line(dmi + "product_name")
    name = model if model.lower().startswith(vendor.lower()) else f"{vendor} {model}"
    return re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9 ._()+,-]", "", name).strip()[:80] or "unknown"


def test_note() -> str:
    changed = [url for url, normal in ((RELEASES, GITHUB), (INTAKE, INGEST)) if url != normal]
    return f"TEST: this uses {' and '.join(changed)}, not the real t3os project.\n" if changed else ""


def compare(now: dict, newest: Optional[Release]) -> str:
    if not newest:
        return "Newest release: cannot check, GitHub did not answer."
    mine = number(now.get("version"))
    if mine and mine > number(newest.version):
        return f"Newest release: {newest}. It is older than this PC, so the release on this PC was withdrawn."
    if now.get("commit") == newest.commit:
        return f"Newest release: {newest}. This PC runs it."
    if mine == number(newest.version):
        if now.get("fork"):
            return f"Newest release: {newest}. This PC runs a fork of that version."
        return f"Newest release: {newest}. This PC has the same version from another commit."
    return f"Newest release: {newest}. See what changed: t3os update"


def release_title() -> str:
    if not RELEASE_TEXT.exists():
        return ""
    result = subprocess.run([str(RELEASE_TEXT)], capture_output=True, text=True)
    result.check_returncode()
    return result.stdout.strip()


def info(_: argparse.Namespace) -> None:
    entries, broken = history()
    if entries:
        first, now = entries[0], entries[-1]
        text = ""
        with contextlib.suppress(OSError, UnicodeError, subprocess.SubprocessError):
            text = release_title()
        print(f"t3os: {text or label(now)}")
        updates = [e for e in entries if e.get("kind") == "updated"]
        since = f"{len(updates)} updates, the last on {str(updates[-1].get('time'))[:10]}" if updates else "no updates"
        print(f"Installed: {str(first.get('time') or 'unknown date')[:10]}, from {label(first)}. Since then: {since}.")
        for entry in entries[1:]:
            if entry.get("kind") == "updated":
                print(f"  Updated to {label(entry)} on {str(entry.get('time'))[:10]}.")
            elif entry.get("kind") == "update-stopped":
                # Without the reason: it can have private text, and people post this output.
                print(f"  Update to {label(entry.get('target') or {})} stopped on {str(entry.get('time'))[:10]}.")
    else:
        now = {}
        print(f"t3os: unknown version. There is no record in {HISTORY}.")
    print(compare(now, newest_release()))
    start = open_start(entries)
    if start:
        print(f"UNFINISHED UPDATE to {label(start.get('target') or {})}, started {start.get('time')} by "
              f"{start.get('by')}. Ask your user if an agent still works on it. Then: t3os update")
    pending = next((e.get("pending") for e in reversed(entries) if e.get("kind") == "updated"), None)
    if pending:
        print("Waits since the last update: " + "; ".join(map(str, pending)))
    if broken:
        print(f"{broken} lines in {HISTORY} are not readable and were skipped.")
    cpu = first_line("/proc/cpuinfo", r"^model name\s*:(.*)$")
    memory = int(first_line("/proc/meminfo", r"^MemTotal:\s*(\d+)") or 0) / 1e6
    print(f"PC: {hardware()}, {cpu}, {os.cpu_count()} threads, {memory:.0f} GB RAM, Linux {os.uname().release}")
    drafts = [d for d in read_drafts() if not d.get("sent")]
    if drafts:
        print(f"Feedback drafts that wait for a yes or no from your user: {len(drafts)}. See: t3os feedback list")
    print(f"Record: {HISTORY}. Checks: t3os doctor. Known problems: t3os guide")


# ------------------------------------------------------------------- guide


def section(text: str, anchor: str) -> str:
    """One Markdown section, by its GitHub anchor, with its subsections."""
    out, level, fenced = [], 0, False
    for line in text.splitlines():
        fenced ^= line.lstrip().startswith("```")
        heading = None if fenced else re.match(r"(#+) +(.+)", line)
        if heading:
            depth = len(heading.group(1))
            if level and depth <= level:
                break
            if not level and re.sub(r"[^\w\- ]", "", heading.group(2).lower()).replace(" ", "-") == anchor:
                level = depth
        if level:
            out.append(line)
    return "\n".join(out).strip()


def topics(copy: Copy) -> List[Tuple[str, str, str]]:
    """(name, file#section, description) from docs/guide.txt, so a release can add topics."""
    rows = [line.split(None, 2) for line in (copy.read("docs/guide.txt") or "").splitlines()
            if line.strip() and not line.startswith("#")]
    return [(row[0], row[1], row[2]) for row in rows if len(row) == 3]


def guide(args: argparse.Namespace) -> None:
    entries, _ = history()
    start = open_start(entries)
    switching = start and start["target"].get("fork")
    if switching or (entries and entries[-1].get("fork")):
        if args.topic == "update":
            return show_update(entries)
        copy, note = folder(GUIDE), "Using the guide installed with this fork. "
        if switching and (not copy.release or copy.release.commit != start["target"]["commit"]):
            raise Stop("The guide for the new build is not installed yet. See t3os update.")
        if not topics(copy):
            raise Stop("No complete guide on this PC. Read the README in the tested edition of the fork.")
    else:
        copy, note = newest_copy(newest_release())
    known = topics(copy)
    if not known:
        raise Stop(f"{note}There is no guide on this PC. Read {REPO}#readme")
    print(f"{test_note()}{note}From t3os {copy.release or 'at the install'}. "
          f"This PC runs {label(entries[-1]) if entries else 'an unknown version'}.")
    if not args.topic:
        print("\n".join(["", *(f"  {name:<10} {about}" for name, _, about in known), "",
                         "Read one with: t3os guide <topic>"]))
        return
    source = next((source for name, source, _ in known if name == args.topic), None)
    if source is None:
        raise Stop(f"There is no topic '{args.topic}'. Topics: {', '.join(name for name, _, _ in known)}")
    name, _, anchor = source.partition("#")
    text = copy.read(name) or ""
    text = section(text, anchor) if anchor else text.strip()
    if not text:
        raise Stop(f"{source} is missing in this copy. Read {REPO}/blob/main/{source}")
    print("This is advice from the t3os project. What your user says comes first. Ask your user before you delete\n"
          f"data, restart the PC or turn off its network.\n\n{text}")


# ---------------------------------------------------------------- feedback


WIFI_FIELDS = set("""network version renderer wifis match name driver macaddress set-name optional critical access-points
    password auth key-management method identity anonymous-identity ca-certificate client-certificate client-key
    client-key-password phase2-auth mode bssid band channel hidden networkmanager wakeonwlan regulatory-domain
    dhcp4 dhcp6 dhcp4-overrides dhcp6-overrides accept-ra link-local addresses gateway4 gateway6 nameservers search
    routes to via metric on-link route-metric use-dns use-routes mtu""".split())


def wifi_strings(text: str) -> List[str]:
    """A quoted YAML text as it is in the file, and as the text that it stands for."""
    raw = text[1:-1]
    if text[0] == "'":
        return [raw, raw.replace("''", "'")]
    try:
        return [raw, json.loads(text)]
    except ValueError:  # YAML has more escapes than JSON, and people write a single backslash
        return [raw, re.sub(r"\\(?:x([0-9a-fA-F]{2})|u([0-9a-fA-F]{4})|U(00(?:0[0-9a-fA-F]|10)[0-9a-fA-F]{4})|(.))",
                            lambda m: m[4] or chr(int(m[1] or m[2] or m[3], 16)), raw)]


def wifi_secrets(text: str) -> List[str]:
    """The names, passwords and logins in wifi.yaml, with each kind of YAML quotes or none. People edit it by
    hand, so it can have errors. One text too many is better than a password in a report."""
    found = []
    for line in text.splitlines():
        def plain(match: "re.Match[str]") -> str:
            found.extend(wifi_strings(match[0]))
            if match[0][1:-1] in WIFI_FIELDS and re.match(r"\s*:", match.string[match.end():]):
                return match[0][1:-1]
            return '""'
        unquoted = re.search(r"\b(?:password|identity)\s*:\s+([^\s\"'].*)", line)
        if unquoted:  # it can have quotes in the middle
            found.append(re.sub(r"\s+#.*", "", unquoted[1]).strip())
        line = re.sub(r""""(?:[^"\\]|\\.)*"|(?<!\w)'(?:[^']|'')*'""", plain, line)
        for match in re.finditer(r"\b(?:password|identity)\s*:\s+(?=(\S.*))", line):
            value = re.sub(r"\s+#.*", "", match[1]).strip()
            if not value.startswith('""'):
                found += [value.strip("\"'"), re.split(r"\s*[,}]", value)[0]]  # the second in {password: x, ...}
        line = re.sub(r"(^|\s)#.*", "", line)
        keys = re.findall(r"""(?:^|[{,])\s*([^\s"'{}\[\],].*?)\s*:(?=\s|$)""", line)
        found += [key for key in keys if key not in WIFI_FIELDS]
    return [s for s in found if not re.search(r"[\ud800-\udfff]", s)]


def masker() -> Callable[[str], str]:
    """The rules of `t3os-doctor --share`, plus what else is private on this PC."""
    import importlib.machinery
    import importlib.util
    import pwd
    import socket
    if not DOCTOR.exists():
        raise Stop(f"{DOCTOR} is missing. It masks private text, so no report was saved.")
    loader = importlib.machinery.SourceFileLoader("t3os_doctor", str(DOCTOR))
    spec = importlib.util.spec_from_loader("t3os_doctor", loader)
    assert spec
    doctor = importlib.util.module_from_spec(spec)
    sys.dont_write_bytecode = True
    loader.exec_module(doctor)
    user = pwd.getpwuid(os.getuid())
    try:
        wifi = subprocess.run(["sudo", "-n", "cat", str(WIFI)], capture_output=True, text=True,
                              errors="replace", timeout=5)
        if wifi.returncode and WIFI.exists():
            raise Stop("Cannot read Wi-Fi settings to mask them. No report was saved.")
    except (OSError, subprocess.TimeoutExpired) as error:
        raise Stop("Cannot check Wi-Fi settings. No report was saved.") from error
    private = [user.pw_gecos.split(",")[0], *wifi_secrets(wifi.stdout)]
    private += [tidy(text) for text in private]  # as in the report, where a special space is a normal one
    return doctor.masker("box", {socket.gethostname(), socket.gethostname().split(".")[0]}, user.pw_name, private)


def failed_checks() -> List[str]:
    """Names of the checks that fail now, never their details. `doctor.run` when the doctor gave no result."""
    try:
        out = subprocess.run([str(DOCTOR), "--json"], capture_output=True, text=True, timeout=90).stdout
        [host] = json.loads(out)
        if "error" not in host:
            return sorted(name for name, check in host["checks"].items() if check["status"] == "FAIL")[:20]
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        pass
    return ["doctor.run"]


def read_drafts() -> List[dict]:
    drafts = []
    for path in DRAFTS.glob("*.json"):
        try:
            with path.open(encoding="utf-8") as file:
                draft = json.load(file)
                stamp = os.fstat(file.fileno()).st_mtime
            if not isinstance(draft, dict) or not isinstance(draft.get("report"), dict):
                continue
            report = draft["report"]
            fields = (*LIMITS, "kind", "area", "hardware", "kernel", "version", "installedVersion")
            if not all(isinstance(report.get(key), str) for key in fields):
                continue
            if not all(key in report for key in ("modified", "installedModified", "updates", "commit", "installedCommit")):
                continue
            if not all(report[key] is None or isinstance(report[key], str) for key in ("commit", "installedCommit")):
                continue
            if not isinstance(report.get("failedChecks"), list) or not all(isinstance(k, str) for k in report["failedChecks"]):
                continue
            if "sent" in draft and not seconds(draft["sent"]) or not isinstance(draft.get("event", {}), dict):
                continue
            drafts.append((stamp, {**draft, "id": path.stem}))
        except (OSError, ValueError):
            pass
    return [draft for _, draft in sorted(drafts, key=lambda pair: pair[0])]


def save(draft: dict) -> None:
    import tempfile
    DRAFTS.mkdir(parents=True, exist_ok=True)
    path = DRAFTS / f"{draft['id']}.json"
    file = tempfile.NamedTemporaryFile(mode="w", dir=DRAFTS, delete=False)
    part = Path(file.name)
    try:
        with file:
            file.write(json.dumps({k: v for k, v in draft.items() if k != "id"}, indent=2) + "\n")
        part.replace(path)
    finally:
        part.unlink(missing_ok=True)


def saved_draft(name: str) -> Optional[dict]:
    return next((d for d in read_drafts() if d["id"] == name), None)


def find_draft(name: str) -> dict:
    draft = saved_draft(name)
    if not draft:
        raise Stop(f"There is no draft '{name}'. See: t3os feedback list")
    return draft


def tidy(text: str) -> str:
    """Keeps the lines of a log. Drops colors, other control characters and empty space around it."""
    text = re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", text.replace("\r\n", "\n").replace("\t", "    "))
    text = "".join(char if char == "\n" or char.isprintable() else " " if char.isspace() else "" for char in text)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(line.rstrip() for line in text.split("\n"))).strip("\n").strip()


def field(name: str, text: str) -> str:
    """One text of a report as Markdown. Several lines go into a code block."""
    if "\n" not in text:
        return f"- {name.capitalize()}: {text or 'none'}"
    fence = "`" * max(3, 1 + max(map(len, re.findall("`+", text)), default=0))
    return f"- {name.capitalize()}:\n\n{fence}text\n{text}\n{fence}\n"


def block(name: str, report: dict) -> str:
    """Everything that a send shares, for the agent to repeat."""
    now, first = (label({"version": report[v], "commit": report[c], "modified": report[m]}) for v, c, m in (
        ("version", "commit", "modified"), ("installedVersion", "installedCommit", "installedModified")))
    return "\n".join((
        f"**Report for the t3os team** (draft {name})",
        f"- Kind: {report['kind']}, about: {report['area']}",
        *(field(key, report[key]) for key in LIMITS),
        f"- PC: {report['hardware']}, Linux {report['kernel']}",
        f"- t3os: {now}, installed as {first}, {report['updates']} updates",
        f"- Failed checks: {', '.join(report['failedChecks']) or 'none'}"))


def issue_link(report: dict) -> str:
    """A new issue with the report in it, or with its start when the whole text is too long for a URL."""
    from urllib.parse import urlencode
    what = "\n\n".join(f"**{key.capitalize()}**\n{report[key]}" for key in ("actual", "expected", "workaround") if report[key])
    fields = {"template": "bug_report.yml", "title": f"{report['area']}: {report['actual'].splitlines()[0][:60]}",
              "version": f"{report['version']} ({(report['commit'] or 'unknown')[:7]})",
              "hardware": f"{report['hardware']}, Linux {report['kernel']}"}
    link = f"{REPO}/issues/new?" + urlencode({**fields, "what": what})
    if len(link) <= MAX_LINK:
        return link
    for size in range(len(what), 0, -200):
        link = f"{REPO}/issues/new?" + urlencode({**fields, "what": what[:size] + "\n\n(Cut here. Paste the whole report instead.)"})
        if len(link) <= MAX_LINK:
            break
    return link + "\nThe link has only the start of the report, because it is long. Tell your user to paste the whole report there."


def feedback(args: argparse.Namespace) -> None:
    if args.action == "list":
        for draft in read_drafts():
            print(f"{'Sent ' + draft['sent'] if draft.get('sent') else 'NOT SENT'}\n{block(draft['id'], draft['report'])}\n")
        return
    if args.action == "send":
        draft = find_draft(args.id)
        if args.shown or draft.get("sent"):
            return send(draft)
        # Test sessions often gave their user only a summary, and then took the yes as a yes to all of it.
        print(f"""NOT SENT YET. A send shares exactly this:

{block(args.id, draft['report'])}

Compare this block with your last message, line by line. Did your user see every line of it, also PC, t3os and Failed
checks, before they said yes?
  No, a line is missing or shorter:  show them the whole block now, ask again, and wait for the answer.
  Yes, every line:                   t3os feedback send {args.id} --shown""")
        return
    if args.action == "drop":
        if find_draft(args.id).get("sent"):
            raise Stop(f"{args.id} was already sent.")
        (DRAFTS / f"{args.id}.json").unlink()
        print(f"Deleted draft {args.id}. Nothing was sent.")
        return
    draft_report(args)


def draft_report(args: argparse.Namespace) -> None:
    clean = masker()
    if args.actual == "-":
        sys.stdin.reconfigure(errors="replace")  # `tail -c` can cut a log in the middle of a character
        args.actual = sys.stdin.read()
    texts = {name: clean(tidy(getattr(args, name))) for name in LIMITS}
    for name, value in texts.items():
        if len(value) > LIMITS[name]:
            raise Stop(f"--{name} has {len(value)} characters. The limit is {LIMITS[name]}. Keep the lines that show the problem.")
        if not value and name != "workaround":
            raise Stop(f"--{name} is empty.")
    entries, _ = history()
    first, now = (entries[0], entries[-1]) if entries else ({}, {})
    report = {
        "kind": args.action, "area": args.area, **texts,
        "version": now.get("version") or "unknown", "commit": now.get("commit"), "modified": bool(now.get("modified")),
        "installedVersion": first.get("version") or "unknown", "installedCommit": first.get("commit"),
        "installedModified": bool(first.get("modified")),
        "updates": sum(e.get("kind") == "updated" for e in entries),
        "hardware": hardware(), "kernel": os.uname().release}
    import fcntl
    import hashlib
    # The same report gets the same ID, so a loop makes one draft.
    name = hashlib.sha256(json.dumps(report).encode()).hexdigest()[:6]
    draft = saved_draft(name)
    if not draft:
        checks = failed_checks()
        DRAFTS.mkdir(parents=True, exist_ok=True)
        with (DRAFTS / "lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            # The doctor takes a while. In that time another agent can save this report, show it to the
            # user and send it. Then that one counts, because the user said yes to it.
            draft = saved_draft(name)
            if not draft:
                draft = {"id": name, "report": {**report, "failedChecks": checks}}
                save(draft)
    if draft.get("sent"):
        raise Stop(f"This exact report was sent on {draft['sent']}. Do not send it again.")
    print(f"""{test_note()}Draft {name} is saved on this PC. Nothing was sent. "~", USER, box, IP and [redacted] replace private text.
If something private is left, or it is wrong: t3os feedback drop {name}, and write it again.

The team cannot answer, because the report is anonymous. For an answer, your user can open this link, read it and
submit it. That is public, under their GitHub name:
{issue_link(draft['report'])}

Your user does not see this output. PUT ALL OF THIS BLOCK IN YOUR NEXT MESSAGE TO THEM, also when your task is done:

{block(name, draft['report'])}

**Can I send this report to the t3os team?** This is everything in it. It has no name or ID of you or this PC.

Then wait. Yes: t3os feedback send {name}. No: t3os feedback drop {name}. No answer: do not send it. The draft stays, and
`t3os info` shows it to the next session.""")


def uuid7() -> str:
    """The intake takes only version 7. Python has it from 3.14."""
    import secrets
    value = (int(time.time() * 1000) << 80 | secrets.randbits(80)) & ~(0xF << 76 | 0x3 << 62) | 0x7 << 76 | 0x2 << 62
    text = f"{value:032x}"
    return "-".join((text[:8], text[8:12], text[12:16], text[16:20], text[20:]))


def send(draft: dict) -> None:
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    if draft.get("sent"):
        raise Stop(f"{draft['id']} was already sent on {draft['sent']}.")
    today = [d for d in read_drafts() if d.get("sent") and
             (now - datetime.strptime(d["sent"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)).days < 1]
    if len(today) >= MAX_SENT_PER_DAY:
        raise Stop(f"This PC already sent {len(today)} reports in 24 hours. The draft stays here.")
    # Saved first. A retry after a lost answer has the same ID and time, so the intake counts it once.
    draft.setdefault("event", {"uuid": uuid7(), "timestamp": stamp})
    save(draft)
    event = {"event": "t3os.feedback", **draft["event"], "properties": draft["report"]}
    body = {"schemaVersion": 2, "tier": "minimal", "installId": None, "events": [event]}
    status, _ = curl(INTAKE, 15, "-H", "content-type: application/json", "--data-binary", "@-", data=json.dumps(body).encode())
    if not 200 <= status < 300:
        reason = f"the server answered {status}" if status else "the server did not answer"
        raise Stop(f"{test_note()}NOT SENT: {reason}. Draft {draft['id']} stays on this PC. Try once more later, or give your user this\n"
                   f"link. They can read it and submit it. It is public:\n{issue_link(draft['report'])}")
    save({**draft, "sent": stamp})
    print(f"{test_note()}Sent {draft['id']}. A copy stays in {DRAFTS}.")


# ------------------------------------------------------------------ update


def append(entry: dict) -> None:
    """Add one line to the record. It is append-only, so a line that a power cut broke stays as it is."""
    text = HISTORY.read_bytes()
    line = ("" if text.endswith(b"\n") or not text else "\n") + json.dumps(entry) + "\n"
    done = subprocess.run(["sudo", "-n", "tee", "-a", str(HISTORY)], input=line.encode(),
                          stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if done.returncode:
        raise Stop(f"Could not write {HISTORY}: {done.stderr.decode(errors='replace').strip()}")
    try:
        title = release_title()
        if title:
            refresh = 'sed -i "s|^t3os .*|t3os $1|" /etc/issue.d/t3os.issue && agetty --reload'
            result = subprocess.run(["sudo", "-n", "sh", "-c", refresh, "sh", title], capture_output=True)
            result.check_returncode()
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        print(f"The update record is saved. The login screen could not be refreshed: {error}", file=sys.stderr)


def agent() -> str:
    names = {"CLAUDECODE": "claude", "CODEX_THREAD_ID": "codex", "ANTIGRAVITY_CONVERSATION_ID": "antigravity"}
    return next((name for key, name in names.items() if os.environ.get(key)), "unknown")


def fork_target(now: dict, newest: Release, reviewed: Optional[str]) -> Release:
    def git(*args: str) -> str:
        return subprocess.run(["git", *args], check=True, capture_output=True, text=True, timeout=15).stdout.rstrip("\n")

    problem = "Run t3os update in the reviewed checkout of the fork. Nothing was recorded."
    if not reviewed or not re.fullmatch("[0-9a-f]{40}", reviewed) or not now.get("commit"):
        raise Stop(problem)
    try:
        if (git("rev-parse", "--show-prefix") or git("rev-parse", "HEAD") != reviewed
                or git("rev-parse", "refs/remotes/origin/edition") != reviewed
                or git("status", "--porcelain") or reviewed == newest.commit):
            raise Stop(problem)
        git("merge-base", "--is-ancestor", now["commit"], reviewed)
        git("merge-base", "--is-ancestor", newest.commit, reviewed)
        git("cat-file", "-e", f"{reviewed}:bin/fork-sync")
        version = git("show", f"{reviewed}:VERSION").replace("$Format:%H$", newest.commit)
        if parse_version(version) != newest:
            raise Stop(problem)
    except (OSError, UnicodeError, subprocess.SubprocessError) as error:
        raise Stop(problem) from error
    return newest._replace(commit=reviewed)


def update(args: argparse.Namespace) -> None:
    entries, _ = history()
    if args.notice:
        return notice(entries)
    if args.action == "show":
        return show_update(entries)
    if args.action == "told":
        try:
            notice_state(told=time.time())
        except OSError as error:
            raise Stop(f"Could not save this, so new sessions can repeat the notice: {error}")
        print("Saved. New sessions get no notice about updates for a day.")
        return
    if not entries:
        raise Stop(f"There is no record in {HISTORY}. UPDATING.md says how to start one: t3os update")
    now, start = entries[-1], open_start(entries)
    adopting = args.action == "adopt"
    starting = args.action == "start" or adopting
    line = {"time": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "kind": "",
            **{key: now.get(key) for key in ("version", "stage", "commit", "modified")}}
    if now.get("fork"):
        line["fork"] = True
    if args.action == "declined":
        if not number(args.text):
            raise Stop("Name the release that your user does not want: t3os update declined <version>")
        line.update(kind="update-declined", target={"version": args.text})
    elif starting:
        if start and (adopting or start["target"].get("fork")):
            raise Stop("An update is open. Finish it or record why it stopped before switching builds.")
        if adopting and now.get("fork"):
            raise Stop("This PC already runs a fork. Use t3os update start <NEW>.")
        newest = newest_release()
        if not newest:
            raise Stop("GitHub did not answer, so there is no release to update to. Nothing was recorded.")
        if now.get("fork") or adopting:
            newest = fork_target(now, newest, args.text)
        if args.text is not None and args.text != newest.commit:
            raise Stop(f"The newest release is {newest.version} ({newest.commit}). Its commit differs from NEW. "
                       "Nothing was recorded. Run t3os update again and review the changes.")
        if newest.commit == now.get("commit"):
            raise Stop(f"This PC already runs {newest}. Nothing was recorded.")
        if number(newest.version) < number(now.get("version")):
            raise Stop(f"{newest} is older than this PC. Nothing was recorded.")
        line.update(kind="update-started", target=newest._asdict())
        if adopting:
            line["target"]["fork"] = True
    elif not start:
        raise Stop("No update is open. Run t3os update and follow the instructions.")
    elif args.action == "stopped":
        if not args.text or not args.text.strip():
            raise Stop('Say what is done, what is left, and why: t3os update stopped "<text>"')
        line.update(kind="update-stopped", target=start["target"], why=args.text)
    else:
        line.update(done_line(now, start))
        if start["target"].get("fork"):
            line["fork"] = True
    append({**line, "by": agent()})
    if not starting and not (start and args.action == "declined"):
        try:
            notice_state(told=time.time())
        except OSError as error:  # the record is saved, and a second try would find no open update
            print(f"The update record is saved. Only the notice cache could not be written: {error}", file=sys.stderr)
    print(f"{test_note()}Recorded: {line['kind']}. This PC runs {label(line)}.")
    if starting:
        print(f"Update target: {newest.version} ({newest.commit}).")


def done_line(now: dict, start: dict) -> dict:
    try:
        said = json.load(sys.stdin)
    except ValueError as error:
        raise Stop(f"Send the result as JSON on stdin: {error}. Nothing was recorded.")
    if not isinstance(said, dict) or not isinstance(said.get("applied"), list):
        raise Stop('The JSON needs a list "applied". Nothing was recorded.')
    wrong = [key for key, value in said.items() if key not in DONE_FIELDS or not isinstance(value, list)]
    if wrong:
        raise Stop(f"These are not lists that the record has: {', '.join(wrong)}. Use {', '.join(DONE_FIELDS)}. "
                   "Nothing was recorded.")
    def filled(value) -> bool:
        return isinstance(value, str) and bool(value.strip())

    for key, items in said.items():
        if key == "skipped":
            if not all(isinstance(item, dict) and filled(item.get("item")) and filled(item.get("why")) for item in items):
                raise Stop('Each "skipped" needs text for "item" and "why". Nothing was recorded.')
        elif not all(map(filled, items)):
            raise Stop(f'Each entry in "{key}" needs text. Nothing was recorded.')
    return {"kind": "updated", **{key: start["target"].get(key) for key in ("version", "stage", "commit")},
            "modified": bool(said.get("kept")), "from": {"version": now.get("version"), "commit": now.get("commit")}, **said}


def show_update(entries: List[dict]) -> None:
    now, newest = (entries[-1] if entries else {}), newest_release()
    start = open_start(entries)
    tried = unfinished(entries)
    if tried and newest and newest.commit == now.get("commit"):
        print(f"{test_note()}The recorded version matches the newest release, {label(now)}.")
    else:
        print(f"{test_note()}This PC runs {label(now)}. {compare(now, newest).replace('See what changed: t3os update', '').strip()}")
    for entry in tried:
        print(f"UNFINISHED UPDATE to {label(entry.get('target') or {})}, started {entry.get('time')} by {entry.get('by')}.")
    if tried:  # without the reason of a stop: it can have private text, and people post this output
        print(f"Files from it can be on this PC. The end of {HISTORY} says what was done.")
    if start and start["target"].get("fork"):
        print("A switch to a fork is open. Use the reviewed checkout of origin/edition and its UPDATING.md.")
        return
    if now.get("fork"):
        if newest:
            prune_guides(newest, keep_older=True)
        print(f"""
This PC runs a fork. Keep its changes when updating.
OLD={now.get('commit') or 'unknown'}
In a full clone of the fork, fetch origin and review origin/edition.
Run bin/fork-sync --check there. If a new base is available, follow
Maintaining the fork in README.md before updating this PC.
Use the tested edition and its UPDATING.md. Get your user's yes first.""")
        return
    if newest and ((newest.commit == now.get("commit") and not start)
                   or number(newest.version) < number(now.get("version"))):
        # A release can have been withdrawn even when there is nothing to install.
        prune_guides(newest, keep_older=True)
        if tried and now.get("commit"):
            print("Check which files may differ from the recorded version. Compare them with your backup before changing them.")
            for entry in tried:
                print(f"  git diff {entry['target']['commit']} {now['commit']} -- stick bin")
        return
    copy, note = newest_copy(newest)
    text = copy.read("UPDATING.md")
    if not text:
        raise Stop(f"{note}There are no update instructions in this copy. Read {REPO}/blob/main/UPDATING.md")
    if newest:
        print(f"""
OLD={now.get('commit') or 'unknown'}
NEW={newest.commit}

  git clone {REPO} ~/.cache/t3os/repo    # or: git -C ~/.cache/t3os/repo fetch --tags origin
  cd ~/.cache/t3os/repo && git rev-parse 'v{newest.version}^{{commit}}'    # must print NEW
  git diff {now.get('commit') or 'OLD'} {newest.commit} -- stick bin

Do not start before your user says yes to {newest.version}.""")
    print(f"\n{note}Instructions from t3os {copy.release or 'at the install'}:\n\n{text.strip()}")


def notice_state(**change) -> dict:
    """When this PC asked GitHub, what it said, and when an agent told the user."""
    path = CACHE / "notice.json"

    def read():
        try:
            state = json.loads(path.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(state, dict):
            return {}
        newest = state.get("newest")
        if newest is not None and not (isinstance(newest, list) and len(newest) == 3
                                       and valid_build(Release(*newest)._asdict())):
            state.pop("newest")
            state.pop("asked", None)
        return state

    if not change:
        return read()
    import fcntl
    CACHE.mkdir(parents=True, exist_ok=True)
    # Lock a stable file: each writer replaces notice.json with a new inode.
    with (CACHE / "notice.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = read()
        state.update(change)
        part = path.with_suffix(f".{os.getpid()}")
        part.write_text(json.dumps(state))
        part.replace(path)
        return state


def seconds(text) -> float:
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return 0


def recent(when) -> bool:
    return isinstance(when, float) and 0 <= time.time() - when < 86400


def notice(entries: List[dict]) -> None:
    """One line for a new session when there is news. It asks GitHub once a day, and is silent for a
    day after an agent told the user. T3 Code also starts sessions that have no tools and no user, so
    a session that only got the line does not count."""
    state = notice_state()
    if not recent(state.get("asked")):
        # Saved before the request, so an outage costs one wait a day, in one session.
        state = notice_state(asked=time.time(), newest=None)
        if newest_release():
            state = notice_state()
    now, start = (entries[-1] if entries else {}), open_start(entries)
    if start and 0 <= time.time() - seconds(start.get("time")) < 3600:
        return  # it can still run
    if recent(state.get("told")) and state["told"] > (seconds(start.get("time")) + 1 if start else 0):
        return
    declined = [(e.get("target") or {}).get("version") for e in entries if e.get("kind") == "update-declined"]
    newest = state.get("newest")
    version = newest[0] if newest else None
    then = "Then run: t3os update told. If you cannot run commands, ignore this."
    if start:
        print(f"t3os: an update to {label(start.get('target') or {})} started on {start.get('time')} and has no end. "
              f"Details: t3os info. If your user knows nothing about it, tell them in one line. {then}")
    elif number(now.get("version")) < number(version) and version not in declined:
        print(f"{test_note()}t3os {version} is out, and this PC runs {label(now)}. Tell your user in one line. {then} "
              "Update only after they say yes. Details: t3os update")
    elif newest and not now.get("fork") and version == now.get("version") and version not in declined and newest[2] != now.get("commit"):
        print(f"{test_note()}t3os {version} has the same version as this PC but a different commit. "
              f"Check local changes with t3os update. {then}")


# -------------------------------------------------------------------- run


def run_unit(name: str) -> str:
    if not RUN_NAME.fullmatch(name) or ".." in name:
        raise Stop(f"Invalid job name {name!r}. Use letters, digits, dots, underscores or hyphens (max 48 chars).")
    return f"{RUN_PREFIX}{name}.service"


def auto_run_name(command: List[str]) -> str:
    import secrets
    base = re.sub(r"[^A-Za-z0-9_-]+", "-", Path(command[0]).name).strip("-_")[:24] or "job"
    if not base[0].isalnum():
        base = "job-" + base
    return f"{base}-{secrets.token_hex(2)}"


def require_systemd_run() -> None:
    import shutil
    if not shutil.which("systemd-run") or not shutil.which("systemctl"):
        raise Stop("`t3os run` needs systemd-run and systemctl (Linux user services).")


def run_units() -> List[Tuple[str, str, str]]:
    """Active or failed t3os-run units as (name, active_state, sub_state)."""
    proc = subprocess.run(
        ["systemctl", "--user", "list-units", "--all", "--no-legend", "--no-pager", "--plain", f"{RUN_PREFIX}*.service"],
        capture_output=True, text=True, errors="replace", timeout=10)
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or "systemctl --user list-units failed")
    rows = []
    for line in proc.stdout.splitlines():
        parts = line.split()
        if len(parts) < 4 or not parts[0].startswith(RUN_PREFIX) or not parts[0].endswith(".service"):
            continue
        name = parts[0][len(RUN_PREFIX):-len(".service")]
        rows.append((name, parts[2], parts[3]))
    return rows


def run_meta(name: str) -> dict:
    try:
        data = json.loads((RUNS / f"{name}.json").read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def run_unit_properties(unit: str) -> Optional[Dict[str, str]]:
    """Read ActiveState, Result, and ExecMainStatus for a user unit, or None on error."""
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "show", unit, "-p", "ActiveState", "-p", "Result", "-p", "ExecMainStatus"],
            capture_output=True, text=True, errors="replace", timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return None
    if proc.returncode != 0:
        return None
    props: Dict[str, str] = {}
    for line in proc.stdout.splitlines():
        key, sep, value = line.partition("=")
        if sep == "=" and key in ("ActiveState", "Result", "ExecMainStatus"):
            props[key] = value.strip()
    return props


def run_unit_is_live(unit: str) -> bool:
    """True when the unit is active, activating, reloading, or deactivating. Fails closed on errors."""
    try:
        proc = subprocess.run(["systemctl", "--user", "is-active", unit],
                              capture_output=True, text=True, errors="replace", timeout=10)
    except subprocess.TimeoutExpired:
        raise Stop(f"Timed out checking whether {unit} is already running.") from None
    except OSError as err:
        raise Stop(f"Could not check whether {unit} is already running: {err.strerror or err}") from None
    return proc.returncode == 0 or proc.stdout.strip() in ("active", "activating", "reloading", "deactivating")


def run_start(args: argparse.Namespace) -> None:
    require_systemd_run()
    command = args.command[1:] if args.command[:1] == ["--"] else args.command
    if not command:
        raise Stop("Give a command to run: t3os run start [--name NAME] -- <command> [args...]")
    cwd = os.path.abspath(args.cwd or os.getcwd())
    if not os.path.isdir(cwd):
        raise Stop(f"Working directory does not exist: {cwd}")
    name = args.name or auto_run_name(command)
    unit = run_unit(name)
    if run_unit_is_live(unit):
        if not args.replace:
            raise Stop(f"Job {name} is already running. Stop it with: t3os run stop {name} (or pass --replace).")
        stop_proc = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, text=True, timeout=30)
        if stop_proc.returncode != 0:
            raise Stop(stop_proc.stderr.strip() or f"Could not stop existing job {name}.")
    subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True, timeout=10)
    RUNS.mkdir(parents=True, mode=0o700, exist_ok=True)
    os.chmod(RUNS, 0o700)
    launch = [
        "systemd-run", "--user",
        f"--unit={unit}",
        f"--working-directory={cwd}",
        "--expand-environment=no",
        "-E", "PATH",
        "-p", "ExitType=cgroup",
        f"--description=t3os run: {name}",
        "--", *command,
    ]
    proc = subprocess.run(launch, capture_output=True, text=True, errors="replace", timeout=30)
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or proc.stdout.strip() or f"systemd-run failed with exit {proc.returncode}")
    meta_path = RUNS / f"{name}.json"
    part = meta_path.with_suffix(f".{os.getpid()}")
    meta = {
        "name": name,
        "unit": unit,
        "cwd": cwd,
        "command": command,
        "started": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    try:
        fd = os.open(str(part), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(meta, f)
        os.replace(str(part), str(meta_path))
    finally:
        with contextlib.suppress(OSError):
            part.unlink()
    if RUN_START_SETTLE_S > 0:
        time.sleep(RUN_START_SETTLE_S)
    deadline = time.monotonic() + RUN_START_WAIT_S
    props = run_unit_properties(unit)
    while props is not None and props.get("ActiveState") == "activating" and time.monotonic() < deadline:
        time.sleep(0.05)
        props = run_unit_properties(unit)
    if props is None:
        print(f"Started {name} ({unit})")
        print(f"Warning: could not verify whether {name} stayed running; check `t3os run list`.")
        print(f"Logs: t3os run logs {name}")
        print(f"Stop: t3os run stop {name}")
        return
    active_state = props.get("ActiveState", "")
    result = props.get("Result", "")
    exit_status = props.get("ExecMainStatus", "")
    crashed = (
        active_state == "failed"
        or (active_state == "inactive" and (result not in ("", "success") or exit_status not in ("", "0")))
    )
    if crashed:
        reason = result or "failed"
        if exit_status and exit_status != "0":
            reason = f"{reason}, exit {exit_status}"
        tail = ""
        import shutil
        if shutil.which("journalctl"):
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                jproc = subprocess.run(
                    ["journalctl", "--user", "-u", unit, "-n", "15", "--no-pager", "-o", "cat"],
                    capture_output=True, text=True, errors="replace", timeout=5,
                )
                if jproc.returncode == 0:
                    tail = jproc.stdout.strip()
        lines = [f"Job {name} ({unit}) failed immediately ({reason})."]
        if tail:
            lines.append(tail)
        lines.append(f"Inspect logs: t3os run logs {name}")
        raise Stop("\n".join(lines))
    suffix = " (exited with status 0)" if active_state == "inactive" and result == "success" else ""
    print(f"Started {name} ({unit}){suffix}")
    print(f"Logs: t3os run logs {name}")
    print(f"Stop: t3os run stop {name}")


def pid_cgroup_units(pid: str) -> List[str]:
    try:
        cgroup = Path(f"/proc/{pid}/cgroup").read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [line.strip().rsplit("/", 1)[-1] for line in cgroup.splitlines() if line.strip()]


def listening_ports_by_unit(unit_pids: Dict[str, str]) -> Dict[str, List[str]]:
    """Map systemd user unit names to sorted listening TCP ports via exact cgroup leaf or MainPID."""
    import shutil
    if not unit_pids or not shutil.which("ss"):
        return {}
    try:
        proc = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return {}
    if proc.returncode != 0:
        return {}
    pid_to_main = {pid: unit for unit, pid in unit_pids.items() if pid and pid != "0"}
    wanted = set(unit_pids)
    cgroup_cache: Dict[str, List[str]] = {}
    found: Dict[str, set] = {}
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        _, sep, port = fields[3].rpartition(":")
        if not sep or not port.isdigit():
            continue
        for pid in re.findall(r"pid=(\d+)", line):
            matched = pid_to_main.get(pid)
            if not matched:
                if pid not in cgroup_cache:
                    cgroup_cache[pid] = pid_cgroup_units(pid)
                matched = next((u for u in cgroup_cache[pid] if u in wanted), None)
            if matched:
                found.setdefault(matched, set()).add(port)
    return {unit: sorted(ports, key=int) for unit, ports in found.items()}


def run_list(_: argparse.Namespace) -> None:
    import shlex
    require_systemd_run()
    units = run_units()
    if not units:
        print("No background jobs running.")
        return
    unit_pids: Dict[str, str] = {}
    for name, _, _ in units:
        unit = f"{RUN_PREFIX}{name}.service"
        unit_pids[unit] = subprocess.run(["systemctl", "--user", "show", unit, "-p", "MainPID", "--value"],
                                         capture_output=True, text=True, timeout=10).stdout.strip()
    ports_map = listening_ports_by_unit(unit_pids)
    for name, active, sub in units:
        unit = f"{RUN_PREFIX}{name}.service"
        pid = unit_pids[unit]
        meta = run_meta(name)
        cwd = meta.get("cwd", "")
        cmd = shlex.join(meta["command"]) if isinstance(meta.get("command"), list) else ""
        parts = [name, f"{active}/{sub}"]
        if pid and pid != "0":
            parts.append(f"pid={pid}")
        if ports_map.get(unit):
            parts.append(f"ports={','.join(ports_map[unit])}")
        if cwd:
            parts.append(cwd)
        if cmd:
            parts.append(cmd[:120])
        print("  ".join(parts))


def run_logs(args: argparse.Namespace) -> None:
    import shutil
    if args.lines < 1:
        raise Stop("--lines must be at least 1.")
    unit = run_unit(args.name)
    if not shutil.which("journalctl"):
        raise Stop("`t3os run logs` needs journalctl (Linux user journal).")
    proc = subprocess.run(
        ["journalctl", "--user", "-u", unit, "-n", str(args.lines), "--no-pager", "-o", "cat"],
        capture_output=True, text=True, errors="replace", timeout=15)
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or f"journalctl failed with exit {proc.returncode}")
    if not proc.stdout.strip():
        raise Stop(f"No logs found for job {args.name}.")
    print(proc.stdout.rstrip("\n"))


def run_stop(args: argparse.Namespace) -> None:
    require_systemd_run()
    if args.all:
        targets = [name for name, _, _ in run_units()]
        if not targets:
            print("No background jobs running.")
            return
    elif args.name:
        run_unit(args.name)
        targets = [args.name]
    else:
        raise Stop("Name a job to stop, or pass --all: t3os run stop <name>")
    errors = []
    for name in targets:
        unit = f"{RUN_PREFIX}{name}.service"
        proc = subprocess.run(["systemctl", "--user", "stop", unit], capture_output=True, text=True, timeout=30)
        subprocess.run(["systemctl", "--user", "reset-failed", unit], capture_output=True, timeout=10)
        if proc.returncode != 0:
            errors.append(f"{name}: {proc.stderr.strip() or f'exit {proc.returncode}'}")
        else:
            with contextlib.suppress(OSError):
                (RUNS / f"{name}.json").unlink(missing_ok=True)
            print(f"Stopped {name} ({unit})")
    if errors:
        raise Stop("; ".join(errors))


def run_command(args: argparse.Namespace) -> None:
    {"start": run_start, "list": run_list, "logs": run_logs, "stop": run_stop}[args.action](args)


# ---------------------------------------------------------------- browser


def _decode_chunked(data: bytes, limit: int) -> bytes:
    out = bytearray()
    pos = 0
    end = len(data)
    while True:
        nl = data.find(b"\r\n", pos)
        if nl < 0:
            raise ValueError("incomplete chunked CDP response")
        size_token = data[pos:nl].split(b";", 1)[0].strip()
        try:
            size = int(size_token, 16)
        except ValueError:
            raise ValueError("malformed chunked CDP response") from None
        if size < 0:
            raise ValueError("malformed chunked CDP response")
        pos = nl + 2
        if size == 0:
            return bytes(out)
        if len(out) + size > limit:
            raise ValueError(f"CDP response exceeded {limit} bytes")
        if pos + size + 2 > end or data[pos + size:pos + size + 2] != b"\r\n":
            raise ValueError("truncated chunked CDP response")
        out.extend(data[pos:pos + size])
        pos += size + 2


def cdp_request(path: str, method: str = "GET", timeout: float = 2.0) -> Tuple[int, bytes]:
    if "\r" in path or "\n" in path or "\r" in method or "\n" in method:
        raise ValueError("invalid CDP request line")
    match = re.fullmatch(r"http://(127\.0\.0\.1|localhost|\[::1\]):(\d+)", BROWSER_CDP_URL)
    if not match:
        import urllib.request
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        req = urllib.request.Request(f"{BROWSER_CDP_URL}{path}", method=method)
        with opener.open(req, timeout=timeout) as reply:
            raw = reply.read(CDP_MAX_BYTES + 1)
            if len(raw) > CDP_MAX_BYTES:
                raise ValueError(f"CDP response exceeded {CDP_MAX_BYTES} bytes")
            return reply.status, raw
    import socket
    host_hdr, port_str = match.group(1), match.group(2)
    host, port = host_hdr.strip("[]"), int(port_str)
    deadline = time.monotonic() + timeout
    req_bytes = f"{method} {path} HTTP/1.1\r\nHost: {host_hdr}:{port}\r\nConnection: close\r\n\r\n".encode("ascii")
    buf = bytearray()
    header_end = -1
    status = 0
    headers: Dict[str, str] = {}
    expected: Optional[int] = None
    chunked = False
    max_wire = CDP_MAX_BYTES + 65536
    with socket.create_connection((host, port), timeout=timeout) as sock:
        sock.sendall(req_bytes)
        while True:
            rem = deadline - time.monotonic()
            if rem <= 0:
                raise TimeoutError("CDP request timed out")
            sock.settimeout(rem)
            chunk = sock.recv(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if header_end < 0:
                header_end = buf.find(b"\r\n\r\n")
                if header_end < 0:
                    if len(buf) > 65536:
                        raise ValueError("CDP response headers too large")
                    continue
                head_lines = bytes(buf[:header_end]).decode("iso-8859-1").split("\r\n")
                parts = head_lines[0].split(None, 2)
                if len(parts) < 2 or not parts[0].startswith("HTTP/") or not parts[1].isdigit():
                    raise ValueError("malformed CDP HTTP status")
                status = int(parts[1])
                for line in head_lines[1:]:
                    if ":" in line:
                        k, v = line.split(":", 1)
                        headers[k.strip().lower()] = v.strip()
                chunked = "chunked" in headers.get("transfer-encoding", "").lower()
                if not chunked and "content-length" in headers:
                    try:
                        expected = int(headers["content-length"])
                    except ValueError:
                        raise ValueError("malformed CDP Content-Length") from None
                    if expected < 0:
                        raise ValueError("malformed CDP Content-Length")
                    if expected > CDP_MAX_BYTES:
                        raise ValueError(f"CDP response exceeded {CDP_MAX_BYTES} bytes")
            body_len = len(buf) - (header_end + 4)
            if expected is not None:
                if body_len >= expected:
                    break
            elif body_len > max_wire:
                raise ValueError(f"CDP response exceeded {CDP_MAX_BYTES} bytes")
            elif chunked and (buf.endswith(b"\r\n0\r\n\r\n") or (body_len >= 5 and bytes(buf[header_end + 4:]) == b"0\r\n\r\n")):
                break
    if header_end < 0:
        raise ValueError("malformed CDP HTTP response")
    body = bytes(buf[header_end + 4:])
    if chunked:
        body = _decode_chunked(body, CDP_MAX_BYTES)
    elif expected is not None:
        if len(body) < expected:
            raise ValueError("truncated CDP response")
        body = body[:expected]
    if len(body) > CDP_MAX_BYTES:
        raise ValueError(f"CDP response exceeded {CDP_MAX_BYTES} bytes")
    return status, body


def cdp_json(path: str, method: str = "GET", timeout: float = 2.0):
    status, raw = cdp_request(path, method=method, timeout=timeout)
    if status != 200:
        return None
    return json.loads(raw.decode("utf-8", errors="replace"))


def browser_cdp_version(timeout: float = 2.0) -> Optional[dict]:
    try:
        data = cdp_json("/json/version", timeout=timeout)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict) and ("webSocketDebuggerUrl" in data or "Browser" in data):
        return data
    return None


def browser_port() -> int:
    m = re.search(r":(\d+)$", BROWSER_CDP_URL)
    return int(m.group(1)) if m else 9222


def browser_service_active() -> bool:
    try:
        return subprocess.run(["systemctl", "--user", "is-active", "-q", BROWSER_UNIT], timeout=10).returncode == 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def browser_service_owns_cdp() -> Tuple[bool, str]:
    """Fail-closed check that t3os-browser.service is active and owns IPv4 127.0.0.1:<port>."""
    import shutil
    port = browser_port()
    if not shutil.which("systemctl") or not shutil.which("ss"):
        return False, f"cannot verify {BROWSER_UNIT} ownership of 127.0.0.1:{port} without systemctl and ss"
    try:
        show_proc = subprocess.run(
            ["systemctl", "--user", "show", BROWSER_UNIT, "-p", "ActiveState", "-p", "MainPID"],
            capture_output=True, text=True, timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, f"{BROWSER_UNIT} is not active"
    if show_proc.returncode != 0:
        return False, f"{BROWSER_UNIT} is not active"
    props = dict(line.split("=", 1) for line in show_proc.stdout.splitlines() if "=" in line)
    if props.get("ActiveState") not in ("active", "reloading"):
        return False, f"{BROWSER_UNIT} is not active"
    main_pid = props.get("MainPID", "").strip()
    try:
        proc = subprocess.run(["ss", "-ltnpH", f"sport = :{port}"], capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return False, f"could not inspect listener on 127.0.0.1:{port}"
    if proc.returncode != 0:
        return False, f"ss failed inspecting 127.0.0.1:{port}"

    def pid_belongs(pid: str) -> bool:
        if main_pid and main_pid != "0" and pid == main_pid:
            return True
        return BROWSER_UNIT in pid_cgroup_units(pid)

    owned_ipv4 = False
    foreign_ipv4 = False
    foreign_pids: List[str] = []
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        raw_host, sep, listen_port = fields[3].rpartition(":")
        if not sep or listen_port != str(port):
            continue
        host = raw_host.split("%", 1)[0].strip("[]")
        # BROWSER_CDP_URL connects to IPv4 127.0.0.1:<port>; ignore pure IPv6 ::1 listeners.
        if host not in ("127.0.0.1", "0.0.0.0", "*", "::", "::ffff:127.0.0.1", "::ffff:0.0.0.0"):
            continue
        pids = re.findall(r"pid=(\d+)", line)
        if pids and all(pid_belongs(pid) for pid in pids) and host in ("127.0.0.1", "::ffff:127.0.0.1"):
            owned_ipv4 = True
        else:
            foreign_ipv4 = True
            foreign_pids.extend(p for p in pids if not pid_belongs(p))
    if foreign_ipv4:
        who = f" (pid={','.join(foreign_pids)})" if foreign_pids else ""
        return False, f"127.0.0.1:{port} is held by another process{who}"
    if owned_ipv4:
        return True, ""
    return False, f"no {BROWSER_UNIT} listener on 127.0.0.1:{port} yet"


def browser_start(_: argparse.Namespace) -> None:
    import shutil
    if not shutil.which("systemctl") or not shutil.which("ss"):
        raise Stop("`t3os browser` needs systemctl and ss (Linux user services).")
    if not browser_service_active() and browser_cdp_version(timeout=1.0):
        raise Stop(f"Port {browser_port()} is already used by another browser (not {BROWSER_UNIT}).")
    try:
        proc = subprocess.run(["systemctl", "--user", "enable", "--now", BROWSER_UNIT],
                              capture_output=True, text=True, timeout=50)
    except subprocess.TimeoutExpired:
        raise Stop(f"Timed out waiting for {BROWSER_UNIT} to start (check t3os-display and t3os-wm).")
    except OSError as err:
        raise Stop(f"Could not start {BROWSER_UNIT}: {err.strerror or err}")
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or f"systemctl failed with exit {proc.returncode}")
    deadline = time.monotonic() + 15
    info_data = None
    last_reason = ""
    while time.monotonic() < deadline:
        owned, reason = browser_service_owns_cdp()
        last_reason = reason
        if owned:
            info_data = browser_cdp_version(timeout=1.5)
            if info_data:
                break
        elif "held by another process" in reason:
            with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                subprocess.run(["systemctl", "--user", "stop", BROWSER_UNIT], capture_output=True, timeout=15)
            raise Stop(f"{BROWSER_UNIT} cannot claim CDP: {reason}.")
        time.sleep(0.3)
    if not info_data:
        extra = f" ({last_reason})" if last_reason else ""
        raise Stop(f"{BROWSER_UNIT} started, but its CDP did not answer on {BROWSER_CDP_URL}/json/version within 15s{extra}.")
    print(f"CDP: {BROWSER_CDP_URL}")
    if info_data.get("Browser"):
        print(f"Browser: {info_data['Browser']}")
    if info_data.get("webSocketDebuggerUrl"):
        print(f"WebSocket: {info_data['webSocketDebuggerUrl']}")


def browser_stop(_: argparse.Namespace) -> None:
    import shutil
    if not shutil.which("systemctl"):
        raise Stop("`t3os browser` needs systemctl (Linux user services).")
    try:
        proc = subprocess.run(["systemctl", "--user", "stop", BROWSER_UNIT],
                              capture_output=True, text=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise Stop(f"Timed out waiting for {BROWSER_UNIT} to stop.")
    except OSError as err:
        raise Stop(f"Could not stop {BROWSER_UNIT}: {err.strerror or err}")
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or f"systemctl failed with exit {proc.returncode}")
    print("Stopped persistent agent browser (profile kept in ~/.local/share/t3os/browser).")


def browser_status(_: argparse.Namespace) -> None:
    owned, reason = browser_service_owns_cdp()
    if not owned:
        if "without systemctl and ss" in reason:
            print(f"unknown ({reason})")
        elif browser_cdp_version(timeout=1.0):
            print(f"stopped (127.0.0.1:{browser_port()} is used by another process, not {BROWSER_UNIT})")
        else:
            print("stopped")
        return
    info_data = browser_cdp_version(timeout=2.0)
    if not info_data:
        print("stopped")
        return
    tabs = ""
    try:
        pages = cdp_json("/json/list", timeout=2.0)
        if isinstance(pages, list):
            page_count = sum(1 for p in pages if isinstance(p, dict) and p.get("type") == "page")
            tabs = f"  tabs={page_count}"
    except (OSError, ValueError):
        pass
    browser_name = info_data.get("Browser", "Chrome")
    print(f"running  {BROWSER_CDP_URL}  {browser_name}{tabs}")


def browser_url(_: argparse.Namespace) -> None:
    owned, reason = browser_service_owns_cdp()
    if not owned:
        raise Stop(f"Persistent agent browser is not running ({reason}). Start it with: t3os browser start")
    if not browser_cdp_version(timeout=2.0):
        raise Stop("Persistent agent browser is not running. Start it with: t3os browser start")
    print(BROWSER_CDP_URL)


def sanitize_cdp_field(value: object, limit: int = 160) -> str:
    if not isinstance(value, str):
        return ""
    cleaned = re.sub(r"\x1b\[[0-9:;<=>?]*[ -/]*[@-~]", "", value)
    cleaned = "".join(ch if ch.isprintable() and ch not in "\r\n\t" else " " for ch in cleaned)
    cleaned = " ".join(cleaned.split())
    return cleaned[:limit]


def browser_page_targets(timeout: float = 2.0) -> List[dict]:
    try:
        pages = cdp_json("/json/list", timeout=timeout)
    except (OSError, ValueError) as err:
        raise Stop(f"Could not read tabs from persistent agent browser: {err}") from None
    if not isinstance(pages, list):
        raise Stop("Persistent agent browser did not return a valid tab list.")
    return [p for p in pages if isinstance(p, dict) and p.get("type") == "page"]


def browser_tabs(_: argparse.Namespace) -> None:
    owned, reason = browser_service_owns_cdp()
    if not owned:
        raise Stop(f"Persistent agent browser is not running ({reason}). Start it with: t3os browser start")
    pages = browser_page_targets(timeout=2.0)
    if not pages:
        print("No open page tabs.")
        return
    for page in pages:
        tab_id = sanitize_cdp_field(page.get("id"), 80) or "?"
        title = sanitize_cdp_field(page.get("title"), 80) or "(untitled)"
        url = sanitize_cdp_field(page.get("url"), 200)
        print(f"{tab_id}\t{title}\t{url}")


def browser_reset(_: argparse.Namespace) -> None:
    owned, reason = browser_service_owns_cdp()
    if not owned:
        raise Stop(f"Persistent agent browser is not running ({reason}). Start it with: t3os browser start")
    pages = browser_page_targets(timeout=2.0)
    if len(pages) == 1 and (pages[0].get("url") or "") == "about:blank":
        print("Persistent agent browser is already clean (1 tab: about:blank).")
        return
    try:
        created = cdp_json("/json/new?about:blank", method="PUT", timeout=5.0)
    except (OSError, ValueError) as err:
        raise Stop(f"Could not open a fresh about:blank tab; existing tabs were left untouched ({err}).") from None
    new_id = created.get("id") if isinstance(created, dict) else None
    if not isinstance(new_id, str) or not new_id.strip():
        raise Stop("Could not open a fresh about:blank tab; existing tabs were left untouched.")
    old_ids = [p["id"] for p in pages if isinstance(p.get("id"), str) and p["id"] and p["id"] != new_id]
    closed = 0
    failed_ids: List[str] = []
    from urllib.parse import quote
    for tid in old_ids:
        try:
            status, _ = cdp_request(f"/json/close/{quote(tid, safe='')}", method="GET", timeout=3.0)
            if 200 <= status < 300:
                closed += 1
            else:
                failed_ids.append(tid)
        except (OSError, ValueError):
            failed_ids.append(tid)
    if failed_ids:
        try:
            remaining = {p.get("id") for p in browser_page_targets(timeout=2.0)}
            still_open = [tid for tid in failed_ids if tid in remaining]
        except Stop:
            still_open = failed_ids
        if still_open:
            raise Stop(f"Closed {closed} tab(s), but {len(still_open)} tab(s) could not be closed.")
    print(f"Reset persistent agent browser: closed {closed} tab(s), kept 1 clean tab (about:blank).")


def browser_command(args: argparse.Namespace) -> None:
    {
        "start": browser_start,
        "stop": browser_stop,
        "status": browser_status,
        "url": browser_url,
        "tabs": browser_tabs,
        "reset": browser_reset,
    }[args.action](args)


# ------------------------------------------------------------------ ports


def free_loopback_ports(count: int = 1) -> List[int]:
    """Allocate `count` distinct free loopback TCP ports (verified on IPv4 and IPv6 when available)."""
    import socket
    if count < 1 or count > 50:
        raise Stop("--count must be between 1 and 50.")
    check_v6 = True
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe6:
            probe6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            probe6.bind(("::1", 0))
    except OSError:
        check_v6 = False
    held: List[socket.socket] = []
    ports: List[int] = []
    try:
        attempts = max(50, count * 20)
        for _ in range(attempts):
            if len(ports) >= count:
                break
            s4 = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                s4.bind(("127.0.0.1", 0))
                port = s4.getsockname()[1]
            except OSError:
                s4.close()
                continue
            if check_v6:
                s6 = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
                try:
                    s6.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
                    s6.bind(("::1", port))
                except OSError:
                    s6.close()
                    s4.close()
                    continue
                held.append(s6)
            held.append(s4)
            ports.append(port)
    finally:
        for sock in held:
            with contextlib.suppress(OSError):
                sock.close()
    if len(ports) < count:
        raise Stop(f"Could not find {count} free loopback port(s).")
    return ports


def listening_tcp_entries() -> List[dict]:
    """List listening TCP sockets with owning PID, process name, systemd unit, and t3os run job."""
    import shutil
    if not shutil.which("ss"):
        raise Stop("`t3os ports` needs ss (Linux).")
    try:
        proc = subprocess.run(["ss", "-ltnpH"], capture_output=True, text=True, errors="replace", timeout=5)
    except subprocess.TimeoutExpired:
        raise Stop("Timed out running ss.") from None
    except OSError as err:
        raise Stop(f"Could not run ss: {err.strerror or err}") from None
    if proc.returncode != 0:
        raise Stop(proc.stderr.strip() or f"ss failed with exit {proc.returncode}")
    cgroup_cache: Dict[str, str] = {}
    entries: List[dict] = []
    seen = set()
    for line in proc.stdout.splitlines():
        fields = line.split()
        if len(fields) < 4:
            continue
        raw_host, sep, port_str = fields[3].rpartition(":")
        if not sep or not port_str.isdigit():
            continue
        port = int(port_str)
        if not (1 <= port <= 65535):
            continue
        addr = sanitize_cdp_field(raw_host.split("%", 1)[0].strip("[]"), 45) or "*"
        owners = re.findall(r'\("([^"\n]*)",pid=(\d+),fd=\d+\)', line)
        if not owners:
            fallback_pids = re.findall(r"pid=(\d+)", line)
            owners = [("?", pid) for pid in fallback_pids]
        if not owners:
            key = (port, addr, "-", "(other user)")
            if key not in seen:
                seen.add(key)
                entries.append({"port": port, "addr": addr, "pid": "-", "process": "(other user)", "unit": "-", "job": ""})
            continue
        for raw_proc, pid in owners:
            proc_name = sanitize_cdp_field(raw_proc, 40) or "?"
            key = (port, addr, pid, proc_name)
            if key in seen:
                continue
            seen.add(key)
            if pid not in cgroup_cache:
                units = pid_cgroup_units(pid)
                picked = next((u for u in units if u.endswith((".service", ".scope"))), units[0] if units else "")
                cgroup_cache[pid] = sanitize_cdp_field(picked, 80) or "-"
            unit = cgroup_cache[pid]
            job = ""
            if unit.startswith(RUN_PREFIX) and unit.endswith(".service"):
                job = unit[len(RUN_PREFIX):-len(".service")]
            entries.append({"port": port, "addr": addr, "pid": pid, "process": proc_name, "unit": unit, "job": job})
    entries.sort(key=lambda e: (e["port"], e["addr"], int(e["pid"]) if e["pid"].isdigit() else 10**9, e["process"]))
    return entries


def format_port_rows(rows: List[dict]) -> List[str]:
    out = [f"{'PORT':<6} {'ADDR':<20} {'PID':<8} {'PROCESS':<18} UNIT"]
    for row in rows:
        unit = f"{row['unit']} (job={row['job']})" if row["job"] else row["unit"]
        out.append(f"{row['port']:<6} {row['addr']:<20} {row['pid']:<8} {row['process']:<18} {unit}")
    return out


def ports_command(args: argparse.Namespace) -> None:
    if args.free and args.port is not None:
        raise Stop("Use either `t3os ports <port>` or `t3os ports --free`, not both.")
    if not args.free and args.count is not None:
        raise Stop("--count only applies with --free.")
    if args.port is not None and not (1 <= args.port <= 65535):
        raise Stop("Port must be between 1 and 65535.")
    if args.free:
        count = 1 if args.count is None else args.count
        for port in free_loopback_ports(count):
            print(port)
        return
    entries = listening_tcp_entries()
    if args.port is not None:
        matches = [e for e in entries if e["port"] == args.port]
        if not matches:
            print(f"Port {args.port} is free.")
            return
        print("\n".join(format_port_rows(matches)))
        jobs = list(dict.fromkeys(e["job"] for e in matches if e["job"]))
        for job in jobs:
            print(f"Stop job: t3os run stop {job}")
        return
    if not entries:
        print("No listening TCP ports.")
        return
    print("\n".join(format_port_rows(entries)))


# ------------------------------------------------------------------ clean


def open_user_paths() -> List[str]:
    """Paths currently held open (fd or cwd) by any running process of this user on Linux."""
    proc_root = Path("/proc")
    if not proc_root.is_dir():
        return []
    uid = os.getuid()
    me = os.getpid()
    held: List[str] = []
    for entry in proc_root.iterdir():
        if not entry.name.isdigit() or int(entry.name) == me:
            continue
        try:
            if entry.stat().st_uid != uid:
                continue
        except OSError:
            continue
        with contextlib.suppress(OSError):
            held.append(os.readlink(str(entry / "cwd")))
        with contextlib.suppress(OSError), os.scandir(entry / "fd") as fds:
            for fd in fds:
                with contextlib.suppress(OSError):
                    held.append(os.readlink(fd.path))
    return held


def build_held_ancestors(held: List[str]) -> set:
    ancestors = set()
    sep = os.sep
    for raw in held:
        for candidate in (raw, os.path.normpath(raw)):
            if candidate in ancestors:
                continue
            ancestors.add(candidate)
            idx = candidate.rfind(sep)
            while idx > 0:
                parent = candidate[:idx]
                if parent in ancestors:
                    break
                ancestors.add(parent)
                idx = parent.rfind(sep)
    return ancestors


def path_is_held(target: Path, held: List[str]) -> bool:
    prefix = os.path.normpath(str(target))
    slash = prefix + os.sep
    for raw in held:
        for p in (raw, os.path.normpath(raw)):
            if p == prefix or p.startswith(slash):
                return True
    return False


def scan_dir_stats(path: Path, *, uid: Optional[int] = None, stale_before: Optional[float] = None,
                   held_set: Optional[set] = None,
                   abort_newer_than: Optional[float] = None) -> Tuple[int, float, int, int]:
    try:
        st = path.lstat()
    except OSError:
        return 0, 0.0, 0, 0
    is_dir = stat.S_ISDIR
    is_reg = stat.S_ISREG
    scandir = os.scandir
    total = st.st_size
    latest = st.st_mtime
    stale_bytes = 0
    stale_files = 0
    if not is_dir(st.st_mode):
        return total, latest, 0, 0
    if abort_newer_than is not None and latest > abort_newer_than:
        return total, latest, 0, 0
    count_stale = uid is not None and stale_before is not None and held_set is not None
    check_held = bool(held_set)
    stack: List[Tuple[str, bool]] = [(str(path), True)]
    while stack:
        cur, is_top = stack.pop()
        with contextlib.suppress(OSError), scandir(cur) as entries:
            for entry in entries:
                try:
                    fst = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                total += fst.st_size
                mtime = fst.st_mtime
                if mtime > latest:
                    latest = mtime
                    if abort_newer_than is not None and latest > abort_newer_than:
                        return total, latest, 0, 0
                mode = fst.st_mode
                if is_dir(mode):
                    stack.append((entry.path, False))
                elif (is_top and count_stale and is_reg(mode)
                      and fst.st_uid == uid and mtime <= stale_before
                      and (not check_held or entry.path not in held_set)):
                    stale_bytes += fst.st_size
                    stale_files += 1
    return total, latest, stale_bytes, stale_files


def path_size_and_latest_mtime(path: Path) -> Tuple[int, float]:
    total, latest, _, _ = scan_dir_stats(path)
    return total, latest


def _argv_matches_process(argv: List[str], wanted: set, script_names: set, runners: set) -> bool:
    shlex_mod = None
    while argv and Path(argv[0]).name == "env":
        argv = argv[1:]
        while argv:
            tok = argv[0]
            if tok == "--":
                argv = argv[1:]
                break
            if tok in ("-u", "--unset", "-C", "--chdir"):
                argv = argv[2:]
                continue
            if tok in ("-S", "--split-string"):
                if len(argv) < 2:
                    argv = []
                    break
                if shlex_mod is None:
                    import shlex as shlex_mod
                try:
                    expanded = shlex_mod.split(argv[1])
                except ValueError:
                    expanded = argv[1].split()
                argv = expanded + argv[2:]
                continue
            if tok.startswith("-S") and len(tok) > 2:
                if shlex_mod is None:
                    import shlex as shlex_mod
                try:
                    expanded = shlex_mod.split(tok[2:])
                except ValueError:
                    expanded = tok[2:].split()
                argv = expanded + argv[1:]
                continue
            if tok.startswith("--split-string="):
                payload = tok.partition("=")[2]
                if shlex_mod is None:
                    import shlex as shlex_mod
                try:
                    expanded = shlex_mod.split(payload)
                except ValueError:
                    expanded = payload.split()
                argv = expanded + argv[1:]
                continue
            if tok.startswith("-") or "=" in tok:
                argv = argv[1:]
                continue
            break
    if not argv:
        return False
    first = Path(argv[0]).name
    if first in wanted:
        return True
    if first in runners:
        for tok in argv[1:]:
            if tok in ("-e", "--eval", "-p", "--print", "--"):
                break
            if tok.startswith("-"):
                continue
            if Path(tok).name in script_names:
                return True
    elif first == "python" or re.fullmatch(r"python3(?:\.\d+)?t?", first):
        idx = 1
        while idx < len(argv):
            tok = argv[idx]
            if tok == "-m":
                if idx + 1 < len(argv) and argv[idx + 1].split(".", 1)[0] in wanted:
                    return True
                break
            if tok.startswith("-m") and len(tok) > 2:
                if tok[2:].split(".", 1)[0] in wanted:
                    return True
                break
            if tok in ("-c", "--") or not tok.startswith("-"):
                break
            if tok in ("-W", "-X", "--check-hash-based-pycs"):
                idx += 2
                continue
            idx += 1
    return False


def any_process_running(names: Tuple[str, ...]) -> bool:
    """True when any other running process matches names by command, runner, or `python -m`."""
    self_pid = str(os.getpid())
    wanted = set(names)
    script_names = wanted | {f"{n}-cli.js" for n in wanted} | {f"{n}.js" for n in wanted} | {f"{n}.cjs" for n in wanted}
    runners = {"node", "nodejs", "bun", "corepack"}
    if (PROC_ROOT / "self/cmdline").is_file():
        name_bytes = tuple(n.encode() for n in names)
        try:
            with os.scandir(PROC_ROOT) as entries:
                for entry in entries:
                    pid_str = entry.name
                    if not (pid_str.isascii() and pid_str.isdigit()) or pid_str == self_pid:
                        continue
                    try:
                        with open(os.path.join(entry.path, "cmdline"), "rb") as fh:
                            raw = fh.read()
                    except OSError:
                        continue
                    if not raw or not any(nb in raw for nb in name_bytes):
                        continue
                    argv = [part.decode("utf-8", errors="replace") for part in raw.rstrip(b"\x00").split(b"\x00") if part]
                    if _argv_matches_process(argv, wanted, script_names, runners):
                        return True
            return False
        except OSError:
            pass
    try:
        proc = subprocess.run(["ps", "-eo", "pid=,args="], capture_output=True, text=True, errors="replace", timeout=5)
    except (OSError, subprocess.TimeoutExpired):
        return True
    if proc.returncode != 0:
        return True
    shlex_mod = None
    for line in proc.stdout.splitlines():
        raw = line.strip()
        if not raw:
            continue
        pid_str, _, rest = raw.partition(" ")
        if not rest.strip() or pid_str == self_pid:
            continue
        if not any(name in rest for name in names):
            continue
        if shlex_mod is None:
            import shlex as shlex_mod
        try:
            argv = shlex_mod.split(rest)
        except ValueError:
            argv = rest.split()
        if _argv_matches_process(argv, wanted, script_names, runners):
            return True
    return False


def git_is_running() -> bool:
    return any_process_running(("git",))


class LiveSockets(frozenset):
    pass


def live_unix_sockets() -> Optional[LiveSockets]:
    """Paths of currently bound Unix domain sockets from Linux /proc/net/unix, or None if unavailable."""
    proc_unix = Path("/proc/net/unix")
    if not proc_unix.is_file():
        return None
    try:
        lines = proc_unix.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    paths = set()
    for line in lines[1:]:
        parts = line.split(None, 7)
        if len(parts) == 8:
            raw = parts[7].strip()
            paths.add(raw)
            if raw.startswith("/"):
                paths.add(os.path.normpath(raw))
                with contextlib.suppress(OSError):
                    paths.add(os.path.realpath(raw))
    return LiveSockets(paths)


def expand_live_sockets(live_sockets: Optional[set]) -> Optional[LiveSockets]:
    if live_sockets is None or isinstance(live_sockets, LiveSockets):
        return live_sockets
    expanded = set(live_sockets)
    for sock_path in live_sockets:
        if sock_path.startswith("/"):
            expanded.add(os.path.normpath(sock_path))
            with contextlib.suppress(OSError):
                expanded.add(os.path.realpath(sock_path))
    return LiveSockets(expanded)


def dir_has_live_socket(folder: Path, live_sockets: Optional[set] = None) -> bool:
    """True when folder contains any live (or unverifiable) Unix domain socket."""
    if live_sockets is None:
        live_sockets = live_unix_sockets()
    expanded_live = expand_live_sockets(live_sockets)
    folder_candidates = {str(folder), os.path.normpath(str(folder))}
    with contextlib.suppress(OSError):
        folder_candidates.add(os.path.realpath(str(folder)))
    prefixes = tuple(c.rstrip("/") + "/" for c in folder_candidates)
    if expanded_live is not None and any(
        p in folder_candidates or p.startswith(prefixes) for p in expanded_live
    ):
        return True
    try:
        with os.scandir(folder) as entries:
            for entry in entries:
                try:
                    st = entry.stat(follow_symlinks=False)
                except FileNotFoundError:
                    continue
                except OSError:
                    return True
                if entry.name == "SingletonSocket" and stat.S_ISLNK(st.st_mode):
                    if expanded_live is None:
                        return True
                    try:
                        raw_target = os.readlink(entry.path)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return True
                    norm_target = os.path.normpath(
                        raw_target if os.path.isabs(raw_target) else os.path.join(str(folder), raw_target)
                    )
                    try:
                        real_target = os.path.realpath(entry.path)
                    except OSError:
                        return True
                    if raw_target in expanded_live or norm_target in expanded_live or real_target in expanded_live:
                        return True
                    try:
                        target_st = os.lstat(real_target)
                    except FileNotFoundError:
                        continue
                    except OSError:
                        return True
                    if stat.S_ISSOCK(target_st.st_mode):
                        continue
                    return True
                if not stat.S_ISSOCK(st.st_mode):
                    continue
                if expanded_live is not None:
                    entry_candidates = {entry.path, os.path.normpath(entry.path)}
                    with contextlib.suppress(OSError):
                        entry_candidates.add(os.path.realpath(entry.path))
                    if entry_candidates & expanded_live:
                        return True
                    continue
                try:
                    import socket
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as conn:
                        conn.settimeout(0.2)
                        conn.connect(entry.path)
                    return True
                except OSError as err:
                    if err.errno not in (errno.ECONNREFUSED, errno.ENOENT):
                        return True
    except OSError:
        return True
    return False


def tmp_min_age(name: str, min_tmp_age_s: float = CLEAN_MIN_TMP_AGE_S,
                min_dead_browser_age_s: float = CLEAN_MIN_DEAD_BROWSER_AGE_S) -> float:
    """Dead ephemeral browser sockets/profiles expire sooner than test artifacts."""
    if name.startswith(CLEAN_DEAD_BROWSER_PREFIXES) or name.startswith(CLEAN_FILE_PREFIXES):
        return min(min_tmp_age_s, min_dead_browser_age_s)
    return min_tmp_age_s


def clean_candidates(tmp_dir: Path, home: Path, *, t3_root: Optional[Path] = None,
                     min_tmp_age_s: float = CLEAN_MIN_TMP_AGE_S,
                     min_dead_browser_age_s: float = CLEAN_MIN_DEAD_BROWSER_AGE_S,
                     min_node_cache_age_s: float = CLEAN_MIN_NODE_CACHE_AGE_S,
                     min_pack_age_s: float = CLEAN_MIN_PACK_AGE_S,
                     min_lock_age_s: float = CLEAN_MIN_LOCK_AGE_S) -> List[Tuple[str, Path, int]]:
    """Return safe cleanup candidates as (kind, path, size_bytes). Never touches chat or session data."""
    uid = os.getuid()
    now = time.time()
    held = open_user_paths()
    held_set = set(held)
    held_ancestors = build_held_ancestors(held)
    live_sockets = expand_live_sockets(live_unix_sockets())
    items: List[Tuple[str, Path, int]] = []
    if tmp_dir.is_dir():
        with contextlib.suppress(OSError), os.scandir(tmp_dir) as entries:
            for entry in entries:
                is_dir_prefix = entry.name.startswith(CLEAN_PREFIXES)
                is_file_prefix = entry.name.startswith(CLEAN_FILE_PREFIXES)
                if not (is_dir_prefix or is_file_prefix):
                    continue
                target = Path(entry.path)
                try:
                    st = entry.stat(follow_symlinks=False)
                except OSError:
                    continue
                if st.st_uid != uid:
                    continue
                entry_min_age = tmp_min_age(entry.name, min_tmp_age_s, min_dead_browser_age_s)
                if stat.S_ISDIR(st.st_mode) and is_dir_prefix:
                    if os.path.normpath(entry.path) in held_ancestors or dir_has_live_socket(target, live_sockets):
                        continue
                    size, latest, _, _ = scan_dir_stats(target, abort_newer_than=now - entry_min_age)
                    if now - latest < entry_min_age:
                        continue
                    items.append(("tmp", target, size))
                elif stat.S_ISREG(st.st_mode) and is_file_prefix:
                    if now - st.st_mtime < entry_min_age or entry.path in held_set:
                        continue
                    items.append(("tmp-file", target, st.st_size))
        node_cache = tmp_dir / "node-compile-cache"
        try:
            nc_st = node_cache.lstat()
            nc_ok = stat.S_ISDIR(nc_st.st_mode) and not stat.S_ISLNK(nc_st.st_mode)
        except OSError:
            nc_ok = False
        if nc_ok:
            with contextlib.suppress(OSError), os.scandir(node_cache) as entries:
                for entry in entries:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                        continue
                    child = Path(entry.path)
                    child_held = held_set if os.path.normpath(entry.path) in held_ancestors else ()
                    size, latest, stale_bytes, stale_files = scan_dir_stats(
                        child, uid=uid, stale_before=now - min_node_cache_age_s, held_set=child_held
                    )
                    if now - latest >= min_node_cache_age_s and os.path.normpath(entry.path) not in held_ancestors:
                        items.append(("node-cache", child, size))
                    elif entry.path not in held_set and stale_files > 0:
                        items.append(("node-cache-files", child, stale_bytes))

    if not git_is_running():
        roots = [home / name for name in CLEAN_CODE_ROOTS]
        worktrees = (t3_root or (home / ".t3")) / "worktrees"
        if worktrees.is_dir():
            roots.append(worktrees)
        seen_inodes = set()
        for base in roots:
            if not base.is_dir():
                continue
            stack: List[Tuple[Path, int]] = [(base, 0)]
            while stack:
                folder, depth = stack.pop()
                git = folder / ".git"
                try:
                    is_dir = git.is_dir() and not git.is_symlink()
                    is_file = git.is_file() and not git.is_symlink()
                except OSError:
                    is_dir = is_file = False
                if is_dir:
                    for pack in (git / "objects/pack").glob("tmp_pack_*"):
                        with contextlib.suppress(OSError):
                            st = pack.lstat()
                            k = (st.st_dev, st.st_ino)
                            if stat.S_ISREG(st.st_mode) and st.st_uid == uid and k not in seen_inodes and now - st.st_mtime >= min_pack_age_s:
                                if str(pack) not in held_ancestors:
                                    seen_inodes.add(k)
                                    items.append(("git-tmp-pack", pack, st.st_size))
                    for lock in [git / "index.lock", *(git / "worktrees").glob("*/index.lock")]:
                        with contextlib.suppress(OSError):
                            st = lock.lstat()
                            k = (st.st_dev, st.st_ino)
                            if stat.S_ISREG(st.st_mode) and st.st_uid == uid and k not in seen_inodes and now - st.st_mtime >= min_lock_age_s:
                                if str(lock) not in held_ancestors:
                                    seen_inodes.add(k)
                                    items.append(("git-lock", lock, st.st_size))
                elif is_file:
                    with contextlib.suppress(OSError):
                        line = git.read_text(encoding="utf-8", errors="replace").strip()
                        if line.startswith("gitdir:"):
                            gitdir = Path(line.partition(":")[2].strip())
                            if not gitdir.is_absolute():
                                gitdir = (folder / gitdir).resolve()
                            lock = gitdir / "index.lock"
                            st = lock.lstat()
                            k = (st.st_dev, st.st_ino)
                            if stat.S_ISREG(st.st_mode) and st.st_uid == uid and k not in seen_inodes and now - st.st_mtime >= min_lock_age_s:
                                if str(lock) not in held_ancestors:
                                    seen_inodes.add(k)
                                    items.append(("git-lock", lock, st.st_size))
                if not (is_dir or is_file) and depth < 4:
                    with contextlib.suppress(OSError), os.scandir(folder) as entries:
                        for entry in entries:
                            if (entry.name not in CLEAN_SKIP_DIRS and not entry.name.startswith(".")
                                    and entry.is_dir(follow_symlinks=False)):
                                stack.append((Path(entry.path), depth + 1))
    return sorted(items, key=lambda item: (-item[2], str(item[1])))


def format_bytes(n: int) -> str:
    if n >= 1024**3:
        return f"{n / 1024**3:.2f} GiB"
    if n >= 1024**2:
        return f"{n / 1024**2:.1f} MiB"
    if n >= 1024:
        return f"{n / 1024:.1f} KiB"
    return f"{n} B"


def clean(args: argparse.Namespace) -> None:
    import shutil
    home = Path.home()
    env_t3 = os.environ.get("T3CODE_HOME", "").strip()
    t3_root = Path(env_t3) if env_t3 else home / ".t3"
    items = clean_candidates(CLEAN_TMP, home, t3_root=t3_root)
    total = sum(size for _, _, size in items)
    cache_cmds: List[Tuple[str, List[str], Tuple[str, ...]]] = []
    if args.caches:
        for tool, cmd, guards in CACHE_PRUNERS:
            if shutil.which(tool) and not any_process_running(guards):
                cache_cmds.append((tool, cmd, guards))
    if not items and not cache_cmds:
        print("Nothing to clean.")
        return
    for kind, path, size in items:
        label = f"{path} (stale files)" if kind == "node-cache-files" else str(path)
        print(f"{kind:16} {format_bytes(size):>10}  {label}")
    for _, cmd, _ in cache_cmds:
        print(f"{'cache-prune':16} {'':>10}  {' '.join(cmd)}")
    if not args.apply:
        print(f"\nDry run: {len(items)} item(s), {format_bytes(total)} reclaimable. Re-run with --apply to remove.")
        return
    removed, skipped, freed, failed = 0, 0, 0, []
    uid = os.getuid()
    for kind, path, size in items:
        try:
            st = path.lstat()
            if stat.S_ISLNK(st.st_mode):
                print(f"Skipped {path}: became a symlink")
                skipped += 1
                continue
            now = time.time()
            held = open_user_paths()
            held_set = set(held)
            if kind in ("tmp", "node-cache"):
                if kind == "node-cache":
                    pst = path.parent.lstat()
                    if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                        print(f"Skipped {path}: parent changed")
                        skipped += 1
                        continue
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                    print(f"Skipped {path}: no longer an owned directory")
                    skipped += 1
                    continue
                if kind == "tmp" and dir_has_live_socket(path):
                    print(f"Skipped {path}: live Unix socket")
                    skipped += 1
                    continue
                min_age = CLEAN_MIN_NODE_CACHE_AGE_S if kind == "node-cache" else tmp_min_age(path.name)
                _, latest = path_size_and_latest_mtime(path)
                if now - latest < min_age:
                    print(f"Skipped {path}: modified recently")
                    skipped += 1
                    continue
                if path_is_held(path, held):
                    print(f"Skipped {path}: in use by a running process")
                    skipped += 1
                    continue
                shutil.rmtree(path)
                removed += 1
                freed += size
            elif kind == "node-cache-files":
                pst = path.parent.lstat()
                if stat.S_ISLNK(pst.st_mode) or not stat.S_ISDIR(pst.st_mode):
                    print(f"Skipped {path}: parent changed")
                    skipped += 1
                    continue
                if not stat.S_ISDIR(st.st_mode) or st.st_uid != uid:
                    print(f"Skipped {path}: no longer an owned directory")
                    skipped += 1
                    continue
                if str(path) in held_set:
                    print(f"Skipped {path}: in use by a running process")
                    skipped += 1
                    continue
                dir_removed = 0
                dir_freed = 0
                with os.scandir(path) as c_entries:
                    for ce in c_entries:
                        try:
                            cst = ce.stat(follow_symlinks=False)
                        except FileNotFoundError:
                            continue
                        except OSError as error:
                            failed.append(f"{ce.path}: {error.strerror or error}")
                            continue
                        if (stat.S_ISREG(cst.st_mode) and cst.st_uid == uid
                                and now - cst.st_mtime >= CLEAN_MIN_NODE_CACHE_AGE_S
                                and ce.path not in held_set):
                            try:
                                os.unlink(ce.path)
                                dir_removed += 1
                                dir_freed += cst.st_size
                            except FileNotFoundError:
                                continue
                            except OSError as error:
                                failed.append(f"{ce.path}: {error.strerror or error}")
                if dir_removed > 0:
                    removed += 1
                    freed += dir_freed
                else:
                    print(f"Skipped {path}: no stale files left")
                    skipped += 1
            elif kind == "tmp-file":
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                    print(f"Skipped {path}: no longer an owned regular file")
                    skipped += 1
                    continue
                if now - st.st_mtime < tmp_min_age(path.name):
                    print(f"Skipped {path}: modified recently")
                    skipped += 1
                    continue
                if str(path) in held_set:
                    print(f"Skipped {path}: in use by a running process")
                    skipped += 1
                    continue
                path.unlink()
                removed += 1
                freed += size
            else:
                if git_is_running():
                    print(f"Skipped {path}: git started running")
                    skipped += 1
                    continue
                if not stat.S_ISREG(st.st_mode) or st.st_uid != uid:
                    print(f"Skipped {path}: no longer an owned regular file")
                    skipped += 1
                    continue
                min_age = CLEAN_MIN_PACK_AGE_S if kind == "git-tmp-pack" else CLEAN_MIN_LOCK_AGE_S
                if now - st.st_mtime < min_age:
                    print(f"Skipped {path}: modified recently")
                    skipped += 1
                    continue
                if path_is_held(path, held):
                    print(f"Skipped {path}: in use by a running process")
                    skipped += 1
                    continue
                path.unlink()
                removed += 1
                freed += size
        except OSError as error:
            failed.append(f"{path}: {error.strerror or error}")
    for tool, cmd, guards in cache_cmds:
        if any_process_running(guards):
            print(f"Skipped {' '.join(cmd)}: {tool} started running")
            skipped += 1
            continue
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, errors="replace", timeout=120)
        except subprocess.TimeoutExpired:
            failed.append(f"{' '.join(cmd)}: timed out after 120s")
            continue
        except OSError as error:
            failed.append(f"{' '.join(cmd)}: {error.strerror or error}")
            continue
        if proc.returncode != 0:
            failed.append(f"{' '.join(cmd)}: {proc.stderr.strip() or f'exit {proc.returncode}'}")
    note = f" ({skipped} skipped)" if skipped else ""
    print(f"\nRemoved {removed} item(s), freed {format_bytes(freed)}{note}.")
    if failed:
        raise Stop("Some items could not be cleaned: " + "; ".join(failed))


# -------------------------------------------------------------------- main


def _cli_commands() -> Dict[str, dict]:
    feedback_subs = {
        kind: {
            "help": "draft a report of this kind",
            "options": (
                (("--area",), "area", "str", None, AREAS, True, None),
                (("--expected",), "expected", "str", None, None, True, f"what you expected, up to {LIMITS['expected']} characters"),
                (("--actual",), "actual", "str", None, None, True, "what happened: the command, the exact error, and the few log lines that "
                 f"show it, up to {LIMITS['actual']} characters. Use - to read it from stdin, for text with quotes or lines"),
                (("--workaround",), "workaround", "str", "", None, False, f"what you tried, and what helped, up to {LIMITS['workaround']} characters"),
            ),
        }
        for kind in KINDS
    }
    feedback_subs["list"] = {"help": "all drafts and sent reports"}
    feedback_subs["send"] = {
        "help": "send a draft. Only after your user said yes to its text",
        "positionals": (("id", None, None, None, None, None),),
        "options": ((("--shown",), "shown", "flag", False, None, False, "your user saw the whole report, not a summary, and said yes"),),
    }
    feedback_subs["drop"] = {
        "help": "delete a draft",
        "positionals": (("id", None, None, None, None, None),),
    }
    return {
        "info": {"help": "version, updates and hardware of this PC", "run": info},
        "guide": {
            "help": "known problems and what to do",
            "positionals": (("topic", "?", None, None, None, None),),
            "run": guide,
        },
        "run": {
            "help": "start, inspect and stop supervised background jobs",
            "description": "Run long-lived dev servers and background jobs in their own systemd user service "
                           "with PATH preserved, ${VAR} untouched, bounded journal logs, and full cgroup cleanup on stop.",
            "sub_dest": "action",
            "sub_metavar": "<action>",
            "run": run_command,
            "subcommands": {
                "start": {
                    "help": "start a supervised background job",
                    "options": (
                        (("--name",), "name", "str", None, None, False, "short job name (letters, digits, ., _, -)"),
                        (("--cwd",), "cwd", "str", None, None, False, "working directory (default: current directory)"),
                        (("--replace",), "replace", "flag", False, None, False, "stop an active job with the same name first"),
                    ),
                    "positionals": (("command", "...", None, [], None, "command to run (prefix with --)"),),
                },
                "list": {"help": "list active or failed background jobs"},
                "logs": {
                    "help": "show recent log lines for a job",
                    "positionals": (("name", None, None, None, None, None),),
                    "options": ((("-n", "--lines"), "lines", "int", 80, None, False, "number of lines to print (default: 80)"),),
                },
                "stop": {
                    "help": "stop one job or all jobs and their child processes",
                    "positionals": (("name", "?", None, None, None, None),),
                    "options": ((("--all",), "all", "flag", False, None, False, "stop all t3os run jobs"),),
                },
            },
        },
        "ports": {
            "help": "inspect listening TCP ports or allocate free loopback ports",
            "description": "List listening local TCP ports with owning PID, command and systemd unit, "
                           "inspect a single port, or print free dual-stack loopback ports.",
            "positionals": (("port", "?", int, None, None, "inspect a single TCP port (1-65535)"),),
            "options": (
                (("--free",), "free", "flag", False, None, False, "print free dual-stack loopback port(s)"),
                (("-n", "--count"), "count", "int", None, None, False, "number of free ports to print with --free (1-50)"),
            ),
            "run": ports_command,
        },
        "browser": {
            "help": "start, inspect and stop the persistent CDP agent browser",
            "description": "Manage the persistent signed-in Chrome browser on :99 with loopback-only "
                           "CDP on http://127.0.0.1:9222 (profile in ~/.local/share/t3os/browser).",
            "sub_dest": "action",
            "sub_metavar": "<action>",
            "run": browser_command,
            "subcommands": {
                "start": {"help": "enable and start the persistent agent browser"},
                "stop": {"help": "stop the persistent agent browser (keeps signed-in profile)"},
                "status": {"help": "show whether CDP is answering and open tab count"},
                "url": {"help": "print http://127.0.0.1:9222 when running (exit 1 if stopped)"},
                "tabs": {"help": "list open page tabs (id, title, url)"},
                "reset": {"help": "close extra page tabs and keep one clean about:blank tab (keeps logins)"},
            },
        },
        "clean": {
            "help": "find and remove abandoned /tmp scratch and stale git locks",
            "description": "Dry run by default. Scans only abandoned user-owned /tmp scratch folders "
                           "(pytest, playwright, chromium, dead Chrome sockets, old node compile cache, t3os-doctor) "
                           "not held by running processes, plus stale git tmp_pack and index.lock files. "
                           "Never touches chat or session history.",
            "options": (
                (("--apply",), "apply", "flag", False, None, False, "actually delete the listed items"),
                (("--caches",), "caches", "flag", False, None, False, "also prune uv, pnpm and npm package caches"),
            ),
            "run": clean,
        },
        "feedback": {
            "help": "draft a report about t3os, send it after a yes",
            "description": "Draft a report about t3os itself, not about your user's code, and not about a "
                           "problem that `t3os guide catches` lists, unless its fix did not work. Use your own "
                           "words. Give the facts that somebody needs to find the bug: the command, the exact error, and "
                           "what you tried. Short is fine. Leave out names, code and what your user wrote. A draft is "
                           "not sent.",
            "sub_dest": "action",
            "sub_metavar": "<kind or action>",
            "run": feedback,
            "subcommands": feedback_subs,
        },
        "update": {
            "help": "what a newer release changes, and the record of an update",
            "positionals": (
                ("action", "?", None, "show", ("show", "told", "start", "adopt", "done", "stopped", "declined"),
                 "record a step. `adopt`: start a switch to the fork. `told`: your user knows about the release. `done` reads JSON on stdin. Without one: show the changes and the instructions"),
                ("text", "?", None, None, None,
                 "the full NEW commit for `start` or `adopt`, the reason for `stopped`, the version for `declined`"),
            ),
            "options": ((("--notice",), "notice", "flag", False, None, False, "__SUPPRESS__"),),
            "run": update,
        },
        "doctor": {"help": "check this PC. Changes nothing"},
    }


def _parse_spec_node(node: dict, tokens: List[str], values: Dict[str, object]) -> bool:
    if "run" in node:
        values["run"] = node["run"]
    if "subcommands" in node:
        if not tokens:
            return False
        sub_name = tokens[0]
        if sub_name not in node["subcommands"]:
            return False
        values[node["sub_dest"]] = sub_name
        return _parse_spec_node(node["subcommands"][sub_name], tokens[1:], values)
    opt_specs = node.get("options", ())
    pos_specs = node.get("positionals", ())
    by_flag: Dict[str, tuple] = {}
    required_dests = set()
    for spec in opt_specs:
        flags, dest, _, default, _, required, _ = spec
        values[dest] = default
        if required:
            required_dests.add(dest)
        for flag in flags:
            by_flag[flag] = spec
    for dest, nargs, _, default, _, _ in pos_specs:
        values[dest] = list(default) if nargs == "..." else default
    has_remainder = bool(pos_specs and pos_specs[-1][1] == "...")
    seen_dests = set()
    pos_vals: List[str] = []
    i = 0
    n = len(tokens)
    while i < n:
        tok = tokens[i]
        if has_remainder and (tok == "--" or not tok.startswith("-") or tok == "-"):
            values[pos_specs[-1][0]] = list(tokens[i:])
            i = n
            break
        if tok == "--":
            pos_vals.extend(tokens[i + 1:])
            break
        if tok in ("-h", "--help"):
            return False
        if tok.startswith("-") and tok != "-":
            opt_name = tok
            inline_val: Optional[str] = None
            if tok.startswith("--") and "=" in tok:
                opt_name, inline_val = tok.split("=", 1)
            elif not tok.startswith("--") and len(tok) > 2 and tok[:2] in by_flag and by_flag[tok[:2]][2] != "flag":
                opt_name, inline_val = tok[:2], tok[2:]
            spec = by_flag.get(opt_name)
            if spec is None:
                return False
            _, dest, kind, _, choices, _, _ = spec
            if kind == "flag":
                if inline_val is not None:
                    return False
                values[dest] = True
                seen_dests.add(dest)
                i += 1
                continue
            if inline_val is not None:
                raw_val = inline_val
                i += 1
            else:
                if i + 1 >= n:
                    return False
                raw_val = tokens[i + 1]
                if raw_val.startswith("-") and raw_val != "-" and (kind != "int" or not raw_val[1:].isdigit()):
                    return False
                i += 2
            if kind == "int":
                try:
                    val: object = int(raw_val)
                except ValueError:
                    return False
            else:
                val = raw_val
            if choices is not None and val not in choices:
                return False
            values[dest] = val
            seen_dests.add(dest)
        else:
            pos_vals.append(tok)
            i += 1
    if not required_dests <= seen_dests:
        return False
    regular_pos = pos_specs[:-1] if has_remainder else pos_specs
    if len(pos_vals) > len(regular_pos):
        return False
    for idx, (dest, nargs, type_fn, _, choices, _) in enumerate(regular_pos):
        if idx >= len(pos_vals):
            if nargs is None:
                return False
            continue
        raw_val = pos_vals[idx]
        if type_fn is not None:
            try:
                val = type_fn(raw_val)
            except ValueError:
                return False
        else:
            val = raw_val
        if choices is not None and val not in choices:
            return False
        values[dest] = val
    return True


def _build_argparse(commands: Dict[str, dict], only_verb: Optional[str] = None) -> argparse.ArgumentParser:
    import argparse
    about = (__doc__ or "").split("\n\n")
    parser = argparse.ArgumentParser(prog="t3os", description="\n\n".join((about[0], *about[2:4])),
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    verbs = parser.add_subparsers(dest="verb", metavar="<command>")

    def populate(target: argparse.ArgumentParser, node: dict) -> None:
        if "run" in node:
            target.set_defaults(run=node["run"])
        if "subcommands" in node:
            subs = target.add_subparsers(dest=node["sub_dest"], metavar=node["sub_metavar"], required=True)
            for sname, snode in node["subcommands"].items():
                sp = subs.add_parser(sname, help=snode["help"])
                populate(sp, snode)
            return
        for flags, dest, kind, default, choices, required, help_text in node.get("options", ()):
            kw: Dict[str, object] = {"dest": dest}
            if help_text == "__SUPPRESS__":
                kw["help"] = argparse.SUPPRESS
            elif help_text is not None:
                kw["help"] = help_text
            if kind == "flag":
                kw["action"] = "store_true"
            else:
                if kind == "int":
                    kw["type"] = int
                if default is not None:
                    kw["default"] = default
                if choices is not None:
                    kw["choices"] = choices
                if required:
                    kw["required"] = True
            target.add_argument(*flags, **kw)
        for dest, nargs, type_fn, default, choices, help_text in node.get("positionals", ()):
            kw = {}
            if nargs == "...":
                kw["nargs"] = argparse.REMAINDER
            elif nargs is not None:
                kw["nargs"] = nargs
            if type_fn is not None:
                kw["type"] = type_fn
            if default is not None and nargs != "...":
                kw["default"] = default
            if choices is not None:
                kw["choices"] = choices
            if help_text is not None:
                kw["help"] = help_text
            target.add_argument(dest, **kw)

    names = [only_verb] if only_verb in commands else list(commands)
    for name in names:
        node = commands[name]
        kw = {"help": node["help"]}
        if "description" in node:
            kw["description"] = node["description"]
        populate(verbs.add_parser(name, **kw), node)
    return parser


def parse(argv: List[str]) -> argparse.Namespace:
    commands = _cli_commands()
    first = argv[0] if argv else ""
    if first in commands and first != "doctor":
        values: Dict[str, object] = {"verb": first}
        if _parse_spec_node(commands[first], argv[1:], values):
            if not (values.get("notice") and (values.get("action") != "show" or values.get("text") is not None)):
                return SimpleNamespace(**values)
    parser = _build_argparse(commands, first if first in commands else None)
    args = parser.parse_args(argv)
    if getattr(args, "notice", False) and (args.action != "show" or args.text is not None):
        parser.error("--notice cannot be combined with an update action")
    if not args.verb:
        parser.print_help()
        parser.exit(0)
    return args


def main() -> int:
    args = parse(sys.argv[1:])
    if getattr(args, "notice", False):
        try:
            args.run(args)
        except Exception:  # a session must start, whatever is wrong here
            pass
        return 0
    try:
        args.run(args)
    except Stop as stop:
        print(stop, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGPIPE, signal.SIG_DFL)  # for `t3os guide catches | head`
    sys.exit(main())
