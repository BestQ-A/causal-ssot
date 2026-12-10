"""Self-contained headless Playwright dual-viewport (1440x900 & 390x844) verification."""

from __future__ import annotations

from pathlib import Path
import tempfile
import threading
import unittest

from causal_ssot.html_renderer import build_workbench_html
from causal_ssot.propagator import CausalPropagator
from causal_ssot.server import create_server
from causal_ssot.spec import (
    ConfounderSpec,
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
    ScenarioSpec,
    TornadoPerturbation,
    VerdictBuilder,
)
from causal_ssot.ui_verifier import verify_workbench_ui

VIEWPORTS = ((1440, 900), (390, 844))


def _build_synthetic_coupled_spec() -> ModelSpec:
    """Self-contained 3-domain synthetic coupled model for Playwright UI & HTTP commit verification."""
    return ModelSpec(
        model_id="synthetic-coupled-ui-test",
        title="合成三维耦合系统因果工作台测试模型",
        default_as_of_date="2026-12-09",
        domains=(
            DomainSpec("reliability", "可靠性域", color="#2563eb"),
            DomainSpec("latency", "延迟与吞吐域", color="#059669"),
            DomainSpec("cost", "算力成本域", color="#d97706"),
        ),
        facts=(
            FactSpec("infra.multi_zone", "ops", "跨可用区容灾开关", False, "bool", "开关", source_ref="架构容灾配置", linked_nodes=("replicas",), source_kind="user_decision"),
            FactSpec("review.cert_deadline", "expiry", "压测报告失效日", "2026-12-13", "str", "日期", source_ref="压测报告台账", linked_nodes=("p99_ms",), source_kind="spec_doc"),
            FactSpec("review.cert_renewed", "expiry", "压测报告已续签", False, "bool", "开关", source_ref="压测报告台账", linked_nodes=("p99_ms",), source_kind="user_decision"),
        ),
        nodes=(
            NodeSpec("replicas", "同步副本数", "个", "exogenous", "reliability", default_value=1, choices=(1, 2, 3)),
            NodeSpec("shards", "数据分片数", "片", "exogenous", "latency", default_value=4, choices=(4, 8, 12)),
            NodeSpec("cache_ratio", "缓存命中率", "比值", "exogenous", "latency", default_value=0.5, choices=(0.3, 0.5, 0.85)),
            NodeSpec(
                "rpo_sec",
                "故障恢复点目标",
                "秒",
                "gate",
                "reliability",
                parents=("replicas",),
                expr="15 if replicas == 1 else 0",
                gate=GateSpec("<=", 0.0, "零丢数门禁", "核心服务要求 RPO = 0", MarginRule("none"), source_kind="spec_doc", source_ref="高可用 SLA 规范"),
            ),
            NodeSpec(
                "p99_ms",
                "写入 P99 延迟",
                "ms",
                "gate",
                "latency",
                parents=("replicas", "shards", "cache_ratio"),
                expr="round(35.0 + (replicas - 1) * 38.0 + 180.0 / shards * (1.0 - cache_ratio * 0.6), 2)",
                gate=GateSpec("<=", 110.0, "P99 延迟门禁", "核心写入 P99 不超过 110 ms", MarginRule("relative", 0.12), source_kind="spec_doc", source_ref="写入延迟 SLA 规范"),
            ),
            NodeSpec(
                "monthly_cost_k",
                "月度算力预算",
                "千元",
                "gate",
                "cost",
                parents=("replicas", "shards"),
                expr="round(25.0 + replicas * 20.0 + shards * 8.0, 2)",
                gate=GateSpec("<=", 160.0, "月度成本门禁", "月度算力预算不超过 160 千元", MarginRule("relative", 0.12), source_kind="user_decision", source_ref="季度预算上限拍板"),
            ),
        ),
        edges=(
            EdgeSpec("replicas", "rpo_sec", "-", "多副本消除单点丢数"),
            EdgeSpec("replicas", "p99_ms", "+", "同步副本增加提交延迟"),
            EdgeSpec("shards", "p99_ms", "-", "增加分片降低单点排队"),
            EdgeSpec("cache_ratio", "p99_ms", "-", "提升缓存命中率减少磁盘等待"),
            EdgeSpec("replicas", "monthly_cost_k", "+", "副本增加存储与计算开销"),
            EdgeSpec("shards", "monthly_cost_k", "+", "分片增加节点数"),
        ),
        contradiction_rules=(
            ContradictionRule(
                rule_id="multi_replica_without_mz",
                title="开启多副本但未配置跨区容灾",
                severity="critical",
                domain_id="reliability",
                predicate=lambda ctx: ctx.values["replicas"] >= 2 and not ctx.fact_val("infra.multi_zone"),
                trigger_fact="replicas",
                affected_node="rpo_sec",
                suggested_fixes=(RepairOption("开启跨可用区容灾开关", {"infra.multi_zone": True}, "消除单区共模故障"),),
                impacted_nodes=("replicas", "rpo_sec"),
            ),
        ),
        expiry_rules=(
            ExpiryRule(
                rule_id="loadtest_expiry",
                title="压测认证即将到期",
                domain_id="latency",
                deadline_fact="review.cert_deadline",
                cleared_by_fact="review.cert_renewed",
                warn_days=10,
                critical_days=5,
                affected_node="p99_ms",
                suggested_fixes=(RepairOption("完成压测续签", {"review.cert_renewed": True}, "解除到期告警"),),
            ),
        ),
        verdict_builders=(
            VerdictBuilder(
                verdict_id="verdict.overall",
                scope="overall",
                title="系统综合可行性结论",
                watched_nodes=("rpo_sec", "p99_ms", "monthly_cost_k"),
                builder=lambda ctx: {
                    "status": "pass" if ctx.eval_res["all_gates_passed"] else "fail",
                    "status_label": "全门禁通过" if ctx.eval_res["all_gates_passed"] else "存在未闭环门禁",
                    "summary": f"RPO={ctx.values['rpo_sec']}s, P99={ctx.values['p99_ms']}ms, 成本={ctx.values['monthly_cost_k']}千元",
                    "detail": f"当前配置：{ctx.values['replicas']}副本 / {ctx.values['shards']}分片",
                },
            ),
        ),
        document_slots=(
            DocumentSlotSpec("slot.auto", "docs/dash.html", "auto_compiled", "verdict.overall", "自动仪表盘", ("rpo_sec", "p99_ms")),
            DocumentSlotSpec("slot.adr", "docs/adr.md", "human_guarded", "verdict.overall", "架构评审保护区", ("replicas", "p99_ms")),
        ),
        repair_space=(
            RepairLeverRange("replicas", (1, 2, 3), cost_weight=1.0),
            RepairLeverRange("shards", (4, 8, 12), cost_weight=1.5),
            RepairLeverRange("cache_ratio", (0.3, 0.5, 0.85), cost_weight=1.0),
        ),
        scenarios=(
            ScenarioSpec("s1_base", "基线配置", "单副本基线，RPO 违约", {}),
            ScenarioSpec("s2_naive", "盲目 3 副本", "引发 P99 连带违约", {"replicas": 3}),
            ScenarioSpec("s3_balanced", "均衡闭环解", "2 副本 + 高缓存全通过", {"replicas": 2, "cache_ratio": 0.85}),
        ),
        tornado_perturbations=(
            TornadoPerturbation("replicas", 3, "副本 1 → 3"),
            TornadoPerturbation("shards", 12, "分片 4 → 12"),
            TornadoPerturbation("cache_ratio", 0.85, "缓存 0.5 → 0.85"),
        ),
        confounders=(ConfounderSpec("压测流量模型混杂", "流量结构 ← 业务大促 → P99 延迟", "离线单接口压测低估写锁竞争"),),
    )


class TestPlaywrightDualViewportUI(unittest.TestCase):
    def test_offline_file_and_live_http_dual_viewport_and_commit(self) -> None:
        try:
            from playwright.sync_api import sync_playwright  # noqa: PLC0415
        except ImportError as exc:
            self.skipTest(f"Playwright unavailable: {exc}")

        spec = _build_synthetic_coupled_spec()
        with tempfile.TemporaryDirectory() as tmp:
            prop = CausalPropagator(spec, root_dir=Path(tmp))
            prop.init_db()
            html_path = build_workbench_html(prop, Path(tmp) / "workbench.html")

            # 1. Verify offline file:// workbench via built-in verify_workbench_ui (1440x900 & 390x844)
            rep = verify_workbench_ui(
                html_path,
                viewports=VIEWPORTS,
                no_proxy=True,
                check_interactions=True,
                check_no_cdn=True,
                expect_text=("系统综合可行性结论",),
            )
            self.assertTrue(rep["ok"], f"Offline UI verification failed: {rep['failures']}")

            # 2. Verify live HTTP server on both viewports + real live commit via UI button
            server = create_server(prop, host="127.0.0.1", port=0)
            port = server.server_address[1]
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                url = f"http://127.0.0.1:{port}/"
                rep_live = verify_workbench_ui(
                    url,
                    viewports=VIEWPORTS,
                    no_proxy=True,
                    check_interactions=True,
                    check_no_cdn=False,
                )
                self.assertTrue(rep_live["ok"], f"Live HTTP UI verification failed: {rep_live['failures']}")

                # Trigger an actual live commit through the browser UI
                with sync_playwright() as pw:
                    browser = pw.chromium.launch(headless=True, args=["--no-proxy-server"])
                    try:
                        ctx = browser.new_context(viewport={"width": 1440, "height": 900})
                        page = ctx.new_page()
                        errors: list[str] = []
                        page.on("pageerror", lambda err: errors.append(str(err)))
                        try:
                            page.goto(url, wait_until="load")
                            page.wait_for_selector(".btn-apply-fix")
                            page.locator(".btn-apply-fix").first.click()
                            page.wait_for_timeout(150)
                            page.locator("#btn-commit-patch").click()
                            page.wait_for_timeout(300)
                            self.assertEqual(errors, [])
                            self.assertGreaterEqual(prop.read_state()["rev"], 2)
                        finally:
                            ctx.close()
                    finally:
                        browser.close()
            finally:
                server.shutdown()
                server.server_close()


if __name__ == "__main__":
    unittest.main()
