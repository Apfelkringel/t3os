# Update t3os on this PC

This is for the agent that updates an installed PC. There is no update script.
The release notes and the Git diff say what changed, and you decide how it fits this PC.

`t3os update` prints the commit that this PC runs (OLD). On a fork, use a full
clone with the trusted fork as `origin`. Fetch it with `git fetch origin`.
NEW is the tested commit from `git rev-parse refs/remotes/origin/edition`.
If it equals OLD, check for unfinished updates before you stop.

## 1. Before you change anything

- **Get a yes.** A user who asks you to update has said yes. A notice about a new
  release is not a yes: tell the user in a few lines what changes, and what closes or
  needs a restart. Run `t3os update told`, so that other sessions do not repeat it, and
  wait for the answer. If they say no, run `t3os update declined <version>` and stop.
- **Look for an unfinished update.** In `/var/lib/t3os/history.jsonl`, that is each
  `update-started` after the last `install` or `updated`. An `update-stopped` ends the last
  start before it, and its `why` says what is done and what is left. For each start with no
  end, ask the user if another agent still works on it. If so, wait until it is done, and
  start again here. Then continue: a file that already matches NEW is done. Trust the order
  of the history, not its times.
- **Check the checkout.** Run `git checkout --no-overwrite-ignore --detach <NEW>` in a clean
  checkout. Until then, its files are those of the last update, or of `main` in a new clone.
  If the command fails, stop and tell the user. After it, `git rev-parse HEAD` must print NEW,
  and `git status --porcelain` must print nothing. If it prints a file, somebody changed the
  checkout: stop and tell the user. Run `bin/fork-sync --check` from the root of
  the checkout. If it fails or finds a new release, stop and follow
  [Maintaining the fork](README.md#maintaining-the-fork). Continue only once
  the tested edition includes the latest release and OLD.
- **Read.** In `CHANGELOG.md`, read each release after the one on this PC, oldest first.
  Two builds of the fork can have the same release number. Always read
  `git diff OLD NEW -- stick bin docs README.md UPDATING.md`. Compare each unfinished
  update too, using the `target.commit` of its start (TRIED) in place of OLD.

## 2. Compare each changed file

`stick/root/etc/x` in Git is `/etc/x` on the PC. Compare OLD, NEW and the file on the PC:

| The file on the PC | Do |
|---|---|
| Same as OLD | Install NEW |
| Same as NEW | Nothing. It is done |
| Different from both | Somebody changed it. Keep their change and add the new one. If both changed the same setting, their value stays. Ask only if the new version does not work with it |
| Missing, but in OLD | Somebody removed it. Leave it out, and say so |
| Missing, and not in OLD | It is new. Install it |
| Gone in NEW | Delete it if it is the same as OLD. Otherwise ask |

A file that is the same as TRIED came from the unfinished update. Treat it as "Same as OLD".
If somebody changed it after that, use TRIED as OLD for it.

A service or timer that somebody turned off is also a local change. Leave it off. Do not
touch files that are in none of these diffs.

Outside `stick/root`, compare `bin/t3os-doctor` (`/usr/local/bin/t3os-doctor`) and
`stick/install-linux-user.sh` (`/usr/local/share/t3os/`). The fork also reads its
installed guide even when online. Under `/usr/local/share/t3os/guide/`, compare
`docs/guide.txt` and the files it names, keeping their paths and dropping any
`#section`. For the guide's `VERSION`, use `git archive NEW VERSION | tar -xOf - VERSION`
so it has the commit of the build. Substitute OLD to compare the previous copy.

**If OLD is unknown,** or Git does not have it, find out what each file is. Run
`git hash-object <file>`, then `git log --all --find-object=<hash>`. A file that Git
knows is unchanged. Any other file was edited here. Then use the notes of all releases.
If `/var/lib/t3os/history.jsonl` is missing, start it with this line, as root with mode
644, and then run `sudo chattr +a` on it:

```json
{"time":"<now, UTC>","kind":"install","version":null,"stage":null,"commit":null,"modified":null,"build":null,"by":"backfill"}
```

## 3. Apply

1. Run `t3os doctor` and keep the output.
2. From the root of the clean checkout, run `t3os update start <NEW>` with the full
   commit you checked. Stop on error.
   If the release changed, run `t3os update` and review the new release first.

   **Switching from the official release?** Only if your user asked for the fork,
   run `./stick/root/usr/local/bin/t3os update adopt <NEW>` instead. Use that same
   copy of `t3os` for `update done` or `update stopped`. Only `done` marks this PC
   as running the fork. For all later updates use `start`.

   Older versions ignore the argument. If `start` succeeds without printing a target,
   check `target.commit` on the last line of `/var/lib/t3os/history.jsonl`. If it
   differs from NEW, run `t3os update stopped "release changed before applying files"`
   and start over.
3. Save every file that you will change or delete in
   `/var/lib/t3os/backup/<OLD>-to-<NEW>.tar.gz`, and list the files that you will add
   next to it. If that backup exists, an interrupted update made it. Do not overwrite
   it.
4. Follow the release notes and [changes in the fork](#changes-in-the-fork) below.
   Use the fork's restart and check instructions where they differ. Skip an item
   when its "Only when" is not true.
5. Install the files as `root:root`, mode 755 if Git says so, else 644. Your umask can
   make them private, so set the mode yourself. Then run `sync`. A power cut in the next
   30 seconds can leave new files empty without it.
6. Reload what you changed: `sudo systemctl daemon-reload`,
   `systemctl --user daemon-reload`. Restart only what the notes name.

### Changes in the fork

Apply these steps only for files that changed. Include the files below in your backup.

If `AGENTS.md` or `t3os-desktop-setup` changed, run `sudo t3os-desktop-setup`. Codex
gets the notes for agents only that way. Save `/etc/codex/requirements.toml`,
`/etc/codex/managed_config.toml` and `/etc/xdg/t3os/openbox-rc.xml` first. Keep local
changes. Check the notes in `additional_developer_instructions` in `requirements.toml`
even if older release notes say to look in `managed_config.toml`.

- **Codex screen.** If the diff of `stick/desktop.sh` adds `T3OS_DISPLAY`, check
  `[mcp_servers.desktop]` in `~/.codex/config.toml`. Copying files skips this step.
  Only for `/usr/bin/python3` running `/usr/local/lib/t3os/desktop_mcp.py` (with or
  without `-u`), add `"T3OS_DISPLAY"` to `env_vars` if missing. Keep the other entries.
  New Codex sessions pick it up.
- **Screen service.** When `/usr/local/bin/t3os-space` changed and the service is active,
  use `t3os-space when-idle systemctl --user restart t3os-spaced` for the restart.
  If a screen is in use, the old service cannot reserve a restart or the command fails,
  put the restart under `pending`. Never force it.
- **Agent memory.** Before installing the two agent limits under `/etc/systemd/user`,
  check the active `t3code-*.scope` units and `app-t3code.slice`. Reloading
  can lower limits on running jobs. If any are near or over the new limits, wait
  until the jobs finish. Keep local limits. After the reload, check `MemoryMax`
  and `MemorySwapMax` with `systemctl --user show` on a new agent scope and
  `app-t3code.slice`.
- **Kernel packages.** After changing the t3os kernel source or pins, run
  `sudo apt-get update` and `apt-get -s --no-remove dist-upgrade`. For a PC using the
  NVIDIA modules in the setup guide, check that a new kernel gets matching modules
  for the same driver. Leave the upgrade pending if it would drop the driver.
- **DNS fallback, zswap and journald.** Install `etc/systemd/resolved.conf.d/90-t3os.conf`,
  `etc/systemd/journald.conf.d/90-t3os.conf`, `etc/tmpfiles.d/90-t3os-cleanup.conf` and
  `etc/systemd/system/t3os-zswap.service`. Run `sudo systemctl daemon-reload`,
  `sudo systemctl reload-or-restart systemd-resolved`, `sudo systemctl restart systemd-journald`
  and `sudo systemctl enable --now t3os-zswap.service`. Check `resolvectl query github.com`,
  `cat /sys/module/zswap/parameters/enabled` (`Y`) and `t3os doctor`.
- **Antigravity (Gemini) integration and user-service PATH.** Install
  `etc/environment.d/90-t3os-agent-shell.conf`, `etc/environment.d/99-t3os-path.conf`
  and `etc/profile.d/90-t3os-agent-shell.sh`. First capture
  `mgr_env=$(systemctl --user show-environment)` and abort if it fails so existing entries
  are never overwritten. If `BASH_ENV=` is not in `$mgr_env`, run
  `systemctl --user set-environment BASH_ENV=/usr/local/lib/t3os/agent-shell.sh`.
  Unquote any `PATH=` value from `$mgr_env` (systemd quotes values with spaces) and prepend
  any missing directories from the user dev-tool list (`~/.local/bin`, `~/.cargo/bin`,
  `~/go/bin`, `~/.local/share/vite-plus/bin`, `~/.local/share/pnpm/bin`, `~/.bun/bin`,
  `~/.opencode/bin`, `~/.vite-plus/bin`) with `systemctl --user set-environment` so new
  user services find `node`, `pnpm`, `bun`, `uv`, `claude`, `codex` and `t3` without a
  login shell (`t3code.service` picks it up on its next restart).
  If `~/.gemini/config` exists, register `desktop` in `~/.gemini/config/mcp_config.json`
  (preserving other servers) and link `~/.gemini/config/plugins/t3os-box/rules/AGENTS.md`
  to `/etc/t3os/AGENTS.md` (and into `$T3CODE_HOME/userdata/providers/antigravity/*/config/plugins/t3os-box`,
  defaulting `T3CODE_HOME` to `~/.t3`). `stick/desktop.sh` does this automatically. Check
  `t3os doctor` (`shell.service-path`, `screen.desktop-mcp`, `screen.agent-shell` and `manifest.linked`).
- **Wi-Fi power save, SSH tuning and persistent CDP browser.** Install
  `etc/modprobe.d/90-t3os-iwlwifi.conf`, `etc/ssh/sshd_config.d/10-t3os-tuning.conf`, and
  `etc/systemd/user/t3os-browser.service`. Check `sudo sshd -t` before `sudo systemctl reload ssh`.
  Run `systemctl --user daemon-reload` and `t3os browser start` (or restart `t3os-browser.service`
  when idle if `UnsetEnvironment=DBUS_SESSION_BUS_ADDRESS` changed so Chrome stays inside its
  cgroup). Intel Wi-Fi (`iwlmvm power_scheme=1`) activates on the next reboot (put under `pending`;
  never bounce Wi-Fi over SSH). Check `t3os browser status` and `t3os doctor`
  (`screen.agent-browser` and `boot.wifi`).
- **AppArmor `who` override, updater retries and `xclip`.** Install `etc/apparmor.d/local/who`
  and reload the profile if loaded (`sudo apparmor_parser -r /etc/apparmor.d/who`). Update
  `usr/local/bin/t3os-update-agents` and `etc/tmpfiles.d/90-t3os-cleanup.conf`, and install
  `xclip` (`sudo apt-get install -y xclip`) if missing for X11 clipboard tools.
- **Single-interface wait-online and Vulkan browser GPU.** Install
  `etc/systemd/system/systemd-networkd-wait-online.service.d/90-t3os.conf`,
  `etc/systemd/system/apt-daily.service.d/90-t3os.conf` and
  `etc/systemd/system/apt-daily-upgrade.service.d/90-t3os.conf`, then run
  `sudo systemctl daemon-reload`. After updating `etc/systemd/user/t3os-browser.service`,
  run `systemctl --user daemon-reload` and restart `t3os-browser.service` when idle so Chrome
  switches to ANGLE/Vulkan on hardware GPUs (stopping Xvnc GLX log spam).
- **Non-interactive apt/needrestart, Vulkan Chrome wrapper, agent shell pagers, scope stop timeout, faster CLI/doctor, and Tailscale operator check.**
  Install `etc/needrestart/conf.d/90-t3os.conf`, `etc/apt/apt.conf.d/55t3os-lock`,
  `usr/local/bin/google-chrome`, `usr/local/lib/t3os/agent-shell.sh`,
  `etc/systemd/user/t3code-.scope.d/10-t3os.conf`, `usr/local/bin/t3os`,
  `usr/local/bin/t3os-doctor`, and `etc/t3os/AGENTS.md`. Run `systemctl --user daemon-reload`
  and `sudo t3os-desktop-setup`. Check `t3os doctor` (`boot.tailscale`); if it warns that the
  Tailscale operator does not match the current user, run `sudo tailscale set --operator=$USER`
  so `t3os-spaced` and `t3 pair --tailscale` can manage forwards without root.
- **Faster desktop screenshots, faster `t3os` and `t3os doctor`, and swap readahead tuning.**
  Install `usr/local/lib/t3os/desktop_mcp.py`, `usr/local/bin/t3os`, `usr/local/bin/t3os-doctor`,
  and `etc/sysctl.d/90-t3os.conf`. Apply sysctl live with `sudo sysctl -p /etc/sysctl.d/90-t3os.conf`.
  New MCP sessions use the direct X11 socket screenshot path automatically.
- **Direct X11 input queries, zero-stat `/tmp` entry-limit exit, faster screen poll, and TCP BBR.**
  Install `usr/local/lib/t3os/desktop_mcp.py`, `usr/local/bin/t3os-doctor`, `usr/local/bin/t3os-space`,
  `etc/modules-load.d/90-t3os-bbr.conf`, and `etc/sysctl.d/90-t3os.conf`. Load modules and apply sysctl
  live with `sudo modprobe sch_fq tcp_bbr && sudo sysctl -p /etc/sysctl.d/90-t3os.conf`. Restart
  `t3os-spaced` only when `t3os-space list` is empty (or put it under `pending`).
- **Direct X11 window listing, lighter `t3os doctor` startup, and faster `t3os clean` / `t3os browser`.**
  Install `usr/local/lib/t3os/desktop_mcp.py`, `usr/local/bin/t3os-doctor`, and `usr/local/bin/t3os`.
  No service restart is required; new MCP sessions and CLI invocations use the faster paths immediately.
- **Bytecode-cached `t3os` launcher, early network checks in `t3os doctor`, and direct XTEST mouse move.**
  Install `usr/local/bin/t3os`, `usr/local/lib/t3os/cli.py`, `usr/local/bin/t3os-doctor`, and
  `usr/local/lib/t3os/desktop_mcp.py`. No service restart is required.
- **Parallel-strip PNG screenshots, direct XKB Caps Lock clear/restore, and fast `t3os ports --free`.**
  Install `usr/local/lib/t3os/desktop_mcp.py` and `usr/local/bin/t3os`. No service restart is required.

**Never do these:**

- **Do not restart the PC, T3 Code or the user manager** (`user@....service`). That ends
  your own session in the middle of the update. Write it under `pending` and tell the
  user. They choose the time.
- **Do not restart `t3os-spaced` while screens are open.** It closes every agent's
  screen and apps. Check `t3os-space list`. If it is not empty, ask, or write it under
  `pending`.
- **Do not run the installer, `late.sh`, `t3os-firstboot` or `storage.sh`,** and do not
  change disks or partitions. Changes there are for new installs.
- **Do not delete `/var/lib/t3os/done`.** Without it, first boot runs again.

## 4. Check

Do the "Check" of each item. Check that `t3os guide catches` reads the new guide.
Run `t3os doctor` again. Until you record the result, `manifest.version` warns about
an unfinished update. Expect that warning only for the update you just started.
If anything else got worse, repair it or put the file back from the backup.

## 5. Record

When every item is applied, or skipped with a reason:

```sh
t3os update done <<'JSON'
{
  "applied": ["net-watchdog"],
  "skipped": [{"item": "kernel-source", "why": "26.04 has 7.3.0-10, older than the installed 7.3.0-15"}],
  "kept": ["/etc/xdg/t3os/tint2rc: the user's panel height"],
  "pending": ["restart the PC"],
  "doctor": []
}
JSON
```

`kept` lists each local change that you left in place, also a value that the release wanted
to change. `doctor` lists the checks that got worse. If anything is unfinished, run
`t3os update stopped "<what is done, what is left, and why>"` instead. The next agent
continues from there. Write `~` for the home folder, and no names or addresses.

After `done`, check that `t3os update` shows NEW as the installed commit and that the
unfinished update warning has cleared in `t3os doctor`.

Then tell the user in a few lines: the new version, what you kept, what you skipped and
why, and what waits for them.
