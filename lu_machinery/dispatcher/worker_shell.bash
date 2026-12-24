# Read by bash before each command a write worker starts (BASH_ENV, set in environment.child_env).
# At the worker's memory limit the kernel then stops the command, not the worker, and the output of the command
# names the limit. Only the shell that the provider starts does this; the shells below it pass the next line.
[[ -z ${LU_COMMAND_SHELL-} ]] || return 0
export LU_COMMAND_SHELL=1

# Above the provider's score (worker._raise_child_oom_score_adj), so the kernel picks a command first.
{ read -r _lu_score </proc/self/oom_score_adj &&
  echo $((_lu_score > 700 ? 1000 : _lu_score + 300)) >/proc/self/oom_score_adj; } 2>/dev/null || :
unset _lu_score
[[ -n ${BASH_EXECUTION_STRING+set} ]] || return 0  # a script file, such as a hook of the provider

# A shell of its own runs the command, and this one only waits and reports. So the report survives a command
# that uses `exec`, sets its own EXIT trap or is a shell that the kernel stops, and changes nothing inside it.
options=()
for name in ${SHELLOPTS//:/ }; do options+=(-o "$name"); done
if shopt -q login_shell; then options+=(-l); fi
set +eu
cgroup=
{ read -r cgroup </proc/self/cgroup; } 2>/dev/null
cgroup=/sys/fs/cgroup${cgroup#0::}

# Sets `kills` to how many processes of this worker the kernel has stopped for memory.
read_kills() {
  local name value
  kills=0
  while read -r name value; do
    if [[ $name == oom_kill ]]; then kills=$value; fi
  done 2>/dev/null <"$cgroup/memory.events"
}

read_kills
before=$kills
"$BASH" "${options[@]}" -c -- "$BASH_EXECUTION_STRING" "$0" "$@"
status=$?
read_kills
if ((kills > before)); then
  limit=max
  read -r limit 2>/dev/null <"$cgroup/memory.max"
  if [[ $limit != max ]]; then limit="$((limit / 1048576)) MiB"; fi
  printf '%s\n' "MEMORY LIMIT: the kernel stopped $((kills - before)) process(es) of this worker. All commands of \
the worker together may use $limit, and that was reached. Do not repeat the same command. Run one test process at a \
time and name its test file, for example: .venv/bin/python -m pytest -q tests/test_one_file.py" >&2
fi
exit "$status"
