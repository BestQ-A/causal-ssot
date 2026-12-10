"""Tests for the five programmatic anti-data-drift mechanisms in causal-ssot:

1. Build Manifest hash lock (`causal-ssot build` / `check --build-only`)
2. Strong provenance schema (`source_kind` / `source_ref` / `floor_limit` / `model_assumption`)
3. Single lexicon (`glossary.json`) + guard against duplicated banned lists in code
4. Pure-function gate wording (`format_gate_status`) + dimensional-invariant property tests
5. Runtime static-snapshot stale self-check (`build_info.js` + `/api/causal/build-info` + Playwright)
"""

from __future__ import annotations

from contextlib import closing
import json
import os
from pathlib import Path
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.request

from causal_ssot.build import (
    BuildStep,
    check_build,
    order_steps,
    parse_build_config,
    run_build,
)
from causal_ssot.dag_engine import StructuralCausalModel
from causal_ssot.gate_text import (
    PENDING_CONFIRMATION_LABEL,
    TIER_STATES,
    foreign_numbers,
    format_gate_status,
    format_gate_status_all_tiers,
)
from causal_ssot.html_renderer import build_workbench_html
from causal_ssot.lexicon import load_lexicon
from causal_ssot.loader import load_project_config, load_propagator
from causal_ssot.mcp_server import tool_causal_status
from causal_ssot.propagator import CausalPropagator
from causal_ssot.query import explain
from causal_ssot.server import create_server
from causal_ssot.spec import (
    DomainSpec,
    EdgeSpec,
    FactSpec,
    GateSpec,
    MarginRule,
    ModelSpec,
    NodeSpec,
)
from causal_ssot.ui_verifier import verify_workbench_ui

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_tiered_spec(*, gate_overrides: dict | None = None, fact_overrides: dict | None = None) -> ModelSpec:
    """Small heterogeneous model with hard gate, dual-tier (target+floor) gate, challenge-only gate, and assumption."""
    g_ovr = gate_overrides or {}
    f_ovr = fact_overrides or {}

    dual_gate = GateSpec(
        **{
            "comparator": "<=",
            "limit": 10.0,
            "name": "主误差双档门禁",
            "rationale": "挑战 10 ppm，底线 25 ppm",
            "margin_rule": MarginRule("relative", 0.1),
            "source_kind": "user_decision",
            "source_ref": "2026-12-10 评审纪要 §2.1",
            "floor_limit": 25.0,
            "floor_source_kind": "spec_doc",
            "floor_source_ref": "PRD-v3 §4.2 交付底线",
            **(g_ovr.get("dual_err") or {}),
        }
    )
    challenge_gate = GateSpec(
        **{
            "comparator": "<=",
            "limit": 0.05,
            "name": "峰值抖动挑战项",
            "rationale": "纯挑战目标，未设底线",
            "source_kind": "user_decision",
            "source_ref": "2026-12-10 评审纪要 §2.3（仅设挑战目标）",
            "floor_limit": None,
            "challenge_only": True,
            **(g_ovr.get("stretch_jitter") or {}),
        }
    )
    assumption_gate = GateSpec(
        **{
            "comparator": ">=",
            "limit": 85.0,
            "name": "一次通过率门禁",
            "rationale": "暂按工程经验估算，待客户正式确认",
            "source_kind": "model_assumption",
            "source_ref": "初版工程经验估算（待签字）",
            **(g_ovr.get("pass_rate") or {}),
        }
    )
    equal_floor_gate = GateSpec(
        comparator=">=",
        limit=90.0,
        name="双口径联合达标率",
        rationale="两档均要求 ≥ 90%",
        source_kind="spec_doc",
        source_ref="测试规范 §5.1",
        floor_limit=90.0,
        floor_source_kind="spec_doc",
        floor_source_ref="测试规范 §5.2 底线口径",
    )

    facts = (
        FactSpec(
            **{
                "fact_id": "ops.review_signed",
                "category": "governance",
                "label": "评审签字确认",
                "default": False,
                "value_type": "bool",
                "unit": "开关",
                "source_ref": "项目评审台账",
                "source_kind": "model_assumption",
                "linked_nodes": ("dual_err",),
                **(f_ovr.get("ops.review_signed") or {}),
            }
        ),
    )

    return ModelSpec(
        model_id="anti-drift-test",
        title="防漂移五项机制验证模型",
        default_as_of_date="2026-12-10",
        domains=(DomainSpec("acc", "精度域"), DomainSpec("qual", "质量域")),
        facts=facts,
        nodes=(
            NodeSpec("gain", "误差倍率", "x", "exogenous", "acc", default_value=1.0, choices=(0.5, 1.0, 2.0, 3.0), source_kind="spec_doc", source_ref="基准配置"),
            NodeSpec("quality", "工艺成熟度", "分", "exogenous", "qual", default_value=92.0, choices=(75.0, 92.0), source_kind="user_decision", source_ref="工艺基线"),
            NodeSpec("dual_err", "主误差", "ppm", "gate", "acc", parents=("gain",), expr="round(gain * 10.0, 4)", gate=dual_gate),
            NodeSpec("stretch_jitter", "峰值抖动", "%", "gate", "acc", parents=("gain",), expr="round(gain * 0.08, 4)", gate=challenge_gate),
            NodeSpec("pass_rate", "一次通过率", "%", "gate", "qual", parents=("quality",), expr="quality", gate=assumption_gate),
            NodeSpec("joint_rate", "双口径联合达标率", "%", "gate", "qual", parents=("quality",), expr="quality", gate=equal_floor_gate),
        ),
        edges=(
            EdgeSpec("gain", "dual_err", "+", "误差线性放大"),
            EdgeSpec("gain", "stretch_jitter", "+", "抖动线性放大"),
            EdgeSpec("quality", "pass_rate", "+", "良率直接映射"),
            EdgeSpec("quality", "joint_rate", "+", "联合达标率映射"),
        ),
        outcome_metrics=("dual_err", "stretch_jitter", "pass_rate", "joint_rate"),
    )


def _write_build_project(root: Path, *, glossary_entries: list[dict] | None = None, read_only: bool = False) -> Path:
    """Create a standalone manifest-driven JSON project with a full `build` pipeline."""
    root.mkdir(parents=True, exist_ok=True)
    (root / "data").mkdir(exist_ok=True)
    (root / "docs").mkdir(exist_ok=True)
    (root / "scripts").mkdir(exist_ok=True)

    (root / "data" / "bom.json").write_text(
        json.dumps({"unitPrice": 120.0, "qty": 3}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    (root / "scripts" / "gen_bom_doc.py").write_text(
        "import json\nfrom pathlib import Path\n"
        "d = json.loads(Path('data/bom.json').read_text(encoding='utf-8'))\n"
        "total = d['unitPrice'] * d['qty']\n"
        "Path('docs/bom_summary.md').write_text(f'# BOM 汇总\\n\\n总价：{total:.2f} 元\\n', encoding='utf-8')\n",
        encoding="utf-8",
    )
    (root / "docs" / "report.md").write_text(
        "# 系统摘要\n\n<!-- @embed causal:summary.gates -->\n待生成\n<!-- @endembed -->\n",
        encoding="utf-8",
    )

    glossary_path = root / "glossary.json"
    glossary_payload = glossary_entries if glossary_entries is not None else [
        {"termId": "custom_jargon", "canonicalZh": "正式交付口径", "bannedAliases": ["内部暗语ZZ"]}
    ]
    glossary_path.write_text(json.dumps(glossary_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    model_payload = {
        "model_id": "build_lock_demo",
        "title": "构建锁验证系统",
        "default_as_of_date": "2026-12-10",
        "domains": [{"domain_id": "perf", "title": "性能域"}],
        "nodes": [
            {
                "node_id": "load",
                "title": "负载系数",
                "unit": "倍",
                "role": "exogenous",
                "domain_id": "perf",
                "default_value": 1.0,
                "choices": [1.0, 2.0, 3.0],
                "source_kind": "user_decision",
                "source_ref": "基准工况设定",
            },
            {
                "node_id": "err_pct",
                "title": "主误差指标",
                "unit": "%",
                "role": "gate",
                "domain_id": "perf",
                "parents": ["load"],
                "expr": "round(load * 0.4, 3)",
                "gate": {
                    "comparator": "<=",
                    "limit": 0.6,
                    "name": "主误差门禁",
                    "rationale": "挑战 0.6%，底线 1.2%",
                    "source_kind": "user_decision",
                    "source_ref": "技术评审拍板 v1",
                    "floor_limit": 1.2,
                    "floor_source_kind": "spec_doc",
                    "floor_source_ref": "交付规格书 §3.1",
                },
            },
            {
                "node_id": "est_cost",
                "title": "估算成本",
                "unit": "千元",
                "role": "gate",
                "domain_id": "perf",
                "parents": ["load"],
                "expr": "round(load * 20.0, 2)",
                "gate": {
                    "comparator": "<=",
                    "limit": 50.0,
                    "name": "成本估算门禁",
                    "rationale": "初版模型假设预算",
                    "source_kind": "model_assumption",
                    "source_ref": "初版估算待确认",
                },
            },
        ],
        "edges": [
            {"parent": "load", "child": "err_pct", "polarity": "+", "mechanism": "负载拉升误差"},
            {"parent": "load", "child": "est_cost", "polarity": "+", "mechanism": "负载增加成本"},
        ],
        "facts": [
            {
                "fact_id": "ops.tentative_quote",
                "category": "procurement",
                "label": "临时估算单价",
                "default": 100.0,
                "value_type": "float",
                "unit": "元",
                "source_kind": "model_assumption",
                "source_ref": "暂估价，待正式报价单",
                "linked_nodes": ["est_cost"],
            }
        ],
        "outcome_metrics": ["err_pct", "est_cost"],
    }
    (root / "causal_model.json").write_text(json.dumps(model_payload, ensure_ascii=False, indent=2), encoding="utf-8")

    manifest = {
        "model": "causal_model.json",
        "db_path": ".causal_ssot/facts.sqlite",
        "exports_dir": ".causal_ssot",
        "html_output": ".causal_ssot/workbench.html",
        "docs_dirs": ["docs"],
        "glossary": "glossary.json",
        "read_only": read_only,
        "build": {
            "upstream_files": ["causal_model.json", "data/bom.json", "glossary.json"],
            "downstream_outputs": [
                ".causal_ssot/causal_facts_state.json",
                ".causal_ssot/causal_verdicts.json",
                ".causal_ssot/causal_issues.json",
                ".causal_ssot/workbench.html",
                "docs/*.md",
            ],
            "steps": [
                {"name": "gen_bom", "command": "{python} scripts/gen_bom_doc.py"},
                {"builtin": "export_snapshots", "after": ["gen_bom"]},
                {"builtin": "compile_embeds", "after": ["export_snapshots"]},
                {"builtin": "build_html", "after": ["compile_embeds"]},
            ],
            "manifest_path": ".causal_ssot/build_manifest.json",
        },
    }
    (root / ".causal-ssot.json").write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
    return root


class TestProvenanceAndPureGateWording(unittest.TestCase):
    def test_provenance_schema_rejects_unsourced_or_invalid_thresholds(self) -> None:
        # 1. Valid tiered spec (includes dual-tier, challenge_only, model_assumption, floor==target) passes
        spec = _make_tiered_spec()
        spec.validate()

        # 2. Missing / invalid source_kind on GateSpec
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"pass_rate": {"source_kind": ""}}).validate()
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"pass_rate": {"source_kind": "guessed_by_ai"}}).validate()

        # 3. Missing source_ref on GateSpec
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"pass_rate": {"source_ref": "   "}}).validate()

        # 4. Non-None floor_limit without floor_source_ref -> refused
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"dual_err": {"floor_source_ref": ""}}).validate()

        # 5. Non-None floor_limit with invalid floor_source_kind -> refused
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"dual_err": {"floor_source_kind": "unknown"}}).validate()

        # 6. challenge_only=True paired with a floor_limit -> refused
        with self.assertRaises(ValueError):
            _make_tiered_spec(
                gate_overrides={
                    "stretch_jitter": {
                        "challenge_only": True,
                        "floor_limit": 0.2,
                        "floor_source_kind": "spec_doc",
                        "floor_source_ref": "should_fail",
                    }
                }
            ).validate()

        # 7. Floor tighter than target -> refused (<= requires floor >= limit)
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"dual_err": {"floor_limit": 5.0}}).validate()

        # 7b. NaN / Inf / unsupported comparator / bool -> refused
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"dual_err": {"floor_limit": float("inf")}}).validate()
        with self.assertRaises(ValueError):
            _make_tiered_spec(gate_overrides={"pass_rate": {"comparator": "!="}}).validate()

        # 8. FactSpec missing source_kind or source_ref -> refused
        with self.assertRaises(ValueError):
            _make_tiered_spec(fact_overrides={"ops.review_signed": {"source_kind": ""}}).validate()
        with self.assertRaises(ValueError):
            _make_tiered_spec(fact_overrides={"ops.review_signed": {"source_ref": ""}}).validate()

    def test_tiers_and_model_assumption_pending_confirmation_in_api_and_explain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = _make_tiered_spec()
            prop = CausalPropagator(spec, root_dir=root, db_path=root / "facts.sqlite")
            prop.init_db()

            # Baseline: gain=1.0 -> dual_err=10 (target_met), stretch_jitter=0.08 > 0.05 (challenge_unmet, floor_passed=True)
            st = prop.read_state()
            self.assertEqual(st["gates"]["dual_err"]["tier_status"], "target_met")
            self.assertEqual(st["gates"]["stretch_jitter"]["tier_status"], "challenge_unmet")
            self.assertTrue(st["gates"]["stretch_jitter"]["floor_passed"])
            self.assertFalse(st["gates"]["stretch_jitter"]["passed"])

            # model_assumption surfaces pending confirmation label everywhere
            self.assertTrue(st["gates"]["pass_rate"]["needs_confirmation"])
            self.assertEqual(st["gates"]["pass_rate"]["confirmation_label"], PENDING_CONFIRMATION_LABEL)
            self.assertIn("pass_rate", st["summary"]["pendingConfirmationGates"])
            self.assertIn("ops.review_signed", st["summary"]["pendingConfirmationFacts"])

            # explain() carries status_text, provenance, and 待确认 before promotion
            exp_gate = explain(prop, "pass_rate")
            self.assertTrue(exp_gate["gate"]["needs_confirmation"])
            self.assertEqual(exp_gate["gate"]["confirmation_label"], PENDING_CONFIRMATION_LABEL)
            self.assertIn("badge", exp_gate["gate"]["status_text"])

            exp_fact_before = explain(prop, "ops.review_signed")
            self.assertTrue(exp_fact_before["current"]["needs_confirmation"])
            self.assertEqual(exp_fact_before["current"]["confirmation_label"], PENDING_CONFIRMATION_LABEL)

            # Promoting a model_assumption fact via commit(source_kind=...) clears 待确认
            prop.commit(
                {"ops.review_signed": True},
                reason="签字确认",
                source_kind="user_decision",
                source_ref="2026-12-10 正式签字单",
            )
            st_after = prop.read_state()
            self.assertNotIn("ops.review_signed", st_after["summary"]["pendingConfirmationFacts"])
            self.assertEqual(st_after["facts"]["ops.review_signed"]["source_kind"], "user_decision")
            exp_fact_after = explain(prop, "ops.review_signed")
            self.assertFalse(exp_fact_after["current"]["needs_confirmation"])

            # Legacy DB without source_kind column: read_state/simulate must NOT mutate schema and must fall back to spec provenance
            legacy_db = root / "legacy_no_sk.sqlite"
            shutil.copyfile(root / "facts.sqlite", legacy_db)
            with closing(sqlite3.connect(str(legacy_db))) as conn:
                conn.execute("CREATE TABLE facts_old AS SELECT fact_id, category, label, value_json, value_type, unit, source_ref, evidence_date, evidence_tier, bound_lever_id, updated_at, rev FROM facts")
                conn.execute("DROP TABLE facts")
                conn.execute("ALTER TABLE facts_old RENAME TO facts")
                conn.commit()
            prop_legacy = CausalPropagator(spec, root_dir=root, db_path=legacy_db)
            before_bytes = legacy_db.read_bytes()
            st_leg = prop_legacy.read_state(auto_init=False)
            prop_legacy.simulate({"gain": 2.0})
            self.assertEqual(legacy_db.read_bytes(), before_bytes, "Read path mutated legacy SQLite DB")
            self.assertEqual(st_leg["facts"]["gain"]["source_kind"], "spec_doc")
            self.assertFalse(st_leg["facts"]["gain"]["needs_confirmation"])

            # External evaluator tier_status must be preserved even when GateSpec also carries floor_limit
            base_spec = _make_tiered_spec()

            def _ext_eval(do):
                inner = StructuralCausalModel(base_spec).evaluate(do)
                inner["gates"]["joint_rate"]["value"] = 85.0
                inner["gates"]["joint_rate"]["passed"] = False
                inner["gates"]["joint_rate"]["tier_status"] = "floor_met"
                inner["gates"]["joint_rate"]["floor_passed"] = True
                return inner

            ext_spec = ModelSpec(**{**base_spec.__dict__, "external_evaluator": _ext_eval})
            ext_eval = StructuralCausalModel(ext_spec).evaluate()
            self.assertEqual(ext_eval["gates"]["joint_rate"]["tier_status"], "floor_met")
            self.assertTrue(ext_eval["gates"]["joint_rate"]["floor_passed"])

            # gain=2.0 -> dual_err=20 -> between target (10) and floor (25) -> floor_met
            sim_floor = prop.simulate({"gain": 2.0})
            self.assertEqual(sim_floor["afterGates"]["dual_err"]["tier_status"], "floor_met")
            self.assertTrue(sim_floor["afterGates"]["dual_err"]["floor_passed"])
            self.assertFalse(sim_floor["afterGates"]["dual_err"]["passed"])

            # gain=3.0 -> dual_err=30 -> exceeds floor (25) -> nogo
            sim_nogo = prop.simulate({"gain": 3.0})
            self.assertEqual(sim_nogo["afterGates"]["dual_err"]["tier_status"], "nogo")
            self.assertFalse(sim_nogo["afterGates"]["dual_err"]["floor_passed"])

    def test_gate_wording_dimensional_invariant_property_over_all_gates_and_tiers(self) -> None:
        """Property test: numbers in format_gate_status(gate) MUST strictly belong to that gate's own thresholds."""
        heterogeneous_gates = [
            {"comparator": "<=", "limit": 0.5, "floor_limit": 1.0, "unit": "%"},
            {"comparator": "<=", "limit": 0.1, "floor_limit": 0.15, "unit": "%"},
            {"comparator": "<=", "limit": 0.25, "floor_limit": 0.5, "unit": "%"},
            {"comparator": "<=", "limit": 0.005, "floor_limit": None, "challenge_only": True, "unit": "%"},
            {"comparator": "<=", "limit": 120.0, "floor_limit": 200.0, "unit": "ms"},
            {"comparator": ">=", "limit": 90.0, "floor_limit": 90.0, "unit": "%"},
            {"comparator": ">=", "limit": 160.0, "floor_limit": None, "challenge_only": False, "unit": "RPS"},
            {"comparator": "<=", "limit": 40.0, "floor_limit": None, "challenge_only": False, "unit": "千元"},
            {"comparator": "==", "limit": 0.0, "floor_limit": None, "challenge_only": False, "unit": "秒"},
            {"comparator": ">=", "limit": 24.5, "floor_limit": 18.0, "unit": "dB"},
        ]
        # Also include every gate from our test ModelSpec
        scm = StructuralCausalModel(_make_tiered_spec())
        eval_res = scm.evaluate()
        all_gates = heterogeneous_gates + list(eval_res["gates"].values())

        for idx, g in enumerate(all_gates):
            per_tier = format_gate_status_all_tiers(g)
            self.assertTrue(per_tier, f"Gate #{idx} returned empty tier map")
            for tier, wording in per_tier.items():
                self.assertIn(tier, TIER_STATES)
                bad = foreign_numbers(wording, g)
                self.assertEqual(
                    bad,
                    [],
                    f"Gate #{idx} ({g}) tier={tier} leaked foreign numbers {bad} in {wording}",
                )
            # Also verify every TIER_STATE passed directly never leaks foreign numbers
            for tier in TIER_STATES:
                wording = format_gate_status({**g, "tier_status": tier})
                self.assertEqual(foreign_numbers(wording, g), [])

        # Guard: core engine wording modules must not hardcode domain threshold literals like 0.50% / 1.00%
        hardcoded_re = re.compile(r"(?:0\.50%|1\.00%|≤\s*0\.50|≤\s*1\.00)")
        for mod_name in ("gate_text.py", "propagator.py", "compilers.py", "query.py"):
            src = (REPO_ROOT / "causal_ssot" / mod_name).read_text(encoding="utf-8")
            self.assertIsNone(hardcoded_re.search(src), f"Hardcoded threshold literal found in causal_ssot/{mod_name}")


class TestSingleLexiconAndNoDuplication(unittest.TestCase):
    def test_no_python_source_duplicates_default_glossary_banned_terms(self) -> None:
        """Single Lexicon guard: banned aliases from default_glossary.json must NOT be copied into .py files."""
        lex = load_lexicon(None)
        banned = lex.banned_terms
        self.assertGreater(len(banned), 0)
        for folder in ("causal_ssot", "tests"):
            for py_file in sorted((REPO_ROOT / folder).glob("*.py")):
                text = py_file.read_text(encoding="utf-8")
                leaked = [t for t in banned if t in text]
                self.assertEqual(
                    leaked,
                    [],
                    f"{py_file.relative_to(REPO_ROOT)} duplicates banned terms {leaked} from default_glossary.json",
                )

    def test_custom_glossary_scans_visible_html_only_and_supports_object_format(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            gpath = root / "glossary.json"
            # Test object format `{ "terms": [...] }`
            gpath.write_text(
                json.dumps(
                    {"terms": [{"termId": "x", "canonicalZh": "规范表述", "bannedAliases": ["禁止别名K"]}]},
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            lex = load_lexicon(gpath)
            # Inside <script> or <style> or <!-- comment --> must be ignored
            clean_html = (
                "<html><head><style>/* 禁止别名K */</style></head>"
                "<body><!-- 禁止别名K --><script>const s = '禁止别名K';</script><p>规范表述</p></body></html>"
            )
            self.assertEqual(lex.scan_html(clean_html), [])
            # Inline tag splitting cannot evade detection
            split_html = "<html><body><p>这里误用了<b>禁止</b>别名K</p></body></html>"
            self.assertEqual(len(lex.scan_html(split_html)), 1)
            # Visible prose hit must be reported with canonical replacement
            dirty_html = "<html><body><p>这里误用了禁止别名K</p></body></html>"
            hits = lex.scan_html(dirty_html)
            self.assertEqual(len(hits), 1)
            self.assertEqual(hits[0]["term"], "禁止别名K")
            self.assertEqual(hits[0]["canonical"], "规范表述")


class TestBuildManifestHashLockAndCli(unittest.TestCase):
    def _cli(self, proj: Path, *args: str) -> subprocess.CompletedProcess[str]:
        env = {**os.environ, "PYTHONPATH": str(REPO_ROOT), "PYTHONUTF8": "1"}
        return subprocess.run(
            [sys.executable, "-m", "causal_ssot.cli", *args],
            cwd=str(proj),
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
        )

    def test_topological_step_validation_and_readonly_restriction(self) -> None:
        # Cycle in `after` -> ValueError
        with self.assertRaises(ValueError):
            order_steps([BuildStep("a", command="echo a", after=("b",)), BuildStep("b", command="echo b", after=("a",))])
        # Unknown dependency -> ValueError
        with self.assertRaises(ValueError):
            order_steps([BuildStep("a", command="echo a", after=("missing",))])

        # SQL identifier injection via facts_table -> refused eagerly
        with tempfile.TemporaryDirectory() as td:
            with self.assertRaises(ValueError):
                parse_build_config(
                    {"facts_table": "facts UNION SELECT 1,2,3 --", "steps": [{"builtin": "build_html"}]},
                    root=Path(td),
                    default_db=Path(td) / "f.sqlite",
                    default_manifest_dir=Path(td),
                    read_only=False,
                )

        # Read-only project blocks command steps BEFORE running anything or writing build_info.js
        with tempfile.TemporaryDirectory() as td:
            proj = _write_build_project(Path(td) / "ro", read_only=True)
            cfg, prop = load_propagator(proj)
            res = run_build(prop, html_output=cfg.html_output, glossary_path=cfg.glossary_path)
            self.assertFalse(res["ok"])
            self.assertEqual(res["failedStep"], "gen_bom")
            self.assertIn("PermissionError", res["steps"][0].get("error", ""))
            self.assertFalse((proj / "docs" / "bom_summary.md").exists(), "read_only build executed command step!")
            self.assertFalse(cfg.build.build_info_path.exists(), "read_only build wrote build_info.js!")

        # Failed run_build (missing downstream file) must NOT write manifest, and check_build must NOT classify as clean
        with tempfile.TemporaryDirectory() as td:
            proj = _write_build_project(Path(td) / "missing_out")
            mpath = proj / ".causal-ssot.json"
            mdata = json.loads(mpath.read_text(encoding="utf-8"))
            mdata["build"]["downstream_outputs"].append("docs/never_created.md")
            mpath.write_text(json.dumps(mdata, ensure_ascii=False, indent=2), encoding="utf-8")
            cfg, prop = load_propagator(proj)
            prop.init_db()
            bres = run_build(prop, html_output=cfg.html_output, glossary_path=cfg.glossary_path)
            self.assertFalse(bres["ok"])
            self.assertFalse(bres["manifestWritten"])
            self.assertFalse(cfg.build.manifest_path.exists())
            chk = check_build(cfg.build, cfg.root_dir, glossary_path=cfg.glossary_path)
            self.assertFalse(chk["ok"])
            self.assertEqual(chk["classification"], "manifest_missing")

    def test_build_and_subsecond_drift_classification_via_cli(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            proj = _write_build_project(Path(td) / "proj")

            # Initialize DB first
            p_init = self._cli(proj, "init", "--json")
            self.assertEqual(p_init.returncode, 0, p_init.stderr or p_init.stdout)

            # Before build, check --build-only fails (no manifest yet)
            p_pre = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_pre.returncode, 2)
            self.assertFalse(json.loads(p_pre.stdout)["manifestExists"])

            # Run `causal-ssot build`
            p_build = self._cli(proj, "build", "--json")
            self.assertEqual(p_build.returncode, 0, p_build.stderr or p_build.stdout)
            bres = json.loads(p_build.stdout)
            self.assertTrue(bres["ok"])
            self.assertTrue(bres["manifestWritten"])
            self.assertEqual([s["name"] for s in bres["steps"]], ["gen_bom", "export_snapshots", "compile_embeds", "build_html"])
            self.assertTrue((proj / "docs" / "bom_summary.md").is_file())
            self.assertIn("360.00", (proj / "docs" / "bom_summary.md").read_text(encoding="utf-8"))

            # `check --build-only` must pass in < 1 second and classify as clean
            t0 = time.monotonic()
            cfg_fast = load_project_config(proj)
            fast_res = check_build(cfg_fast.build, cfg_fast.root_dir, glossary_path=cfg_fast.glossary_path)
            elapsed = time.monotonic() - t0
            self.assertTrue(fast_res["ok"])
            self.assertEqual(fast_res["classification"], "clean")
            self.assertLess(elapsed, 1.0, f"check_build took {elapsed:.3f}s (> 1s)")

            p_clean = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_clean.returncode, 0, p_clean.stdout)
            self.assertEqual(json.loads(p_clean.stdout)["classification"], "clean")

            # Case A: edit upstream file without rebuilding -> upstream_changed_not_rebuilt
            (proj / "data" / "bom.json").write_text(
                json.dumps({"unitPrice": 150.0, "qty": 3}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            p_up = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_up.returncode, 2)
            up_data = json.loads(p_up.stdout)
            self.assertEqual(up_data["classification"], "upstream_changed_not_rebuilt")
            self.assertIn("data/bom.json", up_data["changedUpstreamFiles"])

            # Rebuild restores clean state
            self.assertEqual(self._cli(proj, "build", "--json").returncode, 0)
            self.assertEqual(self._cli(proj, "check", "--build-only", "--json").returncode, 0)

            # Case B: hand-edit downstream file without changing upstream -> downstream_hand_edited
            bom_doc = proj / "docs" / "bom_summary.md"
            bom_doc.write_text(bom_doc.read_text(encoding="utf-8") + "\n手改一行\n", encoding="utf-8")
            p_down = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_down.returncode, 2)
            down_data = json.loads(p_down.stdout)
            self.assertEqual(down_data["classification"], "downstream_hand_edited")
            self.assertIn("docs/bom_summary.md", down_data["driftedDownstreamFiles"])

            # Rebuild restores clean state
            self.assertEqual(self._cli(proj, "build", "--json").returncode, 0)

            # Case C: commit to facts.sqlite without rebuilding -> factsChanged=True
            p_commit = self._cli(proj, "commit", "--set", "load=2.0", "--reason", "测试改库漂移", "--json")
            self.assertEqual(p_commit.returncode, 0, p_commit.stderr or p_commit.stdout)
            p_fc = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_fc.returncode, 2)
            fc_data = json.loads(p_fc.stdout)
            self.assertTrue(fc_data["factsChanged"])
            self.assertEqual(fc_data["classification"], "upstream_changed_not_rebuilt")

            # Case D: banned glossary term injected into downstream doc -> caught by check --build-only
            self.assertEqual(self._cli(proj, "build", "--json").returncode, 0)
            bom_doc.write_text("# BOM\n\n使用了内部暗语ZZ\n", encoding="utf-8")
            p_lex = self._cli(proj, "check", "--build-only", "--json")
            self.assertEqual(p_lex.returncode, 2)
            lex_data = json.loads(p_lex.stdout)
            self.assertFalse(lex_data["lexicon"]["ok"])
            self.assertEqual(lex_data["lexicon"]["violations"][0]["term"], "内部暗语ZZ")

            # Also verify MCP status exposes pendingConfirmation lists
            mcp_st = tool_causal_status(project_dir=str(proj))
            self.assertEqual([g["gate_id"] for g in mcp_st["pendingConfirmation"]["gates"]], ["est_cost"])
            self.assertEqual([f["fact_id"] for f in mcp_st["pendingConfirmation"]["facts"]], ["ops.tentative_quote"])


class TestRuntimeStaleSnapshotSelfCheckPlaywright(unittest.TestCase):
    def test_stale_banner_offline_and_live_http_dual_viewport(self) -> None:
        from playwright.sync_api import sync_playwright  # noqa: PLC0415

        with tempfile.TemporaryDirectory() as td:
            proj = _write_build_project(Path(td) / "ui_proj")
            cfg, prop = load_propagator(proj)
            prop.init_db()
            bres = run_build(prop, html_output=cfg.html_output, glossary_path=cfg.glossary_path)
            self.assertTrue(bres["ok"], bres.get("errors"))

            html_path = cfg.html_output
            # 1. Fresh snapshot passes built-in dual-viewport verifier (0 console errors, 0px overflow, 待确认 shown)
            vrep = verify_workbench_ui(
                html_path,
                glossary_path=cfg.glossary_path,
                expect_text=("主误差门禁", PENDING_CONFIRMATION_LABEL),
            )
            self.assertTrue(vrep["ok"], f"Fresh UI verification failed: {vrep['failures']}")

            # Save a copy of the rev-1 HTML next to build_info.js before mutating facts
            stale_copy = html_path.with_name("stale_rev1_workbench.html")
            shutil.copyfile(html_path, stale_copy)

            with sync_playwright() as pw:
                browser = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
                try:
                    # Fresh file:// page MUST NOT show stale banner
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    page = ctx.new_page()
                    errs: list[str] = []
                    page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
                    page.on("pageerror", lambda e: errs.append(str(e)))
                    page.goto(html_path.as_uri(), wait_until="networkidle")
                    page.wait_for_timeout(200)
                    self.assertFalse(page.locator("#snapshot-stale-banner").is_visible())
                    self.assertEqual(errs, [])
                    ctx.close()

                    # 2. Commit rev 1 -> rev 2 (updates build_info.js without rebuilding stale_copy / html_path)
                    prop.commit({"load": 2.0}, reason="触发快照陈旧告警验证")

                    for w, h in ((1440, 900), (390, 844)):
                        ctx = browser.new_context(viewport={"width": w, "height": h})
                        page = ctx.new_page()
                        errs = []
                        page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: errs.append(str(e)))
                        page.goto(html_path.as_uri(), wait_until="networkidle")
                        page.wait_for_timeout(200)
                        banner = page.locator("#snapshot-stale-banner")
                        self.assertTrue(banner.is_visible(), f"Stale banner hidden at {w}x{h} after commit")
                        btxt = banner.inner_text()
                        self.assertIn("过时快照", btxt)
                        self.assertIn("v1", btxt)
                        self.assertIn("v2", btxt)
                        self.assertIn("causal-ssot build", btxt)
                        overflow = page.evaluate(
                            "() => Math.max(0, document.documentElement.scrollWidth - window.innerWidth)"
                        )
                        self.assertEqual(overflow, 0, f"Stale banner caused {overflow}px overflow at {w}x{h}")
                        self.assertEqual(errs, [], f"Console/page errors at {w}x{h}: {errs}")
                        ctx.close()

                    # 3. Rebuild makes html_path fresh again, while stale_copy STILL shows stale banner
                    run_build(prop, html_output=cfg.html_output, glossary_path=cfg.glossary_path)
                    ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                    page = ctx.new_page()
                    page.goto(html_path.as_uri(), wait_until="networkidle")
                    page.wait_for_timeout(150)
                    self.assertFalse(page.locator("#snapshot-stale-banner").is_visible())
                    page.goto(stale_copy.as_uri(), wait_until="networkidle")
                    page.wait_for_timeout(150)
                    self.assertTrue(page.locator("#snapshot-stale-banner").is_visible())
                    ctx.close()

                    # 4. Live HTTP server: /api/causal/build-info works & live `/` has NO false stale banner
                    srv = create_server(prop, host="127.0.0.1", port=0)
                    port = srv.server_address[1]
                    th = threading.Thread(target=srv.serve_forever, daemon=True)
                    th.start()
                    try:
                        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/causal/build-info", timeout=5) as resp:
                            self.assertEqual(resp.status, 200)
                            binfo = json.loads(resp.read().decode("utf-8"))
                        self.assertEqual(binfo["factsRev"], 2)
                        self.assertTrue(binfo["upstreamSha256"])

                        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                        page = ctx.new_page()
                        errs = []
                        page.on("console", lambda m: errs.append(m.text) if m.type == "error" else None)
                        page.on("pageerror", lambda e: errs.append(str(e)))
                        page.goto(f"http://127.0.0.1:{port}/", wait_until="load")
                        page.wait_for_timeout(300)
                        self.assertFalse(page.locator("#snapshot-stale-banner").is_visible())
                        self.assertEqual(errs, [])
                        ctx.close()
                    finally:
                        srv.shutdown()
                        srv.server_close()
                        th.join(timeout=3)
                finally:
                    browser.close()


if __name__ == "__main__":
    unittest.main()
