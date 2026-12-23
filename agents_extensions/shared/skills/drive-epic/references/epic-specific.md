# Epic-specific rules (drive-epic §0c, §0d)

Read before the first action on the named epic. Other epics skip this file.

## §0c. Hramatka epic — dual-repo queue (epic #4542 only)

- **Queue:** the private priority board, not the public epic body. Read in this order: private board, private open PRs, public
  PRs linked from #4542. Public #4542 is a charter and a bare pointer: never mirror a checklist from the private board. GitHub
  state in either repository stays the source for open or closed. If the board and another view disagree, the board wins and you
  correct the other the same session (`docs/runbooks/hramatka-driver-queue.md`).
- **Before a new dispatch, scope or PR**, run
  `.venv/bin/python -m lu_machinery.fleet.hramatka_scope_gate --action <action> --issue-repo <repo> --issue <n>` (`cleanup`,
  `escalate`, `new_dispatch`, `new_pr`, `new_scope`, `review`, `unblock_own_open_pr`). Only `ALLOW` permits the action.
- **Before you call a handoff clean**, run `.venv/bin/python -m lu_machinery.fleet.hramatka_hygiene_check`. Only exit 0 is a
  pass; exit 2 (`unknown`, GitHub unreachable) is never clean.
- **Host actions** follow the §7-rollout table in [review-merge-cleanup](review-merge-cleanup.md). A release rollover on the
  live-serving host is a production cutover: it needs a present-tense operator GO for that rollover (an earlier or
  closed issue's GO does not count), and the private deployment
  runbook applies only after it.

## §0d. Core fresh lesson-based build (epic #7994, sub-epic #8397)

A1–B2 core modules are built fresh from new lesson plans by the fresh-build engine; `--upgrade` is abandoned
(`docs/epics/fresh-build-requirements.md` §1). Use this same loop, not a second driver skill or `$track-completion`. Read first
`docs/epics/fresh-build-build-program.md` (§1–§3, §5, §6), then the requirements, plan schema, writer contract and review contracts
as the phase needs. Seats are in `model-assignment.md`.

**Done** is the learner URL on the level's track (`/<level>/<slug>/`), with Pages only on a present-tense operator GO and the LU QA
sweep triaged (build program §5 step 10). Engine-on-`main` and gates green in a worktree are not done.

1. **Nothing typed**: every Ukrainian string is a tool copy or the writer's resolved text. Fix a defect at its layer (plan, pack,
   word store, prompt, gate or code), never by hand-editing a lesson or a generated file (R-12, R-35).
2. A module has as many lessons as its content needs (R-02); the arc's `est_lessons` is an estimate, never a target.
3. The plan fixes each lesson's activities (count, type, placement); the writer cannot add or change them. Activity volume, correctness and
   workbook variety are acceptance criteria.
4. The **driver does not decide Ukrainian**; the sources override any model (R-35). Language work and its reviews go only to
   sanctioned language lanes, cross-family to the author, with the Sources MCP. If an AGY run ends `agy_background_task_canceled`
   (#8771), retry once, then reroute.
5. Review at scale is automated (review tooling WP 14–16, LU QA sweep); the operator reviews the pilot module and spot-checks after it.
6. Content PRs are **scripts-free**. While review or CI runs on unit N, prepare N+1. Once gates pass in a worktree, open the PR the
   same session.
