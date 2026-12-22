# Lane report format (operator orders C-2783 LANE-CHECKIN-1027, C-2106, C-1399)

The one format for lane-to-CTO and CTO-to-operator status reports. At most 8 lines, in this order, timestamps from `date -u`:

1. **SHIPPED** since the last report: issues closed, PRs merged, user-visible features, and each new agent-facing capability with the
   skill line that tells agents to use it.
2. **IN PROGRESS**: outcome, PR or task, ETA.
3. **BLOCKERS**: what, and who can fix it. Per deliverable: `state | blocker | who fixes | next | ETA`.
4. **FRICTION**: a tool or process that cost time.
5. **NEXT**.

A usage report lists all 10 pools: Claude a, Claude b, Codex/Sol (+ reset credits), Grok+Cursor, Muse, AGY, OpenRouter, DeepSeek, Claude
API keys (2), Codex API credits. A pool with no reader says NOT CHECKED plus the command that would read it.

**Lane driver:** answer the CTO's hourly check-in within 20 minutes, through Fleet Comms. While an operator-priority outcome is open, send
it unprompted every 30 minutes.

**CTO:** ask every lane hourly, and nudge one that is silent past 20 minutes. Act on every blocker and friction in the same cycle (fix, order
or escalate) and record it in the tracker. Review the outcome choice of a lane that shipped nothing in 2 hours. Report to the operator in the
same format, with the usage line when asked about capacity.
