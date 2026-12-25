# Documentation rules for changes

Before accepting a change to a workflow, decision or mapping, run the base
revision's checker against the proposed merge commit.

```sh
.venv/bin/python -m lu_machinery.docs.policy --base origin/main --head HEAD --json
```

Supply the trusted base SHA in CI. Both trees must be available locally.
The command reads Git objects, so unstaged edits cannot hide a deletion.
It writes no repository files. Exit 1 means a policy violation, 2 invalid
arguments and 3 missing Git data. Warnings leave the exit code unchanged.

Start with `version: 1` in `docs/knowledge/docs-as-code.yaml`.
Map a file or a directory ending in `/` to a list of document paths under
`mappings`. The `tables` map uses workflow kinds as keys. List paths to omit
from coverage under `exclusions`. All paths are relative to the repository.
The workflow reader validates `plans/workflow/<kind>.json` in both commits.

## Changing a decision

Use only `docs/decisions/decisions.yaml`. Keep the existing `decisions` list
and its id, title, date and status fields. For a standing owner decision set
`authority: owner`, write the neutral rule in the title, give a source
`link` (HTTPS or a quoted issue number), list paths in `applies_to` and set
`review_by` to an ISO date. An overdue review warns and the rule stays active.
Older records with `expires` remain readable. A review may move forward.

To supersede a rule, add a new active decision with its own date, link and
review date. List exactly the affected keys in its `replaces` field, for example
`["decision:dec-003", "step:guide:proof"]`. Keep the former decision with
`status: superseded` and `superseded_by` pointing to the new id. The checker
also reports keys for changed workflows, mappings, tables and exclusions.
Use `exclusion:<path>` for either adding or removing a coverage exception.
Reordering existing steps requires a `workflow:<kind>` decision.
A link covers only the named obligations in the change that introduces it.
Reviewers verify the source and rationale. Changing a proof requires that
review even when the new proof appears stronger.
