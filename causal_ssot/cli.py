"""Command-line interface for causal-ssot."""

from __future__ import annotations

import argparse
from contextlib import closing
from datetime import date
import json
from pathlib import Path
import sys
from typing import Any

from causal_ssot import __version__
from causal_ssot.gate_text import repair_warning
from causal_ssot.loader import MANIFEST_FILENAME, ProjectConfig, load_project_config, load_propagator
from causal_ssot.store import connect_sqlite, verify_foreign_keys, write_json_atomic

SEVERITY_CHOICES = ("critical", "high", "medium", "low")
ISSUE_TYPE_CHOICES = (
    "gate_violation",
    "margin_warning",
    "fact_contradiction",
    "evidence_expiry",
    "stale_conclusion",
)
STATUS_CHOICES = ("open", "acknowledged", "resolved", "active", "all")


def _ensure_utf8_stdio() -> None:
    """Best-effort UTF-8 stdio configuration on Windows consoles."""
    for stream in (sys.stdout, sys.stderr):
        reconf = getattr(stream, "reconfigure", None)
        if callable(reconf):
            try:
                reconf(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _parse_patch(set_items: list[str] | None, patch_json: str | None) -> dict[str, Any]:
    patch: dict[str, Any] = {}
    if patch_json:
        loaded = json.loads(patch_json)
        if not isinstance(loaded, dict):
            raise ValueError("--patch-json must decode to a JSON object")
        patch.update(loaded)
    for raw in set_items or []:
        if "=" not in raw:
            raise ValueError(f"Invalid --set argument {raw!r}; expected KEY=VALUE")
        key, val = raw.split("=", 1)
        key = key.strip()
        if not key:
            raise ValueError(f"Empty key in --set argument {raw!r}")
        patch[key] = val.strip()
    return patch


def _starter_model_payload(today_str: str) -> dict[str, Any]:
    """Generate a compact, validated starter causal_model.json for 5-minute onboarding."""
    return {
        "model_id": "starter_coupled_system",
        "title": "多维耦合系统因果基线（Starter）",
        "description": "演示吞吐、延迟与成本三维耦合约束的最小 Pearlian SCM 模板，可直接按项目替换为真实参数与门禁。",
        "default_as_of_date": today_str,
        "domains": [
            {
                "domain_id": "performance",
                "title": "性能与吞吐",
                "description": "批大小、并发与端到端响应延迟",
                "color": "#2563eb",
            },
            {
                "domain_id": "budget",
                "title": "资源与成本",
                "description": "算力副本数与月度成本门禁",
                "color": "#059669",
            },
        ],
        "nodes": [
            {
                "node_id": "batch_size",
                "title": "批处理大小",
                "unit": "req",
                "role": "exogenous",
                "domain_id": "performance",
                "default_value": 16,
                "min_value": 4,
                "max_value": 64,
                "step": 4,
                "source_kind": "model_assumption",
                "source_ref": "starter 模板默认批大小",
            },
            {
                "node_id": "replicas",
                "title": "服务副本数",
                "unit": "台",
                "role": "exogenous",
                "domain_id": "budget",
                "default_value": 4,
                "min_value": 1,
                "max_value": 16,
                "step": 1,
                "source_kind": "model_assumption",
                "source_ref": "starter 模板默认副本数",
            },
            {
                "node_id": "p95_latency_ms",
                "title": "P95 响应延迟",
                "unit": "ms",
                "role": "gate",
                "domain_id": "performance",
                "parents": ["batch_size", "replicas"],
                "expr": "round(45.0 + 3.2 * batch_size + 40.0 / max(1, replicas), 2)",
                "formula_desc": "45 + 3.2 × batch_size + 40 / replicas",
                "gate": {
                    "comparator": "<=",
                    "limit": 120.0,
                    "name": "P95 延迟 ≤ 120 ms",
                    "rationale": "超出 120 ms 将触发用户体感卡顿",
                    "source_kind": "model_assumption",
                    "source_ref": "starter 模板示例延迟上限（请替换为正式 SLA）",
                    "margin_rule": {
                        "kind": "relative",
                        "threshold": 0.10,
                        "description": "延迟距上限不足 10%",
                    },
                },
            },
            {
                "node_id": "throughput_rps",
                "title": "系统吞吐量",
                "unit": "RPS",
                "role": "gate",
                "domain_id": "performance",
                "parents": ["batch_size", "replicas"],
                "expr": "round(replicas * (22.0 + 1.8 * batch_size), 2)",
                "formula_desc": "replicas × (22 + 1.8 × batch_size)",
                "gate": {
                    "comparator": ">=",
                    "limit": 160.0,
                    "name": "吞吐量 ≥ 160 RPS",
                    "rationale": "需满足高峰期并发请求",
                    "source_kind": "model_assumption",
                    "source_ref": "starter 模板示例吞吐目标（请替换为正式容量需求）",
                    "margin_rule": {
                        "kind": "relative",
                        "threshold": 0.12,
                        "description": "吞吐余量不足 12%",
                    },
                },
            },
            {
                "node_id": "monthly_cost_k",
                "title": "月度算力成本",
                "unit": "千元",
                "role": "gate",
                "domain_id": "budget",
                "parents": ["replicas"],
                "expr": "round(replicas * 6.5, 2)",
                "formula_desc": "replicas × 6.5 千元/月",
                "gate": {
                    "comparator": "<=",
                    "limit": 40.0,
                    "name": "月度成本 ≤ 40 千元",
                    "rationale": "季度预算硬约束",
                    "source_kind": "model_assumption",
                    "source_ref": "starter 模板示例预算上限（请替换为正式预算单）",
                    "margin_rule": {
                        "kind": "relative",
                        "threshold": 0.15,
                        "description": "成本余量不足 15%",
                    },
                },
            },
        ],
        "edges": [
            {
                "parent": "batch_size",
                "child": "p95_latency_ms",
                "polarity": "+",
                "mechanism": "增大批处理会直接拉高排队与计算延迟",
            },
            {
                "parent": "replicas",
                "child": "p95_latency_ms",
                "polarity": "-",
                "mechanism": "增加副本可分摊排队拥堵",
            },
            {
                "parent": "batch_size",
                "child": "throughput_rps",
                "polarity": "+",
                "mechanism": "批处理提高单机算力利用率",
            },
            {
                "parent": "replicas",
                "child": "throughput_rps",
                "polarity": "+",
                "mechanism": "水平扩容线性提升系统总吞吐",
            },
            {
                "parent": "replicas",
                "child": "monthly_cost_k",
                "polarity": "+",
                "mechanism": "副本数与云资源账单线性相关",
            },
        ],
        "facts": [
            {
                "fact_id": "release_freeze_active",
                "category": "governance",
                "label": "发布冻结窗口",
                "default": False,
                "value_type": "bool",
                "unit": "",
                "source_kind": "user_decision",
                "source_ref": "starter_template",
                "evidence_date": today_str,
                "evidence_tier": "observed",
                "linked_nodes": ["replicas"],
            }
        ],
        "verdict_builders": [
            {
                "verdict_id": "verdict.overall",
                "scope": "overall",
                "title": "系统性能与预算门禁总览",
                "watched_nodes": ["p95_latency_ms", "throughput_rps", "monthly_cost_k"],
                "pass_label": "全部达标",
                "fail_label": "存在越线",
                "summary_template": "P95 延迟 {p95_latency_ms} ms，吞吐 {throughput_rps} RPS，月成本 {monthly_cost_k} 千元（门禁 {gates_passed}/{gate_count} 通过）。",
            }
        ],
        "document_slots": [
            {
                "slot_id": "slot.arch_decision",
                "doc_path": "docs/architecture_decision.md",
                "slot_kind": "human_guarded",
                "verdict_id": "verdict.overall",
                "title": "架构容量与预算决策结论",
                "watched_nodes": ["p95_latency_ms", "throughput_rps", "monthly_cost_k"],
            }
        ],
        "repair_space": [
            {"lever_id": "batch_size", "values": [8, 12, 16, 20, 24, 32], "cost_weight": 1.0},
            {"lever_id": "replicas", "values": [2, 3, 4, 5, 6], "cost_weight": 1.5},
        ],
        "scenarios": [
            {
                "scenario_id": "baseline",
                "title": "当前基线",
                "description": "默认批大小 16、4 副本",
                "do": {"batch_size": 16, "replicas": 4},
            },
            {
                "scenario_id": "high_batch_trap",
                "title": "激进大 Batch（触发延迟越线）",
                "description": "为提吞吐将批大小拉至 32，导致 P95 延迟破门禁",
                "do": {"batch_size": 32, "replicas": 4},
            },
        ],
        "tornado_perturbations": [
            {"lever": "batch_size", "alt_value": 24, "label": "批大小增至 24"},
            {"lever": "replicas", "alt_value": 6, "label": "副本扩至 6 台"},
        ],
        "outcome_metrics": ["p95_latency_ms", "throughput_rps", "monthly_cost_k"],
    }


def _scaffold_starter_project(target_dir: Path, *, force: bool = False) -> dict[str, str]:
    """Create starter .causal-ssot.json and causal_model.json if absent (or forced)."""
    target_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = target_dir / MANIFEST_FILENAME
    model_path = target_dir / "causal_model.json"
    created: dict[str, str] = {}
    today_str = date.today().isoformat()

    if force or not model_path.is_file():
        write_json_atomic(model_path, _starter_model_payload(today_str))
        created["model"] = str(model_path)

    if force or not manifest_path.is_file():
        manifest = {
            "model": "causal_model.json",
            "db_path": ".causal_ssot/facts.sqlite",
            "exports_dir": ".causal_ssot",
            "html_output": ".causal_ssot/workbench.html",
            "docs_dirs": ["docs"],
        }
        write_json_atomic(manifest_path, manifest)
        created["manifest"] = str(manifest_path)

    return created


def _load_cfg_and_prop(args: argparse.Namespace) -> tuple[ProjectConfig, Any]:
    return load_propagator(
        args.project,
        model_override=args.model,
        db_override=args.db,
        as_of_override=args.as_of,
    )


def _format_top_fix(issue: dict[str, Any]) -> str:
    fixes = issue.get("counterfactual_fixes") or []
    if not fixes:
        return ""
    top = next((fix for fix in fixes if not repair_warning(fix)), fixes[0])
    label = top.get("label") or ""
    patch = top.get("patch") or {}
    if label and patch:
        patch_str = ", ".join(f"{k}={v}" for k, v in patch.items())
        label = f"{label} ({patch_str})"
    return repair_warning(top) + (label or str(patch))


def _cmd_init(args: argparse.Namespace) -> int:
    scaffolded: dict[str, str] = {}
    project_arg = args.project
    if args.starter:
        target_dir = Path(project_arg).resolve() if project_arg else Path.cwd().resolve()
        if target_dir.is_file():
            target_dir = target_dir.parent
        scaffolded = _scaffold_starter_project(target_dir, force=args.force)
        project_arg = str(target_dir)

    cfg, prop = load_propagator(
        project_arg,
        model_override=args.model,
        db_override=args.db,
        as_of_override=args.as_of,
    )
    state = prop.init_db(
        force=args.force,
        as_of_date=cfg.as_of_date,
        compile_embeds=args.sync_docs,
        sync_html_bars=args.sync_docs,
    )

    html_output: str | None = None
    if args.build_html:
        from causal_ssot.html_renderer import build_workbench_html

        out = build_workbench_html(prop, cfg.html_output)
        html_output = str(out)

    payload = {
        "ok": True,
        "mode": "init",
        "modelId": state["modelId"],
        "modelTitle": state["modelTitle"],
        "rev": state["rev"],
        "dbPath": str(prop.db_path),
        "exportsDir": str(prop.exports_dir),
        "scaffolded": scaffolded,
        "workbenchHtml": html_output,
        "summary": state["summary"],
    }
    if args.json:
        _print_json(payload)
        return 0

    s = state["summary"]
    print(f"[Causal SSOT] 初始化完成: {state['modelTitle']} ({state['modelId']})")
    if scaffolded:
        for k, v in scaffolded.items():
            print(f"  + 已生成 starter {k}: {v}")
    print(f"  DB: {prop.db_path}")
    print(
        f"  版本 rev={state['rev']} | 事实 {s['factCount']} 项 | "
        f"门禁 {s['gatesPassed']}/{s['gateCount']} 通过 | "
        f"活跃问题 {s['activeIssueCount']}（待处理 {s['openIssueCount']}）"
    )
    if html_output:
        print(f"  交互工作台: {html_output}")
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    _, prop = _load_cfg_and_prop(args)
    db_exists = prop.db_path.is_file()
    state = prop.read_state(auto_init=False)
    if args.json:
        out = dict(state)
        out["bindingWarnings"] = prop.binding_warnings(state["facts"])
        out["dbInitialized"] = db_exists
        out["dbPath"] = str(prop.db_path)
        _print_json(out)
        return 0

    s = state["summary"]
    mode_tag = "" if db_exists else " [未落盘，内存基线]"
    print(f"=== {state['modelTitle']} ({state['modelId']}){mode_tag} ===")
    print(
        f"版本: rev {state['rev']} | 基准日期: {state['asOfDate']} | "
        f"事实: {s['factCount']} | 门禁: {s['gatesPassed']}/{s['gateCount']} 通过"
    )
    print(
        f"问题: 活跃 {s['activeIssueCount']}（未处理 {s['openIssueCount']}） | "
        f"待复核人工文档槽位: {s['staleDocSlotCount']}"
    )
    for warning in prop.binding_warnings(state["facts"]):
        print(f"[WARN] {warning}")
    pend_g_raw = s.get("pendingConfirmationGates") or ()
    pend_f_raw = s.get("pendingConfirmationFacts") or ()
    pend_g = len(pend_g_raw) if isinstance(pend_g_raw, (list, tuple, set)) else int(pend_g_raw)
    pend_f = len(pend_f_raw) if isinstance(pend_f_raw, (list, tuple, set)) else int(pend_f_raw)
    if pend_g or pend_f:
        print(
            f"待确认来源: {pend_g} 个门禁阈值、"
            f"{pend_f} 项事实仍是模型假设，请向负责人核实后再当作结论引用"
        )

    if state["verdicts"]:
        print("\n[编译结论]")
        for v in state["verdicts"]:
            print(f"  - [{v['status_label']}] {v['title']}: {v['summary']}")

    stale_slots = [sl for sl in state["documentSlots"] if sl["stale_flag"]]
    if stale_slots:
        print("\n[待人工复核槽位]")
        for sl in stale_slots:
            print(f"  - {sl['slot_id']} ({sl['doc_path']}): {sl['title']} — {sl['stale_reason']}")

    if state["activeIssues"]:
        print("\n[活跃问题（前 8 项）]")
        for iss in state["activeIssues"][:8]:
            fix_hint = _format_top_fix(iss)
            fix_str = f" | 候选修复: {fix_hint}" if fix_hint else ""
            print(
                f"  - [{iss['severity'].upper()}/{iss['status']}] {iss['issue_id']}: "
                f"{iss['title']} ({iss.get('margin_desc') or iss.get('threshold_desc') or ''}){fix_str}"
            )
    return 0


def _cmd_simulate(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    patch = _parse_patch(args.set_items, args.patch_json)
    res = prop.simulate(patch, reason=args.reason, as_of_date=cfg.as_of_date)

    if args.json:
        _print_json(res)
        return 0

    print(
        f"=== 因果预演（零落盘 Simulate）| 模型: {res['modelId']} | "
        f"基于 rev {res['baseRev']} | 全部门禁通过: {'是' if res['allGatesPassed'] else '否'} ==="
    )
    for warning in res["bindingWarnings"]:
        print(f"[WARN] {warning}")
    if args.reason:
        print(f"原因: {args.reason}")

    print(f"\n[变更事实] ({len(res['changedFacts'])} 项)")
    if not res["changedFacts"]:
        print("  （无实际数值变化）")
    for cf in res["changedFacts"]:
        b = prop.spec.format_display(cf["before"], cf["unit"])
        a = prop.spec.format_display(cf["after"], cf["unit"])
        print(f"  - {cf['label']} ({cf['fact_id']}): {b} -> {a}")

    print(f"\n[受影响节点] ({len(res['impactedNodes'])} 个)")
    for n in res["impactedNodes"][:20]:
        b = prop.spec.format_display(n["before"], n["unit"])
        a = prop.spec.format_display(n["after"], n["unit"])
        print(f"  - [{n['domain_title']}] {n['title']} ({n['node_id']}): {b} -> {a}")
    if len(res["impactedNodes"]) > 20:
        print(f"  ... 其余 {len(res['impactedNodes']) - 20} 个节点已折叠（加 --json 查看完整结果）")

    if res["collateralViolations"]:
        print(f"\n[!!! 附带违规（PASS -> FAIL）] ({len(res['collateralViolations'])} 项)")
        trans_by_id = {g["gate_id"]: g for g in res.get("gateTransitions") or []}
        for gid in res["collateralViolations"]:
            g = trans_by_id.get(gid)
            if g:
                print(
                    f"  - {g['gate_name']} ({gid}): {g['before_value']} -> {g['after_value']} {g['unit']} "
                    f"(要求 {g['comparator']} {g['limit']} {g['unit']})"
                )
            else:
                print(f"  - {gid}")

    if res["newlyClosedGates"]:
        print(f"\n[新达标门禁（FAIL -> PASS）] ({len(res['newlyClosedGates'])} 项)")
        for gid in res["newlyClosedGates"]:
            print(f"  - {gid}")

    if res["newlyOpenedIssues"]:
        print(f"\n[新触发问题] ({len(res['newlyOpenedIssues'])} 项)")
        for iss in res["newlyOpenedIssues"]:
            fix_hint = _format_top_fix(iss)
            print(f"  - [{iss['severity'].upper()}] {iss['issue_id']}: {iss['title']}")
            if iss.get("causal_chain"):
                print(f"      因果链: {iss['causal_chain']}")
            if iss.get("margin_desc"):
                print(f"      余量/偏差: {iss['margin_desc']}")
            if fix_hint:
                print(f"      反事实候选: {fix_hint}")

    if res["newlyResolvedIssues"]:
        print(f"\n[预计消解问题] ({len(res['newlyResolvedIssues'])} 项)")
        for iss in res["newlyResolvedIssues"]:
            print(f"  - [{iss['severity'].upper()}] {iss['issue_id']}: {iss['title']}")

    if res["verdictsDiff"]:
        print(f"\n[结论变化] ({len(res['verdictsDiff'])} 项)")
        for vd in res["verdictsDiff"]:
            print(f"  - {vd['title']} ({vd['before_status']} -> {vd['after_status']})")
            print(f"      变更前: {vd['before_summary']}")
            print(f"      变更后: {vd['after_summary']}")

    if res["staleDocSlots"]:
        print(f"\n[新失效的人工把关文档槽位] ({len(res['staleDocSlots'])} 个)")
        for sl in res["staleDocSlots"]:
            print(f"  - {sl['slot_id']} ({sl['doc_path']}): {sl['title']} — {sl['stale_reason']}")

    return 0


def _cmd_commit(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    patch = _parse_patch(args.set_items, args.patch_json)
    res = prop.commit(
        patch,
        actor=args.actor,
        reason=args.reason,
        source_ref=args.source_ref,
        source_kind=args.source_kind,
        as_of_date=cfg.as_of_date,
        compile_embeds=not args.no_compile,
        sync_html_bars=not args.no_sync_html,
    )

    if args.build_html:
        from causal_ssot.html_renderer import build_workbench_html

        out = build_workbench_html(prop, cfg.html_output)
        res["workbenchHtml"] = str(out)

    if args.json:
        _print_json(res)
        return 0

    for warning in res["bindingWarnings"]:
        print(f"[WARN] {warning}")
    s = res["summary"]
    print(
        f"[Causal SSOT] 提交成功 rev {res['rev']} | 事实变更 {len(res['changedFacts'])} 项 | "
        f"门禁 {s['gatesPassed']}/{s['gateCount']} 通过 | 活跃问题 {s['activeIssueCount']}"
    )
    if res["collateralViolations"]:
        print(f"  [!] 警告：本次提交引入附带违规门禁: {', '.join(res['collateralViolations'])}")
    if res["newlyOpenedIssues"]:
        print(f"  [+] 新开问题 ({len(res['newlyOpenedIssues'])}): " + ", ".join(i["issue_id"] for i in res["newlyOpenedIssues"]))
    if res["newlyResolvedIssues"]:
        print(f"  [-] 已消解问题 ({len(res['newlyResolvedIssues'])}): " + ", ".join(i["issue_id"] for i in res["newlyResolvedIssues"]))
    if res["staleDocSlots"]:
        print("  [!] 以下人工把关文档槽位已标为过期（待复核后执行 ack）:")
        for sl in res["staleDocSlots"]:
            print(f"      - {sl['slot_id']} ({sl['doc_path']}): {sl['title']}")
    if res["compiledEmbedFiles"]:
        print(f"  [*] 已自动编译 Markdown 嵌入区块: {', '.join(res['compiledEmbedFiles'])}")
    if res["syncedHtmlFiles"]:
        print(f"  [*] 已同步下游 HTML 状态条: {', '.join(res['syncedHtmlFiles'])}")
    if res.get("workbenchHtml"):
        print(f"  [*] 已重新生成交互工作台: {res['workbenchHtml']}")
    return 0


def _cmd_ack(args: argparse.Namespace) -> int:
    _, prop = _load_cfg_and_prop(args)
    res = prop.ack(args.issue_id, args.note, actor=args.actor)
    cleared_slot = (
        args.issue_id.split("::", 1)[1] if args.issue_id.startswith("stale_conclusion::") else None
    )
    if args.json:
        out = dict(res)
        out["clearedStaleSlot"] = cleared_slot
        _print_json(out)
        return 0

    print(f"[Causal SSOT] 已确认问题: {args.issue_id} (actor={args.actor})")
    if cleared_slot:
        print(f"  已同步清除人工把关文档槽位过期标记: {cleared_slot}")
    s = res["summary"]
    print(
        f"  当前状态: 未处理问题 {s['openIssueCount']} | 活跃问题 {s['activeIssueCount']} | "
        f"待复核文档槽位 {s['staleDocSlotCount']}"
    )
    return 0


def _filter_issues(
    all_issues: list[dict[str, Any]],
    *,
    severity: str | None = None,
    issue_type: str | None = None,
    status: str = "active",
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for iss in all_issues:
        st = iss.get("status", "")
        if status == "active":
            if st not in ("open", "acknowledged"):
                continue
        elif status != "all":
            if st != status:
                continue
        if severity and iss.get("severity") != severity:
            continue
        if issue_type and iss.get("issue_type") != issue_type:
            continue
        out.append(iss)
    return out


def _cmd_issues(args: argparse.Namespace) -> int:
    _, prop = _load_cfg_and_prop(args)
    state = prop.read_state(auto_init=False)
    filtered = _filter_issues(
        state["allIssues"],
        severity=args.severity,
        issue_type=args.issue_type,
        status=args.status,
    )

    active_matching = [i for i in filtered if i["status"] in ("open", "acknowledged")]
    has_critical = any(i["severity"] == "critical" for i in active_matching)
    has_high = any(i["severity"] in ("critical", "high") for i in active_matching)
    exit_code = 0
    if args.fail_on_critical and has_critical:
        exit_code = 2
    if args.fail_on_high and has_high:
        exit_code = 2

    if args.json:
        _print_json(
            {
                "ok": exit_code == 0,
                "modelId": state["modelId"],
                "rev": state["rev"],
                "filters": {
                    "severity": args.severity,
                    "type": args.issue_type,
                    "status": args.status,
                },
                "count": len(filtered),
                "issues": filtered,
            }
        )
        return exit_code

    print(
        f"=== 因果问题清单 ({state['modelTitle']} rev {state['rev']} | 匹配 {len(filtered)} 项) ==="
    )
    if not filtered:
        print("  （无匹配问题）")
        return exit_code

    for iss in filtered:
        fix_hint = _format_top_fix(iss)
        print(
            f"- [{iss['severity'].upper()}/{iss['status']}] ({iss['issue_type']}) "
            f"{iss['issue_id']}: {iss['title']}"
        )
        if iss.get("causal_chain"):
            print(f"    因果链: {iss['causal_chain']}")
        if iss.get("margin_desc") or iss.get("threshold_desc"):
            print(f"    阈值/余量: {iss.get('margin_desc') or iss.get('threshold_desc')}")
        if fix_hint:
            print(f"    候选修复: {fix_hint}")
        if iss.get("ack_note"):
            print(f"    确认备注: {iss['ack_note']}")
    return exit_code


def _cmd_build_html(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    from causal_ssot.html_renderer import build_workbench_html

    output_path = Path(args.output).resolve() if args.output else cfg.html_output
    result_path = build_workbench_html(prop, output_path)
    if args.json:
        _print_json({"ok": True, "mode": "build-html", "output": str(result_path)})
        return 0
    print(f"[Causal SSOT] 已生成交互工作台 HTML: {result_path}")
    return 0


def _print_build_check(res: dict[str, Any]) -> None:
    tag = {
        "clean": "无漂移",
        "manifest_missing": "缺少构建清单",
        "manifest_corrupt": "构建清单损坏",
        "facts_db_error": "事实库异常",
        "upstream_changed_not_rebuilt": "上游已改未重建",
        "downstream_hand_edited": "下游被手改",
        "missing_files": "缺少声明文件",
        "lexicon_violation": "词表禁用词违规",
    }.get(res.get("classification", ""), res.get("classification", ""))
    print(f"=== 构建清单哈希锁检查 [{tag}] 耗时 {res.get('durationSec')} 秒 ===")
    print(f"清单: {res.get('manifestPath')} | 事实库修订号: {res.get('factsRev')}")
    for line in res.get("errors") or []:
        print(f"  - {line}")
    if res.get("ok"):
        print("结果: 所有上游与下游产物与清单一致。")


def _model_label_lexicon_hits(prop: Any, glossary_path: Path | None) -> list[dict[str, Any]]:
    """Scan user-facing model labels (titles, gate names, slot titles) against the single glossary."""
    from causal_ssot.lexicon import load_lexicon  # noqa: PLC0415

    lex = load_lexicon(glossary_path)
    hits: list[dict[str, Any]] = []
    spec = prop.spec
    texts: list[tuple[str, str]] = [("model.title", spec.title or "")]
    for node in spec.nodes:
        nid = node.node_id
        texts.append((f"node:{nid}.title", node.title or ""))
        if node.gate is not None:
            texts.append((f"gate:{nid}.name", node.gate.name or ""))
            texts.append((f"gate:{nid}.rationale", getattr(node.gate, "rationale", "") or ""))
    for fact in spec.facts:
        fid = fact.fact_id
        texts.append((f"fact:{fid}.label", fact.label or ""))
    for slot in spec.document_slots:
        texts.append((f"slot:{slot.slot_id}.title", slot.title or ""))
    for where, text in texts:
        for hit in lex.find_banned(text):
            hits.append({"where": where, **hit})
    return hits


def _cmd_build(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    from causal_ssot.build import run_build  # noqa: PLC0415

    if cfg.build is None:
        raise ValueError("项目配置 .causal-ssot.json 缺少 build 段：请声明 upstream_files / downstream_outputs / steps")
    res = run_build(prop, html_output=cfg.html_output, glossary_path=cfg.glossary_path)
    if args.json:
        _print_json(res)
        return 0 if res["ok"] else 2
    status = "成功" if res["ok"] else "失败"
    print(f"=== causal-ssot build [{status}] ===")
    for st in res.get("steps") or []:
        mark = "OK " if st.get("ok") else "ERR"
        extra = f" — {st.get('error') or st.get('stderrTail') or ''}".rstrip(" —") if not st.get("ok") else ""
        print(f"  [{mark}] {st['name']} ({st['kind']}, {st['durationSec']} 秒){extra}")
    if res.get("manifestWritten"):
        print(f"构建清单: {res['manifestPath']} | 事实库修订号 {res.get('factsRev')} | 上游指纹 {str(res.get('upstreamSha256'))[:12]}…")
    for line in res.get("errors") or []:
        print(f"  - {line}")
    return 0 if res["ok"] else 2


def _cmd_check(args: argparse.Namespace) -> int:
    if getattr(args, "build_only", False):
        from causal_ssot.build import check_build  # noqa: PLC0415 - fast path, no model load

        cfg_only = load_project_config(args.project, model_override=args.model, db_override=args.db, as_of_override=args.as_of)
        if cfg_only.build is None:
            raise ValueError("项目配置 .causal-ssot.json 缺少 build 段，无法做构建清单检查")
        res = check_build(cfg_only.build, cfg_only.root_dir, glossary_path=cfg_only.glossary_path)
        if args.json:
            _print_json(res)
        else:
            _print_build_check(res)
        return 0 if res["ok"] else 2

    cfg, prop = _load_cfg_and_prop(args)
    checks: list[dict[str, Any]] = []
    fatal_error = False

    # 1. ModelSpec + DAG acyclicity validation
    try:
        prop.spec.validate()
        checks.append(
            {
                "name": "model_spec_and_dag",
                "status": "pass",
                "detail": f"{len(prop.spec.nodes)} nodes, {len(prop.spec.edges)} edges, DAG acyclic",
            }
        )
    except Exception as exc:
        fatal_error = True
        checks.append({"name": "model_spec_and_dag", "status": "fail", "detail": str(exc)})

    # 2. SQLite PRAGMA foreign_key_check
    db_exists = prop.db_path.is_file()
    if db_exists:
        try:
            with closing(connect_sqlite(prop.db_path)) as conn:
                verify_foreign_keys(conn)
            checks.append(
                {
                    "name": "sqlite_foreign_keys",
                    "status": "pass",
                    "detail": f"PRAGMA foreign_key_check passed ({prop.db_path})",
                }
            )
        except Exception as exc:
            fatal_error = True
            checks.append({"name": "sqlite_foreign_keys", "status": "fail", "detail": str(exc)})
    else:
        checks.append(
            {
                "name": "sqlite_foreign_keys",
                "status": "warn",
                "detail": f"SQLite DB not initialized yet ({prop.db_path})",
            }
        )

    state = prop.read_state(auto_init=False)
    current_rev = state["rev"]

    binding_warnings = prop.binding_warnings(state["facts"])
    checks.append({
        "name": "fact_bindings",
        "status": "warn" if binding_warnings else "pass",
        "detail": "; ".join(binding_warnings) or "Fact input bindings consistent",
        "warnings": binding_warnings,
    })

    # 3. JSON snapshot freshness
    snapshot_issues: list[str] = []
    if db_exists:
        for label, path in (
            ("facts", prop.facts_json_path),
            ("verdicts", prop.verdicts_json_path),
            ("issues", prop.issues_json_path),
        ):
            if not path.is_file():
                snapshot_issues.append(f"{label} snapshot missing ({path.name})")
            else:
                try:
                    snap_data = json.loads(path.read_text(encoding="utf-8"))
                    snap_rev = snap_data.get("rev")
                    if snap_rev != current_rev:
                        snapshot_issues.append(
                            f"{label} snapshot rev={snap_rev} != db rev={current_rev}"
                        )
                except Exception as exc:
                    snapshot_issues.append(f"{label} snapshot unreadable: {exc}")
        if snapshot_issues:
            checks.append(
                {
                    "name": "json_snapshots",
                    "status": "warn",
                    "detail": "; ".join(snapshot_issues),
                }
            )
        else:
            checks.append(
                {
                    "name": "json_snapshots",
                    "status": "pass",
                    "detail": f"All 3 JSON snapshots synced at rev {current_rev}",
                }
            )
    else:
        checks.append(
            {
                "name": "json_snapshots",
                "status": "warn",
                "detail": "Skipped (SQLite DB not initialized)",
            }
        )

    # 4. Open critical issues & stale human-guarded slots
    open_critical = [
        i for i in state["allIssues"] if i["status"] == "open" and i["severity"] == "critical"
    ]
    open_high = [
        i for i in state["allIssues"] if i["status"] == "open" and i["severity"] == "high"
    ]
    stale_slots = [s for s in state["documentSlots"] if s["stale_flag"]]

    checks.append(
        {
            "name": "open_critical_issues",
            "status": "fail" if open_critical else "pass",
            "count": len(open_critical),
            "detail": f"{len(open_critical)} open critical, {len(open_high)} open high",
        }
    )
    checks.append(
        {
            "name": "stale_human_guarded_slots",
            "status": "fail" if stale_slots else "pass",
            "count": len(stale_slots),
            "detail": f"{len(stale_slots)} stale human-guarded document slot(s)",
        }
    )

    # 5. Build manifest hash lock (only when a build section is declared)
    build_drift = False
    if cfg.build is not None:
        from causal_ssot.build import check_build  # noqa: PLC0415

        bres = check_build(cfg.build, cfg.root_dir, glossary_path=cfg.glossary_path)
        build_drift = not bres["ok"]
        checks.append(
            {
                "name": "build_manifest_drift",
                "status": "fail" if build_drift else "pass",
                "classification": bres["classification"],
                "detail": "; ".join(bres["errors"]) if build_drift else f"clean ({bres['durationSec']} s)",
            }
        )

    # 6. Single-glossary scan of user-facing model labels
    label_hits = _model_label_lexicon_hits(prop, cfg.glossary_path)
    checks.append(
        {
            "name": "lexicon_model_labels",
            "status": "fail" if label_hits else "pass",
            "count": len(label_hits),
            "detail": "; ".join(f"{h['where']} 含禁用词「{h['term']}」→ 请改用「{h['canonical']}」" for h in label_hits[:8])
            or "no banned glossary aliases in model labels",
        }
    )

    # 7. Provenance: thresholds / facts that still rest on unconfirmed model assumptions
    s_sum = state["summary"]
    pend_g_raw = s_sum.get("pendingConfirmationGates") or ()
    pend_f_raw = s_sum.get("pendingConfirmationFacts") or ()
    pend_g = len(pend_g_raw) if isinstance(pend_g_raw, (list, tuple, set)) else int(pend_g_raw)
    pend_f = len(pend_f_raw) if isinstance(pend_f_raw, (list, tuple, set)) else int(pend_f_raw)
    checks.append(
        {
            "name": "pending_confirmation",
            "status": "warn" if (pend_g or pend_f) else "pass",
            "pendingGates": list(pend_g_raw) if isinstance(pend_g_raw, (list, tuple, set)) else [],
            "pendingFacts": list(pend_f_raw) if isinstance(pend_f_raw, (list, tuple, set)) else [],
            "detail": f"{pend_g} 个门禁阈值、{pend_f} 项事实来源为模型假设（待确认），需向用户核实",
        }
    )

    strict_failed = bool(args.strict and (open_critical or stale_slots or snapshot_issues or build_drift or label_hits or binding_warnings))
    exit_code = 1 if fatal_error else (2 if strict_failed else 0)

    report = {
        "ok": exit_code == 0,
        "strict": bool(args.strict),
        "modelId": state["modelId"],
        "modelTitle": state["modelTitle"],
        "rev": current_rev,
        "dbInitialized": db_exists,
        "openCriticalCount": len(open_critical),
        "openHighCount": len(open_high),
        "staleSlotCount": len(stale_slots),
        "checks": checks,
    }
    if args.json:
        _print_json(report)
        return exit_code

    print(f"=== Causal SSOT 健康体检 ({state['modelTitle']} rev {current_rev}) ===")
    for chk in checks:
        tag = chk["status"].upper()
        print(f"  [{tag:4s}] {chk['name']}: {chk['detail']}")
    if exit_code == 2:
        print("结果: STRICT 门禁未通过（存在未处理 critical 问题、过期人工文档槽位、快照失步、构建漂移、事实绑定异常或禁用词）。")
    elif exit_code == 0:
        print("结果: 体检通过。")
    else:
        print("结果: 检测到结构或数据库完整性错误。")
    return exit_code


def _cmd_migrate(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    res = prop.migrate(
        actor=args.actor,
        reason=args.reason,
        as_of_date=cfg.as_of_date,
        prune_removed=args.prune_removed,
        compile_embeds=not args.no_compile,
        sync_html_bars=not args.no_sync_html,
        dry_run=args.dry_run,
    )
    if args.build_html and not args.dry_run:
        from causal_ssot.html_renderer import build_workbench_html

        out = build_workbench_html(prop, cfg.html_output)
        res["workbenchHtml"] = str(out)

    if args.json:
        _print_json(res)
        return 0

    tag = "预演（未落盘）" if res.get("dryRun") else "已完成"
    s = res["summary"]
    print(f"[Causal SSOT] 模型无损迁移{tag}: {res['modelId']} (action={res['action']})")
    print(
        f"  保留已有事实 {len(res['preservedFacts'])} 项 | 新增事实 {len(res['addedFacts'])} 项 | "
        f"移除事实 {len(res['removedFacts'])} 项 | 新增槽位 {len(res['addedSlots'])} 个"
    )
    print(
        f"  最新快照: 节点 {s['nodeCount']} | 门禁 {s['gatesPassed']}/{s['gateCount']} 通过 | "
        f"活跃问题 {s['activeIssueCount']}"
    )
    if res.get("newlyOpenedIssues"):
        print("  新暴露问题:")
        for iss in res["newlyOpenedIssues"]:
            print(f"    - [{iss['severity'].upper()}] {iss['issue_id']}: {iss['title']}")
    if res.get("workbenchHtml"):
        print(f"  已刷新工作台: {res['workbenchHtml']}")
    return 0


def _cmd_verify_ui(args: argparse.Namespace) -> int:
    from causal_ssot.ui_verifier import DEFAULT_VIEWPORTS, parse_viewport_spec, verify_workbench_ui

    target: str | Path
    if args.target:
        target = args.target
    else:
        cfg, prop = _load_cfg_and_prop(args)
        if args.build_html or not cfg.html_output.is_file():
            from causal_ssot.html_renderer import build_workbench_html

            build_workbench_html(prop, cfg.html_output)
        target = cfg.html_output
    glossary_path: Path | None = Path(args.glossary).resolve() if getattr(args, "glossary", None) else None
    if glossary_path is None:
        try:
            glossary_path = load_project_config(args.project, model_override=args.model).glossary_path
        except FileNotFoundError:
            glossary_path = None

    viewports = (
        tuple(parse_viewport_spec(v) for v in args.viewports)
        if args.viewports
        else DEFAULT_VIEWPORTS
    )
    report = verify_workbench_ui(
        target,
        viewports=viewports,
        no_proxy=not args.allow_proxy,
        check_interactions=not args.no_interactions,
        check_no_cdn=not args.allow_cdn,
        check_plain_language=not args.allow_jargon,
        glossary_path=glossary_path,
        expect_text=args.expect_text,
        expect_gate_fail=args.expect_gate_fail,
        expect_gate_pass=args.expect_gate_pass,
        timeout_ms=args.timeout_ms,
    )
    if args.json:
        _print_json(report)
        return 0 if report["ok"] else 2

    status_label = "通过" if report["ok"] else "未通过"
    print(f"=== Causal SSOT 浏览器双视口验真 [{status_label}] ===")
    print(f"目标: {report['url']}")
    for vp in report["viewports"]:
        vp_tag = "PASS" if vp["ok"] else "FAIL"
        inter = ", ".join(vp["interactions"]) if vp["interactions"] else "static"
        print(
            f"  [{vp_tag}] {vp['viewport']} | 溢出={vp['overflowBeforePx']}px/{vp['overflowAfterPx']}px | "
            f"consoleErr={vp['consoleErrorCount']} pageErr={vp['pageErrorCount']} | 交互=[{inter}]"
        )
    if report["failures"]:
        print("失败明细:")
        for f in report["failures"]:
            print(f"  - {f}")
    return 0 if report["ok"] else 2


def _cmd_explain(args: argparse.Namespace) -> int:
    from causal_ssot.query import explain

    _, prop = _load_cfg_and_prop(args)
    res = explain(prop, args.query, factors=args.factors, max_levers=args.max_levers)
    if args.json:
        _print_json(res)
        return 0 if res.get("ok") else 2
    if not res.get("ok"):
        print(f"[Causal SSOT] {res['message']}")
        return 2
    d = res.get("definition", {})
    print(f"=== 因果档案: {d.get('title') or d.get('label') or res['id']} ({res['id']}) ===")
    if res["kind"] == "node":
        print(f"  类型: {d.get('role')} | 域: {d.get('domain')} | 当前: {res['current']['display']}")
        if d.get("formula"):
            print(f"  计算说明: {d['formula']}")
        if res.get("gate"):
            g = res["gate"]
            print(f"  门禁: {g['name']} 要求 {g['requirement']} | {'通过' if g['passed'] else '违约'} | 裕量 {g['margin']}")
        if res.get("parents"):
            print("  直接输入: " + "；".join(f"{p['title']}={p['display']}" for p in res["parents"]))
        lev = res.get("upstreamLevers")
        if lev:
            print(f"  上游可调参数 {lev['total']} 个，影响最大的前 {len(lev['top'])} 个:")
            for r in lev["top"]:
                flips = "".join(
                    [f" | 新增违约: {'、'.join(r['newlyFailingGates'])}" if r["newlyFailingGates"] else ""]
                    + [f" | 新增通过: {'、'.join(r['newlyPassingGates'])}" if r["newlyPassingGates"] else ""]
                )
                print(f"    - {r['title']}: {r['current']} → {r['altDisplay']}（本节点变化 {r['delta']}）{flips}")
        if res.get("downstreamGates"):
            print("  下游门禁: " + "；".join(f"{g['name']}({'通过' if g['passed'] else '违约'})" for g in res["downstreamGates"]))
        src = res.get("source", {})
        if src.get("kind") == "python" and src.get("file"):
            print(f"  方程源码: {src['file']}:{src['startLine']}-{src['endLine']}")
        elif src.get("kind") == "expr":
            print(f"  方程表达式: {src['expr']}")
    else:
        cur = res.get("current", {})
        print(f"  当前: {cur.get('display', '')}")
    for fc in res.get("factorCheck", []):
        print(f"  [因素核对] {fc['factor']}: {fc['message']}")
    for iss in res.get("relatedIssues", []):
        print(f"  [问题] [{str(iss['severity']).upper()}] {iss['title']}")
    for hint in res.get("nextSteps", []):
        print(f"  → {hint}")
    if res.get("alternatives"):
        print("  其他匹配: " + "；".join(f"{a['title']}({a['id']})" for a in res["alternatives"]))
    return 0


def _cmd_feasibility(args: argparse.Namespace) -> int:
    from causal_ssot.feasibility import feasibility

    _, prop = _load_cfg_and_prop(args)
    domain = None
    if args.integers:
        key, lo, hi = args.integers
        domain = (key, int(lo), int(hi))
    res = feasibility(prop, fixed=_parse_patch(args.set_items, None), integers=domain, max_evals=args.max_evals)
    if args.json:
        _print_json(res)
    else:
        print(f"{res['status']}  {res['evaluated']}/{res['total']}  {res['domain']}")
        if res["hypotheticalInputs"]:
            print("本次假设输入", res["hypotheticalInputs"])
        if any(res["pendingConfirmation"].values()):
            print("注意：包含待确认的模型假设，结论仅适用于当前模型。")
        if res["witness"]:
            print("可行示例", res["witness"])
        elif res["conflict"]:
            print("仅在上述有限范围内无解。不可再删减的冲突门禁", res["conflict"]["gates"])
            for gate in res["conflict"]["gates"]:
                req = res["conflict"]["requirements"][gate]
                print(f"  {gate}  {req['name']}  {req['comparator']} {req['limit']} {req['unit']}")
                if "gateIntervals" in res:
                    print(f"  {gate} 通过区间", res["gateIntervals"][gate])
                print(f"  去掉 {gate} 后满足冲突组其余门禁的示例", res["conflict"]["witnessWithoutGate"][gate])
        else:
            print("已用完计算预算，尚未找到可行解，不能判定无解。")
        if "feasibleIntervals" in res:
            print("全部门禁同时通过的整数区间", res["feasibleIntervals"])
    return 0


def _cmd_sweep(args: argparse.Namespace) -> int:
    from causal_ssot.query import sweep

    _, prop = _load_cfg_and_prop(args)
    res = sweep(prop, args.lever, target=args.target, values=args.values, points=args.points)
    if args.json:
        _print_json(res)
        return 0
    print(f"=== 容差边界扫描: {res['lever']['title']} ({res['lever']['id']}) ===")
    print(f"  {res['summary']}")
    for b in res["boundaries"]:
        print(f"  [边界] {b['message']}")
    for pr in res["probes"]:
        print(f"  [探测] {pr['display']}: {pr['verdict']}")
        for nf in pr["newlyFailing"]:
            print(f"     - {nf['gateName']} = {nf['value']}（要求 {nf['requirement']}）")
            for c in nf["compensations"]:
                print(f"       补偿方案: {c['label']} | 全门禁通过={c['allGatesPassed']}")
            if nf.get("note"):
                print(f"       （{nf['note']}）")
    return 0


def _cmd_serve(args: argparse.Namespace) -> int:
    cfg, prop = _load_cfg_and_prop(args)
    from causal_ssot.server import serve_workbench

    html_path = Path(args.html).resolve() if args.html else cfg.html_output
    serve_workbench(
        prop,
        host=args.host,
        port=args.port,
        html_path=html_path,
        open_browser=args.open,
    )
    return 0


def _add_global_flags(parser: argparse.ArgumentParser, *, suppress_defaults: bool) -> None:
    if suppress_defaults:
        parser.add_argument("--project", default=argparse.SUPPRESS, help="项目目录或 .causal-ssot.json 路径")
        parser.add_argument("--model", default=argparse.SUPPRESS, help="模型引用 (path.py[:factory] / causal_model.json)")
        parser.add_argument("--db", default=argparse.SUPPRESS, help="覆盖 SQLite 事实库路径")
        parser.add_argument("--as-of", dest="as_of", default=argparse.SUPPRESS, help="覆盖评估日期 YYYY-MM-DD")
        parser.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="以 JSON 格式输出结果")
    else:
        parser.add_argument("--project", default=None, help="项目目录或 .causal-ssot.json 路径")
        parser.add_argument("--model", default=None, help="模型引用 (path.py[:factory] / causal_model.json)")
        parser.add_argument("--db", default=None, help="覆盖 SQLite 事实库路径")
        parser.add_argument("--as-of", dest="as_of", default=None, help="覆盖评估日期 YYYY-MM-DD")
        parser.add_argument("--json", action="store_true", default=False, help="以 JSON 格式输出结果")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="causal-ssot",
        description="Domain-agnostic Structural Causal Model, reactive SQLite fact SSOT, and issue emitter.",
    )
    parser.add_argument("--version", action="version", version=f"causal-ssot {__version__}")
    _add_global_flags(parser, suppress_defaults=False)

    common_parent = argparse.ArgumentParser(add_help=False)
    _add_global_flags(common_parent, suppress_defaults=True)

    sub = parser.add_subparsers(dest="command", required=True, metavar="COMMAND")

    # 1. init
    p_init = sub.add_parser("init", parents=[common_parent], help="初始化 SQLite 因果事实库（可选生成 starter 模板）")
    p_init.add_argument("--force", action="store_true", help="强制重建 SQLite 数据库（与 --starter 联用时同时覆盖模板）")
    p_init.add_argument("--starter", action="store_true", help="若项目无模型，自动脚手架生成 .causal-ssot.json 与 causal_model.json")
    p_init.add_argument("--sync-docs", action="store_true", help="初始化后同步编译 Markdown 嵌入区块与下游 HTML 状态条")
    p_init.add_argument("--build-html", action="store_true", help="初始化后立即生成交互工作台 HTML")
    p_init.set_defaults(func=_cmd_init)

    # 2. status
    p_status = sub.add_parser("status", parents=[common_parent], help="查看当前因果事实库状态、门禁通过率与活跃问题")
    p_status.set_defaults(func=_cmd_status)

    # 3. simulate
    p_sim = sub.add_parser("simulate", parents=[common_parent], help="严格零落盘预演参数变更的因果级联与附带违规")
    p_sim.add_argument("--set", dest="set_items", action="append", default=[], metavar="KEY=VALUE", help="设置事实值（可多次重复）")
    p_sim.add_argument("--patch-json", default=None, metavar="JSON", help="以 JSON 对象形式传入批量事实变更")
    p_sim.add_argument("--reason", default="", help="本次预演说明")
    p_sim.set_defaults(func=_cmd_simulate)

    # 4. commit
    p_commit = sub.add_parser("commit", parents=[common_parent], help="原子提交事实变更并级联更新快照、问题与下游文档")
    p_commit.add_argument("--set", dest="set_items", action="append", default=[], metavar="KEY=VALUE", help="设置事实值（可多次重复）")
    p_commit.add_argument("--patch-json", default=None, metavar="JSON", help="以 JSON 对象形式传入批量事实变更")
    p_commit.add_argument("--actor", default="engineer", help="提交人标识")
    p_commit.add_argument("--reason", default="更新事实库并触发因果级联传播", help="提交原因与审计说明")
    p_commit.add_argument("--source-ref", default=None, help="事实证据来源引用")
    p_commit.add_argument(
        "--source-kind",
        default=None,
        choices=("user_decision", "spec_doc", "vendor_quote", "physics_identity", "model_assumption"),
        help="升级或覆盖事实来源类型（例如把模型假设升级为 user_decision 或 vendor_quote）",
    )
    p_commit.add_argument("--no-compile", action="store_true", help="跳过 Markdown @embed causal: 自动编译")
    p_commit.add_argument("--no-sync-html", action="store_true", help="跳过下游 HTML @sync causal-bar 刷新")
    p_commit.add_argument("--build-html", action="store_true", help="提交后重新生成交互工作台 HTML")
    p_commit.set_defaults(func=_cmd_commit)

    # 5. ack
    p_ack = sub.add_parser("ack", parents=[common_parent], help="确认活跃问题并记录审计备注（可清除过期人工槽位标记）")
    p_ack.add_argument("issue_id", help="问题 ID（例如 stale_conclusion::slot.xxx）")
    p_ack.add_argument("--note", default="", help="人工复核或确认备注")
    p_ack.add_argument("--actor", default="engineer", help="确认人标识")
    p_ack.set_defaults(func=_cmd_ack)

    # 6. issues
    p_issues = sub.add_parser("issues", parents=[common_parent], help="按严重度/类型/状态筛选因果问题并支持 CI 门禁退出码")
    p_issues.add_argument("--severity", choices=SEVERITY_CHOICES, default=None, help="按严重度筛选")
    p_issues.add_argument("--type", dest="issue_type", choices=ISSUE_TYPE_CHOICES, default=None, help="按问题类型筛选")
    p_issues.add_argument("--status", choices=STATUS_CHOICES, default="active", help="按状态筛选（默认 active）")
    p_issues.add_argument("--fail-on-critical", action="store_true", help="若存在匹配的活跃 critical 问题则返回退出码 2")
    p_issues.add_argument("--fail-on-high", action="store_true", help="若存在匹配的活跃 critical/high 问题则返回退出码 2")
    p_issues.set_defaults(func=_cmd_issues)

    # 7. build-html
    p_html = sub.add_parser("build-html", parents=[common_parent], help="生成单文件离线交互因果工作台 HTML")
    p_html.add_argument("--output", default=None, help="输出 HTML 路径（默认使用 .causal-ssot.json 中的 html_output）")
    p_html.set_defaults(func=_cmd_build_html)

    # 8. check
    p_check = sub.add_parser("check", parents=[common_parent], help="执行模型拓扑、外键完整性、快照新鲜度与问题健康体检")
    p_check.add_argument("--strict", action="store_true", help="存在未处理 critical 问题、过期人工槽位、快照失步、构建漂移、事实绑定异常或禁用词时返回退出码 2")
    p_check.add_argument("--build-only", action="store_true", help="只做构建清单哈希锁漂移检查（不加载模型，1 秒内完成）")
    p_check.set_defaults(func=_cmd_check)

    p_build = sub.add_parser("build", parents=[common_parent], help="按拓扑顺序重建全部下游产物并写入构建清单哈希锁")
    p_build.set_defaults(func=_cmd_build)

    # 9. explain
    p_exp = sub.add_parser("explain", parents=[common_parent], help="按问题获取某个节点/事实/规则的完整因果档案（替代通读模型源码）")
    p_exp.add_argument("query", help="节点 ID、中文关键词、门禁名或事实标签")
    p_exp.add_argument("--factor", dest="factors", action="append", default=[], help="核对该因素是否在本节点上游（建模缺口检测，可重复）")
    p_exp.add_argument("--max-levers", type=int, default=8, help="最多展示的上游参数个数")
    p_exp.set_defaults(func=_cmd_explain)

    # 10. sweep
    p_swp = sub.add_parser("sweep", parents=[common_parent], help="扫描一个输入参数的容差边界：哪个门禁先翻红、安全区间与补偿方案")
    p_swp.add_argument("lever", help="输入参数 ID 或中文关键词")
    p_swp.add_argument("--target", default=None, help="同时追踪的目标节点（可选）")
    p_swp.add_argument("--value", dest="values", action="append", default=[], help="探测值（可重复，如供应商报的公差）")
    p_swp.add_argument("--points", type=int, default=17, help="数值参数的扫描点数")
    p_swp.set_defaults(func=_cmd_sweep)

    p_feas = sub.add_parser("feasibility", parents=[common_parent], help="检查有限干预空间的可行性与冲突门禁")
    p_feas.add_argument("--integers", nargs=3, metavar=("LEVER", "LOW", "HIGH"), help="替代 repair_space，逐个检查闭区间内的整数")
    p_feas.add_argument("--set", dest="set_items", action="append", default=[], help="仅本次固定事实值 KEY=VALUE")
    p_feas.add_argument("--max-evals", type=int, default=2000)
    p_feas.set_defaults(func=_cmd_feasibility)

    # 11. migrate
    p_mig = sub.add_parser("migrate", parents=[common_parent], help="模型新增节点/门禁/事实后无损原地迁移现有 SQLite 事实库")
    p_mig.add_argument("--dry-run", action="store_true", help="仅预演迁移差异，不写入磁盘")
    p_mig.add_argument("--prune-removed", action="store_true", help="同时清理已从模型中移除的旧事实行")
    p_mig.add_argument("--actor", default="engineer", help="执行人标识")
    p_mig.add_argument("--reason", default="模型结构升级并无损迁移事实库", help="审计原因")
    p_mig.add_argument("--no-compile", action="store_true", help="跳过 Markdown @embed causal: 自动编译")
    p_mig.add_argument("--no-sync-html", action="store_true", help="跳过下游 HTML @sync causal-bar 刷新")
    p_mig.add_argument("--build-html", action="store_true", help="迁移后自动重建交互工作台 HTML")
    p_mig.set_defaults(func=_cmd_migrate)

    # 10. verify-ui
    p_vui = sub.add_parser("verify-ui", parents=[common_parent], help="用无头 Playwright 一键执行桌面/移动端双视口与交互验真")
    p_vui.add_argument("--target", default=None, help="HTML 文件路径或 http:// URL（默认验证 .causal-ssot.json 中的 html_output）")
    p_vui.add_argument("--viewport", dest="viewports", action="append", default=[], metavar="WxH", help="自定义视口（可重复，默认 1440x900 与 390x844）")
    p_vui.add_argument("--build-html", action="store_true", help="验真前先重建工作台 HTML")
    p_vui.add_argument("--allow-proxy", action="store_true", help="允许浏览器走系统代理（默认加 --no-proxy-server 防本机卡代理）")
    p_vui.add_argument("--no-interactions", action="store_true", help="仅做渲染与溢出检查，跳过点击交互测试")
    p_vui.add_argument("--allow-cdn", action="store_true", help="允许外部 CDN 链接")
    p_vui.add_argument("--allow-jargon", action="store_true", help="跳过隐晦内部缩写词检出")
    p_vui.add_argument("--glossary", default=None, help="覆盖词表 glossary.json 路径")
    p_vui.add_argument("--expect-text", dest="expect_text", action="append", default=[], help="断言页面可见文本必须包含指定字符串")
    p_vui.add_argument("--expect-gate-fail", dest="expect_gate_fail", action="append", default=[], help="断言指定门禁节点必须亮红灯失败")
    p_vui.add_argument("--expect-gate-pass", dest="expect_gate_pass", action="append", default=[], help="断言指定门禁节点必须亮绿灯通过")
    p_vui.add_argument("--timeout-ms", type=int, default=15000, help="页面加载超时毫秒数（默认 15000）")
    p_vui.set_defaults(func=_cmd_verify_ui)

    # 11. serve
    p_serve = sub.add_parser("serve", parents=[common_parent], help="启动本地回环 HTTP API 与实时因果交互工作台")
    p_serve.add_argument("--host", default="127.0.0.1", help="监听地址（默认 127.0.0.1）")
    p_serve.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765）")
    p_serve.add_argument("--html", default=None, help="工作台 HTML 文件路径")
    p_serve.add_argument("--open", action="store_true", help="启动后自动在默认浏览器打开工作台")
    p_serve.set_defaults(func=_cmd_serve)

    return parser


def main(argv: list[str] | None = None) -> int:
    _ensure_utf8_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except Exception as exc:
        if getattr(args, "json", False):
            _print_json({"ok": False, "error": str(exc), "errorType": type(exc).__name__})
        else:
            print(f"[Causal SSOT ERROR] {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
