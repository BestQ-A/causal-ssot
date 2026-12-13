"""Cross-harness SessionStart hook runner for Antigravity (agy) and Codex CLI."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import sys
from typing import Any

from causal_ssot.gate_text import repair_warning
from causal_ssot.loader import discover_manifest, load_propagator

MAX_ALERT_CHARS = 1200


def _ensure_utf8_stdout() -> None:
    reconf = getattr(sys.stdout, "reconfigure", None)
    if callable(reconf):
        try:
            reconf(encoding="utf-8", errors="replace")
        except Exception:
            pass


def _read_stdin_payload() -> dict[str, Any]:
    try:
        if sys.stdin is None or sys.stdin.isatty():
            return {}
        raw = sys.stdin.read()
        if not raw or not raw.strip():
            return {}
        data = json.loads(raw)
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _extract_workspace_candidates(payload: dict[str, Any]) -> list[Path]:
    candidates: list[str] = []
    for key in ("cwd", "workspacePaths", "workspace_paths", "workspaceRoots", "workspace_roots"):
        val = payload.get(key)
        if isinstance(val, str) and val.strip():
            candidates.append(val.strip())
        elif isinstance(val, list):
            for item in val:
                if isinstance(item, str) and item.strip():
                    candidates.append(item.strip())

    if not candidates:
        candidates.append(os.getcwd())

    out: list[Path] = []
    seen: set[str] = set()
    for raw in candidates:
        try:
            p = Path(raw).resolve()
            key = str(p).lower()
            if key not in seen and p.exists():
                seen.add(key)
                out.append(p)
        except Exception:
            continue
    return out


def _build_alert_text(
    state: dict[str, Any],
    urgent_issues: list[dict[str, Any]],
    stale_slots: list[dict[str, Any]],
) -> str:
    s = state["summary"]
    lines: list[str] = [
        f"[Causal SSOT 预警] {state['modelTitle']}（rev {state['rev']} | 门禁 {s['gatesPassed']}/{s['gateCount']} 通过）"
    ]

    if urgent_issues:
        lines.append(f"未处理高优问题（{len(urgent_issues)} 项，展示前 {min(5, len(urgent_issues))} 项）：")
        for idx, iss in enumerate(urgent_issues[:5], 1):
            sev = "严重" if iss["severity"] == "critical" else "高优"
            detail = iss.get("margin_desc") or iss.get("threshold_desc") or ""
            detail_part = f"（{detail}）" if detail else ""
            fixes = iss.get("counterfactual_fixes") or []
            fix_part = f"；候选修复：{repair_warning(fixes[0])}{fixes[0].get('label', '')}" if fixes and fixes[0].get("label") else ""
            lines.append(f"{idx}. [{sev}] {iss['title']}{detail_part}{fix_part}")

    if stale_slots:
        slot_names = "、".join(f"{sl['title']}({sl['doc_path']})" for sl in stale_slots[:3])
        extra = f" 等 {len(stale_slots)} 处" if len(stale_slots) > 3 else ""
        lines.append(f"待人工复核文档槽位：{slot_names}{extra}（禁止静默覆盖，需呈现差异并由人工确认后 causal_ack）。")

    pend_g_raw = s.get("pendingConfirmationGates") or ()
    pend_f_raw = s.get("pendingConfirmationFacts") or ()
    pend_g = len(pend_g_raw) if isinstance(pend_g_raw, (list, tuple, set)) else int(pend_g_raw)
    pend_f = len(pend_f_raw) if isinstance(pend_f_raw, (list, tuple, set)) else int(pend_f_raw)
    if pend_g or pend_f:
        lines.append(f"待确认来源：{pend_g} 个门禁阈值、{pend_f} 项事实标注为模型假设（待确认），引用前请向用户核实。")

    lines.append("操作要求：调整任何耦合参数前必须先调用 causal_simulate 零落盘预演，确认无新增违规后再 causal_commit。")

    text = "\n".join(lines)
    if len(text) > MAX_ALERT_CHARS:
        text = text[: MAX_ALERT_CHARS - 3] + "..."
    return text


def run_hook(*, harness: str = "agy", payload: dict[str, Any] | None = None) -> dict[str, Any]:
    """Compute SessionStart hook JSON output; never writes to disk and fails open to {}."""
    try:
        data = payload if payload is not None else _read_stdin_payload()
        manifest: Path | None = None
        for cand in _extract_workspace_candidates(data):
            manifest = discover_manifest(cand)
            if manifest is not None:
                break
        if manifest is None:
            return {}

        _, prop = load_propagator(manifest)
        state = prop.read_state(auto_init=False)

        urgent_issues = [
            iss
            for iss in state["allIssues"]
            if iss.get("status") == "open" and iss.get("severity") in ("critical", "high")
        ]
        stale_slots = [sl for sl in state["documentSlots"] if sl.get("stale_flag")]
        if not urgent_issues and not stale_slots:
            return {}

        alert_text = _build_alert_text(state, urgent_issues, stale_slots)
        if harness == "codex":
            return {
                "hookSpecificOutput": {
                    "hookEventName": "SessionStart",
                    "additionalContext": alert_text,
                }
            }
        return {
            "injectSteps": [
                {
                    "systemMessage": {
                        "systemMessage": alert_text,
                    }
                }
            ]
        }
    except Exception:
        return {}


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdout()
    try:
        parser = argparse.ArgumentParser(prog="causal-ssot-hook", add_help=True)
        parser.add_argument("--harness", choices=("agy", "codex"), default="agy")
        args = parser.parse_args(argv)
        out = run_hook(harness=args.harness)
    except SystemExit:
        raise
    except Exception:
        out = {}
    print(json.dumps(out, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
