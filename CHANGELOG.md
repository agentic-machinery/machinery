# Changelog

All notable changes to lu-machinery are listed here, newest first. The format
follows [Keep a Changelog 1.1.0](https://keepachangelog.com/en/1.1.0/) and
the project uses [Semantic Versioning](https://semver.org/spec/v2.0.0.html).
The release command (`docs/release.md`) generates each section from the
titles of the PRs merged since the previous release; worker PRs do not edit
this file.

## [Unreleased]

<a id="v0.1.197"></a>
## [0.1.197] - 2027-01-02

### Added

- Gate KubeDojo exam-version baseline lesson exception on deletion-only diff ([#4320](https://github.com/agentic-machinery/machinery/pull/4320))

### Fixed

- Bound failed OpenCode API credit runs using recorded step_usage ([#4321](https://github.com/agentic-machinery/machinery/pull/4321))

<a id="v0.1.196"></a>
## [0.1.196] - 2027-01-02

### Changed

- Replace frozen lock and detach waits with event sync ([#4315](https://github.com/agentic-machinery/machinery/pull/4315))
- Pass explicit check=False on PLW1510 test subprocess calls ([#4317](https://github.com/agentic-machinery/machinery/pull/4317))

### Fixed

- Guard unhashable JSON fields in runtime_router membership checks ([#4313](https://github.com/agentic-machinery/machinery/pull/4313))
- Narrow provider response and cache data in subscription_usage ([#4314](https://github.com/agentic-machinery/machinery/pull/4314))
- Narrow optional plan and occupant kind in occupancy and fleet_workers_collect ([#4316](https://github.com/agentic-machinery/machinery/pull/4316))

<a id="v0.1.195"></a>
## [0.1.195] - 2027-01-02

### Added

- Pack settled .artifacts files with zstd and hard-link large duplicates ([#4283](https://github.com/agentic-machinery/machinery/pull/4283))
- Register KernelDiskError alert copy and owner ([#4292](https://github.com/agentic-machinery/machinery/pull/4292))
- Prefer eligible outside reviewer before mixed-family pair and add Anthropic+Google fallback ([#4282](https://github.com/agentic-machinery/machinery/pull/4282))
- Inject live worker runtime limits at launch ([#4296](https://github.com/agentic-machinery/machinery/pull/4296))
- Prepare Monitor for shared Grok 5 subscription ([#4297](https://github.com/agentic-machinery/machinery/pull/4297))
- Allow same-model red-team review on KubeDojo lesson pages (#4300) ([#4303](https://github.com/agentic-machinery/machinery/pull/4303))

### Changed

- Take software and sign-in pages only from the source ([#4287](https://github.com/agentic-machinery/machinery/pull/4287))
- Require After the merge line in PR body template ([#4291](https://github.com/agentic-machinery/machinery/pull/4291))
- Freeze pack.datetime in scheduled hook CLI test ([#4298](https://github.com/agentic-machinery/machinery/pull/4298))
- Use deterministic mid-day UTC clock in handover fixture ([#4299](https://github.com/agentic-machinery/machinery/pull/4299))
- Convert PT009 assertions in test_digest_codex_rollout ([#4302](https://github.com/agentic-machinery/machinery/pull/4302))
- Replace timer-poll waits in claudex supervisor tests ([#4304](https://github.com/agentic-machinery/machinery/pull/4304))
- COMPUTE WINS — reuse routing lookups within a sweep ([#4309](https://github.com/agentic-machinery/machinery/pull/4309))
- Replace timer-poll and sleep waits in single-flight, periodic refresh, and orient warmer tests ([#4306](https://github.com/agentic-machinery/machinery/pull/4306))
- Add AC-06 readiness-probe slot-loss regressions ([#4312](https://github.com/agentic-machinery/machinery/pull/4312))

### Fixed

- Disable auto-maintenance in _verification_git ([#4284](https://github.com/agentic-machinery/machinery/pull/4284))
- Disk census works when /home is a disk of its own ([#4286](https://github.com/agentic-machinery/machinery/pull/4286))
- Drain detached refresh threads and disable background loops in lifespan tests ([#4293](https://github.com/agentic-machinery/machinery/pull/4293))
- Block sudo for lesson workers ([#4294](https://github.com/agentic-machinery/machinery/pull/4294))
- Block sudo for lesson workers ([#4294](https://github.com/agentic-machinery/machinery/pull/4294))
- Remove cross-job hard-linking from nightly packer and fix N1/N2 ([#4288](https://github.com/agentic-machinery/machinery/pull/4288))
- Enforce core.fsync=all and core.fsyncMethod=batch across isolated Git writers ([#4290](https://github.com/agentic-machinery/machinery/pull/4290))
- Narrow optional mappings and lists in fleet_router ([#4305](https://github.com/agentic-machinery/machinery/pull/4305))
- Narrow optional mappings and types in state_router ([#4307](https://github.com/agentic-machinery/machinery/pull/4307))
- Guard unhashable JSON fields in orient_steering membership checks ([#4311](https://github.com/agentic-machinery/machinery/pull/4311))
- Reserve monthly API credit for concurrent jobs and Sol reviews ([#4310](https://github.com/agentic-machinery/machinery/pull/4310))

<a id="v0.1.194"></a>
## [0.1.194] - 2027-01-01

### Added

- Share unchanged checkout files via reflink seed ([#4281](https://github.com/agentic-machinery/machinery/pull/4281))

### Changed

- Stabilize Comms input to settlement privacy scrapes ([#4280](https://github.com/agentic-machinery/machinery/pull/4280))

### Fixed

- Fall back to claude-cto for overdue kept runs ([#4278](https://github.com/agentic-machinery/machinery/pull/4278))

<a id="v0.1.193"></a>
## [0.1.193] - 2027-01-01

### Added

- Unify Sol compaction handoff and pass model_auto_compact_token_limit ([#4275](https://github.com/agentic-machinery/machinery/pull/4275))
- Set Claude coordinator autoCompactWindow to 400K and post-4th-compaction limits ([#4277](https://github.com/agentic-machinery/machinery/pull/4277))

<a id="v0.1.192"></a>
## [0.1.192] - 2027-01-01

### Added

- Open the seat for Grok 5, closed until its name is observed (#3980) ([#4259](https://github.com/agentic-machinery/machinery/pull/4259))

### Fixed

- Show a pool as watch only when its row says so (#3980) ([#4260](https://github.com/agentic-machinery/machinery/pull/4260))
- Preserve incomplete partial clones without failing hourly sweep ([#4256](https://github.com/agentic-machinery/machinery/pull/4256))
- Stop telling the CTO seat to start work nobody ordered ([#4269](https://github.com/agentic-machinery/machinery/pull/4269))

<a id="v0.1.191"></a>
## [0.1.191] - 2027-01-01

### Fixed

- Give the prompt page test a whole fixed clock (#3980) ([#4262](https://github.com/agentic-machinery/machinery/pull/4262))
- Allow already-public link repairs in head_review ([#4266](https://github.com/agentic-machinery/machinery/pull/4266))

<a id="v0.1.190"></a>
## [0.1.190] - 2027-01-01

### Changed

- Keep temporary Gemini pins local to their tests ([#4238](https://github.com/agentic-machinery/machinery/pull/4238))
- Identify fixed provider names in shared launch policy ([#4237](https://github.com/agentic-machinery/machinery/pull/4237))
- Check configured Claude logins at launch ([#4241](https://github.com/agentic-machinery/machinery/pull/4241))
- Bind AGY sandbox launches to configured accounts ([#4246](https://github.com/agentic-machinery/machinery/pull/4246))
- Distinguish launch and usage fields from account settings ([#4251](https://github.com/agentic-machinery/machinery/pull/4251))
- Record the 31 December 20:00 UTC observation ([#4252](https://github.com/agentic-machinery/machinery/pull/4252))

### Fixed

- Retain safe scan and GitHub diagnostics for failed writer checks ([#4229](https://github.com/agentic-machinery/machinery/pull/4229))
- Show the verified stream owner of a foreign issue ([#4240](https://github.com/agentic-machinery/machinery/pull/4240))
- Make scheduled and manual branch cleanup report only ([#4243](https://github.com/agentic-machinery/machinery/pull/4243))
- Keep coordinator children out of owner priority ([#4244](https://github.com/agentic-machinery/machinery/pull/4244))
- Require verified recovery before retiring closed PR heads ([#4245](https://github.com/agentic-machinery/machinery/pull/4245))
- Recognize a published two-PR stack at settlement ([#4247](https://github.com/agentic-machinery/machinery/pull/4247))
- Honor Codex subscription removals in reviews and Monitor ([#4248](https://github.com/agentic-machinery/machinery/pull/4248))
- Register open-model-data and epics overflow roots ([#4250](https://github.com/agentic-machinery/machinery/pull/4250))
- Name the reading that keeps a job waiting for a server ([#4254](https://github.com/agentic-machinery/machinery/pull/4254))
- Keep the Monitor's background reader far below its time limits ([#4253](https://github.com/agentic-machinery/machinery/pull/4253))
- Support cross-mount site_deps and mounts above checkouts ([#4255](https://github.com/agentic-machinery/machinery/pull/4255))
- Give read-only Gemini runs the worker Python and linked system tools ([#4258](https://github.com/agentic-machinery/machinery/pull/4258))

<a id="v0.1.189"></a>
## [0.1.189] - 2026-12-31

### Added

- Show stored daily visitors on Projects ([#4222](https://github.com/agentic-machinery/machinery/pull/4222))
- Explain the high open-file alert ([#4232](https://github.com/agentic-machinery/machinery/pull/4232))
- Link memory observations to starts and retries ([#4235](https://github.com/agentic-machinery/machinery/pull/4235))

### Changed

- Use configured models for admission, placement and launch ([#4218](https://github.com/agentic-machinery/machinery/pull/4218))
- Use catalog roles in review, orchestration and reports ([#4221](https://github.com/agentic-machinery/machinery/pull/4221))
- Select and bind configured Codex and AGY accounts ([#4228](https://github.com/agentic-machinery/machinery/pull/4228))

### Fixed

- Honor new handoffs in the first watched second ([#4215](https://github.com/agentic-machinery/machinery/pull/4215))
- Require a pacing slot when the usage database is busy ([#4214](https://github.com/agentic-machinery/machinery/pull/4214))
- Renew complete 0.9 proofs within the publication window ([#4216](https://github.com/agentic-machinery/machinery/pull/4216))
- Expire prepaid figures on their own display deadlines ([#4217](https://github.com/agentic-machinery/machinery/pull/4217))
- Retry a quarantine purge after a late borrower leaves ([#4219](https://github.com/agentic-machinery/machinery/pull/4219))
- Retain visitor days across GoatCounter snapshot ticks ([#4220](https://github.com/agentic-machinery/machinery/pull/4220))
- Keep KubeDojo smoke for the revision that passed ([#4223](https://github.com/agentic-machinery/machinery/pull/4223))
- Keep handoff answers out of a replacement prompt ([#4224](https://github.com/agentic-machinery/machinery/pull/4224))
- Explain failed Sources readiness checks without exposing replies ([#4226](https://github.com/agentic-machinery/machinery/pull/4226))
- Release SQLite connections when reader threads exit ([#4230](https://github.com/agentic-machinery/machinery/pull/4230))
- Release the disk alert lock when publishing finishes ([#4231](https://github.com/agentic-machinery/machinery/pull/4231))
- Prove published bases before sweeping bare partial clones ([#4225](https://github.com/agentic-machinery/machinery/pull/4225))
- Honor queued lease confirmations after resume ([#4233](https://github.com/agentic-machinery/machinery/pull/4233))

<a id="v0.1.188"></a>
## [0.1.188] - 2026-12-31

### Added

- Hold account verdict changes for an hour before notifying ([#4200](https://github.com/agentic-machinery/machinery/pull/4200))
- Start Ukrainian writers without any English and refuse unchecked readers ([#4188](https://github.com/agentic-machinery/machinery/pull/4188))

### Fixed

- Keep safe parts of coordinator reports visible ([#4202](https://github.com/agentic-machinery/machinery/pull/4202))
- Preserve hourly sweep totals and show both ledger timestamps ([#4201](https://github.com/agentic-machinery/machinery/pull/4201))
- Stop warning about a missing timer on CTO startup ([#4203](https://github.com/agentic-machinery/machinery/pull/4203))
- Accept verified weekly task results through day eight ([#4204](https://github.com/agentic-machinery/machinery/pull/4204))
- Report invalid_input dictionary status as a failure ([#4206](https://github.com/agentic-machinery/machinery/pull/4206))
- Count a captured lookup once after an interrupted metadata write ([#4205](https://github.com/agentic-machinery/machinery/pull/4205))
- Count report-only replies with explicit destinations ([#4208](https://github.com/agentic-machinery/machinery/pull/4208))
- Estimate page work only from readings approved on the recorded PR head ([#4210](https://github.com/agentic-machinery/machinery/pull/4210))
- Preserve completed digests and rank each new kind once ([#4209](https://github.com/agentic-machinery/machinery/pull/4209))

### Removed

- Retire the unused signal loop and keep live notifications ([#4207](https://github.com/agentic-machinery/machinery/pull/4207))

<a id="v0.1.187"></a>
## [0.1.187] - 2026-12-31

### Added

- Show per-edition steps, prompt language, and next version ([#4196](https://github.com/agentic-machinery/machinery/pull/4196))

<a id="v0.1.186"></a>
## [0.1.186] - 2026-12-30

### Added

- Let an old public life go public with a few judged sentences repaired ([#4191](https://github.com/agentic-machinery/machinery/pull/4191))

### Changed

- Record the 30 December 20:00 UTC observation ([#4190](https://github.com/agentic-machinery/machinery/pull/4190))
- Isolate load_samples state dir from tmp_path runtime-scratch (#3973) ([#4193](https://github.com/agentic-machinery/machinery/pull/4193))
- Keep the shared Monitor app across work and control-plane fixtures (#3973) ([#4195](https://github.com/agentic-machinery/machinery/pull/4195))

<a id="v0.1.185"></a>
## [0.1.185] - 2026-12-30

### Added

- Release backed-up ended task results behind a switch ([#4172](https://github.com/agentic-machinery/machinery/pull/4172))
- Compact two-line Budget page with attention-first accounts and closed lists (#3973) ([#4178](https://github.com/agentic-machinery/machinery/pull/4178))
- Allow private-gate brief read in shared body-read guard ([#4179](https://github.com/agentic-machinery/machinery/pull/4179))
- Add order titles, progress, and results to running and ended work ([#4176](https://github.com/agentic-machinery/machinery/pull/4176))
- Plain-language alert copy, owner marks, PublicSiteDown, and CtoCriticalIncident suppression ([#4183](https://github.com/agentic-machinery/machinery/pull/4183))

### Changed

- Compact terminal tmp-sweep ledger entries atomically ([#4170](https://github.com/agentic-machinery/machinery/pull/4170))
- Reuse borrowed-object walk per sweep window and name unreadable paths ([#4174](https://github.com/agentic-machinery/machinery/pull/4174))
- Surface non-blocking open notes in APPROVED comments ([#4181](https://github.com/agentic-machinery/machinery/pull/4181))

### Fixed

- Isolate and clean read-only boundary scratch (part 1 of 2) ([#4154](https://github.com/agentic-machinery/machinery/pull/4154))
- Ignore uv sdist cache empty .git markers in tmp_sweep (#3198) ([#4168](https://github.com/agentic-machinery/machinery/pull/4168))
- Grant read-only Claude reviews boundary scratch instead of artifacts (part 2 of 2) ([#4169](https://github.com/agentic-machinery/machinery/pull/4169))
- Bring home files a placed worker wrote to the server's task store ([#4166](https://github.com/agentic-machinery/machinery/pull/4166))
- Post one bounded journal entry per day in error_digest ([#4182](https://github.com/agentic-machinery/machinery/pull/4182))
- Raise PACE_WAIT_SECONDS to 900 for untimed callers ([#4186](https://github.com/agentic-machinery/machinery/pull/4186))

<a id="v0.1.184"></a>
## [0.1.184] - 2026-12-30

### Changed

- Give the primary-dirt audit tests long deadlines ([#4161](https://github.com/agentic-machinery/machinery/pull/4161))

### Fixed

- Keep the version when a repaired link holds an encoded "&" ([#4147](https://github.com/agentic-machinery/machinery/pull/4147))
- Leave refused starts out of the T3 worker view ([#4160](https://github.com/agentic-machinery/machinery/pull/4160))
- List published files of a large result instead of refusing it ([#4152](https://github.com/agentic-machinery/machinery/pull/4152))
- Skip stray entries in hands_serve list and tombstones ([#4163](https://github.com/agentic-machinery/machinery/pull/4163))
- Route routine protected drift to notice digest ([#4164](https://github.com/agentic-machinery/machinery/pull/4164))
- Wait for pacing slots without consuming read timeout ([#4167](https://github.com/agentic-machinery/machinery/pull/4167))
- Allow unheld dead sockets and pipes to clear ended scratch (#3198) ([#4165](https://github.com/agentic-machinery/machinery/pull/4165))

<a id="v0.1.183"></a>
## [0.1.183] - 2026-12-30

### Added

- Report idle Claude seats whose window cannot be read once per turn ([#4143](https://github.com/agentic-machinery/machinery/pull/4143))

### Changed

- Reduce CPU per placed relay request ([#4138](https://github.com/agentic-machinery/machinery/pull/4138))
- Keep the machinery cases that stood only in learn-ukrainian ([#4150](https://github.com/agentic-machinery/machinery/pull/4150))
- State language-lanes and forge-control rules neutrally ([#4155](https://github.com/agentic-machinery/machinery/pull/4155))

### Fixed

- Scan release archives and allowlist non-text binaries ([#4049](https://github.com/agentic-machinery/machinery/pull/4049))
- Recognize labelled Claude input borders in idle wake ([#4139](https://github.com/agentic-machinery/machinery/pull/4139))
- Avoid false push denials and resolve product venv in daily tool checks ([#4141](https://github.com/agentic-machinery/machinery/pull/4141))
- Pace bursts per caller without delaying landings ([#4132](https://github.com/agentic-machinery/machinery/pull/4132))
- The CTO starts in T3 Code with its real role file ([#4144](https://github.com/agentic-machinery/machinery/pull/4144))
- Record CI and review time for every delivered task ([#4148](https://github.com/agentic-machinery/machinery/pull/4148))
- Start a worker only when it fits under its own slice's limit ([#4149](https://github.com/agentic-machinery/machinery/pull/4149))
- Read only live and recent records for the T3 worker view ([#4145](https://github.com/agentic-machinery/machinery/pull/4145))
- Take back the scan of release archives (#4049) ([#4153](https://github.com/agentic-machinery/machinery/pull/4153))

<a id="v0.1.182"></a>
## [0.1.182] - 2026-12-30 [YANKED]

Withdrawn: release acceptance failed at tag and publish.

### Added

- Report idle Claude seats whose window cannot be read once per turn ([#4143](https://github.com/agentic-machinery/machinery/pull/4143))

### Changed

- Reduce CPU per placed relay request ([#4138](https://github.com/agentic-machinery/machinery/pull/4138))

### Fixed

- Scan release archives and allowlist non-text binaries ([#4049](https://github.com/agentic-machinery/machinery/pull/4049))
- Recognize labelled Claude input borders in idle wake ([#4139](https://github.com/agentic-machinery/machinery/pull/4139))
- Avoid false push denials and resolve product venv in daily tool checks ([#4141](https://github.com/agentic-machinery/machinery/pull/4141))
- Pace bursts per caller without delaying landings ([#4132](https://github.com/agentic-machinery/machinery/pull/4132))
- The CTO starts in T3 Code with its real role file ([#4144](https://github.com/agentic-machinery/machinery/pull/4144))

<a id="v0.1.181"></a>
## [0.1.181] - 2026-12-30

### Added

- Recognize same-folder module READMEs in policy and order delivery ([#4123](https://github.com/agentic-machinery/machinery/pull/4123))

### Changed

- Share waiting leads’ GitHub reads and wake on a worker’s first PR ([#4127](https://github.com/agentic-machinery/machinery/pull/4127))
- Reuse protected trees across lesson fetches ([#4115](https://github.com/agentic-machinery/machinery/pull/4115))

### Fixed

- Retry retained results after placement upgrades ([#4128](https://github.com/agentic-machinery/machinery/pull/4128))
- Preview manual branch cleanup and verify protection ([#4134](https://github.com/agentic-machinery/machinery/pull/4134))
- Verify the checkout without starting another collector ([#4135](https://github.com/agentic-machinery/machinery/pull/4135))
- Keep damaged records from blocking cleanup and release recovery ([#4129](https://github.com/agentic-machinery/machinery/pull/4129))
- Retry page messages when task privacy is undecided ([#4126](https://github.com/agentic-machinery/machinery/pull/4126))
- Check branch protection through REST on both reads ([#4136](https://github.com/agentic-machinery/machinery/pull/4136))
- Move confirmed tmpfs quarantine to disk and keep restore available ([#4133](https://github.com/agentic-machinery/machinery/pull/4133))
- Keep statistics refreshing during lesson checkout updates ([#4137](https://github.com/agentic-machinery/machinery/pull/4137))
- Separate refused starts from failed runs ([#4131](https://github.com/agentic-machinery/machinery/pull/4131))

### Removed

- Remove unused session and tmp-leak cleaners (#3198) ([#4125](https://github.com/agentic-machinery/machinery/pull/4125))

<a id="v0.1.180"></a>
## [0.1.180] - 2026-12-30

### Added

- Catch quick PR failures before the first push ([#4098](https://github.com/agentic-machinery/machinery/pull/4098))
- A way back without a lane, and only the project folder ([#4103](https://github.com/agentic-machinery/machinery/pull/4103))
- Say in plain words what each T3 worker does ([#4102](https://github.com/agentic-machinery/machinery/pull/4102))
- A T3 Code coordinator has the dispatcher's rights ([#4104](https://github.com/agentic-machinery/machinery/pull/4104))
- Report a failed turn, and set Git's author ([#4109](https://github.com/agentic-machinery/machinery/pull/4109))
- A T3 Code coordinator starts in a repository without its own checks ([#4110](https://github.com/agentic-machinery/machinery/pull/4110))
- List live workers and only recent results in T3 ([#4105](https://github.com/agentic-machinery/machinery/pull/4105))
- The CTO seat in T3 Code starts in its folder outside Git ([#4116](https://github.com/agentic-machinery/machinery/pull/4116))
- A T3 Code coordinator hands over to a fresh session by itself ([#4118](https://github.com/agentic-machinery/machinery/pull/4118))
- A T3 Code coordinator is the parent of its workers ([#4117](https://github.com/agentic-machinery/machinery/pull/4117))

### Changed

- Keep lesson checkouts within one course ([#4099](https://github.com/agentic-machinery/machinery/pull/4099))
- Record the 29 December 20:00 UTC observation ([#4121](https://github.com/agentic-machinery/machinery/pull/4121))

### Fixed

- Keep cleanup moving past a damaged run ([#4094](https://github.com/agentic-machinery/machinery/pull/4094))
- Give private PR reviewers the description and checks for the reviewed commit ([#4100](https://github.com/agentic-machinery/machinery/pull/4100))
- Keep account counts until startup readings settle ([#4095](https://github.com/agentic-machinery/machinery/pull/4095))
- Require a fresh diagnosis after every two failed PRs ([#4096](https://github.com/agentic-machinery/machinery/pull/4096))
- Find the registered checkout when a queued review starts ([#4108](https://github.com/agentic-machinery/machinery/pull/4108))
- Explain owner-place waits ([#4111](https://github.com/agentic-machinery/machinery/pull/4111))
- A background command after the turn no longer costs the seat ([#4119](https://github.com/agentic-machinery/machinery/pull/4119))
- Mail reaches a coordinator whose background command still runs ([#4120](https://github.com/agentic-machinery/machinery/pull/4120))
- The owner's app shows a log only for stated public work ([#4124](https://github.com/agentic-machinery/machinery/pull/4124))
- Read cli_health schedule, map unlabelled servers, and warn on unknown columns ([#4122](https://github.com/agentic-machinery/machinery/pull/4122))

### Removed

- Retire the unused task artifact packer ([#4113](https://github.com/agentic-machinery/machinery/pull/4113))

<a id="v0.1.179"></a>
## [0.1.179] - 2026-12-29

### Added

- Show dispatcher workers and relay T3 composer messages ([#4088](https://github.com/agentic-machinery/machinery/pull/4088))
- Run a T3 Code coordinator as its own service with its repository's checks ([#4086](https://github.com/agentic-machinery/machinery/pull/4086))
- Explain seven T3 Code alarms ([#4097](https://github.com/agentic-machinery/machinery/pull/4097))
- End a T3 Code seat with proof and pause waking after a Stop ([#4090](https://github.com/agentic-machinery/machinery/pull/4090))

### Changed

- Update rollout plan to revision 7 ([#4089](https://github.com/agentic-machinery/machinery/pull/4089))

### Fixed

- Read stable branch and open PR inventories ([#4037](https://github.com/agentic-machinery/machinery/pull/4037))
- Wait for and land pull requests with over 100 checks ([#4092](https://github.com/agentic-machinery/machinery/pull/4092))
- Resume PR history reads and refresh saved rows on restart ([#4093](https://github.com/agentic-machinery/machinery/pull/4093))

<a id="v0.1.178"></a>
## [0.1.178] - 2026-12-29

### Added

- Register StartStandstill and StartStandstillProbeFailed alarms ([#4084](https://github.com/agentic-machinery/machinery/pull/4084))

### Changed

- Align the guides with the staged rollout ([#4083](https://github.com/agentic-machinery/machinery/pull/4083))

### Fixed

- Accept the three comparison bases T3 Code writes ([#4085](https://github.com/agentic-machinery/machinery/pull/4085))

<a id="v0.1.177"></a>
## [0.1.177] - 2026-12-29

### Added

- Preserve downloaded lesson sources ([#4056](https://github.com/agentic-machinery/machinery/pull/4056))
- Register the T3 Code stream ([#4067](https://github.com/agentic-machinery/machinery/pull/4067))
- Restore the previous coordinator when a T3 trial times out ([#4075](https://github.com/agentic-machinery/machinery/pull/4075))
- Wake an opted-in T3 coordinator from durable deliveries ([#4077](https://github.com/agentic-machinery/machinery/pull/4077))
- Fence Claude conversations in T3 Code ([#4076](https://github.com/agentic-machinery/machinery/pull/4076))

### Changed

- Halve collector CPU time in coordinator and page rounds ([#4059](https://github.com/agentic-machinery/machinery/pull/4059))
- Share hourly temp scans and bound ledger memory ([#4065](https://github.com/agentic-machinery/machinery/pull/4065))
- Stream placed artifacts after publishing the verdict ([#4068](https://github.com/agentic-machinery/machinery/pull/4068))
- Cut repeated preview reads and hourly file checks ([#4072](https://github.com/agentic-machinery/machinery/pull/4072))
- Share one queue watcher and recover automatically after a kill ([#4071](https://github.com/agentic-machinery/machinery/pull/4071))
- Verify TLS survives cancellation during a session ticket read ([#4078](https://github.com/agentic-machinery/machinery/pull/4078))
- Guide the owner and plan guarded coordinator moves ([#4081](https://github.com/agentic-machinery/machinery/pull/4081))

### Fixed

- Preserve ordered deadlines through placed provider startup ([#4060](https://github.com/agentic-machinery/machinery/pull/4060))
- Keep queued starts through temporary peer refusals ([#4039](https://github.com/agentic-machinery/machinery/pull/4039))
- Let settlement pass busy copies of other runs ([#4062](https://github.com/agentic-machinery/machinery/pull/4062))
- Cap new readers at 4 GiB and writers at 6 GiB ([#4069](https://github.com/agentic-machinery/machinery/pull/4069))
- Name every alert subject truly and deduplicate exported_host ([#4066](https://github.com/agentic-machinery/machinery/pull/4066))
- Report interrupted streams and recovered work accurately ([#4073](https://github.com/agentic-machinery/machinery/pull/4073))
- Exclude test environments from settled artifacts ([#4054](https://github.com/agentic-machinery/machinery/pull/4054))
- Let queued starts outlive the ordering turn ([#4074](https://github.com/agentic-machinery/machinery/pull/4074))
- Keep exhausted GraphQL windows from blocking REST ([#4079](https://github.com/agentic-machinery/machinery/pull/4079))
- Match df used disk and percentage in /api/telemetry/v1/servers ([#4082](https://github.com/agentic-machinery/machinery/pull/4082))
- Keep starts queued through temporary GitHub range failures ([#4080](https://github.com/agentic-machinery/machinery/pull/4080))

<a id="v0.1.176"></a>
## [0.1.176] - 2026-12-29

### Added

- Compare load and pressure for 48 hours ([#4016](https://github.com/agentic-machinery/machinery/pull/4016))
- Show the recorded steps of an ended task ([#4029](https://github.com/agentic-machinery/machinery/pull/4029))
- Send a follow-up to an ended agent in its original session ([#4038](https://github.com/agentic-machinery/machinery/pull/4038))
- Show Learn Ukrainian and KubeDojo tracks at a glance ([#4050](https://github.com/agentic-machinery/machinery/pull/4050))

### Changed

- Isolate FLEET_COMMS_ROOT in test_comms_metrics_switch ([#4032](https://github.com/agentic-machinery/machinery/pull/4032))
- Skip the main checkout for placed readers ([#4014](https://github.com/agentic-machinery/machinery/pull/4014))
- Share one SSH watch across placed workers ([#4009](https://github.com/agentic-machinery/machinery/pull/4009))
- Reduce idle CPU use in seat-wait ([#4035](https://github.com/agentic-machinery/machinery/pull/4035))
- Reuse HTTPS connections across client calls ([#4030](https://github.com/agentic-machinery/machinery/pull/4030))
- Cancel superseded security scans per job and pull request ([#4041](https://github.com/agentic-machinery/machinery/pull/4041))
- Stabilize active refresh during history writes ([#4043](https://github.com/agentic-machinery/machinery/pull/4043))
- Clarify task scratch quarantine timing ([#4052](https://github.com/agentic-machinery/machinery/pull/4052))
- Record where leads run ([#4053](https://github.com/agentic-machinery/machinery/pull/4053))

### Fixed

- Let starts skip pending copies and recovery ([#4031](https://github.com/agentic-machinery/machinery/pull/4031))
- Count fresh worker scans and date refills per window ([#4021](https://github.com/agentic-machinery/machinery/pull/4021))
- Run the collector on one clock from startup ([#4028](https://github.com/agentic-machinery/machinery/pull/4028))
- Count refused starts by reason and keep every failure ([#4036](https://github.com/agentic-machinery/machinery/pull/4036))
- Record the daily owner-orders digest within journal limits ([#4040](https://github.com/agentic-machinery/machinery/pull/4040))
- Keep waiting orders through a server closure ([#4042](https://github.com/agentic-machinery/machinery/pull/4042))
- Accept one clean teacher reading for lives and history lessons ([#4046](https://github.com/agentic-machinery/machinery/pull/4046))
- Open daily tool-check cases only for real tool failures ([#4045](https://github.com/agentic-machinery/machinery/pull/4045))
- Run folder readers on matching changes and scan the tested wheel ([#4047](https://github.com/agentic-machinery/machinery/pull/4047))
- Keep branch continuations in admission order ([#4048](https://github.com/agentic-machinery/machinery/pull/4048))
- Wake leads only for actionable PR events ([#4051](https://github.com/agentic-machinery/machinery/pull/4051))
- Name the missing author task in placed review refusals ([#4055](https://github.com/agentic-machinery/machinery/pull/4055))
- Require typed publisher for PR approval, merge and queue writes ([#4044](https://github.com/agentic-machinery/machinery/pull/4044))
- Keep live GitHub status current and cut page snapshot CPU ([#4057](https://github.com/agentic-machinery/machinery/pull/4057))
- Verify unchanged alerts when the triage merge has no scan ([#4058](https://github.com/agentic-machinery/machinery/pull/4058))
- Accept proved empty transcripts and one clean A1 reading ([#4061](https://github.com/agentic-machinery/machinery/pull/4061))

### Removed

- Remove machinery callers of retiring product API routes ([#4034](https://github.com/agentic-machinery/machinery/pull/4034))

<a id="v0.1.175"></a>
## [0.1.175] - 2026-12-29

### Added

- Report silent workers to the ordering seat ([#4001](https://github.com/agentic-machinery/machinery/pull/4001))
- Retain ended AGY, Codex and Claude sessions for 48 hours ([#3984](https://github.com/agentic-machinery/machinery/pull/3984))
- Hand off Claude leads after 4th compaction with 600K/660K safety net ([#4012](https://github.com/agentic-machinery/machinery/pull/4012))

### Changed

- Refresh quiet statistics when a reader asks ([#4004](https://github.com/agentic-machinery/machinery/pull/4004))
- Reuse unchanged pull details and share owner readings ([#4006](https://github.com/agentic-machinery/machinery/pull/4006))
- Cut repeated hourly temp and worktree scans ([#4003](https://github.com/agentic-machinery/machinery/pull/4003))
- Halve task history and worker preparation CPU in a fixed replay ([#4023](https://github.com/agentic-machinery/machinery/pull/4023))
- Reuse SSH logins for placed worker mail ([#4025](https://github.com/agentic-machinery/machinery/pull/4025))

### Fixed

- Refuse undecided commands only when they can reach a main folder ([#3985](https://github.com/agentic-machinery/machinery/pull/3985))
- Email the operator when a coordinator sign-in fails or nears expiry ([#3996](https://github.com/agentic-machinery/machinery/pull/3996))
- Renew publication proof after shared reader or list changes ([#4007](https://github.com/agentic-machinery/machinery/pull/4007))
- Count refused starts separately from failed work ([#4008](https://github.com/agentic-machinery/machinery/pull/4008))
- Resolve real alert subjects and trim guessed allow-lists ([#4018](https://github.com/agentic-machinery/machinery/pull/4018))
- Show a healthy brief when every reading succeeds ([#4013](https://github.com/agentic-machinery/machinery/pull/4013))
- Keep drivers within their confirmed leases ([#4010](https://github.com/agentic-machinery/machinery/pull/4010))
- Name provider safety-filter refusals and rotate away from refusing family ([#4005](https://github.com/agentic-machinery/machinery/pull/4005))
- Count open pull requests and exclude drafts and holds from Blocked ([#4022](https://github.com/agentic-machinery/machinery/pull/4022))
- Name unreadable task records and count safety-filter endings ([#4024](https://github.com/agentic-machinery/machinery/pull/4024))
- Recheck slow purges, preserve cleanup receipts and shorten tmpfs holds ([#4026](https://github.com/agentic-machinery/machinery/pull/4026))
- Refuse local Semgrep scans outside CI without a failed run ([#4027](https://github.com/agentic-machinery/machinery/pull/4027))

### Removed

- Remove rollovers section from /api/orient ([#4019](https://github.com/agentic-machinery/machinery/pull/4019))

<a id="v0.1.174"></a>
## [0.1.174] - 2026-12-29

### Added

- Count messages and legacy closures apart and add batch apply ([#3967](https://github.com/agentic-machinery/machinery/pull/3967))
- Allow outside-link-only repairs on public pages without a full reading ([#3968](https://github.com/agentic-machinery/machinery/pull/3968))
- Accept unchanged clean first teacher reading in Monitor ([#3972](https://github.com/agentic-machinery/machinery/pull/3972))
- Support NO_ORDER and ENTERED message verdicts and three-count home summary ([#3982](https://github.com/agentic-machinery/machinery/pull/3982))
- Select project goals from fleet settings ([#3987](https://github.com/agentic-machinery/machinery/pull/3987))
- Make flagless seat-wait the single wait for leads ([#3981](https://github.com/agentic-machinery/machinery/pull/3981))
- Show alert subjects, Fleet area owners, and all warnings ([#3999](https://github.com/agentic-machinery/machinery/pull/3999))

### Changed

- Record the 28 December 20:00 UTC observation ([#3978](https://github.com/agentic-machinery/machinery/pull/3978))
- Run Semgrep in PR CI instead of before each push ([#3986](https://github.com/agentic-machinery/machinery/pull/3986))
- Name Astra as the Machinery security code author ([#3991](https://github.com/agentic-machinery/machinery/pull/3991))
- Wait for the restart notice in the retained CTO pane ([#3997](https://github.com/agentic-machinery/machinery/pull/3997))
- Update five npm pins while retaining Hono 4.13.28 ([#3998](https://github.com/agentic-machinery/machinery/pull/3998))
- Reduce repeated reads in scheduled fleet jobs ([#4000](https://github.com/agentic-machinery/machinery/pull/4000))

### Fixed

- Exempt coordinator turns from priority cap and queue excess priority starts ([#3966](https://github.com/agentic-machinery/machinery/pull/3966))
- Retry record lookup across concurrent create or unlink ([#3970](https://github.com/agentic-machinery/machinery/pull/3970))
- Settle tracked release PRs even when wheel is already installed ([#3971](https://github.com/agentic-machinery/machinery/pull/3971))
- Judge each KubeDojo step by its own revision-bound proof ([#3974](https://github.com/agentic-machinery/machinery/pull/3974))
- Prune regenerable task scratch and settle placed peer scratch ([#3976](https://github.com/agentic-machinery/machinery/pull/3976))
- Update area ownership roster and support planned next_start ([#3979](https://github.com/agentic-machinery/machinery/pull/3979))
- Allow CI reruns for verified release records ([#3988](https://github.com/agentic-machinery/machinery/pull/3988))
- Route disk warnings to the hygiene lead ([#3992](https://github.com/agentic-machinery/machinery/pull/3992))
- Count ordered and delivered reports as done and unify lost-work classification ([#3983](https://github.com/agentic-machinery/machinery/pull/3983))
- Allow the KubeDojo lab pilot on main ([#3994](https://github.com/agentic-machinery/machinery/pull/3994))
- Start pinned branches with their reviewed npm locks ([#3995](https://github.com/agentic-machinery/machinery/pull/3995))
- Preserve release alerts and show accurate Projects readings ([#3989](https://github.com/agentic-machinery/machinery/pull/3989))
- Avoid full retries while the same capacity is unavailable ([#4002](https://github.com/agentic-machinery/machinery/pull/4002))
- Let the next lead adopt live workers after a failed turn ([#3990](https://github.com/agentic-machinery/machinery/pull/3990))

<a id="v0.1.173"></a>
## [0.1.173] - 2026-12-28

### Changed

- Collect the page list without repeating unchanged work ([#3957](https://github.com/agentic-machinery/machinery/pull/3957))

### Fixed

- Start silent browser announcement budget after relays stand (#3170) ([#3963](https://github.com/agentic-machinery/machinery/pull/3963))
- Clear stale empty index.lock and truncated file in interrupted checkouts (#3198) ([#3962](https://github.com/agentic-machinery/machinery/pull/3962))
- Accept A1 pause and cut-end proofs in sound receipts ([#3965](https://github.com/agentic-machinery/machinery/pull/3965))

<a id="v0.1.172"></a>
## [0.1.172] - 2026-12-28

### Added

- Put news about our agent programs in the morning report ([#3942](https://github.com/agentic-machinery/machinery/pull/3942))
- Refuse a new retro that takes more changes than were finished ([#3945](https://github.com/agentic-machinery/machinery/pull/3945))
- Make Claude transcript compression age configurable (#3198) ([#3951](https://github.com/agentic-machinery/machinery/pull/3951))
- Show the daily limits of the Gemini voice models ([#3954](https://github.com/agentic-machinery/machinery/pull/3954))

### Changed

- Answer the publication check in seconds again ([#3953](https://github.com/agentic-machinery/machinery/pull/3953))

### Fixed

- Let PR reads and Git metadata pass the merge guard ([#3915](https://github.com/agentic-machinery/machinery/pull/3915))
- Queue relayed cadence deferrals and classify unqueued deferrals ([#3940](https://github.com/agentic-machinery/machinery/pull/3940))
- Say in plain words what ten more alerts mean ([#3941](https://github.com/agentic-machinery/machinery/pull/3941))
- Say on the fleet page which sessions it cannot see ([#3944](https://github.com/agentic-machinery/machinery/pull/3944))
- The daily tool check reports broken tools, not a busy account ([#3943](https://github.com/agentic-machinery/machinery/pull/3943))
- Say in plain words what seven more alerts mean ([#3946](https://github.com/agentic-machinery/machinery/pull/3946))
- Judge old B1 and B2 pages and equal writing times like the website ([#3950](https://github.com/agentic-machinery/machinery/pull/3950))
- Accept a second approval beside the independent final reading ([#3955](https://github.com/agentic-machinery/machinery/pull/3955))
- Repair one scan finding and record the triage of two ([#3956](https://github.com/agentic-machinery/machinery/pull/3956))

<a id="v0.1.171"></a>
## [0.1.171] - 2026-12-28

### Added

- Register private repositories and withhold designated paths ([#3890](https://github.com/agentic-machinery/machinery/pull/3890))
- Register the Our films stream ([#3912](https://github.com/agentic-machinery/machinery/pull/3912))
- Add one-command PR/mail waiter and inline lead seat-wait ([#3914](https://github.com/agentic-machinery/machinery/pull/3914))
- Require exact replay for release review exemptions ([#3917](https://github.com/agentic-machinery/machinery/pull/3917))
- Read multiple task statuses in one command ([#3924](https://github.com/agentic-machinery/machinery/pull/3924))
- Grant the document tied to an owned file without the coordinator ([#3928](https://github.com/agentic-machinery/machinery/pull/3928))
- Build range-diff repeat-review packets with open findings and data sources ([#3920](https://github.com/agentic-machinery/machinery/pull/3920))
- Share identical Node files between installed releases ([#3927](https://github.com/agentic-machinery/machinery/pull/3927))

### Changed

- Record the 27 December 20:00 UTC observation ([#3899](https://github.com/agentic-machinery/machinery/pull/3899))
- Separate wait costs from weekly allowance savings ([#3913](https://github.com/agentic-machinery/machinery/pull/3913))
- Start the planning clock at a whole second ([#3932](https://github.com/agentic-machinery/machinery/pull/3932))
- Read a deployed edition from Git once ([#3931](https://github.com/agentic-machinery/machinery/pull/3931))
- Read the repository registry once for an order listing ([#3929](https://github.com/agentic-machinery/machinery/pull/3929))
- Check a stored model row once, not in every round ([#3934](https://github.com/agentic-machinery/machinery/pull/3934))
- Keep the reports' readings between rounds ([#3933](https://github.com/agentic-machinery/machinery/pull/3933))
- Stop a turn's report search at the end of the turn ([#3935](https://github.com/agentic-machinery/machinery/pull/3935))
- Look up a repository once for each review report ([#3937](https://github.com/agentic-machinery/machinery/pull/3937))
- Give the supervisor's exit its own limit in settle() ([#3939](https://github.com/agentic-machinery/machinery/pull/3939))
- Prepare public text only for the orders that are shown ([#3938](https://github.com/agentic-machinery/machinery/pull/3938))

### Fixed

- Show daily results, next steps and blockers by area ([#3894](https://github.com/agentic-machinery/machinery/pull/3894))
- Retry retained worker results and report overdue runs ([#3898](https://github.com/agentic-machinery/machinery/pull/3898))
- Reserve core requests for the release page ([#3901](https://github.com/agentic-machinery/machinery/pull/3901))
- Renew publication proof after a source-only correction ([#3900](https://github.com/agentic-machinery/machinery/pull/3900))
- Preserve full SHA-256 worker heads through closeout ([#3903](https://github.com/agentic-machinery/machinery/pull/3903))
- Wait for green CI before both release PR reviews ([#3905](https://github.com/agentic-machinery/machinery/pull/3905))
- Let AGY workers commit with a verified registry projection ([#3906](https://github.com/agentic-machinery/machinery/pull/3906))
- Retire refused starts and orphan locks by default ([#3911](https://github.com/agentic-machinery/machinery/pull/3911))
- Include settled Claude workers without a parent task ([#3916](https://github.com/agentic-machinery/machinery/pull/3916))
- Fit the full daily owner-order summary in ten lines ([#3919](https://github.com/agentic-machinery/machinery/pull/3919))
- Rank unmeasured disk growth and identify deleted-file holders ([#3922](https://github.com/agentic-machinery/machinery/pull/3922))
- Compress settled logs held only by the tracker ([#3925](https://github.com/agentic-machinery/machinery/pull/3925))
- Count a source comparison whose questions came in an attached file ([#3926](https://github.com/agentic-machinery/machinery/pull/3926))
- Keep live page history responsive ([#3921](https://github.com/agentic-machinery/machinery/pull/3921))
- Read every page of a ticket's timeline in the branch sweep ([#3930](https://github.com/agentic-machinery/machinery/pull/3930))
- Let workers and leads start on locked primary trees ([#3923](https://github.com/agentic-machinery/machinery/pull/3923))

<a id="v0.1.170"></a>
## [0.1.170] - 2026-12-27

### Added

- Archive expired closed PR branches before leased remote deletion ([#3878](https://github.com/agentic-machinery/machinery/pull/3878))
- Compress settled Claude worker transcripts on opt-in ([#3887](https://github.com/agentic-machinery/machinery/pull/3887))
- Verify and pack settled task artifacts behind a switch ([#3886](https://github.com/agentic-machinery/machinery/pull/3886))
- Notify running tasks of storage overruns ([#3895](https://github.com/agentic-machinery/machinery/pull/3895))

### Changed

- Give each pull request a bounded share of a run ([#3869](https://github.com/agentic-machinery/machinery/pull/3869))
- Match command guidance to retention, routing and proof checks ([#3884](https://github.com/agentic-machinery/machinery/pull/3884))
- Skip superseded statistics rows after verifying the ledger prefix ([#3897](https://github.com/agentic-machinery/machinery/pull/3897))

### Fixed

- Expire named refusals filed under random IDs ([#3877](https://github.com/agentic-machinery/machinery/pull/3877))
- Deliver placed worker mail to running orchestrator turns ([#3880](https://github.com/agentic-machinery/machinery/pull/3880))
- Keep CLI examples and file references valid across package moves ([#3882](https://github.com/agentic-machinery/machinery/pull/3882))
- Safely remove interrupted dispatch checkouts ([#3881](https://github.com/agentic-machinery/machinery/pull/3881))
- Make the legacy Fleet Comms tree optional ([#3885](https://github.com/agentic-machinery/machinery/pull/3885))
- Stop workers after repeated memory kills ([#3879](https://github.com/agentic-machinery/machinery/pull/3879))
- Show the public edition and live work on each lesson ([#3889](https://github.com/agentic-machinery/machinery/pull/3889))
- Prioritize ready heads and separate PR refusals from run failures ([#3896](https://github.com/agentic-machinery/machinery/pull/3896))
- Accept full SHA-256 Git IDs in PR reviews and merge guards ([#3893](https://github.com/agentic-machinery/machinery/pull/3893))

<a id="v0.1.169"></a>
## [0.1.169] - 2026-12-27

### Added

- Save unpublished Git work and reclaim ended scratch within 24h ([#3865](https://github.com/agentic-machinery/machinery/pull/3865))
- Reclaim ended task artifacts proven published or reproducible ([#3867](https://github.com/agentic-machinery/machinery/pull/3867))
- Report live per-task storage overruns on either host ([#3871](https://github.com/agentic-machinery/machinery/pull/3871))
- Archive remote salvage branches after 14 days ([#3873](https://github.com/agentic-machinery/machinery/pull/3873))
- Expire unnamed refusals and idle task locks after writer rollout ([#3874](https://github.com/agentic-machinery/machinery/pull/3874))
- Recover and sweep quiet Antigravity session scratch ([#3875](https://github.com/agentic-machinery/machinery/pull/3875))

### Changed

- Hold only the needed fields of each task record ([#3868](https://github.com/agentic-machinery/machinery/pull/3868))
- List recent tasks from the validated index ([#3872](https://github.com/agentic-machinery/machinery/pull/3872))

<a id="v0.1.168"></a>
## [0.1.168] - 2026-12-27

### Added

- Compress settled task logs at settlement and update readers ([#3859](https://github.com/agentic-machinery/machinery/pull/3859))
- Supplement disk census from existing state-root textfile (#3198) ([#3861](https://github.com/agentic-machinery/machinery/pull/3861))
- Warn active hygiene owner before 80% disk across hosts ([#3863](https://github.com/agentic-machinery/machinery/pull/3863))

### Changed

- Fleet Owners panel, Brief summary, and PR #3856 P2 fixes ([#3862](https://github.com/agentic-machinery/machinery/pull/3862))

### Fixed

- Align job_routing table with P2 and wait cleanly when over line ([#3860](https://github.com/agentic-machinery/machinery/pull/3860))
- Accept sentence findings and list all missing teacher answers ([#3866](https://github.com/agentic-machinery/machinery/pull/3866))
- Balance main and peer by room with burst spreading ([#3858](https://github.com/agentic-machinery/machinery/pull/3858))

<a id="v0.1.167"></a>
## [0.1.167] - 2026-12-27

### Added

- Extend coordinator settings and API with area owners and ledger ([#3856](https://github.com/agentic-machinery/machinery/pull/3856))

### Fixed

- Balance near-equal resets, review lines and local overrides ([#3852](https://github.com/agentic-machinery/machinery/pull/3852))
- Pace Claude pools over full 168h week instead of 84h ([#3857](https://github.com/agentic-machinery/machinery/pull/3857))
- Accept multi-line teacher replies in publication proof ([#3854](https://github.com/agentic-machinery/machinery/pull/3854))

<a id="v0.1.166"></a>
## [0.1.166] - 2026-12-27

### Changed

- Distinguish validated driver briefs from advisory tasks ([#3836](https://github.com/agentic-machinery/machinery/pull/3836))
- Reconnect operational guides to their sources after the split ([#3839](https://github.com/agentic-machinery/machinery/pull/3839))
- Restore issue, storage, history and workflow references ([#3838](https://github.com/agentic-machinery/machinery/pull/3838))
- INSTRUCTION DIET inventory and replay limits ([#3835](https://github.com/agentic-machinery/machinery/pull/3835))
- Read waiting starts once per Monitor listing ([#3846](https://github.com/agentic-machinery/machinery/pull/3846))

### Fixed

- Distinguish file types and explicit roots from name hints ([#3840](https://github.com/agentic-machinery/machinery/pull/3840))
- Count only project members' comments in two ticket readers ([#3843](https://github.com/agentic-machinery/machinery/pull/3843))
- Prevent advisory review refusals and stale release holds ([#3844](https://github.com/agentic-machinery/machinery/pull/3844))
- Detect full task-store scans and repeated catalog lookups ([#3845](https://github.com/agentic-machinery/machinery/pull/3845))
- Check evidence fields, not the wording of a review (#3800) ([#3834](https://github.com/agentic-machinery/machinery/pull/3834))
- Guard queued starts and isolate slow tool reads ([#3847](https://github.com/agentic-machinery/machinery/pull/3847))
- Give new work to the account that would let allowance expire ([#3848](https://github.com/agentic-machinery/machinery/pull/3848))
- Catch spent timeout budgets and replay timing failures ([#3849](https://github.com/agentic-machinery/machinery/pull/3849))
- Accept A1 receipts with sentences left in print ([#3851](https://github.com/agentic-machinery/machinery/pull/3851))

<a id="v0.1.165"></a>
## [0.1.165] - 2026-12-27

### Changed

- Budget live peer result files by bytes instead of count ([#3815](https://github.com/agentic-machinery/machinery/pull/3815))
- SILENT FAILURES fix(placement): retain handoffs when an interrupted copy no longer matches ([#3832](https://github.com/agentic-machinery/machinery/pull/3832))

### Fixed

- Report each placed run’s own weekly allowance ([#3826](https://github.com/agentic-machinery/machinery/pull/3826))
- Find the runs behind a comparison recorded from several answers ([#3827](https://github.com/agentic-machinery/machinery/pull/3827))
- Keep the page overview fresh as histories grow ([#3828](https://github.com/agentic-machinery/machinery/pull/3828))
- Keep turn-limited evidence without awarding a pass ([#3831](https://github.com/agentic-machinery/machinery/pull/3831))
- Align publisher and lesson record checks ([#3833](https://github.com/agentic-machinery/machinery/pull/3833))
- Check capacity before cloning and reclaim failed cut scratch ([#3830](https://github.com/agentic-machinery/machinery/pull/3830))
- Catch leaking hook fixtures and lost shell wakeups ([#3837](https://github.com/agentic-machinery/machinery/pull/3837))

<a id="v0.1.164"></a>
## [0.1.164] - 2026-12-27

### Added

- Assign failed checks to one repair worker ([#3796](https://github.com/agentic-machinery/machinery/pull/3796))
- Bring an approved page to the public and look at it there ([#3805](https://github.com/agentic-machinery/machinery/pull/3805))

### Changed

- Record the second learner walk and who repairs each fault ([#3818](https://github.com/agentic-machinery/machinery/pull/3818))

### Fixed

- Accept an exact restoration of a public edition ([#3816](https://github.com/agentic-machinery/machinery/pull/3816))
- Accept the reading records that the lesson repository writes ([#3821](https://github.com/agentic-machinery/machinery/pull/3821))
- Require an accepted authority and redact served text ([#3819](https://github.com/agentic-machinery/machinery/pull/3819))
- Count site cards from trusted authors ([#3820](https://github.com/agentic-machinery/machinery/pull/3820))
- Require recorded approval for fork pull requests ([#3822](https://github.com/agentic-machinery/machinery/pull/3822))
- Keep product pytest scratch inside the sandbox ([#3824](https://github.com/agentic-machinery/machinery/pull/3824))
- Keep dictionary checks through word-preserving edits ([#3825](https://github.com/agentic-machinery/machinery/pull/3825))

<a id="v0.1.163"></a>
## [0.1.163] - 2026-12-27

### Added

- Allow warnings for changes to already unmapped parts ([#3806](https://github.com/agentic-machinery/machinery/pull/3806))
- Prove and approve a finished pull request by itself ([#3803](https://github.com/agentic-machinery/machinery/pull/3803))

### Changed

- Check tied documents with the trusted base on every pull request ([#3811](https://github.com/agentic-machinery/machinery/pull/3811))
- Repair driver seat links and tie the guide to code ([#3813](https://github.com/agentic-machinery/machinery/pull/3813))

### Fixed

- Register placed helpers and follow their queued and running work ([#3807](https://github.com/agentic-machinery/machinery/pull/3807))
- Count a test after nested shell groups close ([#3809](https://github.com/agentic-machinery/machinery/pull/3809))
- Register BIO and curriculum overflow roots ([#3808](https://github.com/agentic-machinery/machinery/pull/3808))
- Keep accounts alphabetical across state changes ([#3779](https://github.com/agentic-machinery/machinery/pull/3779))
- Share edition and reading checks between history and publication ([#3810](https://github.com/agentic-machinery/machinery/pull/3810))
- Bind Pages dispatch to the proved commit ([#3817](https://github.com/agentic-machinery/machinery/pull/3817))

<a id="v0.1.162"></a>
## [0.1.162] - 2026-12-27

### Added

- Tell what a button starts, where it stops and what the steps took before ([#3786](https://github.com/agentic-machinery/machinery/pull/3786))
- Tell before a repeat which steps follow and what they took ([#3798](https://github.com/agentic-machinery/machinery/pull/3798))
- Put the readers' answers into the page's records ([#3783](https://github.com/agentic-machinery/machinery/pull/3783))

### Changed

- Reconcile the 26 December count and identify live checks ([#3785](https://github.com/agentic-machinery/machinery/pull/3785))
- Trace broken machinery references at the audit revision ([#3794](https://github.com/agentic-machinery/machinery/pull/3794))
- ONE SECOND docs(research): measure when mobile pages respond to touch ([#3801](https://github.com/agentic-machinery/machinery/pull/3801))

### Fixed

- Check lesson records and teacher conditions before enqueue ([#3782](https://github.com/agentic-machinery/machinery/pull/3782))
- Say since when a page is public and warn only when somebody waits ([#3784](https://github.com/agentic-machinery/machinery/pull/3784))
- Keep relayed reviews when the last peer slot fills ([#3788](https://github.com/agentic-machinery/machinery/pull/3788))
- Let the linked approval of a page decide its steps ([#3792](https://github.com/agentic-machinery/machinery/pull/3792))
- Score a turn-limited replay from its action trace ([#3793](https://github.com/agentic-machinery/machinery/pull/3793))
- Catch incomplete JSON readiness files in tests ([#3799](https://github.com/agentic-machinery/machinery/pull/3799))
- Show the preview before a request can be sent ([#3804](https://github.com/agentic-machinery/machinery/pull/3804))
- Verify the selected page edition before publication ([#3780](https://github.com/agentic-machinery/machinery/pull/3780))
- Use report receipt time and recover direct notice retries ([#3802](https://github.com/agentic-machinery/machinery/pull/3802))

<a id="v0.1.161"></a>
## [0.1.161] - 2026-12-27

### Added

- Say in the account table what happens to each account ([#3775](https://github.com/agentic-machinery/machinery/pull/3775))
- Show one page as it is now, with its new version in work ([#3773](https://github.com/agentic-machinery/machinery/pull/3773))
- Start every reading a page in a pull request is ready for, once ([#3776](https://github.com/agentic-machinery/machinery/pull/3776))
- Name what runs now and what changed on a page ([#3777](https://github.com/agentic-machinery/machinery/pull/3777))
- Repair what the readers found and read the page for the last time ([#3781](https://github.com/agentic-machinery/machinery/pull/3781))

### Changed

- Add independent truth test set for page versions, page history and publication check ([#3768](https://github.com/agentic-machinery/machinery/pull/3768))
- Measure the sound check with planted faults ([#3771](https://github.com/agentic-machinery/machinery/pull/3771))
- Advise dropping the merge check for documents, with measurements ([#3772](https://github.com/agentic-machinery/machinery/pull/3772))

<a id="v0.1.160"></a>
## [0.1.160] - 2026-12-26

### Added

- Show older courses and KubeDojo checks in Page history ([#3764](https://github.com/agentic-machinery/machinery/pull/3764))
- Prepare wider path grants and name the next step ([#3769](https://github.com/agentic-machinery/machinery/pull/3769))
- Run page requests one proved step at a time, safe through lost starts and failed stops ([#3765](https://github.com/agentic-machinery/machinery/pull/3765))

### Fixed

- Keep the first approval of a page and accept the owner's sound digest ([#3763](https://github.com/agentic-machinery/machinery/pull/3763))
- Let the owner's approval stand when the final reading is repeated ([#3766](https://github.com/agentic-machinery/machinery/pull/3766))
- The temp sweep looks at the processes once per batch, not once per file ([#3767](https://github.com/agentic-machinery/machinery/pull/3767))
- Show only the new courses in Page history ([#3774](https://github.com/agentic-machinery/machinery/pull/3774))

<a id="v0.1.159"></a>
## [0.1.159] - 2026-12-26

### Added

- One calendar for the regular prompts, with an alarm when one is late ([#3747](https://github.com/agentic-machinery/machinery/pull/3747))
- Keep what a prompt run used, never its message texts ([#3753](https://github.com/agentic-machinery/machinery/pull/3753))
- Show page versions and use the publication verdict for release proof ([#3756](https://github.com/agentic-machinery/machinery/pull/3756))
- A page for the regular prompts, also as one file ([#3751](https://github.com/agentic-machinery/machinery/pull/3751))
- Group page history by live status and release readiness ([#3761](https://github.com/agentic-machinery/machinery/pull/3761))

### Changed

- Page history finds the recipients of new messages without reading the whole store ([#3749](https://github.com/agentic-machinery/machinery/pull/3749))
- Negotiate missing commits from the last known main (#3655) ([#3752](https://github.com/agentic-machinery/machinery/pull/3752))

### Fixed

- Show dated publication, older proofs and unfinished readings ([#3754](https://github.com/agentic-machinery/machinery/pull/3754))
- The page of the prompts hides every account name of the Monitor ([#3760](https://github.com/agentic-machinery/machinery/pull/3760))
- Send one bounded owner-order digest per UTC day ([#3758](https://github.com/agentic-machinery/machinery/pull/3758))

<a id="v0.1.158"></a>
## [0.1.158] - 2026-12-26

### Changed

- The account watch reads the end of the quota history, not all of it ([#3736](https://github.com/agentic-machinery/machinery/pull/3736))
- Read only the live session for the status of a stream ([#3735](https://github.com/agentic-machinery/machinery/pull/3735))
- Isolate static serving checks from Monitor app teardown ([#3742](https://github.com/agentic-machinery/machinery/pull/3742))
- The telemetry page shows each table when its source answers ([#3740](https://github.com/agentic-machinery/machinery/pull/3740))
- Read GitHub ten at a time in the audit of issue streams ([#3741](https://github.com/agentic-machinery/machinery/pull/3741))
- Check the schema of a recorded review once, not at every validation ([#3738](https://github.com/agentic-machinery/machinery/pull/3738))
- Opening a pull request reads the closed ones at the same time ([#3743](https://github.com/agentic-machinery/machinery/pull/3743))

### Fixed

- Refuse source readings, reading times and approvals that no run or comment proves ([#3739](https://github.com/agentic-machinery/machinery/pull/3739))
- Register machinery overflow root #3744 ([#3745](https://github.com/agentic-machinery/machinery/pull/3745))
- Allow form-only exercise repairs on pre-check pages ([#3746](https://github.com/agentic-machinery/machinery/pull/3746))

<a id="v0.1.157"></a>
## [0.1.157] - 2026-12-26

### Changed

- Resolve each repository spelling once per budget scan ([#3720](https://github.com/agentic-machinery/machinery/pull/3720))
- Skip unrelated tasks when preparing review notes ([#3719](https://github.com/agentic-machinery/machinery/pull/3719))
- Record the 10x Win Hunt, area by area ([#3691](https://github.com/agentic-machinery/machinery/pull/3691))
- Reduce CPU use while a coordinator waits for workers ([#3723](https://github.com/agentic-machinery/machinery/pull/3723))
- Check finished workers early and retry a lost import reply sooner ([#3712](https://github.com/agentic-machinery/machinery/pull/3712))
- Make a wait on a queued start read only its own ticket ([#3725](https://github.com/agentic-machinery/machinery/pull/3725))
- Find recorded CI results without decoding a month of events ([#3726](https://github.com/agentic-machinery/machinery/pull/3726))
- Measure CI and preserve fault detection while trimming tests ([#3703](https://github.com/agentic-machinery/machinery/pull/3703))
- Add rounds 9 to 11 of the 10x Win Hunt ([#3730](https://github.com/agentic-machinery/machinery/pull/3730))

### Fixed

- Find the records of lives and history lessons ([#3728](https://github.com/agentic-machinery/machinery/pull/3728))
- Store the page list again and say why a collection is thrown away ([#3732](https://github.com/agentic-machinery/machinery/pull/3732))
- Do not let hidden lives and history lessons stop the lesson site ([#3734](https://github.com/agentic-machinery/machinery/pull/3734))

<a id="v0.1.156"></a>
## [0.1.156] - 2026-12-26

### Added

- Verify changed lesson pages against finished runs ([#3708](https://github.com/agentic-machinery/machinery/pull/3708))
- Add shared raw/gzip task log reader and gated 1-day log compression ([#3718](https://github.com/agentic-machinery/machinery/pull/3718))

### Changed

- Scan changed files in three pre-commit hooks ([#3702](https://github.com/agentic-machinery/machinery/pull/3702))
- Skip standalone reviewer selection when the reply pipe loses its reader ([#3707](https://github.com/agentic-machinery/machinery/pull/3707))
- SILENT FAILURES — keep stale Monitor checks from resolving outages ([#3709](https://github.com/agentic-machinery/machinery/pull/3709))
- SILENT FAILURES — keep unmeasured share cases open alongside other breaches ([#3714](https://github.com/agentic-machinery/machinery/pull/3714))
- SILENT FAILURES — deliver lane notices without a generic Fleet channel ([#3717](https://github.com/agentic-machinery/machinery/pull/3717))
- SILENT FAILURES — notify Monitor when the page list stops updating ([#3722](https://github.com/agentic-machinery/machinery/pull/3722))
- Avoid parsing settled task records in two timers ([#3711](https://github.com/agentic-machinery/machinery/pull/3711))
- Link lint checks to the review-to-lint runbook ([#3721](https://github.com/agentic-machinery/machinery/pull/3721))
- Avoid full retries while queued starts still lack room ([#3715](https://github.com/agentic-machinery/machinery/pull/3715))
- SILENT FAILURES — report failed dashboard publications for each Monitor view ([#3724](https://github.com/agentic-machinery/machinery/pull/3724))

<a id="v0.1.155"></a>
## [0.1.155] - 2026-12-26

### Added

- Coordinator shifts report CPU time and peak memory; stale public burn rows gain no internal key ([#3684](https://github.com/agentic-machinery/machinery/pull/3684))
- Replay recurring fleet mistakes in isolated Claude Code cases ([#3677](https://github.com/agentic-machinery/machinery/pull/3677))
- Let an AGY write worker start a read-only helper ([#3683](https://github.com/agentic-machinery/machinery/pull/3683))

### Changed

- Batch digest reference reads ([#3682](https://github.com/agentic-machinery/machinery/pull/3682))
- Catalog generated code patterns for the audit ([#3676](https://github.com/agentic-machinery/machinery/pull/3676))
- Read the Claude adapter defaults from configuration ([#3680](https://github.com/agentic-machinery/machinery/pull/3680))
- Wake local workers on pending replies ([#3672](https://github.com/agentic-machinery/machinery/pull/3672))
- Defer account imports during prepared status lookup ([#3673](https://github.com/agentic-machinery/machinery/pull/3673))
- Read one page per request ([#3678](https://github.com/agentic-machinery/machinery/pull/3678))
- Skip checkout resolution for discarded ref updates ([#3685](https://github.com/agentic-machinery/machinery/pull/3685))
- Limit reply searches to workers still waiting ([#3687](https://github.com/agentic-machinery/machinery/pull/3687))
- Reuse review history and allowance groups across statistics views ([#3662](https://github.com/agentic-machinery/machinery/pull/3662))
- Skip closed deliveries when claiming mail ([#3689](https://github.com/agentic-machinery/machinery/pull/3689))
- Revalidate shared dashboard assets by their bytes ([#3697](https://github.com/agentic-machinery/machinery/pull/3697))
- Limit task reads in reconcile and stalled work ([#3694](https://github.com/agentic-machinery/machinery/pull/3694))
- Limit coordinator report reads to recent deliveries ([#3698](https://github.com/agentic-machinery/machinery/pull/3698))
- Skip success timing details in error windows ([#3700](https://github.com/agentic-machinery/machinery/pull/3700))
- Read bridge, ai_llm and Codex home models from configuration (S03a) ([#3699](https://github.com/agentic-machinery/machinery/pull/3699))
- SILENT FAILURES — keep empty reports from clearing telemetry cases ([#3705](https://github.com/agentic-machinery/machinery/pull/3705))

### Fixed

- Pass over a permanently refused queue entry for the week ([#3686](https://github.com/agentic-machinery/machinery/pull/3686))
- Omit pytest overlayfs xino fallback warnings from error digests ([#3692](https://github.com/agentic-machinery/machinery/pull/3692))
- Read SQLite metrics and plane status without psycopg ([#3693](https://github.com/agentic-machinery/machinery/pull/3693))
- Preserve large artifact trees through sealed and quiet import ([#3695](https://github.com/agentic-machinery/machinery/pull/3695))

<a id="v0.1.154"></a>
## [0.1.154] - 2026-12-26

### Added

- Parallelize acceptance checks, cache wheels/npm/snapshot by fingerprint, and prove consumer acceptance on GitHub ([#3629](https://github.com/agentic-machinery/machinery/pull/3629))
- Show owner-computer sessions and account tokens ([#3634](https://github.com/agentic-machinery/machinery/pull/3634))
- Add owner priority lane above reviews in start queue ([#3627](https://github.com/agentic-machinery/machinery/pull/3627))
- Wake opted-in bots once per queued delivery ([#3649](https://github.com/agentic-machinery/machinery/pull/3649))
- Request work from page history and track its progress ([#3647](https://github.com/agentic-machinery/machinery/pull/3647))

### Changed

- Upgrade wcmatch to 13.0.1 in uv.lock ([#3630](https://github.com/agentic-machinery/machinery/pull/3630))
- Skip settled records for missing worktrees ([#3636](https://github.com/agentic-machinery/machinery/pull/3636))
- Start the first release PR review alongside CI ([#3639](https://github.com/agentic-machinery/machinery/pull/3639))
- Read credit pools once per task inventory ([#3643](https://github.com/agentic-machinery/machinery/pull/3643))
- Resolve adapter and registry pins from configuration ([#3652](https://github.com/agentic-machinery/machinery/pull/3652))
- Avoid duplicate metrics schema queries ([#3670](https://github.com/agentic-machinery/machinery/pull/3670))
- Skip redundant counts on short delivery pages ([#3675](https://github.com/agentic-machinery/machinery/pull/3675))

### Fixed

- Deliver placed worker mail to running and queued tasks ([#3632](https://github.com/agentic-machinery/machinery/pull/3632))
- Require coordinator eligibility before reserving a turn ([#3635](https://github.com/agentic-machinery/machinery/pull/3635))
- Check the planned Gemini account before the canary ([#3631](https://github.com/agentic-machinery/machinery/pull/3631))
- Show the same account readings on Brief and Budget ([#3633](https://github.com/agentic-machinery/machinery/pull/3633))
- Admit the main release proof through the typed publisher ([#3637](https://github.com/agentic-machinery/machinery/pull/3637))
- Preserve placed follow-ups and clean no-change answers ([#3638](https://github.com/agentic-machinery/machinery/pull/3638))
- Keep page refreshes current and shrink the page list ([#3648](https://github.com/agentic-machinery/machinery/pull/3648))
- Use the weekly allowance when plan credits run out ([#3651](https://github.com/agentic-machinery/machinery/pull/3651))
- Keep every unproven owner order visible in the digest ([#3644](https://github.com/agentic-machinery/machinery/pull/3644))
- Clear 33 mypy baseline errors in checks and store ([#3646](https://github.com/agentic-machinery/machinery/pull/3646))
- Explain empty and unverifiable write runs in Health ([#3645](https://github.com/agentic-machinery/machinery/pull/3645))
- Separate gone workers and require both successes for enqueue ([#3642](https://github.com/agentic-machinery/machinery/pull/3642))
- Bound reviewer selection and match ledger task IDs directly ([#3650](https://github.com/agentic-machinery/machinery/pull/3650))
- Handle shortened long Sources replies and JSON-escaped excerpts ([#3641](https://github.com/agentic-machinery/machinery/pull/3641))
- Exclude the downloaded plan from shard verification ([#3679](https://github.com/agentic-machinery/machinery/pull/3679))

<a id="v0.1.153"></a>
## [0.1.153] - 2026-12-26

### Added

- Show planned and actual page life, plan versions, and three places ([#3577](https://github.com/agentic-machinery/machinery/pull/3577))
- Generate and verify workflow-step tables in place ([#3578](https://github.com/agentic-machinery/machinery/pull/3578))
- Deliver onboarding page and runbooks with matching write orders ([#3591](https://github.com/agentic-machinery/machinery/pull/3591))
- Unify account verdict, 36h fallback rule, and transition alerts ([#3590](https://github.com/agentic-machinery/machinery/pull/3590))
- Add --project-config to Ruff ratchet for external repositories ([#3601](https://github.com/agentic-machinery/machinery/pull/3601))
- Name the content page on messages and traces ([#3602](https://github.com/agentic-machinery/machinery/pull/3602))
- Show how each page was made, planned beside actual ([#3598](https://github.com/agentic-machinery/machinery/pull/3598))
- Watch every Gemini, Codex and Claude sign-in on both servers ([#3609](https://github.com/agentic-machinery/machinery/pull/3609))
- Run affected product tests in parallel on GitHub with exact wheel binding ([#3603](https://github.com/agentic-machinery/machinery/pull/3603))
- Keep the history of a content page for good ([#3610](https://github.com/agentic-machinery/machinery/pull/3610))
- Tell a known end of a sign-in a day and two hours before ([#3615](https://github.com/agentic-machinery/machinery/pull/3615))
- Add unified per-seat view /api/state/seat/v1 and wire CTO cycle ([#3604](https://github.com/agentic-machinery/machinery/pull/3604))
- Store and sweep prepared work for expiring allowance ([#3599](https://github.com/agentic-machinery/machinery/pull/3599))
- Reuse verified pre-cut GitHub proof and canary receipts before cut ([#3621](https://github.com/agentic-machinery/machinery/pull/3621))
- Show shared full account table on /machinery and open at top of /subscriptions (#3608) ([#3612](https://github.com/agentic-machinery/machinery/pull/3612))
- Give the account watch a timer of its own, which also releases prepared work ([#3624](https://github.com/agentic-machinery/machinery/pull/3624))

### Changed

- The debt list after the first day, 416 to 219 (#3170) ([#3583](https://github.com/agentic-machinery/machinery/pull/3583))
- Add 2026-12-25 incident replay tests ([#3586](https://github.com/agentic-machinery/machinery/pull/3586))
- Use CSafeLoader when available with SafeLoader fallback ([#3588](https://github.com/agentic-machinery/machinery/pull/3588))
- Defer closeout/resolver imports, cache catalog expansion, and bound ledger scan ([#3597](https://github.com/agentic-machinery/machinery/pull/3597))
- The list on the evening of 25 December, 218 open entries ([#3605](https://github.com/agentic-machinery/machinery/pull/3605))
- Unify all model prices in model_prices.yaml (S06) ([#3623](https://github.com/agentic-machinery/machinery/pull/3623))

### Fixed

- Tighten follow-up link matching, bound _links, and deduplicate carried approvals ([#3582](https://github.com/agentic-machinery/machinery/pull/3582))
- Handle AWK regexp after division and operator-continued newlines ([#3585](https://github.com/agentic-machinery/machinery/pull/3585))
- Replace 18 hardcoded window dates with relative UTC timestamps ([#3581](https://github.com/agentic-machinery/machinery/pull/3581))
- Require workers to read stop orders before review and landing ([#3566](https://github.com/agentic-machinery/machinery/pull/3566))
- Keep keyboard focus on repeated links during refresh ([#3565](https://github.com/agentic-machinery/machinery/pull/3565))
- A dead release no longer holds back new starts ([#3589](https://github.com/agentic-machinery/machinery/pull/3589))
- Batch remote branch discovery and defer excess removals ([#3569](https://github.com/agentic-machinery/machinery/pull/3569))
- A dead socket no longer keeps a finished task's scratch ([#3592](https://github.com/agentic-machinery/machinery/pull/3592))
- Limit batch retries before leasing new deliveries ([#3595](https://github.com/agentic-machinery/machinery/pull/3595))
- Replace 23 baselined test waits with event and bounded helper waits ([#3594](https://github.com/agentic-machinery/machinery/pull/3594))
- Retry failed or late Claude usage probes before TTL expiry ([#3600](https://github.com/agentic-machinery/machinery/pull/3600))
- A settled task's scratch goes within the hour, and collected files stay (#3169) ([#3606](https://github.com/agentic-machinery/machinery/pull/3606))
- A release refused for a passing reason waits and tries again (#3191) ([#3596](https://github.com/agentic-machinery/machinery/pull/3596))
- Record a finished verdict even while the statistics are being written ([#3611](https://github.com/agentic-machinery/machinery/pull/3611))
- Old message bodies are cleaned without stopping the message service ([#3613](https://github.com/agentic-machinery/machinery/pull/3613))
- Only the installed service sends sign-in alarms, and they arrive ([#3616](https://github.com/agentic-machinery/machinery/pull/3616))
- A copy of the main checkout's data no longer keeps a finished worktree (#3169) ([#3614](https://github.com/agentic-machinery/machinery/pull/3614))
- Declare TYPE_CHECKING re-exports on runtime forwarding shims ([#3617](https://github.com/agentic-machinery/machinery/pull/3617))
- Keep damaged records from stopping cleanup and selection ([#3619](https://github.com/agentic-machinery/machinery/pull/3619))
- Keep Claude tasks running across verified login renewal ([#3618](https://github.com/agentic-machinery/machinery/pull/3618))
- Recover a posted rejection when its ledger write timed out ([#3625](https://github.com/agentic-machinery/machinery/pull/3625))
- Let placed workers record a finding class ([#3626](https://github.com/agentic-machinery/machinery/pull/3626))
- Type coverage_ref manifest/report structures and efficiency_metrics buckets ([#3628](https://github.com/agentic-machinery/machinery/pull/3628))

### Removed

- Remove trusted_core_context compatibility alias ([#3587](https://github.com/agentic-machinery/machinery/pull/3587))

<a id="v0.1.152"></a>
## [0.1.152] - 2026-12-25

### Added

- Show the Grok bot account and report when it ends early (#2886) ([#3532](https://github.com/agentic-machinery/machinery/pull/3532))
- Add directive follow-through guards, owner-orders API, and Monitor view ([#3536](https://github.com/agentic-machinery/machinery/pull/3536))
- Add content-driven page-life API, stored snapshot, and dispatch/telemetry page label (#2805) ([#3537](https://github.com/agentic-machinery/machinery/pull/3537))
- Protect workflow and decision obligations against a trusted base ([#3545](https://github.com/agentic-machinery/machinery/pull/3545))
- Enforce exact-mapped doc updates with block digit/month rule ([#3567](https://github.com/agentic-machinery/machinery/pull/3567))
- Show review quality and 14-day repairs beside first-pass approval ([#3562](https://github.com/agentic-machinery/machinery/pull/3562))
- Watch configured CLI releases, fleet versions, and grounded release evidence ([#3576](https://github.com/agentic-machinery/machinery/pull/3576))

### Changed

- Wait for browser navigation and verify hidden files directly ([#3542](https://github.com/agentic-machinery/machinery/pull/3542))
- One list of the technical debt in all four repositories (#3170) ([#3540](https://github.com/agentic-machinery/machinery/pull/3540))
- Correct catch-up, start notice and review recovery instructions ([#3547](https://github.com/agentic-machinery/machinery/pull/3547))
- State the Grok 4.8+ floor and no-Ukrainian rule (#2888) ([#3534](https://github.com/agentic-machinery/machinery/pull/3534))
- Add stat-validated index and streaming dispatch list ([#3572](https://github.com/agentic-machinery/machinery/pull/3572))

### Fixed

- Skip merge-queue branches and ignore 404 vanished branches in remote cleanup ([#3531](https://github.com/agentic-machinery/machinery/pull/3531))
- Withhold private GitHub links and count orders across lanes ([#3541](https://github.com/agentic-machinery/machinery/pull/3541))
- Keep 30 UTC days of events per scope ([#3544](https://github.com/agentic-machinery/machinery/pull/3544))
- Deliver safe artifacts and report retained entries ([#3546](https://github.com/agentic-machinery/machinery/pull/3546))
- Query up to 30 days of retained events ([#3548](https://github.com/agentic-machinery/machinery/pull/3548))
- Preserve late worker claims and report incomplete cleanup evidence ([#3551](https://github.com/agentic-machinery/machinery/pull/3551))
- Let read-only AGY workers receive and ack their own replies ([#3553](https://github.com/agentic-machinery/machinery/pull/3553))
- Fail on missing inputs and incomplete checks ([#3549](https://github.com/agentic-machinery/machinery/pull/3549))
- Protect the failure count across overlapping reports ([#3555](https://github.com/agentic-machinery/machinery/pull/3555))
- Keep interrupted starts from blocking unrelated work ([#3554](https://github.com/agentic-machinery/machinery/pull/3554))
- Report uncertain worker outcomes and preserve reserve evidence ([#3552](https://github.com/agentic-machinery/machinery/pull/3552))
- Preserve focus on refresh and align page names and weekly pace ([#3557](https://github.com/agentic-machinery/machinery/pull/3557))
- Stop at the first deferred review when the wait is zero ([#3559](https://github.com/agentic-machinery/machinery/pull/3559))
- Validate A1 receipts without dropping page history ([#3556](https://github.com/agentic-machinery/machinery/pull/3556))
- Keep admitted starts alive after caller exit ([#3558](https://github.com/agentic-machinery/machinery/pull/3558))
- Keep reviewed urgency on repeat runs ([#3560](https://github.com/agentic-machinery/machinery/pull/3560))
- Honor PR holds before squash and enqueue ([#3543](https://github.com/agentic-machinery/machinery/pull/3543))
- Keep A1 pages visible when workflow steps use unit sources ([#3564](https://github.com/agentic-machinery/machinery/pull/3564))
- Strip agent shim dirs from scratch_env PATH ([#3570](https://github.com/agentic-machinery/machinery/pull/3570))
- Keep unreadable CPU load verdict on pre-limits_hit writer records ([#3580](https://github.com/agentic-machinery/machinery/pull/3580))
- Keep Claude work running through subscription renewal ([#3563](https://github.com/agentic-machinery/machinery/pull/3563))
- Respect human drop and daily judgments on exposure ([#3568](https://github.com/agentic-machinery/machinery/pull/3568))
- Show weekly reset next to name, drop 5h noise, and fix early-reset even pace ([#3579](https://github.com/agentic-machinery/machinery/pull/3579))

### Removed

- Remove 43 unused machinery definitions ([#3561](https://github.com/agentic-machinery/machinery/pull/3561))

<a id="v0.1.151"></a>
## [0.1.151] - 2026-12-25

### Added

- A Codex login counts only when the provider accepts it ([#3510](https://github.com/agentic-machinery/machinery/pull/3510))
- What finished and what failed in the past hours ([#3509](https://github.com/agentic-machinery/machinery/pull/3509))
- One command per server renews its Codex logins ahead of time ([#3514](https://github.com/agentic-machinery/machinery/pull/3514))
- The first page shows what finished and what failed ([#3506](https://github.com/agentic-machinery/machinery/pull/3506))
- One command records a cloud agent when it starts ([#3523](https://github.com/agentic-machinery/machinery/pull/3523))
- One message and the page name a broken Codex login on any server ([#3521](https://github.com/agentic-machinery/machinery/pull/3521))
- A second server's own tasks have their title, model, account and starter ([#3524](https://github.com/agentic-machinery/machinery/pull/3524))
- The first page tells the last sign of each cloud agent ([#3528](https://github.com/agentic-machinery/machinery/pull/3528))

### Changed

- The CodeQL scan reads only changed Python files, 40 % faster ([#3487](https://github.com/agentic-machinery/machinery/pull/3487))
- The installed-wheel check runs in three parts, 46 % faster ([#3486](https://github.com/agentic-machinery/machinery/pull/3486))
- The merge queue tests run in 24 even parts, 26 % faster ([#3491](https://github.com/agentic-machinery/machinery/pull/3491))

### Fixed

- Settle merged placed PRs, open pr-scope work, and invalid read-only artifacts (#3494, #3167) ([#3505](https://github.com/agentic-machinery/machinery/pull/3505))
- A coordinator that ended is over, not missing ([#3507](https://github.com/agentic-machinery/machinery/pull/3507))
- Keep AGY native transcript occupancy fresh across coordinator waits (#3494) ([#3511](https://github.com/agentic-machinery/machinery/pull/3511))
- A coordinator whose record cannot be read is unknown, not ended ([#3512](https://github.com/agentic-machinery/machinery/pull/3512))
- Address #3501 F1-F5 failure-cause classification and CLI bounds (#3494) ([#3513](https://github.com/agentic-machinery/machinery/pull/3513))
- Do not enforce formal review independence on plain branch readings (#3494) ([#3515](https://github.com/agentic-machinery/machinery/pull/3515))
- An account read all night has its forecast (#2886) ([#3517](https://github.com/agentic-machinery/machinery/pull/3517))
- The subscriptions route gives the numbers that the pages show (#2886) ([#3518](https://github.com/agentic-machinery/machinery/pull/3518))
- Resolve #3505 carried delivery and telemetry faults (F3, F8, F9) (#3494) ([#3519](https://github.com/agentic-machinery/machinery/pull/3519))
- A minute-old reading on the first page is not stale (#2886) ([#3516](https://github.com/agentic-machinery/machinery/pull/3516))
- The agents list names the model really used last, without closed agents (#2886) ([#3520](https://github.com/agentic-machinery/machinery/pull/3520))
- A task is called by its ticket's title or its own name ([#3522](https://github.com/agentic-machinery/machinery/pull/3522))
- Validate bounded driver brief against post-gate prompt text (#3494) ([#3525](https://github.com/agentic-machinery/machinery/pull/3525))
- Strip orphaned_child_tasks prefix in failure_causes and update #3519 telemetry docs (#3494) ([#3526](https://github.com/agentic-machinery/machinery/pull/3526))
- Repair remote branch cleanup pagination and add machinery workflow ([#3527](https://github.com/agentic-machinery/machinery/pull/3527))
- Include runnable finding-outcome commands in blocking verdict receipt and notice (#3494) ([#3529](https://github.com/agentic-machinery/machinery/pull/3529))
- Treat spawning/queued children as live on handoff and explain missing Successor-of (#3494) ([#3530](https://github.com/agentic-machinery/machinery/pull/3530))

<a id="v0.1.150"></a>
## [0.1.150] - 2026-12-25

### Added

- Let Neon review on the Gemini API credit ([#3493](https://github.com/agentic-machinery/machinery/pull/3493))
- Add read-only daily recurring failure-cause counter (#3494) ([#3501](https://github.com/agentic-machinery/machinery/pull/3501))

### Fixed

- One forecast for each account, from the last real reset and the last hours ([#3498](https://github.com/agentic-machinery/machinery/pull/3498))
- Keep unfinished files in recovery bundle and pass AGY activity observer (#3492) ([#3499](https://github.com/agentic-machinery/machinery/pull/3499))
- A Codex worker can no longer use up the login's renewal ([#3489](https://github.com/agentic-machinery/machinery/pull/3489))
- Find dispatch-review JSON receipt regardless of trailing lines (#3494) ([#3504](https://github.com/agentic-machinery/machinery/pull/3504))

<a id="v0.1.149"></a>
## [0.1.149] - 2026-12-25

### Added

- Hand a finished result to a worker on the second server ([#3472](https://github.com/agentic-machinery/machinery/pull/3472))
- Let Neon read and advise on the Gemini API credit ([#3483](https://github.com/agentic-machinery/machinery/pull/3483))
- New work waits while its account is ahead of its even line ([#3488](https://github.com/agentic-machinery/machinery/pull/3488))
- The first page names every running agent ([#3490](https://github.com/agentic-machinery/machinery/pull/3490))

### Fixed

- Stop dispatch readers from holding every task record ([#3478](https://github.com/agentic-machinery/machinery/pull/3478))
- Stop one worker's growing test before it takes the server ([#3470](https://github.com/agentic-machinery/machinery/pull/3470))
- The release goes on by itself after a repair ([#3480](https://github.com/agentic-machinery/machinery/pull/3480))
- An early account reset survives a restart and a stale reading ([#3484](https://github.com/agentic-machinery/machinery/pull/3484))
- Reviews follow account pace, and an early reset ends a drain deadline ([#3482](https://github.com/agentic-machinery/machinery/pull/3482))
- Check required CI in budget-check and drop bare verdict outcome refusal ([#3497](https://github.com/agentic-machinery/machinery/pull/3497))

<a id="v0.1.148"></a>
## [0.1.148] - 2026-12-24

### Added

- Announce the catalog review a week before it blocks releases ([#3451](https://github.com/agentic-machinery/machinery/pull/3451))
- Try auto mode on the kube-dojo lane for a week ([#3458](https://github.com/agentic-machinery/machinery/pull/3458))
- Show where the time from opened to merged goes ([#3460](https://github.com/agentic-machinery/machinery/pull/3460))
- Record a finished review's verdict at once ([#3469](https://github.com/agentic-machinery/machinery/pull/3469))

### Changed

- Review the model catalog against live lists and official pages ([#3450](https://github.com/agentic-machinery/machinery/pull/3450))
- [hold] docs(research): what we can learn from the guide of the creator of Claude Code ([#3452](https://github.com/agentic-machinery/machinery/pull/3452))
- Make the reviewer test answer for all 63 changes ([#3454](https://github.com/agentic-machinery/machinery/pull/3454))
- Prove a dispatcher change with one real run before review ([#3459](https://github.com/agentic-machinery/machinery/pull/3459))
- What our agents read twice, or need not read at all ([#3455](https://github.com/agentic-machinery/machinery/pull/3455))
- Start the longest tests first so one shard stops holding the merge queue ([#3457](https://github.com/agentic-machinery/machinery/pull/3457))
- Split the merge-group tests over sixteen shards ([#3461](https://github.com/agentic-machinery/machinery/pull/3461))
- Give the scans of each pytest worker their own CPU ([#3465](https://github.com/agentic-machinery/machinery/pull/3465))
- Start Claude write workers without skills and a tool they never use ([#3467](https://github.com/agentic-machinery/machinery/pull/3467))
- Wait for a whole line before reading what the wake sent ([#3468](https://github.com/agentic-machinery/machinery/pull/3468))
- Complete the study of the Claude Code creator's guide ([#3463](https://github.com/agentic-machinery/machinery/pull/3463))
- One page on what we defend against ([#3462](https://github.com/agentic-machinery/machinery/pull/3462))
- Link what we defend against from the review brief and policy ([#3471](https://github.com/agentic-machinery/machinery/pull/3471))

### Fixed

- Let a placed run survive one slow dictionary page ([#3464](https://github.com/agentic-machinery/machinery/pull/3464))
- Relaunch an early handoff that stands behind a question (#3456) ([#3466](https://github.com/agentic-machinery/machinery/pull/3466))
- A late primary-checkout audit no longer refuses a command ([#3473](https://github.com/agentic-machinery/machinery/pull/3473))
- Settle a task without reading older task records ([#3477](https://github.com/agentic-machinery/machinery/pull/3477))

<a id="v0.1.147"></a>
## [0.1.147] - 2026-12-24

### Added

- Show the cloud test sessions on the fleet page ([#3397](https://github.com/agentic-machinery/machinery/pull/3397))
- Show the external coordinators on the fleet page ([#3403](https://github.com/agentic-machinery/machinery/pull/3403))
- A start waits while the server is above its load aim ([#3398](https://github.com/agentic-machinery/machinery/pull/3398))
- Validate scoped account-watch jobs before enqueue ([#3415](https://github.com/agentic-machinery/machinery/pull/3415))
- Report test-slot counts for placement peers ([#3416](https://github.com/agentic-machinery/machinery/pull/3416))
- Give every worker a limit on its own processes (#2798) ([#3404](https://github.com/agentic-machinery/machinery/pull/3404))
- Start scoped work in coordinator order throughout the week ([#3425](https://github.com/agentic-machinery/machinery/pull/3425))
- Send questions for toolful seats as a read-only dispatch (#3410) ([#3430](https://github.com/agentic-machinery/machinery/pull/3430))
- Mark a blocked worker's question so it is read first (#3431) ([#3436](https://github.com/agentic-machinery/machinery/pull/3436))
- Move an ended task's pull request to a running task ([#3421](https://github.com/agentic-machinery/machinery/pull/3421))
- Read and settle all waiting mail with two commands ([#3434](https://github.com/agentic-machinery/machinery/pull/3434))
- The daily report lists what nobody has decided (#2897) ([#3440](https://github.com/agentic-machinery/machinery/pull/3440))
- The brief asks for the three checks that reviews miss most (#2897) ([#3445](https://github.com/agentic-machinery/machinery/pull/3445))
- The daily report names readings that got clearly worse (#2897) ([#3448](https://github.com/agentic-machinery/machinery/pull/3448))
- Show the causes of lost work and what is not decided (#2897) ([#3449](https://github.com/agentic-machinery/machinery/pull/3449))
- Gather machine notices in one unread digest (#3431) ([#3442](https://github.com/agentic-machinery/machinery/pull/3442))
- Name the pull requests a write task may take over ([#3441](https://github.com/agentic-machinery/machinery/pull/3441))

### Changed

- Pin the product commit that starts the CTO seat on Opus 5.6 (#2798) ([#3406](https://github.com/agentic-machinery/machinery/pull/3406))
- Wait for the renderer's system call filter (#2798) ([#3417](https://github.com/agentic-machinery/machinery/pull/3417))
- Cut merge-group pytest time with eleven shards ([#3422](https://github.com/agentic-machinery/machinery/pull/3422))
- Say what the Ukrainian review refusal checks ([#3426](https://github.com/agentic-machinery/machinery/pull/3426))
- Run the whole-package list tests on every pull request (#2897) ([#3446](https://github.com/agentic-machinery/machinery/pull/3446))
- Push the branch before ending blocked (#2897) ([#3444](https://github.com/agentic-machinery/machinery/pull/3444))

### Fixed

- Preserve verified merge times in daily outcomes ([#3407](https://github.com/agentic-machinery/machinery/pull/3407))
- Align the Opus 5.6 catalog and CTO reference ([#3411](https://github.com/agentic-machinery/machinery/pull/3411))
- Let the ownership ledger decide who acts on a pull request ([#3419](https://github.com/agentic-machinery/machinery/pull/3419))
- Start text-only talk with Claude without any tool ([#3418](https://github.com/agentic-machinery/machinery/pull/3418))
- Name the check that refused a placed start ([#3420](https://github.com/agentic-machinery/machinery/pull/3420))
- Name 13 alert rules that showed as UnrecognizedAlert ([#3428](https://github.com/agentic-machinery/machinery/pull/3428))
- Triage untrusted text only on a model without tools ([#3427](https://github.com/agentic-machinery/machinery/pull/3427))
- Run OpenCode text-only talk as its own agent without tools ([#3423](https://github.com/agentic-machinery/machinery/pull/3423))
- Keep files mentioned in a prompt out of Claude text-only talk (#3410) ([#3429](https://github.com/agentic-machinery/machinery/pull/3429))
- Refuse text-only talk with the AGY seat (#3410) ([#3435](https://github.com/agentic-machinery/machinery/pull/3435))
- An unused subscription pool is no longer shown as unknown ([#3437](https://github.com/agentic-machinery/machinery/pull/3437))
- Refuse text-only talk with the Cursor and Pool seats (#3410) ([#3439](https://github.com/agentic-machinery/machinery/pull/3439))
- Record why a failed run failed (#2897) ([#3438](https://github.com/agentic-machinery/machinery/pull/3438))
- Count only lost work as token waste, by cause (#2897) ([#3443](https://github.com/agentic-machinery/machinery/pull/3443))
- Refuse text-only talk with the Codex seat, which cannot start without tools ([#3412](https://github.com/agentic-machinery/machinery/pull/3412))

### Removed

- Remove three more addresses that nothing reads (#3334) ([#3393](https://github.com/agentic-machinery/machinery/pull/3393))
- Remove the issue map that nothing reads (#3334) ([#3401](https://github.com/agentic-machinery/machinery/pull/3401))
- Remove the observer presence address (#3334) ([#3402](https://github.com/agentic-machinery/machinery/pull/3402))
- Remove the AGY output parser that nothing calls (#3410) ([#3433](https://github.com/agentic-machinery/machinery/pull/3433))
- Remove quota texts that no longer match the tools ([#3447](https://github.com/agentic-machinery/machinery/pull/3447))

<a id="v0.1.146"></a>
## [0.1.146] - 2026-12-23

### Added

- Place a write task only on a server that has its push gate ([#3313](https://github.com/agentic-machinery/machinery/pull/3313))
- Write the brief header and take a repository by its GitHub name ([#3337](https://github.com/agentic-machinery/machinery/pull/3337))
- File one site update issue for news that changes its pages ([#3341](https://github.com/agentic-machinery/machinery/pull/3341))
- Give a new high advisory on main one issue and one fix task ([#3331](https://github.com/agentic-machinery/machinery/pull/3331))
- Run both shell guards in one process ([#3343](https://github.com/agentic-machinery/machinery/pull/3343))
- The operating system keeps the page-check browser on the site's port ([#3340](https://github.com/agentic-machinery/machinery/pull/3340))
- Count false failures and refused starts per day ([#3353](https://github.com/agentic-machinery/machinery/pull/3353))
- Grant listed harmless paths without the coordinator ([#3355](https://github.com/agentic-machinery/machinery/pull/3355))
- A malformed pause file keeps the last good policy; a preference may reorder reviewers ([#3344](https://github.com/agentic-machinery/machinery/pull/3344))
- Let placed tasks request listed harmless paths ([#3365](https://github.com/agentic-machinery/machinery/pull/3365))
- Starts refused for host capacity wait by default ([#3367](https://github.com/agentic-machinery/machinery/pull/3367))
- Start cloud test runs with one command ([#3366](https://github.com/agentic-machinery/machinery/pull/3366))
- Move the Claude review seat from Opus 5.5 to Opus 5.6 ([#3351](https://github.com/agentic-machinery/machinery/pull/3351))
- Read-only workers get the sandboxed page browser (#3154) ([#3372](https://github.com/agentic-machinery/machinery/pull/3372))
- Use finished cloud sessions again ([#3373](https://github.com/agentic-machinery/machinery/pull/3373))
- Close Grok for the whole fleet ([#3377](https://github.com/agentic-machinery/machinery/pull/3377))
- A start waits for its turn on the subscription it asked for ([#3381](https://github.com/agentic-machinery/machinery/pull/3381))
- Let the CTO grant one more review round more than once ([#3383](https://github.com/agentic-machinery/machinery/pull/3383))
- Give every new issue the Dependencies section dispatch reads ([#3384](https://github.com/agentic-machinery/machinery/pull/3384))
- Keep an approval over one clean update from main ([#3389](https://github.com/agentic-machinery/machinery/pull/3389))
- Refuse a wheel whose install would stop running workers (#3370) ([#3386](https://github.com/agentic-machinery/machinery/pull/3386))
- A placed worker's review waits on main, and its writer can follow it ([#3385](https://github.com/agentic-machinery/machinery/pull/3385))
- Report three failed or killed runs in a row ([#3395](https://github.com/agentic-machinery/machinery/pull/3395))
- Refuse at the start what a later step would refuse (#3171) ([#3390](https://github.com/agentic-machinery/machinery/pull/3390))

### Changed

- Replace rules the driver and review pages repeat with links (#3221) ([#3326](https://github.com/agentic-machinery/machinery/pull/3326))
- Measure the size of a merged commit once ([#3332](https://github.com/agentic-machinery/machinery/pull/3332))
- Record the class of a fixed finding and how to pick a lint ([#3338](https://github.com/agentic-machinery/machinery/pull/3338))
- Share one routing-budget answer between dispatch processes ([#3358](https://github.com/agentic-machinery/machinery/pull/3358))
- Read no evidence for drafts and held pull requests ([#3380](https://github.com/agentic-machinery/machinery/pull/3380))
- End a run in time and go on from there in the next one ([#3387](https://github.com/agentic-machinery/machinery/pull/3387))
- Stop writing session markers that nothing reads (#3334) ([#3396](https://github.com/agentic-machinery/machinery/pull/3396))

### Fixed

- A malformed limits file keeps the last good limits and alerts ([#3318](https://github.com/agentic-machinery/machinery/pull/3318))
- Rerun every proven failed run with one recovery allowance ([#3307](https://github.com/agentic-machinery/machinery/pull/3307))
- Accept a retry's approval of the same head and judge rebound release checks ([#3336](https://github.com/agentic-machinery/machinery/pull/3336))
- Never lose the run nonce of a started review ([#3333](https://github.com/agentic-machinery/machinery/pull/3333))
- Keep the end of a failed scheduled cut's output ([#3314](https://github.com/agentic-machinery/machinery/pull/3314))
- Let the PR's own worker finish a review another session ordered ([#3328](https://github.com/agentic-machinery/machinery/pull/3328))
- Try a deferred review start again on the next run ([#3360](https://github.com/agentic-machinery/machinery/pull/3360))
- Keep a busy runner from failing the browser page and slot tests ([#3329](https://github.com/agentic-machinery/machinery/pull/3329))
- Keep a new worktree registry private and report a checkout without one ([#3339](https://github.com/agentic-machinery/machinery/pull/3339))
- Read verify_words results that a provider keeps as text ([#3309](https://github.com/agentic-machinery/machinery/pull/3309))
- Copy a placed worker's artifact files before its run directory goes ([#3368](https://github.com/agentic-machinery/machinery/pull/3368))
- Report a queue exit without a failed run as unknown ([#3369](https://github.com/agentic-machinery/machinery/pull/3369))
- Judge a running worker by the binding it was admitted with (#3370) ([#3382](https://github.com/agentic-machinery/machinery/pull/3382))
- Count a carried approval as the one review it repeats ([#3391](https://github.com/agentic-machinery/machinery/pull/3391))
- Review a changed lockfile with main's packages and say so ([#3394](https://github.com/agentic-machinery/machinery/pull/3394))

### Removed

- Remove two addresses that nothing reads ([#3356](https://github.com/agentic-machinery/machinery/pull/3356))
- Remove the laptop heartbeat that nothing runs ([#3361](https://github.com/agentic-machinery/machinery/pull/3361))
- Remove two fleet addresses that nothing reads ([#3364](https://github.com/agentic-machinery/machinery/pull/3364))
- Remove two fleet addresses that only texts named (#3334) ([#3374](https://github.com/agentic-machinery/machinery/pull/3374))

<a id="v0.1.145"></a>
## [0.1.145] - 2026-12-23

### Added

- Show KubeDojo's accepted lessons per track ([#3105](https://github.com/agentic-machinery/machinery/pull/3105))
- Alarm when work stops between two owners (#3195) ([#3210](https://github.com/agentic-machinery/machinery/pull/3210))
- Give every task an owner and a deputy, and hand its item on ([#3213](https://github.com/agentic-machinery/machinery/pull/3213))
- Tell oversized pull requests to split, from a configured budget ([#3216](https://github.com/agentic-machinery/machinery/pull/3216))
- Take seat models and efforts from driver_lanes.json ([#3214](https://github.com/agentic-machinery/machinery/pull/3214))
- Warn when a brief owns far more files than a small PR changes ([#3231](https://github.com/agentic-machinery/machinery/pull/3231))
- Run every Claude Bash guard in one process ([#3232](https://github.com/agentic-machinery/machinery/pull/3232))
- Let a start refused for host capacity wait, off by default ([#3218](https://github.com/agentic-machinery/machinery/pull/3218))
- Start Claude workers on Opus 5.6 and recommend it per job ([#3237](https://github.com/agentic-machinery/machinery/pull/3237))
- --no-queue for callers that collect no later start ([#3266](https://github.com/agentic-machinery/machinery/pull/3266))
- Deploy one Claude Bash guard process for sessions and workers ([#3258](https://github.com/agentic-machinery/machinery/pull/3258))
- Admit Sonnet 5.6 for bounded code and English prose ([#3272](https://github.com/agentic-machinery/machinery/pull/3272))
- Every pytest run of a write worker takes host test slots ([#3260](https://github.com/agentic-machinery/machinery/pull/3260))
- Serve a route index at /api and publish the URL map in the rules ([#3274](https://github.com/agentic-machinery/machinery/pull/3274))
- Link an issue under a full epic to its overflow epic ([#3281](https://github.com/agentic-machinery/machinery/pull/3281))
- Accept "None." with a plain sentence after it under Dependencies ([#3294](https://github.com/agentic-machinery/machinery/pull/3294))
- Run the guards and the interpreter check in the hook's process ([#3286](https://github.com/agentic-machinery/machinery/pull/3286))
- Start a write task on main only where its push gate is installed ([#3298](https://github.com/agentic-machinery/machinery/pull/3298))
- Catch unchecked JSON values in set membership tests ([#3301](https://github.com/agentic-machinery/machinery/pull/3301))
- Run machinery tests inside a Claude cloud session ([#3308](https://github.com/agentic-machinery/machinery/pull/3308))
- Waiting starts keep an order, reviews first ([#3265](https://github.com/agentic-machinery/machinery/pull/3265))

### Changed

- One refresh schedule in monitor_schedule.yaml (S14) ([#3211](https://github.com/agentic-machinery/machinery/pull/3211))
- Give every open pull request an owner and a next step ([#3209](https://github.com/agentic-machinery/machinery/pull/3209))
- Name Opus 5.6 and Sonnet 5.6, and close Grok in the core and CTO skill ([#3223](https://github.com/agentic-machinery/machinery/pull/3223))
- Halve local-code-review and say each review rule once (#3221) ([#3226](https://github.com/agentic-machinery/machinery/pull/3226))
- Make an oversized diff a `split` finding ([#3224](https://github.com/agentic-machinery/machinery/pull/3224))
- One self-contained change per PR, with the size limits in config ([#3225](https://github.com/agentic-machinery/machinery/pull/3225))
- Re-record the frozen routing baseline from today's catalog ([#3241](https://github.com/agentic-machinery/machinery/pull/3241))
- Merge the moonshot skills and shorten test-prune and caveman (#3221) ([#3247](https://github.com/agentic-machinery/machinery/pull/3247))
- Shorten the rules core without losing a rule ([#3242](https://github.com/agentic-machinery/machinery/pull/3242))
- Bump the npm group and hono, and require Claude Code 2.1.328 for ACP Claude ([#3254](https://github.com/agentic-machinery/machinery/pull/3254))
- Let the peer answer a check without loading the dispatcher ([#3245](https://github.com/agentic-machinery/machinery/pull/3245))
- State each routing, review and cleanup rule once for drivers (#3221) ([#3275](https://github.com/agentic-machinery/machinery/pull/3275))
- Take the default GitHub slug from fleet_repos.yaml (S10) ([#3248](https://github.com/agentic-machinery/machinery/pull/3248))
- Shorten the CTO cycle, decision and harness pages ([#3278](https://github.com/agentic-machinery/machinery/pull/3278))
- Shorten the CTO recipes, start, handoff and learning pages ([#3256](https://github.com/agentic-machinery/machinery/pull/3256))
- Route Claude work to Opus 5.6, admit bounded Sonnet 5.6, close Grok ([#3262](https://github.com/agentic-machinery/machinery/pull/3262))
- The coordinator shift report reads the collector's task inventory ([#3271](https://github.com/agentic-machinery/machinery/pull/3271))
- Take repositories and tracker issues from fleet_repos.yaml (S10) ([#3212](https://github.com/agentic-machinery/machinery/pull/3212))
- Accept a reset that arrives while curl is still connecting ([#3285](https://github.com/agentic-machinery/machinery/pull/3285))
- Shorten the rollover, verify and delivery entry pages (#3221) ([#3270](https://github.com/agentic-machinery/machinery/pull/3270))
- Shorten the drive-epic loop and its driver references (#3221) ([#3269](https://github.com/agentic-machinery/machinery/pull/3269))
- Read pull request details only for reviewed pull requests ([#3300](https://github.com/agentic-machinery/machinery/pull/3300))
- Give every open learn-ukrainian and kube-dojo issue a verdict ([#3302](https://github.com/agentic-machinery/machinery/pull/3302))
- Give every open machinery issue a verdict with evidence ([#3303](https://github.com/agentic-machinery/machinery/pull/3303))
- Start no interpreter for calls without pytest in the stamp hook ([#3312](https://github.com/agentic-machinery/machinery/pull/3312))

### Fixed

- Let the deliverable decide a task's status, not its closing changes line ([#3202](https://github.com/agentic-machinery/machinery/pull/3202))
- Let a verified successor adopt live children, and never lose a coordinator's context ([#3204](https://github.com/agentic-machinery/machinery/pull/3204))
- Name the change to split off when PR tests exceed the shards ([#3217](https://github.com/agentic-machinery/machinery/pull/3217))
- Let the second server create the runtime state its clones lack ([#3215](https://github.com/agentic-machinery/machinery/pull/3215))
- Let placed workers use every slot of their server's pool ([#3240](https://github.com/agentic-machinery/machinery/pull/3240))
- Check a running placed worker every 15 seconds, not every second ([#3238](https://github.com/agentic-machinery/machinery/pull/3238))
- Stop the HTTPS test server ending slow clients and name every failed fetch ([#3107](https://github.com/agentic-machinery/machinery/pull/3107))
- Run affected consumer tests with the checkout's own interpreter ([#3239](https://github.com/agentic-machinery/machinery/pull/3239))
- Allow the KubeDojo design preview workflow ([#3268](https://github.com/agentic-machinery/machinery/pull/3268))
- Let a placed worker have each of its open PRs reviewed ([#3267](https://github.com/agentic-machinery/machinery/pull/3267))
- Record which Claude models answered when a run switches model ([#3252](https://github.com/agentic-machinery/machinery/pull/3252))
- Purge quarantined scratch whose files are linked elsewhere ([#3290](https://github.com/agentic-machinery/machinery/pull/3290))
- Accept grants a placed worker's checkout can hold ([#3293](https://github.com/agentic-machinery/machinery/pull/3293))
- Accept the changes report in every form its instruction allows ([#3291](https://github.com/agentic-machinery/machinery/pull/3291))
- Stop reporting a clean fast-forward to origin/main as drift ([#3261](https://github.com/agentic-machinery/machinery/pull/3261))
- Do not report a merged PR as ejected ([#3292](https://github.com/agentic-machinery/machinery/pull/3292))
- Decide PR ownership from the host inside the AGY sandbox ([#3277](https://github.com/agentic-machinery/machinery/pull/3277))
- Let the batch_state sweep use the whole-host holder scan ([#3297](https://github.com/agentic-machinery/machinery/pull/3297))
- Settle a placed worker whose pull requests merged as done ([#3299](https://github.com/agentic-machinery/machinery/pull/3299))
- Show the load verdict admission recorded ([#3304](https://github.com/agentic-machinery/machinery/pull/3304))
- Put the consumer venv in the product checkout, not a link to it ([#3310](https://github.com/agentic-machinery/machinery/pull/3310))
- Keep the public views when GitHub refuses the merge states ([#3311](https://github.com/agentic-machinery/machinery/pull/3311))
- Repair a dropped rule marker and ignore a logged type ([#3316](https://github.com/agentic-machinery/machinery/pull/3316))

### Removed

- Delete four files that nothing runs or imports ([#3236](https://github.com/agentic-machinery/machinery/pull/3236))
- Delete coordination code that nothing references ([#3250](https://github.com/agentic-machinery/machinery/pull/3250))
- Delete review, admission and API helpers nothing calls ([#3276](https://github.com/agentic-machinery/machinery/pull/3276))
- Delete the finished B1 writer-trial scorer ([#3263](https://github.com/agentic-machinery/machinery/pull/3263))
- Delete the prompt builders nothing calls ([#3264](https://github.com/agentic-machinery/machinery/pull/3264))
- Drop the parameter allowances of deleted code ([#3287](https://github.com/agentic-machinery/machinery/pull/3287))

<a id="v0.1.144"></a>
## [0.1.144] - 2026-12-22

### Added

- Accept optional --model-reason on dispatch CLI (#3103) ([#3127](https://github.com/agentic-machinery/machinery/pull/3127))
- Signal handling slice 1 registry, bounded loop, action ledger and detectors ([#3126](https://github.com/agentic-machinery/machinery/pull/3126))
- Add shrink-only Ruff bug-oriented ratchet (#3135) ([#3143](https://github.com/agentic-machinery/machinery/pull/3143))
- Add test date-bomb AST lint with shrink-only baseline (#3135) ([#3144](https://github.com/agentic-machinery/machinery/pull/3144))
- Measure daily tool readiness and reconcile delayed checks ([#3140](https://github.com/agentic-machinery/machinery/pull/3140))
- Wire review-to-lint finding_class loop (#3135 AC-03) ([#3145](https://github.com/agentic-machinery/machinery/pull/3145))
- Wire Ruff and test-date ratchets into CI Gate and pre-commit (#3135) ([#3146](https://github.com/agentic-machinery/machinery/pull/3146))
- Pace allowance reservations across pool windows ([#3147](https://github.com/agentic-machinery/machinery/pull/3147))
- Support contributions to external repositories ([#3155](https://github.com/agentic-machinery/machinery/pull/3155))
- Export each task's trace and tool usage over OTLP (#3022) ([#3085](https://github.com/agentic-machinery/machinery/pull/3085))
- Retire Sonnet 5.5 and limit Haiku to helper work ([#3097](https://github.com/agentic-machinery/machinery/pull/3097))
- Compare job-kind preferences with actual dispatches ([#3159](https://github.com/agentic-machinery/machinery/pull/3159))
- Place by measured memory and real capability, private repositories included ([#3172](https://github.com/agentic-machinery/machinery/pull/3172))
- Wake the idle seat for settled tasks and empty worker slots ([#3180](https://github.com/agentic-machinery/machinery/pull/3180))
- Start the CTO seat and Claude lanes on Opus 5.6 from config ([#3186](https://github.com/agentic-machinery/machinery/pull/3186))

### Changed

- Record LU and KD open PR backlog dispositions (#3122) ([#3125](https://github.com/agentic-machinery/machinery/pull/3125))
- Rebalance pytest shards and log files that outgrew them ([#3128](https://github.com/agentic-machinery/machinery/pull/3128))
- Record PR backlog disposition for machinery and infra (#3122) ([#3123](https://github.com/agentic-machinery/machinery/pull/3123))
- Sanitized tool census and hardened census_v3 script (#3118) ([#3131](https://github.com/agentic-machinery/machinery/pull/3131))
- Add wave 1 lint plan and 30-day review baseline (#3135) ([#3138](https://github.com/agentic-machinery/machinery/pull/3138))
- Cache dictionary locality by visible mount without blocking other stores ([#3137](https://github.com/agentic-machinery/machinery/pull/3137))
- Map hardcoded parameters and guard against new ones ([#3184](https://github.com/agentic-machinery/machinery/pull/3184))

### Fixed

- Close lead-time, placed settlement-cause and queue-gap measures ([#3119](https://github.com/agentic-machinery/machinery/pull/3119))
- Let placed coordinators dispatch, record reviews and hand off ([#3117](https://github.com/agentic-machinery/machinery/pull/3117))
- Compute relative process-report until timestamp ([#3134](https://github.com/agentic-machinery/machinery/pull/3134))
- Wake idle lead Claude pane on two unread-mail ticks ([#3136](https://github.com/agentic-machinery/machinery/pull/3136))
- Register the Gemini KubeDojo coordinator slot ([#3120](https://github.com/agentic-machinery/machinery/pull/3120))
- Wait for sandbox init exit before closing Sources relay ([#3139](https://github.com/agentic-machinery/machinery/pull/3139))
- Commit read transaction before fsync and detector import ([#3142](https://github.com/agentic-machinery/machinery/pull/3142))
- Refuse to end a Claude CTO turn while no inbox wake is armed ([#3116](https://github.com/agentic-machinery/machinery/pull/3116))
- Match Ukrainian result prose against the reviewer's own captured calls, without a quoted scope ([#3130](https://github.com/agentic-machinery/machinery/pull/3130))
- Register machinery overflow root #3151 ([#3152](https://github.com/agentic-machinery/machinery/pull/3152))
- Check current checkout instead of primary LU_PRODUCT_ROOT (#3148) ([#3153](https://github.com/agentic-machinery/machinery/pull/3153))
- Preserve model family on worker commits ([#3157](https://github.com/agentic-machinery/machinery/pull/3157))
- Ask the peer whether it can run this commit before placing it ([#3181](https://github.com/agentic-machinery/machinery/pull/3181))
- Pace accounts to the same deadline as the routing budget ([#3190](https://github.com/agentic-machinery/machinery/pull/3190))
- Let a version-bump PR be reviewed when uv.lock moves only its own version ([#3201](https://github.com/agentic-machinery/machinery/pull/3201))

<a id="v0.1.143"></a>
## [0.1.143] - 2026-12-22

### Added

- Automatic 04:00/17:00 UTC release windows, Neon adoption review, canary-first rollback (#3012) ([#3020](https://github.com/agentic-machinery/machinery/pull/3020))
- Spend expiring allowance in the last 24 hours, earliest reset first ([#3055](https://github.com/agentic-machinery/machinery/pull/3055))
- Audit reported changes against task evidence ([#3052](https://github.com/agentic-machinery/machinery/pull/3052))
- Show KubeDojo's current goal, done, in progress, blocked and pace ([#3099](https://github.com/agentic-machinery/machinery/pull/3099))

### Changed

- Read fleet state from the Monitor instead of CLI sweeps ([#3048](https://github.com/agentic-machinery/machinery/pull/3048))
- Support change declarations in the disposable provider ([#3061](https://github.com/agentic-machinery/machinery/pull/3061))
- Design for handling, logging and alerting every signal ([#3070](https://github.com/agentic-machinery/machinery/pull/3070))
- Reuse task paths in warm collector scans ([#3083](https://github.com/agentic-machinery/machinery/pull/3083))
- Inventory of the Learn Ukrainian and KubeDojo API UIs ([#3104](https://github.com/agentic-machinery/machinery/pull/3104))

### Fixed

- Provision locked browser packages for read-only placed runs ([#3040](https://github.com/agentic-machinery/machinery/pull/3040))
- Wait for green CI and keep incomplete reviews retryable ([#3041](https://github.com/agentic-machinery/machinery/pull/3041))
- Recover KEV and Codex feeds and track KubeDojo announcements ([#3043](https://github.com/agentic-machinery/machinery/pull/3043))
- Treat continue-on-error failures as advisory in infra evidence ([#3046](https://github.com/agentic-machinery/machinery/pull/3046))
- Let placed writers review and take over bound PRs ([#3049](https://github.com/agentic-machinery/machinery/pull/3049))
- Provide Sources to untagged placed curriculum workers ([#3050](https://github.com/agentic-machinery/machinery/pull/3050))
- Enforce the review of record in machinery's merge-group CI Gate ([#3059](https://github.com/agentic-machinery/machinery/pull/3059))
- Let placed PR reviewers read GitHub checks and logs ([#3065](https://github.com/agentic-machinery/machinery/pull/3065))
- Require a diagnosis before a third PR for an issue ([#3060](https://github.com/agentic-machinery/machinery/pull/3060))
- Let Claude inspect captures saved in its task artifacts ([#3067](https://github.com/agentic-machinery/machinery/pull/3067))
- Name skipped pinned key-test nodes and document clearing a whole-wheel guard ([#3063](https://github.com/agentic-machinery/machinery/pull/3063))
- Serve open journal incidents and stop false missing-checkout errors ([#3069](https://github.com/agentic-machinery/machinery/pull/3069))
- Run repository tests in read-only review sandboxes ([#3075](https://github.com/agentic-machinery/machinery/pull/3075))
- End SSH calls to a server that disappeared ([#3084](https://github.com/agentic-machinery/machinery/pull/3084))
- Keep structured output references in root definitions ([#3079](https://github.com/agentic-machinery/machinery/pull/3079))
- Distinguish superseded merge groups from missing reviews ([#3100](https://github.com/agentic-machinery/machinery/pull/3100))
- Remove finished work that cleanup kept forever ([#3106](https://github.com/agentic-machinery/machinery/pull/3106))

### Removed

- Remove retired and unused Monitor routes ([#3047](https://github.com/agentic-machinery/machinery/pull/3047))
- Remove the last three retired Monitor routes ([#3071](https://github.com/agentic-machinery/machinery/pull/3071))

<a id="v0.1.142"></a>
## [0.1.142] - 2026-12-20 [YANKED]

Withdrawn: release acceptance failed at adopt PR.

### Added

- Automatic 04:00/17:00 UTC release windows, Neon adoption review, canary-first rollback (#3012) ([#3020](https://github.com/agentic-machinery/machinery/pull/3020))
- Spend expiring allowance in the last 24 hours, earliest reset first ([#3055](https://github.com/agentic-machinery/machinery/pull/3055))
- Audit reported changes against task evidence ([#3052](https://github.com/agentic-machinery/machinery/pull/3052))

### Changed

- Read fleet state from the Monitor instead of CLI sweeps ([#3048](https://github.com/agentic-machinery/machinery/pull/3048))
- Support change declarations in the disposable provider ([#3061](https://github.com/agentic-machinery/machinery/pull/3061))
- Design for handling, logging and alerting every signal ([#3070](https://github.com/agentic-machinery/machinery/pull/3070))
- Reuse task paths in warm collector scans ([#3083](https://github.com/agentic-machinery/machinery/pull/3083))

### Fixed

- Provision locked browser packages for read-only placed runs ([#3040](https://github.com/agentic-machinery/machinery/pull/3040))
- Wait for green CI and keep incomplete reviews retryable ([#3041](https://github.com/agentic-machinery/machinery/pull/3041))
- Recover KEV and Codex feeds and track KubeDojo announcements ([#3043](https://github.com/agentic-machinery/machinery/pull/3043))
- Treat continue-on-error failures as advisory in infra evidence ([#3046](https://github.com/agentic-machinery/machinery/pull/3046))
- Let placed writers review and take over bound PRs ([#3049](https://github.com/agentic-machinery/machinery/pull/3049))
- Provide Sources to untagged placed curriculum workers ([#3050](https://github.com/agentic-machinery/machinery/pull/3050))
- Enforce the review of record in machinery's merge-group CI Gate ([#3059](https://github.com/agentic-machinery/machinery/pull/3059))
- Let placed PR reviewers read GitHub checks and logs ([#3065](https://github.com/agentic-machinery/machinery/pull/3065))
- Require a diagnosis before a third PR for an issue ([#3060](https://github.com/agentic-machinery/machinery/pull/3060))
- Let Claude inspect captures saved in its task artifacts ([#3067](https://github.com/agentic-machinery/machinery/pull/3067))
- Name skipped pinned key-test nodes and document clearing a whole-wheel guard ([#3063](https://github.com/agentic-machinery/machinery/pull/3063))
- Serve open journal incidents and stop false missing-checkout errors ([#3069](https://github.com/agentic-machinery/machinery/pull/3069))
- Run repository tests in read-only review sandboxes ([#3075](https://github.com/agentic-machinery/machinery/pull/3075))
- End SSH calls to a server that disappeared ([#3084](https://github.com/agentic-machinery/machinery/pull/3084))
- Keep structured output references in root definitions ([#3079](https://github.com/agentic-machinery/machinery/pull/3079))

### Removed

- Remove retired and unused Monitor routes ([#3047](https://github.com/agentic-machinery/machinery/pull/3047))
- Remove the last three retired Monitor routes ([#3071](https://github.com/agentic-machinery/machinery/pull/3071))

<a id="v0.1.141"></a>
## [0.1.141] - 2026-12-20

### Added

- Weekly subscription pace bars and fast /api/state/pace/v1 endpoint ([#2999](https://github.com/agentic-machinery/machinery/pull/2999))
- Actively enforce coordinator context handoff boundary (#2952) ([#3013](https://github.com/agentic-machinery/machinery/pull/3013))
- Per-pool spend_down setting for codex:a and 'credits left' on weekly pace view (#3009) ([#3011](https://github.com/agentic-machinery/machinery/pull/3011))
- Unified daily on-server intake package (Part of #3019) ([#3025](https://github.com/agentic-machinery/machinery/pull/3025))

### Changed

- [hold] feat(admission): add separate per-turn cap for read-only reviews (#2983) ([#3005](https://github.com/agentic-machinery/machinery/pull/3005))
- Replace stale LEARN_UKRAINIAN_PRIMARY_REPO_ROOT in host commands ([#3006](https://github.com/agentic-machinery/machinery/pull/3006))
- Pin Node 26.15.1 LTS and bundled npm 11.21.3 (#2500) ([#3007](https://github.com/agentic-machinery/machinery/pull/3007))

### Fixed

- Let AGY b coordinators launch children and settle refused starts ([#3026](https://github.com/agentic-machinery/machinery/pull/3026))
- Preserve placed read-only artifacts and relay questions ([#3029](https://github.com/agentic-machinery/machinery/pull/3029))
- Supply locked browser packages and verify Sources on placed runs ([#3031](https://github.com/agentic-machinery/machinery/pull/3031))
- Prune displaced Sources generations after exact backup readback ([#3033](https://github.com/agentic-machinery/machinery/pull/3033))
- Deliver read-only AGY reports to the parent ([#3036](https://github.com/agentic-machinery/machinery/pull/3036))
- Retire the compaction recall test for all Claude seats ([#3034](https://github.com/agentic-machinery/machinery/pull/3034))

<a id="v0.1.140"></a>
## [0.1.140] - 2026-12-19

### Added

- Move post-release PR creation into release_advance while preserving product-consumer.pin (#2915) ([#3001](https://github.com/agentic-machinery/machinery/pull/3001))
- Add fail-closed release-cut queue priority (#2915) ([#3000](https://github.com/agentic-machinery/machinery/pull/3000))
- Real-use warm/burst charging and derived 4 GiB memory floor ([#2995](https://github.com/agentic-machinery/machinery/pull/2995))

### Fixed

- Pin explicit clock in issue_upkeep.main and test_issue_upkeep ([#3002](https://github.com/agentic-machinery/machinery/pull/3002))

<a id="v0.1.139"></a>
## [0.1.139] - 2026-12-18

### Added

- Fill-peer-first default placement and bounded pool burst margin ([#2987](https://github.com/agentic-machinery/machinery/pull/2987))
- Enforce REST budget and ETag reuse for snapshot_collector and backoff in stalled_work ([#2992](https://github.com/agentic-machinery/machinery/pull/2992))

### Fixed

- Unify top bar, fix news fallback/ingestion, and hide compact recall from human journal ([#2980](https://github.com/agentic-machinery/machinery/pull/2980))
- Avoid OPSEC host-port match in shift delivery_idempotency_key (#2991) ([#2993](https://github.com/agentic-machinery/machinery/pull/2993))
- Block unguarded npx fetches, isolate exec npm cache, and preserve --silent -- run (C-12064) ([#2994](https://github.com/agentic-machinery/machinery/pull/2994))
- Separate slot wait from test timeout and fix advance resume (#2915, #2921, #2922) ([#2990](https://github.com/agentic-machinery/machinery/pull/2990))

<a id="v0.1.138"></a>
## [0.1.138] - 2026-12-18

### Added

- Request one coordinator handoff at 200,000 context tokens (#2952) ([#2966](https://github.com/agentic-machinery/machinery/pull/2966))
- Repair seat-wait filing/watcher and add deterministic coordinator watch (#2953) ([#2965](https://github.com/agentic-machinery/machinery/pull/2965))
- Report daily coordinator shift tokens and output (#2954) ([#2964](https://github.com/agentic-machinery/machinery/pull/2964))
- Show pool burn, its consumers and burn alerts ([#2971](https://github.com/agentic-machinery/machinery/pull/2971))
- Add bounded fail-closed coordinator peer relay (#2960 PR C1) ([#2973](https://github.com/agentic-machinery/machinery/pull/2973))
- Admit Gemini Helium (gemini-helium) as trial-only AGY model ([#2974](https://github.com/agentic-machinery/machinery/pull/2974))
- Enforce per-worker cgroup memory caps, OOM attribution, and test-slot clamping (#2960 PR A) ([#2972](https://github.com/agentic-machinery/machinery/pull/2972))
- Surface Claude post-compaction base and guard warnings ([#2975](https://github.com/agentic-machinery/machinery/pull/2975))
- Show clickable links on owner-wait asks ([#2976](https://github.com/agentic-machinery/machinery/pull/2976))
- P50 worker booking, fail-closed memory PSI gate, and fleet orchestrator cap ([#2979](https://github.com/agentic-machinery/machinery/pull/2979))

### Changed

- Make headless Chrome telemetry probe event-driven (#2961) ([#2962](https://github.com/agentic-machinery/machinery/pull/2962))
- Clarify native compaction and handoff triggers in Claude CTO skill ([#2970](https://github.com/agentic-machinery/machinery/pull/2970))
- Set Claude CTO post-compaction handoff to 200K and drop recall trigger ([#2978](https://github.com/agentic-machinery/machinery/pull/2978))

### Fixed

- Allow explicitly pinned Neon coordinators on AGY b ([#2957](https://github.com/agentic-machinery/machinery/pull/2957))
- Choose the account least ahead of pace when none is behind ([#2967](https://github.com/agentic-machinery/machinery/pull/2967))
- Prove tag provenance and the product wheel pin before install ([#2968](https://github.com/agentic-machinery/machinery/pull/2968))
- Resolve lint_test_assertions scan root from Git top-level ([#2977](https://github.com/agentic-machinery/machinery/pull/2977))

<a id="v0.1.137"></a>
## [0.1.137] - 2026-12-18

### Added

- Add catch-up, which asks first whether old work is still needed ([#2934](https://github.com/agentic-machinery/machinery/pull/2934))
- Give reviewers one short, reversible start page ([#2937](https://github.com/agentic-machinery/machinery/pull/2937))
- Shorten coordinator, worker and research starts ([#2944](https://github.com/agentic-machinery/machinery/pull/2944))

### Changed

- Make timed traceback evidence deterministic during covered AST unparsing ([#2959](https://github.com/agentic-machinery/machinery/pull/2959))

### Fixed

- Verify the branch head before workspace smoke dispatch ([#2945](https://github.com/agentic-machinery/machinery/pull/2945))
- Use native compaction and check judgment before recovery ([#2946](https://github.com/agentic-machinery/machinery/pull/2946))
- Reserve test memory as slots are claimed ([#2947](https://github.com/agentic-machinery/machinery/pull/2947))
- Allow six charged rounds for verified Ukrainian content ([#2951](https://github.com/agentic-machinery/machinery/pull/2951))
- Retain legacy reservations until test callers drain ([#2956](https://github.com/agentic-machinery/machinery/pull/2956))

<a id="v0.1.136"></a>
## [0.1.136] - 2026-12-17

### Added

- Add deterministic OSV and CISA KEV advisory matcher ([#2925](https://github.com/agentic-machinery/machinery/pull/2925))
- Opt eligible Astra code writers into short rules ([#2926](https://github.com/agentic-machinery/machinery/pull/2926))

### Fixed

- Enforce whole-wheel consumer guards with named failing nodes pre-publish ([#2927](https://github.com/agentic-machinery/machinery/pull/2927))
- Stage sealed child results after settlement ([#2930](https://github.com/agentic-machinery/machinery/pull/2930))
- Count only local writers against the host limit ([#2931](https://github.com/agentic-machinery/machinery/pull/2931))
- Settle placed writes after main advances ([#2933](https://github.com/agentic-machinery/machinery/pull/2933))

<a id="v0.1.135"></a>
## [0.1.135] - 2026-12-17

### Added

- Choose expiring accounts first and add account watch ([#2911](https://github.com/agentic-machinery/machinery/pull/2911))
- Add news store, /api/news read endpoint, and /news page ([#2909](https://github.com/agentic-machinery/machinery/pull/2909))
- Advance cut releases automatically until ready to install ([#2917](https://github.com/agentic-machinery/machinery/pull/2917))
- Add unified seat-wait for mail, CTO workers, and routine filing ([#2912](https://github.com/agentic-machinery/machinery/pull/2912))
- Hand sealed task results by name (#2908) ([#2916](https://github.com/agentic-machinery/machinery/pull/2916))

### Changed

- Fix(review) clarify single-use security sign-off and flag repetition ([#2901](https://github.com/agentic-machinery/machinery/pull/2901))
- Fix(release) record adoption verdicts and explain reviewer account pins ([#2902](https://github.com/agentic-machinery/machinery/pull/2902))
- Fix(dispatch) record placed Sources counts and correct handshake order ([#2903](https://github.com/agentic-machinery/machinery/pull/2903))
- Prove fetch credential isolation from Git's inputs, not a live server ([#2913](https://github.com/agentic-machinery/machinery/pull/2913))

### Fixed

- Bind independent sign-off to Ukrainian approvals ([#2918](https://github.com/agentic-machinery/machinery/pull/2918))

<a id="v0.1.134"></a>
## [0.1.134] - 2026-12-17

### Changed

- Prioritize ULIF and VESUM by language facet ([#2896](https://github.com/agentic-machinery/machinery/pull/2896))

### Fixed

- Restore bound Claude weekly capacity in snapshot mode ([#2898](https://github.com/agentic-machinery/machinery/pull/2898))
- Require Sources readiness for placed Ukrainian jobs ([#2900](https://github.com/agentic-machinery/machinery/pull/2900))

<a id="v0.1.133"></a>
## [0.1.133] - 2026-12-17

### Added

- Trusted coordinator roster, detail endpoint and two-field public surface ([#2890](https://github.com/agentic-machinery/machinery/pull/2890))

### Fixed

- Preserve placement and shared pytest slots for bound AGY writers ([#2894](https://github.com/agentic-machinery/machinery/pull/2894))

<a id="v0.1.132"></a>
## [0.1.132] - 2026-12-17

### Added

- Reconcile outside review requests from one inbox ([#2882](https://github.com/agentic-machinery/machinery/pull/2882))
- Coordinator landing timestamps, cache visibility and same-repo PR attribution ([#2889](https://github.com/agentic-machinery/machinery/pull/2889))

### Fixed

- Count genuine reviews within the current PR budget ([#2879](https://github.com/agentic-machinery/machinery/pull/2879))
- Require a healthy Sources tunnel for Ukrainian peer tasks ([#2880](https://github.com/agentic-machinery/machinery/pull/2880))
- Isolate analytics and share confirmed telemetry reads ([#2885](https://github.com/agentic-machinery/machinery/pull/2885))
- Wait for the requested run and admit turns on lane anchors ([#2891](https://github.com/agentic-machinery/machinery/pull/2891))
- Bind adopt PR authorship and refresh product-pin provenance ([#2892](https://github.com/agentic-machinery/machinery/pull/2892))

<a id="v0.1.131"></a>
## [0.1.131] - 2026-12-16

### Added

- Place bounded staged inputs and expose worker scope ([#2872](https://github.com/agentic-machinery/machinery/pull/2872))

### Changed

- Index CI attempts once per report and query read ([#2869](https://github.com/agentic-machinery/machinery/pull/2869))
- Share collector reads and release stalled telemetry waiters ([#2870](https://github.com/agentic-machinery/machinery/pull/2870))
- Register willow ([#2875](https://github.com/agentic-machinery/machinery/pull/2875))

### Fixed

- Return typed dispatch refusals and augment login PATH in peer relay ([#2867](https://github.com/agentic-machinery/machinery/pull/2867))
- Follow GitHub visibility while keeping stale milestone data available ([#2871](https://github.com/agentic-machinery/machinery/pull/2871))
- Expire disposable staged inputs and old orphan sidecars ([#2873](https://github.com/agentic-machinery/machinery/pull/2873))
- Require current visibility for public task, statistics and telemetry views ([#2874](https://github.com/agentic-machinery/machinery/pull/2874))
- Restrict delegate task details to trusted local requests ([#2877](https://github.com/agentic-machinery/machinery/pull/2877))

<a id="v0.1.130"></a>
## [0.1.130] - 2026-12-16

### Changed

- Serve fleet requests, orient, and telemetry error windows from snapshot store ([#2860](https://github.com/agentic-machinery/machinery/pull/2860))

### Fixed

- Verify deployed registrations on pinned worker releases ([#2861](https://github.com/agentic-machinery/machinery/pull/2861))
- Register machinery overflow root #2862 ([#2863](https://github.com/agentic-machinery/machinery/pull/2863))
- Run relayed review-dispatch and review-resolve in repository cwd ([#2865](https://github.com/agentic-machinery/machinery/pull/2865))

<a id="v0.1.129"></a>
## [0.1.129] - 2026-12-16

### Added

- 4-group nav, refresh focus preservation, phone card fix, partial journal brief (#2598) ([#2848](https://github.com/agentic-machinery/machinery/pull/2848))
- Serve page reads from out-of-process SQLite WAL snapshots (#1965) ([#2849](https://github.com/agentic-machinery/machinery/pull/2849))
- Refuse inconsistent worker briefs before launch ([#2850](https://github.com/agentic-machinery/machinery/pull/2850))
- Shared writer, offline check and /api/credits route ([#2852](https://github.com/agentic-machinery/machinery/pull/2852))

### Changed

- Halve the delivery skills and adopt the best recent tstack and pstack ideas ([#2853](https://github.com/agentic-machinery/machinery/pull/2853))

### Fixed

- Keep AGY, Claude and Codex workers on their admitted release ([#2851](https://github.com/agentic-machinery/machinery/pull/2851))
- Seed cold-start snapshot due times from phase start ([#2855](https://github.com/agentic-machinery/machinery/pull/2855))
- Retain safe startup diagnostics for placed workers ([#2854](https://github.com/agentic-machinery/machinery/pull/2854))
- Pass per-user ssh -F in peer_relay and surface dispatch refusal reasons ([#2856](https://github.com/agentic-machinery/machinery/pull/2856))

<a id="v0.1.128"></a>
## [0.1.128] - 2026-12-15

### Fixed

- Recover the seat through one user service ([#2842](https://github.com/agentic-machinery/machinery/pull/2842))
- Keep the CTO terminal attached across restarts ([#2846](https://github.com/agentic-machinery/machinery/pull/2846))

### Removed

- Remove Work API routes and cache lifecycle (#2824) ([#2841](https://github.com/agentic-machinery/machinery/pull/2841))

<a id="v0.1.127"></a>
## [0.1.127] - 2026-12-15

### Added

- Unify PR round identity, separate content acceptance, and fold detail tables ([#2816](https://github.com/agentic-machinery/machinery/pull/2816))
- Daily brief endpoint and Morning edition home ([#2834](https://github.com/agentic-machinery/machinery/pull/2834))
- Plain words on Telemetry, Releases, Retros, Projects, Fleet and Comms ([#2833](https://github.com/agentic-machinery/machinery/pull/2833))
- Shared palette, reviewer precision, machinery history limits, and home 24h journal ([#2843](https://github.com/agentic-machinery/machinery/pull/2843))

### Changed

- Telemetry: separate work failures from refused starts and reporting faults ([#2819](https://github.com/agentic-machinery/machinery/pull/2819))
- Rank limits soonest-first, align quota pages, keep routing reading, fix owner-wait Date lag ([#2821](https://github.com/agentic-machinery/machinery/pull/2821))
- Projects: named projects first, 24h landed work, blocker titles, ready list, and explicit history gaps ([#2828](https://github.com/agentic-machinery/machinery/pull/2828))
- Lead Fleet with active workers and Comms with unresolved deliveries ([#2830](https://github.com/agentic-machinery/machinery/pull/2830))
- Switch progress and orientation off the Work API ([#2836](https://github.com/agentic-machinery/machinery/pull/2836))

### Fixed

- Force non-interactive cleanup in Semgrep check script ([#2818](https://github.com/agentic-machinery/machinery/pull/2818))
- Fix filtered leaders, failed-period clearing, reviewed_prs, and refusal labels ([#2822](https://github.com/agentic-machinery/machinery/pull/2822))
- Bound ownership memory and isolate unreadable PR heads ([#2826](https://github.com/agentic-machinery/machinery/pull/2826))
- Reload operating settings and apply the configured handoff limit ([#2814](https://github.com/agentic-machinery/machinery/pull/2814))
- Allow four concurrent coordinator turns ([#2832](https://github.com/agentic-machinery/machinery/pull/2832))
- Place eligible work against peer capacity and restore review bindings ([#2835](https://github.com/agentic-machinery/machinery/pull/2835))
- Keep worker outcomes across additive host updates ([#2838](https://github.com/agentic-machinery/machinery/pull/2838))
- Keep idle TLS clients from blocking the credential test and explain fetch refusals ([#2839](https://github.com/agentic-machinery/machinery/pull/2839))
- Keep contract canaries on the candidate server ([#2844](https://github.com/agentic-machinery/machinery/pull/2844))

<a id="v0.1.126"></a>
## [0.1.126] - 2026-12-15

### Added

- Show coordinator work and health on Overview ([#2806](https://github.com/agentic-machinery/machinery/pull/2806))

### Changed

- [hold] feat(orchestration): bind CTO readiness to one durable Fleet delivery ([#2802](https://github.com/agentic-machinery/machinery/pull/2802))
- [hold] feat(launcher): start the next CTO generation after supervised close ([#2807](https://github.com/agentic-machinery/machinery/pull/2807))
- [hold] docs(cto): end both CTO handoffs with the ready command ([#2808](https://github.com/agentic-machinery/machinery/pull/2808))
- Report a shutdown hold after the record is consumed ([#2815](https://github.com/agentic-machinery/machinery/pull/2815))

### Fixed

- Route new issues and guard completed closes ([#2809](https://github.com/agentic-machinery/machinery/pull/2809))

<a id="v0.1.125"></a>
## [0.1.125] - 2026-12-15

### Added

- Wait on durable inbox state and confirm CTO delivery outcomes ([#2783](https://github.com/agentic-machinery/machinery/pull/2783))
- Render reports from fresh authoritative reads ([#2789](https://github.com/agentic-machinery/machinery/pull/2789))
- Lead planning with unspent pool warnings ([#2793](https://github.com/agentic-machinery/machinery/pull/2793))

### Changed

- Restore live owner-wait checks and add the host IaC rule ([#2761](https://github.com/agentic-machinery/machinery/pull/2761))
- Split the CTO skill into a shared core and one file per harness ([#2794](https://github.com/agentic-machinery/machinery/pull/2794))

### Fixed

- Fail closed on a looping Monitor tasks directory ([#2753](https://github.com/agentic-machinery/machinery/pull/2753))
- Size shared test memory and worker reserves from peaks ([#2754](https://github.com/agentic-machinery/machinery/pull/2754))
- Distinguish awk regexp operands from division ([#2752](https://github.com/agentic-machinery/machinery/pull/2752))
- Fail the page when a child-target setup command is rejected ([#2757](https://github.com/agentic-machinery/machinery/pull/2757))
- Classify the API Credits benefit refusal as rate_limited ([#2758](https://github.com/agentic-machinery/machinery/pull/2758))
- Qualify formal reviewers at every tier ([#2755](https://github.com/agentic-machinery/machinery/pull/2755))
- Name the failing MCP server and phase for worker MCP failures ([#2759](https://github.com/agentic-machinery/machinery/pull/2759))
- Drop the secret-named constant behind code scanning alert 76 ([#2760](https://github.com/agentic-machinery/machinery/pull/2760))
- Isolate exhausted Claude API accounts before launch ([#2762](https://github.com/agentic-machinery/machinery/pull/2762))
- Pin write worker hooks to the admitted release ([#2763](https://github.com/agentic-machinery/machinery/pull/2763))
- Stop requiring real FOLK modules in curriculum-lifecycle pilot validator ([#2784](https://github.com/agentic-machinery/machinery/pull/2784))
- Run AGY read-only and write workers on peers ([#2785](https://github.com/agentic-machinery/machinery/pull/2785))
- Let local account B writes launch and request review ([#2790](https://github.com/agentic-machinery/machinery/pull/2790))
- Keep stat-validated model catalog cache across stats collections ([#2791](https://github.com/agentic-machinery/machinery/pull/2791))
- Defer read-only workers when host load exceeds the CPU limit ([#2788](https://github.com/agentic-machinery/machinery/pull/2788))

<a id="v0.1.124"></a>
## [0.1.124] - 2026-12-14

### Changed

- Include Astra profiles in the support inventory (#2710) ([#2711](https://github.com/agentic-machinery/machinery/pull/2711))
- Keep active turns working through status replies ([#2713](https://github.com/agentic-machinery/machinery/pull/2713))
- Make routine diagnostics work in both harnesses ([#2720](https://github.com/agentic-machinery/machinery/pull/2720))
- Document the silent CTO prompt hook and read-only Fleet replies ([#2751](https://github.com/agentic-machinery/machinery/pull/2751))

### Fixed

- Explain a pending handoff to the other provider ([#2718](https://github.com/agentic-machinery/machinery/pull/2718))
- Distinguish quoted message text from landing commands (#2700) ([#2717](https://github.com/agentic-machinery/machinery/pull/2717))
- Reject unusable diagnostic replies ([#2723](https://github.com/agentic-machinery/machinery/pull/2723))
- Close directed CTO handoffs without replay (#2688) ([#2719](https://github.com/agentic-machinery/machinery/pull/2719))
- Prevent accidental numeric awk output in primary checkouts ([#2726](https://github.com/agentic-machinery/machinery/pull/2726))
- Use current primary cleanliness with retained author proof ([#2727](https://github.com/agentic-machinery/machinery/pull/2727))
- Distinguish unavailable issue evidence from an empty queue ([#2728](https://github.com/agentic-machinery/machinery/pull/2728))
- Verify direct checks separately from PR execution ([#2736](https://github.com/agentic-machinery/machinery/pull/2736))
- Keep real fixture page checks reliable under bounded browser startup (#2734) ([#2738](https://github.com/agentic-machinery/machinery/pull/2738))
- Retain Monitor backoff during directed handoffs ([#2730](https://github.com/agentic-machinery/machinery/pull/2730))
- Audit all registered protected checkouts from the standalone workspace ([#2731](https://github.com/agentic-machinery/machinery/pull/2731))
- Distinguish temporary CTO Monitor outages from unverified authority ([#2740](https://github.com/agentic-machinery/machinery/pull/2740))
- Accept green conditional runs and name missing revisions ([#2742](https://github.com/agentic-machinery/machinery/pull/2742))
- Keep Codex CTO prompts silent across inbox states ([#2744](https://github.com/agentic-machinery/machinery/pull/2744))
- Explain when to retry stale reviewer routing ([#2747](https://github.com/agentic-machinery/machinery/pull/2747))
- Preserve read-only results across coordinator questions ([#2749](https://github.com/agentic-machinery/machinery/pull/2749))

<a id="v0.1.123"></a>
## [0.1.123] - 2026-12-14

### Added

- Support portable Astra advice and difficult coding profiles ([#2709](https://github.com/agentic-machinery/machinery/pull/2709))

### Changed

- Surface strategy and the live decision at startup ([#2691](https://github.com/agentic-machinery/machinery/pull/2691))
- Capture the author worktree before dispatch settlement ([#2697](https://github.com/agentic-machinery/machinery/pull/2697))
- Route Machinery concurrency, launcher and security authoring to Astra ([#2703](https://github.com/agentic-machinery/machinery/pull/2703))

### Fixed

- Recognize quoted searches and text-only briefs ([#2692](https://github.com/agentic-machinery/machinery/pull/2692))
- Keep tracker fields out of CTO recall questions ([#2695](https://github.com/agentic-machinery/machinery/pull/2695))
- Verify required PR workflows on branches without a queue ([#2702](https://github.com/agentic-machinery/machinery/pull/2702))

<a id="v0.1.122"></a>
## [0.1.122] - 2026-12-13

### Added

- Add bounded page fact checks to verify_run (#2640) ([#2674](https://github.com/agentic-machinery/machinery/pull/2674))

### Fixed

- Mint CTO recall from the full handoff on an empty stream ([#2679](https://github.com/agentic-machinery/machinery/pull/2679))
- Give native Codex a 500,000-token usable window ([#2680](https://github.com/agentic-machinery/machinery/pull/2680))
- Preserve plain CTO handoff facts after named bullets ([#2683](https://github.com/agentic-machinery/machinery/pull/2683))
- Reject nonphysical Claude launcher paths in CTO readiness ([#2684](https://github.com/agentic-machinery/machinery/pull/2684))
- Keep historical ledger decoding off the refresh path ([#2686](https://github.com/agentic-machinery/machinery/pull/2686))
- Preserve age findings during verified CTO recovery (#2682) ([#2685](https://github.com/agentic-machinery/machinery/pull/2685))

<a id="v0.1.121"></a>
## [0.1.121] - 2026-12-13

### Added

- Migrate driver scope, systemd units and runbooks to machinery dir ([#2652](https://github.com/agentic-machinery/machinery/pull/2652))

### Fixed

- Fail closed on AI Accounts reporting symlink-loop RuntimeError (#2530) ([#2656](https://github.com/agentic-machinery/machinery/pull/2656))
- Broker PR reviews for AGY workers ([#2663](https://github.com/agentic-machinery/machinery/pull/2663))
- Record Codex hook trust on workspace deploy ([#2667](https://github.com/agentic-machinery/machinery/pull/2667))
- Recover commands stopped by terminal job control ([#2671](https://github.com/agentic-machinery/machinery/pull/2671))
- Report typed dispatch and review refusals ([#2673](https://github.com/agentic-machinery/machinery/pull/2673))

### Removed

- Retire Sonnet from runtime defaults, adapters, gates and canaries ([#2666](https://github.com/agentic-machinery/machinery/pull/2666))

<a id="v0.1.120"></a>
## [0.1.120] - 2026-12-13

### Added

- Resolve per-user machinery settings with a legacy fallback ([#2645](https://github.com/agentic-machinery/machinery/pull/2645))
- Probe provider startup readiness ([#2653](https://github.com/agentic-machinery/machinery/pull/2653))

### Fixed

- Report malformed shfmt output ([#2637](https://github.com/agentic-machinery/machinery/pull/2637))
- Canonicalize Monitor cache roots at context setup ([#2638](https://github.com/agentic-machinery/machinery/pull/2638))
- Record verified merge-group CI and cleanup ([#2644](https://github.com/agentic-machinery/machinery/pull/2644))
- Attribute AGY terminal NOT_FOUND errors ([#2609](https://github.com/agentic-machinery/machinery/pull/2609))
- Recover cancelled CTO handoffs ([#2650](https://github.com/agentic-machinery/machinery/pull/2650))
- Make CTO SessionEnd compatible with native hooks ([#2651](https://github.com/agentic-machinery/machinery/pull/2651))

<a id="v0.1.119"></a>
## [0.1.119] - 2026-12-12

### Added

- Bind native provider handoff and recovery ([#2632](https://github.com/agentic-machinery/machinery/pull/2632))

<a id="v0.1.118"></a>
## [0.1.118] - 2026-12-12

### Added

- Let GPT-6.3 Astra write complex code and content ([#2634](https://github.com/agentic-machinery/machinery/pull/2634))
- Show Claude Code worker request usage ([#2617](https://github.com/agentic-machinery/machinery/pull/2617))

### Fixed

- Exclude planned cache waits from slow-request warnings ([#2628](https://github.com/agentic-machinery/machinery/pull/2628))
- Show worker slots per placement server ([#2625](https://github.com/agentic-machinery/machinery/pull/2625))
- Register machinery overflow root #2631 ([#2633](https://github.com/agentic-machinery/machinery/pull/2633))

<a id="v0.1.117"></a>
## [0.1.117] - 2026-12-12

### Added

- Admit Astra for the native Codex CTO seat ([#2604](https://github.com/agentic-machinery/machinery/pull/2604))
- Lead with the oldest owner decision and save theme ([#2603](https://github.com/agentic-machinery/machinery/pull/2603))
- Relay Monitor reads and issue search to read-only workers ([#2575](https://github.com/agentic-machinery/machinery/pull/2575))
- Build reproducible machinery-shfmt wheels ([#2622](https://github.com/agentic-machinery/machinery/pull/2622))
- Gate native Codex CTO workspace startup ([#2619](https://github.com/agentic-machinery/machinery/pull/2619))
- Configure named projects from the fleet registry ([#2623](https://github.com/agentic-machinery/machinery/pull/2623))

### Fixed

- Group Codex process rejections by error kind ([#2564](https://github.com/agentic-machinery/machinery/pull/2564))
- Bind adopt reviews to the product checkout ([#2569](https://github.com/agentic-machinery/machinery/pull/2569))
- Let orchestrators read child PR review replies ([#2568](https://github.com/agentic-machinery/machinery/pull/2568))
- Make PR detail failure isolation tests deterministic ([#2574](https://github.com/agentic-machinery/machinery/pull/2574))
- Describe all inventoried firing alerts ([#2583](https://github.com/agentic-machinery/machinery/pull/2583))
- Keep proven stalls routing with missing Git evidence ([#2588](https://github.com/agentic-machinery/machinery/pull/2588))
- Keep route and status class in slow request digests ([#2587](https://github.com/agentic-machinery/machinery/pull/2587))
- Relay exact-head PR reviews for placed writers ([#2573](https://github.com/agentic-machinery/machinery/pull/2573))
- Isolate watcher recovery from launcher cold start ([#2601](https://github.com/agentic-machinery/machinery/pull/2601))
- Report Monitor lease read transport failures ([#2605](https://github.com/agentic-machinery/machinery/pull/2605))
- Bound projection waits on delegate inventory ([#2602](https://github.com/agentic-machinery/machinery/pull/2602))
- Bind successors to replacement pull requests ([#2606](https://github.com/agentic-machinery/machinery/pull/2606))
- Surface Grok usage probe outages in subscriptions ([#2607](https://github.com/agentic-machinery/machinery/pull/2607))
- Account for Claude credit spend and expiry ([#2571](https://github.com/agentic-machinery/machinery/pull/2571))
- Require browser-capable reviewers for UI changes ([#2611](https://github.com/agentic-machinery/machinery/pull/2611))
- Preserve safe Codex exec rejection reasons ([#2612](https://github.com/agentic-machinery/machinery/pull/2612))
- Isolate Claude formal review health by account ([#2614](https://github.com/agentic-machinery/machinery/pull/2614))
- Report criterion execution before issue closure ([#2618](https://github.com/agentic-machinery/machinery/pull/2618))
- Reduce startup and routine tool output ([#2620](https://github.com/agentic-machinery/machinery/pull/2620))
- Keep delegate task cache writes off the inventory read path ([#2616](https://github.com/agentic-machinery/machinery/pull/2616))
- Admit the machinery-shfmt publish workflow ([#2627](https://github.com/agentic-machinery/machinery/pull/2627))

<a id="v0.1.116"></a>
## [0.1.116] - 2026-12-12

### Added

- Allow gpt-6.3-astra on the Codex credit lanes ([#2557](https://github.com/agentic-machinery/machinery/pull/2557))
- OpenCode route for OpenAI API-key endpoints (#2549) ([#2551](https://github.com/agentic-machinery/machinery/pull/2551))

### Changed

- Parallelize PR invariants and narrow Semgrep scans ([#2560](https://github.com/agentic-machinery/machinery/pull/2560))
- Parser differential spike and packaging plan (#2553) ([#2555](https://github.com/agentic-machinery/machinery/pull/2555))

### Fixed

- Read per-account headroom and Codex credits in resolver ([#2554](https://github.com/agentic-machinery/machinery/pull/2554))
- Bind ownership checks and preserve refused placed bundles ([#2562](https://github.com/agentic-machinery/machinery/pull/2562))
- Accept AGY account pins in reviewer dispatch ([#2561](https://github.com/agentic-machinery/machinery/pull/2561))

<a id="v0.1.115"></a>
## [0.1.115] - 2026-12-12

### Added

- Categorize model stats by work type and lead with quality ([#2517](https://github.com/agentic-machinery/machinery/pull/2517))
- Polish Overview, Routing, Fleet, PRs, Releases, and Retros (#2516 slice 3, supersedes #2534) ([#2538](https://github.com/agentic-machinery/machinery/pull/2538))
- Consolidate Subscriptions table, use Gemini labels, drop SubQ/catalog clutter (#2516 slice 5) ([#2547](https://github.com/agentic-machinery/machinery/pull/2547))
- Add gpt-6.3-astra as OpenAI advisor, council and tough-problem seat ([#2544](https://github.com/agentic-machinery/machinery/pull/2544))
- Carry non-security P2 findings in every round (C-10586 part 1) ([#2550](https://github.com/agentic-machinery/machinery/pull/2550))

### Changed

- Telemetry: failure-first layout, server health & attribution, dataset freshness (#2516 slice 2) ([#2522](https://github.com/agentic-machinery/machinery/pull/2522))

### Fixed

- Explain unknown Fleet worker freshness ([#2532](https://github.com/agentic-machinery/machinery/pull/2532))
- Project validated host configs on private tmpfs without host siblings ([#2523](https://github.com/agentic-machinery/machinery/pull/2523))
- Explain incomplete milestone history ([#2537](https://github.com/agentic-machinery/machinery/pull/2537))
- Keep model-stats token snapshot fresh, unify single-flight accounting, and prevent cold 504s ([#2541](https://github.com/agentic-machinery/machinery/pull/2541))
- Reconcile Comms failure counts, dead-letter detail, and runbook (#2524) ([#2539](https://github.com/agentic-machinery/machinery/pull/2539))

### Removed

- Remove milestones.html (308 to /projects) and fleet-hygiene.html (#2516 slice 4) ([#2545](https://github.com/agentic-machinery/machinery/pull/2545))

<a id="v0.1.114"></a>
## [0.1.114] - 2026-12-11

### Added

- Show AI account quota and credits ([#2509](https://github.com/agentic-machinery/machinery/pull/2509))

### Changed

- Ask the owner when a CTO preference conflicts with an order ([#2513](https://github.com/agentic-machinery/machinery/pull/2513))
- Keep the second AGY account in Monitor subscriptions ([#2508](https://github.com/agentic-machinery/machinery/pull/2508))

### Fixed

- Hydrate Codex dispatch turns ([#2512](https://github.com/agentic-machinery/machinery/pull/2512))
- Honor verified Codex credits at zero plan allowance ([#2514](https://github.com/agentic-machinery/machinery/pull/2514))

<a id="v0.1.113"></a>
## [0.1.113] - 2026-12-11

### Added

- Stat-validate daemon config caches and route review configs live ([#2478](https://github.com/agentic-machinery/machinery/pull/2478))
- API credit pools for Claude kk/szb and Codex api, spend from dispatch tokens ([#2480](https://github.com/agentic-machinery/machinery/pull/2480))
- Show release pipeline status ([#2485](https://github.com/agentic-machinery/machinery/pull/2485))
- Neon on Gemini API credits through OpenCode (successor of #2475) ([#2486](https://github.com/agentic-machinery/machinery/pull/2486))
- Neon reviews code and infra on AGY account b while account a stays paused ([#2489](https://github.com/agentic-machinery/machinery/pull/2489))

### Changed

- Check a gate claim's breadth; send operator bot messages with the helper ([#2496](https://github.com/agentic-machinery/machinery/pull/2496))
- Register overflow epics root #13882 ([#2498](https://github.com/agentic-machinery/machinery/pull/2498))

### Fixed

- Attribute every task event to the server it ran on ([#2481](https://github.com/agentic-machinery/machinery/pull/2481))
- Editorial pins on unpushed heads no longer spend the review budget ([#2494](https://github.com/agentic-machinery/machinery/pull/2494))
- Seat-only review dispatches skip the review budget gate ([#2503](https://github.com/agentic-machinery/machinery/pull/2503))
- Status and wait leave a task alone when its supervisor's liveness is unknown ([#2504](https://github.com/agentic-machinery/machinery/pull/2504))

<a id="v0.1.112"></a>
## [0.1.112] - 2026-12-10

### Fixed

- Reuse AGY config projection for nested reviews ([#2469](https://github.com/agentic-machinery/machinery/pull/2469))
- Honor verified Codex credit balance when plan allowance is exhausted ([#2467](https://github.com/agentic-machinery/machinery/pull/2467))

<a id="v0.1.111"></a>
## [0.1.111] - 2026-12-10

### Added

- Placed write workers publish from the peer ([#2456](https://github.com/agentic-machinery/machinery/pull/2456))
- Move dispatch admission limits to runtime config ([#2455](https://github.com/agentic-machinery/machinery/pull/2455))

<a id="v0.1.110"></a>
## [0.1.110] - 2026-12-10

### Added

- Fold stray Unreleased changelog lines instead of refusing the cut ([#2443](https://github.com/agentic-machinery/machinery/pull/2443))
- Add runtime config override layer and write-boundary protection ([#2454](https://github.com/agentic-machinery/machinery/pull/2454))
- Let account b serve formal reviews and bound attempts ([#2453](https://github.com/agentic-machinery/machinery/pull/2453))
- Route models, review ladders, and account defaults through runtime config layer ([#2459](https://github.com/agentic-machinery/machinery/pull/2459))

### Changed

- Allow one CTO extension of a PR review budget ([#2433](https://github.com/agentic-machinery/machinery/pull/2433))
- Skip the Unreleased changelog check on main pushes ([#2447](https://github.com/agentic-machinery/machinery/pull/2447))

### Fixed

- Default placement settings to the state root ([#2438](https://github.com/agentic-machinery/machinery/pull/2438))
- Project checked host binding and selector into account-b writes ([#2441](https://github.com/agentic-machinery/machinery/pull/2441))
- Accept inline cards for Low-tier PRs ([#2444](https://github.com/agentic-machinery/machinery/pull/2444))
- Serve the saved routing budget at once after a restart ([#2442](https://github.com/agentic-machinery/machinery/pull/2442))
- A conserved grok pool holds every Grok and Cursor dispatch ([#2445](https://github.com/agentic-machinery/machinery/pull/2445))
- Disable the Grok formal review route ([#2458](https://github.com/agentic-machinery/machinery/pull/2458))
- Configure canary subscription accounts ([#2461](https://github.com/agentic-machinery/machinery/pull/2461))

<a id="v0.1.109"></a>
## [0.1.109] - 2026-12-10

### Changed

- Register overflow root #2425 for the machinery epics stream ([#2430](https://github.com/agentic-machinery/machinery/pull/2430))

### Fixed

- Keep unpublished lesson checks out of the lineage gate (replacement) ([#2417](https://github.com/agentic-machinery/machinery/pull/2417))
- Use verified Grok telemetry when Cursor is hot ([#2432](https://github.com/agentic-machinery/machinery/pull/2432))
- Count live children against the turn cap ([#2431](https://github.com/agentic-machinery/machinery/pull/2431))

### Removed

- Drop per-test CTO approval; review checks each new test's defect class ([#2427](https://github.com/agentic-machinery/machinery/pull/2427))

<a id="v0.1.108"></a>
## [0.1.108] - 2026-12-10

### Fixed

- Name the writer task and the checkout kind in primary-dirt audit records (#2402) ([#2406](https://github.com/agentic-machinery/machinery/pull/2406))
- Build each Monitor derived value outside the context lock ([#2416](https://github.com/agentic-machinery/machinery/pull/2416))
- Admit review for proven infrastructure failures ([#2414](https://github.com/agentic-machinery/machinery/pull/2414))

<a id="v0.1.107"></a>
## [0.1.107] - 2026-12-10

### Added

- Two Gemini (AGY) accounts with per-account choice, meters and pacing (cap continuation) ([#2389](https://github.com/agentic-machinery/machinery/pull/2389))
- AGY account b runs workspace-write and has its own Claude/GPT pool ([#2399](https://github.com/agentic-machinery/machinery/pull/2399))

### Changed

- Cut Monitor CPU, memory retention and slow-route latency ([#2386](https://github.com/agentic-machinery/machinery/pull/2386))
- Advance product-consumer pin to product main 7fbedfc8 ([#2392](https://github.com/agentic-machinery/machinery/pull/2392))
- Cut dispatch startup 5.1x with stat-validated caches and parallel prep (#2387) ([#2388](https://github.com/agentic-machinery/machinery/pull/2388))
- Make designated approval a three-member council with Neon ([#2396](https://github.com/agentic-machinery/machinery/pull/2396))

### Fixed

- Honor per-account Claude API-key spend limits ([#2379](https://github.com/agentic-machinery/machinery/pull/2379))
- Let the write scaler rise on kernel-averaged headroom, not the disk alert band ([#2382](https://github.com/agentic-machinery/machinery/pull/2382))
- Turn Grok formal review back on now that its setup refusal is fixed ([#2384](https://github.com/agentic-machinery/machinery/pull/2384))
- Resolve server IDs from the host binding ([#2395](https://github.com/agentic-machinery/machinery/pull/2395))
- Show stale pool drain plans and export their alert inputs ([#2394](https://github.com/agentic-machinery/machinery/pull/2394))
- Give AGY account b's pool a reset-credit source ([#2398](https://github.com/agentic-machinery/machinery/pull/2398))
- Count only PR review dispatches as PR review rounds ([#2401](https://github.com/agentic-machinery/machinery/pull/2401))

<a id="v0.1.106"></a>
## [0.1.106] - 2026-12-09

### Fixed

- Register the Codex KubeDojo slot ([#2378](https://github.com/agentic-machinery/machinery/pull/2378))

<a id="v0.1.105"></a>
## [0.1.105] - 2026-12-09

### Added

- Flag reviewer and pool anomalies on the daily report ([#2372](https://github.com/agentic-machinery/machinery/pull/2372))
- Run claude and codex write workers on the peer and land their commits on main ([#2374](https://github.com/agentic-machinery/machinery/pull/2374))

### Fixed

- Report free-reset inventory and observed early resets ([#2371](https://github.com/agentic-machinery/machinery/pull/2371))
- Placed formal reviews bind the review schema through a release link; exec failures reach main ([#2375](https://github.com/agentic-machinery/machinery/pull/2375))

<a id="v0.1.104"></a>
## [0.1.104] - 2026-12-09

### Added

- Findings block only with a trigger and an origin; the round budget spans the supersede chain ([#2324](https://github.com/agentic-machinery/machinery/pull/2324))
- Grok formal review on with a sampled approval audit; Sol off Google-authored code ([#2326](https://github.com/agentic-machinery/machinery/pull/2326))
- Scale the live write-worker cap ([#2357](https://github.com/agentic-machinery/machinery/pull/2357))

### Changed

- KubeDojo harness trial plan with a telemetry baseline ([#2346](https://github.com/agentic-machinery/machinery/pull/2346))
- Operating config for limits, routing overrides and usage by activity ([#2364](https://github.com/agentic-machinery/machinery/pull/2364))

### Fixed

- Launch placed Claude runs on products without a Sources server ([#2344](https://github.com/agentic-machinery/machinery/pull/2344))
- Count settled timeouts by kind ([#2347](https://github.com/agentic-machinery/machinery/pull/2347))
- Name the check that refused a provider setup ([#2349](https://github.com/agentic-machinery/machinery/pull/2349))
- Run startup checks before advisory probes ([#2348](https://github.com/agentic-machinery/machinery/pull/2348))
- Attach completion evidence to owner-wait answers ([#2350](https://github.com/agentic-machinery/machinery/pull/2350))
- Let full review seats run the validator under their hooks ([#2353](https://github.com/agentic-machinery/machinery/pull/2353))
- Add full-review mounts before the state-root seal ([#2354](https://github.com/agentic-machinery/machinery/pull/2354))
- Take a Grok reply from its final turn only ([#2363](https://github.com/agentic-machinery/machinery/pull/2363))
- Pause Neon code/infra review and Grok formal review until their restore conditions ([#2359](https://github.com/agentic-machinery/machinery/pull/2359))
- Placed learn-ukrainian runs pass the boundary canary; hello reads the nested runner slice ([#2365](https://github.com/agentic-machinery/machinery/pull/2365))

<a id="v0.1.103"></a>
## [0.1.103] - 2026-12-08

### Added

- Hourly disk census by category, served per server in the Monitor API and home page ([#2307](https://github.com/agentic-machinery/machinery/pull/2307))
- One retro-ledger parser with schema v2 and a validate CLI ([#2312](https://github.com/agentic-machinery/machinery/pull/2312))
- Show AGY and Grok sign-in status in Monitor ([#2310](https://github.com/agentic-machinery/machinery/pull/2310))

### Changed

- Page credits line record, writer and census ([#2335](https://github.com/agentic-machinery/machinery/pull/2335))

### Fixed

- Isolate stale usage in the routing budget ([#2298](https://github.com/agentic-machinery/machinery/pull/2298))
- Wait on sandbox and scope pipes with poll, not select ([#2306](https://github.com/agentic-machinery/machinery/pull/2306))
- Poll test pipes and PTYs for readiness ([#2318](https://github.com/agentic-machinery/machinery/pull/2318))
- Publish scratch readiness markers atomically ([#2323](https://github.com/agentic-machinery/machinery/pull/2323))
- Size admission class reserves from measured worker peaks ([#2320](https://github.com/agentic-machinery/machinery/pull/2320))
- Fetch pinned commits during peer prepare ([#2319](https://github.com/agentic-machinery/machinery/pull/2319))
- Start native Grok runs without the refused --add-dir ([#2331](https://github.com/agentic-machinery/machinery/pull/2331))
- Stop one foreign entry withholding the whole task-store sweep ([#2330](https://github.com/agentic-machinery/machinery/pull/2330))
- Bind placed runs to their registered product ([#2333](https://github.com/agentic-machinery/machinery/pull/2333))
- Close answered owner questions and reject duplicate asks ([#2334](https://github.com/agentic-machinery/machinery/pull/2334))

<a id="v0.1.102"></a>
## [0.1.102] - 2026-12-08

### Added

- Attribute test-prune coverage to child processes, no completeness claim ([#2285](https://github.com/agentic-machinery/machinery/pull/2285))
- SSH hands for a peer server (multi-server step 0b C1) ([#2287](https://github.com/agentic-machinery/machinery/pull/2287))
- Judge test-prune tests whose only child is the system git on their own measurements ([#2292](https://github.com/agentic-machinery/machinery/pull/2292))
- Place public read-only tasks on a peer ([#2286](https://github.com/agentic-machinery/machinery/pull/2286))

### Changed

- Sync workflow.md Tests D-classes and ci-gate run-rerun default ([#2278](https://github.com/agentic-machinery/machinery/pull/2278))
- Pin the ttl clock in the planned-pool routing agreement test ([#2283](https://github.com/agentic-machinery/machinery/pull/2283))
- Block only on findings with a reachable trigger and an origin ([#2276](https://github.com/agentic-machinery/machinery/pull/2276))
- Share timestamp parsing and formatting ([#2274](https://github.com/agentic-machinery/machinery/pull/2274))
- Share the live activity track listing ([#2288](https://github.com/agentic-machinery/machinery/pull/2288))
- Fix stale module name and dead test citations ([#2291](https://github.com/agentic-machinery/machinery/pull/2291))
- Stop the model-stats collect from starving every Monitor route ([#2294](https://github.com/agentic-machinery/machinery/pull/2294))
- Decode each event-log segment once per process ([#2296](https://github.com/agentic-machinery/machinery/pull/2296))
- Cut per-scan task-store work in the Monitor collectors ([#2299](https://github.com/agentic-machinery/machinery/pull/2299))

### Fixed

- SSH hands answer only for synced state and release the requested run first ([#2295](https://github.com/agentic-machinery/machinery/pull/2295))
- Wait on write-boundary pipes with poll, not select ([#2301](https://github.com/agentic-machinery/machinery/pull/2301))

<a id="v0.1.101"></a>
## [0.1.101] - 2026-12-08

### Added

- Add pr-thread-reply and pr-thread-resolve verbs ([#2231](https://github.com/agentic-machinery/machinery/pull/2231))
- Add three evidence-driven moonshot workflows ([#2244](https://github.com/agentic-machinery/machinery/pull/2244))
- Add the test-prune skill and its CI evidence workflow ([#2245](https://github.com/agentic-machinery/machinery/pull/2245))
- Show free resets and expiries by pool ([#2266](https://github.com/agentic-machinery/machinery/pull/2266))

### Changed

- One locked settle-and-discard path for every placement exit (#2222) ([#2224](https://github.com/agentic-machinery/machinery/pull/2224))
- Document review thread replies and resolution ([#2234](https://github.com/agentic-machinery/machinery/pull/2234))
- Verify owner waits and missing items before reporting ([#2238](https://github.com/agentic-machinery/machinery/pull/2238))
- Replace the critical-path coverage floor ([#2243](https://github.com/agentic-machinery/machinery/pull/2243))
- Duplicate-parametrization - merge 5 tests (#2240) ([#2246](https://github.com/agentic-machinery/machinery/pull/2246))
- Bump the npm group with 6 updates ([#2248](https://github.com/agentic-machinery/machinery/pull/2248))
- Subsumed-by-coverage - remove 3, merge 0 tests (#2240) ([#2247](https://github.com/agentic-machinery/machinery/pull/2247))
- Reuse Git hygiene report lookups ([#2260](https://github.com/agentic-machinery/machinery/pull/2260))
- Reduce work on four slow API routes ([#2265](https://github.com/agentic-machinery/machinery/pull/2265))
- Refuse new low-signal tests in review guidance ([#2271](https://github.com/agentic-machinery/machinery/pull/2271))
- Document run-rerun recovery for startup_failure PR runs ([#2273](https://github.com/agentic-machinery/machinery/pull/2273))

### Fixed

- Admit external recipient host-verify-canary (Refs #2040) ([#2227](https://github.com/agentic-machinery/machinery/pull/2227))
- Settle worktrees across fleet repos before Git hygiene (#2210) ([#2226](https://github.com/agentic-machinery/machinery/pull/2226))
- Dispatch recordable resolver seats and carry inherited security sign-off ([#2228](https://github.com/agentic-machinery/machinery/pull/2228))
- Cache .venv rebuildability per inventory and bound settlement lock waits ([#2229](https://github.com/agentic-machinery/machinery/pull/2229))
- Count settlements in their finish window ([#2236](https://github.com/agentic-machinery/machinery/pull/2236))
- Settle crashed-child turn leases and record turn timing ([#2239](https://github.com/agentic-machinery/machinery/pull/2239))
- Confirm test-prune kills on the restored module ([#2249](https://github.com/agentic-machinery/machinery/pull/2249))
- Admit an incoherent success for exact-head review ([#2255](https://github.com/agentic-machinery/machinery/pull/2255))
- Allow test-prune evidence and rebind smoke workflows ([#2257](https://github.com/agentic-machinery/machinery/pull/2257))
- Recover zero-job startup failures together ([#2262](https://github.com/agentic-machinery/machinery/pull/2262))
- Relaunch a never-spawned task under its own task id ([#2263](https://github.com/agentic-machinery/machinery/pull/2263))
- Classify Git cleanup rows by repository and checkout ([#2267](https://github.com/agentic-machinery/machinery/pull/2267))

<a id="v0.1.100"></a>
## [0.1.100] - 2026-12-07

### Added

- Keep per-repository hygiene metrics current ([#2218](https://github.com/agentic-machinery/machinery/pull/2218))

### Fixed

- Run the hourly worktree settlement retry on a detached state root (#2210) ([#2212](https://github.com/agentic-machinery/machinery/pull/2212))
- Claude routing follows the bound account burn plan ([#2221](https://github.com/agentic-machinery/machinery/pull/2221))
- Expire stale worker memory peaks ([#2220](https://github.com/agentic-machinery/machinery/pull/2220))

<a id="v0.1.99"></a>
## [0.1.99] - 2026-12-06

### Added

- Show weekly CTO retros and how their decisions were delivered ([#2183](https://github.com/agentic-machinery/machinery/pull/2183))
- Daily read-only issue-upkeep report across the fleet ([#2207](https://github.com/agentic-machinery/machinery/pull/2207))
- Fleet hygiene page and metrics from the leftovers report ([#2209](https://github.com/agentic-machinery/machinery/pull/2209))

### Fixed

- Admit typed run_id and run_attempt workflow inputs ([#2198](https://github.com/agentic-machinery/machinery/pull/2198))
- Name the real cause when the message plane mode cannot be resolved ([#2203](https://github.com/agentic-machinery/machinery/pull/2203))

<a id="v0.1.98"></a>
## [0.1.98] - 2026-12-06

### Added

- Native Grok route with verified login save-back and its own pool (#2133, supersedes #2151) ([#2155](https://github.com/agentic-machinery/machinery/pull/2155))
- Auto-dispatch review and record custody for release PRs (#2140) ([#2160](https://github.com/agentic-machinery/machinery/pull/2160))
- Show and filter the emitting server ([#2172](https://github.com/agentic-machinery/machinery/pull/2172))
- Show the server for each live agent ([#2171](https://github.com/agentic-machinery/machinery/pull/2171))
- Pace every paid pool against its owner reset model ([#2173](https://github.com/agentic-machinery/machinery/pull/2173))
- Run unpinned dispatches on the account furthest behind pace ([#2174](https://github.com/agentic-machinery/machinery/pull/2174))
- Per-repo git leftovers report at /api/git/cleanup?repo= ([#2189](https://github.com/agentic-machinery/machinery/pull/2189))
- Sweep every fleet repo and prove branch safety by PR head SHA ([#2190](https://github.com/agentic-machinery/machinery/pull/2190))

### Changed

- Run affected product tests against machinery PR wheels ([#2142](https://github.com/agentic-machinery/machinery/pull/2142))
- Bump filelock to 4.3.2 to close security alerts ([#2144](https://github.com/agentic-machinery/machinery/pull/2144))
- Register overflow root #2145 for the machinery epics stream ([#2150](https://github.com/agentic-machinery/machinery/pull/2150))
- Grant a path when approving a step that writes it ([#2148](https://github.com/agentic-machinery/machinery/pull/2148))
- Document native Grok dispatch (#2158) ([#2162](https://github.com/agentic-machinery/machinery/pull/2162))

### Fixed

- Credit an unchanged landing of the dispatch branch ([#2149](https://github.com/agentic-machinery/machinery/pull/2149))
- Hold new launches while the release contract canary runs (#2132) ([#2143](https://github.com/agentic-machinery/machinery/pull/2143))
- Stop charging base-branch content in a merge to the worker (#2153) ([#2154](https://github.com/agentic-machinery/machinery/pull/2154))
- Run consumer acceptance before tagging and make dry run opt-in (#2138) ([#2156](https://github.com/agentic-machinery/machinery/pull/2156))
- Exclude editorial calls from PR round budgets ([#2157](https://github.com/agentic-machinery/machinery/pull/2157))
- Use the native Grok route for evaluations ([#2161](https://github.com/agentic-machinery/machinery/pull/2161))
- Preserve published Cursor Grok verdicts ([#2167](https://github.com/agentic-machinery/machinery/pull/2167))
- Clean up release cut work directories ([#2168](https://github.com/agentic-machinery/machinery/pull/2168))
- Preserve the checkout when checklist takes --repo ([#2166](https://github.com/agentic-machinery/machinery/pull/2166))
- Disable inline TruffleHog suppressions ([#2169](https://github.com/agentic-machinery/machinery/pull/2169))
- Build installed-wheel product-consumer venv in a .venv directory ([#2176](https://github.com/agentic-machinery/machinery/pull/2176))
- Warm routing-budget before contending startup warmers ([#2175](https://github.com/agentic-machinery/machinery/pull/2175))
- Judge bound lesson review independence by lesson writer ([#2179](https://github.com/agentic-machinery/machinery/pull/2179))
- Refresh the product adoption snapshot with the candidate wheel before consumer tests ([#2187](https://github.com/agentic-machinery/machinery/pull/2187))
- End ordinary turns when a Stop hook cannot bootstrap ([#2194](https://github.com/agentic-machinery/machinery/pull/2194))
- Book warm write workers at steady use plus one shared test-burst pool ([#2193](https://github.com/agentic-machinery/machinery/pull/2193))
- Narrow Ukrainian cited-fact triggers and refuse whitespace-wrapped parenthetical glosses ([#2195](https://github.com/agentic-machinery/machinery/pull/2195))

<a id="v0.1.97"></a>
## [0.1.97] - 2026-12-05

### Added

- Routing rows name the work by its card (#1663) ([#2096](https://github.com/agentic-machinery/machinery/pull/2096))
- Report nightly task-store retention ([#2095](https://github.com/agentic-machinery/machinery/pull/2095))
- Prove completed batch lineage across turns ([#2126](https://github.com/agentic-machinery/machinery/pull/2126))
- Return a task's events, metrics, logs and traces in one trace (#1712) ([#2127](https://github.com/agentic-machinery/machinery/pull/2127))
- Agents start from one bounded Monitor steering snapshot (#2119) ([#2131](https://github.com/agentic-machinery/machinery/pull/2131))

### Changed

- Restore six pytest shards on merge_group (#2044 trial rollback) ([#2084](https://github.com/agentic-machinery/machinery/pull/2084))
- Full-stop steward mode, Trivial-tier readiness, pre-PR pointer ([#2090](https://github.com/agentic-machinery/machinery/pull/2090))
- State the Trivial-tier waiver in the merge policy ([#2101](https://github.com/agentic-machinery/machinery/pull/2101))
- Pass --claude-account to resolve-reviewer ([#2106](https://github.com/agentic-machinery/machinery/pull/2106))
- Time the superlinear scan check on process CPU ([#2110](https://github.com/agentic-machinery/machinery/pull/2110))
- Prefilter claims, single-scan stat cache, narrow repo lock ([#2125](https://github.com/agentic-machinery/machinery/pull/2125))

### Fixed

- Run deferred importers in PR shards ([#2087](https://github.com/agentic-machinery/machinery/pull/2087))
- Project Cursor grok_bot window in routing budget (#1810) ([#2093](https://github.com/agentic-machinery/machinery/pull/2093))
- Let an outside reviewer cover shared commits ([#2094](https://github.com/agentic-machinery/machinery/pull/2094))
- Judge the contract canary before tagging and publishing ([#2092](https://github.com/agentic-machinery/machinery/pull/2092))
- Human ages, 44px header buttons, favicon 204, API version label ([#2097](https://github.com/agentic-machinery/machinery/pull/2097))
- Flag actionable driver state ([#2099](https://github.com/agentic-machinery/machinery/pull/2099))
- Judge Claude seats on the account the review runs on ([#2103](https://github.com/agentic-machinery/machinery/pull/2103))
- Scope Ukrainian learner-content quorum to learn-ukrainian (#2100) ([#2104](https://github.com/agentic-machinery/machinery/pull/2104))
- Keep the task binding in the Codex exec shell ([#2112](https://github.com/agentic-machinery/machinery/pull/2112))
- Count every live worker against the memory pool (#2107) ([#2108](https://github.com/agentic-machinery/machinery/pull/2108))
- Resolve the session temp directory in the primary write guard (#2111) ([#2113](https://github.com/agentic-machinery/machinery/pull/2113))
- Tell Codex workers the forced-rm rule at launch (#2115) ([#2117](https://github.com/agentic-machinery/machinery/pull/2117))
- Bind Cursor's login directory so a token refresh saves (#2114) ([#2116](https://github.com/agentic-machinery/machinery/pull/2116))
- Planning meters, card parsing and self-host state read live data (#2118) ([#2122](https://github.com/agentic-machinery/machinery/pull/2122))
- Calibrate lu.slice worker memory reserves by provider and mode (#2121) ([#2129](https://github.com/agentic-machinery/machinery/pull/2129))
- Record a --cwd attach lock timeout as a setup refusal ([#2130](https://github.com/agentic-machinery/machinery/pull/2130))

<a id="v0.1.96"></a>
## [0.1.96] - 2026-12-04

### Added

- Stamp settle_by deadline in record, message, and status ([#2078](https://github.com/agentic-machinery/machinery/pull/2078))

### Changed

- Isolate release resource tests from inherited host task state ([#2008](https://github.com/agentic-machinery/machinery/pull/2008))
- Send disposable worker output to task scratch (#2005) ([#2018](https://github.com/agentic-machinery/machinery/pull/2018))
- Release resource tests own their umask (#2016) ([#2017](https://github.com/agentic-machinery/machinery/pull/2017))
- Register overflow epics root #13668 ([#2020](https://github.com/agentic-machinery/machinery/pull/2020))
- Loader refuses a group-writable settings file (#2016) ([#2021](https://github.com/agentic-machinery/machinery/pull/2021))
- Document library hold/lift refusal and verify-selection ([#2028](https://github.com/agentic-machinery/machinery/pull/2028))
- Brief stop condition names a proof the worker can run ([#2030](https://github.com/agentic-machinery/machinery/pull/2030))
- Share one cap-guard process across refusal cases ([#2034](https://github.com/agentic-machinery/machinery/pull/2034))
- Share immutable git repos across branch-guard cases ([#2037](https://github.com/agentic-machinery/machinery/pull/2037))
- Refresh durations for cap-guard and branch-guard tests ([#2038](https://github.com/agentic-machinery/machinery/pull/2038))
- Answer --help and usage errors without loading execution modules ([#2047](https://github.com/agentic-machinery/machinery/pull/2047))
- Startup reads the journal, firing alerts and owner promises first ([#2048](https://github.com/agentic-machinery/machinery/pull/2048))
- Refresh pytest shard weights and publish inventories ([#2049](https://github.com/agentic-machinery/machinery/pull/2049))
- Collect PR repository invariants once ([#2052](https://github.com/agentic-machinery/machinery/pull/2052))
- Recorder prints each failed or errored node as its report arrives ([#2055](https://github.com/agentic-machinery/machinery/pull/2055))
- Escape pytest node IDs in the shard and record-check log lines ([#2058](https://github.com/agentic-machinery/machinery/pull/2058))
- Record dispatch-to-first-output timings ([#2059](https://github.com/agentic-machinery/machinery/pull/2059))
- Claim cost stays flat as a recipient backlog grows ([#2054](https://github.com/agentic-machinery/machinery/pull/2054))
- Escape test paths and node IDs in pg_skip_guard and split_tests output ([#2062](https://github.com/agentic-machinery/machinery/pull/2062))
- Cache immutable push_sandbox templates in test_git_push_scan ([#2063](https://github.com/agentic-machinery/machinery/pull/2063))
- Isolate override subprocess host state ([#2065](https://github.com/agentic-machinery/machinery/pull/2065))
- Restore pytest shard weights from before the #2049 refresh ([#2068](https://github.com/agentic-machinery/machinery/pull/2068))
- Run eight pytest shards on merge_group (#2044 trial) ([#2075](https://github.com/agentic-machinery/machinery/pull/2075))
- Keep process reports within the Monitor budget ([#2077](https://github.com/agentic-machinery/machinery/pull/2077))

### Fixed

- Count native AGY Gemini failures in the Gemini pool ([#2014](https://github.com/agentic-machinery/machinery/pull/2014))
- Charge heads for rejected structured replies ([#2012](https://github.com/agentic-machinery/machinery/pull/2012))
- Keep a reply split over several final messages (#2015) ([#2019](https://github.com/agentic-machinery/machinery/pull/2019))
- Refuse chmod of published generations and verify selection hash (#2023) ([#2025](https://github.com/agentic-machinery/machinery/pull/2025))
- Shard PR tests that execute changed files (#2024) ([#2031](https://github.com/agentic-machinery/machinery/pull/2031))
- Remove early-exit pipes under pipefail in CI Gate and fleet-security (#2033) ([#2036](https://github.com/agentic-machinery/machinery/pull/2036))
- Attest the Claude Code executor ([#2035](https://github.com/agentic-machinery/machinery/pull/2035))
- Reuse GitHub reads the scheduled sweep already answered ([#2041](https://github.com/agentic-machinery/machinery/pull/2041))
- One reset-aware admission and per-pool attribution ([#2042](https://github.com/agentic-machinery/machinery/pull/2042))
- Validate Cursor run markers before excluding them from build fingerprints ([#2043](https://github.com/agentic-machinery/machinery/pull/2043))
- Refuse an empty or whitespace-only message body ([#2073](https://github.com/agentic-machinery/machinery/pull/2073))
- Serve the first routing budget after startup warms it ([#2070](https://github.com/agentic-machinery/machinery/pull/2070))
- Takeovers keep the paused worker's account ([#2069](https://github.com/agentic-machinery/machinery/pull/2069))
- Skip digest on owner-unreadable regular files in tmp-sweep manifest (#1859) ([#2074](https://github.com/agentic-machinery/machinery/pull/2074))
- Stage failed PR pytest shard results ([#2080](https://github.com/agentic-machinery/machinery/pull/2080))
- Name unclassified PR CI failures ([#2082](https://github.com/agentic-machinery/machinery/pull/2082))
- Initialize validated roots once at dispatcher startup (#2067) ([#2079](https://github.com/agentic-machinery/machinery/pull/2079))

<a id="v0.1.95"></a>
## [0.1.95] - 2026-12-03

### Added

- Prune expired staged CI JUnit attempts ([#1963](https://github.com/agentic-machinery/machinery/pull/1963))
- Add per-reviewer unlabelled outcome counts and planted-defect scorer ([#1982](https://github.com/agentic-machinery/machinery/pull/1982))
- Add the Sources generation prune command ([#1993](https://github.com/agentic-machinery/machinery/pull/1993))

### Changed

- Add daily telemetry learn loop, runbook method and mistake lines (#1938) ([#1941](https://github.com/agentic-machinery/machinery/pull/1941))
- State the 10 s API probe cap in the verify skill ([#1946](https://github.com/agentic-machinery/machinery/pull/1946))
- Clarify telemetry triggers query in full-send skill ([#1956](https://github.com/agentic-machinery/machinery/pull/1956))
- Explain retained temp scratch ownership ([#1950](https://github.com/agentic-machinery/machinery/pull/1950))
- Align process_report wording with daily rolling 7-day data pack ([#1968](https://github.com/agentic-machinery/machinery/pull/1968))
- Cut task-store stat sweeps in Monitor background refresh ([#1967](https://github.com/agentic-machinery/machinery/pull/1967))
- Add code-scanning triage row 73 ([#1971](https://github.com/agentic-machinery/machinery/pull/1971))
- Share the Semgrep baseline check with authors ([#1969](https://github.com/agentic-machinery/machinery/pull/1969))
- Allow attested Grok to author security code ([#1976](https://github.com/agentic-machinery/machinery/pull/1976))
- Judge the Claude CTO reserve on the weekly reading only (#1952) ([#1975](https://github.com/agentic-machinery/machinery/pull/1975))
- Rename trusted_core_context so CodeQL stops flagging it (#1844) ([#1977](https://github.com/agentic-machinery/machinery/pull/1977))
- Bound Monitor task refresh and retention ([#1979](https://github.com/agentic-machinery/machinery/pull/1979))
- Record three cycle and filing fixes ([#1985](https://github.com/agentic-machinery/machinery/pull/1985))
- [hold] Re-anchor the kube-dojo stream ([#1996](https://github.com/agentic-machinery/machinery/pull/1996))

### Fixed

- Match decoded JSON text-block values in retained Sources captures ([#1932](https://github.com/agentic-machinery/machinery/pull/1932))
- Run legacy Cursor formal reviews with --single-turn ([#1935](https://github.com/agentic-machinery/machinery/pull/1935))
- Bound the write-boundary import path list in task records ([#1939](https://github.com/agentic-machinery/machinery/pull/1939))
- Run pre-review checks and refuse review dispatch on failed checks ([#1944](https://github.com/agentic-machinery/machinery/pull/1944))
- Let every pool with headroom burn; hold only a Claude CTO-seat reserve ([#1937](https://github.com/agentic-machinery/machinery/pull/1937))
- Name PR CI failures from attempt evidence ([#1947](https://github.com/agentic-machinery/machinery/pull/1947))
- Keep the process report within the Monitor budget ([#1949](https://github.com/agentic-machinery/machinery/pull/1949))
- Tolerate reset jitter in drain plans ([#1960](https://github.com/agentic-machinery/machinery/pull/1960))
- Settle merged work as done when proof arrives after exit ([#1962](https://github.com/agentic-machinery/machinery/pull/1962))
- Bound serialized task records ([#1961](https://github.com/agentic-machinery/machinery/pull/1961))
- Record would-downgrade findings in shadow mode, audit-free security reads (#1942) ([#1964](https://github.com/agentic-machinery/machinery/pull/1964))
- Join late deliveries and exact review spans ([#1973](https://github.com/agentic-machinery/machinery/pull/1973))
- Require outcomes for blocking verdicts ([#1972](https://github.com/agentic-machinery/machinery/pull/1972))
- Bind Cursor findings to the installed schema and skip failing review seats ([#1990](https://github.com/agentic-machinery/machinery/pull/1990))
- Pass worktree root to pytest retention and reclaim recorded task scratch (#1859) ([#1992](https://github.com/agentic-machinery/machinery/pull/1992))
- Charge heads for rejected completed reviews ([#1991](https://github.com/agentic-machinery/machinery/pull/1991))
- Rate destructive storage paths as high risk ([#1999](https://github.com/agentic-machinery/machinery/pull/1999))
- Count only sockets and FIFOs as scratch rendezvous ([#1995](https://github.com/agentic-machinery/machinery/pull/1995))
- Refuse Sources publish when a stage lease breaks ([#2001](https://github.com/agentic-machinery/machinery/pull/2001))
- Settle relaunch build refusals as typed failures (#1997) ([#2002](https://github.com/agentic-machinery/machinery/pull/2002))

<a id="v0.1.94"></a>
## [0.1.94] - 2026-12-02

### Fixed

- Require exact user slice and proper lu.slice descendant (#1917) ([#1918](https://github.com/agentic-machinery/machinery/pull/1918))
- A large terminal task record no longer blocks the pause ([#1920](https://github.com/agentic-machinery/machinery/pull/1920))
- Bound per-file evidence in task records ([#1923](https://github.com/agentic-machinery/machinery/pull/1923))
- Retain full native Claude Sources results ([#1924](https://github.com/agentic-machinery/machinery/pull/1924))
- Fetch target main before creating a worktree ([#1926](https://github.com/agentic-machinery/machinery/pull/1926))
- Ignore cursor-agent .running runtime state in build digest ([#1931](https://github.com/agentic-machinery/machinery/pull/1931))

<a id="v0.1.93"></a>
## [0.1.93] - 2026-12-02 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Fixed

- Require exact user slice and proper lu.slice descendant (#1917) ([#1918](https://github.com/agentic-machinery/machinery/pull/1918))
- A large terminal task record no longer blocks the pause ([#1920](https://github.com/agentic-machinery/machinery/pull/1920))
- Bound per-file evidence in task records ([#1923](https://github.com/agentic-machinery/machinery/pull/1923))
- Retain full native Claude Sources results ([#1924](https://github.com/agentic-machinery/machinery/pull/1924))
- Fetch target main before creating a worktree ([#1926](https://github.com/agentic-machinery/machinery/pull/1926))

<a id="v0.1.92"></a>
## [0.1.92] - 2026-12-02

### Added

- Estimate Codex API credit spend ([#1900](https://github.com/agentic-machinery/machinery/pull/1900))

### Changed

- Register overflow root #1907 for the machinery epics stream ([#1909](https://github.com/agentic-machinery/machinery/pull/1909))
- Register overflow root #13588 for the product epics stream ([#1913](https://github.com/agentic-machinery/machinery/pull/1913))

### Fixed

- Make Journal retryable and summarize private PRs ([#1899](https://github.com/agentic-machinery/machinery/pull/1899))
- Claude driver and CTO seats auto-compact at the 1M profile window ([#1903](https://github.com/agentic-machinery/machinery/pull/1903))
- Finish Cursor review checks before the verdict ([#1910](https://github.com/agentic-machinery/machinery/pull/1910))
- Satisfy Ukrainian quorum for two-family authorship ([#1911](https://github.com/agentic-machinery/machinery/pull/1911))
- Withhold a project-state report when worktree listing fails ([#1914](https://github.com/agentic-machinery/machinery/pull/1914))

<a id="v0.1.91"></a>
## [0.1.91] - 2026-12-02

### Added

- Recognise Grok Build 2.x behind cursor-agent and refuse it for formal review (#1777 phase 1) ([#1868](https://github.com/agentic-machinery/machinery/pull/1868))
- Use deadline-aware subscription pool targets ([#1882](https://github.com/agentic-machinery/machinery/pull/1882))
- Weekly process report for the Sunday retro (#1880) ([#1885](https://github.com/agentic-machinery/machinery/pull/1885))
- Lead the model statistics page with plain answers to its questions ([#1884](https://github.com/agentic-machinery/machinery/pull/1884))

### Changed

- State the hard-link alias and foreign-store publish refusals ([#1892](https://github.com/agentic-machinery/machinery/pull/1892))
- Stage re-check and review inputs from the author's current receipt ([#1895](https://github.com/agentic-machinery/machinery/pull/1895))

### Fixed

- Clear review-failure stop after an accepted granted attempt ([#1869](https://github.com/agentic-machinery/machinery/pull/1869))
- Saved-step export drops the metadata header the transcript strips ([#1873](https://github.com/agentic-machinery/machinery/pull/1873))
- Match Ukrainian excerpts as written, folding only line breaks (#1867) ([#1874](https://github.com/agentic-machinery/machinery/pull/1874))
- Persist live worker output timestamps ([#1879](https://github.com/agentic-machinery/machinery/pull/1879))
- Reuse one task and process snapshot in the temp sweep (replaces #1875) ([#1883](https://github.com/agentic-machinery/machinery/pull/1883))
- Refuse hard-link aliases and foreign store files at every Sources write and publish boundary ([#1877](https://github.com/agentic-machinery/machinery/pull/1877))
- Write ledger-compatible comment URLs in receipts ([#1888](https://github.com/agentic-machinery/machinery/pull/1888))
- Use the published pool target for Codex b facts ([#1889](https://github.com/agentic-machinery/machinery/pull/1889))
- Require both commits for settled branch comparisons ([#1891](https://github.com/agentic-machinery/machinery/pull/1891))
- Map need_login lane status to unhealthy in reviewer resolution ([#1896](https://github.com/agentic-machinery/machinery/pull/1896))

<a id="v0.1.90"></a>
## [0.1.90] - 2026-12-01

### Added

- Export aggregate GoatCounter metrics ([#1722](https://github.com/agentic-machinery/machinery/pull/1722))
- Add release-pause worker hand-off and takeover resume (#1707) ([#1731](https://github.com/agentic-machinery/machinery/pull/1731))
- Record verdict effort, finding outcomes, and 30d first-pass report ([#1730](https://github.com/agentic-machinery/machinery/pull/1730))
- Add schema v2 product policy for Opus Ukrainian review seat ([#1740](https://github.com/agentic-machinery/machinery/pull/1740))
- Show one ranked Top blockers list first on /projects ([#1759](https://github.com/agentic-machinery/machinery/pull/1759))
- Show decisions and actions waiting on the owner (#1753) ([#1763](https://github.com/agentic-machinery/machinery/pull/1763))
- Lead Fleet, Comms and Overview with what needs action (#1751) ([#1760](https://github.com/agentic-machinery/machinery/pull/1760))
- Enforce release-pause admission gate and resume start-head proof (#1707) ([#1765](https://github.com/agentic-machinery/machinery/pull/1765))
- Refuse PRs that link no issue unless labelled no-issue; read code elements with one HTML5 tokenizer (#1742) ([#1768](https://github.com/agentic-machinery/machinery/pull/1768))
- Split delivered runs into queue, review, CI and authoring spans (#1752) ([#1766](https://github.com/agentic-machinery/machinery/pull/1766))
- Include work tickets in task traces ([#1774](https://github.com/agentic-machinery/machinery/pull/1774))
- Emitters record PR, delegation, refusal and CI binding fields (#1780 unit B) ([#1781](https://github.com/agentic-machinery/machinery/pull/1781))
- Grant one retry after a review-failure stop ([#1816](https://github.com/agentic-machinery/machinery/pull/1816))
- One pool view with AGY sub-quota, target pace, resets and per-account in-flight (#1754) ([#1824](https://github.com/agentic-machinery/machinery/pull/1824))
- Record the AGY Claude/GPT sub-pool, weekly and five-hour (#1754) ([#1826](https://github.com/agentic-machinery/machinery/pull/1826))

### Changed

- Preserve verdicts through review format correction ([#1741](https://github.com/agentic-machinery/machinery/pull/1741))
- Tell agents when to use telemetry, orient, journal and first-pass report ([#1749](https://github.com/agentic-machinery/machinery/pull/1749))
- Bump the npm group with 3 updates ([#1783](https://github.com/agentic-machinery/machinery/pull/1783))
- State which CI runs get by_head_sha binding (#1784) ([#1788](https://github.com/agentic-machinery/machinery/pull/1788))
- Add four practices from recorded CTO mistakes ([#1803](https://github.com/agentic-machinery/machinery/pull/1803))
- Port Sources store alias, unselected, URI and pre-bootstrap refusal cases ([#1840](https://github.com/agentic-machinery/machinery/pull/1840))
- Treat unreaped zombies as dead in process-group timeout test (#1842) ([#1843](https://github.com/agentic-machinery/machinery/pull/1843))
- Treat an unreaped zombie as dead in the ACP cancel test (#1846) ([#1849](https://github.com/agentic-machinery/machinery/pull/1849))
- Match Sources generation docstrings to staged DELETE contract ([#1848](https://github.com/agentic-machinery/machinery/pull/1848))
- Tick the card's AC boxes before landing in full-send (#1850) ([#1851](https://github.com/agentic-machinery/machinery/pull/1851))
- Match Sources generations rule to DELETE, rebaseline, and restore ([#1837](https://github.com/agentic-machinery/machinery/pull/1837))
- Make a crashed xdist worker say how it ended (#1841) ([#1852](https://github.com/agentic-machinery/machinery/pull/1852))
- Name the live storage commands in package docs ([#1858](https://github.com/agentic-machinery/machinery/pull/1858))
- Read a task's prior orders before answering it (#1856) ([#1857](https://github.com/agentic-machinery/machinery/pull/1857))
- Show evidence before done in CTO cycle step 7 (#1856) ([#1862](https://github.com/agentic-machinery/machinery/pull/1862))

### Fixed

- Fail when tracked tests lack a manifest entry ([#1728](https://github.com/agentic-machinery/machinery/pull/1728))
- End silent review attempts at their silence timeout and record why ([#1733](https://github.com/agentic-machinery/machinery/pull/1733))
- Run the product tests a release changes before the tag ([#1736](https://github.com/agentic-machinery/machinery/pull/1736))
- Describe stdout-only silence in help and test names (#1727) ([#1737](https://github.com/agentic-machinery/machinery/pull/1737))
- Admit the post-approval repair round after reviewer rotation ([#1739](https://github.com/agentic-machinery/machinery/pull/1739))
- Stop reporting settled unbound records and unfetched heads as errors ([#1744](https://github.com/agentic-machinery/machinery/pull/1744))
- Keep Cursor and prepaid readings fresh for the pass window ([#1747](https://github.com/agentic-machinery/machinery/pull/1747))
- Settle a receipted orchestrator turn done while its children run ([#1762](https://github.com/agentic-machinery/machinery/pull/1762))
- Skip dispatcher sidecar JSON files in review-admission task scans ([#1770](https://github.com/agentic-machinery/machinery/pull/1770))
- Separate API verify_run timeout cap from slow-route reporting ([#1769](https://github.com/agentic-machinery/machinery/pull/1769))
- Verify held bytes and receipts before selector switch (M1, #1735) ([#1771](https://github.com/agentic-machinery/machinery/pull/1771))
- Require evidence for blocking findings ([#1773](https://github.com/agentic-machinery/machinery/pull/1773))
- File carried finding tickets after merge ([#1777](https://github.com/agentic-machinery/machinery/pull/1777))
- Allow registered product dispatch worktrees ([#1779](https://github.com/agentic-machinery/machinery/pull/1779))
- Forward declared effort and retain Cursor correction context ([#1776](https://github.com/agentic-machinery/machinery/pull/1776))
- Classify outcomes and join work histories ([#1782](https://github.com/agentic-machinery/machinery/pull/1782))
- Author tasks carry the PR they opened (#1786) ([#1787](https://github.com/agentic-machinery/machinery/pull/1787))
- Skip vanished local tips of settled tasks ([#1790](https://github.com/agentic-machinery/machinery/pull/1790))
- Let commands under the slot launcher start their own sandbox ([#1792](https://github.com/agentic-machinery/machinery/pull/1792))
- Show known counts and the right labels on the Projects page (#1793) ([#1794](https://github.com/agentic-machinery/machinery/pull/1794))
- Take product-test slots with the candidate's launcher ([#1796](https://github.com/agentic-machinery/machinery/pull/1796))
- Show known counts on the Milestones page and Overview card (#1797) ([#1799](https://github.com/agentic-machinery/machinery/pull/1799))
- Put Top blockers and Ready now above milestone cards (#1802) ([#1805](https://github.com/agentic-machinery/machinery/pull/1805))
- Exclude seats with fresh exhausted allowance ([#1804](https://github.com/agentic-machinery/machinery/pull/1804))
- Verify generation names on receiptless live restore ([#1808](https://github.com/agentic-machinery/machinery/pull/1808))
- Refuse --force-admission override on release pause (#1767) ([#1809](https://github.com/agentic-machinery/machinery/pull/1809))
- Refuse at preflight when a canary provider has no allowance ([#1807](https://github.com/agentic-machinery/machinery/pull/1807))
- Return a bound review attempt's sealed reply to its running parent (#1812) ([#1815](https://github.com/agentic-machinery/machinery/pull/1815))
- Validate launch roots without the hook-entry interpreter rule ([#1817](https://github.com/agentic-machinery/machinery/pull/1817))
- Publish complete daily error digests ([#1821](https://github.com/agentic-machinery/machinery/pull/1821))
- Report a ref naming a missing object as broken (#1819) ([#1820](https://github.com/agentic-machinery/machinery/pull/1820))
- Resolve pytest roots on registered product interpreters ([#1823](https://github.com/agentic-machinery/machinery/pull/1823))
- Seal Sources generations before a durable switch ([#1825](https://github.com/agentic-machinery/machinery/pull/1825))
- Bump cross-spawn to 7.1.2 for critical advisory GHSA-ghv9-86vm-4v8m (#1827) ([#1828](https://github.com/agentic-machinery/machinery/pull/1828))
- Stage Sources writes privately and add gated rebaseline ([#1830](https://github.com/agentic-machinery/machinery/pull/1830))
- Slow-request warnings mean real slowness (#1829) ([#1831](https://github.com/agentic-machinery/machinery/pull/1831))
- Reclaim only the claiming recipient's expired leases (#1832) ([#1833](https://github.com/agentic-machinery/machinery/pull/1833))
- Run recorder recipes with the installed interpreter ([#1836](https://github.com/agentic-machinery/machinery/pull/1836))
- Verify the Sources store selection (#1838) ([#1839](https://github.com/agentic-machinery/machinery/pull/1839))
- Stop erroring on removed Git evidence ([#1845](https://github.com/agentic-machinery/machinery/pull/1845))
- Refresh public main before each cut push ([#1854](https://github.com/agentic-machinery/machinery/pull/1854))
- Accept host-wide temporary holder records ([#1860](https://github.com/agentic-machinery/machinery/pull/1860))
- Fetch history for listed product tests ([#1863](https://github.com/agentic-machinery/machinery/pull/1863))

<a id="v0.1.89"></a>
## [0.1.89] - 2026-12-01 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Export aggregate GoatCounter metrics ([#1722](https://github.com/agentic-machinery/machinery/pull/1722))
- Add release-pause worker hand-off and takeover resume (#1707) ([#1731](https://github.com/agentic-machinery/machinery/pull/1731))
- Record verdict effort, finding outcomes, and 30d first-pass report ([#1730](https://github.com/agentic-machinery/machinery/pull/1730))
- Add schema v2 product policy for Opus Ukrainian review seat ([#1740](https://github.com/agentic-machinery/machinery/pull/1740))
- Show one ranked Top blockers list first on /projects ([#1759](https://github.com/agentic-machinery/machinery/pull/1759))
- Show decisions and actions waiting on the owner (#1753) ([#1763](https://github.com/agentic-machinery/machinery/pull/1763))
- Lead Fleet, Comms and Overview with what needs action (#1751) ([#1760](https://github.com/agentic-machinery/machinery/pull/1760))
- Enforce release-pause admission gate and resume start-head proof (#1707) ([#1765](https://github.com/agentic-machinery/machinery/pull/1765))
- Refuse PRs that link no issue unless labelled no-issue; read code elements with one HTML5 tokenizer (#1742) ([#1768](https://github.com/agentic-machinery/machinery/pull/1768))
- Split delivered runs into queue, review, CI and authoring spans (#1752) ([#1766](https://github.com/agentic-machinery/machinery/pull/1766))
- Include work tickets in task traces ([#1774](https://github.com/agentic-machinery/machinery/pull/1774))
- Emitters record PR, delegation, refusal and CI binding fields (#1780 unit B) ([#1781](https://github.com/agentic-machinery/machinery/pull/1781))

### Changed

- Preserve verdicts through review format correction ([#1741](https://github.com/agentic-machinery/machinery/pull/1741))
- Tell agents when to use telemetry, orient, journal and first-pass report ([#1749](https://github.com/agentic-machinery/machinery/pull/1749))
- Bump the npm group with 3 updates ([#1783](https://github.com/agentic-machinery/machinery/pull/1783))
- State which CI runs get by_head_sha binding (#1784) ([#1788](https://github.com/agentic-machinery/machinery/pull/1788))

### Fixed

- Fail when tracked tests lack a manifest entry ([#1728](https://github.com/agentic-machinery/machinery/pull/1728))
- End silent review attempts at their silence timeout and record why ([#1733](https://github.com/agentic-machinery/machinery/pull/1733))
- Run the product tests a release changes before the tag ([#1736](https://github.com/agentic-machinery/machinery/pull/1736))
- Describe stdout-only silence in help and test names (#1727) ([#1737](https://github.com/agentic-machinery/machinery/pull/1737))
- Admit the post-approval repair round after reviewer rotation ([#1739](https://github.com/agentic-machinery/machinery/pull/1739))
- Stop reporting settled unbound records and unfetched heads as errors ([#1744](https://github.com/agentic-machinery/machinery/pull/1744))
- Keep Cursor and prepaid readings fresh for the pass window ([#1747](https://github.com/agentic-machinery/machinery/pull/1747))
- Settle a receipted orchestrator turn done while its children run ([#1762](https://github.com/agentic-machinery/machinery/pull/1762))
- Skip dispatcher sidecar JSON files in review-admission task scans ([#1770](https://github.com/agentic-machinery/machinery/pull/1770))
- Separate API verify_run timeout cap from slow-route reporting ([#1769](https://github.com/agentic-machinery/machinery/pull/1769))
- Verify held bytes and receipts before selector switch (M1, #1735) ([#1771](https://github.com/agentic-machinery/machinery/pull/1771))
- Require evidence for blocking findings ([#1773](https://github.com/agentic-machinery/machinery/pull/1773))
- File carried finding tickets after merge ([#1777](https://github.com/agentic-machinery/machinery/pull/1777))
- Allow registered product dispatch worktrees ([#1779](https://github.com/agentic-machinery/machinery/pull/1779))
- Forward declared effort and retain Cursor correction context ([#1776](https://github.com/agentic-machinery/machinery/pull/1776))
- Classify outcomes and join work histories ([#1782](https://github.com/agentic-machinery/machinery/pull/1782))
- Author tasks carry the PR they opened (#1786) ([#1787](https://github.com/agentic-machinery/machinery/pull/1787))
- Skip vanished local tips of settled tasks ([#1790](https://github.com/agentic-machinery/machinery/pull/1790))
- Let commands under the slot launcher start their own sandbox ([#1792](https://github.com/agentic-machinery/machinery/pull/1792))
- Show known counts and the right labels on the Projects page (#1793) ([#1794](https://github.com/agentic-machinery/machinery/pull/1794))
- Take product-test slots with the candidate's launcher ([#1796](https://github.com/agentic-machinery/machinery/pull/1796))

<a id="v0.1.88"></a>
## [0.1.88] - 2026-11-30

### Added

- Admit native Opus to Ukrainian review ([#1715](https://github.com/agentic-machinery/machinery/pull/1715))

### Changed

- Use one queue-status reader and settlement closeout in full-send ([#1706](https://github.com/agentic-machinery/machinery/pull/1706))
- Hold CTO design rulings to the worker evidence bar ([#1729](https://github.com/agentic-machinery/machinery/pull/1729))

### Fixed

- Run product entry points against the committing worktree ([#1701](https://github.com/agentic-machinery/machinery/pull/1701))
- Return fixed error body for invalid telemetry queries ([#1702](https://github.com/agentic-machinery/machinery/pull/1702))
- Treat Unix-epoch reset sentinels as unset so AGY Opus 5.5 admits ([#1709](https://github.com/agentic-machinery/machinery/pull/1709))
- Keep an unset weekly reset unknown instead of the five-hour window ([#1719](https://github.com/agentic-machinery/machinery/pull/1719))
- Enforce stdout silence timeout across all adapters and record last_output_at ([#1724](https://github.com/agentic-machinery/machinery/pull/1724))
- Propose kinds left over by the error digest cap oldest first ([#1721](https://github.com/agentic-machinery/machinery/pull/1721))
- Classify protected-root worktrees as own worktrees for git apply ([#1725](https://github.com/agentic-machinery/machinery/pull/1725))
- Refuse unlinked and duplicate PRs, parse bodies with CommonMark ([#1716](https://github.com/agentic-machinery/machinery/pull/1716))

<a id="v0.1.87"></a>
## [0.1.87] - 2026-11-29

### Added

- Durable trace identity, review-round and attempt-exact CI joins (TRACETEL Slice 3) ([#1644](https://github.com/agentic-machinery/machinery/pull/1644))
- Warn on unspent headroom and show working agents on overview ([#1647](https://github.com/agentic-machinery/machinery/pull/1647))
- Emit one ci.result per observed PR CI Gate attempt (TRACETEL Slice 3b) ([#1649](https://github.com/agentic-machinery/machinery/pull/1649))
- Caller-scoped telemetry query API and CLI (TRACETEL Slice 4, supersedes #1646) ([#1653](https://github.com/agentic-machinery/machinery/pull/1653))
- Package the Postgres driver tracker ([#1656](https://github.com/agentic-machinery/machinery/pull/1656))
- Add telemetry trace UI with Grafana and Loki links (TEL-UI-1128) ([#1658](https://github.com/agentic-machinery/machinery/pull/1658))
- Stage times on task records and settlement events (TRACETEL) ([#1670](https://github.com/agentic-machinery/machinery/pull/1670))
- Add Monitor Comms page and split deliveries from Fleet ([#1690](https://github.com/agentic-machinery/machinery/pull/1690))
- Add Monitor Projects page with progress bars and 14-day history ([#1698](https://github.com/agentic-machinery/machinery/pull/1698))

### Changed

- Fix driver tracker input refusals ([#1669](https://github.com/agentic-machinery/machinery/pull/1669))
- Require the authoritative check in a dispatch premise ([#1693](https://github.com/agentic-machinery/machinery/pull/1693))

### Fixed

- Scan only public checkouts for the /metrics model-stats snapshot ([#1645](https://github.com/agentic-machinery/machinery/pull/1645))
- Bind installed review schema, never a worktree copy ([#1650](https://github.com/agentic-machinery/machinery/pull/1650))
- Pre-trust the CTO workspace before Claude can stall at its trust prompt ([#1652](https://github.com/agentic-machinery/machinery/pull/1652))
- Hide host binding directory from worker test children ([#1654](https://github.com/agentic-machinery/machinery/pull/1654))
- Pass --die-with-parent and re-arm PDEATHSIG in namespace (#1655) ([#1664](https://github.com/agentic-machinery/machinery/pull/1664))
- Complete secret redaction reprs, child env sanitize, and guard proofs (#1668) ([#1672](https://github.com/agentic-machinery/machinery/pull/1672))
- Show one honest "as of" time and plain wording on Monitor Overview ([#1673](https://github.com/agentic-machinery/machinery/pull/1673))
- Show Agent fleet first on the Monitor Fleet page ([#1682](https://github.com/agentic-machinery/machinery/pull/1682))
- Count merge-group events once per telemetry task ([#1683](https://github.com/agentic-machinery/machinery/pull/1683))
- Name the workspace check and explicit apply in workspace deploy hints (#1675) ([#1688](https://github.com/agentic-machinery/machinery/pull/1688))
- Report the recorder security risk in the tier CLI ([#1687](https://github.com/agentic-machinery/machinery/pull/1687))
- Release pre-spawn setup turn leases and record lease hold reasons ([#1689](https://github.com/agentic-machinery/machinery/pull/1689))
- Bound request bodies, report unknown health, keep Monitor GETs read-only ([#1686](https://github.com/agentic-machinery/machinery/pull/1686))
- Probe the owning Git checkout, not the state root (#1692) ([#1695](https://github.com/agentic-machinery/machinery/pull/1695))
- Write integrity telemetry under the state root (#1691) ([#1694](https://github.com/agentic-machinery/machinery/pull/1694))
- Release a settled turn's stream claim when its last child settles ([#1696](https://github.com/agentic-machinery/machinery/pull/1696))
- Bound Monitor response and probe work ([#1697](https://github.com/agentic-machinery/machinery/pull/1697))

<a id="v0.1.86"></a>
## [0.1.86] - 2026-11-28

### Added

- Add the no_live_trigger finding-outcome label ([#1618](https://github.com/agentic-machinery/machinery/pull/1618))

### Changed

- Adopt review policy v2.2 (A+B+C) and canonical sibling links ([#1610](https://github.com/agentic-machinery/machinery/pull/1610))

### Fixed

- Bind the leftover delivery recipes to LU_PYTHON ([#1636](https://github.com/agentic-machinery/machinery/pull/1636))
- Publish a lease digest, never the holder envelope, in lease status ([#1635](https://github.com/agentic-machinery/machinery/pull/1635))
- Bound Monitor telemetry, report and refresh routes; serve safe projections ([#1622](https://github.com/agentic-machinery/machinery/pull/1622))
- Take the product interpreter from the host binding and alert on the runtime ([#1639](https://github.com/agentic-machinery/machinery/pull/1639))
- Clear host-binding variables for the pytest session ([#1640](https://github.com/agentic-machinery/machinery/pull/1640))
- Register epic coordination program 5 as an epics stream root ([#1641](https://github.com/agentic-machinery/machinery/pull/1641))
- Approve only with a typed review_complete attestation ([#1633](https://github.com/agentic-machinery/machinery/pull/1633))

<a id="v0.1.85"></a>
## [0.1.85] - 2026-11-28

### Added

- Add read-only fleet exchange command (supersedes #1582) ([#1587](https://github.com/agentic-machinery/machinery/pull/1587))
- Admit Cursor Grok to critical review ([#1605](https://github.com/agentic-machinery/machinery/pull/1605))
- Report eligible_bytes in task_log_retention ([#1616](https://github.com/agentic-machinery/machinery/pull/1616))
- Restore settlement events in a bounded public/private log ([#1620](https://github.com/agentic-machinery/machinery/pull/1620))
- Report-only per-model Ruff attempts with settlement attribution ([#1621](https://github.com/agentic-machinery/machinery/pull/1621))

### Changed

- Five CTO skill lines with the supersession check as a rule (supersedes #1593 and #1590) ([#1595](https://github.com/agentic-machinery/machinery/pull/1595))
- Let eggbot open, fold and drop issues ([#1604](https://github.com/agentic-machinery/machinery/pull/1604))
- Resolve the reviewer before adding an author family to a branch ([#1600](https://github.com/agentic-machinery/machinery/pull/1600))
- Stage SessionStart input before launch ([#1608](https://github.com/agentic-machinery/machinery/pull/1608))
- Pin fetched base SHAs before range-diff and git log ([#1609](https://github.com/agentic-machinery/machinery/pull/1609))
- Five CTO-seat operating rules from today's mistakes ([#1611](https://github.com/agentic-machinery/machinery/pull/1611))
- Drain claude-epics as ordinary consumer in CTO-only mode ([#1634](https://github.com/agentic-machinery/machinery/pull/1634))

### Fixed

- Let an unknown outcome label keep its finding's key ([#1599](https://github.com/agentic-machinery/machinery/pull/1599))
- A crashed publisher's same-key retry returns its original receipt (supersedes #1591) ([#1597](https://github.com/agentic-machinery/machinery/pull/1597))
- Isolate launcher processes from pytest workers ([#1601](https://github.com/agentic-machinery/machinery/pull/1601))
- Accept a half-millisecond routing age above the scan ([#1602](https://github.com/agentic-machinery/machinery/pull/1602))
- Validate the product before readying adoption ([#1594](https://github.com/agentic-machinery/machinery/pull/1594))
- Cache dry-run launcher sandboxes and trim redundant calls ([#1606](https://github.com/agentic-machinery/machinery/pull/1606))
- Run TruffleHog with --no-verification ([#1612](https://github.com/agentic-machinery/machinery/pull/1612))
- Send an unclaimed launcher expiry notice only to the CTO ([#1613](https://github.com/agentic-machinery/machinery/pull/1613))
- Refuse cross-origin browser requests ([#1617](https://github.com/agentic-machinery/machinery/pull/1617))
- Refuse lease force release over the Monitor HTTP API ([#1619](https://github.com/agentic-machinery/machinery/pull/1619))
- Build the last two store paths from state_paths ([#1623](https://github.com/agentic-machinery/machinery/pull/1623))
- Use host binding product Python for data-tier subprocesses ([#1625](https://github.com/agentic-machinery/machinery/pull/1625))
- Provide device nodes to product runtime checks ([#1624](https://github.com/agentic-machinery/machinery/pull/1624))
- Stop counting settlement cleanup as degraded fleet health ([#1628](https://github.com/agentic-machinery/machinery/pull/1628))
- Allow code-scanning-dismiss for approved open-PR-only alerts (#1626) ([#1627](https://github.com/agentic-machinery/machinery/pull/1627))
- Run delivery recipes with the bound machinery interpreter ([#1631](https://github.com/agentic-machinery/machinery/pull/1631))
- Let sandboxed product checks use isolated scratch ([#1632](https://github.com/agentic-machinery/machinery/pull/1632))
- Start the shared relay using the bound product Python ([#1630](https://github.com/agentic-machinery/machinery/pull/1630))

<a id="v0.1.84"></a>
## [0.1.84] - 2026-11-28

### Added

- Record finding outcome labels with stored reviewer_model and per-reviewer label stats ([#1553](https://github.com/agentic-machinery/machinery/pull/1553))
- Rotate code/infra reviews across Sol, Opus, Neon and Grok; catalog-free review counts (supersedes #1554) ([#1565](https://github.com/agentic-machinery/machinery/pull/1565))
- Persist a daily error digest ([#1570](https://github.com/agentic-machinery/machinery/pull/1570))
- Publish the daily error digest ([#1575](https://github.com/agentic-machinery/machinery/pull/1575))
- Blocked-first Milestones page without resize realign (supersedes #1578) ([#1586](https://github.com/agentic-machinery/machinery/pull/1586))

### Changed

- Say where binding facts for a live worker go and re-check dispatch holds ([#1562](https://github.com/agentic-machinery/machinery/pull/1562))
- List all five tmp-sweep passes and scope the "-" prefix (supersedes #1584) ([#1585](https://github.com/agentic-machinery/machinery/pull/1585))

### Fixed

- Eliminate polynomial ReDoS and overly-large regex range alerts ([#1550](https://github.com/agentic-machinery/machinery/pull/1550))
- Fail-closed recipient readers, third lineage (supersedes #1544) ([#1548](https://github.com/agentic-machinery/machinery/pull/1548))
- Require a repository for read-only PR review ([#1555](https://github.com/agentic-machinery/machinery/pull/1555))
- Time out AGY workers when model activity stops ([#1557](https://github.com/agentic-machinery/machinery/pull/1557))
- Exclude four on-demand Markdown rules from Claude autoload ([#1558](https://github.com/agentic-machinery/machinery/pull/1558))
- Allow loopback aliases and configured hosts in body-read guard ([#1560](https://github.com/agentic-machinery/machinery/pull/1560))
- Render managed CTO pointer block with cto lane and operator escalation ([#1561](https://github.com/agentic-machinery/machinery/pull/1561))
- Record live provider log paths ([#1563](https://github.com/agentic-machinery/machinery/pull/1563))
- Pass Claude one system-prompt addition, core then role ([#1559](https://github.com/agentic-machinery/machinery/pull/1559))
- Store log lines at their journal severity ([#1571](https://github.com/agentic-machinery/machinery/pull/1571))
- HTML 404 page with nav for browser paths, no host-specific nav link (supersedes #1566) ([#1572](https://github.com/agentic-machinery/machinery/pull/1572))
- No epoch dates, paged listings, PR titles and ages (supersedes #1567) ([#1574](https://github.com/agentic-machinery/machinery/pull/1574))
- Refuse unreadable recipients in claim and receive via pending classifier (supersedes #1539) ([#1577](https://github.com/agentic-machinery/machinery/pull/1577))
- Keep later tmp-sweep passes running after an earlier failure ([#1579](https://github.com/agentic-machinery/machinery/pull/1579))
- Expire marked scratch on a dedicated state root ([#1580](https://github.com/agentic-machinery/machinery/pull/1580))
- Keep the rules core before a caller's developer_instructions (supersedes #1576) ([#1581](https://github.com/agentic-machinery/machinery/pull/1581))
- Preserve fresh deliveries to historical aliases ([#1583](https://github.com/agentic-machinery/machinery/pull/1583))
- Reject malformed stored metadata ([#1588](https://github.com/agentic-machinery/machinery/pull/1588))

<a id="v0.1.83"></a>
## [0.1.83] - 2026-11-27

### Added

- Validate an explicit machinery host context ([#1521](https://github.com/agentic-machinery/machinery/pull/1521))
- Centralize batch_state store paths ([#1535](https://github.com/agentic-machinery/machinery/pull/1535))

### Changed

- Pin the product consumer check to the host-binding fixture revision ([#1534](https://github.com/agentic-machinery/machinery/pull/1534))
- Guard the durable state path spelling ([#1536](https://github.com/agentic-machinery/machinery/pull/1536))
- Use the host binding for hook and launcher startup ([#1531](https://github.com/agentic-machinery/machinery/pull/1531))
- Keep the suite off the live host binding file ([#1543](https://github.com/agentic-machinery/machinery/pull/1543))

### Fixed

- Require an explicit durable state binding ([#1525](https://github.com/agentic-machinery/machinery/pull/1525))
- Bind Claude hooks and review dispatch to the runtime ([#1528](https://github.com/agentic-machinery/machinery/pull/1528))
- An empty claim or receive exits 0 ([#1529](https://github.com/agentic-machinery/machinery/pull/1529))
- Register the open machinery stream root ([#1533](https://github.com/agentic-machinery/machinery/pull/1533))
- Account subset selectors and keep synthetic JUnit parseable ([#1542](https://github.com/agentic-machinery/machinery/pull/1542))
- Use the live host binding for contract canary children ([#1545](https://github.com/agentic-machinery/machinery/pull/1545))

<a id="v0.1.82"></a>
## [0.1.82] - 2026-11-26

### Added

- Add loopback ACP discussions reader with JSON-classified redaction and caps ([#1512](https://github.com/agentic-machinery/machinery/pull/1512))
- Read selected messages and their threads ([#1515](https://github.com/agentic-machinery/machinery/pull/1515))

### Changed

- Fix repository discovery for push and public publication ([#1517](https://github.com/agentic-machinery/machinery/pull/1517))

### Fixed

- Route Ukrainian seats to the shared verify-ukrainian skill ([#1514](https://github.com/agentic-machinery/machinery/pull/1514))
- Set and verify Latest on promotion ([#1516](https://github.com/agentic-machinery/machinery/pull/1516))
- Preserve detached canary roots ([#1519](https://github.com/agentic-machinery/machinery/pull/1519))

<a id="v0.1.81"></a>
## [0.1.81] - 2026-11-26 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Add loopback ACP discussions reader with JSON-classified redaction and caps ([#1512](https://github.com/agentic-machinery/machinery/pull/1512))
- Read selected messages and their threads ([#1515](https://github.com/agentic-machinery/machinery/pull/1515))

### Changed

- Fix repository discovery for push and public publication ([#1517](https://github.com/agentic-machinery/machinery/pull/1517))

### Fixed

- Route Ukrainian seats to the shared verify-ukrainian skill ([#1514](https://github.com/agentic-machinery/machinery/pull/1514))
- Set and verify Latest on promotion ([#1516](https://github.com/agentic-machinery/machinery/pull/1516))
- Preserve detached canary roots ([#1519](https://github.com/agentic-machinery/machinery/pull/1519))

<a id="v0.1.80"></a>
## [0.1.80] - 2026-11-26 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Add loopback ACP discussions reader with JSON-classified redaction and caps ([#1512](https://github.com/agentic-machinery/machinery/pull/1512))
- Read selected messages and their threads ([#1515](https://github.com/agentic-machinery/machinery/pull/1515))

### Changed

- Fix repository discovery for push and public publication ([#1517](https://github.com/agentic-machinery/machinery/pull/1517))

### Fixed

- Route Ukrainian seats to the shared verify-ukrainian skill ([#1514](https://github.com/agentic-machinery/machinery/pull/1514))
- Set and verify Latest on promotion ([#1516](https://github.com/agentic-machinery/machinery/pull/1516))

<a id="v0.1.79"></a>
## [0.1.79] - 2026-11-26

### Fixed

- Scope generated path ownership to the target repository ([#1507](https://github.com/agentic-machinery/machinery/pull/1507))
- Sweep a finding's whole class in the round that reports it ([#1511](https://github.com/agentic-machinery/machinery/pull/1511))
- Release the workspace lu-start-cto template with the host safeguards ([#1510](https://github.com/agentic-machinery/machinery/pull/1510))

<a id="v0.1.78"></a>
## [0.1.78] - 2026-11-26

### Added

- Add the shared verify-ukrainian dictionary-check skill ([#1499](https://github.com/agentic-machinery/machinery/pull/1499))

### Changed

- Bump @agentclientprotocol/sdk from 2.7.0 to 2.8.0 in the npm group ([#1468](https://github.com/agentic-machinery/machinery/pull/1468))

### Fixed

- Ignore unbounded review-checkout branch numbers ([#1490](https://github.com/agentic-machinery/machinery/pull/1490))
- Restrict ACP transcript route to local listener and disable wildcard CORS credentials ([#1491](https://github.com/agentic-machinery/machinery/pull/1491))
- Let a read-only AGY run write its own task artifacts ([#1492](https://github.com/agentic-machinery/machinery/pull/1492))
- Isolate stored documents ([#1495](https://github.com/agentic-machinery/machinery/pull/1495))
- Own the lesson schema a site component's gate regenerates ([#1494](https://github.com/agentic-machinery/machinery/pull/1494))
- Report typed ACP transcript states and withhold expired bodies ([#1500](https://github.com/agentic-machinery/machinery/pull/1500))
- Name the infra checkout machinery-infra in the registry (r2) ([#1501](https://github.com/agentic-machinery/machinery/pull/1501))
- Let read-only Cursor and OpenCode write their task artifacts ([#1504](https://github.com/agentic-machinery/machinery/pull/1504))
- Drop the closed release milestone from the machinery registry row ([#1505](https://github.com/agentic-machinery/machinery/pull/1505))

<a id="v0.1.77"></a>
## [0.1.77] - 2026-11-26

### Changed

- Stop lane-health redaction endpoint tests depending on test order ([#1486](https://github.com/agentic-machinery/machinery/pull/1486))

### Fixed

- Skip foreign JSON files in turn child-settlement scan ([#1473](https://github.com/agentic-machinery/machinery/pull/1473))
- Recover cancelled merge-group runs missing candidate artifact ([#1474](https://github.com/agentic-machinery/machinery/pull/1474))
- Read product, repos and consumer config from configured roots; one config-key rule and non-blocking reads (supersedes #1476) ([#1479](https://github.com/agentic-machinery/machinery/pull/1479))
- Never write a task record with NaN or Infinity; report only confirmed heals (#1440) ([#1480](https://github.com/agentic-machinery/machinery/pull/1480))
- Select tests of indirect PR dependencies within budget ([#1483](https://github.com/agentic-machinery/machinery/pull/1483))
- Keep non-record files out of the task store with one closed refusal list (#1441) ([#1484](https://github.com/agentic-machinery/machinery/pull/1484))
- Recover completed all-green runs with incoherent check rows (supersedes #1482) ([#1487](https://github.com/agentic-machinery/machinery/pull/1487))
- Use current GitHub names for transferred repositories ([#1485](https://github.com/agentic-machinery/machinery/pull/1485))

<a id="v0.1.76"></a>
## [0.1.76] - 2026-11-25

### Fixed

- Add ASCII slug/int helpers and guard PR 1 machinery readers (supersedes #1442) ([#1447](https://github.com/agentic-machinery/machinery/pull/1447))
- Guard PR 2 machinery readers against non-ASCII slugs and digits ([#1449](https://github.com/agentic-machinery/machinery/pull/1449))
- Guard PR 3 machinery readers and close F9/postmerge follow-ups (supersedes #1451) ([#1453](https://github.com/agentic-machinery/machinery/pull/1453))
- Resolve 3e readers at the active slug and type deep selector refusals (supersedes #1448) ([#1452](https://github.com/agentic-machinery/machinery/pull/1452))
- Report GitHub's refusal of a repo-transfer or repo-create POST as a refusal ([#1459](https://github.com/agentic-machinery/machinery/pull/1459))
- Credit merged delivery across repository transfers ([#1460](https://github.com/agentic-machinery/machinery/pull/1460))
- Recognize same-commit fleet-security enrollment ([#1463](https://github.com/agentic-machinery/machinery/pull/1463))
- Typed refusals for malformed repository and PR inputs (supersedes #1461) ([#1466](https://github.com/agentic-machinery/machinery/pull/1466))
- One fail-closed rule for every task-store reader (supersedes #1443) ([#1462](https://github.com/agentic-machinery/machinery/pull/1462))
- Parse dismissal comment PR links ([#1467](https://github.com/agentic-machinery/machinery/pull/1467))
- Accept links across repository transfers ([#1470](https://github.com/agentic-machinery/machinery/pull/1470))
- Bound parse_ascii_positive_int to 19 digits and catch non-UTF-8 origin decode ([#1469](https://github.com/agentic-machinery/machinery/pull/1469))

<a id="v0.1.75"></a>
## [0.1.75] - 2026-11-25

### Added

- Allow transfers of registered public repositories ([#1445](https://github.com/learn-ukrainian/machinery/pull/1445))

### Fixed

- State the round-charging rule the code applies ([#1426](https://github.com/learn-ukrainian/machinery/pull/1426))
- Reject non-ASCII slugs before case folding across five readers ([#1430](https://github.com/learn-ukrainian/machinery/pull/1430))
- Strict task inventory reads the live store (supersedes #1420) ([#1435](https://github.com/learn-ukrainian/machinery/pull/1435))
- Resolve active repository slugs across transfers ([#1439](https://github.com/learn-ukrainian/machinery/pull/1439))
- Redact scanner findings in public CI ([#1444](https://github.com/learn-ukrainian/machinery/pull/1444))

### Removed

- Remove the retired dependency advisory writer ([#1437](https://github.com/learn-ukrainian/machinery/pull/1437))

<a id="v0.1.74"></a>
## [0.1.74] - 2026-11-25

### Changed

- Use Ubuntu 26.04 and the runner PostgreSQL 18 ([#1424](https://github.com/learn-ukrainian/machinery/pull/1424))

### Fixed

- Fall back to the Ubuntu security pool for bubblewrap ([#1421](https://github.com/learn-ukrainian/machinery/pull/1421))
- Resolve repository rows through the active-slug resolver ([#1423](https://github.com/learn-ukrainian/machinery/pull/1423))

<a id="v0.1.73"></a>
## [0.1.73] - 2026-11-25

### Added

- Read attested author families from verdict records ([#1402](https://github.com/learn-ukrainian/machinery/pull/1402))
- Preserve custody history and list run PRs ([#1414](https://github.com/learn-ukrainian/machinery/pull/1414))

### Fixed

- Honor the configured runtime state root ([#1406](https://github.com/learn-ukrainian/machinery/pull/1406))
- Say when repo-transfer exit 3 sent a request ([#1407](https://github.com/learn-ukrainian/machinery/pull/1407))
- Classify repositories directly from the packaged catalog ([#1408](https://github.com/learn-ukrainian/machinery/pull/1408))
- Settle repo-transfer after async 202 acceptance ([#1409](https://github.com/learn-ukrainian/machinery/pull/1409))
- Verify workspace policy before launch ([#1410](https://github.com/learn-ukrainian/machinery/pull/1410))
- Resolve owner keys from packaged registries ([#1411](https://github.com/learn-ukrainian/machinery/pull/1411))

### Removed

- Retire sealed formal-review writer path ([#1403](https://github.com/learn-ukrainian/machinery/pull/1403))

<a id="v0.1.72"></a>
## [0.1.72] - 2026-11-25 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Read attested author families from verdict records ([#1402](https://github.com/learn-ukrainian/machinery/pull/1402))

### Fixed

- Honor the configured runtime state root ([#1406](https://github.com/learn-ukrainian/machinery/pull/1406))
- Say when repo-transfer exit 3 sent a request ([#1407](https://github.com/learn-ukrainian/machinery/pull/1407))
- Classify repositories directly from the packaged catalog ([#1408](https://github.com/learn-ukrainian/machinery/pull/1408))
- Settle repo-transfer after async 202 acceptance ([#1409](https://github.com/learn-ukrainian/machinery/pull/1409))
- Verify workspace policy before launch ([#1410](https://github.com/learn-ukrainian/machinery/pull/1410))
- Resolve owner keys from packaged registries ([#1411](https://github.com/learn-ukrainian/machinery/pull/1411))

### Removed

- Retire sealed formal-review writer path ([#1403](https://github.com/learn-ukrainian/machinery/pull/1403))

<a id="v0.1.71"></a>
## [0.1.71] - 2026-11-25

### Added

- Support dedicated non-Git state root, repos root, and host profile ([#1373](https://github.com/learn-ukrainian/machinery/pull/1373))
- Resolve consumer registry configs through profile.config_path ([#1380](https://github.com/learn-ukrainian/machinery/pull/1380))
- Resolve fleet_repos.yaml through profile.config_path in fleet_repos and prepublish ([#1393](https://github.com/learn-ukrainian/machinery/pull/1393))
- Add operator-only repository create and transfer ([#1401](https://github.com/learn-ukrainian/machinery/pull/1401))
- Retain selector receipts in durable review stores ([#1395](https://github.com/learn-ukrainian/machinery/pull/1395))
- Launch the CTO from a non-Git workspace ([#1397](https://github.com/learn-ukrainian/machinery/pull/1397))

### Changed

- Dispatcher-owned orchestrator-turn claims in core; drive-epic orchestrator-turn reference ([#1376](https://github.com/learn-ukrainian/machinery/pull/1376))
- Bound findings by impact, actors and delta scope ([#1377](https://github.com/learn-ukrainian/machinery/pull/1377))
- Align reviewer prompt and rules 8.4 with the review policy ([#1382](https://github.com/learn-ukrainian/machinery/pull/1382))
- Align leftover finding-class copies with the review policy ([#1396](https://github.com/learn-ukrainian/machinery/pull/1396))
- Align review-loop stop rule with carried findings ([#1400](https://github.com/learn-ukrainian/machinery/pull/1400))

### Fixed

- List only machinery pages in the Monitor nav ([#1381](https://github.com/learn-ukrainian/machinery/pull/1381))
- Skip a rate-limited Codex attempt once its bound retry published (LINEAGE-RATELIMIT-1124) ([#1388](https://github.com/learn-ukrainian/machinery/pull/1388))
- Bind dual-slug call sites to the active slug (A01b, supersedes #1375) ([#1378](https://github.com/learn-ukrainian/machinery/pull/1378))
- Handle seat-resolution errors inside rules_core main ([#1389](https://github.com/learn-ukrainian/machinery/pull/1389))
- Pin is_private and private_tooling to packaged fleet_repos catalog ([#1399](https://github.com/learn-ukrainian/machinery/pull/1399))
- Refuse malformed lineage task records ([#1398](https://github.com/learn-ukrainian/machinery/pull/1398))

<a id="v0.1.70"></a>
## [0.1.70] - 2026-11-24

### Added

- Add run-force-cancel verb for stuck cancelled runs ([#1371](https://github.com/learn-ukrainian/machinery/pull/1371))

### Fixed

- Declare each repository's real required CI workflows ([#1367](https://github.com/learn-ukrainian/machinery/pull/1367))
- Refresh product snapshots in the adoption commit ([#1369](https://github.com/learn-ukrainian/machinery/pull/1369))
- Require the product uv lock for adoption ([#1370](https://github.com/learn-ukrainian/machinery/pull/1370))

<a id="v0.1.69"></a>
## [0.1.69] - 2026-11-24

### Added

- Plain-English alerts on the Monitor home ([#1349](https://github.com/learn-ukrainian/machinery/pull/1349))
- Show token use and waste in Model Stats and Fleet ([#1356](https://github.com/learn-ukrainian/machinery/pull/1356))
- Add loopback project journal API and Monitor UI ([#1365](https://github.com/learn-ukrainian/machinery/pull/1365))
- Routing page with flow and recent decisions (lineage 4; supersedes #1363) ([#1366](https://github.com/learn-ukrainian/machinery/pull/1366))

### Changed

- Move release build tools into locked uv.lock build group ([#1347](https://github.com/learn-ukrainian/machinery/pull/1347))
- Raise runtime floor to Python >=3.14 and drop 3.12 CI leg ([#1353](https://github.com/learn-ukrainian/machinery/pull/1353))
- Run supplemental reviews only under a MEASURE brief line ([#1355](https://github.com/learn-ukrainian/machinery/pull/1355))

### Fixed

- Send one CTO report for a shared infrastructure failure ([#1348](https://github.com/learn-ukrainian/machinery/pull/1348))
- Keep no-verdict attempts out of the round budget ([#1358](https://github.com/learn-ukrainian/machinery/pull/1358))
- List every registered project on the Monitor, with a Projects section on the home ([#1364](https://github.com/learn-ukrainian/machinery/pull/1364))
- Exclude Codex subscriptions with exhausted allowance ([#1362](https://github.com/learn-ukrainian/machinery/pull/1362))

<a id="v0.1.68"></a>
## [0.1.68] - 2026-11-24

### Added

- One shared navigation on every machinery page, kernel-first lookup (supersedes #1324) ([#1327](https://github.com/learn-ukrainian/machinery/pull/1327))

### Changed

- Fix pending count for legacy supervisory deliveries ([#1332](https://github.com/learn-ukrainian/machinery/pull/1332))
- Add the threat model rule to the review policy ([#1336](https://github.com/learn-ukrainian/machinery/pull/1336))

### Fixed

- Support read-only consumer asks without Sources ([#1323](https://github.com/learn-ukrainian/machinery/pull/1323))
- Select affordable direct importers in the extra PR test budget ([#1321](https://github.com/learn-ukrainian/machinery/pull/1321))
- Route driver notices through ordinary inboxes ([#1326](https://github.com/learn-ukrainian/machinery/pull/1326))
- Prefer Codex account b only while it has allowance ([#1328](https://github.com/learn-ukrainian/machinery/pull/1328))
- Allow registered cross-repository issue parents ([#1330](https://github.com/learn-ukrainian/machinery/pull/1330))
- Remove successful default work directory ([#1335](https://github.com/learn-ukrainian/machinery/pull/1335))
- Read closing issue labels from their own repositories ([#1337](https://github.com/learn-ukrainian/machinery/pull/1337))
- Return sealed reviews to replacement PR owners ([#1340](https://github.com/learn-ukrainian/machinery/pull/1340))
- Unify Claude handoff prompt to DB handoff_note and remove dead job_host_exec ([#1339](https://github.com/learn-ukrainian/machinery/pull/1339))
- Publish current Codex probe failures in routing budgets ([#1342](https://github.com/learn-ukrainian/machinery/pull/1342))
- Retry the pinned bubblewrap download ([#1346](https://github.com/learn-ukrainian/machinery/pull/1346))
- Pin the Codex contract canary to account a ([#1344](https://github.com/learn-ukrainian/machinery/pull/1344))

<a id="v0.1.67"></a>
## [0.1.67] - 2026-11-24 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Fixed

- Support read-only consumer asks without Sources ([#1323](https://github.com/learn-ukrainian/machinery/pull/1323))
- Select affordable direct importers in the extra PR test budget ([#1321](https://github.com/learn-ukrainian/machinery/pull/1321))
- Route driver notices through ordinary inboxes ([#1326](https://github.com/learn-ukrainian/machinery/pull/1326))
- Prefer Codex account b only while it has allowance ([#1328](https://github.com/learn-ukrainian/machinery/pull/1328))

<a id="v0.1.66"></a>
## [0.1.66] - 2026-11-24

### Fixed

- One identical-copy warning per lineage scan ([#1316](https://github.com/learn-ukrainian/machinery/pull/1316))
- Keep ownership checks valid after the base branch moves ([#1318](https://github.com/learn-ukrainian/machinery/pull/1318))

<a id="v0.1.65"></a>
## [0.1.65] - 2026-11-24

### Added

- Orchestrator turn lifecycle, caps, handoff proof, and recovery (DRIVERS-1122 PR 3, supersedes #1306) ([#1310](https://github.com/learn-ukrainian/machinery/pull/1310))

### Fixed

- Support read-only asks in consumers without Sources ([#1313](https://github.com/learn-ukrainian/machinery/pull/1313))
- Treat pre-launch fallback refusals as never-started (PR1310-F2) ([#1317](https://github.com/learn-ukrainian/machinery/pull/1317))

<a id="v0.1.64"></a>
## [0.1.64] - 2026-11-24

### Added

- Sandbox read-only AGY consumer asks ([#1309](https://github.com/learn-ukrainian/machinery/pull/1309))

### Fixed

- One non-record warning line per scan ([#1308](https://github.com/learn-ukrainian/machinery/pull/1308))
- Non-curriculum consumer support with a Git-free admission precheck refusal (supersedes #1305) ([#1311](https://github.com/learn-ukrainian/machinery/pull/1311))

<a id="v0.1.63"></a>
## [0.1.63] - 2026-11-23

### Added

- Monitor stream lease is the one turn exclusion authority (DRIVERS-1122 PR 2) ([#1290](https://github.com/learn-ukrainian/machinery/pull/1290))

### Changed

- Clear fleet_repos functools caches around each test ([#1275](https://github.com/learn-ukrainian/machinery/pull/1275))
- Prioritize critical path and acknowledge read deliveries ([#1291](https://github.com/learn-ukrainian/machinery/pull/1291))

### Fixed

- Validate, PATCH, and confirm PR milestones on create ([#1273](https://github.com/learn-ukrainian/machinery/pull/1273))
- Delete zero-commit read-only task branches at settlement ([#1274](https://github.com/learn-ukrainian/machinery/pull/1274))
- Report PR identity on post-create failures, scope milestone row validation, refuse pr create --label ([#1276](https://github.com/learn-ukrainian/machinery/pull/1276))
- Invoke release's own publisher and simplify manual post-release recovery ([#1281](https://github.com/learn-ukrainian/machinery/pull/1281))
- Allow settled parent's PR successor to read review reply ([#1282](https://github.com/learn-ukrainian/machinery/pull/1282))
- Judge a consumer repository's scripts/ paths as its own files ([#1293](https://github.com/learn-ukrainian/machinery/pull/1293))
- Build turn-conflict 409 detail from fixed text ([#1296](https://github.com/learn-ukrainian/machinery/pull/1296))
- Defer coding below 1% subscription allowance ([#1298](https://github.com/learn-ukrainian/machinery/pull/1298))
- Target the open machinery milestone ([#1301](https://github.com/learn-ukrainian/machinery/pull/1301))

<a id="v0.1.62"></a>
## [0.1.62] - 2026-11-23

### Added

- Set PR milestones on pr-create, dispatch_settle, and release_cut ([#1269](https://github.com/learn-ukrainian/machinery/pull/1269))

### Changed

- Keep the settlement commit association read on conditional REST ([#1267](https://github.com/learn-ukrainian/machinery/pull/1267))

### Fixed

- Put worktree-pinned Node and npm on worker PATH ([#1266](https://github.com/learn-ukrainian/machinery/pull/1266))
- Publish the original merge-queue candidate ([#1271](https://github.com/learn-ukrainian/machinery/pull/1271))
- Record typed setup refusal code on provider setup failure ([#1272](https://github.com/learn-ukrainian/machinery/pull/1272))

<a id="v0.1.61"></a>
## [0.1.61] - 2026-11-23

### Changed

- Check a product-used node_modules sentinel ([#1264](https://github.com/learn-ukrainian/machinery/pull/1264))

### Fixed

- Restrict snapshot components to main and derive update timeout ([#1268](https://github.com/learn-ukrainian/machinery/pull/1268))

<a id="v0.1.60"></a>
## [0.1.60] - 2026-11-23

### Fixed

- Provision site deps with worktree-pinned Node and npm ([#1262](https://github.com/learn-ukrainian/machinery/pull/1262))

<a id="v0.1.59"></a>
## [0.1.59] - 2026-11-23

### Added

- Compare authors by review risk and diff size ([#1261](https://github.com/learn-ukrainian/machinery/pull/1261))

### Fixed

- Reuse fresh audit cache when scheduling ([#1259](https://github.com/learn-ukrainian/machinery/pull/1259))

<a id="v0.1.58"></a>
## [0.1.58] - 2026-11-23

### Changed

- One reader per PR state in pr-watch ([#1254](https://github.com/learn-ukrainian/machinery/pull/1254))
- Keep large GitHub pages out of the shared cache ([#1257](https://github.com/learn-ukrainian/machinery/pull/1257))

### Fixed

- Back off failed PR ownership scans ([#1255](https://github.com/learn-ukrainian/machinery/pull/1255))
- Use filtered conditional REST reads for worktree settlement ([#1258](https://github.com/learn-ukrainian/machinery/pull/1258))

<a id="v0.1.57"></a>
## [0.1.57] - 2026-11-23

### Changed

- Enforce empty CHANGELOG.md Unreleased section in CI Gate ([#1250](https://github.com/learn-ukrainian/machinery/pull/1250))
- Fix usage ledger writes on legacy caches ([#1251](https://github.com/learn-ukrainian/machinery/pull/1251))
- List linux_fs_parity.sh as direct reader in pins.txt header ([#1252](https://github.com/learn-ukrainian/machinery/pull/1252))

### Fixed

- Pin native dependencies to a signed Ubuntu snapshot ([#1245](https://github.com/learn-ukrainian/machinery/pull/1245))

<a id="v0.1.56"></a>
## [0.1.56] - 2026-11-23

### Added

- One reservation file per stream; refuse a turn's foreign writers (DRIVERS-1122 PR 1) ([#1241](https://github.com/learn-ukrainian/machinery/pull/1241))
- Per-meter freshness, unknown cap, and typed telemetry reporting ([#1244](https://github.com/learn-ukrainian/machinery/pull/1244))

### Changed

- Pin Linux filesystem parity container image ([#1240](https://github.com/learn-ukrainian/machinery/pull/1240))
- Use the pinned Node and npm toolchain ([#1246](https://github.com/learn-ukrainian/machinery/pull/1246))

### Fixed

- Require provisioned native claude CLI without npx fallback ([#1238](https://github.com/learn-ukrainian/machinery/pull/1238))
- Refresh the fleet model review ([#1243](https://github.com/learn-ukrainian/machinery/pull/1243))
- Restore empty unreleased changelog ([#1247](https://github.com/learn-ukrainian/machinery/pull/1247))

### Removed

- Delete dead CLAUDE_NPX_PREFIX and CLAUDE_CMD and align guard hints ([#1242](https://github.com/learn-ukrainian/machinery/pull/1242))

<a id="v0.1.55"></a>
## [0.1.55] - 2026-11-23

### Added

- A02 PR-1 per-repository issue admission via A01 resolver ([#1218](https://github.com/learn-ukrainian/machinery/pull/1218))
- Add dormant keeper custody transfer and opt-in direct landing ([#1216](https://github.com/learn-ukrainian/machinery/pull/1216))
- Serve read-only seats and delivery records ([#1227](https://github.com/learn-ukrainian/machinery/pull/1227))
- Show waiting seats and keep the Messages heading visible ([#1231](https://github.com/learn-ukrainian/machinery/pull/1231))
- Deliver D-DETACH-RESIDUALS (b), (c), and (d2) in merge_queue_keeper ([#1234](https://github.com/learn-ukrainian/machinery/pull/1234))

### Fixed

- Use active repositories for lifecycle init and audits ([#1223](https://github.com/learn-ukrainian/machinery/pull/1223))
- Use locked build tools for product consumer smoke ([#1228](https://github.com/learn-ukrainian/machinery/pull/1228))
- Forward LU_FLEET_REPO_SELECTOR_FILE to child environments ([#1233](https://github.com/learn-ukrainian/machinery/pull/1233))
- Clarify publisher command and queue flag in raw-merge refusal ([#1237](https://github.com/learn-ukrainian/machinery/pull/1237))

<a id="v0.1.54"></a>
## [0.1.54] - 2026-11-22

### Added

- Collect PR size and first review wait ([#1195](https://github.com/learn-ukrainian/machinery/pull/1195))
- Add the consumer profile resolver and LU_* root names (A08.1) ([#1193](https://github.com/learn-ukrainian/machinery/pull/1193))
- A01a dual-slug bridge, host selector, and credential verification ([#1196](https://github.com/learn-ukrainian/machinery/pull/1196))
- A01b consumers accept both baked slugs of one repository ([#1213](https://github.com/learn-ukrainian/machinery/pull/1213))

### Changed

- Route owner replies and prioritize expiring allowance ([#1191](https://github.com/learn-ukrainian/machinery/pull/1191))
- Restore primary checkout write regression in machinery ([#1192](https://github.com/learn-ukrainian/machinery/pull/1192))

### Fixed

- Point startup prompts at deployed files ([#1189](https://github.com/learn-ukrainian/machinery/pull/1189))
- Coordinate setup-node updates and lock ACPX onboarding ([#1198](https://github.com/learn-ukrainian/machinery/pull/1198))
- Require both pins for agent PR landings ([#1194](https://github.com/learn-ukrainian/machinery/pull/1194))
- Classify push destinations by the host Git connects to ([#1203](https://github.com/learn-ukrainian/machinery/pull/1203))
- Log keeper ticks only when state or errors change ([#1208](https://github.com/learn-ukrainian/machinery/pull/1208))
- Sweep persistent temp and expire settled task logs ([#1209](https://github.com/learn-ukrainian/machinery/pull/1209))
- Accept review replies on a takeover worker's branch ([#1211](https://github.com/learn-ukrainian/machinery/pull/1211))

### Removed

- Remove retired Entire CLI, hooks, ref and advisory-check residue ([#1214](https://github.com/learn-ukrainian/machinery/pull/1214))
- Delete the dead external advisory check mechanism ([#1215](https://github.com/learn-ukrainian/machinery/pull/1215))

<a id="v0.1.53"></a>
## [0.1.53] - 2026-11-22

### Added

- Resolve GitHub App installation by repository owner ([#1187](https://github.com/learn-ukrainian/machinery/pull/1187))

### Changed

- State the disposition after two failed same-head reviews ([#1183](https://github.com/learn-ukrainian/machinery/pull/1183))
- Reject read commands hidden in quoted hook scripts ([#1188](https://github.com/learn-ukrainian/machinery/pull/1188))

### Fixed

- Skip Git probes for unapproved history ([#1185](https://github.com/learn-ukrainian/machinery/pull/1185))
- Resolve runtime repository slugs from the fleet registry ([#1186](https://github.com/learn-ukrainian/machinery/pull/1186))
- Remove subscription meter pacing ([#1190](https://github.com/learn-ukrainian/machinery/pull/1190))
- Read the secret-print guard's commands as POSIX shell words ([#1184](https://github.com/learn-ukrainian/machinery/pull/1184))

<a id="v0.1.52"></a>
## [0.1.52] - 2026-11-22

### Added

- Pace a meter to its active operator drain deadline ([#1179](https://github.com/learn-ukrainian/machinery/pull/1179))

### Fixed

- Carry an X-Verified line on the release-cut commits ([#1180](https://github.com/learn-ukrainian/machinery/pull/1180))
- Resolve public history for publisher-owned forks ([#1178](https://github.com/learn-ukrainian/machinery/pull/1178))

<a id="v0.1.51"></a>
## [0.1.51] - 2026-11-22

### Added

- Add a scanned repository fork command ([#1172](https://github.com/learn-ukrainian/machinery/pull/1172))
- Pace each subscription meter's cap from measured worker burn (#1133) ([#1173](https://github.com/learn-ukrainian/machinery/pull/1173))

### Fixed

- Resolve verified bot authors without a model ([#1171](https://github.com/learn-ukrainian/machinery/pull/1171))

<a id="v0.1.50"></a>
## [0.1.50] - 2026-11-22

### Changed

- Keep one definition of the mixed-family pair sets ([#1134](https://github.com/learn-ukrainian/machinery/pull/1134))
- Compare parsed hook command words in Grok reviewer test ([#1152](https://github.com/learn-ukrainian/machinery/pull/1152))
- Run the pinned mypy offline in machinery worktrees ([#1151](https://github.com/learn-ukrainian/machinery/pull/1151))
- Record the agent source contract and ignore deployer outputs ([#1159](https://github.com/learn-ukrainian/machinery/pull/1159))
- Authenticate github.com fetches and enable uv mirror in CI ([#1162](https://github.com/learn-ukrainian/machinery/pull/1162))
- Pin the uv manifest away from the unauthenticated fetch ([#1166](https://github.com/learn-ukrainian/machinery/pull/1166))
- Name every pin a UV_VERSION bump must change ([#1168](https://github.com/learn-ukrainian/machinery/pull/1168))
- Restore seven-day cooldown for uv and Dependabot ([#1170](https://github.com/learn-ukrainian/machinery/pull/1170))

### Fixed

- Read behavior-proof authors from the shared task store ([#1146](https://github.com/learn-ukrainian/machinery/pull/1146))
- Target current checkout and fail closed in mypy_ratchet ([#1147](https://github.com/learn-ukrainian/machinery/pull/1147))
- Read '\'' apostrophes inside quoted values in the print guard ([#1153](https://github.com/learn-ukrainian/machinery/pull/1153))
- Run import-time contract tests on closure change and preserve namespace path ([#1160](https://github.com/learn-ukrainian/machinery/pull/1160))
- Run PR test selection from the base commit ([#1165](https://github.com/learn-ukrainian/machinery/pull/1165))
- Model Bash ANSI-C quoting in shared shell preprocessors ([#1167](https://github.com/learn-ukrainian/machinery/pull/1167))

<a id="v0.1.49"></a>
## [0.1.49] - 2026-11-22

### Added

- Rank subscription meters by projected surplus per hour to reset ([#1123](https://github.com/learn-ukrainian/machinery/pull/1123))
- Pace writes by subscription meter ([#1130](https://github.com/learn-ukrainian/machinery/pull/1130))

### Changed

- Extract pinned fleet security workflow from machinery CI (#1080) ([#1098](https://github.com/learn-ukrainian/machinery/pull/1098))
- Audit and trim the lane-driver skill for current machinery (#1066), supersedes #1096 ([#1100](https://github.com/learn-ukrainian/machinery/pull/1100))
- Route fresh-build lesson writing to Neon ([#1102](https://github.com/learn-ukrainian/machinery/pull/1102))
- Release when a change is ready instead of on a fixed train ([#1105](https://github.com/learn-ukrainian/machinery/pull/1105))
- Accept exact Trivy FS licence dispositions ([#1104](https://github.com/learn-ukrainian/machinery/pull/1104))
- Name the Neon fresh-build lesson writer in core (supersedes #1106) ([#1108](https://github.com/learn-ukrainian/machinery/pull/1108))
- Use trusted scanner policy and allow runner selection ([#1107](https://github.com/learn-ukrainian/machinery/pull/1107))
- Schedule machinery fleet scans ([#1115](https://github.com/learn-ukrainian/machinery/pull/1115))
- Retry transient API verification timeouts ([#1128](https://github.com/learn-ukrainian/machinery/pull/1128))

### Fixed

- Honor caller-supplied lifespans ([#1097](https://github.com/learn-ukrainian/machinery/pull/1097))
- Skip trusted base directories in ShellCheck policy export ([#1110](https://github.com/learn-ukrainian/machinery/pull/1110))
- Prevent overlapping cuts ([#1112](https://github.com/learn-ukrainian/machinery/pull/1112))
- Scan caller-named pip lock files with Trivy ([#1114](https://github.com/learn-ukrainian/machinery/pull/1114))
- Let the CTO create stream root epics ([#1113](https://github.com/learn-ukrainian/machinery/pull/1113))
- Allow manual fleet security workflow dispatch ([#1117](https://github.com/learn-ukrainian/machinery/pull/1117))
- Reject unreadable fleet scan evidence ([#1116](https://github.com/learn-ukrainian/machinery/pull/1116))
- Keep read-only Codex policy refusals typed ([#1118](https://github.com/learn-ukrainian/machinery/pull/1118))
- Refuse reviewer routing for unknown authors ([#1122](https://github.com/learn-ukrainian/machinery/pull/1122))
- Read each fleet-security caller in a run on its own ([#1121](https://github.com/learn-ukrainian/machinery/pull/1121))
- Reject unsupported OpenCode effort at admission ([#1127](https://github.com/learn-ukrainian/machinery/pull/1127))
- Return a review's sealed reply to its own parent run ([#1126](https://github.com/learn-ukrainian/machinery/pull/1126))
- Extend the mixed-family pair to the critical tier ([#1125](https://github.com/learn-ukrainian/machinery/pull/1125))
- Verify the parent HEAD before checking review replies ([#1131](https://github.com/learn-ukrainian/machinery/pull/1131))
- Build Codex review launches without product modules ([#1137](https://github.com/learn-ukrainian/machinery/pull/1137))

### Removed

- Remove stale skill and routing references ([#1119](https://github.com/learn-ukrainian/machinery/pull/1119))

<a id="v0.1.48"></a>
## [0.1.48] - 2026-11-21 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Rank subscription meters by projected surplus per hour to reset ([#1123](https://github.com/learn-ukrainian/machinery/pull/1123))

### Changed

- Extract pinned fleet security workflow from machinery CI (#1080) ([#1098](https://github.com/learn-ukrainian/machinery/pull/1098))
- Audit and trim the lane-driver skill for current machinery (#1066), supersedes #1096 ([#1100](https://github.com/learn-ukrainian/machinery/pull/1100))
- Route fresh-build lesson writing to Neon ([#1102](https://github.com/learn-ukrainian/machinery/pull/1102))
- Release when a change is ready instead of on a fixed train ([#1105](https://github.com/learn-ukrainian/machinery/pull/1105))
- Accept exact Trivy FS licence dispositions ([#1104](https://github.com/learn-ukrainian/machinery/pull/1104))
- Name the Neon fresh-build lesson writer in core (supersedes #1106) ([#1108](https://github.com/learn-ukrainian/machinery/pull/1108))
- Use trusted scanner policy and allow runner selection ([#1107](https://github.com/learn-ukrainian/machinery/pull/1107))
- Schedule machinery fleet scans ([#1115](https://github.com/learn-ukrainian/machinery/pull/1115))
- Retry transient API verification timeouts ([#1128](https://github.com/learn-ukrainian/machinery/pull/1128))

### Fixed

- Honor caller-supplied lifespans ([#1097](https://github.com/learn-ukrainian/machinery/pull/1097))
- Skip trusted base directories in ShellCheck policy export ([#1110](https://github.com/learn-ukrainian/machinery/pull/1110))
- Prevent overlapping cuts ([#1112](https://github.com/learn-ukrainian/machinery/pull/1112))
- Scan caller-named pip lock files with Trivy ([#1114](https://github.com/learn-ukrainian/machinery/pull/1114))
- Let the CTO create stream root epics ([#1113](https://github.com/learn-ukrainian/machinery/pull/1113))
- Allow manual fleet security workflow dispatch ([#1117](https://github.com/learn-ukrainian/machinery/pull/1117))
- Reject unreadable fleet scan evidence ([#1116](https://github.com/learn-ukrainian/machinery/pull/1116))
- Keep read-only Codex policy refusals typed ([#1118](https://github.com/learn-ukrainian/machinery/pull/1118))
- Refuse reviewer routing for unknown authors ([#1122](https://github.com/learn-ukrainian/machinery/pull/1122))
- Read each fleet-security caller in a run on its own ([#1121](https://github.com/learn-ukrainian/machinery/pull/1121))
- Reject unsupported OpenCode effort at admission ([#1127](https://github.com/learn-ukrainian/machinery/pull/1127))
- Return a review's sealed reply to its own parent run ([#1126](https://github.com/learn-ukrainian/machinery/pull/1126))
- Extend the mixed-family pair to the critical tier ([#1125](https://github.com/learn-ukrainian/machinery/pull/1125))
- Verify the parent HEAD before checking review replies ([#1131](https://github.com/learn-ukrainian/machinery/pull/1131))

### Removed

- Remove stale skill and routing references ([#1119](https://github.com/learn-ukrainian/machinery/pull/1119))

<a id="v0.1.47"></a>
## [0.1.47] - 2026-11-21

### Added

- Registry-driven alert scan and routed fix brief (#1077) ([#1082](https://github.com/learn-ukrainian/machinery/pull/1082))
- Add fleet agent CLI version and sign-in health check ([#1079](https://github.com/learn-ukrainian/machinery/pull/1079))

### Changed

- Cover Ukrainian source claim recorder gates ([#1059](https://github.com/learn-ukrainian/machinery/pull/1059))
- Record capped work and carry blockers to successors ([#1084](https://github.com/learn-ukrainian/machinery/pull/1084))

### Fixed

- Refuse zero-check heads, pin the keeper landing kind (#1049) ([#1051](https://github.com/learn-ukrainian/machinery/pull/1051))
- Pin head and queue in closeout enqueue; hook refuses zero-check merges (#1057) ([#1058](https://github.com/learn-ukrainian/machinery/pull/1058))
- Prevent attested effort leaks and skip unknown-effort head pairs ([#1061](https://github.com/learn-ukrainian/machinery/pull/1061))
- Honor supported dispatch effort ([#1064](https://github.com/learn-ukrainian/machinery/pull/1064))
- Every PR check blocks; drop ci.yml advisory exemption (#1054) ([#1067](https://github.com/learn-ukrainian/machinery/pull/1067))
- Lift wcmatch past GHSA-53pm-wgxf-c6qf and triage CodeQL #42 ([#1068](https://github.com/learn-ukrainian/machinery/pull/1068))
- Use the supervisor settlement closeout receipt ([#1085](https://github.com/learn-ukrainian/machinery/pull/1085))
- Admit external recipient jean ([#1090](https://github.com/learn-ukrainian/machinery/pull/1090))
- Recover one round after an attested provider failure ([#1088](https://github.com/learn-ukrainian/machinery/pull/1088))
- Name both custody forms and show keeper disposition ([#1089](https://github.com/learn-ukrainian/machinery/pull/1089))
- Refuse unsupported ACP ask effort before enqueue ([#1091](https://github.com/learn-ukrainian/machinery/pull/1091))
- Specify both Ukrainian reply forms ([#1092](https://github.com/learn-ukrainian/machinery/pull/1092))
- Surface Codex policy refusals ([#1095](https://github.com/learn-ukrainian/machinery/pull/1095))
- Count review usage only for typed or evidenced reviews ([#1094](https://github.com/learn-ukrainian/machinery/pull/1094))

<a id="v0.1.46"></a>
## [0.1.46] - 2026-11-21

### Added

- Admit Gemini 4 Neon as peer authority and persist refusal reasons (NEON-SOLTIER-1120) ([#1032](https://github.com/learn-ukrainian/machinery/pull/1032))

### Changed

- Ground model qualification in current evidence ([#1037](https://github.com/learn-ukrainian/machinery/pull/1037))
- Clarify Ukrainian review source excerpts ([#1045](https://github.com/learn-ukrainian/machinery/pull/1045))
- Align Ukrainian review reference with recorder ([#1048](https://github.com/learn-ukrainian/machinery/pull/1048))

### Fixed

- Isolate packaged Python module launches ([#1029](https://github.com/learn-ukrainian/machinery/pull/1029))
- Say why a read-only launch has no final delivery ([#1030](https://github.com/learn-ukrainian/machinery/pull/1030))
- Read a registered repository prefix as that repository ([#1031](https://github.com/learn-ukrainian/machinery/pull/1031))
- Isolate AGY read-only task records ([#1033](https://github.com/learn-ukrainian/machinery/pull/1033))
- Name Codex MCP calls from their server and tool ([#1034](https://github.com/learn-ukrainian/machinery/pull/1034))
- Say why a denied task record refuses the lineage ([#1035](https://github.com/learn-ukrainian/machinery/pull/1035))
- Preserve unknown orient values and isolate collectors ([#1036](https://github.com/learn-ukrainian/machinery/pull/1036))
- A failed or incomplete tool call never supports a claim (C-6314) ([#1038](https://github.com/learn-ukrainian/machinery/pull/1038))
- Paginate dismissal analysis preflight with bounded pages ([#1039](https://github.com/learn-ukrainian/machinery/pull/1039))
- Batch dismissal PR state checks and validate GraphQL envelope ([#1044](https://github.com/learn-ukrainian/machinery/pull/1044))
- Pin the landing kind with pr-merge --expect-queue ([#1043](https://github.com/learn-ukrainian/machinery/pull/1043))
- Enforce one strict GraphQL envelope check across client and publish (#1047) ([#1053](https://github.com/learn-ukrainian/machinery/pull/1053))

<a id="v0.1.45"></a>
## [0.1.45] - 2026-11-20

### Added

- Restore read-only Sources MCP parity for write workers ([#986](https://github.com/learn-ukrainian/machinery/pull/986))
- Per-class frontier, compact best-pick matrix, quota pace and responsive layout ([#995](https://github.com/learn-ukrainian/machinery/pull/995))
- Show catalog models and SubQ balance availability ([#1024](https://github.com/learn-ukrainian/machinery/pull/1024))
- Add planning for issues and capacity ([#1026](https://github.com/learn-ukrainian/machinery/pull/1026))

### Changed

- Run machinery on Python 3.14.10 ([#973](https://github.com/learn-ukrainian/machinery/pull/973))
- Tighten ci-gate.yml to workflow-level permissions: {} ([#989](https://github.com/learn-ukrainian/machinery/pull/989))
- Call the consumer-lock checker directly ([#996](https://github.com/learn-ukrainian/machinery/pull/996))
- Add grouped Dependabot config with 7-day cooldown ([#1000](https://github.com/learn-ukrainian/machinery/pull/1000))
- Update Codex ACP, the SDK, and ACPX ([#1009](https://github.com/learn-ukrainian/machinery/pull/1009))
- Describe current reviewer execution ([#1011](https://github.com/learn-ukrainian/machinery/pull/1011))
- Describe read-only OpenCode tools ([#1016](https://github.com/learn-ukrainian/machinery/pull/1016))
- Defer Claude ACP updates that fail musl sealing ([#1015](https://github.com/learn-ukrainian/machinery/pull/1015))
- Keep fleet overview under 1s without cache invalidation ([#1014](https://github.com/learn-ukrainian/machinery/pull/1014))
- Update supports-color, fix Node sealing, and shorten cooldowns ([#1018](https://github.com/learn-ukrainian/machinery/pull/1018))
- Bump the npm group with 2 updates ([#1020](https://github.com/learn-ukrainian/machinery/pull/1020))

### Fixed

- Refuse malformed withheld-verdict evidence ([#975](https://github.com/learn-ukrainian/machinery/pull/975))
- Handle malformed GitHub comment authors ([#983](https://github.com/learn-ukrainian/machinery/pull/983))
- Hash-pin the four unpinned install sites ([#979](https://github.com/learn-ukrainian/machinery/pull/979))
- Cool dependency updates and isolate package tools ([#984](https://github.com/learn-ukrainian/machinery/pull/984))
- Update uv pin to 0.13.9 in stack_pins.yaml ([#990](https://github.com/learn-ukrainian/machinery/pull/990))
- Tolerate malformed REST comment authors ([#993](https://github.com/learn-ukrainian/machinery/pull/993))
- Restore governed tests and Sources evidence for read-only reviews ([#997](https://github.com/learn-ukrainian/machinery/pull/997))
- Check both uv requirements before building ([#1002](https://github.com/learn-ukrainian/machinery/pull/1002))
- Exclude verification probes from review lineage ([#999](https://github.com/learn-ukrainian/machinery/pull/999))
- Reuse npm cache on site dependency store misses ([#1007](https://github.com/learn-ukrainian/machinery/pull/1007))
- Use machinery pins in the Linux parity probe ([#1004](https://github.com/learn-ukrainian/machinery/pull/1004))
- Enable shell and Sources in read-only OpenCode ([#1008](https://github.com/learn-ukrainian/machinery/pull/1008))
- Check the selected Codex account for credits ([#1013](https://github.com/learn-ukrainian/machinery/pull/1013))
- Document Cursor headless web access and write interpreter ([#1022](https://github.com/learn-ukrainian/machinery/pull/1022))
- Claude ACP 0.109.0 with no write or exec tools in any mode (supersedes #1019) ([#1023](https://github.com/learn-ukrainian/machinery/pull/1023))
- Report subscription readings and model effort ([#1025](https://github.com/learn-ukrainian/machinery/pull/1025))

### Removed

- Remove second uv pin by updating product-consumer.pin ([#982](https://github.com/learn-ukrainian/machinery/pull/982))

<a id="v0.1.44"></a>
## [0.1.44] - 2026-11-20

### Changed

- Refresh CodeQL alert 41 triage ([#943](https://github.com/learn-ukrainian/machinery/pull/943))
- Restore census coverage with public prompt fixtures ([#953](https://github.com/learn-ukrainian/machinery/pull/953))
- Share worktree and task inventory collectors ([#954](https://github.com/learn-ukrainian/machinery/pull/954))
- Record intake review and successor limits ([#957](https://github.com/learn-ukrainian/machinery/pull/957))
- Mint canaries from lane DB notes ([#956](https://github.com/learn-ukrainian/machinery/pull/956))
- Upgrade mypy to 2.4.0 ([#970](https://github.com/learn-ukrainian/machinery/pull/970))

### Fixed

- Enforce tier-specific round limits ([#933](https://github.com/learn-ukrainian/machinery/pull/933))
- Parse path components before checking host roots ([#934](https://github.com/learn-ukrainian/machinery/pull/934))
- Renew a heartbeat without a second database connection ([#938](https://github.com/learn-ukrainian/machinery/pull/938))
- Age split Monitor panels from the snapshot header ([#945](https://github.com/learn-ukrainian/machinery/pull/945))
- Anchor repo-relative record paths during archive ([#959](https://github.com/learn-ukrainian/machinery/pull/959))
- Preserve verdicts and report absent review evidence ([#958](https://github.com/learn-ukrainian/machinery/pull/958))
- Verify ownership from published commits ([#963](https://github.com/learn-ukrainian/machinery/pull/963))
- Skip a malformed status and anchor settle paths ([#964](https://github.com/learn-ukrainian/machinery/pull/964))
- Record a cause for withheld Codex stderr ([#966](https://github.com/learn-ukrainian/machinery/pull/966))
- Judge pace from the reset instant, not the display clock ([#967](https://github.com/learn-ukrainian/machinery/pull/967))
- Retain read-only task outputs ([#968](https://github.com/learn-ukrainian/machinery/pull/968))
- Qualify branch reviews with the recorder's rule at admission (#58) ([#969](https://github.com/learn-ukrainian/machinery/pull/969))
- Preserve reviewer verdicts with P3 findings ([#971](https://github.com/learn-ukrainian/machinery/pull/971))

<a id="v0.1.43"></a>
## [0.1.43] - 2026-11-19

### Added

- Reviewer finding precision and author results per risk tier (#902) ([#925](https://github.com/learn-ukrainian/machinery/pull/925))
- Let Savant draft owned-path fixes on public repositories (#898) ([#926](https://github.com/learn-ukrainian/machinery/pull/926))

### Fixed

- Keep task-record identity during archive moves ([#921](https://github.com/learn-ukrainian/machinery/pull/921))
- Flag home paths in file URIs, and bounded-root segments in dot-relative paths and /api queries (#909) ([#924](https://github.com/learn-ukrainian/machinery/pull/924))
- Keep reply samples off the model-stats page feed ([#929](https://github.com/learn-ukrainian/machinery/pull/929))

<a id="v0.1.42"></a>
## [0.1.42] - 2026-11-19

### Changed

- Add CodeQL alert 41 triage row ([#916](https://github.com/learn-ukrainian/machinery/pull/916))

### Fixed

- Retire Gemini 3.8 Flash ([#900](https://github.com/learn-ukrainian/machinery/pull/900))
- Make model value charts readable ([#903](https://github.com/learn-ukrainian/machinery/pull/903))
- Apply the agent deployment in write worktrees; refuse --cwd write attaches to enrolled trees (#884) ([#901](https://github.com/learn-ukrainian/machinery/pull/901))
- Isolate active task refresh from history writes ([#912](https://github.com/learn-ukrainian/machinery/pull/912))

<a id="v0.1.41"></a>
## [0.1.41] - 2026-11-19

### Fixed

- Infer subjects for extracted reviewer boundaries ([#886](https://github.com/learn-ukrainian/machinery/pull/886))
- Use host configuration for worker-originated Savant runs ([#888](https://github.com/learn-ukrainian/machinery/pull/888))
- Link retained AGY diagnostics from task records ([#891](https://github.com/learn-ukrainian/machinery/pull/891))
- Bound model-stats page labels ([#894](https://github.com/learn-ukrainian/machinery/pull/894))
- Ignore local agent state under /.agent/ ([#896](https://github.com/learn-ukrainian/machinery/pull/896))
- Record refusals before model start ([#892](https://github.com/learn-ukrainian/machinery/pull/892))

<a id="v0.1.40"></a>
## [0.1.40] - 2026-11-19

### Added

- Gemini 4 Neon reviews high-risk code after Sol and Opus ([#880](https://github.com/learn-ukrainian/machinery/pull/880))
- Let public Savant runs read a published snapshot ([#883](https://github.com/learn-ukrainian/machinery/pull/883))

### Changed

- Record clean-machine rollout drill location ([#872](https://github.com/learn-ukrainian/machinery/pull/872))

### Fixed

- Avoid executor waits on cached SWR routes ([#861](https://github.com/learn-ukrainian/machinery/pull/861))
- Read GitHub's address ranges with the dispatcher's gh login ([#865](https://github.com/learn-ukrainian/machinery/pull/865))
- Require explicit clean-machine release versions ([#878](https://github.com/learn-ukrainian/machinery/pull/878))
- Resolve product inputs from the Git index ([#881](https://github.com/learn-ukrainian/machinery/pull/881))
- Split unparsed reviews by cause, with no evidence carried across rows ([#882](https://github.com/learn-ukrainian/machinery/pull/882))

<a id="v0.1.39"></a>
## [0.1.39] - 2026-11-19

### Added

- Move live Gemini seats to Neon and Hydrogen ([#854](https://github.com/learn-ukrainian/machinery/pull/854))

### Changed

- Align model-stats runbook and route contracts with #849 ([#855](https://github.com/learn-ukrainian/machinery/pull/855))
- Reset detached orient state between cases ([#857](https://github.com/learn-ukrainian/machinery/pull/857))
- One stored value per orient section, served at once and published by compare-and-set ([#858](https://github.com/learn-ukrainian/machinery/pull/858))

<a id="v0.1.38"></a>
## [0.1.38] - 2026-11-19

### Added

- Offer Savant trials on real jobs ([#845](https://github.com/learn-ukrainian/machinery/pull/845))
- Make model value readable without hiding the gaps ([#849](https://github.com/learn-ukrainian/machinery/pull/849))

### Changed

- Isolate repository fixture setup ([#847](https://github.com/learn-ukrainian/machinery/pull/847))

### Fixed

- Refuse when the credit-lane snapshot is unreadable ([#843](https://github.com/learn-ukrainian/machinery/pull/843))
- Make native package setup survive apt lock and mirror failures ([#850](https://github.com/learn-ukrainian/machinery/pull/850))

<a id="v0.1.37"></a>
## [0.1.37] - 2026-11-19

### Added

- Apply Savant storage policy per request ([#838](https://github.com/learn-ukrainian/machinery/pull/838))

### Changed

- Fix installed command hints and CTO recipes ([#842](https://github.com/learn-ukrainian/machinery/pull/842))

### Fixed

- Count structured verdicts across reviewer levels ([#837](https://github.com/learn-ukrainian/machinery/pull/837))
- Bound the cold routing-budget read with a typed warming 503 (Supersedes #835) ([#840](https://github.com/learn-ukrainian/machinery/pull/840))

### Removed

- Retire orphaned Git finalization paths ([#839](https://github.com/learn-ukrainian/machinery/pull/839))

<a id="v0.1.36"></a>
## [0.1.36] - 2026-11-19

### Added

- Replace Gemini 4 Carbon with Neon for advisory work ([#833](https://github.com/learn-ukrainian/machinery/pull/833))

### Fixed

- Verify delivered commits at settlement ([#827](https://github.com/learn-ukrainian/machinery/pull/827))
- Check inbox retirement by release version ([#836](https://github.com/learn-ukrainian/machinery/pull/836))

<a id="v0.1.35"></a>
## [0.1.35] - 2026-11-18

### Added

- Refuse CTO write dispatch and pr-merge while the CTO seat is in safe mode ([#821](https://github.com/learn-ukrainian/machinery/pull/821))
- Remove the legacy inbox, broker and channel stores (#515) (Supersedes #825) ([#830](https://github.com/learn-ukrainian/machinery/pull/830))

### Changed

- Preserve valid AGY reviews after terminal errors ([#826](https://github.com/learn-ukrainian/machinery/pull/826))

### Fixed

- Sync the pinned product consumer environment from uv.lock ([#823](https://github.com/learn-ukrainian/machinery/pull/823))
- Install the deployed consumer extras ([#828](https://github.com/learn-ukrainian/machinery/pull/828))
- Enforce CTO safe mode on pull request merges ([#831](https://github.com/learn-ukrainian/machinery/pull/831))

<a id="v0.1.34"></a>
## [0.1.34] - 2026-11-18

### Changed

- Synchronize the scheduled crash recovery test ([#810](https://github.com/learn-ukrainian/machinery/pull/810))
- Ignore dispatch worktrees and batch state ([#811](https://github.com/learn-ukrainian/machinery/pull/811))

### Fixed

- Require --repo for pr_ownership accept/queue-exit; dry-run residual; empty jq body ([#804](https://github.com/learn-ukrainian/machinery/pull/804))
- Read the repository's required workflow for merged-run evidence ([#816](https://github.com/learn-ukrainian/machinery/pull/816))
- Settlement reads reveal at least what main's did; byte-exact removal names (#524) ([#812](https://github.com/learn-ukrainian/machinery/pull/812))
- Lock patched Semgrep dependencies ([#815](https://github.com/learn-ukrainian/machinery/pull/815))
- Reject X-Agent trailers review cannot attribute ([#814](https://github.com/learn-ukrainian/machinery/pull/814))
- Scan every registered repository ([#813](https://github.com/learn-ukrainian/machinery/pull/813))
- Stop realpathing every file during artifact collection ([#818](https://github.com/learn-ukrainian/machinery/pull/818))
- Write workers' TMPDIR is their task scratch, removed at settlement ([#817](https://github.com/learn-ukrainian/machinery/pull/817))
- Tag the cut with the checkout identity ([#822](https://github.com/learn-ukrainian/machinery/pull/822))

### Removed

- Retire the TrailSpec executor ([#809](https://github.com/learn-ukrainian/machinery/pull/809))

<a id="v0.1.33"></a>
## [0.1.33] - 2026-11-18

### Added

- Make --write-baseline a shrink-only mypy baseline pruner (#521) ([#792](https://github.com/learn-ukrainian/machinery/pull/792))
- Split machinery runtime dependencies into extras ([#797](https://github.com/learn-ukrainian/machinery/pull/797))
- Support uv locks in product consumer tools ([#802](https://github.com/learn-ukrainian/machinery/pull/802))

### Changed

- Reduce artifact listing and path redaction latency ([#785](https://github.com/learn-ukrainian/machinery/pull/785))
- Migrate durable messaging consumers to Fleet Comms; supersedes #783 ([#784](https://github.com/learn-ukrainian/machinery/pull/784))
- Run machinery on uv-managed CPython 3.14.8 (M1) ([#788](https://github.com/learn-ukrainian/machinery/pull/788))
- Use one cache for Monitor and Work reads ([#789](https://github.com/learn-ukrainian/machinery/pull/789))
- Keep /api/orient fast on cold and steady reads, ordered safely on a bare checkout ([#793](https://github.com/learn-ukrainian/machinery/pull/793))
- Serve Prometheus scrapes from a background snapshot ([#800](https://github.com/learn-ukrainian/machinery/pull/800))

### Fixed

- Keep the review-head regex linear on long space runs ([#777](https://github.com/learn-ukrainian/machinery/pull/777))
- Keep /api/git/cleanup working on non-UTF-8 git output ([#781](https://github.com/learn-ukrainian/machinery/pull/781))
- Require bounded readers without repeated task parsing ([#782](https://github.com/learn-ukrainian/machinery/pull/782))
- Qualify stream epics across fleet repositories ([#791](https://github.com/learn-ukrainian/machinery/pull/791))

### Removed

- Retire the legacy AGY worker and proxy ([#794](https://github.com/learn-ukrainian/machinery/pull/794))

<a id="v0.1.32"></a>
## [0.1.32] - 2026-11-18

### Changed

- Serve /api/git/cleanup cold in under a second ([#769](https://github.com/learn-ukrainian/machinery/pull/769))

### Fixed

- Close the open code-scanning alerts at their source ([#767](https://github.com/learn-ukrainian/machinery/pull/767))
- Isolate the test session primary (Supersedes #755) ([#763](https://github.com/learn-ukrainian/machinery/pull/763))
- Allow stale closed-PR scanning instances ([#771](https://github.com/learn-ukrainian/machinery/pull/771))
- Keep issue-hint regexes linear on long space runs ([#773](https://github.com/learn-ukrainian/machinery/pull/773))
- Serve warm routing budgets without executor waits ([#774](https://github.com/learn-ukrainian/machinery/pull/774))
- Keep issue-relation regexes linear on long space runs ([#776](https://github.com/learn-ukrainian/machinery/pull/776))

### Removed

- Retire bundle transport and registry CLI ([#768](https://github.com/learn-ukrainian/machinery/pull/768))

<a id="v0.1.31"></a>
## [0.1.31] - 2026-11-18

### Added

- Frozen reviewer-grading set and runner (VERIFY-ADOPT item 4) ([#703](https://github.com/learn-ukrainian/machinery/pull/703))
- Read a diff-triggered reliability checklist and code owners from the merge-base ([#708](https://github.com/learn-ukrainian/machinery/pull/708))
- Clean-machine release drill kit with mocks for every consumer row ([#714](https://github.com/learn-ukrainian/machinery/pull/714))
- Trivial tier lands on CI alone; Low is one quick red-team pass ([#728](https://github.com/learn-ukrainian/machinery/pull/728))
- Sol 6.2 replaces Sol 6.1; Astra 6.2 is read-only pin-only; per-model efforts ([#751](https://github.com/learn-ukrainian/machinery/pull/751))

### Changed

- Add deterministic Hypothesis properties ([#701](https://github.com/learn-ukrainian/machinery/pull/701))
- Reuse merge-queue proof on main with release evidence receipts ([#710](https://github.com/learn-ukrainian/machinery/pull/710))
- Cancel superseded main runs without losing history checks ([#716](https://github.com/learn-ukrainian/machinery/pull/716))
- Add design charter v3 and serve it in task:repo-change ([#721](https://github.com/learn-ukrainian/machinery/pull/721))
- Stop reading the caller's product checkout ([#729](https://github.com/learn-ukrainian/machinery/pull/729))
- Store 33 mypy baseline messages in the lu_machinery spelling ([#731](https://github.com/learn-ukrainian/machinery/pull/731))
- Fail any parameter-free GET that returns 5xx on a fresh checkout ([#739](https://github.com/learn-ukrainian/machinery/pull/739))
- Gate the depth scan with a C-speed structure check ([#742](https://github.com/learn-ukrainian/machinery/pull/742))
- Serve slow Monitor reads stale-while-revalidate and fix their scans ([#743](https://github.com/learn-ukrainian/machinery/pull/743))
- Move shared handoff helpers out of lane and rollover code (#510) ([#749](https://github.com/learn-ukrainian/machinery/pull/749))
- Supersedes #741 (fresh lineage; content = #741 final head) ([#747](https://github.com/learn-ukrainian/machinery/pull/747))
- Fail CI on new sleeps, polls, reruns, and loose xfails ([#748](https://github.com/learn-ukrainian/machinery/pull/748))
- Stop serving unused Monitor routes (Supersedes #752) ([#756](https://github.com/learn-ukrainian/machinery/pull/756))
- Centralize typed REST read schemas ([#759](https://github.com/learn-ukrainian/machinery/pull/759))
- Share bounded task reads on current routes (Supersedes #753) ([#762](https://github.com/learn-ukrainian/machinery/pull/762))

### Fixed

- Keep shallow clones out of shared Git history ([#706](https://github.com/learn-ukrainian/machinery/pull/706))
- Wake the forwarder fixture after its signal so a TERM is never lost ([#705](https://github.com/learn-ukrainian/machinery/pull/705))
- Drop passed tests' tmp directories during the session ([#698](https://github.com/learn-ukrainian/machinery/pull/698))
- Refuse control, format and separator characters in path components ([#709](https://github.com/learn-ukrainian/machinery/pull/709))
- Never rerun a failing test; the keeper enqueues only never-queued PRs ([#711](https://github.com/learn-ukrainian/machinery/pull/711))
- Refuse deep JSON and symlink loops explicitly on CPython 3.14 ([#699](https://github.com/learn-ukrainian/machinery/pull/699))
- Allow slow asks and retain interrupted output ([#712](https://github.com/learn-ukrainian/machinery/pull/712))
- Admit an installed release in the checkout's untracked venv, refuse nested work trees ([#718](https://github.com/learn-ukrainian/machinery/pull/718))
- Resolve --python through PATH to the real installation ([#719](https://github.com/learn-ukrainian/machinery/pull/719))
- Preserve prior queue history and disarm unverified heads ([#717](https://github.com/learn-ukrainian/machinery/pull/717))
- List two firing alert rules by name instead of UnrecognizedAlert ([#724](https://github.com/learn-ukrainian/machinery/pull/724))
- Bound every JSON decode in the Claude-seat adapters with json_depth ([#726](https://github.com/learn-ukrainian/machinery/pull/726))
- Serve a never-fetched checkout, 404 a missing artifacts page, quote hook paths ([#730](https://github.com/learn-ukrainian/machinery/pull/730))
- Subscriptions as stacked cards at 640 px and below ([#723](https://github.com/learn-ukrainian/machinery/pull/723))
- Judge panel age and stale from the payload, headers only as fallback ([#727](https://github.com/learn-ukrainian/machinery/pull/727))
- Ship the loopback target inside the installed package ([#725](https://github.com/learn-ukrainian/machinery/pull/725))
- Stop the venv canary expecting zeroconf ([#734](https://github.com/learn-ukrainian/machinery/pull/734))
- Refresh Monitor caches only while someone reads them ([#736](https://github.com/learn-ukrainian/machinery/pull/736))
- Derive launch models from the catalog ([#746](https://github.com/learn-ukrainian/machinery/pull/746))
- Label Monitor HTTP metrics with the full route template ([#750](https://github.com/learn-ukrainian/machinery/pull/750))
- Make the lane's DB note the handoff content authority (#511) ([#754](https://github.com/learn-ukrainian/machinery/pull/754))
- Validate canaries with the candidate gate ([#766](https://github.com/learn-ukrainian/machinery/pull/766))

### Removed

- Remove the extraction rename map, its mypy respelling and old scripts/* canary paths ([#733](https://github.com/learn-ukrainian/machinery/pull/733))
- Remove superseded deployment helpers ([#738](https://github.com/learn-ukrainian/machinery/pull/738))
- Remove unused research and IPA forwarding shims ([#737](https://github.com/learn-ukrainian/machinery/pull/737))
- Retire the handoff mirror and the Grok canary CLI (#512) ([#760](https://github.com/learn-ukrainian/machinery/pull/760))

<a id="v0.1.30"></a>
## [0.1.30] - 2026-11-18 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Frozen reviewer-grading set and runner (VERIFY-ADOPT item 4) ([#703](https://github.com/learn-ukrainian/machinery/pull/703))
- Read a diff-triggered reliability checklist and code owners from the merge-base ([#708](https://github.com/learn-ukrainian/machinery/pull/708))
- Clean-machine release drill kit with mocks for every consumer row ([#714](https://github.com/learn-ukrainian/machinery/pull/714))
- Trivial tier lands on CI alone; Low is one quick red-team pass ([#728](https://github.com/learn-ukrainian/machinery/pull/728))
- Sol 6.2 replaces Sol 6.1; Astra 6.2 is read-only pin-only; per-model efforts ([#751](https://github.com/learn-ukrainian/machinery/pull/751))

### Changed

- Add deterministic Hypothesis properties ([#701](https://github.com/learn-ukrainian/machinery/pull/701))
- Reuse merge-queue proof on main with release evidence receipts ([#710](https://github.com/learn-ukrainian/machinery/pull/710))
- Cancel superseded main runs without losing history checks ([#716](https://github.com/learn-ukrainian/machinery/pull/716))
- Add design charter v3 and serve it in task:repo-change ([#721](https://github.com/learn-ukrainian/machinery/pull/721))
- Stop reading the caller's product checkout ([#729](https://github.com/learn-ukrainian/machinery/pull/729))
- Store 33 mypy baseline messages in the lu_machinery spelling ([#731](https://github.com/learn-ukrainian/machinery/pull/731))
- Fail any parameter-free GET that returns 5xx on a fresh checkout ([#739](https://github.com/learn-ukrainian/machinery/pull/739))
- Gate the depth scan with a C-speed structure check ([#742](https://github.com/learn-ukrainian/machinery/pull/742))
- Serve slow Monitor reads stale-while-revalidate and fix their scans ([#743](https://github.com/learn-ukrainian/machinery/pull/743))
- Move shared handoff helpers out of lane and rollover code (#510) ([#749](https://github.com/learn-ukrainian/machinery/pull/749))
- Supersedes #741 (fresh lineage; content = #741 final head) ([#747](https://github.com/learn-ukrainian/machinery/pull/747))
- Fail CI on new sleeps, polls, reruns, and loose xfails ([#748](https://github.com/learn-ukrainian/machinery/pull/748))
- Stop serving unused Monitor routes (Supersedes #752) ([#756](https://github.com/learn-ukrainian/machinery/pull/756))
- Centralize typed REST read schemas ([#759](https://github.com/learn-ukrainian/machinery/pull/759))

### Fixed

- Keep shallow clones out of shared Git history ([#706](https://github.com/learn-ukrainian/machinery/pull/706))
- Wake the forwarder fixture after its signal so a TERM is never lost ([#705](https://github.com/learn-ukrainian/machinery/pull/705))
- Drop passed tests' tmp directories during the session ([#698](https://github.com/learn-ukrainian/machinery/pull/698))
- Refuse control, format and separator characters in path components ([#709](https://github.com/learn-ukrainian/machinery/pull/709))
- Never rerun a failing test; the keeper enqueues only never-queued PRs ([#711](https://github.com/learn-ukrainian/machinery/pull/711))
- Refuse deep JSON and symlink loops explicitly on CPython 3.14 ([#699](https://github.com/learn-ukrainian/machinery/pull/699))
- Allow slow asks and retain interrupted output ([#712](https://github.com/learn-ukrainian/machinery/pull/712))
- Admit an installed release in the checkout's untracked venv, refuse nested work trees ([#718](https://github.com/learn-ukrainian/machinery/pull/718))
- Resolve --python through PATH to the real installation ([#719](https://github.com/learn-ukrainian/machinery/pull/719))
- Preserve prior queue history and disarm unverified heads ([#717](https://github.com/learn-ukrainian/machinery/pull/717))
- List two firing alert rules by name instead of UnrecognizedAlert ([#724](https://github.com/learn-ukrainian/machinery/pull/724))
- Bound every JSON decode in the Claude-seat adapters with json_depth ([#726](https://github.com/learn-ukrainian/machinery/pull/726))
- Serve a never-fetched checkout, 404 a missing artifacts page, quote hook paths ([#730](https://github.com/learn-ukrainian/machinery/pull/730))
- Subscriptions as stacked cards at 640 px and below ([#723](https://github.com/learn-ukrainian/machinery/pull/723))
- Judge panel age and stale from the payload, headers only as fallback ([#727](https://github.com/learn-ukrainian/machinery/pull/727))
- Ship the loopback target inside the installed package ([#725](https://github.com/learn-ukrainian/machinery/pull/725))
- Stop the venv canary expecting zeroconf ([#734](https://github.com/learn-ukrainian/machinery/pull/734))
- Refresh Monitor caches only while someone reads them ([#736](https://github.com/learn-ukrainian/machinery/pull/736))
- Derive launch models from the catalog ([#746](https://github.com/learn-ukrainian/machinery/pull/746))
- Label Monitor HTTP metrics with the full route template ([#750](https://github.com/learn-ukrainian/machinery/pull/750))
- Make the lane's DB note the handoff content authority (#511) ([#754](https://github.com/learn-ukrainian/machinery/pull/754))

### Removed

- Remove the extraction rename map, its mypy respelling and old scripts/* canary paths ([#733](https://github.com/learn-ukrainian/machinery/pull/733))
- Remove superseded deployment helpers ([#738](https://github.com/learn-ukrainian/machinery/pull/738))
- Remove unused research and IPA forwarding shims ([#737](https://github.com/learn-ukrainian/machinery/pull/737))

<a id="v0.1.29"></a>
## [0.1.29] - 2026-11-17 [YANKED]

Withdrawn: release acceptance failed at contract canary.

### Added

- Frozen reviewer-grading set and runner (VERIFY-ADOPT item 4) ([#703](https://github.com/learn-ukrainian/machinery/pull/703))
- Read a diff-triggered reliability checklist and code owners from the merge-base ([#708](https://github.com/learn-ukrainian/machinery/pull/708))
- Clean-machine release drill kit with mocks for every consumer row ([#714](https://github.com/learn-ukrainian/machinery/pull/714))
- Trivial tier lands on CI alone; Low is one quick red-team pass ([#728](https://github.com/learn-ukrainian/machinery/pull/728))
- Sol 6.2 replaces Sol 6.1; Astra 6.2 is read-only pin-only; per-model efforts ([#751](https://github.com/learn-ukrainian/machinery/pull/751))

### Changed

- Add deterministic Hypothesis properties ([#701](https://github.com/learn-ukrainian/machinery/pull/701))
- Reuse merge-queue proof on main with release evidence receipts ([#710](https://github.com/learn-ukrainian/machinery/pull/710))
- Cancel superseded main runs without losing history checks ([#716](https://github.com/learn-ukrainian/machinery/pull/716))
- Add design charter v3 and serve it in task:repo-change ([#721](https://github.com/learn-ukrainian/machinery/pull/721))
- Stop reading the caller's product checkout ([#729](https://github.com/learn-ukrainian/machinery/pull/729))
- Store 33 mypy baseline messages in the lu_machinery spelling ([#731](https://github.com/learn-ukrainian/machinery/pull/731))
- Fail any parameter-free GET that returns 5xx on a fresh checkout ([#739](https://github.com/learn-ukrainian/machinery/pull/739))
- Gate the depth scan with a C-speed structure check ([#742](https://github.com/learn-ukrainian/machinery/pull/742))
- Serve slow Monitor reads stale-while-revalidate and fix their scans ([#743](https://github.com/learn-ukrainian/machinery/pull/743))
- Move shared handoff helpers out of lane and rollover code (#510) ([#749](https://github.com/learn-ukrainian/machinery/pull/749))
- Supersedes #741 (fresh lineage; content = #741 final head) ([#747](https://github.com/learn-ukrainian/machinery/pull/747))
- Fail CI on new sleeps, polls, reruns, and loose xfails ([#748](https://github.com/learn-ukrainian/machinery/pull/748))

### Fixed

- Keep shallow clones out of shared Git history ([#706](https://github.com/learn-ukrainian/machinery/pull/706))
- Wake the forwarder fixture after its signal so a TERM is never lost ([#705](https://github.com/learn-ukrainian/machinery/pull/705))
- Drop passed tests' tmp directories during the session ([#698](https://github.com/learn-ukrainian/machinery/pull/698))
- Refuse control, format and separator characters in path components ([#709](https://github.com/learn-ukrainian/machinery/pull/709))
- Never rerun a failing test; the keeper enqueues only never-queued PRs ([#711](https://github.com/learn-ukrainian/machinery/pull/711))
- Refuse deep JSON and symlink loops explicitly on CPython 3.14 ([#699](https://github.com/learn-ukrainian/machinery/pull/699))
- Allow slow asks and retain interrupted output ([#712](https://github.com/learn-ukrainian/machinery/pull/712))
- Admit an installed release in the checkout's untracked venv, refuse nested work trees ([#718](https://github.com/learn-ukrainian/machinery/pull/718))
- Resolve --python through PATH to the real installation ([#719](https://github.com/learn-ukrainian/machinery/pull/719))
- Preserve prior queue history and disarm unverified heads ([#717](https://github.com/learn-ukrainian/machinery/pull/717))
- List two firing alert rules by name instead of UnrecognizedAlert ([#724](https://github.com/learn-ukrainian/machinery/pull/724))
- Bound every JSON decode in the Claude-seat adapters with json_depth ([#726](https://github.com/learn-ukrainian/machinery/pull/726))
- Serve a never-fetched checkout, 404 a missing artifacts page, quote hook paths ([#730](https://github.com/learn-ukrainian/machinery/pull/730))
- Subscriptions as stacked cards at 640 px and below ([#723](https://github.com/learn-ukrainian/machinery/pull/723))
- Judge panel age and stale from the payload, headers only as fallback ([#727](https://github.com/learn-ukrainian/machinery/pull/727))
- Ship the loopback target inside the installed package ([#725](https://github.com/learn-ukrainian/machinery/pull/725))
- Stop the venv canary expecting zeroconf ([#734](https://github.com/learn-ukrainian/machinery/pull/734))
- Refresh Monitor caches only while someone reads them ([#736](https://github.com/learn-ukrainian/machinery/pull/736))
- Derive launch models from the catalog ([#746](https://github.com/learn-ukrainian/machinery/pull/746))
- Label Monitor HTTP metrics with the full route template ([#750](https://github.com/learn-ukrainian/machinery/pull/750))
- Make the lane's DB note the handoff content authority (#511) ([#754](https://github.com/learn-ukrainian/machinery/pull/754))

### Removed

- Remove the extraction rename map, its mypy respelling and old scripts/* canary paths ([#733](https://github.com/learn-ukrainian/machinery/pull/733))
- Remove superseded deployment helpers ([#738](https://github.com/learn-ukrainian/machinery/pull/738))
- Remove unused research and IPA forwarding shims ([#737](https://github.com/learn-ukrainian/machinery/pull/737))

<a id="v0.1.28"></a>
## [0.1.28] - 2026-11-17

### Added

- Add Gemini 4 Hydrogen to every council and parallel review ([#683](https://github.com/learn-ukrainian/machinery/pull/683))
- Make Gemini 4 Hydrogen the default Gemini work model ([#686](https://github.com/learn-ukrainian/machinery/pull/686))
- Add verify_run for the api, sources, and host areas ([#696](https://github.com/learn-ukrainian/machinery/pull/696))
- Record an X-Verified line and observe it ([#695](https://github.com/learn-ukrainian/machinery/pull/695))

### Changed

- Say when the handoff_note must be written ([#673](https://github.com/learn-ukrainian/machinery/pull/673))
- Class 56 learn-ukrainian files and the review taxonomy as product in the rename map ([#681](https://github.com/learn-ukrainian/machinery/pull/681))
- Stop the cold-start board rescanning the whole task ledger per request ([#691](https://github.com/learn-ukrainian/machinery/pull/691))

### Fixed

- Installed agent shims and push hook run on their venv and reach the real tool ([#674](https://github.com/learn-ukrainian/machinery/pull/674))
- Give the project-state reporter both checkout roots ([#677](https://github.com/learn-ukrainian/machinery/pull/677))
- Anchor the default plane on the shared-state root, never the cwd ([#678](https://github.com/learn-ukrainian/machinery/pull/678))
- Run full PR suite for machinery lock changes ([#679](https://github.com/learn-ukrainian/machinery/pull/679))
- Restore sys.modules and sys.path in sources_product_root ([#684](https://github.com/learn-ukrainian/machinery/pull/684))
- Council is Opus, Sol and Grok; Hydrogen keeps work roles only (supersedes #687) ([#689](https://github.com/learn-ukrainian/machinery/pull/689))
- Keep AST fingerprints identical on Python 3.12 and 3.14 ([#690](https://github.com/learn-ukrainian/machinery/pull/690))
- An unpinned review runs the lane's formal review default ([#692](https://github.com/learn-ukrainian/machinery/pull/692))
- Recover ownership verification after fetch failures ([#688](https://github.com/learn-ukrainian/machinery/pull/688))
- Admit declared external drain recipients (eggbot, dot, mac-agent) ([#693](https://github.com/learn-ukrainian/machinery/pull/693))
- Serve cached metrics and detach slow orient scans ([#702](https://github.com/learn-ukrainian/machinery/pull/702))

### Removed

- Remove unreachable scratch tools and the fleet_repos shim ([#680](https://github.com/learn-ukrainian/machinery/pull/680))
- Retire the unused Dagger pytest replay ([#685](https://github.com/learn-ukrainian/machinery/pull/685))

<a id="v0.1.27"></a>
## [0.1.27] - 2026-11-16

### Added

- Let the tmp sweep use the privileged holder probe ([#663](https://github.com/learn-ukrainian/machinery/pull/663))

### Changed

- When to convene a council, and keep the author-family member ([#662](https://github.com/learn-ukrainian/machinery/pull/662))

### Fixed

- Keep the temp-sweep user unit able to raise privileges ([#664](https://github.com/learn-ukrainian/machinery/pull/664))
- Remove rebuildable scratch after a successful cut ([#666](https://github.com/learn-ukrainian/machinery/pull/666))
- Stop copying hook Python modules into consumer checkouts ([#667](https://github.com/learn-ukrainian/machinery/pull/667))
- Refuse worker settings that would drop a blocking guard ([#668](https://github.com/learn-ukrainian/machinery/pull/668))
- Stop copying render_catalog_tables.py into consumer checkouts ([#669](https://github.com/learn-ukrainian/machinery/pull/669))
- Keep the contract canary's work directory to one tree ([#670](https://github.com/learn-ukrainian/machinery/pull/670))
- Fail Codex policy startup closed ([#672](https://github.com/learn-ukrainian/machinery/pull/672))

<a id="v0.1.26"></a>
## [0.1.26] - 2026-11-16

### Changed

- Name the release hygiene modules in tmp retention ([#656](https://github.com/learn-ukrainian/machinery/pull/656))
- Council-then-discussion order and Grok advice on Ukrainian questions ([#660](https://github.com/learn-ukrainian/machinery/pull/660))

### Fixed

- Settle a stacked worker whose pull request merged onto the default branch ([#654](https://github.com/learn-ukrainian/machinery/pull/654))
- Refuse hand-written Unreleased lines, record 0.1.25 and start 0.1.26 ([#657](https://github.com/learn-ukrainian/machinery/pull/657))
- Skip dispatcher sidecars in task-record scans ([#658](https://github.com/learn-ukrainian/machinery/pull/658))
- Read task records with the shared reader in the tmp sweep ([#659](https://github.com/learn-ukrainian/machinery/pull/659))
- Prove the read-only bind when every tracked primary file is read-only ([#661](https://github.com/learn-ukrainian/machinery/pull/661))

<a id="v0.1.25"></a>
## [0.1.25] - 2026-11-16

### Changed

- Check the PR head's wheel against a pinned product revision in CI Gate ([#647](https://github.com/learn-ukrainian/machinery/pull/647))

### Fixed

- Collect consumer tests with the candidate as the project interpreter ([#648](https://github.com/learn-ukrainian/machinery/pull/648))
- Require the pytest shards on a PR that changes pytest infrastructure ([#651](https://github.com/learn-ukrainian/machinery/pull/651))
- Run Claude Python guards under the resolved project interpreter ([#652](https://github.com/learn-ukrainian/machinery/pull/652))
- Fail closed on unrecognized requirement lines and bind lu-machinery to the checked wheel ([#653](https://github.com/learn-ukrainian/machinery/pull/653))

<a id="v0.1.24"></a>
## [0.1.24] - 2026-11-16

### Added

- Cut, publish and adopt a release with one command ([#631](https://github.com/learn-ukrainian/machinery/pull/631))

### Fixed

- Stamp a caller-supplied X-Agent trailer on release commits ([#634](https://github.com/learn-ukrainian/machinery/pull/634))
- Run shared lu_machinery commands as modules ([#637](https://github.com/learn-ukrainian/machinery/pull/637))
- An unreadable stranger no longer voids the fallback settlement stop ([#632](https://github.com/learn-ukrainian/machinery/pull/632))
- Name the Sources transport on Codex workspace-write ([#640](https://github.com/learn-ukrainian/machinery/pull/640))
- Name the model-stats store without a transcript filename ([#641](https://github.com/learn-ukrainian/machinery/pull/641))
- Admit the cut's Node prefix under a 0002 umask and alert from the primary (#642) ([#643](https://github.com/learn-ukrainian/machinery/pull/643))
- Release everything since the last full release after a withdrawn pre-release ([#645](https://github.com/learn-ukrainian/machinery/pull/645))
- Model-stats counts parsed reviews of record and splits author from reviewer (#581) ([#646](https://github.com/learn-ukrainian/machinery/pull/646))

### Removed

- Remove the retired write-worker boundary ([#629](https://github.com/learn-ukrainian/machinery/pull/629))

<a id="v0.1.23"></a>
## [0.1.23] - 2026-11-16 [YANKED]

Withdrawn: release acceptance failed at consumer test collection.

### Added

- Cut, publish and adopt a release with one command ([#631](https://github.com/learn-ukrainian/machinery/pull/631))

### Fixed

- Stamp a caller-supplied X-Agent trailer on release commits ([#634](https://github.com/learn-ukrainian/machinery/pull/634))
- Run shared lu_machinery commands as modules ([#637](https://github.com/learn-ukrainian/machinery/pull/637))
- An unreadable stranger no longer voids the fallback settlement stop ([#632](https://github.com/learn-ukrainian/machinery/pull/632))
- Name the Sources transport on Codex workspace-write ([#640](https://github.com/learn-ukrainian/machinery/pull/640))
- Name the model-stats store without a transcript filename ([#641](https://github.com/learn-ukrainian/machinery/pull/641))
- Admit the cut's Node prefix under a 0002 umask and alert from the primary (#642) ([#643](https://github.com/learn-ukrainian/machinery/pull/643))

### Removed

- Remove the retired write-worker boundary ([#629](https://github.com/learn-ukrainian/machinery/pull/629))

<a id="v0.1.22"></a>
## [0.1.22] - 2026-11-16

### Added

- The review-contract canary builds and checks the exact release candidate across all four required reviewer routes, retaining its candidate environment when settlement is unknown. ([#603](https://github.com/learn-ukrainian/machinery/pull/603))
- Monitor UI: the Model statistics page shows tasks, landed pull requests, wall time, tokens, outcomes, review verdicts and weekly-allowance cost by model and effort. Sanitised task summaries survive task-record retention; missing measurements stay unknown. ([#616](https://github.com/learn-ukrainian/machinery/pull/616), [#625](https://github.com/learn-ukrainian/machinery/pull/625))

### Changed

- Write workers now run with their normal login, network, git and gh in their dispatch worktree, while read-only reviews keep their sandbox. Owned-path checks, Git hooks, independent review and the merge queue still apply. ([#619](https://github.com/learn-ukrainian/machinery/pull/619))
- Releases run manually every twelve hours at 06:00 and 18:00 UTC when main has changed and its CI Gate is green; urgent hotfixes ship immediately. Review-contract canaries run once per release cut instead of blocking each PR. ([#621](https://github.com/learn-ukrainian/machinery/pull/621))
- Release acceptance collects consumer tests against the candidate before publishing, and the release tags the release PR's merge commit after checking the changelog against that exact range. ([#613](https://github.com/learn-ukrainian/machinery/pull/613))
- The four review-contract canary routes run concurrently, keeping their individual deadlines and waiting for every route to settle before cleanup. ([#624](https://github.com/learn-ukrainian/machinery/pull/624))
- Review rounds, including the first, run the recorder’s `budget-check` before dispatch and stop when it refuses. The write-boundary queue-check, closeout and budget-relay instructions added during this release were superseded by the removal of the write boundary for write workers. ([#612](https://github.com/learn-ukrainian/machinery/pull/612), [#618](https://github.com/learn-ukrainian/machinery/pull/618))

### Fixed

- Dispatch admission waits up to 75 seconds for Monitor headroom readings during a restart before refusing, instead of stopping after 30 seconds. ([#611](https://github.com/learn-ukrainian/machinery/pull/611))
- Read-only Cursor reviews can use the shell inside their sandbox and retain a private writable login profile so startup succeeds. ([#615](https://github.com/learn-ukrainian/machinery/pull/615))
- Monitor UI: recent successful usage readings stay fresh when a balance key is missing; routing readings no longer become stale solely because their refresh timer expired or the task set changed. Failed probes and readings past their age limit remain stale. ([#617](https://github.com/learn-ukrainian/machinery/pull/617))
- The sandbox broker wakes its accept loop during cleanup instead of waiting five seconds, and serves connections concurrently. Read-only reviews retain this broker after the write boundary is removed for write workers. ([#608](https://github.com/learn-ukrainian/machinery/pull/608), [#614](https://github.com/learn-ukrainian/machinery/pull/614))
- Review budgets count runs for the current pull request when several pull requests share a branch, while still counting unattributed runs on that branch. ([#627](https://github.com/learn-ukrainian/machinery/pull/627))
- The 0.1.21 changelog now records the removal of the unused liveness probe. ([#610](https://github.com/learn-ukrainian/machinery/pull/610))

### Removed

- Three unused helpers are removed: the Codex cost meter, AGY failure tally and worktree brief writer. ([#607](https://github.com/learn-ukrainian/machinery/pull/607))

<a id="v0.1.21"></a>
## [0.1.21] - 2026-11-15

### Added

- Gemini 4 Hydrogen is an AGY work route at the low, medium, high and xhigh thinking levels, with work roles only (no review, advisory or Ukrainian review role). The native AGY adapter also accepts the Gemini 4 Carbon selectors that dispatch already admitted. ([#588](https://github.com/learn-ukrainian/machinery/pull/588))
- Dispatch with `--task-card` refuses to start while a dependency listed on the card is still open or unreadable (`--allow-open-dependency` admits one named entry), and reports owned paths that overlap another live write task in the same repository (`--refuse-on-overlap` turns that into a refusal). ([#593](https://github.com/learn-ukrainian/machinery/pull/593))

### Changed

- Fleet Comms creates deliveries only for recipients that something reads. Messages, subscriptions and channels addressed to an unknown name or a settled task are refused with the cause, mail to a task that has settled expires with its cause instead of becoming a dead letter a week later, and the metrics collector counts dead letters by cause over 24 hours and 7 days. ([#595](https://github.com/learn-ukrainian/machinery/pull/595))
- The context rollover hooks take usage from the status line's live figure, then the latest real model turn in the transcript, and never estimate it from the transcript's size. When usage is unknown no rollover tier fires and no handoff is requested. Code Mode's synthetic zero-usage entries are skipped. ([#600](https://github.com/learn-ukrainian/machinery/pull/600), [#597](https://github.com/learn-ukrainian/machinery/pull/597))
- The write-boundary canary uses the consumer's Python and runtime lock, and the dispatch receipt records a Sources server that exits during startup, with its exit code and a redacted first error line. ([#571](https://github.com/learn-ukrainian/machinery/pull/571))

### Fixed

- Write workers inside the write boundary can read their PR, checks and CI runs with `gh`, run the publisher's reads and the review budget check, and wait for their review and read its result. ([#598](https://github.com/learn-ukrainian/machinery/pull/598))
- Write workers in a registered private repository can push through the write boundary. The host push scan uses the same Git binary, environment and options as the push, and a destination rewritten by Git URL configuration is scanned as public. ([#590](https://github.com/learn-ukrainian/machinery/pull/590))
- The Monitor API no longer rereads unchanged malformed or foreign task files on every refresh, and its task snapshot no longer delays other API routes at startup. A task file that cannot be read no longer publishes an under-counted routing budget. ([#599](https://github.com/learn-ukrainian/machinery/pull/599), [#604](https://github.com/learn-ukrainian/machinery/pull/604))
- After approval, one clean merge of the base branch that only regenerates the rename-map hash no longer uses up the review budget. Other merges and real conflict resolutions are still charged. ([#602](https://github.com/learn-ukrainian/machinery/pull/602))
- AGY runs on Gemini 4 Hydrogen and Carbon check the provider's reported model identity, as Argon runs already did, so a missing or substituted model is refused instead of passing unattested. ([#601](https://github.com/learn-ukrainian/machinery/pull/601))

### Removed

- The unused sealed review snapshot engine is removed. AGY plain asks run the same as before, and AGY reviews stay refused. ([#582](https://github.com/learn-ukrainian/machinery/pull/582))
- Seven unused one-shot tools are removed: the budget screen, delivery baseline, coverage report, agent pitfall census, goal-driver size cap, HTML migration tool and GUI session lease. ([#580](https://github.com/learn-ukrainian/machinery/pull/580))
- The Grok session canary runbook and protocol no longer describe a production rollover step. ([#596](https://github.com/learn-ukrainian/machinery/pull/596))
- The unused liveness probe, which nothing called, is removed. ([#605](https://github.com/learn-ukrainian/machinery/pull/605))

<a id="v0.1.20"></a>
## [0.1.20] - 2026-11-15

### Changed

- Muse workers are restricted to read-only tasks, and product-owned configuration and forwarding entries stay under product control during migration to the installed release. ([#558](https://github.com/learn-ukrainian/machinery/pull/558), [#555](https://github.com/learn-ukrainian/machinery/pull/555))

### Fixed

- Failed pushes from write workers now record a redacted git error line in the task receipt instead of only the failing git step. ([#572](https://github.com/learn-ukrainian/machinery/pull/572))
- Write workers inside the boundary can run governed tests, continue their assigned PR and receive and acknowledge their Fleet inbox deliveries. ([#560](https://github.com/learn-ukrainian/machinery/pull/560))
- Dispatcher settlement runs merged-PR closeout after removing the worker's worktree and reports closeout failures. ([#548](https://github.com/learn-ukrainian/machinery/pull/548))
- Agent deployment preserves shared Codex memory when a product overlay is absent, accepts the approved configured-primary hook commands and applies prompt lint rules only to their intended files. ([#556](https://github.com/learn-ukrainian/machinery/pull/556))
- Hook installation checks work from the installed release in enrolled product checkouts, and the Monitor API service template loads product configuration through the installed machinery resources. ([#555](https://github.com/learn-ukrainian/machinery/pull/555))
- The pre-push gate accepts verified deployed agent outputs without requiring workers to delete their session files; verification reads deployment inputs from the outgoing commit's objects. ([#567](https://github.com/learn-ukrainian/machinery/pull/567))

### Removed

- Retired launchers and the Gemini CLI deployment target are removed; deployment retires previously owned Gemini CLI copies while preserving unowned files. ([#558](https://github.com/learn-ukrainian/machinery/pull/558))
- Runbooks and component listings no longer direct operators to retired launcher names. ([#563](https://github.com/learn-ukrainian/machinery/pull/563), [#564](https://github.com/learn-ukrainian/machinery/pull/564))

<a id="v0.1.19"></a>
## [0.1.19] - 2026-11-14

### Changed

- Release acceptance requires a five-route write-boundary canary (claude, codex, cursor, agy, opencode) whenever the release contains a change to worker-sandbox behavior. The write-boundary runbook holds the recipe, the checks and the evidence record. ([#547](https://github.com/learn-ukrainian/machinery/pull/547))
- Inside the write boundary, the commit-message scan defers to the broker's host push scan, which still scans every pushed commit. Outside the boundary the scan is unchanged. ([#546](https://github.com/learn-ukrainian/machinery/pull/546))

### Fixed

- Write workers on the AGY, Cursor and OpenCode routes can call the read-only Sources dictionary tools inside the write boundary, as Claude and Codex workers already could. Read-only review dispatch is unchanged. ([#543](https://github.com/learn-ukrainian/machinery/pull/543))
- Monitor UI: the machinery page header shows the installed release for every viewer, including viewers behind the UI gateway, without calling `/api/health`. The Subscriptions "Banked resets" column reads "not reported" instead of "unknown" when a pool does not report it. ([#542](https://github.com/learn-ukrainian/machinery/pull/542))

### Removed

- The review-loop skill and the model-assignment rules no longer mention Muse as a second reader. ([#546](https://github.com/learn-ukrainian/machinery/pull/546))

<a id="v0.1.18"></a>
## [0.1.18] - 2026-11-14

### Added

- Monitor UI: the machinery page names the installed lu-machinery release and links it to this changelog. ([#533](https://github.com/learn-ukrainian/machinery/pull/533))

### Changed

- CodeQL triage rows 8 and 9 name the open alert locations, and no longer say stale merge-queue instances block dismissal. ([#534](https://github.com/learn-ukrainian/machinery/pull/534), [#537](https://github.com/learn-ukrainian/machinery/pull/537))

### Fixed

- A dispatcher that dies while creating a worktree keeps attribution on a tree that survives and does not leave an unattributed tree behind. ([#532](https://github.com/learn-ukrainian/machinery/pull/532))
- Monitor UI: the Subscriptions heading stays stale, and keeps its age, when one account has no reading. The panel is unavailable only when no account has a reading. ([#535](https://github.com/learn-ukrainian/machinery/pull/535))
- A contained write worker can commit a path it owns. The boundary shows that task's ownership, read-only, and still hides the task store. ([#536](https://github.com/learn-ukrainian/machinery/pull/536))
- Monitor UI: the Pull requests heading stays stale, and keeps its age, when one repository fails to load. The panel is unavailable only when nothing loaded. ([#537](https://github.com/learn-ukrainian/machinery/pull/537))
- A contained commit runs the product pre-commit checks. Removing the ownership view tolerates the boundary directory already being gone. ([#538](https://github.com/learn-ukrainian/machinery/pull/538))

### Removed

- Monitor UI and the usage command: Muse is gone from the usage view, the Monitor API and the machinery home page, so a missing Muse reading no longer marks Subscriptions stale. ([#539](https://github.com/learn-ukrainian/machinery/pull/539))

<a id="v0.1.17"></a>
## [0.1.17] - 2026-11-14

### Added

- Monitor UI: the machinery page has a Milestones and progress panel showing fleet milestone progress. ([#483](https://github.com/learn-ukrainian/machinery/pull/483))
- Claude workers reach the Sources dictionaries through a relay across the write boundary. ([#492](https://github.com/learn-ukrainian/machinery/pull/492))
- Codex workers get their own isolated configuration and also reach Sources through the relay. ([#495](https://github.com/learn-ukrainian/machinery/pull/495))
- The publisher gains two closed verbs for approved cleanups: delete a stale merge-queue code-scanning analysis, and delete one named branch with every safety check. ([#496](https://github.com/learn-ukrainian/machinery/pull/496))
- An ownerless open PR past its grace period is given a decision owner automatically, and services a task starts are stopped when the task settles. ([#494](https://github.com/learn-ukrainian/machinery/pull/494))

### Changed

- Contained workers no longer see other accounts' logins or private host state. ([#528](https://github.com/learn-ukrainian/machinery/pull/528))
- The write boundary trusts the namespaced root copy tool and keeps task scratch inside the boundary. ([#504](https://github.com/learn-ukrainian/machinery/pull/504))
- CodeQL no longer analyses temporary merge-queue branches. ([#485](https://github.com/learn-ukrainian/machinery/pull/485))
- Review docs state the charged-round budget, the security-path risk floor, how review disputes work and when Grok is eligible. ([#527](https://github.com/learn-ukrainian/machinery/pull/527), [#529](https://github.com/learn-ukrainian/machinery/pull/529))
- The deferred-test census and the CodeQL alert triage were brought up to date. ([#482](https://github.com/learn-ukrainian/machinery/pull/482), [#499](https://github.com/learn-ukrainian/machinery/pull/499))

### Fixed

- Monitor UI: every dashboard panel shows how old its data is, marks stale readings, and refreshes stale panels. ([#484](https://github.com/learn-ukrainian/machinery/pull/484))
- A read-only task that ends without a final report settles as `no_deliverable` instead of hanging. ([#498](https://github.com/learn-ukrainian/machinery/pull/498))
- The dispatcher reads its packaged review schema from the installed release. ([#493](https://github.com/learn-ukrainian/machinery/pull/493))
- The dispatch admission hold names the worktree before creating it, so a crash leaves an attributable hold. ([#481](https://github.com/learn-ukrainian/machinery/pull/481))
- The publisher reads Dependabot alerts from the installed release. ([#480](https://github.com/learn-ukrainian/machinery/pull/480))

### Security

- Pushes through the Git shim are scanned exactly once, with hardened Git reads. ([#497](https://github.com/learn-ukrainian/machinery/pull/497))

<a id="v0.1.16"></a>
## [0.1.16] - 2026-11-14

### Added

- The publisher can dismiss a code-scanning alert, interactively and only after review. ([#473](https://github.com/learn-ukrainian/machinery/pull/473))

### Changed

- Read-only dispatches no longer hold GitHub publication authority. ([#472](https://github.com/learn-ukrainian/machinery/pull/472))
- Read-only Claude workers run in one shell boundary; the dead per-shell Claude boundary is removed. ([#475](https://github.com/learn-ukrainian/machinery/pull/475), [#477](https://github.com/learn-ukrainian/machinery/pull/477))
- The CodeQL false-positive triage was refreshed. ([#476](https://github.com/learn-ukrainian/machinery/pull/476))

### Fixed

- The write-boundary self-check probes its read-only bind with a writable tracked file, so it reports the real state. ([#478](https://github.com/learn-ukrainian/machinery/pull/478))
- Six small leftovers from the machinery census are closed (AGY scratch guard, Stop-hook root, affected-test selection and others). ([#470](https://github.com/learn-ukrainian/machinery/pull/470))

### Security

- Raw account-probe errors are no longer written to logs. ([#474](https://github.com/learn-ukrainian/machinery/pull/474))

<a id="v0.1.15"></a>
## [0.1.15] - 2026-11-14

### Added

- CI runs CodeQL code scanning and a blocking dependency audit. ([#459](https://github.com/learn-ukrainian/machinery/pull/459))

### Changed

- Monitor UI: Claude usage has one polling owner, so the subscriptions panel stops double-polling. ([#466](https://github.com/learn-ukrainian/machinery/pull/466))
- The catalog explains direct Gemma use without changing fleet routing. ([#456](https://github.com/learn-ukrainian/machinery/pull/456))

### Fixed

- Write workers keep their configured hook paths. ([#463](https://github.com/learn-ukrainian/machinery/pull/463))
- A takeover's publish branch now satisfies worktree readiness. ([#465](https://github.com/learn-ukrainian/machinery/pull/465))
- A saved review response with Windows line endings reads back identically. ([#464](https://github.com/learn-ukrainian/machinery/pull/464))
- The publisher names the error behind a review seat it cannot verify. ([#462](https://github.com/learn-ukrainian/machinery/pull/462))
- Claude Code 2.1.325 works: its console profile flag and new auth-status keys are admitted, and unknown keys are reported by name. ([#457](https://github.com/learn-ukrainian/machinery/pull/457), [#461](https://github.com/learn-ukrainian/machinery/pull/461))
- Fleet Comms records stale-delivery cleanups as `expired_by_cleanup`, not as failures. ([#458](https://github.com/learn-ukrainian/machinery/pull/458))
- The SQLite hygiene scan also reports calls to subclasses of `sqlite3.Connection`. ([#467](https://github.com/learn-ukrainian/machinery/pull/467))

### Security

- Provider error text and session read failures are hidden from public responses. ([#471](https://github.com/learn-ukrainian/machinery/pull/471))
- CodeQL leak findings are fixed and every baseline alert is triaged. ([#468](https://github.com/learn-ukrainian/machinery/pull/468))
- Host Git publication is hardened on the corrected auth base. ([#460](https://github.com/learn-ukrainian/machinery/pull/460))

<a id="v0.1.14"></a>
## [0.1.14] - 2026-11-13

### Added

- Write workers publish to GitHub only through the publish broker, and skill publish commands reach the broker from inside the write boundary. ([#435](https://github.com/learn-ukrainian/machinery/pull/435), [#445](https://github.com/learn-ukrainian/machinery/pull/445))
- Four behaviours from the product's machinery copy are ported for cutover slice 1, including the `ruleset-merge-queue` publisher verb. ([#450](https://github.com/learn-ukrainian/machinery/pull/450))

### Changed

- The bundled catalog and config match the product's routing decisions. ([#452](https://github.com/learn-ukrainian/machinery/pull/452))
- The product CI gate requires the release assets to be hydrated. ([#453](https://github.com/learn-ukrainian/machinery/pull/453))
- Nine scoped v0.3.0 gate rows are corrected. ([#437](https://github.com/learn-ukrainian/machinery/pull/437))

### Fixed

- A driver's Ctrl-C in the terminal reaches the provider exactly once. ([#449](https://github.com/learn-ukrainian/machinery/pull/449))
- The dispatcher stops hourly cache walks after a settlement finds nothing. ([#447](https://github.com/learn-ukrainian/machinery/pull/447))
- Guards let literal message heredocs through text readers. ([#451](https://github.com/learn-ukrainian/machinery/pull/451))
- Same-version CPython 3.14 wheels are accepted. ([#444](https://github.com/learn-ukrainian/machinery/pull/444))
- Native CI setup waits for dpkg locks instead of failing. ([#442](https://github.com/learn-ukrainian/machinery/pull/442))
- Path refusals and parallel lint behave the same on every supported Python. ([#438](https://github.com/learn-ukrainian/machinery/pull/438))

### Security

- opentelemetry-api is bumped to 1.45.2. ([#441](https://github.com/learn-ukrainian/machinery/pull/441))

<a id="v0.1.13"></a>
## [0.1.13] - 2026-11-13

### Added

- Every write worker runs inside an OS write boundary. ([#424](https://github.com/learn-ukrainian/machinery/pull/424))

### Changed

- Unrecoverable unfinished task records are settled, with a report of what was kept or closed. ([#429](https://github.com/learn-ukrainian/machinery/pull/429))
- Fleet Comms removes stale subscribers and warns about recent delivery failures. ([#426](https://github.com/learn-ukrainian/machinery/pull/426))
- Product scripts reuse machinery's temp baselines. ([#428](https://github.com/learn-ukrainian/machinery/pull/428))

### Fixed

- Monitor UI: routing and the machinery page read one run-out-before-reset verdict per subscription pool, so a pool that runs out before reset is never shown as cool. ([#427](https://github.com/learn-ukrainian/machinery/pull/427))
- Drivers can start without `TMPDIR` set. ([#432](https://github.com/learn-ukrainian/machinery/pull/432))
- Abandoned task records are settled without removing their Git refs. ([#431](https://github.com/learn-ukrainian/machinery/pull/431))
- The shared GitHub cache survives SQLite lock timeouts. ([#430](https://github.com/learn-ukrainian/machinery/pull/430))

<a id="v0.1.12"></a>
## [0.1.12] - 2026-11-13

### Changed

- The nightly data-tier check runs read-only on the host's data in place. ([#422](https://github.com/learn-ukrainian/machinery/pull/422))

### Fixed

- Monitor UI: unavailable panels are calm and the run-out count is honest. ([#414](https://github.com/learn-ukrainian/machinery/pull/414))
- Monitor UI: alerts show the names our own rules define. ([#415](https://github.com/learn-ukrainian/machinery/pull/415))
- Cleanup leaves no cache residue when the parent directory is read-only. ([#421](https://github.com/learn-ukrainian/machinery/pull/421))
- Hooks carry the merged consumer bootstrap contract. ([#417](https://github.com/learn-ukrainian/machinery/pull/417))

### Security

- Monitor UI: panels withhold identifiers from untrusted sources. ([#413](https://github.com/learn-ukrainian/machinery/pull/413))
- Review verdicts on security-sensitive changes withhold their findings from public text. ([#418](https://github.com/learn-ukrainian/machinery/pull/418))
- hono is bumped to 4.13.18. ([#419](https://github.com/learn-ukrainian/machinery/pull/419))

<a id="v0.1.11"></a>
## [0.1.11] - 2026-11-13

### Changed

- Cursor ACP defaults to the allowlisted Grok pin and records the model id it actually ran; the Cursor ACP Grok split is documented. ([#401](https://github.com/learn-ukrainian/machinery/pull/401), [#404](https://github.com/learn-ukrainian/machinery/pull/404), [#407](https://github.com/learn-ukrainian/machinery/pull/407))

### Removed

- The second-review seat, the `carbon-debt` label and the release gate that waited on it: one exact-head cross-family review lands a change. The 06:00 UTC release-train runbook is added. ([#396](https://github.com/learn-ukrainian/machinery/pull/396))
- Dead sample attribution and a stale rename-map row. ([#408](https://github.com/learn-ukrainian/machinery/pull/408))

### Fixed

- Routing admits Claude account a on its fresh host lane meter instead of refusing it. ([#405](https://github.com/learn-ukrainian/machinery/pull/405))
- Orphaned `needs_finalize` task records are settled again, so the machinery page stops counting them as unfinished. ([#399](https://github.com/learn-ukrainian/machinery/pull/399))
- The nightly data-tier checkout no longer aborts, and undelivered messages without a deadline expire. ([#402](https://github.com/learn-ukrainian/machinery/pull/402))
- The primary-write guard is bound to the configured authority. ([#400](https://github.com/learn-ukrainian/machinery/pull/400))

<a id="v0.1.10"></a>
## [0.1.10] - 2026-11-13

### Added

- Monitor UI: the machinery home page at `/machinery` shows fleet status, subscriptions, usage, resets, sign-ins, pull requests, alerts and Fleet Comms. ([#357](https://github.com/learn-ukrainian/machinery/pull/357), [#377](https://github.com/learn-ukrainian/machinery/pull/377))
- Monitor UI: a per-account subscriptions view, with its API route and console command; AGY usage comes from the usage cache and CodexBar 0.84 is supported. ([#368](https://github.com/learn-ukrainian/machinery/pull/368), [#370](https://github.com/learn-ukrainian/machinery/pull/370))
- ukrainian-llm-eval joins the fleet repository allowlist. ([#344](https://github.com/learn-ukrainian/machinery/pull/344))

### Changed

- Grok coding and explicit Cursor reviews are restored. ([#390](https://github.com/learn-ukrainian/machinery/pull/390))
- Carbon became the binding second reviewer of high-tier and security PRs, with an ordered second-reviewer list; missing machinery Carbon reviews could be deferred to the release (all removed again in 0.1.11). ([#343](https://github.com/learn-ukrainian/machinery/pull/343), [#352](https://github.com/learn-ukrainian/machinery/pull/352), [#365](https://github.com/learn-ukrainian/machinery/pull/365), [#382](https://github.com/learn-ukrainian/machinery/pull/382))
- Muse is retired from executable review routes and confined to the task sandbox. ([#323](https://github.com/learn-ukrainian/machinery/pull/323), [#384](https://github.com/learn-ukrainian/machinery/pull/384))
- Monitor API snapshots refresh in the background and cancel safely. ([#353](https://github.com/learn-ukrainian/machinery/pull/353))
- The publisher uses a plain squash merge on repositories without a merge queue. ([#325](https://github.com/learn-ukrainian/machinery/pull/325))
- Launchers, rules and the CTO skill text follow the product's newer versions. ([#324](https://github.com/learn-ukrainian/machinery/pull/324), [#326](https://github.com/learn-ukrainian/machinery/pull/326), [#328](https://github.com/learn-ukrainian/machinery/pull/328))
- CI falls back to HTTPS Ubuntu mirrors when the runner mirror fails. ([#334](https://github.com/learn-ukrainian/machinery/pull/334))

### Removed

- The dead fleet board, ACPX shadow routes and stale dashboard shims from the Monitor API. ([#355](https://github.com/learn-ukrainian/machinery/pull/355), [#383](https://github.com/learn-ukrainian/machinery/pull/383))
- The unsupported native `claude-audit-hook` mode. ([#378](https://github.com/learn-ukrainian/machinery/pull/378))
- An unused hook timing interpreter wrapper. ([#346](https://github.com/learn-ukrainian/machinery/pull/346))

### Fixed

- Monitor UI: panel failures are calm and honest, signed-out and unavailable readings are reported as such, and panels show only vetted values. ([#389](https://github.com/learn-ukrainian/machinery/pull/389), [#391](https://github.com/learn-ukrainian/machinery/pull/391), [#394](https://github.com/learn-ukrainian/machinery/pull/394))
- Monitor UI: account and dashboard observations keep their boundaries, mixed named and unnamed accounts are shown when ownership is proven, and product snapshots build without a `dashboards/` directory. ([#362](https://github.com/learn-ukrainian/machinery/pull/362), [#380](https://github.com/learn-ukrainian/machinery/pull/380), [#381](https://github.com/learn-ukrainian/machinery/pull/381))
- A failed schema-bound reply is judged by its structured output. ([#397](https://github.com/learn-ukrainian/machinery/pull/397))
- The dispatcher credits verified merged delivery, checks every commit in a merged-PR rescue, keeps incomplete runs and takeover ownership, and never settles an unfinished AGY run. ([#356](https://github.com/learn-ukrainian/machinery/pull/356), [#366](https://github.com/learn-ukrainian/machinery/pull/366), [#386](https://github.com/learn-ukrainian/machinery/pull/386))
- Review budgets skip unavailable historical anchors, and second-review separation follows canonical task identity. ([#385](https://github.com/learn-ukrainian/machinery/pull/385), [#388](https://github.com/learn-ukrainian/machinery/pull/388), [#393](https://github.com/learn-ukrainian/machinery/pull/393))
- The installed merge-queue keeper sees product review-contract changes. ([#314](https://github.com/learn-ukrainian/machinery/pull/314))
- Agent deploy inventories `.agents` for every provider that reads it, ignores runtime siblings, and denies config drift and cross-type collisions. ([#332](https://github.com/learn-ukrainian/machinery/pull/332), [#337](https://github.com/learn-ukrainian/machinery/pull/337), [#360](https://github.com/learn-ukrainian/machinery/pull/360))
- SessionStart checks deploy drift with the installed deployer, and fleet rule files resolve from the release inventory. ([#330](https://github.com/learn-ukrainian/machinery/pull/330), [#335](https://github.com/learn-ukrainian/machinery/pull/335))
- The hook interpreter comes only from the configured primary, and a bad `.git` under a configured product is refused. ([#345](https://github.com/learn-ukrainian/machinery/pull/345), [#349](https://github.com/learn-ukrainian/machinery/pull/349))
- Hygiene scans use the scanned checkout's own manifest and SQLite authority, and the SQLite allowlist matches the product. ([#338](https://github.com/learn-ukrainian/machinery/pull/338), [#361](https://github.com/learn-ukrainian/machinery/pull/361), [#363](https://github.com/learn-ukrainian/machinery/pull/363))
- Installed CI scripts start Postgres from a product checkout, and lock-only updates select machinery consumers. ([#325](https://github.com/learn-ukrainian/machinery/pull/325), [#350](https://github.com/learn-ukrainian/machinery/pull/350))
- The dispatcher refuses an unusable configured primary with its typed exit, and canaries attest a sealed standalone checkout. ([#336](https://github.com/learn-ukrainian/machinery/pull/336), [#341](https://github.com/learn-ukrainian/machinery/pull/341), [#354](https://github.com/learn-ukrainian/machinery/pull/354))
- The shard helper runs isolated, merge subjects are checked as GitHub publishes them, and every `gh` call gets its own working directory. ([#364](https://github.com/learn-ukrainian/machinery/pull/364))
- Publisher runs keep merge text and runner isolation. ([#358](https://github.com/learn-ukrainian/machinery/pull/358))

### Security

- Provider diagnostics are kept out of public Monitor responses. ([#387](https://github.com/learn-ukrainian/machinery/pull/387))
- Unscanned non-queue squash merges are refused. ([#339](https://github.com/learn-ukrainian/machinery/pull/339))
- Off-review AGY callers stay inside the read-only boundary, planted interpreters are refused, and deploy-usage and Gemini effort gaps in the launchers are closed. ([#340](https://github.com/learn-ukrainian/machinery/pull/340), [#342](https://github.com/learn-ukrainian/machinery/pull/342), [#367](https://github.com/learn-ukrainian/machinery/pull/367))
- The shell no-print guard, AGY read-only mode and Codex review Sources isolation work from the installed release. ([#333](https://github.com/learn-ukrainian/machinery/pull/333))

<a id="v0.1.9"></a>
## [0.1.9] - 2026-11-11

### Added

- The merge-queue review gate is ported from the product. ([#321](https://github.com/learn-ukrainian/machinery/pull/321))

### Changed

- Grok is retired as an author, driver and review seat. ([#316](https://github.com/learn-ukrainian/machinery/pull/316))
- The CTO skill searches for operator answers outside Fleet Comms each cycle, and operator mail only while a notification is unanswered. ([#318](https://github.com/learn-ukrainian/machinery/pull/318), [#319](https://github.com/learn-ukrainian/machinery/pull/319))

### Security

- The worker-env guard refuses both `session_supervisor` spellings. ([#320](https://github.com/learn-ukrainian/machinery/pull/320))

<a id="v0.1.8"></a>
## [0.1.8] - 2026-11-11

### Fixed

- Installed hook entries use the shared root rule. ([#315](https://github.com/learn-ukrainian/machinery/pull/315))

### Security

- Guards refuse executable heredocs and catch `coproc` writes. ([#313](https://github.com/learn-ukrainian/machinery/pull/313))

<a id="v0.1.7"></a>
## [0.1.7] - 2026-11-11

### Changed

- AGY work routes to Gemini 4 Carbon medium, and a review dispatch without a review role is refused. ([#303](https://github.com/learn-ukrainian/machinery/pull/303))
- Each pytest session gets one temp root, removed even when the run is killed. ([#297](https://github.com/learn-ukrainian/machinery/pull/297))
- At settlement the dispatcher removes re-creatable caches and read-only cache trees from a task's output. ([#296](https://github.com/learn-ukrainian/machinery/pull/296), [#298](https://github.com/learn-ukrainian/machinery/pull/298))
- PR CI selects only manifest `[run]` test files. ([#294](https://github.com/learn-ukrainian/machinery/pull/294))

### Fixed

- One hook rule resolves the product, state and interpreter, and the installed launcher hands its roots to every child. ([#301](https://github.com/learn-ukrainian/machinery/pull/301), [#305](https://github.com/learn-ukrainian/machinery/pull/305), [#308](https://github.com/learn-ukrainian/machinery/pull/308))
- Three guard false alarms on harmless calls are gone. ([#302](https://github.com/learn-ukrainian/machinery/pull/302))
- Human-started Claude turns may ask questions again. ([#310](https://github.com/learn-ukrainian/machinery/pull/310))
- Installed units and dispatch commands run. ([#299](https://github.com/learn-ukrainian/machinery/pull/299))
- Review attempts keep bounded egress evidence. ([#311](https://github.com/learn-ukrainian/machinery/pull/311))

### Security

- The installed guard blocks AGY writes to the primary checkout. ([#309](https://github.com/learn-ukrainian/machinery/pull/309))
- Guards refuse wrapper options they cannot classify, and the tar and heredoc exemptions are narrower. ([#300](https://github.com/learn-ukrainian/machinery/pull/300), [#306](https://github.com/learn-ukrainian/machinery/pull/306))
- The sandbox ports the product's public-HTTPS and Codex changes. ([#307](https://github.com/learn-ukrainian/machinery/pull/307))

<a id="v0.1.6"></a>
## [0.1.6] - 2026-11-10

### Fixed

- An empty `.git` is refused as the configured primary checkout. ([#287](https://github.com/learn-ukrainian/machinery/pull/287))

### Security

- Hooks refuse every publisher entry form under both module names. ([#288](https://github.com/learn-ukrainian/machinery/pull/288))

<a id="v0.1.5"></a>
## [0.1.5] - 2026-11-10

### Changed

- The Monitor API snapshots only product code and serves machinery from the installed release. ([#278](https://github.com/learn-ukrainian/machinery/pull/278))
- The SQLite allowlist runbook example names the product root. ([#282](https://github.com/learn-ukrainian/machinery/pull/282))

### Fixed

- The publisher scans supplied merge text first and proves the queue entry; the keeper reports an armed PR as unmet. ([#281](https://github.com/learn-ukrainian/machinery/pull/281))
- The npm shims no longer call each other in a loop. ([#280](https://github.com/learn-ukrainian/machinery/pull/280))
- CI census data and catalogue owner registries are read from the selected product checkout. ([#279](https://github.com/learn-ukrainian/machinery/pull/279), [#285](https://github.com/learn-ukrainian/machinery/pull/285))

<a id="v0.1.4"></a>
## [0.1.4] - 2026-11-10

### Added

- pre-commit ships with lu-machinery. ([#273](https://github.com/learn-ukrainian/machinery/pull/273))

### Fixed

- Routing admits Muse when its weekly allowance is healthy. ([#275](https://github.com/learn-ukrainian/machinery/pull/275))
- Installed shells configure product roots for consumers that predate E1. ([#276](https://github.com/learn-ukrainian/machinery/pull/276))
- The launchd API child is bound to the served product tree. ([#271](https://github.com/learn-ukrainian/machinery/pull/271))
- Hooks refuse when an installed hook resource is missing. ([#268](https://github.com/learn-ukrainian/machinery/pull/268))

### Changed

- The release runbook names the HOME and namespace each canary step needs. ([#269](https://github.com/learn-ukrainian/machinery/pull/269))

### Removed

- Unused Jev integration references. ([#270](https://github.com/learn-ukrainian/machinery/pull/270))

### Security

- Dispatch fails closed when it cannot verify owned paths. ([#274](https://github.com/learn-ukrainian/machinery/pull/274))

<a id="v0.1.3"></a>
## [0.1.3] - 2026-11-10

### Changed

- Hooks, guards and the Claude launcher take their code and interpreter from the installed release, and every machinery Python child runs isolated (`-I`). ([#239](https://github.com/learn-ukrainian/machinery/pull/239), [#242](https://github.com/learn-ukrainian/machinery/pull/242), [#249](https://github.com/learn-ukrainian/machinery/pull/249), [#251](https://github.com/learn-ukrainian/machinery/pull/251), [#252](https://github.com/learn-ukrainian/machinery/pull/252), [#257](https://github.com/learn-ukrainian/machinery/pull/257), [#260](https://github.com/learn-ukrainian/machinery/pull/260))
- Machinery PRs run only the affected tests. ([#240](https://github.com/learn-ukrainian/machinery/pull/240))
- Rules allow cross-family review to start in parallel with PR CI. ([#238](https://github.com/learn-ukrainian/machinery/pull/238))
- The pre-push hook scans with machinery's own scanner. ([#232](https://github.com/learn-ukrainian/machinery/pull/232), [#235](https://github.com/learn-ukrainian/machinery/pull/235))
- CTO skill and release docs updates: cross-repository contracts go to the designated panel, refusal fixes stop when post-fix policy forbids, and three v0.1.2 drill gaps are closed. ([#229](https://github.com/learn-ukrainian/machinery/pull/229), [#231](https://github.com/learn-ukrainian/machinery/pull/231), [#259](https://github.com/learn-ukrainian/machinery/pull/259), [#263](https://github.com/learn-ukrainian/machinery/pull/263))

### Removed

- The four retired bridge processors and the native Gemini CLI argv. ([#234](https://github.com/learn-ukrainian/machinery/pull/234), [#236](https://github.com/learn-ukrainian/machinery/pull/236))

### Fixed

- Product-declared corpus writers are authorized on the release (Linux). ([#245](https://github.com/learn-ukrainian/machinery/pull/245))
- Root resolution accepts the process's own product and primary roots and ignores inherited derived ones. ([#262](https://github.com/learn-ukrainian/machinery/pull/262), [#264](https://github.com/learn-ukrainian/machinery/pull/264))
- A review that crashed before its provider started is admitted for a retry. ([#261](https://github.com/learn-ukrainian/machinery/pull/261))
- Failures keep their own error when cleanup or launch also fails. ([#244](https://github.com/learn-ukrainian/machinery/pull/244), [#250](https://github.com/learn-ukrainian/machinery/pull/250), [#253](https://github.com/learn-ukrainian/machinery/pull/253), [#256](https://github.com/learn-ukrainian/machinery/pull/256))
- A settled task's temp scratch is removed with its worktree. ([#237](https://github.com/learn-ukrainian/machinery/pull/237))
- The catalog refuses unknown model pins and unknown spellings of retired models. ([#233](https://github.com/learn-ukrainian/machinery/pull/233), [#241](https://github.com/learn-ukrainian/machinery/pull/241))
- The installed Python interpreter is preserved, and product-owned paths are classified in the rename map. ([#246](https://github.com/learn-ukrainian/machinery/pull/246), [#248](https://github.com/learn-ukrainian/machinery/pull/248))

### Security

- A hook interpreter from a directory that is not a checkout is refused. ([#258](https://github.com/learn-ukrainian/machinery/pull/258))
- Every lock file is hashed and httpx2 is pinned to 2.16.0. ([#230](https://github.com/learn-ukrainian/machinery/pull/230))

<a id="v0.1.2"></a>
## [0.1.2] - 2026-11-09

### Added

- A review's `required_workflow` may list several workflows; kube-dojo names its four. ([#220](https://github.com/learn-ukrainian/machinery/pull/220))

### Changed

- Test scratch is deleted once it is no longer needed. ([#223](https://github.com/learn-ukrainian/machinery/pull/223))

### Fixed

- ACP Node processes resolve every declared peer inside the locked prefix and do not receive `NODE_OPTIONS` or `NODE_PATH`. ([#217](https://github.com/learn-ukrainian/machinery/pull/217), [#222](https://github.com/learn-ukrainian/machinery/pull/222))
- Claude ACP launcher copies are leased with `flock`. ([#219](https://github.com/learn-ukrainian/machinery/pull/219))
- launchd worktree-cleanup paths resolve from the installed package. ([#227](https://github.com/learn-ukrainian/machinery/pull/227))
- Review tolerates a misnamed task file only when it equals its named record. ([#218](https://github.com/learn-ukrainian/machinery/pull/218))
- Five small dispatcher residuals are closed. ([#221](https://github.com/learn-ukrainian/machinery/pull/221))

<a id="v0.1.1"></a>
## [0.1.1] - 2026-11-09

### Added

- ACP routes run on machinery-owned, locked Node dependencies. ([#206](https://github.com/learn-ukrainian/machinery/pull/206))
- Machinery's own tests run against the installed wheel, in a six-shard pytest matrix. ([#170](https://github.com/learn-ukrainian/machinery/pull/170), [#192](https://github.com/learn-ukrainian/machinery/pull/192), [#211](https://github.com/learn-ukrainian/machinery/pull/211))

### Changed

- Retired Kimi aliases are refused, and shared admission is renamed. ([#160](https://github.com/learn-ukrainian/machinery/pull/160))
- Launcher libraries, hooks and shell programs use one module bootstrap and one interpreter rule. ([#161](https://github.com/learn-ukrainian/machinery/pull/161), [#166](https://github.com/learn-ukrainian/machinery/pull/166), [#171](https://github.com/learn-ukrainian/machinery/pull/171))
- The Claude ACP launcher is prepared from the installed package. ([#165](https://github.com/learn-ukrainian/machinery/pull/165), [#169](https://github.com/learn-ukrainian/machinery/pull/169))

### Removed

- The product `checks.sh` gate and the unused PR-20 measurement module. ([#175](https://github.com/learn-ukrainian/machinery/pull/175), [#202](https://github.com/learn-ukrainian/machinery/pull/202))

### Fixed

- Git writes are classified by the work tree they change. ([#205](https://github.com/learn-ukrainian/machinery/pull/205))
- Review accepts each repository's required CI workflow in repair rounds, a copied task record no longer blocks every review, and merged main changes no longer count as scope growth. ([#168](https://github.com/learn-ukrainian/machinery/pull/168), [#207](https://github.com/learn-ukrainian/machinery/pull/207), [#212](https://github.com/learn-ukrainian/machinery/pull/212))
- The dispatcher keeps hidden tracked work during removal, its exit snapshot sees changes `git status` hides, and exact-head delivery from replacement branches is credited. ([#173](https://github.com/learn-ukrainian/machinery/pull/173), [#186](https://github.com/learn-ukrainian/machinery/pull/186), [#189](https://github.com/learn-ukrainian/machinery/pull/189))
- Installed-wheel operations stay on configured roots. ([#177](https://github.com/learn-ukrainian/machinery/pull/177))
- Abandoned pytest fixture metadata is reclaimed, and exit PID cleanup removes the written path. ([#162](https://github.com/learn-ukrainian/machinery/pull/162), [#201](https://github.com/learn-ukrainian/machinery/pull/201))
- The CI size policy is read when the command runs. ([#204](https://github.com/learn-ukrainian/machinery/pull/204))
- Three residuals from the extraction (R43, R-9721, an `env_sanitize` comment). ([#164](https://github.com/learn-ukrainian/machinery/pull/164))

<a id="v0.1.0"></a>
## [0.1.0] - 2026-11-08

First release: the machinery extracted from learn-ukrainian as the installable `lu_machinery` package.

### Added

- The `lu_machinery` package, renamed from the product's `scripts`, with the general V4-runtime modules split out of the product. ([#66](https://github.com/learn-ukrainian/machinery/pull/66))
- Release-owned agents deploy into explicit consumers. ([#133](https://github.com/learn-ukrainian/machinery/pull/133))
- The landing gate honours risk tiers. ([#45](https://github.com/learn-ukrainian/machinery/pull/45))
- The release CI gate installs the wheel, runs machinery's tests, and checks the release lock. ([#158](https://github.com/learn-ukrainian/machinery/pull/158))
- The package ships `py.typed`. ([#152](https://github.com/learn-ukrainian/machinery/pull/152))

### Changed

- The review policy is replaced with v2.1. ([#21](https://github.com/learn-ukrainian/machinery/pull/21))
- Every product, state and interpreter root is resolved through one configured root contract instead of being derived from the package location. ([#70](https://github.com/learn-ukrainian/machinery/pull/70), [#97](https://github.com/learn-ukrainian/machinery/pull/97), [#107](https://github.com/learn-ukrainian/machinery/pull/107), [#116](https://github.com/learn-ukrainian/machinery/pull/116), [#127](https://github.com/learn-ukrainian/machinery/pull/127), [#147](https://github.com/learn-ukrainian/machinery/pull/147), and related PRs)
- Package resources, schemas, fleet resources and rules load from the installed release. ([#86](https://github.com/learn-ukrainian/machinery/pull/86), [#102](https://github.com/learn-ukrainian/machinery/pull/102), [#120](https://github.com/learn-ukrainian/machinery/pull/120), [#126](https://github.com/learn-ukrainian/machinery/pull/126), [#151](https://github.com/learn-ukrainian/machinery/pull/151))
- Installed hooks are bound to the configured product authority, and every hook Python child is isolated from the working directory. ([#137](https://github.com/learn-ukrainian/machinery/pull/137), [#142](https://github.com/learn-ukrainian/machinery/pull/142), [#149](https://github.com/learn-ukrainian/machinery/pull/149))
- The publisher enqueues ready exact heads without auto-merge. ([#80](https://github.com/learn-ukrainian/machinery/pull/80))
- Rules say Gemma is live for hramatka, not retired. ([#150](https://github.com/learn-ukrainian/machinery/pull/150))

### Removed

- The retired Kimi execution stack and canary lane, five unreferenced modules, and product reporting and deployment tools (they stay in the product). ([#62](https://github.com/learn-ukrainian/machinery/pull/62), [#71](https://github.com/learn-ukrainian/machinery/pull/71), [#108](https://github.com/learn-ukrainian/machinery/pull/108), [#141](https://github.com/learn-ukrainian/machinery/pull/141))

### Fixed

- A merged PR whose head is the task head proves delivery. ([#119](https://github.com/learn-ukrainian/machinery/pull/119))
- Rollover confirms replacement bindings without a self-answered quiz. ([#65](https://github.com/learn-ukrainian/machinery/pull/65))
- Deploy derives release identity from packaged bytes. ([#145](https://github.com/learn-ukrainian/machinery/pull/145))

[Unreleased]: https://github.com/agentic-machinery/machinery/compare/v0.1.197...HEAD
[0.1.197]: https://github.com/agentic-machinery/machinery/compare/v0.1.196...v0.1.197
[0.1.196]: https://github.com/agentic-machinery/machinery/compare/v0.1.195...v0.1.196
[0.1.195]: https://github.com/agentic-machinery/machinery/compare/v0.1.194...v0.1.195
[0.1.194]: https://github.com/agentic-machinery/machinery/compare/v0.1.193...v0.1.194
[0.1.193]: https://github.com/agentic-machinery/machinery/compare/v0.1.192...v0.1.193
[0.1.192]: https://github.com/agentic-machinery/machinery/compare/v0.1.191...v0.1.192
[0.1.191]: https://github.com/agentic-machinery/machinery/compare/v0.1.190...v0.1.191
[0.1.190]: https://github.com/agentic-machinery/machinery/compare/v0.1.189...v0.1.190
[0.1.189]: https://github.com/agentic-machinery/machinery/compare/v0.1.188...v0.1.189
[0.1.188]: https://github.com/agentic-machinery/machinery/compare/v0.1.187...v0.1.188
[0.1.187]: https://github.com/agentic-machinery/machinery/compare/v0.1.186...v0.1.187
[0.1.186]: https://github.com/agentic-machinery/machinery/compare/v0.1.185...v0.1.186
[0.1.185]: https://github.com/agentic-machinery/machinery/compare/v0.1.184...v0.1.185
[0.1.184]: https://github.com/agentic-machinery/machinery/compare/v0.1.183...v0.1.184
[0.1.183]: https://github.com/agentic-machinery/machinery/compare/v0.1.181...v0.1.183
[0.1.182]: https://github.com/agentic-machinery/machinery/compare/v0.1.181...v0.1.182
[0.1.181]: https://github.com/agentic-machinery/machinery/compare/v0.1.180...v0.1.181
[0.1.180]: https://github.com/agentic-machinery/machinery/compare/v0.1.179...v0.1.180
[0.1.179]: https://github.com/agentic-machinery/machinery/compare/v0.1.178...v0.1.179
[0.1.178]: https://github.com/agentic-machinery/machinery/compare/v0.1.177...v0.1.178
[0.1.177]: https://github.com/agentic-machinery/machinery/compare/v0.1.176...v0.1.177
[0.1.176]: https://github.com/agentic-machinery/machinery/compare/v0.1.175...v0.1.176
[0.1.175]: https://github.com/agentic-machinery/machinery/compare/v0.1.174...v0.1.175
[0.1.174]: https://github.com/agentic-machinery/machinery/compare/v0.1.173...v0.1.174
[0.1.173]: https://github.com/agentic-machinery/machinery/compare/v0.1.172...v0.1.173
[0.1.172]: https://github.com/agentic-machinery/machinery/compare/v0.1.171...v0.1.172
[0.1.171]: https://github.com/agentic-machinery/machinery/compare/v0.1.170...v0.1.171
[0.1.170]: https://github.com/agentic-machinery/machinery/compare/v0.1.169...v0.1.170
[0.1.169]: https://github.com/agentic-machinery/machinery/compare/v0.1.168...v0.1.169
[0.1.168]: https://github.com/agentic-machinery/machinery/compare/v0.1.167...v0.1.168
[0.1.167]: https://github.com/agentic-machinery/machinery/compare/v0.1.166...v0.1.167
[0.1.166]: https://github.com/agentic-machinery/machinery/compare/v0.1.165...v0.1.166
[0.1.165]: https://github.com/agentic-machinery/machinery/compare/v0.1.164...v0.1.165
[0.1.164]: https://github.com/agentic-machinery/machinery/compare/v0.1.163...v0.1.164
[0.1.163]: https://github.com/agentic-machinery/machinery/compare/v0.1.162...v0.1.163
[0.1.162]: https://github.com/agentic-machinery/machinery/compare/v0.1.161...v0.1.162
[0.1.161]: https://github.com/agentic-machinery/machinery/compare/v0.1.160...v0.1.161
[0.1.160]: https://github.com/agentic-machinery/machinery/compare/v0.1.159...v0.1.160
[0.1.159]: https://github.com/agentic-machinery/machinery/compare/v0.1.158...v0.1.159
[0.1.158]: https://github.com/agentic-machinery/machinery/compare/v0.1.157...v0.1.158
[0.1.157]: https://github.com/agentic-machinery/machinery/compare/v0.1.156...v0.1.157
[0.1.156]: https://github.com/agentic-machinery/machinery/compare/v0.1.155...v0.1.156
[0.1.155]: https://github.com/agentic-machinery/machinery/compare/v0.1.154...v0.1.155
[0.1.154]: https://github.com/agentic-machinery/machinery/compare/v0.1.153...v0.1.154
[0.1.153]: https://github.com/agentic-machinery/machinery/compare/v0.1.152...v0.1.153
[0.1.152]: https://github.com/agentic-machinery/machinery/compare/v0.1.151...v0.1.152
[0.1.151]: https://github.com/agentic-machinery/machinery/compare/v0.1.150...v0.1.151
[0.1.150]: https://github.com/agentic-machinery/machinery/compare/v0.1.149...v0.1.150
[0.1.149]: https://github.com/agentic-machinery/machinery/compare/v0.1.148...v0.1.149
[0.1.148]: https://github.com/agentic-machinery/machinery/compare/v0.1.147...v0.1.148
[0.1.147]: https://github.com/agentic-machinery/machinery/compare/v0.1.146...v0.1.147
[0.1.146]: https://github.com/agentic-machinery/machinery/compare/v0.1.145...v0.1.146
[0.1.145]: https://github.com/agentic-machinery/machinery/compare/v0.1.144...v0.1.145
[0.1.144]: https://github.com/agentic-machinery/machinery/compare/v0.1.143...v0.1.144
[0.1.143]: https://github.com/agentic-machinery/machinery/compare/v0.1.141...v0.1.143
[0.1.142]: https://github.com/agentic-machinery/machinery/compare/v0.1.141...v0.1.142
[0.1.141]: https://github.com/agentic-machinery/machinery/compare/v0.1.140...v0.1.141
[0.1.140]: https://github.com/agentic-machinery/machinery/compare/v0.1.139...v0.1.140
[0.1.139]: https://github.com/agentic-machinery/machinery/compare/v0.1.138...v0.1.139
[0.1.138]: https://github.com/agentic-machinery/machinery/compare/v0.1.137...v0.1.138
[0.1.137]: https://github.com/agentic-machinery/machinery/compare/v0.1.136...v0.1.137
[0.1.136]: https://github.com/agentic-machinery/machinery/compare/v0.1.135...v0.1.136
[0.1.135]: https://github.com/agentic-machinery/machinery/compare/v0.1.134...v0.1.135
[0.1.134]: https://github.com/agentic-machinery/machinery/compare/v0.1.133...v0.1.134
[0.1.133]: https://github.com/agentic-machinery/machinery/compare/v0.1.132...v0.1.133
[0.1.132]: https://github.com/agentic-machinery/machinery/compare/v0.1.131...v0.1.132
[0.1.131]: https://github.com/agentic-machinery/machinery/compare/v0.1.130...v0.1.131
[0.1.130]: https://github.com/agentic-machinery/machinery/compare/v0.1.129...v0.1.130
[0.1.129]: https://github.com/agentic-machinery/machinery/compare/v0.1.128...v0.1.129
[0.1.128]: https://github.com/agentic-machinery/machinery/compare/v0.1.127...v0.1.128
[0.1.127]: https://github.com/agentic-machinery/machinery/compare/v0.1.126...v0.1.127
[0.1.126]: https://github.com/agentic-machinery/machinery/compare/v0.1.125...v0.1.126
[0.1.125]: https://github.com/agentic-machinery/machinery/compare/v0.1.124...v0.1.125
[0.1.124]: https://github.com/agentic-machinery/machinery/compare/v0.1.123...v0.1.124
[0.1.123]: https://github.com/agentic-machinery/machinery/compare/v0.1.122...v0.1.123
[0.1.122]: https://github.com/agentic-machinery/machinery/compare/v0.1.121...v0.1.122
[0.1.121]: https://github.com/agentic-machinery/machinery/compare/v0.1.120...v0.1.121
[0.1.120]: https://github.com/agentic-machinery/machinery/compare/v0.1.119...v0.1.120
[0.1.119]: https://github.com/agentic-machinery/machinery/compare/v0.1.118...v0.1.119
[0.1.118]: https://github.com/agentic-machinery/machinery/compare/v0.1.117...v0.1.118
[0.1.117]: https://github.com/agentic-machinery/machinery/compare/v0.1.116...v0.1.117
[0.1.116]: https://github.com/agentic-machinery/machinery/compare/v0.1.115...v0.1.116
[0.1.115]: https://github.com/agentic-machinery/machinery/compare/v0.1.114...v0.1.115
[0.1.114]: https://github.com/agentic-machinery/machinery/compare/v0.1.113...v0.1.114
[0.1.113]: https://github.com/agentic-machinery/machinery/compare/v0.1.112...v0.1.113
[0.1.112]: https://github.com/agentic-machinery/machinery/compare/v0.1.111...v0.1.112
[0.1.111]: https://github.com/agentic-machinery/machinery/compare/v0.1.110...v0.1.111
[0.1.110]: https://github.com/agentic-machinery/machinery/compare/v0.1.109...v0.1.110
[0.1.109]: https://github.com/agentic-machinery/machinery/compare/v0.1.108...v0.1.109
[0.1.108]: https://github.com/agentic-machinery/machinery/compare/v0.1.107...v0.1.108
[0.1.107]: https://github.com/agentic-machinery/machinery/compare/v0.1.106...v0.1.107
[0.1.106]: https://github.com/agentic-machinery/machinery/compare/v0.1.105...v0.1.106
[0.1.105]: https://github.com/agentic-machinery/machinery/compare/v0.1.104...v0.1.105
[0.1.104]: https://github.com/agentic-machinery/machinery/compare/v0.1.103...v0.1.104
[0.1.103]: https://github.com/agentic-machinery/machinery/compare/v0.1.102...v0.1.103
[0.1.102]: https://github.com/agentic-machinery/machinery/compare/v0.1.101...v0.1.102
[0.1.101]: https://github.com/agentic-machinery/machinery/compare/v0.1.100...v0.1.101
[0.1.100]: https://github.com/agentic-machinery/machinery/compare/v0.1.99...v0.1.100
[0.1.99]: https://github.com/agentic-machinery/machinery/compare/v0.1.98...v0.1.99
[0.1.98]: https://github.com/agentic-machinery/machinery/compare/v0.1.97...v0.1.98
[0.1.97]: https://github.com/agentic-machinery/machinery/compare/v0.1.96...v0.1.97
[0.1.96]: https://github.com/agentic-machinery/machinery/compare/v0.1.95...v0.1.96
[0.1.95]: https://github.com/agentic-machinery/machinery/compare/v0.1.94...v0.1.95
[0.1.94]: https://github.com/agentic-machinery/machinery/compare/v0.1.92...v0.1.94
[0.1.93]: https://github.com/agentic-machinery/machinery/compare/v0.1.92...v0.1.93
[0.1.92]: https://github.com/agentic-machinery/machinery/compare/v0.1.91...v0.1.92
[0.1.91]: https://github.com/agentic-machinery/machinery/compare/v0.1.90...v0.1.91
[0.1.90]: https://github.com/agentic-machinery/machinery/compare/v0.1.88...v0.1.90
[0.1.89]: https://github.com/agentic-machinery/machinery/compare/v0.1.88...v0.1.89
[0.1.88]: https://github.com/agentic-machinery/machinery/compare/v0.1.87...v0.1.88
[0.1.87]: https://github.com/agentic-machinery/machinery/compare/v0.1.86...v0.1.87
[0.1.86]: https://github.com/agentic-machinery/machinery/compare/v0.1.85...v0.1.86
[0.1.85]: https://github.com/agentic-machinery/machinery/compare/v0.1.84...v0.1.85
[0.1.84]: https://github.com/agentic-machinery/machinery/compare/v0.1.83...v0.1.84
[0.1.83]: https://github.com/agentic-machinery/machinery/compare/v0.1.82...v0.1.83
[0.1.82]: https://github.com/agentic-machinery/machinery/compare/v0.1.79...v0.1.82
[0.1.81]: https://github.com/agentic-machinery/machinery/compare/v0.1.79...v0.1.81
[0.1.80]: https://github.com/agentic-machinery/machinery/compare/v0.1.79...v0.1.80
[0.1.79]: https://github.com/agentic-machinery/machinery/compare/v0.1.78...v0.1.79
[0.1.78]: https://github.com/agentic-machinery/machinery/compare/v0.1.77...v0.1.78
[0.1.77]: https://github.com/agentic-machinery/machinery/compare/v0.1.76...v0.1.77
[0.1.76]: https://github.com/agentic-machinery/machinery/compare/v0.1.75...v0.1.76
[0.1.75]: https://github.com/learn-ukrainian/machinery/compare/v0.1.74...v0.1.75
[0.1.74]: https://github.com/learn-ukrainian/machinery/compare/v0.1.73...v0.1.74
[0.1.73]: https://github.com/learn-ukrainian/machinery/compare/v0.1.71...v0.1.73
[0.1.72]: https://github.com/learn-ukrainian/machinery/compare/v0.1.71...v0.1.72
[0.1.71]: https://github.com/learn-ukrainian/machinery/compare/v0.1.70...v0.1.71
[0.1.70]: https://github.com/learn-ukrainian/machinery/compare/v0.1.69...v0.1.70
[0.1.69]: https://github.com/learn-ukrainian/machinery/compare/v0.1.68...v0.1.69
[0.1.68]: https://github.com/learn-ukrainian/machinery/compare/v0.1.66...v0.1.68
[0.1.67]: https://github.com/learn-ukrainian/machinery/compare/v0.1.66...v0.1.67
[0.1.66]: https://github.com/learn-ukrainian/machinery/compare/v0.1.65...v0.1.66
[0.1.65]: https://github.com/learn-ukrainian/machinery/compare/v0.1.64...v0.1.65
[0.1.64]: https://github.com/learn-ukrainian/machinery/compare/v0.1.63...v0.1.64
[0.1.63]: https://github.com/learn-ukrainian/machinery/compare/v0.1.62...v0.1.63
[0.1.62]: https://github.com/learn-ukrainian/machinery/compare/v0.1.61...v0.1.62
[0.1.61]: https://github.com/learn-ukrainian/machinery/compare/v0.1.60...v0.1.61
[0.1.60]: https://github.com/learn-ukrainian/machinery/compare/v0.1.59...v0.1.60
[0.1.59]: https://github.com/learn-ukrainian/machinery/compare/v0.1.58...v0.1.59
[0.1.58]: https://github.com/learn-ukrainian/machinery/compare/v0.1.57...v0.1.58
[0.1.57]: https://github.com/learn-ukrainian/machinery/compare/v0.1.56...v0.1.57
[0.1.56]: https://github.com/learn-ukrainian/machinery/compare/v0.1.55...v0.1.56
[0.1.55]: https://github.com/learn-ukrainian/machinery/compare/v0.1.54...v0.1.55
[0.1.54]: https://github.com/learn-ukrainian/machinery/compare/v0.1.53...v0.1.54
[0.1.53]: https://github.com/learn-ukrainian/machinery/compare/v0.1.52...v0.1.53
[0.1.52]: https://github.com/learn-ukrainian/machinery/compare/v0.1.51...v0.1.52
[0.1.51]: https://github.com/learn-ukrainian/machinery/compare/v0.1.50...v0.1.51
[0.1.50]: https://github.com/learn-ukrainian/machinery/compare/v0.1.49...v0.1.50
[0.1.49]: https://github.com/learn-ukrainian/machinery/compare/v0.1.47...v0.1.49
[0.1.48]: https://github.com/learn-ukrainian/machinery/compare/v0.1.47...v0.1.48
[0.1.47]: https://github.com/learn-ukrainian/machinery/compare/v0.1.46...v0.1.47
[0.1.46]: https://github.com/learn-ukrainian/machinery/compare/v0.1.45...v0.1.46
[0.1.45]: https://github.com/learn-ukrainian/machinery/compare/v0.1.44...v0.1.45
[0.1.44]: https://github.com/learn-ukrainian/machinery/compare/v0.1.43...v0.1.44
[0.1.43]: https://github.com/learn-ukrainian/machinery/compare/v0.1.42...v0.1.43
[0.1.42]: https://github.com/learn-ukrainian/machinery/compare/v0.1.41...v0.1.42
[0.1.41]: https://github.com/learn-ukrainian/machinery/compare/v0.1.40...v0.1.41
[0.1.40]: https://github.com/learn-ukrainian/machinery/compare/v0.1.39...v0.1.40
[0.1.39]: https://github.com/learn-ukrainian/machinery/compare/v0.1.38...v0.1.39
[0.1.38]: https://github.com/learn-ukrainian/machinery/compare/v0.1.37...v0.1.38
[0.1.37]: https://github.com/learn-ukrainian/machinery/compare/v0.1.36...v0.1.37
[0.1.36]: https://github.com/learn-ukrainian/machinery/compare/v0.1.35...v0.1.36
[0.1.35]: https://github.com/learn-ukrainian/machinery/compare/v0.1.34...v0.1.35
[0.1.34]: https://github.com/learn-ukrainian/machinery/compare/v0.1.33...v0.1.34
[0.1.33]: https://github.com/learn-ukrainian/machinery/compare/v0.1.32...v0.1.33
[0.1.32]: https://github.com/learn-ukrainian/machinery/compare/v0.1.31...v0.1.32
[0.1.31]: https://github.com/learn-ukrainian/machinery/compare/v0.1.28...v0.1.31
[0.1.30]: https://github.com/learn-ukrainian/machinery/compare/v0.1.28...v0.1.30
[0.1.29]: https://github.com/learn-ukrainian/machinery/compare/v0.1.28...v0.1.29
[0.1.28]: https://github.com/learn-ukrainian/machinery/compare/v0.1.27...v0.1.28
[0.1.27]: https://github.com/learn-ukrainian/machinery/compare/v0.1.26...v0.1.27
[0.1.26]: https://github.com/learn-ukrainian/machinery/compare/v0.1.25...v0.1.26
[0.1.25]: https://github.com/learn-ukrainian/machinery/compare/v0.1.24...v0.1.25
[0.1.24]: https://github.com/learn-ukrainian/machinery/compare/v0.1.22...v0.1.24
[0.1.23]: https://github.com/learn-ukrainian/machinery/compare/v0.1.22...v0.1.23
[0.1.22]: https://github.com/learn-ukrainian/machinery/compare/v0.1.21...v0.1.22
[0.1.21]: https://github.com/learn-ukrainian/machinery/compare/v0.1.20...v0.1.21
[0.1.20]: https://github.com/learn-ukrainian/machinery/compare/v0.1.19...v0.1.20
[0.1.19]: https://github.com/learn-ukrainian/machinery/compare/v0.1.18...v0.1.19
[0.1.18]: https://github.com/learn-ukrainian/machinery/compare/v0.1.17...v0.1.18
[0.1.17]: https://github.com/learn-ukrainian/machinery/compare/v0.1.16...v0.1.17
[0.1.16]: https://github.com/learn-ukrainian/machinery/compare/v0.1.15...v0.1.16
[0.1.15]: https://github.com/learn-ukrainian/machinery/compare/v0.1.14...v0.1.15
[0.1.14]: https://github.com/learn-ukrainian/machinery/compare/v0.1.13...v0.1.14
[0.1.13]: https://github.com/learn-ukrainian/machinery/compare/v0.1.12...v0.1.13
[0.1.12]: https://github.com/learn-ukrainian/machinery/compare/v0.1.11...v0.1.12
[0.1.11]: https://github.com/learn-ukrainian/machinery/compare/v0.1.10...v0.1.11
[0.1.10]: https://github.com/learn-ukrainian/machinery/compare/v0.1.9...v0.1.10
[0.1.9]: https://github.com/learn-ukrainian/machinery/compare/v0.1.8...v0.1.9
[0.1.8]: https://github.com/learn-ukrainian/machinery/compare/v0.1.7...v0.1.8
[0.1.7]: https://github.com/learn-ukrainian/machinery/compare/v0.1.6...v0.1.7
[0.1.6]: https://github.com/learn-ukrainian/machinery/compare/v0.1.5...v0.1.6
[0.1.5]: https://github.com/learn-ukrainian/machinery/compare/v0.1.4...v0.1.5
[0.1.4]: https://github.com/learn-ukrainian/machinery/compare/v0.1.3...v0.1.4
[0.1.3]: https://github.com/learn-ukrainian/machinery/compare/v0.1.2...v0.1.3
[0.1.2]: https://github.com/learn-ukrainian/machinery/compare/v0.1.1...v0.1.2
[0.1.1]: https://github.com/learn-ukrainian/machinery/compare/v0.1.0...v0.1.1
[0.1.0]: https://github.com/learn-ukrainian/machinery/releases/tag/v0.1.0
