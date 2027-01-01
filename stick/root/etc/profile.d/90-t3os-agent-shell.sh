# shellcheck shell=sh
# Login Bash shells skip BASH_ENV. Source agent-shell.sh here so agents that run
# login shells without a managed hook (such as Antigravity) still bind their screen.
if [ -n "${BASH_VERSION:-}" ] && [ -z "${POSIXLY_CORRECT:-}" ] && [ -r /usr/local/lib/t3os/agent-shell.sh ]; then
  # shellcheck source=stick/root/usr/local/lib/t3os/agent-shell.sh
  . /usr/local/lib/t3os/agent-shell.sh
fi
