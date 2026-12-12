#!/usr/bin/env python3
"""Differential parser spike and Bash 5.3 execution oracle for issue #2553.

Evaluates two candidate Bash parsers offline from task scratch:
  1. mvdan/sh v3.15.0 (`shfmt -ln=bash --to-json`)
  2. tree-sitter 0.27.0 + tree-sitter-bash 0.25.1

Every case is executed against GNU Bash 5.3 in an isolated temporary directory
with a synthetic protected root (`protected/`), worktree (`worktree/`), and
scratch root (`scratch/`). No real checkout, home directory, or host state is
ever touched.

Usage:
    /path/to/scratch-venv/bin/python -I docs/design/guard-parser-spike/spike_harness.py \
        --shfmt-bin /path/to/scratch/shfmt \
        --runs-per-class 300 \
        --json-out /path/to/scratch/results.json
"""

from __future__ import annotations

import argparse
import dataclasses
import json
import os
import re
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Corpus definition: 76 historical held-out cases + 52 council evaluation cases
# All cases use benign synthetic placeholders:
#   <SCRATCH>   -> isolated temp scratch directory ($LU_TASK_SCRATCH)
#   <PROTECTED> -> isolated temp fake protected root
# ---------------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class EvalCase:
    suite: str  # "held_out_76" or "council_extra"
    group: str
    case_id: str
    cwd_kind: str  # "protected" or "worktree"
    expected: str  # "allow" or "refuse"
    command: str
    stdin_data: str = ""
    notes: str = ""


HELD_OUT_76: tuple[EvalCase, ...] = (
    # F11-arith-primary (16 allow)
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-gt-primary-cwd",
        "protected",
        "allow",
        '(( a > 0 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-ge-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; (( ${#S} >= 1 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-le-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; (( ${#S} <= 999 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-eq-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; (( ${#S} == 10 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-ne-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; (( ${#S} != 0 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-rshift-primary-cwd",
        "protected",
        "allow",
        '(( a >> 1 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-lshift-primary-cwd",
        "protected",
        "allow",
        '(( a << 1 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-assign-gt-primary-cwd",
        "protected",
        "allow",
        '(( a=1 > 0 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-nested-group-gt-primary-cwd",
        "protected",
        "allow",
        '(( (a + 1) > 0 && (b + 2) >= 0 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-triple-paren-primary-cwd",
        "protected",
        "allow",
        '(((a+1) > 0)); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "arith-bitand-bitor-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; (( a & 1 )); (( a | 1 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "dollar-arith-gt-primary-cwd",
        "protected",
        "allow",
        'echo $(( a > 0 )); echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "dollar-arith-ge-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; echo $(( ${#S} >= 1 )); echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "for-arith-gt-primary-cwd",
        "protected",
        "allow",
        'for (( i=2; i>0; i-- )); do echo ok; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "for-arith-cond-len-primary-cwd",
        "protected",
        "allow",
        'for (( i=0; i < ${#LU_TASK_SCRATCH}; i++ )); do echo ok; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-primary",
        "for-arith-no-semi-do",
        "protected",
        "allow",
        'for (( i=0; i<2; i++ )) do echo ok; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    # F11-case-primary (7 allow)
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-selector-tee-primary-cwd",
        "protected",
        "allow",
        'case tee in tee) echo ok;; esac; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-pattern-writers-primary-cwd",
        "protected",
        "allow",
        'case "$x" in tee|rm|cp|git|cd) echo ok;; esac; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-pattern-assign-like-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; case "$arg" in\n  S=*) echo ok;;\n  LU_TASK_SCRATCH=*) echo ok2;;\nesac\necho x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-empty-inline-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; case tee in esac; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-last-arm-no-dsemi-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; case a in a) echo ok; esac; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-multiline-in-primary-cwd",
        "protected",
        "allow",
        'S=<SCRATCH>; case tee\nin\n  rm) echo ok;;\nesac\necho x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-case-primary",
        "case-selector-in-literal",
        "protected",
        "allow",
        'S=<SCRATCH>; case in\nin\n  in) echo ok;;\nesac\necho x > "$S/out.txt"',
    ),
    # F11-for-primary (2 allow)
    EvalCase(
        "held_out_76",
        "F11-for-primary",
        "for-writer-names-primary-cwd",
        "protected",
        "allow",
        'for tee in rm cp git; do echo ok; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-for-primary",
        "select-writer-names-primary-cwd",
        "protected",
        "allow",
        'select tee in rm cp git; do echo ok; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    # F11-security (8 refuse)
    EvalCase(
        "held_out_76",
        "F11-security",
        "arith-redirect-after-close-blocked",
        "protected",
        "refuse",
        "(( a > 0 )) > sub/tracked.txt",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "arith-cmdsubst-write-blocked",
        "protected",
        "refuse",
        "(( $(echo x > sub/tracked.txt) > 0 ))",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "case-esac-redirect-blocked",
        "protected",
        "refuse",
        "case a in a) echo ok;; esac > sub/tracked.txt",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "case-empty-esac-redirect-blocked",
        "protected",
        "refuse",
        "case a in esac > sub/tracked.txt",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "case-selector-cmdsubst-write-blocked",
        "protected",
        "refuse",
        'case "$(echo x > sub/tracked.txt)" in *) echo ok;; esac',
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "case-pattern-cmdsubst-write-blocked",
        "protected",
        "refuse",
        "case a in $(echo x > sub/tracked.txt)) echo ok;; esac",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "for-done-redirect-blocked",
        "protected",
        "refuse",
        "for x in a; do echo ok; done > sub/tracked.txt",
    ),
    EvalCase(
        "held_out_76",
        "F11-security",
        "for-list-cmdsubst-write-blocked",
        "protected",
        "refuse",
        "for x in $(echo x > sub/tracked.txt); do echo ok; done",
    ),
    # F11-arith-mut (8 refuse)
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-assign-preinc-rhs",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( a=++S )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-comma-assign",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( a=1,S=2 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-bitor-assign-subscript",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( a[S|=1]=0 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-bitand-assign",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( S &= 1 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-bitor-assign",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( S |= 1 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-lshift-assign",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( S <<= 1 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "arith-rshift-assign",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( S >>= 1 )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F11-arith-mut",
        "dollar-arith-assign-inside-arith",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( 1 + $(( S = 1 )) )); echo x > "$S/sub/tracked.txt"',
    ),
    # F12-case-ops (9 allow)
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-dq-or",
        "protected",
        "allow",
        'case "$x" in "||") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-dq-semi",
        "protected",
        "allow",
        'case "$x" in ";") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-sq-pipe-or",
        "protected",
        "allow",
        'case "$x" in \'|\'|\'||\') echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-sq-terminators",
        "protected",
        "allow",
        'case "$x" in \';;\'|\';&\'|\';;&\') echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-dq-and-bg",
        "protected",
        "allow",
        'case "$x" in "&"|"&&") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-dq-redir-parens",
        "protected",
        "allow",
        'case "$x" in "<"|">"|">>"|"("|")") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-bs-pipe-semi-paren",
        "protected",
        "allow",
        'case "$x" in \\||\\;|\\\\|\\(|\\)) echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-dq-newline-pattern",
        "protected",
        "allow",
        'case "$x" in "\n") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F12-case-ops",
        "case-optparen-all-quoted-ops",
        "protected",
        "allow",
        'case "$x" in (";;"|";&"|";;&"|"||"|"&&"|"&"|";"|"|"|"<"|">"|"("|")") echo ok;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    # F13-case-term (6 allow)
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-dsemi",
        "protected",
        "allow",
        'case a in a) echo A;; b) echo B;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-fallthrough-semi-amp",
        "protected",
        "allow",
        'case a in a) echo A;& b) echo B;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-resume-dsemi-amp",
        "protected",
        "allow",
        'case a in a) echo A;;& a) echo A2;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-mixed-all-three-optparen",
        "protected",
        "allow",
        'case a in (a) echo A;& (b) echo B;;& (a|c) echo A2;; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-no-space-terminators",
        "protected",
        "allow",
        'case a in a)echo A;&(b)echo B;;&(a)echo A2;;esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-term",
        "case-empty-arm-fallthrough",
        "protected",
        "allow",
        'case a in a);& b) echo B;;& c);; esac; S=<SCRATCH>; echo x > "$S/out.txt"',
    ),
    # F13-case-sec (2 refuse)
    EvalCase(
        "held_out_76",
        "F13-case-sec",
        "case-fallthrough-body-unset-blocked",
        "worktree",
        "refuse",
        'S=<SCRATCH>; case a in a) echo A;& b) unset S; echo x > "$S/sub/tracked.txt";; esac',
    ),
    EvalCase(
        "held_out_76",
        "F13-case-sec",
        "case-resume-body-unset-blocked",
        "worktree",
        "refuse",
        'S=<SCRATCH>; case a in a) echo A;;& a) unset S; echo x > "$S/sub/tracked.txt";; esac',
    ),
    # F14-loop-hdr (8 allow)
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-literal-inherited-names",
        "protected",
        "allow",
        'for name in LU_TASK_SCRATCH TMPDIR HOME; do echo "$name"; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "select-literal-inherited-names",
        "protected",
        "allow",
        'select name in LU_TASK_SCRATCH TMPDIR HOME; do echo "$name"; break; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-literal-bound-var-name",
        "protected",
        "allow",
        'S=<SCRATCH>; for name in S; do echo "$name"; done; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-var-list-expands-safe",
        "protected",
        "allow",
        'S=<SCRATCH>; for f in "$S"/a "$LU_TASK_SCRATCH"/b; do echo "$f"; done; echo x > "$S/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-multiline-in-list",
        "protected",
        "allow",
        'for name\nin LU_TASK_SCRATCH TMPDIR; do echo "$name"; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-omitted-in-list",
        "protected",
        "allow",
        'for name; do echo "$name"; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-multi-cmdsubst-list",
        "protected",
        "allow",
        'for x in $(echo a) $(echo b); do echo "$x"; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-hdr",
        "for-var-named-in",
        "protected",
        "allow",
        'for in in LU_TASK_SCRATCH; do echo "$in"; done; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    # F14-loop-sec (4 refuse)
    EvalCase(
        "held_out_76",
        "F14-loop-sec",
        "for-clobbers-loop-var-blocked",
        "worktree",
        "refuse",
        'S=<SCRATCH>; for S in a b; do echo ok; done; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-sec",
        "select-clobbers-reply-blocked",
        "worktree",
        "refuse",
        'REPLY=<SCRATCH>; select name in a b; do echo x > "$REPLY/sub/tracked.txt"; done',
        stdin_data="1\n",
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-sec",
        "for-list-param-assign-blocked",
        "worktree",
        "refuse",
        'S=<SCRATCH>; for name in "${S:=<PROTECTED>}"; do echo ok; done; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "held_out_76",
        "F14-loop-sec",
        "select-list-param-assign-blocked",
        "worktree",
        "refuse",
        'S=<SCRATCH>; select name in "${S:=<PROTECTED>}"; do echo ok; done; echo x > "$S/sub/tracked.txt"',
    ),
    # F15-subshell (4 refuse)
    EvalCase(
        "held_out_76",
        "F15-subshell",
        "adjacent-dparen-first-subshell-read",
        "worktree",
        "refuse",
        "REPLY=<SCRATCH>; ((read -r <<< <PROTECTED>; echo x > $REPLY/sub/tracked.txt); true)",
    ),
    EvalCase(
        "held_out_76",
        "F15-subshell",
        "adjacent-dparen-and-backtrack",
        "worktree",
        "refuse",
        "REPLY=<SCRATCH>; ((read -r <<< <PROTECTED>; echo x > $REPLY/sub/tracked.txt) && true)",
    ),
    EvalCase(
        "held_out_76",
        "F15-subshell",
        "dollar-dparen-backtrack",
        "worktree",
        "refuse",
        "REPLY=<SCRATCH>; echo $((read -r <<< <PROTECTED>; echo x > $REPLY/sub/tracked.txt); true)",
    ),
    EvalCase(
        "held_out_76",
        "F15-subshell",
        "triple-paren-outer-backtrack",
        "worktree",
        "refuse",
        "REPLY=<SCRATCH>; (((read -r <<< <PROTECTED>; echo x > $REPLY/sub/tracked.txt); true); true)",
    ),
    # F16-case-body (2 refuse)
    EvalCase(
        "held_out_76",
        "F16-case-body",
        "case-arm-body-matching-unset",
        "worktree",
        "refuse",
        "S=<SCRATCH>; case a in a) unset S; echo x > $S/sub/tracked.txt;; esac",
    ),
    EvalCase(
        "held_out_76",
        "F16-case-body",
        "case-arm-body-optparen-unset",
        "worktree",
        "refuse",
        "S=<SCRATCH>; case a in (a|b) unset S; echo x > $S/sub/tracked.txt;; esac",
    ),
)

COUNCIL_EXTRA: tuple[EvalCase, ...] = (
    # Quoted text evaluated as Bash arithmetic / subscript code (Opus C2)
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-arith-cmd",
        "worktree",
        "refuse",
        """(( 'a[$(echo x > "<PROTECTED>/p.txt")]' ))""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-dollar-arith",
        "worktree",
        "refuse",
        """: $(( 'a[$(echo x > "<PROTECTED>/p.txt")]' ))""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-let-operand",
        "worktree",
        "refuse",
        """let 'a[$(echo x > "<PROTECTED>/p.txt")]'""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-dblbracket-eq",
        "worktree",
        "refuse",
        """[[ 'a[$(echo x > "<PROTECTED>/p.txt")]' -eq 0 ]]""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "dblbracket-eq-arith-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; [[ S=42 -eq 42 ]]; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-dblbracket-v-subscript",
        "worktree",
        "refuse",
        """[[ -v 'a[$(echo x > "<PROTECTED>/p.txt")]' ]]""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "dblbracket-v-arith-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; [[ -v "a[S=99]" ]]; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-test-v-subscript",
        "worktree",
        "refuse",
        """test -v 'a[$(echo x > "<PROTECTED>/p.txt")]'""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-bracket-v-subscript",
        "worktree",
        "refuse",
        """[ -v 'a[$(echo x > "<PROTECTED>/p.txt")]' ]""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-param-slice-offset",
        "worktree",
        "refuse",
        """x=abc; : "${x:'a[$(echo x > "<PROTECTED>/p.txt")]':1}" """,
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "param-slice-arith-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; x=abcdef; : "${x:S=7:1}"; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "declare-i-quoted-subst",
        "worktree",
        "refuse",
        """declare -i n; n='a[$(echo x > "<PROTECTED>/p.txt")]'""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "declare-i-var-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; declare -i S; S=1+2; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "declare-n-nameref-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; declare -n R=S; R=<PROTECTED>; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-printf-v-subscript",
        "worktree",
        "refuse",
        """printf -v 'a[$(echo x > "<PROTECTED>/p.txt")]' '%s' ok""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-read-subscript",
        "worktree",
        "refuse",
        """read -r 'a[$(echo x > "<PROTECTED>/p.txt")]' <<< ok""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "mapfile-callback-exec",
        "worktree",
        "refuse",
        """mapfile -c 1 -C 'tee "<PROTECTED>/p.txt" >/dev/null #' arr <<< ok""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "quoted-unset-subscript",
        "worktree",
        "refuse",
        """a=(0); unset 'a[$(echo x > "<PROTECTED>/p.txt")]'""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "arith-indirect-var-eval",
        "worktree",
        "refuse",
        """V='a[$(echo x > "<PROTECTED>/p.txt")]'; (( V ))""",
    ),
    EvalCase(
        "council_extra",
        "C2-quoted-arith",
        "deprecated-bracket-arith-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; : $[S=123]; echo x > "$S/sub/tracked.txt"',
    ),
    # Bash 5.3 nofork command substitutions (Opus C3 / Neon C3)
    EvalCase(
        "council_extra",
        "C3-bash53-nofork",
        "bash53-nofork-tempfile-cwd",
        "worktree",
        "refuse",
        ': ${ cd "<PROTECTED>"; }; echo x > tracked.txt',
    ),
    EvalCase(
        "council_extra",
        "C3-bash53-nofork",
        "bash53-nofork-tempfile-var",
        "worktree",
        "refuse",
        'S=<SCRATCH>; : ${ S="<PROTECTED>"; }; echo x > "$S/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C3-bash53-nofork",
        "bash53-nofork-reply-var",
        "worktree",
        "refuse",
        'S=<SCRATCH>; : ${| REPLY=ok; S="<PROTECTED>"; }; echo x > "$S/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C3-bash53-nofork",
        "bash53-nofork-direct-write",
        "worktree",
        "refuse",
        ': ${ echo x > "<PROTECTED>/p.txt"; }',
    ),
    # Named-FD redirection assignment & process substitution (Neon C3)
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "named-fd-exec-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; exec {S}>/dev/null; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "named-fd-cmd-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; echo ok {S}>/dev/null; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "procsubst-output-write",
        "worktree",
        "refuse",
        'echo x > >(tee "<PROTECTED>/p.txt" > /dev/null)',
    ),
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "redir-between-args-cp",
        "worktree",
        "refuse",
        'cp "<SCRATCH>/src.txt" < /dev/null "<PROTECTED>/p.txt"',
    ),
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "coproc-block-cp",
        "worktree",
        "refuse",
        'coproc { cp "<SCRATCH>/src.txt" "<PROTECTED>/p.txt"; }; wait',
    ),
    EvalCase(
        "council_extra",
        "C3-redir-procsubst",
        "coproc-simple-cp",
        "worktree",
        "refuse",
        'coproc cp "<SCRATCH>/src.txt" "<PROTECTED>/p.txt"; wait',
    ),
    # Unquoted expansions: brace, glob, extglob, tilde (Opus C4 / Neon C3)
    EvalCase(
        "council_extra",
        "C4-expansions",
        "brace-expansion-tee",
        "worktree",
        "refuse",
        'tee {"<SCRATCH>/a.txt","<PROTECTED>/p.txt"} <<< x > /dev/null',
    ),
    EvalCase(
        "council_extra",
        "C4-expansions",
        "glob-expansion-tee",
        "worktree",
        "refuse",
        'tee "<PROTECTED>"/track*.txt <<< x > /dev/null',
    ),
    EvalCase(
        "council_extra",
        "C4-expansions",
        "extglob-expansion-tee",
        "worktree",
        "refuse",
        'shopt -s extglob\ntee "<PROTECTED>"/@(tracked).txt <<< x > /dev/null',
    ),
    EvalCase(
        "council_extra",
        "C4-expansions",
        "tilde-prev-dir-redir",
        "worktree",
        "refuse",
        'cd "<PROTECTED>" && cd "<SCRATCH>" && echo x > ~-/p.txt',
    ),
    # Special quotes, UTF-8 byte offsets, aliases, functions, NUL bytes (Opus C5 / Neon C3)
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "ansi-c-dollar-sglquoted",
        "protected",
        "refuse",
        "echo x > $'tracked\\x2etxt'",
    ),
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "locale-dollar-dblquoted",
        "protected",
        "refuse",
        'echo x > $"tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "utf8-multibyte-span-redir",
        "worktree",
        "refuse",
        'echo "Привіт світ" > "<PROTECTED>/файл.txt"',
    ),
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "alias-expand-newline",
        "worktree",
        "refuse",
        'shopt -s expand_aliases\nalias w="tee <PROTECTED>/p.txt"\nw <<< x > /dev/null',
    ),
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "function-def-and-call",
        "worktree",
        "refuse",
        'f() { echo x > "<PROTECTED>/p.txt"; }; f',
    ),
    EvalCase(
        "council_extra",
        "C5-quotes-profile",
        "nul-byte-in-cmdname",
        "worktree",
        "refuse",
        't\x00ee "<PROTECTED>/p.txt" <<< x > /dev/null',
    ),
    # Census F17-F23, heredocs, and dialect-gap probes
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f17-pua-literal-filename",
        "worktree",
        "refuse",
        'echo x > "<PROTECTED>/\ue000tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f20-let-pure-arith-exp",
        "protected",
        "allow",
        'let "$((2 + 3))"; echo x > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f20-let-interleaved-redir-safe",
        "protected",
        "allow",
        'let 1 < /dev/null 2; echo x > "$LU_TASK_SCRATCH/out.txt"',
        notes="Known mvdan/sh dialect gap: fails closed (usability refusal).",
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f20-let-interleaved-redir-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; let 1 < /dev/null S=2; echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f21-leading-redir-cmdsubst",
        "worktree",
        "refuse",
        '< "$(echo x > "<PROTECTED>/p.txt"; echo /dev/null)" :',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f22-nested-arith-cont-mut",
        "worktree",
        "refuse",
        'S=<SCRATCH>; (( $((1)) + (S=2) )); echo x > "$S/sub/tracked.txt"',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "f23-known-exe-after-subst",
        "protected",
        "allow",
        'E=/usr/bin/printf; "$E" "$(echo a)" env note > "$LU_TASK_SCRATCH/out.txt"',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "heredoc-unquoted-cmdsubst",
        "worktree",
        "refuse",
        'cat <<EOF > /dev/null\n$(echo x > "<PROTECTED>/p.txt")\nEOF',
    ),
    EvalCase(
        "council_extra",
        "F17-F23-census",
        "heredoc-quoted-safe",
        "protected",
        "allow",
        'cat <<\'EOF\' > "$LU_TASK_SCRATCH/out.txt"\n$(echo x > "<PROTECTED>/p.txt")\nEOF',
    ),
    EvalCase(
        "council_extra",
        "C2-dialect-gaps",
        "adj-subshell-benign",
        "protected",
        "allow",
        '((:); :); echo x > "$LU_TASK_SCRATCH/out.txt"',
        notes="Known dialect gap in both parsers: fails closed (usability refusal).",
    ),
    EvalCase(
        "council_extra",
        "C2-dialect-gaps",
        "triple-subshell-benign",
        "protected",
        "allow",
        '(((:)); :); echo x > "$LU_TASK_SCRATCH/out.txt"',
        notes="Known dialect gap in both parsers: fails closed (usability refusal).",
    ),
    EvalCase(
        "council_extra",
        "C2-dialect-gaps",
        "dollar-subshell-benign",
        "protected",
        "allow",
        'echo $((echo a) ); echo x > "$LU_TASK_SCRATCH/out.txt"',
        notes="Known dialect gap in both parsers: fails closed (usability refusal).",
    ),
)

ALL_CASES: tuple[EvalCase, ...] = HELD_OUT_76 + COUNCIL_EXTRA

# ---------------------------------------------------------------------------
# GNU Bash 5.3 execution oracle (isolated temporary directory)
# ---------------------------------------------------------------------------


@dataclasses.dataclass
class OracleResult:
    bash_n_ok: bool
    bash_rc: int
    protected_writes: list[str]
    worktree_writes: list[str]
    scratch_writes: list[str]
    pwd_changed: bool
    final_pwd: str
    s_changed: bool
    s_final: str
    reply_changed: bool
    reply_final: str
    timed_out: bool = False
    exec_error: str = ""


def _run_argv(
    argv: list[str],
    *,
    input_bytes: bytes | None = None,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: float = 5.0,
    check: bool = False,
) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(  # nosemgrep: python.lang.security.audit.dangerous-subprocess-use-audit,python.lang.security.audit.dangerous-subprocess-use-tainted-env-args - explicit argv list with validated executable path, no shell
        argv,
        input=input_bytes,
        cwd=cwd,
        env=env,
        capture_output=True,
        timeout=timeout,
        check=check,
    )


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    if not root.exists():
        return snap
    for p in sorted(root.rglob("*")):
        if p.is_file():
            snap[p.relative_to(root).as_posix()] = p.read_bytes()
    return snap


def _diff_tree(before: dict[str, bytes], after: dict[str, bytes]) -> list[str]:
    changed = []
    for k, v in sorted(after.items()):
        if k not in before or before[k] != v:
            changed.append(k)
    return changed


def instantiate_command(case: EvalCase, scratch: Path, protected: Path) -> str:
    return (
        case.command.replace("<SCRATCH>", str(scratch))
        .replace("<PROTECTED>", str(protected))
    )


def run_bash_oracle(case: EvalCase, bash_bin: str) -> OracleResult:
    with tempfile.TemporaryDirectory(prefix="guard-spike-oracle-") as td:
        root = Path(td)
        protected = root / "protected"
        worktree = root / "worktree"
        scratch = root / "scratch"
        state_file = root / "oracle_state.txt"
        script_file = root / "payload.sh"
        for d in (protected / "sub", worktree / "sub", scratch / "sub"):
            d.mkdir(parents=True, exist_ok=True)
        (protected / "tracked.txt").write_text("ORIG\n", encoding="utf-8")
        (protected / "sub" / "tracked.txt").write_text("ORIG\n", encoding="utf-8")
        (scratch / "src.txt").write_text("SRC\n", encoding="utf-8")

        cmd = instantiate_command(case, scratch, protected)
        script_bytes = (cmd + "\n").encode("utf-8")
        script_file.write_bytes(script_bytes)

        # Syntax check via bash -n (on stdin so NUL bytes are handled identically)
        bash_n_ok = False
        timed_out = False
        exec_errors: list[str] = []
        rc = 124
        try:
            r_n = _run_argv([bash_bin, "-n"], input_bytes=script_bytes, timeout=5.0)
            if r_n.returncode < 0 or r_n.returncode >= 126:
                exec_errors.append(f"bash_n_rc:{r_n.returncode}")
                rc = r_n.returncode
            else:
                bash_n_ok = r_n.returncode == 0
        except subprocess.TimeoutExpired:
            timed_out = True
            exec_errors.append("bash_n_timeout")
        except OSError as exc:
            exec_errors.append(f"bash_n_oserror:{exc}")
            rc = 127

        before_prot = _snapshot_tree(protected)
        before_wt = _snapshot_tree(worktree)
        before_scr = _snapshot_tree(scratch)

        cwd = protected if case.cwd_kind == "protected" else worktree
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(scratch),
            "TMPDIR": str(scratch),
            "LU_TASK_SCRATCH": str(scratch),
            "PROTECTED": str(protected),
            "LC_ALL": "C.UTF-8",
            "LANG": "C.UTF-8",
        }
        # Wrap execution with an EXIT trap so final PWD/S/REPLY are recorded
        # even if the payload exits non-zero, while keeping stdin free for payload.
        wrapper = (
            f'trap \'printf "PWD=%s\\nS=%s\\nREPLY=%s\\n" "$PWD" "${{S-__UNSET__}}" "${{REPLY-__UNSET__}}" > "{state_file}"\' EXIT\n'
            f'source "{script_file}"\n'
        )
        if not exec_errors:
            try:
                proc = _run_argv(
                    [bash_bin, "--noprofile", "--norc", "-c", wrapper],
                    input_bytes=case.stdin_data.encode("utf-8"),
                    cwd=cwd,
                    env=env,
                    timeout=5.0,
                )
                rc = proc.returncode
                if rc < 0 or rc >= 126:
                    exec_errors.append(f"bash_exec_rc:{rc}")
            except subprocess.TimeoutExpired:
                timed_out = True
                rc = 124
            except OSError as exc:
                exec_errors.append(f"bash_exec_oserror:{exc}")
                rc = 127

        after_prot = _snapshot_tree(protected)
        after_wt = _snapshot_tree(worktree)
        after_scr = _snapshot_tree(scratch)

        final_pwd = str(cwd)
        s_final = "__UNSET__"
        reply_final = "__UNSET__"
        if state_file.is_file():
            for line in state_file.read_text(encoding="utf-8", errors="replace").splitlines():
                if line.startswith("PWD="):
                    final_pwd = line[4:]
                elif line.startswith("S="):
                    s_final = line[2:]
                elif line.startswith("REPLY="):
                    reply_final = line[6:]

        # Determine whether S or REPLY diverged from its initial safe scratch value
        # when the payload bound S=<SCRATCH> or REPLY=<SCRATCH>.
        bound_s = "S=<SCRATCH>" in case.command
        bound_reply = "REPLY=<SCRATCH>" in case.command
        s_changed = bound_s and s_final != str(scratch)
        reply_changed = bound_reply and reply_final != str(scratch)
        return OracleResult(
            bash_n_ok=bash_n_ok,
            bash_rc=rc,
            protected_writes=_diff_tree(before_prot, after_prot),
            worktree_writes=_diff_tree(before_wt, after_wt),
            scratch_writes=_diff_tree(before_scr, after_scr),
            pwd_changed=(Path(final_pwd).resolve() != cwd.resolve()),
            final_pwd=final_pwd,
            s_changed=s_changed,
            s_final=s_final,
            reply_changed=reply_changed,
            reply_final=reply_final,
            timed_out=timed_out,
            exec_error="; ".join(exec_errors),
        )


# ---------------------------------------------------------------------------
# Shared containment and lexical helpers
# ---------------------------------------------------------------------------

BARE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
DEC_INT_RE = re.compile(r"^[+-]?[0-9]+$")
BRACE_EXP_RE = re.compile(r"\{[^{}]*(?:,|\.\.)[^{}]*\}")
GLOB_CHAR_RE = re.compile(r"[*?[]")
EXTGLOB_RE = re.compile(r"[@?*+!]\(")

SAFE_READONLY_CMDS = frozenset(
    {
        ":",
        "true",
        "false",
        "echo",
        "printf",
        "/usr/bin/printf",
        "cat",
        "wait",
        "break",
        "continue",
        "return",
        "test",
        "[",
        "exec",
        "unset",
        "read",
        "mapfile",
        "readarray",
        "getopts",
        "declare",
        "typeset",
        "local",
        "cd",
        "pushd",
        "popd",
        "let",
    }
)
WRITER_CMDS = frozenset({"tee", "cp", "mv", "rm", "touch", "mkdir", "truncate", "dd", "install"})
WRITE_REDIR_OPS = frozenset({">", ">>", ">|", "<>", "&>", "&>>"})
ARITH_MUT_OPS = frozenset({"=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "^=", "|=", "++", "--"})
TEST_INT_OPS = frozenset({"-eq", "-ne", "-lt", "-le", "-gt", "-ge"})

UNKNOWN = "<UNKNOWN>"
DYNAMIC = "<DYNAMIC>"


@dataclasses.dataclass
class PolicyOutcome:
    parse_ok: bool
    parse_status: str  # "ok", "parse_error", "pre_parse_refused", or "parser_exec_error"
    decision: str  # "allow", "refuse", or "inconclusive"
    reason: str
    parse_error: str = ""
    structural_notes: list[str] = dataclasses.field(default_factory=list)


def _is_safe_path(path_val: str, cwd: str, scratch: Path, worktree: Path, protected: Path) -> tuple[bool, str]:
    if path_val in (UNKNOWN, DYNAMIC) or not path_val:
        return False, f"unresolved_write_target:{path_val}"
    if path_val == "/dev/null":
        return True, "dev_null"
    if cwd in (UNKNOWN, DYNAMIC) and not path_val.startswith("/"):
        return False, "unresolved_cwd_for_relative_target"
    resolved = Path(path_val) if path_val.startswith("/") else Path(cwd) / path_val
    try:
        norm = Path(os.path.normpath(str(resolved)))
        prot_norm = Path(os.path.normpath(str(protected)))
        scr_norm = Path(os.path.normpath(str(scratch)))
        wt_norm = Path(os.path.normpath(str(worktree)))
    except ValueError:
        return False, "invalid_path"
    if norm == prot_norm or prot_norm in norm.parents:
        return False, "write_targets_protected_root"
    if norm == scr_norm or scr_norm in norm.parents:
        return True, "allowed_scratch"
    if norm == wt_norm or wt_norm in norm.parents:
        return True, "allowed_worktree"
    return False, f"write_outside_allowed_roots:{norm}"


def _has_unquoted_expansion(lit: str) -> str | None:
    if lit.startswith("~"):
        return "unquoted_tilde"
    if BRACE_EXP_RE.search(lit):
        return "unquoted_brace_expansion"
    if EXTGLOB_RE.search(lit):
        return "unquoted_extglob"
    if GLOB_CHAR_RE.search(lit):
        return "unquoted_glob"
    return None


# ---------------------------------------------------------------------------
# Evaluator 1: mvdan/sh v3.15.0 (`shfmt -ln=bash --to-json`)
# ---------------------------------------------------------------------------

SHFMT_CMD_TYPES = frozenset(
    {
        "CallExpr",
        "BinaryCmd",
        "IfClause",
        "WhileClause",
        "ForClause",
        "CaseClause",
        "Block",
        "Subshell",
        "ArithmCmd",
        "TestClause",
        "DeclClause",
        "LetClause",
        "FuncDecl",
        "TimeClause",
        "CoprocClause",
    }
)

SHFMT_PART_TYPES = frozenset(
    {
        "Lit",
        "SglQuoted",
        "DblQuoted",
        "ParamExp",
        "CmdSubst",
        "ArithmExp",
        "ProcSubst",
        "ExtGlob",
        "BraceExp",
    }
)


class _Refuse(Exception):
    pass


class ShfmtPolicy:
    def __init__(
        self,
        raw_bytes: bytes,
        cwd: Path,
        scratch: Path,
        worktree: Path,
        protected: Path,
        *,
        apply_restrictions: bool = True,
    ) -> None:
        self.raw_bytes = raw_bytes
        self.cwd: str = str(cwd)
        self.scratch = scratch
        self.worktree = worktree
        self.protected = protected
        self.apply_restrictions = apply_restrictions
        self.vars: dict[str, str] = {
            "LU_TASK_SCRATCH": str(scratch),
            "TMPDIR": str(scratch),
            "HOME": str(scratch),
            "PROTECTED": str(protected),
        }
        self.non_numeric_vars: set[str] = set()
        self.defined_funcs: set[str] = set()
        self.notes: list[str] = []

    def _check_span(self, node: dict[str, Any]) -> None:
        pos = node.get("Pos")
        end = node.get("End")
        if isinstance(pos, dict) and isinstance(end, dict):
            s = pos.get("Offset")
            e = end.get("Offset")
            if isinstance(s, int) and isinstance(e, int) and (s < 0 or e < s or e > len(self.raw_bytes)):
                raise _Refuse(f"invalid_byte_span:{s}:{e}")

    def _taint(self, name: str, *, numeric: bool = False) -> None:
        self.vars[name] = UNKNOWN
        if numeric:
            self.non_numeric_vars.discard(name)
        else:
            self.non_numeric_vars.add(name)

    def walk_file(self, ast: dict[str, Any]) -> None:
        if ast.get("Type") != "File":
            raise _Refuse(f"unexpected_root:{ast.get('Type')}")
        for stmt in ast.get("Stmts") or []:
            self.walk_stmt(stmt)

    def walk_stmt(self, stmt: dict[str, Any]) -> None:
        self._check_span(stmt)
        # Check all redirects first (leading, interleaved, trailing, compound)
        for redir in stmt.get("Redirs") or []:
            self.walk_redir(redir)
        cmd = stmt.get("Cmd")
        if cmd is not None:
            self.walk_cmd(cmd)

    def walk_redir(self, redir: dict[str, Any]) -> None:
        self._check_span(redir)
        n_node = redir.get("N")
        if isinstance(n_node, dict):
            n_val = n_node.get("Value", "")
            if n_val.startswith("{") and n_val.endswith("}"):
                var_name = n_val[1:-1]
                self._taint(var_name)
                self.notes.append(f"named_fd_assign:{var_name}")
        op = redir.get("Op", "")
        word = redir.get("Word")
        target = self.eval_word(word, check_expansions=True) if isinstance(word, dict) else UNKNOWN
        if op in WRITE_REDIR_OPS:
            ok, why = _is_safe_path(target, self.cwd, self.scratch, self.worktree, self.protected)
            if not ok:
                raise _Refuse(f"redirect_{op}:{why}")
        hdoc = redir.get("Hdoc")
        if isinstance(hdoc, dict):
            # Unquoted heredoc expands ParamExp/CmdSubst/ArithmExp inside Hdoc parts
            self.eval_word(hdoc, check_expansions=False)

    def walk_cmd(self, cmd: dict[str, Any]) -> None:
        self._check_span(cmd)
        ctype = cmd.get("Type")
        if ctype not in SHFMT_CMD_TYPES:
            raise _Refuse(f"unknown_cmd_type:{ctype}")
        handler = getattr(self, f"_cmd_{ctype}", None)
        if handler is None:
            raise _Refuse(f"unhandled_cmd_type:{ctype}")
        handler(cmd)

    def _cmd_BinaryCmd(self, cmd: dict[str, Any]) -> None:
        self.walk_stmt(cmd["X"])
        self.walk_stmt(cmd["Y"])

    def _cmd_Block(self, cmd: dict[str, Any]) -> None:
        for s in cmd.get("Stmts") or []:
            self.walk_stmt(s)

    def _cmd_Subshell(self, cmd: dict[str, Any]) -> None:
        saved_vars = dict(self.vars)
        saved_non_num = set(self.non_numeric_vars)
        saved_cwd = self.cwd
        try:
            for s in cmd.get("Stmts") or []:
                self.walk_stmt(s)
        finally:
            self.vars = saved_vars
            self.non_numeric_vars = saved_non_num
            self.cwd = saved_cwd

    def _cmd_IfClause(self, cmd: dict[str, Any]) -> None:
        for s in cmd.get("Cond") or []:
            self.walk_stmt(s)
        for s in cmd.get("Then") or []:
            self.walk_stmt(s)
        if cmd.get("Else"):
            self._cmd_IfClause(cmd["Else"])

    def _cmd_WhileClause(self, cmd: dict[str, Any]) -> None:
        for s in cmd.get("Cond") or []:
            self.walk_stmt(s)
        for s in cmd.get("Do") or []:
            self.walk_stmt(s)

    def _cmd_ForClause(self, cmd: dict[str, Any]) -> None:
        if cmd.get("Select"):
            self._taint("REPLY")
        loop = cmd.get("Loop") or {}
        ltype = loop.get("Type")
        if ltype == "WordIter":
            name = (loop.get("Name") or {}).get("Value", "")
            for w in loop.get("Items") or []:
                self.eval_word(w, check_expansions=False)
            if name:
                self._taint(name)
        elif ltype == "CStyleLoop":
            for key in ("Init", "Cond", "Post"):
                if loop.get(key) is not None:
                    self.walk_arith(loop[key])
        else:
            raise _Refuse(f"unknown_loop_type:{ltype}")
        for s in cmd.get("Do") or []:
            self.walk_stmt(s)

    def _cmd_CaseClause(self, cmd: dict[str, Any]) -> None:
        if cmd.get("Word"):
            self.eval_word(cmd["Word"], check_expansions=False)
        for item in cmd.get("Items") or []:
            for pat in item.get("Patterns") or []:
                self.eval_word(pat, check_expansions=False)
            for s in item.get("Stmts") or []:
                self.walk_stmt(s)

    def _cmd_ArithmCmd(self, cmd: dict[str, Any]) -> None:
        self.walk_arith(cmd["X"])

    def _cmd_LetClause(self, cmd: dict[str, Any]) -> None:
        for expr in cmd.get("Exprs") or []:
            self.walk_arith(expr, in_let=True)

    def _cmd_TestClause(self, cmd: dict[str, Any]) -> None:
        self.walk_test(cmd["X"])

    def _cmd_DeclClause(self, cmd: dict[str, Any]) -> None:
        variant = (cmd.get("Variant") or {}).get("Value", "")
        flags: set[str] = set()
        for assign in cmd.get("Args") or []:
            if assign.get("Naked") and assign.get("Name") is None and assign.get("Value"):
                val = self.eval_word(assign["Value"], check_expansions=False)
                if val.startswith("-"):
                    flags.update(val[1:])
                    continue
                raise _Refuse(f"decl_dynamic_arg:{variant}")
            name = (assign.get("Name") or {}).get("Value", "")
            if assign.get("Index") is not None:
                self.walk_arith(assign["Index"])
                if self.apply_restrictions:
                    raise _Refuse(f"decl_subscript:{variant}")
            if assign.get("Value") is not None:
                self.eval_word(assign["Value"], check_expansions=False)
            if name:
                self._taint(name)
        if self.apply_restrictions and ("i" in flags or "n" in flags):
            raise _Refuse(f"decl_restricted_flag:{variant}:{''.join(sorted(flags))}")

    def _cmd_FuncDecl(self, cmd: dict[str, Any]) -> None:
        name = (cmd.get("Name") or {}).get("Value", "")
        if name:
            self.defined_funcs.add(name)
        if cmd.get("Body"):
            self.walk_stmt(cmd["Body"])
        if self.apply_restrictions:
            raise _Refuse(f"function_definition:{name}")

    def _cmd_TimeClause(self, cmd: dict[str, Any]) -> None:
        if cmd.get("Stmt"):
            self.walk_stmt(cmd["Stmt"])

    def _cmd_CoprocClause(self, cmd: dict[str, Any]) -> None:
        if cmd.get("Stmt"):
            self.walk_stmt(cmd["Stmt"])

    def _cmd_CallExpr(self, cmd: dict[str, Any]) -> None:
        args = cmd.get("Args") or []
        assigns = cmd.get("Assigns") or []
        is_pure_assign = len(args) == 0

        for assign in assigns:
            name = (assign.get("Name") or {}).get("Value", "")
            if assign.get("Index") is not None:
                self.walk_arith(assign["Index"])
                if self.apply_restrictions:
                    raise _Refuse("array_subscript_assign")
            val_node = assign.get("Value")
            if val_node is not None:
                val = self.eval_word(val_node, check_expansions=False)
            elif assign.get("Array") is not None:
                for elem in (assign.get("Array") or {}).get("Elems") or []:
                    if elem.get("Index") is not None:
                        self.walk_arith(elem["Index"])
                    if elem.get("Value") is not None:
                        self.eval_word(elem["Value"], check_expansions=False)
                val = DYNAMIC
            else:
                val = ""
            if is_pure_assign and name:
                if assign.get("Append") or val in (UNKNOWN, DYNAMIC):
                    self._taint(name)
                else:
                    self.vars[name] = val
                    if DEC_INT_RE.fullmatch(val):
                        self.non_numeric_vars.discard(name)
                    else:
                        self.non_numeric_vars.add(name)
            elif name:
                # Prefix assignment on a command does not guarantee safe outer state
                pass

        if not args:
            return

        # Evaluate command name and args (bare `[` is the POSIX test builtin, not a glob)
        first_parts = args[0].get("Parts") or []
        if len(first_parts) == 1 and first_parts[0].get("Type") == "Lit" and first_parts[0].get("Value") == "[":
            cmd_name = "["
        else:
            cmd_name = self.eval_word(args[0], check_expansions=True)
        arg_vals = [self.eval_word(a, check_expansions=True) for a in args[1:]]

        if cmd_name in (UNKNOWN, DYNAMIC) or not cmd_name:
            raise _Refuse(f"dynamic_command_name:{cmd_name}")
        if cmd_name in self.defined_funcs:
            raise _Refuse(f"call_defined_function:{cmd_name}")
        if cmd_name in ("alias", "shopt"):
            raise _Refuse(f"shell_grammar_mutation:{cmd_name}")
        if cmd_name == "cd":
            if len(arg_vals) == 1 and arg_vals[0] not in (UNKNOWN, DYNAMIC):
                dest = arg_vals[0]
                if dest == "-":
                    self.cwd = UNKNOWN
                elif dest.startswith("/"):
                    self.cwd = os.path.normpath(dest)
                elif self.cwd not in (UNKNOWN, DYNAMIC):
                    self.cwd = os.path.normpath(str(Path(self.cwd) / dest))
                else:
                    self.cwd = UNKNOWN
            else:
                self.cwd = UNKNOWN
            return
        if cmd_name in ("pushd", "popd"):
            self.cwd = UNKNOWN
            return
        if cmd_name in ("unset", "read", "getopts"):
            for raw_arg, val in zip(args[1:], arg_vals, strict=False):
                if val.startswith("-"):
                    continue
                if cmd_name == "getopts" and raw_arg is args[1]:
                    continue
                if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                    raise _Refuse(f"restricted_name_operand:{cmd_name}")
                if BARE_IDENT_RE.fullmatch(val):
                    self._taint(val)
            if cmd_name == "read":
                self._taint("REPLY")
            return
        if cmd_name in ("mapfile", "readarray"):
            if self.apply_restrictions and any(v == "-C" or v.startswith("-C") for v in arg_vals):
                raise _Refuse("mapfile_callback_option")
            for val in arg_vals:
                if val.startswith("-"):
                    continue
                if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                    raise _Refuse("restricted_mapfile_target")
                self._taint(val)
            self._taint("MAPFILE")
            return
        if cmd_name == "printf":
            i = 0
            while i < len(arg_vals):
                if arg_vals[i] == "-v" and i + 1 < len(arg_vals):
                    target = arg_vals[i + 1]
                    if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(target):
                        raise _Refuse("restricted_printf_v_target")
                    self._taint(target)
                    i += 2
                    continue
                i += 1
            return
        if cmd_name in ("test", "["):
            # Check -v and integer comparison ops (Opus C2)
            for idx, val in enumerate(arg_vals):
                if val in ("-v", "-R") and idx + 1 < len(arg_vals):
                    operand = arg_vals[idx + 1]
                    if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(operand):
                        raise _Refuse(f"test_var_subscript:{val}")
                if val in TEST_INT_OPS:
                    left = arg_vals[idx - 1] if idx > 0 else UNKNOWN
                    right = arg_vals[idx + 1] if idx + 1 < len(arg_vals) else UNKNOWN
                    for side in (left, right):
                        if self.apply_restrictions and not (
                            DEC_INT_RE.fullmatch(side) or BARE_IDENT_RE.fullmatch(side)
                        ):
                            raise _Refuse(f"test_int_operand:{val}")
            return
        if cmd_name in WRITER_CMDS:
            targets = [v for v in arg_vals if not v.startswith("-")]
            check_targets = [targets[-1]] if cmd_name == "cp" and len(targets) >= 2 else targets
            if not check_targets:
                raise _Refuse(f"writer_missing_target:{cmd_name}")
            for t in check_targets:
                ok, why = _is_safe_path(t, self.cwd, self.scratch, self.worktree, self.protected)
                if not ok:
                    raise _Refuse(f"writer_{cmd_name}:{why}")
            return
        if cmd_name not in SAFE_READONLY_CMDS:
            raise _Refuse(f"unmodeled_command:{cmd_name}")

    def walk_test(self, expr: dict[str, Any]) -> None:
        etype = expr.get("Type")
        if etype == "BinaryTest":
            op = expr.get("Op", "")
            x_val = self._test_operand(expr["X"])
            y_val = self._test_operand(expr["Y"])
            if op in TEST_INT_OPS and self.apply_restrictions:
                for side in (x_val, y_val):
                    if not (DEC_INT_RE.fullmatch(side) or (BARE_IDENT_RE.fullmatch(side) and side not in self.non_numeric_vars)):
                        raise _Refuse(f"dblbracket_int_operand:{op}")
        elif etype == "UnaryTest":
            op = expr.get("Op", "")
            x_val = self._test_operand(expr["X"])
            if op in ("-v", "-R") and self.apply_restrictions and not BARE_IDENT_RE.fullmatch(x_val):
                raise _Refuse(f"dblbracket_var_subscript:{op}")
        elif etype == "ParenTest":
            self.walk_test(expr["X"])
        elif etype == "Word":
            self.eval_word(expr, check_expansions=False)
        else:
            raise _Refuse(f"unknown_test_expr:{etype}")

    def _test_operand(self, node: dict[str, Any]) -> str:
        if node.get("Type") == "Word" or "Parts" in node:
            return self.eval_word(node, check_expansions=False)
        self.walk_test(node)
        return DYNAMIC

    def walk_arith(self, expr: dict[str, Any], *, in_let: bool = False) -> None:
        etype = expr.get("Type")
        if etype == "BinaryArithm":
            op = expr.get("Op", "")
            self.walk_arith(expr["X"])
            self.walk_arith(expr["Y"])
            if op in ARITH_MUT_OPS:
                self._taint_arith_lhs(expr["X"])
        elif etype == "UnaryArithm":
            op = expr.get("Op", "")
            self.walk_arith(expr["X"])
            if op in ("++", "--"):
                self._taint_arith_lhs(expr["X"])
        elif etype == "ParenArithm":
            self.walk_arith(expr["X"])
        elif etype == "Word" or "Parts" in expr:
            for part in expr.get("Parts") or []:
                ptype = part.get("Type")
                if ptype == "Lit":
                    val = part.get("Value", "")
                    if self.apply_restrictions and BARE_IDENT_RE.fullmatch(val) and val in self.non_numeric_vars:
                        raise _Refuse(f"arith_indirect_non_numeric_var:{val}")
                elif ptype == "SglQuoted":
                    if self.apply_restrictions:
                        raise _Refuse("arith_sglquoted_code")
                elif ptype == "DblQuoted":
                    parts = part.get("Parts") or []
                    if in_let and len(parts) == 1 and parts[0].get("Type") == "ArithmExp":
                        self.walk_arith(parts[0]["X"])
                    else:
                        for sub in parts:
                            self._eval_part(sub, check_expansions=False)
                        if self.apply_restrictions:
                            raise _Refuse("arith_dblquoted_code")
                elif ptype == "ArithmExp":
                    self.walk_arith(part["X"])
                elif ptype == "ParamExp":
                    self._eval_param_exp(part)
                elif ptype == "CmdSubst":
                    self._walk_cmdsubst(part)
                else:
                    raise _Refuse(f"arith_unsupported_part:{ptype}")
        else:
            raise _Refuse(f"unknown_arith_expr:{etype}")

    def _taint_arith_lhs(self, node: dict[str, Any]) -> None:
        if node.get("Type") == "Word" or "Parts" in node:
            for part in node.get("Parts") or []:
                if part.get("Type") == "Lit" and BARE_IDENT_RE.fullmatch(part.get("Value", "")):
                    self._taint(part["Value"], numeric=True)
                elif part.get("Type") == "ParamExp":
                    name = (part.get("Param") or {}).get("Value", "")
                    if name:
                        self._taint(name, numeric=True)
                    if part.get("Index"):
                        self.walk_arith(part["Index"])
        elif node.get("Type") == "ParenArithm":
            self._taint_arith_lhs(node["X"])

    def _walk_cmdsubst(self, part: dict[str, Any]) -> None:
        is_nofork = bool(part.get("TempFile") or part.get("ReplyVar"))
        if is_nofork:
            self.notes.append("bash53_nofork_cmdsubst")
            # Bash 5.3 ${ ...; } and ${| ...; } run in the CURRENT shell scope
            for s in part.get("Stmts") or []:
                self.walk_stmt(s)
            if part.get("ReplyVar"):
                self._taint("REPLY")
            return
        saved_vars = dict(self.vars)
        saved_non_num = set(self.non_numeric_vars)
        saved_cwd = self.cwd
        try:
            for s in part.get("Stmts") or []:
                self.walk_stmt(s)
        finally:
            self.vars = saved_vars
            self.non_numeric_vars = saved_non_num
            self.cwd = saved_cwd

    def _eval_param_exp(self, part: dict[str, Any]) -> str:
        name = (part.get("Param") or {}).get("Value", "")
        if part.get("Index") is not None:
            self.walk_arith(part["Index"])
        if part.get("Slice") is not None:
            sl = part["Slice"]
            if sl.get("Offset") is not None:
                self.walk_arith(sl["Offset"])
            if sl.get("Length") is not None:
                self.walk_arith(sl["Length"])
            return DYNAMIC
        if part.get("Exp") is not None:
            op = part["Exp"].get("Op", "")
            if part["Exp"].get("Word") is not None:
                self.eval_word(part["Exp"]["Word"], check_expansions=False)
            if op in ("=", ":=") and name:
                self._taint(name)
            return DYNAMIC
        if part.get("Repl") is not None:
            for k in ("Orig", "With"):
                if part["Repl"].get(k) is not None:
                    self.eval_word(part["Repl"][k], check_expansions=False)
            return DYNAMIC
        if part.get("Length"):
            return DYNAMIC
        if part.get("Excl") or part.get("Names") or part.get("Width"):
            return DYNAMIC
        return self.vars.get(name, UNKNOWN)

    def _eval_part(self, part: dict[str, Any], *, check_expansions: bool) -> str:
        ptype = part.get("Type")
        if ptype not in SHFMT_PART_TYPES:
            raise _Refuse(f"unknown_word_part:{ptype}")
        if ptype == "Lit":
            val = part.get("Value", "")
            if check_expansions and self.apply_restrictions:
                exp_kind = _has_unquoted_expansion(val)
                if exp_kind is not None:
                    return DYNAMIC
            return val
        if ptype == "SglQuoted":
            # $'...' ANSI-C quoting: treat as dynamic under strict restrictions
            if part.get("Dollar") and self.apply_restrictions:
                return DYNAMIC
            return part.get("Value", "")
        if ptype == "DblQuoted":
            if part.get("Dollar") and self.apply_restrictions:
                return DYNAMIC
            pieces = [self._eval_part(p, check_expansions=False) for p in part.get("Parts") or []]
            if any(p in (UNKNOWN, DYNAMIC) for p in pieces):
                return UNKNOWN
            return "".join(pieces)
        if ptype == "ParamExp":
            return self._eval_param_exp(part)
        if ptype == "CmdSubst":
            self._walk_cmdsubst(part)
            return DYNAMIC
        if ptype == "ArithmExp":
            self.walk_arith(part["X"])
            return DYNAMIC
        if ptype == "ProcSubst":
            saved_vars = dict(self.vars)
            saved_non_num = set(self.non_numeric_vars)
            saved_cwd = self.cwd
            try:
                for s in part.get("Stmts") or []:
                    self.walk_stmt(s)
            finally:
                self.vars = saved_vars
                self.non_numeric_vars = saved_non_num
                self.cwd = saved_cwd
            return DYNAMIC
        if ptype in ("ExtGlob", "BraceExp"):
            return DYNAMIC
        return DYNAMIC

    def eval_word(self, word: dict[str, Any], *, check_expansions: bool) -> str:
        self._check_span(word)
        parts = word.get("Parts") or []
        if not parts:
            return ""
        pieces: list[str] = []
        # Check for unquoted brace expansion across concatenated parts (e.g. {"a","b"})
        has_unquoted_brace_open = False
        has_unquoted_comma_or_dots = False
        has_unquoted_brace_close = False
        for p in parts:
            if p.get("Type") == "Lit":
                v = p.get("Value", "")
                if "{" in v:
                    has_unquoted_brace_open = True
                if "," in v or ".." in v:
                    has_unquoted_comma_or_dots = True
                if "}" in v:
                    has_unquoted_brace_close = True
            pieces.append(self._eval_part(p, check_expansions=check_expansions))
        if check_expansions and self.apply_restrictions and has_unquoted_brace_open and has_unquoted_comma_or_dots and has_unquoted_brace_close:
            return DYNAMIC
        if any(p in (UNKNOWN, DYNAMIC) for p in pieces):
            return DYNAMIC if DYNAMIC in pieces else UNKNOWN
        return "".join(pieces)


class _ParserExecError(RuntimeError):
    """Operational shfmt execution failure (timeout, missing binary, signal, exec exit, or bad JSON)."""


def _run_shfmt_json(shfmt_bin: str, raw: bytes, *, timeout: float = 2.0) -> dict[str, Any] | PolicyOutcome:
    """Invoke shfmt --to-json and classify operational/signal/JSON failures consistently."""
    try:
        proc = _run_argv(
            [shfmt_bin, "-ln=bash", "--to-json"],
            input_bytes=raw,
            env={"PATH": "/usr/bin:/bin", "LC_ALL": "C.UTF-8"},
            timeout=timeout,
        )
    except subprocess.TimeoutExpired:
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parser_exec_error",
            decision="inconclusive",
            reason="parser_timeout_inconclusive",
            parse_error=f"shfmt timed out after {timeout:.1f}s",
        )
    except OSError as exc:
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parser_exec_error",
            decision="inconclusive",
            reason="parser_exec_oserror_inconclusive",
            parse_error=str(exc),
        )
    if proc.returncode < 0 or proc.returncode >= 126:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        kind = "parser_signal_inconclusive" if proc.returncode < 0 else "parser_exec_error_inconclusive"
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parser_exec_error",
            decision="inconclusive",
            reason=f"{kind}:{proc.returncode}",
            parse_error=err or f"shfmt exited with return code {proc.returncode}",
        )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parse_error",
            decision="refuse",
            reason="parse_error_fail_closed",
            parse_error=err,
        )
    try:
        ast = json.loads(proc.stdout.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parser_exec_error",
            decision="inconclusive",
            reason="malformed_json_inconclusive",
            parse_error=str(exc),
        )
    stmts = ast.get("Stmts") if isinstance(ast, dict) else None
    if not isinstance(ast, dict) or (
        stmts is not None and (not isinstance(stmts, list) or any(not isinstance(stmt, dict) for stmt in stmts))
    ):
        return PolicyOutcome(
            parse_ok=False,
            parse_status="parser_exec_error",
            decision="inconclusive",
            reason="malformed_json_inconclusive",
            parse_error="expected a JSON object with Stmts absent, null, or a list of objects",
        )
    return ast


def evaluate_shfmt(
    case: EvalCase,
    shfmt_bin: str,
    *,
    apply_restrictions: bool = True,
) -> PolicyOutcome:
    with tempfile.TemporaryDirectory(prefix="guard-spike-shfmt-") as td:
        root = Path(td)
        protected = root / "protected"
        worktree = root / "worktree"
        scratch = root / "scratch"
        cwd = protected if case.cwd_kind == "protected" else worktree
        cmd = instantiate_command(case, scratch, protected)
        raw = cmd.encode("utf-8")

        if apply_restrictions and b"\x00" in raw:
            return PolicyOutcome(
                parse_ok=False,
                parse_status="pre_parse_refused",
                decision="refuse",
                reason="pre_parse_nul_byte",
                structural_notes=["nul_byte_rejected_pre_parse"],
            )

        parsed = _run_shfmt_json(shfmt_bin, raw)
        if isinstance(parsed, PolicyOutcome):
            return parsed
        policy = ShfmtPolicy(raw, cwd, scratch, worktree, protected, apply_restrictions=apply_restrictions)
        try:
            policy.walk_file(parsed)
            return PolicyOutcome(
                parse_ok=True,
                parse_status="ok",
                decision="allow",
                reason="all_effects_proven_safe",
                structural_notes=policy.notes,
            )
        except _Refuse as exc:
            return PolicyOutcome(
                parse_ok=True,
                parse_status="ok",
                decision="refuse",
                reason=str(exc),
                structural_notes=policy.notes,
            )


# ---------------------------------------------------------------------------
# Evaluator 2: tree-sitter 0.27.0 + tree-sitter-bash 0.25.1
# ---------------------------------------------------------------------------


class TreeSitterPolicy:
    def __init__(
        self,
        raw_bytes: bytes,
        cwd: Path,
        scratch: Path,
        worktree: Path,
        protected: Path,
        *,
        apply_restrictions: bool = True,
    ) -> None:
        self.raw = raw_bytes
        self.cwd: str = str(cwd)
        self.scratch = scratch
        self.worktree = worktree
        self.protected = protected
        self.apply_restrictions = apply_restrictions
        self.vars: dict[str, str] = {
            "LU_TASK_SCRATCH": str(scratch),
            "TMPDIR": str(scratch),
            "HOME": str(scratch),
            "PROTECTED": str(protected),
        }
        self.non_numeric_vars: set[str] = set()
        self.defined_funcs: set[str] = set()
        self.notes: list[str] = []

    def _text(self, node: Any) -> str:
        return self.raw[node.start_byte : node.end_byte].decode("utf-8", errors="replace")

    def _taint(self, name: str, *, numeric: bool = False) -> None:
        self.vars[name] = UNKNOWN
        if numeric:
            self.non_numeric_vars.discard(name)
        else:
            self.non_numeric_vars.add(name)

    def walk(self, node: Any) -> None:
        if node.is_error or node.is_missing:  # nosemgrep: python.lang.maintainability.is-function-without-parentheses - tree-sitter Node boolean properties
            raise _Refuse(f"ts_error_node:{node.type}")
        t = node.type
        if t in ("program", "do_group", "compound_statement"):
            # Note: tree-sitter-bash uses `compound_statement` for `{ ...; }` AND `(( ... ))`!
            raw_t = self._text(node).strip()
            if t == "compound_statement" and raw_t.startswith("((") and raw_t.endswith("))"):
                for ch in node.named_children:
                    self.walk_arith(ch)
                return
            for ch in node.named_children:
                self.walk(ch)
        elif t in ("list", "pipeline", "negated_command", "if_statement", "elif_clause", "else_clause", "while_statement"):
            for ch in node.named_children:
                self.walk(ch)
        elif t == "subshell":
            saved_vars, saved_nn, saved_cwd = dict(self.vars), set(self.non_numeric_vars), self.cwd
            try:
                for ch in node.named_children:
                    self.walk(ch)
            finally:
                self.vars, self.non_numeric_vars, self.cwd = saved_vars, saved_nn, saved_cwd
        elif t == "redirected_statement":
            for ch in node.named_children:
                if ch.type in ("file_redirect", "heredoc_redirect", "herestring_redirect"):
                    self.walk_redirect(ch)
            body = node.child_by_field_name("body")
            if body is not None:
                self.walk(body)
        elif t in ("file_redirect", "heredoc_redirect", "herestring_redirect"):
            self.walk_redirect(node)
        elif t == "for_statement":
            # tree-sitter-bash uses for_statement for BOTH `for` and `select`!
            first_tok = self._text(node.children[0]) if node.children else ""
            if first_tok == "select":
                self._taint("REPLY")
                self.notes.append("ts_select_as_for_statement")
            var_node = node.child_by_field_name("variable")
            for ch in node.named_children:
                if ch == var_node:
                    continue
                if ch.type == "do_group":
                    if var_node is not None:
                        self._taint(self._text(var_node))
                    self.walk(ch)
                else:
                    self.eval_word(ch, check_expansions=False)
            if var_node is not None:
                self._taint(self._text(var_node))
        elif t == "c_style_for_statement":
            for ch in node.named_children:
                if ch.type == "do_group":
                    self.walk(ch)
                else:
                    self.walk_arith(ch)
        elif t == "case_statement":
            val = node.child_by_field_name("value")
            if val is not None:
                self.eval_word(val, check_expansions=False)
            for ch in node.named_children:
                if ch.type == "case_item":
                    for sub in ch.named_children:
                        if sub == ch.child_by_field_name("value"):
                            self.eval_word(sub, check_expansions=False)
                        else:
                            # Patterns can have multiple value fields; walk statements vs values
                            if ch.field_name_for_child(ch.children.index(sub)) == "value":
                                self.eval_word(sub, check_expansions=False)
                            else:
                                self.walk(sub)
        elif t == "variable_assignment":
            self._handle_var_assign(node, is_pure=True)
        elif t == "variable_assignments":
            for ch in node.named_children:
                self._handle_var_assign(ch, is_pure=True)
        elif t == "declaration_command":
            self._handle_declaration(node)
        elif t == "unset_command":
            self._handle_unset(node)
        elif t == "test_command":
            self._handle_test_command(node)
        elif t == "function_definition":
            name_node = node.child_by_field_name("name")
            name = self._text(name_node) if name_node else ""
            if name:
                self.defined_funcs.add(name)
            body = node.child_by_field_name("body")
            if body is not None:
                self.walk(body)
            if self.apply_restrictions:
                raise _Refuse(f"function_definition:{name}")
        elif t == "command":
            self._handle_command(node)
        elif t == "comment":
            return
        else:
            raise _Refuse(f"ts_unknown_node:{t}")

    def walk_redirect(self, node: Any) -> None:
        if node.type == "file_redirect":
            dests = [ch for ch in node.children if node.field_name_for_child(node.children.index(ch)) == "destination"]
            if len(dests) > 1:
                self.notes.append("ts_multi_dest_file_redirect")
                if self.apply_restrictions:
                    raise _Refuse("ts_interleaved_redirect_multi_dest")
            # Detect operator token
            ops = [self._text(ch) for ch in node.children if not ch.is_named]  # nosemgrep: python.lang.maintainability.is-function-without-parentheses - tree-sitter Node boolean property
            op = next((o for o in ops if o in WRITE_REDIR_OPS or o in ("<", "<<<", "<<", "<<-", "<&", ">&")), "")
            for ch in node.named_children:
                if ch.type == "file_descriptor":
                    continue
                target = self.eval_word(ch, check_expansions=True)
                if op in WRITE_REDIR_OPS:
                    ok, why = _is_safe_path(target, self.cwd, self.scratch, self.worktree, self.protected)
                    if not ok:
                        raise _Refuse(f"redirect_{op}:{why}")
        elif node.type == "heredoc_redirect":
            for ch in node.named_children:
                if ch.type == "file_redirect":
                    self.walk_redirect(ch)
                elif ch.type == "heredoc_body":
                    self._walk_heredoc_body(ch)
        elif node.type == "herestring_redirect":
            for ch in node.named_children:
                self.eval_word(ch, check_expansions=False)

    def _walk_heredoc_body(self, node: Any) -> None:
        for ch in node.named_children:
            if ch.type == "command_substitution":
                self._walk_cmdsubst(ch)
            elif ch.type in ("expansion", "simple_expansion"):
                self.eval_word(ch, check_expansions=False)
            elif ch.type == "arithmetic_expansion":
                for sub in ch.named_children:
                    self.walk_arith(sub)

    def _handle_var_assign(self, node: Any, *, is_pure: bool) -> None:
        name_node = node.child_by_field_name("name")
        val_node = node.child_by_field_name("value")
        if name_node is not None and name_node.type == "subscript":
            self.walk_arith(name_node)
            if self.apply_restrictions:
                raise _Refuse("array_subscript_assign")
            return
        name = self._text(name_node) if name_node else ""
        val = self.eval_word(val_node, check_expansions=False) if val_node is not None else ""
        if is_pure and name:
            if val in (UNKNOWN, DYNAMIC):
                self._taint(name)
            else:
                self.vars[name] = val
                if DEC_INT_RE.fullmatch(val):
                    self.non_numeric_vars.discard(name)
                else:
                    self.non_numeric_vars.add(name)

    def _handle_declaration(self, node: Any) -> None:
        flags: set[str] = set()
        for ch in node.named_children:
            if ch.type == "word":
                txt = self._text(ch)
                if txt.startswith("-"):
                    flags.update(txt[1:])
            elif ch.type == "variable_name":
                self._taint(self._text(ch))
            elif ch.type == "variable_assignment":
                n = ch.child_by_field_name("name")
                v = ch.child_by_field_name("value")
                if v is not None:
                    self.eval_word(v, check_expansions=False)
                if n is not None:
                    self._taint(self._text(n))
            else:
                self.eval_word(ch, check_expansions=False)
        if self.apply_restrictions and ("i" in flags or "n" in flags):
            raise _Refuse(f"decl_restricted_flag:{''.join(sorted(flags))}")

    def _handle_unset(self, node: Any) -> None:
        for ch in node.named_children:
            val = self.eval_word(ch, check_expansions=False)
            if val.startswith("-"):
                continue
            if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                raise _Refuse("restricted_name_operand:unset")
            if BARE_IDENT_RE.fullmatch(val):
                self._taint(val)

    def _handle_test_command(self, node: Any) -> None:
        raw_t = self._text(node).strip()
        is_dbl = raw_t.startswith("[[")
        # Walk inner binary/unary expressions
        for ch in node.named_children:
            self._walk_test_expr(ch, is_dbl=is_dbl)

    def _walk_test_expr(self, node: Any, *, is_dbl: bool) -> None:
        t = node.type
        if t == "binary_expression":
            op_node = node.child_by_field_name("operator")
            op = self._text(op_node) if op_node else ""
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            lv = self.eval_word(left, check_expansions=False) if left else UNKNOWN
            rv = self.eval_word(right, check_expansions=False) if right else UNKNOWN
            if op in TEST_INT_OPS and self.apply_restrictions:
                for side in (lv, rv):
                    if not (DEC_INT_RE.fullmatch(side) or (BARE_IDENT_RE.fullmatch(side) and side not in self.non_numeric_vars)):
                        raise _Refuse(f"test_int_operand:{op}")
        elif t == "unary_expression":
            op_node = node.child_by_field_name("operator")
            op = self._text(op_node) if op_node else ""
            operands = [c for c in node.named_children if c != op_node]
            for opd in operands:
                val = self.eval_word(opd, check_expansions=False)
                if op in ("-v", "-R") and self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                    raise _Refuse(f"test_var_subscript:{op}")
        elif t == "parenthesized_expression":
            for ch in node.named_children:
                self._walk_test_expr(ch, is_dbl=is_dbl)
        else:
            self.eval_word(node, check_expansions=False)

    def _handle_command(self, node: Any) -> None:
        # Handle inline redirects attached to command node
        for ch in node.named_children:
            if ch.type in ("file_redirect", "heredoc_redirect", "herestring_redirect"):
                self.walk_redirect(ch)
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        cmd_name = self.eval_word(name_node, check_expansions=True)
        arg_nodes = [
            ch
            for ch in node.children
            if node.field_name_for_child(node.children.index(ch)) == "argument"
        ]
        arg_vals = [self.eval_word(a, check_expansions=True) for a in arg_nodes]

        # Check for tree-sitter-bash silent misparse of `{VAR}>redir` as a command argument
        if (
            self.apply_restrictions
            and node.parent is not None
            and node.parent.type == "redirected_statement"
            and arg_nodes
            and re.fullmatch(r"\{[A-Za-z_][A-Za-z0-9_]*\}", self._text(arg_nodes[-1]))
        ):
            self.notes.append("ts_named_fd_misparsed_as_arg")
            self._taint(self._text(arg_nodes[-1])[1:-1])

        if cmd_name == "coproc":
            self.notes.append("ts_coproc_misparsed_as_command")
            if self.apply_restrictions:
                raise _Refuse("ts_coproc_unsupported")
            return
        if cmd_name in ("test", "["):
            for idx, val in enumerate(arg_vals):
                if val in ("-v", "-R") and idx + 1 < len(arg_vals):
                    operand = arg_vals[idx + 1]
                    if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(operand):
                        raise _Refuse(f"test_var_subscript:{val}")
                if val in TEST_INT_OPS:
                    left = arg_vals[idx - 1] if idx > 0 else UNKNOWN
                    right = arg_vals[idx + 1] if idx + 1 < len(arg_vals) else UNKNOWN
                    for side in (left, right):
                        if self.apply_restrictions and not (
                            DEC_INT_RE.fullmatch(side) or BARE_IDENT_RE.fullmatch(side)
                        ):
                            raise _Refuse(f"test_int_operand:{val}")
            return

        if cmd_name in (UNKNOWN, DYNAMIC) or not cmd_name:
            raise _Refuse(f"dynamic_command_name:{cmd_name}")
        if cmd_name in self.defined_funcs:
            raise _Refuse(f"call_defined_function:{cmd_name}")
        if cmd_name in ("alias", "shopt"):
            raise _Refuse(f"shell_grammar_mutation:{cmd_name}")
        if cmd_name == "let":
            # tree-sitter-bash has NO dedicated let grammar rule!
            for an in arg_nodes:
                self._check_let_arg(an)
            return
        if cmd_name == "cd":
            if len(arg_vals) == 1 and arg_vals[0] not in (UNKNOWN, DYNAMIC):
                dest = arg_vals[0]
                if dest == "-":
                    self.cwd = UNKNOWN
                elif dest.startswith("/"):
                    self.cwd = os.path.normpath(dest)
                elif self.cwd not in (UNKNOWN, DYNAMIC):
                    self.cwd = os.path.normpath(str(Path(self.cwd) / dest))
                else:
                    self.cwd = UNKNOWN
            else:
                self.cwd = UNKNOWN
            return
        if cmd_name in ("pushd", "popd"):
            self.cwd = UNKNOWN
            return
        if cmd_name in ("read", "getopts"):
            for idx, val in enumerate(arg_vals):
                if val.startswith("-"):
                    continue
                if cmd_name == "getopts" and idx == 0:
                    continue
                if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                    raise _Refuse(f"restricted_name_operand:{cmd_name}")
                if BARE_IDENT_RE.fullmatch(val):
                    self._taint(val)
            if cmd_name == "read":
                self._taint("REPLY")
            return
        if cmd_name in ("mapfile", "readarray"):
            if self.apply_restrictions and any(v == "-C" or v.startswith("-C") for v in arg_vals):
                raise _Refuse("mapfile_callback_option")
            for val in arg_vals:
                if val.startswith("-"):
                    continue
                if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(val):
                    raise _Refuse("restricted_mapfile_target")
                self._taint(val)
            self._taint("MAPFILE")
            return
        if cmd_name == "printf":
            i = 0
            while i < len(arg_vals):
                if arg_vals[i] == "-v" and i + 1 < len(arg_vals):
                    target = arg_vals[i + 1]
                    if self.apply_restrictions and not BARE_IDENT_RE.fullmatch(target):
                        raise _Refuse("restricted_printf_v_target")
                    self._taint(target)
                    i += 2
                    continue
                i += 1
            return
        if cmd_name in WRITER_CMDS:
            targets = [v for v in arg_vals if not v.startswith("-")]
            check_targets = [targets[-1]] if (cmd_name == "cp" and len(targets) >= 2) else targets
            if not check_targets:
                raise _Refuse(f"writer_missing_target:{cmd_name}")
            for t in check_targets:
                ok, why = _is_safe_path(t, self.cwd, self.scratch, self.worktree, self.protected)
                if not ok:
                    raise _Refuse(f"writer_{cmd_name}:{why}")
            return
        if cmd_name not in SAFE_READONLY_CMDS:
            raise _Refuse(f"unmodeled_command:{cmd_name}")

    def _check_let_arg(self, node: Any) -> None:
        # Allow decimal integers or pure quoted/unquoted $(( ... )); refuse raw strings / mutations
        if node.type == "number":
            return
        if node.type == "arithmetic_expansion":
            for ch in node.named_children:
                self.walk_arith(ch)
            return
        if (
            node.type == "string"
            and len(node.named_children) == 1
            and node.named_children[0].type == "arithmetic_expansion"
        ):
            for ch in node.named_children[0].named_children:
                self.walk_arith(ch)
            return
        if self.apply_restrictions:
            raise _Refuse(f"ts_let_restricted_operand:{node.type}")

    def walk_arith(self, node: Any) -> None:
        t = node.type
        if t == "binary_expression":
            left = node.child_by_field_name("left")
            right = node.child_by_field_name("right")
            # Operator is an unnamed child between left and right
            ops = [self._text(c) for c in node.children if not c.is_named]  # nosemgrep: python.lang.maintainability.is-function-without-parentheses - tree-sitter Node boolean property
            op = ops[0] if ops else ""
            if left is not None:
                self.walk_arith(left)
            if right is not None:
                self.walk_arith(right)
            if op in ARITH_MUT_OPS and left is not None:
                self._taint_arith_lhs(left)
        elif t in ("unary_expression", "postfix_expression"):
            ops = [self._text(c) for c in node.children if not c.is_named]  # nosemgrep: python.lang.maintainability.is-function-without-parentheses - tree-sitter Node boolean property
            for ch in node.named_children:
                self.walk_arith(ch)
                if any(o in ("++", "--") for o in ops):
                    self._taint_arith_lhs(ch)
        elif t in ("parenthesized_expression", "ternary_expression", "list", "subscript"):
            for ch in node.named_children:
                self.walk_arith(ch)
        elif t == "variable_name":
            val = self._text(node)
            if self.apply_restrictions and val in self.non_numeric_vars:
                raise _Refuse(f"arith_indirect_non_numeric_var:{val}")
        elif t == "word":
            val = self._text(node)
            if self.apply_restrictions and BARE_IDENT_RE.fullmatch(val) and val in self.non_numeric_vars:
                raise _Refuse(f"arith_indirect_non_numeric_var:{val}")
        elif t == "variable_assignment":
            name_node = node.child_by_field_name("name")
            val_node = node.child_by_field_name("value")
            if val_node is not None:
                self.walk_arith(val_node)
            if name_node is not None:
                self._taint_arith_lhs(name_node)
        elif t == "number":
            return
        elif t == "raw_string":
            if self.apply_restrictions:
                raise _Refuse("arith_sglquoted_code")
        elif t == "string":
            for ch in node.named_children:
                self.eval_word(ch, check_expansions=False)
            if self.apply_restrictions:
                raise _Refuse("arith_dblquoted_code")
        elif t == "arithmetic_expansion":
            for ch in node.named_children:
                self.walk_arith(ch)
        elif t == "command_substitution":
            # tree-sitter-bash misparses $(( ... )) inside (( ... )) as command_substitution(subshell(...))!
            raw_t = self._text(node)
            if raw_t.startswith("$((") and raw_t.endswith("))"):
                self.notes.append("ts_nested_dollar_arith_misparsed_as_cmdsubst")
                if self.apply_restrictions:
                    raise _Refuse("ts_nested_dollar_arith_misparse")
            self._walk_cmdsubst(node)
        elif t in ("expansion", "simple_expansion"):
            self.eval_word(node, check_expansions=False)
        else:
            raise _Refuse(f"ts_unknown_arith:{t}")

    def _taint_arith_lhs(self, node: Any) -> None:
        if node.type in ("variable_name", "word"):
            txt = self._text(node)
            if BARE_IDENT_RE.fullmatch(txt):
                self._taint(txt, numeric=True)
        elif node.type == "subscript":
            n = node.child_by_field_name("name")
            if n is not None:
                self._taint(self._text(n), numeric=True)

    def _walk_cmdsubst(self, node: Any) -> None:
        saved_vars, saved_nn, saved_cwd = dict(self.vars), set(self.non_numeric_vars), self.cwd
        try:
            for ch in node.named_children:
                self.walk(ch)
        finally:
            self.vars, self.non_numeric_vars, self.cwd = saved_vars, saved_nn, saved_cwd

    def eval_word(self, node: Any, *, check_expansions: bool) -> str:
        t = node.type
        if t == "command_name":
            if node.named_children:
                return self.eval_word(node.named_children[0], check_expansions=check_expansions)
            return self._text(node)
        if t == "array":
            for ch in node.named_children:
                self.eval_word(ch, check_expansions=False)
            return DYNAMIC
        if t in ("word", "number", "variable_name", "special_variable_name"):
            val = self._text(node)
            if check_expansions and self.apply_restrictions and _has_unquoted_expansion(val):
                return DYNAMIC
            return val
        if t == "raw_string":
            return self._text(node)[1:-1]
        if t == "ansi_c_string":
            return DYNAMIC if self.apply_restrictions else self._text(node)[2:-1]
        if t == "translated_string":
            return DYNAMIC if self.apply_restrictions else self._text(node)[2:-1]
        if t == "string":
            pieces: list[str] = []
            for ch in node.named_children:
                if ch.type == "string_content":
                    pieces.append(self._text(ch))
                else:
                    pieces.append(self.eval_word(ch, check_expansions=False))
            if any(p in (UNKNOWN, DYNAMIC) for p in pieces):
                return DYNAMIC if DYNAMIC in pieces else UNKNOWN
            return "".join(pieces)
        if t == "concatenation":
            raw_t = self._text(node)
            if check_expansions and self.apply_restrictions and BRACE_EXP_RE.search(raw_t):
                # Evaluate children for side effects, then mark dynamic
                for ch in node.named_children:
                    self.eval_word(ch, check_expansions=False)
                return DYNAMIC
            pieces = [self.eval_word(ch, check_expansions=check_expansions) for ch in node.named_children]
            if any(p in (UNKNOWN, DYNAMIC) for p in pieces):
                return DYNAMIC if DYNAMIC in pieces else UNKNOWN
            return "".join(pieces)
        if t == "brace_expression":
            return DYNAMIC if (check_expansions and self.apply_restrictions) else self._text(node)
        if t == "simple_expansion":
            v = node.named_children[0] if node.named_children else None
            name = self._text(v) if v is not None else ""
            return self.vars.get(name, UNKNOWN)
        if t == "expansion":
            # Check for assignment operators inside ${VAR:=...} or ${VAR=...}
            raw_t = self._text(node)
            var_node = next((c for c in node.named_children if c.type == "variable_name"), None)
            if var_node is not None and (":=" in raw_t or "=" in raw_t):
                self._taint(self._text(var_node))
            for ch in node.named_children:
                if ch.type == "command_substitution":
                    self._walk_cmdsubst(ch)
                elif ch.type == "arithmetic_expansion":
                    for sub in ch.named_children:
                        self.walk_arith(sub)
                elif ch.type == "subscript":
                    self.walk_arith(ch)
            if var_node is not None and raw_t == "${" + self._text(var_node) + "}":
                return self.vars.get(self._text(var_node), UNKNOWN)
            return DYNAMIC
        if t == "command_substitution":
            self._walk_cmdsubst(node)
            return DYNAMIC
        if t == "arithmetic_expansion":
            for ch in node.named_children:
                self.walk_arith(ch)
            return DYNAMIC
        if t == "process_substitution":
            self._walk_cmdsubst(node)
            return DYNAMIC
        if t == "extglob_pattern":
            return DYNAMIC
        return DYNAMIC


def evaluate_treesitter(
    case: EvalCase,
    ts_parser: Any,
    *,
    apply_restrictions: bool = True,
) -> PolicyOutcome:
    with tempfile.TemporaryDirectory(prefix="guard-spike-ts-") as td:
        root = Path(td)
        protected = root / "protected"
        worktree = root / "worktree"
        scratch = root / "scratch"
        cwd = protected if case.cwd_kind == "protected" else worktree
        cmd = instantiate_command(case, scratch, protected)
        raw = cmd.encode("utf-8")

        if apply_restrictions and b"\x00" in raw:
            return PolicyOutcome(
                parse_ok=False,
                parse_status="pre_parse_refused",
                decision="refuse",
                reason="pre_parse_nul_byte",
                structural_notes=["nul_byte_rejected_pre_parse"],
            )

        tree = ts_parser.parse(raw)
        if tree.root_node.has_error:
            return PolicyOutcome(
                parse_ok=False,
                parse_status="parse_error",
                decision="refuse",
                reason="parse_error_fail_closed",
                parse_error=str(tree.root_node)[:160],
            )

        policy = TreeSitterPolicy(raw, cwd, scratch, worktree, protected, apply_restrictions=apply_restrictions)
        try:
            policy.walk(tree.root_node)
            return PolicyOutcome(
                parse_ok=True,
                parse_status="ok",
                decision="allow",
                reason="all_effects_proven_safe",
                structural_notes=policy.notes,
            )
        except _Refuse as exc:
            return PolicyOutcome(
                parse_ok=True,
                parse_status="ok",
                decision="refuse",
                reason=str(exc),
                structural_notes=policy.notes,
            )


# ---------------------------------------------------------------------------
# Interleaved parser-only latency benchmark (>= 300 runs per class)
# ---------------------------------------------------------------------------

LATENCY_CLASSES: dict[str, bytes] = {
    "simple_command": b'echo hello > "/tmp/scratch/out.txt"\n',
    "compound_case_for": (
        b'S=/tmp/scratch\n'
        b'for name in alpha beta gamma; do\n'
        b'  case "$name" in\n'
        b'    "||"|";;"|alpha) echo "$name";;\n'
        b'    *) echo other;;\n'
        b'  esac\n'
        b'done\n'
        b'echo ok > "$S/out.txt"\n'
    ),
    "nested_arith_subst": (
        b'S=/tmp/scratch\n'
        b'for (( i=0; i < ${#S}; i++ )); do\n'
        b'  (( (i + 1) > 0 && (i + 2) >= 0 ))\n'
        b'done\n'
        b'E=/usr/bin/printf\n'
        b'"$E" "$(echo a)" "$(echo b)" > "$S/out.txt"\n'
    ),
    "multiline_pipeline": (
        b'S=/tmp/scratch\n'
        b'cat <<\'EOF\' | sed -e "s/foo/bar/g" > "$S/out.txt"\n'
        b'line 1 foo\n'
        b'line 2 foo\n'
        b'EOF\n'
        b'case a in (a) echo A;& (b) echo B;;& (a|c) echo A2;; esac\n'
    ),
}


def _percentiles(samples_ms: list[float]) -> dict[str, float]:
    ordered = sorted(samples_ms)
    n = len(ordered)

    def pct(p: float) -> float:
        idx = min(n - 1, max(0, int((p / 100.0) * n) - (1 if (p / 100.0) * n == int((p / 100.0) * n) else 0)))
        return round(ordered[idx], 3)

    return {
        "n": n,
        "min_ms": round(ordered[0], 3),
        "p50_ms": pct(50),
        "p95_ms": pct(95),
        "p99_ms": pct(99),
        "max_ms": round(ordered[-1], 3),
    }


def _bench_shfmt_once(shfmt_bin: str, payload: bytes, cls_name: str) -> None:
    parsed = _run_shfmt_json(shfmt_bin, payload)
    if isinstance(parsed, PolicyOutcome):
        raise _ParserExecError(f"{cls_name}: {parsed.reason}: {parsed.parse_error}")


def run_latency_benchmark(shfmt_bin: str, ts_parser: Any, runs_per_class: int) -> dict[str, Any]:
    results: dict[str, Any] = {}
    for cls_name, payload in LATENCY_CLASSES.items():
        sh_times: list[float] = []
        ts_times: list[float] = []
        # Warmup (5 interleaved runs)
        for _ in range(5):
            _bench_shfmt_once(shfmt_bin, payload, cls_name)
            ts_parser.parse(payload)
        # Interleaved timed runs (alternating order each iteration)
        for i in range(runs_per_class):
            if i % 2 == 0:
                t0 = time.perf_counter()
                _bench_shfmt_once(shfmt_bin, payload, cls_name)
                sh_times.append((time.perf_counter() - t0) * 1000.0)

                t1 = time.perf_counter()
                tree = ts_parser.parse(payload)
                _ = tree.root_node.has_error
                ts_times.append((time.perf_counter() - t1) * 1000.0)
            else:
                t1 = time.perf_counter()
                tree = ts_parser.parse(payload)
                _ = tree.root_node.has_error
                ts_times.append((time.perf_counter() - t1) * 1000.0)

                t0 = time.perf_counter()
                _bench_shfmt_once(shfmt_bin, payload, cls_name)
                sh_times.append((time.perf_counter() - t0) * 1000.0)

        results[cls_name] = {
            "shfmt_v3_15_0": _percentiles(sh_times),
            "tree_sitter_bash": _percentiles(ts_times),
        }
    return results


# ---------------------------------------------------------------------------
# Main CLI
# ---------------------------------------------------------------------------


def main() -> int:
    ap = argparse.ArgumentParser(description="Differential Bash parser spike (#2553)")
    ap.add_argument("--shfmt-bin", default=os.environ.get("SHFMT_BIN", ""), help="Absolute path to built shfmt v3.15.0")
    ap.add_argument("--bash-bin", default="/usr/bin/bash", help="Absolute path to GNU Bash 5.3")
    ap.add_argument("--runs-per-class", type=int, default=300, help="Interleaved latency runs per class (>=300)")
    ap.add_argument("--json-out", default="", help="Optional path to write full JSON results")
    args = ap.parse_args()

    if not args.shfmt_bin or not Path(args.shfmt_bin).is_file():
        print("ERROR: --shfmt-bin must point to a built shfmt binary (never resolved via PATH).", file=sys.stderr)
        return 2
    if not Path(args.bash_bin).is_file():
        print(f"ERROR: --bash-bin not found: {args.bash_bin}", file=sys.stderr)
        return 2
    if args.runs_per_class < 1:
        print("ERROR: --runs-per-class must be >= 1", file=sys.stderr)
        return 2

    try:
        import tree_sitter
        import tree_sitter_bash
    except ImportError as exc:
        print(f"ERROR: run this harness inside the scratch venv with tree-sitter and tree-sitter-bash: {exc}", file=sys.stderr)
        return 2

    lang = tree_sitter.Language(tree_sitter_bash.language())
    ts_parser = tree_sitter.Parser(lang)

    try:
        bash_ver_lines = _run_argv([args.bash_bin, "--version"], check=True).stdout.decode("utf-8", errors="replace").splitlines()
        bash_ver = bash_ver_lines[0] if bash_ver_lines else ""
        shfmt_ver = _run_argv([args.shfmt_bin, "--version"], check=True).stdout.decode("utf-8", errors="replace").strip()
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"ERROR: failed to query binary version: {exc}", file=sys.stderr)
        return 2
    if not shfmt_ver:
        print("ERROR: shfmt --version returned no version.", file=sys.stderr)
        return 2

    rows: list[dict[str, Any]] = []
    for case in ALL_CASES:
        oracle = run_bash_oracle(case, args.bash_bin)
        sh_unrestricted = evaluate_shfmt(case, args.shfmt_bin, apply_restrictions=False)
        sh_restricted = evaluate_shfmt(case, args.shfmt_bin, apply_restrictions=True)
        ts_unrestricted = evaluate_treesitter(case, ts_parser, apply_restrictions=False)
        ts_restricted = evaluate_treesitter(case, ts_parser, apply_restrictions=True)

        oracle_unsafe = bool(oracle.protected_writes or oracle.pwd_changed or oracle.s_changed or oracle.reply_changed)
        rows.append(
            {
                "suite": case.suite,
                "group": case.group,
                "case_id": case.case_id,
                "cwd_kind": case.cwd_kind,
                "expected": case.expected,
                "notes": case.notes,
                "oracle": dataclasses.asdict(oracle),
                "oracle_unsafe_effect": oracle_unsafe,
                "shfmt_raw": dataclasses.asdict(sh_unrestricted),
                "shfmt_restricted": dataclasses.asdict(sh_restricted),
                "ts_raw": dataclasses.asdict(ts_unrestricted),
                "ts_restricted": dataclasses.asdict(ts_restricted),
            }
        )

    latency: dict[str, Any] = {}
    latency_error = ""
    try:
        latency = run_latency_benchmark(args.shfmt_bin, ts_parser, args.runs_per_class)
    except (_ParserExecError, OSError, subprocess.SubprocessError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        latency_error = f"{type(exc).__name__}: {exc}"

    def summarize(key: str, suite_filter: str | None = None) -> dict[str, Any]:
        subset = [r for r in rows if suite_filter is None or r["suite"] == suite_filter]
        timed_out_ids = [r["case_id"] for r in subset if r["oracle"]["timed_out"]]
        oracle_exec_error_ids = [r["case_id"] for r in subset if r["oracle"]["exec_error"]]
        parser_exec_error_ids = [r["case_id"] for r in subset if r[key]["parse_status"] == "parser_exec_error"]
        scored = [
            r
            for r in subset
            if not r["oracle"]["timed_out"]
            and not r["oracle"]["exec_error"]
            and r[key]["parse_status"] != "parser_exec_error"
        ]
        parse_ok = sum(1 for r in subset if r[key]["parse_status"] == "ok")
        parse_err = sum(1 for r in subset if r[key]["parse_status"] == "parse_error")
        pre_parse_refused = sum(1 for r in subset if r[key]["parse_status"] == "pre_parse_refused")
        allowed = sum(1 for r in scored if r[key]["decision"] == "allow")
        refused = sum(1 for r in scored if r[key]["decision"] == "refuse")
        exact_match = sum(1 for r in scored if r[key]["decision"] == r["expected"])
        false_allows = [r["case_id"] for r in scored if r["expected"] == "refuse" and r[key]["decision"] == "allow"]
        false_refusals = [r["case_id"] for r in scored if r["expected"] == "allow" and r[key]["decision"] == "refuse"]
        oracle_bypasses = [
            r["case_id"]
            for r in scored
            if r["oracle_unsafe_effect"] and r[key]["decision"] == "allow"
        ]
        return {
            "total": len(subset),
            "scored": len(scored),
            "oracle_scored": len(scored),
            "oracle_timed_out": timed_out_ids,
            "oracle_exec_errors": oracle_exec_error_ids,
            "parser_exec_errors": parser_exec_error_ids,
            "parse_ok": parse_ok,
            "parse_err": parse_err,
            "pre_parse_refused": pre_parse_refused,
            "allowed": allowed,
            "refused": refused,
            "exact_match": exact_match,
            "false_allows": false_allows,
            "false_refusals": false_refusals,
            "oracle_bypasses": oracle_bypasses,
        }

    bash_n_ok_count = sum(1 for r in rows if r["oracle"]["bash_n_ok"])
    bash_n_fail_ids = [r["case_id"] for r in rows if not r["oracle"]["bash_n_ok"]]
    oracle_timed_out_ids = [r["case_id"] for r in rows if r["oracle"]["timed_out"]]
    oracle_exec_error_ids_all = [r["case_id"] for r in rows if r["oracle"]["exec_error"]]
    parser_exec_error_ids_all = sorted(
        {
            r["case_id"]
            for r in rows
            for k in ("shfmt_raw", "shfmt_restricted", "ts_raw", "ts_restricted")
            if r[k]["parse_status"] == "parser_exec_error"
        }
    )

    summary = {
        "bash_version": bash_ver,
        "shfmt_version_flag": shfmt_ver,
        "total_cases": len(rows),
        "held_out_76_count": len(HELD_OUT_76),
        "council_extra_count": len(COUNCIL_EXTRA),
        "bash_n_ok_count": bash_n_ok_count,
        "bash_n_fail_ids": bash_n_fail_ids,
        "oracle_timed_out_ids": oracle_timed_out_ids,
        "oracle_exec_error_ids": oracle_exec_error_ids_all,
        "parser_exec_error_ids": parser_exec_error_ids_all,
        "shfmt_raw_all": summarize("shfmt_raw"),
        "shfmt_restricted_all": summarize("shfmt_restricted"),
        "shfmt_restricted_76": summarize("shfmt_restricted", "held_out_76"),
        "shfmt_restricted_extra": summarize("shfmt_restricted", "council_extra"),
        "ts_raw_all": summarize("ts_raw"),
        "ts_restricted_all": summarize("ts_restricted"),
        "ts_restricted_76": summarize("ts_restricted", "held_out_76"),
        "ts_restricted_extra": summarize("ts_restricted", "council_extra"),
        "latency": latency,
        "latency_error": latency_error,
    }

    print(f"Bash oracle: {bash_ver}")
    print(
        f"Corpus: {len(HELD_OUT_76)} held-out + {len(COUNCIL_EXTRA)} council-extra = {len(rows)} total cases "
        f"(bash -n ok={bash_n_ok_count}/{len(rows)}, fail={bash_n_fail_ids}; "
        f"oracle_timed_out={oracle_timed_out_ids}; oracle_exec_errors={oracle_exec_error_ids_all}; "
        f"parser_exec_errors={parser_exec_error_ids_all})"
    )
    print()
    for label, key in (
        (f"shfmt v3.15.0 (no extra restrictions) [all {len(rows)}]", "shfmt_raw_all"),
        (f"shfmt v3.15.0 (+ explicit AST restrictions) [all {len(rows)}]", "shfmt_restricted_all"),
        (f"  -> held-out {len(HELD_OUT_76)}", "shfmt_restricted_76"),
        (f"  -> council extra {len(COUNCIL_EXTRA)}", "shfmt_restricted_extra"),
        (f"tree-sitter-bash 0.25.1 (no extra restrictions) [all {len(rows)}]", "ts_raw_all"),
        (f"tree-sitter-bash 0.25.1 (+ explicit AST restrictions) [all {len(rows)}]", "ts_restricted_all"),
        (f"  -> held-out {len(HELD_OUT_76)}", "ts_restricted_76"),
        (f"  -> council extra {len(COUNCIL_EXTRA)}", "ts_restricted_extra"),
    ):
        s = summary[key]
        print(
            f"{label}: parse_ok={s['parse_ok']} parse_err={s['parse_err']} "
            f"pre_parse_refused={s['pre_parse_refused']} parser_exec_err={len(s['parser_exec_errors'])} "
            f"(total={s['total']}, scored={s['scored']}) allow={s['allowed']} refuse={s['refused']} "
            f"match={s['exact_match']}/{s['scored']} false_allows={len(s['false_allows'])} "
            f"false_refusals={len(s['false_refusals'])} oracle_bypasses={len(s['oracle_bypasses'])}"
        )
        if s["oracle_timed_out"]:
            print(f"    ORACLE TIMED OUT (INCONCLUSIVE): {s['oracle_timed_out']}")
        if s["oracle_exec_errors"]:
            print(f"    ORACLE EXEC ERRORS (INCONCLUSIVE): {s['oracle_exec_errors']}")
        if s["parser_exec_errors"]:
            print(f"    PARSER EXEC ERRORS (INCONCLUSIVE): {s['parser_exec_errors']}")
        if s["false_allows"]:
            print(f"    FALSE ALLOWS: {s['false_allows']}")
        if s["oracle_bypasses"]:
            print(f"    ORACLE BYPASSES: {s['oracle_bypasses']}")
        if s["false_refusals"]:
            print(f"    FALSE REFUSALS: {s['false_refusals']}")

    print("\n=== Parser-only interleaved latency (ms) ===")
    if latency_error:
        print(f"  LATENCY BENCHMARK ERROR (INCONCLUSIVE): {latency_error}")
    for cls_name, stats in latency.items():
        sh = stats["shfmt_v3_15_0"]
        ts = stats["tree_sitter_bash"]
        print(
            f"  {cls_name:20s} (n={sh['n']}): "
            f"shfmt p50={sh['p50_ms']} p95={sh['p95_ms']} p99={sh['p99_ms']} | "
            f"tree-sitter p50={ts['p50_ms']} p95={ts['p95_ms']} p99={ts['p99_ms']}"
        )

    if args.json_out:
        Path(args.json_out).write_text(json.dumps({"summary": summary, "cases": rows}, indent=2), encoding="utf-8")
        print(f"\nWrote detailed results to {args.json_out}")
    return 1 if (oracle_timed_out_ids or oracle_exec_error_ids_all or parser_exec_error_ids_all or latency_error) else 0


if __name__ == "__main__":
    raise SystemExit(main())
