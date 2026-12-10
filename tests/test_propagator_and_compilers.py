"""Unit tests for SQLite 7-table storage, FK integrity, 5-category issues, zero-FP stale, and compilers."""

from __future__ import annotations

from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest

from causal_ssot.propagator import CausalPropagator
from causal_ssot.spec import (
    ContradictionRule,
    DocumentSlotSpec,
    DomainSpec,
    EdgeSpec,
    ExpiryRule,
    FactSpec,
    GateSpec,
    MarginRule,
    ModelSpec,
    NodeSpec,
    RepairLeverRange,
    RepairOption,
    VerdictBuilder,
)


def _build_5detector_spec() -> ModelSpec:
    """Compact model exercising all 5 issue categories + zero-FP stale precision."""
    return ModelSpec(
        model_id="test-5detectors",
        title="五类新生问题与防漂移测试模型",
        default_as_of_date="2026-12-09",
        domains=(
            DomainSpec("perf", "性能域"),
            DomainSpec("ops", "运维与成本域"),
        ),
        facts=(
            FactSpec("ops.backup_enabled", "ops", "异地容灾开关", False, "bool", "开关", source_ref="运维配置台账", linked_nodes=("replicas",), source_kind="user_decision"),
            FactSpec("ops.cert_deadline", "expiry", "压测认证到期日", "2026-12-13", "str", "日期", source_ref="安全认证证书", linked_nodes=("latency_ms",), source_kind="spec_doc"),
            FactSpec("ops.cert_renewed", "expiry", "是否完成压测认证续期", False, "bool", "开关", source_ref="安全认证台账", linked_nodes=("latency_ms",), source_kind="user_decision"),
            FactSpec("ops.security_note", "sec", "独立安全审计备注", "v1", "str", "版本", source_ref="审计记录 v1", linked_nodes=(), source_kind="spec_doc"),
        ),
        nodes=(
            NodeSpec("replicas", "同步副本数", "个", "exogenous", "perf", default_value=1, choices=(1, 2, 3)),
            NodeSpec("workers", "并发工作进程", "个", "exogenous", "perf", default_value=4, choices=(4, 8, 12)),
            NodeSpec(
                "latency_ms",
                "端到端延迟",
                "ms",
                "gate",
                "perf",
                parents=("replicas", "workers"),
                expr="round(40.0 + (replicas - 1) * 35.0 + 180.0 / workers, 2)",
                gate=GateSpec("<=", 100.0, "延迟硬门禁", "延迟不超过 100 ms", MarginRule("relative", 0.15), source_kind="spec_doc", source_ref="SLA-2026 延迟规范"),
            ),
            NodeSpec(
                "budget_k",
                "月度预算",
                "千元",
                "gate",
                "ops",
                parents=("replicas", "workers"),
                expr="round(30.0 + replicas * 15.0 + workers * 4.0, 2)",
                gate=GateSpec("<=", 95.0, "成本硬门禁", "月成本不超过 95 千元", MarginRule("absolute", 10.0, "千元"), source_kind="user_decision", source_ref="财务预算审批单"),
            ),
        ),
        edges=(
            EdgeSpec("replicas", "latency_ms", "+", "同步复制开销"),
            EdgeSpec("workers", "latency_ms", "-", "并行降低排队"),
            EdgeSpec("replicas", "budget_k", "+", "副本算力费用"),
            EdgeSpec("workers", "budget_k", "+", "进程算力费用"),
        ),
        contradiction_rules=(
            ContradictionRule(
                rule_id="multi_replica_no_backup",
                title="多副本启用但未开启异地容灾",
                severity="critical",
                domain_id="ops",
                expr="replicas >= 2 and not ops_backup",
                evaluator=lambda ctx: (
                    {
                        "title": "【跨记录冲突】多副本启用但未开启异地容灾",
                        "causal_chain": "replicas >= 2 但 ops.backup_enabled == False",
                        "before_value": "单副本基线",
                        "after_value": f"replicas={ctx.values['replicas']}, backup=关闭",
                        "threshold_desc": "启用多副本必须同步开启异地容灾",
                        "margin_desc": "存在口径互斥",
                        "trigger_fact_id": "ops.backup_enabled",
                        "affected_node_id": "replicas",
                        "counterfactual_fixes": [
                            {"label": "同步开启异地容灾开关", "patch": {"ops.backup_enabled": True}, "rationale": "消除配置冲突"}
                        ],
                    }
                    if ctx.values["replicas"] >= 2 and not ctx.fact_val("ops.backup_enabled")
                    else None
                ),
            ),
        ),
        expiry_rules=(
            ExpiryRule(
                rule_id="cert_expiry",
                title="压测认证即将到期",
                domain_id="perf",
                deadline_fact="ops.cert_deadline",
                cleared_by_fact="ops.cert_renewed",
                warn_days=10,
                critical_days=5,
                affected_node="latency_ms",
                suggested_fixes=(RepairOption("完成压测续期签收", {"ops.cert_renewed": True}, "解除到期预警"),),
            ),
        ),
        verdict_builders=(
            VerdictBuilder(
                verdict_id="verdict.perf",
                scope="perf",
                title="性能与延迟结论",
                watched_nodes=("replicas", "workers", "latency_ms"),
                builder=lambda ctx: {
                    "status": "pass" if ctx.gates["latency_ms"]["passed"] else "fail",
                    "status_label": "达标" if ctx.gates["latency_ms"]["passed"] else "超限",
                    "summary": f"当前延迟 {ctx.values['latency_ms']} ms（副本 {ctx.values['replicas']} / 进程 {ctx.values['workers']}）",
                    "detail": f"月预算 {ctx.values['budget_k']} 千元",
                },
            ),
            VerdictBuilder(
                verdict_id="verdict.security",
                scope="sec",
                title="独立安全审计结论",
                watched_nodes=("ops.security_note",),
                builder=lambda ctx: {
                    "status": "pass",
                    "status_label": "已签审",
                    "summary": f"当前安全基线版本 {ctx.fact_val('ops.security_note')}",
                    "detail": "与性能拓扑解耦",
                },
            ),
        ),
        document_slots=(
            DocumentSlotSpec("slot.auto_bar", "docs/dash.html", "auto_compiled", "verdict.perf", "自动仪表盘", ("latency_ms", "replicas")),
            DocumentSlotSpec("slot.perf_adr", "docs/perf.md", "human_guarded", "verdict.perf", "性能 ADR 保护区", ("replicas", "workers", "latency_ms")),
            DocumentSlotSpec("slot.sec_adr", "docs/sec.md", "human_guarded", "verdict.security", "安全 ADR 保护区", ("ops.security_note",)),
        ),
        repair_space=(
            RepairLeverRange("replicas", (1, 2, 3), cost_weight=2.0),
            RepairLeverRange("workers", (4, 8, 12), cost_weight=1.0),
        ),
    )


class TestPropagatorAndCompilers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.spec = _build_5detector_spec()
        self.prop = CausalPropagator(self.spec, root_dir=self.root)

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_simulate_is_strictly_zero_disk_write(self) -> None:
        # Before init_db: simulate must NOT create facts.sqlite or any files!
        sim = self.prop.simulate({"replicas": 3})
        self.assertTrue(sim["ok"])
        self.assertEqual(sim["mode"], "simulate")
        self.assertIn("latency_ms", sim["collateralViolations"])
        self.assertFalse(self.prop.db_path.exists())
        self.assertEqual(list(self.root.rglob("*")), [])

        # After init_db: simulate must NOT bump rev or modify SQLite
        self.prop.init_db()
        before_state = self.prop.read_state()
        sim2 = self.prop.simulate({"replicas": 3})
        self.assertEqual(sim2["baseRev"], before_state["rev"])
        after_state = self.prop.read_state()
        self.assertEqual(after_state["rev"], before_state["rev"])
        self.assertEqual(after_state["facts"]["replicas"]["value"], 1)

    def test_sqlite_7_tables_and_foreign_key_enforcement(self) -> None:
        state = self.prop.init_db()
        self.assertTrue(self.prop.db_path.is_file())
        self.assertEqual(state["rev"], 1)

        with closing(sqlite3.connect(str(self.prop.db_path))) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            tables = {
                r[0]
                for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()
            }
            expected = {
                "meta",
                "facts",
                "causal_snapshot",
                "causal_verdicts",
                "document_slots",
                "causal_issues",
                "change_log",
            }
            self.assertTrue(expected.issubset(tables))
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])

            # Foreign key violation on document_slots.verdict_id MUST fail
            with self.assertRaises(sqlite3.IntegrityError):
                conn.execute(
                    """
                    INSERT INTO document_slots(
                        slot_id, doc_path, slot_kind, verdict_id, title,
                        watched_nodes_json, last_upstream_hash, last_synced_at
                    ) VALUES ('bad', 'x.md', 'human_guarded', 'nonexistent_verdict', 't', '[]', 'h', 'now')
                    """
                )

    def test_all_five_issue_categories_and_zero_fp_stale_persistence(self) -> None:
        # Baseline: replicas=1, workers=4 -> latency=85ms (margin 15ms == 15% ok), budget=61k (ok)
        # cert_deadline=2026-12-13 vs 2026-12-09 (4 days <= 5 -> critical evidence_expiry!)
        init_state = self.prop.init_db()
        types_init = {i["issue_type"] for i in init_state["activeIssues"]}
        self.assertIn("evidence_expiry", types_init)

        # Commit replicas=2, workers=8 -> latency=40+35+22.5=97.5 (passes <=100, margin 2.5% < 15% -> margin_warning!)
        # Also triggers fact_contradiction (replicas>=2 & backup=False) + stale_conclusion (slot.perf_adr only!)
        res1 = self.prop.commit({"replicas": 2, "workers": 8}, actor="qa", reason="双副本扩容测试", compile_embeds=False)
        types1 = {i["issue_type"] for i in res1["activeIssues"]}
        self.assertIn("margin_warning", types1)
        self.assertIn("fact_contradiction", types1)
        self.assertIn("evidence_expiry", types1)
        self.assertIn("stale_conclusion", types1)

        # Zero false positive check: slot.sec_adr MUST NOT be marked stale!
        slots1 = {s["slot_id"]: s for s in self.prop.read_state()["documentSlots"]}
        self.assertTrue(slots1["slot.perf_adr"]["stale_flag"])
        self.assertFalse(slots1["slot.sec_adr"]["stale_flag"])
        self.assertFalse(slots1["slot.auto_bar"]["stale_flag"])

        # Commit replicas=3 -> triggers PASS->FAIL critical gate_violation on latency_ms
        res2 = self.prop.commit({"replicas": 3}, actor="qa", reason="三副本压力测试", compile_embeds=False)
        self.assertIn("latency_ms", res2["collateralViolations"])
        gate_iss = next(i for i in res2["activeIssues"] if i["issue_id"] == "gate_violation::latency_ms")
        self.assertEqual(gate_iss["severity"], "critical")
        self.assertGreaterEqual(len(gate_iss["counterfactual_fixes"]), 1)

        # Unrelated commit (changing ops.security_note) MUST NOT clobber slot.perf_adr's stale_reason or report it in staleDocSlots!
        orig_reason = self.prop.read_state()["documentSlots"][1]["stale_reason"]
        res_unrel = self.prop.commit({"ops.security_note": "v2"}, actor="qa", reason="独立安全备注更新", compile_embeds=False)
        self.assertEqual([s["slot_id"] for s in res_unrel["staleDocSlots"]], ["slot.sec_adr"])
        slots_after_unrel = {s["slot_id"]: s for s in self.prop.read_state()["documentSlots"]}
        self.assertEqual(slots_after_unrel["slot.perf_adr"]["stale_reason"], orig_reason)

        # Unrelated commit (renew cert) MUST NOT erase unacknowledged stale_conclusion::slot.perf_adr!
        res3 = self.prop.commit({"ops.cert_renewed": True}, actor="qa", reason="压测续期", compile_embeds=False)
        ids3 = {i["issue_id"] for i in res3["activeIssues"]}
        self.assertNotIn("evidence_expiry::cert_expiry", ids3)
        self.assertIn("stale_conclusion::slot.perf_adr", ids3)

        # Acking stale_conclusion resolves it, removes it from activeIssues, and clears stale_flag
        ack_res = self.prop.ack("stale_conclusion::slot.perf_adr", "已人工更新性能 ADR", actor="lead")
        self.assertTrue(ack_res["ok"])
        self.assertNotIn("stale_conclusion::slot.perf_adr", {i["issue_id"] for i in ack_res["activeIssues"]})
        slots_after = {s["slot_id"]: s for s in self.prop.read_state()["documentSlots"]}
        self.assertFalse(slots_after["slot.perf_adr"]["stale_flag"])
        self.assertEqual(slots_after["slot.perf_adr"]["stale_reason"], "")

        # Re-triggering slot.perf_adr on a subsequent commit MUST reopen stale_conclusion::slot.perf_adr as status='open'!
        res4 = self.prop.commit({"workers": 12}, actor="qa", reason="再次调整进程数", compile_embeds=False)
        self.assertIn("stale_conclusion::slot.perf_adr", {i["issue_id"] for i in res4["newlyOpenedIssues"]})
        reopened = next(i for i in res4["activeIssues"] if i["issue_id"] == "stale_conclusion::slot.perf_adr")
        self.assertEqual(reopened["status"], "open")
        self.assertEqual(reopened["ack_note"], "")

    def test_markdown_embed_and_html_causal_bar_compilers(self) -> None:
        docs_dir = self.root / "docs"
        docs_dir.mkdir(parents=True, exist_ok=True)
        md_file = docs_dir / "perf.md"
        md_file.write_text(
            "# 性能评审文档\n\n"
            "人工判断段落：禁止自动篡改此句。\n\n"
            "<!-- @embed causal:verdict.perf -->\n旧结论占位\n<!-- @endembed -->\n\n"
            "<!-- @embed causal:issues.active -->\n旧问题占位\n<!-- @endembed -->\n\n"
            "<!-- @embed causal:summary.gates -->\n旧门禁占位\n<!-- @endembed -->\n",
            encoding="utf-8",
        )
        html_file = docs_dir / "dash.html"
        html_file.write_text(
            "<!doctype html><html><body><h1>Dashboard</h1>"
            "<!-- @sync causal-bar --><div>old bar</div><!-- @endsync -->"
            "</body></html>",
            encoding="utf-8",
        )

        self.prop.init_db()
        res = self.prop.commit({"replicas": 2, "ops.backup_enabled": True}, actor="qa", reason="触发编译")
        self.assertIn("docs/perf.md", res["compiledEmbedFiles"])
        self.assertIn("docs/dash.html", res["syncedHtmlFiles"])

        md_text = md_file.read_text(encoding="utf-8")
        self.assertIn("人工判断段落：禁止自动篡改此句。", md_text)
        self.assertNotIn("旧结论占位", md_text)
        self.assertIn("性能与延迟结论", md_text)
        self.assertIn("硬门禁汇总", md_text)

        html_text = html_file.read_text(encoding="utf-8")
        self.assertNotIn("old bar", html_text)
        self.assertIn("因果事实库实时状态", html_text)

        # Idempotency check: re-running without changes modifies 0 files
        self.assertEqual(self.prop.compile_markdown_embeds(), [])
        self.assertEqual(self.prop.sync_downstream_html_bars(), [])

    def test_migrate_lossless_model_evolution(self) -> None:
        # 1. Initialize v1 DB, commit facts, and acknowledge an active issue
        self.prop.init_db()
        self.prop.commit({"replicas": 2, "ops.backup_enabled": True}, actor="sre", reason="升级双副本", compile_embeds=False)
        self.prop.ack("evidence_expiry::cert_expiry", "已安排下周一续签", actor="ops-lead")
        v1_state = self.prop.read_state()
        v1_rev = v1_state["rev"]

        # 2. Evolve ModelSpec to v2: add new exogenous lever, new failing gate, new operational fact, and new doc slot
        v2_spec = ModelSpec(
            model_id="test-5detectors-v2",
            title=self.spec.title + " v2",
            default_as_of_date=self.spec.default_as_of_date,
            domains=self.spec.domains,
            facts=(
                *self.spec.facts,
                FactSpec("ops.new_guard", "ops", "新增巡检项", False, "bool", "开关", source_ref="v2 运维巡检单", linked_nodes=("new_gate",), source_kind="user_decision"),
            ),
            nodes=(
                *self.spec.nodes,
                NodeSpec("new_lever", "新增安全系数杠杆", "档", "exogenous", "perf", default_value=1, choices=(1, 2)),
                NodeSpec(
                    "new_gate",
                    "新增深谷质量门禁",
                    "分",
                    "gate",
                    "perf",
                    parents=("new_lever",),
                    expr="new_lever * 30.0",
                    gate=GateSpec(">=", 50.0, "新增质量门禁", "要求 ≥ 50 分", source_kind="spec_doc", source_ref="v2 质量标准"),
                ),
            ),
            edges=(
                *self.spec.edges,
                EdgeSpec("new_lever", "new_gate", "+", "线性影响"),
            ),
            contradiction_rules=self.spec.contradiction_rules,
            expiry_rules=self.spec.expiry_rules,
            verdict_builders=self.spec.verdict_builders,
            document_slots=(
                *self.spec.document_slots,
                DocumentSlotSpec("slot.v2_doc", "docs/v2.md", "human_guarded", "verdict.perf", "新增 v2 文档槽位", ("new_gate",)),
            ),
            repair_space=(*self.spec.repair_space, RepairLeverRange("new_lever", (1, 2))),
        )
        prop_v2 = CausalPropagator(v2_spec, root_dir=self.root)

        # 3. Dry-run migrate MUST NOT mutate disk
        dry = prop_v2.migrate(dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertTrue(dry["dryRun"])
        self.assertEqual(dry["action"], "would_migrate")
        self.assertEqual(sorted(dry["addedFacts"]), ["new_lever", "ops.new_guard"])
        self.assertEqual(dry["addedSlots"], ["slot.v2_doc"])
        self.assertEqual(self.prop.read_state()["rev"], v1_rev)

        # 4. Live migrate preserves committed facts, ack_note, and change_log while adding new gate & issue
        mig = prop_v2.migrate(actor="qa", reason="无损升级至 v2 模型", compile_embeds=False, sync_html_bars=False)
        self.assertTrue(mig["ok"])
        self.assertEqual(mig["action"], "migrated")
        self.assertEqual(mig["rev"], v1_rev + 1)
        self.assertIn("gate_violation::new_gate", {i["issue_id"] for i in mig["newlyOpenedIssues"]})

        v2_state = prop_v2.read_state()
        self.assertEqual(v2_state["facts"]["replicas"]["value"], 2)
        self.assertEqual(v2_state["facts"]["ops.backup_enabled"]["value"], True)
        self.assertEqual(v2_state["facts"]["new_lever"]["value"], 1)
        self.assertEqual(v2_state["facts"]["ops.new_guard"]["value"], False)
        self.assertIn("new_gate", v2_state["gates"])
        self.assertFalse(v2_state["gates"]["new_gate"]["passed"])

        # Preserved ack_note on surviving acknowledged issue & preserved change_log history
        cert_iss = next(i for i in v2_state["allIssues"] if i["issue_id"] == "evidence_expiry::cert_expiry")
        self.assertEqual(cert_iss["status"], "acknowledged")
        self.assertIn("已安排下周一续签", cert_iss["ack_note"])
        modes = [c["mode"] for c in v2_state["recentChanges"]]
        self.assertIn("migrate", modes)
        self.assertIn("commit", modes)
        self.assertIn("init", modes)

        with closing(sqlite3.connect(str(self.prop.db_path))) as conn:
            conn.execute("PRAGMA foreign_keys = ON")
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])


if __name__ == "__main__":
    unittest.main()
