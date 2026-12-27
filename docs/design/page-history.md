# Page history

The Monitor page `/pages`, "How each page was made", shows every lesson, life and history lesson with the
steps of its making: what is planned, what really happened, the difference and what comes next. A reader can ask the coordinator for work on one page.
See agentic-machinery/machinery#2805.

| Address | Shows |
| --- | --- |
| `/pages` | All pages. Those that wait for something come first. `kind`, `state` and `find` hold the filters. |
| `/pages?page=a1/lesson-01` | One page: its steps, proofs, next action and place in the plan, the files and the site. |
| `/pages?view=steps` | The planned steps of each kind of page. |
| `/pages?view=plan` | Where the plan, the files and the public site differ. |

## Workflow records

- `GET /api/state/pages/v1` lists all pages. `?kind=` and `?missing=` filter it.
- `GET /api/state/page/v1/{kind}/{slug}` gives one page with its orders, points and agent runs. It answers
  404 for a page without a record and 503 while the first records are collected.

Both serve a stored snapshot, collected every 3 minutes from the step files in the content repository
(`plans/workflow/*.json`), the proof files, the Git history and the task records. The program works the
actual state out from proofs. Nobody types it in.

The collector writes the overview, the seat summary and each page’s detail together in one transaction.
The parent record holds the fields needed to sort, filter and count pages. A long history belongs only to
its page. The response size limit still applies to every HTTP answer. Older snapshots with all pages in
one record stay readable until the next successful collection. If a listed detail is damaged, the Monitor
refuses requests for that page until it has the full record again.

### What the reader sees first

The page shows its stored detail as soon as it arrives. The live view and request history load independently.
A late request response cannot replace a newer page. A1 lessons carry their lesson number and sort by number
in the overview and work list.

While the list is visible it reads `GET /api/state/page-live/v1` every five seconds. This local view adds the
current checkout revision, last successful deployment, open pull requests and public worker activity between
snapshots. GitHub discovery shares the detail reader’s 30-second interval. Allow for the read itself and up to
five more seconds for display. If GitHub limits reads the view shows the source status. The stored list stays
available when activity cannot be read.

### The open page

`GET /api/state/page-live/v1/{kind}/{slug}` gives one page as it is now. An open page asks every 5 seconds while it
is visible, with the revision it shows. When nothing changed the answer holds only the times and the sources.
`lu_machinery/api/page_live.py` collects that one page again when the task records, the reviews, the messages or our
files moved. It writes nothing: the collection of all pages keeps the permanent records.

- A page in work has a row for what is public now and a row for each open pull request that changes its files. The
  same program counts both. For the new version the files of the pull request lie over the merged ones. It cannot
  be published or looked at before the merge, so those steps stay open.
- A row has no count until all its files are read. The reader uses the pull request head in Git when
  available, including the original audio and picture bytes, and falls back to GitHub for missing inputs.
  A merged version stays until its files are in our copy.
- GitHub is read every 30 seconds in the background, and only while somebody looks. The answer never waits for it.
- `sources` names our files, the task records, the messages and GitHub, each with the time of its last good read.
  The page names a late or silent source with its age and keeps the last answer from it.
- `running` names each task, check, merge queue entry and publication that runs now for the public page or a new
  version: who, since when and what it waits for. A step that waits for a person says so. An empty list means that
  nothing runs, and the page says that.
- `changes` lists the changes of state, the newest first, each with its time and author. A failed or repeated try,
  also in the merge queue, stays in the list with its reason. What GitHub said about a pull request stays there
  after it was merged or closed, for two days or until the Monitor starts again.
- The open page reads the last publications of the site. When one of them has the commit of the page, the page says
  since when this version is public. That is no look at the public page: the step `live_check` keeps its own proof.
- A new version shows its own number when its files carry one (`site/page-versions`).
- A page without a step file (KubeDojo) has no live view. The page then shows the stored records.

For a published edition, `publication` gives the publisher’s checked commit and results, including checks with
no separate step in the plan. A later unrelated merge keeps those results. During a pending deployment the
public version still comes from the deployed index. For a public A1 lesson the number comes from the rendered
footer when the date and change match. A failed or mismatched read leaves the number unknown.

A checked step keeps the time of the approval that the page's reading record links for it. A later approval of
the same text confirms the step and does not move it. The owner's approval of an A1 lesson counts only for the
recordings it names (`sound_sha256`). Then it may also be older than a repeated final reading. Every other step keeps
the order of the plan. Owner reading can follow publication and does not hold up release readiness.

When the reading record links the approval of a step, that approval decides: its pull request and its time. The pull
request may bring new proofs without a change of the text. When no approval is recorded there up to that time, the
step is open, and no other pull request takes its place. A repeated approval of the same text, or a list of repairs
without a repair, does not outdate a reading. The record of the edition (`site/page-versions`) is written after the
publication, so the look at the public page does not wait for it.

## Which pages are here

The lives, the lessons of the history course, the lessons of the new A1 course and the KubeDojo modules. The
courses from before this workflow will be retired and are not shown or counted. For A1,
`plans/a1-course/lessons.tsv` names the lessons. The old A1 course has the same address, so a public page or a
receipt never adds a lesson. If the list cannot be read, the lessons with files in the new course remain. Any
other page answers 404.

## KubeDojo

The same refresh reads KubeDojo’s content coverage report and checks the local review ledger,
page bytes and citation seed. English and Ukrainian have separate entries. Search by title or route.
The live link needs a recorded deployment check. A lab exemption appears as **No lab required**.

Readiness needs all applicable checks and the service’s final acceptance, including any split-page
decision. The current report cannot bind a translation to both revisions, so fidelity remains
unknown. Missing, ambiguous or stale evidence cannot grant readiness. If the report is unavailable,
the page files remain visible and the checks show as unknown. The Monitor never runs content scripts
or includes private review references in these rows.

## Rules of the page

- An unknown value shows its reason. A reason code without plain words shows the text of the record.
- When a call fails, the last answer stays, with its time and the reason. An old answer says that it is old.
- The first view has no task names and no codes. They are under "Details".
- A new step needs no change here: it shows the title from its step file. `STEP_NAMES` in
  `lu_machinery/api/dashboards/pages.html` only shortens names, and `REASONS` puts codes into plain words.


## Requests on one page

Choose **Do it again** beside a step, **Repair this page** for open work or **Report a fault**.
Read the preview, add a note (required for a fault), then confirm or cancel. Escape closes the preview.
The coordinator decides whether to start work. A request cannot publish, approve, accept an exception
or record an owner reading.

**Ordered** means Fleet Comms recorded the request at the time shown. The receipt is separate from the
step's proof. Reading or acknowledging mail doesn't start a step. When taking the work, the coordinator
checks the current plan and any withdrawal, then uses the task ID and page label in the message.
Only that page-labelled task can show the request as running or finished. A failed task keeps its result.
Completing a task does not replace the required workflow proof.

**Stop** withdraws mail that nobody has claimed. Once the coordinator may have seen the request, Stop
asks them to withdraw unstarted work or stop work safely. It never interrupts a task or undoes a change.

### Request records

- `GET /api/state/page-requests/v1/{kind}/{slug}` reads the page's Fleet receipts without message text.
  Reloading the page sends nothing. The stored workflow and its evidence refresh independently.
- `POST` to the same address accepts a JSON request with a random request ID. Retrying the same request
  returns its receipt. Stop names the original ID. The separate Stop receipt links back to that request.
  The limit is 20 new requests across all pages in a rolling hour, including Stop.
- Both calls use the Monitor browser and local access checks. These cannot prove who sent a request.
  The fixed recipient is `claude-cto`. The message identifies the sender as unverified and puts the
  note in a JSON quotation. The note can contain up to 1,000 characters and grants no authority.
- A missing or stale workflow prevents new work requests. Stop still works from the Fleet record.
  Older snapshots without step eligibility cannot request those steps. If Fleet is unavailable the page
  keeps its workflow and warns that it cannot confirm requests.
