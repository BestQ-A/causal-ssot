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
- **MCP Server (`causal-ssot-mcp`)**: `causal_status`, `causal_simulate`, `causal_commit`, `causal_issues`, `causal_ack`
- **SessionStart Hook**: Silently returns `{}` on unrelated projects; injects compact open `critical`/`high` issue and stale-doc alerts when `.causal-ssot.json` is present
- **Skill (`causal-ssot`)**: Enforces simulate-before-commit, collateral-violation escalation with counterfactual fixes, human-guarded doc protection, and built-in `migrate` / `verify-ui` commands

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
| `build-html` | Generate standalone zero-CDN dual-mode (`file://` + HTTP) interactive HTML workbench (`--output PATH`) |
| `explain <query>` | Question-driven causal dossier for a node/fact/rule (id or keyword): inputs, upstream levers ranked by sensitivity, downstream gates, related issues, equation `file:line`; `--factor` flags unmodeled factors |
| `sweep <lever>` | Tolerance boundary scan: where each gate flips, safe interval, and compensations for `--value` probes |
| `migrate` | Losslessly migrate an existing SQLite DB when `ModelSpec` adds/removes nodes, gates, facts, or slots (`--dry-run`, `--prune-removed`, `--build-html`) |
| `verify-ui` | Headless Playwright dual-viewport (`1440x900` & `390x844`) verifier with `--no-proxy-server`, zero-overflow/console checks, and gate/text assertions |
| `check` | Health audit: DAG acyclicity, SQLite `PRAGMA foreign_key_check`, JSON snapshot freshness, open critical issues, stale slots (`--strict` -> exit `2`) |
| `serve` | Local loopback HTTP API (`GET /state`, `POST /simulate`, `/commit`, `/issues/ack`) + live HTML workbench |

---

## MCP Tools (`causal-ssot-mcp`)

Pure-stdlib JSON-RPC 2.0 stdio server supporting both `Content-Length` and newline-delimited framing, exposing **7 lean tools**:

1. `causal_status` — compact snapshot (`rev`, summary, gates, verdicts, top 8 active issues, stale slots)
2. `causal_simulate` — strict zero-disk-write dry-run (always call before `causal_commit`)
3. `causal_commit` — atomic SQLite commit + snapshot export + doc sync receipt
4. `causal_issues` — filtered issues with causal chains, margins, counterfactual fixes, and impacted docs
5. `causal_ack` — acknowledge issue and clear stale `human_guarded` doc slots
6. `causal_explain` — return exactly the causal context a question needs (call instead of reading model source code)
7. `causal_sweep` — answer "will value V still pass / how far can X be relaxed"

## Wrapping an Existing Engine (Read-Only Query Layer)

Projects that already have their own causal engine and fact store can expose it through causal-ssot without re-implementing anything: set `external_evaluator`, `issue_detectors`, `gate_fix_suggester`, and `builtin_gate_issues=False` on the `ModelSpec`, and mark the project `"read_only": {"enabled": true, "note": "<how to write>"}` in `.causal-ssot.json`. `explain` / `sweep` / `simulate` / `status` then work against the live engine, while `commit` / `ack` / `migrate` / `init` are rejected.

---

## Running Tests

```bash
python -m unittest discover -s tests -v
```
