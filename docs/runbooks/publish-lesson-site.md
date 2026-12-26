# Publish the lesson site

Before publication, run page proof on the main server with the product checkout set to the lesson site.

```sh
.venv/bin/python -I -m lu_machinery.ops.page_proof --page a1/lesson-05
.venv/bin/python -I -m lu_machinery.ops.page_proof --pr 14689
```

Exit 0 proves all applicable steps. Exit 1 names missing work. Exit 2 means unknown. Restore evidence access before retrying. Neither command changes history or publishes.

Keep each original teacher answer on its own line. Give one task ID or a list in the same order.
Older records without `task` use answer hashes. Include page, step and fingerprint in review briefs.
Post the exact reply as the GitHub verdict and keep the link and time. For sound, use the dispatch
task ID as runner and its nonce as run ID. Include `Sound run: <run_id> <sound_sha256>` on a line
in the sound answer and final verdict. Record independent Ukrainian approval on the final PR head.

After site checks and operator approval, use the lesson site publisher with
`workflow-run --workflow deploy-pages.yml --ref main`. It checks pages changed since the last
successful Pages deployment, records proof in page history and refuses missing or unreadable proof.
A code-only difference needs no page records. Verify the live site separately.
