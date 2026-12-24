# Read by bash before each command a write worker starts (BASH_ENV, set in environment.child_env).
# At the worker's memory limit the kernel then stops the command, not the worker, and the command's own
# output names the limit. Scripts below that command are left alone: only the outermost shell passes the
# next line. `exec bash` keeps the process id, so a provider that starts its shell that way is covered.
[[ ${LU_COMMAND_SHELL:=$$} == "$$" ]] || return 0
export LU_COMMAND_SHELL

# Sets REPLY to how many processes of this worker the kernel has stopped for memory.
_lu_memory_kills() {
  local name value
  REPLY=0
  while read -r name value; do
    if [[ $name == oom_kill ]]; then REPLY=$value; fi
  done 2>/dev/null <"$_lu_cgroup/memory.events" || :  # the caller may run under `set -e`
}

_lu_memory_report() {
  local REPLY limit=max
  _lu_memory_kills
  if ((REPLY > _lu_kills)); then
    read -r limit 2>/dev/null <"$_lu_cgroup/memory.max" || :
    if [[ $limit != max ]]; then limit="$((limit / 1048576)) MiB"; fi
    printf '%s\n' "MEMORY LIMIT: the kernel stopped $((REPLY - _lu_kills)) process(es) of this worker. All commands of \
the worker together may use $limit, and that was reached. Do not repeat the same command. Run one test process at a \
time and name its test file, for example: .venv/bin/python -m pytest -q tests/test_one_file.py" >&2
  fi
}

if { read -r _lu_cgroup </proc/self/cgroup; } 2>/dev/null; then
  _lu_cgroup=/sys/fs/cgroup${_lu_cgroup#0::}
  # Above the provider's score (worker._raise_child_oom_score_adj), so the kernel picks a command first.
  { read -r _lu_kills </proc/self/oom_score_adj &&
    echo $((_lu_kills > 700 ? 1000 : _lu_kills + 300)) >/proc/self/oom_score_adj; } 2>/dev/null || :
  _lu_memory_kills
  _lu_kills=$REPLY
  unset REPLY
  trap _lu_memory_report EXIT
fi
