# What we can learn from the guide of the creator of Claude Code

Date: 2026-12-24 (UTC), second version. It proposes; no rule, skill or setting changes here.

**In short.** By Boris Cherny's own table we are on step 3 of 4: agents write our code and start other agents. The next step is not more agents. It is one kind of work that runs from start to finish without anybody ordering each piece.

**Still worth doing, best first:**

1. Make the three settings that spare every Claude worker about 6,100 tokens at its start ([#3455](https://github.com/agentic-machinery/machinery/pull/3455)).
2. Get the trial of medium effort going. It is approved, but none of its 40 tasks has run yet.
3. Run the reviewer test on 27 December, and count how many merged changes needed a repair.
4. Make faster landing our first piece of work that runs by itself.

**Read:** his [thread of 23 December](https://x.com/bcherny/status/2135821781680509089) with 14 of his answers, his ["Steps of AI Adoption"](https://claude.ai/code/artifact/bfdfaef9-bc62-4dfe-ba9e-c58a26c9accf) of 16 July with [its thread](https://x.com/bcherny/status/2077929379661844559), articles by his colleagues ("his team") and today's official documentation. His words stand in quotation marks; the rest is our summary. **Not read:** [two pages behind a login](#two-pages-behind-a-login).

## Which step we are on

| His step 3, "Supervised autonomy" | We |
| --- | --- |
| "Claude writes all or nearly all of the code" | **Yes**, with models of several companies: 1,145 of 1,147 commits in 30 days carry an agent's signature |
| "Manager of managers (an org tree)" | **Yes:** coordinators start workers, workers start reviewers |
| "~100" agents | **Fewer:** 24 tasks ran at one moment this morning |
| "Automatic code review" | **Yes**, stricter for security code |
| "Maintenance and cleanup [...] now runs continuously in the background" | **Partly:** many timers watch, few repair. The weekly test clean-up landed two changes here, both on 7 December |

So step 3 is right, but we are at its beginning. He names the danger there: "your trap is scaling agent count before the loop has earned widespread trust". Ours has not earned it yet: 116 of 164 dispatcher commits in 30 days were repairs, and the first review approved only 28 of the last 60 merged changes.

**Step 4** is "Scaled automation of domain-specific use cases (eg. code migration, fuzzing, feature-building, feedback remediation)", where "you steer by intent and monitor by exception". In our words, it would ask us to:

- choose one kind of work that returns every week and whose result a machine can check. Landing time fits: it has a number, a target and three first changes;
- let it find, repair, check and land by itself, and report only what went wrong;
- limit its cost and choose its model, his two guardrails for this step;
- ask [his question](https://x.com/bcherny/status/2077929397495959693): "would you have spent engineering effort on this anyway?"

## The nine points today

[#3456](https://github.com/agentic-machinery/machinery/issues/3456) on 24 December, 09:54 UTC:

| Point | State | Evidence |
| --- | --- | --- |
| 1. Check the dispatcher by running it | **Built**; the two-week count follows | [#3459](https://github.com/agentic-machinery/machinery/pull/3459) landed: 15 seconds, and it caught four old faults that were put back |
| 2. Medium effort | **Approved, not yet running:** 0 of 40 tasks | Reported by `claude-cto` today; 8 of 9 seats use `high` |
| 3. Landing in under 45 minutes | **Begun** | First measurement 81 minutes. [#3457](https://github.com/agentic-machinery/machinery/pull/3457) and [#3461](https://github.com/agentic-machinery/machinery/pull/3461) landed; [#3460](https://github.com/agentic-machinery/machinery/pull/3460) is open |
| 4. Shorter instructions | **Changed:** the binding rules stay as they are on purpose; only double or contradicting text goes | [#3455](https://github.com/agentic-machinery/machinery/pull/3455) landed the list; nothing is removed yet |
| 5. What we defend against | **Draft**, waits for the council | [#3462](https://github.com/agentic-machinery/machinery/pull/3462), on hold |
| 6. Does review catch what matters? | **Approved to run** on 27 December; no number yet for repairs after merge | [#3454](https://github.com/agentic-machinery/machinery/pull/3454) landed; the weekly report has [no source](../runbooks/agent-telemetry.md) for that number |
| 7. One coordinator in auto mode for a week | **Prepared**; waits to land and for a release | [#3458](https://github.com/agentic-machinery/machinery/pull/3458) is open |
| 8. The missing pages | **Partly read:** the adoption steps, yes; the settings page only through its documentation; the shared session not yet | [Two pages behind a login](#two-pages-behind-a-login) |
| 9. Final page | **Not due** | Needs the results of 1 to 7 |

<a id="2-try-medium-effort-for-everyday-claude-coding"></a>**The trial of point 2.** His screenshot shows "Opus 5.6 Medium", and his team writes: ["Start with medium effort, which is the default"](https://claude.dev/blog/getting-the-most-out-of-opus-5-6/). We chose `high` in August for older models, and our own pages disagree: the rules core says `high`, the [shared doctrine](../../agents_extensions/shared/rules/fleet-shared-doctrine.md) `medium`. The trial runs 40 everyday Claude tasks at `medium` and `high` in turn. Our advice: leave out security code, reviews, Ukrainian and coordinators, and keep `medium` only if first reviews approve as often and time or allowance per change falls. Forty tasks show only a large difference.

## His twelve tips and us

| Tip | We |
| --- | --- |
| 1. Projects: one Claude leads many | Same idea: coordinators and a dispatcher |
| 2. Everything in the cloud | Same gain: no agent of ours needs a laptop |
| 3. Auto mode for everything | Not for unattended workers; one coordinator will try it |
| 4. A way to check its work | Was our weakest point; point 1 begins to repair it |
| 5. Routines | **Worse:** few of our timers improve anything |
| 6. Say what, not how | **Worse:** our rule agrees, our briefs often do not |
| 7. Give it your tools | Same, with a [daily check](../runbooks/tool-readiness.md) per role |
| 8. Principles and threat models in the repository | Threat page drafted |
| 9. Automatic review and approval | Different: a model of another company reviews, and no person has to |
| 10. Optimize towards a number | Begun, point 3 |
| 11. Explanations as pages and videos | Rarely |
| 12. Ask for what seems too hard | Partly: mostly small everyday briefs |

**What his answers to readers change:**

- **Tip 4, no shortcuts.** A reader complained that models test with canned replies. His [answer](https://x.com/bcherny/status/2135848839303327922): "tell the model to figure out how to test fully e2e without shortcuts". Our new dispatcher check uses a stand-in for the model. That is fine before review, but it does not replace the daily tool check with real models.
- **Tip 6, fewer rules.** ["Start by deleting your CLAUDE.md's and other scaffolding"](https://x.com/bcherny/status/2135852965693190250), then "Introduce it back bit by bit if you see Claude making the same mistakes repeatedly." We keep the binding rules, because nobody watches our workers. For all other text it is a good test: no repeated mistake, no new rule.
- **Tip 9, builder and checker.** ["I don't use separate agents anymore."](https://x.com/bcherny/status/2135829829660647748) We do not follow him: his team has people who own each change. Without a person at the screen, a reviewer from another company is the better safeguard.

## What does not fit us

- **His cloud, mostly.** Our first version said that only our test runs are in the cloud. That was wrong: our agents already run without a personal computer switched on, which is the main thing he gained. His way still adds a fresh machine for each session, with no old worktrees to clean up, and room when ours is full. It adds no allowance: a session ["counts toward your plan's usage limits"](https://code.claude.com/docs/en/claude-code-on-the-web). So keep it for [test runs](../runbooks/cloud-test-runs.md). For coding, the reserve named in #3456 is another product, Codex cloud agents: simple, separate tasks, once agents wait more than an hour a day for a free place, and after a check whether they use the same weekly limit.
- **Projects.** They are in beta and run only Claude, and their cloud threads [do not read](https://code.claude.com/docs/en/claude-projects) a repository's hooks and permission rules, so our guards would not apply.
- **[Self-hosted environments](https://code.claude.com/docs/en/self-hosted-environments)**, which his team [uses](https://x.com/bcherny/status/2135823407191335003). They run only Claude Code and need a Team or Enterprise plan.
- **Auto mode for unattended workers.** There a model judges each action. Our fixed tool lists and guard hooks give the same answer every time.

## For the operator

1. **Order a result with a number, larger than seems possible.** "Pages open in under half a second; keep going until they do" beats a list of steps.
2. **Ask to be shown:** "Explain this as a page with a drawing."
3. **After a wrong answer, ask [his question](https://x.com/bcherny/status/2135821795576156378):** "what is the context Claude would have needed to do this better?" Have the answer written down where it belongs.
4. **In hands-on Claude Code sessions, use auto mode (Shift+Tab) and medium effort.** Still look at anything that cannot be undone.

## Two pages behind a login

- **Tip 7, the settings page.** By its address it is the list of one's own plugins. The documentation says what that list does: a plugin added to the account reaches [new cloud sessions](https://code.claude.com/docs/en/discover-plugins), one installed on a computer does not. It changes nothing for us, because our workers get their tools by role. One warning applies: servers that fetch outside content ["can expose you to prompt injection risk"](https://code.claude.com/docs/en/mcp).
- **Tip 11, the shared session.** Its result is known: a 17-second video that explains how one of his open source programs works. The session would add how he asked, what he corrected and how he checked it. That could improve advice 2 above; we expect it to change none of the nine points.

> **TO FILL IN: the shared session of tip 11** (his request, his corrections, his check). Waits for a copy made with a login. Owner: `claude-cto`.

## How the numbers were made

Measured on 2026-12-24. Signatures: commits on `main` since 24 November with an `X-Agent` line, at `a13801dcb`; the other two are a bot's dependency updates. Running tasks: the Monitor at 09:25 UTC. Tokens and first reviews: #3455. Landing time: #3460. Dispatcher repairs: commit titles in `git log` at `bedc829ee`. The [first version](https://github.com/agentic-machinery/machinery/pull/3452) holds the longer reasons for points 1 to 6 and the word counts that #3455 compares with. Security settings of single seats do not belong in a public document; they go to the CTO directly.
