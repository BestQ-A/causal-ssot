"""Markdown `@embed causal:` compiler and downstream HTML `@sync causal-bar` injector."""

from __future__ import annotations

import html
import os
from pathlib import Path
import re
from typing import Any, Mapping, Sequence

from causal_ssot.gate_text import format_gate_status, repair_warning

_EMBED_RE = re.compile(
    r"(<!--\s*@embed\s+causal:([A-Za-z0-9_.:-]+)\s*-->)(.*?)(<!--\s*@endembed\s*-->)",
    flags=re.DOTALL,
)

_HTML_BAR_RE = re.compile(
    r"(<!--\s*@sync\s+causal-bar(?::([A-Za-z0-9_.-]+))?\s*-->)(.*?)(<!--\s*@endsync\s*-->)",
    flags=re.DOTALL,
)

SEVERITY_DISPLAY: dict[str, tuple[int, str, str]] = {
    "critical": (0, "严重阻断", "cs-bar-sev-critical"),
    "high": (1, "高风险", "cs-bar-sev-high"),
    "medium": (2, "中度提醒", "cs-bar-sev-medium"),
    "low": (3, "低提醒", "cs-bar-sev-low"),
}


def render_markdown_embed_block(
    key: str,
    state: Mapping[str, Any],
    verdicts_by_id: Mapping[str, dict[str, Any]],
) -> str:
    """Render a deterministic Markdown snippet for a single `@embed causal:<key>` block."""
    if key == "issues.active":
        issues = state.get("activeIssues", [])
        if not issues:
            return "> 当前无未闭环新生问题（全部硬门禁与跨记录校验通过）。"
        lines = [
            f"> **当前活跃因果问题（共 {len(issues)} 项 · 修订号 {state['rev']} · 基准日 {state['asOfDate']}）**"
        ]
        for iss in issues:
            lines.append(
                f"- **{iss['title']}**（{iss['margin_desc']}）：{iss['causal_chain']}"
            )
        return "\n".join(lines)

    if key == "summary.gates":
        s = state.get("summary", {})
        gates = state.get("gates", {})
        lines = [
            f"> **硬门禁汇总（通过 {s.get('gatesPassed', 0)}/{s.get('gateCount', 0)} · 修订号 {state['rev']} · 基准日 {state['asOfDate']}）**"
        ]
        for gid, g in gates.items():
            wording = g.get("status_text") or format_gate_status(g)
            unit = g.get("unit", "")
            val_str = f"{g.get('value')} {unit}".strip()
            pending = "（阈值来源待确认）" if g.get("needs_confirmation") else ""
            lines.append(
                f"- [{wording['badge']}] **{g.get('gate_name', gid)}**{pending}：当前 `{val_str}`（要求 {wording['requirement']}）"
            )
        return "\n".join(lines)

    if key.startswith("fact:"):
        fid = key.split(":", 1)[1]
        facts = state.get("facts", {})
        if fid not in facts:
            raise ValueError(f"Unknown fact in @embed causal:{key!r}")
        f = facts[fid]
        return f"> **【事实库条目 · {f['label']}】**：当前值 `{f['value']}` {f.get('unit', '')}（修订号 {f.get('rev', state['rev'])}）".strip()

    if key in verdicts_by_id:
        v = verdicts_by_id[key]
        detail = v.get("detail", "").strip()
        detail_part = f"（{detail}）" if detail else ""
        return (
            f"> **【自动编译因果结论 · {v['title']} · {v['status_label']}】**\n"
            f"> {v['summary']}{detail_part}"
        )

    raise ValueError(f"Unknown @embed causal key: {key!r}")


def _collect_candidate_files(
    root_dir: Path,
    docs_dirs: Sequence[Path],
    state: Mapping[str, Any],
    suffix: str,
) -> list[Path]:
    found: dict[Path, None] = {}
    for d in docs_dirs:
        target = d if d.is_absolute() else (root_dir / d)
        if target.is_dir():
            for p in sorted(target.rglob(f"*{suffix}")):
                if p.is_file():
                    found[p.resolve()] = None
    for slot in state.get("documentSlots", []):
        doc_path = slot.get("doc_path", "")
        if doc_path and doc_path.lower().endswith(suffix):
            cand = (root_dir / doc_path).resolve()
            if cand.is_file():
                found[cand] = None
    return sorted(found.keys())


def compile_markdown_causal_embeds(
    root_dir: Path,
    docs_dirs: Sequence[Path],
    state: Mapping[str, Any],
) -> list[str]:
    """Idempotently compile all `<!-- @embed causal:<key> -->...<!-- @endembed -->` blocks."""
    verdicts_by_id = {v["verdict_id"]: v for v in state.get("verdicts", [])}
    updated_files: list[str] = []

    for md_path in _collect_candidate_files(root_dir, docs_dirs, state, ".md"):
        try:
            raw = md_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if "@embed causal:" not in raw:
            continue

        def _repl(match: re.Match[str]) -> str:
            open_tag, key, _old_body, close_tag = (
                match.group(1),
                match.group(2),
                match.group(3),
                match.group(4),
            )
            rendered = render_markdown_embed_block(key, state, verdicts_by_id)
            return f"{open_tag}\n{rendered}\n{close_tag}"

        compiled = _EMBED_RE.sub(_repl, raw)
        if compiled != raw:
            md_path.write_text(compiled, encoding="utf-8")
            try:
                rel = md_path.relative_to(root_dir.resolve()).as_posix()
            except ValueError:
                rel = md_path.as_posix()
            updated_files.append(rel)

    return updated_files


def _esc(val: Any) -> str:
    return html.escape(str(val or ""), quote=True)


def render_causal_alert_bar_html(
    state: Mapping[str, Any],
    *,
    workbench_href: str = "",
    max_issues: int = 6,
    slot_id: str | None = None,
) -> str:
    """Render a self-contained, zero-CDN collapsible causal status & alert banner for downstream HTML pages."""
    s = state.get("summary", {})
    rev = int(state.get("rev", 1))
    as_of = str(state.get("asOfDate", ""))
    gates_passed = int(s.get("gatesPassed", 0))
    gate_count = int(s.get("gateCount", 0))
    open_count = int(s.get("openIssueCount", 0))
    active_count = int(s.get("activeIssueCount", 0))
    stale_count = int(s.get("staleDocSlotCount", 0))
    node_count = int(s.get("nodeCount", 0))

    raw_active = list(state.get("activeIssues", []))
    raw_active.sort(
        key=lambda x: (
            SEVERITY_DISPLAY.get(str(x.get("severity", "low")), (9, "", ""))[0],
            str(x.get("issue_id", "")),
        )
    )
    has_critical = any(i.get("severity") == "critical" for i in raw_active)
    has_high = any(i.get("severity") == "high" for i in raw_active)

    if has_critical or gates_passed < gate_count:
        bar_tone = "danger"
    elif has_high or open_count > 0 or stale_count > 0:
        bar_tone = "warn"
    else:
        bar_tone = "ok"

    verdicts = list(state.get("verdicts", []))
    if slot_id:
        matching_vids = {
            sl["verdict_id"]
            for sl in state.get("documentSlots", [])
            if sl.get("slot_id") == slot_id
        }
        if matching_vids:
            verdicts = [v for v in verdicts if v["verdict_id"] in matching_vids] or verdicts

    verdict_cards: list[str] = []
    for v in verdicts[:4]:
        st = str(v.get("status", "warn"))
        st_cls = "cs-bar-st-pass" if st == "pass" else ("cs-bar-st-fail" if st == "fail" else "cs-bar-st-warn")
        verdict_cards.append(
            f'<article class="cs-bar-vcard">'
            f'<div class="cs-bar-vhead"><strong>{_esc(v.get("title"))}</strong>'
            f'<span class="cs-bar-badge {st_cls}">{_esc(v.get("status_label"))}</span></div>'
            f'<p class="cs-bar-vsum">{_esc(v.get("summary"))}</p>'
            f"</article>"
        )

    issue_items: list[str] = []
    for iss in raw_active[:max_issues]:
        sev = str(iss.get("severity", "low"))
        _, sev_lbl, sev_cls = SEVERITY_DISPLAY.get(sev, (3, "低提醒", "cs-bar-sev-low"))
        fixes = iss.get("counterfactual_fixes") or []
        fix_text = ""
        if fixes and isinstance(fixes[0], dict):
            fix_text = repair_warning(fixes[0]) + str(fixes[0].get("label", "")).strip()
        if not fix_text:
            fix_text = str(iss.get("threshold_desc", "")).strip() or "核对事实库并重跑校核"
        issue_items.append(
            f'<li class="cs-bar-issue" data-issue-id="{_esc(iss.get("issue_id"))}" data-severity="{_esc(sev)}">'
            f'<div class="cs-bar-ihead"><span class="cs-bar-sev {sev_cls}">{_esc(sev_lbl)}</span>'
            f'<strong>{_esc(iss.get("title"))}</strong>'
            f'<span class="cs-bar-imargin">（{_esc(iss.get("margin_desc"))}）</span></div>'
            f'<div class="cs-bar-imeta"><span>因果链：</span>{_esc(iss.get("causal_chain"))}</div>'
            f'<div class="cs-bar-imeta"><span>建议化解：</span>{_esc(fix_text)}</div>'
            f"</li>"
        )

    issues_html = (
        '<ol class="cs-bar-ilist">' + "".join(issue_items) + "</ol>"
        if issue_items
        else '<p class="cs-bar-empty">当前无活跃新生问题，全部硬门禁与跨记录校验已闭环。</p>'
    )
    link_html = (
        f'<a class="cs-bar-link" href="{_esc(workbench_href)}">打开 {node_count} 节点因果图工作台 →</a>'
        if workbench_href
        else ""
    )

    css = (
        "<style>"
        ".cs-bar{font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;"
        "border-radius:12px;border:1.5px solid #cbd5e1;background:#f8fafc;padding:12px 14px;margin:12px 0;color:#0f172a;}"
        ".cs-bar-tone-danger{border-color:#fca5a5;background:#fef2f2;}"
        ".cs-bar-tone-warn{border-color:#fcd34d;background:#fffbeb;}"
        ".cs-bar-tone-ok{border-color:#6ee7b7;background:#ecfdf5;}"
        ".cs-bar-strip{display:flex;flex-wrap:wrap;align-items:center;justify-content:space-between;gap:10px;}"
        ".cs-bar-lead{display:flex;flex-wrap:wrap;align-items:center;gap:8px;}"
        ".cs-bar-pills{display:flex;flex-wrap:wrap;gap:6px;}"
        ".cs-bar-badge{display:inline-flex;align-items:center;padding:2px 9px;border-radius:999px;font-size:12px;font-weight:700;background:#e2e8f0;color:#1e293b;}"
        ".cs-bar-st-pass{background:#d1fae5;color:#065f46;}"
        ".cs-bar-st-warn{background:#fef3c7;color:#92400e;}"
        ".cs-bar-st-fail{background:#fee2e2;color:#991b1b;}"
        ".cs-bar-link{font-size:12.5px;font-weight:700;color:#1d4ed8;text-decoration:none;white-space:nowrap;}"
        ".cs-bar-drawer{margin-top:9px;border-top:1px solid rgba(15,23,42,.1);padding-top:8px;}"
        ".cs-bar-drawer>summary{cursor:pointer;font-size:13px;font-weight:700;color:#1e293b;}"
        ".cs-bar-vgrid{display:grid;grid-template-columns:repeat(auto-fit,minmax(220px,1fr));gap:8px;margin:10px 0;}"
        ".cs-bar-vcard{background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:9px 11px;}"
        ".cs-bar-vhead{display:flex;justify-content:space-between;gap:8px;align-items:center;font-size:13px;margin-bottom:4px;}"
        ".cs-bar-vsum{margin:0;font-size:12.5px;color:#334155;}"
        ".cs-bar-ilist{margin:8px 0 0;padding-left:18px;display:flex;flex-direction:column;gap:7px;}"
        ".cs-bar-issue{background:#fff;border:1px solid #e2e8f0;border-radius:8px;padding:8px 10px;font-size:12.5px;}"
        ".cs-bar-ihead{display:flex;flex-wrap:wrap;align-items:center;gap:6px;margin-bottom:4px;}"
        ".cs-bar-sev{padding:1px 7px;border-radius:999px;font-size:11px;font-weight:700;}"
        ".cs-bar-sev-critical{background:#fee2e2;color:#991b1b;}"
        ".cs-bar-sev-high{background:#ffedd5;color:#9a3412;}"
        ".cs-bar-sev-medium{background:#fef3c7;color:#92400e;}"
        ".cs-bar-sev-low{background:#e0f2fe;color:#075985;}"
        ".cs-bar-imargin{color:#64748b;font-size:12px;}"
        ".cs-bar-imeta{color:#334155;margin-top:2px;}"
        ".cs-bar-imeta span{font-weight:700;color:#475569;}"
        ".cs-bar-empty{margin:8px 0 0;font-size:13px;color:#065f46;font-weight:600;}"
        "</style>"
    )

    return (
        f'<section class="cs-bar cs-bar-tone-{bar_tone}" data-causal-rev="{rev}">'
        f"{css}"
        f'<div class="cs-bar-strip">'
        f'<div class="cs-bar-lead">'
        f"<strong>⚡ 因果事实库实时状态（修订号 {rev} · 基准日 {_esc(as_of)}）</strong>"
        f'<div class="cs-bar-pills">'
        f'<span class="cs-bar-badge {"cs-bar-st-pass" if gates_passed == gate_count else "cs-bar-st-fail"}">硬门禁 {gates_passed}/{gate_count}</span>'
        f'<span class="cs-bar-badge {"cs-bar-st-pass" if open_count == 0 else "cs-bar-st-warn"}">未确认问题 {open_count} / 活跃 {active_count}</span>'
        f'<span class="cs-bar-badge {"cs-bar-st-pass" if stale_count == 0 else "cs-bar-st-warn"}">过时文档槽位 {stale_count}</span>'
        f"</div></div>"
        f"{link_html}"
        f"</div>"
        f'<details class="cs-bar-drawer">'
        f"<summary>展开查看活跃因果问题（{active_count} 项）与自动编译结论（{len(verdict_cards)} 条）</summary>"
        f'<div class="cs-bar-vgrid">{"".join(verdict_cards)}</div>'
        f"{issues_html}"
        f"</details>"
        f"</section>"
    )


def sync_html_causal_bars(
    root_dir: Path,
    docs_dirs: Sequence[Path],
    state: Mapping[str, Any],
    *,
    workbench_path: Path | None = None,
) -> list[str]:
    """Idempotently refresh `<!-- @sync causal-bar[:slot_id] -->...<!-- @endsync -->` in downstream HTML files."""
    updated_files: list[str] = []
    for html_path in _collect_candidate_files(root_dir, docs_dirs, state, ".html"):
        try:
            raw = html_path.read_text(encoding="utf-8")
        except OSError:
            continue
        if "@sync causal-bar" not in raw:
            continue

        wb_href = ""
        if workbench_path is not None:
            try:
                wb_href = os.path.relpath(workbench_path.resolve(), html_path.parent.resolve()).replace("\\", "/")
            except ValueError:
                wb_href = workbench_path.as_posix()

        def _repl(match: re.Match[str]) -> str:
            open_tag, slot_id, _old_body, close_tag = (
                match.group(1),
                match.group(2),
                match.group(3),
                match.group(4),
            )
            bar_html = render_causal_alert_bar_html(state, workbench_href=wb_href, slot_id=slot_id)
            return f"{open_tag}\n{bar_html}\n{close_tag}"

        synced = _HTML_BAR_RE.sub(_repl, raw)
        if synced != raw:
            html_path.write_text(synced, encoding="utf-8")
            try:
                rel = html_path.relative_to(root_dir.resolve()).as_posix()
            except ValueError:
                rel = html_path.as_posix()
            updated_files.append(rel)

    return updated_files
