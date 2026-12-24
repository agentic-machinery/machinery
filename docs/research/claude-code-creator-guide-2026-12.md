# What we can learn from the guide of the creator of Claude Code

Date: 2026-12-24 (UTC). Refs [#3066](https://github.com/agentic-machinery/machinery/issues/3066). These are proposals; no rule, skill or setting changes here.

Boris Cherny gives Claude a large goal, a way to check the result by really running it, and few instructions. We review more strictly than his team, but we are worse at three things: running a change before review, keeping instructions short, and working towards a number. The best single step is a real end-to-end check for our dispatcher.

**Read:** his [thread of 23 December 2026](https://x.com/bcherny/status/2135821781680509089) (opener, 12 tips, closing line) through two public mirrors and, separately, through the X interface by our Grok bot; all three agree word for word. The bot also supplied 14 of his answers to readers and the words spoken in the video. Pictures, linked articles, further posts by his team and today's official documentation were read in the original. **Missing**, because they need a login: the shared session in tip 11 and the plugin settings page in tip 7. "His team" means articles by colleagues, not his own words.

## His twelve tips and us

| Tip | We |
| --- | --- |
| 1. Projects: one Claude leads many | Same idea: coordinators and a dispatcher, with models of several companies |
| 2. Everything in the cloud | Only [test runs](../runbooks/cloud-test-runs.md); our data and services are on our servers |
| 3. Auto mode for everything | Not for unattended workers, see below |
| 4. A way to check its work | **Worse**, change 1 |
| 5. Routines | **Worse**: many timers watch, few improve anything, change 3 |
| 6. Say what, not how | **Worse**: our rule agrees, our briefs do not, change 4 |
| 7. Give it your tools | Same, with a [daily check](../runbooks/tool-readiness.md) per role |
| 8. Principles and threat models in the repository | **Partly**, change 5 |
| 9. Automatic review and approval | Stricter: another company's model reviews all ordinary code; only trivial changes land unreviewed |
| 10. Optimize towards a number | **Worse**, change 3 |
| 11. Explanations as pages and videos | Rarely, see the operator's part |
| 12. Ask for what seems too hard | Partly: a `moonshot` skill, but small everyday briefs |

## Changes worth making, best first

### 1. Check the dispatcher by running it

- **He:** "It's super important that Claude has a way to test its work end-to-end" (tip 4). His `verify` skill builds the program, runs it and tries to break the change. To a reader whose agent took shortcuts he [answered](https://x.com/bcherny/status/2135848839303327922): test "fully e2e without shortcuts".
- **We:** [`verify`](../../agents_extensions/shared/skills/verify/SKILL.md) covers the API, Sources and host units, not the dispatcher. Of the last 200 merged pull requests 75 touched the dispatcher or agent runtime; 6 of those mention `verify_run`. In 30 days 116 of 164 `dispatch` and `dispatcher` commits were fixes. In an earlier sample of 74 rejected first reviews, 58% were faults the author could have found by running the change ([#1966](https://github.com/agentic-machinery/machinery/issues/1966)).
- **Smallest change:** a `dispatcher` area in `verify_run`: in a throwaway task store with a stand-in provider, run one task to its end and see one bad request refused.
- **In two weeks:** 80% of dispatcher pull requests name the check, and the share of fixes falls.
- **Cost:** one medium change, then a short run each time.

### 2. Try medium effort for everyday Claude coding

- **He:** his screenshot in tip 1 shows "Opus 5.6 Medium"; to a reader with a careless agent he advised ["medium/high effort"](https://x.com/bcherny/status/2135848839303327922), so he does not rule out `high`. His team: ["Start with medium effort, which is the default"](https://claude.dev/blog/getting-the-most-out-of-opus-5-6/).
- **We:** 8 of 9 seats in [`driver_lanes.json`](../../lu_machinery/config/driver_lanes.json) and the Claude worker default use `high`, a choice made in August for older models. The rules core says `high`; the [shared doctrine](../../agents_extensions/shared/rules/fleet-shared-doctrine.md) says `medium` for day-to-day coding.
- **Smallest change:** once approved, run the next 40 everyday Claude tasks at `medium` and `high` in turn, without security code, reviews, Ukrainian or coordinators.
- **In two weeks:** keep `medium` only if first-review approvals hold and time or allowance per landed change falls.
- **Cost:** no code; perhaps some extra review rounds. Forty tasks show only a large difference.

### 3. One weekly order with a number in it

- **He:** "optimize 90th percentile ci time to be <5 mins, and keep tuning it weekly" (tip 10).
- **We:** the [CI runbook](../runbooks/ci-gate.md) names a target of 20 minutes from opened to merged. The last 200 pull requests had a median of 81 and a 90th percentile of 230; one met the target. The median wait in the merge queue was 19 minutes, against 6 for CI. The weekly test clean-up has landed only two changes here, both on 7 December.
- **Smallest change:** a standing order in the CTO's Sunday round: "Median from opened to merged under 45 minutes. Find the largest wait, remove it, measure again." No new timer, since [#3334](https://github.com/agentic-machinery/machinery/issues/3334) is reducing them. Dead code comes next.
- **In two weeks:** two measurements, two landed improvements, a falling median.
- **Cost:** one worker task a week. No gate may be weakened for speed.

### 4. Cut what every worker must read

- **He:** "just give Claude a high level prompt the way you would a coworker" (tip 6). To a reader he went further: ["Start by deleting your CLAUDE.md's and other scaffolding"](https://x.com/bcherny/status/2135852965693190250), and bring back only what stops a repeated mistake. His team removed [over 80%](https://claude.dev/blog/the-new-rules-of-context-engineering-for-claude-5-generation-models/) of Claude Code's system prompt "with no measurable loss on our coding evaluations".
- **We:** this session held about 47,000 tokens before its first action. In a month the rules core shrank from 5,411 to 5,122 words, but all shared rules and skills grew from 95,097 to 99,515. A third of this task's brief was standard clauses, several repeating the core.
- **Who is right:** he is, for judgement and working steps. We are, for the few rules nobody may break, because no person is watching. Yet his team notes that a "never" in a text ["is still up to the model"](https://claude.dev/blog/rethinking-claude-code-best-practices/); such a rule belongs in a hook or CI.
- **Smallest change:** run the official `/claude-api prompt-audit` over the core and the clauses, as a list only, for the inventory [#3173](https://github.com/agentic-machinery/machinery/issues/3173) needs. Then delete what a hook or CI already enforces and what is said twice.
- **In two weeks:** a core under 3,500 words, with first-review approvals and guard refusals no worse.
- **Cost:** one audit and a few small pull requests; a rule that mattered could be lost, so go in steps.

### 5. One page that says what we defend against

- **He:** without threat models "Claude can assume the worst and be overly conservative" (tip 8).
- **We:** [`SECURITY.md`](../../SECURITY.md) only explains how to report a problem, still calls itself a draft and links to the repository's old address. Threat assumptions sit in single pages such as the [retention runbook](../runbooks/tmp-retention.md).
- **Smallest change:** one general public page (whom we defend against, what we trust, what we accept), linked from the review brief. It can grow out of [#3207](https://github.com/agentic-machinery/machinery/issues/3207); details stay private.
- **In two weeks:** fewer security findings marked not applicable, none that matters missed.
- **Cost:** one page and a council decision; a wrong assumption would mislead every reviewer.

### 6. Measure whether review catches what matters

- **His team:** ["Any incidents are now an eval"](https://claude.dev/blog/solving-code-review-at-anthropic/), run against their reviewer daily.
- **We:** a [test set](../review-eval/README.md) of 43 faulty and 20 clean changes exists, but its current version is not approved to run. The weekly report shows "Rework after merge: unknown". Counting reverts does not help, because we repair forward: 2 of 1,148 commits in 30 days were reverts, 569 were titled as fixes.
- **Smallest change:** approve one run for the current reviewers, and report how many merged changes needed a fix in the same files within 14 days.
- **In two weeks:** a catch rate per reviewer and a first rework number, which also show whether changes 1 to 4 did harm.
- **Cost:** one paid run within its protocol's limits and one small reporting change.

A seventh suggestion, about seat permissions, goes to the CTO directly: security settings do not belong in a public document.

## What does not fit us

- **Projects and everything in the cloud.** Projects are in beta and run only Claude, and their cloud threads [do not read](https://claude.dev/blog/rethinking-claude-code-best-practices/) a repository's settings file, so our guards would not apply.
- **Self-hosted environments.** He [says](https://x.com/bcherny/status/2135823407191335003) his team uses them and they resemble our set-up: a queue, with runners on one's own machines. But they are a [beta for Team and Enterprise plans](https://code.claude.com/docs/en/self-hosted-environments), run only Claude Code sessions and store the conversations with Anthropic. Our dispatcher already gives us queue and runners for several companies' models.
- **Auto mode for unattended workers.** After repeated blocks it [goes back to asking a person](https://code.claude.com/docs/en/permission-modes), and nobody is there.
- **Claude reviewing Claude, or merging unreviewed.** Asked how he separates builder and checker, he [said](https://x.com/bcherny/status/2135829829660647748) "I don't use separate agents anymore". His team has people who own each change and staged releases. Without a person at the screen, a reviewer from another company is the better safeguard.
- **The Code Review product.** It needs a Team or Enterprise plan and is billed separately, [$15 to $25 per review](https://claude.com/resources/articles/code-review) on average at its launch.

## For the operator

1. **Order a result with a number, larger than seems possible.** "Pages open in under half a second; keep going until they do" beats a list of steps. If it fails, try again with the next model.
2. **Ask to be shown.** "Explain this as a page with a drawing" gives an [artifact](https://code.claude.com/docs/en/artifacts), private until shared and easier to judge than a long report.
3. **After a wrong answer, ask his question:** "what is the context Claude would have needed to do this better?" Have the answer written down where it belongs.
4. **In hands-on Claude Code sessions, use auto mode (Shift+Tab) and medium effort.** Still look at anything that cannot be undone. He also uses `/focus`, which hides the steps in between.
5. **Talk to one coordinator instead of watching many windows.** For work that needs none of our servers, try Projects in the Claude app, if the account has them yet.

## How the numbers were made

Measured on 2026-12-24 at `bedc829ee`: commits from `git log`; pull requests from GitHub (21 to 24 December; "mention" means in the description, so unmentioned checks are not counted); queue and CI waits from `telemetry.query stage-aggregate`, public scope, 7 days, 291 of 446 delivered tasks with complete data; words with `wc -w` over the Markdown files in `agents_extensions/shared`; tokens from the first model call of this one session, tools and memory included.
