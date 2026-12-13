"""Observation wiring must survive SQLite round trips, including upgrades."""
from contextlib import redirect_stdout
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import tempfile
import unittest

from causal_ssot.cli import _format_top_fix, main
from causal_ssot.mcp_server import _compact_issue, tool_causal_simulate
from causal_ssot.propagator import CausalPropagator
from causal_ssot.query import explain
from causal_ssot.spec import DomainSpec, EdgeSpec, FactSpec, GateSpec, ModelSpec, NodeSpec, RepairLeverRange, RepairOption


def _spec(*, bound=True, expr="deadline - measured"):
    return ModelSpec(
        model_id="duration", title="Duration", domains=(DomainSpec("perf", "Performance"),),
        facts=(FactSpec(
            "obs.duration", "telemetry", "Observed duration", 63.0, "float", "s",
            source_kind="spec_doc", source_ref="fixture", linked_nodes=("margin",),
            bound_lever_id="measured" if bound else None,
        ),),
        nodes=(
            NodeSpec("deadline", "Deadline", "s", "exogenous", "perf", default_value=90),
            NodeSpec("measured", "Measurement", "s", "exogenous", "perf", default_value=10.0),
            NodeSpec("margin", "Margin", "s", "gate", "perf", parents=("deadline", "measured"),
                     expr=expr, gate=GateSpec(">=", 20, "Reserve", "Test budget",
                                             source_ref="fixture", source_kind="spec_doc")),
        ),
        edges=(EdgeSpec("deadline", "margin"), EdgeSpec("measured", "margin", "-")),
    )


class FactBindingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def test_cli_and_mcp_audit_unbound_observation(self):
        spec = _spec(bound=False)
        data = asdict(spec)
        model = {k: data[k] for k in ("model_id", "title", "domains", "nodes", "edges", "facts")}
        (self.root / "causal_model.json").write_text(json.dumps(model), encoding="utf-8")
        (self.root / ".causal-ssot.json").write_text('{"model":"causal_model.json"}', encoding="utf-8")
        CausalPropagator(spec, root_dir=self.root).init_db()
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["check", "--project", str(self.root), "--json", "--strict"])
        self.assertEqual(code, 2)
        check = next(c for c in json.loads(output.getvalue())["checks"] if c["name"] == "fact_bindings")
        sim = tool_causal_simulate(project_dir=str(self.root), patch={"obs.duration": 85})
        self.assertIn("obs.duration", check["warnings"][0])
        self.assertEqual(sim["bindingWarnings"], check["warnings"])

    def test_single_writer_dry_run_and_durable_gate_flip(self):
        p = CausalPropagator(_spec(), root_dir=self.root)
        patch = {"obs.duration": 85}
        sim = p.simulate(patch)
        self.assertFalse(p.db_path.exists())
        self.assertEqual(sim["bindingWarnings"], [])
        self.assertEqual(sim["collateralViolations"], ["margin"])
        self.assertEqual([(n["before"], n["after"]) for n in sim["impactedNodes"]
                          if n["node_id"] == "margin"], [(27, 5)])
        p.init_db()
        self.assertNotIn("measured", p.read_state()["facts"])
        self.assertEqual(explain(p, "margin", factors=["obs.duration"])["factorCheck"][0]["status"], "modeled")
        p.commit(patch)
        reopened = CausalPropagator(_spec(), root_dir=self.root)
        self.assertEqual(reopened.read_state()["gates"]["margin"]["value"], 5)
        self.assertEqual(reopened.simulate({"obs.duration": 63})["newlyClosedGates"], ["margin"])

    def test_metadata_only_and_unused_parent_are_distinct(self):
        for spec, detail in [(_spec(bound=False), "metadata only"),
                             (_spec(expr="deadline - 63"), "no equation path")]:
            with self.subTest(detail=detail):
                p = CausalPropagator(spec, root_dir=self.root)
                sim = p.simulate({"obs.duration": 85})
                self.assertIn(detail, sim["bindingWarnings"][0])
                self.assertTrue(sim["allGatesPassed"])
        p = CausalPropagator(_spec(expr="deadline - min(measured, 60)"), root_dir=self.root)
        self.assertEqual(p.simulate({"obs.duration": 85})["bindingWarnings"], [])

    def test_partial_repair_exposes_other_failures_and_does_not_hide_safe_choice(self):
        spec = _spec()
        cap = NodeSpec("cap", "Upper bound", "s", "gate", "perf", parents=("deadline",),
                       expr="deadline", gate=GateSpec("<=", 110, "Cap", "Test cap",
                                                     source_ref="fixture", source_kind="spec_doc"))
        spec = replace(spec, nodes=(*spec.nodes, cap), edges=(*spec.edges, EdgeSpec("deadline", "cap")),
                       gate_repairs={"margin": (RepairOption("Raise deadline", {"deadline": 120}),)})
        p = CausalPropagator(spec, root_dir=self.root)
        issue = p.simulate({"obs.duration": 85})["newlyOpenedIssues"][0]
        fix = _compact_issue(issue)["counterfactual_fixes"][0]
        self.assertFalse(fix["all_gates_passed"])
        self.assertEqual(fix["remaining_failed_gates"], ["cap"])
        self.assertIn("cap", _format_top_fix(issue))
        safer = replace(spec, repair_space=(RepairLeverRange("deadline", (105,)),))
        model = CausalPropagator(safer, root_dir=self.root).model
        best = model.suggest_fixes_for_gate({"measured": 85}, "margin", max_fixes=1)
        self.assertEqual(best[0]["patch"], {"deadline": 105})
        self.assertTrue(best[0]["all_gates_passed"])

    def test_reject_competing_or_endogenous_binding(self):
        spec = _spec()
        f = spec.facts[0]
        with self.assertRaisesRegex(ValueError, "Multiple facts"):
            replace(spec, facts=(f, replace(f, fact_id="other"))).validate()
        with self.assertRaisesRegex(ValueError, "exogenous"):
            replace(spec, facts=(replace(f, bound_lever_id="margin"),)).validate()

    def test_migration_preserves_measurement_and_retires_implicit_writer(self):
        old = CausalPropagator(_spec(bound=False), root_dir=self.root)
        old.init_db()
        old.commit({"obs.duration": 66})
        p = CausalPropagator(_spec(), root_dir=self.root)
        self.assertTrue(p.binding_warnings(p.read_state()["facts"]))
        with self.assertRaisesRegex(ValueError, "run migrate"):
            p.simulate({"obs.duration": 85})
        p.migrate(dry_run=True)
        self.assertEqual(p.read_state()["facts"]["measured"]["bound_lever_id"], "measured")
        p.migrate()
        state = p.read_state()
        self.assertEqual(state["facts"]["measured"]["value"], 10)
        self.assertIsNone(state["facts"]["measured"]["bound_lever_id"])
        self.assertEqual(state["gates"]["margin"]["value"], 24)
        self.assertEqual(p.simulate({"obs.duration": 85})["collateralViolations"], ["margin"])
        self.assertFalse(p.binding_warnings(state["facts"]))
