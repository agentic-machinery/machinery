---
name: moonshot-code
description: Pursue a bold, measurable code goal such as deleting unused code or making a real workload ten times faster. Use when a coordinator asks for a code moonshot with a bounded target and evidence.
argument-hint: "<goal> <target> <success number> <must-not-touch> <budget>"
---

# Moonshot for code

Start with the needs list and stop. Continue only on a coordinator relaunch that resolves it.
Follow the [shared moonshot procedure](references/moonshot-core.md).

Set a numeric target such as 30% less maintained code or one tenth of the end-to-end latency.
Protect supported behavior and existing safeguards. Require usage evidence for deletions,
same-machine measurements for speed, and the normal review and CI gates. Use the
[code evidence and routing rules](references/code.md).
