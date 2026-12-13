"""Domain-agnostic Pearlian Structural Causal Model (SCM) engine.

Provides:
  - Strict acyclic DAG validation & topological ordering (Kahn's algorithm)
  - Strict parent-scope isolation during structural equation evaluation
  - Pearl graph-surgery operator `do(X = x)` (supports both exogenous & mediator surgery)
  - Directed causal path enumeration & shortest-path explanation
  - Path-Specific Effect (PSE) mediation decomposition
  - Global Total Causal Effect (TCE) Tornado sensitivity ranking
  - Structural topology audit (high-divergence Forks, high-convergence Colliders, registered Confounders)
  - Generic verified counterfactual repair & feasible-space solver
"""

from __future__ import annotations

from collections import deque
from itertools import product
from types import MappingProxyType
from typing import Any, Callable, Mapping, Sequence

from causal_ssot.safe_expr import expr_to_js
from causal_ssot.spec import EdgeSpec, ModelSpec, NodeSpec, RepairOption


class StructuralCausalModel:
    """Domain-agnostic Pearlian Structural Causal Model compiled from a ModelSpec."""

    def __init__(self, spec: ModelSpec) -> None:
        spec.validate()
        self.spec = spec
        self.domains = spec.domain_map()
        self.nodes: dict[str, NodeSpec] = {n.node_id: n for n in spec.nodes}
        self.edges: tuple[EdgeSpec, ...] = tuple(spec.edges)
        self._equations: dict[str, Callable[[Mapping[str, Any]], Any]] = {}
        for n in spec.nodes:
            eq = n.resolve_equation()
            if eq is not None:
                self._equations[n.node_id] = eq

        self.topo_order: tuple[str, ...] = self._compute_topological_order()
        self._children: dict[str, tuple[str, ...]] = self._build_children_map()
        self._parents: dict[str, tuple[str, ...]] = {nid: n.parents for nid, n in self.nodes.items()}

    def _compute_topological_order(self) -> tuple[str, ...]:
        in_degree = {nid: 0 for nid in self.nodes}
        children: dict[str, list[str]] = {nid: [] for nid in self.nodes}
        for nid, node in self.nodes.items():
            for p in node.parents:
                if p not in self.nodes:
                    raise KeyError(f"Unknown parent {p!r} referenced by {nid!r}")
                in_degree[nid] += 1
                children[p].append(nid)

        queue = deque([nid for nid, deg in in_degree.items() if deg == 0])
        order: list[str] = []
        while queue:
            cur = queue.popleft()
            order.append(cur)
            for ch in children[cur]:
                in_degree[ch] -= 1
                if in_degree[ch] == 0:
                    queue.append(ch)

        if len(order) != len(self.nodes):
            remaining = sorted(set(self.nodes) - set(order))
            raise ValueError(f"Causal graph contains a cycle involving nodes: {remaining}")
        return tuple(order)

    def _build_children_map(self) -> dict[str, tuple[str, ...]]:
        adj: dict[str, list[str]] = {nid: [] for nid in self.nodes}
        for edge in self.edges:
            if edge.child not in adj[edge.parent]:
                adj[edge.parent].append(edge.child)
        return {nid: tuple(chs) for nid, chs in adj.items()}

    def default_exogenous(self) -> dict[str, Any]:
        return {
            nid: self.nodes[nid].default_value
            for nid in self.topo_order
            if self.nodes[nid].role == "exogenous"
        }

    def evaluate(self, do: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Evaluate the SCM under Pearl's graph-surgery operator do(X = x)."""
        interventions = dict(do or {})
        unknown = set(interventions) - set(self.nodes)
        if unknown:
            raise KeyError(f"Unknown node(s) in do() intervention: {sorted(unknown)}")

        if self.spec.external_evaluator is not None:
            return self._evaluate_external(interventions)

        values: dict[str, Any] = {}
        for nid in self.topo_order:
            if nid in interventions:
                values[nid] = interventions[nid]
            else:
                node = self.nodes[nid]
                if node.role == "exogenous":
                    values[nid] = node.default_value
                else:
                    # Strict parent-scope isolation: equations may ONLY read declared parents
                    parent_scope = MappingProxyType({p: values[p] for p in node.parents})
                    values[nid] = self._equations[nid](parent_scope)

        gates: dict[str, dict[str, Any]] = {}
        all_pass = True
        for nid in self.topo_order:
            node = self.nodes[nid]
            if node.gate is not None:
                val = float(values[nid])
                passed = node.gate.check(val)
                all_pass = all_pass and passed
                margin = node.gate.compute_margin(val)
                domain = self.domains[node.domain_id]
                gates[nid] = {
                    "node_id": nid,
                    "symbol": node.symbol or nid,
                    "gate_name": node.gate.name,
                    "rationale": node.gate.rationale,
                    "domain_id": node.domain_id,
                    "domain_title": domain.title,
                    "unit": node.unit,
                    "comparator": node.gate.comparator,
                    "limit": node.gate.limit,
                    "value": val,
                    "passed": passed,
                    "margin": margin,
                }
                self._decorate_gate(nid, gates[nid])

        return {
            "interventions": interventions,
            "values": values,
            "gates": gates,
            "all_gates_passed": all_pass,
            "all_floor_passed": all(g["floor_passed"] for g in gates.values()),
        }

    def _evaluate_external(self, interventions: dict[str, Any]) -> dict[str, Any]:
        """Delegate evaluation to a project's own engine and normalize gate records."""
        raw = self.spec.external_evaluator(dict(interventions))  # type: ignore[misc]
        values = dict(raw.get("values") or {})
        missing = [nid for nid in self.topo_order if nid not in values]
        if missing:
            raise ValueError(f"external_evaluator omitted values for node(s): {missing[:8]}")
        raw_gates = raw.get("gates") or {}
        gates: dict[str, dict[str, Any]] = {}
        all_pass = True
        for nid in self.topo_order:
            node = self.nodes[nid]
            if node.gate is None:
                continue
            g = dict(raw_gates.get(nid) or {})
            if "passed" not in g:
                val = float(values[nid])
                g.update({"value": val, "passed": node.gate.check(val), "margin": node.gate.compute_margin(val)})
            domain = self.domains[node.domain_id]
            g.setdefault("node_id", nid)
            g.setdefault("symbol", node.symbol or nid)
            g["gate_name"] = g.get("gate_name") or g.get("gate_name_zh") or node.gate.name
            g.setdefault("rationale", g.get("rationale_zh") or node.gate.rationale)
            g.setdefault("domain_id", node.domain_id)
            g["domain_title"] = g.get("domain_title") or g.get("domain_zh") or domain.title
            g.setdefault("unit", node.unit)
            g.setdefault("comparator", node.gate.comparator)
            g.setdefault("limit", node.gate.limit)
            g["value"] = float(g.get("value", values[nid]))
            g["passed"] = bool(g["passed"])
            g["margin"] = float(g.get("margin", node.gate.compute_margin(g["value"])))
            all_pass = all_pass and g["passed"]
            self._decorate_gate(nid, g)
            gates[nid] = g
        extra = {k: v for k, v in raw.items() if k not in ("values", "gates", "interventions", "all_gates_passed")}
        return {
            **extra,
            "interventions": interventions,
            "values": values,
            "gates": gates,
            "all_gates_passed": all_pass,
            "all_floor_passed": all(g["floor_passed"] for g in gates.values()),
        }

    def _decorate_gate(self, nid: str, g: dict[str, Any]) -> None:
        """Attach dual-tier status, provenance, pending-confirmation flag and pure-function wording."""
        from causal_ssot.gate_text import PENDING_CONFIRMATION_LABEL, SOURCE_KIND_LABELS, format_gate_status  # noqa: PLC0415

        spec_gate = self.nodes[nid].gate
        assert spec_gate is not None
        val = float(g["value"])
        g["target_limit"] = spec_gate.limit
        g["floor_limit"] = spec_gate.floor_limit
        g["challenge_only"] = spec_gate.challenge_only
        external_tier = g.get("tier_status")
        external_floor_passed = g.get("floor_passed")
        if self.spec.external_evaluator is not None and external_tier in ("target_met", "floor_met", "nogo", "challenge_unmet"):
            tier = (
                "challenge_unmet"
                if (spec_gate.challenge_only and not g["passed"] and external_tier == "floor_met")
                else external_tier
            )
        elif self.spec.external_evaluator is not None and external_floor_passed is not None:
            if g["passed"]:
                tier = "target_met"
            elif spec_gate.challenge_only:
                tier = "challenge_unmet"
            else:
                tier = "floor_met" if bool(external_floor_passed) else "nogo"
        elif g["passed"]:
            tier = "target_met"
        elif spec_gate.floor_limit is not None:
            tier = "floor_met" if spec_gate.check_floor(val) else "nogo"
        else:
            tier = "challenge_unmet" if spec_gate.challenge_only else "nogo"
        g["tier_status"] = tier
        g["floor_passed"] = tier != "nogo"
        g["source_kind"] = spec_gate.source_kind
        g["source_ref"] = spec_gate.source_ref
        g["source_label"] = SOURCE_KIND_LABELS.get(spec_gate.source_kind, spec_gate.source_kind)
        if spec_gate.floor_limit is not None:
            g["floor_source_kind"] = spec_gate.floor_source_kind
            g["floor_source_ref"] = spec_gate.floor_source_ref
        g["needs_confirmation"] = spec_gate.needs_confirmation
        if spec_gate.needs_confirmation:
            g["confirmation_label"] = PENDING_CONFIRMATION_LABEL
        g["status_text"] = format_gate_status(g)

    def compute_descendants(self, start_nodes: Sequence[str]) -> list[str]:
        """Return all DAG nodes reachable from `start_nodes` (inclusive), in topological order."""
        visited: set[str] = set()
        queue: deque[str] = deque()
        for nid in start_nodes:
            if nid in self.nodes and nid not in visited:
                visited.add(nid)
                queue.append(nid)
        while queue:
            cur = queue.popleft()
            for nxt in self._children[cur]:
                if nxt not in visited:
                    visited.add(nxt)
                    queue.append(nxt)
        return [nid for nid in self.topo_order if nid in visited]

    def compute_ancestors(self, target_node: str) -> set[str]:
        """Return all strict upstream ancestor node IDs of `target_node`."""
        if target_node not in self.nodes:
            return set()
        visited: set[str] = set()
        queue: deque[str] = deque(self._parents[target_node])
        while queue:
            cur = queue.popleft()
            if cur in visited:
                continue
            visited.add(cur)
            for p in self._parents[cur]:
                if p not in visited:
                    queue.append(p)
        return visited

    def find_causal_paths(self, source: str, target: str, *, max_paths: int = 128) -> list[list[str]]:
        """Enumerate directed causal paths source -> ... -> target in the DAG."""
        if source not in self.nodes or target not in self.nodes:
            return []
        paths: list[list[str]] = []

        def _dfs(cur: str, path: list[str]) -> None:
            if len(paths) >= max_paths:
                return
            if cur == target:
                paths.append(list(path))
                return
            for nxt in self._children[cur]:
                if nxt in path:
                    continue
                path.append(nxt)
                _dfs(nxt, path)
                path.pop()

        _dfs(source, [source])
        return paths

    def format_causal_chain(self, paths: Sequence[Sequence[str]], fallback_node: str) -> str:
        """Format the shortest causal path into plain readable prose."""
        if not paths:
            node = self.nodes.get(fallback_node)
            return f"{node.title}（{fallback_node}）" if node else fallback_node
        shortest = min(paths, key=len)
        labels = [self.nodes[nid].title if nid in self.nodes else nid for nid in shortest]
        suffix = f"（共 {len(paths)} 条因果路径，展示最短链）" if len(paths) > 1 else ""
        return " → ".join(labels) + suffix

    def decompose_path_effects(
        self,
        source_lever: str,
        target_node: str,
        base_val: Any,
        new_val: Any,
        context_do: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Pearl Path-Specific Effect (PSE) mediation decomposition along each path source -> ... -> target."""
        ctx = dict(context_do or {})
        base_state = self.evaluate({**ctx, source_lever: base_val})["values"]
        new_state = self.evaluate({**ctx, source_lever: new_val})["values"]
        total_delta = round(float(new_state[target_node]) - float(base_state[target_node]), 5)

        paths = self.find_causal_paths(source_lever, target_node)
        path_contributions: list[dict[str, Any]] = []
        for p_nodes in paths:
            active_val = new_val
            for idx in range(1, len(p_nodes)):
                cur_id = p_nodes[idx]
                prev_id = p_nodes[idx - 1]
                if cur_id in ctx and cur_id != source_lever:
                    active_val = ctx[cur_id]
                else:
                    node = self.nodes[cur_id]
                    scope = {par: base_state[par] for par in node.parents}
                    scope[prev_id] = active_val
                    active_val = self._equations[cur_id](MappingProxyType(scope))
            pse = round(float(active_val) - float(base_state[target_node]), 5)
            path_contributions.append(
                {
                    "path": p_nodes,
                    "path_titles": [self.nodes[n].title for n in p_nodes],
                    "path_specific_delta": pse,
                }
            )
        path_contributions.sort(key=lambda item: abs(item["path_specific_delta"]), reverse=True)
        return {
            "source_lever": source_lever,
            "target_node": target_node,
            "base_target_value": base_state[target_node],
            "new_target_value": new_state[target_node],
            "total_causal_effect": total_delta,
            "paths": path_contributions,
        }

    def compare_interventions(
        self,
        base_do: Mapping[str, Any] | None,
        target_do: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Compare do(target) against do(base), surfacing collateral gate violations & causal paths."""
        base_res = self.evaluate(base_do)
        target_res = self.evaluate(target_do)

        changed_levers = [
            k
            for k in self.topo_order
            if (k in (base_do or {}) or k in target_do)
            and base_res["values"][k] != target_res["values"][k]
        ]

        gate_transitions: list[dict[str, Any]] = []
        collateral_violations: list[str] = []
        newly_closed_gates: list[str] = []

        for gid, g_after in target_res["gates"].items():
            g_before = base_res["gates"][gid]
            if g_before["passed"] and not g_after["passed"]:
                status = "collateral_violation"
                collateral_violations.append(gid)
            elif (not g_before["passed"]) and g_after["passed"]:
                status = "newly_closed"
                newly_closed_gates.append(gid)
            elif (not g_before["passed"]) and (not g_after["passed"]):
                status = "still_failing"
            else:
                status = "safe_preserved"

            active_paths: list[list[str]] = []
            for lever in changed_levers:
                active_paths.extend(self.find_causal_paths(lever, gid))

            gate_transitions.append(
                {
                    "gate_id": gid,
                    "gate_name": g_after["gate_name"],
                    "domain_id": g_after["domain_id"],
                    "domain_title": g_after["domain_title"],
                    "unit": g_after["unit"],
                    "before_value": g_before["value"],
                    "after_value": g_after["value"],
                    "delta": round(g_after["value"] - g_before["value"], 4),
                    "limit": g_after["limit"],
                    "comparator": g_after["comparator"],
                    "before_passed": g_before["passed"],
                    "after_passed": g_after["passed"],
                    "transition": status,
                    "causal_paths": active_paths,
                }
            )

        return {
            "changed_levers": changed_levers,
            "base": base_res,
            "target": target_res,
            "gate_transitions": gate_transitions,
            "collateral_violations": collateral_violations,
            "newly_closed_gates": newly_closed_gates,
        }

    def primary_outcome_metrics(self) -> tuple[str, ...]:
        if self.spec.outcome_metrics:
            return tuple(m for m in self.spec.outcome_metrics if m in self.nodes)
        gate_ids = [nid for nid in self.topo_order if self.nodes[nid].gate is not None]
        return tuple(gate_ids[:6])

    def _auto_perturbations(self, ref_values: Mapping[str, Any]) -> list[tuple[str, Any, str]]:
        out: list[tuple[str, Any, str]] = []
        repair_by_lever = {r.lever_id: r.values for r in self.spec.repair_space}
        for nid in self.topo_order:
            node = self.nodes[nid]
            if node.role != "exogenous":
                continue
            cur = ref_values[nid]
            candidates = list(node.choices or repair_by_lever.get(nid, ()))
            alt = next((c for c in candidates if c != cur), None)
            if alt is None and isinstance(cur, bool):
                alt = not cur
            if alt is None and isinstance(cur, (int, float)):
                alt = node.max_value if (node.max_value is not None and node.max_value != cur) else (
                    round(cur * 1.5, 4) if cur != 0 else 1.0
                )
            if alt is not None and alt != cur:
                lbl = f"{self.spec.format_display(cur, node.unit)} → {self.spec.format_display(alt, node.unit)}"
                out.append((nid, alt, lbl))
        return out[:16]

    def compute_tornado_sensitivity(self, reference_do: Mapping[str, Any] | None = None) -> list[dict[str, Any]]:
        """Rank exogenous levers by Total Causal Effect (TCE) across key project outcomes."""
        ref_do = dict(reference_do if reference_do is not None else self.spec.tornado_reference_do)
        base_eval = self.evaluate(ref_do)
        b_vals = base_eval["values"]
        metrics = self.primary_outcome_metrics()

        if self.spec.tornado_perturbations:
            perturbations = [
                (p.lever, p.alt_value, p.label)
                for p in self.spec.tornado_perturbations
                if p.lever in self.nodes
            ]
        else:
            perturbations = self._auto_perturbations(b_vals)

        rows: list[dict[str, Any]] = []
        for lever, alt_val, label in perturbations:
            alt_eval = self.evaluate({**ref_do, lever: alt_val})
            a_vals = alt_eval["values"]
            failed_gates = [g["gate_name"] for g in alt_eval["gates"].values() if not g["passed"]]
            metric_deltas: dict[str, float] = {}
            norm_impact = 0.0
            for m in metrics:
                bv = b_vals.get(m)
                av = a_vals.get(m)
                if isinstance(bv, (int, float)) and isinstance(av, (int, float)) and not isinstance(bv, bool):
                    delta = round(float(av) - float(bv), 4)
                    metric_deltas[m] = delta
                    denom = abs(float(self.nodes[m].gate.limit)) if self.nodes[m].gate and self.nodes[m].gate.limit else max(abs(float(bv)), 1.0)
                    norm_impact += abs(delta) / max(denom, 1e-6)
            rows.append(
                {
                    "lever": lever,
                    "lever_title": self.nodes[lever].title,
                    "domain_id": self.nodes[lever].domain_id,
                    "domain_title": self.domains[self.nodes[lever].domain_id].title,
                    "alt_value": alt_val,
                    "perturbation": label,
                    "metric_deltas": metric_deltas,
                    "normalized_impact": round(norm_impact, 4),
                    "violated_gate_count": len(failed_gates),
                    "violated_gates": failed_gates,
                }
            )
        rows.sort(key=lambda r: (r["violated_gate_count"], r["normalized_impact"]), reverse=True)
        return rows

    def analyze_causal_topology(self) -> dict[str, Any]:
        """Identify High-Divergence Forks, High-Convergence Colliders & Registered Confounders."""
        forks = [
            {
                "node_id": nid,
                "title": self.nodes[nid].title,
                "domain_id": self.nodes[nid].domain_id,
                "domain_title": self.domains[self.nodes[nid].domain_id].title,
                "out_degree": len(chs),
                "children": [self.nodes[c].title for c in chs],
            }
            for nid, chs in self._children.items()
            if len(chs) >= 3
        ]
        forks.sort(key=lambda x: x["out_degree"], reverse=True)

        colliders = [
            {
                "node_id": nid,
                "title": self.nodes[nid].title,
                "domain_id": self.nodes[nid].domain_id,
                "domain_title": self.domains[self.nodes[nid].domain_id].title,
                "in_degree": len(pars),
                "is_gate": self.nodes[nid].gate is not None,
            }
            for nid, pars in self._parents.items()
            if len(pars) >= 4
        ]
        colliders.sort(key=lambda x: x["in_degree"], reverse=True)

        confounders = [
            {
                "title": c.title,
                "motif": c.motif,
                "mechanism": c.mechanism,
            }
            for c in self.spec.confounders
        ]
        return {"forks": forks, "colliders": colliders, "confounders": confounders}

    def suggest_fixes_for_gate(
        self,
        current_do: Mapping[str, Any],
        gate_id: str,
        *,
        max_fixes: int = 3,
        max_search_evals: int = 400,
    ) -> list[dict[str, Any]]:
        """Return 1-3 verified counterfactual repair patches passing `gate_id`."""
        if gate_id not in self.nodes or self.nodes[gate_id].gate is None:
            return []

        fixes: list[dict[str, Any]] = []
        seen_patches: set[str] = set()

        def _patch_key(patch: Mapping[str, Any]) -> str:
            return repr(sorted((k, patch[k]) for k in patch))

        def _try_candidate(label: str, patch: Mapping[str, Any], rationale: str) -> None:
            key = _patch_key(patch)
            if key in seen_patches:
                return
            cand_do = {**current_do, **{k: v for k, v in patch.items() if k in self.nodes}}
            res = self.evaluate(cand_do)
            g = res["gates"][gate_id]
            if g["passed"]:
                seen_patches.add(key)
                other_fails = [gid for gid, gd in res["gates"].items() if not gd["passed"]]
                fixes.append(
                    {
                        "label": label,
                        "patch": dict(patch),
                        "after_value": g["value"],
                        "after_margin": g["margin"],
                        "all_gates_passed": res["all_gates_passed"],
                        "remaining_failed_gates": other_fails,
                        "rationale": rationale,
                    }
                )

        # Stage 1: Evaluate explicit declared repair options first
        node = self.nodes[gate_id]
        explicit_opts: list[RepairOption] = list(node.suggested_fixes) + list(self.spec.gate_repairs.get(gate_id, ()))
        if self.spec.gate_fix_suggester is not None:
            explicit_opts.extend(self.spec.gate_fix_suggester(self, current_do, gate_id) or ())
        for opt in explicit_opts:
            _try_candidate(opt.label, opt.patch, opt.rationale)

        # Stage 2: Automatic bounded counterfactual search over upstream repair_space levers
        if sum(f["all_gates_passed"] for f in fixes) < max_fixes and self.spec.repair_space:
            ancestors = self.compute_ancestors(gate_id) | {gate_id}
            base_vals = self.evaluate(current_do)["values"]
            relevant_ranges = [
                r for r in self.spec.repair_space
                if r.lever_id in self.nodes and r.lever_id in ancestors
            ]
            # Fallback to full repair space if gate is coupled indirectly or few direct ranges
            if not relevant_ranges:
                relevant_ranges = [r for r in self.spec.repair_space if r.lever_id in self.nodes]

            synth_candidates: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
            eval_count = 0

            # 1-lever single interventions
            for r in relevant_ranges:
                cur_val = base_vals[r.lever_id]
                for val in r.values:
                    if val == cur_val:
                        continue
                    eval_count += 1
                    if eval_count > max_search_evals:
                        break
                    patch = {r.lever_id: val}
                    res = self.evaluate({**current_do, **patch})
                    g = res["gates"][gate_id]
                    if g["passed"]:
                        other_fails = [gid for gid, gd in res["gates"].items() if not gd["passed"]]
                        rank = (
                            0 if res["all_gates_passed"] else 1,
                            len(other_fails),
                            1,
                            r.cost_weight,
                            -float(g["margin"]),
                        )
                        synth_candidates.append((rank, patch))

            # 2-lever joint interventions (for compensating side-effects!)
            safe_count = sum(rank[0] == 0 for rank, _ in synth_candidates)
            if safe_count < max_fixes and len(relevant_ranges) >= 2:
                for i in range(len(relevant_ranges)):
                    if eval_count >= max_search_evals:
                        break
                    r1 = relevant_ranges[i]
                    v1_list = [v for v in r1.values if v != base_vals[r1.lever_id]]
                    for j in range(i + 1, len(relevant_ranges)):
                        if eval_count >= max_search_evals:
                            break
                        r2 = relevant_ranges[j]
                        v2_list = [v for v in r2.values if v != base_vals[r2.lever_id]]
                        for v1, v2 in product(v1_list, v2_list):
                            eval_count += 1
                            if eval_count > max_search_evals:
                                break
                            patch = {r1.lever_id: v1, r2.lever_id: v2}
                            res = self.evaluate({**current_do, **patch})
                            g = res["gates"][gate_id]
                            if g["passed"]:
                                other_fails = [gid for gid, gd in res["gates"].items() if not gd["passed"]]
                                rank = (
                                    0 if res["all_gates_passed"] else 1,
                                    len(other_fails),
                                    2,
                                    r1.cost_weight + r2.cost_weight,
                                    -float(g["margin"]),
                                )
                                synth_candidates.append((rank, patch))

            synth_candidates.sort(key=lambda item: item[0])
            for rank, patch in synth_candidates:
                # Once a partial option appears, no later synthesized option can be globally safe.
                if len(fixes) >= max_fixes and (rank[0] != 0 or sum(f["all_gates_passed"] for f in fixes) >= max_fixes):
                    break
                parts = [
                    f"{self.nodes[k].title} → {self.spec.format_display(v, self.nodes[k].unit)}"
                    for k, v in patch.items()
                ]
                label = "反事实调整：" + " + ".join(parts)
                res = self.evaluate({**current_do, **patch})
                g = res["gates"][gate_id]
                rationale = (
                    f"将「{node.gate.name}」收敛至 {self.spec.format_display(g['value'], node.unit)}"
                    f"（门限 {node.gate.comparator} {node.gate.limit:g}），"
                    + ("且全部硬门禁同时通过。" if res["all_gates_passed"] else f"其余仍有 {sum(1 for gd in res['gates'].values() if not gd['passed'])} 项门禁待协同关闭。")
                )
                _try_candidate(label, patch, rationale)

        # Preserve declared preference among equally safe options, then truncate.
        fixes.sort(key=lambda f: (not f["all_gates_passed"], len(f["remaining_failed_gates"])))
        return fixes[:max_fixes]

    def solve_feasible_interventions(
        self,
        base_do: Mapping[str, Any] | None = None,
        *,
        max_results: int = 20,
        max_evals: int = 2000,
    ) -> list[dict[str, Any]]:
        """Search bounded repair_space for interventions passing ALL gates simultaneously."""
        if not self.spec.repair_space:
            return []
        base = dict(base_do or {})
        base_vals = self.evaluate(base)["values"]
        ranges = [r for r in self.spec.repair_space if r.lever_id in self.nodes]
        if not ranges:
            return []

        feasible: list[dict[str, Any]] = []
        evals = 0
        for combo in product(*(r.values for r in ranges)):
            evals += 1
            if evals > max_evals:
                break
            patch = {r.lever_id: val for r, val in zip(ranges, combo)}
            cand_do = {**base, **patch}
            res = self.evaluate(cand_do)
            if res["all_gates_passed"]:
                edits = sum(1 for r, val in zip(ranges, combo) if val != base_vals[r.lever_id])
                weight = sum(r.cost_weight for r, val in zip(ranges, combo) if val != base_vals[r.lever_id])
                feasible.append(
                    {
                        "do": patch,
                        "edit_count": edits,
                        "cost_weight": round(weight, 4),
                        "metrics": {m: res["values"][m] for m in self.primary_outcome_metrics()},
                        "gates": {gid: g["value"] for gid, g in res["gates"].items()},
                    }
                )
        feasible.sort(key=lambda item: (item["edit_count"], item["cost_weight"]))
        return feasible[:max_results]

    def export_schema(self) -> dict[str, Any]:
        """Export domain-agnostic DAG metadata, analytics, and canonical presets for HTML rendering."""
        base_do = self.spec.scenarios[0].do if self.spec.scenarios else {}
        evaluated_scenarios: list[dict[str, Any]] = []
        for sc in self.spec.scenarios:
            cmp_res = self.compare_interventions(base_do, sc.do)
            evaluated_scenarios.append(
                {
                    "id": sc.scenario_id,
                    "title": sc.title,
                    "description": sc.description,
                    "do": dict(sc.do),
                    "comparison": cmp_res,
                }
            )

        nodes_out: list[dict[str, Any]] = []
        all_expr_evaluable = True
        for nid in self.topo_order:
            n = self.nodes[nid]
            js_expr: str | None = None
            if n.role != "exogenous":
                if n.expr is not None:
                    try:
                        js_expr = expr_to_js(n.expr, allowed_names=n.parents)
                    except Exception:
                        all_expr_evaluable = False
                else:
                    all_expr_evaluable = False

            nodes_out.append(
                {
                    "node_id": n.node_id,
                    "symbol": n.symbol or n.node_id,
                    "title": n.title,
                    "unit": n.unit,
                    "role": n.role,
                    "domain_id": n.domain_id,
                    "domain_title": self.domains[n.domain_id].title,
                    "subsystem": n.subsystem,
                    "parents": list(n.parents),
                    "formula_desc": n.formula_desc,
                    "default_value": n.default_value,
                    "js_expr": js_expr,
                    "choices": list(n.choices),
                    "min_value": n.min_value,
                    "max_value": n.max_value,
                    "step": n.step,
                    "gate": (
                        {
                            "comparator": n.gate.comparator,
                            "limit": n.gate.limit,
                            "name": n.gate.name,
                            "rationale": n.gate.rationale,
                            "floor_limit": n.gate.floor_limit,
                            "challenge_only": n.gate.challenge_only,
                            "source_kind": n.gate.source_kind,
                            "source_ref": n.gate.source_ref,
                            "needs_confirmation": n.gate.needs_confirmation,
                        }
                        if n.gate is not None
                        else None
                    ),
                }
            )

        return {
            "model_id": self.spec.model_id,
            "title": self.spec.title,
            "description": self.spec.description,
            "client_expr_eval_supported": all_expr_evaluable,
            "domains": [
                {"id": d.domain_id, "title": d.title, "description": d.description, "color": d.color}
                for d in self.spec.domains
            ],
            "topo_order": list(self.topo_order),
            "outcome_metrics": list(self.primary_outcome_metrics()),
            "display_labels": dict(self.spec.display_labels),
            "nodes": nodes_out,
            "edges": [
                {
                    "parent": e.parent,
                    "child": e.child,
                    "polarity": e.polarity,
                    "mechanism": e.mechanism,
                }
                for e in self.edges
            ],
            "scenarios": evaluated_scenarios,
            "tornado_sensitivity": self.compute_tornado_sensitivity(),
            "topology_audit": self.analyze_causal_topology(),
        }
