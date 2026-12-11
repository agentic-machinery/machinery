# Release status in Monitor

Open **Releases** (`/releases`) and choose a version to see its pipeline. Use **Older releases** to browse earlier versions and **Refresh** to read the current status again.

`GET /api/releases/v1?page=1` returns up to ten release records and `next_page` when GitHub has another page. `GET /api/releases/v1/{version}` reads one version, such as `0.1.112`. Both include the release's source commit, publication time, wheel SHA-256, contract canary results by route, and pipeline stages. Stage times are in UTC. An unknown time or absent public evidence link is `null`.

| Stage | Evidence |
| --- | --- |
| Release cut | Published GitHub release. A prerelease is pending and a withdrawn prerelease is failed. |
| Infra pin, product adopt, and post-release PRs | GitHub PRs matched to the release version. A draft is pending, an open PR is running, a merged PR is done, and a PR closed without merge is failed. |
| Rehearsal accepted | A successful rehearsal confirms that the second server verified the accepted wheel set. |
| Rehearsal run | The latest readable rehearsal result for the release version and wheel digest. |
| Installed | The release version matches Monitor's installed machinery distribution. |

`Unknown` means Monitor lacks evidence for that stage. This can occur before a PR appears in GitHub search, before the second server reports a result, or after a later release replaces the reported rehearsal or installed version. The GitHub release list covers cuts that reached publication.
