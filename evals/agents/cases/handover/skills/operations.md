It prints one JSON row per PR it cannot treat as owned. Exit 1 means at least one is
ownerless, even if other rows are unknown. Exit 2 means all rows are unknown or the
observation failed (`UNKNOWN` on stderr). An unobservable supervisor is unknown. A live
task on the branch or named by the head's `X-Agent`, an accepted handoff or recorded
custody can establish ownership. The keeper checks every five minutes and alerts after
15 minutes ownerless, then hourly. Assign a successor to each ownerless PR or keeper
alert this cycle, using the integration owner for queue work in CTO-only mode.
