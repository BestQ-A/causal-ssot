"""Unit tests for causal_ssot core Pearlian SCM DAG engine and safe expression compiler."""

from __future__ import annotations

import unittest

from causal_ssot.dag_engine import StructuralCausalModel
from causal_ssot.safe_expr import UnsafeExpressionError, compile_safe_expr, expr_to_js
from causal_ssot.spec import (
    ConfounderSpec,
    DomainSpec,
    EdgeSpec,
    GateSpec,
    MarginRule,
    ModelSpec,
    NodeSpec,
    RepairLeverRange,
    RepairOption,
    ScenarioSpec,
    TornadoPerturbation,
)


def _build_diamond_spec() -> ModelSpec:
    """Two-path diamond DAG X -> (M1, M2) -> Y with a compensating lever Z -> M2."""
    return ModelSpec(
        model_id="test-diamond",
        title="双路径因果测试模型",
        domains=(
            DomainSpec("d1", "主路径域"),
            DomainSpec("d2", "补偿控制域"),
        ),
        nodes=(
            NodeSpec("x", "主输入杠杆", "份", "exogenous", "d1", default_value=2.0, choices=(1.0, 2.0, 4.0)),
            NodeSpec("z", "补偿杠杆", "档", "exogenous", "d2", default_value=0.0, choices=(0.0, 1.0, 2.0)),
            NodeSpec("m1", "直接放大中介", "分", "mediator", "d1", parents=("x",), expr="x * 3.0"),
            NodeSpec("m2", "补偿抵消中介", "分", "mediator", "d2", parents=("x", "z"), expr="x * 2.0 - z * 4.0"),
            NodeSpec(
                "y",
                "终端风险指标",
                "分",
                "gate",
                "d1",
                parents=("m1", "m2"),
                expr="m1 + m2",
                gate=GateSpec(
                    "<=",
                    12.0,
                    "终端风险门禁",
                    "终端总分不得超过 12 分",
                    MarginRule("relative", 0.15),
                    source_kind="spec_doc",
                    source_ref="test_core_engine 风险规范",
                ),
            ),
            NodeSpec(
                "cost",
                "控制成本指标",
                "元",
                "gate",
                "d2",
                parents=("z",),
                expr="50.0 + z * 20.0",
                gate=GateSpec(
                    "<=",
                    80.0,
                    "控制成本门禁",
                    "成本不得超过 80 元",
                    MarginRule("absolute", 10.0, "元"),
                    source_kind="user_decision",
                    source_ref="test_core_engine 成本预算拍板",
                ),
            ),
        ),
        edges=(
            EdgeSpec("x", "m1", "+", "线性放大"),
            EdgeSpec("x", "m2", "+", "伴生负载"),
            EdgeSpec("z", "m2", "-", "补偿对冲"),
            EdgeSpec("m1", "y", "+", "主路径汇总"),
            EdgeSpec("m2", "y", "+", "旁路汇总"),
            EdgeSpec("z", "cost", "+", "补偿开销"),
        ),
        repair_space=(
            RepairLeverRange("x", (1.0, 2.0, 4.0), cost_weight=2.0),
            RepairLeverRange("z", (0.0, 1.0, 2.0), cost_weight=1.0),
        ),
        scenarios=(
            ScenarioSpec("base", "基线场景", "默认状态", {}),
            ScenarioSpec("push_x", "拉高主输入引发违约", "x=4 未补偿", {"x": 4.0}),
        ),
        tornado_perturbations=(
            TornadoPerturbation("x", 4.0, "x: 2 → 4"),
            TornadoPerturbation("z", 2.0, "z: 0 → 2"),
        ),
        confounders=(
            ConfounderSpec("测试混杂", "X ← U → Y", "模拟注册混杂因素"),
        ),
    )


class TestCoreDagEngine(unittest.TestCase):
    def test_acyclic_validation_rejects_cycle(self) -> None:
        cyclic = ModelSpec(
            model_id="cyclic",
            title="有环模型",
            domains=(DomainSpec("d", "域"),),
            nodes=(
                NodeSpec("a", "A", "", "mediator", "d", parents=("b",), expr="b + 1"),
                NodeSpec("b", "B", "", "mediator", "d", parents=("a",), expr="a + 1"),
            ),
            edges=(EdgeSpec("b", "a"), EdgeSpec("a", "b")),
        )
        with self.assertRaisesRegex(ValueError, "cycle"):
            StructuralCausalModel(cyclic)

    def test_extra_edge_outside_parents_rejected_and_empty_verdict_slot_validated(self) -> None:
        from causal_ssot.spec import DocumentSlotSpec

        extra_edge = ModelSpec(
            model_id="extra-edge",
            title="多余反向边模型",
            domains=(DomainSpec("d", "域"),),
            nodes=(
                NodeSpec("a", "A", "", "exogenous", "d", default_value=1),
                NodeSpec("b", "B", "", "mediator", "d", parents=("a",), expr="a + 1"),
            ),
            edges=(EdgeSpec("a", "b"), EdgeSpec("b", "a")),
        )
        with self.assertRaisesRegex(ValueError, "does not match child.parents"):
            extra_edge.validate()

        bad_slot = ModelSpec(
            model_id="bad-slot",
            title="无效槽位结论引用",
            domains=(DomainSpec("d", "域"),),
            nodes=(NodeSpec("a", "A", "", "exogenous", "d", default_value=1),),
            edges=(),
            document_slots=(DocumentSlotSpec("s1", "docs/x.md", "human_guarded", "verdict.missing", "t", ("a",)),),
        )
        with self.assertRaisesRegex(ValueError, "unknown verdict_id"):
            bad_slot.validate()

    def test_strict_parent_scope_isolation(self) -> None:
        # 1. Safe expr referencing undeclared sibling fails at compile time
        with self.assertRaises(UnsafeExpressionError):
            compile_safe_expr("x + secret_node", allowed_names=("x",))

        # 2. Python equation trying to read undeclared sibling raises KeyError at runtime
        bad_py = ModelSpec(
            model_id="bad-scope",
            title="作用域越界模型",
            domains=(DomainSpec("d", "域"),),
            nodes=(
                NodeSpec("a", "A", "", "exogenous", "d", default_value=1),
                NodeSpec("b", "B", "", "exogenous", "d", default_value=2),
                NodeSpec("c", "C", "", "mediator", "d", parents=("a",), equation=lambda p: p["a"] + p["b"]),
            ),
            edges=(EdgeSpec("a", "c"),),
        )
        scm = StructuralCausalModel(bad_py)
        with self.assertRaises(KeyError):
            scm.evaluate()

    def test_safe_expr_rejects_unsafe_constructs_and_transpiles_js(self) -> None:
        for bad in (
            "__import__('os').system('echo hi')",
            "x.__class__",
            "(lambda a: a)(1)",
            "open('foo')",
        ):
            with self.assertRaises(UnsafeExpressionError):
                compile_safe_expr(bad, allowed_names=("x",))

        fn = compile_safe_expr("round(max(x, 1) * 2.5 if flag else min(x, 10), 2)", allowed_names=("x", "flag"))
        self.assertEqual(fn({"x": 3, "flag": True}), 7.5)
        self.assertEqual(fn({"x": 12, "flag": False}), 10)
        js = expr_to_js("round(max(x, 1) * 2.5 if flag else min(x, 10), 2)", allowed_names=("x", "flag"))
        self.assertIn("Math.max", js)
        self.assertIn('p["x"]', js)

    def test_pearl_do_mediator_graph_surgery(self) -> None:
        scm = StructuralCausalModel(_build_diamond_spec())
        # Baseline: x=2, z=0 -> m1=6, m2=4, y=10 (pass <= 12)
        base = scm.evaluate()
        self.assertEqual(base["values"]["y"], 10.0)
        self.assertTrue(base["all_gates_passed"])

        # Surgery on mediator m1=0 cuts edge x -> m1 even when x=4!
        surg = scm.evaluate({"x": 4.0, "m1": 0.0})
        self.assertEqual(surg["values"]["m1"], 0.0)
        self.assertEqual(surg["values"]["m2"], 8.0)
        self.assertEqual(surg["values"]["y"], 8.0)
        self.assertTrue(surg["all_gates_passed"])

    def test_pse_mediation_decomposition(self) -> None:
        scm = StructuralCausalModel(_build_diamond_spec())
        pse = scm.decompose_path_effects("x", "y", 2.0, 4.0)
        # Total effect: x=2 -> y=10; x=4 -> y=20 (+10)
        # Path x->m1->y contributes +6; path x->m2->y contributes +4
        self.assertAlmostEqual(pse["total_causal_effect"], 10.0, places=5)
        self.assertEqual(len(pse["paths"]), 2)
        deltas = {tuple(item["path"]): item["path_specific_delta"] for item in pse["paths"]}
        self.assertAlmostEqual(deltas[("x", "m1", "y")], 6.0, places=5)
        self.assertAlmostEqual(deltas[("x", "m2", "y")], 4.0, places=5)

    def test_compare_interventions_and_auto_counterfactual_solver(self) -> None:
        scm = StructuralCausalModel(_build_diamond_spec())
        cmp_res = scm.compare_interventions({}, {"x": 4.0})
        self.assertEqual(cmp_res["collateral_violations"], ["y"])
        self.assertEqual(cmp_res["newly_closed_gates"], [])

        # Automatic counterfactual solver finds fixes for violated gate y (at x=4, z=0 -> y=20 > 12)
        fixes = scm.suggest_fixes_for_gate({"x": 4.0, "z": 0.0}, "y", max_fixes=3)
        self.assertGreaterEqual(len(fixes), 1)
        for fix in fixes:
            check = scm.evaluate({"x": 4.0, "z": 0.0, **fix["patch"]})
            self.assertTrue(check["gates"]["y"]["passed"])
        # Joint feasible solutions exist across repair_space
        feasible = scm.solve_feasible_interventions({"x": 4.0, "z": 0.0})
        self.assertGreaterEqual(len(feasible), 1)
        for sol in feasible:
            self.assertTrue(scm.evaluate(sol["do"])["all_gates_passed"])

    def test_tornado_topology_and_schema_export(self) -> None:
        scm = StructuralCausalModel(_build_diamond_spec())
        tornado = scm.compute_tornado_sensitivity()
        self.assertEqual(len(tornado), 2)
        by_lever = {r["lever"]: r for r in tornado}
        self.assertEqual(by_lever["x"]["violated_gate_count"], 1)
        self.assertEqual(by_lever["z"]["violated_gate_count"], 1)
        # z=2 impacts BOTH y (-8/12) and cost (+40/80) so normalized_impact(z) > normalized_impact(x)
        self.assertEqual(tornado[0]["lever"], "z")
        self.assertGreater(tornado[0]["normalized_impact"], tornado[1]["normalized_impact"])

        topo = scm.analyze_causal_topology()
        self.assertEqual(len(topo["confounders"]), 1)

        schema = scm.export_schema()
        self.assertTrue(schema["client_expr_eval_supported"])
        self.assertEqual(len(schema["nodes"]), 6)
        self.assertEqual(len(schema["scenarios"]), 2)


if __name__ == "__main__":
    unittest.main()
