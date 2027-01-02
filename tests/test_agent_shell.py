"""Exercise both agent startup paths with a fake space and an X socket."""
import json
import socket
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1] / "stick/root"
HOOK = "/usr/local/lib/t3os/agent-shell.sh"


class AgentShellTests(unittest.TestCase):
    def test_only_apps_on_a_private_screen_get_its_own_profile(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as x:
            home = Path(tmp)
            script = home / "agent-shell.sh"
            programs = home / "programs"
            programs.mkdir()
            (programs / "bash").symlink_to("/bin/bash")
            apps = home / "screen-apps"
            apps.mkdir(mode=0o700)
            setup = (ROOT / "usr/local/sbin/t3os-desktop-setup").read_text()
            links = setup[setup.index("apps=/usr/local/lib/t3os/screen-apps"):].split("\ndone", 1)[0] + "\ndone"
            subprocess.run(["bash", "-ec", "umask 077\n" + links.replace("/usr/local/lib/t3os", tmp)], check=True)
            self.assertEqual(apps.stat().st_mode & 0o777, 0o755)
            helper = home / "screen-app"
            helper.write_text((ROOT / "usr/local/lib/t3os/screen-app").read_text().replace("/usr/bin/", f"{programs}/"))
            helper.chmod(0o755)
            space = home / ".cache/t3os/spaces/1"
            space.mkdir(parents=True)
            mapping = home / "t3os-spaces/by-key/session"
            mapping.parent.mkdir(parents=True)
            mapping.write_text(":101\n")
            (home / ".X11-unix").mkdir()
            x.bind(str(home / ".X11-unix/X101"))
            script.write_text((ROOT / HOOK[1:]).read_text().replace("/tmp/", tmp + "/")
                              .replace("/usr/local/lib/t3os/screen-apps", str(apps))
                              .replace("/usr/bin/", f"{programs}/"))
            env = {"HOME": tmp, "PATH": f"{programs}:/usr/bin:/bin", "BASH_ENV": str(script),
                   "CODEX_THREAD_ID": "session", "XDG_DATA_HOME": "mine", "XDG_RUNTIME_DIR": "shared",
                   "DBUS_SESSION_BUS_ADDRESS": "main"}

            def run(command, **changes):
                return subprocess.check_output(["bash", "-eu", "-c", command], env=env | changes,
                                               stdin=subprocess.DEVNULL, text=True).splitlines()

            for name in ("gnome-text-editor", "libreoffice", "soffice", "localc"):
                self.assertEqual(run(f"command -v {name} || echo absent", PATH=str(programs)), ["absent"])
                app = programs / name
                app.write_text('#!/bin/sh\nprintf "%s\\n" "${UserInstallation-unset}" "$XDG_DATA_HOME" "$DBUS_SESSION_BUS_ADDRESS" "$@"\n')
                app.chmod(0o755)
                command = f'env {name} "a file"'
                normal = ["unset", "mine", "main", "a file"]
                if name == "gnome-text-editor":
                    launcher = programs / "dbus-launch"
                    launcher.write_text('#!/bin/sh\nprintf "%s\\n" "$XDG_RUNTIME_DIR" "$XDG_DATA_HOME" "$@"\n')
                    launcher.chmod(0o755)
                    private = [str(space), str(space / "editor"), f"--autolaunch={101:032d}",
                               "--exit-with-x11", str(app), "a file"]
                else:
                    private = [f"file://{space}/libreoffice", "mine", "main", "a file"]
                    self.assertEqual(run(f"env {name} --headless")[0], "unset")
                    self.assertEqual(run(command, UserInstallation="mine")[0], "mine")
                self.assertEqual(run(command), private)
                self.assertEqual(run(command, CODEX_THREAD_ID="", T3OS_SCREEN="launch :101", DISPLAY=":101"), private)
                self.assertEqual(run(command, T3OS_DISPLAY=":99"), normal)
                self.assertEqual(run(command, DISPLAY=":110"), normal)
                self.assertEqual(run(f"env -u DISPLAY {name} 'a file'"), normal)
                self.assertEqual(run(f"DISPLAY=:99 {command}"), normal)
                self.assertEqual(run("env -u DISPLAY bash -c '" + command + "'"), normal)
                self.assertEqual(run("T3OS_DISPLAY=:99 bash -c '" + command + "'"), normal)
                own = home / name
                own.symlink_to(app)
                self.assertEqual(run(f"command -v {name}", PATH=f"{home}:{programs}"), [str(own)])
            values = '${UserInstallation-unset} $XDG_DATA_HOME $XDG_RUNTIME_DIR $DBUS_SESSION_BUS_ADDRESS'
            self.assertEqual(run(f'echo "{values}"'), ["unset mine shared main"])

    def test_shell_follows_screen_without_replacing_user_environment(self):
        settings = json.loads((ROOT / "etc/claude-code/managed-settings.json").read_text())
        self.assertNotIn("CLAUDE_ENV_FILE", settings["env"])
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as x:
            base = Path(tmp)
            hook = base / "agent-shell.sh"
            hook.write_text((ROOT / HOOK[1:]).read_text().replace("/tmp/", tmp + "/"))
            mapping = base / "t3os-spaces/by-key/session"
            mapping.parent.mkdir(parents=True)
            sock = base / ".X11-unix/X101"
            sock.parent.mkdir()
            x.bind(str(sock))

            # Claude runs SessionStart with a per-hook file. Test the file alone,
            # without BASH_ENV, alongside a user's own env file.
            session = base / "session-env/session/sessionstart-hook-0.sh"
            session.parent.mkdir(parents=True)
            command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
            subprocess.run(["sh", "-c", command.replace(HOOK, str(hook))],
                           env={"CLAUDE_ENV_FILE": str(session)}, check=True)
            user_env = base / "env.sh"
            user_env.write_text("export PNPM_HOME=mine\n")

            def display(**env):
                # Codex gives its shells /dev/null. Bash skips BASH_ENV on a socket.
                return subprocess.check_output(
                    ["bash", "-eu", "-c", """
                    if [[ -n ${CLAUDE_CODE_SESSION_ID:-} ]]; then
                        . "$CLAUDE_ENV_FILE"
                        . "$SESSION"
                        test "$PNPM_HOME" = mine
                    fi
                    echo "${DISPLAY-unset}"
                    """], text=True, stdin=subprocess.DEVNULL, env={"DISPLAY": ":99", **env}).strip()

            claude = dict(CLAUDE_CODE_SESSION_ID="session", CLAUDE_ENV_FILE=str(user_env), SESSION=str(session))
            codex = dict(CODEX_THREAD_ID="session", BASH_ENV=str(hook))
            antigravity = dict(ANTIGRAVITY_CONVERSATION_ID="session", BASH_ENV=str(hook))
            for env in (claude, codex, antigravity):
                self.assertEqual(display(**env), "unset")
                mapping.write_text(":101\n")
                self.assertEqual(display(**env), ":101")
                self.assertEqual(display(DISPLAY=":380", **env), ":380")
                inherited = dict(env, T3OS_SCREEN="session :102")
                self.assertEqual(display(DISPLAY=":102", **inherited), ":101")
                self.assertEqual(display(DISPLAY=":99", **inherited), ":99")
                self.assertEqual(display(DISPLAY="", **inherited), "")
                mapping.write_text(":102\n")  # no X socket
                self.assertEqual(display(**env), "unset")
                self.assertEqual(display(DISPLAY=":102", **inherited), "unset")
                mapping.unlink()
                self.assertEqual(display(DISPLAY=":102", **inherited), "unset")
            self.assertEqual(display(BASH_ENV=str(hook)), ":99")

            # One agent starts the other. Each one gets its own screen, or none before it has one.
            (mapping.parent / "outer").write_text(":101\n")
            sock.with_name("X102").touch()
            for inner in (dict(T3OS_AGENT="codex", CODEX_THREAD_ID="inner", CLAUDE_CODE_SESSION_ID="outer"),
                          dict(T3OS_AGENT="claude", CLAUDE_CODE_SESSION_ID="inner", CODEX_THREAD_ID="outer"),
                          dict(T3OS_AGENT="claude", CLAUDE_CODE_SESSION_ID="inner")):  # Claude in Claude
                env = dict(claude, BASH_ENV=str(hook), T3OS_SCREEN="outer :101", **inner) | inner
                with self.subTest(inner=inner), socket.socket(socket.AF_UNIX) as own:
                    self.assertEqual(display(**env | {"DISPLAY": ":101"}), "unset")
                    self.assertEqual(display(**env | {"DISPLAY": ":380"}), ":380")  # such as xvfb-run
                    sock.with_name("X102").unlink()
                    own.bind(str(sock.with_name("X102")))
                    (mapping.parent / "inner").write_text(":102\n")
                    self.assertEqual(display(**env | {"DISPLAY": ":101"}), ":102")
                    (mapping.parent / "inner").unlink()

            # Every account can write to /tmp. Another one can link the name to a folder
            # of this user, but cannot make a folder that this user owns.
            mapping.write_text(":101\n")
            self.assertEqual(display(**codex), ":101")
            (base / "t3os-spaces").rename(base / "real")
            (base / "t3os-spaces").symlink_to(base / "real")
            self.assertEqual(display(**codex), "unset")

    def test_env_u_display_stays_unset_in_child_bash_scripts(self):
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as x1, socket.socket(socket.AF_UNIX) as x2:
            base = Path(tmp)
            hook = base / "agent-shell.sh"
            hook.write_text((ROOT / HOOK[1:]).read_text().replace("/tmp/", tmp + "/"))
            by_key = base / "t3os-spaces/by-key"
            by_key.mkdir(parents=True)
            (by_key / "session").write_text(":101\n")
            (by_key / "inner").write_text(":102\n")
            (base / ".X11-unix").mkdir()
            x1.bind(str(base / ".X11-unix/X101"))
            x2.bind(str(base / ".X11-unix/X102"))

            for agent_env in (
                {"T3OS_AGENT": "codex", "CODEX_THREAD_ID": "session"},
                {"T3OS_AGENT": "claude", "CLAUDE_CODE_SESSION_ID": "session"},
            ):
                # A child stays headless even with a private mapping. A nested agent gets its screen.
                for extra, parent, nested in (({}, ":101", ":102"), ({"T3OS_DISPLAY": ":99"}, ":99", ":99")):
                    with self.subTest(agent=agent_env["T3OS_AGENT"], display=parent):
                        env = {"PATH": "/usr/bin:/bin", "BASH_ENV": str(hook), **agent_env, **extra}
                        out = subprocess.check_output(
                            ["bash", "-c", """
                            echo "$DISPLAY"
                            env -u DISPLAY bash -c 'echo "${DISPLAY-unset}"'
                            DISPLAY=:380 bash -c 'echo "$DISPLAY"'  # such as xvfb-run
                            env -u DISPLAY T3OS_AGENT=codex CODEX_THREAD_ID=inner bash -c 'echo "${DISPLAY-unset}"'
                            """], text=True, stdin=subprocess.DEVNULL, env=env)
                        self.assertEqual(out.split(), [parent, "unset", ":380", nested])

    def test_antigravity_environment_and_login_profile_wire_agent_shell(self):
        env_dropin = (ROOT / "etc/environment.d/90-t3os-agent-shell.conf").read_text()
        self.assertIn(f"BASH_ENV=${{BASH_ENV:-{HOOK}}}", env_dropin.splitlines())
        profile_src = (ROOT / "etc/profile.d/90-t3os-agent-shell.sh").read_text()
        with tempfile.TemporaryDirectory() as tmp, socket.socket(socket.AF_UNIX) as x:
            base = Path(tmp)
            hook = base / "agent-shell.sh"
            hook.write_text((ROOT / HOOK[1:]).read_text().replace("/tmp/", tmp + "/"))
            prof = base / "profile.sh"
            prof.write_text(profile_src.replace(HOOK, str(hook)))
            by_key = base / "t3os-spaces/by-key"
            by_key.mkdir(parents=True)
            (by_key / "ag-session").write_text(":101\n")
            (base / ".X11-unix").mkdir()
            x.bind(str(base / ".X11-unix/X101"))

            # POSIX sh sources profile.d cleanly without running Bash-only syntax.
            out_sh = subprocess.check_output(
                ["sh", "-ec", f'. "{prof}"; echo "${{DISPLAY-unset}}"'],
                env={"PATH": "/usr/bin:/bin", "DISPLAY": ":99", "ANTIGRAVITY_CONVERSATION_ID": "ag-session"},
                text=True, stdin=subprocess.DEVNULL,
            ).strip()
            self.assertEqual(out_sh, ":99")

            # Bash login shell sourcing profile.d binds Antigravity's private screen without BASH_ENV.
            out_bash = subprocess.check_output(
                ["bash", "-ec", f'. "{prof}"; echo "${{DISPLAY-unset}}"'],
                env={"PATH": "/usr/bin:/bin", "DISPLAY": ":99", "ANTIGRAVITY_CONVERSATION_ID": "ag-session"},
                text=True, stdin=subprocess.DEVNULL,
            ).strip()
            self.assertEqual(out_bash, ":101")

            # Non-login Bash expands BASH_ENV=${BASH_ENV:-...} to agent-shell.sh when unset,
            # while preserving a user's own BASH_ENV when already set.
            env_line = next(line.strip() for line in env_dropin.splitlines()
                            if line.strip() and not line.lstrip().startswith("#"))
            expanded_default = subprocess.check_output(
                ["sh", "-ec", f'{env_line.replace(HOOK, str(hook))}; printf "%s" "$BASH_ENV"'],
                env={"PATH": "/usr/bin:/bin"}, text=True,
            )
            self.assertEqual(expanded_default, str(hook))
            expanded_custom = subprocess.check_output(
                ["sh", "-ec", f'{env_line.replace(HOOK, str(hook))}; printf "%s" "$BASH_ENV"'],
                env={"PATH": "/usr/bin:/bin", "BASH_ENV": "/custom/env.sh"}, text=True,
            )
            self.assertEqual(expanded_custom, "/custom/env.sh")
            out_env = subprocess.check_output(
                ["bash", "-ec", 'echo "${DISPLAY-unset}"'],
                env={"PATH": "/usr/bin:/bin", "DISPLAY": ":99", "ANTIGRAVITY_CONVERSATION_ID": "ag-session",
                     "BASH_ENV": expanded_default},
                text=True, stdin=subprocess.DEVNULL,
            ).strip()
            self.assertEqual(out_env, ":101")

    def test_user_service_path_dropin_sorts_after_system_environment_and_prepends_tools(self):
        dropin = ROOT / "etc/environment.d/99-t3os-path.conf"
        self.assertGreater(dropin.name, "99-environment.conf")
        lines = [line.strip() for line in dropin.read_text().splitlines()
                 if line.strip() and not line.lstrip().startswith("#")]
        self.assertEqual(len(lines), 1)
        self.assertTrue(lines[0].startswith("PATH="))
        for expected in ("${HOME}/.local/bin", "${HOME}/.local/share/vite-plus/bin", "${HOME}/.bun/bin", "${HOME}/.cargo/bin"):
            self.assertIn(expected, lines[0])
        expanded = subprocess.check_output(
            ["sh", "-ec", f'{lines[0]}; printf "%s" "$PATH"'],
            env={"HOME": "/home/tester", "PATH": "/usr/bin:/bin"}, text=True,
        )
        parts = expanded.split(":")
        self.assertEqual(parts[0], "/home/tester/.local/bin")
        self.assertIn("/home/tester/.local/share/vite-plus/bin", parts)
        self.assertEqual(parts[-2:], ["/usr/bin", "/bin"])
        gen = Path("/usr/lib/systemd/user-environment-generators/30-systemd-environment-d-generator")
        if gen.is_file():
            with tempfile.TemporaryDirectory() as tmp:
                env_dir = Path(tmp, "environment.d")
                env_dir.mkdir()
                (env_dir / dropin.name).write_text(dropin.read_text())
                out = subprocess.check_output(
                    [str(gen)],
                    env={"HOME": "/home/tester", "PATH": "/usr/bin:/bin", "XDG_CONFIG_HOME": tmp},
                    text=True,
                )
                gen_path = next(line.split("=", 1)[1] for line in out.splitlines() if line.startswith("PATH="))
                self.assertTrue(gen_path.startswith("/home/tester/.local/bin:"), gen_path)

    def test_agent_shell_disables_pagers_and_git_prompts_only_for_agents(self):
        with tempfile.TemporaryDirectory() as tmp:
            hook = Path(tmp) / "agent-shell.sh"
            hook.write_text((ROOT / HOOK[1:]).read_text().replace("/tmp/", tmp + "/"))
            probe = 'printf "%s|%s|%s\\n" "${GIT_TERMINAL_PROMPT-unset}" "${PAGER-unset}" "${GIT_PAGER-unset}"'

            def run(**env):
                return subprocess.check_output(
                    ["bash", "-eu", "-c", probe],
                    env={"PATH": "/usr/bin:/bin", "BASH_ENV": str(hook), **env},
                    stdin=subprocess.DEVNULL, text=True,
                ).strip()

            # Outside an agent session (e.g. human SSH): untouched.
            self.assertEqual(run(), "unset|unset|unset")
            # Inside agent sessions: non-interactive defaults applied.
            for env in (
                {"CLAUDE_CODE_SESSION_ID": "sess-1"},
                {"CODEX_THREAD_ID": "sess-2"},
                {"ANTIGRAVITY_CONVERSATION_ID": "sess-3"},
            ):
                self.assertEqual(run(**env), "0|cat|cat", env)
            # Explicit caller values (including empty string) are preserved.
            self.assertEqual(
                run(CODEX_THREAD_ID="sess-2", GIT_TERMINAL_PROMPT="1", PAGER="less", GIT_PAGER=""),
                "1|less|",
            )
