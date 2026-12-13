---
name: causal-ssot
description: >-
  Use Causal SSOT (Pearlian Structural Causal Model + reactive SQLite fact store)
  whenever a workspace has `.causal-ssot.json` OR when designing, tuning, or reviewing
  any complex system with two or more mutually constrained dimensions (accuracy, latency,
  throughput, cost, schedule, safety, optics, capacity, or reliability).
---

# Causal SSOT 工作规范

当项目存在 `.causal-ssot.json`，或任务涉及**至少 2 个互相牵制的工程/业务维度**（例如：精度 vs 吞吐、延迟 vs 成本、安全余量 vs 进度、光学指标 vs 机械公差）时，使用 `causal-ssot-mcp`（或 `causal-ssot` CLI）管理单一事实源与级联推演。

## 8 个核心 MCP 工具

| 工具 | 作用 | 调用时机 |
| :--- | :--- | :--- |
| `causal_status` | 查看当前版本 `rev`、门禁通过率与余量、编译结论、前 8 项活跃问题、过期文档槽位 | 开始改动前建立全局基线 |
| `causal_simulate` | **严格零落盘预演**（Dry-run），返回受影响节点、附带违规、反事实修复建议、结论变化与失效槽位 | **每次改动前强制先调** |
| `causal_commit` | 原子写入 SQLite，刷新 JSON 快照、自动编译 `@embed causal:` 文档与 HTML 状态条 | 仅在预演通过或用户明确批准后调用 |
| `causal_issues` | 按严重度 / 类型 / 状态查询活跃问题及其因果链、余量、反事实修复项 | 排查高优隐患或生成排期清单 |
| `causal_ack` | 为问题记录审计备注；若问题为 `stale_conclusion::*`，自动清除对应人工槽位的过期标记 | 仅在人工审阅并确认变更后调用 |
| `causal_explain` | 按问题取因果档案：定义、当前值与裕量、直接输入、按影响排序的上游参数、下游门禁、关联规则/问题/文档、方程 `文件:行号`；`factors` 参数核对用户提到的因素是否真的在上游 | 用户问「X 怎么算 / 受什么影响 / 为什么是绿的」 |
| `causal_feasibility` | 只读穷举有限参数组合或单个整数区间 | 判断是否存在满足全部数值门禁的方案，定位冲突 |
| `causal_sweep` | 扫描一个输入参数：哪个门禁在什么值翻红、安全区间、探测值的补偿方案 | 用户问「放宽到 V 还行吗 / 最多能放宽到多少」 |

*(若当前环境未挂载 MCP，可直接用 CLI：`causal-ssot status` / `simulate --set k=v` / `commit --set k=v --reason "..."` / `issues` / `ack <id> --note "..."` / `build` / `check --build-only` / `check --strict` / `migrate` / `verify-ui` / `build-html`。)*

用 `causal-ssot feasibility --json` 或 `causal_feasibility` 时报告模型版本、固定假设和搜索覆盖率。只有 `infeasible_in_domain` 能判定限定范围内无解。`unknown` 表示预算不足，`feasible` 只提供可行示例。不要将冲突组中移除一项约束的示例当作真实修复。

## 7 条不可违反的硬规则

1. **先预演，再提交（Simulate Before Commit）**
   - 先检查 `bindingWarnings`。观测值必须通过 `bound_lever_id` 绑定外生输入，`linked_nodes` 仅提供关联。发现告警先核对方程和迁移状态，不能用门禁通过来证明证据已生效。预演只说明给定模型下的结果，不能据此断言观测数据已识别因果效应。
   - 严禁跳过 `causal_simulate` 直接调用 `causal_commit`。
   - 即使是看似微小的单参数微调，也必须先零落盘预演，确认上下游受影响节点、门禁余量与潜在副作用。

2. **出现附带违规立即停手并给出修复方案（Collateral Violation Escalation）**
   - 只要 `causal_simulate` 返回的 `collateralViolations` 非空（即原本 `PASS` 的门禁被拖垮为 `FAIL`），**立即中止提交流程**。
   - 立刻向用户汇报：
     - **越线因果链**：哪项改动经由哪几个环节把哪个门禁拉垮（附变更前后数值与阈值）；
     - **1–3 个可执行修复方案**：优先引用 `counterfactual_fixes` 中给出的具体参数组合及修复后效果，交由用户拍板。

3. **人工把关文档严禁静默覆盖（Human-Guarded Doc Protection）**
   - 凡 `staleDocSlots` 中标记为 `human_guarded` 的文档槽位（如立项结论、架构决策、验收签署段），**绝对禁止静默直接改写原文**。
   - 必须把精确的 **`变更前 → 变更后`** 差异呈报给用户复核；只有在用户明确确认后，才协助更新文档并调用 `causal_ack`（如 `stale_conclusion::slot.xxx`）清除过期标记。

4. **白话优先，拒绝黑话（Plain-Language First）**
   - 面向用户汇报结论与建议时，使用直观的业务/工程中文表达，不要堆砌模型内部 ID、学术缩写或原始 JSON 字段。
   - 遵循固定表达结构：**「准备改什么 → 牵连了哪些指标 → 是否越线 → 推荐怎么配平」**。

5. **禁止手写冗长内联 Python 迁移/验真脚本（No Ad-Hoc Long Inline Scripts）**
   - 模型新增节点、门禁或事实时，**直接执行 `causal-ssot migrate`（可先 `--dry-run`）无损原地迁移**，保留历史事实值、`rev`、`ack_note` 与 `change_log`——**严禁**在命令行里手写 30+ 行裸 SQLite 删库重放脚本。
   - 重建 HTML 工作台后做桌面/移动端浏览器验真时，**直接执行 `causal-ssot verify-ui`（内置 `--no-proxy-server`、双视口溢出/报错/交互检查与 `--expect-gate-fail/--expect-text` 断言）**——**严禁**反复在 `run_command` 中手写 50–80 行内联 Playwright 脚本。
   - 若确需一次性第一性原理公式核验，核对完立即沉淀进项目 `tests/` 断言，不要在多轮对话中重复粘贴长内联脚本。

6. **先查询模型，最后才读代码（Query Before Reading Code）**
   - 用户问「X 怎么算、受什么影响、为什么是绿/红、供应商报的 V 行不行」时，按顺序：`causal_explain`（定位节点与上下游）→ `causal_sweep`（边界与安全区间）→ `causal_simulate`（具体补丁预演）。
   - 用户对结论有质疑时，把用户提到的因素传给 `causal_explain(factors=[...])`。返回 `not_found` / `not_upstream` / `rule_only` 时，先明确告诉用户「当前结论没有考虑这个因素」，不要替模型辩护。
   - **禁止从头顺序通读模型源码**。只有确定要改模型（加节点/加边/改方程）时，才按 `causal_explain` 返回的 `source.file:startLine-endLine` 精确读取那几十行。
   - 若项目是 `readOnly` 接入（`causal_status` 会显示），`causal_commit` / `causal_ack` 会被拒绝：写入请按 `readOnlyNote` 中的项目自有入口执行。

7. **程序化防数据漂移（构建锁、强溯源、单一词表）**
   - **改上游必重建、禁手改下游**：若 `.causal-ssot.json` 声明了 `build` 段，改完模型/BOM/词表或提交事实库后，必须运行 `causal-ssot build` 重建全部下游产物，并用 `causal-ssot check --build-only`（1 秒内）核验无漂移；严禁直接手改生成的 HTML/JSON/编译段落。
   - **严禁编造未定阈值**：每个门禁（`GateSpec`）与事实（`FactSpec`）必须声明 `source_kind ∈ {user_decision, spec_doc, vendor_quote, physics_identity, model_assumption}` 与非空 `source_ref`。纯挑战项设 `floor_limit=None`（`challenge_only=True`），凡非 `None` 的底线必须注明 `floor_source_ref`。遇到标为 `model_assumption`（`待确认`）的阈值或事实时，务必明确提示用户确认，不可当作已拍板结论引用。
   - **单一词表驱动**：禁用术语别名统一配置在项目 `glossary.json`（通过 `.causal-ssot.json` 的 `"glossary"` 指向），严禁在脚本或测试中另抄多份禁用词表。
   - **陈旧快照提示**：导出的 HTML 内嵌 `factsRev` 与 `upstreamSha256`，一旦落后于事实库或构建清单，顶部会自动弹出红色过时告警条；看到提示应先重新 `causal-ssot build` 再阅读。

## 新项目 5 分钟冷启动

当耦合工程尚未接入 `.causal-ssot.json` 时，可向用户建议快速初始化脚手架：

```bash
causal-ssot init --starter --build-html
causal-ssot status
```

随后按项目真实约束替换 `causal_model.json` 中的节点、门禁阈值与修复空间，再用 `causal-ssot check --strict` 验证拓扑无环与规则完整。
