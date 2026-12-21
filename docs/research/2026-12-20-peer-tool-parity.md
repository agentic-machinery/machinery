# Primary vs peer placement tool census, 2026-12-20

For [#3118](https://github.com/agentic-machinery/machinery/issues/3118), AC-01 (with AC-02 summary only;
detailed mismatch proposals were sent privately to `claude-cto` and nothing was changed on either host).
AC-03 (repeatable drift-failing check) is out of scope for this document (follow-up cap: 0).

## 1. Summary

- **Method:** An allowlisted, read-only Python census script (schema `tool-census.v3`) was executed with
  `"$LU_PYTHON" -I` from a `machinery` checkout on both placements on 2026-12-20:
  - **2026-12-20T23:40:29Z** (exit 0, peer placement run) and **2026-12-20T23:41:44Z** (exit 0, primary
    placement run) using the measurement revision (`sha256: d64d425667308be4f52dd039031a0c40478f32f5afb944f37ed5f365fa21c9d4`).
  - The hardened script embedded in section 6 (`census_v3.py`)
    (`sha256: 50ef4b6a2a2d03e867857a6a7ed7ac428f4fe8bb789618894152a823b16bf194`) incorporates two
    probe-hardening fixes over the measurement revision:
    1. `core.hooksPath` is read NUL-delimited (`git config -z --type=path --get core.hooksPath`) and
       resolved relative to `git rev-parse --show-toplevel`; the resolved `pre-push` hook must match
       the tracked hook or the installer-generated delegator form (unrecognized wrappers report `None`),
       and an explicitly configured `core.hooksPath` (including empty) never falls back to default hooks.
    2. `gh` repository access reports `repo_access_status` as `untested`, `partial`, or `checked` together
       with a `repos_checked` count; only recognized GitHub `viewerPermission` values count as checked.
    3. Sources MCP completes `initialize` -> `notifications/initialized` -> `tools/call` while preserving
       `mcp-session-id` and `MCP-Protocol-Version`, and temp-disk usage reads `TMPDIR`/`TEMP`/`TMP`
       without calling `tempfile.gettempdir()` (reports `unknown` if unset).
- **Sanitization:** `census_v3.py` emits only tool presence/versions, pass/fail statuses, aggregate
  repository counts, directory-grouped deploy drift counts, minimal checkout-hook configuration status,
  and coarse resource headroom statuses. It emits no tokens, credentials, account identities, emails,
  organizations, host labels, addresses, URLs, private repository names, exact permission levels,
  private-tool keys, individual hook flags, raw storage/memory/CPU capacities, or paths outside the
  repository.
- **Read-only guarantee:** Claude subscription checks require `authMethod == "claude.ai"` and
  `apiProvider == "firstParty"` via direct `claude auth status --json` and do not call
  `account_logins._claude_row()`, which can renew an eligible login in place; binding verification is
  reported as `untested_in_readonly_census`. Fleet repository counts are computed independently of
  `gh` availability or auth (access counts are `None` with `repo_access_status: "untested"` when no
  probes succeed, and `"partial"` with `repos_checked` when only a subset succeeds).
- **Result:** All 5 agent CLIs, all 6 subscription account logins (direct CLI checks, with Claude
  `subscription_auth: true`), `gh` auth and `9 / 9` fleet repositories (readable and push-capable),
  runtime Python `3.14.10` / `lu-machinery 0.1.141`, `node 26.15.1`, `npm 11.21.3`, `uv 0.13.9`,
  `google-chrome 157.0.8103.78`, `site` Playwright `1.65.2`, Sources MCP `verify_word` lookup (HTTP 200),
  and `LU_PRODUCT_ROOT` checkout-hook configuration match across both placements.
- **Differences observed:** 4 tool/config differences (section 4; placement mapping for security/hook/rule
  items D1 and D3 is withheld from this public document and sent privately to `claude-cto`), 2 shared
  repository-lock drifts affecting both placements identically, and 1 coarse disk-utilization threshold
  difference (one placement above the 70% target, the other under it). One additional placement-specific
  account-verification observation from an earlier diagnostic was reported privately to `claude-cto`.

## 2. Side-by-side census table

Pins come from `machinery` `pyproject.toml`, `package.json`, `.python-version`, `.nvmrc`, and
`.github/workflows/pins.txt` at base commit `6fbe0666d` (`pyproject.toml` and `package.json` version
`0.1.143`), and from `LU_PRODUCT_ROOT` `pyproject.toml` / `package.json` where noted.

### Agent CLIs and accounts

| Tool / Check | Expected / Pin | Primary placement | Peer placement | Match |
| --- | --- | --- | --- | --- |
| `claude` CLI | host (min 2.1.280) | present, `2.1.353` | present, `2.1.353` | Yes |
| `codex` CLI | host | present, `0.179.0` | present, `0.179.0` | Yes |
| `agy` CLI | host (min 1.2.9) | present, `1.6.1` | present, `1.6.1` | Yes |
| `grok` CLI | host | present, `1.0.116` | present, `1.0.116` | Yes |
| `opencode` CLI | host | present, `1.19.6` | present, `1.19.6` | Yes |
| `claude_accounts.json` | present | present | present | Yes |
| `claude` account `a` (`auth status --json`, `firstParty` `claude.ai`) | subscription login | pass (`subscription_auth: true`) | pass (`subscription_auth: true`) | Yes |
| `claude` account `b` (`auth status --json`, `firstParty` `claude.ai`) | subscription login | pass (`subscription_auth: true`) | pass (`subscription_auth: true`) | Yes |
| Claude binding verification | read-only probe | `untested_in_readonly_census` | `untested_in_readonly_census` | Yes (untested) |
| `codex` account `sub` (`codex login status`) | pass | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `codex` account `b-sub` (`codex login status`) | pass | pass (`logged_in: true`) | pass (`logged_in: true`) | Yes |
| `agy_accounts.json` | present | present | present | Yes |
| `agy` account `a` (`agy models` + login file) | pass | pass (login file present) | pass (login file present) | Yes |
| `agy` account `b` (`agy models` + login file) | pass | pass (login file present) | pass (login file present) | Yes |

### GitHub CLI and fleet repository access (aggregate)

| Tool / Check | Expected / Pin | Primary placement | Peer placement | Match |
| --- | --- | --- | --- | --- |
| `gh` CLI | host | present, `2.98.0` | present, `2.98.0` | Yes |
| `gh auth status` | pass | pass | pass | Yes |
| `repo_access_status` | `checked` | `checked` | `checked` | Yes |
| `fleet_repos.yaml` readable repos | `9 / 9` | `9 / 9` | `9 / 9` | Yes |
| `fleet_repos.yaml` push-capable repos | `9 / 9` | `9 / 9` | `9 / 9` | Yes |

*Note:* The 23:40Z/23:41Z measurement revision did not emit a separate `repos_checked` field; the
hardened `census_v3.py` (section 6) adds `repos_checked` and sets
`repo_access_status` to `partial` or `untested` on incomplete or failed probes.

### Python interpreter, `lu_machinery`, and `uv`

| Tool / Check | Expected / Pin | Primary placement | Peer placement | Match |
| --- | --- | --- | --- | --- |
| Runtime Python (`$LU_PYTHON`) | `>=3.14` (`.python-version`: `3.14.10`) | `3.14.10` | `3.14.10` | Yes |
| Runtime `lu-machinery` | matching release | `0.1.141` | `0.1.141` | Yes |
| Runtime `ruff` / `mypy` / `pytest` / `playwright` / `zizmor` | runtime isolation | all absent | all absent | Yes |
| `LU_PRODUCT_ROOT/.venv` Python | `>=3.14` | present, `3.14.10` | present, `3.14.10` | Yes |
| `LU_PRODUCT_ROOT/.venv` `lu-machinery` | `==0.1.141` (product) | `0.1.141` | `0.1.141` | Yes |
| `LU_PRODUCT_ROOT/.venv` `pytest` | `>=9.1.1` (both repos) | `9.1.1` | `9.1.1` | Yes |
| `LU_PRODUCT_ROOT/.venv` `ruff` | product `>=0.17.4` / machinery `==0.15.21` | `0.17.4` | `0.17.4` | Yes (see S2) |
| `LU_PRODUCT_ROOT/.venv` `mypy` | product `>=2.1.0` / machinery `==2.4.0` | `2.1.0` | `2.1.0` | Yes (see S2) |
| `LU_PRODUCT_ROOT/.venv` `playwright` / `zizmor` | — | absent | absent | Yes |
| `machinery` checkout `.venv` | — | absent | absent | Yes |
| `LEARN_UKRAINIAN_PRIMARY_REPO_ROOT/.venv` | — | absent | absent | Yes |
| `uv` | `0.13.9` (`pins.txt`) | present, `0.13.9` | present, `0.13.9` | Yes |

### Deployed agent skills, hooks, and configuration

| Tool / Check | Expected / Pin | Result across placements | Match |
| --- | --- | --- | --- |
| `LU_PRODUCT_ROOT/agents_extensions/deployment.v1.json` | present | present on both | Yes |
| `LU_PRODUCT_ROOT/.deploy-state/agent-deploy.v1.json` matches installed runtime | `true` | one placement `true` (v1), one placement `false` (v1) | **No (D1)** |
| `lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT" --check` | pass (0 drift) | fail on both: one placement `8` drifts, one placement `124` drifts (manifest drift: `true` on both) | **No (D1)** |
| User-home `.claude/skills` entry count | — | `60` vs `2` (primary vs peer) | **No (D2)** |
| User-home `.codex/skills` entry count | — | `58` vs `1` (primary vs peer) | **No (D2)** |
| User-home `.gemini/config` entry count | — | `4` on both | Yes |

### Sources MCP

| Tool / Check | Expected / Pin | Primary placement | Peer placement | Match |
| --- | --- | --- | --- | --- |
| `LU_PRODUCT_ROOT/.mcp.json` `sources` entry | present (`http`) | present, `http` | present, `http` | Yes |
| Real lookup: `tools/call` `verify_word("слово")` | HTTP 200, non-error, content | **pass** (HTTP 200) | **pass** (HTTP 200) | Yes |

### Node, npm, Playwright/browsers, linters, and scanners

| Tool / Check | Expected / Pin | Primary placement | Peer placement | Match |
| --- | --- | --- | --- | --- |
| `node` | `26.15.1` (`pins.txt`, `engines: 26.x`) | present, `26.15.1` | present, `26.15.1` | Yes |
| `npm` | `11.21.3` (`pins.txt`) | present, `11.21.3` | present, `11.21.3` | Yes |
| `ruff` / `mypy` / `pytest` on `PATH` | (in product `.venv`) | all absent | all absent | Yes |
| `zizmor` on `PATH` | `1.31.1` (`machinery/pyproject.toml`) | present, `1.30.1` | present, `1.30.1` | Yes (see S1) |
| `google-chrome` | host Google Chrome (`stack_pins.yaml`) | present, `157.0.8103.78` | present, `157.0.8103.78` | Yes |
| `chromium` binary | not required (uses Google Chrome) | absent | absent | Yes |
| Playwright bundled browser cache | absent (policy: host Google Chrome) | absent | absent | Yes |
| `LU_PRODUCT_ROOT` `root:puppeteer` | `^26.0.0` (product `package.json`) | **`25.6.0`** | **`26.0.0`** | **No (D4)** |
| `LU_PRODUCT_ROOT` `site:playwright` | `^1.65.2` | `1.65.2` | `1.65.2` | Yes |
| `LU_PRODUCT_ROOT` `site:@playwright/test` | `^1.65.2` | `1.65.2` | `1.65.2` | Yes |

*Supplemental browser smoke check (run separately from `census_v3.py`):* in `LU_PRODUCT_ROOT/site` on
the peer placement, `playwright` `1.65.2` launched host `google-chrome` `157.0.8103.78` headless with
`--no-sandbox`, loaded `<title>parity</title>`, and returned `pw_chrome_title=parity` with exit 0.

### Git checkout hooks (configuration only; runtime push gate unverified)

| Tool / Check | Expected / Pin | Result across placements | Match |
| --- | --- | --- | --- |
| `git` | host | present, `2.53.0` on both | Yes |
| `machinery` checkout-hook configuration | consistent | differs across placements (placement mapping kept private) | **No (D3)** |
| `LU_PRODUCT_ROOT` checkout-hook configuration | consistent | configured on both | Yes |
| Runtime push-gate enforcement | separate proof | `unverified` on both | Yes (unverified) |

### Coarse resource headroom

| Metric | Primary placement | Peer placement | Notes |
| --- | --- | --- | --- |
| Repo filesystem disk status | **`above_70_pct`** | `under_70_pct` | Primary threshold tracked privately |
| Temp filesystem disk status | **`above_70_pct`** | `under_70_pct` | Same coarse threshold |
| Memory headroom | `healthy` | `healthy` | Raw capacities omitted |
| Swap headroom | `healthy` | `healthy` | Raw capacities omitted |
| CPU load status | `healthy` | `healthy` | Raw counts and load averages omitted |

## 3. `agent_deploy --check` drift grouped by directory (D1)

On both placements, `lu_machinery.agent_deploy --project-root "$LU_PRODUCT_ROOT" --check` exited `1`
with `ownership manifest drift: true`. Placement mapping is omitted because deployed outputs include
hooks and rules.

### Summary by top-level directory

| Top-level directory | Lower-drift placement | Higher-drift placement |
| --- | ---: | ---: |
| `.agent` | 2 | 32 |
| `.agents` | 0 | 17 |
| `.claude` | 2 | 28 |
| `.codex` | 2 | 15 |
| `.cursor` | 2 | 32 |
| **Total** | **8** | **124** |

### Higher-drift placement breakdown by relative subdirectory (124 total)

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

## 4. Mismatch summary (detailed proposals filed privately to `claude-cto`)

Per worker rules, this task does not open GitHub issues. Complete issue proposals (with internal
diagnostics, placement mapping, exact evidence, and duplicate-search notes) were delivered privately
to `claude-cto` via Fleet Comms.

| ID | Summary | Proposed owner | Related public issues |
| --- | --- | --- | --- |
| **D1** | `LU_PRODUCT_ROOT` `agent_deploy --check` fails on both placements (one placement's deploy state does not match installed runtime, 124 drifts; the other matches runtime, 8 drifts) | Infra / release lane | None found in `machinery` |
| **D2** | User-home `.claude/skills` and `.codex/skills` entry counts differ (`60/58` vs `2/1`; `.gemini/config` matches at `4`) | Infra / release lane | None found in `machinery` |
| **D3** | `machinery` checkout-hook configuration differs across placements (placement mapping and control details kept private; runtime push-gate enforcement remains unverified by the census) | DevOps / Infra lane | Related: `machinery #2883` |
| **D4** | `LU_PRODUCT_ROOT` `root:puppeteer` is `25.6.0` on primary vs `26.0.0` on peer (`^26.0.0` in product `package.json`) | DevOps / Infra lane | Related: `machinery #3030` |
| **S1** | Shared drift: both placements have `zizmor 1.30.1` on `PATH` vs `machinery/pyproject.toml` pin `1.31.1` | DevOps / Infra lane | None found in `machinery` |
| **S2** | Shared informational: neither placement has a `machinery`-pinned `.venv` (product `.venv` holds `ruff 0.17.4` and `mypy 2.1.0` vs `machinery` pins `0.15.21` and `2.4.0`) | DevOps / Infra lane | None found in `machinery` |

One additional placement-specific account-verification observation from an earlier diagnostic was sent
privately to `claude-cto` for triage without publishing internal security-control details. One
placement's repo and temp disk status (`above_70_pct`) is tracked privately.

## 5. Related merged PRs and issues checked

- `agentic-machinery/machinery` `#3029` (`MERGED`): preserve placed read-only artifacts and relay questions.
- `agentic-machinery/machinery` `#3031` (`MERGED`): supply locked browser packages and verify Sources on placed runs.
- `agentic-machinery/machinery` `#3040` (`MERGED`): provision locked browser packages for read-only placed runs.
- `agentic-machinery/machinery` `#3049` (`MERGED`): let placed writers review and take over bound PRs.
- `agentic-machinery/machinery` `#3050` (`MERGED`): provide Sources to untagged placed curriculum workers.
- `agentic-machinery/machinery` issue `#3044` (`CLOSED`, 2026-12-20): closed issue covering GitHub checks/logs access for placed reviewers.

## 6. Exact commands

Run from a `machinery` checkout on each placement using the bound project runtime interpreter (`"$LU_PYTHON"`):

```bash
"$LU_PYTHON" -I census_v3.py
```

Additional diagnostic commands used to populate section 3 and the browser smoke check:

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

# Playwright + host Google Chrome smoke check (cwd=$LU_PRODUCT_ROOT/site; executablePath set to the PATH google-chrome binary)
CHROME_BIN="$(command -v google-chrome)" node -e '
const { chromium } = require("playwright");
(async () => {
  const b = await chromium.launch({ executablePath: process.env.CHROME_BIN, headless: true, args: ["--no-sandbox"] });
  const p = await b.newPage();
  await p.setContent("<title>parity</title>");
  console.log("pw_chrome_title=" + await p.title());
  await b.close();
})();
'
```

### Hardened `census_v3.py` (`sha256: 50ef4b6a2a2d03e867857a6a7ed7ac428f4fe8bb789618894152a823b16bf194`)

```python
#!/usr/bin/env python3
"""Sanitized, allowlisted read-only tool census for one placement (machinery #3118).

Emits only tool presence/versions, pass/fail statuses, aggregate repository counts,
directory-grouped deploy drift counts, minimal checkout-hook configuration status,
and coarse resource headroom statuses. Never calls login-renewal helpers; never
prints tokens, account identities, host names, addresses, URLs, private repo keys,
exact permission levels, private-tool keys, individual hook flags, raw capacities,
or paths outside the repository.
"""

from __future__ import annotations

import hashlib
import importlib.metadata as meta
import json
import os
import re
import shutil
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any


def _run(
    argv: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 30,
) -> tuple[int, str, str]:
    try:
        proc = subprocess.run(
            argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
        return proc.returncode, proc.stdout, proc.stderr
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
    return {
        "present": True,
        "status": "pass" if rc == 0 else "fail",
        "version": _ver((out or "") + "\n" + (err or "")) if rc == 0 else None,
    }


def _claude_status_from_output(rc: int, out: str) -> dict[str, Any]:
    """Require claude.ai firstParty subscription auth, matching account_logins._claude_row."""
    try:
        data = json.loads(out) if out.strip().startswith("{") else {}
    except Exception:
        data = {}
    logged_in = data.get("loggedIn")
    is_sub = data.get("authMethod") == "claude.ai" and data.get("apiProvider") == "firstParty"
    if rc == 0 and logged_in is True and is_sub:
        status = "pass"
    elif logged_in is False or (rc == 0 and logged_in is True and not is_sub):
        status = "fail"
    else:
        status = "unknown"
    return {
        "logged_in": logged_in if isinstance(logged_in, bool) else None,
        "subscription_auth": is_sub if isinstance(logged_in, bool) and logged_in else None,
        "status": status,
    }


def _claude_direct(config_dir: str | None) -> dict[str, Any]:
    env = dict(os.environ)
    if config_dir:
        env["CLAUDE_CONFIG_DIR"] = config_dir
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    rc, out, _ = _run(["claude", "auth", "status", "--json"], env=env, timeout=20)
    return _claude_status_from_output(rc, out)


def _cli_accounts() -> dict[str, Any]:
    out: dict[str, Any] = {
        "claude_binding_verification": "untested_in_readonly_census",
    }
    claude_rows: list[dict[str, Any]] = []
    try:
        from lu_machinery.agent_runtime.attempt_boundary import (
            CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS,
            claude_accounts_file,
            load_claude_account_binding,
        )

        cf = claude_accounts_file()
        out["claude_accounts_file_present"] = bool(cf and cf.is_file())
        for label in CLAUDE_SUBSCRIPTION_ACCOUNT_LABELS:
            cdir = None
            if label != "a":
                try:
                    cdir = str(load_claude_account_binding(label).config_dir)
                except Exception:
                    claude_rows.append(
                        {"account": label, "logged_in": None, "subscription_auth": None, "status": "error"}
                    )
                    continue
            claude_rows.append({"account": label, **_claude_direct(cdir)})
    except Exception:
        claude_rows.append({"account": "probe", "logged_in": None, "subscription_auth": None, "status": "error"})
    out["claude_accounts"] = claude_rows

    codex_rows: list[dict[str, Any]] = []
    try:
        from lu_machinery.agent_runtime.codex_accounts import CODEX_SUBSCRIPTION_ACCOUNTS
        from lu_machinery.api import account_logins

        for label in CODEX_SUBSCRIPTION_ACCOUNTS:
            try:
                raw = account_logins._codex_row(label)
                logged_in = raw.get("logged_in")
                codex_rows.append(
                    {
                        "account": label,
                        "logged_in": logged_in if isinstance(logged_in, bool) else None,
                        "status": "pass" if logged_in is True else ("fail" if logged_in is False else "unknown"),
                    }
                )
            except Exception:
                codex_rows.append({"account": label, "logged_in": None, "status": "error"})
    except Exception:
        codex_rows.append({"account": "probe", "logged_in": None, "status": "error"})
    out["codex_accounts"] = codex_rows

    agy_rows: list[dict[str, Any]] = []
    agy_exe = shutil.which("agy")
    try:
        from lu_machinery.agent_runtime.agy_accounts import (
            LOGIN_PARTS,
            agy_account_home,
            agy_accounts_configured,
            configured_agy_accounts,
        )

        out["agy_accounts_file_present"] = agy_accounts_configured()
        for label in configured_agy_accounts() or ("a",):
            try:
                home = agy_account_home(label)
                lf = home.joinpath(*LOGIN_PARTS).is_file()
                if not agy_exe:
                    agy_rows.append({"account": label, "login_file_present": lf, "logged_in": None, "status": "fail"})
                    continue
                env = dict(os.environ)
                env["HOME"] = str(home)
                for key in (
                    "AGY_APP_DATA_DIR",
                    "ANTIGRAVITY_APP_DATA_DIR",
                    "AGY_API_KEY",
                    "AGY_TOKEN",
                    "GEMINI_API_KEY",
                ):
                    env.pop(key, None)
                rc, stdout, stderr = _run([agy_exe, "models"], env=env, timeout=30)
                if rc == 0 and re.search(r"^[a-z0-9][a-z0-9._-]+\t", stdout, re.M):
                    status, logged_in = "pass", True
                elif "Please sign in" in (stdout + "\n" + stderr):
                    status, logged_in = "fail", False
                else:
                    status, logged_in = "unknown", None
                agy_rows.append({"account": label, "login_file_present": lf, "logged_in": logged_in, "status": status})
            except Exception:
                agy_rows.append({"account": label, "logged_in": None, "status": "error"})
    except Exception:
        agy_rows.append({"account": "probe", "logged_in": None, "status": "error"})
    out["agy_accounts"] = agy_rows
    return out


def _gh(repo_root: Path) -> dict[str, Any]:
    """Count configured fleet repos independently of gh availability or auth."""
    slugs: list[str | None] | None = None
    fleet_yaml = repo_root / "lu_machinery" / "config" / "fleet_repos.yaml"
    if fleet_yaml.is_file():
        try:
            import yaml

            data = yaml.safe_load(fleet_yaml.read_text(encoding="utf-8")) or {}
            repos = data.get("repos", data) if isinstance(data, dict) else None
            if isinstance(repos, dict):
                slugs = []
                for key in sorted(repos):
                    entry = repos[key] if isinstance(repos[key], dict) else {}
                    slug = entry.get("slug") or entry.get("github") or entry.get("repo")
                    slugs.append(str(slug) if slug and "/" in str(slug) else None)
        except Exception:
            slugs = None
    total = len(slugs) if slugs is not None else None

    info = _bin("gh")
    if not info["present"]:
        return {
            "cli": info,
            "auth": "absent",
            "repo_access_status": "untested",
            "repos_total": total,
            "repos_checked": 0,
            "repos_readable": None,
            "repos_push_capable": None,
        }
    rc, _, _ = _run(["gh", "auth", "status"], timeout=20)
    if rc != 0:
        return {
            "cli": info,
            "auth": "fail",
            "repo_access_status": "untested",
            "repos_total": total,
            "repos_checked": 0,
            "repos_readable": None,
            "repos_push_capable": None,
        }
    if not slugs:
        return {
            "cli": info,
            "auth": "pass",
            "repo_access_status": "untested",
            "repos_total": total,
            "repos_checked": 0,
            "repos_readable": None,
            "repos_push_capable": None,
        }

    checked = readable = push_capable = 0
    for slug in slugs:
        if not slug:
            continue
        rrc, rout, _ = _run(["gh", "repo", "view", slug, "--json", "viewerPermission"], timeout=20)
        if rrc != 0:
            continue
        try:
            payload = json.loads(rout)
        except Exception:
            continue
        if not isinstance(payload, dict) or "viewerPermission" not in payload:
            continue
        perm = payload["viewerPermission"]
        if not isinstance(perm, str) or perm not in {"ADMIN", "MAINTAIN", "WRITE", "TRIAGE", "READ"}:
            continue
        checked += 1
        readable += 1
        if perm in {"ADMIN", "MAINTAIN", "WRITE"}:
            push_capable += 1

    if checked == 0:
        status = "untested"
        out_readable: int | None = None
        out_push: int | None = None
    elif checked < len(slugs):
        status = "partial"
        out_readable = readable
        out_push = push_capable
    else:
        status = "checked"
        out_readable = readable
        out_push = push_capable

    return {
        "cli": info,
        "auth": "pass",
        "repo_access_status": status,
        "repos_total": total,
        "repos_checked": checked,
        "repos_readable": out_readable,
        "repos_push_capable": out_push,
    }


def _python_pkg(repo_root: Path, product_root: Path | None) -> dict[str, Any]:
    pkgs = ("lu-machinery", "ruff", "mypy", "pytest", "playwright", "zizmor")
    rt_pkgs: dict[str, str | None] = {}
    for pkg in pkgs:
        try:
            rt_pkgs[pkg] = meta.version(pkg)
        except meta.PackageNotFoundError:
            rt_pkgs[pkg] = None

    pv: dict[str, Any] = {"present": False}
    if product_root and (product_root / ".venv" / "bin" / "python").is_file():
        probe = (
            "import json, sys, importlib.metadata as m\n"
            "ps = ('lu-machinery', 'ruff', 'mypy', 'pytest', 'playwright', 'zizmor')\n"
            "names = {d.metadata['Name'].lower().replace('_', '-') for d in m.distributions() if d.metadata.get('Name')}\n"
            "print(json.dumps({'python': sys.version.split()[0], 'packages': {p: (m.version(p) if p in names else None) for p in ps}}))\n"
        )
        rc, out, _ = _run([str(product_root / ".venv" / "bin" / "python"), "-c", probe])
        if rc == 0:
            try:
                pv = {"present": True, **json.loads(out)}
            except Exception:
                pv = {"present": True, "status": "error"}
        else:
            pv = {"present": True, "status": "error"}

    primary_env = os.environ.get("LEARN_UKRAINIAN_PRIMARY_REPO_ROOT")
    return {
        "runtime_python": sys.version.split()[0],
        "runtime_packages": rt_pkgs,
        "product_venv": pv,
        "primary_repo_venv_present": (Path(primary_env) / ".venv" / "bin" / "python").is_file()
        if primary_env
        else None,
        "checkout_venv_present": (repo_root / ".venv" / "bin" / "python").is_file(),
        "uv": _bin("uv"),
    }


def _agent_deploy(product_root: Path | None) -> dict[str, Any]:
    res: dict[str, Any] = {}
    if product_root:
        res["product_descriptor_present"] = (product_root / "agents_extensions" / "deployment.v1.json").is_file()
        installed_release: str | None = None
        try:
            from lu_machinery.agent_deploy.plan import release_inputs

            installed_release = release_inputs()[2]
        except Exception:
            installed_release = None
        sp = product_root / ".deploy-state" / "agent-deploy.v1.json"
        if sp.is_file():
            try:
                st = json.loads(sp.read_text(encoding="utf-8"))
                state_release = st.get("release") if isinstance(st, dict) else None
                res["product_deploy_state"] = {
                    "present": True,
                    "version": st.get("version") if isinstance(st, dict) else None,
                    "matches_installed_runtime": (
                        bool(state_release and installed_release and state_release == installed_release)
                        if installed_release is not None
                        else None
                    ),
                }
            except Exception:
                res["product_deploy_state"] = {"present": True, "status": "error", "matches_installed_runtime": None}
        else:
            res["product_deploy_state"] = {"present": False, "matches_installed_runtime": False}

        rc, out, err = _run(
            [sys.executable, "-I", "-m", "lu_machinery.agent_deploy", "--project-root", str(product_root), "--check"],
            timeout=60,
        )
        comb = (out or "") + "\n" + (err or "")
        items = re.findall(r"output drift:\s*([^\s]+)", comb)
        by_top: dict[str, int] = {}
        for item in items:
            top = item.split("/", 1)[0]
            by_top[top] = by_top.get(top, 0) + 1
        res["product_agent_deploy_check"] = {
            "status": "pass" if rc == 0 else "fail",
            "output_drift_count": len(items),
            "drift_by_top_dir": dict(sorted(by_top.items())),
            "ownership_manifest_drift": "ownership manifest drift" in comb,
        }
    else:
        res["product_agent_deploy_check"] = "unknown_no_product_root"

    home = Path.home()
    for key, rel in (
        ("claude_skills_count", ".claude/skills"),
        ("codex_skills_count", ".codex/skills"),
        ("gemini_config_count", ".gemini/config"),
    ):
        directory = home / rel
        res[key] = sum(1 for _ in directory.iterdir()) if directory.is_dir() else 0
    return res


def _sources_mcp(product_root: Path | None) -> dict[str, Any]:
    if not product_root or not (product_root / ".mcp.json").is_file():
        return {"config_present": False, "lookup": "not_run"}
    try:
        srv = (json.loads((product_root / ".mcp.json").read_text(encoding="utf-8")).get("mcpServers") or {}).get(
            "sources"
        )
    except Exception:
        return {"config_present": True, "sources_entry": False, "lookup": "fail"}
    if not isinstance(srv, dict):
        return {"config_present": True, "sources_entry": False, "lookup": "fail"}
    url = srv.get("serverUrl") or srv.get("url")
    res: dict[str, Any] = {
        "config_present": True,
        "sources_entry": True,
        "transport": "http" if url else ("stdio" if srv.get("command") else "unknown"),
    }
    if not url:
        res["lookup"] = "skipped_non_http"
        return res

    def _post(
        payload: dict[str, Any],
        sid: str | None = None,
        protocol_version: str | None = None,
    ) -> tuple[int, dict[str, Any], str | None]:
        hdrs = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
        if sid:
            hdrs["mcp-session-id"] = sid
        if protocol_version:
            hdrs["MCP-Protocol-Version"] = protocol_version
        req = urllib.request.Request(str(url), data=json.dumps(payload).encode("utf-8"), headers=hdrs, method="POST")
        with urllib.request.urlopen(req, timeout=15) as resp:
            nsid = resp.headers.get("mcp-session-id")
            raw = resp.read().decode("utf-8", errors="replace")
            if "text/event-stream" in resp.headers.get("Content-Type", ""):
                for line in raw.splitlines():
                    if line.startswith("data:"):
                        return resp.status, json.loads(line[5:].strip()), nsid
                return resp.status, {}, nsid
            return resp.status, json.loads(raw) if raw.strip() else {}, nsid

    try:
        s1, ib, sid = _post(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "tool-census", "version": "3.0"},
                },
            }
        )
        init_result = ib.get("result")
        if s1 != 200 or "error" in ib or not isinstance(init_result, dict):
            return {**res, "lookup": "fail", "http_status": s1}
        negotiated = init_result.get("protocolVersion")
        proto = negotiated if isinstance(negotiated, str) and negotiated else None
        sn, nb, _ = _post({"jsonrpc": "2.0", "method": "notifications/initialized"}, sid, proto)
        if sn not in (200, 202, 204) or "error" in nb:
            return {**res, "lookup": "fail", "http_status": sn}
        s2, cb, _ = _post(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "verify_word", "arguments": {"word": "слово"}},
            },
            sid,
            proto,
        )
        ok = (
            s2 == 200
            and not ((cb.get("result") or {}).get("isError") or "error" in cb)
            and bool((cb.get("result") or {}).get("content"))
        )
        return {**res, "http_status": s2, "verify_word_ok": ok, "lookup": "pass" if ok else "fail"}
    except urllib.error.HTTPError as exc:
        return {**res, "lookup": "fail", "http_status": exc.code}
    except Exception as exc:
        return {**res, "lookup": "fail", "error_type": type(exc).__name__}


def _dev_and_browsers(product_root: Path | None) -> dict[str, Any]:
    res: dict[str, Any] = {
        key: _bin(key) for key in ("node", "npm", "ruff", "mypy", "pytest", "zizmor", "google-chrome", "chromium")
    }
    pnp: dict[str, str | None] = {}
    if product_root:
        for sub, pkgs in (
            ("root", ("puppeteer", "playwright", "@playwright/test")),
            ("site", ("playwright", "@playwright/test", "puppeteer")),
        ):
            base = product_root if sub == "root" else product_root / sub
            for pkg in pkgs:
                path = base / "node_modules" / pkg / "package.json"
                if path.is_file():
                    try:
                        pnp[f"{sub}:{pkg}"] = json.loads(path.read_text(encoding="utf-8")).get("version")
                    except Exception:
                        pnp[f"{sub}:{pkg}"] = "unreadable"
    res["product_browser_npm_packages"] = pnp
    cache_dir = (
        Path(os.environ["PLAYWRIGHT_BROWSERS_PATH"])
        if os.environ.get("PLAYWRIGHT_BROWSERS_PATH")
        else (Path.home() / ".cache" / "ms-playwright")
    )
    res["playwright_browsers_cache_present"] = cache_dir.is_dir() and any(p.is_dir() for p in cache_dir.iterdir())
    return res


_DELEGATOR_RE = re.compile(
    r"\A#!/usr/bin/env bash\n"
    r"# generated by scripts/install_git_hooks\.sh \u2014 delegates to the tracked hook in the CURRENT worktree\n"
    r"set -euo pipefail\n"
    r"hook_context=\"\$\([^\n;|&$`]+ -I -B -m lu_machinery\.host_context shell --require-checkout\)\" \|\| exit 2\n"
    r"eval \"\$hook_context\"\n"
    r"root=\"\$worktree_root\"\n"
    r"hook=\"\$root/\.githooks/pre-push\"\n"
    r"if \[\[ ! -x \"\$hook\" \]\]; then\n"
    r"  echo \"Git hook error: tracked hook is missing or not executable: \$hook\" >&2\n"
    r"  exit 1\n"
    r"fi\n"
    r"exec \"\$hook\" \"\$@\"\n?\Z"
)


def _is_installer_delegator(hook: Path) -> bool:
    if not hook.is_file():
        return False
    text = hook.read_text(encoding="utf-8", errors="replace")
    return bool(_DELEGATOR_RE.fullmatch(text))


def _eval_hook(hook: Path, tracked_hook: Path, tracked_exec: bool) -> bool | None:
    if not hook.is_file() or not os.access(hook, os.X_OK):
        return False
    if hook == tracked_hook:
        return True
    if _is_installer_delegator(hook):
        return tracked_exec
    return None


def _git_checkout_hooks(repo_root: Path, product_root: Path | None) -> dict[str, Any]:
    """Emit only aggregate configuration status; keep individual hook flags private."""

    def _one(root: Path | None) -> dict[str, Any]:
        if not root or not root.is_dir():
            return {"present": False, "checkout_hook_configured": None, "runtime_push_gate": "unverified"}
        rc_top, out_top, _ = _run(["git", "rev-parse", "--show-toplevel"], cwd=root)
        top_val = out_top.removesuffix("\n")
        if rc_top != 0 or not top_val:
            return {"present": True, "checkout_hook_configured": None, "runtime_push_gate": "unverified"}
        toplevel = Path(top_val).resolve(strict=False)
        tracked_hook = (toplevel / ".githooks" / "pre-push").resolve(strict=False)
        tracked_exec = tracked_hook.is_file() and os.access(tracked_hook, os.X_OK)

        rc_hp, out_hp, _ = _run(["git", "config", "-z", "--type=path", "--get", "core.hooksPath"], cwd=toplevel)
        configured: bool | None
        if rc_hp == 0:
            hp_val = out_hp.removesuffix("\0")
            if not hp_val:
                configured = False
            else:
                hp_path = Path(hp_val)
                hooks_dir = (hp_path if hp_path.is_absolute() else (toplevel / hp_path)).resolve(strict=False)
                resolved_hook = (hooks_dir / "pre-push").resolve(strict=False)
                configured = _eval_hook(resolved_hook, tracked_hook, tracked_exec)
        elif rc_hp == 1:
            rc_gp, out_gp, _ = _run(["git", "rev-parse", "--git-path", "hooks/pre-push"], cwd=root)
            gp_val = out_gp.removesuffix("\n")
            if rc_gp == 0 and gp_val:
                gp_path = Path(gp_val)
                def_hook = (gp_path if gp_path.is_absolute() else (root / gp_path)).resolve(strict=False)
                configured = _eval_hook(def_hook, tracked_hook, tracked_exec)
            else:
                configured = False
        else:
            configured = None
        return {
            "present": True,
            "checkout_hook_configured": configured,
            "runtime_push_gate": "unverified",
        }

    return {
        "git": _bin("git"),
        "machinery_checkout": _one(repo_root),
        "product_root": _one(product_root),
    }


def _resources(repo_root: Path) -> dict[str, Any]:
    dr = shutil.disk_usage(repo_root)
    repo_pct = (dr.used / dr.total) * 100 if dr.total else 100.0
    tmp_dir: Path | None = None
    for env_key in ("TMPDIR", "TEMP", "TMP"):
        raw = os.environ.get(env_key)
        if raw and Path(raw).is_dir():
            tmp_dir = Path(raw)
            break
    tmp_status: str
    if tmp_dir is not None:
        dt = shutil.disk_usage(tmp_dir)
        tmp_pct = (dt.used / dt.total) * 100 if dt.total else 100.0
        tmp_status = "under_70_pct" if tmp_pct < 70.0 else "above_70_pct"
    else:
        tmp_status = "unknown"
    mem: dict[str, int] = {}
    if Path("/proc/meminfo").is_file():
        for line in Path("/proc/meminfo").read_text(encoding="utf-8").splitlines():
            parts = line.split()
            if len(parts) >= 2 and parts[0].rstrip(":") in ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree"):
                mem[parts[0].rstrip(":")] = int(parts[1])
    mem_total = mem.get("MemTotal", 0)
    mem_avail = mem.get("MemAvailable", 0)
    swap_total = mem.get("SwapTotal", 0)
    swap_free = mem.get("SwapFree", 0)
    cpus = os.cpu_count() or 1
    load1 = os.getloadavg()[0]
    return {
        "disk_repo_status": "under_70_pct" if repo_pct < 70.0 else "above_70_pct",
        "disk_tmp_status": tmp_status,
        "mem_status": "healthy" if (mem_total and mem_avail / mem_total >= 0.15) else "low",
        "swap_status": "healthy" if (not swap_total or swap_free / swap_total >= 0.15) else "low",
        "cpu_load_status": "healthy" if load1 <= cpus * 1.5 else "high",
    }


def main() -> int:
    repo_root = Path.cwd()
    prod_env = os.environ.get("LU_PRODUCT_ROOT")
    product_root = Path(prod_env) if prod_env and Path(prod_env).is_dir() else None
    out = {
        "schema_version": "tool-census.v3",
        "script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "agent_clis": {key: _bin(key) for key in ("claude", "codex", "agy", "grok", "opencode")},
        "cli_accounts": _cli_accounts(),
        "gh": _gh(repo_root),
        "python_and_pkg": _python_pkg(repo_root, product_root),
        "agent_deploy": _agent_deploy(product_root),
        "sources_mcp": _sources_mcp(product_root),
        "dev_tools_and_browsers": _dev_and_browsers(product_root),
        "git_checkout_hooks": _git_checkout_hooks(repo_root, product_root),
        "resources": _resources(repo_root),
    }
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
```
