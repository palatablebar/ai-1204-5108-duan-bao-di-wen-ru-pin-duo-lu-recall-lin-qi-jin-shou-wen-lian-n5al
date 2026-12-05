# 接口契约与数据规范 (`cold_dairy_recall`)

## 1. 核心数据对象

### 1.1 乳品批次输入 (`catalog_lots[]`)

| 字段 | 类型 | 说明 |
| --- | --- | --- |
| `sku_id` | `str` | 低温乳品唯一商品编码（如 `DAIRY-PM-400`） |
| `lot_id` | `str` | 生产批次号（如 `LOT-20261203-A01`） |
| `title` | `str` | 商品名称、乳蛋白含量及包装规格描述 |
| `category` | `str` | 品类：`pasteurized_milk` / `chilled_yogurt` / `fermented_drink` |
| `protein_g_per_100ml` | `float` | 每 100ml/100g 乳蛋白含量（克） |
| `volume_ml` | `int` | 包装净含量（ml 或 g） |
| `flavors` | `list[str]` | 风味标签列表 |
| `cultures` | `list[str]` | 发酵菌种列表（如保加利亚乳杆菌、动物双歧杆菌） |
| `truck_id` | `str` | 承运冷藏车编号 |
| `produced_at` | `str` | 生产时间（UTC ISO-8601） |
| `expires_at` | `str` | 到期时间（UTC ISO-8601） |
| `shelf_tier` | `int` | 便利店风幕冷柜层级（1 为视线黄金层，4 为底层） |
| `slot_position` | `int` | 货架展示槽位序号（从 1 开始） |
| `historical_impressions` | `int` | 历史货架曝光次数 |
| `historical_clicks` | `int` | 历史补货选中/动销点击次数 |
| `recalled` | `bool` | 是否处于厂家召回锁定状态 |
| `seal_intact` | `bool` | 冷藏封装完整性检测是否通过 |
| `stock_units` | `int` | 仓库可调拨库存件数 |

### 1.2 冷链策略状态快照 (`ColdChainStateSnapshot`)

存储于 SQLite WAL 表 `coldchain_policy_state`：

- `policy_key` (`str`): 策略主键（默认 `default_chilled_dairy_policy`）
- `version` (`int`): 单调递增乐观锁版本号
- `max_safe_temp_c` / `min_safe_temp_c` / `severe_breach_temp_c` (`float`): 冷藏安全温度区间与严重超温阈值
- `max_excursion_minutes` (`int`): 允许持续超温时长上限（分钟）
- `cutoff_hours_by_category` (`dict[str, float]`): 各乳品品类的临期禁售红线小时数
- `breached_trucks` (`list[str]`): 当前已被判冷链断链的冷藏车集合（排序去重）
- `policy_digest` (`str`): 键顺序无关的规范 JSON SHA-256 摘要，作为下游缓存失效与审计血缘锚点

## 2. 合规硬拦截规则优先级

`expiry_chain_filter` 对所有候选批次按固定优先级裁决：

1. `P0` `CHAIN_THERMAL_BREACH`：承运车 `truck_id` 位于已提交的 `breached_trucks` 集合中
2. `P1` `LOT_RECALL_HOLD`：批次处于厂家召回锁定
3. `P2` `EXPIRY_REDLINE_EXPIRED`：评估时刻不满足半开区间 `[produced_at, expires_at - cutoff_hours)` 中的右开边界（即 `eval_time >= hard_cutoff_at`）
4. `P3` `FUTURE_PRODUCTION_LOT`：评估时刻早于生产时间（`eval_time < produced_at`）
5. `P4` `SEAL_INTEGRITY_FAIL`：冷藏封装破损
6. `P5` `ZERO_STOCK_UNAVAILABLE`：可补库存为 0

## 3. 候选守恒与审计血缘不变量

`restock_audit_trail` 每次落盘均核验以下硬不变量：

- **分区互斥**：`approved_skus`、`blocked_skus` 与 `truncated_skus` 两两交集必须为空，禁售批次绝不可泄漏至推荐单或截断溢出区。
- **数量守恒**：`len(fused_skus) == len(approved_skus) + len(blocked_in_fused_skus) + len(truncated_skus)`。
- **版本血缘一致**：M6 状态快照、M3 融合结果、M4 拦截结果与 M5 纠偏结果的 `policy_version` 与 `policy_digest` 必须完全一致。
- **原子落盘**：审计 JSON 导出采用同目录临时文件写入、`flush`、`os.fsync` 后执行 `os.replace`，确保不会出现半写入残缺文件。

## 4. HTTP 诊断与推理接口

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| `GET` | `/healthz` | 返回服务健康状态、SQLite `journal_mode`、当前 `policy_version` 与 `policy_digest` |
| `GET` | `/routes` | 返回全部已注册 HTTP 端点清单 |
| `GET` | `/api/coldchain/state` | 查询 SQLite WAL 中最新的冷链策略快照与近期车温事件 |
| `POST` | `/api/coldchain/breach` | 提交冷链车温观测事件；支持 `expected_version` 乐观锁，冲突时返回 `409 Conflict` |
| `POST` | `/api/coldchain/policy` | 乐观锁更新温度阈值、品类临期红线或解除断链车次，冲突返回 `409 Conflict` |
| `POST` | `/api/recall/bm25` | 调用 M1 执行低温乳品 BM25 文本召回 |
| `POST` | `/api/recall/flavor-graph` | 调用 M2 执行口味与发酵菌种协同图召回 |
| `POST` | `/api/recall/pipeline` | 执行 M1→M2→M3→M4→M5→M7 全链路补货召回与审计落盘 |
| `GET` | `/api/audit/runs` | 查询 SQLite WAL 中近期补货审计记录 |

## 5. CLI 子命令

- `python3 -m cold_dairy_recall.cli demo`：运行正常冷链目录样例并输出完整 JSON 结果
- `python3 -m cold_dairy_recall.cli degraded`：运行含断链、临期边界、零方差与空查询探测的退化样例
- `python3 -m cold_dairy_recall.cli recall --catalog <path> [--query ...] [--seed-flavors ...] [--top-k N]`：自定义目录召回
- `python3 -m cold_dairy_recall.cli report-temp-breach --truck-id <id> --temp-c <float> [--expected-version N]`：提交冷链车温超温告警
