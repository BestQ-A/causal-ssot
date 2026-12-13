"""Domain-agnostic reactive SQLite causal propagator, verdict compiler & 5-category issue emitter."""

from __future__ import annotations

from contextlib import closing
import copy
import inspect
import json
from pathlib import Path
import sqlite3
from typing import Any, Callable, Mapping, Sequence

from causal_ssot.bindings import audit_bindings
from causal_ssot.compilers import compile_markdown_causal_embeds, sync_html_causal_bars
from causal_ssot.dag_engine import StructuralCausalModel
from causal_ssot.gate_text import format_gate_status
from causal_ssot.safe_expr import compile_safe_expr
from causal_ssot.spec import (
    ContradictionRule,
    EvalContext,
    ExpiryRule,
    MarginRule,
    ModelSpec,
    RepairOption,
    VerdictBuilder,
)
from causal_ssot.store import (
    SCHEMA_SQL,
    SCHEMA_VERSION,
    coerce_value,
    connect_sqlite,
    ensure_schema_columns,
    infer_value_type,
    now_iso,
    parse_iso_date,
    sha256_obj,
    verify_foreign_keys,
    write_json_atomic,
)

SEVERITY_RANK = {"critical": 0, "high": 1, "medium": 2, "low": 3}
STATUS_RANK = {"open": 0, "acknowledged": 1, "resolved": 2}


def _invoke_rule_predicate(fn: Callable[..., bool], ctx: EvalContext) -> bool:
    """Invoke a contradiction predicate accepting (ctx), (facts, eval_res), or (facts, eval_res, engine)."""
    sig = inspect.signature(fn)
    positional = [
        p
        for p in sig.parameters.values()
        if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    ]
    has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
    if has_varargs or len(positional) >= 3:
        return bool(fn(ctx.facts, ctx.eval_res, ctx.engine))
    if len(positional) == 2:
        return bool(fn(ctx.facts, ctx.eval_res))
    return bool(fn(ctx))


def _default_overall_verdict(ctx: EvalContext) -> dict[str, Any]:
    gates = ctx.gates
    passed = sum(1 for g in gates.values() if g["passed"])
    total = len(gates)
    failed_names = [g["gate_name"] for g in gates.values() if not g["passed"]]
    if total == 0 or passed == total:
        status = "pass"
        status_label = f"全部 {total}/{total} 项硬门禁通过"
        summary = f"当前全部 {total}/{total} 项硬门禁均满足约束，系统处于可执行闭环状态。"
        detail = "所有受监控因果节点均在允许门限范围内。"
    else:
        status = "fail"
        status_label = f"硬门禁未闭环（{passed}/{total}）"
        summary = f"当前 {passed}/{total} 项硬门禁通过，未达标项：{'、'.join(failed_names[:4])}。"
        detail = "请先查看活跃问题与建议的反事实化解补丁，在模拟验证通过后再落库。"
    return {
        "status": status,
        "status_label": status_label,
        "summary": summary,
        "detail": detail,
        "watched_nodes": tuple(gates.keys()),
    }


def _enrich_repair_options(
    model: StructuralCausalModel,
    current_do: Mapping[str, Any],
    options: Sequence[RepairOption],
    affected_node: str | None = None,
) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for opt in options:
        lever_patch = {k: v for k, v in opt.patch.items() if k in model.nodes}
        entry: dict[str, Any] = {
            "label": opt.label,
            "patch": dict(opt.patch),
            "rationale": opt.rationale,
        }
        if lever_patch:
            res = model.evaluate({**current_do, **lever_patch})
            entry["all_gates_passed"] = res["all_gates_passed"]
            entry["remaining_failed_gates"] = [gid for gid, gd in res["gates"].items() if not gd["passed"]]
            if affected_node and affected_node in res["values"]:
                entry["after_value"] = res["values"][affected_node]
        out.append(entry)
    return out


class CausalPropagator:
    """SQLite-backed reactive causal propagator, verdict compiler, and 5-category issue emitter."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        root_dir: Path | str,
        db_path: Path | str | None = None,
        exports_dir: Path | str | None = None,
        docs_dirs: Sequence[Path | str] | None = None,
        workbench_path: Path | str | None = None,
        read_only: bool = False,
        read_only_note: str = "",
    ) -> None:
        self.spec = spec
        self.read_only = bool(read_only)
        self.read_only_note = read_only_note
        # Attached by loader.load_propagator when `.causal-ssot.json` declares them
        self.build_config: Any = None
        self.glossary_path: Path | None = None
        self.model = StructuralCausalModel(spec)
        self.root = Path(root_dir).resolve()

        default_data_dir = self.root / ".causal_ssot"
        self.db_path = (
            Path(db_path).resolve()
            if db_path is not None
            else (default_data_dir / "facts.sqlite")
        )
        self.exports_dir = (
            Path(exports_dir).resolve()
            if exports_dir is not None
            else self.db_path.parent
        )
        self.facts_json_path = self.exports_dir / "causal_facts_state.json"
        self.verdicts_json_path = self.exports_dir / "causal_verdicts.json"
        self.issues_json_path = self.exports_dir / "causal_issues.json"
        self.docs_dirs: tuple[Path, ...] = (
            tuple(Path(d) if Path(d).is_absolute() else (self.root / d) for d in docs_dirs)
            if docs_dirs is not None
            else (self.root / "docs",)
        )
        self.workbench_path: Path | None = (
            Path(workbench_path).resolve() if workbench_path is not None else None
        )

        self._verdict_builders: tuple[VerdictBuilder, ...] = (
            spec.verdict_builders
            if spec.verdict_builders
            else (
                VerdictBuilder(
                    verdict_id="verdict.overall",
                    scope="overall",
                    title="项目因果门禁总览结论",
                    watched_nodes=tuple(
                        nid for nid in self.model.topo_order if self.model.nodes[nid].gate is not None
                    ),
                    builder=_default_overall_verdict,
                ),
            )
        )
        self._fact_link_map: dict[str, tuple[str, ...]] = {
            f.fact_id: tuple(f.linked_nodes) for f in spec.facts
        }
        self._spec_fact_source_kind: dict[str, str] = {
            **{n.node_id: (n.source_kind or "model_assumption") for n in spec.nodes if n.role == "exogenous"},
            **{f.fact_id: f.source_kind for f in spec.facts},
        }

    def _ensure_writable(self, action: str) -> None:
        if self.read_only:
            note = f" {self.read_only_note}" if self.read_only_note else ""
            raise PermissionError(
                f"该项目以只读查询方式接入 causal-ssot（.causal-ssot.json 中 read_only=true），禁止执行「{action}」写入。{note}"
            )

    def _connect(self, *, writable: bool = False) -> sqlite3.Connection:
        conn = connect_sqlite(self.db_path)
        if writable and not self.read_only:
            ensure_schema_columns(conn)
        return conn

    def _load_extra_context(self) -> dict[str, Any]:
        if self.spec.context_loader is None:
            return {}
        loaded = self.spec.context_loader(self.root)
        return dict(loaded) if isinstance(loaded, Mapping) else {}

    def _build_seed_facts(self, as_of_date: str) -> list[dict[str, Any]]:
        now = now_iso()
        rows: list[dict[str, Any]] = []
        source_ref = self.spec.source_path or f"model:{self.spec.model_id}"
        # An explicit fact owns its input. Never seed a second writer under the node ID.
        bound = {f.bound_lever_id for f in self.spec.facts}
        for nid in self.model.topo_order:
            node = self.model.nodes[nid]
            if node.role != "exogenous" or nid in bound:
                continue
            rows.append(
                {
                    "fact_id": nid,
                    "category": f"causal_lever.{node.domain_id}",
                    "label": node.title,
                    "value": node.default_value,
                    "value_type": infer_value_type(node.default_value),
                    "unit": node.unit,
                    "source_ref": node.source_ref or source_ref,
                    "evidence_date": as_of_date,
                    "evidence_tier": "scm_baseline",
                    "bound_lever_id": nid,
                    "updated_at": now,
                    "rev": 1,
                    "source_kind": node.source_kind or "model_assumption",
                }
            )
        for fs in self.spec.facts:
            rows.append(
                {
                    "fact_id": fs.fact_id,
                    "category": fs.category,
                    "label": fs.label,
                    "value": fs.default,
                    "value_type": fs.value_type,
                    "unit": fs.unit,
                    "source_ref": fs.source_ref or source_ref,
                    "evidence_date": fs.evidence_date or as_of_date,
                    "evidence_tier": fs.evidence_tier,
                    "bound_lever_id": fs.bound_lever_id,
                    "updated_at": now,
                    "rev": 1,
                    "source_kind": fs.source_kind,
                }
            )
        for r in rows:
            r["needs_confirmation"] = r["source_kind"] == "model_assumption"
        return rows

    def binding_warnings(self, facts: Mapping[str, Mapping[str, Any]]) -> list[str]:
        """Compare recorded inputs with the actual computational paths in this model."""
        return audit_bindings(self.model, facts)

    def _impacted_docs_for_nodes(self, nodes: set[str]) -> list[dict[str, str]]:
        out: list[dict[str, str]] = []
        seen: set[str] = set()
        for sl in self.spec.document_slots:
            if nodes.intersection(sl.watched_nodes):
                key = f"{sl.slot_id}::{sl.doc_path}"
                if key not in seen:
                    seen.add(key)
                    out.append(
                        {
                            "slot_id": sl.slot_id,
                            "doc_path": sl.doc_path,
                            "slot_kind": sl.canonical_kind,
                            "title": sl.title,
                        }
                    )
        return out

    def _build_verdicts(self, ctx: EvalContext) -> list[dict[str, Any]]:
        now = now_iso()
        out: list[dict[str, Any]] = []
        for vb in self._verdict_builders:
            res = vb.builder(ctx)
            watched = list(res.get("watched_nodes", vb.watched_nodes))
            if "upstream_payload" in res:
                upstream_payload = res["upstream_payload"]
            else:
                upstream_payload = {
                    k: (
                        ctx.values[k]
                        if k in ctx.values
                        else (ctx.facts[k]["value"] if k in ctx.facts else None)
                    )
                    for k in watched
                }
            out.append(
                {
                    "verdict_id": vb.verdict_id,
                    "scope": vb.scope,
                    "title": res.get("title", vb.title),
                    "status": res["status"],
                    "status_label": res["status_label"],
                    "summary": res["summary"],
                    "detail": res.get("detail", ""),
                    "watched_nodes": watched,
                    "upstream_hash": sha256_obj(
                        {
                            "status": res["status"],
                            "summary": res["summary"],
                            "watched": upstream_payload,
                        }
                    ),
                    "updated_at": now,
                }
            )
        return out

    def _detect_issues(
        self,
        ctx: EvalContext,
        *,
        before_eval: Mapping[str, Any] | None = None,
        changed_fact_ids: list[str] | None = None,
        stale_slots: list[dict[str, Any]] | None = None,
    ) -> list[dict[str, Any]]:
        """Execute all 5 deterministic new-problem detectors."""
        issues: list[dict[str, Any]] = []
        now = now_iso()
        changed_fact_ids = list(changed_fact_ids or [])
        changed_levers = [
            ctx.facts[fid]["bound_lever_id"]
            for fid in changed_fact_ids
            if fid in ctx.facts and ctx.facts[fid].get("bound_lever_id")
        ]
        today = parse_iso_date(ctx.as_of_date)
        domain_map = self.model.domains

        # 1. Hard gate violations (PASS -> FAIL collateral violations & active failing gates)
        for gid, g_after in (ctx.gates.items() if self.spec.builtin_gate_issues else ()):
            g_before = before_eval["gates"][gid] if before_eval else None
            is_collateral = bool(g_before and g_before["passed"] and not g_after["passed"])
            node = self.model.nodes[gid]

            if not g_after["passed"]:
                paths: list[list[str]] = []
                for lev in changed_levers:
                    paths.extend(self.model.find_causal_paths(lev, gid))
                if not paths:
                    ancestors = self.model.compute_ancestors(gid)
                    for nid in self.model.topo_order:
                        if nid in ancestors and self.model.nodes[nid].role == "exogenous":
                            p = self.model.find_causal_paths(nid, gid)
                            if p:
                                paths.extend(p)
                                break
                fixes = self.model.suggest_fixes_for_gate(ctx.current_do, gid, max_fixes=3)
                impacted_docs = self._impacted_docs_for_nodes({gid, *changed_levers, *changed_fact_ids})
                wording = g_after.get("status_text") or format_gate_status(g_after)
                tier = wording["tier"]
                if tier == "nogo":
                    sev = "critical" if is_collateral else "high"
                elif tier == "floor_met":
                    sev = "medium"
                else:
                    sev = "low"
                prefix = ("【新引发连带违约】" if is_collateral else "") + wording["title_prefix"]
                issues.append(
                    {
                        "issue_id": f"gate_violation::{gid}",
                        "issue_type": "gate_violation",
                        "severity": sev,
                        "status": "open",
                        "title": f"{prefix}{g_after['gate_name']}",
                        "trigger_fact_id": changed_fact_ids[0] if changed_fact_ids else (changed_levers[0] if changed_levers else gid),
                        "affected_node_id": gid,
                        "domain_title": g_after["domain_title"],
                        "causal_chain": self.model.format_causal_chain(paths, gid),
                        "before_value": self.spec.format_display(g_before["value"], node.unit) if g_before else "初始基线",
                        "after_value": self.spec.format_display(g_after["value"], node.unit),
                        "threshold_desc": wording["requirement"],
                        "margin_desc": f"距挑战目标还差 {abs(float(g_after['margin'])):.4g} {node.unit}".strip() + f"（{wording['badge']}）",
                        "counterfactual_fixes": fixes,
                        "impacted_docs": impacted_docs,
                        "first_detected_at": now,
                        "updated_at": now,
                        "resolved_at": None,
                        "ack_note": "",
                    }
                )
                continue

            # 2. Margin warnings on passing gates
            gate_spec = node.gate
            assert gate_spec is not None
            margin_rule = gate_spec.margin_rule
            if margin_rule is None:
                if gate_spec.comparator == "==":
                    margin_rule = MarginRule(kind="none")
                else:
                    margin_rule = MarginRule(kind="relative", threshold=0.12)

            warn_reason = margin_rule.evaluate(
                float(g_after["value"]),
                float(g_after["limit"]),
                str(g_after["comparator"]),
                float(g_after["margin"]),
            )
            if warn_reason:
                fixes = self.model.suggest_fixes_for_gate(ctx.current_do, gid, max_fixes=3)
                issues.append(
                    {
                        "issue_id": f"margin_warning::{gid}",
                        "issue_type": "margin_warning",
                        "severity": "medium",
                        "status": "open",
                        "title": f"【裕量预警】{g_after['gate_name']}缓冲过窄",
                        "trigger_fact_id": changed_fact_ids[0] if changed_fact_ids else gid,
                        "affected_node_id": gid,
                        "domain_title": g_after["domain_title"],
                        "causal_chain": f"{node.title}（当前通过但临近门限红线）",
                        "before_value": self.spec.format_display(g_before["value"], node.unit) if g_before else "初始基线",
                        "after_value": self.spec.format_display(g_after["value"], node.unit),
                        "threshold_desc": (g_after.get("status_text") or format_gate_status(g_after))["requirement"],
                        "margin_desc": warn_reason,
                        "counterfactual_fixes": fixes,
                        "impacted_docs": self._impacted_docs_for_nodes({gid}),
                        "first_detected_at": now,
                        "updated_at": now,
                        "resolved_at": None,
                        "ack_note": "",
                    }
                )

        # 3. Cross-fact contradictions & unhedged pairings
        flat_scope: dict[str, Any] = {
            **{fid: f["value"] for fid, f in ctx.facts.items()},
            **dict(ctx.values),
        }
        for rule in self.spec.contradiction_rules:
            emitted = self._eval_contradiction_rule(rule, ctx, flat_scope, domain_map, now)
            if emitted is not None:
                issues.append(emitted)

        # 4. Evidence expiry & pending approval cutoffs
        for rule in self.spec.expiry_rules:
            emitted = self._eval_expiry_rule(rule, ctx, today, domain_map, now)
            if emitted is not None:
                issues.append(emitted)

        # 3b/4b. Project-supplied custom detectors (e.g. wrapping an existing engine's issue logic)
        existing_ids = {i["issue_id"] for i in issues}
        for detector in self.spec.issue_detectors:
            for raw_iss in detector(ctx) or ():
                norm = self._normalize_external_issue(raw_iss, now)
                if norm["issue_id"] not in existing_ids:
                    existing_ids.add(norm["issue_id"])
                    issues.append(norm)

        # 5. Stale human-guarded document conclusions
        for slot in stale_slots or []:
            issues.append(
                {
                    "issue_id": f"stale_conclusion::{slot['slot_id']}",
                    "issue_type": "stale_conclusion",
                    "severity": "medium",
                    "status": "open",
                    "title": f"【下游结论待复核】{slot['title']}所依赖的上游事实已变更",
                    "trigger_fact_id": changed_fact_ids[0] if changed_fact_ids else slot["slot_id"],
                    "affected_node_id": slot["verdict_id"],
                    "domain_title": "文档与结论一致性防漂移",
                    "causal_chain": slot["stale_reason"],
                    "before_value": f"旧签名 {slot.get('old_hash', '')}",
                    "after_value": f"新签名 {slot.get('new_hash', '')}",
                    "threshold_desc": "人工判断保护区不自动盲改，人工复核一致后确认消除过时标记",
                    "margin_desc": f"波及文档：{slot['doc_path']}",
                    "counterfactual_fixes": [],
                    "impacted_docs": [
                        {
                            "slot_id": slot["slot_id"],
                            "doc_path": slot["doc_path"],
                            "slot_kind": slot["slot_kind"],
                            "title": slot["title"],
                        }
                    ],
                    "first_detected_at": now,
                    "updated_at": now,
                    "resolved_at": None,
                    "ack_note": "",
                }
            )

        issues.sort(key=lambda x: (SEVERITY_RANK.get(x["severity"], 9), x["issue_type"], x["issue_id"]))
        return issues

    def _normalize_external_issue(self, raw: Mapping[str, Any], now: str) -> dict[str, Any]:
        """Normalize a custom-detector issue dict (accepting *_zh keys) into the canonical issue schema."""

        def _dezh(d: Mapping[str, Any]) -> dict[str, Any]:
            out = dict(d)
            for k, v in d.items():
                if k.endswith("_zh"):
                    out.setdefault(k[:-3], v)
            return out

        iss = _dezh(raw)
        if not iss.get("issue_id") or not iss.get("issue_type"):
            raise ValueError(f"Custom issue detector returned an issue without issue_id/issue_type: {raw!r}")
        if "domain_title" not in iss and "domain" in iss:
            iss["domain_title"] = iss["domain"]
        impacted_nodes = set(iss.get("impacted_nodes") or ())
        for k in ("trigger_fact_id", "affected_node_id"):
            if iss.get(k):
                impacted_nodes.add(str(iss[k]))
        fixes = [_dezh(f) for f in (iss.get("counterfactual_fixes") or []) if isinstance(f, Mapping)]
        docs = [_dezh(d) for d in (iss.get("impacted_docs") or []) if isinstance(d, Mapping)]
        return {
            "issue_id": str(iss["issue_id"]),
            "issue_type": str(iss["issue_type"]),
            "severity": str(iss.get("severity") or "medium"),
            "status": str(iss.get("status") or "open"),
            "title": str(iss.get("title") or iss["issue_id"]),
            "trigger_fact_id": iss.get("trigger_fact_id"),
            "affected_node_id": iss.get("affected_node_id"),
            "domain_title": str(iss.get("domain_title") or ""),
            "causal_chain": str(iss.get("causal_chain") or ""),
            "before_value": str(iss.get("before_value") if iss.get("before_value") is not None else ""),
            "after_value": str(iss.get("after_value") if iss.get("after_value") is not None else ""),
            "threshold_desc": str(iss.get("threshold_desc") or ""),
            "margin_desc": str(iss.get("margin_desc") or ""),
            "counterfactual_fixes": fixes,
            "impacted_docs": docs or self._impacted_docs_for_nodes(impacted_nodes),
            "first_detected_at": str(iss.get("first_detected_at") or now),
            "updated_at": now,
            "resolved_at": iss.get("resolved_at"),
            "ack_note": str(iss.get("ack_note") or ""),
        }

    def _eval_contradiction_rule(
        self,
        rule: ContradictionRule,
        ctx: EvalContext,
        flat_scope: Mapping[str, Any],
        domain_map: Mapping[str, Any],
        now: str,
    ) -> dict[str, Any] | None:
        domain_title = domain_map[rule.domain_id].title if rule.domain_id in domain_map else rule.domain_id
        if rule.evaluator is not None:
            raw = rule.evaluator(ctx)
            if not raw:
                return None
            impacted_set = set(raw.get("impacted_nodes", rule.impacted_nodes))
            if raw.get("trigger_fact_id") or rule.trigger_fact:
                impacted_set.add(raw.get("trigger_fact_id") or rule.trigger_fact)
            if raw.get("affected_node_id") or rule.affected_node:
                impacted_set.add(raw.get("affected_node_id") or rule.affected_node)
            return {
                "issue_id": f"fact_contradiction::{rule.rule_id}",
                "issue_type": "fact_contradiction",
                "severity": raw.get("severity", rule.severity),
                "status": "open",
                "title": raw.get("title", f"【跨记录冲突】{rule.title}"),
                "trigger_fact_id": raw.get("trigger_fact_id", rule.trigger_fact),
                "affected_node_id": raw.get("affected_node_id", rule.affected_node),
                "domain_title": raw.get("domain_title", domain_title),
                "causal_chain": raw.get("causal_chain", rule.causal_chain),
                "before_value": str(raw.get("before_value", rule.before_value)),
                "after_value": str(raw.get("after_value", rule.after_value)),
                "threshold_desc": str(raw.get("threshold_desc", rule.threshold_desc)),
                "margin_desc": str(raw.get("margin_desc", rule.margin_desc)),
                "counterfactual_fixes": raw.get(
                    "counterfactual_fixes",
                    _enrich_repair_options(self.model, ctx.current_do, rule.suggested_fixes, rule.affected_node),
                ),
                "impacted_docs": raw.get("impacted_docs", self._impacted_docs_for_nodes(impacted_set)),
                "first_detected_at": now,
                "updated_at": now,
                "resolved_at": None,
                "ack_note": "",
            }

        triggered = False
        if rule.predicate is not None:
            triggered = _invoke_rule_predicate(rule.predicate, ctx)
        elif rule.expr is not None:
            fn = compile_safe_expr(rule.expr)
            triggered = bool(fn(flat_scope))

        if not triggered:
            return None

        impacted_set = set(rule.impacted_nodes)
        if rule.trigger_fact:
            impacted_set.add(rule.trigger_fact)
        if rule.affected_node:
            impacted_set.add(rule.affected_node)
        title = rule.title if rule.title.startswith("【") else f"【跨记录冲突】{rule.title}"
        return {
            "issue_id": f"fact_contradiction::{rule.rule_id}",
            "issue_type": "fact_contradiction",
            "severity": rule.severity,
            "status": "open",
            "title": title,
            "trigger_fact_id": rule.trigger_fact,
            "affected_node_id": rule.affected_node,
            "domain_title": domain_title,
            "causal_chain": rule.causal_chain or rule.title,
            "before_value": rule.before_value or "基线一致状态",
            "after_value": rule.after_value or "存在跨事实逻辑/物理冲突",
            "threshold_desc": rule.threshold_desc or "关联事实之间必须保持物理与决策口径一致",
            "margin_desc": rule.margin_desc or "存在口径互斥，需同步调整关联项",
            "counterfactual_fixes": _enrich_repair_options(
                self.model, ctx.current_do, rule.suggested_fixes, rule.affected_node
            ),
            "impacted_docs": self._impacted_docs_for_nodes(impacted_set),
            "first_detected_at": now,
            "updated_at": now,
            "resolved_at": None,
            "ack_note": "",
        }

    def _eval_expiry_rule(
        self,
        rule: ExpiryRule,
        ctx: EvalContext,
        today: Any,
        domain_map: Mapping[str, Any],
        now: str,
    ) -> dict[str, Any] | None:
        domain_title = domain_map[rule.domain_id].title if rule.domain_id in domain_map else rule.domain_id
        if rule.evaluator is not None:
            raw = rule.evaluator(ctx)
            if not raw:
                return None
            impacted_set = set(raw.get("impacted_nodes", rule.impacted_nodes))
            if raw.get("trigger_fact_id") or rule.trigger_fact:
                impacted_set.add(raw.get("trigger_fact_id") or rule.trigger_fact)
            if raw.get("affected_node_id") or rule.affected_node:
                impacted_set.add(raw.get("affected_node_id") or rule.affected_node)
            return {
                "issue_id": f"evidence_expiry::{rule.rule_id}",
                "issue_type": "evidence_expiry",
                "severity": raw.get("severity", rule.default_severity),
                "status": "open",
                "title": raw.get("title", f"【时效与证据预警】{rule.title}"),
                "trigger_fact_id": raw.get("trigger_fact_id", rule.trigger_fact),
                "affected_node_id": raw.get("affected_node_id", rule.affected_node),
                "domain_title": raw.get("domain_title", domain_title),
                "causal_chain": raw.get("causal_chain", rule.causal_chain),
                "before_value": str(raw.get("before_value", rule.before_value)),
                "after_value": str(raw.get("after_value", "")),
                "threshold_desc": str(raw.get("threshold_desc", rule.threshold_desc)),
                "margin_desc": str(raw.get("margin_desc", rule.margin_desc)),
                "counterfactual_fixes": raw.get(
                    "counterfactual_fixes",
                    _enrich_repair_options(self.model, ctx.current_do, rule.suggested_fixes, rule.affected_node),
                ),
                "impacted_docs": raw.get("impacted_docs", self._impacted_docs_for_nodes(impacted_set)),
                "first_detected_at": now,
                "updated_at": now,
                "resolved_at": None,
                "ack_note": "",
            }

        # Check cleared condition first
        if rule.cleared_by_fact:
            cleared_val = ctx.fact_val(rule.cleared_by_fact)
            if cleared_val in rule.cleared_values:
                return None

        # Check pending_fact filter if present
        if rule.pending_fact and rule.pending_values:
            cur_pending = ctx.fact_val(rule.pending_fact)
            if cur_pending not in rule.pending_values:
                return None

        severity = rule.default_severity
        after_value = ""
        margin_desc = rule.margin_desc
        title = rule.title

        if rule.deadline_fact:
            dl_raw = ctx.fact_val(rule.deadline_fact)
            if not dl_raw:
                return None
            dl_date = parse_iso_date(str(dl_raw))
            days_left = (dl_date - today).days
            if days_left > rule.warn_days:
                return None
            severity = "critical" if days_left <= rule.critical_days else "high"
            if days_left < 0:
                after_value = f"已逾期 {abs(days_left)} 天（截止 {dl_date.isoformat()}）"
                margin_desc = margin_desc or f"已超过截止日 {abs(days_left)} 天"
            else:
                after_value = f"距 {dl_date.isoformat()} 剩 {days_left} 天"
                margin_desc = margin_desc or f"倒计时 {days_left} 个自然日"
            if not title.startswith("【"):
                title = f"【时效到期预警】{title}（剩余 {days_left} 天，截止 {dl_date.isoformat()}）"
        else:
            if not rule.pending_fact:
                return None
            cur_val = ctx.fact_val(rule.pending_fact)
            after_value = f"当前状态：{self.spec.format_display(cur_val)}"
            margin_desc = margin_desc or "待补充书面或实测确认"
            if not title.startswith("【"):
                title = f"【待确认证据】{title}"

        impacted_set = set(rule.impacted_nodes)
        for cand in (rule.trigger_fact, rule.cleared_by_fact, rule.pending_fact, rule.deadline_fact, rule.affected_node):
            if cand:
                impacted_set.add(cand)

        return {
            "issue_id": f"evidence_expiry::{rule.rule_id}",
            "issue_type": "evidence_expiry",
            "severity": severity,
            "status": "open",
            "title": title,
            "trigger_fact_id": rule.trigger_fact or rule.cleared_by_fact or rule.pending_fact or rule.deadline_fact,
            "affected_node_id": rule.affected_node,
            "domain_title": domain_title,
            "causal_chain": rule.causal_chain or title,
            "before_value": rule.before_value or "待闭环",
            "after_value": after_value,
            "threshold_desc": rule.threshold_desc or "在截止日前补齐确认证据并更新事实库",
            "margin_desc": margin_desc,
            "counterfactual_fixes": _enrich_repair_options(
                self.model, ctx.current_do, rule.suggested_fixes, rule.affected_node
            ),
            "impacted_docs": self._impacted_docs_for_nodes(impacted_set),
            "first_detected_at": now,
            "updated_at": now,
            "resolved_at": None,
            "ack_note": "",
        }

    def _build_in_memory_baseline_state(self, as_of_date: str | None = None) -> dict[str, Any]:
        """Construct a baseline state strictly in memory (zero disk writes; used by dry-run simulate)."""
        eff_date = as_of_date or self.spec.effective_as_of_date()
        now = now_iso()
        seed_facts = self._build_seed_facts(eff_date)
        facts_map = {r["fact_id"]: r for r in seed_facts}
        current_do = {r["bound_lever_id"]: r["value"] for r in seed_facts if r["bound_lever_id"]}
        eval_res = self.model.evaluate(current_do)
        extra = self._load_extra_context()
        ctx = EvalContext(
            facts=facts_map,
            eval_res=eval_res,
            current_do=current_do,
            as_of_date=eff_date,
            root_dir=self.root,
            engine=self.model,
            extra=extra,
        )
        verdicts = self._build_verdicts(ctx)
        verdict_by_id = {v["verdict_id"]: v for v in verdicts}
        slots = [
            {
                "slot_id": sl.slot_id,
                "doc_path": sl.doc_path,
                "slot_kind": sl.canonical_kind,
                "verdict_id": sl.verdict_id,
                "title": sl.title,
                "watched_nodes": list(sl.watched_nodes),
                "last_upstream_hash": verdict_by_id[sl.verdict_id]["upstream_hash"],
                "last_synced_at": now,
                "stale_flag": False,
                "stale_reason": "",
            }
            for sl in self.spec.document_slots
        ]
        issues = self._detect_issues(ctx)
        gates = eval_res["gates"]
        passed_gates = sum(1 for g in gates.values() if g["passed"])
        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "modelId": self.spec.model_id,
            "modelTitle": self.spec.title,
            "rev": 1,
            "asOfDate": eff_date,
            "updatedAt": now,
            "summary": {
                "factCount": len(facts_map),
                "nodeCount": len(eval_res["values"]),
                "gateCount": len(gates),
                "gatesPassed": passed_gates,
                "gatesFailed": len(gates) - passed_gates,
                "verdictCount": len(verdicts),
                "openIssueCount": len(issues),
                "activeIssueCount": len(issues),
                "staleDocSlotCount": 0,
                **self._provenance_and_tier_counts(gates, facts_map),
            },
            "facts": facts_map,
            "values": eval_res["values"],
            "gates": gates,
            "verdicts": verdicts,
            "documentSlots": slots,
            "activeIssues": issues,
            "allIssues": issues,
            "recentChanges": [],
        }

    def init_db(
        self,
        *,
        force: bool = False,
        as_of_date: str | None = None,
        compile_embeds: bool = False,
        sync_html_bars: bool = False,
    ) -> dict[str, Any]:
        """Initialize or verify the 7-table SQLite fact store, run initial propagation, and export snapshots."""
        if self.db_path.is_file() and not force:
            return self.read_state()
        self._ensure_writable("init")

        eff_date = as_of_date or self.spec.effective_as_of_date()
        now = now_iso()
        seed_facts = self._build_seed_facts(eff_date)
        facts_map = {r["fact_id"]: r for r in seed_facts}
        current_do = {r["bound_lever_id"]: r["value"] for r in seed_facts if r["bound_lever_id"]}
        eval_res = self.model.evaluate(current_do)
        extra = self._load_extra_context()
        ctx = EvalContext(
            facts=facts_map,
            eval_res=eval_res,
            current_do=current_do,
            as_of_date=eff_date,
            root_dir=self.root,
            engine=self.model,
            extra=extra,
        )
        verdicts = self._build_verdicts(ctx)
        verdict_by_id = {v["verdict_id"]: v for v in verdicts}
        issues = self._detect_issues(ctx)

        if force and self.db_path.is_file():
            self.db_path.unlink()

        with closing(self._connect(writable=True)) as conn:
            conn.executescript(SCHEMA_SQL)
            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("model_id", self.spec.model_id),
                    ("model_title", self.spec.title),
                    ("current_rev", "1"),
                    ("as_of_date", eff_date),
                    ("updated_at", now),
                ],
            )
            for r in seed_facts:
                conn.execute(
                    """
                    INSERT INTO facts(
                        fact_id, category, label, value_json, value_type, unit,
                        source_ref, evidence_date, evidence_tier, bound_lever_id, updated_at, rev, source_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        r["fact_id"],
                        r["category"],
                        r["label"],
                        json.dumps(r["value"], ensure_ascii=False),
                        r["value_type"],
                        r["unit"],
                        r["source_ref"],
                        r["evidence_date"],
                        r["evidence_tier"],
                        r["bound_lever_id"],
                        r["updated_at"],
                        r["rev"],
                        r["source_kind"],
                    ),
                )
            self._write_snapshot_tables(conn, eval_res, verdicts, now)
            for sl in self.spec.document_slots:
                vh = verdict_by_id[sl.verdict_id]["upstream_hash"]
                conn.execute(
                    """
                    INSERT INTO document_slots(
                        slot_id, doc_path, slot_kind, verdict_id, title,
                        watched_nodes_json, last_upstream_hash, last_synced_at, stale_flag, stale_reason
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '')
                    """,
                    (
                        sl.slot_id,
                        sl.doc_path,
                        sl.canonical_kind,
                        sl.verdict_id,
                        sl.title,
                        json.dumps(list(sl.watched_nodes), ensure_ascii=False),
                        vh,
                        now,
                    ),
                )
            for iss in issues:
                self._upsert_issue_row(conn, iss)
            conn.execute(
                """
                INSERT INTO change_log(
                    rev, at, actor, reason, mode, patch_json, flipped_gates_json,
                    newly_opened_issues_json, newly_resolved_issues_json, impacted_nodes_json, impacted_docs_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    1,
                    now,
                    "system-init",
                    f"初始化 {self.spec.title} 因果事实库与活跃问题基线",
                    "init",
                    "{}",
                    "[]",
                    json.dumps([i["issue_id"] for i in issues], ensure_ascii=False),
                    "[]",
                    "[]",
                    "[]",
                ),
            )
            verify_foreign_keys(conn)
            conn.commit()

        state = self.read_state()
        self._export_snapshots(state)
        if compile_embeds:
            self.compile_markdown_embeds(state)
        if sync_html_bars:
            self.sync_downstream_html_bars(state)
        return state

    def _write_snapshot_tables(
        self,
        conn: sqlite3.Connection,
        eval_res: Mapping[str, Any],
        verdicts: list[dict[str, Any]],
        now: str,
    ) -> None:
        conn.execute("DELETE FROM causal_snapshot")
        for nid in self.model.topo_order:
            node = self.model.nodes[nid]
            domain = self.model.domains[node.domain_id]
            g = eval_res["gates"].get(nid)
            conn.execute(
                """
                INSERT INTO causal_snapshot(
                    node_id, domain_id, domain_title, title, role, value_json,
                    is_gate, gate_passed, gate_margin, gate_limit, gate_comparator, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    nid,
                    node.domain_id,
                    domain.title,
                    node.title,
                    node.role,
                    json.dumps(eval_res["values"][nid], ensure_ascii=False),
                    1 if g else 0,
                    (1 if g["passed"] else 0) if g else None,
                    g["margin"] if g else None,
                    g["limit"] if g else None,
                    g["comparator"] if g else None,
                    now,
                ),
            )
        for v in verdicts:
            conn.execute(
                """
                INSERT INTO causal_verdicts(
                    verdict_id, scope, title, status, status_label, summary,
                    detail, watched_nodes_json, upstream_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(verdict_id) DO UPDATE SET
                    status=excluded.status,
                    status_label=excluded.status_label,
                    summary=excluded.summary,
                    detail=excluded.detail,
                    watched_nodes_json=excluded.watched_nodes_json,
                    upstream_hash=excluded.upstream_hash,
                    updated_at=excluded.updated_at
                """,
                (
                    v["verdict_id"],
                    v["scope"],
                    v["title"],
                    v["status"],
                    v["status_label"],
                    v["summary"],
                    v["detail"],
                    json.dumps(v["watched_nodes"], ensure_ascii=False),
                    v["upstream_hash"],
                    v["updated_at"],
                ),
            )

    def _upsert_issue_row(
        self,
        conn: sqlite3.Connection,
        iss: Mapping[str, Any],
        *,
        force_reopen: bool = False,
    ) -> None:
        existing = conn.execute(
            "SELECT status, first_detected_at, ack_note FROM causal_issues WHERE issue_id = ?",
            (iss["issue_id"],),
        ).fetchone()
        first_at = existing["first_detected_at"] if existing else iss["first_detected_at"]
        status = iss["status"]
        ack_note = iss.get("ack_note", "")
        if not force_reopen and existing and existing["status"] == "acknowledged" and status == "open":
            status = "acknowledged"
            ack_note = existing["ack_note"]
        conn.execute(
            """
            INSERT INTO causal_issues(
                issue_id, issue_type, severity, status, title, trigger_fact_id,
                affected_node_id, domain_title, causal_chain, before_value, after_value,
                threshold_desc, margin_desc, counterfactual_fixes_json, impacted_docs_json,
                first_detected_at, updated_at, resolved_at, ack_note
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(issue_id) DO UPDATE SET
                issue_type=excluded.issue_type,
                severity=excluded.severity,
                status=excluded.status,
                title=excluded.title,
                trigger_fact_id=excluded.trigger_fact_id,
                affected_node_id=excluded.affected_node_id,
                domain_title=excluded.domain_title,
                causal_chain=excluded.causal_chain,
                before_value=excluded.before_value,
                after_value=excluded.after_value,
                threshold_desc=excluded.threshold_desc,
                margin_desc=excluded.margin_desc,
                counterfactual_fixes_json=excluded.counterfactual_fixes_json,
                impacted_docs_json=excluded.impacted_docs_json,
                updated_at=excluded.updated_at,
                resolved_at=excluded.resolved_at,
                ack_note=excluded.ack_note
            """,
            (
                iss["issue_id"],
                iss["issue_type"],
                iss["severity"],
                status,
                iss["title"],
                iss.get("trigger_fact_id"),
                iss.get("affected_node_id"),
                iss["domain_title"],
                iss["causal_chain"],
                iss["before_value"],
                iss["after_value"],
                iss["threshold_desc"],
                iss["margin_desc"],
                json.dumps(iss.get("counterfactual_fixes", []), ensure_ascii=False),
                json.dumps(iss.get("impacted_docs", []), ensure_ascii=False),
                first_at,
                iss["updated_at"],
                iss.get("resolved_at"),
                ack_note,
            ),
        )

    def _load_facts_from_conn(self, conn: sqlite3.Connection) -> dict[str, dict[str, Any]]:
        rows = conn.execute("SELECT * FROM facts ORDER BY category, fact_id").fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            fid = r["fact_id"]
            raw_sk = (r["source_kind"] if "source_kind" in r.keys() else "") or ""
            eff_sk = raw_sk or self._spec_fact_source_kind.get(fid, "") or "model_assumption"
            out[fid] = {
                "fact_id": fid,
                "category": r["category"],
                "label": r["label"],
                "value": json.loads(r["value_json"]),
                "value_type": r["value_type"],
                "unit": r["unit"],
                "source_ref": r["source_ref"],
                "evidence_date": r["evidence_date"],
                "evidence_tier": r["evidence_tier"],
                "bound_lever_id": r["bound_lever_id"],
                "updated_at": r["updated_at"],
                "rev": int(r["rev"]),
                "source_kind": eff_sk,
                "needs_confirmation": eff_sk == "model_assumption",
            }
        return out

    def read_state(self, *, auto_init: bool = True) -> dict[str, Any]:
        """Read full state from `facts.sqlite` (auto-initializing if missing unless `auto_init=False`)."""
        if not self.db_path.is_file():
            if auto_init and not self.read_only:
                return self.init_db()
            return self._build_in_memory_baseline_state()

        with closing(self._connect()) as conn:
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
            facts = self._load_facts_from_conn(conn)
            snap_rows = conn.execute("SELECT * FROM causal_snapshot").fetchall()
            values = {r["node_id"]: json.loads(r["value_json"]) for r in snap_rows}
            gates: dict[str, dict[str, Any]] = {}
            for r in snap_rows:
                if r["is_gate"]:
                    node = self.model.nodes[r["node_id"]]
                    gates[r["node_id"]] = {
                        "node_id": r["node_id"],
                        "domain_id": r["domain_id"],
                        "domain_title": r["domain_title"],
                        "gate_name": node.gate.name if node.gate else node.title,
                        "unit": node.unit,
                        "value": json.loads(r["value_json"]),
                        "passed": bool(r["gate_passed"]),
                        "margin": r["gate_margin"],
                        "limit": r["gate_limit"],
                        "comparator": r["gate_comparator"],
                    }
                    if node.gate is not None:
                        self.model._decorate_gate(r["node_id"], gates[r["node_id"]])
            verdicts = [
                {
                    "verdict_id": r["verdict_id"],
                    "scope": r["scope"],
                    "title": r["title"],
                    "status": r["status"],
                    "status_label": r["status_label"],
                    "summary": r["summary"],
                    "detail": r["detail"],
                    "watched_nodes": json.loads(r["watched_nodes_json"]),
                    "upstream_hash": r["upstream_hash"],
                    "updated_at": r["updated_at"],
                }
                for r in conn.execute("SELECT * FROM causal_verdicts ORDER BY verdict_id").fetchall()
            ]
            slots = [
                {
                    "slot_id": r["slot_id"],
                    "doc_path": r["doc_path"],
                    "slot_kind": r["slot_kind"],
                    "verdict_id": r["verdict_id"],
                    "title": r["title"],
                    "watched_nodes": json.loads(r["watched_nodes_json"]),
                    "last_upstream_hash": r["last_upstream_hash"],
                    "last_synced_at": r["last_synced_at"],
                    "stale_flag": bool(r["stale_flag"]),
                    "stale_reason": r["stale_reason"],
                }
                for r in conn.execute("SELECT * FROM document_slots ORDER BY slot_id").fetchall()
            ]
            all_issues = [
                {
                    "issue_id": r["issue_id"],
                    "issue_type": r["issue_type"],
                    "severity": r["severity"],
                    "status": r["status"],
                    "title": r["title"],
                    "trigger_fact_id": r["trigger_fact_id"],
                    "affected_node_id": r["affected_node_id"],
                    "domain_title": r["domain_title"],
                    "causal_chain": r["causal_chain"],
                    "before_value": r["before_value"],
                    "after_value": r["after_value"],
                    "threshold_desc": r["threshold_desc"],
                    "margin_desc": r["margin_desc"],
                    "counterfactual_fixes": json.loads(r["counterfactual_fixes_json"]),
                    "impacted_docs": json.loads(r["impacted_docs_json"]),
                    "first_detected_at": r["first_detected_at"],
                    "updated_at": r["updated_at"],
                    "resolved_at": r["resolved_at"],
                    "ack_note": r["ack_note"],
                }
                for r in conn.execute("SELECT * FROM causal_issues").fetchall()
            ]
            all_issues.sort(
                key=lambda x: (
                    STATUS_RANK.get(x["status"], 9),
                    SEVERITY_RANK.get(x["severity"], 9),
                    x["issue_id"],
                )
            )
            active_issues = [i for i in all_issues if i["status"] in ("open", "acknowledged")]
            open_issues = [i for i in all_issues if i["status"] == "open"]

            changes = [
                {
                    "change_id": int(r["change_id"]),
                    "rev": int(r["rev"]),
                    "at": r["at"],
                    "actor": r["actor"],
                    "reason": r["reason"],
                    "mode": r["mode"],
                    "patch": json.loads(r["patch_json"]),
                    "flipped_gates": json.loads(r["flipped_gates_json"]),
                    "newly_opened_issues": json.loads(r["newly_opened_issues_json"]),
                    "newly_resolved_issues": json.loads(r["newly_resolved_issues_json"]),
                    "impacted_nodes": json.loads(r["impacted_nodes_json"]),
                    "impacted_docs": json.loads(r["impacted_docs_json"]),
                }
                for r in conn.execute("SELECT * FROM change_log ORDER BY change_id DESC LIMIT 20").fetchall()
            ]

        passed_gates = sum(1 for g in gates.values() if g["passed"])
        return {
            "ok": True,
            "schemaVersion": SCHEMA_VERSION,
            "modelId": meta.get("model_id", self.spec.model_id),
            "modelTitle": meta.get("model_title", self.spec.title),
            "rev": int(meta.get("current_rev", "1")),
            "asOfDate": meta.get("as_of_date", self.spec.effective_as_of_date()),
            "updatedAt": meta.get("updated_at", ""),
            "summary": {
                "factCount": len(facts),
                "nodeCount": len(values),
                "gateCount": len(gates),
                "gatesPassed": passed_gates,
                "gatesFailed": len(gates) - passed_gates,
                "verdictCount": len(verdicts),
                "openIssueCount": len(open_issues),
                "activeIssueCount": len(active_issues),
                "staleDocSlotCount": sum(1 for s in slots if s["stale_flag"]),
                **self._provenance_and_tier_counts(gates, facts),
            },
            "facts": facts,
            "values": values,
            "gates": gates,
            "verdicts": verdicts,
            "documentSlots": slots,
            "activeIssues": active_issues,
            "allIssues": all_issues,
            "recentChanges": changes,
        }

    def _prepare_propagation(
        self,
        patch: Mapping[str, Any],
        *,
        as_of_date: str | None = None,
        allow_disk_init: bool = True,
    ) -> dict[str, Any]:
        """Pure in-memory forward propagation, verdict diff, zero-FP stale detection, and issue emission."""
        state = self.read_state(auto_init=allow_disk_init)
        eff_date = as_of_date or state["asOfDate"] or self.spec.effective_as_of_date()
        before_facts = copy.deepcopy(state["facts"])
        after_facts = copy.deepcopy(before_facts)

        unknown = [k for k in patch if k not in after_facts]
        if unknown:
            raise ValueError(f"Unknown fact_id(s): {unknown}")

        # A pre-migration database may contain both the implicit input and an explicit
        # observation. Never let SQLite iteration order decide which value wins.
        owners: dict[str, str] = {}
        for fid, row in before_facts.items():
            lever = row.get("bound_lever_id")
            if lever:
                if lever in owners:
                    raise ValueError(f"Competing stored facts for {lever!r}: {owners[lever]}, {fid}; run migrate")
                owners[lever] = fid
        for fact in self.spec.facts:
            if fact.bound_lever_id and owners.get(fact.bound_lever_id) != fact.fact_id:
                raise ValueError(f"Stored binding for {fact.fact_id!r} is out of date; run migrate")

        changed_facts: list[dict[str, Any]] = []
        for fid, raw_val in patch.items():
            fmeta = after_facts[fid]
            coerced = coerce_value(raw_val, fmeta["value_type"])
            if coerced != fmeta["value"]:
                changed_facts.append(
                    {
                        "fact_id": fid,
                        "label": fmeta["label"],
                        "before": fmeta["value"],
                        "after": coerced,
                        "unit": fmeta["unit"],
                    }
                )
                fmeta["value"] = coerced

        warnings = self.binding_warnings(before_facts)
        before_do = {f["bound_lever_id"]: f["value"] for f in before_facts.values() if f.get("bound_lever_id")}
        after_do = {f["bound_lever_id"]: f["value"] for f in after_facts.values() if f.get("bound_lever_id")}
        cmp_res = self.model.compare_interventions(before_do, after_do)
        before_eval = cmp_res["base"]
        after_eval = cmp_res["target"]

        changed_fids = [c["fact_id"] for c in changed_facts]
        seed_nodes = list(cmp_res["changed_levers"])
        for fid in changed_fids:
            seed_nodes.extend(self._fact_link_map.get(fid, ()))
        descendant_nodes = self.model.compute_descendants(seed_nodes)

        # Strictly track ACTUALLY changed node values (never blind topological descendants!)
        impacted_nodes: list[dict[str, Any]] = []
        for nid in self.model.topo_order:
            bv = before_eval["values"][nid]
            av = after_eval["values"][nid]
            if bv != av:
                node = self.model.nodes[nid]
                impacted_nodes.append(
                    {
                        "node_id": nid,
                        "title": node.title,
                        "domain_title": self.model.domains[node.domain_id].title,
                        "role": node.role,
                        "before": bv,
                        "after": av,
                        "unit": node.unit,
                    }
                )

        extra = self._load_extra_context()
        ctx = EvalContext(
            facts=after_facts,
            eval_res=after_eval,
            current_do=after_do,
            as_of_date=eff_date,
            root_dir=self.root,
            engine=self.model,
            extra=extra,
        )
        before_verdicts = {v["verdict_id"]: v for v in state["verdicts"]}
        after_verdicts_list = self._build_verdicts(ctx)
        after_verdicts = {v["verdict_id"]: v for v in after_verdicts_list}

        verdicts_diff: list[dict[str, Any]] = []
        for vid, av in after_verdicts.items():
            bv = before_verdicts.get(vid)
            if not bv or bv["summary"] != av["summary"] or bv["status"] != av["status"]:
                verdicts_diff.append(
                    {
                        "verdict_id": vid,
                        "title": av["title"],
                        "before_status": bv["status"] if bv else "",
                        "after_status": av["status"],
                        "before_summary": bv["summary"] if bv else "",
                        "after_summary": av["summary"],
                    }
                )

        # Zero-false-positive stale detection: ONLY actually changed facts & nodes!
        changed_set = set(changed_fids) | {n["node_id"] for n in impacted_nodes}
        newly_stale_slots: list[dict[str, Any]] = []
        active_stale_slots: list[dict[str, Any]] = []
        auto_slots_refreshed: list[dict[str, Any]] = []
        existing_slots = {s["slot_id"]: s for s in state["documentSlots"]}

        diff_desc = "；".join(
            f"{c['label']}（{self.spec.format_display(c['before'], c['unit'])} → {self.spec.format_display(c['after'], c['unit'])}）"
            for c in changed_facts[:4]
        )
        for sl in self.spec.document_slots:
            old_slot = existing_slots.get(sl.slot_id)
            old_hash = old_slot["last_upstream_hash"] if old_slot else ""
            before_verdict_hash = (
                before_verdicts[sl.verdict_id]["upstream_hash"]
                if sl.verdict_id in before_verdicts
                else old_hash
            )
            new_hash = after_verdicts[sl.verdict_id]["upstream_hash"]
            touched = bool(changed_set.intersection(sl.watched_nodes)) or (
                bool(before_verdict_hash) and before_verdict_hash != new_hash
            )
            if touched and changed_facts:
                rec = {
                    "slot_id": sl.slot_id,
                    "doc_path": sl.doc_path,
                    "slot_kind": sl.canonical_kind,
                    "verdict_id": sl.verdict_id,
                    "title": sl.title,
                    "old_hash": old_hash,
                    "new_hash": new_hash,
                    "stale_reason": f"上游事实变更：{diff_desc}",
                }
                if sl.canonical_kind == "human_guarded":
                    newly_stale_slots.append(rec)
                    active_stale_slots.append(rec)
                else:
                    auto_slots_refreshed.append(rec)
            elif old_slot and old_slot["stale_flag"] and sl.canonical_kind == "human_guarded":
                # Keep previously unacknowledged stale human-guarded slot active until acked
                active_stale_slots.append(
                    {
                        "slot_id": sl.slot_id,
                        "doc_path": sl.doc_path,
                        "slot_kind": sl.canonical_kind,
                        "verdict_id": sl.verdict_id,
                        "title": sl.title,
                        "old_hash": old_hash,
                        "new_hash": new_hash,
                        "stale_reason": old_slot["stale_reason"] or "待人工复核确认",
                    }
                )

        emitted_issues = self._detect_issues(
            ctx,
            before_eval=before_eval,
            changed_fact_ids=changed_fids,
            stale_slots=active_stale_slots,
        )

        before_open_ids = {i["issue_id"] for i in state["allIssues"] if i["status"] in ("open", "acknowledged")}
        after_open_ids = {i["issue_id"] for i in emitted_issues}
        newly_opened_ids = sorted(after_open_ids - before_open_ids)
        newly_resolved_ids = sorted(before_open_ids - after_open_ids)
        newly_opened_issues = [i for i in emitted_issues if i["issue_id"] in newly_opened_ids]
        newly_resolved_issues = [i for i in state["allIssues"] if i["issue_id"] in newly_resolved_ids]

        return {
            "as_of_date": eff_date,
            "before_rev": state["rev"],
            "binding_warnings": warnings,
            "changed_facts": changed_facts,
            "after_facts": after_facts,
            "before_eval": before_eval,
            "after_eval": after_eval,
            "comparison": cmp_res,
            "descendant_nodes": descendant_nodes,
            "impacted_nodes": impacted_nodes,
            "verdicts": after_verdicts_list,
            "verdicts_diff": verdicts_diff,
            "auto_slots_refreshed": auto_slots_refreshed,
            "stale_slots": newly_stale_slots,
            "active_stale_slots": active_stale_slots,
            "emitted_issues": emitted_issues,
            "newly_opened_issues": newly_opened_issues,
            "newly_resolved_issues": newly_resolved_issues,
        }

    def simulate(
        self,
        patch: Mapping[str, Any],
        *,
        reason: str = "",
        as_of_date: str | None = None,
    ) -> dict[str, Any]:
        """Strict zero-disk-write dry-run of a fact patch."""
        prep = self._prepare_propagation(patch, as_of_date=as_of_date, allow_disk_init=False)
        cmp_res = prep["comparison"]
        return {
            "ok": True,
            "mode": "simulate",
            "bindingWarnings": prep["binding_warnings"],
            "modelId": self.spec.model_id,
            "reason": reason,
            "asOfDate": prep["as_of_date"],
            "baseRev": prep["before_rev"],
            "changedFacts": prep["changed_facts"],
            "impactedNodes": prep["impacted_nodes"],
            "descendantNodeCount": len(prep["descendant_nodes"]),
            "collateralViolations": cmp_res["collateral_violations"],
            "newlyClosedGates": cmp_res["newly_closed_gates"],
            "gateTransitions": cmp_res["gate_transitions"],
            "verdictsDiff": prep["verdicts_diff"],
            "autoSlotsRefreshed": prep["auto_slots_refreshed"],
            "staleDocSlots": prep["stale_slots"],
            "newlyOpenedIssues": prep["newly_opened_issues"],
            "newlyResolvedIssues": prep["newly_resolved_issues"],
            "activeIssues": prep["emitted_issues"],
            "afterValues": prep["after_eval"]["values"],
            "afterGates": prep["after_eval"]["gates"],
            "allGatesPassed": prep["after_eval"]["all_gates_passed"],
        }

    def commit(
        self,
        patch: Mapping[str, Any],
        *,
        actor: str = "engineer",
        reason: str = "更新事实库并触发因果级联传播",
        source_ref: str | None = None,
        source_kind: str | None = None,
        as_of_date: str | None = None,
        compile_embeds: bool = True,
        sync_html_bars: bool = True,
    ) -> dict[str, Any]:
        """Atomically persist fact updates to SQLite, recompute DAG, emit issues, and refresh docs/exports."""
        self._ensure_writable("commit")
        if source_kind is not None:
            from causal_ssot.gate_text import VALID_SOURCE_KINDS  # noqa: PLC0415

            if source_kind not in VALID_SOURCE_KINDS:
                raise ValueError(f"Invalid source_kind={source_kind!r}; expected one of {VALID_SOURCE_KINDS}")
        if not self.db_path.is_file():
            self.init_db(as_of_date=as_of_date)

        prep = self._prepare_propagation(patch, as_of_date=as_of_date, allow_disk_init=True)
        now = now_iso()
        new_rev = prep["before_rev"] + 1
        after_verdicts = {v["verdict_id"]: v for v in prep["verdicts"]}
        emitted_ids = {i["issue_id"] for i in prep["emitted_issues"]}
        stale_by_id = {s["slot_id"]: s for s in prep["stale_slots"]}
        auto_by_id = {s["slot_id"]: s for s in prep["auto_slots_refreshed"]}

        with closing(self._connect(writable=True)) as conn:
            for cf in prep["changed_facts"]:
                fid = cf["fact_id"]
                fmeta = prep["after_facts"][fid]
                conn.execute(
                    """
                    UPDATE facts
                    SET value_json = ?, updated_at = ?, rev = ?,
                        source_ref = COALESCE(?, source_ref),
                        source_kind = COALESCE(?, source_kind),
                        evidence_date = ?
                    WHERE fact_id = ?
                    """,
                    (
                        json.dumps(fmeta["value"], ensure_ascii=False),
                        now,
                        new_rev,
                        source_ref,
                        source_kind,
                        prep["as_of_date"],
                        fid,
                    ),
                )
            self._write_snapshot_tables(conn, prep["after_eval"], prep["verdicts"], now)

            for sl in self.spec.document_slots:
                sid = sl.slot_id
                vh = after_verdicts[sl.verdict_id]["upstream_hash"]
                if sid in stale_by_id:
                    conn.execute(
                        "UPDATE document_slots SET stale_flag = 1, stale_reason = ? WHERE slot_id = ?",
                        (stale_by_id[sid]["stale_reason"], sid),
                    )
                elif sid in auto_by_id:
                    conn.execute(
                        """
                        UPDATE document_slots
                        SET last_upstream_hash = ?, last_synced_at = ?, stale_flag = 0, stale_reason = ''
                        WHERE slot_id = ?
                        """,
                        (vh, now, sid),
                    )

            newly_stale_issue_ids = {f"stale_conclusion::{sid}" for sid in stale_by_id}
            for iss in prep["emitted_issues"]:
                self._upsert_issue_row(
                    conn,
                    iss,
                    force_reopen=(iss["issue_id"] in newly_stale_issue_ids),
                )

            prev_active = conn.execute(
                "SELECT issue_id FROM causal_issues WHERE status IN ('open', 'acknowledged')"
            ).fetchall()
            for r in prev_active:
                if r["issue_id"] not in emitted_ids:
                    conn.execute(
                        "UPDATE causal_issues SET status = 'resolved', resolved_at = ?, updated_at = ? WHERE issue_id = ?",
                        (now, now, r["issue_id"]),
                    )

            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("current_rev", str(new_rev)),
                    ("as_of_date", prep["as_of_date"]),
                    ("updated_at", now),
                ],
            )
            flipped = [
                g["gate_id"]
                for g in prep["comparison"]["gate_transitions"]
                if g["transition"] in ("collateral_violation", "newly_closed")
            ]
            impacted_doc_paths = sorted(
                {s["doc_path"] for s in (prep["stale_slots"] + prep["auto_slots_refreshed"])}
            )
            conn.execute(
                """
                INSERT INTO change_log(
                    rev, at, actor, reason, mode, patch_json, flipped_gates_json,
                    newly_opened_issues_json, newly_resolved_issues_json, impacted_nodes_json, impacted_docs_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rev,
                    now,
                    actor,
                    reason,
                    "commit",
                    json.dumps({c["fact_id"]: c["after"] for c in prep["changed_facts"]}, ensure_ascii=False),
                    json.dumps(flipped, ensure_ascii=False),
                    json.dumps([i["issue_id"] for i in prep["newly_opened_issues"]], ensure_ascii=False),
                    json.dumps([i["issue_id"] for i in prep["newly_resolved_issues"]], ensure_ascii=False),
                    json.dumps([n["node_id"] for n in prep["impacted_nodes"]], ensure_ascii=False),
                    json.dumps(impacted_doc_paths, ensure_ascii=False),
                ),
            )
            verify_foreign_keys(conn)
            conn.commit()

        state = self.read_state()
        self._export_snapshots(state)
        compiled_files = self.compile_markdown_embeds(state) if compile_embeds else []
        synced_html_files = self.sync_downstream_html_bars(state) if sync_html_bars else []

        return {
            "ok": True,
            "mode": "commit",
            "modelId": self.spec.model_id,
            "rev": state["rev"],
            "asOfDate": state["asOfDate"],
            "actor": actor,
            "reason": reason,
            "changedFacts": prep["changed_facts"],
            "impactedNodes": prep["impacted_nodes"],
            "bindingWarnings": prep["binding_warnings"],
            "collateralViolations": prep["comparison"]["collateral_violations"],
            "newlyClosedGates": prep["comparison"]["newly_closed_gates"],
            "verdictsDiff": prep["verdicts_diff"],
            "autoSlotsRefreshed": prep["auto_slots_refreshed"],
            "staleDocSlots": prep["stale_slots"],
            "newlyOpenedIssues": prep["newly_opened_issues"],
            "newlyResolvedIssues": prep["newly_resolved_issues"],
            "activeIssues": state["activeIssues"],
            "compiledEmbedFiles": compiled_files,
            "syncedHtmlFiles": synced_html_files,
            "summary": state["summary"],
        }

    def ack(self, issue_id: str, note: str, *, actor: str = "engineer") -> dict[str, Any]:
        """Acknowledge an active issue with an audit note; clears stale_flag when acking a stale_conclusion."""
        self._ensure_writable("ack")
        self.read_state(auto_init=True)
        now = now_iso()
        with closing(self._connect(writable=True)) as conn:
            row = conn.execute("SELECT issue_id, status FROM causal_issues WHERE issue_id = ?", (issue_id,)).fetchone()
            if row is None:
                raise KeyError(f"Unknown issue_id: {issue_id}")
            audit_note = f"[{actor} @ {now}] {note}".strip()
            if issue_id.startswith("stale_conclusion::"):
                conn.execute(
                    """
                    UPDATE causal_issues
                    SET status = 'resolved', resolved_at = ?, ack_note = ?, updated_at = ?
                    WHERE issue_id = ?
                    """,
                    (now, audit_note, now, issue_id),
                )
                slot_id = issue_id.split("::", 1)[1]
                verdict_row = conn.execute(
                    """
                    SELECT v.upstream_hash FROM document_slots s
                    JOIN causal_verdicts v ON v.verdict_id = s.verdict_id
                    WHERE s.slot_id = ?
                    """,
                    (slot_id,),
                ).fetchone()
                if verdict_row:
                    conn.execute(
                        """
                        UPDATE document_slots
                        SET last_upstream_hash = ?, last_synced_at = ?, stale_flag = 0, stale_reason = ''
                        WHERE slot_id = ?
                        """,
                        (verdict_row["upstream_hash"], now, slot_id),
                    )
            else:
                conn.execute(
                    "UPDATE causal_issues SET status = 'acknowledged', ack_note = ?, updated_at = ? WHERE issue_id = ?",
                    (audit_note, now, issue_id),
                )
            verify_foreign_keys(conn)
            conn.commit()
        state = self.read_state()
        self._export_snapshots(state)
        return {
            "ok": True,
            "mode": "ack",
            "issue_id": issue_id,
            "summary": state["summary"],
            "activeIssues": state["activeIssues"],
        }

    def migrate(
        self,
        *,
        actor: str = "engineer",
        reason: str = "模型结构升级并无损迁移事实库",
        as_of_date: str | None = None,
        prune_removed: bool = False,
        compile_embeds: bool = True,
        sync_html_bars: bool = True,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Losslessly migrate an existing SQLite fact store to an evolved ModelSpec.

        Preserves all committed fact values, revision history (`change_log`),
        `ack_note` audit entries, and `document_slots` review status while adding new
        levers/facts/nodes/gates/slots and recomputing causal snapshots & issues.
        """
        if not dry_run:
            self._ensure_writable("migrate")
        if not self.db_path.is_file():
            if dry_run:
                base = self._build_in_memory_baseline_state(as_of_date=as_of_date)
                return {
                    "ok": True,
                    "mode": "migrate",
                    "dryRun": True,
                    "action": "would_init",
                    "modelId": self.spec.model_id,
                    "baseRev": 0,
                    "newRev": 1,
                    "addedFacts": sorted(base["facts"].keys()),
                    "preservedFacts": [],
                    "removedFacts": [],
                    "addedSlots": [s["slot_id"] for s in base["documentSlots"]],
                    "removedSlots": [],
                    "summary": base["summary"],
                }
            state = self.init_db(
                as_of_date=as_of_date,
                compile_embeds=compile_embeds,
                sync_html_bars=sync_html_bars,
            )
            return {
                "ok": True,
                "mode": "migrate",
                "dryRun": False,
                "action": "initialized",
                "modelId": self.spec.model_id,
                "rev": state["rev"],
                "addedFacts": sorted(state["facts"].keys()),
                "preservedFacts": [],
                "removedFacts": [],
                "addedSlots": [s["slot_id"] for s in state["documentSlots"]],
                "removedSlots": [],
                "summary": state["summary"],
            }

        now = now_iso()
        with closing(self._connect(writable=False)) as conn:
            meta = {r["key"]: r["value"] for r in conn.execute("SELECT key, value FROM meta").fetchall()}
            existing_facts = self._load_facts_from_conn(conn)
            existing_slots = {
                r["slot_id"]: dict(r)
                for r in conn.execute("SELECT * FROM document_slots").fetchall()
            }
            existing_issues = {
                r["issue_id"]: dict(r)
                for r in conn.execute("SELECT * FROM causal_issues").fetchall()
            }
            existing_verdict_ids = {
                r["verdict_id"]
                for r in conn.execute("SELECT verdict_id FROM causal_verdicts").fetchall()
            }

        eff_date = as_of_date or meta.get("as_of_date") or self.spec.effective_as_of_date()
        base_rev = int(meta.get("current_rev", "1"))
        new_rev = base_rev + 1

        seed_facts = self._build_seed_facts(eff_date)
        seed_by_id = {r["fact_id"]: r for r in seed_facts}

        merged_facts: dict[str, dict[str, Any]] = {}
        added_facts: list[str] = []
        preserved_facts: list[str] = []
        removed_facts = sorted(set(existing_facts.keys()) - set(seed_by_id.keys()))

        for fid, seed_row in seed_by_id.items():
            if fid in existing_facts:
                old = existing_facts[fid]
                try:
                    val = coerce_value(old["value"], seed_row["value_type"])
                except ValueError:
                    val = seed_row["value"]
                merged_facts[fid] = {
                    **seed_row,
                    "value": val,
                    "source_ref": old["source_ref"] or seed_row["source_ref"],
                    "source_kind": old["source_kind"] or seed_row["source_kind"],
                    "evidence_date": old["evidence_date"] or seed_row["evidence_date"],
                    "evidence_tier": old["evidence_tier"] or seed_row["evidence_tier"],
                    "updated_at": old["updated_at"],
                    "rev": int(old["rev"]),
                }
                preserved_facts.append(fid)
            else:
                merged_facts[fid] = {**seed_row, "updated_at": now, "rev": new_rev}
                added_facts.append(fid)

        current_do = {
            f["bound_lever_id"]: f["value"]
            for f in merged_facts.values()
            if f.get("bound_lever_id") and f["bound_lever_id"] in self.model.nodes
        }
        after_eval = self.model.evaluate(current_do)
        extra = self._load_extra_context()
        ctx = EvalContext(
            facts=merged_facts,
            eval_res=after_eval,
            current_do=current_do,
            as_of_date=eff_date,
            root_dir=self.root,
            engine=self.model,
            extra=extra,
        )
        verdicts = self._build_verdicts(ctx)
        verdict_by_id = {v["verdict_id"]: v for v in verdicts}

        new_slot_ids = {sl.slot_id for sl in self.spec.document_slots}
        added_slots = sorted(new_slot_ids - set(existing_slots.keys()))
        removed_slots = sorted(set(existing_slots.keys()) - new_slot_ids)
        removed_verdicts = sorted(existing_verdict_ids - set(verdict_by_id.keys()))

        active_stale_slots: list[dict[str, Any]] = []
        for sl in self.spec.document_slots:
            old_sl = existing_slots.get(sl.slot_id)
            if old_sl and bool(old_sl["stale_flag"]) and sl.canonical_kind == "human_guarded":
                active_stale_slots.append(
                    {
                        "slot_id": sl.slot_id,
                        "doc_path": sl.doc_path,
                        "slot_kind": sl.canonical_kind,
                        "verdict_id": sl.verdict_id,
                        "title": sl.title,
                        "old_hash": old_sl["last_upstream_hash"],
                        "new_hash": verdict_by_id[sl.verdict_id]["upstream_hash"],
                        "stale_reason": old_sl["stale_reason"] or "待人工复核确认",
                    }
                )

        emitted_issues = self._detect_issues(ctx, stale_slots=active_stale_slots)
        emitted_ids = {i["issue_id"] for i in emitted_issues}
        before_active_ids = {
            iid for iid, row in existing_issues.items() if row["status"] in ("open", "acknowledged")
        }
        newly_opened_ids = sorted(emitted_ids - before_active_ids)
        newly_resolved_ids = sorted(before_active_ids - emitted_ids)

        if dry_run:
            gates = after_eval["gates"]
            passed = sum(1 for g in gates.values() if g["passed"])
            return {
                "ok": True,
                "mode": "migrate",
                "dryRun": True,
                "action": "would_migrate",
                "modelId": self.spec.model_id,
                "baseRev": base_rev,
                "newRev": new_rev,
                "addedFacts": sorted(added_facts),
                "preservedFacts": sorted(preserved_facts),
                "removedFacts": removed_facts,
                "addedSlots": added_slots,
                "removedSlots": removed_slots,
                "newlyOpenedIssues": [i for i in emitted_issues if i["issue_id"] in newly_opened_ids],
                "newlyResolvedIssueIds": newly_resolved_ids,
                "summary": {
                    "factCount": len(merged_facts),
                    "nodeCount": len(after_eval["values"]),
                    "gateCount": len(gates),
                    "gatesPassed": passed,
                    "gatesFailed": len(gates) - passed,
                    "verdictCount": len(verdicts),
                    "activeIssueCount": len(emitted_issues),
                    "staleDocSlotCount": len(active_stale_slots),
                },
            }

        with closing(self._connect(writable=True)) as conn:
            conn.executescript(SCHEMA_SQL)
            # 1. Upsert migrated & newly added facts (preserving existing live values!)
            for fid, row in merged_facts.items():
                conn.execute(
                    """
                    INSERT INTO facts(
                        fact_id, category, label, value_json, value_type, unit,
                        source_ref, evidence_date, evidence_tier, bound_lever_id, updated_at, rev, source_kind
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(fact_id) DO UPDATE SET
                        source_kind=excluded.source_kind,
                        category=excluded.category,
                        label=excluded.label,
                        value_json=excluded.value_json,
                        value_type=excluded.value_type,
                        unit=excluded.unit,
                        bound_lever_id=excluded.bound_lever_id
                    """,
                    (
                        fid,
                        row["category"],
                        row["label"],
                        json.dumps(row["value"], ensure_ascii=False),
                        row["value_type"],
                        row["unit"],
                        row["source_ref"],
                        row["evidence_date"],
                        row["evidence_tier"],
                        row["bound_lever_id"],
                        row["updated_at"],
                        row["rev"],
                        row["source_kind"],
                    ),
                )
            # Preserve historical values without letting retired rows override a new binding.
            for rfid in removed_facts:
                conn.execute("UPDATE facts SET bound_lever_id = NULL WHERE fact_id = ?", (rfid,))
            if prune_removed:
                for rfid in removed_facts:
                    conn.execute("DELETE FROM facts WHERE fact_id = ?", (rfid,))

            # 2. Refresh causal_snapshot & upsert new/updated causal_verdicts first (FK parent!)
            self._write_snapshot_tables(conn, after_eval, verdicts, now)

            # 3. Reconcile document_slots (preserving stale_flag/last_upstream_hash on existing slots)
            for rsid in removed_slots:
                conn.execute("DELETE FROM document_slots WHERE slot_id = ?", (rsid,))
            for sl in self.spec.document_slots:
                vh = verdict_by_id[sl.verdict_id]["upstream_hash"]
                if sl.slot_id in existing_slots:
                    conn.execute(
                        """
                        UPDATE document_slots
                        SET doc_path = ?, slot_kind = ?, verdict_id = ?, title = ?, watched_nodes_json = ?
                        WHERE slot_id = ?
                        """,
                        (
                            sl.doc_path,
                            sl.canonical_kind,
                            sl.verdict_id,
                            sl.title,
                            json.dumps(list(sl.watched_nodes), ensure_ascii=False),
                            sl.slot_id,
                        ),
                    )
                else:
                    conn.execute(
                        """
                        INSERT INTO document_slots(
                            slot_id, doc_path, slot_kind, verdict_id, title,
                            watched_nodes_json, last_upstream_hash, last_synced_at, stale_flag, stale_reason
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, '')
                        """,
                        (
                            sl.slot_id,
                            sl.doc_path,
                            sl.canonical_kind,
                            sl.verdict_id,
                            sl.title,
                            json.dumps(list(sl.watched_nodes), ensure_ascii=False),
                            vh,
                            now,
                        ),
                    )

            # 4. Safe to delete orphaned verdicts after document_slots no longer reference them
            for rvid in removed_verdicts:
                conn.execute("DELETE FROM causal_verdicts WHERE verdict_id = ?", (rvid,))

            # 5. Reconcile causal_issues (preserving existing ack_note / first_detected_at)
            for iss in emitted_issues:
                self._upsert_issue_row(conn, iss)
            prev_active = conn.execute(
                "SELECT issue_id FROM causal_issues WHERE status IN ('open', 'acknowledged')"
            ).fetchall()
            for r in prev_active:
                if r["issue_id"] not in emitted_ids:
                    conn.execute(
                        "UPDATE causal_issues SET status = 'resolved', resolved_at = ?, updated_at = ? WHERE issue_id = ?",
                        (now, now, r["issue_id"]),
                    )

            conn.executemany(
                "INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)",
                [
                    ("schema_version", SCHEMA_VERSION),
                    ("model_id", self.spec.model_id),
                    ("model_title", self.spec.title),
                    ("current_rev", str(new_rev)),
                    ("as_of_date", eff_date),
                    ("updated_at", now),
                ],
            )
            conn.execute(
                """
                INSERT INTO change_log(
                    rev, at, actor, reason, mode, patch_json, flipped_gates_json,
                    newly_opened_issues_json, newly_resolved_issues_json, impacted_nodes_json, impacted_docs_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    new_rev,
                    now,
                    actor,
                    reason,
                    "migrate",
                    json.dumps(
                        {"addedFacts": sorted(added_facts), "removedFacts": removed_facts},
                        ensure_ascii=False,
                    ),
                    "[]",
                    json.dumps(newly_opened_ids, ensure_ascii=False),
                    json.dumps(newly_resolved_ids, ensure_ascii=False),
                    json.dumps(list(self.model.topo_order), ensure_ascii=False),
                    json.dumps(sorted(sl.doc_path for sl in self.spec.document_slots), ensure_ascii=False),
                ),
            )
            verify_foreign_keys(conn)
            conn.commit()

        state = self.read_state()
        self._export_snapshots(state)
        compiled_files = self.compile_markdown_embeds(state) if compile_embeds else []
        synced_html_files = self.sync_downstream_html_bars(state) if sync_html_bars else []
        return {
            "ok": True,
            "mode": "migrate",
            "dryRun": False,
            "action": "migrated",
            "modelId": self.spec.model_id,
            "baseRev": base_rev,
            "rev": state["rev"],
            "addedFacts": sorted(added_facts),
            "preservedFacts": sorted(preserved_facts),
            "removedFacts": removed_facts,
            "addedSlots": added_slots,
            "removedSlots": removed_slots,
            "newlyOpenedIssues": [i for i in state["activeIssues"] if i["issue_id"] in newly_opened_ids],
            "newlyResolvedIssueIds": newly_resolved_ids,
            "compiledEmbedFiles": compiled_files,
            "syncedHtmlFiles": synced_html_files,
            "summary": state["summary"],
        }

    def compile_markdown_embeds(self, state: Mapping[str, Any] | None = None) -> list[str]:
        st = state or self.read_state()
        return compile_markdown_causal_embeds(self.root, self.docs_dirs, st)

    def sync_downstream_html_bars(self, state: Mapping[str, Any] | None = None) -> list[str]:
        st = state or self.read_state()
        return sync_html_causal_bars(self.root, self.docs_dirs, st, workbench_path=self.workbench_path)

    @staticmethod
    def _provenance_and_tier_counts(
        gates: Mapping[str, Mapping[str, Any]], facts: Mapping[str, Mapping[str, Any]]
    ) -> dict[str, Any]:
        tiers = [g.get("tier_status") for g in gates.values()]
        return {
            "floorGatesPassed": sum(1 for g in gates.values() if g.get("floor_passed", g.get("passed"))),
            "nogoGates": sum(1 for t in tiers if t == "nogo"),
            "floorOnlyGates": sum(1 for t in tiers if t == "floor_met"),
            "challengeUnmetGates": sum(1 for t in tiers if t == "challenge_unmet"),
            "pendingConfirmationGates": sorted(gid for gid, g in gates.items() if g.get("needs_confirmation")),
            "pendingConfirmationFacts": sorted(fid for fid, f in facts.items() if f.get("needs_confirmation")),
        }

    def _export_snapshots(self, state: Mapping[str, Any]) -> None:
        write_json_atomic(
            self.facts_json_path,
            {
                "schemaVersion": state["schemaVersion"],
                "modelId": state["modelId"],
                "modelTitle": state["modelTitle"],
                "rev": state["rev"],
                "asOfDate": state["asOfDate"],
                "updatedAt": state["updatedAt"],
                "summary": state["summary"],
                "facts": state["facts"],
                "gates": state["gates"],
                "documentSlots": state["documentSlots"],
                "recentChanges": state["recentChanges"],
            },
        )
        write_json_atomic(
            self.verdicts_json_path,
            {
                "schemaVersion": state["schemaVersion"],
                "modelId": state["modelId"],
                "rev": state["rev"],
                "asOfDate": state["asOfDate"],
                "updatedAt": state["updatedAt"],
                "verdicts": state["verdicts"],
            },
        )
        write_json_atomic(
            self.issues_json_path,
            {
                "schemaVersion": state["schemaVersion"],
                "modelId": state["modelId"],
                "rev": state["rev"],
                "asOfDate": state["asOfDate"],
                "updatedAt": state["updatedAt"],
                "summary": state["summary"],
                "activeIssues": state["activeIssues"],
                "allIssues": state["allIssues"],
            },
        )
        if getattr(self, "build_config", None) is not None:
            from causal_ssot.build import write_build_info  # noqa: PLC0415

            write_build_info(self, facts_rev=int(state["rev"]))

    # Compatibility aliases matching reference propagator naming
    simulate_fact_patch = simulate
    commit_fact_patch = commit
    ack_issue = ack
