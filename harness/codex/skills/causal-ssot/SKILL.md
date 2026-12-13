---
name: causal-ssot
description: >-
  Manages coupled multi-dimensional engineering trade-offs with Causal SSOT (Pearlian
  Structural Causal Model, reactive SQLite fact store, and automatic issue emitter).
  Use when a workspace contains `.causal-ssot.json` or when designing, tuning, or
  reviewing a system with two or more mutually constrained dimensions such as accuracy,
  latency, throughput, cost, schedule, safety, optics, capacity, or reliability.
---

# Causal SSOT Workflow

Use `causal-ssot-mcp` (preferred when mounted) or the `causal-ssot` CLI whenever a repository defines `.causal-ssot.json` or when a change involves coupled trade-offs across two or more constrained dimensions.

## Core Tools & CLI Mapping

| Operation | MCP Tool | CLI Equivalent |
| :--- | :--- | :--- |
| Inspect baseline, gates & stale docs | `causal_status` | `causal-ssot status` |
| Zero-disk-write cascade dry-run | `causal_simulate` | `causal-ssot simulate --set k=v` |
| Atomic SQLite commit + doc sync | `causal_commit` | `causal-ssot commit --set k=v --reason "..."` |
| Query active/open causal issues | `causal_issues` | `causal-ssot issues --status active` |
| Acknowledge issue / clear stale slot | `causal_ack` | `causal-ssot ack <issue_id> --note "..."` |
| Explain a node/fact/rule (instead of reading code) | `causal_explain` | `causal-ssot explain "<id or keyword>" [--factor "..."]` |
| Finite feasibility and conflict witnesses | `causal_feasibility` | `causal-ssot feasibility --json` |
| Tolerance boundary & safe interval of a lever | `causal_sweep` | `causal-ssot sweep <lever> [--value V]` |
| Health audit / CI gate | — | `causal-ssot check --strict` / `causal-ssot check --build-only` |
| Topological rebuild + manifest hash lock | — | `causal-ssot build` |
| Lossless schema evolution migration | — | `causal-ssot migrate [--dry-run] [--build-html]` |
| Dual-viewport Playwright UI check | — | `causal-ssot verify-ui [--target URL/FILE]` |
| Generate interactive HTML workbench | — | `causal-ssot build-html` / `causal-ssot serve --open` |

## Mandatory Guardrails

1. **Always simulate before committing**:
   - Call `causal_simulate` (or `causal-ssot simulate`) before every `causal_commit`.
   - Inspect `bindingWarnings` before relying on a green verdict. `linked_nodes` is metadata. Bind measured inputs via `bound_lever_id`, check the equation path and verify a dry run. A model intervention alone does not identify an effect from observational data.
   - Never persist a parameter or fact patch without inspecting `impactedNodes`, `collateralViolations`, `newlyOpenedIssues`, `verdictsDiff`, and `staleDocSlots`.

2. **Escalate immediately on collateral violations**:
   - If `collateralViolations` is non-empty (any gate flips `PASS -> FAIL`), **stop and do not commit**.
   - Present to the user:
     - The exact causal chain explaining how the proposed change breaks the gate (with before/after values and threshold);
     - 1–3 actionable counterfactual repair options from `counterfactual_fixes` with concrete lever adjustments and expected post-fix outcomes.

3. **Protect human-guarded document slots**:
   - Never silently overwrite document sections linked to `human_guarded` slots reported in `staleDocSlots`.
   - Show the user the exact `before -> after` verdict diff first; only after explicit human confirmation, update the document and call `causal_ack` (e.g., `stale_conclusion::slot.<id>`) to clear the stale flag.

4. **Communicate in plain language**:
   - Avoid exposing raw internal IDs, academic jargon, or unparsed JSON to the user.
   - Structure updates plainly: **what changes -> what downstream metrics move -> whether any gate breaks -> recommended trade-off fix**.

5. **Use built-in `migrate` & `verify-ui` instead of long ad-hoc inline Python scripts**:
   - When a project's `ModelSpec` adds new nodes, gates, facts, or slots, run `causal-ssot migrate` (with `--dry-run` first if desired) to preserve committed facts, `ack_note`s, and `change_log` losslessly — **never** write ad-hoc 30-line inline SQLite delete-and-replay scripts.
   - When verifying generated HTML workbenches or synced dashboards, run `causal-ssot verify-ui` (built-in `--no-proxy-server`, `1440x900` + `390x844` overflow/console/interaction/gate assertions) — **never** author repetitive 50–80 line inline Playwright heredocs in shell commands.
   - Promote any one-off first-principles math check directly into `tests/` once validated.

6. **Query the model before reading its code**:
   - For feasibility, report the fixed assumptions and domain with evaluated/total counts. Only `infeasible_in_domain` certifies an empty finite set. `unknown` means insufficient coverage. A witness is not an optimum. Dropping a gate to explain a conflict is not a repair.
   - For "how is X computed / what drives X / why is this gate green / will the supplier's value V pass", call `causal_explain` -> `causal_sweep` -> `causal_simulate` in that order.
   - When the user doubts a result, pass their concern as `causal_explain(factors=[...])`. If a factor comes back `not_found`, `not_upstream`, or `rule_only`, tell the user plainly that the current conclusion does not account for it instead of defending the model.
   - Never read model source files top-to-bottom. Only when a model change is actually needed, read exactly the `source.file:startLine-endLine` range returned by `causal_explain`.
   - If `causal_status` reports `readOnly`, `causal_commit` / `causal_ack` are rejected; perform writes through the project's own entry point described in `readOnlyNote`.

7. **Programmatic anti-data-drift (Build Lock, Provenance, Single Lexicon)**:
   - **Rebuild via `causal-ssot build`, never hand-edit generated outputs**: When `.causal-ssot.json` defines a `build` section, run `causal-ssot build` after upstream model/data/fact edits and verify with `causal-ssot check --build-only` (<1 s).
   - **Never invent unsourced thresholds**: Every `GateSpec` and `FactSpec` must declare `source_kind ∈ {user_decision, spec_doc, vendor_quote, physics_identity, model_assumption}` and a non-empty `source_ref`. Use `floor_limit=None` (`challenge_only=True`) when no floor is defined; any non-None `floor_limit` requires a non-empty `floor_source_ref`. Explicitly flag `model_assumption` items (`待确认`) to the user instead of presenting them as settled requirements.
   - **Single glossary**: Maintain canonical/banned terms in one `glossary.json` referenced by `.causal-ssot.json` (`"glossary"`), never duplicate banned lists across scripts or tests.

## Bootstrapping a New Project

If a coupled engineering workspace does not yet have `.causal-ssot.json`, suggest initializing a starter model:

```bash
causal-ssot init --starter --build-html
causal-ssot check --strict
```

Then replace the starter levers, equations, gates, and repair ranges in `causal_model.json` with the project's actual constraints.
