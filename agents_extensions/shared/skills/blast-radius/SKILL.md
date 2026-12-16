---
name: blast-radius
description: Investigate a change's consumers, downstream effects and testing perimeter without implementing fixes. Use for /blast-radius or questions about what a change could break.
---

# Blast radius

Find what a change breaks somewhere else. Listing callers is not the job; the breakage a search does not show is.
Change no repository file: proposed fixes go to the author.

1. **Read the change** at an exact revision: what it now does differently, including what it does not say.
2. **Name the one fact it is safe because of**, such as "this only drops entries that are already dead". If that
   fact holds, most risks fall at once. Spend your time there, not on a long list of maybes.
3. **Look where search stops:** serialized fields, schemas, database readers, configuration, feature flags,
   generated files, other languages and repositories, the pinned version of a library and its source, and order
   of events: startup, async completion, retries, caches, teardown.
4. **Prove the fact by running the real code**, with a script or existing test that fails loudly if you are wrong.
   Say how far you got: *asserted*, *cited* (file:line), *walked through*, *ran it*, *reproduced in the running
   system*. Below *ran it*, call the fact **unproven**. If the probe needs writes or access you lack, give the
   author the exact check.
5. **Rate each risk** by likelihood and cost, with a real file:line. An empty search proves only that nothing
   matched where you looked.

Report what changes, the one fact with its proof or "unproven", the confirmed risks, the risks you cleared and why,
and the cheapest test that would catch the real bug before merge. This is not a review of record.

[Credit](../pstack-provenance.md).
