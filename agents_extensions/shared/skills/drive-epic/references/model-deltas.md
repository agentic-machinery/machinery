# Per-model capability delta (drive-epic)

Read once per session for your own seat, and when routing to a seat. Same playbook; each seat
adjusts on the axes the fleet has measured. §2c (no idle lanes) is not a per-model delta: it binds
every driver seat. Model ids, pins, review seats and sign-off seats are live data in `/api/rules`
(rules core P2) and `lu_machinery/config/model_catalog.yaml`, as are the seats that may drive, code,
review or advise; the rows below are behaviour, not the roster, and never restate it. A seat with no
row follows the shared playbook; each driver turn still ends on a merge, a hygiene action, a
disposition of the next issue or a §2c code, never on "review or CI pending".

Native Grok read-only dispatch runs inside the dispatch boundary. Formal Grok
review stays off while `review_scheduler.endpoints.grok.formal_review_eligible` is false.
For eligible reviews, follow the [review brief capability rules](../../review-loop/references/brief.md#commands-a-read-only-reviewer-can-run).

| Seat | Delta |
| --- | --- |
| **Sonnet 5.5** | The practical seat for well-scoped work, bug fixes and polished English reports, runbooks, PR and issue prose. Keep Ukrainian curriculum content with the sanctioned language lanes. Security code (hooks, launchers, credentials, admission, sandbox) is never written or reviewed on Sonnet; its seats and its `--risk critical` review follow rules core P2 and the resolver. Escalate hard, open-ended judgment to Opus 5.5 or Sol 6.2. Review seats are the review policy tier plus the resolver's result for code and infra, or the Ukrainian profile's Seats for Ukrainian content; never pick one yourself. |
| **Gemini / AGY** | Give it a complete one-unit brief with acceptance criteria. It must not self-decompose into serial micro-PRs; the accountable orchestrator owns sequencing. |
| **Claude (driving a track)** | Opus 5.5 cannot disable thinking; control cost with `effort` (`fleet-shared-doctrine.md` § Opus 5.5 `/effort` decision topology). Seats for coding, review and Ukrainian content are rules core P2. |
| **Codex / GPT-6** | What admits a Luna dispatch (a bounded brief, or a Sol advisory envelope) is rules core P2. The launcher injects the cold-start board and binds at most one fresh CLI rollover; stop on any SessionStart setup error. Codex has no Monitor-equivalent watcher: use bounded foreground waits. |
| **Sol driver (Codex)** | These rules apply to fresh, resumed and post-compaction starts. Write plain, readable sentences in every message, including status reports and handoffs; never use run-together tokens or arrow chains, and spell identifiers out. For ordered work with current hydration, the launcher-held lease and tracker assignment are authority enough; never request extra successor proof, and stop if authority or hydration is missing, the operator pauses work or scope conflicts with policy. Read only what the next action needs and do not re-read rules or skills the launcher already injected. Keep `DRIVER-STATE.md` under 4 KB; use bounded excerpts on an oversized one and record lane work in the tracker. Limit shell and web output to the lines you need, and treat incomplete evidence as unverified. |
