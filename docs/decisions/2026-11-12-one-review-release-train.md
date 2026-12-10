# ONE-REVIEW-FAST-RELEASE-1112

Date: 2026-11-12. Driver-state: C-5345.

Status: item 2 is superseded by [RELEASE-ASAP-1121](2026-11-21-release-when-ready.md). There is
no daily release, schedule or window: a release is cut whenever a change is ready, as often as
needed on the same day (owner, 2026-12-10). Items 1, 3 and 4 stand.

Owner, 2026-11-12:

1. One exact-head cross-family review per change. High/critical risk keeps an Opus or Sol reviewer as today. No second review, no `carbon-debt` label, no release gate on second-review debt.
2. Superseded (see Status). Was: release train, one machinery release per day at 06:00 UTC, cut from main only when main changed since the last tag and is green; an urgent bug gets an immediate hotfix release; bugs are fixed fast in follow-up PRs.
3. The merge queue groups changes: wait about 10 minutes to collect entries so several PRs build and test together (fewer full CI runs).
4. UI changes: the local pages are the test copy; the Grok QA bot tests them after landing locally, before anything public.

The release runbook is `docs/release.md`.

Decision 3 is GitHub's merge-queue parameter `min_entries_to_merge_wait_minutes`, which is 0. This repository does not write rulesets: the publisher's ruleset verbs are check, list and view, and there is no ruleset definition in the tree. The wait was not changed. It has to be set on `learn-ukrainian/machinery` and `learn-ukrainian/learn-ukrainian` by a ruleset edit this repo cannot make.
