# Causal SSOT

Domain-agnostic **Pearlian Structural Causal Model (SCM)**, reactive **SQLite Single Source of Truth (SSOT)**, **deterministic verdict compiler**, **5-category automatic issue emitter**, and **zero-CDN interactive causal workbench** for complex multi-dimensional engineering projects and AI coding harnesses (**Antigravity / Codex CLI / MCP**).

Zero third-party runtime dependencies — runs purely on Python 3.10+ standard library.

---

## Install on Any Machine

### 1. Antigravity (AGY) — One-Command Plugin Install (Zero Clone)

This repository root is a validated Antigravity plugin bundle (`plugin.json` + `mcp_config.json` + `hooks.json` + `skills/` + `scripts/` + `causal_ssot/`):

```bash
agy plugin install https://github.com/BestQ-A/causal-ssot
```

This enables:
- **MCP Server (`causal-ssot-mcp`)**: `causal_status`, `causal_simulate`, `causal_commit`, `causal_issues`, `causal_ack`, `causal_explain`, `causal_sweep`, `causal_feasibility`
- **SessionStart Hook**: Silently returns `{}` on unrelated projects; injects compact open `critical`/`high` issue, stale-doc, and unconfirmed `model_assumption` alerts when `.causal-ssot.json` is present
- **Skill (`causal-ssot`)**: Enforces simulate-before-commit, collateral-violation escalation with counterfactual fixes, human-guarded doc protection, provenance/lexicon/build-lock guardrails, and built-in `build` / `migrate` / `verify-ui` commands

### 2. Global Python CLI (`causal-ssot` & `causal-ssot-mcp`)

```bash
pip install git+https://github.com/BestQ-A/causal-ssot.git
```

### 3. Codex CLI + Full Cross-Harness Setup

```bash
git clone https://github.com/BestQ-A/causal-ssot.git
cd causal-ssot
pip install -e .

# Preview changes without modifying ~/.codex or ~/.gemini
python harness/install_harness.py --install --dry-run

# Install AGY plugin + Codex Skill + Codex MCP ([mcp_servers.causal-ssot-mcp]) + SessionStart Hook
# Automatically creates `.bak.causal-ssot` backups before touching existing Codex configs
python harness/install_harness.py --install

# Check status or cleanly uninstall (preserves all unrelated config entries)
python harness/install_harness.py --status
python harness/install_harness.py --uninstall
```

---

## 5-Minute Project Onboarding

```bash
# 1. Scaffold `.causal-ssot.json` + declarative `causal_model.json`, initialize SQLite, and build HTML workbench
causal-ssot init --starter --build-html --project ./my-project

# 2. Inspect baseline revision, gate margins, compiled verdicts, and active issues
causal-ssot status --project ./my-project

# 3. Strict zero-disk-write dry-run BEFORE committing (surfaces collateral violations + counterfactual fixes)
causal-ssot simulate --project ./my-project --set batch_size=32 --reason "Evaluate larger batch throughput"

# 4. Atomically commit a balanced patch (SQLite + JSON exports + Markdown @embed causal: + HTML @sync causal-bar)
causal-ssot commit --project ./my-project --set batch_size=20 --set replicas=5 --reason "Scale replicas with batch increase" --build-html

# 5. Launch live loopback HTTP API + interactive workbench
causal-ssot serve --project ./my-project --port 8765 --open
```

---

## CLI Reference (`causal-ssot`)

Global flags can appear before or after any subcommand: `--project PATH`, `--model REF`, `--db PATH`, `--as-of YYYY-MM-DD`, `--json`.

| Command | Purpose |
| :--- | :--- |
| `init` | Initialize 7-table SQLite fact store (`--starter`, `--force`, `--sync-docs`, `--build-html`) |
| `status` | Show revision, gate pass/fail summary, active issues, stale human-guarded slots, and compiled verdicts |
| `simulate` | Strict zero-disk-write dry-run (`--set KEY=VALUE`, `--patch-json`, `--reason`) surfacing collateral violations (`PASS -> FAIL`) and counterfactual fixes |
| `commit` | Atomic SQLite update + JSON export + Markdown `@embed causal:` compilation + downstream HTML `@sync causal-bar` refresh |
| `ack <issue_id>` | Record audit note on an issue; clears `stale_flag` and resolves when acknowledging `stale_conclusion::*` |
| `issues` | Filter issues (`--severity`, `--type`, `--status`) with CI exit codes (`--fail-on-critical`, `--fail-on-high` -> exit `2`) |
| `build` | Run topological build steps declared in `.causal-ssot.json`, scan outputs against the single glossary, and write `build_manifest.json` + `build_info.js` |
| `build-html` | Generate standalone zero-CDN dual-mode (`file://` + HTTP) interactive HTML workbench (`--output PATH`) with embedded staleness metadata |
| `explain <query>` | Question-driven causal dossier for a node/fact/rule (id or keyword): inputs, upstream levers ranked by sensitivity, downstream gates, provenance, related issues, equation `file:line`; `--factor` flags unmodeled factors |
| `feasibility` | Read-only finite gate search with witnesses, conflict sets and explicit budget coverage |
| `sweep <lever>` | Tolerance boundary scan: where each gate flips, safe interval, and compensations for `--value` probes |
| `migrate` | Losslessly migrate an existing SQLite DB when `ModelSpec` adds/removes nodes, gates, facts, or slots (`--dry-run`, `--prune-removed`, `--build-html`) |
| `verify-ui` | Headless Playwright dual-viewport (`1440x900` & `390x844`) verifier with `--no-proxy-server`, zero-overflow/console checks, single-glossary prose check, and gate/text assertions |
| `check` | Health audit: DAG acyclicity, provenance, SQLite `PRAGMA foreign_key_check`, build-manifest hash lock, single-glossary label scan, snapshots, open critical issues, stale slots (`--build-only` for <1 s drift check; `--strict` -> exit `2`) |
| `serve` | Local loopback HTTP API (`GET /state`, `GET /build-info`, `POST /simulate`, `/commit`, `/issues/ack`) + live HTML workbench |

---

## MCP Tools (`causal-ssot-mcp`)

Pure-stdlib JSON-RPC 2.0 stdio server supporting both `Content-Length` and newline-delimited framing, exposing **8 lean tools**:

1. `causal_status` — compact snapshot (`rev`, summary, gates, verdicts, top 8 active issues, stale slots)
2. `causal_simulate` — strict zero-disk-write dry-run (always call before `causal_commit`)
3. `causal_commit` — atomic SQLite commit + snapshot export + doc sync receipt
4. `causal_issues` — filtered issues with causal chains, margins, counterfactual fixes, and impacted docs
5. `causal_ack` — acknowledge issue and clear stale `human_guarded` doc slots
6. `causal_explain` — return exactly the causal context a question needs (call instead of reading model source code)
7. `causal_sweep` — answer "will value V still pass / how far can X be relaxed"
8. `causal_feasibility` — find a witness or determine whether the declared finite domain is exhausted

## Finite feasibility and conflicting gates

Use `sweep` for exploratory sampling. To check a finite domain exhaustively, use
`feasibility`. For example, in the duration fixture in `tests/test_feasibility.py`:

```bash
causal-ssot feasibility --integers deadline 45 999 --set obs.time=85 --json
causal-ssot feasibility --set obs.time=85 --max-evals 5 --json
```

The first query checks every integer from 45 through 999, independently of slider
step. It holds all other inputs fixed. The second uses the Cartesian product of
the configured `repair_space` lists, excluding inputs fixed by fact ID. Defaults
come from the current SQLite revision or the in-memory baseline. The MCP equivalent
takes `integers={"lever":"deadline","lower":45,"upper":999}` and `fixed={"obs.time":85}`.

- `feasible` includes a concrete passing intervention. It need not be optimal.
- `unknown` means the budget expired before a witness or exhaustive result.
- `infeasible_in_domain` requires complete enumeration. It includes an irreducible
  conflict. Each `witnessWithoutGate` satisfies the other gates **in that conflict**.
  The conflict need not be unique or minimum in size.

Always cite the domain, held inputs and coverage. Complete integer scans include
all disjoint passing intervals with inclusive endpoints. A selected grid says
nothing about values outside it. Results concern numerical gates under deterministic
model equations, excluding issue detectors and document review. External evaluators
and unresolved input bindings are rejected. The CLI returns zero for successful
queries including unknown outcomes. Automation should inspect the JSON status.

## Anti-Data-Drift Mechanisms

1. **Build Manifest Hash Lock (`causal-ssot build` / `check --build-only`)**: Declare `build` (`upstream_files`, `downstream_outputs`, topological `steps` with `after`, `manifest_path`) in `.causal-ssot.json`. `build` writes `build_manifest.json` locking upstream file SHA-256s, canonical SQLite `facts` row SHA-256, and downstream SHA-256s; `check --build-only` classifies drift in `< 1 s` as `upstream_changed_not_rebuilt` or `downstream_hand_edited`.
2. **Strong Provenance Schema**: Every `GateSpec` and `FactSpec` requires `source_kind ∈ {user_decision, spec_doc, vendor_quote, physics_identity, model_assumption}` and a non-empty `source_ref`. Pure challenge gates use `floor_limit=None, challenge_only=True`; any non-None `floor_limit` requires a non-empty `floor_source_ref` or fails fast at model load. `model_assumption` entries automatically carry a `待确认` pending-confirmation badge across API, MCP, CLI, and HTML UI.
3. **Single Lexicon (`glossary.json`)**: Point `.causal-ssot.json` `"glossary"` at one JSON glossary (`[{termId, canonicalZh, bannedAliases}]`). Build checks, `check --strict`, and `verify-ui` all load banned terms dynamically from that file (with built-in `default_glossary.json` fallback).
4. **Pure-Function Gate Wording + Dimensional Invariant**: `format_gate_status(gate)` renders badges, alert titles, and requirement strings strictly from that gate's own `(comparator, limit, floor_limit, unit, challenge_only)` with zero hardcoded thresholds, verified by property tests checking `foreign_numbers(wording, gate) == []`.
5. **Runtime Stale-Snapshot Self-Check**: Exported HTML embeds `factsRev` and `upstreamSha256` and silently compares on load against `build_info.js` (offline `file://`) or `GET /api/causal/build-info` (live HTTP), displaying a top alert banner whenever the snapshot lags behind.

```json
{
  "model": "causal_model.json",
  "glossary": "glossary.json",
  "build": {
    "upstream_files": ["causal_model.json", "data/bom.json", "glossary.json"],
    "downstream_outputs": [".causal_ssot/*.json", ".causal_ssot/workbench.html", "docs/*.md"],
    "steps": [
      {"name": "bom", "command": "{python} scripts/build_bom.py"},
      {"builtin": "export_snapshots", "after": ["bom"]},
      {"builtin": "compile_embeds", "after": ["export_snapshots"]},
      {"builtin": "sync_html_bars", "after": ["compile_embeds"]},
      {"builtin": "build_html", "after": ["sync_html_bars"]}
    ]
  }
}
```

## Wiring observations to equations

`linked_nodes` tracks relevance for rules and documents. To supply a measured value to a
calculation, give a fact a `bound_lever_id` pointing at an exogenous node. For example,
in a model with inputs `deadline` and `measured`, use this fact and a margin gate with
parents `["deadline", "measured"]`, matching edges and expression `deadline - measured`.

```json
{
  "fact_id": "obs.duration",
  "category": "telemetry",
  "label": "Duration",
  "default": 63.0,
  "value_type": "float",
  "unit": "s",
  "source_kind": "model_assumption",
  "source_ref": "Illustrative fixture",
  "bound_lever_id": "measured",
  "linked_nodes": ["margin"]
}
```

The explicit fact replaces the implicit SQLite writer. Patch `obs.duration` via the fact
API. The DAG uses `measured`. Existing projects should review `migrate --dry-run` and
run `migrate` before simulating. The explicit value wins. Retired values are kept
unbound unless pruned. Compare differing historical values before migrating.

Run `check --strict` in CI. Its `fact_bindings` check exits 2 for stale input ownership,
bound facts with no path to a linked target, or numeric `telemetry` linked only as
metadata. Other categories may link unbound facts for review. Status and simulation
also return `bindingWarnings` separately from numerical gate results.
The check traces variable references in declarative expressions and declared parents
for Python or external evaluators. A path cannot prove sensitivity or causal validity.
Confirm behavior with interventions. For a 90 s deadline, changing the fixture to
85 s should reduce the margin from 27 s to 5 s and fail a 20 s minimum.

Repair candidates that pass every gate take priority over fixes for one gate.
Inspect `all_gates_passed` and `remaining_failed_gates` on each candidate. A partial
repair can trade one violation for another, and bounded search may miss solutions.

## Wrapping an Existing Engine (Read-Only Query Layer)

Projects that already have their own causal engine and fact store can expose it through causal-ssot without re-implementing anything: set `external_evaluator`, `issue_detectors`, `gate_fix_suggester`, and `builtin_gate_issues=False` on the `ModelSpec`, and mark the project `"read_only": {"enabled": true, "note": "<how to write>"}` in `.causal-ssot.json`. `explain` / `sweep` / `simulate` / `status` then work against the live engine, while `commit` / `ack` / `migrate` / `init` are rejected.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```
