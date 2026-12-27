# Tie a file to its guide

Commit `docs/knowledge/docs-as-code.yaml` on the base branch before enabling
the check. Replace both example paths with tracked files. Use an exact source
path for each tie. A trailing slash gives a directory warning only.

```yaml
version: 1
mappings:
  src/export.py: [docs/export.md]
```

Add this step to a required job that runs on every pull request. Check out
the proposed merge with full history and local blobs for both revisions.
Use an isolated environment with the trusted, hash-pinned machinery release
and dependencies. A checkout of the proposed code must never supply the checker.

```yaml
- name: Check tied documents
  if: github.event_name == 'pull_request'
  env:
    PR_HEAD: ${{ github.event.pull_request.head.sha }}
  run: |
    set -euo pipefail
    read -r -a parents <<< "$(git show -s --format=%P "$GITHUB_SHA")"
    [[ ${#parents[@]} == 2 && ${parents[1]} == "$PR_HEAD" ]]
    .venv/bin/python -I -m lu_machinery.docs.policy \
      --base "${parents[0]}" --head "$GITHUB_SHA" --json | sed 's/#/\\u0023/g'
```

Before enabling, replay the last hundred merges against their first parents.
For history before adoption, add the same settings to both trees in a scratch
copy. Inspect every refusal. At most five percent of refusals may be wrong.
Time the whole step and keep it under a minute. Prove a code-only edit fails
and names the guide, then edit the guide in the same change and prove it passes.

For unchanged behaviour, give one `Doc-Impact: none (<reason>)` commit trailer
for independent review. See [the policy](docs-as-code.md) for coverage roots,
reviewed exceptions and generated tables.
