> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 短保低温乳品多路召回与临期禁售温链联动 (`cold_dairy_recall`)

面向便利店低温乳品（巴氏杀菌鲜奶、低温活性酸奶、风味发酵乳、冷萃乳饮）的纯 Python 3.11 标准库后端服务。系统围绕门店补货检索与冷链车温状态联动，在多路召回、异构秩融合、保质期红线硬拦截、货架位置偏置纠偏与审计台账持久化之间传递一致的策略版本与配置摘要，输出位置纠偏后的可补乳品单与临期停售剔除记录。

## 核心能力

- **M1 `sku_bm25_retriever`**：低温乳品品类、乳蛋白含量、包装规格与卖点词的 BM25 文本召回，以及基于平移 Log-Sum-Exp 的极端分值数值稳定归一。
- **M2 `flavor_graph_recall`**：口味与发酵菌种（保加利亚乳杆菌、嗜热链球菌、动物双歧杆菌等）协同图召回，采用 Welford 单遍流式统计与零方差防除零标准化。
- **M3 `dairy_rrf_calibrator`**：异构多路倒数秩融合（RRF）与分位数秩校准，保障正单调尺度不变性、空召回退化安全语义及按策略摘要自动失效的候选池缓存。
- **M4 `expiry_chain_filter`**：保质期红线半开区间 `[produced_at, hard_cutoff_at)` 校验，与冷车断链、召回锁定、封装破损的多规则固定优先级硬拦截；受热未断链批次照原到期日进门禁，按折减后剩余保质期判品类红线。
- **M5 `shelf_pos_debiaser`**：便利店风幕冷柜首屏/黄金视线层位置偏置逆倾向加权（IPS / SNIPS）纠偏，避免底层高新鲜度短保单品被头部曝光淹没。
- **M6 `truck_temp_monitor`**：基于 SQLite WAL 的冷链配送车温告警、临期禁售版本乐观锁更新，以及键顺序无关的规范化策略摘要（`policy_digest`）生成；车温逐条单次裁决，微超温不累计、重试幂等，未断链受热按车折减剩余保质期并驱动下游缓存失效。
- **M7 `restock_audit_trail`**：补货推荐清单与临期剔除记录的 SQLite WAL 台账落盘、原子 JSON 导出（临时文件 + `fsync` + `os.replace`）及候选守恒核验。

## 目录结构

```text
.
├── configs/
│   └── dairy_coldchain_policy.json
├── docs/
│   └── SPEC.md
├── sample_data/
│   ├── chilled_dairy_catalog.json
│   └── degraded_coldchain_batch.json
├── src/
│   └── cold_dairy_recall/
│       ├── core/
│       ├── sku_bm25_retriever/
│       ├── flavor_graph_recall/
│       ├── dairy_rrf_calibrator/
│       ├── expiry_chain_filter/
│       ├── shelf_pos_debiaser/
│       ├── truck_temp_monitor/
│       ├── restock_audit_trail/
│       ├── cli.py
│       └── server.py
└── tests/
```

## 快速运行

仅依赖 Python 3.11+ 标准库，无需安装任何第三方包。

### 运行全部测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 运行命令行工作流

```bash
# 正常冷链批次演示（输出结构化 JSON）
PYTHONPATH=src python3 -m cold_dairy_recall.cli demo

# 退化与脏数据批次演示（极端分值、零方差、断链超温、边界临期、空召回）
PYTHONPATH=src python3 -m cold_dairy_recall.cli degraded

# 自定义查询与目录文件召回
PYTHONPATH=src python3 -m cold_dairy_recall.cli recall \
  --catalog sample_data/chilled_dairy_catalog.json \
  --query "高蛋白 巴氏鲜奶 4.0g 250ml" \
  --top-k 5

# 上报冷链配送车超温告警并推进策略版本
PYTHONPATH=src python3 -m cold_dairy_recall.cli report-temp-breach \
  --truck-id TRK-SH-09 \
  --temp-c 10.4 \
  --duration-min 25 \
  --expected-version 1
```

### 启动 HTTP 诊断与推理服务

```bash
PYTHONPATH=src python3 -m cold_dairy_recall.server --host 127.0.0.1 --port 8000
```

主要端点：

- `GET /healthz`：服务探活与当前冷链策略版本、摘要状态
- `GET /routes`：列出全部可用 HTTP 路由
- `GET /api/coldchain/state`：查询 SQLite WAL 中最新的冷链禁售策略与断链车次
- `POST /api/coldchain/breach`：提交冷车超温告警并乐观锁升级策略版本
- `POST /api/recall/bm25`：调用 M1 文本召回
- `POST /api/recall/flavor-graph`：调用 M2 菌种口味协同图召回
- `POST /api/recall/pipeline`：执行 M1→M2→M3→M4→M5→M7 全链路补货召回与审计留痕
- `GET /api/audit/runs`：查询最近补货审计台账记录

## 容器部署

```bash
docker compose up --build -d
curl http://127.0.0.1:18308/healthz
```

