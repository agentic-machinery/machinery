# Primary vs peer placement tool census, 2026-12-20

For [#3118](https://github.com/agentic-machinery/machinery/issues/3118), AC-01 and AC-02. **Status:** research.
The mismatch items below are issue proposals for `claude-cto`; nothing was changed on either host.
AC-03 (repeatable drift-failing check) is out of scope for this document (follow-up cap: 0).

## 1. Summary

- **Method:** The exact same read-only, sanitized Python census script (SHA-256
  `adce7a857bd7eb1ef655caa5c68dc079d49a046d915edb51fa1c1c19dd904884`) was executed with `"$LU_PYTHON" -I` from a `machinery` checkout on both placements:
  - **Peer placement (`host-peer`):** 2026-12-20T23:06:31Z (run directly by task `cto-helium-parity`, which was placed on `host-peer`).
  - **Primary placement:** 2026-12-20T23:12:58Z (run by `claude-cto` on the primary placement and returned via Fleet Comms `message_de89866da40e45a99fb50f8192be8a39`).
- **Sanitization:** No tokens, credentials, account identities, emails, organizations, host names,
  IP addresses, URLs, raw storage/memory/CPU capacities, or paths outside the repository are recorded.
  Only present/absent, versions, pass/fail, relative counts, and threshold status are shown.
- **Result:** All 5 agent CLIs, all 6 subscription account logins (direct CLI checks), `gh` auth and all
  9 fleet repositories (`ADMIN`), runtime Python `3.14.10` / `lu-machinery 0.1.141`, `node 26.15.1`,
  `npm 11.21.3`, `uv 0.13.9`, `google-chrome 157.0.8103.78`, `site` Playwright `1.65.2`, Sources MCP
  `verify_word` lookup (HTTP 200), and the `product_root` push gate match across both placements.
- **Placement mismatches found:** 5 (M1–M5 below), plus 2 shared repository-lock drifts affecting both
  placements identically and 1 informational disk-headroom observation on primary.

## 2. Side-by-side census table

Pins come from `machinery` `pyproject.toml`, `.python-version`, `.nvmrc`, and `.github/workflows/pins.txt`
at base `6fbe0666d` (`package.json` `0.1.143`; latest release tag `v0.1.142`), and from
`LU_PRODUCT_ROOT` `pyproject.toml` / `package.json` where noted.

### Agent CLIs and accounts

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `claude` CLI | host (min 2.1.280) | present, `2.1.353` | present, `2.1.353` | Yes |
| `codex` CLI | host | present, `0.179.0` | present, `0.179.0` | Yes |
| `agy` CLI | host (min 1.2.9) | present, `1.6.1` | present, `1.6.1` | Yes |
| `grok` CLI | host | present, `1.0.116` | present, `1.0.116` | Yes |
| `opencode` CLI | host | present, `1.19.6` | present, `1.19.6` | Yes |
| `claude_accounts.json` | bound `b` (+ default `a`) | present | present (`keys=['b']`) | Yes |
| `claude` account `a` (direct `auth status --json`) | logged in (`claude.ai`) | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `claude` account `b` (direct `auth status --json`) | logged in (`claude.ai`) | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `_private_usage()` (`claude_account_usage`) | required by `account_logins._claude_row` | present (`true`) | **absent (`false`)** | **No (M1)** |
| `claude` account `a` (`account_logins._claude_row`) | pass | pass (`logged_in: true`) | **unknown (`claude_account_unverified`)** | **No (M1)** |
| `claude` account `b` (`account_logins._claude_row`) | pass | pass (`logged_in: true`) | **unknown (`claude_account_unverified`)** | **No (M1)** |
| `codex` account `sub` (`codex login status`) | pass | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `codex` account `b-sub` (`codex login status`) | pass | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `agy_accounts.json` | bound `b` (+ default `a`) | present | present (`keys=['b']`) | Yes |
| `agy` account `a` (`agy models` + login file) | pass | pass (login file present) | pass (login file present) | Yes |
| `agy` account `b` (`agy models` + login file) | pass | pass (login file present) | pass (login file present) | Yes |

### GitHub CLI and fleet repository access

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `gh` CLI | host | present, `2.98.0` | present, `2.98.0` | Yes |
| `gh auth status` | pass | pass | pass | Yes |
| `fleet_repos.yaml` repos (9 total) | readable + push | 9/9 pass (`ADMIN`; one key redacted by sender as `repo_redacted_1`) | 9/9 pass (`ADMIN`: `infra-private`, `kube-dojo`, `kubedojo-labs`, `machinery`, `mnq-orb`, `public`, `ukrainian-llm-eval`, `willow`, plus the 9th fleet repo) | Yes |

### Python interpreter, `lu_machinery`, and `uv`

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| Runtime Python (`$LU_PYTHON`) | `>=3.14` (`.python-version`: `3.14.10`) | `3.14.10` | `3.14.10` | Yes |
| Runtime `lu-machinery` | matching release | `0.1.141` | `0.1.141` | Yes |
| Runtime `ruff` / `mypy` / `pytest` / `playwright` / `zizmor` | runtime isolation | all absent | all absent | Yes |
| `LU_HOST_CONTEXT` runtime block | metadata | empty (probe shell had no `LU_HOST_CONTEXT` runtime fields) | `lu_machinery: 0.1.141`, wheel prefix `8f692e20375d`, `private_tools_keys: []` | Note (probe env) |
| `LU_PRODUCT_ROOT/.venv` Python | `>=3.14` | present, `3.14.10` | present, `3.14.10` | Yes |
| `LU_PRODUCT_ROOT/.venv` `lu-machinery` | `==0.1.141` (product) | `0.1.141` | `0.1.141` | Yes |
| `LU_PRODUCT_ROOT/.venv` `pytest` | `>=9.1.1` (both repos) | `9.1.1` | `9.1.1` | Yes |
| `LU_PRODUCT_ROOT/.venv` `ruff` | product `>=0.17.4` / machinery `==0.15.21` | `0.17.4` | `0.17.4` | Yes (placements match; see S2) |
| `LU_PRODUCT_ROOT/.venv` `mypy` | product `>=2.1.0` / machinery `==2.4.0` | `2.1.0` | `2.1.0` | Yes (placements match; see S2) |
| `LU_PRODUCT_ROOT/.venv` `playwright` / `zizmor` | — | absent | absent | Yes |
| `machinery` checkout `.venv` | — | absent | absent | Yes |
| `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT/.venv` | — | absent | absent | Yes |
| `uv` | `0.13.9` (`pins.txt`) | present, `0.13.9` | present, `0.13.9` | Yes |

### Deployed agent skills, hooks, and configuration

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `LU_PRODUCT_ROOT/agents_extensions/deployment.v1.json` | present | present | present | Yes |
| `LU_PRODUCT_ROOT/.deploy-state/agent-deploy.v1.json` | release prefix `b28e83abec7f` (`lu-machinery 0.1.141` `release_inputs()`) | present, v1, **`b28e83abec7f`** | present, v1, **`c252ac2bb65e`** | **No (M2)** |
| `lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT" --check` | pass (exit 0, 0 drift) | **fail** (exit 1, **8** output drifts, manifest drift: `true`) | **fail** (exit 1, **124** output drifts, manifest drift: `true`) | **No (M2)** |
| `$HOME/.claude/skills` entries | host user skills | **60** | **2** | **No (M3)** |
| `$HOME/.codex/skills` entries | host user skills | **58** | **1** | **No (M3)** |
| `$HOME/.gemini/config` entries | host user config | `4` | `4` | Yes |

### Sources MCP

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `LU_PRODUCT_ROOT/.mcp.json` `sources` entry | present (`http`) | present, `http` | present, `http` | Yes |
| Real lookup: `tools/call` `verify_word("слово")` | HTTP 200, non-error, content | **pass** (HTTP 200) | **pass** (HTTP 200) | Yes |

### Node, npm, Playwright/browsers, linters, and scanners

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `node` | `26.15.1` (`pins.txt`, `engines: 26.x`) | present, `26.15.1` | present, `26.15.1` | Yes |
| `npm` | `11.21.3` (`pins.txt`) | present, `11.21.3` | present, `11.21.3` | Yes |
| `ruff` on `PATH` | (in product `.venv`) | absent | absent | Yes |
| `mypy` on `PATH` | (in product `.venv`) | absent | absent | Yes |
| `pytest` on `PATH` | (in product `.venv`) | absent | absent | Yes |
| `zizmor` on `PATH` | `1.31.1` (`machinery/pyproject.toml`) | present, `1.30.1` | present, `1.30.1` | Yes (placements match; **both stale vs pin, S1**) |
| `google-chrome` | host Google Chrome (`stack_pins.yaml`) | present, `157.0.8103.78` | present, `157.0.8103.78` | Yes |
| `chromium` binary | not required (uses Google Chrome) | absent | absent | Yes |
| Playwright bundled browser cache | absent (policy: host Google Chrome) | absent (count 0) | absent (count 0) | Yes |
| `LU_PRODUCT_ROOT` `root:puppeteer` | `^26.0.0` (product `package.json`) | **`25.6.0`** | **`26.0.0`** | **No (M5)** |
| `LU_PRODUCT_ROOT` `site:playwright` | `^1.65.2` | `1.65.2` | `1.65.2` | Yes |
| `LU_PRODUCT_ROOT` `site:@playwright/test` | `^1.65.2` | `1.65.2` | `1.65.2` | Yes |

*Supplemental peer browser smoke check (run separately from the shared script):* in `LU_PRODUCT_ROOT/site`,
`playwright` `1.65.2` launched host `google-chrome` `157.0.8103.78` headless with `--no-sandbox`, loaded
`<title>parity</title>`, returned `pw_chrome_title=parity` with exit 0.

### Git push gate

| Tool / Check | Expected / Pin | Primary placement | Peer placement (`host-peer`) | Match |
| --- | --- | --- | --- | --- |
| `git` | host | present, `2.53.0` | present, `2.53.0` | Yes |
| `machinery` checkout push gate | active delegating `hooks/pre-push` | **inactive** (`default_pre_push_exec: false`, `hooks_path_set: false`, `.githooks/pre-push` exec) | **active** (`default_pre_push_delegates_to_tracked: true`, `.githooks/pre-push` exec) | **No (M4)** |
| `LU_PRODUCT_ROOT` push gate | active delegating `hooks/pre-push` | **active** (delegating) | **active** (delegating) | Yes |

### Disk, memory, and CPU headroom

| Metric | Primary placement | Peer placement (`host-peer`) | Notes |
| --- | --- | --- | --- |
| Repo filesystem disk utilization | **79.3% used (above 70% target)** | 28.8% used (under 70% target) | Primary is above the 70% target tracked in `machinery-infra #778` |
| Temporary filesystem disk utilization | 79.3% used (shared with repo fs) | 0.5% used (separate fs) | Healthy on peer |
| Memory headroom | pass (healthy) | pass (healthy) | Raw capacities omitted per public-safe policy |
| Swap headroom | pass (healthy) | pass (healthy) | Raw capacities omitted per public-safe policy |
| CPU load | comparable, healthy | comparable, healthy | Both placements had moderate load at probe time |

## 3. `agent_deploy --check` drift grouped by directory (M2)

On both placements, `lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT" --check` exited `1`
with `ownership manifest drift: true`.

### Summary by top-level directory

| Top-level directory | Primary drift count | Peer drift count |
| --- | ---: | ---: |
| `.agent` | 2 | 32 |
| `.agents` | 0 | 17 |
| `.claude` | 2 | 28 |
| `.codex` | 2 | 15 |
| `.cursor` | 2 | 32 |
| **Total** | **8** | **124** |

### Peer breakdown by relative subdirectory (124 total)

| Subdirectory | `.agent` | `.agents` | `.claude` | `.codex` | `.cursor` | Subtotal |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `agents` | 1 | 0 | 1 | 1 | 1 | 4 |
| `hooks` | 4 | 0 | 4 | 4 | 4 | 16 |
| `memory` | 1 | 0 | 1 | 1 | 1 | 4 |
| `prompts` | 1 | 0 | 1 | 1 | 1 | 4 |
| `protocols` | 1 | 0 | 1 | 1 | 1 | 4 |
| `rules` | 6 | 0 | 2 | 6 | 6 | 20 |
| `skills` | 17 | 17 | 17 | 0 | 17 | 68 |
| `statusline` | 1 | 0 | 1 | 1 | 1 | 4 |
| **Total** | **32** | **17** | **28** | **15** | **32** | **124** |

The peer product checkout's `.deploy-state/agent-deploy.v1.json` records release digest prefix
`c252ac2bb65e`, while the installed `lu-machinery 0.1.141` `release_inputs()` digest prefix is
`b28e83abec7f` (which matches primary's `.deploy-state`). Note `git -C "$LU_PRODUCT_ROOT" status --short`
was clean (0 dirty files) on peer.

## 4. Mismatch issue proposals for `claude-cto` (AC-02)

Per worker rules, this task does not open GitHub issues. Duplicate searches covered open issues in
`agentic-machinery/machinery` (`agent_deploy OR zizmor OR claude_account_unverified OR private_usage OR peer`)
and `agentic-machinery/machinery-infra` (`peer OR server 2 OR host-peer OR zizmor OR agent_deploy OR private_usage`).

### Placement mismatches

| ID | Proposed title | Evidence | Proposed owner | Existing issue check |
| --- | --- | --- | --- | --- |
| **M1** | `host-peer: account_logins._claude_row fails with claude_account_unverified (_private_usage absent)` | On `host-peer`, `cli_accounts.private_usage_present` is `false` (`host_context.runtime.private_tools_keys: []`), so `lu_machinery.api.account_logins._claude_row("a")` and `("b")` return `unknown` (`claude_account_unverified`). Primary has `private_usage_present: true` and passes both. Direct `claude auth status --json` passes for both `a` and `b` on both placements (`logged_in: true`, `auth_method: claude.ai`). Decide whether `_private_usage()` belongs on peer or whether peer probes should explicitly skip it. | Infra / harness lane (security/operator review if credential boundary module is placed on peer) | No matching open issue found in search. |
| **M2** | `LU_PRODUCT_ROOT agent_deploy --check drifts on both placements (peer 124 stale release c252ac2bb65e, primary 8)` | Peer `.deploy-state/agent-deploy.v1.json` records release prefix `c252ac2bb65e` vs installed `lu-machinery 0.1.141` `release_inputs()` prefix `b28e83abec7f` and fails with 124 output drifts (table in section 3). Primary matches `b28e83abec7f` yet still fails with 8 output drifts (2 each in `.agent`, `.claude`, `.codex`, `.cursor`) and `ownership manifest drift: true`. | Infra / release lane | No matching open issue found in search (related rollout context: `machinery-infra #2154`). |
| **M3** | `host-peer: user-home Claude and Codex skill directories hold 2/1 entries vs 60/58 on primary` | `$HOME/.claude/skills` has 60 entries on primary vs 2 on peer; `$HOME/.codex/skills` has 58 on primary vs 1 on peer (`$HOME/.gemini/config` matches at 4). Confirm whether user-home skills are intentionally primary-only (since `agent_deploy` targets repo checkouts) or need syncing to peer. | Infra / release lane | No matching open issue found in search. |
| **M4** | `primary: machinery checkout lacks active delegating pre-push hook (peer active)` | Primary `machinery` checkout reported `active: false` (`default_pre_push_exec: false`, `hooks_path_set: false`, `.githooks/pre-push` executable). Peer `machinery` checkout and both `LU_PRODUCT_ROOT` checkouts have active delegating `hooks/pre-push` hooks. | DevOps / Infra lane | Related existing issues: `machinery #2883` and `machinery-infra #2194` (add evidence there rather than duplicating if covered). |
| **M5** | `primary: LU_PRODUCT_ROOT root puppeteer is 25.6.0 vs 26.0.0 on peer (^26.0.0 in package.json)` | Peer has `root:puppeteer` `26.0.0` (matches product `package.json` `^26.0.0`); primary has `25.6.0`. `site:playwright` and `site:@playwright/test` match at `1.65.2` on both placements. | DevOps / Infra lane | No matching open issue found in search (related: `machinery #3030`). |

### Shared drifts vs repository locks (same on both placements)

| ID | Proposed title | Evidence | Proposed owner | Existing issue check |
| --- | --- | --- | --- | --- |
| **S1** | `Both placements install zizmor 1.30.1 on PATH vs machinery pin 1.31.1` | Both primary and peer report `zizmor 1.30.1` on `PATH`; `machinery/pyproject.toml` locks `zizmor==1.31.1`. | DevOps / Infra lane | No matching open issue found in search. |
| **S2** | `Informational: neither placement has a machinery-pinned .venv (ruff/mypy differ from product venv)` | Both hosts share `LU_PRODUCT_ROOT/.venv` (`ruff 0.17.4`, `mypy 2.1.0`, `pytest 9.1.1`, matching product `pyproject.toml`). Neither has `machinery` `checkout/.venv` or `primary_repo_venv`, so `machinery`'s pinned `ruff==0.15.21` and `mypy==2.4.0` are not preinstalled on either host. | DevOps / Infra lane (low priority unless local runs need exact pins) | No matching open issue found in search. |

### Resource observation (not a tool-parity defect)

- Primary repo filesystem is **above the 70% target** (79.3% used) vs peer **under the 70% target** (28.8% used). Already tracked under `machinery-infra #778`; no new issue proposed.

## 5. Related merged PRs checked

The brief listed `#3029`, `#3031`, `#3040`, `#3049`, `#3050`, and `#3044`:

- `agentic-machinery/machinery` `#3029` (`MERGED`): preserve placed read-only artifacts and relay questions.
- `agentic-machinery/machinery` `#3031` (`MERGED`): supply locked browser packages and verify Sources on placed runs.
- `agentic-machinery/machinery` `#3040` (`MERGED`): provision locked browser packages for read-only placed runs.
- `agentic-machinery/machinery` `#3049` (`MERGED`): let placed writers review and take over bound PRs.
- `agentic-machinery/machinery` `#3050` (`MERGED`): provide Sources to untagged placed curriculum workers.
- `agentic-machinery/machinery` issue `#3044` (`CLOSED`, 2026-12-20): "Reviewers on server 2 can read GitHub checks and logs" (listed in brief under `MERGED-PRS-CHECKED`; it is a closed issue, not a PR).

## 6. Exact commands and census script

Run from a `machinery` checkout on each placement using the bound project runtime interpreter (`"$LU_PYTHON"`):

```bash
"$LU_PYTHON" -I census.py
```

Additional peer-only diagnostic commands used to populate section 3 and the browser smoke check:

```bash
# Drift breakdown by relative subdirectory (no absolute paths)
"$LU_PYTHON" -I -c '
import os, re, subprocess, sys
from collections import Counter
r = subprocess.run([sys.executable, "-I", "-m", "lu_machinery.agent_deploy", "--project-root", os.environ["LU_PRODUCT_ROOT"], "--check"], capture_output=True, text=True)
items = re.findall(r"output drift:\s+(\S+)", (r.stdout or "") + "\n" + (r.stderr or ""))
for k, v in sorted(Counter("/".join(it.split("/")[:2]) for it in items).items()):
    print(f"  {k}: {v}")
'

# Peer installed release_inputs() digest prefix
"$LU_PYTHON" -I -c 'from lu_machinery.agent_deploy.plan import release_inputs; print(release_inputs()[2][:12])'

# Peer Playwright + host Google Chrome smoke check (run with cwd=$LU_PRODUCT_ROOT/site; executablePath set to the PATH google-chrome binary)
node -e '
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch({ executablePath: "<google-chrome from PATH>", headless: true, args: ["--no-sandbox"] });
  const p = await b.newPage();
  await p.setContent("<title>parity</title>");
  console.log("pw_chrome_title=" + await p.title());
  await b.close();
})();
'
```

### `census.py` (SHA-256 `adce7a857bd7eb1ef655caa5c68dc079d49a046d915edb51fa1c1c19dd904884`)

```python
#!/usr/bin/env python3
"""Sanitized read-only tool census for one placement (machinery #3118)."""
from __future__ import annotations
import hashlib, importlib.metadata as meta, json, os, re, shutil, subprocess, sys, urllib.error, urllib.request
from pathlib import Path
from typing import Any

def _run(argv: list[str], *, cwd: Path | None = None, env: dict[str, str] | None = None, timeout: int = 30) -> tuple[int, str, str]:
    try:
        p = subprocess.run(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=timeout, check=False)
        return p.returncode, p.stdout, p.stderr
    except FileNotFoundError:
        return 127, "", "not_found"
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except Exception as exc:
        return 1, "", type(exc).__name__

def _ver(text: str) -> str | None:
    m = re.search(r"\bv?(\d+(?:\.\d+){1,3}(?:-[A-Za-z0-9.]+)?)\b", text)
    return m.group(1) if m else None

def _bin(name: str, args: list[str] | None = None) -> dict[str, Any]:
    exe = shutil.which(name)
    if not exe:
        return {"present": False, "version": None}
    rc, out, err = _run([exe, *(args or ["--version"])])
    return {"present": True, "exit_code": rc, "version": _ver((out or "") + "\n" + (err or "")) if rc == 0 else None}

def _claude_direct(config_dir: str | None) -> dict[str, Any]:
    env = dict(os.environ)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    rc, out, _ = _run(["claude", "auth", "status", "--json"], env=env, timeout=20)
    try:
        d = json.loads(out) if out.strip().startswith("{") else {}
    except Exception:
        d = {}
    li = d.get("loggedIn")
    return {"exit_code": rc, "logged_in": li if isinstance(li, bool) else None, "auth_method": d.get("authMethod"), "status": "pass" if rc == 0 and li is True else ("fail" if li is False else "unknown")}

def _cli_accounts() -> dict[str, Any]:
    out: dict[str, Any] = {}
    claude_rows: list[dict[str, Any]] = []
    try:
        from lu_machinery.agent_runtime.attempt_boundary import CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS, claude_accounts_file, load_claude_account_binding
        from lu_machinery.api import account_logins, claude_account_usage as cau
        out["private_usage_present"] = cau._private_usage() is not None
        cf = claude_accounts_file()
        out["claude_accounts_file_present"] = bool(cf and cf.is_file())
        for label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
            cdir = None
            if label != "a":
                try:
                    cdir = str(load_claude_account_binding(label).config_dir)
                except Exception as exc:
                    claude_rows.append({"account": label, "direct": {"status": "error", "error": type(exc).__name__}})
                    continue
            row: dict[str, Any] = {"account": label, "direct": _claude_direct(cdir)}
            try:
                raw = account_logins._claude_row(label)
                li = raw.get("logged_in")
                row["account_logins"] = {"logged_in": li, "status": "pass" if li is True else ("fail" if li is False else "unknown"), "error": raw.get("error")}
            except Exception as exc:
                row["account_logins"] = {"status": "error", "error": type(exc).__name__}
            claude_rows.append(row)
    except Exception as exc:
        claude_rows.append({"account": "probe", "status": "error", "error": type(exc).__name__})
    out["claude_accounts"] = claude_rows

    codex_rows: list[dict[str, Any]] = []
    try:
        from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS
        from lu_machinery.api import account_logins
        for label in CODEX_SUBSCRIPTION_ACCOUNTS:
            try:
                raw = account_logins._codex_row(label)
                li = raw.get("logged_in")
                codex_rows.append({"account": label, "logged_in": li, "status": "pass" if li is True else ("fail" if li is False else "unknown"), "error": raw.get("error")})
            except Exception as exc:
                codex_rows.append({"account": label, "status": "error", "error": type(exc).__name__})
    except Exception as exc:
        codex_rows.append({"account": "probe", "status": "error", "error": type(exc).__name__})
    out["codex_accounts"] = codex_rows

    agy_rows: list[dict[str, Any]] = []
    agy_exe = shutil.which("agy")
    try:
        from lu_machinery.agent_runtime.agy_accounts import LOGIN_PARTS, agy_account_home, agy_accounts_configured, configured_agy_accounts
        out["agy_accounts_file_present"] = agy_accounts_configured()
        for label in (configured_agy_accounts() or ("a",)):
            try:
                home = agy_account_home(label)
                lf = home.joinpath(*LOGIN_PARTS).is_file()
                if not agy_exe:
                    agy_rows.append({"account": label, "login_file": "present" if lf else "absent", "status": "fail", "error": "cli_absent"})
                    continue
                env = dict(os.environ)
                env["HOME"] = str(home)
                for k in ("AGY_APP_DATA_DIR", "ANTIGRAVITY_APP_DATA_DIR", "AGY_API_KEY", "AGY_TOKEN", "GEMINI_API_KEY"):
                    env.pop(k, None)
                rc, stdout, stderr = _run([agy_exe, "models"], env=env, timeout=30)
                if rc == 0 and re.search(r"^[a-z0-9][a-z0-9._-]+\t", stdout, re.M):
                    st, li = "pass", True
                elif "Please sign in" in (stdout + "\n" + stderr):
                    st, li = "fail", False
                else:
                    st, li = "unknown", None
                agy_rows.append({"account": label, "login_file": "present" if lf else "absent", "exit_code": rc, "logged_in": li, "status": st})
            except Exception as exc:
                agy_rows.append({"account": label, "status": "error", "error": type(exc).__name__})
    except Exception as exc:
        agy_rows.append({"account": "probe", "status": "error", "error": type(exc).__name__})
    out["agy_accounts"] = agy_rows
    return out

def _gh(repo_root: Path) -> dict[str, Any]:
    info = _bin("gh")
    if not info["present"]:
        return {"cli": info, "auth": "absent", "repos": {}}
    rc, _, _ = _run(["gh", "auth", "status"], timeout=20)
    auth = "pass" if rc == 0 else "fail"
    repos_out: dict[str, Any] = {}
    fleet_yaml = repo_root / "lu_machinery" / "config" / "fleet_repos.yaml"
    if fleet_yaml.is_file() and auth == "pass":
        import yaml
        data = yaml.safe_load(fleet_yaml.read_text(encoding="utf-8")) or {}
        repos = data.get("repos", data)
        for key in sorted(repos):
            entry = repos[key] or {}
            slug = entry.get("slug") or entry.get("github") or entry.get("repo")
            if not slug or "/" not in str(slug):
                repos_out[key] = {"status": "unknown", "reason": "no_slug"}
                continue
            rrc, rout, _ = _run(["gh", "repo", "view", str(slug), "--json", "viewerPermission"], timeout=20)
            perm = json.loads(rout).get("viewerPermission") if rrc == 0 else None
            repos_out[key] = {"status": "pass", "permission": perm} if rrc == 0 else {"status": "fail", "exit_code": rrc}
    return {"cli": info, "auth": auth, "repos": repos_out}

def _python_pkg(repo_root: Path, product_root: Path | None) -> dict[str, Any]:
    pkgs = ("lu-machinery", "ruff", "mypy", "pytest", "playwright", "zizmor")
    rt_pkgs = {}
    for p in pkgs:
        try:
            rt_pkgs[p] = meta.version(p)
        except meta.PackageNotFoundError:
            rt_pkgs[p] = None
    pv: dict[str, Any] = {"present": False}
    if product_root and (product_root / ".venv" / "bin" / "python").is_file():
        rc, out, _ = _run([str(product_root / ".venv" / "bin" / "python"), "-c", "import json,sys,importlib.metadata as m; ps=('lu-machinery','ruff','mypy','pytest','playwright','zizmor'); d={}; [d.__setitem__(p, (lambda x: (x.version if x else None))(next((dist for dist in [None]), None))) for p in ()]; print(json.dumps({'python':sys.version.split()[0],'packages':{p:(m.version(p) if p in {x.metadata['Name'].lower().replace('_','-') for x in m.distributions() if x.metadata.get('Name')} else None) for p in ps}}))"])
        pv = {"present": True, **(json.loads(out) if rc == 0 else {"exit_code": rc})}
    hc_path = os.environ.get("LU_HOST_CONTEXT")
    hc_rt: dict[str, Any] = {}
    if hc_path and Path(hc_path).is_file():
        hc = json.loads(Path(hc_path).read_text(encoding="utf-8"))
        rt = hc.get("runtime") or {}
        hc_rt = {"lu_machinery": rt.get("lu_machinery"), "wheel_sha256_prefix": str(rt.get("wheel_sha256", ""))[:12] or None, "private_tools_keys": sorted((hc.get("private_tools") or {}).keys())}
    pe = os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")
    return {"runtime_python": sys.version.split()[0], "runtime_packages": rt_pkgs, "product_venv": pv, "primary_repo_venv_present": (Path(pe) / ".venv" / "bin" / "python").is_file() if pe else None, "checkout_venv_present": (repo_root / ".venv" / "bin" / "python").is_file(), "host_context_runtime": hc_rt, "uv": _bin("uv")}

def _agent_deploy(product_root: Path | None) -> dict[str, Any]:
    res: dict[str, Any] = {}
    if product_root:
        res["product_descriptor_present"] = (product_root / "agents_extensions" / "deployment.v1.json").is_file()
        sp = product_root / ".deploy-state" / "agent-deploy.v1.json"
        if sp.is_file():
            st = json.loads(sp.read_text(encoding="utf-8"))
            res["product_deploy_state"] = {"present": True, "version": st.get("version"), "release_prefix": str(st.get("release", ""))[:12] or None}
        else:
            res["product_deploy_state"] = {"present": False}
        rc, out, err = _run([sys.executable, "-I", "-m", "lu_machinery.agent_deploy", "--project-root", str(product_root), "--check"], timeout=60)
        comb = (out or "") + "\n" + (err or "")
        items = re.findall(r"output drift:\s*([^\s]+)", comb)
        by_top: dict[str, int] = {}
        for it in items:
            t = it.split("/", 1)[0]
            by_top[t] = by_top.get(t, 0) + 1
        res["product_agent_deploy_check"] = {"status": "pass" if rc == 0 else "fail", "exit_code": rc, "output_drift_count": len(items), "drift_by_top_dir": dict(sorted(by_top.items())), "ownership_manifest_drift": "ownership manifest drift" in comb}
    else:
        res["product_agent_deploy_check"] = "unknown_no_product_root"
    home = Path.home()
    for k, rel in (("claude_skills", ".claude/skills"), ("codex_skills", ".codex/skills"), ("gemini_config", ".gemini/config")):
        d = home / rel
        res[k] = {"present": d.is_dir(), "entries": sum(1 for _ in d.iterdir()) if d.is_dir() else 0}
    return res

def _sources_mcp(product_root: Path | None) -> dict[str, Any]:
    if not product_root or not (product_root / ".mcp.json").is_file():
        return {"config_present": False, "lookup": "not_run"}
    try:
        srv = (json.loads((product_root / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers") or {}).get("sources")
    except Exception:
        return {"config_present": True, "config_valid": False, "lookup": "fail"}
    if not isinstance(srv, dict):
        return {"config_present": True, "sources_entry": False, "lookup": "fail"}
    url = srv.get("serverUrl") or srv.get("url")
    res: dict[str, Any] = {"config_present": True, "sources_entry": True, "transport": "http" if url else ("stdio" if srv.get("command") else "unknown")}
    if not url:
        res["lookup"] = "skipped_non_http"
        return res
    def _post(payload: dict[str, Any], sid: str | None = None) -> tuple[int, dict[str, Any], str | None]:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if sid:
            hdrs["mcp-session-id"] = sid
        req = urllib.request.Request(str(url), data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=15) as r:
            nsid = r.headers.get("mcp-session-id")
            raw = r.read().decode("utf-8", errors="replace")
            if "text/event-stream" in r.headers.get("Content-Type", ""):
                for ln in raw.splitlines():
                    if ln.startswith("data:"):
                        return r.status, json.loads(ln[5:].strip()), nsid
                return r.status, {}, nsid
            return r.status, json.loads(raw) if raw.strip() else {}, nsid
    try:
        s1, ib, sid = _post({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "tool-census", "version": "1.0"}}})
        if s1 != 200 or "error" in ib:
            return {**res, "lookup": "fail", "http_status": s1, "stage": "initialize"}
        s2, cb, _ = _post({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "verify_word", "arguments": {"word": "слово"}}}, sid)
        ok = s2 == 200 and not ((cb.get("result") or {}).get("isError") or "error" in cb) and bool((cb.get("result") or {}).get("content"))
        return {**res, "http_status": s2, "verify_word_ok": ok, "lookup": "pass" if ok else "fail"}
    except urllib.error.HTTPError as exc:
        return {**res, "lookup": "fail", "http_status": exc.code}
    except Exception as exc:
        return {**res, "lookup": "fail", "error_type": type(exc).__name__}

def _dev_and_browsers(product_root: Path | None) -> dict[str, Any]:
    res = {k: _bin(k) for k in ("node", "npm", "ruff", "mypy", "pytest", "zizmor", "google-chrome", "chromium")}
    pnp: dict[str, Any] = {}
    if product_root:
        for sub, pkgs in (("root", ("puppeteer", "playwright", "@playwright/test")), ("site", ("playwright", "@playwright/test", "puppeteer"))):
            base = product_root if sub == "root" else product_root / sub
            for pkg in pkgs:
                p = base / "node_modules" / pkg / "package.json"
                if p.is_file():
                    try:
                        pnp[f"{sub}:{pkg}"] = json.loads(p.read_text(encoding="utf-8")).get("version")
                    except Exception:
                        pnp[f"{sub}:{pkg}"] = "unreadable"
    res["product_browser_npm_packages"] = pnp
    cd = Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"]) if os.environ.get("PLAYWRIGHT_BROWSERS_PATH") else (Path.home() / ".cache" / "ms-playwright")
    if cd.is_dir():
        ns = [p.name for p in cd.iterdir() if p.is_dir()]
        res["playwright_browsers_cache"] = {"present": True, "count": len(ns), "chromium": any("chromium" in n for n in ns), "firefox": any("firefox" in n for n in ns), "webkit": any("webkit" in n for n in ns)}
    else:
        res["playwright_browsers_cache"] = {"present": False, "count": 0}
    return res

def _git_gate(repo_root: Path, product_root: Path | None) -> dict[str, Any]:
    def _one(root: Path | None) -> dict[str, Any]:
        if not root or not root.is_dir():
            return {"present": False}
        rc_hp, out_hp, _ = _run(["git", "config", "--get", "core.hooksPath"], cwd=root)
        hp_val = out_hp.strip() if rc_hp == 0 else ""
        gh_exec = (root / ".githooks" / "pre-push").is_file() and os.access(root / ".githooks" / "pre-push", os.X_OK)
        rc_gp, out_gp, _ = _run(["git", "rev-parse", "--git-path", "hooks/pre-push"], cwd=root)
        def_exec = deleg = False
        if rc_gp == 0 and out_gp.strip():
            hp = Path(out_gp.strip()) if os.path.isabs(out_gp.strip()) else root / out_gp.strip()
            if hp.is_file():
                def_exec = os.access(hp, os.X_OK)
                hd = hp.read_text(encoding="utf-8", errors="replace")[:1024]
                deleg = "delegates to the tracked hook" in hd or ".githooks/pre-push" in hd
        hp_gh = bool(hp_val and Path(hp_val).name == ".githooks")
        return {"hooks_path_set": bool(hp_val), "hooks_path_is_githooks": hp_gh, "githooks_pre_push_exec": gh_exec, "default_pre_push_exec": def_exec, "default_pre_push_delegates_to_tracked": deleg, "active": bool((hp_gh and gh_exec) or (def_exec and deleg and gh_exec))}
    return {"git": _bin("git"), "machinery_checkout": _one(repo_root), "product_root": _one(product_root)}

def _resources(repo_root: Path) -> dict[str, Any]:
    dr, dt = shutil.disk_usage(repo_root), shutil.disk_usage("/tmp")
    mem: dict[str, int] = {}
    if Path("/proc/meminfo").is_file():
        for ln in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            ps = ln.split()
            if len(ps) >= 2 and ps[0].rstrip(":") in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                mem[ps[0].rstrip(":")] = int(ps[1])
    return {"disk_repo_total_gib": round(dr.total / 1024**3, 1), "disk_repo_free_gib": round(dr.free / 1024**3, 1), "disk_repo_used_pct": round(dr.used / dr.total * 100, 1), "disk_tmp_total_gib": round(dt.total / 1024**3, 1), "disk_tmp_free_gib": round(dt.free / 1024**3, 1), "disk_tmp_used_pct": round(dt.used / dt.total * 100, 1), "mem_total_gib": round(mem.get("MemTotal", 0) / 1024**2, 1), "mem_available_gib": round(mem.get("MemAvailable", 0) / 1024**2, 1), "swap_total_gib": round(mem.get("SwapTotal", 0) / 1024**2, 1), "swap_free_gib": round(mem.get("SwapFree", 0) / 1024**2, 1), "cpu_count": os.cpu_count(), "loadavg_1m_5m_15m": [round(x, 2) for x in os.getloadavg()]}

def main() -> int:
    rr = Path.cwd()
    pe = os.environ.get("LU_PRODUCT_ROOT")
    pr = Path(pe) if pe and Path(pe).is_dir() else None
    out = {"script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(), "placement_role": "peer" if os.environ.get("LU_PLACED_LAUNCH") else "primary", "agent_clis": {k: _bin(k) for k in ("claude", "codex", "agy", "grok", "opencode")}, "cli_accounts": _cli_accounts(), "gh": _gh(rr), "python_and_pkg": _python_pkg(rr, pr), "agent_deploy": _agent_deploy(pr), "sources_mcp": _sources_mcp(pr), "dev_tools_and_browsers": _dev_and_browsers(pr), "git_push_gate": _git_gate(rr, pr), "resources": _resources(rr)}
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
```
