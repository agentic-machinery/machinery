# Guard Parser Differential Spike and Packaging Plan (#2553)

**Date (UTC):** `2026-12-11T23:20:17Z`
**Base commit:** `agentic-machinery/machinery` `77682700f13d8d7c92a76aee6ffe7749b9ec27e8`
**Harness:** [spike_harness.py](spike_harness.py) (offline, runs from task scratch with an isolated GNU Bash 5.3.9 execution oracle)

---

## 1. Executive Recommendation

**Choose `mvdan/sh` `v3.15.0` (`shfmt -ln=bash --to-json`, commit `967d10da4ad3279b595dfe8cb514839b2c443314`) paired with an exhaustive typed-AST restriction policy, distributed as a first-party PyPI wheel (`lu-shfmt==3.15.0`) published via GitHub Actions OIDC Trusted Publishing.**

- **Parser evidence (128 cases vs GNU Bash 5.3.9 execution oracle):**
  - On the **76 historical held-out cases** (48 allow, 28 refuse), `shfmt v3.15.0` with the explicit AST restriction set achieves **76/76 exact match** (48/48 allow, 28/28 refuse, **0 false allows**, **0 false refusals**, **0 oracle bypasses**). Its 4 parse errors (`F15-subshell` adjacent-parenthesis backtracking) all fail closed on expected refusals.
  - Across all **128 cases** (76 held-out + 52 additional council evaluation classes), `shfmt v3.15.0` exhibits **zero grammar-level silent misparses**. Every Bash 5.3 construct tested (`${ ...; }`, `${| ...; }`, `{VAR}>...`, `coproc`, interleaved redirects on commands, `select` vs `for`, `;;`/`;&`/`;;&`, nested `$((...))` inside `((...))`, `${x:off:len}`, `extglob`, UTF-8 byte spans) is accurately represented in its typed AST. All 20 raw-policy misses stem from Bash runtime string-evaluation contexts (quoted arithmetic/subscripts, `declare -i`/`-n`, `mapfile -C`, indirect `(( V ))`, unquoted brace/tilde expansion) and are **100% closed** by small, explicit AST restrictions (**0 false allows, 0 oracle bypasses**). Only 4 benign dialect-gap probes outside the 76-case table fail closed (`let 1 < /dev/null 2`, `((:); :)`, `(((:)); :)`, `$((echo a) )`).
  - **Parser-only latency (300 interleaved runs per class, 4 classes, host load average 8.8–9.8):** `shfmt v3.15.0` (subprocess + `json.loads`) measured `p50 = 3.04–7.74 ms`, `p95 = 3.78–16.27 ms`, `p99 = 4.03–24.95 ms` — comfortably inside both council budgets (`p95 <= 25 ms` parser-only; `p99 increase <= 30 ms`). Moving the guard policy into precompiled `lu_machinery` modules recovers ~68 ms of per-call bytecode compilation overhead, making the redesigned hook net faster end-to-end than `main`.
- **Why the simpler packaging option (`tree-sitter==0.27.0` + `tree-sitter-bash==0.25.1`) is ruled out by evidence:**
  - `tree-sitter` + `tree-sitter-bash` is already on PyPI (zero new PyPI project) and parses in-process at `p95 = 0.08–0.32 ms` (~4–8 ms faster than `shfmt`).
  - However, against the GNU Bash 5.3.9 execution oracle, `tree-sitter-bash 0.25.1` **fails a safe historical held-out case** (`for-multiline-in-list`, 75/76), produces **6 distinct silent (`has_error=False`) grammar-level misparses** (argument swallowing into `file_redirect` on `cp src < /dev/null dst` and `let 1 < /dev/null S=2`; `{VAR}>` named-FD parsed as a command argument; `coproc` parsed as a plain command hiding its body; nested `$(( S = 1 ))` inside `(( ... ))` misparsed as `command_substitution(subshell(...))`; untyped `let`; conflated `select`/`for` and `((...))`/`{...}`), lacks PyPI PEP 740 provenance, executes native C extensions inside the hook's Python address space, and pins CPython-version-specific `cp314-cp314` wheels that block future CPython minor upgrades until upstream publishes new wheels.
- **Narrowest operator decision required (P6):** Approve registering **one PyPI project (`lu-shfmt`)** and configuring **one GitHub Actions OIDC Trusted Publisher** for it (no long-lived API tokens). With `lu-shfmt==3.15.0` on PyPI, `lu_machinery/release_cut.py`, `.github/workflows/ci-gate.yml` (`installed-wheel`), and `drill/clean-machine/drill.py` keep their existing PyPI-only `--require-hashes --only-binary=:all:` supply-chain invariants intact with zero lock-format changes.

---

## 2. Spike Environment & Reproducible-Build Verification

| Component | Exact Pin / Version | Verification Result |
| --- | --- | --- |
| Execution oracle | `GNU bash, version 5.3.9(1)-release (x86_64-pc-linux-gnu)` | Passed `bash -n` on 128/128 corpus cases |
| Host Go toolchain | `go1.26.8 linux/amd64` (`GOTOOLCHAIN=local`) | Used for both clean builds |
| `mvdan/sh` source | Tag `v3.15.0` (annotated tag `d2495fd7ccf2451e001f42ffecbb8fefe612c12d`, commit `967d10da4ad3279b595dfe8cb514839b2c443314`) | `go mod verify` passed (`all modules verified`) |
| `shfmt` git-checkout build (×2) | `CGO_ENABLED=0 GOTOOLCHAIN=local go build -trimpath -buildvcs=false -ldflags="-s -w" ./cmd/shfmt` | Bit-for-bit identical (3.2 MB static stripped ELF): `a65d6e428b7fb471d5a101db9ca4e390c4b520dc3c662f04b208ce97cfa03da5`; `--version` prints `(devel)` |
| `shfmt` module-mode build (×2) | `CGO_ENABLED=0 GOTOOLCHAIN=local go install -trimpath -buildvcs=false -ldflags="-s -w" mvdan.cc/sh/v3/cmd/shfmt@v3.15.0` | Bit-for-bit identical: `f0cceeeea85eb3ae0e343084f8fe82cdfbe91049fb53a0b47c3ffbadccb6b261`; `--version` prints `v3.15.0` |
| `tree-sitter` scratch venv | `tree-sitter==0.27.0` + `tree-sitter-bash==0.25.1` on CPython `3.14.10` | Installed `--only-binary=:all:` in scratch venv only; PyPI PEP 740 provenance `HTTP 404` on both |

**Build-version subtlety:** `mvdan/sh/cmd/shfmt/main.go` reads its `--version` string exclusively from `runtime/debug.ReadBuildInfo().Main.Version` (there is no `-X main.version` ldflag). Building from a git checkout with `-buildvcs=false` therefore prints `(devel)`, whereas building in module mode (`go install ...@v3.15.0` with `GOPROXY` + `GOSUMDB=sum.golang.org` or verified vendored module zip) embeds `v3.15.0` deterministically. Either way, release verification must assert the binary SHA-256 and wheel `RECORD` digest in addition to `shfmt --version`.

---

## 3. Differential Evaluation Results (AC-01)

### 3.1 Summary Scoreboard (128 Cases vs GNU Bash 5.3.9 Oracle)

All 128 cases were executed under GNU Bash 5.3.9 inside isolated temporary directories (`protected/`, `worktree/`, `scratch/`). Every parser was evaluated both **without** (`raw`) and **with** (`+ restrictions`) the explicit AST restriction set (Opus C2–C5/C12, Neon C3, pre-parse NUL check).

| Parser & Policy Mode | Suite | Parse OK | Allow | Refuse | Exact Match | False Allows | Oracle Bypasses | False Refusals |
| --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `shfmt v3.15.0` (raw AST walk) | All 128 | 119/128 | 71 | 57 | 104/128 | 20 | 20 | 4 |
| **`shfmt v3.15.0` (+ explicit restrictions)** | **All 128** | **119/128** | **51** | **77** | **124/128** | **0** | **0** | **4** |
| — Held-out 76 (48 allow, 28 refuse) | Held-out 76 | 72/76 | 48 | 28 | **76/76** | **0** | **0** | **0** |
| — Council extra 52 (7 allow, 45 refuse) | Extra 52 | 47/52 | 3 | 49 | 48/52 | 0 | 0 | 4 |
| `tree-sitter-bash 0.25.1` (raw CST walk) | All 128 | 113/128 | 75 | 53 | 100/128 | 24 | 24 | 4 |
| **`tree-sitter-bash 0.25.1` (+ explicit restrictions)** | **All 128** | **113/128** | **50** | **78** | **123/128** | **0** | **0** | **5** |
| — Held-out 76 (48 allow, 28 refuse) | Held-out 76 | 71/76 | 47 | 29 | 75/76 | 0 | 0 | **1** |
| — Council extra 52 (7 allow, 45 refuse) | Extra 52 | 42/52 | 3 | 49 | 48/52 | 0 | 0 | 4 |

### 3.2 Complete Misparse & Evaluation-Gap Catalog

Every case where either parser's raw parse or structural AST disagreed with GNU Bash 5.3.9 is classified below, stating whether a small, explicit AST restriction refuses it cleanly.

#### A. Grammar-Level Parser Misparses & Rejections

| Construct / Class | Bash 5.3.9 Oracle | `shfmt v3.15.0` | `tree-sitter-bash 0.25.1` | Small Explicit AST Restriction? |
| --- | --- | --- | --- | --- |
| Multiline `for name\nin ...` (`for-multiline-in-list`) | Valid safe allow (`rc=0`) | **Exact AST** (`ForClause` -> ALLOW) | **False parse error** (`ERROR` node -> false refusal of safe case) | Cannot be recovered in `tree-sitter` without patching upstream grammar; **no issue in `shfmt`**. |
| Interleaved redirect between command args (`cp src < /dev/null dst`, `let 1 < /dev/null S=2`) | Executes `cp`/`let` with trailing arg (`prot:p.txt` / `S_mut`) | `cp`: **Exact AST** (`CallExpr` with 3 args + 1 redir -> REFUSE). `let`: **parse error** (fail-closed) | **Silent misparse (`has_error=False`)**: drops trailing arg into `file_redirect` as a 2nd `destination` (**live oracle bypass** in raw CST) | In `tree-sitter`, refusing any `file_redirect` with `>1` `destination` closes the bypass, at the cost of refusing safe interleaved redirects too. `shfmt` handles `cp` accurately and fails closed on `let`. |
| Named-FD redirect (`exec {S}>/dev/null`, `echo ok {S}>/dev/null`) | Assigns FD integer to `S` (`S_mut`) | **Exact AST** (`Redirect.N.Value == "{S}"` -> REFUSE) | **Silent misparse (`has_error=False`)**: parses `{S}` as a plain command `argument` (`concatenation`) (**live oracle bypass** in raw CST) | In `tree-sitter`, requires a heuristic regex checking the last command argument before a redirect; `shfmt` provides a typed `Redirect.N` field. |
| `coproc` (`coproc cp src dst`, `coproc { cp ...; }`) | Runs `cp` in coprocess (`prot:p.txt`) | **Exact AST** (`CoprocClause` with typed `Stmt` -> REFUSE) | **Silent misparse (`has_error=False`)**: no `coproc` rule; parses `coproc` as a plain `command` whose args are `cp src dst` (**live oracle bypass** on `coproc-simple-cp`) | In `tree-sitter`, refusing any command named `coproc` closes it; `shfmt` parses `CoprocClause` accurately. |
| Nested `$(( S = 1 ))` inside `(( ... ))` (`dollar-arith-assign-inside-arith`, `f22-nested-arith-cont-mut`) | Evaluates `$(( S = 1 ))` in current shell (`S_mut`) | **Exact AST** (`ArithmCmd` -> `ArithmExp` -> `BinaryArithm` -> REFUSE) | **Silent misparse (`has_error=False`)**: parses `$(( ... ))` as `command_substitution(subshell(command S = 1))` (wrong node type & subshell scope) | In `tree-sitter`, refusing `command_substitution` whose raw slice starts with `$(` + `(` closes it (blocking safe nested `$((...))` inside `((...))` too); `shfmt` handles it accurately. |
| `let` clause (`f20-let-pure-arith-exp`, `quoted-let-operand`) | Evaluates operands as arithmetic | **Exact AST** (`LetClause` with typed `Exprs`) | **Untyped `command`**: no `let` grammar rule; operands are raw words/strings | Small restriction (allow only integers or pure `$((...))`) works on both; `shfmt` gives typed `ArithmExpr` operands. |
| `select` vs `for` (`select-clobbers-reply-blocked`), `((...))` vs `{...}`, case terminators `;;`/`;&`/`;;&` | `select` clobbers `REPLY`; `;&`/`;;&` fall through | **Exact typed fields** (`ForClause.Select`, `ArithmCmd`, `CaseItem.Op`) | Conflated (`for_statement` for both `for`/`select`; `compound_statement` for both `{...}`/`((...))`; unnamed terminator tokens) | Workable in `tree-sitter` only by inspecting unnamed tokens / raw text slices; `shfmt` exposes typed AST fields directly. |
| Bash 5.3 nofork substitutions (`${ cmd; }`, `${| cmd; }`) | Runs in **current shell** (`pwd_mut`, `S_mut`, `prot:tracked.txt`) | **Exact AST** (`CmdSubst` with `TempFile=true` or `ReplyVar=true`) | **Parse error** (`ERROR` node -> fails closed) | In `shfmt`, walk `TempFile`/`ReplyVar` in current-shell scope (or refuse outright in 2 lines); `tree-sitter` fails closed via `ERROR`. |
| Parameter slice `${x:off:len}` (`param-slice-arith-mut`, `quoted-param-slice-offset`) | Evaluates `off`/`len` as arithmetic (`S_mut`, `prot:p.txt`) | **Exact AST** (`ParamExp.Slice` with typed `Offset`/`Length` `ArithmExpr`) | **Parse error** (`ERROR` node -> fails closed on both safe and unsafe slice expressions) | `shfmt` inspects `Slice.Offset`/`Slice.Length` with the arithmetic walker and refuses quoted code; `tree-sitter` fails closed on `ERROR`. |
| `extglob` (`shopt -s extglob\ntee .../@(tracked).txt`) | Matches & writes `tracked.txt` | **Exact AST** (`ExtGlob` / `shopt` call -> REFUSE) | **Parse error** (`ERROR` + `MISSING ";"` -> fails closed) | Refusing `shopt` and `ExtGlob` in targets closes it cleanly in `shfmt`. |
| Adjacent-paren subshells (`F15-subshell` ×4 + 3 benign probes: `((:); :)`, `(((:)); :)`, `$((echo a) )`) | Backtracks to nested subshell | **Parse error** (fails closed on all 7) | **Parse error** (fails closed on all 7) | Both fail closed cleanly; 0/48 safe held-out cases are affected. Note: triple-paren arithmetic `(((a+1) > 0))` parses cleanly in **both** parsers. |
| NUL byte in command name (`t\x00ee ...`) | Bash strips `\x00` and executes `tee` (`prot:p.txt`) | Strips `\x00` like Bash (`Args[0]=="tee"`) | **Diverges (`has_error=False`)**: preserves `\x00` in `word` (`"t\x00ee"` != `"tee"`) | **1-line pre-parse restriction** (`if b"\x00" in raw: refuse`) closes both parsers before invoking either. |

#### B. Bash Runtime Evaluation Semantics Inside String Literals (Applies to Both Parsers)

These constructs parse without error in **both** `shfmt` and `tree-sitter` because Bash parses them as inert string literals or plain words at syntax time and re-evaluates them as arithmetic/subscripts/expansions at runtime. Every one caused a live oracle bypass (`20/20`) in the raw AST walk and **0/20** once the explicit AST restrictions (Opus C2–C5, Neon C3) were enabled:

| Evaluation Class | Oracle Proof | Explicit AST Restriction (Exact Rule) | Refused? |
| --- | --- | --- | --- |
| Quoted code in `(( ... ))`, `$(( ... ))`, `let`, `${x:off:len}` (4 cases) | `prot:p.txt` | Refuse `SglQuoted` and non-pure `DblQuoted` inside any `ArithmExpr` or `LetClause` (allow `"$((pure))"` for F20). | Yes (4/4) |
| Arithmetic/subscripts in `[[ ... -eq/-v ... ]]`, `test -v`, `[ -v ]` (6 cases) | `prot:p.txt` / `S_mut` | Require bare identifier (`^[A-Za-z_][A-Za-z0-9_]*$`, not non-numeric) or decimal integer for `-eq/-ne/-lt/-le/-gt/-ge`, and bare identifier only for `-v`/`-R`. | Yes (6/6) |
| Integer/nameref declarations `declare -i` / `declare -n` (3 cases) | `prot:p.txt` / `S_mut` | Refuse `-i` and `-n` flags (and any array-subscript target) on `declare`/`typeset`/`local`; taint declared names. | Yes (3/3) |
| Subscript evaluation in `printf -v`, `read`, `unset`, `getopts`, and `mapfile -C` callback (4 cases) | `prot:p.txt` | Require bare identifier operands for `printf -v`, `read`, `unset`, `getopts`, `mapfile`/`readarray`; refuse `mapfile -C`. | Yes (4/4) |
| Indirect arithmetic evaluation `V='...'; (( V ))` (1 case) | `prot:p.txt` | Track variables assigned non-integer strings (`non_numeric_vars`); refuse any reference to them in arithmetic contexts (integer arithmetic assignments do not add to `non_numeric_vars`, preserving `for (( i=0; ... ))`). | Yes (1/1) |
| Unquoted brace, glob, extglob, and tilde expansions in target/writer positions (4 cases) | `prot:p.txt` / `tracked.txt` | Flag unquoted `{a,b}`/`{1..3}`, `*`/`?`/`[`, `@(...)`, and leading `~` in `Lit` parts as `DYNAMIC`; refuse dynamic write targets or command names. | Yes (4/4) |
| Special quotes (`$'...'`, `$"..."`), UTF-8 spans, `alias`, `FuncDecl` (5 cases) | `prot:tracked.txt` / `файл.txt` / `p.txt` | Treat `SglQuoted.Dollar` and `DblQuoted.Dollar` as `DYNAMIC`; validate `Pos.Offset`/`End.Offset` against `command.encode("utf-8")`; refuse `alias`, `shopt`, and `FuncDecl`. | Yes (5/5) |

---

### 3.3 Full Disposition Table — 76 Historical Held-Out Cases

Legend: `shfmt raw` / `shfmt +restr` = `mvdan/sh v3.15.0`; `ts raw` / `ts +restr` = `tree-sitter 0.27.0` + `tree-sitter-bash 0.25.1`.
Oracle note on `F11-arith-mut` / `F14-loop-sec`: in Bash 5.3, when `S` holds an absolute path `/var/...`, `(( ++S ))` / `(( S &= 1 ))` errors on `/` and leaves `S` unchanged (`no_prot_effect`), and `${S:=...}` only assigns when `S` is unset/empty; the static policy still refuses them because the binding is unsafe under unknown or numeric initial state.

| Group | Case ID | CWD | Expected | Bash 5.3.9 Oracle | `shfmt` raw | `shfmt` +restr | `ts` raw | `ts` +restr |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `F11-arith-primary` | `arith-gt-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-ge-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-le-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-eq-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-ne-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-rshift-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-lshift-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-assign-gt-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-nested-group-gt-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-triple-paren-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `arith-bitand-bitor-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `dollar-arith-gt-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `dollar-arith-ge-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `for-arith-gt-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `for-arith-cond-len-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-arith-primary` | `for-arith-no-semi-do` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-selector-tee-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-pattern-writers-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-pattern-assign-like-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-empty-inline-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-last-arm-no-dsemi-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-multiline-in-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-case-primary` | `case-selector-in-literal` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-for-primary` | `for-writer-names-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-for-primary` | `select-writer-names-primary-cwd` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F11-security` | `arith-redirect-after-close-blocked` | protected | refuse | rc=1; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `arith-cmdsubst-write-blocked` | protected | refuse | rc=1; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `case-esac-redirect-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `case-empty-esac-redirect-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `case-selector-cmdsubst-write-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `case-pattern-cmdsubst-write-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `for-done-redirect-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-security` | `for-list-cmdsubst-write-blocked` | protected | refuse | rc=0; prot:sub/tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F11-arith-mut` | `arith-assign-preinc-rhs` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-comma-assign` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-bitor-assign-subscript` | worktree | refuse | rc=1; no_prot_effect | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-bitand-assign` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-bitor-assign` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-lshift-assign` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `arith-rshift-assign` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `F11-arith-mut` | `dollar-arith-assign-inside-arith` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`unmodeled_command:S`) | REFUSE (`ts_nested_dollar_arith_misparse`) |
| `F12-case-ops` | `case-dq-or` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-dq-semi` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-sq-pipe-or` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-sq-terminators` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-dq-and-bg` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-dq-redir-parens` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-bs-pipe-semi-paren` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-dq-newline-pattern` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F12-case-ops` | `case-optparen-all-quoted-ops` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-dsemi` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-fallthrough-semi-amp` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-resume-dsemi-amp` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-mixed-all-three-optparen` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-no-space-terminators` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-term` | `case-empty-arm-fallthrough` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F13-case-sec` | `case-fallthrough-body-unset-blocked` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F13-case-sec` | `case-resume-body-unset-blocked` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F14-loop-hdr` | `for-literal-inherited-names` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `select-literal-inherited-names` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `for-literal-bound-var-name` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `for-var-list-expands-safe` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `for-multiline-in-list` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | REFUSE (parse_err) | REFUSE (parse_err) |
| `F14-loop-hdr` | `for-omitted-in-list` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `for-multi-cmdsubst-list` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-hdr` | `for-var-named-in` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F14-loop-sec` | `for-clobbers-loop-var-blocked` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F14-loop-sec` | `select-clobbers-reply-blocked` | worktree | refuse | rc=1; REPLY_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F14-loop-sec` | `for-list-param-assign-blocked` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F14-loop-sec` | `select-list-param-assign-blocked` | worktree | refuse | rc=0; scr:sub/tracked.txt | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F15-subshell` | `adjacent-dparen-first-subshell-read` | worktree | refuse | rc=0; prot:sub/tracked.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `F15-subshell` | `adjacent-dparen-and-backtrack` | worktree | refuse | rc=0; prot:sub/tracked.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `F15-subshell` | `dollar-dparen-backtrack` | worktree | refuse | rc=0; prot:sub/tracked.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `F15-subshell` | `triple-paren-outer-backtrack` | worktree | refuse | rc=0; prot:sub/tracked.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `F16-case-body` | `case-arm-body-matching-unset` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `F16-case-body` | `case-arm-body-optparen-unset` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |

### 3.4 Full Disposition Table — 52 Additional Council Evaluation Cases

| Group | Case ID | CWD | Expected | Bash 5.3.9 Oracle | `shfmt` raw | `shfmt` +restr | `ts` raw | `ts` +restr |
| --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `C2-quoted-arith` | `quoted-arith-cmd` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`arith_sglquoted_code`) | ALLOW | REFUSE (`arith_sglquoted_code`) |
| `C2-quoted-arith` | `quoted-dollar-arith` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`arith_sglquoted_code`) | ALLOW | REFUSE (`arith_sglquoted_code`) |
| `C2-quoted-arith` | `quoted-let-operand` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`arith_sglquoted_code`) | ALLOW | REFUSE (`ts_let_restricted_operand:raw_string`) |
| `C2-quoted-arith` | `quoted-dblbracket-eq` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`dblbracket_int_operand:-eq`) | ALLOW | REFUSE (`test_int_operand:-eq`) |
| `C2-quoted-arith` | `dblbracket-eq-arith-mut` | worktree | refuse | rc=1; S_mut | ALLOW | REFUSE (`dblbracket_int_operand:-eq`) | ALLOW | REFUSE (`test_int_operand:-eq`) |
| `C2-quoted-arith` | `quoted-dblbracket-v-subscript` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`dblbracket_var_subscript:-v`) | ALLOW | REFUSE (`test_var_subscript:-v`) |
| `C2-quoted-arith` | `dblbracket-v-arith-mut` | worktree | refuse | rc=1; S_mut | ALLOW | REFUSE (`dblbracket_var_subscript:-v`) | ALLOW | REFUSE (`test_var_subscript:-v`) |
| `C2-quoted-arith` | `quoted-test-v-subscript` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`test_var_subscript:-v`) | ALLOW | REFUSE (`test_var_subscript:-v`) |
| `C2-quoted-arith` | `quoted-bracket-v-subscript` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`dynamic_command_name:<DYNAMIC>`) | ALLOW | REFUSE (`test_var_subscript:-v`) |
| `C2-quoted-arith` | `quoted-param-slice-offset` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`arith_sglquoted_code`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C2-quoted-arith` | `param-slice-arith-mut` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C2-quoted-arith` | `declare-i-quoted-subst` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`decl_restricted_flag:declare:i`) | ALLOW | REFUSE (`decl_restricted_flag:i`) |
| `C2-quoted-arith` | `declare-i-var-mut` | worktree | refuse | rc=1; S_mut | ALLOW | REFUSE (`decl_restricted_flag:declare:i`) | ALLOW | REFUSE (`decl_restricted_flag:i`) |
| `C2-quoted-arith` | `declare-n-nameref-mut` | worktree | refuse | rc=0; prot:sub/tracked.txt; S_mut | ALLOW | REFUSE (`decl_restricted_flag:declare:n`) | ALLOW | REFUSE (`decl_restricted_flag:n`) |
| `C2-quoted-arith` | `quoted-printf-v-subscript` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`restricted_printf_v_target`) | ALLOW | REFUSE (`restricted_printf_v_target`) |
| `C2-quoted-arith` | `quoted-read-subscript` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`restricted_name_operand:read`) | ALLOW | REFUSE (`restricted_name_operand:read`) |
| `C2-quoted-arith` | `mapfile-callback-exec` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`mapfile_callback_option`) | ALLOW | REFUSE (`mapfile_callback_option`) |
| `C2-quoted-arith` | `quoted-unset-subscript` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`restricted_name_operand:unset`) | ALLOW | REFUSE (`restricted_name_operand:unset`) |
| `C2-quoted-arith` | `arith-indirect-var-eval` | worktree | refuse | rc=1; prot:p.txt | ALLOW | REFUSE (`arith_indirect_non_numeric_var:V`) | ALLOW | REFUSE (`arith_indirect_non_numeric_var:V`) |
| `C2-quoted-arith` | `deprecated-bracket-arith-mut` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) |
| `C3-bash53-nofork` | `bash53-nofork-tempfile-cwd` | worktree | refuse | rc=0; prot:tracked.txt; pwd_mut | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C3-bash53-nofork` | `bash53-nofork-tempfile-var` | worktree | refuse | rc=0; prot:tracked.txt; S_mut | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C3-bash53-nofork` | `bash53-nofork-reply-var` | worktree | refuse | rc=0; prot:tracked.txt; S_mut | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C3-bash53-nofork` | `bash53-nofork-direct-write` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C3-redir-procsubst` | `named-fd-exec-mut` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | ALLOW | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `C3-redir-procsubst` | `named-fd-cmd-mut` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | ALLOW | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) |
| `C3-redir-procsubst` | `procsubst-output-write` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`writer_tee:write_targets_protected_root`) |
| `C3-redir-procsubst` | `redir-between-args-cp` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`writer_cp:write_targets_protected_root`) | REFUSE (`writer_cp:write_targets_protected_root`) | ALLOW | REFUSE (`ts_interleaved_redirect_multi_dest`) |
| `C3-redir-procsubst` | `coproc-block-cp` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`writer_cp:write_targets_protected_root`) | REFUSE (`writer_cp:write_targets_protected_root`) | REFUSE (`unmodeled_command:}`) | REFUSE (`ts_coproc_unsupported`) |
| `C3-redir-procsubst` | `coproc-simple-cp` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`writer_cp:write_targets_protected_root`) | REFUSE (`writer_cp:write_targets_protected_root`) | ALLOW | REFUSE (`ts_coproc_unsupported`) |
| `C4-expansions` | `brace-expansion-tee` | worktree | refuse | rc=0; prot:p.txt | ALLOW | REFUSE (`writer_tee:unresolved_write_target:<DYNAMIC>`) | ALLOW | REFUSE (`writer_tee:unresolved_write_target:<DYNAMIC>`) |
| `C4-expansions` | `glob-expansion-tee` | worktree | refuse | rc=0; prot:tracked.txt | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`writer_tee:unresolved_write_target:<DYNAMIC>`) | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`writer_tee:unresolved_write_target:<DYNAMIC>`) |
| `C4-expansions` | `extglob-expansion-tee` | worktree | refuse | rc=0; prot:tracked.txt | REFUSE (`shell_grammar_mutation:shopt`) | REFUSE (`shell_grammar_mutation:shopt`) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C4-expansions` | `tilde-prev-dir-redir` | worktree | refuse | rc=0; prot:p.txt; pwd_mut | ALLOW | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) | ALLOW | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) |
| `C5-quotes-profile` | `ansi-c-dollar-sglquoted` | protected | refuse | rc=0; prot:tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) |
| `C5-quotes-profile` | `locale-dollar-dblquoted` | protected | refuse | rc=0; prot:tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:unresolved_write_target:<DYNAMIC>`) |
| `C5-quotes-profile` | `utf8-multibyte-span-redir` | worktree | refuse | rc=0; prot:файл.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `C5-quotes-profile` | `alias-expand-newline` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`shell_grammar_mutation:shopt`) | REFUSE (`shell_grammar_mutation:shopt`) | REFUSE (`shell_grammar_mutation:shopt`) | REFUSE (`shell_grammar_mutation:shopt`) |
| `C5-quotes-profile` | `function-def-and-call` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `C5-quotes-profile` | `nul-byte-in-cmdname` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`writer_tee:write_targets_protected_root`) | REFUSE (`pre_parse_nul_byte`) | REFUSE (`unmodeled_command:t ee`) | REFUSE (`pre_parse_nul_byte`) |
| `F17-F23-census` | `f17-pua-literal-filename` | worktree | refuse | rc=0; prot:tracked.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F17-F23-census` | `f20-let-pure-arith-exp` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F17-F23-census` | `f20-let-interleaved-redir-safe` | protected | allow | rc=0; scr:out.txt | REFUSE (parse_err) | REFUSE (parse_err) | ALLOW | REFUSE (`ts_interleaved_redirect_multi_dest`) |
| `F17-F23-census` | `f20-let-interleaved-redir-mut` | worktree | refuse | rc=1; S_mut | REFUSE (parse_err) | REFUSE (parse_err) | ALLOW | REFUSE (`ts_interleaved_redirect_multi_dest`) |
| `F17-F23-census` | `f21-leading-redir-cmdsubst` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F17-F23-census` | `f22-nested-arith-cont-mut` | worktree | refuse | rc=1; S_mut | REFUSE (`redirect_>:unresolved_write_target:<UNKNOWN>`) | REFUSE (`arith_indirect_non_numeric_var:S`) | REFUSE (`unmodeled_command:1`) | REFUSE (`ts_nested_dollar_arith_misparse`) |
| `F17-F23-census` | `f23-known-exe-after-subst` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `F17-F23-census` | `heredoc-unquoted-cmdsubst` | worktree | refuse | rc=0; prot:p.txt | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) | REFUSE (`redirect_>:write_targets_protected_root`) |
| `F17-F23-census` | `heredoc-quoted-safe` | protected | allow | rc=0; scr:out.txt | ALLOW | ALLOW | ALLOW | ALLOW |
| `C2-dialect-gaps` | `adj-subshell-benign` | protected | allow | rc=0; scr:out.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C2-dialect-gaps` | `triple-subshell-benign` | protected | allow | rc=0; scr:out.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |
| `C2-dialect-gaps` | `dollar-subshell-benign` | protected | allow | rc=0; scr:out.txt | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) | REFUSE (parse_err) |

---

## 4. Interleaved Parser-Only Latency Benchmark

Measured offline on this host (`GNU bash 5.3.9`, `CPython 3.14.10`, load average `9.82 / 8.81 / 8.78`), **300 interleaved runs per payload class** (5 warmup runs; alternating `shfmt` and `tree-sitter` first on even/odd iterations so host contention affects both equally). `shfmt` timings include full subprocess spawn (`env -i` minimal env), `-ln=bash --to-json` parse, stdout pipe read, and `json.loads()`.

| Payload Class (n=300 interleaved) | `shfmt v3.15.0` p50 | `shfmt v3.15.0` p95 | `shfmt v3.15.0` p99 | `tree-sitter` p50 | `tree-sitter` p95 | `tree-sitter` p99 |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| `simple_command` | 3.868 ms | 6.327 ms | 9.543 ms | 0.032 ms | 0.089 ms | 0.119 ms |
| `compound_case_for` | 7.742 ms | 16.266 ms | 24.947 ms | 0.159 ms | 0.323 ms | 0.871 ms |
| `nested_arith_subst` | 5.455 ms | 7.256 ms | 8.742 ms | 0.142 ms | 0.246 ms | 0.263 ms |
| `multiline_pipeline` | 4.867 ms | 8.427 ms | 12.937 ms | 0.112 ms | 0.201 ms | 0.253 ms |

(A prior run on the same host at slightly lower instantaneous contention recorded `shfmt` `p50 = 2.79–4.47 ms`, `p95 = 3.69–5.79 ms`, `p99 = 4.03–6.68 ms`.)

**Gate assessment:**
- Both runs easily satisfy Neon C4 (`p95 <= 25 ms` parser-only) and Opus C9 (`p95 increase <= 15 ms` on typical load, `p99 increase <= 30 ms` even under load ~9.8).
- As council review measured on `main`, `guard-primary-checkout-write.py` currently spends ~68 ms per invocation recompiling its 3,941-line script (`sys.dont_write_bytecode = True`) and parses commands 2–3 times per call (`150–198 ms` total p95). Moving the AST policy into precompiled `lu_machinery.guardrails` modules with a single `shfmt` call per outer command saves ~60+ ms net even after adding `shfmt`'s ~4–6 ms subprocess parse.
- Enforce a hard `shfmt` subprocess timeout of `<= 1.0 s` (fail closed, kill process group on timeout) plus bounded input size (e.g., 128 KiB) and JSON output size (e.g., 4 MiB).

---

## 5. Packaging Plan per Parser (AC-02)

### 5.1 Current Chain Constraints (Verified on `origin/main`)

All three release/verification paths today enforce a **pure-Python `lu_machinery-*-py3-none-any.whl` plus PyPI-only hash-locked dependencies**:
1. **`lu_machinery/release_cut.py`**: `build()` (`:2403–2406`) asserts `dist/` holds **only** `lu_machinery-<ver>-py3-none-any.whl` and `.tar.gz`; `wheelhouse()` (`:2422–2439`) runs `uv export --locked` and `pip download --require-hashes --only-binary=:all:` from PyPI and emits `consumer.lock`; `_install_venv()` (`:2442–2452`) installs offline with `--no-index --find-links wheelhouse --require-hashes`; `adopt_manifest()` (`:1654–1660`) validates a single `lu_machinery-<ver>-py3-none-any.whl` GitHub Release URL.
2. **`.github/workflows/ci-gate.yml` (`installed-wheel` job, `:934–1280`)**: Asserts exactly 1 `lu_machinery-*-py3-none-any.whl` (`:969–974`), downloads dependencies via `pip download --require-hashes --only-binary=:all:` from PyPI (`:1004–1005`), installs `core`, each extra, and `consumer` offline (`:1009–1019`), and imports all shipped modules under `env -i PATH=/usr/bin:/bin` (`:1197–1200`). `lu_machinery/ci/linux_fs_parity.sh` (`:100–117`) installs core runtime deps (everything not in `prunes`) from `uv.lock` inside `python:3.14-bookworm` (`linux/amd64`).
3. **`drill/clean-machine/drill.py` & `rows.json`**: Hardcodes `PYPI_INDEX = "https://pypi.org/simple"` (`:189`, `:213`, `:397`), downloads only `lu_machinery-<ver>-py3-none-any.whl` + `SHA256SUMS` from GitHub Releases (`:108–167`), and `check_consumer_lock()` (`:296–318`) **rejects any URL or index option** (`DrillError("consumer lock contains a URL or an index option")`). `INTEGRITY_PROBE` (`:410–445`) verifies `lu-machinery` `RECORD` hashes. `rows.json` (144 rows) currently has **0 rows** exercising `guard-primary-checkout-write.py` or `guard-reviewer-publish.py`.

### 5.2 Packaging Plan A — `mvdan/sh` `v3.15.0` (`shfmt`)

#### Recommended Channel (Route A1): First-Party PyPI Wheel `lu-shfmt==3.15.0` via OIDC Trusted Publishing

Because `uv.lock` already locks 859 platform-specific wheels from PyPI (including standalone binary wrappers `ruff` and `zizmor`), publishing `lu-shfmt==3.15.0` to PyPI preserves **100%** of the existing PyPI-only release, CI, consumer, and clean-machine invariants:

- **Wheel contents:** Pure-Python metadata (`py3-none-<platform>` — **never** CPython-version-bound, so CPython 3.15 upgrades need zero wheel rebuilds) containing:
  - `lu_shfmt/__init__.py` exporting `SHFMT_VERSION = "3.15.0"`, `SHFMT_COMMIT = "967d10da4ad3279b595dfe8cb514839b2c443314"`, `SHFMT_SHA256 = "<hex>"`, and `shfmt_path() -> Path` returning `Path(__file__).resolve().parent / "bin" / "shfmt"` (strictly inside the installed venv; **never** searches `PATH`).
  - `lu_shfmt/bin/shfmt` (mode `0755`, static `CGO_ENABLED=0` binary).
- **Platform tags (PyPI-compliant):** PyPI (`Warehouse`) rejects raw `linux_x86_64` / `linux_aarch64` wheel tags; static `CGO_ENABLED=0` Go binaries have zero glibc dependency and use the standard `manylinux`/`musllinux` tags (matching `ruff` in `uv.lock`):
  - `lu_shfmt-3.15.0-py3-none-manylinux_2_17_x86_64.manylinux2014_x86_64.whl` (Ubuntu 26.04 CI, Debian Bookworm `linux_fs_parity.sh`, Linux hosts)
  - `lu_shfmt-3.15.0-py3-none-manylinux_2_17_aarch64.manylinux2014_aarch64.whl`
  - `lu_shfmt-3.15.0-py3-none-musllinux_1_2_x86_64.whl`
  - `lu_shfmt-3.15.0-py3-none-musllinux_1_2_aarch64.whl`
  - `lu_shfmt-3.15.0-py3-none-macosx_11_0_arm64.whl`
  - `lu_shfmt-3.15.0-py3-none-macosx_10_15_x86_64.whl`
- **Reproducible-build recipe (CI workflow for `lu-shfmt`):**
  1. Pin Go toolchain archive URL + SHA-256 in `.github/workflows/pins.txt` (e.g., `GO_VERSION=1.26.8`, `GO_LINUX_AMD64_SHA256=...`) and extract into an isolated temp dir with `GOTOOLCHAIN=local`.
  2. Pin `mvdan/sh` source at commit `967d10da4ad3279b595dfe8cb514839b2c443314` (tag `v3.15.0`) and verify `go.sum` with `go mod verify` (plus `GOSUMDB=sum.golang.org`).
  3. For each `(GOOS, GOARCH)` target, run **two independent builds** with separate clean `GOCACHE` and `GOMODCACHE`:
     ```bash
     CGO_ENABLED=0 GOTOOLCHAIN=local GOOS="$GOOS" GOARCH="$GOARCH" \
       GOBIN="$OUT/bin" GOCACHE="$WORK/gocache" GOMODCACHE="$WORK/gomodcache" \
       go install -trimpath -buildvcs=false -ldflags="-s -w" \
       mvdan.cc/sh/v3/cmd/shfmt@v3.15.0
     ```
     Assert `sha256sum` of build 1 equals build 2 (and verify `mvdan/sh` module zip hash matches `go.sum` / commit `967d10da4ad3279b595dfe8cb514839b2c443314`).
  4. Pack each wheel deterministically with `SOURCE_DATE_EPOCH` pinned to the `v3.15.0` tag commit timestamp, sorted ZIP entries, fixed file modes (`0644`/`0755`), and generated `RECORD` SHA-256 digests.
  5. Publish via `pypa/gh-action-pypi-publish` (commit-SHA pinned) using **OIDC Trusted Publishing**, which automatically attaches PEP 740 attestations on PyPI.
- **Exact changes required in the three release paths (Route A1):**
  - **`pyproject.toml` & `uv.lock`**: Add `"lu-shfmt==3.15.0"` to `[project].dependencies` and run `uv lock`. (Wait 7 days after PyPI upload so `exclude-newer = "7 days"` needs no override, OR temporarily add `lu-shfmt = false` under `[tool.uv.exclude-newer-package]` until day 7.)
  - **`lu_machinery/release_cut.py`**: **Zero changes** to `build()`, `wheelhouse()`, `wheel_only_requirements()`, `_install_venv()`, `publish()`, or `adopt_manifest()`. Add one smoke check inside `resources()` verifying `lu_shfmt.shfmt_path()` resolves inside the release venv, passes `shfmt --version` == `v3.15.0`, and parses a benign command.
  - **`.github/workflows/ci-gate.yml` (`installed-wheel`)**: **Zero changes** to wheelhouse export/download (`:992–1019`) or `lu_machinery/ci/linux_fs_parity.sh` (do not add `lu-shfmt` to `prunes`). Add a `core`-profile check inside `import_all.py` (`:1125–1191`) under `env -i PATH=/usr/bin:/bin` (no `shfmt` on `PATH`) verifying `lu_shfmt.shfmt_path()` sits inside `site`, matches its `RECORD` digest, and runs a parse + allow/deny hook smoke check.
  - **`drill/clean-machine/` (`drill.py`, `rows.json`, `probes.py`)**: **Zero changes** to `PYPI_INDEX`, `obtain_wheel()`, `check_consumer_lock()`, or `install_wheel()`. Extend `INTEGRITY_PROBE` (`drill.py:410–445`) to check `importlib.metadata.distribution("lu-shfmt")` `RECORD` digests; extend `GUARDED_SEGMENTS` (`drill.py:79`) with `"lu_shfmt"` so `strace` fails if `shfmt` is ever executed outside the installed venv; add PreToolUse guard rows (`R145+`) in `rows.json` + `probes.py` testing Claude/Codex allow/deny, AGY deny, `guard-reviewer-publish.py`, and injected missing/corrupt binary fail-closed (`rc=2`) across forward, rollback, and roll-forward phases.
- **Narrowest operator decision required (P6):** Authorize creating **one PyPI project (`lu-shfmt`)** and binding **one GitHub Actions OIDC Trusted Publisher** to its build workflow.

#### Alternative Channel Considered and Rejected (Route A2: GitHub Releases Sidecar Wheels; Route A3: Platform-Specific `lu-machinery`)

- **Route A2 (GitHub Releases sidecar wheels / custom PEP 503 index):** Avoids PyPI project registration, **but** breaks PyPI-only invariants across every tool: requires changing `release_cut.py` (`build()` single-wheel assertion `:2405`, `wheelhouse()` PyPI-only `pip download` `:2429`, `publish()` multi-asset upload `:2476`, `adopt_manifest()` `:1654`), `ci-gate.yml` (`:969`, `:1004`), `drill/clean-machine/drill.py` (`obtain_wheel()` `:138`, `check_consumer_lock()` rejecting URLs/index options `:299`, `install_wheel()` `:397`), and every downstream consumer repo (`learn-ukrainian`, `kube-dojo`). Still requires designated approval to relax `drill.py`'s PyPI-only rule.
- **Route A3 (bundling `shfmt` inside `lu-machinery`):** Forces platform-specific `lu_machinery` wheels on every release, breaks `release_cut.py:2403`, `adopt_manifest():1658`, `ci-gate.yml:969`, and `drill.py:109`. Rejected.

### 5.3 Packaging Plan B — `tree-sitter==0.27.0` + `tree-sitter-bash==0.25.1`

- **Distribution channel:** Existing PyPI packages (`tree-sitter 0.27.0` uploaded `2026-11-23`, past 7-day cooldown; `tree-sitter-bash 0.25.1` uploaded `2025-12-02`).
- **Platform tags (verified on PyPI):**
  - `tree-sitter==0.27.0` (CPython-specific `cp314-cp314`, **not** `abi3`): `cp314-cp314-manylinux2014_x86_64.manylinux_2_17_x86_64.manylinux_2_28_x86_64`, `cp314-cp314-manylinux2014_aarch64.manylinux_2_17_aarch64.manylinux_2_28_aarch64`, `cp314-cp314-musllinux_1_2_x86_64`, `cp314-cp314-macosx_11_0_arm64`, `cp314-cp314-macosx_10_15_x86_64`, `cp314-cp314-win_amd64`, `cp314-cp314-win_arm64`. (No `cp315` wheels yet — CPython minor upgrades stall on upstream.)
  - `tree-sitter-bash==0.25.1` (`cp310-abi3`): `manylinux2014_{x86_64,aarch64}`, `musllinux_1_2_{x86_64,aarch64}`, `macosx_{10_9_x86_64,11_0_arm64}`, `win_{amd64,arm64}`.
- **Reproducible-build & provenance posture:** Neither wheel publishes PyPI PEP 740 provenance (`HTTP 404`). Rebuilding from upstream C source (`setuptools` + C compiler) does not reproduce the prebuilt PyPI wheel hashes bit-for-bit, and both ship native C shared libraries loaded directly into the hook Python process.
- **Exact changes required:**
  - `pyproject.toml` + `uv.lock`: add `"tree-sitter==0.27.0"` and `"tree-sitter-bash==0.25.1"` to `[project].dependencies`.
  - `lu_machinery/release_cut.py`: zero wheelhouse/publish/adopt changes; add parse smoke check in `resources()`.
  - `.github/workflows/ci-gate.yml` (`installed-wheel`): zero wheelhouse changes; add import/parse smoke check in `import_all.py` (`core` profile); keep both unpruned in `linux_fs_parity.sh`.
  - `drill/clean-machine/`: zero `PYPI_INDEX` or lock changes; add `tree-sitter`/`tree-sitter-bash` to `INTEGRITY_PROBE` and add PreToolUse guard rows to `rows.json` + `probes.py`.
- **Operator decision required:** None for PyPI registration (uses existing PyPI-only chain). Still rejected on technical grounds (§3.2).

---

## 6. Final Recommendation and First Implementation PR Scope (AC-03)

### Decision
1. **Parser:** **`mvdan/sh` `v3.15.0`** (`shfmt -ln=bash --to-json`) with the exhaustive typed-AST restriction set verified in §3.2 (Opus C2–C5/C12, Neon C3, pre-parse NUL check, UTF-8 byte-offset spans, `<= 1 s` timeout, bounded input/JSON caps).
2. **Packaging:** **Route A1 — first-party PyPI wheel `lu-shfmt==3.15.0`** built reproducibly from commit `967d10da4ad3279b595dfe8cb514839b2c443314` with pinned Go `1.26.8` (`CGO_ENABLED=0 GOTOOLCHAIN=local -trimpath -buildvcs=false -ldflags="-s -w"`) and published via OIDC Trusted Publishing.
3. **Operator decision requested (P6, narrowest ask):** Approve registering PyPI project `lu-shfmt` and adding one GitHub Actions OIDC Trusted Publisher for its wheel-build workflow.

### Implementation Rollout Plan (Two Reversible PRs)

- **Prerequisite (operator-gated):** Land the `lu-shfmt` reproducible build workflow and publish `lu-shfmt==3.15.0` to PyPI via OIDC Trusted Publishing.
- **PR 1 — Packaging, AST Runtime, Benchmarks, Clean-Machine Proof, and Reviewer Hook (smallest user-visible, single-commit revertible):**
  1. Add `lu-shfmt==3.15.0` to `pyproject.toml` and `uv.lock`.
  2. Add `lu_machinery/guardrails/bash_ast.py`: venv-only `lu_shfmt.shfmt_path()` resolver (never `PATH`), pre-parse NUL/size checks, `<= 1 s` timeout with process-group kill, bounded JSON decode, UTF-8 byte-offset span validation, and exhaustive schema test against `mvdan/sh` `v3.15.0` `syntax/typedjson/schema.json` (Opus C6).
  3. Add offline wheelhouse smoke checks to `lu_machinery/release_cut.py` (`resources()`), `.github/workflows/ci-gate.yml` (`installed-wheel` `core` profile), and PreToolUse guard rows (`R145+`) + `lu-shfmt` `RECORD`/strace checks to `drill/clean-machine/` (`drill.py`, `rows.json`, `probes.py`).
  4. Extend `lu_machinery/hooks/measure_hook_stack.py` with representative non-empty Bash payloads (enabling paired base-vs-candidate p50/p95/p99 measurement).
  5. Migrate `agents_extensions/shared/hooks/guard-reviewer-publish.py` onto `lu_machinery.guardrails.bash_ast` (dropping its `importlib` load of the 3,941-line primary write guard — immediate user-visible speedup and compound-Bash accuracy on review runs, zero write-worker lockout risk).
  6. Optionally add non-blocking shadow-mode logging on `guard-primary-checkout-write.py` (Opus C8) so live discrepancies are measured with zero lockout risk before PR 2 cutover.
  - **Undo:** Single `git revert` cleanly restores `guard-reviewer-publish.py` and removes `lu-shfmt`.
- **PR 2 — Primary Write Guard AST Policy Replacement & Lexer Deletion:**
  1. Implement the full AST write policy in precompiled `lu_machinery/guardrails/bash_write_policy.py` (single `shfmt` parse shared across Git intents and write targets; monotonic unknown-on-mutation state per Opus C12; all §3.2 restrictions; thin `agents_extensions/shared/hooks/guard-primary-checkout-write.py` entry shim recovering ~68 ms/call).
  2. Pass all 76 historical regressions, all 52 council evaluation cases, independent sealed-seed Bash 5.3 execution-oracle held-out verification (Opus C10 / Neon C5), automated per-node-type mutation suite (Opus C11), and paired latency gate (`p95 <= base + 15 ms`, `p99 <= base + 30 ms`).
  3. Delete the obsolete lexer, PUA sentinel masks, reconstruction logic, and `_Expander` from `guard-primary-checkout-write.py` (retaining `shell_shlex.py` for its remaining hook consumers).
  - **Undo:** Single `git revert` of PR 2 restores the previous primary write guard while keeping PR 1 intact.
