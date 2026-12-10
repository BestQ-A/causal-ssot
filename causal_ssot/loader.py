"""Project discovery (.causal-ssot.json) and ModelSpec loader (Python modules & JSON declarative specs)."""

from __future__ import annotations

from dataclasses import dataclass
import hashlib
import importlib
import importlib.util
import json
from pathlib import Path
import sys
from typing import Any, Mapping

from causal_ssot.propagator import CausalPropagator
from causal_ssot.safe_expr import compile_safe_expr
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

MANIFEST_FILENAME = ".causal-ssot.json"


@dataclass(frozen=True)
class ProjectConfig:
    """Resolved runtime configuration for a causal-ssot enabled project."""

    root_dir: Path
    model_ref: str
    db_path: Path
    exports_dir: Path
    html_output: Path
    docs_dirs: tuple[Path, ...]
    as_of_date: str | None = None
    manifest_path: Path | None = None
    read_only: bool = False
    read_only_note: str = ""
    glossary_path: Path | None = None
    build: Any = None  # causal_ssot.build.BuildConfig | None


def _parse_read_only(raw: Any) -> tuple[bool, str]:
    """Accept `true`, a note string, or `{"enabled": true, "note": "..."}`."""
    if isinstance(raw, bool):
        return raw, ""
    if isinstance(raw, str):
        return bool(raw.strip()), raw.strip()
    if isinstance(raw, dict):
        return bool(raw.get("enabled", True)), str(raw.get("note", "")).strip()
    return False, ""


def discover_manifest(start_dir: Path | str | None = None) -> Path | None:
    """Walk upward from `start_dir` (default cwd) to locate `.causal-ssot.json`."""
    cur = Path(start_dir or Path.cwd()).resolve()
    if cur.is_file():
        if cur.name == MANIFEST_FILENAME:
            return cur
        cur = cur.parent
    for directory in (cur, *cur.parents):
        cand = directory / MANIFEST_FILENAME
        if cand.is_file():
            return cand
    return None


def _resolve_path(base: Path, raw: str | None, default_rel: str) -> Path:
    val = raw or default_rel
    p = Path(val)
    return p.resolve() if p.is_absolute() else (base / p).resolve()


def load_project_config(
    project_or_config: Path | str | None = None,
    *,
    model_override: str | None = None,
    db_override: str | None = None,
    html_override: str | None = None,
    as_of_override: str | None = None,
) -> ProjectConfig:
    """Resolve `ProjectConfig` from `.causal-ssot.json` or explicit CLI/MCP arguments."""
    manifest_path: Path | None = None
    if project_or_config is not None:
        p = Path(project_or_config).resolve()
        if p.is_file() and p.suffix == ".json" and p.name == MANIFEST_FILENAME:
            manifest_path = p
        elif p.is_dir():
            cand = p / MANIFEST_FILENAME
            manifest_path = cand if cand.is_file() else discover_manifest(p)
        else:
            manifest_path = discover_manifest(p.parent)
    else:
        manifest_path = discover_manifest()

    if manifest_path is not None:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        root_dir = manifest_path.parent.resolve()
        model_ref = model_override or str(data.get("model", "")).strip()
        if not model_ref:
            raise ValueError(f"Manifest {manifest_path} is missing required 'model' field")
        db_path = _resolve_path(root_dir, db_override or data.get("db_path"), ".causal_ssot/facts.sqlite")
        exports_dir = _resolve_path(root_dir, data.get("exports_dir"), str(db_path.parent))
        html_output = _resolve_path(root_dir, html_override or data.get("html_output"), ".causal_ssot/workbench.html")
        raw_docs = data.get("docs_dirs") or ["docs"]
        docs_dirs = tuple(_resolve_path(root_dir, d, "docs") for d in raw_docs)
        as_of_date = as_of_override or data.get("as_of_date")
        read_only, read_only_note = _parse_read_only(data.get("read_only"))
        glossary_path = _resolve_path(root_dir, data["glossary"], "glossary.json") if data.get("glossary") else None
        from causal_ssot.build import parse_build_config  # noqa: PLC0415

        build_cfg = parse_build_config(
            data.get("build"),
            root=root_dir,
            default_db=db_path,
            default_manifest_dir=exports_dir,
            read_only=read_only,
        )
        return ProjectConfig(
            root_dir=root_dir,
            model_ref=model_ref,
            db_path=db_path,
            exports_dir=exports_dir,
            html_output=html_output,
            docs_dirs=docs_dirs,
            as_of_date=as_of_date,
            manifest_path=manifest_path,
            read_only=read_only,
            read_only_note=read_only_note,
            glossary_path=glossary_path,
            build=build_cfg,
        )

    if not model_override:
        raise FileNotFoundError(
            f"No {MANIFEST_FILENAME} found from {project_or_config or Path.cwd()}; "
            "pass --model <path/to/model.py|causal_model.json> or run `causal-ssot init`."
        )
    root_dir = Path(project_or_config).resolve() if project_or_config else Path.cwd().resolve()
    if root_dir.is_file():
        root_dir = root_dir.parent
    db_path = _resolve_path(root_dir, db_override, ".causal_ssot/facts.sqlite")
    html_output = _resolve_path(root_dir, html_override, ".causal_ssot/workbench.html")
    return ProjectConfig(
        root_dir=root_dir,
        model_ref=model_override,
        db_path=db_path,
        exports_dir=db_path.parent,
        html_output=html_output,
        docs_dirs=(root_dir / "docs",),
        as_of_date=as_of_override,
        manifest_path=None,
    )


def _parse_repair_options(raw_list: Any) -> tuple[RepairOption, ...]:
    out: list[RepairOption] = []
    for item in raw_list or []:
        out.append(
            RepairOption(
                label=str(item["label"]),
                patch=dict(item.get("patch") or {}),
                rationale=str(item.get("rationale", "")),
            )
        )
    return tuple(out)


def _build_json_verdict_builder(item: Mapping[str, Any]) -> VerdictBuilder:
    vid = str(item["verdict_id"])
    scope = str(item.get("scope", vid))
    title = str(item["title"])
    watched = tuple(item.get("watched_nodes") or ())
    pass_expr = item.get("pass_expr")
    fail_expr = item.get("fail_expr")
    pass_label = str(item.get("pass_label", "达标"))
    warn_label = str(item.get("warn_label", "待核验"))
    fail_label = str(item.get("fail_label", "未达标"))
    summary_tpl = str(item["summary_template"])
    detail_tpl = str(item.get("detail_template", ""))

    pass_fn = compile_safe_expr(pass_expr) if pass_expr else None
    fail_fn = compile_safe_expr(fail_expr) if fail_expr else None

    def _builder(ctx: EvalContext) -> dict[str, Any]:
        scope_map: dict[str, Any] = {
            **{fid: f["value"] for fid, f in ctx.facts.items()},
            **dict(ctx.values),
            "gates_passed": sum(1 for g in ctx.gates.values() if g["passed"]),
            "gate_count": len(ctx.gates),
            "all_gates_passed": ctx.eval_res["all_gates_passed"],
        }
        if fail_fn is not None and bool(fail_fn(scope_map)):
            status, status_label = "fail", fail_label
        elif pass_fn is not None and bool(pass_fn(scope_map)):
            status, status_label = "pass", pass_label
        elif pass_fn is None and fail_fn is None:
            status = "pass" if ctx.eval_res["all_gates_passed"] else "fail"
            status_label = pass_label if status == "pass" else fail_label
        else:
            status, status_label = "warn", warn_label

        return {
            "status": status,
            "status_label": status_label,
            "summary": summary_tpl.format(**scope_map),
            "detail": detail_tpl.format(**scope_map) if detail_tpl else "",
            "watched_nodes": watched,
        }

    return VerdictBuilder(
        verdict_id=vid,
        scope=scope,
        title=title,
        watched_nodes=watched,
        builder=_builder,
    )


def load_model_spec_from_json(path: Path) -> ModelSpec:
    """Compile a declarative JSON causal model file into a validated ModelSpec."""
    data = json.loads(path.read_text(encoding="utf-8"))

    domains = tuple(
        DomainSpec(
            domain_id=str(d["domain_id"]),
            title=str(d["title"]),
            description=str(d.get("description", "")),
            color=str(d.get("color", "")),
        )
        for d in data["domains"]
    )

    facts = tuple(
        FactSpec(
            fact_id=str(f["fact_id"]),
            category=str(f.get("category", "operational")),
            label=str(f["label"]),
            default=f["default"],
            value_type=str(f["value_type"]),
            unit=str(f.get("unit", "")),
            source_ref=str(f.get("source_ref", "")),
            evidence_date=str(f.get("evidence_date", "")),
            evidence_tier=str(f.get("evidence_tier", "observed")),
            bound_lever_id=f.get("bound_lever_id"),
            linked_nodes=tuple(f.get("linked_nodes") or ()),
            choices=tuple(f.get("choices") or ()),
            source_kind=str(f.get("source_kind", "")),
        )
        for f in data.get("facts", [])
    )

    nodes: list[NodeSpec] = []
    for n in data["nodes"]:
        gate_obj = None
        if n.get("gate"):
            g = n["gate"]
            mr_raw = g.get("margin_rule")
            mr_obj = (
                MarginRule(
                    kind=str(mr_raw.get("kind", "relative")),
                    threshold=float(mr_raw.get("threshold", 0.12)),
                    unit=str(mr_raw.get("unit", "")),
                    description=str(mr_raw.get("description", "")),
                )
                if mr_raw
                else None
            )
            raw_lim = g["limit"]
            if isinstance(raw_lim, bool) or not isinstance(raw_lim, (int, float)):
                raise ValueError(f"Gate {n['node_id']!r} limit must be numeric, got {raw_lim!r}")
            raw_floor = g.get("floor_limit")
            if raw_floor is not None and (isinstance(raw_floor, bool) or not isinstance(raw_floor, (int, float))):
                raise ValueError(f"Gate {n['node_id']!r} floor_limit must be numeric or null, got {raw_floor!r}")
            gate_obj = GateSpec(
                comparator=str(g["comparator"]),
                limit=float(raw_lim),
                name=str(g["name"]),
                rationale=str(g.get("rationale", "")),
                margin_rule=mr_obj,
                source_kind=str(g.get("source_kind", "")),
                source_ref=str(g.get("source_ref", "")),
                floor_limit=(float(raw_floor) if raw_floor is not None else None),
                floor_source_kind=str(g.get("floor_source_kind") or ""),
                floor_source_ref=str(g.get("floor_source_ref") or ""),
                challenge_only=bool(g.get("challenge_only", False)),
            )
        nodes.append(
            NodeSpec(
                node_id=str(n["node_id"]),
                title=str(n["title"]),
                unit=str(n.get("unit", "")),
                role=str(n["role"]),
                domain_id=str(n["domain_id"]),
                symbol=str(n.get("symbol", "")),
                subsystem=str(n.get("subsystem", "")),
                parents=tuple(n.get("parents") or ()),
                formula_desc=str(n.get("formula_desc", n.get("expr", ""))),
                default_value=n.get("default_value"),
                expr=n.get("expr"),
                gate=gate_obj,
                choices=tuple(n.get("choices") or ()),
                min_value=n.get("min_value"),
                max_value=n.get("max_value"),
                step=n.get("step"),
                suggested_fixes=_parse_repair_options(n.get("suggested_fixes")),
                source_kind=str(n.get("source_kind", "")),
                source_ref=str(n.get("source_ref", "")),
            )
        )

    edges = tuple(
        EdgeSpec(
            parent=str(e["parent"]),
            child=str(e["child"]),
            polarity=str(e.get("polarity", "+")),
            mechanism=str(e.get("mechanism", "")),
        )
        for e in data["edges"]
    )

    contradictions = tuple(
        ContradictionRule(
            rule_id=str(r["rule_id"]),
            title=str(r["title"]),
            severity=str(r.get("severity", "high")),
            domain_id=str(r["domain_id"]),
            expr=str(r["expr"]),
            causal_chain=str(r.get("causal_chain", "")),
            before_value=str(r.get("before_value", "")),
            after_value=str(r.get("after_value", "")),
            threshold_desc=str(r.get("threshold_desc", "")),
            margin_desc=str(r.get("margin_desc", "")),
            trigger_fact=r.get("trigger_fact"),
            affected_node=r.get("affected_node"),
            suggested_fixes=_parse_repair_options(r.get("suggested_fixes")),
            impacted_nodes=tuple(r.get("impacted_nodes") or ()),
        )
        for r in data.get("contradiction_rules", [])
    )

    expiries = tuple(
        ExpiryRule(
            rule_id=str(r["rule_id"]),
            title=str(r["title"]),
            domain_id=str(r["domain_id"]),
            deadline_fact=r.get("deadline_fact"),
            cleared_by_fact=r.get("cleared_by_fact"),
            cleared_values=tuple(r.get("cleared_values", [True])),
            pending_fact=r.get("pending_fact"),
            pending_values=tuple(r.get("pending_values", [])),
            warn_days=int(r.get("warn_days", 10)),
            critical_days=int(r.get("critical_days", 5)),
            default_severity=str(r.get("default_severity", "medium")),
            trigger_fact=r.get("trigger_fact"),
            affected_node=r.get("affected_node"),
            causal_chain=str(r.get("causal_chain", "")),
            before_value=str(r.get("before_value", "")),
            threshold_desc=str(r.get("threshold_desc", "")),
            margin_desc=str(r.get("margin_desc", "")),
            suggested_fixes=_parse_repair_options(r.get("suggested_fixes")),
            impacted_nodes=tuple(r.get("impacted_nodes") or ()),
        )
        for r in data.get("expiry_rules", [])
    )

    verdict_builders = tuple(_build_json_verdict_builder(v) for v in data.get("verdict_builders", []))

    doc_slots = tuple(
        DocumentSlotSpec(
            slot_id=str(s["slot_id"]),
            doc_path=str(s["doc_path"]),
            slot_kind=str(s["slot_kind"]),
            verdict_id=str(s["verdict_id"]),
            title=str(s["title"]),
            watched_nodes=tuple(s.get("watched_nodes") or ()),
        )
        for s in data.get("document_slots", [])
    )

    repair_space = tuple(
        RepairLeverRange(
            lever_id=str(r["lever_id"]),
            values=tuple(r["values"]),
            cost_weight=float(r.get("cost_weight", 1.0)),
        )
        for r in data.get("repair_space", [])
    )

    scenarios = tuple(
        ScenarioSpec(
            scenario_id=str(s["scenario_id"]),
            title=str(s["title"]),
            description=str(s.get("description", "")),
            do=dict(s.get("do") or {}),
        )
        for s in data.get("scenarios", [])
    )

    tornado = tuple(
        TornadoPerturbation(
            lever=str(t["lever"]),
            alt_value=t["alt_value"],
            label=str(t["label"]),
        )
        for t in data.get("tornado_perturbations", [])
    )

    confounders = tuple(
        ConfounderSpec(
            title=str(c["title"]),
            motif=str(c.get("motif", "")),
            mechanism=str(c.get("mechanism", "")),
        )
        for c in data.get("confounders", [])
    )

    spec = ModelSpec(
        model_id=str(data["model_id"]),
        title=str(data["title"]),
        description=str(data.get("description", "")),
        default_as_of_date=str(data.get("default_as_of_date", "")),
        domains=domains,
        nodes=tuple(nodes),
        edges=edges,
        facts=facts,
        contradiction_rules=contradictions,
        expiry_rules=expiries,
        verdict_builders=verdict_builders,
        document_slots=doc_slots,
        repair_space=repair_space,
        scenarios=scenarios,
        tornado_perturbations=tornado,
        tornado_reference_do=dict(data.get("tornado_reference_do") or {}),
        outcome_metrics=tuple(data.get("outcome_metrics") or ()),
        confounders=confounders,
        display_labels=dict(data.get("display_labels") or {}),
        source_path=path.as_posix(),
    )
    spec.validate()
    return spec


def _split_model_ref(model_ref: str) -> tuple[str, str | None]:
    # Careful on Windows drive letters like D:\path\model.py:build_spec
    if len(model_ref) >= 2 and model_ref[1] == ":":
        rest = model_ref[2:]
        if ":" in rest:
            path_part, attr = rest.rsplit(":", 1)
            return model_ref[:2] + path_part, attr
        return model_ref, None
    if ":" in model_ref:
        path_part, attr = model_ref.rsplit(":", 1)
        return path_part, attr
    return model_ref, None


def load_model_spec(model_ref: str | Path, *, base_dir: Path | None = None) -> ModelSpec:
    """Load a ModelSpec from a `.json` declarative file, a `.py` file (`path.py[:factory]`), or dotted module."""
    ref_str = str(model_ref).strip()
    target_part, attr_name = _split_model_ref(ref_str)

    cand_path = Path(target_part)
    if not cand_path.is_absolute() and base_dir is not None:
        rel_cand = (base_dir / cand_path).resolve()
        if rel_cand.is_file():
            cand_path = rel_cand

    if cand_path.is_file():
        if cand_path.suffix.lower() == ".json":
            return load_model_spec_from_json(cand_path)
        if cand_path.suffix.lower() == ".py":
            mod_name = f"_causal_ssot_user_model_{hashlib.sha256(str(cand_path).encode('utf-8')).hexdigest()[:12]}"
            spec = importlib.util.spec_from_file_location(mod_name, str(cand_path))
            if spec is None or spec.loader is None:
                raise ImportError(f"Cannot load Python ModelSpec from {cand_path}")
            module = importlib.util.module_from_spec(spec)
            parent_dir = str(cand_path.parent)
            if parent_dir not in sys.path:
                sys.path.insert(0, parent_dir)
            spec.loader.exec_module(module)
        else:
            raise ValueError(f"Unsupported model file extension: {cand_path.suffix}")
    else:
        if base_dir is not None and str(base_dir) not in sys.path:
            sys.path.insert(0, str(base_dir))
        module = importlib.import_module(target_part)

    obj: Any = None
    if attr_name:
        obj = getattr(module, attr_name)
    else:
        for candidate_attr in ("build_spec", "MODEL_SPEC", "SPEC", "get_model_spec"):
            if hasattr(module, candidate_attr):
                obj = getattr(module, candidate_attr)
                break
        if obj is None:
            raise AttributeError(
                f"Module {target_part!r} must define build_spec(), MODEL_SPEC, or SPEC (or specify ':attr')"
            )

    result = obj() if callable(obj) else obj
    if not isinstance(result, ModelSpec):
        raise TypeError(f"Model factory in {ref_str!r} returned {type(result).__name__}, expected ModelSpec")
    result.validate()
    return result


def load_propagator(
    project_or_config: Path | str | None = None,
    *,
    model_override: str | None = None,
    db_override: str | None = None,
    html_override: str | None = None,
    as_of_override: str | None = None,
) -> tuple[ProjectConfig, CausalPropagator]:
    """Convenience helper returning `(ProjectConfig, CausalPropagator)`."""
    cfg = load_project_config(
        project_or_config,
        model_override=model_override,
        db_override=db_override,
        html_override=html_override,
        as_of_override=as_of_override,
    )
    spec = load_model_spec(cfg.model_ref, base_dir=cfg.root_dir)
    prop = CausalPropagator(
        spec,
        root_dir=cfg.root_dir,
        db_path=cfg.db_path,
        exports_dir=cfg.exports_dir,
        docs_dirs=cfg.docs_dirs,
        workbench_path=cfg.html_output,
        read_only=cfg.read_only,
        read_only_note=cfg.read_only_note,
    )
    prop.build_config = cfg.build
    prop.glossary_path = cfg.glossary_path
    return cfg, prop
