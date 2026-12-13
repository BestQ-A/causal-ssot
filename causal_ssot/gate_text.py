"""Pure, side-effect-free gate status wording.

Every badge / alert title / requirement string about a gate is produced here from that
gate's OWN `(comparator, target_limit, floor_limit, unit, challenge_only)` — never from
global constants. This module intentionally contains no numeric literals in its wording,
so a threshold can only ever appear in text if it belongs to the gate being described
(verified by the dimensional-invariant property tests).
"""

from __future__ import annotations

import math
import re
from typing import Any, Mapping

VALID_SOURCE_KINDS: tuple[str, ...] = (
    "user_decision",
    "spec_doc",
    "vendor_quote",
    "physics_identity",
    "model_assumption",
)

SOURCE_KIND_LABELS: dict[str, str] = {
    "user_decision": "用户拍板",
    "spec_doc": "规格文档",
    "vendor_quote": "供应商报价",
    "physics_identity": "物理恒等式",
    "model_assumption": "模型假设（待确认）",
}

PENDING_CONFIRMATION_LABEL = "待确认"

TIER_STATES: tuple[str, ...] = ("target_met", "floor_met", "nogo", "challenge_unmet")

_TIER_TITLE_PREFIX: dict[str, str] = {
    "target_met": "【已达标】",
    "floor_met": "【守住底线·未达挑战目标】",
    "nogo": "【未达底线】",
    "challenge_unmet": "【挑战目标未达成】",
}

_TIER_TONE: dict[str, str] = {
    "target_met": "pass",
    "floor_met": "warn",
    "nogo": "fail",
    "challenge_unmet": "info",
}

_NUM_RE = re.compile(r"-?\d+(?:\.\d+)?(?:[eE][-+]?\d+)?")


def format_limit(value: float, unit: str = "") -> str:
    """Render a threshold number with its unit (no rounding beyond `:g` significant digits)."""
    v = float(value)
    txt = f"{v:.10g}"
    if not unit:
        return txt
    if unit in ("%", "°", "‰"):
        return f"{txt}{unit}"
    return f"{txt} {unit}"


def gate_tier(gate: Mapping[str, Any]) -> str:
    """Resolve the tier state of an evaluated gate dict (robust to rows lacking tier info)."""
    tier = gate.get("tier_status")
    if tier in TIER_STATES:
        return str(tier)
    if gate.get("passed"):
        return "target_met"
    if gate.get("challenge_only"):
        return "challenge_unmet"
    if gate.get("floor_limit") is not None and gate.get("floor_passed"):
        return "floor_met"
    return "nogo"


def format_gate_status(gate: Mapping[str, Any]) -> dict[str, str]:
    """Pure function: badge / alert-title prefix / requirement wording for one gate.

    Required keys: `comparator`, `limit` (or `target_limit`). Optional: `floor_limit`,
    `challenge_only`, `unit`, `tier_status` / `passed` / `floor_passed`.
    """
    comparator = str(gate.get("comparator") or "")
    target = gate.get("target_limit", gate.get("limit"))
    if target is None:
        raise ValueError("format_gate_status requires 'limit' or 'target_limit'")
    unit = str(gate.get("unit") or "")
    floor = gate.get("floor_limit")
    challenge_only = bool(gate.get("challenge_only"))
    tier = gate_tier(gate)

    target_txt = f"{comparator} {format_limit(target, unit)}".strip()
    floor_txt = f"{comparator} {format_limit(floor, unit)}".strip() if floor is not None else ""

    if floor is not None:
        requirement = f"挑战目标 {target_txt} · 底线 {floor_txt}"
    elif challenge_only:
        requirement = f"挑战目标 {target_txt} · 未设底线"
    else:
        requirement = target_txt

    if tier == "target_met":
        badge = f"达到挑战目标（{target_txt}）" if (floor is not None or challenge_only) else f"已达标（{target_txt}）"
    elif tier == "floor_met":
        badge = (
            f"守住底线（{floor_txt}），未达挑战目标（{target_txt}）"
            if floor is not None
            else f"守住底线，未达挑战目标（{target_txt}）"
        )
    elif tier == "challenge_unmet":
        badge = f"未达挑战目标（{target_txt}），未设底线"
    else:
        badge = f"未达底线（{floor_txt}）" if floor is not None else f"未达标（要求 {target_txt}）"

    return {
        "tier": tier,
        "tone": _TIER_TONE[tier],
        "badge": badge,
        "title_prefix": _TIER_TITLE_PREFIX[tier],
        "requirement": requirement,
    }


def format_gate_status_all_tiers(gate: Mapping[str, Any]) -> dict[str, dict[str, str]]:
    """Precompute wording for every tier state this gate can reach (used by offline HTML)."""
    if gate.get("floor_limit") is not None:
        tiers = ("target_met", "floor_met", "nogo")
    elif gate.get("challenge_only"):
        tiers = ("target_met", "challenge_unmet")
    else:
        tiers = ("target_met", "nogo")
    return {t: format_gate_status({**gate, "tier_status": t}) for t in tiers}


def numbers_in_text(text: str, unit: str = "") -> list[float]:
    """Extract numeric literals from wording (after removing the unit token itself)."""
    cleaned = text.replace(unit, " ") if unit else text
    return [float(m) for m in _NUM_RE.findall(cleaned)]


def threshold_set(gate: Mapping[str, Any]) -> set[float]:
    vals = {float(gate.get("target_limit", gate.get("limit")))}
    if gate.get("floor_limit") is not None:
        vals.add(float(gate["floor_limit"]))
    return vals


def foreign_numbers(wording: Mapping[str, str], gate: Mapping[str, Any]) -> list[float]:
    """Numbers in badge/title/requirement that are NOT this gate's own thresholds (should be empty)."""
    allowed = threshold_set(gate)
    unit = str(gate.get("unit") or "")
    bad: list[float] = []
    for key in ("badge", "title_prefix", "requirement"):
        for num in numbers_in_text(wording.get(key, ""), unit):
            if not any(math.isclose(num, a, rel_tol=1e-9, abs_tol=1e-12) for a in allowed):
                bad.append(num)
    return bad


def repair_warning(fix: Mapping[str, Any]) -> str:
    """Keep partial and unverified repairs distinguishable from verified ones."""
    remaining = fix.get("remaining_failed_gates") or []
    passed = fix.get("all_gates_passed", fix.get("after_all_gates_passed"))
    if remaining or passed is False:
        detail = "、".join(remaining) or "其他门禁"
        return f"【局部修复，仍未通过：{detail}】"
    return "" if passed is True else "【未验证全部门禁】"
