# GitHub request transport

The common GitHub client keeps one idle verified HTTPS connection per process.
Sequential calls can reuse it across client instances. Concurrent requests use
independent connections. A fork starts with an empty pool. Changing the account,
destination, proxy or trust settings selects another connection.

A dropped connection can cost a GET or HEAD one reconnect. The deadline covers
both attempts and any redirects. The client never retries POST, PATCH, PUT or
DELETE, including GraphQL POSTs. If a write loses its reply, check the operation's
state before deciding what to do next. A transport failure does not establish
whether GitHub applied the change.

## Rollback for one release

Set `LU_GITHUB_USE_GH=1` for the affected program and start it again to route
translated requests through `gh api --include`. Unset it and restart to restore
HTTPS. The switch is off by default. Remove the switch on **2027-01-29**.
It takes effect before a request starts. A failed request never switches
transports in flight. Both paths use the same cache, budgets and admission rules.

The CLI still handles explicit native calls, unmodelled flags and uploads,
CLI-only formatting and pagination, executable scripts supplied in place of
the CLI, the local HTTP test host, and proxy
protocols that require more than an HTTP CONNECT tunnel (TLS to the proxy
itself and SOCKS). The normal HTTPS path respects `HTTPS_PROXY`, `NO_PROXY`,
their lowercase forms, `SSL_CERT_FILE` and `SSL_CERT_DIR`. Existing integrations
that supply their own HTTP opener keep that opener.

## Local measurement

Each row starts a fresh Python process and makes the stated number of fresh
GETs against a loopback HTTPS fixture through an HTTP CONNECT proxy. Each GET
uses a new client, the same temporary cache and a synthetic environment account.
The fixture returns two JSON bytes. CPU seconds include the Python process
(including the server thread) and its children. Wall time runs from the first
call through the last response. Starts count real GitHub CLI 2.98.0 executions.

| Reads | Before starts | After starts | Before CPU s | After CPU s | Before wall s | After wall s |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 1 | 0 | 0.0908 | 0.0142 | 0.1034 | 0.0349 |
| 20 | 20 | 0 | 1.6879 | 0.0974 | 1.5060 | 0.3024 |
| 100 | 100 | 0 | 9.0416 | 0.4825 | 8.4490 | 1.7792 |

The fixture counted one connection in each after run. The separate CLI account
test checks one lookup across 20 reads. These timings describe this fixture
only. Live service load and network latency vary.

## GraphQL exhaustion

A single login can see several GraphQL counters. Compare the reset in the
GraphQL reply with its rate-limit headers. REST `/rate_limit` can show only
one of them. Its GraphQL estimate remains visible to diagnostics but does
not update admission.

Within a credential scope the first GraphQL window uses the existing
`graphql` row. Overlapping windows use `graphql:<reset>`. Only windows at
or below the reserve delay ordinary GraphQL calls, through the latest such
reset. An explicit primary GraphQL error from native gh without a usable
reset triggers one fresh rate query. If it fails or finds a healthy window,
`graphql:unknown` backs off GraphQL alone for 60 seconds.

Secondary or ambiguous rate-limit text still delays ordinary calls across
pools. Only an authentic Retry-After can hold landing calls.
Each `usage` caller can send 60 non-landing calls per rolling minute across REST, GraphQL and native `gh`.
A paced call without its own `time_limit` waits up to 900 seconds (`PACE_WAIT_SECONDS`, covering about 900 waiting reads at 60 sends/minute) for a slot without consuming its own single-call timeout; waiting reads of the same caller have no ordering among themselves, another caller keeps its own 60/minute allowance and waits 0 seconds, a caller-set `time_limit` still bounds wait plus read together, and a pacing refusal reports reason `pacing` and the time the slot opens.
