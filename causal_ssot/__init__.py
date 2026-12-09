"""causal-ssot: Domain-agnostic Structural Causal Model + Reactive SQLite SSOT + Issue Emitter."""

from __future__ import annotations

from causal_ssot.dag_engine import StructuralCausalModel
from causal_ssot.loader import ProjectConfig, load_model_spec, load_project_config, load_propagator
from causal_ssot.propagator import CausalPropagator
from causal_ssot.spec import (
    ConfounderSpec,
    ContradictionRule,
    DocumentSlotSpec,
    DomainSpec,
    EdgeSpec,
    EvalContext,
    ExpiryRule,
    FactSpec,
    GateSpec,
    MarginRule,
    ModelSpec,
    NodeSpec,
    RepairLeverRange,
    RepairOption,
    ScenarioSpec,
    TornadoPerturbation,
    VerdictBuilder,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "CausalPropagator",
    "ConfounderSpec",
    "ContradictionRule",
    "DocumentSlotSpec",
    "DomainSpec",
    "EdgeSpec",
    "EvalContext",
    "ExpiryRule",
    "FactSpec",
    "GateSpec",
    "MarginRule",
    "ModelSpec",
    "NodeSpec",
    "ProjectConfig",
    "RepairLeverRange",
    "RepairOption",
    "ScenarioSpec",
    "StructuralCausalModel",
    "TornadoPerturbation",
    "VerdictBuilder",
    "load_model_spec",
    "load_project_config",
    "load_propagator",
]
