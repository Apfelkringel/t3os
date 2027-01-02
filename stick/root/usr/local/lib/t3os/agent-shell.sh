# shellcheck shell=bash
# Codex uses BASH_ENV. Bash skips it when stdin is a socket, and Claude passes
# one for commands with a heredoc, so its SessionStart hook also sources this
# file before each command. Use only builtins, even on repeats.
# A nested agent inherits both session IDs; T3OS_AGENT comes from the inner agent's
# own settings, so use it to pick the inner session ID.
case ${T3OS_AGENT:-} in
  claude) _t3os_key=${CLAUDE_CODE_SESSION_ID:-} ;;
  codex) _t3os_key=${CODEX_THREAD_ID:-} ;;
  antigravity|gemini) _t3os_key=${ANTIGRAVITY_CONVERSATION_ID:-} ;;
  *) _t3os_key=${CLAUDE_CODE_SESSION_ID:-${CODEX_THREAD_ID:-${ANTIGRAVITY_CONVERSATION_ID:-}}} ;;
esac
if [[ $_t3os_key =~ ^[a-zA-Z0-9-]{1,64}$ ]]; then
  # Keep agent shells non-interactive: never hang on pagers or Git credential prompts.
  if [[ -z ${GIT_TERMINAL_PROMPT+x} ]]; then export GIT_TERMINAL_PROMPT=0; fi
  if [[ -z ${PAGER+x} ]]; then export PAGER=cat; fi
  if [[ -z ${GIT_PAGER+x} ]]; then export GIT_PAGER=cat; fi
  # Older T3 servers can still pass the shared viewer's DISPLAY to agents.
  # Keep explicit displays such as SSH forwarding and xvfb-run.
  if [[ -n ${T3OS_DISPLAY:-} ]]; then
    # Once per session, as with a private screen. A child shell keeps env -u DISPLAY and xvfb-run.
    if [[ ${T3OS_SCREEN:-} != "$_t3os_key $T3OS_DISPLAY" ]]; then
      export DISPLAY="$T3OS_DISPLAY" T3OS_SCREEN="$_t3os_key $T3OS_DISPLAY"
    fi
  elif [[ ${DISPLAY:-} == :99 && ${T3OS_SCREEN:-} != "$_t3os_key "* ]]; then
    unset DISPLAY
  elif [[ -n ${T3OS_SCREEN:-} && ${DISPLAY:-} == "${T3OS_SCREEN#* }" ]]; then
    unset DISPLAY T3OS_SCREEN # inherited, and the session can have a new screen by now
  fi
  # Every account can write to /tmp. Trust a screen only in this user's own folder.
  if [[ -z ${DISPLAY:-} && -z ${T3OS_DISPLAY:-} && ${T3OS_SCREEN:-} != "$_t3os_key "* &&
    -O /tmp/t3os-spaces && ! -L /tmp/t3os-spaces &&
    -r /tmp/t3os-spaces/by-key/$_t3os_key ]] &&
    read -r _t3os_display <"/tmp/t3os-spaces/by-key/$_t3os_key" &&
    [[ $_t3os_display =~ ^:1[0-9][0-9]$ && -S /tmp/.X11-unix/X${_t3os_display#:} ]]; then
    export DISPLAY="$_t3os_display" T3OS_SCREEN="$_t3os_key $_t3os_display"
  fi
fi
unset _t3os_key _t3os_display

# Only wrap installed system apps. Keep a missing command missing and a user's own command first.
_t3os_apps=/usr/local/lib/t3os/screen-apps
if [[ -z ${T3OS_DISPLAY:-} && ${DISPLAY:-} == :1[0-9][0-9] && ${T3OS_SCREEN:-} == *" $DISPLAY" ]]; then
  for _t3os_bin in "$_t3os_apps"/*; do
    _t3os_app=${_t3os_bin##*/}
    if [[ -x /usr/bin/$_t3os_app && :$PATH: != *":$_t3os_bin:"* && $(type -P "$_t3os_app") == "/usr/bin/$_t3os_app" ]]; then
      export PATH="$_t3os_bin:$PATH"
    fi
  done
else
  while [[ ${PATH:-} == "$_t3os_apps/"*:* ]]; do PATH=${PATH#*:}; done
fi
unset _t3os_apps _t3os_app _t3os_bin
