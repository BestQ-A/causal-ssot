"""Question-driven causal context retrieval.

Instead of an agent reading model source code to answer "how is X computed / what
affects X / will value V still pass?", these functions return exactly the causal
context relevant to the question:

* `explain(prop, query, factors=...)`  — full causal dossier of one node / fact / rule,
  including upstream levers ranked by local sensitivity, downstream gates, related
  rules / issues / document slots, the equation's source location, and a modeling-gap
  check telling whether user-mentioned factors are actually upstream of the node.
* `sweep(prop, lever, target=..., values=...)` — tolerance boundary scan of one lever:
  which gate flips first and at what value, the safe interval, and compensating
  patches for probe values that break gates.
"""

from __future__ import annotations

import inspect
import math
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from causal_ssot.bindings import equation_inputs
from causal_ssot.propagator import CausalPropagator

_TOKEN_SPLIT = re.compile(r"[\s,，;；/|、]+")
_TOKEN_FIND = re.compile(r"[a-z0-9_.\-]+|[\u4e00-\u9fff]+")
_CJK_RUN = re.compile(r"[\u4e00-\u9fff]{3,}")
_MAX_ALTERNATIVES_PER_LEVER = 6


# --------------------------------------------------------------------------- helpers


def _norm(text: Any) -> str:
    return str(text or "").strip().lower()


def _current_do(prop: CausalPropagator, state: Mapping[str, Any]) -> dict[str, Any]:
    return {
        f["bound_lever_id"]: f["value"]
        for f in state["facts"].values()
        if f.get("bound_lever_id") and f["bound_lever_id"] in prop.model.nodes
    }


def _fmt(prop: CausalPropagator, value: Any, unit: str = "") -> str:
    return prop.spec.format_display(value, unit)


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _failing(eval_res: Mapping[str, Any]) -> set[str]:
    return {gid for gid, g in eval_res["gates"].items() if not g["passed"]}


def _chain(prop: CausalPropagator, src: str, dst: str) -> str:
    if src == dst:
        return prop.model.nodes[src].title if src in prop.model.nodes else src
    paths = prop.model.find_causal_paths(src, dst, max_paths=32)
    return prop.model.format_causal_chain(paths, dst) if paths else ""


def _score_fields(q: str, tokens: Sequence[str], fields: Mapping[str, str], weights: Mapping[str, int]) -> int:
    score = 0
    for name, raw in fields.items():
        val = _norm(raw)
        if not val:
            continue
        w = weights.get(name, 0)
        if val == q:
            score += w * 2
        elif q in val:
            score += w
        elif len(tokens) > 1:
            hit = sum(1 for t in tokens if t in val)
            if hit:
                score += int(w * 0.6 * hit / len(tokens))
    return score


_NODE_WEIGHTS = {"id": 60, "title": 55, "gate": 50, "symbol": 45, "formula": 20, "rationale": 15, "subsystem": 15, "unit": 8, "choices": 25}
_FACT_WEIGHTS = {"id": 60, "label": 55, "category": 10, "unit": 8, "choices": 25}
_RULE_WEIGHTS = {"id": 50, "title": 50, "chain": 15}


def _tokenize(q: str) -> list[str]:
    """Split on separators and on CJK/ASCII script boundaries (e.g. 'ADC位深' -> ['adc', '位深'])."""
    tokens: list[str] = []
    for part in _TOKEN_SPLIT.split(q):
        for t in _TOKEN_FIND.findall(part) or ([part] if part else []):
            if t and t not in tokens:
                tokens.append(t)
    return tokens


def _cjk_bigrams(q: str) -> list[str]:
    grams: list[str] = []
    for run in _CJK_RUN.findall(q):
        for i in range(len(run) - 1):
            g = run[i : i + 2]
            if g not in grams:
                grams.append(g)
    return grams


def resolve_query(prop: CausalPropagator, query: str, *, limit: int = 6) -> list[dict[str, Any]]:
    """Fuzzy-resolve a node id / Chinese keyword / gate name / fact label to ranked model entities."""
    q = _norm(query)
    if not q:
        raise ValueError("query must be a non-empty string (node id, keyword, gate name, or fact label)")
    results = _resolve_with_tokens(prop, q, _tokenize(q))
    if not results:
        grams = _cjk_bigrams(q)
        if len(grams) >= 2:  # e.g. '深谷精度' is not a substring anywhere, but its bigrams are
            results = [r for r in _resolve_with_tokens(prop, q, grams) if r["score"] >= 10]
    return results[:limit]


def _resolve_with_tokens(prop: CausalPropagator, q: str, tokens: Sequence[str]) -> list[dict[str, Any]]:
    spec, model = prop.spec, prop.model
    labels = spec.display_labels
    lever_fact_ids = {nid for nid, n in model.nodes.items() if n.role == "exogenous"}
    results: list[dict[str, Any]] = []

    for nid, n in model.nodes.items():
        fields = {
            "id": nid,
            "title": n.title,
            "symbol": n.symbol,
            "formula": n.formula_desc,
            "subsystem": n.subsystem,
            "unit": n.unit,
            "gate": n.gate.name if n.gate else "",
            "rationale": n.gate.rationale if n.gate else "",
            "choices": " ".join(f"{c} {labels.get(str(c), '')}" for c in n.choices),
        }
        score = _score_fields(q, tokens, fields, _NODE_WEIGHTS)
        if score > 0:
            results.append({"kind": "node", "id": nid, "title": n.gate.name if n.gate else n.title, "role": n.role, "score": score})

    for f in spec.facts:
        if f.fact_id in lever_fact_ids:
            continue
        fields = {
            "id": f.fact_id,
            "label": f.label,
            "category": f.category,
            "unit": f.unit,
            "choices": " ".join(f"{c} {labels.get(str(c), '')}" for c in f.choices),
        }
        score = _score_fields(q, tokens, fields, _FACT_WEIGHTS)
        if score > 0:
            results.append({"kind": "fact", "id": f.fact_id, "title": f.label, "role": "fact", "score": score})

    for rule in (*spec.contradiction_rules, *spec.expiry_rules):
        fields = {"id": rule.rule_id, "title": rule.title, "chain": rule.causal_chain}
        score = _score_fields(q, tokens, fields, _RULE_WEIGHTS)
        if score > 0:
            kind = "contradiction_rule" if rule in spec.contradiction_rules else "expiry_rule"
            results.append({"kind": kind, "id": rule.rule_id, "title": rule.title, "role": "rule", "score": score})

    results.sort(key=lambda r: (-r["score"], r["kind"] != "node", r["id"]))
    return results


def _source_location(prop: CausalPropagator, nid: str) -> dict[str, Any]:
    node = prop.model.nodes[nid]
    if node.role == "exogenous":
        return {"kind": "lever", "note": "外生输入参数（事实库中的可调值），没有方程"}
    if node.expr is not None:
        return {"kind": "expr", "expr": node.expr, "modelFile": prop.spec.source_path}
    eq = node.equation
    if eq is None:
        return {"kind": "external", "note": "由外部引擎计算，未提供方程源码位置"}
    try:
        src_file = inspect.getsourcefile(eq) or ""
        lines, start = inspect.getsourcelines(eq)
        preview = next((ln.strip() for ln in lines if ln.strip()), "")
        return {
            "kind": "python",
            "file": str(Path(src_file).resolve()) if src_file else "",
            "startLine": int(start),
            "endLine": int(start + len(lines) - 1),
            "preview": preview[:160],
        }
    except (OSError, TypeError):
        return {"kind": "python", "note": "无法定位方程源码（可能是动态生成的函数）"}


def _lever_alternatives(prop: CausalPropagator, lever: str, cur: Any) -> list[Any]:
    node = prop.model.nodes[lever]
    repair = next((r.values for r in prop.spec.repair_space if r.lever_id == lever), ())
    pool: list[Any] = [v for v in (*node.choices, *repair) if v != cur]
    if not pool:
        if isinstance(cur, bool):
            pool = [not cur]
        elif _is_number(cur):
            if cur == 0:
                pool = [1] if isinstance(cur, int) else [1.0]
            else:
                lo, hi = cur * 0.8, cur * 1.2
                if node.min_value is not None:
                    lo = max(lo, node.min_value)
                if node.max_value is not None:
                    hi = min(hi, node.max_value)
                pool = [int(round(lo)), int(round(hi))] if isinstance(cur, int) else [round(lo, 6), round(hi, 6)]
                pool = [v for v in pool if v != cur]
    seen: list[Any] = []
    for v in pool:
        if v not in seen:
            seen.append(v)
    return seen[:_MAX_ALTERNATIVES_PER_LEVER]


def _related_rules(prop: CausalPropagator, ident: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for rule in prop.spec.contradiction_rules:
        refs = {rule.trigger_fact, rule.affected_node, *rule.impacted_nodes}
        if ident in refs:
            out.append({"kind": "跨记录冲突规则", "rule_id": rule.rule_id, "title": rule.title, "severity": rule.severity})
    for rule in prop.spec.expiry_rules:
        refs = {rule.trigger_fact, rule.affected_node, rule.cleared_by_fact, rule.pending_fact, rule.deadline_fact, *rule.impacted_nodes}
        if ident in refs:
            out.append({"kind": "时效与证据规则", "rule_id": rule.rule_id, "title": rule.title})
    return out


def _related_issues(state: Mapping[str, Any], ident: str, *, limit: int = 6) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for iss in state["activeIssues"]:
        if (
            iss.get("affected_node_id") == ident
            or iss.get("trigger_fact_id") == ident
            or str(iss.get("issue_id", "")).endswith(f"::{ident}")
        ):
            fixes = iss.get("counterfactual_fixes") or []
            out.append(
                {
                    "issue_id": iss["issue_id"],
                    "severity": iss.get("severity"),
                    "status": iss.get("status"),
                    "title": iss.get("title"),
                    "margin_desc": iss.get("margin_desc"),
                    "topFix": ({
                        key: fixes[0].get(key)
                        for key in ("label", "patch", "all_gates_passed", "remaining_failed_gates")
                    } if fixes else None),
                }
            )
    return out[:limit]


def _related_slots(prop: CausalPropagator, state: Mapping[str, Any], ident: str) -> list[dict[str, Any]]:
    stale = {s["slot_id"]: s for s in state["documentSlots"]}
    out = []
    for sl in prop.spec.document_slots:
        if ident in sl.watched_nodes:
            cur = stale.get(sl.slot_id, {})
            out.append(
                {
                    "slot_id": sl.slot_id,
                    "doc_path": sl.doc_path,
                    "kind": "人工判断保护区" if sl.canonical_kind == "human_guarded" else "自动编译区",
                    "title": sl.title,
                    "stale": bool(cur.get("stale_flag")),
                }
            )
    return out


def _check_factors(prop: CausalPropagator, nid: str, factors: Sequence[str]) -> list[dict[str, Any]]:
    """Modeling-gap check: is each user-mentioned factor actually upstream of `nid`?"""
    model = prop.model
    upstream = equation_inputs(model, nid)
    fact_by_id = {f.fact_id: f for f in prop.spec.facts}
    out: list[dict[str, Any]] = []
    for factor in factors:
        if not str(factor).strip():
            continue
        cands = resolve_query(prop, factor, limit=5)
        node_cands = [c for c in cands if c["kind"] == "node"]
        fact_cands = [c for c in cands if c["kind"] == "fact"]
        modeled = [c for c in node_cands if c["id"] in upstream]
        for candidate in fact_cands:
            lever = fact_by_id[candidate["id"]].bound_lever_id
            if lever in upstream:
                modeled.append({**candidate, "lever": lever})
        modeled.sort(key=lambda c: -c["score"])
        if modeled:
            best = modeled[0]
            out.append(
                {
                    "factor": factor,
                    "status": "modeled",
                    "matched": {"id": best["id"], "title": best["title"]},
                    "chain": _chain(prop, best.get("lever", best["id"]), nid),
                    "message": f"已建模：「{best['title']}」位于本节点上游，会影响计算结果。",
                }
            )
            continue
        linked = [
            c for c in fact_cands
            if c["id"] in fact_by_id and upstream.intersection(fact_by_id[c["id"]].linked_nodes)
        ]
        if linked:
            best = linked[0]
            out.append(
                {
                    "factor": factor,
                    "status": "rule_only",
                    "matched": {"id": best["id"], "title": best["title"]},
                    "message": (
                        f"「{best['title']}」是业务事实，只通过规则/文档关联到本节点，"
                        "不进入本节点的计算方程——数值结果不会随它变化。"
                    ),
                }
            )
            continue
        if node_cands or fact_cands:
            best = (node_cands or fact_cands)[0]
            out.append(
                {
                    "factor": factor,
                    "status": "not_upstream",
                    "matched": {"id": best["id"], "title": best["title"]},
                    "message": (
                        f"模型里有「{best['title']}」，但它不在本节点上游：模型认为它不影响本节点。"
                        "如果你认为它应该影响，这就是建模缺口，需要改模型（加边/加节点）而不是相信当前结论。"
                    ),
                }
            )
            continue
        out.append(
            {
                "factor": factor,
                "status": "not_found",
                "matched": None,
                "message": f"模型中没有与「{factor}」对应的节点或事实：该因素未建模，当前结论没有考虑它。",
            }
        )
    return out


# --------------------------------------------------------------------------- explain


def _explain_node(
    prop: CausalPropagator,
    state: Mapping[str, Any],
    nid: str,
    factors: Sequence[str],
    max_levers: int,
) -> dict[str, Any]:
    model, spec = prop.model, prop.spec
    node = model.nodes[nid]
    current_do = _current_do(prop, state)
    base = model.evaluate(current_do)
    base_fail = _failing(base)
    cur_val = base["values"][nid]
    domain = model.domains[node.domain_id]

    out: dict[str, Any] = {
        "kind": "node",
        "id": nid,
        "definition": {
            "title": node.title,
            "role": {"exogenous": "外生输入参数", "mediator": "中间计算量", "gate": "硬门禁"}.get(node.role, node.role),
            "domain": domain.title,
            "unit": node.unit,
            "formula": node.formula_desc,
        },
        "current": {"value": cur_val, "display": _fmt(prop, cur_val, node.unit)},
        "source": _source_location(prop, nid),
    }

    if node.gate is not None:
        g = base["gates"][nid]
        st = g.get("status_text") or {}
        gate_info: dict[str, Any] = {
            "name": node.gate.name,
            "requirement": st.get("requirement") or f"{node.gate.comparator} {node.gate.limit:g} {node.unit}".strip(),
            "rationale": node.gate.rationale,
            "passed": g["passed"],
            "margin": g["margin"],
            "status_text": st,
            "source_kind": g.get("source_kind", node.gate.source_kind),
            "source_label": g.get("source_label", ""),
            "source_ref": g.get("source_ref", node.gate.source_ref),
            "needs_confirmation": bool(g.get("needs_confirmation")),
        }
        if gate_info["needs_confirmation"]:
            gate_info["confirmation_label"] = g.get("confirmation_label") or "待确认"
        for extra_key in (
            "tier_status",
            "floor_limit",
            "floor_passed",
            "challenge_only",
            "floor_source_kind",
            "floor_source_ref",
        ):
            if extra_key in g and g[extra_key] is not None:
                gate_info[extra_key] = g[extra_key]
        out["gate"] = gate_info

    out["parents"] = [
        {
            "id": p,
            "title": model.nodes[p].title,
            "role": model.nodes[p].role,
            "value": base["values"][p],
            "display": _fmt(prop, base["values"][p], model.nodes[p].unit),
        }
        for p in node.parents
    ]
    out["children"] = [{"id": c, "title": model.nodes[c].title} for c in model._children.get(nid, ())]

    if node.role == "exogenous":
        # Lever: show downstream impact of each alternative value
        impacts = []
        for alt in _lever_alternatives(prop, nid, cur_val):
            res = model.evaluate({**current_do, nid: alt})
            fail = _failing(res)
            impacts.append(
                {
                    "alt": alt,
                    "display": _fmt(prop, alt, node.unit),
                    "newlyFailingGates": [res["gates"][g]["gate_name"] for g in sorted(fail - base_fail)],
                    "newlyPassingGates": [res["gates"][g]["gate_name"] for g in sorted(base_fail - fail)],
                }
            )
        out["alternativeImpact"] = impacts
    else:
        ancestors = model.compute_ancestors(nid)
        levers = [a for a in model.topo_order if a in ancestors and model.nodes[a].role == "exogenous"]
        ranked = []
        for lev in levers:
            lev_cur = current_do.get(lev, model.nodes[lev].default_value)
            best: dict[str, Any] | None = None
            for alt in _lever_alternatives(prop, lev, lev_cur):
                try:
                    res = model.evaluate({**current_do, lev: alt})
                except Exception:  # noqa: BLE001 - invalid alternative for this lever; skip it
                    continue
                after = res["values"][nid]
                delta = (float(after) - float(cur_val)) if (_is_number(after) and _is_number(cur_val)) else (0.0 if after == cur_val else math.inf)
                fail = _failing(res)
                cand = {
                    "lever": lev,
                    "title": model.nodes[lev].title,
                    "current": _fmt(prop, lev_cur, model.nodes[lev].unit),
                    "alt": alt,
                    "altDisplay": _fmt(prop, alt, model.nodes[lev].unit),
                    "after": after,
                    "delta": None if math.isinf(delta) else round(delta, 6),
                    "newlyFailingGates": [res["gates"][g]["gate_name"] for g in sorted(fail - base_fail)],
                    "newlyPassingGates": [res["gates"][g]["gate_name"] for g in sorted(base_fail - fail)],
                    "_mag": abs(delta) if not math.isinf(delta) else 1e18,
                }
                if best is None or cand["_mag"] > best["_mag"]:
                    best = cand
            if best is not None and (best["_mag"] > 0 or best["newlyFailingGates"] or best["newlyPassingGates"]):
                ranked.append(best)
        ranked.sort(key=lambda r: (-r["_mag"], -(len(r["newlyFailingGates"]) + len(r["newlyPassingGates"]))))
        for r in ranked:
            r.pop("_mag", None)
            r["chain"] = _chain(prop, r["lever"], nid)
        out["upstreamLevers"] = {"total": len(levers), "influential": len(ranked), "top": ranked[:max_levers]}

    descendants = model.compute_descendants([nid])
    down_gates = []
    for d in descendants:
        if d == nid or model.nodes[d].gate is None:
            continue
        g = base["gates"][d]
        down_gates.append({"id": d, "name": g["gate_name"], "passed": g["passed"], "margin": g["margin"], "chain": _chain(prop, nid, d)})
    out["downstreamGates"] = down_gates[:10]

    out["relatedRules"] = _related_rules(prop, nid)
    out["relatedIssues"] = _related_issues(state, nid)
    out["documentSlots"] = _related_slots(prop, state, nid)
    if factors:
        out["factorCheck"] = _check_factors(prop, nid, factors)

    hints = []
    gaps = [f for f in out.get("factorCheck", []) if f["status"] in ("not_upstream", "not_found", "rule_only")]
    if gaps:
        hints.append("存在建模缺口嫌疑：先向用户说明「当前结论没有考虑这些因素」，再决定是否改模型；不要直接相信当前门禁颜色。")
    if node.gate is not None and not out["gate"]["passed"]:
        hints.append("门禁未达标：查看 relatedIssues 的反事实修复，或对 upstreamLevers 第一项运行 causal_sweep 找可行区间。")
    if node.gate is not None and out["gate"].get("needs_confirmation"):
        hints.append("该门禁阈值目前标注为模型假设（待确认），引用或定案前请向用户核实正式口径。")
    if node.role == "exogenous":
        hints.append(f"要回答「{node.title} 改到多少还能过」，运行 causal_sweep(lever=\"{nid}\")。")
    src = out["source"]
    if src.get("kind") == "python" and src.get("file"):
        hints.append(f"只有确实需要修改模型时，才读 {src['file']}:{src['startLine']}-{src['endLine']}，不要通读整个文件。")
    out["nextSteps"] = hints
    return out


def _explain_fact(prop: CausalPropagator, state: Mapping[str, Any], fid: str) -> dict[str, Any]:
    fact = state["facts"].get(fid, {})
    spec_fact = next((f for f in prop.spec.facts if f.fact_id == fid), None)
    linked = list(spec_fact.linked_nodes) if spec_fact else []
    lever = fact.get("bound_lever_id")
    return {
        "kind": "fact",
        "id": fid,
        "definition": {
            "label": fact.get("label") or (spec_fact.label if spec_fact else fid),
            "category": fact.get("category"),
            "unit": fact.get("unit"),
            "choices": list(spec_fact.choices) if spec_fact else [],
        },
        "current": {
            "value": fact.get("value"),
            "display": _fmt(prop, fact.get("value"), fact.get("unit", "")),
            "source_kind": fact.get("source_kind", ""),
            "source_ref": fact.get("source_ref"),
            "evidence_date": fact.get("evidence_date"),
            "evidence_tier": fact.get("evidence_tier"),
            "needs_confirmation": bool(fact.get("needs_confirmation")),
            **({"confirmation_label": "待确认"} if fact.get("needs_confirmation") else {}),
        },
        "boundLeverId": lever,
        "causalNote": (
            f"该事实为计算输入 {lever} 提供数值。" if lever else
            "业务事实不直接进入计算方程，而是通过下列规则影响问题判定，并通过关联节点驱动文档过时检测。"
        ),
        "linkedNodes": [{"id": n, "title": prop.model.nodes[n].title} for n in linked if n in prop.model.nodes],
        "relatedRules": _related_rules(prop, fid),
        "relatedIssues": _related_issues(state, fid),
        "documentSlots": _related_slots(prop, state, fid),
        "nextSteps": [f"要预演它变化后的影响，运行 causal_simulate(patch={{\"{fid}\": <新值>}})。"],
    }


def _explain_rule(prop: CausalPropagator, state: Mapping[str, Any], rule_id: str, kind: str) -> dict[str, Any]:
    rules = prop.spec.contradiction_rules if kind == "contradiction_rule" else prop.spec.expiry_rules
    rule = next(r for r in rules if r.rule_id == rule_id)
    prefix = "fact_contradiction::" if kind == "contradiction_rule" else "evidence_expiry::"
    active = next((i for i in state["activeIssues"] if i["issue_id"] == prefix + rule_id), None)
    refs = sorted(
        {
            str(x)
            for x in (
                getattr(rule, "trigger_fact", None),
                getattr(rule, "affected_node", None),
                getattr(rule, "cleared_by_fact", None),
                getattr(rule, "pending_fact", None),
                getattr(rule, "deadline_fact", None),
                *rule.impacted_nodes,
            )
            if x
        }
    )
    return {
        "kind": kind,
        "id": rule_id,
        "definition": {"title": rule.title, "causal_chain": rule.causal_chain, "threshold": rule.threshold_desc},
        "referencedFactsAndNodes": refs,
        "currentlyTriggered": active is not None,
        "activeIssue": (
            {"issue_id": active["issue_id"], "severity": active["severity"], "title": active["title"], "margin_desc": active["margin_desc"]}
            if active
            else None
        ),
    }


def explain(
    prop: CausalPropagator,
    query: str,
    *,
    factors: Sequence[str] = (),
    max_levers: int = 8,
) -> dict[str, Any]:
    """Return the causal dossier most relevant to `query` (node id, keyword, gate name, or fact label)."""
    state = prop.read_state(auto_init=False)
    cands = resolve_query(prop, query, limit=6)
    if not cands:
        return {
            "ok": False,
            "query": query,
            "message": f"模型中没有与「{query}」匹配的节点、事实或规则：该问题可能涉及未建模的因素。",
        }
    primary = cands[0]
    if primary["kind"] == "node":
        body = _explain_node(prop, state, primary["id"], factors, max_levers)
    elif primary["kind"] == "fact":
        body = _explain_fact(prop, state, primary["id"])
    else:
        body = _explain_rule(prop, state, primary["id"], primary["kind"])
    return {
        "ok": True,
        "query": query,
        "modelId": state["modelId"],
        "rev": state["rev"],
        "readOnly": prop.read_only,
        **body,
        "alternatives": [{"kind": c["kind"], "id": c["id"], "title": c["title"]} for c in cands[1:]],
    }


# --------------------------------------------------------------------------- sweep


def _resolve_lever(prop: CausalPropagator, lever: str) -> str:
    model = prop.model
    if lever in model.nodes and model.nodes[lever].role == "exogenous":
        return lever
    for fact in prop.spec.facts:
        if fact.fact_id == lever and fact.bound_lever_id:
            return fact.bound_lever_id
    for c in resolve_query(prop, lever, limit=10):
        if c["kind"] == "node" and model.nodes[c["id"]].role == "exogenous":
            return c["id"]
    raise ValueError(f"「{lever}」不能解析为外生输入参数（lever）；先用 causal_explain 找到正确的参数 ID。")


def _resolve_target(prop: CausalPropagator, target: str | None) -> str | None:
    if not target:
        return None
    if target in prop.model.nodes:
        return target
    for c in resolve_query(prop, target, limit=6):
        if c["kind"] == "node":
            return c["id"]
    raise ValueError(f"「{target}」不能解析为模型节点。")


def _coerce_like(raw: Any, ref: Any) -> Any:
    if isinstance(ref, bool):
        if isinstance(raw, str):
            return raw.strip().lower() in ("true", "1", "yes", "on", "开启", "是")
        return bool(raw)
    if isinstance(ref, int):
        return int(round(float(raw)))
    if isinstance(ref, float):
        return float(raw)
    return raw if isinstance(raw, str) else str(raw)


def sweep(
    prop: CausalPropagator,
    lever: str,
    *,
    target: str | None = None,
    values: Sequence[Any] = (),
    points: int = 17,
    bisect_iters: int = 18,
    max_compensations: int = 2,
) -> dict[str, Any]:
    """Scan one lever across its range and report gate-flip boundaries, safe interval, and probe compensations."""
    model = prop.model
    state = prop.read_state(auto_init=False)
    lever_id = _resolve_lever(prop, lever)
    target_id = _resolve_target(prop, target)
    node = model.nodes[lever_id]
    current_do = _current_do(prop, state)
    cur = current_do.get(lever_id, node.default_value)
    base = model.evaluate(current_do)
    base_fail = _failing(base)
    probes = [_coerce_like(v, cur) for v in values]

    def _eval_at(v: Any) -> dict[str, Any]:
        return model.evaluate({**current_do, lever_id: v})

    def _row(v: Any, res: Mapping[str, Any]) -> dict[str, Any]:
        fail = _failing(res)
        row = {
            "value": v,
            "display": _fmt(prop, v, node.unit),
            "isCurrent": v == cur,
            "newlyFailingGates": [res["gates"][g]["gate_name"] for g in sorted(fail - base_fail)],
            "newlyPassingGates": [res["gates"][g]["gate_name"] for g in sorted(base_fail - fail)],
            "failingCount": len(fail),
        }
        if target_id:
            row["target"] = res["values"][target_id]
        return row

    numeric = _is_number(cur) and not node.choices  # declared choices define a discrete valid domain
    if numeric:
        repair = next((r.values for r in prop.spec.repair_space if r.lever_id == lever_id), ())
        num_repair = [float(x) for x in repair if _is_number(x)]
        if node.min_value is not None and node.max_value is not None:
            lo, hi = float(node.min_value), float(node.max_value)
        elif num_repair:
            lo, hi = min(num_repair + [float(cur)]), max(num_repair + [float(cur)])
        elif cur > 0:
            lo, hi = float(cur) * 0.25, float(cur) * 4.0
        elif cur < 0:
            lo, hi = float(cur) * 4.0, float(cur) * 0.25
        else:
            lo, hi = 0.0, 1.0
        for p in probes:
            lo, hi = min(lo, float(p)), max(hi, float(p))
        n = max(3, int(points))
        grid = {lo + (hi - lo) * i / (n - 1) for i in range(n)} | {float(cur)} | {float(p) for p in probes}
        if isinstance(cur, int):
            grid_vals = sorted({int(round(x)) for x in grid})
        else:
            grid_vals = sorted(round(x, 9) for x in grid)
        scanned = [(v, _eval_at(v)) for v in grid_vals]

        boundaries: list[dict[str, Any]] = []
        for (a, ra), (b, rb) in zip(scanned, scanned[1:]):
            changed = {g for g in ra["gates"] if ra["gates"][g]["passed"] != rb["gates"][g]["passed"]}
            for gid in sorted(changed):
                pass_at_a = ra["gates"][gid]["passed"]
                lo_v, hi_v = a, b
                for _ in range(bisect_iters):
                    if isinstance(cur, int) and hi_v - lo_v <= 1:
                        break
                    mid = (lo_v + hi_v) // 2 if isinstance(cur, int) else (lo_v + hi_v) / 2.0
                    if _eval_at(mid)["gates"][gid]["passed"] == pass_at_a:
                        lo_v = mid
                    else:
                        hi_v = mid
                name = ra["gates"][gid]["gate_name"]
                fails_above = bool(pass_at_a)
                # lo_v keeps gate state of `a`, hi_v keeps state of `b`; pick the last value on the passing side
                if isinstance(cur, int):
                    last_ok = (hi_v - 1) if fails_above else hi_v
                else:
                    last_ok = round(lo_v if fails_above else hi_v, 6)
                threshold = last_ok
                t_disp = _fmt(prop, last_ok, node.unit)
                msg = (
                    f"{node.title} 最多到 {t_disp}，再高「{name}」就违约。"
                    if fails_above
                    else f"{node.title} 至少要 {t_disp}，再低「{name}」就违约。"
                )
                boundaries.append(
                    {
                        "gate": gid,
                        "gateName": name,
                        "threshold": threshold,
                        "thresholdDisplay": t_disp,
                        "failsAbove": fails_above,
                        "gatePassesNow": gid not in base_fail,
                        "message": msg,
                    }
                )

        up = [b["threshold"] for b in boundaries if b["failsAbove"] and b["gatePassesNow"] and b["threshold"] >= cur]
        down = [b["threshold"] for b in boundaries if not b["failsAbove"] and b["gatePassesNow"] and b["threshold"] <= cur]
        safe_lo = max(down) if down else grid_vals[0]
        safe_hi = min(up) if up else grid_vals[-1]
        safe_interval = {
            "low": safe_lo,
            "high": safe_hi,
            "display": f"{_fmt(prop, safe_lo, node.unit)} ~ {_fmt(prop, safe_hi, node.unit)}",
            "scannedRange": f"{_fmt(prop, grid_vals[0], node.unit)} ~ {_fmt(prop, grid_vals[-1], node.unit)}",
            "note": "当前值附近不会让任何「当前通过的门禁」转为违约的区间（仅在扫描范围内；端点即扫描边界时表示未触及边界）",
        }
        rows = [_row(v, r) for v, r in scanned]
    else:
        repair = next((r.values for r in prop.spec.repair_space if r.lever_id == lever_id), ())
        discrete: list[Any] = []
        for v in (cur, *probes, *node.choices, *repair, *([True, False] if isinstance(cur, bool) else [])):
            if v not in discrete:
                discrete.append(v)
        rows = []
        for v in discrete:
            try:
                rows.append(_row(v, _eval_at(v)))
            except Exception as exc:  # noqa: BLE001 - report invalid choice instead of crashing the sweep
                rows.append({"value": v, "display": _fmt(prop, v, node.unit), "error": str(exc)})
        boundaries = []
        safe_vals = [r["value"] for r in rows if not r.get("error") and not r["newlyFailingGates"]]
        safe_interval = {
            "safeValues": safe_vals,
            "display": "、".join(_fmt(prop, v, node.unit) for v in safe_vals),
            "note": "离散参数：不新增门禁违约的取值（仅限已知候选值）",
        }

    probe_results = []
    for p in probes:
        res = _eval_at(p)
        newly = sorted(_failing(res) - base_fail)
        comps = []
        for gid in newly[:3]:
            fixes = model.suggest_fixes_for_gate({**current_do, lever_id: p}, gid, max_fixes=max_compensations + 2)
            fixes = [f for f in fixes if lever_id not in f["patch"]][:max_compensations]
            comps.append(
                {
                    "gate": gid,
                    "gateName": res["gates"][gid]["gate_name"],
                    "value": res["gates"][gid]["value"],
                    "requirement": f"{res['gates'][gid]['comparator']} {res['gates'][gid]['limit']:g}",
                    "compensations": [
                        {"label": f["label"], "patch": f["patch"], "allGatesPassed": f["all_gates_passed"]}
                        for f in fixes
                    ],
                    **({} if fixes else {"note": "在已知修复空间内没有找到「不改动该参数本身」就能补回来的方案"}),
                }
            )
        probe_results.append(
            {
                "value": p,
                "display": _fmt(prop, p, node.unit),
                "verdict": "可以接受（不新增门禁违约）" if not newly else f"不可直接接受：新增 {len(newly)} 项门禁违约",
                "newlyFailing": comps,
                **({"target": res["values"][target_id]} if target_id else {}),
            }
        )

    first_break = (
        min(
            (b for b in boundaries if b["gatePassesNow"]),
            key=lambda b: abs(float(b["threshold"]) - float(cur)),
            default=None,
        )
        if numeric
        else None
    )
    summary_parts = [f"「{node.title}」当前 {_fmt(prop, cur, node.unit)}。"]
    if first_break:
        summary_parts.append(f"离当前值最近的边界：{first_break['message']}")
    if "display" in safe_interval:
        summary_parts.append(f"安全区间：{safe_interval['display']}。")
    for pr in probe_results:
        summary_parts.append(f"探测值 {pr['display']}：{pr['verdict']}。")

    return {
        "ok": True,
        "modelId": state["modelId"],
        "lever": {"id": lever_id, "title": node.title, "unit": node.unit, "current": cur, "currentDisplay": _fmt(prop, cur, node.unit)},
        "target": ({"id": target_id, "title": model.nodes[target_id].title} if target_id else None),
        "summary": "".join(summary_parts),
        "boundaries": boundaries,
        "safeInterval": safe_interval,
        "probes": probe_results,
        "rows": rows[:25],
    }
