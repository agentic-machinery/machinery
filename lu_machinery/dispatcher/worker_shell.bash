# Read by bash before each command a write worker starts (BASH_ENV, set in environment.child_env).
# At the worker's memory limit the kernel then stops the command, not the worker, and every later command starts
# with a note that names the limit. The note comes before a command because nothing may stay around it: a trap or
# a waiting shell changes how the command ends, is cancelled or starts.
# Only a `bash -c` that the provider starts does this, not the shells below it. A script file may be the provider's
# own starter (cursor-agent is one), which must neither get a command's score nor count as the command's shell.
[[ -z ${LU_COMMAND_SHELL-} && -n ${BASH_EXECUTION_STRING+set} ]] || return 0
export LU_COMMAND_SHELL=1

# Without SHLVL=1 (environment.child_env) bash reads this file in place of BASH_ENV for a command whose input is a
# socket. Hosts set variables there, so such a command still gets it.
# shellcheck source=/dev/null
if [[ -S /dev/stdin && -r ~/.bashrc ]]; then source ~/.bashrc; fi

_lu_worker_memory() {
  local group name value kills=0 limit=max
  # Above the provider's 500 (worker._raise_child_oom_score_adj). The kernel counts the difference as half of the
  # worker's limit, so it picks a command unless the provider is larger than every one by that much.
  { echo 1000 >/proc/self/oom_score_adj; } 2>/dev/null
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
