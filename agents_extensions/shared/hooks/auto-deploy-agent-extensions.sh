#!/bin/bash
# FileChanged on agents_extensions/**. Never repair deployment during a session.
# Skip in non-interactive mode or during pipeline builds (would be wasteful)
if [ -n "$CLAUDE_NON_INTERACTIVE" ] || [ -n "$LEARN_UKRAINIAN_PIPELINE" ] || [ -n "$GEMINI_SESSION" ]; then
  exit 0
fi

# The installed hook-root rule selects the product, never this file's location.
# shellcheck source=agents_extensions/shared/hooks/context-rollover-lib.sh
source "$(dirname "${BASH_SOURCE[0]}")/context-rollover-lib.sh" \
  || { echo "auto-deploy-agent-extensions.sh: context-rollover-lib.sh is missing beside this hook" >&2; exit 1; }
context_machinery_bootstrap "${LU_PRODUCT_ROOT:-${CLAUDE_PROJECT_DIR:-}}" || exit 1

# The registered matcher invokes the hook without argv. Older callers pass the path.
if [[ -n "${1:-}" && "$1" != agents_extensions/* && "$1" != */agents_extensions/* ]]; then
  exit 0
fi
if ! project_python_run "$CONTEXT_PROJECT_PYTHON" -m "$PROJECT_PACKAGE.agent_deploy" --project-root "$PROJECT_DIR" --check >/dev/null; then
  printf '%s\n' '{"additionalContext":"Agent extensions failed verification. Reconcile the changes and deploy explicitly before restarting."}'
fi
