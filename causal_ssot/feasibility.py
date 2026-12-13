"""Read-only feasibility certificates over a declared finite intervention space."""

from __future__ import annotations

import math
from typing import Any, Mapping, Sequence

from causal_ssot.propagator import CausalPropagator
from causal_ssot.spec import NodeSpec
from causal_ssot.store import coerce_value


def _assignment(domains: Mapping[str, Sequence[Any]], index: int) -> dict[str, Any]:
    # Mixed radix indexing avoids materializing even a very large range or product.
    patch = {}
    for key in reversed(domains):
        index, offset = divmod(index, len(domains[key]))
        patch[key] = domains[key][offset]
    return patch


def _conflict(failures: list[set[str]], domains: Mapping[str, Sequence[Any]]) -> dict[str, Any]:
    """Delete redundant gates. Every retained gate has a witness satisfying the rest."""
    core = {gid for row in failures for gid in row}
    for gid in sorted(core):
        others = core - {gid}
        if all(row & others for row in failures):
            core.remove(gid)
    witnesses = {}
    for gid in sorted(core):
        i = next(i for i, row in enumerate(failures) if row & core == {gid})
        witnesses[gid] = _assignment(domains, i)
    return {"gates": sorted(core), "witnessWithoutGate": witnesses}


def _runs(indices: list[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for i in indices:
        if runs and i == runs[-1][1] + 1:
            runs[-1][1] = i
        else:
            runs.append([i, i])
    return runs


def _validate_value(node: NodeSpec, value: Any) -> None:
    if type(node.default_value) in (int, float) and type(value) not in (int, float):
        raise ValueError(f"{node.node_id}: expected a numeric input")
    if isinstance(node.default_value, bool) and not isinstance(value, bool):
        raise ValueError(f"{node.node_id}: expected a boolean input")
    if node.choices and value not in node.choices:
        raise ValueError(f"{node.node_id}: value outside declared choices")
    if isinstance(value, (float, int)) and not math.isfinite(value):
        raise ValueError(f"{node.node_id}: non-finite input")
    if ((node.min_value is not None and value < node.min_value)
            or (node.max_value is not None and value > node.max_value)):
        raise ValueError(f"{node.node_id}: outside declared bounds")


def feasibility(
    prop: CausalPropagator,
    *,
    fixed: Mapping[str, Any] | None = None,
    integers: tuple[str, int, int] | None = None,
    max_evals: int = 2000,
) -> dict[str, Any]:
    """Check all numerical gates, holding other inputs at the current fact snapshot."""
    if type(max_evals) is not int or max_evals < 1:
        raise ValueError("max_evals must be a positive integer")
    if prop.spec.external_evaluator is not None:
        raise ValueError("External evaluators are not supported for finite feasibility checks")
    state = prop.read_state(auto_init=False)
    facts = state["facts"]
    warnings = prop.binding_warnings(facts)
    if warnings:
        raise ValueError("Resolve fact bindings before solving: " + "; ".join(warnings))
    model = prop.model
    gate_ids = [k for k in model.topo_order if model.nodes[k].gate is not None]
    if not gate_ids:
        raise ValueError("No gates to evaluate")
    base = {f["bound_lever_id"]: f["value"] for f in facts.values() if f.get("bound_lever_id")}
    overrides = {}
    for fid, raw in (fixed or {}).items():
        fact = facts.get(fid)
        if not fact or not fact.get("bound_lever_id"):
            raise ValueError(f"Unknown or unbound fact: {fid}")
        lever = fact["bound_lever_id"]
        value = coerce_value(raw, fact["value_type"])
        if fact["value_type"] == "int" and float(raw) != value:
            raise ValueError(f"{fid}: expected an integer")
        _validate_value(model.nodes[lever], value)
        overrides[lever] = value

    domains: dict[str, Sequence[Any]] = {}
    if integers is not None:
        key, lo, hi = integers
        if type(lo) is not int or type(hi) is not int or lo > hi:
            raise ValueError("Expected inclusive integer bounds with lower <= upper")
        if key not in base or key in overrides:
            raise ValueError(f"{key}: expected a free exogenous input")
        if type(base[key]) not in (int, float) or model.nodes[key].choices:
            raise ValueError("Integer scans require a numeric input without discrete choices")
        _validate_value(model.nodes[key], lo)
        _validate_value(model.nodes[key], hi)
        domains[key] = range(lo, hi + 1)
        scope = {"kind": "integers", "lever": key, "lower": lo, "upper": hi}
    else:
        for r in prop.spec.repair_space:
            key = r.lever_id
            if key in overrides:
                continue
            if key not in base or key in domains or not r.values:
                raise ValueError(f"Invalid, repeated or empty repair input: {key}")
            for value in r.values:
                _validate_value(model.nodes[key], value)
            domains[key] = r.values
        if not domains:
            raise ValueError("No free repair inputs. Specify an integer domain or configure repair_space")
        scope = {"kind": "repair_space", "values": domains}

    held = {k: v for k, v in {**base, **overrides}.items() if k not in domains}
    for key, value in held.items():
        _validate_value(model.nodes[key], value)
    total = math.prod(len(values) for values in domains.values())
    failures: list[set[str]] = []
    witness = None
    for i in range(min(total, max_evals)):
        patch = _assignment(domains, i)
        result = model.evaluate({**held, **patch})
        gates = result["gates"]
        if any(not math.isfinite(g["value"]) or not math.isfinite(g["limit"]) for g in gates.values()):
            raise ValueError(f"Non-finite gate result at {patch}")
        failed = {gid for gid, g in gates.items() if not g["passed"]}
        failures.append(failed)
        if not failed and witness is None:
            witness = {"do": patch, "gates": {gid: g["value"] for gid, g in gates.items()}}
            if integers is None:
                break

    complete = len(failures) == total
    report: dict[str, Any] = {
        "modelId": prop.spec.model_id, "baseRev": state["rev"], "domain": scope,
        "fixedInputs": held,
        "hypotheticalInputs": overrides,
        "pendingConfirmation": {
            "facts": state["summary"].get("pendingConfirmationFacts", []),
            "gates": state["summary"].get("pendingConfirmationGates", []),
        },
        "evaluated": len(failures), "total": total, "complete": complete,
        "status": "feasible" if witness else ("infeasible_in_domain" if complete else "unknown"),
        "witness": witness,
        "conflict": _conflict(failures, domains) if complete and not witness else None,
    }
    if report["conflict"]:
        report["conflict"]["requirements"] = {
            gid: {
                "name": model.nodes[gid].gate.name,
                "comparator": model.nodes[gid].gate.comparator,
                "limit": model.nodes[gid].gate.limit,
                "unit": model.nodes[gid].unit,
            }
            for gid in report["conflict"]["gates"]
        }
    if integers is not None and complete:
        report["gateIntervals"] = {
            gid: _runs([lo + i for i, row in enumerate(failures) if gid not in row])
            for gid in gate_ids
        }
        report["feasibleIntervals"] = _runs([lo + i for i, row in enumerate(failures) if not row])
    return report
