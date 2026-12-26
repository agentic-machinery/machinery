# Publish the lesson site

Before publication, run page proof on the main server with the product checkout set to the lesson site.
Check the local record with `--page`, or check the changed pages at a pull request's head with `--pr`.

```sh
.venv/bin/python -I -m lu_machinery.ops.page_proof --page a1/lesson-05
.venv/bin/python -I -m lu_machinery.ops.page_proof --pr 14689
```

Read the step table. Exit 0 means every applicable step has proof. Exit 1 names missing work.
Exit 2 means the answer is unknown. Restore access to the evidence before trying again.
Neither command publishes or changes page history.

Keep each original teacher answer on its own line, in order. Supply the task ID for one reading
or a list in the same order for several. Older records without `task` use the answer hashes.
For each review, include the page, step and fingerprint in the brief and post the reviewer's exact
answer as the GitHub verdict. Keep the comment link and creation time. For sound, use the dispatch
task ID as runner and its nonce as run ID. Include `Sound run: <run_id> <sound_sha256>` on a line
in the sound task's answer and in the final verdict.

After the site's build and reading checks pass and the operator authorizes publication, use the
existing publisher with `workflow-run --workflow deploy-pages.yml --ref main` for the lesson site.
It compares main with the last successful Pages deployment and checks only new or changed pages.
It records the proved runs in page history and refuses missing or unreadable evidence. A code-only
difference needs no page records. Verify the live site separately after deployment.
