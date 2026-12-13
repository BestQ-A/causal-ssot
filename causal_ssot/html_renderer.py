"""Self-contained dual-mode (offline file:// + live HTTP) interactive HTML workbench renderer."""

from __future__ import annotations

from html import escape as html_escape
import json
import os
from pathlib import Path
import tempfile
from typing import Any, Mapping
from urllib.parse import quote as url_quote

from causal_ssot.build import current_build_info, write_build_info
from causal_ssot.gate_text import PENDING_CONFIRMATION_LABEL, format_gate_status_all_tiers
from causal_ssot.propagator import CausalPropagator
from causal_ssot.store import coerce_value


def canonical_patch_key(patch: Mapping[str, Any]) -> str:
    """Return deterministic JSON-sorted-keys key matching client-side JS canonicalPatchKey."""
    norm: dict[str, Any] = {}
    for k in sorted(patch.keys()):
        v = patch[k]
        if isinstance(v, float) and not isinstance(v, bool) and v.is_integer():
            norm[str(k)] = int(v)
        else:
            norm[str(k)] = v
    return json.dumps(norm, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _safe_json_for_script(obj: Any) -> str:
    """Serialize RFC-8259-valid JSON safely for embedding inside HTML <script> tags without tag breakout."""
    raw = json.dumps(obj, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return (
        raw.replace("<", "\\u003c")
        .replace("\u2028", "\\u2028")
        .replace("\u2029", "\\u2029")
    )


def _build_precomputed_fixes(
    prop: CausalPropagator,
    schema: Mapping[str, Any],
    live_state: Mapping[str, Any],
) -> dict[str, Any]:
    """Precompute exact prop.simulate(patch) results for every counterfactual fix and scenario."""
    facts_map = live_state.get("facts") or {}
    lever_to_fact: dict[str, str] = {}
    for fid, fmeta in facts_map.items():
        if isinstance(fmeta, Mapping) and fmeta.get("bound_lever_id"):
            lever_to_fact[str(fmeta["bound_lever_id"])] = str(fid)

    precomputed: dict[str, Any] = {}

    def _register_patch(raw_patch: Mapping[str, Any], reason: str) -> None:
        if not isinstance(raw_patch, Mapping):
            return
        mapped: dict[str, Any] = {}
        for k, v in raw_patch.items():
            key_str = str(k)
            if key_str in lever_to_fact:
                fid = lever_to_fact[key_str]
            elif key_str in facts_map:
                fid = key_str
            else:
                return
            try:
                mapped[fid] = coerce_value(v, str(facts_map[fid]["value_type"]))
            except (ValueError, KeyError, TypeError):
                mapped[fid] = v
        ckey = canonical_patch_key(mapped)
        if ckey in precomputed:
            return
        try:
            precomputed[ckey] = prop.simulate(mapped, reason=reason)
        except (ValueError, KeyError):
            return

    for issue in live_state.get("activeIssues") or []:
        if not isinstance(issue, Mapping):
            continue
        for fix in issue.get("counterfactual_fixes") or []:
            if not isinstance(fix, Mapping):
                continue
            patch = fix.get("patch")
            if isinstance(patch, Mapping) and patch:
                _register_patch(patch, f"反事实化解预览：{fix.get('label', '')}")

    for sc in schema.get("scenarios") or []:
        if not isinstance(sc, Mapping):
            continue
        do_patch = sc.get("do")
        if isinstance(do_patch, Mapping):
            _register_patch(do_patch, f"预设方案推演：{sc.get('title', '')}")

    return precomputed


def _build_fact_choices(prop: CausalPropagator, schema: Mapping[str, Any]) -> dict[str, list[Any]]:
    """Collect discrete choices for both exogenous levers and operational facts."""
    choices: dict[str, list[Any]] = {}
    for node in schema.get("nodes") or []:
        if node.get("choices"):
            choices[str(node["node_id"])] = list(node["choices"])
    for fs in prop.spec.facts:
        if fs.choices:
            choices[fs.fact_id] = list(fs.choices)
    return choices


def render_workbench_html(
    prop: CausalPropagator,
    *,
    api_base: str = "/api/causal",
    state: Mapping[str, Any] | None = None,
    build_info_script_src: str | None = None,
) -> str:
    """Render a zero-CDN, dual-mode (offline snapshot + live HTTP) causal workbench HTML string."""
    schema = prop.model.export_schema()
    live_state = dict(state) if state is not None else prop.read_state(auto_init=False)
    precomputed_fixes = _build_precomputed_fixes(prop, schema, live_state)
    fact_choices = _build_fact_choices(prop, schema)
    rev_num = int(live_state.get("rev", 1))
    gate_status_texts = {
        str(gid): format_gate_status_all_tiers(g)
        for gid, g in (live_state.get("gates") or {}).items()
        if isinstance(g, Mapping)
    }
    build_info = current_build_info(prop, rev_num)
    pending_confirmation = {
        "gates": [
            str(gid)
            for gid, g in (live_state.get("gates") or {}).items()
            if isinstance(g, Mapping) and g.get("needs_confirmation")
        ],
        "facts": [
            str(fid)
            for fid, f in (live_state.get("facts") or {}).items()
            if isinstance(f, Mapping) and f.get("needs_confirmation")
        ],
    }

    bundle = {
        "apiBase": api_base.rstrip("/") or "/api/causal",
        "schema": schema,
        "state": live_state,
        "factChoices": fact_choices,
        "precomputedFixes": precomputed_fixes,
        "gateStatusTexts": gate_status_texts,
        "buildInfo": build_info,
        "pendingConfirmation": pending_confirmation,
        "pendingConfirmationLabel": PENDING_CONFIRMATION_LABEL,
    }

    title_text = str(live_state.get("modelTitle") or schema.get("title") or prop.spec.model_id)
    desc_text = str(schema.get("description") or "")
    as_of_date = str(live_state.get("asOfDate") or prop.spec.effective_as_of_date())
    build_info_script_tag = (
        f'<script src="{html_escape(build_info_script_src, quote=True)}"></script>'
        if build_info_script_src
        else ""
    )

    html = _HTML_TEMPLATE
    html = html.replace("__PAGE_TITLE__", html_escape(f"{title_text} — 因果单一事实源工作台"))
    html = html.replace("__HERO_TITLE__", html_escape(title_text))
    html = html.replace("__HERO_DESC__", html_escape(desc_text) if desc_text else "因果结构模型驱动的事实库推演、门禁体检与文档一致性防漂移工作台")
    html = html.replace("__HERO_REV__", html_escape(f"版本 v{rev_num}"))
    html = html.replace("__HERO_ASOF__", html_escape(f"基准日期 {as_of_date}"))
    html = html.replace("__BUILD_INFO_SCRIPT__", build_info_script_tag)
    html = html.replace("__BUNDLE_JSON__", _safe_json_for_script(bundle))
    return html


def build_workbench_html(
    prop: CausalPropagator,
    output_path: Path | str,
    *,
    api_base: str = "/api/causal",
) -> Path:
    """Atomically write the rendered interactive workbench HTML file to `output_path`."""
    target = Path(output_path).resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    build_info_src: str | None = None
    bc = getattr(prop, "build_config", None)
    if bc is not None:
        if not bc.build_info_path.is_file() and not prop.read_only:
            write_build_info(prop)
        if bc.build_info_path.is_file():
            try:
                rel = os.path.relpath(str(bc.build_info_path), str(target.parent)).replace("\\", "/")
                build_info_src = url_quote(rel, safe="/")
            except ValueError:
                build_info_src = None
    html_text = render_workbench_html(prop, api_base=api_base, build_info_script_src=build_info_src)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            newline="\n",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp.write(html_text)
            tmp.flush()
            os.fsync(tmp.fileno())
            tmp_path = Path(tmp.name)
        os.replace(str(tmp_path), str(target))
    finally:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
    return target


_HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>__PAGE_TITLE__</title>
<style>
:root {
  --bg: #f4f7fb;
  --surface: #ffffff;
  --surface-soft: #f8fafc;
  --border: #e2e8f0;
  --border-strong: #cbd5e1;
  --ink: #0f172a;
  --ink-secondary: #334155;
  --ink-muted: #64748b;
  --accent: #2563eb;
  --accent-hover: #1d4ed8;
  --accent-soft: #eff6ff;
  --pass: #059669;
  --pass-soft: #ecfdf5;
  --pass-border: #a7f3d0;
  --critical: #dc2626;
  --critical-soft: #fef2f2;
  --critical-border: #fecaca;
  --high: #ea580c;
  --high-soft: #fff7ed;
  --high-border: #fed7aa;
  --medium: #d97706;
  --medium-soft: #fffbeb;
  --medium-border: #fde68a;
  --low: #2563eb;
  --low-soft: #eff6ff;
  --low-border: #bfdbfe;
  --purple: #7c3aed;
  --purple-soft: #f5f3ff;
  --radius-sm: 8px;
  --radius-md: 12px;
  --radius-lg: 16px;
  --shadow-sm: 0 1px 2px rgba(15, 23, 42, 0.05);
  --shadow-md: 0 4px 14px rgba(15, 23, 42, 0.07);
  --font-sans: ui-sans-serif, -apple-system, BlinkMacSystemFont, "Segoe UI", "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", sans-serif;
  --font-mono: ui-monospace, SFMono-Regular, Menlo, Consolas, "Liberation Mono", monospace;
}

*, *::before, *::after {
  box-sizing: border-box;
}

html, body {
  margin: 0;
  padding: 0;
  width: 100%;
  max-width: 100%;
  background: var(--bg);
  color: var(--ink);
  font-family: var(--font-sans);
  font-size: 14px;
  line-height: 1.55;
  -webkit-font-smoothing: antialiased;
}

button, input, select, textarea {
  font-family: inherit;
  font-size: inherit;
}

.page-shell {
  width: 100%;
  max-width: 1380px;
  margin: 0 auto;
  padding: 20px 20px 56px;
  display: flex;
  flex-direction: column;
  gap: 20px;
}

/* Hero Banner */
.hero {
  background: linear-gradient(135deg, #0f172a 0%, #1e293b 58%, #172554 100%);
  color: #f8fafc;
  border-radius: var(--radius-lg);
  padding: 24px 26px;
  box-shadow: var(--shadow-md);
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.hero-top {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 14px;
}

.hero-title-wrap {
  min-width: 0;
  flex: 1 1 320px;
}

.hero-title {
  margin: 0;
  font-size: 1.55rem;
  font-weight: 700;
  letter-spacing: -0.01em;
  line-height: 1.25;
  color: #ffffff;
  overflow-wrap: anywhere;
}

.hero-desc {
  margin: 6px 0 0;
  font-size: 0.92rem;
  color: #cbd5e1;
  overflow-wrap: anywhere;
}

.hero-badges {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.hero-pill {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 5px 11px;
  border-radius: 999px;
  font-size: 0.8rem;
  font-weight: 600;
  background: rgba(255, 255, 255, 0.12);
  border: 1px solid rgba(255, 255, 255, 0.18);
  color: #f1f5f9;
  white-space: nowrap;
}

.hero-pill.mode-live {
  background: rgba(16, 185, 129, 0.22);
  border-color: rgba(110, 231, 183, 0.55);
  color: #d1fae5;
}

.hero-pill.mode-offline {
  background: rgba(245, 158, 11, 0.2);
  border-color: rgba(252, 211, 77, 0.5);
  color: #fef3c7;
}

.status-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  display: inline-block;
  flex-shrink: 0;
}

.mode-live .status-dot { background: #34d399; }
.mode-offline .status-dot { background: #fbbf24; }

/* Global Verdict Bar */
#global-verdict-bar {
  border-radius: var(--radius-md);
  padding: 13px 16px;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  border: 1px solid rgba(255, 255, 255, 0.16);
  background: rgba(255, 255, 255, 0.08);
}

#global-verdict-bar.verdict-pass {
  background: rgba(5, 150, 105, 0.22);
  border-color: rgba(110, 231, 183, 0.45);
}

#global-verdict-bar.verdict-fail {
  background: rgba(220, 38, 38, 0.24);
  border-color: rgba(252, 165, 165, 0.5);
}

#global-verdict-bar.verdict-overlay {
  background: rgba(79, 70, 229, 0.34);
  border-color: rgba(165, 180, 252, 0.65);
}

.verdict-bar-main {
  min-width: 0;
  flex: 1 1 280px;
}

.verdict-bar-headline {
  font-size: 0.98rem;
  font-weight: 700;
  color: #ffffff;
  overflow-wrap: anywhere;
}

.verdict-bar-sub {
  margin-top: 3px;
  font-size: 0.84rem;
  color: #e2e8f0;
  overflow-wrap: anywhere;
}

.verdict-bar-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

/* KPI Strip */
#kpi-strip {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(175px, 1fr));
  gap: 12px;
  width: 100%;
}

.kpi-tile {
  background: rgba(255, 255, 255, 0.09);
  border: 1px solid rgba(255, 255, 255, 0.14);
  border-radius: var(--radius-md);
  padding: 12px 14px;
  min-width: 0;
  display: flex;
  flex-direction: column;
  gap: 5px;
  cursor: pointer;
  transition: transform 0.12s ease, border-color 0.12s ease, background 0.12s ease;
}

.kpi-tile:hover {
  background: rgba(255, 255, 255, 0.14);
  border-color: rgba(255, 255, 255, 0.32);
  transform: translateY(-1px);
}

.kpi-tile.kpi-pass { border-left: 4px solid #34d399; }
.kpi-tile.kpi-warn { border-left: 4px solid #fbbf24; background: rgba(245, 158, 11, 0.16); }
.kpi-tile.kpi-info { border-left: 4px solid #60a5fa; background: rgba(59, 130, 246, 0.15); }
.kpi-tile.kpi-fail { border-left: 4px solid #f87171; background: rgba(220, 38, 38, 0.16); }
.kpi-tile.kpi-neutral { border-left: 4px solid #60a5fa; }
.kpi-tile.kpi-changed { box-shadow: inset 0 0 0 1px rgba(165, 180, 252, 0.7); }

/* Runtime stale-snapshot self-check banner */
.stale-snapshot-banner[hidden] { display: none !important; }
.stale-snapshot-banner {
  background: #fef2f2;
  border: 1.5px solid #f87171;
  border-left: 5px solid #dc2626;
  color: #7f1d1d;
  border-radius: var(--radius-md);
  padding: 12px 16px;
  font-size: 0.88rem;
  line-height: 1.5;
  box-shadow: var(--shadow-sm);
  overflow-wrap: anywhere;
}
.stale-snapshot-banner code {
  font-family: var(--font-mono);
  background: rgba(185, 28, 28, 0.1);
  padding: 1px 6px;
  border-radius: 5px;
  font-size: 0.82rem;
}

.chip-pending {
  display: inline-flex;
  align-items: center;
  padding: 1px 7px;
  border-radius: 999px;
  font-size: 0.72rem;
  font-weight: 700;
  background: var(--medium-soft);
  color: #b45309;
  border: 1px solid var(--medium-border);
  white-space: nowrap;
}
.kpi-tile .chip-pending {
  background: rgba(251, 191, 36, 0.24);
  color: #fef3c7;
  border-color: rgba(252, 211, 77, 0.55);
}

.kpi-label {
  font-size: 0.78rem;
  color: #cbd5e1;
  font-weight: 600;
  overflow-wrap: anywhere;
}

.kpi-value {
  font-size: 1.28rem;
  font-weight: 700;
  color: #ffffff;
  font-variant-numeric: tabular-nums;
  overflow-wrap: anywhere;
}

.kpi-meta {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 6px;
  font-size: 0.75rem;
  color: #cbd5e1;
}

.kpi-diff {
  display: inline-block;
  padding: 1px 6px;
  border-radius: 999px;
  background: rgba(99, 102, 241, 0.45);
  color: #e0e7ff;
  font-weight: 600;
}

/* Section Nav */
.quick-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

.nav-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 7px 13px;
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: 999px;
  color: var(--ink-secondary);
  text-decoration: none;
  font-size: 0.84rem;
  font-weight: 600;
  box-shadow: var(--shadow-sm);
  transition: border-color 0.12s ease, color 0.12s ease, background 0.12s ease;
}

.nav-chip:hover {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-soft);
}

/* Cards & Sections */
.panel {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-lg);
  padding: 20px 22px;
  box-shadow: var(--shadow-sm);
  min-width: 0;
  width: 100%;
}

.panel-header {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 12px;
  margin-bottom: 16px;
  padding-bottom: 12px;
  border-bottom: 1px solid var(--border);
}

.panel-title-group {
  min-width: 0;
  flex: 1 1 260px;
}

.panel-title {
  margin: 0;
  font-size: 1.12rem;
  font-weight: 700;
  color: var(--ink);
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.panel-subtitle {
  margin: 3px 0 0;
  font-size: 0.84rem;
  color: var(--ink-muted);
}

/* Badges & Pills */
.badge {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  padding: 2px 9px;
  border-radius: 999px;
  font-size: 0.76rem;
  font-weight: 600;
  border: 1px solid transparent;
  white-space: nowrap;
}

.badge-critical { background: var(--critical-soft); color: var(--critical); border-color: var(--critical-border); }
.badge-high { background: var(--high-soft); color: var(--high); border-color: var(--high-border); }
.badge-medium { background: var(--medium-soft); color: #b45309; border-color: var(--medium-border); }
.badge-low { background: var(--low-soft); color: var(--low); border-color: var(--low-border); }
.badge-pass { background: var(--pass-soft); color: var(--pass); border-color: var(--pass-border); }
.badge-neutral { background: #f1f5f9; color: var(--ink-secondary); border-color: var(--border); }
.badge-purple { background: var(--purple-soft); color: var(--purple); border-color: #ddd6fe; }

/* Buttons */
.btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  gap: 6px;
  padding: 7px 13px;
  border-radius: var(--radius-sm);
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink);
  font-size: 0.84rem;
  font-weight: 600;
  cursor: pointer;
  transition: background 0.12s ease, border-color 0.12s ease, color 0.12s ease;
  max-width: 100%;
  white-space: normal;
  text-align: center;
}

.btn:hover:not(:disabled) {
  background: var(--surface-soft);
  border-color: #94a3b8;
}

.btn:disabled {
  opacity: 0.52;
  cursor: not-allowed;
}

.btn-primary {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

.btn-primary:hover:not(:disabled) {
  background: var(--accent-hover);
  border-color: var(--accent-hover);
}

.btn-success {
  background: var(--pass);
  border-color: var(--pass);
  color: #ffffff;
}

.btn-success:hover:not(:disabled) {
  background: #047857;
  border-color: #047857;
}

.btn-outline {
  background: transparent;
  color: var(--ink-secondary);
}

.btn-hero {
  background: rgba(255, 255, 255, 0.14);
  border-color: rgba(255, 255, 255, 0.3);
  color: #ffffff;
}

.btn-hero:hover:not(:disabled) {
  background: rgba(255, 255, 255, 0.24);
  border-color: rgba(255, 255, 255, 0.45);
}

.btn-sm {
  padding: 5px 10px;
  font-size: 0.79rem;
}

/* Filter Pill Groups */
.filter-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}

.filter-btn {
  padding: 5px 11px;
  border-radius: 999px;
  border: 1px solid var(--border);
  background: var(--surface-soft);
  color: var(--ink-secondary);
  font-size: 0.8rem;
  font-weight: 600;
  cursor: pointer;
  transition: all 0.12s ease;
}

.filter-btn:hover {
  border-color: var(--accent);
  color: var(--accent);
}

.filter-btn.active {
  background: var(--accent);
  border-color: var(--accent);
  color: #ffffff;
}

/* Toast / Inline Banner */
.notice-banner {
  border-radius: var(--radius-sm);
  padding: 10px 14px;
  font-size: 0.85rem;
  margin-bottom: 14px;
  border: 1px solid var(--border);
  background: var(--surface-soft);
  color: var(--ink);
  overflow-wrap: anywhere;
}

.notice-banner.notice-pass { background: var(--pass-soft); border-color: var(--pass-border); color: #065f46; }
.notice-banner.notice-warn { background: var(--medium-soft); border-color: var(--medium-border); color: #92400e; }
.notice-banner.notice-error { background: var(--critical-soft); border-color: var(--critical-border); color: #991b1b; }
.notice-banner.notice-info { background: var(--low-soft); border-color: var(--low-border); color: #1e40af; }

/* Section 1: Issues */
.issues-list {
  display: flex;
  flex-direction: column;
  gap: 14px;
}

.issue-card {
  border: 1px solid var(--border);
  border-left: 4px solid var(--border-strong);
  border-radius: var(--radius-md);
  padding: 15px 16px;
  background: var(--surface);
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.issue-card.sev-critical { border-left-color: var(--critical); background: #fffafa; }
.issue-card.sev-high { border-left-color: var(--high); }
.issue-card.sev-medium { border-left-color: var(--medium); }
.issue-card.sev-low { border-left-color: var(--low); }

.issue-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-start;
  gap: 8px;
}

.issue-badges {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}

.issue-title {
  margin: 0;
  font-size: 0.98rem;
  font-weight: 700;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.issue-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
  gap: 8px;
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 10px 12px;
}

.issue-kv {
  min-width: 0;
}

.issue-k {
  font-size: 0.74rem;
  color: var(--ink-muted);
  font-weight: 600;
}

.issue-v {
  font-size: 0.85rem;
  color: var(--ink);
  font-weight: 600;
  overflow-wrap: anywhere;
}

.causal-chain-box {
  font-size: 0.84rem;
  color: var(--ink-secondary);
  background: #f8fafc;
  border: 1px dashed var(--border-strong);
  border-radius: var(--radius-sm);
  padding: 8px 11px;
  overflow-wrap: anywhere;
}

.impacted-docs-row {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
  font-size: 0.8rem;
  color: var(--ink-muted);
}

.doc-chip {
  display: inline-flex;
  align-items: center;
  gap: 5px;
  padding: 3px 9px;
  border-radius: 6px;
  background: #f1f5f9;
  border: 1px solid var(--border);
  color: var(--ink-secondary);
  font-size: 0.77rem;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.fixes-box {
  display: flex;
  flex-direction: column;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px solid var(--border);
}

.fix-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  padding: 9px 11px;
  border-radius: var(--radius-sm);
  background: #f0f9ff;
  border: 1px solid #bae6fd;
}

.fix-info {
  min-width: 0;
  flex: 1 1 240px;
}

.fix-label {
  font-weight: 700;
  font-size: 0.85rem;
  color: #0c4a6e;
  overflow-wrap: anywhere;
}

.fix-rationale {
  font-size: 0.8rem;
  color: #334155;
  margin-top: 2px;
  overflow-wrap: anywhere;
}

.issue-footer {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
  padding-top: 6px;
  border-top: 1px solid var(--border);
}

.ack-controls {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  flex: 1 1 240px;
}

.ack-note-input {
  flex: 1 1 180px;
  min-width: 0;
  padding: 5px 10px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  font-size: 0.82rem;
  background: var(--surface);
  color: var(--ink);
}

.issue-cli-hint {
  margin-top: 6px;
  font-family: var(--font-mono);
  font-size: 0.78rem;
  background: #0f172a;
  color: #e2e8f0;
  padding: 8px 10px;
  border-radius: var(--radius-sm);
  overflow-x: auto;
  max-width: 100%;
  word-break: break-all;
}

/* Section 2: Verdicts & Document Slots */
#causal-verdicts-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 14px;
  margin-bottom: 18px;
}

.verdict-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  background: var(--surface-soft);
  display: flex;
  flex-direction: column;
  gap: 8px;
  min-width: 0;
}

.verdict-card.v-pass { border-top: 3px solid var(--pass); }
.verdict-card.v-fail { border-top: 3px solid var(--critical); background: #fffbfb; }
.verdict-card.v-warn { border-top: 3px solid var(--medium); background: #fffdf5; }

.verdict-card-head {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 8px;
}

.verdict-card-title {
  margin: 0;
  font-size: 0.94rem;
  font-weight: 700;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.verdict-summary {
  margin: 0;
  font-size: 0.86rem;
  color: var(--ink-secondary);
  overflow-wrap: anywhere;
}

.verdict-detail {
  margin: 0;
  font-size: 0.8rem;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.table-scroll {
  width: 100%;
  max-width: 100%;
  overflow-x: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
}

.data-table {
  width: 100%;
  border-collapse: collapse;
  font-size: 0.84rem;
}

.data-table th, .data-table td {
  text-align: left;
  padding: 10px 12px;
  border-bottom: 1px solid var(--border);
  vertical-align: top;
}

.data-table th {
  background: var(--surface-soft);
  color: var(--ink-muted);
  font-weight: 700;
  font-size: 0.78rem;
  white-space: nowrap;
}

.data-table tr:last-child td {
  border-bottom: none;
}

.data-table tr.slot-stale {
  background: #fffbeb;
}

.mono-code {
  font-family: var(--font-mono);
  font-size: 0.79rem;
  background: #f1f5f9;
  padding: 1px 6px;
  border-radius: 4px;
  color: #1e293b;
  overflow-wrap: anywhere;
}

/* Section 3: Simulator */
.scenario-bar {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
  margin-bottom: 14px;
  padding: 10px 12px;
  background: var(--surface-soft);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
}

.sim-toolbar {
  display: flex;
  flex-wrap: wrap;
  gap: 10px;
  align-items: center;
  margin-bottom: 12px;
}

.sim-search-input {
  flex: 1 1 220px;
  min-width: 0;
  padding: 7px 11px;
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-sm);
  background: var(--surface);
  color: var(--ink);
}

.fact-group-title {
  margin: 14px 0 10px;
  font-size: 0.88rem;
  font-weight: 700;
  color: var(--ink-secondary);
  display: flex;
  align-items: center;
  gap: 8px;
}

.facts-grid {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(245px, 1fr));
  gap: 10px;
}

.fact-field {
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 9px 11px;
  background: var(--surface-soft);
  display: flex;
  flex-direction: column;
  gap: 5px;
  min-width: 0;
  transition: border-color 0.12s ease, background 0.12s ease;
}

.fact-field.fact-modified {
  border-color: var(--accent);
  background: var(--accent-soft);
}

.fact-label-row {
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  gap: 6px;
}

.fact-label {
  font-size: 0.82rem;
  font-weight: 700;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.fact-unit {
  font-size: 0.74rem;
  color: var(--ink-muted);
  white-space: nowrap;
}

.fact-control {
  width: 100%;
  min-width: 0;
  padding: 6px 9px;
  border: 1px solid var(--border-strong);
  border-radius: 6px;
  background: var(--surface);
  color: var(--ink);
  font-size: 0.84rem;
}

.fact-baseline-hint {
  font-size: 0.74rem;
  color: var(--ink-muted);
  overflow-wrap: anywhere;
}

.staged-bar {
  margin-top: 14px;
  padding: 12px 14px;
  border-radius: var(--radius-md);
  border: 1px solid var(--border);
  background: #f8fafc;
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.staged-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}

.patch-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 4px 9px;
  border-radius: 999px;
  background: #dbeafe;
  border: 1px solid #93c5fd;
  color: #1e3a8a;
  font-size: 0.78rem;
  font-weight: 600;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.patch-chip button {
  border: none;
  background: transparent;
  color: #1e3a8a;
  font-weight: 700;
  cursor: pointer;
  padding: 0 2px;
  line-height: 1;
}

.sim-commit-inputs {
  display: grid;
  grid-template-columns: 2fr 1fr;
  gap: 10px;
}

.sim-actions {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  align-items: center;
}

#sim-result-box {
  margin-top: 14px;
  min-width: 0;
}

.sim-result-card {
  border: 1px solid var(--border-strong);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  background: var(--surface);
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.sim-summary-strip {
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.sim-sublist {
  margin: 0;
  padding-left: 18px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 0.84rem;
}

.cli-box {
  background: #0f172a;
  color: #e2e8f0;
  border-radius: var(--radius-sm);
  padding: 10px 12px;
  font-family: var(--font-mono);
  font-size: 0.79rem;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  overflow-x: auto;
  max-width: 100%;
}

.cli-box code {
  word-break: break-all;
  white-space: pre-wrap;
}

/* Section 4: DAG */
.dag-controls-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 10px;
  margin-bottom: 12px;
}

.dag-zoom-group {
  display: inline-flex;
  flex-wrap: wrap;
  gap: 6px;
  align-items: center;
}

.dag-legend {
  display: flex;
  flex-wrap: wrap;
  gap: 12px;
  align-items: center;
  font-size: 0.78rem;
  color: var(--ink-muted);
  margin-bottom: 12px;
}

.legend-item {
  display: inline-flex;
  align-items: center;
  gap: 5px;
}

.legend-swatch {
  width: 14px;
  height: 4px;
  border-radius: 2px;
  display: inline-block;
}

.dag-workspace {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 330px;
  gap: 16px;
  align-items: start;
}

.dag-viewport {
  width: 100%;
  max-width: 100%;
  max-height: 620px;
  min-height: 300px;
  overflow: auto;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background:
    radial-gradient(#cbd5e1 1px, transparent 1px) 0 0 / 18px 18px,
    #f8fafc;
}

.dag-svg {
  display: block;
}

.dag-node {
  cursor: pointer;
}

.dag-node:focus {
  outline: none;
}

.dag-node:hover .node-card-bg {
  filter: brightness(0.98);
}

#dag-node-inspector {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 15px 16px;
  background: var(--surface-soft);
  display: flex;
  flex-direction: column;
  gap: 10px;
  min-width: 0;
}

.inspector-title {
  margin: 0;
  font-size: 0.98rem;
  font-weight: 700;
  color: var(--ink);
  overflow-wrap: anywhere;
}

.inspector-block {
  border-top: 1px solid var(--border);
  padding-top: 9px;
}

.inspector-label {
  font-size: 0.76rem;
  font-weight: 700;
  color: var(--ink-muted);
  margin-bottom: 5px;
}

.node-link-chips {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.node-link-chip {
  border: 1px solid var(--border-strong);
  background: var(--surface);
  color: var(--ink-secondary);
  border-radius: 6px;
  padding: 3px 8px;
  font-size: 0.77rem;
  font-weight: 600;
  cursor: pointer;
  max-width: 100%;
  overflow-wrap: anywhere;
}

.node-link-chip:hover {
  border-color: var(--accent);
  color: var(--accent);
  background: var(--accent-soft);
}

.path-list {
  margin: 0;
  padding-left: 16px;
  display: flex;
  flex-direction: column;
  gap: 4px;
  font-size: 0.8rem;
  color: var(--ink-secondary);
}

.path-list li {
  overflow-wrap: anywhere;
}

/* Section 5: Analytics */
.analytics-grid {
  display: grid;
  grid-template-columns: minmax(0, 1.35fr) minmax(0, 1fr);
  gap: 16px;
  align-items: start;
}

.analytics-card {
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  padding: 14px 16px;
  background: var(--surface-soft);
  min-width: 0;
}

.analytics-card h3 {
  margin: 0 0 10px;
  font-size: 0.95rem;
  font-weight: 700;
  color: var(--ink);
}

.tornado-list {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.tornado-row {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 10px 12px;
  display: flex;
  flex-direction: column;
  gap: 6px;
  min-width: 0;
}

.tornado-row-top {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: center;
  gap: 6px;
}

.tornado-bar-track {
  width: 100%;
  height: 10px;
  border-radius: 999px;
  background: #e2e8f0;
  overflow: hidden;
}

.tornado-bar-fill {
  height: 100%;
  border-radius: 999px;
  background: linear-gradient(90deg, #3b82f6, #1d4ed8);
}

.tornado-bar-fill.has-violation {
  background: linear-gradient(90deg, #f97316, #dc2626);
}

.topo-group {
  margin-bottom: 12px;
}

.topo-group:last-child {
  margin-bottom: 0;
}

.topo-group-title {
  font-size: 0.83rem;
  font-weight: 700;
  color: var(--ink-secondary);
  margin-bottom: 6px;
}

.topo-item {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 8px 10px;
  margin-bottom: 6px;
  font-size: 0.82rem;
  overflow-wrap: anywhere;
}

.empty-state {
  padding: 18px 14px;
  border-radius: var(--radius-md);
  border: 1px dashed var(--border-strong);
  background: var(--surface-soft);
  color: var(--ink-muted);
  text-align: center;
  font-size: 0.86rem;
}

.empty-state.empty-pass {
  border-color: var(--pass-border);
  background: var(--pass-soft);
  color: #065f46;
  font-weight: 600;
}

/* Recent Changes */
.changes-details {
  margin-top: 16px;
  border: 1px solid var(--border);
  border-radius: var(--radius-md);
  background: var(--surface-soft);
  padding: 10px 14px;
}

.changes-details summary {
  cursor: pointer;
  font-weight: 700;
  font-size: 0.86rem;
  color: var(--ink-secondary);
}

.changes-list {
  margin-top: 10px;
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.change-row {
  background: var(--surface);
  border: 1px solid var(--border);
  border-radius: var(--radius-sm);
  padding: 8px 11px;
  font-size: 0.81rem;
  overflow-wrap: anywhere;
}

/* Responsive Breakpoints */
@media (max-width: 1080px) {
  .dag-workspace {
    grid-template-columns: 1fr;
  }
  .analytics-grid {
    grid-template-columns: 1fr;
  }
}

@media (max-width: 900px) {
  .page-shell {
    padding: 14px 12px 44px;
    gap: 14px;
  }
  .hero {
    padding: 18px 16px;
  }
  .panel {
    padding: 16px 14px;
  }
  .sim-commit-inputs {
    grid-template-columns: 1fr;
  }
  .facts-grid {
    grid-template-columns: repeat(auto-fill, minmax(200px, 1fr));
  }
}

@media (max-width: 520px) {
  .page-shell {
    padding: 10px 10px 36px;
  }
  .hero {
    padding: 15px 13px;
    border-radius: var(--radius-md);
  }
  .hero-title {
    font-size: 1.24rem;
  }
  #kpi-strip {
    grid-template-columns: 1fr;
  }
  #causal-verdicts-grid {
    grid-template-columns: 1fr;
  }
  .facts-grid {
    grid-template-columns: 1fr;
  }
  .issue-grid {
    grid-template-columns: 1fr;
  }
  .panel {
    padding: 14px 12px;
    border-radius: var(--radius-md);
  }
}
</style>
</head>
<body>
<div class="page-shell">
  <div id="snapshot-stale-banner" class="stale-snapshot-banner" role="alert" hidden></div>
  <header class="hero">
    <div class="hero-top">
      <div class="hero-title-wrap">
        <h1 class="hero-title" id="hero-model-title">__HERO_TITLE__</h1>
        <p class="hero-desc" id="hero-model-desc">__HERO_DESC__</p>
      </div>
      <div class="hero-badges">
        <span class="hero-pill" id="hero-rev-badge">__HERO_REV__</span>
        <span class="hero-pill" id="hero-asof-badge">__HERO_ASOF__</span>
        <span class="hero-pill mode-offline" id="mode-pill">
          <span class="status-dot"></span>
          <span id="mode-pill-text">离线自包含快照模式</span>
        </span>
      </div>
    </div>
    <div id="global-verdict-bar" role="status" aria-live="polite"></div>
    <div id="kpi-strip"></div>
  </header>

  <nav class="quick-nav" aria-label="页面导航">
    <a class="nav-chip" href="#causal-issues-section">⚡ 活跃新生问题</a>
    <a class="nav-chip" href="#causal-verdicts-section">📌 自动结论与文档防漂移</a>
    <a class="nav-chip" href="#causal-simulator-section">🧪 模拟改事实与落库</a>
    <a class="nav-chip" href="#causal-dag-section">🕸️ 交互式因果图</a>
    <a class="nav-chip" href="#causal-analytics-section">📊 敏感度与拓扑审计</a>
  </nav>

  <!-- Section 1: Active Issues -->
  <section class="panel" id="causal-issues-section">
    <div class="panel-header">
      <div class="panel-title-group">
        <h2 class="panel-title">⚡ 活跃新生问题警报栏 <span class="badge badge-neutral" id="issues-count-badge">0</span></h2>
        <p class="panel-subtitle">自动检测硬门禁违约、安全裕量预警、跨记录冲突、时效到期及下游人工结论待复核项</p>
      </div>
      <div class="filter-bar" id="issue-severity-filters" role="group" aria-label="按严重级别筛选问题">
        <button type="button" class="filter-btn active" data-sev="all">全部</button>
        <button type="button" class="filter-btn" data-sev="critical">严重阻断</button>
        <button type="button" class="filter-btn" data-sev="high">高风险</button>
        <button type="button" class="filter-btn" data-sev="medium">中度提醒</button>
        <button type="button" class="filter-btn" data-sev="low">低提醒</button>
      </div>
    </div>
    <div id="issues-feedback"></div>
    <div class="issues-list" id="issues-list"></div>
  </section>

  <!-- Section 2: Verdicts & Stale Doc Slots -->
  <section class="panel" id="causal-verdicts-section">
    <div class="panel-header">
      <div class="panel-title-group">
        <h2 class="panel-title">📌 自动编译结论卡与过时文档槽位监控</h2>
        <p class="panel-subtitle">自动编译区随事实变更同步刷新；人工判断保护区仅在实值变动时标黄告警，拒绝盲改人工论述</p>
      </div>
      <div id="slots-summary-badge"></div>
    </div>
    <div id="causal-verdicts-grid"></div>
    <div id="doc-slots-monitor"></div>
  </section>

  <!-- Section 3: Simulator & Commit -->
  <section class="panel" id="causal-simulator-section">
    <div class="panel-header">
      <div class="panel-title-group">
        <h2 class="panel-title">🧪 模拟改事实与确认落库</h2>
        <p class="panel-subtitle">先推演上游事实改动引发的全链路波及、连带违约与过时文档，确认闭环后再写入单一事实库</p>
      </div>
      <div class="filter-bar">
        <span class="badge badge-neutral" id="sim-eval-cap-badge">推演引擎就绪</span>
      </div>
    </div>
    <div id="scenario-presets-wrap"></div>
    <div class="sim-toolbar">
      <input type="search" id="fact-filter-input" class="sim-search-input" placeholder="按名称、分类或标识筛选事实项…">
      <label style="display:inline-flex;align-items:center;gap:6px;font-size:0.83rem;color:var(--ink-secondary);cursor:pointer;">
        <input type="checkbox" id="fact-only-modified"> 仅看已修改项
      </label>
    </div>
    <div id="facts-editor-container"></div>
    <div class="staged-bar">
      <div style="font-size:0.82rem;font-weight:700;color:var(--ink-secondary);">待推演 / 待写入变更集：</div>
      <div class="staged-chips" id="staged-patch-chips"></div>
      <div class="sim-commit-inputs">
        <input type="text" id="sim-reason-input" class="fact-control" placeholder="变更原因说明（例如：实测值更新 / 采纳反事实化解方案）">
        <input type="text" id="sim-actor-input" class="fact-control" value="engineer" placeholder="操作人">
      </div>
      <div class="sim-actions">
        <button type="button" class="btn btn-primary" id="btn-run-simulate">预览模拟影响</button>
        <button type="button" class="btn btn-success" id="btn-commit-patch">确认写入事实库</button>
        <button type="button" class="btn btn-outline" id="btn-reset-view">恢复当前事实库基线</button>
      </div>
    </div>
    <div id="sim-result-box"></div>
    <details class="changes-details" id="recent-changes-wrap">
      <summary id="recent-changes-summary">最近事实库变更审计记录</summary>
      <div class="changes-list" id="recent-changes-list"></div>
    </details>
  </section>

  <!-- Section 4: Interactive Layered SVG Causal DAG -->
  <section class="panel" id="causal-dag-section">
    <div class="panel-header">
      <div class="panel-title-group">
        <h2 class="panel-title">🕸️ 自动分层交互式因果图</h2>
        <p class="panel-subtitle">按因果拓扑最长路径自动分层排布；点击任意节点查看计算机制、上下游依赖及通往硬门禁的最短路径</p>
      </div>
      <div class="dag-zoom-group" role="group" aria-label="因果图缩放控制">
        <button type="button" class="btn btn-sm" id="dag-zoom-out" title="缩小">−</button>
        <button type="button" class="btn btn-sm" id="dag-zoom-100" title="恢复 100%">100%</button>
        <button type="button" class="btn btn-sm" id="dag-zoom-in" title="放大">+</button>
        <button type="button" class="btn btn-sm btn-outline" id="dag-zoom-reset">重置视图</button>
      </div>
    </div>
    <div class="dag-controls-row">
      <div class="filter-bar" id="dag-domain-filter" role="group" aria-label="按业务域筛选节点"></div>
    </div>
    <div class="dag-legend">
      <span class="legend-item"><span class="legend-swatch" style="background:#2563eb;"></span>正向驱动（+）</span>
      <span class="legend-item"><span class="legend-swatch" style="background:#dc2626;"></span>负向抑制（−）</span>
      <span class="legend-item"><span class="legend-swatch" style="background:#7c3aed;"></span>双向耦合（±）</span>
      <span class="legend-item"><span class="legend-swatch" style="background:#059669;height:10px;width:10px;"></span>硬门禁已达标</span>
      <span class="legend-item"><span class="legend-swatch" style="background:#dc2626;height:10px;width:10px;"></span>硬门禁未达标</span>
      <span class="legend-item"><span class="legend-swatch" style="background:#4f46e5;height:10px;width:10px;"></span>推演变化高亮</span>
    </div>
    <div class="dag-workspace">
      <div class="dag-viewport" id="dag-viewport"></div>
      <aside id="dag-node-inspector" aria-label="节点详情面板"></aside>
    </div>
  </section>

  <!-- Section 5: Tornado & Topology Audit -->
  <section class="panel" id="causal-analytics-section">
    <div class="panel-header">
      <div class="panel-title-group">
        <h2 class="panel-title">📊 龙卷风敏感度排序与拓扑审计</h2>
        <p class="panel-subtitle">量化单杠杆扰动对核心结果指标与硬门禁的综合冲击，并识别高分叉源头、高汇聚碰撞点与结构混淆陷阱</p>
      </div>
    </div>
    <div class="analytics-grid">
      <div class="analytics-card" id="tornado-panel"></div>
      <div class="analytics-card" id="topology-panel"></div>
    </div>
  </section>
</div>

__BUILD_INFO_SCRIPT__
<script type="application/json" id="causal-ssot-bundle">__BUNDLE_JSON__</script>
<script>
(function () {
  "use strict";

  const BUNDLE = JSON.parse(document.getElementById("causal-ssot-bundle").textContent);
  const SCHEMA = BUNDLE.schema || {};
  const API_BASE = BUNDLE.apiBase || "/api/causal";
  const FACT_CHOICES = BUNDLE.factChoices || {};
  const PRECOMPUTED_FIXES = BUNDLE.precomputedFixes || {};
  const GATE_STATUS_TEXTS = BUNDLE.gateStatusTexts || {};
  const EMBEDDED_BUILD_INFO = BUNDLE.buildInfo || {
    factsRev: (BUNDLE.state || {}).rev != null ? (BUNDLE.state || {}).rev : null,
    upstreamSha256: "",
    enabled: false
  };
  const PENDING_LABEL = BUNDLE.pendingConfirmationLabel || "待确认";

  function gateTier(gate) {
    if (!gate) return "nogo";
    if (gate.tier_status) return gate.tier_status;
    if (gate.passed) return "target_met";
    if (gate.challenge_only) return "challenge_unmet";
    if (gate.floor_limit != null && gate.floor_passed) return "floor_met";
    return "nogo";
  }

  function gateStatusObj(nid, gate) {
    const tier = gateTier(gate);
    const table = GATE_STATUS_TEXTS[nid];
    if (table && table[tier]) return table[tier];
    if (gate && gate.status_text && gate.status_text.tier === tier) return gate.status_text;
    const tone = tier === "target_met" ? "pass" : (tier === "floor_met" ? "warn" : (tier === "challenge_unmet" ? "info" : "fail"));
    const fallbackBadge = tier === "target_met"
      ? "已达标"
      : (tier === "floor_met" ? "守住底线，未达挑战目标" : (tier === "challenge_unmet" ? "未达挑战目标，未设底线" : "未达底线"));
    const fallbackPrefix = tier === "target_met"
      ? "【已达标】"
      : (tier === "floor_met" ? "【守住底线·未达挑战目标】" : (tier === "challenge_unmet" ? "【挑战目标未达成】" : "【未达底线】"));
    return {
      tier: tier,
      tone: tone,
      badge: fallbackBadge,
      title_prefix: fallbackPrefix,
      requirement: gate ? ((gate.comparator || "") + " " + formatNumber(gate.limit) + (gate.unit ? " " + gate.unit : "")).trim() : ""
    };
  }

  function toneBadgeClass(tone) {
    if (tone === "pass") return "badge-pass";
    if (tone === "warn") return "badge-medium";
    if (tone === "info") return "badge-low";
    return "badge-critical";
  }

  const DOMAIN_PALETTE = [
    "#2563eb", "#0891b2", "#7c3aed", "#059669",
    "#d97706", "#db2777", "#4f46e5", "#0d9488"
  ];

  const SEVERITY_LABEL = {
    critical: "严重阻断",
    high: "高风险",
    medium: "中度提醒",
    low: "低提醒"
  };

  const ISSUE_TYPE_LABEL = {
    gate_violation: "硬门禁违约",
    margin_warning: "裕量预警",
    fact_contradiction: "跨记录冲突",
    contradiction: "跨记录冲突",
    evidence_expiry: "时效与证据预警",
    expiry_warning: "时效与证据预警",
    stale_conclusion: "下游结论待复核"
  };

  const ISSUE_STATUS_LABEL = {
    open: "待处理",
    acknowledged: "已确认知晓",
    resolved: "已化解闭环"
  };

  const SLOT_KIND_LABEL = {
    auto_compiled: "自动编译区",
    human_guarded: "人工判断保护区"
  };

  const ROLE_LABEL = {
    exogenous: "外部可控杠杆",
    mediator: "中间传导指标",
    gate: "硬门禁节点"
  };

  const TRANSITION_LABEL = {
    collateral_violation: "连带违约（由达标转为未达标）",
    newly_closed: "新闭环（由未达标转为达标）",
    still_failing: "仍未达标",
    safe_preserved: "持续达标"
  };

  // Index schema lookups
  const NODE_MAP = {};
  const DOMAIN_MAP = {};
  const CHILDREN_MAP = {};
  const PARENTS_MAP = {};
  const EDGE_MAP = {};

  (SCHEMA.domains || []).forEach(function (d, idx) {
    DOMAIN_MAP[d.id] = {
      id: d.id,
      title: d.title,
      description: d.description || "",
      color: d.color || DOMAIN_PALETTE[idx % DOMAIN_PALETTE.length],
      order: idx
    };
  });

  (SCHEMA.nodes || []).forEach(function (n) {
    NODE_MAP[n.node_id] = n;
    CHILDREN_MAP[n.node_id] = [];
    PARENTS_MAP[n.node_id] = Array.isArray(n.parents) ? n.parents.slice() : [];
  });

  (SCHEMA.edges || []).forEach(function (e) {
    if (CHILDREN_MAP[e.parent]) CHILDREN_MAP[e.parent].push(e.child);
    EDGE_MAP[e.parent + "->" + e.child] = e;
  });

  // Compile JS expression evaluators if supported
  const JS_EVALUATORS = {};
  if (SCHEMA.client_expr_eval_supported) {
    (SCHEMA.nodes || []).forEach(function (n) {
      if (n.role !== "exogenous" && typeof n.js_expr === "string" && n.js_expr.length > 0) {
        try {
          JS_EVALUATORS[n.node_id] = new Function("p", "return (" + n.js_expr + ");");
        } catch (_err) {
          JS_EVALUATORS[n.node_id] = null;
        }
      }
    });
  }

  // Mutable UI state
  let mode = "offline";
  let baselineState = deepClone(BUNDLE.state || {});
  let overlayState = null; // { label, patch, simResult }
  let stagedDraft = {}; // fact_id -> current form value
  let severityFilter = "all";
  let domainFilter = "all";
  let dagZoom = 1.0;
  let selectedNodeId = null;
  let factSearchQuery = "";
  let factOnlyModified = false;

  // Helpers
  function deepClone(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function escapeHtml(val) {
    return String(val == null ? "" : val)
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function canonicalPatchKey(patch) {
    const keys = Object.keys(patch || {}).sort();
    const norm = {};
    for (let i = 0; i < keys.length; i++) {
      norm[keys[i]] = patch[keys[i]];
    }
    return JSON.stringify(norm);
  }

  function formatNumber(num) {
    if (typeof num !== "number" || !isFinite(num)) return String(num);
    if (Number.isInteger(num)) return String(num);
    return Number(num.toFixed(4)).toString();
  }

  function formatDisplay(val, unit) {
    if (val === null || val === undefined) return "—";
    if (typeof val === "boolean") return val ? "开启" : "关闭";
    const labels = SCHEMA.display_labels || {};
    if (typeof val === "string") {
      const mapped = Object.prototype.hasOwnProperty.call(labels, val) ? labels[val] : val;
      return unit ? (mapped + " " + unit).trim() : mapped;
    }
    if (typeof val === "number") {
      const txt = formatNumber(val);
      return unit ? (txt + " " + unit).trim() : txt;
    }
    return unit ? (String(val) + " " + unit).trim() : String(val);
  }

  function truncateVisual(str, maxUnits) {
    const text = String(str || "");
    let units = 0;
    let out = "";
    for (let i = 0; i < text.length; i++) {
      const ch = text[i];
      const w = ch.charCodeAt(0) > 255 ? 2 : 1;
      if (units + w > maxUnits) {
        return out + "…";
      }
      out += ch;
      units += w;
    }
    return out;
  }

  function shellQuoteArg(str) {
    const s = String(str);
    if (/^[A-Za-z0-9_./:=+-]+$/.test(s)) return s;
    return '"' + s.replace(/\\/g, "\\\\").replace(/"/g, '\\"') + '"';
  }

  function buildCliCommand(action, patch, reason) {
    const parts = ["causal-ssot", action];
    const keys = Object.keys(patch || {}).sort();
    for (let i = 0; i < keys.length; i++) {
      const k = keys[i];
      const v = patch[k];
      const vStr = typeof v === "boolean" ? (v ? "true" : "false") : String(v);
      parts.push("--set", shellQuoteArg(k + "=" + vStr));
    }
    if (reason && String(reason).trim()) {
      parts.push("--reason", shellQuoteArg(String(reason).trim()));
    }
    return parts.join(" ");
  }

  function resetDraftToBaseline() {
    stagedDraft = {};
    const facts = baselineState.facts || {};
    Object.keys(facts).forEach(function (fid) {
      stagedDraft[fid] = facts[fid].value;
    });
  }

  function getStagedPatch() {
    const patch = {};
    const facts = baselineState.facts || {};
    Object.keys(facts).forEach(function (fid) {
      const baseVal = facts[fid].value;
      const curVal = Object.prototype.hasOwnProperty.call(stagedDraft, fid) ? stagedDraft[fid] : baseVal;
      if (curVal !== baseVal) {
        patch[fid] = curVal;
      }
    });
    return patch;
  }

  function coerceFormValue(raw, valueType) {
    if (valueType === "bool") {
      if (typeof raw === "boolean") return raw;
      const low = String(raw).trim().toLowerCase();
      return low === "true" || low === "1" || low === "yes" || low === "开启";
    }
    if (valueType === "int") {
      const n = Number(raw);
      return Number.isFinite(n) ? Math.round(n) : 0;
    }
    if (valueType === "float") {
      const n = Number(raw);
      return Number.isFinite(n) ? n : 0;
    }
    return String(raw);
  }

  function getActiveValues() {
    if (overlayState && overlayState.simResult && overlayState.simResult.afterValues) {
      return overlayState.simResult.afterValues;
    }
    return baselineState.values || {};
  }

  function getActiveGates() {
    if (overlayState && overlayState.simResult && overlayState.simResult.afterGates) {
      return overlayState.simResult.afterGates;
    }
    return baselineState.gates || {};
  }

  function getOverlayChangedNodeIds() {
    const set = new Set();
    if (!overlayState || !overlayState.simResult) return set;
    const sim = overlayState.simResult;
    const facts = baselineState.facts || {};
    (sim.changedFacts || []).forEach(function (cf) {
      const fm = facts[cf.fact_id];
      if (fm && fm.bound_lever_id) set.add(fm.bound_lever_id);
      if (NODE_MAP[cf.fact_id]) set.add(cf.fact_id);
    });
    (sim.impactedNodes || []).forEach(function (n) {
      set.add(n.node_id);
    });
    return set;
  }

  function getOverlayHighlightEdges() {
    const edgeSet = new Set();
    if (!overlayState || !overlayState.simResult) return edgeSet;
    const sim = overlayState.simResult;
    const changed = getOverlayChangedNodeIds();
    (sim.gateTransitions || []).forEach(function (gt) {
      if (gt.transition === "collateral_violation" || gt.transition === "newly_closed") {
        (gt.causal_paths || []).forEach(function (path) {
          for (let i = 0; i < path.length - 1; i++) {
            edgeSet.add(path[i] + "->" + path[i + 1]);
          }
        });
      }
    });
    (SCHEMA.edges || []).forEach(function (e) {
      if (changed.has(e.parent) && changed.has(e.child)) {
        edgeSet.add(e.parent + "->" + e.child);
      }
    });
    return edgeSet;
  }

  // Client-side topological evaluator for offline custom simulation
  function checkGate(comparator, value, limit) {
    if (comparator === "<=") return value <= limit + 1e-12;
    if (comparator === ">=") return value >= limit - 1e-12;
    if (comparator === "<") return value < limit - 1e-12;
    if (comparator === ">") return value > limit + 1e-12;
    if (comparator === "==") return Math.abs(value - limit) <= 1e-9;
    return false;
  }

  function computeGateMargin(comparator, value, limit) {
    let m = 0;
    if (comparator === "<=" || comparator === "<") m = limit - value;
    else if (comparator === ">=" || comparator === ">") m = value - limit;
    else if (comparator === "==") m = checkGate("==", value, limit) ? 0 : -Math.abs(value - limit);
    return Math.round(m * 10000) / 10000;
  }

  function findShortestPaths(startId, targetId, maxPaths) {
    const limit = maxPaths || 3;
    const results = [];
    const queue = [[startId]];
    let minLen = null;
    let expanded = 0;
    while (queue.length > 0 && results.length < limit && expanded < 1500) {
      const path = queue.shift();
      expanded += 1;
      if (minLen !== null && path.length > minLen) break;
      const last = path[path.length - 1];
      if (last === targetId) {
        minLen = path.length;
        results.push(path);
        continue;
      }
      const nexts = CHILDREN_MAP[last] || [];
      for (let i = 0; i < nexts.length; i++) {
        const nxt = nexts[i];
        if (path.indexOf(nxt) === -1) {
          queue.push(path.concat([nxt]));
        }
      }
    }
    return results;
  }

  function simulateClientSide(patch, reason) {
    const facts = baselineState.facts || {};
    const changedFacts = [];
    const leverOverrides = {};
    const changedFactIds = [];

    Object.keys(patch).forEach(function (fid) {
      const fm = facts[fid];
      if (!fm) return;
      const afterVal = coerceFormValue(patch[fid], fm.value_type);
      if (afterVal !== fm.value) {
        changedFactIds.push(fid);
        changedFacts.push({
          fact_id: fid,
          label: fm.label,
          before: fm.value,
          after: afterVal,
          unit: fm.unit || ""
        });
        if (fm.bound_lever_id) {
          leverOverrides[fm.bound_lever_id] = afterVal;
        }
      }
    });

    const baseVals = baselineState.values || {};
    const baseGates = baselineState.gates || {};
    const afterValues = {};
    const topo = SCHEMA.topo_order || Object.keys(NODE_MAP);

    for (let i = 0; i < topo.length; i++) {
      const nid = topo[i];
      const node = NODE_MAP[nid];
      if (!node) continue;
      if (node.role === "exogenous") {
        afterValues[nid] = Object.prototype.hasOwnProperty.call(leverOverrides, nid)
          ? leverOverrides[nid]
          : baseVals[nid];
      } else {
        const fn = JS_EVALUATORS[nid];
        if (typeof fn !== "function") {
          return null;
        }
        const scope = {};
        const pars = node.parents || [];
        for (let j = 0; j < pars.length; j++) {
          scope[pars[j]] = afterValues[pars[j]];
        }
        afterValues[nid] = fn(scope);
      }
    }

    const impactedNodes = [];
    for (let i = 0; i < topo.length; i++) {
      const nid = topo[i];
      const node = NODE_MAP[nid];
      if (!node) continue;
      if (baseVals[nid] !== afterValues[nid]) {
        impactedNodes.push({
          node_id: nid,
          title: node.title,
          domain_title: node.domain_title,
          role: node.role,
          before: baseVals[nid],
          after: afterValues[nid],
          unit: node.unit || ""
        });
      }
    }

    const afterGates = {};
    const gateTransitions = [];
    const collateralViolations = [];
    const newlyClosedGates = [];
    let allGatesPassed = true;
    const changedLevers = Object.keys(leverOverrides);

    for (let i = 0; i < topo.length; i++) {
      const nid = topo[i];
      const node = NODE_MAP[nid];
      if (!node || !node.gate) continue;
      const val = Number(afterValues[nid]);
      const passed = checkGate(node.gate.comparator, val, Number(node.gate.limit));
      allGatesPassed = allGatesPassed && passed;
      const margin = computeGateMargin(node.gate.comparator, val, Number(node.gate.limit));
      const floorLim = node.gate.floor_limit != null ? Number(node.gate.floor_limit) : null;
      const challengeOnly = Boolean(node.gate.challenge_only);
      const floorPassed = floorLim != null ? checkGate(node.gate.comparator, val, floorLim) : (challengeOnly ? true : passed);
      const tierStatus = passed ? "target_met" : (challengeOnly ? "challenge_unmet" : (floorLim != null && floorPassed ? "floor_met" : "nogo"));
      const baseGate = baseGates[nid] || {};
      const stObj = gateStatusObj(nid, {
        tier_status: tierStatus,
        passed: passed,
        floor_limit: floorLim,
        floor_passed: floorPassed,
        challenge_only: challengeOnly,
        comparator: node.gate.comparator,
        limit: node.gate.limit,
        unit: node.unit || ""
      });
      afterGates[nid] = {
        node_id: nid,
        symbol: node.symbol || nid,
        gate_name: node.gate.name,
        rationale: node.gate.rationale,
        domain_id: node.domain_id,
        domain_title: node.domain_title,
        unit: node.unit || "",
        comparator: node.gate.comparator,
        limit: node.gate.limit,
        target_limit: node.gate.limit,
        floor_limit: floorLim,
        challenge_only: challengeOnly,
        value: val,
        passed: passed,
        floor_passed: floorPassed,
        tier_status: tierStatus,
        margin: margin,
        source_kind: node.gate.source_kind || baseGate.source_kind || "",
        source_ref: node.gate.source_ref || baseGate.source_ref || "",
        source_label: baseGate.source_label || "",
        needs_confirmation: Boolean(node.gate.needs_confirmation || baseGate.needs_confirmation),
        confirmation_label: baseGate.confirmation_label || "",
        status_text: stObj
      };

      const gb = baseGates[nid] || afterGates[nid];
      let transition = "safe_preserved";
      if (gb.passed && !passed) {
        transition = "collateral_violation";
        collateralViolations.push(nid);
      } else if (!gb.passed && passed) {
        transition = "newly_closed";
        newlyClosedGates.push(nid);
      } else if (!gb.passed && !passed) {
        transition = "still_failing";
      }

      const paths = [];
      for (let li = 0; li < changedLevers.length; li++) {
        const sp = findShortestPaths(changedLevers[li], nid, 2);
        for (let pi = 0; pi < sp.length; pi++) paths.push(sp[pi]);
      }

      gateTransitions.push({
        gate_id: nid,
        gate_name: node.gate.name,
        domain_id: node.domain_id,
        domain_title: node.domain_title,
        unit: node.unit || "",
        before_value: gb.value,
        after_value: val,
        delta: Math.round((val - Number(gb.value)) * 10000) / 10000,
        limit: node.gate.limit,
        comparator: node.gate.comparator,
        before_passed: gb.passed,
        after_passed: passed,
        transition: transition,
        causal_paths: paths
      });
    }

    const changedSet = new Set(changedFactIds.concat(impactedNodes.map(function (x) { return x.node_id; })));
    const staleDocSlots = [];
    (baselineState.documentSlots || []).forEach(function (sl) {
      if (sl.slot_kind === "human_guarded" && changedFacts.length > 0) {
        const watched = sl.watched_nodes || [];
        const touched = watched.some(function (w) { return changedSet.has(w); });
        if (touched) {
          staleDocSlots.push({
            slot_id: sl.slot_id,
            doc_path: sl.doc_path,
            slot_kind: sl.slot_kind,
            verdict_id: sl.verdict_id,
            title: sl.title,
            stale_reason: "上游受监控节点或事实在推演中发生变动"
          });
        }
      }
    });

    const newlyOpenedIssues = collateralViolations.map(function (gid) {
      return {
        issue_id: "gate_violation::" + gid,
        title: "【新引发连带违约】" + afterGates[gid].gate_name,
        severity: "critical"
      };
    });
    const newlyResolvedIssues = newlyClosedGates.map(function (gid) {
      return {
        issue_id: "gate_violation::" + gid,
        title: "【硬门禁已闭环】" + afterGates[gid].gate_name,
        severity: "high"
      };
    });

    return {
      ok: true,
      mode: "simulate_offline_client",
      reason: reason || "",
      changedFacts: changedFacts,
      impactedNodes: impactedNodes,
      collateralViolations: collateralViolations,
      newlyClosedGates: newlyClosedGates,
      gateTransitions: gateTransitions,
      verdictsDiff: [],
      staleDocSlots: staleDocSlots,
      newlyOpenedIssues: newlyOpenedIssues,
      newlyResolvedIssues: newlyResolvedIssues,
      afterValues: afterValues,
      afterGates: afterGates,
      allGatesPassed: allGatesPassed
    };
  }

  // Rendering Functions
  function updateModePill() {
    const pill = document.getElementById("mode-pill");
    const txt = document.getElementById("mode-pill-text");
    const cap = document.getElementById("sim-eval-cap-badge");
    if (mode === "live") {
      pill.className = "hero-pill mode-live";
      txt.textContent = "本机实时 API 已连接";
      if (cap) {
        cap.className = "badge badge-pass";
        cap.textContent = "实时后端推演与落库已就绪";
      }
    } else {
      pill.className = "hero-pill mode-offline";
      txt.textContent = "离线自包含快照模式";
      if (cap) {
        if (SCHEMA.client_expr_eval_supported) {
          cap.className = "badge badge-low";
          cap.textContent = "离线浏览器全图实时推演已启用";
        } else {
          cap.className = "badge badge-neutral";
          cap.textContent = "离线预计算快照模式";
        }
      }
    }
  }

  function renderHeroAndKpis() {
    const revEl = document.getElementById("hero-rev-badge");
    const asofEl = document.getElementById("hero-asof-badge");
    revEl.textContent = "版本 v" + (baselineState.rev || 1);
    asofEl.textContent = "基准日期 " + (baselineState.asOfDate || "—");

    const gates = getActiveGates();
    const baseGates = baselineState.gates || {};
    const gateIds = Object.keys(gates);
    const passedCount = gateIds.filter(function (g) { return gates[g].passed; }).length;
    const failedCount = gateIds.length - passedCount;
    const basePassedCount = Object.keys(baseGates).filter(function (g) { return baseGates[g].passed; }).length;

    const bar = document.getElementById("global-verdict-bar");
    const activeIssues = baselineState.activeIssues || [];
    const staleCount = (baselineState.documentSlots || []).filter(function (s) { return s.stale_flag; }).length;

    if (overlayState) {
      bar.className = "verdict-overlay";
      const sim = overlayState.simResult || {};
      const colCount = (sim.collateralViolations || []).length;
      const closedCount = (sim.newlyClosedGates || []).length;
      const deltaText = "硬门禁通过数：" + basePassedCount + "/" + gateIds.length + " → " + passedCount + "/" + gateIds.length
        + (closedCount > 0 ? "（新闭环 " + closedCount + " 项）" : "")
        + (colCount > 0 ? "（连带违约 " + colCount + " 项）" : "");
      bar.innerHTML =
        '<div class="verdict-bar-main">' +
          '<div class="verdict-bar-headline">🧪 正在反事实推演视图中预览：' + escapeHtml(overlayState.label || "自定义变更集") + '</div>' +
          '<div class="verdict-bar-sub">' + escapeHtml(deltaText) + ' · 下方指标卡、因果图节点与推演面板均已实时联动更新</div>' +
        '</div>' +
        '<div class="verdict-bar-actions">' +
          '<a class="btn btn-sm btn-hero" href="#causal-simulator-section">查看推演明细 / 落库</a>' +
          '<button type="button" class="btn btn-sm btn-hero" id="bar-reset-overlay-btn">恢复当前事实库基线</button>' +
        '</div>';
      const barResetBtn = document.getElementById("bar-reset-overlay-btn");
      if (barResetBtn) {
        barResetBtn.addEventListener("click", resetOverlayToBaseline);
      }
    } else if (gateIds.length === 0) {
      bar.className = "verdict-pass";
      bar.innerHTML =
        '<div class="verdict-bar-main">' +
          '<div class="verdict-bar-headline">系统因果快照已就绪</div>' +
          '<div class="verdict-bar-sub">当前模型含 ' + (SCHEMA.nodes || []).length + ' 个因果节点、' + activeIssues.length + ' 项活跃提示、' + staleCount + ' 处待复核文档槽位。</div>' +
        '</div>';
    } else if (failedCount === 0) {
      bar.className = "verdict-pass";
      bar.innerHTML =
        '<div class="verdict-bar-main">' +
          '<div class="verdict-bar-headline">✅ 全部 ' + passedCount + '/' + gateIds.length + ' 项硬门禁达标</div>' +
          '<div class="verdict-bar-sub">当前事实库处于可行闭环状态 · 活跃问题 ' + activeIssues.length + ' 项 · 待复核文档槽位 ' + staleCount + ' 处</div>' +
        '</div>';
    } else {
      const nogoIds = gateIds.filter(function (g) { return gateTier(gates[g]) === "nogo"; });
      const failedNames = gateIds.filter(function (g) { return !gates[g].passed; }).map(function (g) { return gates[g].gate_name; });
      if (nogoIds.length === 0) {
        bar.className = "verdict-pass";
        bar.innerHTML =
          '<div class="verdict-bar-main">' +
            '<div class="verdict-bar-headline">✅ 底线目标全部守住 · ' + passedCount + '/' + gateIds.length + ' 项达到挑战目标（' + failedCount + ' 项待冲刺）</div>' +
            '<div class="verdict-bar-sub">未达挑战目标：' + escapeHtml(failedNames.slice(0, 4).join("、")) + (failedNames.length > 4 ? " 等" : "") + ' · 活跃问题 ' + activeIssues.length + ' 项 · 待复核文档 ' + staleCount + ' 处</div>' +
          '</div>' +
          '<div class="verdict-bar-actions">' +
            '<a class="btn btn-sm btn-hero" href="#causal-issues-section">查看优化方案</a>' +
          '</div>';
      } else {
        bar.className = "verdict-fail";
        bar.innerHTML =
          '<div class="verdict-bar-main">' +
            '<div class="verdict-bar-headline">⚠️ 硬门禁未闭环：' + passedCount + '/' + gateIds.length + ' 项达标（' + nogoIds.length + ' 项未达底线）</div>' +
            '<div class="verdict-bar-sub">未达标门禁：' + escapeHtml(failedNames.slice(0, 4).join("、")) + (failedNames.length > 4 ? " 等" : "") + ' · 活跃问题 ' + activeIssues.length + ' 项 · 待复核文档 ' + staleCount + ' 处</div>' +
          '</div>' +
          '<div class="verdict-bar-actions">' +
            '<a class="btn btn-sm btn-hero" href="#causal-issues-section">查看一键反事实化解</a>' +
          '</div>';
      }
    }

    // KPI Strip
    const strip = document.getElementById("kpi-strip");
    let metrics = Array.isArray(SCHEMA.outcome_metrics) && SCHEMA.outcome_metrics.length > 0
      ? SCHEMA.outcome_metrics.slice()
      : gateIds.slice(0, 6);
    if (metrics.length === 0) {
      metrics = (SCHEMA.nodes || []).filter(function (n) { return n.role !== "exogenous"; }).slice(0, 6).map(function (n) { return n.node_id; });
    }
    const vals = getActiveValues();
    const baseVals = baselineState.values || {};

    strip.innerHTML = metrics.map(function (nid) {
      const node = NODE_MAP[nid];
      if (!node) return "";
      const val = vals[nid];
      const baseVal = baseVals[nid];
      const gate = gates[nid];
      const changed = overlayState && val !== baseVal;
      const stObj = gate ? gateStatusObj(nid, gate) : null;
      const cls = stObj ? ("kpi-" + stObj.tone) : "kpi-neutral";
      const statusText = stObj ? stObj.badge : (node.domain_title || "");
      const pendingChip = gate && gate.needs_confirmation
        ? '<span class="chip-pending" title="门禁阈值来源标注为模型假设，请向负责人核实">' + escapeHtml(gate.confirmation_label || PENDING_LABEL) + '</span>'
        : "";
      return (
        '<div class="kpi-tile ' + cls + (changed ? " kpi-changed" : "") + '" data-focus-node="' + escapeHtml(nid) + '" title="点击定位到因果图节点">' +
          '<div class="kpi-label">' + escapeHtml(node.title) + '</div>' +
          '<div class="kpi-value">' + escapeHtml(formatDisplay(val, node.unit)) + '</div>' +
          '<div class="kpi-meta">' +
            '<span>' + escapeHtml(statusText) + '</span>' +
            pendingChip +
            (changed ? '<span class="kpi-diff">原 ' + escapeHtml(formatDisplay(baseVal, node.unit)) + '</span>' : '') +
          '</div>' +
        '</div>'
      );
    }).join("");

    strip.querySelectorAll("[data-focus-node]").forEach(function (el) {
      el.addEventListener("click", function () {
        const nid = el.getAttribute("data-focus-node");
        focusDagNode(nid);
      });
    });
  }

  function renderIssuesSection() {
    const allActive = baselineState.activeIssues || [];
    const badge = document.getElementById("issues-count-badge");
    badge.textContent = allActive.length + " 项活跃";
    badge.className = allActive.length > 0 ? "badge badge-high" : "badge badge-pass";

    const filtered = severityFilter === "all"
      ? allActive
      : allActive.filter(function (i) { return i.severity === severityFilter; });

    const container = document.getElementById("issues-list");
    if (allActive.length === 0) {
      container.innerHTML = '<div class="empty-state empty-pass">✅ 当前无活跃新生问题，所有硬门禁、跨记录约束与文档槽位均处于健康闭环状态。</div>';
      return;
    }
    if (filtered.length === 0) {
      container.innerHTML = '<div class="empty-state">当前严重级别筛选条件下无匹配问题，可切换「全部」查看。</div>';
      return;
    }

    container.innerHTML = filtered.map(function (iss, idx) {
      const sev = iss.severity || "medium";
      const sevLabel = SEVERITY_LABEL[sev] || sev;
      const typeLabel = ISSUE_TYPE_LABEL[iss.issue_type] || iss.issue_type || "系统预警";
      const statusLabel = ISSUE_STATUS_LABEL[iss.status] || iss.status || "待处理";
      const fixes = Array.isArray(iss.counterfactual_fixes) ? iss.counterfactual_fixes : [];
      const docs = Array.isArray(iss.impacted_docs) ? iss.impacted_docs : [];

      const docsHtml = docs.length > 0
        ? '<div class="impacted-docs-row"><span>波及文档：</span>' +
            docs.map(function (d) {
              const kindTxt = SLOT_KIND_LABEL[d.slot_kind] || d.slot_kind || "";
              return '<span class="doc-chip">' + escapeHtml(d.title || d.slot_id) + '（' + escapeHtml(kindTxt) + ' · ' + escapeHtml(d.doc_path) + '）</span>';
            }).join("") +
          '</div>'
        : "";

      const fixesHtml = fixes.length > 0
        ? '<div class="fixes-box">' +
            '<div style="font-size:0.8rem;font-weight:700;color:#0369a1;">已验证反事实化解建议（点击可立即在因果图与模拟抽屉中预览）：</div>' +
            fixes.map(function (fx, fIdx) {
              const remCount = Array.isArray(fx.remaining_failed_gates) ? fx.remaining_failed_gates.length : null;
              const closureBadge = fx.all_gates_passed === true
                ? '<span class="badge badge-pass">全部门禁同时闭环</span>'
                : (remCount !== null && remCount > 0 ? '<span class="badge badge-medium">其余 ' + remCount + ' 项门禁待协同关闭</span>' : '');
              return (
                '<div class="fix-row">' +
                  '<div class="fix-info">' +
                    '<div class="fix-label">' + escapeHtml(fx.label || "建议反事实方案") + ' ' + closureBadge + '</div>' +
                    (fx.rationale ? '<div class="fix-rationale">' + escapeHtml(fx.rationale) + '</div>' : '') +
                  '</div>' +
                  '<button type="button" class="btn btn-primary btn-sm btn-apply-fix" data-issue-idx="' + idx + '" data-fix-idx="' + fIdx + '">一键在图上载入反事实化解</button>' +
                '</div>'
              );
            }).join("") +
          '</div>'
        : "";

      const ackedHtml = iss.ack_note
        ? '<div style="font-size:0.79rem;color:var(--ink-muted);overflow-wrap:anywhere;">已登记复核备注：' + escapeHtml(iss.ack_note) + '</div>'
        : "";

      return (
        '<article class="issue-card sev-' + escapeHtml(sev) + '" data-issue-id="' + escapeHtml(iss.issue_id) + '">' +
          '<div class="issue-head">' +
            '<div class="issue-badges">' +
              '<span class="badge badge-' + escapeHtml(sev) + '">' + escapeHtml(sevLabel) + '</span>' +
              '<span class="badge badge-neutral">' + escapeHtml(typeLabel) + '</span>' +
              '<span class="badge badge-neutral">' + escapeHtml(iss.domain_title || "未分域") + '</span>' +
              '<span class="badge ' + (iss.status === "acknowledged" ? "badge-low" : "badge-medium") + '">' + escapeHtml(statusLabel) + '</span>' +
            '</div>' +
            (iss.affected_node_id && NODE_MAP[iss.affected_node_id]
              ? '<button type="button" class="btn btn-outline btn-sm btn-locate-node" data-node-id="' + escapeHtml(iss.affected_node_id) + '">在因果图中定位节点</button>'
              : '') +
          '</div>' +
          '<h3 class="issue-title">' + escapeHtml(iss.title) + '</h3>' +
          '<div class="causal-chain-box"><strong>因果传导链：</strong>' + escapeHtml(iss.causal_chain || "—") + '</div>' +
          '<div class="issue-grid">' +
            '<div class="issue-kv"><div class="issue-k">变更前 / 基线</div><div class="issue-v">' + escapeHtml(iss.before_value || "—") + '</div></div>' +
            '<div class="issue-kv"><div class="issue-k">当前状态值</div><div class="issue-v">' + escapeHtml(iss.after_value || "—") + '</div></div>' +
            '<div class="issue-kv"><div class="issue-k">门限 / 规范要求</div><div class="issue-v">' + escapeHtml(iss.threshold_desc || "—") + '</div></div>' +
            '<div class="issue-kv"><div class="issue-k">裕量 / 偏差说明</div><div class="issue-v">' + escapeHtml(iss.margin_desc || "—") + '</div></div>' +
          '</div>' +
          docsHtml +
          fixesHtml +
          ackedHtml +
          '<div class="issue-footer">' +
            '<div class="ack-controls">' +
              '<input type="text" class="ack-note-input" placeholder="可选：输入人工复核说明…" value="">' +
              '<button type="button" class="btn btn-outline btn-sm btn-ack-issue" data-issue-id="' + escapeHtml(iss.issue_id) + '">确认已知晓 / 标记复核</button>' +
            '</div>' +
          '</div>' +
          '<div class="issue-ack-feedback"></div>' +
        '</article>'
      );
    }).join("");

    // Bind events
    container.querySelectorAll(".btn-apply-fix").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const iIdx = Number(btn.getAttribute("data-issue-idx"));
        const fIdx = Number(btn.getAttribute("data-fix-idx"));
        const iss = filtered[iIdx];
        if (!iss || !iss.counterfactual_fixes || !iss.counterfactual_fixes[fIdx]) return;
        const fx = iss.counterfactual_fixes[fIdx];
        applyCounterfactualPatch(fx.patch || {}, fx.label || "反事实化解方案", iss.affected_node_id || null);
      });
    });

    container.querySelectorAll(".btn-locate-node").forEach(function (btn) {
      btn.addEventListener("click", function () {
        focusDagNode(btn.getAttribute("data-node-id"));
      });
    });

    container.querySelectorAll(".btn-ack-issue").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const card = btn.closest(".issue-card");
        const noteInput = card ? card.querySelector(".ack-note-input") : null;
        const feedbackEl = card ? card.querySelector(".issue-ack-feedback") : null;
        const issueId = btn.getAttribute("data-issue-id");
        const note = (noteInput && noteInput.value.trim()) ? noteInput.value.trim() : "已人工复核确认";
        handleAckIssue(issueId, note, feedbackEl);
      });
    });
  }

  function renderVerdictsAndSlots() {
    const verdicts = baselineState.verdicts || [];
    const grid = document.getElementById("causal-verdicts-grid");
    if (verdicts.length === 0) {
      grid.innerHTML = '<div class="empty-state">当前模型尚未配置自动结论卡片。</div>';
    } else {
      grid.innerHTML = verdicts.map(function (v) {
        const st = String(v.status || "").toLowerCase();
        const cls = (st === "pass" || st === "ok" || st === "go")
          ? "v-pass"
          : ((st === "fail" || st === "block" || st === "error") ? "v-fail" : "v-warn");
        const badgeCls = cls === "v-pass" ? "badge-pass" : (cls === "v-fail" ? "badge-critical" : "badge-medium");
        const fallbackStatus = cls === "v-pass" ? "已达标" : (cls === "v-fail" ? "未闭环" : "有条件关注");
        return (
          '<div class="verdict-card ' + cls + '">' +
            '<div class="verdict-card-head">' +
              '<h3 class="verdict-card-title">' + escapeHtml(v.title) + '</h3>' +
              '<span class="badge ' + badgeCls + '">' + escapeHtml(v.status_label || fallbackStatus) + '</span>' +
            '</div>' +
            '<p class="verdict-summary">' + escapeHtml(v.summary || "") + '</p>' +
            (v.detail ? '<p class="verdict-detail">' + escapeHtml(v.detail) + '</p>' : '') +
            '<div style="font-size:0.74rem;color:var(--ink-muted);">监控节点数：' + (v.watched_nodes || []).length + ' · 签名 <span class="mono-code">' + escapeHtml(v.upstream_hash || "") + '</span></div>' +
          '</div>'
        );
      }).join("");
    }

    const slots = baselineState.documentSlots || [];
    const staleCount = slots.filter(function (s) { return s.stale_flag; }).length;
    const summaryBadge = document.getElementById("slots-summary-badge");
    if (slots.length === 0) {
      summaryBadge.innerHTML = '<span class="badge badge-neutral">无登记文档槽位</span>';
    } else if (staleCount > 0) {
      summaryBadge.innerHTML = '<span class="badge badge-medium">' + staleCount + ' 处人工保护区待复核 / 共 ' + slots.length + ' 处槽位</span>';
    } else {
      summaryBadge.innerHTML = '<span class="badge badge-pass">全部 ' + slots.length + ' 处文档槽位已同步一致</span>';
    }

    const monitor = document.getElementById("doc-slots-monitor");
    if (slots.length === 0) {
      monitor.innerHTML = '<div class="empty-state">当前项目尚未登记下游文档槽位。</div>';
      return;
    }

    monitor.innerHTML =
      '<div class="table-scroll">' +
        '<table class="data-table">' +
          '<thead>' +
            '<tr>' +
              '<th>文档槽位</th>' +
              '<th>保护类型</th>' +
              '<th>同步状态</th>' +
              '<th>目标文档路径</th>' +
              '<th>变更/过时原因</th>' +
            '</tr>' +
          '</thead>' +
          '<tbody>' +
            slots.map(function (sl) {
              const kindTxt = SLOT_KIND_LABEL[sl.slot_kind] || sl.slot_kind;
              const kindBadge = sl.slot_kind === "human_guarded" ? "badge-purple" : "badge-low";
              const stateBadge = sl.stale_flag
                ? '<span class="badge badge-medium">⚠️ 已过时 · 待人工复核</span>'
                : '<span class="badge badge-pass">✓ 已同步一致</span>';
              return (
                '<tr class="' + (sl.stale_flag ? "slot-stale" : "") + '">' +
                  '<td><strong>' + escapeHtml(sl.title || sl.slot_id) + '</strong><div style="font-size:0.74rem;color:var(--ink-muted);">' + escapeHtml(sl.slot_id) + '</div></td>' +
                  '<td><span class="badge ' + kindBadge + '">' + escapeHtml(kindTxt) + '</span></td>' +
                  '<td>' + stateBadge + '</td>' +
                  '<td><span class="mono-code">' + escapeHtml(sl.doc_path) + '</span></td>' +
                  '<td style="overflow-wrap:anywhere;">' + escapeHtml(sl.stale_flag ? (sl.stale_reason || "上游事实已更新，请人工核对") : ("最近同步：" + (sl.last_synced_at || "—"))) + '</td>' +
                '</tr>'
              );
            }).join("") +
          '</tbody>' +
        '</table>' +
      '</div>';
  }

  function renderScenarioPresets() {
    const scenarios = SCHEMA.scenarios || [];
    const wrap = document.getElementById("scenario-presets-wrap");
    if (scenarios.length === 0) {
      wrap.innerHTML = "";
      return;
    }
    wrap.innerHTML =
      '<div class="scenario-bar">' +
        '<span style="font-size:0.82rem;font-weight:700;color:var(--ink-secondary);">预设推演方案：</span>' +
        scenarios.map(function (sc, idx) {
          return '<button type="button" class="btn btn-sm btn-outline btn-scenario-preset" data-sc-idx="' + idx + '" title="' + escapeHtml(sc.description || sc.title) + '">' + escapeHtml(sc.title) + '</button>';
        }).join("") +
      '</div>';

    wrap.querySelectorAll(".btn-scenario-preset").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const sc = scenarios[Number(btn.getAttribute("data-sc-idx"))];
        if (!sc) return;
        applyCounterfactualPatch(sc.do || {}, "预设方案：" + sc.title, null);
      });
    });
  }

  function getFactChoices(fid, fmeta) {
    if (FACT_CHOICES[fid] && FACT_CHOICES[fid].length > 0) return FACT_CHOICES[fid];
    if (fmeta.bound_lever_id && NODE_MAP[fmeta.bound_lever_id] && (NODE_MAP[fmeta.bound_lever_id].choices || []).length > 0) {
      return NODE_MAP[fmeta.bound_lever_id].choices;
    }
    return [];
  }

  function renderFactsEditor() {
    const facts = baselineState.facts || {};
    const fids = Object.keys(facts);
    const q = factSearchQuery.trim().toLowerCase();

    const levers = [];
    const ops = [];
    fids.forEach(function (fid) {
      const fm = facts[fid];
      const curVal = Object.prototype.hasOwnProperty.call(stagedDraft, fid) ? stagedDraft[fid] : fm.value;
      const isMod = curVal !== fm.value;
      if (factOnlyModified && !isMod) return;
      if (q) {
        const hay = (fid + " " + (fm.label || "") + " " + (fm.category || "")).toLowerCase();
        if (hay.indexOf(q) === -1) return;
      }
      if (fm.bound_lever_id) levers.push(fm);
      else ops.push(fm);
    });

    function buildGroupHtml(title, list) {
      if (list.length === 0) return "";
      return (
        '<div class="fact-group-title">' + escapeHtml(title) + ' <span class="badge badge-neutral">' + list.length + '</span></div>' +
        '<div class="facts-grid">' +
          list.map(function (fm) {
            const fid = fm.fact_id;
            const curVal = Object.prototype.hasOwnProperty.call(stagedDraft, fid) ? stagedDraft[fid] : fm.value;
            const isMod = curVal !== fm.value;
            const choices = getFactChoices(fid, fm);
            const node = fm.bound_lever_id ? NODE_MAP[fm.bound_lever_id] : null;
            let controlHtml = "";

            if (fm.value_type === "bool") {
              controlHtml =
                '<select class="fact-control" data-fact-id="' + escapeHtml(fid) + '" data-value-type="bool">' +
                  '<option value="true"' + (curVal === true ? " selected" : "") + '>开启</option>' +
                  '<option value="false"' + (curVal === false ? " selected" : "") + '>关闭</option>' +
                '</select>';
            } else if (choices.length > 0) {
              controlHtml =
                '<select class="fact-control" data-fact-id="' + escapeHtml(fid) + '" data-value-type="' + escapeHtml(fm.value_type) + '">' +
                  choices.map(function (opt) {
                    const selected = String(opt) === String(curVal) ? " selected" : "";
                    return '<option value="' + escapeHtml(opt) + '"' + selected + '>' + escapeHtml(formatDisplay(opt, fm.unit)) + '</option>';
                  }).join("") +
                '</select>';
            } else if (fm.value_type === "int" || fm.value_type === "float") {
              const stepAttr = node && node.step != null ? node.step : (fm.value_type === "int" ? "1" : "any");
              const minAttr = node && node.min_value != null ? ' min="' + escapeHtml(node.min_value) + '"' : "";
              const maxAttr = node && node.max_value != null ? ' max="' + escapeHtml(node.max_value) + '"' : "";
              controlHtml =
                '<input type="number" class="fact-control" data-fact-id="' + escapeHtml(fid) + '" data-value-type="' + escapeHtml(fm.value_type) + '" step="' + escapeHtml(stepAttr) + '"' + minAttr + maxAttr + ' value="' + escapeHtml(curVal) + '">';
            } else {
              controlHtml =
                '<input type="text" class="fact-control" data-fact-id="' + escapeHtml(fid) + '" data-value-type="str" value="' + escapeHtml(curVal) + '">';
            }

            return (
              '<div class="fact-field' + (isMod ? " fact-modified" : "") + '" data-field-id="' + escapeHtml(fid) + '">' +
                '<div class="fact-label-row">' +
                  '<label class="fact-label">' + escapeHtml(fm.label || fid) + '</label>' +
                  '<span style="display:inline-flex;gap:4px;align-items:center;">' +
                    (fm.needs_confirmation ? '<span class="chip-pending" title="该事实来源为模型假设，请核实">' + escapeHtml(PENDING_LABEL) + '</span>' : '') +
                    (fm.unit ? '<span class="fact-unit">' + escapeHtml(fm.unit) + '</span>' : '') +
                  '</span>' +
                '</div>' +
                controlHtml +
                '<div class="fact-baseline-hint">当前库值：' + escapeHtml(formatDisplay(fm.value, fm.unit)) + (isMod ? " · 已暂存修改" : "") + '</div>' +
              '</div>'
            );
          }).join("") +
        '</div>'
      );
    }

    const container = document.getElementById("facts-editor-container");
    const html = buildGroupHtml("外部可控杠杆（驱动因果图节点）", levers) + buildGroupHtml("运行与状态事实（驱动冲突与时效规则）", ops);
    container.innerHTML = html || '<div class="empty-state">无匹配的事实项。</div>';

    container.querySelectorAll(".fact-control").forEach(function (input) {
      const evt = input.tagName === "SELECT" ? "change" : "input";
      input.addEventListener(evt, function () {
        const fid = input.getAttribute("data-fact-id");
        const vtype = input.getAttribute("data-value-type");
        if ((vtype === "int" || vtype === "float") && input.value === "") return;
        const coerced = coerceFormValue(input.value, vtype);
        stagedDraft[fid] = coerced;
        const field = input.closest(".fact-field");
        const fm = (baselineState.facts || {})[fid];
        if (field && fm) {
          const isMod = coerced !== fm.value;
          field.classList.toggle("fact-modified", isMod);
          const hint = field.querySelector(".fact-baseline-hint");
          if (hint) {
            hint.textContent = "当前库值：" + formatDisplay(fm.value, fm.unit) + (isMod ? " · 已暂存修改" : "");
          }
        }
        renderStagedPatchChips();
      });
    });

    renderStagedPatchChips();
  }

  function renderStagedPatchChips() {
    const patch = getStagedPatch();
    const keys = Object.keys(patch);
    const wrap = document.getElementById("staged-patch-chips");
    const facts = baselineState.facts || {};
    if (keys.length === 0) {
      wrap.innerHTML = '<span style="font-size:0.8rem;color:var(--ink-muted);">尚未修改任何事实项（请修改上方参数，或点击活跃问题卡中的「一键在图上载入反事实化解」）。</span>';
      return;
    }
    wrap.innerHTML = keys.map(function (fid) {
      const fm = facts[fid] || { label: fid, value: "", unit: "" };
      return (
        '<span class="patch-chip">' +
          '<span>' + escapeHtml(fm.label || fid) + '：' + escapeHtml(formatDisplay(fm.value, fm.unit)) + ' → ' + escapeHtml(formatDisplay(patch[fid], fm.unit)) + '</span>' +
          '<button type="button" data-revert-fact="' + escapeHtml(fid) + '" title="撤销该项修改">×</button>' +
        '</span>'
      );
    }).join("");

    wrap.querySelectorAll("[data-revert-fact]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const fid = btn.getAttribute("data-revert-fact");
        if (facts[fid]) {
          stagedDraft[fid] = facts[fid].value;
          renderFactsEditor();
        }
      });
    });
  }

  function renderSimResult(simResult, patch, extraNotice) {
    const box = document.getElementById("sim-result-box");
    if (!simResult) {
      box.innerHTML = extraNotice || "";
      return;
    }

    const changedFacts = simResult.changedFacts || [];
    const impactedNodes = simResult.impactedNodes || [];
    const collateral = simResult.collateralViolations || [];
    const newlyClosed = simResult.newlyClosedGates || [];
    const newlyOpened = simResult.newlyOpenedIssues || [];
    const newlyResolved = simResult.newlyResolvedIssues || [];
    const staleSlots = simResult.staleDocSlots || [];
    const afterGates = simResult.afterGates || {};

    const colItems = collateral.map(function (gid) {
      const g = afterGates[gid];
      const name = g ? g.gate_name : (NODE_MAP[gid] ? NODE_MAP[gid].title : gid);
      const st = g ? gateStatusObj(gid, g) : null;
      const valStr = g ? formatDisplay(g.value, g.unit) + "（" + st.badge + "）" : "";
      return "<li><strong>" + escapeHtml(name) + "</strong>：" + escapeHtml(valStr) + "</li>";
    }).join("");

    const closedItems = newlyClosed.map(function (gid) {
      const g = afterGates[gid];
      const name = g ? g.gate_name : (NODE_MAP[gid] ? NODE_MAP[gid].title : gid);
      const st = g ? gateStatusObj(gid, g) : null;
      const valStr = g ? formatDisplay(g.value, g.unit) + "（" + st.badge + "）" : "";
      return "<li><strong>" + escapeHtml(name) + "</strong>：" + escapeHtml(valStr) + "</li>";
    }).join("");

    const impactedItems = impactedNodes.slice(0, 14).map(function (n) {
      return "<li><strong>" + escapeHtml(n.title) + "</strong>（" + escapeHtml(n.domain_title || "") + "）：" +
        escapeHtml(formatDisplay(n.before, n.unit)) + " → <strong>" + escapeHtml(formatDisplay(n.after, n.unit)) + "</strong></li>";
    }).join("");

    const openedItems = newlyOpened.map(function (i) {
      return "<li><span class=\"badge badge-" + escapeHtml(i.severity || "high") + "\">" + escapeHtml(SEVERITY_LABEL[i.severity] || i.severity || "提示") + "</span> " + escapeHtml(i.title) + "</li>";
    }).join("");

    const resolvedItems = newlyResolved.map(function (i) {
      return "<li><span class=\"badge badge-pass\">已化解</span> " + escapeHtml(i.title) + "</li>";
    }).join("");

    const staleItems = staleSlots.map(function (s) {
      return "<li><strong>" + escapeHtml(s.title || s.slot_id) + "</strong>（<span class=\"mono-code\">" + escapeHtml(s.doc_path) + "</span>）：" + escapeHtml(s.stale_reason || "待人工复核") + "</li>";
    }).join("");

    const sourceTag = simResult.mode === "simulate_offline_client"
      ? '<span class="badge badge-low">浏览器实时因果推演结果</span>'
      : (mode === "live"
          ? '<span class="badge badge-pass">本机实时引擎推演结果</span>'
          : '<span class="badge badge-low">离线预计算精准推演结果</span>');

    box.innerHTML =
      (extraNotice || "") +
      '<div class="sim-result-card">' +
        '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;align-items:center;gap:8px;">' +
          '<strong>推演影响报告（仅预览，尚未修改数据库）</strong>' +
          sourceTag +
        '</div>' +
        '<div class="sim-summary-strip">' +
          '<span class="badge badge-neutral">变更事实 ' + changedFacts.length + ' 项</span>' +
          '<span class="badge badge-low">波及节点 ' + impactedNodes.length + ' 个</span>' +
          (collateral.length > 0 ? '<span class="badge badge-critical">⚠️ 连带违约 ' + collateral.length + ' 项</span>' : '<span class="badge badge-pass">无新增连带违约</span>') +
          (newlyClosed.length > 0 ? '<span class="badge badge-pass">✅ 新闭环门禁 ' + newlyClosed.length + ' 项</span>' : '') +
          (newlyOpened.length > 0 ? '<span class="badge badge-high">新触发问题 ' + newlyOpened.length + ' 项</span>' : '') +
          (newlyResolved.length > 0 ? '<span class="badge badge-pass">新化解问题 ' + newlyResolved.length + ' 项</span>' : '') +
          (staleSlots.length > 0 ? '<span class="badge badge-medium">人工保护区将标黄 ' + staleSlots.length + ' 处</span>' : '') +
        '</div>' +
        (collateral.length > 0 ? '<div class="notice-banner notice-error" style="margin:0;"><strong>连带违约警告（由达标转为未达标）：</strong><ul class="sim-sublist">' + colItems + '</ul></div>' : '') +
        (newlyClosed.length > 0 ? '<div class="notice-banner notice-pass" style="margin:0;"><strong>新闭环硬门禁（由未达标转为达标）：</strong><ul class="sim-sublist">' + closedItems + '</ul></div>' : '') +
        (impactedNodes.length > 0 ? '<div><div style="font-size:0.82rem;font-weight:700;margin-bottom:4px;">实际数值发生变化的下游因果节点：</div><ul class="sim-sublist">' + impactedItems + (impactedNodes.length > 14 ? '<li>……其余 ' + (impactedNodes.length - 14) + ' 个节点变化可在因果图中直接查看</li>' : '') + '</ul></div>' : '<div style="font-size:0.83rem;color:var(--ink-muted);">本次变更未引起任何因果节点数值变化。</div>') +
        (newlyOpened.length > 0 ? '<div><div style="font-size:0.82rem;font-weight:700;margin-bottom:4px;">预计新触发问题：</div><ul class="sim-sublist">' + openedItems + '</ul></div>' : '') +
        (newlyResolved.length > 0 ? '<div><div style="font-size:0.82rem;font-weight:700;margin-bottom:4px;">预计自动化解闭环的问题：</div><ul class="sim-sublist">' + resolvedItems + '</ul></div>' : '') +
        (staleSlots.length > 0 ? '<div class="notice-banner notice-warn" style="margin:0;"><strong>人工判断保护区将被标黄提醒复核：</strong><ul class="sim-sublist">' + staleItems + '</ul></div>' : '') +
      '</div>';
  }

  function renderRecentChanges() {
    const changes = baselineState.recentChanges || [];
    const summary = document.getElementById("recent-changes-summary");
    const list = document.getElementById("recent-changes-list");
    summary.textContent = "最近事实库变更审计记录（共 " + changes.length + " 条）";
    if (changes.length === 0) {
      list.innerHTML = '<div style="font-size:0.82rem;color:var(--ink-muted);">暂无历史变更记录。</div>';
      return;
    }
    list.innerHTML = changes.map(function (c) {
      const patchKeys = Object.keys(c.patch || {});
      const patchDesc = patchKeys.map(function (k) {
        const fm = (baselineState.facts || {})[k];
        return (fm ? fm.label : k) + "=" + formatDisplay(c.patch[k], fm ? fm.unit : "");
      }).join("；");
      return (
        '<div class="change-row">' +
          '<div style="display:flex;flex-wrap:wrap;justify-content:space-between;gap:6px;">' +
            '<strong>版本 v' + escapeHtml(c.rev) + ' · ' + escapeHtml(c.actor || "system") + '</strong>' +
            '<span style="color:var(--ink-muted);font-size:0.76rem;">' + escapeHtml(c.at || "") + '</span>' +
          '</div>' +
          '<div style="margin-top:2px;color:var(--ink-secondary);">' + escapeHtml(c.reason || "") + '</div>' +
          (patchDesc ? '<div style="margin-top:3px;font-size:0.77rem;color:var(--ink-muted);">变更：' + escapeHtml(patchDesc) + '</div>' : '') +
        '</div>'
      );
    }).join("");
  }

  // Section 4: Automatic Layered SVG Causal DAG
  function renderDagDomainFilters() {
    const wrap = document.getElementById("dag-domain-filter");
    const domains = SCHEMA.domains || [];
    const buttons = ['<button type="button" class="filter-btn' + (domainFilter === "all" ? " active" : "") + '" data-domain="all">全部域（' + (SCHEMA.nodes || []).length + '）</button>'];
    domains.forEach(function (d) {
      const count = (SCHEMA.nodes || []).filter(function (n) { return n.domain_id === d.id; }).length;
      buttons.push(
        '<button type="button" class="filter-btn' + (domainFilter === d.id ? " active" : "") + '" data-domain="' + escapeHtml(d.id) + '">' +
          escapeHtml(d.title) + '（' + count + '）' +
        '</button>'
      );
    });
    wrap.innerHTML = buttons.join("");
    wrap.querySelectorAll("[data-domain]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        domainFilter = btn.getAttribute("data-domain");
        renderDagDomainFilters();
        renderDagSvg();
      });
    });
  }

  function renderDagSvg() {
    const viewport = document.getElementById("dag-viewport");
    const allNodes = SCHEMA.nodes || [];
    const topo = SCHEMA.topo_order || allNodes.map(function (n) { return n.node_id; });

    const visibleIds = [];
    const visibleSet = new Set();
    topo.forEach(function (nid) {
      const n = NODE_MAP[nid];
      if (!n) return;
      if (domainFilter === "all" || n.domain_id === domainFilter) {
        visibleIds.push(nid);
        visibleSet.add(nid);
      }
    });

    if (visibleIds.length === 0) {
      viewport.innerHTML = '<div class="empty-state" style="margin:20px;">当前域下暂无节点。</div>';
      return;
    }

    // Longest-path topological layering
    const layerOf = {};
    let maxLayer = 0;
    visibleIds.forEach(function (nid) {
      const pars = (PARENTS_MAP[nid] || []).filter(function (p) { return visibleSet.has(p); });
      if (pars.length === 0) {
        layerOf[nid] = 0;
      } else {
        let best = 0;
        for (let i = 0; i < pars.length; i++) {
          const pl = layerOf[pars[i]] || 0;
          if (pl + 1 > best) best = pl + 1;
        }
        layerOf[nid] = best;
        if (best > maxLayer) maxLayer = best;
      }
    });

    const columns = [];
    for (let l = 0; l <= maxLayer; l++) columns.push([]);
    visibleIds.forEach(function (nid) {
      columns[layerOf[nid]].push(nid);
    });

    // Sort layer 0 by domain order, then subsequent layers by barycenter of parents + domain order
    const posYIndex = {};
    columns[0].sort(function (a, b) {
      const da = DOMAIN_MAP[NODE_MAP[a].domain_id] ? DOMAIN_MAP[NODE_MAP[a].domain_id].order : 0;
      const db = DOMAIN_MAP[NODE_MAP[b].domain_id] ? DOMAIN_MAP[NODE_MAP[b].domain_id].order : 0;
      if (da !== db) return da - db;
      return a.localeCompare(b);
    });
    columns[0].forEach(function (nid, idx) { posYIndex[nid] = idx; });

    for (let l = 1; l <= maxLayer; l++) {
      columns[l].sort(function (a, b) {
        function avgParentY(nid) {
          const pars = (PARENTS_MAP[nid] || []).filter(function (p) { return visibleSet.has(p); });
          if (pars.length === 0) return 0;
          let sum = 0;
          for (let i = 0; i < pars.length; i++) sum += (posYIndex[pars[i]] || 0);
          return sum / pars.length;
        }
        const ya = avgParentY(a);
        const yb = avgParentY(b);
        if (Math.abs(ya - yb) > 0.01) return ya - yb;
        const da = DOMAIN_MAP[NODE_MAP[a].domain_id] ? DOMAIN_MAP[NODE_MAP[a].domain_id].order : 0;
        const db = DOMAIN_MAP[NODE_MAP[b].domain_id] ? DOMAIN_MAP[NODE_MAP[b].domain_id].order : 0;
        if (da !== db) return da - db;
        return a.localeCompare(b);
      });
      columns[l].forEach(function (nid, idx) { posYIndex[nid] = idx; });
    }

    const CARD_W = 198;
    const CARD_H = 74;
    const COL_GAP = 86;
    const ROW_GAP = 16;
    const PAD_X = 28;
    const PAD_Y = 24;

    let maxColLen = 1;
    columns.forEach(function (col) {
      if (col.length > maxColLen) maxColLen = col.length;
    });

    const baseW = Math.max(480, PAD_X * 2 + (maxLayer + 1) * CARD_W + maxLayer * COL_GAP);
    const baseH = Math.max(260, PAD_Y * 2 + maxColLen * CARD_H + (maxColLen - 1) * ROW_GAP);

    const coords = {};
    for (let l = 0; l <= maxLayer; l++) {
      const col = columns[l];
      const colTotalH = col.length * CARD_H + Math.max(0, col.length - 1) * ROW_GAP;
      const startY = PAD_Y + Math.max(0, (baseH - PAD_Y * 2 - colTotalH) / 2);
      const x = PAD_X + l * (CARD_W + COL_GAP);
      for (let r = 0; r < col.length; r++) {
        coords[col[r]] = { x: x, y: startY + r * (CARD_H + ROW_GAP) };
      }
    }

    const vals = getActiveValues();
    const baseVals = baselineState.values || {};
    const gates = getActiveGates();
    const changedNodes = getOverlayChangedNodeIds();
    const overlayEdges = getOverlayHighlightEdges();

    // Direct selection neighborhood highlighting
    const selectedEdges = new Set();
    if (selectedNodeId && visibleSet.has(selectedNodeId)) {
      (PARENTS_MAP[selectedNodeId] || []).forEach(function (p) {
        if (visibleSet.has(p)) selectedEdges.add(p + "->" + selectedNodeId);
      });
      (CHILDREN_MAP[selectedNodeId] || []).forEach(function (c) {
        if (visibleSet.has(c)) selectedEdges.add(selectedNodeId + "->" + c);
      });
    }

    const hasAnyHighlight = overlayEdges.size > 0 || selectedEdges.size > 0;
    const visibleEdges = (SCHEMA.edges || []).filter(function (e) {
      return visibleSet.has(e.parent) && visibleSet.has(e.child);
    });

    function edgeStrokeColor(pol) {
      if (pol === "-") return "#dc2626";
      if (pol === "±" || pol === "+/-") return "#7c3aed";
      return "#2563eb";
    }

    function edgeMarkerId(pol, hi) {
      if (hi) return "arrow-hi";
      if (pol === "-") return "arrow-neg";
      if (pol === "±" || pol === "+/-") return "arrow-bi";
      return "arrow-pos";
    }

    const normalEdgesSvg = [];
    const hiEdgesSvg = [];

    visibleEdges.forEach(function (e) {
      const p = coords[e.parent];
      const c = coords[e.child];
      if (!p || !c) return;
      const x1 = p.x + CARD_W;
      const y1 = p.y + CARD_H / 2;
      const x2 = c.x - 2;
      const y2 = c.y + CARD_H / 2;
      const dx = Math.max(42, Math.abs(x2 - x1) * 0.48);
      const dPath = "M " + x1 + " " + y1 + " C " + (x1 + dx) + " " + y1 + ", " + (x2 - dx) + " " + y2 + ", " + x2 + " " + y2;
      const key = e.parent + "->" + e.child;
      const isOverlayHi = overlayEdges.has(key);
      const isSelHi = selectedEdges.has(key);
      const isHi = isOverlayHi || isSelHi;
      const color = isOverlayHi ? "#4f46e5" : edgeStrokeColor(e.polarity);
      const width = isHi ? 2.8 : 1.5;
      const opacity = isHi ? 0.98 : (hasAnyHighlight ? 0.24 : 0.62);
      const dash = e.polarity === "-" ? ' stroke-dasharray="5 3"' : "";
      const marker = edgeMarkerId(e.polarity, isOverlayHi);
      const pathEl = '<path d="' + dPath + '" fill="none" stroke="' + color + '" stroke-width="' + width + '" stroke-opacity="' + opacity + '"' + dash + ' marker-end="url(#' + marker + ')"><title>' + escapeHtml((NODE_MAP[e.parent].title || e.parent) + " → " + (NODE_MAP[e.child].title || e.child) + (e.mechanism ? "：" + e.mechanism : "")) + '</title></path>';
      if (isHi) hiEdgesSvg.push(pathEl);
      else normalEdgesSvg.push(pathEl);
    });

    const nodesSvg = visibleIds.map(function (nid) {
      const node = NODE_MAP[nid];
      const pos = coords[nid];
      const dom = DOMAIN_MAP[node.domain_id] || { color: "#2563eb", title: node.domain_title };
      const gate = gates[nid];
      const val = vals[nid];
      const baseVal = baseVals[nid];
      const isChanged = overlayState && changedNodes.has(nid) && val !== baseVal;
      const isSelected = nid === selectedNodeId;

      const stObj = gate ? gateStatusObj(nid, gate) : null;
      let fill = "#ffffff";
      let stroke = "#cbd5e1";
      let strokeW = 1.3;
      if (stObj) {
        if (stObj.tone === "pass") {
          fill = "#ecfdf5";
          stroke = "#059669";
          strokeW = 1.8;
        } else if (stObj.tone === "warn") {
          fill = "#fffbeb";
          stroke = "#d97706";
          strokeW = 1.9;
        } else if (stObj.tone === "info") {
          fill = "#eff6ff";
          stroke = "#2563eb";
          strokeW = 1.8;
        } else {
          fill = "#fef2f2";
          stroke = "#dc2626";
          strokeW = 2.0;
        }
      }
      if (isChanged) {
        stroke = "#4f46e5";
        strokeW = 2.5;
      }
      if (isSelected) {
        stroke = "#1d4ed8";
        strokeW = 3.0;
      }

      const valText = formatDisplay(val, node.unit);
      const titleShort = truncateVisual(node.title, 20);
      const valShort = truncateVisual(isChanged ? (formatDisplay(baseVal, "") + " → " + valText) : valText, 24);
      const subText = stObj
        ? stObj.badge
        : (ROLE_LABEL[node.role] || node.role) + " · " + (dom.title || "");
      const subShort = truncateVisual(subText, 26);
      const subFill = stObj
        ? (stObj.tone === "pass" ? "#047857" : (stObj.tone === "warn" ? "#b45309" : (stObj.tone === "info" ? "#1d4ed8" : "#dc2626")))
        : "#64748b";

      return (
        '<g class="dag-node" data-node-id="' + escapeHtml(nid) + '" tabindex="0" role="button" aria-label="' + escapeHtml(node.title + " " + valText) + '" transform="translate(' + pos.x + ',' + pos.y + ')">' +
          '<title>' + escapeHtml(node.title + "\n当前值：" + valText + (stObj ? "\n状态：" + stObj.badge : "") + (node.formula_desc ? "\n机制：" + node.formula_desc : "")) + '</title>' +
          '<rect class="node-card-bg" x="0" y="0" width="' + CARD_W + '" height="' + CARD_H + '" rx="10" ry="10" fill="' + fill + '" stroke="' + stroke + '" stroke-width="' + strokeW + '"></rect>' +
          '<rect x="0" y="0" width="5" height="' + CARD_H + '" rx="2" fill="' + escapeHtml(dom.color) + '"></rect>' +
          '<text x="13" y="22" font-size="12" font-weight="700" fill="#0f172a">' + escapeHtml(titleShort) + '</text>' +
          '<text x="13" y="43" font-size="12.5" font-weight="700" fill="' + (isChanged ? "#4338ca" : (stObj && stObj.tone === "fail" ? "#b91c1c" : "#1e293b")) + '">' + escapeHtml(valShort) + '</text>' +
          '<text x="13" y="61" font-size="10.5" font-weight="600" fill="' + subFill + '">' + escapeHtml(subShort) + '</text>' +
        '</g>'
      );
    }).join("");

    const scaledW = Math.round(baseW * dagZoom);
    const scaledH = Math.round(baseH * dagZoom);

    viewport.innerHTML =
      '<svg class="dag-svg" width="' + scaledW + '" height="' + scaledH + '" viewBox="0 0 ' + baseW + ' ' + baseH + '">' +
        '<defs>' +
          '<marker id="arrow-pos" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#2563eb"/></marker>' +
          '<marker id="arrow-neg" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#dc2626"/></marker>' +
          '<marker id="arrow-bi" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#7c3aed"/></marker>' +
          '<marker id="arrow-hi" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6.5" markerHeight="6.5" orient="auto-start-reverse"><path d="M 0 1.5 L 8.5 5 L 0 8.5 z" fill="#4f46e5"/></marker>' +
        '</defs>' +
        '<g class="dag-edges-normal">' + normalEdgesSvg.join("") + '</g>' +
        '<g class="dag-edges-hi">' + hiEdgesSvg.join("") + '</g>' +
        '<g class="dag-nodes">' + nodesSvg + '</g>' +
      '</svg>';

    viewport.querySelectorAll(".dag-node").forEach(function (gEl) {
      function onPick() {
        selectedNodeId = gEl.getAttribute("data-node-id");
        renderDagSvg();
        renderNodeInspector();
      }
      gEl.addEventListener("click", onPick);
      gEl.addEventListener("keydown", function (ev) {
        if (ev.key === "Enter" || ev.key === " ") {
          ev.preventDefault();
          onPick();
        }
      });
    });
  }

  function renderNodeInspector() {
    const panel = document.getElementById("dag-node-inspector");
    if (!selectedNodeId || !NODE_MAP[selectedNodeId]) {
      const gates = getActiveGates();
      const firstFail = Object.keys(gates).find(function (g) { return !gates[g].passed; });
      const firstGate = Object.keys(gates)[0];
      selectedNodeId = firstFail || firstGate || ((SCHEMA.nodes || [])[0] ? SCHEMA.nodes[0].node_id : null);
    }
    const node = selectedNodeId ? NODE_MAP[selectedNodeId] : null;
    if (!node) {
      panel.innerHTML = '<div class="empty-state">点击因果图中的任意节点查看详情。</div>';
      return;
    }

    const vals = getActiveValues();
    const baseVals = baselineState.values || {};
    const gates = getActiveGates();
    const val = vals[selectedNodeId];
    const baseVal = baseVals[selectedNodeId];
    const gate = gates[selectedNodeId];
    const isChanged = overlayState && val !== baseVal;

    const parents = PARENTS_MAP[selectedNodeId] || [];
    const children = CHILDREN_MAP[selectedNodeId] || [];

    // Shortest paths to gates (or from exogenous levers if this node is a gate)
    const gateIds = Object.keys(gates);
    const pathsHtmlItems = [];
    if (node.gate) {
      const exoIds = (SCHEMA.nodes || []).filter(function (n) { return n.role === "exogenous"; }).map(function (n) { return n.node_id; });
      for (let i = 0; i < exoIds.length && pathsHtmlItems.length < 4; i++) {
        const sp = findShortestPaths(exoIds[i], selectedNodeId, 1);
        if (sp.length > 0) {
          pathsHtmlItems.push("<li>" + sp[0].map(function (id) { return escapeHtml(NODE_MAP[id] ? NODE_MAP[id].title : id); }).join(" → ") + "</li>");
        }
      }
    } else {
      for (let i = 0; i < gateIds.length && pathsHtmlItems.length < 4; i++) {
        const sp = findShortestPaths(selectedNodeId, gateIds[i], 1);
        if (sp.length > 0) {
          pathsHtmlItems.push("<li>" + sp[0].map(function (id) { return escapeHtml(NODE_MAP[id] ? NODE_MAP[id].title : id); }).join(" → ") + "</li>");
        }
      }
    }

    const gateStObj = gate ? gateStatusObj(selectedNodeId, gate) : null;
    const gateHtml = gate
      ? '<div class="inspector-block">' +
          '<div class="inspector-label">硬门禁校验</div>' +
          '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;margin-bottom:5px;">' +
            '<span class="badge ' + toneBadgeClass(gateStObj.tone) + '">' + escapeHtml(gateStObj.badge) + '</span>' +
            (gate.needs_confirmation ? '<span class="chip-pending">' + escapeHtml(gate.confirmation_label || PENDING_LABEL) + '</span>' : '') +
            '<span style="font-size:0.83rem;font-weight:700;">' + escapeHtml(gate.gate_name) + '</span>' +
          '</div>' +
          '<div style="font-size:0.82rem;color:var(--ink-secondary);">门限要求：' + escapeHtml(gateStObj.requirement) + ' · 当前裕量：<strong>' + escapeHtml(formatNumber(gate.margin) + " " + (node.unit || "")) + '</strong></div>' +
          (gate.source_ref ? '<div style="font-size:0.78rem;color:var(--ink-muted);margin-top:4px;overflow-wrap:anywhere;">阈值来源：' + escapeHtml((gate.source_label || gate.source_kind || "") + (gate.source_label || gate.source_kind ? " · " : "") + gate.source_ref) + '</div>' : '') +
          (node.gate && node.gate.rationale ? '<div style="font-size:0.79rem;color:var(--ink-muted);margin-top:4px;overflow-wrap:anywhere;">依据：' + escapeHtml(node.gate.rationale) + '</div>' : '') +
        '</div>'
      : "";

    panel.innerHTML =
      '<div>' +
        '<div style="display:flex;flex-wrap:wrap;gap:6px;margin-bottom:6px;">' +
          '<span class="badge badge-neutral">' + escapeHtml(node.domain_title || node.domain_id) + '</span>' +
          '<span class="badge badge-low">' + escapeHtml(ROLE_LABEL[node.role] || node.role) + '</span>' +
        '</div>' +
        '<h3 class="inspector-title">' + escapeHtml(node.title) + '</h3>' +
        '<div style="font-size:0.76rem;color:var(--ink-muted);margin-top:2px;">节点标识：<span class="mono-code">' + escapeHtml(node.node_id) + '</span></div>' +
      '</div>' +
      '<div class="inspector-block">' +
        '<div class="inspector-label">当前数值' + (overlayState ? "（反事实推演视图）" : "（事实库基线）") + '</div>' +
        '<div style="font-size:1.18rem;font-weight:700;color:' + (isChanged ? "#4338ca" : "var(--ink)") + ';">' + escapeHtml(formatDisplay(val, node.unit)) + '</div>' +
        (isChanged ? '<div style="font-size:0.8rem;color:#4338ca;margin-top:2px;">原基线值：' + escapeHtml(formatDisplay(baseVal, node.unit)) + '</div>' : '') +
      '</div>' +
      gateHtml +
      '<div class="inspector-block">' +
        '<div class="inspector-label">结构机制 / 计算说明</div>' +
        '<div style="font-size:0.82rem;color:var(--ink-secondary);overflow-wrap:anywhere;">' + escapeHtml(node.formula_desc || (node.role === "exogenous" ? "外部可控输入杠杆节点" : "由上游父节点驱动计算")) + '</div>' +
      '</div>' +
      '<div class="inspector-block">' +
        '<div class="inspector-label">上游直接父节点（' + parents.length + '）</div>' +
        (parents.length > 0
          ? '<div class="node-link-chips">' + parents.map(function (p) {
              const e = EDGE_MAP[p + "->" + selectedNodeId];
              const pol = e ? (" (" + e.polarity + ")") : "";
              return '<button type="button" class="node-link-chip" data-jump-node="' + escapeHtml(p) + '">' + escapeHtml((NODE_MAP[p] ? NODE_MAP[p].title : p) + pol) + '</button>';
            }).join("") + '</div>'
          : '<div style="font-size:0.8rem;color:var(--ink-muted);">无上游父节点（源头杠杆）</div>') +
      '</div>' +
      '<div class="inspector-block">' +
        '<div class="inspector-label">下游直接子节点（' + children.length + '）</div>' +
        (children.length > 0
          ? '<div class="node-link-chips">' + children.map(function (c) {
              const e = EDGE_MAP[selectedNodeId + "->" + c];
              const pol = e ? (" (" + e.polarity + ")") : "";
              return '<button type="button" class="node-link-chip" data-jump-node="' + escapeHtml(c) + '">' + escapeHtml((NODE_MAP[c] ? NODE_MAP[c].title : c) + pol) + '</button>';
            }).join("") + '</div>'
          : '<div style="font-size:0.8rem;color:var(--ink-muted);">无下游子节点（终端指标）</div>') +
      '</div>' +
      '<div class="inspector-block">' +
        '<div class="inspector-label">' + (node.gate ? "驱动该门禁的最短因果路径" : "通往硬门禁的最短因果路径") + '</div>' +
        (pathsHtmlItems.length > 0
          ? '<ul class="path-list">' + pathsHtmlItems.join("") + '</ul>'
          : '<div style="font-size:0.8rem;color:var(--ink-muted);">未检测到关联硬门禁路径。</div>') +
      '</div>';

    panel.querySelectorAll("[data-jump-node]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const targetId = btn.getAttribute("data-jump-node");
        if (domainFilter !== "all" && NODE_MAP[targetId] && NODE_MAP[targetId].domain_id !== domainFilter) {
          domainFilter = "all";
          renderDagDomainFilters();
        }
        selectedNodeId = targetId;
        renderDagSvg();
        renderNodeInspector();
      });
    });
  }

  function focusDagNode(nid) {
    if (!nid || !NODE_MAP[nid]) return;
    if (domainFilter !== "all" && NODE_MAP[nid].domain_id !== domainFilter) {
      domainFilter = "all";
      renderDagDomainFilters();
    }
    selectedNodeId = nid;
    renderDagSvg();
    renderNodeInspector();
    const sec = document.getElementById("causal-dag-section");
    if (sec && typeof sec.scrollIntoView === "function") {
      sec.scrollIntoView({ behavior: "smooth", block: "nearest" });
    }
  }

  // Section 5: Tornado & Topology Audit
  function renderAnalytics() {
    const tornadoRows = SCHEMA.tornado_sensitivity || [];
    const tornadoEl = document.getElementById("tornado-panel");
    const maxImpact = tornadoRows.reduce(function (acc, r) {
      return Math.max(acc, Number(r.normalized_impact || 0));
    }, 0.0001);

    if (tornadoRows.length === 0) {
      tornadoEl.innerHTML = '<h3>🌪️ 龙卷风单杠杆敏感度排序</h3><div class="empty-state">暂无可计算的敏感度扰动数据。</div>';
    } else {
      tornadoEl.innerHTML =
        '<h3>🌪️ 龙卷风单杠杆敏感度排序（总因果效应）</h3>' +
        '<div class="tornado-list">' +
          tornadoRows.slice(0, 12).map(function (r, idx) {
            const pct = Math.min(100, Math.max(4, Math.round((Number(r.normalized_impact || 0) / maxImpact) * 100)));
            const hasViol = (r.violated_gate_count || 0) > 0;
            const deltas = Object.keys(r.metric_deltas || {}).map(function (m) {
              const d = r.metric_deltas[m];
              if (d === 0) return "";
              const mn = NODE_MAP[m];
              const sign = d > 0 ? "+" : "";
              return '<span class="badge badge-neutral">' + escapeHtml((mn ? mn.title : m) + " " + sign + formatNumber(d) + (mn && mn.unit ? " " + mn.unit : "")) + '</span>';
            }).filter(Boolean).join(" ");
            const canTry = Object.values(baselineState.facts || {}).some(f => f.bound_lever_id === r.lever);
            return (
              '<div class="tornado-row">' +
                '<div class="tornado-row-top">' +
                  '<div style="font-weight:700;font-size:0.86rem;overflow-wrap:anywhere;">' + escapeHtml(r.lever_title || r.lever) + ' <span style="font-weight:500;color:var(--ink-muted);">（' + escapeHtml(r.perturbation || "") + '）</span></div>' +
                  '<div style="display:flex;flex-wrap:wrap;gap:6px;align-items:center;">' +
                    (hasViol
                      ? '<span class="badge badge-critical">触发 ' + r.violated_gate_count + ' 项门禁违约</span>'
                      : '<span class="badge badge-pass">无门禁违约</span>') +
                    '<span class="badge badge-neutral">综合影响度 ' + formatNumber(Number(r.normalized_impact || 0)) + '</span>' +
                    (canTry ? '<button type="button" class="btn btn-sm btn-outline btn-try-tornado" data-t-idx="' + idx + '">推演此扰动</button>' : '') +
                  '</div>' +
                '</div>' +
                '<div class="tornado-bar-track"><div class="tornado-bar-fill' + (hasViol ? " has-violation" : "") + '" style="width:' + pct + '%;"></div></div>' +
                (deltas ? '<div style="display:flex;flex-wrap:wrap;gap:5px;">' + deltas + '</div>' : '') +
              '</div>'
            );
          }).join("") +
        '</div>';

      tornadoEl.querySelectorAll(".btn-try-tornado").forEach(function (btn) {
        btn.addEventListener("click", function () {
          const row = tornadoRows[Number(btn.getAttribute("data-t-idx"))];
          if (!row) return;
          const p = {};
          p[row.lever] = row.alt_value;
          applyCounterfactualPatch(p, "敏感度扰动：" + (row.lever_title || row.lever), row.lever);
        });
      });
    }

    const topo = SCHEMA.topology_audit || { forks: [], colliders: [], confounders: [] };
    const topoEl = document.getElementById("topology-panel");
    const forksHtml = (topo.forks || []).length > 0
      ? topo.forks.slice(0, 6).map(function (f) {
          return '<div class="topo-item"><strong>' + escapeHtml(f.title) + '</strong>（出度 ' + f.out_degree + ' · ' + escapeHtml(f.domain_title || "") + '）<div style="font-size:0.77rem;color:var(--ink-muted);margin-top:2px;">影响下游：' + escapeHtml((f.children || []).join("、")) + '</div></div>';
        }).join("")
      : '<div style="font-size:0.8rem;color:var(--ink-muted);">无出度 ≥ 3 的高分叉源头节点。</div>';

    const collidersHtml = (topo.colliders || []).length > 0
      ? topo.colliders.slice(0, 6).map(function (c) {
          return '<div class="topo-item"><strong>' + escapeHtml(c.title) + '</strong>（入度 ' + c.in_degree + (c.is_gate ? " · 硬门禁" : "") + ' · ' + escapeHtml(c.domain_title || "") + '）</div>';
        }).join("")
      : '<div style="font-size:0.8rem;color:var(--ink-muted);">无入度 ≥ 4 的高汇聚碰撞节点。</div>';

    const confHtml = (topo.confounders || []).length > 0
      ? topo.confounders.map(function (cf) {
          return '<div class="topo-item"><strong>' + escapeHtml(cf.title) + '</strong>' + (cf.motif ? ' <span class="badge badge-medium">' + escapeHtml(cf.motif) + '</span>' : '') + '<div style="font-size:0.78rem;color:var(--ink-secondary);margin-top:3px;">' + escapeHtml(cf.mechanism || "") + '</div></div>';
        }).join("")
      : '<div style="font-size:0.8rem;color:var(--ink-muted);">当前模型未登记额外结构混淆陷阱。</div>';

    topoEl.innerHTML =
      '<h3>🧭 因果拓扑结构审计</h3>' +
      '<div class="topo-group"><div class="topo-group-title">高分叉公共源头（牵一发动全身）</div>' + forksHtml + '</div>' +
      '<div class="topo-group"><div class="topo-group-title">高汇聚碰撞节点（多路耦合汇聚）</div>' + collidersHtml + '</div>' +
      '<div class="topo-group"><div class="topo-group-title">已登记混淆偏差与结构陷阱</div>' + confHtml + '</div>';
  }

  // Interactive Workflows
  async function runSimulation(patch, label, focusNodeId) {
    const reasonInput = document.getElementById("sim-reason-input");
    const reason = (reasonInput && reasonInput.value.trim()) || label || "交互式因果推演";

    if (mode === "live") {
      try {
        const resp = await fetch(API_BASE + "/simulate", {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ patch: patch, reason: reason })
        });
        const data = await resp.json();
        if (!resp.ok || data.ok === false) {
          renderSimResult(null, patch, '<div class="notice-banner notice-error">推演请求失败：' + escapeHtml(data.message || resp.statusText) + '</div>');
          return;
        }
        overlayState = { label: label || "实时推演变更集", patch: deepClone(patch), simResult: data };
        if (focusNodeId && NODE_MAP[focusNodeId]) selectedNodeId = focusNodeId;
        renderHeroAndKpis();
        renderDagSvg();
        renderNodeInspector();
        renderSimResult(data, patch, "");
        return;
      } catch (_err) {
        mode = "offline";
        updateModePill();
      }
    }

    // Offline mode: 1) exact precomputedFixes hit; 2) client JS topological evaluator; 3) CLI hint
    const ckey = canonicalPatchKey(patch);
    if (Object.prototype.hasOwnProperty.call(PRECOMPUTED_FIXES, ckey)) {
      const pre = PRECOMPUTED_FIXES[ckey];
      overlayState = { label: label || "反事实预计算方案", patch: deepClone(patch), simResult: pre };
      if (focusNodeId && NODE_MAP[focusNodeId]) selectedNodeId = focusNodeId;
      renderHeroAndKpis();
      renderDagSvg();
      renderNodeInspector();
      renderSimResult(pre, patch, "");
      return;
    }

    if (SCHEMA.client_expr_eval_supported) {
      const clientRes = simulateClientSide(patch, reason);
      if (clientRes) {
        overlayState = { label: label || "浏览器实时推演", patch: deepClone(patch), simResult: clientRes };
        if (focusNodeId && NODE_MAP[focusNodeId]) selectedNodeId = focusNodeId;
        renderHeroAndKpis();
        renderDagSvg();
        renderNodeInspector();
        renderSimResult(clientRes, patch, "");
        return;
      }
    }

    const cliCmd = buildCliCommand("simulate", patch, reason);
    const facts = baselineState.facts || {};
    const diffList = Object.keys(patch).map(function (k) {
      const fm = facts[k] || { label: k, value: "", unit: "" };
      return "<li><strong>" + escapeHtml(fm.label || k) + "</strong>：" + escapeHtml(formatDisplay(fm.value, fm.unit)) + " → " + escapeHtml(formatDisplay(patch[k], fm.unit)) + "</li>";
    }).join("");

    renderSimResult(null, patch,
      '<div class="notice-banner notice-info">' +
        '<strong>离线模式自定义组合提示：</strong>当前模型包含非纯表达式自定义 Python 方程，该新组合未在预计算快照中。请运行以下命令行或启动本机工作台服务完成精准推演：' +
        (diffList ? '<ul class="sim-sublist" style="margin:6px 0;">' + diffList + '</ul>' : '') +
        '<div class="cli-box" style="margin-top:8px;"><code>' + escapeHtml(cliCmd) + '</code><button type="button" class="btn btn-sm btn-hero btn-copy-cli" data-cli="' + escapeHtml(cliCmd) + '">复制命令</button></div>' +
      '</div>'
    );
    bindCopyCliButtons();
  }

  function applyCounterfactualPatch(patch, label, focusNodeId) {
    resetDraftToBaseline();
    const facts = baselineState.facts || {};
    const leverToFact = {};
    Object.keys(facts).forEach(function (fid) {
      if (facts[fid].bound_lever_id) leverToFact[facts[fid].bound_lever_id] = fid;
    });
    const mappedPatch = {};
    Object.keys(patch || {}).forEach(function (k) {
      const fid = leverToFact[k] || (Object.prototype.hasOwnProperty.call(facts, k) ? k : null);
      if (fid && facts[fid]) {
        const val = coerceFormValue(patch[k], facts[fid].value_type);
        stagedDraft[fid] = val;
        mappedPatch[fid] = val;
      }
    });
    const reasonInput = document.getElementById("sim-reason-input");
    if (reasonInput && label) {
      reasonInput.value = label;
    }
    const issuesFb = document.getElementById("issues-feedback");
    if (issuesFb && label) {
      issuesFb.innerHTML =
        '<div class="notice-banner notice-info">' +
          '🧪 已在因果图与模拟推演面板载入「<strong>' + escapeHtml(label) + '</strong>」 · ' +
          '<a href="#causal-dag-section" style="color:inherit;font-weight:700;">查看因果图变化</a> · ' +
          '<a href="#causal-simulator-section" style="color:inherit;font-weight:700;">查看影响明细并确认落库</a>' +
        '</div>';
    }
    renderFactsEditor();
    runSimulation(mappedPatch, label, focusNodeId);
  }

  async function handleCommitPatch() {
    const patch = getStagedPatch();
    const keys = Object.keys(patch);
    const reasonInput = document.getElementById("sim-reason-input");
    const actorInput = document.getElementById("sim-actor-input");
    const reason = (reasonInput && reasonInput.value.trim()) || "通过交互式工作台写入事实更新";
    const actor = (actorInput && actorInput.value.trim()) || "engineer";

    if (keys.length === 0) {
      renderSimResult(null, patch, '<div class="notice-banner notice-warn">当前没有已修改的事实项，请先调整参数或载入反事实方案后再写入事实库。</div>');
      return;
    }

    if (mode !== "live") {
      const cliCmd = buildCliCommand("commit", patch, reason);
      renderSimResult(
        overlayState ? overlayState.simResult : null,
        patch,
        '<div class="notice-banner notice-warn">' +
          '<strong>当前处于离线自包含快照模式（只读）：</strong>无法直接写入本地数据库。请在终端运行以下命令原子提交并触发级联刷新：' +
          '<div class="cli-box" style="margin-top:8px;"><code>' + escapeHtml(cliCmd) + '</code><button type="button" class="btn btn-sm btn-hero btn-copy-cli" data-cli="' + escapeHtml(cliCmd) + '">复制命令</button></div>' +
        '</div>'
      );
      bindCopyCliButtons();
      return;
    }

    try {
      const resp = await fetch(API_BASE + "/commit", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ patch: patch, actor: actor, reason: reason })
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        renderSimResult(null, patch, '<div class="notice-banner notice-error">写入事实库失败：' + escapeHtml(data.message || resp.statusText) + '</div>');
        return;
      }
      await reloadLiveState();
      overlayState = null;
      resetDraftToBaseline();
      renderAll();
      renderSimResult(null, {},
        '<div class="notice-banner notice-pass">' +
          '<strong>✅ 已成功写入单一事实库并完成级联刷新（当前版本 v' + escapeHtml(data.rev || baselineState.rev) + '）</strong>' +
          '<div style="margin-top:4px;font-size:0.82rem;">已变更事实 ' + (data.changedFacts || []).length + ' 项 · 波及节点 ' + (data.impactedNodes || []).length + ' 个 · 新闭环门禁 ' + (data.newlyClosedGates || []).length + ' 项 · 待复核文档槽位 ' + (data.staleDocSlots || []).length + ' 处</div>' +
        '</div>'
      );
    } catch (err) {
      renderSimResult(null, patch, '<div class="notice-banner notice-error">提交请求出现网络异常：' + escapeHtml(err && err.message ? err.message : String(err)) + '</div>');
    }
  }

  async function handleAckIssue(issueId, note, feedbackEl) {
    if (mode !== "live") {
      const cmd = "causal-ssot ack " + shellQuoteArg(issueId) + " --note " + shellQuoteArg(note);
      if (feedbackEl) {
        feedbackEl.innerHTML =
          '<div class="issue-cli-hint">离线模式请运行确认命令：<code>' + escapeHtml(cmd) + '</code></div>';
      }
      return;
    }
    try {
      const resp = await fetch(API_BASE + "/issues/ack", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ issueId: issueId, note: note, actor: "engineer" })
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        if (feedbackEl) {
          feedbackEl.innerHTML = '<div class="notice-banner notice-error" style="margin:6px 0 0;">确认失败：' + escapeHtml(data.message || resp.statusText) + '</div>';
        }
        return;
      }
      await reloadLiveState();
      renderAll();
      const globalFb = document.getElementById("issues-feedback");
      if (globalFb) {
        globalFb.innerHTML = '<div class="notice-banner notice-pass">✅ 已确认并登记问题复核备注（' + escapeHtml(issueId) + '）。</div>';
      }
    } catch (err) {
      if (feedbackEl) {
        feedbackEl.innerHTML = '<div class="notice-banner notice-error" style="margin:6px 0 0;">网络异常：' + escapeHtml(err && err.message ? err.message : String(err)) + '</div>';
      }
    }
  }

  function resetOverlayToBaseline() {
    overlayState = null;
    resetDraftToBaseline();
    renderAll();
    document.getElementById("sim-result-box").innerHTML = "";
  }

  function bindCopyCliButtons() {
    document.querySelectorAll(".btn-copy-cli").forEach(function (btn) {
      btn.addEventListener("click", function () {
        const text = btn.getAttribute("data-cli") || "";
        if (navigator.clipboard && typeof navigator.clipboard.writeText === "function") {
          navigator.clipboard.writeText(text).then(function () {
            btn.textContent = "已复制";
          }).catch(function () {
            btn.textContent = "请手动复制";
          });
        } else {
          btn.textContent = "请手动复制";
        }
      });
    });
  }

  async function reloadLiveState() {
    const resp = await fetch(API_BASE + "/state", { method: "GET", cache: "no-store" });
    if (resp.ok) {
      const fresh = await resp.json();
      if (fresh && fresh.ok !== false) {
        baselineState = fresh;
      }
    }
  }

  function renderAll() {
    updateModePill();
    renderHeroAndKpis();
    renderIssuesSection();
    renderVerdictsAndSlots();
    renderScenarioPresets();
    renderFactsEditor();
    renderRecentChanges();
    renderDagDomainFilters();
    renderDagSvg();
    renderNodeInspector();
    renderAnalytics();
  }

  // Bind static controls
  function bindStaticControls() {
    document.querySelectorAll("#issue-severity-filters .filter-btn").forEach(function (btn) {
      btn.addEventListener("click", function () {
        severityFilter = btn.getAttribute("data-sev");
        document.querySelectorAll("#issue-severity-filters .filter-btn").forEach(function (b) {
          b.classList.toggle("active", b === btn);
        });
        renderIssuesSection();
      });
    });

    const factSearch = document.getElementById("fact-filter-input");
    if (factSearch) {
      factSearch.addEventListener("input", function () {
        factSearchQuery = factSearch.value || "";
        renderFactsEditor();
      });
    }

    const onlyModCb = document.getElementById("fact-only-modified");
    if (onlyModCb) {
      onlyModCb.addEventListener("change", function () {
        factOnlyModified = Boolean(onlyModCb.checked);
        renderFactsEditor();
      });
    }

    document.getElementById("btn-run-simulate").addEventListener("click", function () {
      const patch = getStagedPatch();
      if (Object.keys(patch).length === 0) {
        renderSimResult(null, patch, '<div class="notice-banner notice-warn">当前暂未修改任何事实项，请先在上方调整至少一项事实值再预览模拟影响。</div>');
        return;
      }
      runSimulation(patch, "自定义推演变更集", null);
    });

    document.getElementById("btn-commit-patch").addEventListener("click", handleCommitPatch);
    document.getElementById("btn-reset-view").addEventListener("click", resetOverlayToBaseline);

    document.getElementById("dag-zoom-out").addEventListener("click", function () {
      dagZoom = Math.max(0.5, Math.round((dagZoom - 0.15) * 100) / 100);
      renderDagSvg();
    });
    document.getElementById("dag-zoom-100").addEventListener("click", function () {
      dagZoom = 1.0;
      renderDagSvg();
    });
    document.getElementById("dag-zoom-in").addEventListener("click", function () {
      dagZoom = Math.min(1.8, Math.round((dagZoom + 0.15) * 100) / 100);
      renderDagSvg();
    });
    document.getElementById("dag-zoom-reset").addEventListener("click", function () {
      dagZoom = 1.0;
      domainFilter = "all";
      renderDagDomainFilters();
      renderDagSvg();
      const vp = document.getElementById("dag-viewport");
      if (vp) { vp.scrollLeft = 0; vp.scrollTop = 0; }
    });
  }

  function showSnapshotStaleBanner(reasons, isLiveMode) {
    const banner = document.getElementById("snapshot-stale-banner");
    if (!banner || !reasons || reasons.length === 0) return;
    banner.hidden = false;
    const liveNote = isLiveMode ? "（当前视图已自动同步实时接口最新数据，但磁盘静态快照文件仍过期）" : "";
    banner.innerHTML =
      '<div><strong>⚠ 这是一份过时快照：</strong>' +
      escapeHtml(reasons.join("；") + liveNote) +
      '。请重新运行 <code>causal-ssot build</code> 重新生成。</div>';
  }

  function checkSnapshotStaleness(liveInfo, isLiveMode) {
    if (!liveInfo || typeof liveInfo !== "object") return;
    const snapRev = EMBEDDED_BUILD_INFO.factsRev;
    const snapSha = EMBEDDED_BUILD_INFO.upstreamSha256 || "";
    const liveRev = liveInfo.factsRev;
    const liveSha = liveInfo.upstreamSha256 || "";
    const reasons = [];
    if (snapRev != null && liveRev != null && Number(liveRev) !== Number(snapRev)) {
      reasons.push("页面生成于修订号 v" + snapRev + "，事实库现在是修订号 v" + liveRev);
    }
    if (snapSha && liveSha && snapSha !== liveSha) {
      reasons.push("上游源文件或事实库已变更（页面指纹 " + snapSha.slice(0, 8) + "… → 最新 " + liveSha.slice(0, 8) + "…）");
    }
    if (reasons.length > 0) {
      showSnapshotStaleBanner(reasons, Boolean(isLiveMode));
    }
  }

  async function detectLiveMode() {
    const proto = window.location && window.location.protocol;
    if (proto !== "http:" && proto !== "https:") {
      mode = "offline";
      updateModePill();
      checkSnapshotStaleness(window.__CAUSAL_SSOT_BUILD_INFO__, false);
      return;
    }
    try {
      const resp = await fetch(API_BASE + "/state", { method: "HEAD", cache: "no-store" });
      if (resp && resp.ok) {
        mode = "live";
        try {
          const infoResp = await fetch(API_BASE + "/build-info", { cache: "no-store" });
          if (infoResp && infoResp.ok) {
            checkSnapshotStaleness(await infoResp.json(), true);
          } else {
            checkSnapshotStaleness(window.__CAUSAL_SSOT_BUILD_INFO__, true);
          }
        } catch (_ignored) {
          checkSnapshotStaleness(window.__CAUSAL_SSOT_BUILD_INFO__, true);
        }
        try {
          await reloadLiveState();
          resetDraftToBaseline();
        } catch (_ignored) {
          // Keep embedded snapshot if GET unexpectedly fails
        }
        renderAll();
        return;
      }
    } catch (_ignored) {
      // Gracefully stay in offline mode with zero console errors
    }
    mode = "offline";
    updateModePill();
    checkSnapshotStaleness(window.__CAUSAL_SSOT_BUILD_INFO__, false);
  }

  // Init
  resetDraftToBaseline();
  bindStaticControls();
  renderAll();
  detectLiveMode();
})();
</script>
</body>
</html>
"""
