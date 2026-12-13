"""Declarative ModelSpec protocol for domain-agnostic Pearlian Causal SSOT projects."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from causal_ssot.safe_expr import compile_safe_expr
from causal_ssot.gate_text import VALID_SOURCE_KINDS


@dataclass(frozen=True)
class DomainSpec:
    """Logical engineering/system domain grouping nodes and gates."""

    domain_id: str
    title: str
    description: str = ""
    color: str = ""


@dataclass(frozen=True)
class MarginRule:
    """Buffer / safety-margin warning threshold on a passing hard gate."""

    kind: str = "relative"  # "relative" | "absolute" | "none"
    threshold: float = 0.12
    unit: str = ""
    description: str = ""

    def evaluate(self, value: float, limit: float, comparator: str, margin: float) -> str:
        """Return non-empty plain warning string when passing gate is too close to threshold."""
        if self.kind == "none":
            return ""
        if self.kind == "absolute":
            if margin < self.threshold:
                if self.description:
                    return self.description.format(value=value, limit=limit, margin=margin, threshold=self.threshold)
                unit_suffix = f" {self.unit}" if self.unit else ""
                return f"安全缓冲仅剩 {margin:.2f}{unit_suffix}（低于 {self.threshold:g}{unit_suffix} 预警线）"
            return ""
        if self.kind == "relative":
            if limit == 0:
                return ""
            rel = margin / abs(limit)
            if rel < self.threshold:
                if self.description:
                    return self.description.format(
                        value=value,
                        limit=limit,
                        margin=margin,
                        rel_pct=rel * 100.0,
                        threshold_pct=self.threshold * 100.0,
                    )
                return f"安全裕量仅剩 {rel * 100.0:.1f}%（当前 {value:.4g}，限值 {comparator} {limit:g}）"
            return ""
        raise ValueError(f"Unsupported MarginRule.kind: {self.kind!r}")


@dataclass(frozen=True)
class GateSpec:
    """Feasibility threshold on an endogenous or terminal node, with mandatory provenance.

    * `limit` is the target (challenge) threshold; `passed` / `all_gates_passed` keep meaning "target met".
    * `floor_limit` (optional) is a looser minimum-acceptable threshold -> tiers target_met / floor_met / nogo.
      A non-None floor MUST carry `floor_source_kind` + non-empty `floor_source_ref` (unsourced floors are rejected).
    * `challenge_only=True` marks a pure challenge item with no floor -> tiers target_met / challenge_unmet.
    * Neither -> ordinary hard gate (floor == target) -> tiers target_met / nogo.
    * `source_kind` + `source_ref` are mandatory: thresholds must cite where they come from.
    """

    comparator: str  # "<=", ">=", "==", "<", ">"
    limit: float
    name: str
    rationale: str
    margin_rule: MarginRule | None = None
    source_kind: str = ""
    source_ref: str = ""
    floor_limit: float | None = None
    floor_source_kind: str = ""
    floor_source_ref: str = ""
    challenge_only: bool = False

    @staticmethod
    def _check_against(comparator: str, limit: float, value: float) -> bool:
        if comparator == "<=":
            return value <= limit + 1e-12
        if comparator == ">=":
            return value >= limit - 1e-12
        if comparator == "<":
            return value < limit - 1e-12
        if comparator == ">":
            return value > limit + 1e-12
        if comparator == "==":
            return abs(value - limit) <= 1e-9
        raise ValueError(f"Unsupported comparator: {comparator!r}")

    def check(self, value: float) -> bool:
        return self._check_against(self.comparator, self.limit, value)

    def check_floor(self, value: float) -> bool:
        if self.floor_limit is None:
            return True if self.challenge_only else self.check(value)
        return self._check_against(self.comparator, float(self.floor_limit), value)

    def tier(self, value: float) -> str:
        if self.check(value):
            return "target_met"
        if self.floor_limit is not None:
            return "floor_met" if self.check_floor(value) else "nogo"
        return "challenge_unmet" if self.challenge_only else "nogo"

    @property
    def needs_confirmation(self) -> bool:
        return self.source_kind == "model_assumption" or self.floor_source_kind == "model_assumption"

    def validate_provenance(self, gate_id: str) -> None:
        """Fail-fast: refuse thresholds that do not cite a valid source (prevents invented limits)."""
        from causal_ssot.gate_text import VALID_SOURCE_KINDS  # noqa: PLC0415

        if self.comparator not in ("<=", ">=", "<", ">", "=="):
            raise ValueError(f"Gate {gate_id!r} has unsupported comparator={self.comparator!r}")
        if isinstance(self.limit, bool) or not isinstance(self.limit, (int, float)) or not math.isfinite(float(self.limit)):
            raise ValueError(f"Gate {gate_id!r} limit must be a finite number, got {self.limit!r}")
        if self.source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(
                f"Gate {gate_id!r} has invalid source_kind={self.source_kind!r}; expected one of {VALID_SOURCE_KINDS} "
                "（门禁阈值必须声明来源类型，禁止无来源阈值）"
            )
        if not str(self.source_ref).strip():
            raise ValueError(f"Gate {gate_id!r} requires a non-empty source_ref（门禁阈值必须写明出处）")
        if self.challenge_only:
            if self.floor_limit is not None or self.floor_source_kind or self.floor_source_ref:
                raise ValueError(
                    f"Gate {gate_id!r} is challenge_only=True, so floor_limit / floor_source_kind / floor_source_ref must be empty"
                )
            return
        if self.floor_limit is None:
            if self.floor_source_kind or self.floor_source_ref:
                raise ValueError(f"Gate {gate_id!r} declares floor provenance without a floor_limit")
            return
        if isinstance(self.floor_limit, bool) or not isinstance(self.floor_limit, (int, float)) or not math.isfinite(float(self.floor_limit)):
            raise ValueError(f"Gate {gate_id!r} floor_limit must be a finite number or None, got {self.floor_limit!r}")
        if not str(self.floor_source_ref).strip():
            raise ValueError(
                f"Gate {gate_id!r} defines floor_limit={self.floor_limit!r} without a non-empty floor_source_ref "
                "（未注明出处的底线阈值一律拒绝构建）"
            )
        if self.floor_source_kind not in VALID_SOURCE_KINDS:
            raise ValueError(
                f"Gate {gate_id!r} has invalid floor_source_kind={self.floor_source_kind!r}; expected one of {VALID_SOURCE_KINDS}"
            )
        looser = (
            float(self.floor_limit) >= float(self.limit)
            if self.comparator in ("<=", "<")
            else float(self.floor_limit) <= float(self.limit)
            if self.comparator in (">=", ">")
            else float(self.floor_limit) == float(self.limit)
        )
        if not looser:
            raise ValueError(
                f"Gate {gate_id!r} floor_limit={self.floor_limit} must be looser than (or equal to) target limit={self.limit} "
                f"for comparator {self.comparator!r}"
            )

    def compute_margin(self, value: float) -> float:
        if self.comparator in ("<=", "<"):
            return round(self.limit - value, 4)
        if self.comparator in (">=", ">"):
            return round(value - self.limit, 4)
        if self.comparator == "==":
            return round(0.0 if self.check(value) else -abs(value - self.limit), 4)
        raise ValueError(f"Unsupported comparator: {self.comparator!r}")


@dataclass(frozen=True)
class RepairOption:
    """A candidate counterfactual fact/lever patch for resolving a gate violation or issue."""

    label: str
    patch: dict[str, Any]
    rationale: str = ""


@dataclass(frozen=True)
class RepairLeverRange:
    """Bounded discrete search domain for automatic counterfactual synthesis."""

    lever_id: str
    values: tuple[Any, ...]
    cost_weight: float = 1.0


@dataclass(frozen=True)
class NodeSpec:
    """Node in a strict Directed Acyclic Structural Causal Model."""

    node_id: str
    title: str
    unit: str
    role: str  # "exogenous" | "mediator" | "gate"
    domain_id: str
    symbol: str = ""
    subsystem: str = ""
    parents: tuple[str, ...] = ()
    formula_desc: str = ""
    default_value: Any = None
    equation: Callable[[Mapping[str, Any]], Any] | None = None
    expr: str | None = None
    gate: GateSpec | None = None
    choices: tuple[Any, ...] = ()
    min_value: float | None = None
    max_value: float | None = None
    step: float | None = None
    suggested_fixes: tuple[RepairOption, ...] = ()
    source_kind: str = ""  # optional provenance of an exogenous lever's default value
    source_ref: str = ""

    def resolve_equation(self) -> Callable[[Mapping[str, Any]], Any] | None:
        if self.role == "exogenous":
            return None
        if self.equation is not None:
            return self.equation
        if self.expr is not None:
            return compile_safe_expr(self.expr, allowed_names=self.parents)
        return None


@dataclass(frozen=True)
class EdgeSpec:
    """Directed structural edge parent -> child describing causal mechanism."""

    parent: str
    child: str
    polarity: str = "+"  # "+", "-", "±"
    mechanism: str = ""


@dataclass(frozen=True)
class FactSpec:
    """Operational / external fact stored in SQLite alongside exogenous DAG levers."""

    fact_id: str
    category: str
    label: str
    default: Any
    value_type: str  # "bool" | "int" | "float" | "str"
    unit: str = ""
    source_ref: str = ""
    evidence_date: str = ""
    evidence_tier: str = "observed"
    bound_lever_id: str | None = None
    linked_nodes: tuple[str, ...] = ()
    choices: tuple[Any, ...] = ()
    source_kind: str = ""  # mandatory: user_decision | spec_doc | vendor_quote | physics_identity | model_assumption


@dataclass
class EvalContext:
    """Read-only context passed to contradiction rules, expiry rules, and verdict builders."""

    facts: Mapping[str, dict[str, Any]]
    eval_res: Mapping[str, Any]
    current_do: Mapping[str, Any]
    as_of_date: str
    root_dir: Path
    engine: Any
    extra: Mapping[str, Any] = field(default_factory=dict)

    @property
    def values(self) -> Mapping[str, Any]:
        return self.eval_res["values"]

    @property
    def gates(self) -> Mapping[str, dict[str, Any]]:
        return self.eval_res["gates"]

    def fact_val(self, fact_id: str, default: Any = None) -> Any:
        item = self.facts.get(fact_id)
        return item["value"] if item is not None else default


@dataclass(frozen=True)
class ContradictionRule:
    """Cross-fact physical, architectural, or operational contradiction rule."""

    rule_id: str
    title: str
    severity: str  # "critical" | "high" | "medium" | "low"
    domain_id: str
    predicate: Callable[..., bool] | None = None
    expr: str | None = None
    evaluator: Callable[[EvalContext], dict[str, Any] | None] | None = None
    causal_chain: str = ""
    before_value: str = ""
    after_value: str = ""
    threshold_desc: str = ""
    margin_desc: str = ""
    trigger_fact: str | None = None
    affected_node: str | None = None
    suggested_fixes: tuple[RepairOption, ...] = ()
    impacted_nodes: tuple[str, ...] = ()


@dataclass(frozen=True)
class ExpiryRule:
    """Evidence/quote/review expiry countdown or pending-approval detector rule."""

    rule_id: str
    title: str
    domain_id: str
    deadline_fact: str | None = None
    cleared_by_fact: str | None = None
    cleared_values: tuple[Any, ...] = (True,)
    pending_fact: str | None = None
    pending_values: tuple[Any, ...] = ()
    warn_days: int = 10
    critical_days: int = 5
    default_severity: str = "medium"
    trigger_fact: str | None = None
    affected_node: str | None = None
    causal_chain: str = ""
    before_value: str = ""
    threshold_desc: str = ""
    margin_desc: str = ""
    suggested_fixes: tuple[RepairOption, ...] = ()
    impacted_nodes: tuple[str, ...] = ()
    evaluator: Callable[[EvalContext], dict[str, Any] | None] | None = None


@dataclass(frozen=True)
class VerdictBuilder:
    """Deterministic conclusion builder compiled from live facts + DAG outputs."""

    verdict_id: str
    scope: str
    title: str
    watched_nodes: tuple[str, ...]
    builder: Callable[[EvalContext], dict[str, Any]]


def normalize_slot_kind(slot_kind: str) -> str:
    """Normalize slot kind into canonical `auto_compiled` or `human_guarded`."""
    raw = slot_kind.strip().lower()
    if raw in ("auto_compiled", "auto_html_banner", "auto_md_embed", "auto"):
        return "auto_compiled"
    if raw in ("human_guarded", "human_prose_guarded", "guarded", "human"):
        return "human_guarded"
    raise ValueError(f"Unsupported slot_kind {slot_kind!r}; expected 'auto_compiled' or 'human_guarded'")


@dataclass(frozen=True)
class DocumentSlotSpec:
    """Registered downstream document slot (auto-compiled vs human-guarded)."""

    slot_id: str
    doc_path: str
    slot_kind: str  # "auto_compiled" | "human_guarded" (aliases normalized)
    verdict_id: str
    title: str
    watched_nodes: tuple[str, ...]

    @property
    def canonical_kind(self) -> str:
        return normalize_slot_kind(self.slot_kind)


@dataclass(frozen=True)
class ScenarioSpec:
    """Canonical preset intervention scenario for workbench comparison & verification."""

    scenario_id: str
    title: str
    description: str
    do: dict[str, Any]


@dataclass(frozen=True)
class TornadoPerturbation:
    """One exogenous perturbation evaluated in global Tornado sensitivity ranking."""

    lever: str
    alt_value: Any
    label: str


@dataclass(frozen=True)
class ConfounderSpec:
    """Registered domain confounder or selection-bias trap documented in topology audit."""

    title: str
    motif: str
    mechanism: str


@dataclass(frozen=True)
class ModelSpec:
    """Complete declarative contract plugged into the generic causal-ssot engine."""

    model_id: str
    title: str
    domains: tuple[DomainSpec, ...]
    nodes: tuple[NodeSpec, ...]
    edges: tuple[EdgeSpec, ...]
    description: str = ""
    default_as_of_date: str = ""
    facts: tuple[FactSpec, ...] = ()
    contradiction_rules: tuple[ContradictionRule, ...] = ()
    expiry_rules: tuple[ExpiryRule, ...] = ()
    verdict_builders: tuple[VerdictBuilder, ...] = ()
    document_slots: tuple[DocumentSlotSpec, ...] = ()
    repair_space: tuple[RepairLeverRange, ...] = ()
    gate_repairs: dict[str, tuple[RepairOption, ...]] = field(default_factory=dict)
    scenarios: tuple[ScenarioSpec, ...] = ()
    tornado_perturbations: tuple[TornadoPerturbation, ...] = ()
    tornado_reference_do: dict[str, Any] = field(default_factory=dict)
    outcome_metrics: tuple[str, ...] = ()
    confounders: tuple[ConfounderSpec, ...] = ()
    display_labels: dict[str, str] = field(default_factory=dict)
    context_loader: Callable[[Path], dict[str, Any]] | None = None
    source_path: str = ""
    # --- Bring-your-own-engine hooks (wrap an existing project engine without re-implementing it) ---
    # external_evaluator(do) -> {"values": {...}, "gates": {...}, ...}; when set, StructuralCausalModel
    # delegates evaluation to it (node `equation`s then only serve graph queries & source locations).
    external_evaluator: Callable[[Mapping[str, Any]], dict[str, Any]] | None = None
    # gate_fix_suggester(engine, current_do, gate_id) -> sequence of RepairOption (verified by the engine).
    gate_fix_suggester: Callable[[Any, Mapping[str, Any], str], Sequence["RepairOption"]] | None = None
    # issue_detectors(ctx) -> list of issue dicts (keys may use *_zh suffixes; normalized automatically).
    issue_detectors: tuple[Callable[[EvalContext], Sequence[dict[str, Any]]], ...] = ()
    # Set False when issue_detectors already emit gate_violation / margin_warning issues.
    builtin_gate_issues: bool = True

    def effective_as_of_date(self) -> str:
        return self.default_as_of_date or date.today().isoformat()

    def domain_map(self) -> dict[str, DomainSpec]:
        return {d.domain_id: d for d in self.domains}

    def format_display(self, value: Any, unit: str = "") -> str:
        """Render a value in plain human-readable form using optional display_labels."""
        if isinstance(value, bool):
            return "开启" if value else "关闭"
        if isinstance(value, str) and value in self.display_labels:
            return self.display_labels[value]
        if isinstance(value, float):
            txt = f"{value:.4f}".rstrip("0").rstrip(".")
            return f"{txt} {unit}".strip()
        return f"{value} {unit}".strip()

    def validate(self) -> None:
        """Verify structural completeness, referential integrity, and scope contracts."""
        if not self.model_id.strip():
            raise ValueError("ModelSpec.model_id must be non-empty")
        domains = self.domain_map()
        if len(domains) != len(self.domains):
            raise ValueError("Duplicate domain_id in ModelSpec.domains")

        node_ids: set[str] = set()
        for n in self.nodes:
            if n.node_id in node_ids:
                raise ValueError(f"Duplicate node_id: {n.node_id!r}")
            if n.domain_id not in domains:
                raise ValueError(f"Node {n.node_id!r} references unknown domain_id {n.domain_id!r}")
            if n.role not in ("exogenous", "mediator", "gate"):
                raise ValueError(f"Node {n.node_id!r} has invalid role {n.role!r}")
            if n.role == "exogenous" and n.parents:
                raise ValueError(f"Exogenous node {n.node_id!r} cannot declare parents: {n.parents}")
            if n.role != "exogenous" and n.equation is None and n.expr is None and self.external_evaluator is None:
                raise ValueError(f"Endogenous node {n.node_id!r} must provide equation or expr")
            if n.role == "gate" and n.gate is None:
                raise ValueError(f"Gate node {n.node_id!r} must provide GateSpec")
            if n.gate is not None:
                n.gate.validate_provenance(n.node_id)
            if n.source_kind:
                if n.source_kind not in VALID_SOURCE_KINDS:
                    raise ValueError(f"Node {n.node_id!r} has invalid source_kind={n.source_kind!r}; expected one of {VALID_SOURCE_KINDS}")
                if n.source_kind != "model_assumption" and not str(n.source_ref).strip():
                    raise ValueError(f"Node {n.node_id!r} sets source_kind={n.source_kind!r} without a non-empty source_ref")
            node_ids.add(n.node_id)

        for n in self.nodes:
            for p in n.parents:
                if p not in node_ids:
                    raise ValueError(f"Node {n.node_id!r} references unknown parent {p!r}")

        node_map = {n.node_id: n for n in self.nodes}
        edge_pairs: set[tuple[str, str]] = set()
        for e in self.edges:
            if e.parent not in node_ids or e.child not in node_ids:
                raise ValueError(f"Edge {e.parent!r} -> {e.child!r} references unknown node")
            if e.parent not in node_map[e.child].parents:
                raise ValueError(
                    f"Edge {e.parent!r} -> {e.child!r} does not match child.parents {node_map[e.child].parents!r}"
                )
            edge_pairs.add((e.parent, e.child))

        for n in self.nodes:
            for p in n.parents:
                if (p, n.node_id) not in edge_pairs:
                    raise ValueError(f"Missing EdgeSpec for parent link {p!r} -> {n.node_id!r}")

        fact_ids = {n.node_id for n in self.nodes if n.role == "exogenous"}
        owners: dict[str, str] = {}
        for f in self.facts:
            if f.fact_id in fact_ids:
                raise ValueError(f"Duplicate fact_id (collides with exogenous node or another fact): {f.fact_id!r}")
            lever = f.bound_lever_id
            if lever is not None:
                if lever not in node_ids:
                    raise ValueError(f"Fact {f.fact_id!r} references unknown bound_lever_id {lever!r}")
                if node_map[lever].role != "exogenous":
                    raise ValueError(f"Fact {f.fact_id!r} must bind an exogenous input, got {lever!r}")
                if lever in owners:
                    raise ValueError(f"Multiple facts bound to {lever!r}: {owners[lever]!r}, {f.fact_id!r}")
                owners[lever] = f.fact_id
            if f.source_kind not in VALID_SOURCE_KINDS:
                raise ValueError(
                    f"Fact {f.fact_id!r} has invalid source_kind={f.source_kind!r}; expected one of {VALID_SOURCE_KINDS} "
                    "（事实必须声明来源类型）"
                )
            if not str(f.source_ref).strip():
                raise ValueError(f"Fact {f.fact_id!r} requires a non-empty source_ref（事实必须写明出处）")
            fact_ids.add(f.fact_id)

        verdict_ids: set[str] = set()
        for vb in self.verdict_builders:
            if vb.verdict_id in verdict_ids:
                raise ValueError(f"Duplicate verdict_id: {vb.verdict_id!r}")
            verdict_ids.add(vb.verdict_id)

        valid_verdict_ids = verdict_ids or {"verdict.overall"}
        slot_ids: set[str] = set()
        for sl in self.document_slots:
            if sl.slot_id in slot_ids:
                raise ValueError(f"Duplicate slot_id: {sl.slot_id!r}")
            normalize_slot_kind(sl.slot_kind)
            if sl.verdict_id not in valid_verdict_ids:
                raise ValueError(f"DocumentSlot {sl.slot_id!r} references unknown verdict_id {sl.verdict_id!r}")
            slot_ids.add(sl.slot_id)
