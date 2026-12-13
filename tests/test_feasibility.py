"""Finite search distinguishes an empty feasible set from an exhausted budget."""
from contextlib import redirect_stdout
from dataclasses import asdict, replace
import io
import json
from pathlib import Path
import tempfile
import unittest

from causal_ssot.cli import main
from causal_ssot.feasibility import feasibility
from causal_ssot.mcp_server import handle_jsonrpc_request
from causal_ssot.propagator import CausalPropagator
from causal_ssot.spec import DomainSpec, EdgeSpec, FactSpec, GateSpec, ModelSpec, NodeSpec, RepairLeverRange


def _gate(limit, op, name):
    return GateSpec(op, limit, name, "Fixture", source_kind="model_assumption", source_ref="fixture")


def _spec():
    return ModelSpec(
        model_id="budget", title="Time budget", domains=(DomainSpec("perf", "Performance"),),
        facts=(FactSpec("obs.time", "telemetry", "Time", 63.0, "float", "s",
                        source_kind="model_assumption", source_ref="fixture",
                        bound_lever_id="measured", linked_nodes=("margin",)),),
        nodes=(
            NodeSpec("deadline", "Deadline", "s", "exogenous", "perf", default_value=90, min_value=45, max_value=999),
            NodeSpec("measured", "Time", "s", "exogenous", "perf", default_value=63.0),
            NodeSpec("delay", "Delay", "s", "exogenous", "perf", default_value=24),
            NodeSpec("margin", "Margin", "s", "gate", "perf", parents=("deadline", "measured"),
                     expr="deadline - measured", gate=_gate(20, ">=", "Reserve")),
            NodeSpec("cap", "Cap", "s", "gate", "perf", parents=("deadline", "delay"),
                     expr="deadline + delay", gate=_gate(120, "<=", "Upper bound")),
            NodeSpec("extra", "Extra", "s", "gate", "perf", parents=("deadline",),
                     expr="deadline", gate=_gate(45, ">=", "Redundant")),
        ),
        edges=(EdgeSpec("deadline", "margin"), EdgeSpec("measured", "margin", "-"),
               EdgeSpec("deadline", "cap"), EdgeSpec("delay", "cap"), EdgeSpec("deadline", "extra")),
        repair_space=(RepairLeverRange("deadline", (80, 90, 105)), RepairLeverRange("delay", (24, 15))),
    )


class FeasibilityTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.prop = CausalPropagator(_spec(), root_dir=self.root, read_only=True)
        self.domain = ("deadline", 45, 999)

    def test_exhaustive_integer_conflict_and_replayable_witnesses(self):
        baseline = feasibility(self.prop, integers=self.domain)
        self.assertEqual(baseline["feasibleIntervals"], [[83, 96]])
        self.assertEqual(baseline["status"], "feasible")
        res = feasibility(self.prop, integers=self.domain, fixed={"obs.time": 85})
        self.assertEqual(res["evaluated"], 955)
        self.assertEqual(res["status"], "infeasible_in_domain")
        self.assertEqual(res["gateIntervals"]["margin"], [[105, 999]])
        self.assertEqual(res["gateIntervals"]["cap"], [[45, 96]])
        self.assertEqual(res["conflict"]["gates"], ["cap", "margin"])
        self.assertEqual(res["conflict"]["requirements"]["cap"]["limit"], 120)
        for gid, patch in res["conflict"]["witnessWithoutGate"].items():
            replay = self.prop.model.evaluate({**res["fixedInputs"], **patch})
            self.assertEqual([k for k, g in replay["gates"].items() if not g["passed"]], [gid])
        self.assertEqual(res["pendingConfirmation"]["facts"], ["deadline", "delay", "obs.time"])
        self.assertFalse(self.prop.db_path.exists())

    def test_truncated_search_and_late_joint_solution(self):
        fixed = {"obs.time": 85}
        partial = feasibility(self.prop, fixed=fixed, max_evals=5)
        self.assertEqual(partial["status"], "unknown")
        self.assertFalse(partial["complete"])
        self.assertIsNone(partial["conflict"])
        full = feasibility(self.prop, fixed=fixed, max_evals=6)
        self.assertTrue(full["complete"])
        self.assertEqual(full["witness"]["do"], {"deadline": 105, "delay": 15})
        locked = feasibility(self.prop, fixed={**fixed, "delay": 24})
        self.assertEqual(locked["total"], 3)
        self.assertEqual(locked["status"], "infeasible_in_domain")

    def test_witness_before_cutoff_does_not_imply_complete_intervals(self):
        report = feasibility(self.prop, integers=self.domain, max_evals=40)
        self.assertEqual(report["status"], "feasible")
        self.assertFalse(report["complete"])
        self.assertNotIn("feasibleIntervals", report)
        self.assertEqual(report["witness"]["do"], {"deadline": 83})

    def test_nonmonotone_pass_regions(self):
        spec = _spec()
        altered = replace(spec.nodes[-1], expr="abs(deadline - 90)", gate=_gate(2, ">=", "Gap"))
        p = CausalPropagator(replace(spec, nodes=(*spec.nodes[:-1], altered)), root_dir=self.root)
        self.assertEqual(feasibility(p, integers=self.domain)["feasibleIntervals"], [[83, 88], [92, 96]])

    def test_invalid_scope_is_never_an_infeasibility_result(self):
        for args in (dict(integers=("margin", 1, 3)), dict(max_evals=0), dict(integers=("deadline", 90, 50)),
                     dict(fixed={"deadline": 90}, integers=self.domain), dict(fixed={"missing": 5}),
                     dict(fixed={"delay": 3.5}), dict(integers=("deadline", 44, 99)),
                     dict(fixed={"obs.time": float("nan")}), dict(fixed={"delay": 1, "deadline": 70})):
            with self.subTest(args=args), self.assertRaises(ValueError):
                feasibility(self.prop, **args)

    def test_single_gate_conflict_and_inclusive_boundary(self):
        res = feasibility(self.prop, integers=("deadline", 45, 82))
        self.assertEqual(res["conflict"]["gates"], ["margin"])
        self.assertEqual(res["gateIntervals"]["margin"], [])
        res = feasibility(self.prop, integers=("deadline", 83, 83))
        self.assertEqual(res["feasibleIntervals"], [[83, 83]])

    def test_refuse_disconnected_evidence_and_nonfinite_results(self):
        spec = _spec()
        stale = replace(spec, facts=(replace(spec.facts[0], bound_lever_id=None),))
        with self.assertRaisesRegex(ValueError, "binding"):
            feasibility(CausalPropagator(stale, root_dir=self.root))
        broken = replace(spec.nodes[-1], expr="1e309")
        invalid = replace(spec, nodes=(*spec.nodes[:-1], broken))
        with self.assertRaisesRegex(ValueError, "Non-finite"):
            feasibility(CausalPropagator(invalid, root_dir=self.root))

    def test_cli_matches_mcp_without_persisting_hypothesis(self):
        data = asdict(_spec())
        keys = ("model_id", "title", "domains", "nodes", "edges", "facts", "repair_space")
        (self.root / "causal_model.json").write_text(json.dumps({k: data[k] for k in keys}), encoding="utf-8")
        (self.root / ".causal-ssot.json").write_text('{"model":"causal_model.json"}', encoding="utf-8")
        p = CausalPropagator(_spec(), root_dir=self.root)
        p.init_db()
        p.commit({"delay": 25})
        before = p.db_path.read_bytes()
        output = io.StringIO()
        with redirect_stdout(output):
            code = main(["feasibility", "--project", str(self.root), "--integers", "deadline", "45", "120",
                         "--set", "obs.time=85", "--json"])
        self.assertEqual(code, 0, output.getvalue())
        result = json.loads(output.getvalue())
        self.assertEqual(result["gateIntervals"]["cap"], [[45, 95]])
        msg = handle_jsonrpc_request({
            "id": 1, "method": "tools/call", "params": {
                "name": "causal_feasibility", "arguments": {
                    "project_dir": str(self.root), "fixed": {"obs.time": 85},
                    "integers": {"lever": "deadline", "lower": 45, "upper": 120},
                },
            },
        })
        self.assertEqual(json.loads(msg["result"]["content"][0]["text"]), result)
        self.assertEqual(before, p.db_path.read_bytes())
