# Read by bash before each command a write worker starts (BASH_ENV, set in environment.child_env).
# At the worker's memory limit the kernel then stops the command, not the worker, and every later command starts
# with a note that names the limit. The note comes before a command because nothing may stay around it: a trap or
# a waiting shell changes how the command ends, is cancelled or starts.
# Only the shell that the provider starts does this; the shells below it pass the next line.
[[ -z ${LU_COMMAND_SHELL-} ]] || return 0
export LU_COMMAND_SHELL=1

_lu_worker_memory() {
  local score group name value kills=0 limit=max
  # Above the provider's score (worker._raise_child_oom_score_adj), so the kernel picks a command first.
  { read -r score </proc/self/oom_score_adj &&
    echo $((score > 700 ? 1000 : score + 300)) >/proc/self/oom_score_adj; } 2>/dev/null
  # A script file, such as a hook of the provider, has no command string. Its output is not the worker's to read.
  [[ -n ${BASH_EXECUTION_STRING+set} ]] || return 0
  { read -r group </proc/self/cgroup; } 2>/dev/null || return 0
  group=/sys/fs/cgroup${group#0::}
  while read -r name value; do
    if [[ $name == oom_kill ]]; then kills=$value; fi
  done 2>/dev/null <"$group/memory.events"
  ((kills > 0)) || return 0
  read -r limit 2>/dev/null <"$group/memory.max"
  if [[ $limit != max ]]; then limit="$((limit / 1048576)) MiB"; fi
  printf '%s\n' "MEMORY LIMIT: so far the kernel has stopped $kills process(es) of this worker. All its commands \
together may use $limit, and that was reached. Do not repeat a command that was killed. Run one test process at a \
time and name its test file, for example: .venv/bin/python -m pytest -q tests/test_one_file.py" >&2
}
_lu_worker_memory || :  # the command may run under `set -e`
unset -f _lu_worker_memory
