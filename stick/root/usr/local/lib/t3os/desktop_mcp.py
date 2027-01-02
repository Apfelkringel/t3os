"""Desktop MCP server: lets Claude Code and Codex see and drive a screen with
screenshots, the mouse, and the keyboard.

Each agent session gets its own screen (a t3os-space) on its first GUI action.
The session holds one connection to the t3os-space daemon, and the daemon
keeps up to three idle spaces for up to 30 minutes, even if this process
is killed or runs in Codex's sandbox. You watch any space from the main screen's
t3os menu. T3OS_DISPLAY=:99 makes a session share the main screen instead.

The space is tagged with the session's key (Claude's CLAUDE_CODE_SESSION_ID, or
the thread id Codex sends with each tool call), so the session's shell commands
get its DISPLAY too (see /usr/local/lib/t3os/agent-shell.sh).

Standard library only. Codex starts one of these per thread and keeps it until
its app server restarts, so the process must stay small.

desktop.sh registers it for each agent:
  claude mcp add --scope user desktop -- /usr/bin/python3 <this file>
  ~/.codex/config.toml: [mcp_servers.desktop], with default_tools_approval_mode = "approve"
"""

import base64
import contextlib
import json
import os
import re
import socket
import stat
import struct
import subprocess
import sys
import threading
import time
import zlib

SHARED_DISPLAY = os.environ.get("T3OS_DISPLAY")
SPACES = "/tmp/t3os-spaces"
X11_UNIX_DIR = "/tmp/.X11-unix"
DAEMON_TIMEOUT = 60  # seconds to wait for a single t3os-spaced reply (create waits up to 10 s for Xvnc)
BUTTONS = {"left": "1", "middle": "2", "right": "3"}
SCROLL = {"up": "4", "down": "5", "left": "6", "right": "7"}
KEYS_WAIT = 0.2  # seconds an app needs to read its keys before and after a change of the keyboard
TYPING_MARK = "0x10005433"  # "T3" in X11's vendor-specific keysym range
CHROME = ["google-chrome", "--force-dark-mode", "--ozone-platform=x11", "--password-store=basic",
          "--no-first-run", "--no-default-browser-check"]

LIFETIME = ("The screen and its apps stay open for up to 30 minutes after the session ends. "
            "Only the three most recently disconnected screens can wait.")
SCREENS = """You get a private screen for this session. The desktop tools show it and
control it. It starts at your first desktop tool call. Call screen_info before
you start a GUI app from the shell. Wait for its reply. Shells start headless
and should then use the private DISPLAY. Check it before starting the app.
To keep a GUI app open after its shell command ends, start it
with `setsid -f` or the launch tool. """ + LIFETIME

SHARED = """Your desktop tools use the shared screen DISPLAY={d}. Other sessions and
people can use it too."""

space: dict = {}  # n, display, port once this session has a screen
lock = threading.RLock()  # current() and spawn() use the screen they checked with display()
input_lock = threading.Lock()  # a click during typing can send half the text to another field
notices: list[str] = []  # told to the agent once, in the next tool result
session = {"key": os.environ.get("CLAUDE_CODE_SESSION_ID") or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")}  # Codex: set from each call
calling = threading.local()
cancellations: dict[str | int, threading.Event] = {}


class Image:
    """A PNG tool result."""

    def __init__(self, data: bytes) -> None:
        self.data = data


def daemon(msg: dict, retry: bool = True) -> dict:
    """Sends one request on this session's daemon connection. Opens it and
    creates the space on first use. Call with lock held."""
    if "conn" not in space:
        # Every account can write to /tmp. Whoever owns this folder owns the socket in
        # it, gets this session's commands, and chooses the screen that it uses.
        try:
            owner = os.lstat(SPACES)
        except OSError:
            owner = None  # no service yet: the connection below says so
        if owner and (not stat.S_ISDIR(owner.st_mode) or owner.st_uid != os.getuid()):
            raise RuntimeError(f"{SPACES} does not belong to this user, so this session gets no screen. The open "
                               f"screens of user ID {owner.st_uid} can be in it. Ask your user before you delete it.")
        conn = socket.socket(socket.AF_UNIX)
        conn.settimeout(DAEMON_TIMEOUT)
        try:
            conn.connect(f"{SPACES}/ctl.sock")
        except OSError as error:
            conn.close()
            raise RuntimeError(f"the screen service does not answer ({error}). After a start of the PC it "
                               "can need 40 seconds. Wait, then try again.") from None
        space["conn"], space["io"] = conn, conn.makefile()
    conn = space["conn"]
    conn.settimeout(DAEMON_TIMEOUT)
    try:
        conn.sendall((json.dumps(msg) + "\n").encode())
        line = space["io"].readline()
        if not line:
            raise ConnectionError("the t3os-space daemon closed the connection")
    except TimeoutError:
        drop()
        raise RuntimeError(
            f"the t3os-space daemon did not reply within {DAEMON_TIMEOUT} seconds. "
            "Check t3os-spaced before retrying."
        ) from None
    except OSError:
        # The daemon restarted, which deleted this session's screen. Start over
        # with a new one, so the session keeps working.
        drop()
        if msg["op"] != "create" or not retry:
            raise RuntimeError("this session has no screen now. t3os-spaced restarted and "
                               "removed it. Call screen_info for a new screen.")
        return daemon(msg, retry=False)
    else:
        # Keep the persistent socket blocking outside RPCs so owned()'s MSG_DONTWAIT
        # peek returns immediately instead of waiting on a socket timeout.
        conn.settimeout(None)
    reply = json.loads(line)
    if "error" in reply:
        raise RuntimeError(reply["error"])
    return reply


def drop() -> None:
    """Forgets this session's screen and closes its daemon connection."""
    if "conn" in space:
        space["io"].close()
        space["conn"].close()
    space.clear()


def owned() -> bool:
    """Whether the daemon still holds this session's connection, and so its
    screen. A restarted daemon closed it, and may have given the same screen
    number to another session, so the X socket alone proves nothing."""
    try:
        return space["conn"].recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT) != b""
    except BlockingIOError:
        return True  # open, nothing to read
    except OSError:
        return False


def answers(path: str) -> bool:
    """Whether a server listens on this socket. A killed X server leaves the file."""
    with socket.socket(socket.AF_UNIX) as probe:
        probe.settimeout(2)
        try:
            probe.connect(path)
        except OSError:
            return False
    return True


def folder() -> str:
    """The session's working directory, or / while it does not exist. Not the home folder:
    a command with a relative path must not change a file there."""
    try:
        return os.getcwd()
    except FileNotFoundError:
        # The agent removed its worktree, or left a branch and came back. Then there is a new
        # folder with the same path, but this process is still in the old one.
        path = os.readlink("/proc/self/cwd").removesuffix(" (deleted)")
        return path if os.path.isdir(path) else "/"


def display() -> str:
    """This session's display. Creates its space on first use."""
    if SHARED_DISPLAY:
        return SHARED_DISPLAY
    with lock:
        old = space.get("display")
        if old and (not owned() or not answers(f"/tmp/.X11-unix/X{100 + space['n']}")):
            # The daemon restarted, or the screen's X server died. Dropping the
            # connection deletes what is left of it; make a new one.
            drop()
            session["lost_screen"] = True
        pinned = getattr(calling, "screen", None)
        if pinned is not None and pinned is not space.get("conn"):
            raise RuntimeError("The screen was replaced during the action. Check the new screen before continuing.")
        if "display" not in space:
            with open(f"/proc/{os.getppid()}/comm") as f:
                agent = f.read().strip()
            space.update(daemon({"op": "create", "key": session["key"],
                                 "label": f"{agent.capitalize()} · {os.path.basename(folder()) or '/'}"}))
            if session.pop("lost_screen", False):
                notices.append(f"Your old screen is gone. You now have a new empty screen, "
                               f"DISPLAY={space['display']}. Start your apps again on "
                               f"DISPLAY={space['display']}. Chrome now saves downloads in "
                               f"~/Downloads/screen-{space['n']}/.")
        if hasattr(calling, "screen"):
            calling.screen = space.get("conn")
        return space["display"]


def current() -> dict:
    """A copy of this session's screen state, creating the screen if needed."""
    with lock:
        display()
        return dict(space)


def told(text: str = "ok") -> str:
    """A tool's reply, plus any notice the agent has not seen yet."""
    with lock:
        extra = notices[:]
        notices.clear()
    return "\n".join([text, *extra])


def run(*args: str, timeout: float = 30) -> bytes:
    """Runs a command on this session's screen and returns its stdout."""
    if args[:2] == ("xdotool", "type"):
        focus = run("xdotool", "getwindowfocus", "-f", timeout=5).strip()
        if not focus or calling.focus not in (None, focus):
            raise RuntimeError("The window lost focus. The rest of the text was not typed.")
        calling.focus = focus
    d = display()
    if args[0] == "xdotool" and args[1] != "mouseup":
        check_stop("No further input was sent.")
    fast = _x11_fast_run(d, args, timeout)
    if fast is not None:
        return fast
    # xdotool reads text with the C library locale, which falls back to ASCII if SSH sent one this PC does not have.
    out = subprocess.run(args, env={**os.environ, "DISPLAY": d, "LC_ALL": "C.UTF-8"},
                         capture_output=True, timeout=timeout)
    if out.returncode != 0:
        raise RuntimeError(out.stderr.decode(errors="replace").strip() or f"{args[0]} failed")
    # xdotool warns on both press and release but exits 0 and sends the other keys.
    if args[:2] == ("xdotool", "key") and b"No such key name" in out.stderr:
        warnings = dict.fromkeys(out.stderr.decode(errors="replace").splitlines())
        raise RuntimeError(told("\n".join(warnings) + "\nOther keys may have been pressed."))
    return out.stdout


def spawn(args: list[str]) -> str:
    """Starts a GUI program on this session's screen without waiting for it,
    in the session's working directory. In a space the daemon starts it inside
    the space's slice as a systemd unit; returns the unit name, or "" when the
    screen is shared."""
    cwd = folder()
    if SHARED_DISPLAY:
        check_stop("No program was started.")
        subprocess.Popen(args, env={**os.environ, "DISPLAY": SHARED_DISPLAY}, cwd=cwd, start_new_session=True,
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        return ""
    with lock:
        display()
        unit = f"t3os-space-{space['n']}-{os.urandom(4).hex()}.service"
        check_stop("No program was started.")
        daemon({"op": "run", "argv": args, "cwd": cwd, "unit": unit})
    return unit


def xprop(d: str, *args: str) -> str | None:
    out = subprocess.run(["xprop", *args], env={**os.environ, "DISPLAY": d}, capture_output=True,
                         text=True, timeout=10)
    return out.stdout if out.returncode == 0 else None


def app_windows(d: str, first_only: bool = False) -> list[str] | None:
    """Top-level app windows on display d as "id x y width height title" lines,
    without the tint2 top bar. None if the window manager is not up yet.
    Windows that close during the scan are skipped. first_only stops at the
    first app window."""
    handled, fast_rows = x11_app_windows(d, first_only=first_only)
    if handled:
        return fast_rows
    env = {**os.environ, "DISPLAY": d}
    out = xprop(d, "-root", "_NET_CLIENT_LIST")
    if out is None:
        raise RuntimeError(f"cannot read windows on {d}")
    if "window id" not in out:
        return None  # no _NET_CLIENT_LIST yet: openbox is still starting
    rows = []
    for wid in re.findall(r"0x[0-9a-f]+", out.split("#", 1)[1]):
        kind = xprop(d, "-id", wid, "_NET_WM_WINDOW_TYPE")
        if kind is None or "_NET_WM_WINDOW_TYPE_DOCK" in kind:
            continue
        if first_only:
            return [wid]
        name = subprocess.run(["xdotool", "getwindowname", wid], env=env, capture_output=True, text=True,
                              errors="replace", timeout=5)
        # xdotool getwindowgeometry adds the title bar and border to the position twice.
        geo = subprocess.run(["xwininfo", "-id", wid], env=env, capture_output=True, text=True,
                             errors="replace", timeout=5)
        if name.returncode != 0 or geo.returncode != 0:
            continue
        place = re.findall(r"^  (?:Absolute upper-left [XY]|Width|Height): +(-?\d+)$", geo.stdout, re.M)
        if len(place) >= 4:
            title = " ".join(name.stdout.strip().splitlines())  # one row per window
            rows.append(f"{wid} {' '.join(place[-4:])} {title}")
    return rows


# ------------------------------------------------------------------ tools

TOOLS: dict = {}


def tool(fn):
    """Registers fn as an MCP tool. Its docstring is the description, and its
    typed parameters are the input schema."""
    types = {int: "integer", float: "number", str: "string"}
    # Every idle agent session keeps this server open, so it does not load inspect.
    # Tools take ordinary named arguments, with optional arguments last.
    params = fn.__code__.co_varnames[:fn.__code__.co_argcount]
    required = len(params) - len(fn.__defaults__ or ())
    TOOLS[fn.__name__] = (fn, {
        "name": fn.__name__,
        "description": "\n".join(line.strip() for line in (fn.__doc__ or "").splitlines()),
        "inputSchema": {"type": "object",
                        "properties": {name: {"type": types[fn.__annotations__[name]]} for name in params},
                        "required": list(params[:required])},
    })
    return fn


def check_screen(d: str, kind: str) -> None:
    try:
        probe = subprocess.run(["xdpyinfo", "-display", d], capture_output=True, timeout=30)
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"{kind.capitalize()} screen {d} did not answer X11 within 30 seconds.") from None
    if probe.returncode:
        raise RuntimeError(f"Cannot connect to {kind} screen {d}.")


def tailnet_host(port: int) -> str:
    deadline = time.monotonic() + 1  # the daemon can still be busy with a new screen
    while True:
        try:
            status = subprocess.check_output(["tailscale", "serve", "status", "--json"],
                                             stderr=subprocess.DEVNULL, timeout=deadline - time.monotonic())
            forward = ((json.loads(status) or {}).get("TCP") or {}).get(str(port))
            if forward == {"TCPForward": f"localhost:{port}"}:
                # Tailscale can give the PC a different name, for example after a reinstall.
                info = subprocess.check_output(["tailscale", "status", "--json", "--peers=false"],
                                               stderr=subprocess.DEVNULL, timeout=deadline - time.monotonic())
                node = json.loads(info)
                if node.get("BackendState") != "Running":
                    return ""  # tailscale down keeps the forward and the name
                return node.get("Self", {}).get("DNSName", "").partition(".")[0]
        except (OSError, subprocess.SubprocessError, ValueError, AttributeError):
            return ""
        if forward or time.monotonic() + 0.1 > deadline:
            return ""
        time.sleep(0.1)


@tool
def screen_info() -> str:
    """Get the screen for this session. Call this before you start a GUI app.
    It returns DISPLAY and how a person can watch the screen. The reply also
    tells you how shell commands reach this screen."""
    if SHARED_DISPLAY:
        check_screen(SHARED_DISPLAY, "shared")
        return f"Shared screen DISPLAY={SHARED_DISPLAY}."
    s = current()
    d, port = s["display"], s["port"]
    check_screen(d, "private")
    shell = f'Run `echo "$DISPLAY"` in the next shell. If it differs, prefix GUI commands with DISPLAY={d}.'
    if host := tailnet_host(port):
        watch = f"To watch: vnc://{host}:{port} on the tailnet (without one, SSH tunnel to port {port})"
    else:
        host = os.uname().nodename
        watch = ("Could not confirm Tailscale sharing. To watch, use an SSH tunnel "
                 f"(`ssh -o ExitOnForwardFailure=yes -L {port}:localhost:{port} {host}`, then `vnc://localhost:{port}`)")
    return told(f"Private screen: space {s['n']}, DISPLAY={d}. {shell} {watch}, or t3os on the "
                f"main screen. {LIFETIME} "
                f"Chrome saves downloads in ~/Downloads/screen-{s['n']}/.")


def _x11_auth(dnum: bytes) -> tuple[bytes, bytes]:
    xauth = os.environ.get("XAUTHORITY") or os.path.expanduser("~/.Xauthority")
    try:
        with open(xauth, "rb") as fh:
            blob = fh.read()
    except OSError:
        return b"", b""
    host = os.uname().nodename.encode()
    i = 0
    end = len(blob)
    while i + 4 <= end:
        fam, alen = struct.unpack_from(">HH", blob, i)
        i += 4
        if i + alen + 2 > end:
            break
        addr = blob[i:i + alen]
        i += alen
        nlen, = struct.unpack_from(">H", blob, i)
        i += 2
        if i + nlen + 2 > end:
            break
        num = blob[i:i + nlen]
        i += nlen
        mlen, = struct.unpack_from(">H", blob, i)
        i += 2
        if i + mlen + 2 > end:
            break
        mname = blob[i:i + mlen]
        i += mlen
        dlen, = struct.unpack_from(">H", blob, i)
        i += 2
        if i + dlen > end:
            break
        mdata = blob[i:i + dlen]
        i += dlen
        if (fam == 65535 or (fam == 256 and addr == host)) and (num == b"" or num == dnum):
            return mname, mdata
    return b"", b""


def _png_chunk(kind: bytes, data: bytes) -> bytes:
    return struct.pack(">I", len(data)) + kind + data + struct.pack(">I", zlib.crc32(kind + data) & 0xFFFFFFFF)


def _x11_recv_exact(sock: socket.socket, n: int, deadline: float) -> bytearray:
    buf = bytearray(n)
    mv = memoryview(buf)
    got = 0
    while got < n:
        rem = deadline - time.monotonic()
        if rem <= 0:
            raise TimeoutError("X11 socket timed out")
        sock.settimeout(rem)
        chunk = sock.recv_into(mv[got:])
        if not chunk:
            raise EOFError("X11 socket closed")
        got += chunk
    return buf


def _x11_connect(d: str, deadline: float) -> tuple[socket.socket, int, int, int, dict[int, int], int, tuple[int, int, int] | None] | None:
    spec = d[4:] if d.startswith("unix:") else d
    if not spec.startswith(":"):
        return None
    dnum_str, _, scr_str = spec[1:].partition(".")
    if not (dnum_str.isascii() and dnum_str.isdigit()) or (scr_str and not (scr_str.isascii() and scr_str.isdigit())):
        return None
    screen_idx = int(scr_str) if scr_str else 0
    sock_path = os.path.join(X11_UNIX_DIR, f"X{dnum_str}")
    rem = deadline - time.monotonic()
    if rem <= 0:
        return None
    sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    try:
        sock.settimeout(rem)
        sock.connect(sock_path)
        auth_name, auth_data = _x11_auth(dnum_str.encode())
        an = auth_name + b"\x00" * ((-len(auth_name)) & 3)
        ad = auth_data + b"\x00" * ((-len(auth_data)) & 3)
        sock.sendall(struct.pack("<BxHHHHxx", ord("l"), 11, 0, len(auth_name), len(auth_data)) + an + ad)
        status, _, _, _, add_len = struct.unpack("<BBHHH", _x11_recv_exact(sock, 8, deadline))
        body = _x11_recv_exact(sock, add_len * 4, deadline)
        if status != 1 or len(body) < 32:
            sock.close()
            return None
        vendor_len = struct.unpack_from("<H", body, 16)[0]
        num_screens = body[20]
        num_formats = body[21]
        if body[22] != 0 or screen_idx >= num_screens:
            sock.close()
            return None
        off = 32 + ((vendor_len + 3) & ~3)
        bpp_by_depth: dict[int, int] = {}
        for _ in range(num_formats):
            depth, bpp = body[off], body[off + 1]
            bpp_by_depth[depth] = bpp
            off += 8
        root = w = h = root_depth = 0
        masks = None
        for idx in range(num_screens):
            cur_root = struct.unpack_from("<I", body, off)[0]
            cur_w, cur_h = struct.unpack_from("<HH", body, off + 20)
            cur_visual = struct.unpack_from("<I", body, off + 32)[0]
            cur_depth = body[off + 38]
            ndepths = body[off + 39]
            voff = off + 40
            cur_masks = None
            for _ in range(ndepths):
                _, nvis = struct.unpack_from("<BxHxxxx", body, voff)
                voff += 8
                for _ in range(nvis):
                    vid, _, _, _, rm, gm, bm = struct.unpack_from("<IBBHIIIxxxx", body, voff)
                    if vid == cur_visual:
                        cur_masks = (rm, gm, bm)
                    voff += 24
            if idx == screen_idx:
                root, w, h, root_depth, masks = cur_root, cur_w, cur_h, cur_depth, cur_masks
                break
            off = voff
        if not (0 < w <= 16384 and 0 < h <= 16384):
            sock.close()
            return None
        return sock, root, w, h, bpp_by_depth, root_depth, masks
    except (OSError, EOFError, struct.error, ValueError, IndexError):
        sock.close()
        return None


def x11_display_geometry(d: str, timeout: float = 5.0) -> tuple[int, int] | None:
    conn = _x11_connect(d, time.monotonic() + timeout)
    if conn is None:
        return None
    sock, _, w, h, _, _, _ = conn
    sock.close()
    return w, h


def x11_clear_caps_lock(d: str, timeout: float = 10.0) -> bool | None:
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, _, _, _, _, _, _ = conn
    try:
        with sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BxHHxx", 98, 5, 9) + b"XKEYBOARD\x00\x00\x00")
            rep = _x11_recv_exact(sock, 32, deadline)
            if rep[0] != 1 or rep[8] != 1:
                return None
            maj = rep[9]
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BBHHH", maj, 0, 2, 1, 0) + struct.pack("<BBHHH", maj, 4, 2, 0x0100, 0))
            rep_u = _x11_recv_exact(sock, 32, deadline)
            rep_s = _x11_recv_exact(sock, 32, deadline)
            if rep_u[0] != 1 or rep_u[1] != 1 or rep_s[0] != 1:
                return None
            if not (rep_s[11] & 0x02):
                return False
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            req = struct.pack("<BBHHBBBBBBBBH", maj, 5, 4, 0x0100, 0x02, 0x00, 0, 0, 0, 0, 0, 0, 0)
            sock.sendall(req + struct.pack("<BxH", 43, 1))
            sync = _x11_recv_exact(sock, 32, deadline)
            return True if sync[0] == 1 else None
    except (OSError, EOFError, struct.error, ValueError):
        return None


def x11_restore_caps_lock(d: str, timeout: float = 10.0) -> bool | None:
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, _, _, _, _, _, _ = conn
    try:
        with sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BxHHxx", 98, 5, 9) + b"XKEYBOARD\x00\x00\x00")
            rep = _x11_recv_exact(sock, 32, deadline)
            if rep[0] != 1 or rep[8] != 1:
                return None
            maj = rep[9]
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BBHHH", maj, 0, 2, 1, 0))
            rep_u = _x11_recv_exact(sock, 32, deadline)
            if rep_u[0] != 1 or rep_u[1] != 1:
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            req = struct.pack("<BBHHBBBBBBBBH", maj, 5, 4, 0x0100, 0x02, 0x02, 0, 0, 0, 0, 0, 0, 0)
            sock.sendall(req + struct.pack("<BxH", 43, 1))
            sync = _x11_recv_exact(sock, 32, deadline)
            return True if sync[0] == 1 else None
    except (OSError, EOFError, struct.error, ValueError):
        return None


def x11_input_focus(d: str, timeout: float = 5.0) -> int | None:
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, _, _, _, _, _, _ = conn
    try:
        with sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BxH", 43, 1))
            rep = _x11_recv_exact(sock, 32, deadline)
            if rep[0] != 1:
                return None
            focus = struct.unpack_from("<I", rep, 8)[0]
            return focus if focus > 1 else None
    except (OSError, EOFError, struct.error, ValueError):
        return None


def x11_wait_button_release(d: str, button: int, timeout: float = 15.0) -> bool | None:
    if not (1 <= button <= 5):
        return None
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, root, _, _, _, _, _ = conn
    bit = 1 << (7 + button)
    req = struct.pack("<BxHI", 38, 2, root)
    try:
        with sock:
            while True:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired("wait_button", timeout)
                sock.settimeout(rem)
                sock.sendall(req)
                rep = _x11_recv_exact(sock, 32, deadline)
                if rep[0] != 1 or rep[1] == 0:
                    return None
                if not (struct.unpack_from("<H", rep, 24)[0] & bit):
                    return True
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise subprocess.TimeoutExpired("wait_button", timeout)
                time.sleep(min(0.01, rem))
    except TimeoutError:
        raise subprocess.TimeoutExpired("wait_button", timeout) from None
    except (OSError, EOFError, struct.error, ValueError):
        return None


def x11_mouse_move(d: str, x: int, y: int, timeout: float = 30.0) -> bool | None:
    if not (0 <= x <= 32767 and 0 <= y <= 32767):
        return None
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, root, _, _, _, _, _ = conn
    try:
        with sock:
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BxHHxx", 98, 4, 5) + b"XTEST\x00\x00\x00")
            rep = _x11_recv_exact(sock, 32, deadline)
            if rep[0] != 1 or rep[8] != 1:
                return None
            major = rep[9]
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            fake = struct.pack("<BBHBB2xII8xhh7xB", major, 2, 9, 6, 0, 0, root, x, y, 0)
            sock.sendall(fake + struct.pack("<BxH", 43, 1))
            sync = _x11_recv_exact(sock, 32, deadline)
            return sync[0] == 1
    except (OSError, EOFError, struct.error, ValueError):
        return None


def _x11_fast_run(d: str, args: tuple[str, ...], timeout: float) -> bytes | None:
    if args == ("xdotool", "getdisplaygeometry"):
        geo = x11_display_geometry(d, timeout)
        return f"{geo[0]} {geo[1]}\n".encode() if geo is not None else None
    if args == ("xdotool", "getwindowfocus", "-f"):
        focus = x11_input_focus(d, timeout)
        return f"{focus}\n".encode() if focus is not None else None
    if len(args) == 4 and args[:2] == ("xdotool", "mousemove"):
        if args[2].isascii() and args[2].isdigit() and args[3].isascii() and args[3].isdigit():
            if x11_mouse_move(d, int(args[2]), int(args[3]), timeout):
                return b""
    if len(args) == 4 and args[:2] == (sys.executable, "-IS"):
        base = os.path.dirname(__file__)
        if args[2] == os.path.join(base, "wait_button.py") and args[3] in ("1", "2", "3", "4", "5"):
            if x11_wait_button_release(d, int(args[3]), timeout):
                return b""
        elif args[2] == os.path.join(base, "x11_keyboard.py"):
            if args[3] == "clear-caps":
                cleared = x11_clear_caps_lock(d, timeout)
                if cleared is not None:
                    return b"1" if cleared else b""
            elif args[3] == "restore-caps":
                if x11_restore_caps_lock(d, timeout):
                    return b""
    return None


def x11_app_windows(d: str, first_only: bool = False, timeout: float = 10.0) -> tuple[bool, list[str] | None]:
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return False, None
    sock, root, _, _, _, _, _ = conn
    try:
        with sock:
            def send_req(data: bytes) -> None:
                rem = deadline - time.monotonic()
                if rem <= 0:
                    raise TimeoutError("X11 socket timed out")
                sock.settimeout(rem)
                sock.sendall(data)

            names = (b"_NET_CLIENT_LIST", b"_NET_WM_WINDOW_TYPE", b"_NET_WM_WINDOW_TYPE_DOCK", b"_NET_WM_NAME")
            buf = bytearray()
            for nm in names:
                pad = (-len(nm)) & 3
                buf += struct.pack("<BBHHxx", 16, 1, 2 + (len(nm) + pad) // 4, len(nm)) + nm + b"\x00" * pad
            send_req(bytes(buf))
            atoms: dict[bytes, int] = {}
            for nm in names:
                rep = _x11_recv_exact(sock, 32, deadline)
                if rep[0] != 1:
                    return False, None
                atoms[nm] = struct.unpack_from("<I", rep, 8)[0]
            if not atoms[b"_NET_CLIENT_LIST"]:
                return True, None

            def get_prop(win: int, prop: int, long_len: int = 4096) -> tuple[int, int, bytes] | None:
                send_req(struct.pack("<BBHIIIII", 20, 0, 6, win, prop, 0, 0, long_len))
                rep = _x11_recv_exact(sock, 32, deadline)
                if rep[0] == 0:
                    return None
                if rep[0] != 1:
                    raise ValueError("unexpected X11 packet")
                fmt = rep[1]
                rlen = struct.unpack_from("<I", rep, 4)[0] * 4
                rtype = struct.unpack_from("<I", rep, 8)[0]
                nitems = struct.unpack_from("<I", rep, 16)[0]
                if rlen > 65536:
                    raise ValueError("X11 property reply too large")
                val = bytes(_x11_recv_exact(sock, rlen, deadline)) if rlen else b""
                nbytes = nitems * (fmt // 8) if fmt in (8, 16, 32) else 0
                if nbytes > len(val):
                    raise ValueError("truncated X11 property reply")
                return rtype, fmt, val[:nbytes]

            cl = get_prop(root, atoms[b"_NET_CLIENT_LIST"])
            if cl is None:
                return False, None
            if cl[0] == 0:
                return True, None
            if cl[1] != 32:
                return False, None
            wids = struct.unpack(f"<{len(cl[2]) // 4}I", cl[2])
            wtype_atom = atoms[b"_NET_WM_WINDOW_TYPE"]
            dock_atom = atoms[b"_NET_WM_WINDOW_TYPE_DOCK"]
            name_atom = atoms[b"_NET_WM_NAME"]
            rows: list[str] = []
            for wid in wids:
                if wtype_atom:
                    wt = get_prop(wid, wtype_atom, 64)
                    if wt is None:
                        continue
                    if wt[0] != 0 and wt[1] == 32 and dock_atom:
                        if dock_atom in struct.unpack(f"<{len(wt[2]) // 4}I", wt[2]):
                            continue
                wh = hex(wid)
                if first_only:
                    return True, [wh]
                title_bytes = b""
                if name_atom:
                    tprop = get_prop(wid, name_atom, 1024)
                    if tprop is None:
                        continue
                    if tprop[0] != 0 and tprop[1] == 8:
                        title_bytes = tprop[2]
                if not title_bytes:
                    tprop = get_prop(wid, 39, 1024)
                    if tprop is None:
                        continue
                    if tprop[0] != 0 and tprop[1] == 8:
                        title_bytes = tprop[2]
                send_req(struct.pack("<BxHI", 14, 2, wid) + struct.pack("<BxHIIhh", 40, 4, wid, root, 0, 0))
                rep_g = _x11_recv_exact(sock, 32, deadline)
                rep_t = _x11_recv_exact(sock, 32, deadline)
                if rep_g[0] == 0 or rep_t[0] == 0:
                    continue
                if rep_g[0] != 1 or rep_t[0] != 1:
                    return False, None
                _, _, gw, gh = struct.unpack_from("<hhHH", rep_g, 12)
                ax, ay = struct.unpack_from("<hh", rep_t, 12)
                title = " ".join(title_bytes.decode("utf-8", errors="replace").strip().splitlines())
                rows.append(f"{wh} {ax} {ay} {gw} {gh} {title}")
            return True, rows
    except (OSError, EOFError, struct.error, ValueError, IndexError):
        return False, None


_shot_pool_lock = threading.Lock()
_shot_work = None
_shot_workers = 0


def _ensure_shot_pool() -> tuple[object, int]:
    global _shot_work, _shot_workers
    if _shot_work is not None:
        return _shot_work, _shot_workers
    with _shot_pool_lock:
        if _shot_work is None:
            import queue
            q: queue.SimpleQueue = queue.SimpleQueue()
            n = min(4, max(1, os.cpu_count() or 1))

            def worker() -> None:
                while True:
                    idx, fn, arg, results, remaining, done = q.get()
                    try:
                        results[idx] = (True, fn(*arg))
                    except Exception as err:
                        results[idx] = (False, err)
                    with done[0]:
                        remaining[0] -= 1
                        if remaining[0] == 0:
                            done[1].set()

            for _ in range(n):
                threading.Thread(target=worker, daemon=True).start()
            _shot_work, _shot_workers = q, n
    return _shot_work, _shot_workers


def _adler32_combine(parts: list[tuple[bytes, int, int]]) -> int:
    mod = 65521
    adler = 1
    for _, a2, n2 in parts:
        rem = n2 % mod
        s1 = adler & 0xFFFF
        s2 = (adler >> 16) & 0xFFFF
        s2 = (s2 + rem * s1 + ((a2 >> 16) & 0xFFFF) + mod - rem) % mod
        s1 = (s1 + (a2 & 0xFFFF) + mod - 1) % mod
        adler = (s2 << 16) | s1
    return adler


def _encode_png_strip(raw: bytearray, w: int, y0: int, y1: int) -> tuple[bytes, int, int]:
    sh = y1 - y0
    row_bgra = w * 4
    row_rgb = w * 3
    stride = row_rgb + 1
    s0, s1 = y0 * row_bgra, y1 * row_bgra
    rgb = bytearray(w * sh * 3)
    rgb[0::3] = raw[s0 + 2:s1:4]
    rgb[1::3] = raw[s0 + 1:s1:4]
    rgb[2::3] = raw[s0:s1:4]
    rows = bytearray(stride * sh)
    for y in range(sh):
        o = y * stride + 1
        rows[o:o + row_rgb] = rgb[y * row_rgb:(y + 1) * row_rgb]
    co = zlib.compressobj(1, zlib.DEFLATED, -15)
    return co.compress(rows) + co.flush(zlib.Z_SYNC_FLUSH), zlib.adler32(rows), len(rows)


def _encode_png_bgra(raw: bytearray, w: int, h: int) -> bytes:
    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    if h >= 64 and w * h >= 65536 and (os.cpu_count() or 1) > 1:
        q, n = _ensure_shot_pool()
        strip_h = (h + n - 1) // n
        strips = [(y, min(h, y + strip_h)) for y in range(0, h, strip_h)]
        results: list = [None] * len(strips)
        remaining = [len(strips)]
        done = (threading.Lock(), threading.Event())
        for idx, (y0, y1) in enumerate(strips):
            q.put((idx, _encode_png_strip, (raw, w, y0, y1), results, remaining, done))
        done[1].wait()
        parts: list[tuple[bytes, int, int]] = []
        for ok, val in results:
            if not ok:
                raise val
            parts.append(val)
        adler = _adler32_combine(parts)
        idat = b"\x78\x01" + b"".join(p[0] for p in parts) + b"\x01\x00\x00\xff\xff" + struct.pack(">I", adler)
    else:
        row_rgb = w * 3
        stride = row_rgb + 1
        rgb = bytearray(w * h * 3)
        rgb[0::3] = raw[2::4]
        rgb[1::3] = raw[1::4]
        rgb[2::3] = raw[0::4]
        rows = bytearray(stride * h)
        for y in range(h):
            o = y * stride + 1
            rows[o:o + row_rgb] = rgb[y * row_rgb:(y + 1) * row_rgb]
        idat = zlib.compress(rows, 1)
    return b"\x89PNG\r\n\x1a\n" + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def x11_screenshot(d: str, timeout: float = 30.0) -> bytes | None:
    """Grab the root window over a local X11 Unix socket and encode PNG (level 1).
    Returns None for non-local displays, non-32bpp RGB888 visuals, or socket errors
    so the caller can fall back to ImageMagick `import` without libX11 crash risk."""
    deadline = time.monotonic() + timeout
    conn = _x11_connect(d, deadline)
    if conn is None:
        return None
    sock, root, w, h, bpp_by_depth, root_depth, masks = conn
    try:
        with sock:
            if bpp_by_depth.get(root_depth) != 32 or masks != (0xFF0000, 0x00FF00, 0x0000FF):
                return None
            if w * h > 33_554_304:
                return None
            rem = deadline - time.monotonic()
            if rem <= 0:
                return None
            sock.settimeout(rem)
            sock.sendall(struct.pack("<BBHIhhHHI", 73, 2, 5, root, 0, 0, w, h, 0xFFFFFFFF))
            rep = _x11_recv_exact(sock, 32, deadline)
            if rep[0] != 1:
                return None
            reply_bytes = struct.unpack_from("<I", rep, 4)[0] * 4
            expected = w * h * 4
            if reply_bytes < expected or reply_bytes > expected + 4096:
                return None
            raw = _x11_recv_exact(sock, reply_bytes, deadline)
    except (OSError, EOFError, struct.error, ValueError, IndexError):
        return None
    if len(raw) > expected:
        del raw[expected:]
    return _encode_png_bgra(raw, w, h)


@tool
def screenshot():
    """Take a screenshot of the full screen (1440x900). Other tools use the
    pixel coordinates of this image. The bar at the bottom names the open
    windows. The one with a pink line gets the keys that you type."""
    s = None if SHARED_DISPLAY else current()
    d = SHARED_DISPLAY or s["display"]
    raw = x11_screenshot(d)
    # The default level (7) takes more CPU time than the rest of the screenshot. Level 1 gives the same pixels.
    image = Image(raw if raw is not None else run("import", "-window", "root", "-define", "png:compression-level=1", "png:-"))
    if s is None:
        return image
    hint = ""
    try:
        if not app_windows(d, first_only=True):
            hint = (f"No app windows on this screen ({d}) yet. "
                    f"Check that the app started with DISPLAY={d}.")
    except Exception:  # the hint is optional; never fail the screenshot
        pass
    if current() != s:  # a new screen can have the same number, but not the same connection
        raise RuntimeError(told("The screen was replaced during the screenshot. Take a new screenshot."))
    note = told(hint).strip()
    return [image, note] if note else image


def check_stop(done: str) -> None:
    """Keys and clicks wait for the text before them. The person can stop the agent in that time."""
    event = cancellations.get(getattr(calling, "id", None))
    if event and event.is_set():
        raise RuntimeError(f"Stopped. {done}")


@contextlib.contextmanager
def action(stopped: str):
    """Keep the same screen connection from the first input to the last."""
    with input_lock:
        check_stop(stopped)
        calling.screen = calling.focus = None
        try:
            yield
        finally:
            del calling.screen, calling.focus


def mouse(x: int, y: int, *args: str, wait_for: str = "", target: tuple[int, int] | None = None,
          timeout: float = 30) -> str:
    with action("The mouse did nothing."):
        width, height = map(int, run("xdotool", "getdisplaygeometry").split())
        points = ((x, y), target) if target else ((x, y),)
        for px, py in points:
            if type(px) is not int or type(py) is not int or not (0 <= px < width and 0 <= py < height):
                raise ValueError(f"({px}, {py}) is outside the screen, which is {width}x{height}")
        try:
            run("xdotool", "mousemove", str(x), str(y), *args, timeout=timeout)
        except Exception:
            if target:
                with contextlib.suppress(Exception):
                    run("xdotool", "mouseup", "1")
            raise
        if wait_for:
            # Openbox can hold a button event back while the app already gets keys.
            # Xlib exits if the screen goes away, so it runs in a process of its own.
            try:
                run(sys.executable, "-IS", os.path.join(os.path.dirname(__file__), "wait_button.py"),
                    wait_for, timeout=15)
            except subprocess.TimeoutExpired:
                raise RuntimeError("The mouse action did not arrive within 15 seconds. "
                                   "Check the focus before you type.") from None
    return told()


@tool
def click(x: int, y: int, button: str = "left", count: int = 1) -> str:
    """Move the mouse to (x, y) and click. button: left, middle, or right.
    count: 2 gives a double click."""
    number = BUTTONS[button]
    if type(count) is not int or count < 1:
        raise ValueError("click count must be a positive integer")
    return mouse(x, y, "click", "--repeat", str(count), number, wait_for=number)


@tool
def move(x: int, y: int) -> str:
    """Move the mouse to (x, y) with no click. Use this for hover menus."""
    return mouse(x, y)


@tool
def drag(x1: int, y1: int, x2: int, y2: int) -> str:
    """Drag with the left button from (x1, y1) to (x2, y2)."""
    # xdotool takes a negative x for an option. A failure after mousedown leaves the button down.
    if x1 < 0 or x2 < 0:
        raise ValueError("drag needs non-negative x coordinates")
    # Openbox starts the drag on the first motion. Give it a second one to move the window.
    # A drop on a page in Chrome needs three motions over the target. abs() keeps them on screen.
    end = [arg for x in (abs(x2 - 2), abs(x2 - 1), x2) for arg in ("mousemove", str(x), str(y2), "sleep", "0.02")]
    return mouse(x1, y1, "mousedown", "1", "sleep", "0.02",
                 "mousemove", str((x1 + x2) // 2), str((y1 + y2) // 2), "sleep", "0.02",
                 *end, "mouseup", "1", wait_for="1", target=(x2, y2))


def keyboard(*args: str) -> bytes:
    """Runs the X11 keyboard helper on this session's screen."""
    return run(sys.executable, "-IS", os.path.join(os.path.dirname(__file__), "x11_keyboard.py"),
               *args, timeout=10)


@contextlib.contextmanager
def without_caps_lock(stopped: str = "No further input was sent."):
    """Clears Caps Lock during keyboard input and restores it afterwards."""
    check_stop(stopped)
    locked = keyboard("clear-caps").strip() == b"1"
    try:
        yield
    except BaseException:
        if locked:
            with contextlib.suppress(Exception):
                keyboard("restore-caps")
        raise
    else:
        if locked:
            keyboard("restore-caps")


def type_keys(text: str) -> None:
    if not text:
        return
    # In parts, because xdotool types all that it got, also after the person stopped the agent.
    # Each Return key is a part of its own, so a stop in the middle of a line does not run it.
    with without_caps_lock():
        while text:
            check_stop("Only a part of the text was typed.")
            # It types about 140 characters per second. Leave room for a busy box.
            end = 1 if text[0] == "\r" else len(text[:100].split("\r")[0])
            run("xdotool", "type", "--delay", "12", "--", text[:end], timeout=33)
            text = text[end:]


def set_keys(codes: list[str], names: list[str]) -> None:
    """Puts each key name on a keycode. An empty name frees the keycode."""
    run("xmodmap", *[a for code, name in zip(codes, names) for a in ("-e", f"keycode {code} = {name}")])


def type_with_spare_keys(text: str) -> None:
    # xdotool puts a character that has no key on a spare key, and takes it off
    # again right after the press. An app that reads the key later loses the
    # character. So put them on spare keys before typing, and leave them there
    # until the app is done. Type in parts if there are more than spare keys.

    # The screen can outlive a process killed while typing. X11 uses the first four
    # keysyms for its two groups. Mark the fifth so the next process can reuse our
    # keys without taking any of the user's. Free them all even after a shorter text.
    # Read the XTEST keyboard directly: TigerVNC fills temporary keys on the master
    # keyboard that vanish on the first XTEST key, hiding XTEST's free keys.
    keymap = keyboard("spare-keys", TYPING_MARK).decode()
    borrowed = re.findall(rf"^keycode +(\d+) = (?:\S+ ){{4}}{TYPING_MARK}$", keymap, re.M)
    free = re.findall(r"^keycode +(\d+) =\s*$", keymap, re.M)
    spare = sorted(dict.fromkeys(borrowed + free), key=int)
    if not spare:
        raise RuntimeError("this screen has no spare keys for characters outside ASCII")
    used = 0
    try:
        while text:
            extra = list(dict.fromkeys(c for c in text if c > "\x9f"))
            end = text.index(extra[len(spare)]) if len(extra) > len(spare) else len(text)
            used = max(used, min(len(extra), len(spare)))
            set_keys(spare, [f"U{ord(c):04X} NoSymbol NoSymbol NoSymbol {TYPING_MARK}" for c in extra[:len(spare)]])
            time.sleep(KEYS_WAIT)
            try:
                type_keys(text[:end])
            finally:
                time.sleep(KEYS_WAIT)  # also after a stop, because the app still reads the last keys
            text = text[end:]
    finally:
        clear = sorted(set(borrowed) | set(spare[:used]), key=int)
        if clear:
            set_keys(clear, [""] * len(clear))  # Openbox is busy for a while after each key, also an unused one


@tool
def type_text(text: str) -> str:
    """Type text into the window that has focus. A line break presses Return,
    so it can send a form."""
    # xdotool types "\n" as Linefeed, which GTK ignores, and "\r" as Return.
    text = text.replace("\r\n", "\n").replace("\n", "\r")
    with action("No text was typed."):
        if text.isascii() or SHARED_DISPLAY:
            type_keys(text)
        else:
            type_with_spare_keys(text)
    return told()


def without_alt(keys: str) -> str:
    """Replaces the key names that xdotool sends with Alt by their keycodes. The
    keyboard map says that Alt+F5 gives F5 too. The xdotool in Ubuntu reads
    that as "F5 needs Alt"."""
    names = r"\b(?:F\d+|KP_(?:Add|Divide|Multiply|Subtract))\b"
    if not re.search(names, keys):
        return keys
    keymap = run("xmodmap", "-pke").decode()

    def keycode(name: re.Match) -> str:
        found = re.search(rf"^keycode +(\d+) = {name[0]}\b", keymap, re.M)
        return found[1] if found else name[0]

    return re.sub(names, keycode, keys)


def check_mapped_signs(signs: list[str]) -> None:
    """Refuses rewritten ASCII punctuation that has no key on this layout.
    xdotool would bind a spare key and clear it before a slow app reads it."""
    if not signs:
        return
    mapped = set(run("xmodmap", "-pk").decode(errors="replace").lower().split())
    missing = [sign for sign in dict.fromkeys(signs) if f"0x{ord(sign):04x}" not in mapped]
    if missing:
        names = ", ".join(repr(sign) for sign in missing)
        raise RuntimeError(told(f"No key for {names} on this keyboard layout. No key was pressed."))


@tool
def key(keys: str) -> str:
    """Press keys. Use xdotool syntax. Examples: "Return", "ctrl+l", "alt+Tab".
    For keys in order, use "ctrl+a BackSpace"."""
    # xdotool knows ASCII punctuation only by name: it drops the last "+" of "ctrl++" and refuses "ctrl+-" and "ctrl+/".
    signs: list[str] = []

    def rewrite_sign(match: re.Match) -> str:
        signs.append(match[0])
        return f"U{ord(match[0]):04X}"

    keys = re.sub(r"(?<![^\s+])(?![a-zA-Z0-9])[!-~](?!\S)", rewrite_sign, keys)
    keys = re.sub(r"\bKP_([0-9])\b", r"\1", keys)
    keys = re.sub(r"\bKP_Decimal\b", "period", keys)
    toggles_lock = any(part in ("Caps_Lock", "Shift_Lock") for token in keys.split() for part in token.split("+"))
    with action("No key was pressed."):
        check_mapped_signs(signs)
        resolved = without_alt(keys).split()
        ctx = contextlib.nullcontext() if toggles_lock else without_caps_lock("No key was pressed.")
        with ctx:
            run("xdotool", "key", "--", *resolved)
    return told()


@tool
def scroll(x: int, y: int, direction: str = "down", amount: int = 3) -> str:
    """Scroll at (x, y). direction: up, down, left, or right. amount: number of wheel steps."""
    if type(amount) is not int or amount < 1:
        raise ValueError("scroll amount must be a positive integer")
    return mouse(x, y, "click", "--delay", "10", "--repeat", str(amount), SCROLL[direction], timeout=30 + amount / 10)


@tool
def windows() -> str:
    """List the app windows on this screen. Each row gives: id, x, y, width, height, title."""
    rows = app_windows(display())
    if rows is None:
        return told("no windows yet. The screen is still starting.")
    return told("\n".join(rows) or "no windows")


@tool
def open_url(url: str) -> str:
    """Open a URL in a new Google Chrome window on this screen. Each screen
    has its own new Chrome profile."""
    with action("No window was opened."):
        s = {} if SHARED_DISPLAY else current()
        profile = [f"--user-data-dir={os.path.expanduser('~')}/.cache/t3os/spaces/{s['n']}/chrome"] if s else []
        spawn([*CHROME, *profile, "--new-window", url])
    downloads = f" Downloads go to ~/Downloads/screen-{s['n']}/." if s else ""
    return told("opened. Wait for it to load. Then take a screenshot." + downloads)


@tool
def launch(command: str) -> str:
    """Start a GUI program on this screen. Examples: "xterm", an AppImage path,
    "pnpm dev:desktop". It runs in a login shell in your working directory.
    This tool does not wait for it. On a private screen, output goes to the
    journal. The reply then names the unit."""
    with action("No program was started."):
        unit = spawn(["bash", "-lc", command])
    return told(f"started. Read output with: journalctl --user -u {unit}" if unit else "started")


@tool
def wait(seconds: float = 1.0) -> str:
    """Wait up to 30 seconds. Use this while a page or app loads."""
    time.sleep(min(seconds, 30))
    return told()


# ------------------------------------------------------------------ MCP over stdio

out_lock = threading.Lock()
MCP_VERSIONS = ("2024-11-05", "2025-06-18", "2025-11-25")


def send(msg: dict) -> None:
    with out_lock:
        sys.stdout.write(json.dumps(msg) + "\n")
        sys.stdout.flush()


def content(result) -> list[dict]:
    """A tool's return value as MCP content blocks."""
    items = result if isinstance(result, list) else [result]
    return [{"type": "image", "data": base64.b64encode(i.data).decode(), "mimeType": "image/png"}
            if isinstance(i, Image) else {"type": "text", "text": str(i)} for i in items]


def call(rid, params: dict) -> None:
    """Runs one tool call and sends its result. Tool errors go back to the
    agent as an error result, not a protocol error."""
    calling.id = rid
    try:
        key = (params.get("_meta") or {}).get("threadId")
        if key and not session["key"]:
            session["key"] = re.sub(r"[^A-Za-z0-9-]", "", str(key))[:64]
        fn = TOOLS[params["name"]][0]
        result = {"content": content(fn(**(params.get("arguments") or {})))}
    except Exception as e:
        result = {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
    finally:
        cancellations.pop(rid, None)
        del calling.id
    send({"jsonrpc": "2.0", "id": rid, "result": result})


def serve() -> None:
    """Reads JSON-RPC requests from stdin, one per line. Tool calls run in
    their own threads, so a long wait does not block a screenshot."""
    for line in sys.stdin:
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            continue
        rid = msg.get("id") if isinstance(msg, dict) else None
        if rid is not None and type(rid) not in (str, int):
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request id"}})
            continue
        if not isinstance(msg, dict) or not isinstance(msg.get("params", {}), dict):
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "not a request"}})
            continue
        method, params = msg.get("method"), msg.get("params", {})
        if method == "notifications/cancelled":
            target = params.get("requestId")
            if type(target) in (str, int) and (event := cancellations.get(target)):
                event.set()
            continue
        if rid is None or method is None:
            continue  # a notification, or a reply to us
        if method == "tools/call":
            if rid in cancellations:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32600, "message": "request id already in use"}})
                continue
            cancellations[rid] = threading.Event()
            threading.Thread(target=call, args=(rid, params), daemon=True).start()
            continue
        if method == "initialize":
            asked = str(params.get("protocolVersion", "2025-06-18"))
            result = {"protocolVersion": max((v for v in MCP_VERSIONS if v <= asked), default=MCP_VERSIONS[-1]),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "desktop", "version": "1"},
                      "instructions": SHARED.format(d=SHARED_DISPLAY) if SHARED_DISPLAY else SCREENS}
        elif method == "tools/list":
            result = {"tools": [schema for _, schema in TOOLS.values()]}
        elif method == "ping":
            result = {}
        else:
            send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"no method {method}"}})
            continue
        send({"jsonrpc": "2.0", "id": rid, "result": result})


if __name__ == "__main__":
    serve()
