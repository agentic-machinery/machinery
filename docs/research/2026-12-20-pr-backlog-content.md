# Open PR backlog disposition: learn-ukrainian.github.io and kube-dojo.github.io (2026-12-20)

Refs [agentic-machinery/machinery#3122](https://github.com/agentic-machinery/machinery/issues/3122).

## Summary and before/after counts

Audited against live GitHub state (`learn-ukrainian/learn-ukrainian.github.io` `main` at `d83d6dfc90`, `kube-dojo/kube-dojo.github.io` `main` at `c3f1aa93d3`).

- **In scope:** 13 open PRs without a live authoring task (10 in `learn-ukrainian/learn-ukrainian.github.io`, 3 in `kube-dojo/kube-dojo.github.io`).
- **Excluded (per #3122):** 6 open PRs in `learn-ukrainian/learn-ukrainian.github.io` (biography coordinator PRs `#14140`, `#14143`, `#14151`, `#14153`, `#14155` and release adoption PR `#14154`) and 1 open live draft PR in `kube-dojo/kube-dojo.github.io` (`#4800`).
- **Ready to `LAND` as-is:** `0` of 13.
- **Sequencing decided with `claude-cto`:** `KD #4797` and `agentic-machinery/machinery#3102` (for `#3003`, the Ukrainian review recorder defect) are dispatched first; `#3102` unblocks Ukrainian review recording for `LU #14118`, `KD #4765`, `LU #14055`, `LU #14052`, and `LU #14072`. `LU #13740` and `LU #13741` stay held for an operator dry run, `LU #14141` waits for its revision and council review, `LU #14116` stays held for owner inspection, and `KD #4717` stays parked on `#2280`.

| Repository | Open PRs before (23:09Z) | In scope | `LAND` | `FINISH` | `CLOSE` | Open PRs after (23:17Z) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `learn-ukrainian/learn-ukrainian.github.io` | 16 | 10 | 0 | 8 | 2 | 14 |
| `kube-dojo/kube-dojo.github.io` | 4 | 3 | 0 | 3 | 0 | 4 |
| **Total** | **20** | **13** | **0** | **11** | **2** | **18** |

## `learn-ukrainian/learn-ukrainian.github.io` (10 PRs, oldest first)

| PR | Decision | Evidence | Action taken |
| --- | --- | --- | --- |
| `#13740` `[hold]` draft — `feat(deploy): add the Atlas site workflow (dry-run candidate)` | **FINISH** (held — operator dry run) | Head `47d50e3e35`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS`, `0` review verdicts. `deploy/atlas-site/` is absent from `main`; `scripts/deploy/atlas_settlement.py` untouched since `#13736` (`ec3ff53239`). Linked issues `#8309` and `#8310` were closed `NOT_PLANNED` on 2026-12-16 as duplicates of parked `#8312` (`parked-atlas`). Draft waits on operator O1a/O2 dry-run setup and U1 `verify_atlas_tree.py`. | Consulted `claude-cto` on `[hold]` close vs keep; `claude-cto` decided to keep `#13740` held pending the operator dry run. |
| `#13741` `[hold]` draft — `feat(deploy): serve Atlas from main in bootstrap, local or remote mode (site split v10 U2)` | **FINISH** (held — operator dry run) | Head `f4af297f7b`, `CONFLICTING` (`DIRTY`; overlaps `.github/workflows/ci.yml` and `.github/workflows/deploy-pages.yml` changed on `main` since `ec3ff53239`), `CI Gate=FAILURE` (`pytest (13)` failed on `test_named_workflow_run_no_inputs`), exact-head `APPROVED` (`gemini-4-neon-high`, `atlas-u2-review-r2`, 2026-12-06). Linked issue `#8310` closed `NOT_PLANNED` on 2026-12-16 as duplicate of parked `#8312`. | Consulted `claude-cto` on `[hold]` close vs keep; `claude-cto` decided to keep `#13741` held pending the operator dry run (will need rebase and CI refresh when unparked). |
| `#14052` `[hold]` — `fix(b2): speak to the learner in exercises on 61 lesson pages` | **FINISH** | Head `046ff8e5e2`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS`, `0` verdicts on current head. Round 1 on old head `2440e2584c` got `APPROVED` (`gemini-4-neon-high`) and `CHANGES_REQUESTED` (`gpt-6.2-sol`); author fixed 11 pages and rehashed manifest, then task `lessons5-census-b2-activity` failed before round 2. Issue `#7994` is `OPEN`; `main` still has unfixed B2 `activities.yaml` (`b2/academic-writing/activities.yaml` last edited 2026-07-02). `curriculum_manifest.sha256.json` moved on `main` (`#14059`, `#14095`, `#14113`) and `#14055` is ordered first. | Proposed successor brief to `claude-cto`; queued to follow `machinery#3102` (`#3003`) and `#14055`. |
| `#14055` `[hold]` — `fix(a2): speak to the learner in exercises on 17 lesson pages` | **FINISH** | Head `c88d2174c0`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS`, `0` verdicts on current head. Round 2 on old head `fdde7cc876` got `CHANGES_REQUESTED` (`gpt-6.2-sol`, `lessons5-a2-sol-r2-final`); `claude-cto` granted `+1` round at `2026-12-18T00:55Z` to verify hiding `F0006`/`F0036`/`F0040`; author pushed `c88d2174c0` at `01:08Z`, then task `lessons5-census-a2-activity` failed before running that final review. Issue `#7994` is `OPEN`; `main` still has unfixed A2 `activities.yaml` (`a2-bridge/activities.yaml` last edited 2026-10-31). `curriculum_manifest.sha256.json` moved on `main`. | Proposed successor brief to `claude-cto`; queued to follow `machinery#3102` (`#3003`), sequenced before `#14052`. |
| `#14067` `[hold]` — `[hold] fix(atlas): restore attributed readings and verify the connected source generation` | **CLOSE** | Head `50aeb139db`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS`, exact-head technical `APPROVED` (`claude-opus-5-5`, `words5-stage-a-14067-opus-r1`). Linked issue `#14025` is `OPEN`. Strictly superseded by `#14072`, which explicitly carries all 5 commits through `50aeb139db`, modifies all 14 files of `#14067` plus `site/src/lib/lexicon/curated-heteronyms.ts` (15 files; zero files unique to `#14067`), and carries its own exact-head technical `APPROVED` verdict. | Obtained `claude-cto` approval for `[hold]` closure; closed via `lu_machinery.publish` at `2026-12-20T23:17:32Z` with comment [`#issuecomment-7896539821`](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14067#issuecomment-7896539821) citing `#14072` and `#3122`. |
| `#14072` `[hold]` — `[hold] fix(atlas): keep article claims with the attested reading` | **FINISH** | Head `6af5bbc0fe`, `MERGEABLE` (`UNSTABLE` solely because `fleet/cross-family-review=PENDING`: `VERDICT: APPROVED anthropic words5-stage-a-isolation-cf2; awaiting 2 independent Ukrainian approval(s)`), `CI Gate=SUCCESS`. Exact-head technical `APPROVED` by `claude-opus-5-5` (`words5-stage-a-isolation-cf2`). Issue `#14025` is `OPEN`; `main` has not merged Atlas Stage A (`atlas_db.py` untouched since 2026-11-15, `word-atlas-article-model.ts` untouched since `#14020`). Held for independent Ukrainian qualification audits. | Proposed successor brief to `claude-cto`; queued to follow `machinery#3102` (`#3003`). |
| `#14081` — `chore(curriculum): remove retired folk track and legacy readings with redirects` | **CLOSE** | Head `a2f2e3df1f`, `CONFLICTING` (`DIRTY`), `CI Gate=SUCCESS`, `fleet/cross-family-review=PENDING` (`awaiting 2 independent Ukrainian approval(s)`), exact-head `APPROVED` (`claude-opus-5-5`, `c0c81-pr1-rev5b`), ejected from merge queue twice, no `hold` label. Explicitly superseded by `#14118` (`Supersedes #14081 at a2f2e3df1f260449d2da81684e1e0f91acac9429`). Issues `#13928` and `#14078` remain `OPEN` and served by `#14118`. | Closed via `lu_machinery.publish` at `2026-12-20T23:14:29Z` with comment [`#issuecomment-7896494487`](https://github.com/learn-ukrainian/learn-ukrainian.github.io/pull/14081#issuecomment-7896494487) citing `#14118` and `#3122`. |
| `#14116` `[hold]` — `[hold] feat(a1): teach a first reading through family cards and seat cues` | **FINISH** (held — owner inspection) | Head `882f3e1b50`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS` (`Small-batch size warning (advisory)=CANCELLED`), `0` formal review verdicts. Issue `#14110` is `OPEN`; `site/src/trail-post/reader/first-words/` is not on `main`. PR body explicitly holds the unpublished A1 v5 North Star lesson 1 preview for owner inspection and lists remaining checks: AC-02 blind re-read, AC-03 source/Ukrainian review, independent listening/video check, and formal cross-family review. | Reported to `claude-cto`; stays held for owner inspection before follow-on verification and formal review. |
| `#14118` — `chore(curriculum): remove the retired folk course and legacy readings` | **FINISH** | Head `47745eab5a`, `CONFLICTING` (`DIRTY` — 5 files overlapped on `main` since `37a6ac8c`: `docs/MONITOR-API.md`, `docs/README.md`, `docs/knowledge/catalogue.yaml`, `site/src/layouts/CourseLayout.astro`, `site/tests/unit/build-renders.test.ts`), `CI Gate=SUCCESS`, exact-head `APPROVED` (`claude-opus-5-5`, `rev-14118-47745eab-m`), `fleet/cross-family-review=PENDING` (`awaiting 2 independent Ukrainian approval(s)`). Issues `#13928` and `#14078` are `OPEN`; retired folk course and legacy readings are still on `main` (`site/src/data/folk-legacy-redirects.json` absent). | Proposed successor brief to `claude-cto`; queued to follow `machinery#3102` (`#3003`). |
| `#14141` `[hold]` — `[hold] docs(proposals): propose two-tier doc management model and migration plan` | **FINISH** | Head `f732548fb6`, `MERGEABLE` (`CLEAN`), `CI Gate=SUCCESS`, `0` review verdicts (resolver code review skipped per `full-stop` brief because `#14138` AC-04 routes this proposal to council review). Issue `#14138` is `OPEN` (opened 2026-12-20); `docs/proposals/2026-12-20-doc-management.md` is not on `main`. | Reported to `claude-cto`; awaits planned revision and AC-04 council review before owner review (AC-05). |

## `kube-dojo/kube-dojo.github.io` (3 PRs, oldest first)

| PR | Decision | Evidence | Action taken |
| --- | --- | --- | --- |
| `#4717` `[hold]` — `[hold] Rebind CKA 1.4 Kustomize observations after #4711` | **FINISH** (parked on `#2280`) | Head `0a3c4c14b2`, `MERGEABLE` (`CLEAN`), all 4 required checks + Fleet security green (`Astro build`, `Incident dedup gate`, `Site health link check`, `Unit tests (vitest)`), exact-head `APPROVED` (`claude-opus-5-5`, `turn-0c81-kd-54-4717-opus-r1`, `fleet/cross-family-review=SUCCESS`). Issue `#2280` is `OPEN` and explicitly parked under `claude-cto` (2026-12-18). Neither the seed JSON nor `module-1.4-kustomize.md` has changed on `main` since `#4711` (`069299de21`). Still needs the fresh independent source round (0 of 82 batches for 982 claims). | Proposed successor brief to `claude-cto` (stays parked until `#2280` resumes, then `gpt-6.2-sol` runs the fresh source round and lands). |
| `#4765` — `docs(k8s): isolate Ukrainian kubectl lab and date CKNE requirement (#2291)` | **FINISH** | Head `f8db224dcb`, `MERGEABLE` (`CLEAN`), all 4 required checks + Fleet security green, `0` recorded review verdicts. Linked issues `#4772` (`OPEN`, deadline `2027-01-31`) and `#2291` (`OPEN`, parked). `#4772` notes `#4765` is held only by `agentic-machinery/machinery#3003`. `#4801` merged on `main` at `21:50Z` adding `/k8s/ckne/` links to both `k8s/index.md` and `uk/k8s/index.md` without line conflict; `#4765`'s hub intro should be reconciled with `#4801` while keeping the 15 February 2027 cutoff and Ukrainian `kubectl` lab isolation. | Proposed successor brief to `claude-cto`; queued to follow `machinery#3102` (`#3003`). |
| `#4797` — `ci(links): fail the build on broken links in built HTML (#4770)` | **FINISH** | Head `048d30a228`, `MERGEABLE` (`CLEAN`), all 4 required checks + Fleet security green. Rounds 1–5 (`gpt-6.2-sol`) confirmed F1–F4 resolved at `30435ef715` with only F5 (test assertion) open; author (`claude-opus-5-5`) pushed F5 fix at `048d30a228`, and `claude-cto` recorded `+1` review round extension at `22:35:19Z`, with round 6 not yet executed. Issue `#4770` is `OPEN` (AC-01/AC-02 landed in `#4795`/`#3955`; `#4797` delivers AC-03); `scripts/check_site_health.py` untouched on `main` since `#4795`. | Proposed successor brief to `claude-cto`; `claude-cto` dispatched the finisher immediately. |

## Proposed successor briefs (`FINISH`, 11 PRs)

1. **`KD #4797` (`kube-dojo/kube-dojo.github.io#4770` — dispatched now by `claude-cto`)**
   - **What is left:** Run the already-extended round-6 cross-family review (`gpt-6.2-sol` @ high) at exact head `048d30a228` verifying F5, record verdict, land via `full-send`, and close `#4770`.
   - **Owned paths:** `.github/workflows/build-check.yml`, `scripts/check_site_health.py`, `tests/test_check_site_health.py`.
   - **Model (P2):** `claude-opus-5-5` (original author; `gpt-6.2-sol` reviews).

2. **`LU #14118` (`learn-ukrainian/learn-ukrainian.github.io#13928`, `#14078` — follows `machinery#3102`)**
   - **What is left:** Rebase onto current `main`, resolving the 5 overlapping files (`docs/MONITOR-API.md`, `docs/README.md`, `docs/knowledge/catalogue.yaml`, `site/src/layouts/CourseLayout.astro`, `site/tests/unit/build-renders.test.ts`), satisfy the `fleet/cross-family-review` Ukrainian-approval requirement once `machinery#3102` (`#3003`) lands, complete repair review, and land.
   - **Owned paths:** The 570 paths of `#14118` (including the 5 conflict paths above).
   - **Model (P2):** `gpt-6.2-sol` (original author; `claude-opus-5-5` + `gemini-4-neon-high` remain cross-family reviewers).

3. **`KD #4765` (`kube-dojo/kube-dojo.github.io#4772` deadline `2027-01-31`, `#2291` — follows `machinery#3102`)**
   - **What is left:** Rebase onto `main` and align the hub intro with merged `#4801` (`/k8s/ckne/` link); once `machinery#3102` (`#3003`) lands, complete independent Ukrainian + code review of record on the exact head and land.
   - **Owned paths:** `scripts/labs/proofs/kb-1.2-kubectl-basics-uk.json`, `src/content/docs/k8s/index.md`, `src/content/docs/uk/k8s/index.md`, `src/content/docs/uk/prerequisites/kubernetes-basics/module-1.2-kubectl-basics.md`.
   - **Model (P2):** `gpt-6.2-sol` (original author); `gemini-4-neon-high` or `claude-opus-5-5` with `sources` MCP for Ukrainian review.

4. **`LU #14055` (`learn-ukrainian/learn-ukrainian.github.io#7994` — follows `machinery#3102`, before `#14052`)**
   - **What is left:** Rebase onto `main`, refresh `curriculum/l2-uk-en/curriculum_manifest.sha256.json`, run the granted final delta Ukrainian review verifying the hide disposition of `F0006`, `F0036`, and `F0040`, lift `hold`, and land ahead of `#14052`.
   - **Owned paths:** The 17 A2 lesson source/generated files touched by `#14055` plus `curriculum/l2-uk-en/curriculum_manifest.sha256.json`.
   - **Model (P2):** `claude-opus-5-5` (original author; keeps `gpt-6.2-sol` and `gemini-4-neon-high` available as cross-family Ukrainian reviewers).

5. **`LU #14052` (`learn-ukrainian/learn-ukrainian.github.io#7994` — follows `machinery#3102` and `#14055`)**
   - **What is left:** Rebase onto `main` after `#14055` lands, refresh `curriculum/l2-uk-en/curriculum_manifest.sha256.json`, run round-2 independent Ukrainian review (`gpt-6.2-sol` + `gemini-4-neon-high`), lift `hold`, and land.
   - **Owned paths:** The 61 B2 lesson source/generated files touched by `#14052` plus `curriculum/l2-uk-en/curriculum_manifest.sha256.json`.
   - **Model (P2):** `claude-opus-5-5` (original author; keeps `gpt-6.2-sol` and `gemini-4-neon-high` available as cross-family Ukrainian reviewers).

6. **`LU #14072` (`learn-ukrainian/learn-ukrainian.github.io#14025` — follows `machinery#3102`)**
   - **What is left:** Run the two independent Ukrainian language qualification reviews (`gemini-4-neon-high` + `claude-opus-5-5` with `sources` MCP) required to clear `fleet/cross-family-review` and Stage A qualification, then lift `hold` and land.
   - **Owned paths:** The 15 Atlas/lexicon files touched by `#14072`.
   - **Model (P2):** `gpt-6.3-astra` (original author if edits are needed); `gemini-4-neon-high` + `claude-opus-5-5` with `sources` MCP for Ukrainian review.

7. **`LU #14141` (`learn-ukrainian/learn-ukrainian.github.io#14138`)**
   - **What is left:** Complete planned revision, then run `#14138` AC-04 designated council review (`claude-opus-5-5` and `gpt-6.3-astra`, excluding author family Google) before AC-05 owner review, then lift `hold` and land.
   - **Owned paths:** `docs/proposals/2026-12-20-doc-management.md`.
   - **Model (P2):** `gemini-4-neon-high` (revision); council seats `claude-opus-5-5` + `gpt-6.3-astra` (read-only advice/approval).

8. **`LU #14116` (`learn-ukrainian/learn-ukrainian.github.io#14110` — held for owner)**
   - **What is left:** Keep `[hold]` for owner inspection of the unpublished A1 v5 North Star lesson 1 preview. Complete AC-02 blind re-read on `882f3e1b50`, AC-03 independent source/Ukrainian verification, listening and video playback checks, and formal cross-family review before publication.
   - **Owned paths:** `site/src/trail-post/reader/first-words/**`, `site/src/trail-post/frame/TrailPostA1Frame.astro`, `site/e2e/first-reading.spec.ts`, `site/e2e/support/first-reading.mjs`.
   - **Model (P2):** `gpt-6.3-astra` (author revisions); `gemini-4-neon-high` + `claude-opus-5-5` with `sources` MCP for Ukrainian review.

9. **`KD #4717` (`kube-dojo/kube-dojo.github.io#2280` — parked under `claude-cto`)**
   - **What is left:** Keep `[hold]` parked under `claude-cto` until `#2280` unparks; when resumed, verify base freshness against `#4711`, execute the fresh independent source round (0 of 82 batches for 982 claims), run final review/CI, and land.
   - **Owned paths:** `docs/citation-seeds/k8s-cka-part1-cluster-architecture-module-1.4-kustomize.json`.
   - **Model (P2):** `gpt-6.2-sol` (original author; `claude-opus-5-5` reviews).

10. **`LU #13740` (`learn-ukrainian/learn-ukrainian.github.io#8312` — held for operator dry run)**
    - **What is left:** Keep draft `[hold]` until operator O1a/O2 dry-run prerequisites and U1 `verify_atlas_tree.py` are ready; then execute DR1–DR5 dry run, remove temporary DR1 probe, run review, and land.
    - **Owned paths:** `.github/workflows/deploy-pages.yml`, `deploy/atlas-site/README.md`, `deploy/atlas-site/deploy.yml`, `scripts/deploy/atlas_settlement.py`, `tests/test_atlas_settlement.py`.
    - **Model (P2):** `claude-opus-5-5` (original author; infra/security review at `--risk critical`).

11. **`LU #13741` (`learn-ukrainian/learn-ukrainian.github.io#8312` — held for operator dry run)**
    - **What is left:** Keep draft `[hold]` until `#8312` unparks and operator dry-run / U7 prerequisites are ready; then rebase `.github/workflows/ci.yml` and `.github/workflows/deploy-pages.yml` onto `main`, confirm `pytest (13)` passes with `pub-runinputs`, re-verify review, and land.
    - **Owned paths:** The 17 Atlas deploy/serving files of `#13741`.
    - **Model (P2):** `claude-opus-5-5` (original author; `gemini-4-neon-high` / `gpt-6.2-sol` review at `--risk critical`).
