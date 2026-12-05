# 架构与核心设计 · 短保低温乳品多路召回与临期禁售温链联动 (`cold_dairy_recall`)

- **运行栈**：Python 3.11 标准库（CLI + HTTP JSON API + SQLite WAL）

## 子系统与模块边界

| 子系统 | 核心职责 | 核心源码 | 单元测试 |
| --- | --- | --- | --- |
| `sku_bm25_retriever` | 低温乳品品类、乳蛋白含量与包装规格 BM25 文本召回及平移 Log-Sum-Exp 极端分值稳定归一 | `src/cold_dairy_recall/sku_bm25_retriever/contracts.py` `src/cold_dairy_recall/sku_bm25_retriever/bm25_scorer.py` `src/cold_dairy_recall/sku_bm25_retriever/service.py` | `tests/test_sku_bm25_retriever.py` |
| `flavor_graph_recall` | 口味与发酵菌种二分协同图一跳/阻尼二跳召回及 Welford 零方差防除零标准化 | `src/cold_dairy_recall/flavor_graph_recall/contracts.py` `src/cold_dairy_recall/flavor_graph_recall/culture_graph.py` `src/cold_dairy_recall/flavor_graph_recall/service.py` | `tests/test_flavor_graph_recall.py` |
| `dairy_rrf_calibrator` | 异构多路 RRF + 分位数秩校准、正单调尺度不变性保障、空召回安全退化及策略摘要缓存失效 | `src/cold_dairy_recall/dairy_rrf_calibrator/contracts.py` `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py` `src/cold_dairy_recall/dairy_rrf_calibrator/service.py` | `tests/test_dairy_rrf_calibrator.py` |
| `expiry_chain_filter` | 保质期红线半开区间 `[produced_at, hard_cutoff_at)` 判定与冷车断链、召回、破损多规则优先级硬拦截 | `src/cold_dairy_recall/expiry_chain_filter/contracts.py` `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py` `src/cold_dairy_recall/expiry_chain_filter/service.py` | `tests/test_expiry_chain_filter.py` |
| `shelf_pos_debiaser` | 便利店风幕冷柜层级与陈列位曝光偏置截断 IPS / 自归一 SNIPS 逆倾向加权纠偏 | `src/cold_dairy_recall/shelf_pos_debiaser/contracts.py` `src/cold_dairy_recall/shelf_pos_debiaser/ips_reweighter.py` `src/cold_dairy_recall/shelf_pos_debiaser/service.py` | `tests/test_shelf_pos_debiaser.py` |
| `truck_temp_monitor` | SQLite WAL 冷链车温告警、临期禁售策略乐观锁版本控制与键序无关规范化摘要计算 | `src/cold_dairy_recall/truck_temp_monitor/contracts.py` `src/cold_dairy_recall/truck_temp_monitor/thermal_guard.py` `src/cold_dairy_recall/truck_temp_monitor/service.py` | `tests/test_truck_temp_monitor.py` |
| `restock_audit_trail` | 补货清单与临期剔除审计台账 SQLite WAL 持久化、原子 JSON 导出及候选守恒与版本血缘核验 | `src/cold_dairy_recall/restock_audit_trail/contracts.py` `src/cold_dairy_recall/restock_audit_trail/ledger_writer.py` `src/cold_dairy_recall/restock_audit_trail/service.py` | `tests/test_restock_audit_trail.py` |

## 关键工程约束与不变量

| 约束编号 | 边界场景与工程实现 | 实现位置 | 回归测试 |
| --- | --- | --- | --- |
| INV-01 | M4：保质期红线窗口采用严格半开区间 `[produced_at, hard_cutoff_at)`，剩余保质期恰好等于品类红线小时数即刻禁售，相邻时段不重复计数 | `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py:18` | `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_exact_cutoff_boundary_is_blocked_half_open` `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_adjacent_half_open_windows_never_double_count` |
| INV-02 | M4：同一乳品批次同时命中冷车断链、厂家召回、临期红线与封装破损时，按固定优先级表确定主拦截原因并保留全量命中清单，不随规则评估顺序漂移 | `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py:27` | `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_multi_rule_conflict_priority_is_order_independent` `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_recall_beats_expiry_and_seal_when_truck_is_healthy` |
| INV-03 | M6：SQLite WAL 事务内对冷链禁售策略与车温断链更新执行 `WHERE policy_key = ? AND version = ?` 乐观锁校验，陈旧版本写入抛出 `OptimisticLockConflictError` 防止静默覆盖 | `src/cold_dairy_recall/truck_temp_monitor/service.py:217` | `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_optimistic_lock_rejects_stale_version_on_policy_update` `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_optimistic_lock_enforced_on_telemetry_breach_reporting` |
| INV-04 | M1：BM25 分值归一采用最大值平移 Log-Sum-Exp，避免 `+1000` 触发 `OverflowError` 或 `-1000` 触发 `0/0` 下溢，并在归一前剔除 `NaN`/`Inf` 脏特征 | `src/cold_dairy_recall/sku_bm25_retriever/bm25_scorer.py:49` | `tests/test_sku_bm25_retriever.py::TestSkuBm25Retriever::test_extreme_positive_and_negative_scores_stability` `tests/test_sku_bm25_retriever.py::TestSkuBm25Retriever::test_sanitizes_nan_and_inf_scores` |
| INV-05 | M2：协同图分值标准化使用 Welford 单遍流式均值/方差算法抵御大偏移灾难性相消，并在方差 `≤ 1e-12` 时启用零方差保护输出中性 `0.0` | `src/cold_dairy_recall/flavor_graph_recall/culture_graph.py:71` | `tests/test_flavor_graph_recall.py::TestFlavorGraphRecall::test_zero_variance_guard_prevents_divide_by_zero` `tests/test_flavor_graph_recall.py::TestFlavorGraphRecall::test_welford_avoids_catastrophic_cancellation_vs_naive` |
| INV-06 | M3：异构召回通道分数量纲不可比，采用纯秩次驱动的 RRF 与分位数秩融合，保证任意正单调缩放和平移下的严格排序与分值不变性 | `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py:24` | `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_strict_scale_and_shift_invariance_vs_naive_linear_sum` |
| INV-07 | M3：面对单路为空、全部召回为空或全部候选分值非有限数场景时安全返回 `degraded=True` 与明确退化原因码，不抛出除零或空序列异常 | `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py:55` | `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_all_channels_empty_returns_degraded_without_error` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_partial_channel_empty_preserves_surviving_channel` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_all_non_finite_scores_return_degraded_safely` |
| INV-08 | M6 / M3：以键序无关的规范化 JSON SHA-256 生成 `policy_digest`，当 M6 提交断链车次或红线调整后自动触发 M3 融合候选池缓存清空，杜绝陈旧召回 | `src/cold_dairy_recall/truck_temp_monitor/thermal_guard.py:55` `src/cold_dairy_recall/dairy_rrf_calibrator/service.py:49` | `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_canonical_digest_is_order_independent_and_sensitive_to_changes` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_policy_digest_change_invalidates_cached_fused_pool` |
