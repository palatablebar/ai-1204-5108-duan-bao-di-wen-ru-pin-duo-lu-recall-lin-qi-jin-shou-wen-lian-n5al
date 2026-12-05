# 系统设计文档 · 短保低温乳品多路召回与临期禁售温链联动（`cold_dairy_recall`）

## 1. 系统定位与架构概览

- **领域方向**：`AI/ML - 搜索与推荐`
- **项目形态**：纯后端（CLI + 标准库 HTTP 诊断服务，零第三方依赖）
- **规模档位**：精简（7 个物理独立领域子包）
- **核心业务流**：便利店低温乳品补货检索与保质期红线冷链状态 → 位置纠偏多路可补乳品单与临期停售剔除记录
- **跨模块状态传播**：`truck_temp_monitor`（SQLite WAL 乐观锁提交冷车超温与保质期红线版本及规范化 `policy_digest`）→ `expiry_chain_filter`（读取最新断链车次与红线小时数执行硬拦截）与 `dairy_rrf_calibrator`（按 `policy_digest` 自动失效旧融合候选池缓存）→ `shelf_pos_debiaser` & `restock_audit_trail`（透传版本血缘并持久化纠偏清单与剔除台账）。
- **业务对象与输出**：对象：便利店低温乳品补货检索与保质期红线冷链状态；结果：位置纠偏多路可补乳品单与临期停售剔除记录
- **运行与存储基线**：零第三方运行时依赖；持久化采用本地 SQLite WAL 事务与原子 JSON 快照写入，支持只读目录挂载下自动回退临时运行目录。

## 2. 子系统职责与模块边界

各功能子系统采用物理子包隔离，仅通过公开契约（`contracts.py` / `service.py` / `__init__.py`）交互，模块依赖保持严格有向无环图（DAG）。

| 子系统 | 核心职责 | 调用入口 | 关键源码 | 对应测试 |
| --- | --- | --- | --- | --- |
| `sku_bm25_retriever` | 低温乳品品类、乳蛋白含量与包装规格 BM25 文本召回及平移 Log-Sum-Exp 极端分值稳定归一 | 模块门面 `service.py` | `src/cold_dairy_recall/sku_bm25_retriever/contracts.py` `src/cold_dairy_recall/sku_bm25_retriever/bm25_scorer.py` `src/cold_dairy_recall/sku_bm25_retriever/service.py` | `tests/test_sku_bm25_retriever.py` |
| `flavor_graph_recall` | 口味与发酵菌种二分协同图一跳/阻尼二跳召回及 Welford 零方差防除零标准化 | 模块门面 `service.py` | `src/cold_dairy_recall/flavor_graph_recall/contracts.py` `src/cold_dairy_recall/flavor_graph_recall/culture_graph.py` `src/cold_dairy_recall/flavor_graph_recall/service.py` | `tests/test_flavor_graph_recall.py` |
| `dairy_rrf_calibrator` | 异构多路 RRF + 分位数秩校准、正单调尺度不变性保障、空召回安全退化及策略摘要缓存失效 | 模块门面 `service.py` | `src/cold_dairy_recall/dairy_rrf_calibrator/contracts.py` `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py` `src/cold_dairy_recall/dairy_rrf_calibrator/service.py` | `tests/test_dairy_rrf_calibrator.py` |
| `expiry_chain_filter` | 保质期红线半开区间 `[produced_at, hard_cutoff_at)` 判定与冷车断链、召回、破损多规则优先级硬拦截 | 模块门面 `service.py` | `src/cold_dairy_recall/expiry_chain_filter/contracts.py` `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py` `src/cold_dairy_recall/expiry_chain_filter/service.py` | `tests/test_expiry_chain_filter.py` |
| `shelf_pos_debiaser` | 便利店风幕冷柜层级与陈列位曝光偏置截断 IPS / 自归一 SNIPS 逆倾向加权纠偏 | 模块门面 `service.py` | `src/cold_dairy_recall/shelf_pos_debiaser/contracts.py` `src/cold_dairy_recall/shelf_pos_debiaser/ips_reweighter.py` `src/cold_dairy_recall/shelf_pos_debiaser/service.py` | `tests/test_shelf_pos_debiaser.py` |
| `truck_temp_monitor` | SQLite WAL 冷链车温告警、临期禁售策略乐观锁版本控制与键序无关规范化摘要计算 | 模块门面 `service.py` | `src/cold_dairy_recall/truck_temp_monitor/contracts.py` `src/cold_dairy_recall/truck_temp_monitor/thermal_guard.py` `src/cold_dairy_recall/truck_temp_monitor/service.py` | `tests/test_truck_temp_monitor.py` |
| `restock_audit_trail` | 补货清单与临期剔除审计台账 SQLite WAL 持久化、原子 JSON 导出及候选守恒与版本血缘核验 | 模块门面 `service.py` | `src/cold_dairy_recall/restock_audit_trail/contracts.py` `src/cold_dairy_recall/restock_audit_trail/ledger_writer.py` `src/cold_dairy_recall/restock_audit_trail/service.py` | `tests/test_restock_audit_trail.py` |

### 模块调用关系


- `M1 sku_bm25_retriever` → 仅标准库
- `M2 flavor_graph_recall` → 仅标准库
- `M6 truck_temp_monitor` → `core.dairy_wal_store`
- `M4 expiry_chain_filter` → `truck_temp_monitor.contracts`, `truck_temp_monitor.service`, `core.dairy_wal_store`
- `M3 dairy_rrf_calibrator` → `sku_bm25_retriever.contracts`, `flavor_graph_recall.contracts`, `truck_temp_monitor.contracts`
- `M5 shelf_pos_debiaser` → `dairy_rrf_calibrator.contracts`, `expiry_chain_filter.contracts`
- `M7 restock_audit_trail` → `core.dairy_wal_store`, `dairy_rrf_calibrator.contracts`, `expiry_chain_filter.contracts`, `shelf_pos_debiaser.contracts`, `truck_temp_monitor.contracts`

所有跨模块访问均通过各子包公开 `contracts.py`、`service.py` 或 `__init__.py` 门面衔接，无循环依赖，无私有实现穿透。


## 3. 边界条件与可靠性设计

下表汇总系统在数值计算、时间窗口、并发版本、数据隔离及状态同步等关键边界上的工程保护策略：

| 边界场景 | 异常风险与背景 | 工程实现方案 | 代码位置 | 验证测试 |
| --- | --- | --- | --- | --- |
| 规则优先级冲突仲裁 | M4 | 保质期红线窗口采用严格半开区间 `[produced_at, hard_cutoff_at)`，剩余保质期恰好等于品类红线小时数即刻禁售，相邻时段不重复计数 | `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py:18` | `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_exact_cutoff_boundary_is_blocked_half_open` `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_adjacent_half_open_windows_never_double_count` |
| 半开时间与数值区间边界 | M4 | 同一乳品批次同时命中冷车断链、厂家召回、临期红线与封装破损时，按固定优先级表确定主拦截原因并保留全量命中清单，不随规则评估顺序漂移 | `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py:27` | `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_multi_rule_conflict_priority_is_order_independent` `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_recall_beats_expiry_and_seal_when_truck_is_healthy` |
| 并发更新乐观锁冲突拦截 | M6 | SQLite WAL 事务内对冷链禁售策略与车温断链更新执行 `WHERE policy_key = ? AND version = ?` 乐观锁校验，陈旧版本写入抛出 `OptimisticLockConflictError` 防止静默覆盖 | `src/cold_dairy_recall/truck_temp_monitor/service.py:217` | `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_optimistic_lock_rejects_stale_version_on_policy_update` `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_optimistic_lock_enforced_on_telemetry_breach_reporting` |
| 极端得分数值溢出稳定性 | M1 | BM25 分值归一采用最大值平移 Log-Sum-Exp，避免 `+1000` 触发 `OverflowError` 或 `-1000` 触发 `0/0` 下溢，并在归一前剔除 `NaN`/`Inf` 脏特征 | `src/cold_dairy_recall/sku_bm25_retriever/bm25_scorer.py:49` | `tests/test_sku_bm25_retriever.py::TestSkuBm25Retriever::test_extreme_positive_and_negative_scores_stability` `tests/test_sku_bm25_retriever.py::TestSkuBm25Retriever::test_sanitizes_nan_and_inf_scores` |
| 单趟方差归约与零方差保护 | M2 | 协同图分值标准化使用 Welford 单遍流式均值/方差算法抵御大偏移灾难性相消，并在方差 `≤ 1e-12` 时启用零方差保护输出中性 `0.0` | `src/cold_dairy_recall/flavor_graph_recall/culture_graph.py:71` | `tests/test_flavor_graph_recall.py::TestFlavorGraphRecall::test_zero_variance_guard_prevents_divide_by_zero` `tests/test_flavor_graph_recall.py::TestFlavorGraphRecall::test_welford_avoids_catastrophic_cancellation_vs_naive` |
| 空集与零正样本安全评测 | M3 | 异构召回通道分数量纲不可比，采用纯秩次驱动的 RRF 与分位数秩融合，保证任意正单调缩放和平移下的严格排序与分值不变性 | `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py:24` | `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_strict_scale_and_shift_invariance_vs_naive_linear_sum` |
| 多路异构分数融合与位置纠偏 | M3 | 面对单路为空、全部召回为空或全部候选分值非有限数场景时安全返回 `degraded=True` 与明确退化原因码，不抛出除零或空序列异常 | `src/cold_dairy_recall/dairy_rrf_calibrator/rrf_blender.py:55` | `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_all_channels_empty_returns_degraded_without_error` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_partial_channel_empty_preserves_surviving_channel` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_all_non_finite_scores_return_degraded_safely` |
| 版本与参数变更缓存自动失效 | M6 / M3 | 以键序无关的规范化 JSON SHA-256 生成 `policy_digest`，当 M6 提交断链车次或红线调整后自动触发 M3 融合候选池缓存清空，杜绝陈旧召回 | `src/cold_dairy_recall/truck_temp_monitor/thermal_guard.py:55` `src/cold_dairy_recall/dairy_rrf_calibrator/service.py:49` | `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_canonical_digest_is_order_independent_and_sensitive_to_changes` `tests/test_dairy_rrf_calibrator.py::TestDairyRrfCalibrator::test_policy_digest_change_invalidates_cached_fused_pool` |
| 车温单次裁决与受热折减幂等 | M6 / M4 | 车温逐条单次裁决，同车微超温不累计（折减取单次最大值）、重试上报幂等不重复推进版本；未达断链的受热批次照原到期日进临期门禁、按折减后剩余保质期判品类红线，折减计入 `policy_digest` 驱动 M3 缓存按新快照失效重算 | `src/cold_dairy_recall/truck_temp_monitor/service.py:128` `src/cold_dairy_recall/expiry_chain_filter/cutoff_gate.py:53` | `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_same_truck_retry_report_never_double_counts` `tests/test_truck_temp_monitor.py::TestTruckTempMonitor::test_same_truck_micro_excursions_take_max_not_sum` `tests/test_expiry_chain_filter.py::TestExpiryChainFilter::test_heat_exposure_reduction_drops_lot_below_category_redline` `tests/test_end_to_end.py::TestEndToEndColdDairyRecall::test_heat_exposure_pipeline_reduces_shelf_life_and_invalidates_cache_on_new_snapshot` |

## 4. 核心不变式与一致性约束

- **版本与缓存一致性**：每次策略、词典、特征契约或权限配置发生发布或回滚，均生成确定性配置指纹并同步失效关联子系统缓存。
- **并发写原子性**：所有状态切换均在 SQLite WAL 事务内执行版本校验与原子落盘，过期提交直接拒绝并保留错误码。
- **数值与边界稳定性**：概率归一化、方差归约与空集指标计算均经过极端值保护，确保无 `NaN` / `Inf` 或除零异常。

## 5. 运行边界与非目标范围

- 本系统定位为单机离线自足的检索/推荐核心引擎（CLI + 标准库 HTTP 服务），不依赖外部消息队列、分布式向量库或第三方 Python 运行时包。
- 持久化状态默认写入本地 SQLite WAL 数据库与原子 JSON 快照文件；容器部署支持纯标准库跨架构（`arm64` / `amd64`）无网运行。
