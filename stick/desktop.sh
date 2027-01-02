#!/usr/bin/env bash
# Installs the agent screens and the desktop MCP server on a t3os box, from the
# setup machine: Xvnc :99 with openbox, the per-session space daemon, the VNC
# password, the tailnet VNC port, and the `desktop` MCP server for Claude Code
# and Codex. Run it once after first boot, and again to update the screens.
#   stick/desktop.sh <ssh-host> [color]      e.g. desktop.sh t3os '#ffbf00'
# The color is for the box name on the main screen (default white).
# It restarts the user manager only when the GPU groups are missing.
set -euo pipefail
host=${1:?usage: desktop.sh <ssh-host> [color]}
here=$(cd "$(dirname "$0")" && pwd)
r() { ssh -o BatchMode=yes -o ConnectTimeout=10 "$host" "$@"; }
name=$(r hostname)
# Restarting t3os-spaced deletes every live agent screen, and running desktop
# MCP servers keep the old code until their session ends. Wait for an idle box.
idle() {
  [[ ${FORCE:-} == 1 ]] && return 0
  # Ask before copying any files. An older daemon cannot reserve a restart.
  if ! r '
    state=$(systemctl --user show t3os-spaced.service -p ActiveState --value) || exit 1
    case "$state" in
      inactive) exit 0 ;;
      active) t3os-space when-idle true ;;
      *) echo "t3os-spaced is $state" >&2; exit 1 ;;
    esac'; then
    echo "$name: cannot reserve a restart. Wait for idle screens. On an older box, FORCE=1 reinstalls and may close live apps" >&2
    exit 1
  fi
}
idle

# A box from before 0.0.1 has a 1280x800 wallpaper.png that this script drew. Now that
# file is only for your own picture.
r 'w=~/.config/t3os/wallpaper.png
   if [[ ! -e /usr/local/lib/t3os/panel && $(magick identify -format %wx%h "$w" 2>/dev/null) == 1280x800 ]]; then
     mv "$w" "${w%.png}-old.png"; fi'
# Agent screen (Xvnc :99 plus openbox) and the desktop MCP server. The files
# come from root/, so boxes built before the stick had them get them too.
# chmod: tar keeps the modes of this checkout, which can be private (umask 077).
COPYFILE_DISABLE=1 tar -C "$here/root" -cf - \
  etc/systemd/user/t3os-display.service etc/systemd/user/t3os-wm.service \
  etc/systemd/user/t3os-panel.service etc/systemd/user/t3os-browser.service etc/xdg/t3os/tint2rc etc/xdg/t3os/Xresources \
  usr/local/lib/t3os/panel usr/local/lib/t3os/release usr/local/bin/google-chrome usr/local/bin/git-t3os-commit \
  usr/local/share/t3os usr/local/share/fonts/t3os usr/local/share/themes/t3os \
  etc/gtk-3.0/settings.ini etc/gtk-4.0/settings.ini usr/share/glib-2.0/schemas/90_t3os.gschema.override \
  usr/local/share/dbus-1/services/org.freedesktop.portal.Desktop.service \
  usr/local/share/applications etc/xdg/t3os/openbox-menu.xml \
  etc/systemd/user/app-com.google.Chrome-.scope.d/90-limit.conf \
  etc/systemd/user/t3os-space-.slice.d/90-limit.conf usr/local/bin/t3os-space \
  etc/systemd/user/t3os-spaced.service \
  usr/local/sbin/t3os-desktop-setup usr/local/lib/t3os/packages.sh usr/local/bin/t3os usr/local/lib/t3os/cli.py etc/codex/hooks.json \
  usr/local/lib/t3os/desktop_mcp.py usr/local/lib/t3os/wait_button.py \
  usr/local/lib/t3os/x11_keyboard.py \
  usr/local/lib/t3os/agent-shell.sh usr/local/lib/t3os/screen-app etc/claude-code/managed-settings.json \
  etc/environment.d/90-t3os-agent-shell.conf etc/environment.d/99-t3os-path.conf etc/profile.d/90-t3os-agent-shell.sh \
  etc/t3os/AGENTS.md etc/tmpfiles.d/t3os-spaces.conf etc/sysctl.d/90-t3os.conf |
  r 'set -o pipefail; sudo tar -C / --no-same-owner -xvf - 2>/dev/null | (cd / && sudo xargs -d "\n" chmod u=rwX,go=rX)'
r 'sudo tee /usr/local/bin/t3os-doctor >/dev/null && sudo chmod 755 /usr/local/bin/t3os-doctor' <"$here/../bin/t3os-doctor"
r 'sudo /usr/local/sbin/t3os-desktop-setup --enable-services >/dev/null'
# Sandboxes need unprivileged user namespaces (see 90-t3os.conf).
r 'sudo sysctl --system >/dev/null'
# One VNC password for all of this machine's agent screens, kept here. A box
# keeps the password it has, because another setup machine may have set it.
if ! r 'test -s ~/.config/t3os/vncpasswd'; then
  vnc_pw=${T3OS_HOME:-$HOME/.config/t3os}/vnc-password
  mkdir -p "$(dirname "$vnc_pw")"
  if [ ! -s "$vnc_pw" ]; then
    (umask 077 && python3 -c 'import secrets
print("".join(secrets.choice("abcdefghijkmnopqrstuvwxyz23456789") for _ in range(8)), end="")' >"$vnc_pw")
  fi
  r 'mkdir -p ~/.config/t3os && umask 077 && vncpasswd -f >~/.config/t3os/vncpasswd' <"$vnc_pw"
fi
# The panel draws the main screen with the box name in this color.
if [[ -n ${2:-} ]]; then r "cat >~/.config/t3os/color" <<<"$2"; fi
restart() {
  if [[ ${FORCE:-} == 1 ]]; then
    r "$1"
  else
    r "t3os-space when-idle $1"
  fi
}
# Setup adds the user to the GPU groups. The always-on user manager only sees new
# groups after a restart, which also restarts the T3 server and tmux.
groups=$(r 'uid=$(id -u) &&
            pid=$(systemctl show -p MainPID --value "user@$uid.service") &&
            [[ $pid =~ ^[1-9][0-9]*$ ]] &&
            ps -ww -o supgrp= -p "$pid"')
[[ -n $groups && $groups != - ]] || { echo "Cannot read the groups of the user manager" >&2; exit 1; }
for group in render video kvm; do
  if [[ ,$groups, != *",$group,"* ]]; then
    if [[ ${FORCE:-} != 1 ]]; then
      r 'systemctl --user daemon-reload && systemctl --user start t3os-spaced'
    fi
    restart 'sudo systemctl restart user@$(id -u).service'
    sleep 3
    break
  fi
done
# Older versions set DISPLAY in the running user manager too. New services
# should start headless. Leave the running T3 server and its sessions alone.
# xrandr: a main screen with another size gets this one, and its apps stay open. The mode has
# its own name, because after a viewer changed the size, Xvnc has no mode 1440x900 on VNC-0 but
# refuses a new one with that name. --newmode fails when an earlier run made ours. That is fine.
# The X server is up here, because t3os-wm waits for it.
# The reload of dbus makes it read the portal file. It keeps all connections.
# Reconfigure an already-running Openbox in place: restarting t3os-wm kills menu-started terminals
# and tmux sessions in its control group.
r 'systemctl --user daemon-reload &&
   if systemctl --user -q is-active dbus; then systemctl --user reload dbus; fi &&
   mgr_env=$(systemctl --user show-environment) &&
   if printf "%s\n" "$mgr_env" | grep -Fxq "DISPLAY=:99"; then
     systemctl --user unset-environment DISPLAY
   fi &&
   if ! printf "%s\n" "$mgr_env" | grep -q "^BASH_ENV="; then
     systemctl --user set-environment BASH_ENV=/usr/local/lib/t3os/agent-shell.sh
   fi &&
   if [ -n "${HOME:-}" ]; then
     new_path=$(printf "%s\n" "$mgr_env" | /usr/bin/python3 -c "import sys
home, raw_env = sys.argv[1], sys.stdin.read()
raw = next((l.split(\"=\", 1)[1] for l in raw_env.splitlines() if l.startswith(\"PATH=\")), None)
def unquote(s):
    out, i, n = [], 0, len(s)
    hexch = \"0123456789abcdefABCDEF\"
    while i < n:
        c = s[i]
        if c == \"\$\" and i + 1 < n and s[i + 1] == chr(39):
            i += 2
            closed = False
            while i < n:
                ch = s[i]
                if ch == chr(39):
                    i += 1; closed = True; break
                if ch == chr(92):
                    i += 1
                    if i >= n: return None
                    e = s[i]
                    m = {\"a\":\"\a\",\"b\":\"\b\",\"e\":\"\x1b\",\"E\":\"\x1b\",\"f\":\"\f\",\"n\":\"\n\",\"r\":\"\r\",\"t\":\"\t\",\"v\":\"\v\",chr(92):chr(92),chr(39):chr(39),chr(34):chr(34)}
                    if e in m: out.append(m[e]); i += 1
                    elif e == \"x\":
                        if i + 2 >= n or not all(h in hexch for h in s[i+1:i+3]): return None
                        out.append(chr(int(s[i+1:i+3], 16))); i += 3
                    elif e in (\"u\", \"U\"):
                        w = 4 if e == \"u\" else 8
                        if i + w >= n or not all(h in hexch for h in s[i+1:i+1+w]): return None
                        cp = int(s[i+1:i+1+w], 16)
                        if cp > 0x10FFFF or 0xD800 <= cp <= 0xDFFF: return None
                        out.append(chr(cp)); i += 1 + w
                    elif e in \"01234567\":
                        j = i
                        while j < min(n, i + 3) and s[j] in \"01234567\": j += 1
                        out.append(chr(int(s[i:j], 8))); i = j
                    else: out.append(e); i += 1
                else: out.append(ch); i += 1
            if not closed: return None
        elif c == chr(39):
            end = s.find(chr(39), i + 1)
            if end < 0: return None
            out.append(s[i + 1:end]); i = end + 1
        elif c == chr(34):
            i += 1
            closed = False
            while i < n:
                ch = s[i]
                if ch == chr(34):
                    i += 1; closed = True; break
                if ch == chr(92) and i + 1 < n and s[i + 1] in (chr(34), chr(92), \"\$\", \"\`\", \"\n\"):
                    if s[i + 1] != \"\n\": out.append(s[i + 1])
                    i += 2
                else: out.append(ch); i += 1
            if not closed: return None
        elif c == chr(92):
            if i + 1 >= n: return None
            out.append(s[i + 1]); i += 2
        else: out.append(c); i += 1
    return \"\".join(out)
cur = unquote(raw) if raw is not None else \"\"
if cur is None: sys.exit(1)
parts = cur.split(\":\") if cur else []
tools = [home + \"/\" + d for d in (\".local/bin\",\".cargo/bin\",\"go/bin\",\".local/share/vite-plus/bin\",\".local/share/pnpm/bin\",\".bun/bin\",\".opencode/bin\",\".vite-plus/bin\")]
missing = [d for d in tools if d not in parts]
if missing:
    base = cur or \"/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin\"
    sys.stdout.write(\":\".join(missing) + \":\" + base)
" "$HOME") &&
     if [ -n "$new_path" ]; then
       systemctl --user set-environment "PATH=$new_path"
     fi
   fi &&
   wm_active=0 &&
   if systemctl --user -q is-active t3os-wm; then wm_active=1; fi &&
   systemctl --user enable --now t3os-display t3os-wm t3os-panel t3os-spaced &&
   export DISPLAY=:99 &&
   { xdpyinfo | grep -q " 1440x900 " ||
     { xrandr --newmode t3os-1440x900 0 1440 1440 1440 1440 900 900 900 900 2>/dev/null
       xrandr --addmode VNC-0 t3os-1440x900 && xrandr --output VNC-0 --mode t3os-1440x900; }; } &&
   if [ "$wm_active" = 1 ]; then openbox --reconfigure; fi'
restart 'systemctl --user restart t3os-panel t3os-spaced'
# Tailscale would replace a forward that the user made on this port.
r 'forwards=$(tailscale serve status --json) || exit
   if ! grep -q "\"5999\":" <<<"$forwards"; then
     tailscale serve --bg --tcp 5999 tcp://localhost:5999 >/dev/null
   elif ! grep -A1 "\"5999\":" <<<"$forwards" | grep -q "\"localhost:5999\""; then
     echo "VNC not shared: this box already forwards port 5999 to something else"; fi' ||
  echo "VNC not shared yet: the box is not on the tailnet"
# Migrate the old Claude registration without losing it if the new one fails.
r 'bash -lc "python3 -"' <<'PY'
import json, os, subprocess
from pathlib import Path

config = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home()) / ".claude.json"
settings = json.loads(config.read_bytes()) if config.exists() else {}
old = settings.get("mcpServers", {}).get("desktop")
command, script = "/usr/bin/python3", "/usr/local/lib/t3os/desktop_mcp.py"
if old is not None:
    if old.get("command") == command and old.get("args") in ([script], ["-u", script]):
        raise SystemExit(0)
    if old.get("command") != "/opt/t3os/desktop-mcp/bin/python":
        raise SystemExit("Claude already has a custom desktop server. Check its settings before running desktop.sh.")
    subprocess.run(["claude", "mcp", "remove", "--scope", "user", "desktop"], check=True, stdout=subprocess.DEVNULL)
try:
    subprocess.run(["claude", "mcp", "add", "--scope", "user", "desktop", "--", command, script],
                   check=True, stdout=subprocess.DEVNULL)
except (OSError, subprocess.CalledProcessError):
    if old is not None:
        subprocess.run(["claude", "mcp", "add-json", "--scope", "user", "desktop", "-"],
                       input=json.dumps(old).encode(), check=True, stdout=subprocess.DEVNULL)
    raise
PY
# Codex asks before each MCP call, and `codex exec` cannot answer, so its
# desktop calls failed. The tools only touch the session's own screen, so
# approve them without asking.
r 'python3 -' <<'PY'
import json, os, re, tempfile, tomllib
from pathlib import Path

p = (Path.home() / ".codex/config.toml").resolve()
p.parent.mkdir(exist_ok=True)

def read():
    try:
        return p.read_bytes()
    except FileNotFoundError:
        return None

old = read()
try:
    s = (old or b"").decode().replace("\r\n", "\n")
    if not s.endswith("\n"):
        s += "\n"
    want = tomllib.loads(s)
except ValueError as e:
    raise SystemExit(f"Cannot read {p}. {e}")
servers = want.setdefault("mcp_servers", {})
if not isinstance(servers, dict) or not isinstance(servers.get("desktop", {}), dict):
    raise SystemExit(f"Expected a desktop table in {p}. The file stays as it is.")
desktop = servers.setdefault("desktop", {})
before = set(desktop)
python = "/usr/bin/python3"
script = "/usr/local/lib/t3os/desktop_mcp.py"
previous = "/opt/t3os/desktop-mcp/bin/python"
migrate = desktop.get("command") == previous
extend_env = False
if "url" not in desktop and desktop.get("command", python) in (previous, python):
    desktop["command"] = python
    if desktop.setdefault("args", [script]) in ([script], ["-u", script]):
        # Codex filters the server's environment. Pass the same screen choice as the shell gets.
        names = desktop.setdefault("env_vars", [])
        if not isinstance(names, list):
            raise SystemExit(f"Expected an env_vars list in {p}. The file stays as it is.")
        if not any((item.get("name") if isinstance(item, dict) else item) == "T3OS_DISPLAY" for item in names):
            extend_env = "env_vars" in before
            names.insert(0, "T3OS_DISPLAY")
desktop.setdefault("default_tools_approval_mode", "approve")

def outside_strings(pattern, start=0):
    for match in re.compile(pattern, re.M).finditer(s, start):
        try:
            tomllib.loads(s[:match.start()])
        except ValueError:
            continue
        return match

header = outside_strings(r"""^([ \t]*)\[[ \t]*(["']?)mcp_servers\2[ \t]*\.[ \t]*(["']?)desktop\3[ \t]*\]([ \t]*(?:#.*)?\n)""")
added = "".join(f"{key} = {json.dumps(value)}\n" for key, value in desktop.items() if key not in before)
if not header:
    s += "\n[mcp_servers.desktop]\n" + added
else:
    if extend_env:
        # Insert just inside the array to keep comments and multiline entries.
        array = outside_strings(r"""^[ \t]*(?:env_vars|"env_vars"|'env_vars')[ \t]*=[ \t]*\[""", header.end())
        if array:
            separator = ", " if len(names) > 1 else ""
            s = s[:array.end()] + '"T3OS_DISPLAY"' + separator + s[array.end():]
    if migrate:
        command = outside_strings(rf"""^([ \t]*)(?:command|"command"|'command')[ \t]*=[ \t]*(["']){re.escape(previous)}\2""",
                                  header.end())
        if command:
            s = s[:command.start()] + command[1] + f'command = "{python}"' + s[command.end():]
    s = s[:header.start()] + header[1] + "[mcp_servers.desktop]" + header[4] + added + s[header.end():]
try:
    correct = tomllib.loads(s) == want
except ValueError:
    correct = False
if not correct:
    raise SystemExit(f"Cannot safely change the desktop table in {p}. The file stays as it is.")
data = s.replace("\n", "\r\n").encode() if b"\r\n" in (old or b"") else s.encode()
if data != old:
    tmp = tempfile.NamedTemporaryFile(dir=p.parent, delete=False)
    try:
        with tmp:
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        if read() != old:
            raise SystemExit(f"{p} changed during setup. Run desktop.sh again.")
        os.replace(tmp.name, p)
    finally:
        Path(tmp.name).unlink(missing_ok=True)
PY
# Antigravity (Gemini) reads MCP servers from ~/.gemini/config/mcp_config.json and
# loads workspace rules from plugin directories. Set both up when Antigravity is present.
r 'python3 -' <<'PY'
import json, os, shlex, subprocess, tempfile
from pathlib import Path

home = Path.home()
ag_dir = home / ".gemini/config"
if not ag_dir.is_dir():
    raise SystemExit(0)

command, script = "/usr/bin/python3", "/usr/local/lib/t3os/desktop_mcp.py"
cfg = (ag_dir / "mcp_config.json").resolve()
raw = cfg.read_bytes() if cfg.exists() else b""
try:
    data = json.loads(raw.decode("utf-8")) if raw.strip() else {}
except ValueError as e:
    raise SystemExit(f"Cannot read {cfg}. {e}")
if not isinstance(data, dict):
    raise SystemExit(f"Expected a JSON object in {cfg}. The file stays as it is.")
servers = data.setdefault("mcpServers", {})
if not isinstance(servers, dict):
    raise SystemExit(f"Expected mcpServers object in {cfg}. The file stays as it is.")
existing = servers.get("desktop")
want = {"command": command, "args": [script]}
if existing is not None:
    if not (isinstance(existing, dict) and existing.get("command") == command
            and existing.get("args") in ([script], ["-u", script])):
        raise SystemExit("Antigravity already has a custom desktop server. Check ~/.gemini/config/mcp_config.json.")
else:
    servers["desktop"] = want
    encoded = (json.dumps(data, indent=2) + "\n").encode("utf-8")
    with tempfile.NamedTemporaryFile(dir=cfg.parent, delete=False) as tmp:
        try:
            tmp.write(encoded)
            tmp.flush()
            os.fchmod(tmp.fileno(), (cfg.stat().st_mode & 0o777) if cfg.exists() else 0o600)
            os.fsync(tmp.fileno())
            if (cfg.read_bytes() if cfg.exists() else b"") != raw:
                raise SystemExit(f"{cfg} changed during setup. Run desktop.sh again.")
            os.replace(tmp.name, cfg)
        finally:
            Path(tmp.name).unlink(missing_ok=True)

plugin = ag_dir / "plugins/t3os-box"
if plugin.is_symlink():
    raise SystemExit(f"{plugin} is a symlink. Check Antigravity plugins before running setup.")
rules = plugin / "rules"
if rules.is_symlink():
    raise SystemExit(f"{rules} is a symlink. Check Antigravity plugins before running setup.")
rules.mkdir(parents=True, exist_ok=True)
meta = json.dumps({
    "name": "t3os-box",
    "displayName": "t3os Box Manifest",
    "version": "1.0.0",
    "description": "Loads /etc/t3os/AGENTS.md into Antigravity sessions on a t3os PC.",
}, indent=2) + "\n"
meta_path = plugin / "plugin.json"
if meta_path.is_symlink():
    raise SystemExit(f"{meta_path} is a symlink. Check Antigravity plugins before running setup.")
if meta_path.exists():
    if meta_path.read_text(encoding="utf-8") != meta:
        raise SystemExit(f"{meta_path} was modified locally. Check Antigravity plugins before running setup.")
else:
    meta_path.write_text(meta, encoding="utf-8")
link = rules / "AGENTS.md"
manifest = Path("/etc/t3os/AGENTS.md")
if link.is_symlink():
    if link.readlink() != manifest:
        raise SystemExit(f"{link} points elsewhere ({link.readlink()}). Check Antigravity plugins before running setup.")
elif link.exists():
    raise SystemExit(f"{link} already exists as a local file. Check Antigravity plugins before running setup.")
else:
    link.symlink_to(manifest)

t3_home = os.environ.get("T3CODE_HOME", "").strip()
if not t3_home:
    try:
        pid = subprocess.check_output(
            ["systemctl", "--user", "show", "t3code.service", "-p", "MainPID", "--value"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        ).strip()
        if pid.isdigit() and int(pid) > 0:
            for item in Path(f"/proc/{pid}/environ").read_bytes().decode("utf-8", "surrogateescape").split("\0"):
                if item.startswith("T3CODE_HOME=") and item.split("=", 1)[1]:
                    t3_home = item.split("=", 1)[1]
                    break
    except (OSError, subprocess.SubprocessError):
        pass
if not t3_home:
    try:
        env_out = subprocess.check_output(
            ["systemctl", "--user", "show", "t3code.service", "-p", "Environment", "--value"],
            text=True, stderr=subprocess.DEVNULL, timeout=5,
        )
        for token in shlex.split(env_out):
            if token.startswith("T3CODE_HOME=") and token.split("=", 1)[1]:
                t3_home = token.split("=", 1)[1]
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
providers = Path(t3_home or (home / ".t3")) / "userdata/providers/antigravity"
if providers.is_dir():
    for p_cfg in providers.glob("*/config"):
        if not p_cfg.is_dir():
            continue
        p_plugins = p_cfg / "plugins"
        p_plugins.mkdir(exist_ok=True)
        p_link = p_plugins / "t3os-box"
        if p_link.is_symlink():
            if p_link.readlink() != plugin:
                raise SystemExit(f"{p_link} points elsewhere ({p_link.readlink()}). Check Antigravity plugins before running setup.")
        elif p_link.exists():
            raise SystemExit(f"{p_link} already exists. Check Antigravity plugins before running setup.")
        else:
            p_link.symlink_to(plugin)
PY

# Linux keeps new files in memory for up to 30 seconds. Without this, a pulled plug right
# after the setup leaves them empty, also the t3os command.
r sync

echo "== $name: desktop checks"
r 'unshare -Ur true && echo "user namespaces: ok"'
r 'test -S /tmp/t3os-spaces/ctl.sock && echo "space daemon: ok"'
r 'bash -lc "claude mcp get desktop"' | grep -E "Status|desktop"
r 'python3 -' <<'PY'
import json, subprocess, tomllib
from pathlib import Path

active = json.loads(subprocess.check_output(["codex", "mcp", "get", "desktop", "--json"]))
entry = tomllib.loads((Path.home() / ".codex/config.toml").read_text())["mcp_servers"]["desktop"]
if active.get("enabled") is not True or entry.get("enabled", True) is not True:
    raise SystemExit("codex desktop MCP: disabled")
if entry.get("default_tools_approval_mode") != "approve":
    raise SystemExit("codex desktop MCP: approval required")
print("codex desktop MCP: ok")
PY
