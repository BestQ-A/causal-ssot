"""Tests for question-driven query tools (explain / sweep), read-only mode, and bring-your-own-engine hooks."""

from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from typing import Any, Mapping

from causal_ssot.propagator import CausalPropagator
from causal_ssot.query import explain, resolve_query, sweep
from causal_ssot.spec import (
    DomainSpec,
    EdgeSpec,
    FactSpec,
    GateSpec,
    MarginRule,
    ModelSpec,
    NodeSpec,
    RepairLeverRange,
    RepairOption,
)


def _calc_mix(p: Mapping[str, Any]) -> float:
    """Module-level Python equation so source-location lookup is deterministic."""
    return p["x"] * 2.0 - p["z"] * 4.0


def _spec(**overrides: Any) -> ModelSpec:
    base = dict(
        model_id="query-test",
        title="查询工具测试模型",
        default_as_of_date="2026-12-09",
        domains=(DomainSpec("perf", "性能域"), DomainSpec("cost", "成本域")),
        facts=(
            FactSpec("ops.audit_ok", "ops", "安全审计签章", True, "bool", "开关", source_ref="安全审计单", linked_nodes=("risk",), source_kind="spec_doc"),
        ),
        nodes=(
            NodeSpec("x", "主负载强度", "份", "exogenous", "perf", default_value=2.0),
            NodeSpec("z", "补偿档位", "档", "exogenous", "cost", default_value=0, choices=(0, 1, 2)),
            NodeSpec("noise", "环境噪声", "dB", "exogenous", "perf", default_value=1.0),
            NodeSpec("m1", "直接放大量", "分", "mediator", "perf", parents=("x",), expr="x * 3.0"),
            NodeSpec("m2", "补偿抵消量", "分", "mediator", "perf", parents=("x", "z"), equation=_calc_mix),
            NodeSpec(
                "risk",
                "终端风险指标",
                "分",
                "gate",
                "perf",
                parents=("m1", "m2"),
                expr="m1 + m2",
                formula_desc="直接放大量 + 补偿抵消量",
                gate=GateSpec("<=", 12.0, "终端风险门禁", "风险不得超过 12 分", MarginRule("relative", 0.1), source_kind="spec_doc", source_ref="风险控制规范"),
            ),
            NodeSpec(
                "cost",
                "补偿成本",
                "元",
                "gate",
                "cost",
                parents=("z",),
                expr="50.0 + z * 20.0",
                gate=GateSpec("<=", 80.0, "补偿成本门禁", "成本不得超过 80 元", MarginRule("none"), source_kind="user_decision", source_ref="成本预算拍板"),
            ),
            NodeSpec(
                "snr",
                "信噪比",
                "dB",
                "gate",
                "perf",
                parents=("noise",),
                expr="30.0 - noise * 5.0",
                gate=GateSpec(">=", 10.0, "信噪比门禁", "信噪比不得低于 10 dB", MarginRule("none"), source_kind="physics_identity", source_ref="信号解调信噪比下限"),
            ),
        ),
        edges=(
            EdgeSpec("x", "m1", "+"),
            EdgeSpec("x", "m2", "+"),
            EdgeSpec("z", "m2", "-"),
            EdgeSpec("m1", "risk", "+"),
            EdgeSpec("m2", "risk", "+"),
            EdgeSpec("z", "cost", "+"),
            EdgeSpec("noise", "snr", "-"),
        ),
        repair_space=(RepairLeverRange("z", (0, 1, 2)),),
    )
    base.update(overrides)
    return ModelSpec(**base)


class TestQueryTools(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.prop = CausalPropagator(_spec(), root_dir=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_resolve_query_chinese_keyword_and_id(self) -> None:
        self.assertEqual(resolve_query(self.prop, "风险")[0]["id"], "risk")
        self.assertEqual(resolve_query(self.prop, "cost")[0]["id"], "cost")
        self.assertEqual(resolve_query(self.prop, "审计")[0]["kind"], "fact")
        # Mixed-script tokens and CJK bigram fallback (query is not a substring of any title)
        self.assertEqual(resolve_query(self.prop, "终端门禁风险")[0]["id"], "risk")
        self.assertEqual(resolve_query(self.prop, "cost补偿")[0]["id"], "cost")

    def test_explain_node_dossier_and_factor_gap_check(self) -> None:
        res = explain(self.prop, "终端风险", factors=["补偿", "环境噪声", "ADC位深", "审计"])
        self.assertTrue(res["ok"])
        self.assertEqual(res["id"], "risk")
        self.assertEqual(res["current"]["value"], 10.0)
        self.assertTrue(res["gate"]["passed"])
        self.assertEqual([p["id"] for p in res["parents"]], ["m1", "m2"])
        top_levers = [r["lever"] for r in res["upstreamLevers"]["top"]]
        self.assertEqual(set(top_levers), {"x", "z"})
        self.assertNotIn("noise", top_levers)
        self.assertEqual(res["source"]["kind"], "expr")
        self.assertFalse(self.prop.db_path.exists(), "explain must never write to disk")

        status = {f["factor"]: f["status"] for f in res["factorCheck"]}
        self.assertEqual(status["补偿"], "modeled")
        self.assertEqual(status["环境噪声"], "not_upstream")
        self.assertEqual(status["ADC位深"], "not_found")
        self.assertEqual(status["审计"], "rule_only")
        self.assertTrue(any("建模缺口" in h for h in res["nextSteps"]))

    def test_explain_python_equation_source_location(self) -> None:
        res = explain(self.prop, "m2")
        src = res["source"]
        self.assertEqual(src["kind"], "python")
        self.assertTrue(src["file"].endswith("test_query.py"))
        self.assertIn("_calc_mix", src["preview"])
        self.assertGreater(src["endLine"], src["startLine"])

    def test_explain_fact_and_unknown_query(self) -> None:
        res = explain(self.prop, "ops.audit_ok")
        self.assertEqual(res["kind"], "fact")
        self.assertEqual(res["linkedNodes"][0]["id"], "risk")
        miss = explain(self.prop, "完全不存在的东西xyz")
        self.assertFalse(miss["ok"])

    def test_sweep_numeric_boundary_safe_interval_and_probe_compensation(self) -> None:
        # risk = 3x + 2x - 4z = 5x at z=0 -> passes while x <= 2.4
        res = sweep(self.prop, "主负载", values=[4.0], points=9)
        self.assertEqual(res["lever"]["id"], "x")
        risk_bounds = [b for b in res["boundaries"] if b["gate"] == "risk"]
        self.assertEqual(len(risk_bounds), 1)
        self.assertTrue(risk_bounds[0]["failsAbove"])
        self.assertAlmostEqual(risk_bounds[0]["threshold"], 2.4, places=3)
        self.assertAlmostEqual(res["safeInterval"]["high"], 2.4, places=3)

        probe = res["probes"][0]
        self.assertIn("不可直接接受", probe["verdict"])
        comps = probe["newlyFailing"][0]["compensations"]
        self.assertGreaterEqual(len(comps), 1)
        for c in comps:
            self.assertNotIn("x", c["patch"], "compensation must not simply revert the probed lever")

    def test_sweep_integer_and_discrete_levers(self) -> None:
        res_z = sweep(self.prop, "z")
        safe = res_z["safeInterval"]["safeValues"]
        self.assertIn(0, safe)
        self.assertIn(1, safe)
        self.assertNotIn(2, safe)  # cost = 90 > 80


class TestReadOnlyAndExternalEngineHooks(unittest.TestCase):
    def test_read_only_blocks_writes_but_allows_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            prop = CausalPropagator(_spec(), root_dir=Path(tmp), read_only=True, read_only_note="请用 legacy.py --apply 写入")
            state = prop.read_state()  # auto_init must NOT create a DB in read-only mode
            self.assertEqual(state["rev"], 1)
            self.assertFalse(prop.db_path.exists())
            self.assertTrue(explain(prop, "risk")["ok"])
            self.assertTrue(prop.simulate({"x": 3.0})["ok"])
            for call in (
                lambda: prop.commit({"x": 3.0}),
                lambda: prop.init_db(),
                lambda: prop.migrate(),
            ):
                with self.assertRaises(PermissionError) as ctx:
                    call()
                self.assertIn("legacy.py --apply", str(ctx.exception))
            self.assertFalse(prop.db_path.exists())

    def test_external_evaluator_detectors_and_fix_suggester(self) -> None:
        def ext_eval(do: Mapping[str, Any]) -> dict[str, Any]:
            x = float(do.get("x", 2.0))
            z = int(do.get("z", 0))
            noise = float(do.get("noise", 1.0))
            values = {
                "x": x, "z": z, "noise": noise,
                "m1": x * 3.0, "m2": x * 2.0 - z * 4.0,
                "risk": 5.0 * x - 4.0 * z, "cost": 50.0 + z * 20.0, "snr": 30.0 - noise * 5.0,
            }
            gates = {
                "risk": {"value": values["risk"], "passed": values["risk"] <= 12.0, "margin": 12.0 - values["risk"],
                         "gate_name_zh": "外部引擎风险门禁", "domain_zh": "外部性能域", "tier_status": "target_met"},
            }
            return {"values": values, "gates": gates, "engine": "legacy"}

        def detector(ctx: Any) -> list[dict[str, Any]]:
            if ctx.values["risk"] > 12.0:
                return [{
                    "issue_id": "gate_violation::risk",
                    "issue_type": "gate_violation",
                    "severity": "critical",
                    "title_zh": "【外部引擎】风险超限",
                    "domain_zh": "外部性能域",
                    "causal_chain_zh": "负载 → 风险",
                    "affected_node_id": "risk",
                    "counterfactual_fixes": [{"label_zh": "提升补偿档位", "patch": {"z": 2}, "rationale_zh": "抵消负载"}],
                }]
            return []

        def suggester(engine: Any, current_do: Mapping[str, Any], gate_id: str) -> list[RepairOption]:
            return [RepairOption("外部建议：降负载", {"x": 1.0}, "来自旧引擎")] if gate_id == "risk" else []

        spec = _spec(
            external_evaluator=ext_eval,
            issue_detectors=(detector,),
            gate_fix_suggester=suggester,
            builtin_gate_issues=False,
        )
        with tempfile.TemporaryDirectory() as tmp:
            prop = CausalPropagator(spec, root_dir=Path(tmp))
            ev = prop.model.evaluate({"x": 3.0})
            self.assertEqual(ev["gates"]["risk"]["gate_name"], "外部引擎风险门禁")
            self.assertEqual(ev["gates"]["risk"]["tier_status"], "target_met")
            self.assertEqual(ev["engine"], "legacy")
            # cost gate missing from external gates -> computed from GateSpec fallback
            self.assertTrue(ev["gates"]["cost"]["passed"])

            sim = prop.simulate({"x": 3.0})
            issues = {i["issue_id"]: i for i in sim["activeIssues"]}
            self.assertEqual(list(issues), ["gate_violation::risk"], "builtin gate issues must be disabled")
            iss = issues["gate_violation::risk"]
            self.assertEqual(iss["title"], "【外部引擎】风险超限")
            self.assertEqual(iss["domain_title"], "外部性能域")
            self.assertEqual(iss["counterfactual_fixes"][0]["label"], "提升补偿档位")

            fixes = prop.model.suggest_fixes_for_gate({"x": 3.0, "z": 0, "noise": 1.0}, "risk")
            self.assertIn("外部建议：降负载", [f["label"] for f in fixes])


if __name__ == "__main__":
    unittest.main()
