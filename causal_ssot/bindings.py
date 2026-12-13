"""Check fact-to-equation wiring independently of whether a value crossed a threshold."""

from __future__ import annotations

import ast
from typing import Any, Mapping

from causal_ssot.dag_engine import StructuralCausalModel


def equation_inputs(model: StructuralCausalModel, target: str) -> set[str]:
    """Trace declared paths, excluding parents never read by declarative expressions."""
    todo = [target]
    seen: set[str] = set()
    while todo:
        nid = todo.pop()
        if nid in seen or nid not in model.nodes:
            continue
        seen.add(nid)
        node = model.nodes[nid]
        if node.expr and node.equation is None and model.spec.external_evaluator is None:
            tree = ast.parse(node.expr, mode="eval")
            functions = {call.func for call in ast.walk(tree) if isinstance(call, ast.Call)}
            reads = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name) and n not in functions}
            todo.extend(p for p in node.parents if p in reads)
        else:
            # Python callables and external engines expose topology only.
            todo.extend(node.parents)
    return seen


def audit_bindings(model: StructuralCausalModel, facts: Mapping[str, Mapping[str, Any]]) -> list[str]:
    warnings: list[str] = []
    expected = {n.node_id: n.node_id for n in model.nodes.values() if n.role == "exogenous"}
    paths: dict[str, set[str]] = {}
    for fact in model.spec.facts:
        lever = fact.bound_lever_id
        if lever is None:
            # Other categories can use linked_nodes purely for review or issue routing.
            if fact.category == "telemetry" and fact.value_type in ("float", "int") and fact.linked_nodes:
                warnings.append(
                    f"{fact.fact_id}: linked_nodes={list(fact.linked_nodes)} is metadata only; "
                    "set bound_lever_id and read the input in the target equation"
                )
            continue
        expected[lever] = fact.fact_id
        for target in fact.linked_nodes:
            if target not in paths:
                paths[target] = equation_inputs(model, target)
            if lever not in paths[target]:
                warnings.append(f"{fact.fact_id}: no equation path from {lever} to {target}")
    for lever, fid in expected.items():
        if facts.get(fid, {}).get("bound_lever_id") != lever:
            warnings.append(f"{fid}: missing stored binding to {lever}; run migrate")
    for fid, row in facts.items():
        lever = row.get("bound_lever_id")
        if lever and expected.get(lever) != fid:
            warnings.append(f"{fid}: stale or competing stored binding to {lever}; run migrate")
    return warnings
