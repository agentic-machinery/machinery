# Regular prompts

`batch_state/regular-prompts/calendar.json` says which regular prompt runs when, with which model, and what came of it.
The coordinator's starter, the alarm and the Monitor read it through `lu_machinery/regular_prompts.py`. It never goes to Git.

```bash
.venv/bin/python -I -m lu_machinery.regular_prompts check   # validate the file, name what is late
.venv/bin/python -I -m lu_machinery.regular_prompts set learner-walk '{"next": "2027-01-02"}' --why "owner, 26 December"
.venv/bin/python -I -m lu_machinery.regular_prompts set learner-walk '{"worth": "high", "short": "11 mistakes found"}' --run 2027-01-02 --why "report read"
.venv/bin/python -I -m lu_machinery.regular_prompts export-page --out prompts.html   # the Monitor page /prompts as one file
```

The page and `GET /api/state/prompts/v1` show the calendar without task names, servers, accounts and private projects. The one
file also has the links of the surprises, so it belongs on the owner's private page only.

- `list` goes first, in its order; an entry stays until its run has ended. Then every prompt with `"when": "date"`, from
  `next` on in steps of `every` (`{"days": 7}` or `{"months": 1}`). `reason`, `hand` and `stopped` never start by themselves.
- `tick` is for the starter: it starts the first of `start_one_of` that it has room for and asks again.
- Only the newest date runs. A failed run is not repeated by itself: for another try set `{"again": {"run": "2027-01-02", "shift": 2}}`.
- `not_with` keeps two prompts apart. `after` lets a prompt wait while the named one is due or running, never in a circle.
- The model changes: of `families`, the one that waited longest goes first and the family of the last run is left out.
- `order` names a file below the same folder. `tick` fills `{{task}}`, `{{run}}` and `{{last_task}}`, adds the line
  `Page: prompt/<id>` (to the orders of the list too) and writes `made/<task>.md`. New words are a new dated file.
- A run counts as reported when `set` gives it words (`short`, `text`, or the `title` of a surprise). Words are a whole report:
  they replace the result, worth, findings, verdict and link written before. Names of fields nobody knows are refused.

## Late

`regular-prompts-late` opens one case for each prompt, for `claude-cto`, and `regular-prompts-calendar` the last one:

| Reason | Meaning | What to do |
| --- | --- | --- |
| `prompt_late` | Due for more than one day (weekly) or three (others) and not started | `starter.json` says why it waits |
| `starter_silent` | Something is due and the starter has not looked for an hour | Start the starter again |
| `result_missing` | A run ended a day ago and nothing is written about it | Read the report and `set` the result |
| `history_unreadable` | The runs of a prompt cannot be read, so it does not start | Repair or restore the file |
| `calendar_unusable` | The calendar is missing or damaged, so nothing starts | `check` names the fault; restore the backup. Open cases stay open |
