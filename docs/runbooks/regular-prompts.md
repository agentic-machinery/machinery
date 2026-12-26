# Regular prompts

The calendar `batch_state/regular-prompts/calendar.json` says which regular prompt runs when, with which model, and what
came of it. The coordinator's starter, the alarm `regular-prompts-late` and the Monitor read it through
`lu_machinery/regular_prompts.py`. It is private state: it is backed up and never goes to Git.

```bash
.venv/bin/python -I -m lu_machinery.regular_prompts check   # validate the file, name what is late
.venv/bin/python -I -m lu_machinery.regular_prompts tick    # for the starter only: what may start now
.venv/bin/python -I -m lu_machinery.regular_prompts set learner-walk '{"next": "2027-01-02"}' --why "owner, 26 December"
.venv/bin/python -I -m lu_machinery.regular_prompts set learner-walk --run 2027-01-02 --why "report read" \
  '{"worth": "high", "short": "11 mistakes found on 20 pages", "findings": {"reported": 11, "confirmed": 11, "false_alarms": 0}}'
```

## What starts

- `list` goes first, in its order: runs without a date of their own. Then every prompt with `"when": "date"`, from `next`
  on in steps of `every` (`{"days": 7}` or `{"months": 1}`). `reason`, `hand` and `stopped` never start by themselves.
- The name of a dated run is `prompt-<id>-<YYYYMMDD>`. A name that the task store or the permanent history
  (`batch_state/page-history/prompt/<id>.json`) knows is never offered again. A record that cannot be read holds the
  prompt back (`not_readable`).
- A run that failed is not repeated by itself. For another try set `{"again": {"run": "2027-01-02", "shift": 2}}`.
- `not_with` keeps two prompts apart. `after` lets a prompt wait while the named one is due or running.
- The model changes: among `families`, the one that waited longest goes first and the family of the last run is left out.

## The order of a dated prompt

`order` names a file below `batch_state/regular-prompts/`. `tick` fills `{{task}}`, `{{run}}` and `{{last_task}}`, adds the
line `Page: prompt/<id>` and writes the result to `made/<task>.md`. The line `X-Agent: AGENT/{{task}}` stays open for the
starter, which knows the account. New words are a new dated file; the old one stays.

## Late

`regular-prompts-late` opens a case for `claude-cto` when:

| Reason | Meaning | What to do |
| --- | --- | --- |
| `prompt_late` | Due for more than one day (weekly) or three days (others) and not started | Read `waiting` in `starter.json`: it says why |
| `starter_silent` | Something is due and the starter has not looked for an hour | Start the starter again |
| `result_missing` | A run ended more than a day ago and nothing is written about it | Read the report and `set` the result |
| `history_unreadable` | The history of a prompt cannot be read, so it does not start | Repair or restore the file |
| `calendar_unusable` | The calendar is missing or damaged, so nothing starts | `check` names the fault; restore it from the backup |
