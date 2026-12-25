# Page history

The Monitor page `/pages`, "How each page was made", shows every lesson, life and history lesson with the
steps of its making: what is planned, what really happened, the difference and what comes next. It only
reads. Card: agentic-machinery/machinery#2805.

| Address | Shows |
| --- | --- |
| `/pages` | All pages. Those that wait for something come first. `kind`, `state` and `find` hold the filters. |
| `/pages?page=a1/lesson-01` | One page: its steps, proofs, next action and place in the plan, the files and the site. |
| `/pages?view=steps` | The planned steps of each kind of page. |
| `/pages?view=plan` | Where the plan, the files and the public site differ. |

## The two calls

- `GET /api/state/pages/v1` lists all pages. `?kind=` and `?missing=` filter it.
- `GET /api/state/page/v1/{kind}/{slug}` gives one page with its orders, points and agent runs. It answers
  404 for a page without a record and 503 while the first records are collected.

Both serve a stored snapshot, collected every 3 minutes from the step files in the content repository
(`plans/workflow/*.json`), the proof files, the Git history and the task records. The program works the
actual state out from proofs. Nobody types it in.

## Rules of the page

- An unknown value shows its reason. A reason code without plain words shows the text of the record.
- When a call fails, the last answer stays, with its time and the reason. An old answer says that it is old.
- The first view has no task names and no codes. They are under "Details".
- A new step needs no change here: it shows the title from its step file. `STEP_NAMES` in
  `lu_machinery/api/dashboards/pages.html` only shortens names, and `REASONS` puts codes into plain words.
