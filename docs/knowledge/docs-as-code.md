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

## Where a new document goes

Put a document for one module in a `README.md` beside its code in the same
folder; no settings entry is needed. Keep a runbook spanning several parts in
`docs/` and tie it in `docs/knowledge/docs-as-code.yaml`; existing documents
stay in place. A `README.md` at the root, under `docs/` or `tests/`, or only in
a parent folder does not count. Where a file has both a `README.md` and a
settings entry, the entry counts in `policy` (it is a protected tie); otherwise
a stale `README.md` warns, and `order_docs.deliver` sends it with write orders.

## Finding and updating a document

Run `.venv/bin/python -m lu_machinery.docs.find --file src/main.py --json`
from a checkout to see the file's documents and active decisions at HEAD.
Use `kind: standing` for a review date or `kind: technical` for an expiry.
Existing decisions without a kind keep their date convention.

Change each exactly mapped document with its code. The YAML header block of
a document never counts as a document change. The checker splits the body
into blocks (paragraph, list item, table row, code block) with white space
and line breaks normalised. A changed, added or removed block counts
automatically only if it contains no digit and no English month name, before
and after. When every changed block contains a digit or a month name, update
the document and add a single commit trailer
`Doc-Impact: <what changed and why it is enough>`, which the reviewer
confirms. If behaviour stayed the same, use a single commit trailer such as
`Doc-Impact: none (renamed a local variable)`. The reviewer must confirm the
reason. A directory match warns. On a rename or split, move the mapping to the new files in the same change
and update the document. When a mapped file is retired outright with no new
place, remove its mapping and link a replacement decision or give a
reviewer-confirmed `Doc-Impact: none (<reason>)` line. Deleting a path while
leaving its mapping behind fails.

List source directories with trailing slashes under `code_roots`. Each
unmapped file directly under a root counts as one part. Deeper files count
once per immediate directory. The checker computes both counts from Git.
A new undocumented part always fails. For changes to older undocumented
parts, update the document for just the affected part, adding at most one
new document per part, and map it in the settings.

Use `--base origin/main --warn-legacy` during adoption. The default check
refuses changes to an already undocumented part. With this option, those
reminders become warnings, including when a file disappears. Reviewers
still check whether changed behaviour needs a guide. Add an exact mapping
as each guide is repaired. From then on the file requires a document
update or a reviewed reason, even with the option. New undocumented parts,
missing documents and unapproved weakening of mappings, decisions or
workflow steps still fail.

Only ordinary code listed under `deferrable` in the trusted base is eligible
for an urgent deferral. List repository-specific safety and publication paths
under `protected`. They cannot be deferred, and the same holds for workflow
definitions and the security review inventory. Eligibility
needs a linked decision naming `deferrable:<path>`. Under `deferrals`, map
the eligible path to `owner`, `reason` and `due` (an ISO date within seven
days). Remove the entry when the document lands.

## Delivering onboarding and runbooks with an order

List optional `dispatch_injection` rules in `docs/knowledge/docs-as-code.yaml`
so workspace-write tasks receive their role onboarding page and runbooks at
task start without searching the repository. Each entry names `role`,
`path_globs` (using the catalogue glob dialect), and an `onboarding` path
and/or `runbooks` list. When any owned path of a non-orchestrator write task
matches a rule, `lu_machinery.docs.order_docs.deliver` reads those files from
the primary repository checkout (refusing missing files, symlinks, and
oversized documents) and appends them to the task prompt. If a delivered page's
YAML front matter declares `last_verified` and `review_in_days` whose review
date has passed, the task still starts with a visible review-date note.

## Generating a step table

For a workflow named guide, map `guide` to a list of Markdown documents
under `tables`. Place the markers
`<!-- BEGIN GENERATED: workflow-steps src="plans/workflow/guide.json" -->`
and `<!-- END GENERATED: workflow-steps -->` in each listed document (a
document may hold separate marked blocks for multiple workflows), then run:

```sh
.venv/bin/python -m lu_machinery.docs.policy --table guide --write
.venv/bin/python -m lu_machinery.docs.catalogue workflow-tables --write
```

Omit `--write` on `policy --table guide` to print the generated block to
stdout, or run `catalogue check` to verify every declared table in Git's
index against its local workflow JSON. Both `--write` and `catalogue
workflow-tables` read `docs/knowledge/docs-as-code.yaml` and
`plans/workflow/<kind>.json` from Git's index (stage workflow edits first).
The phase column separates proof before publication from the later check of
the live page; a post-publication step cannot reuse a pre-publication proof
file. A changed or missing table fails. Keep required steps out of sections
that describe optional or skipped work.
