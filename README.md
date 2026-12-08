> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# kelp_spore_recall — 深海海带育苗孢子帘多路召回与赤潮禁运联动引擎

面向海洋牧场海带育苗孢子帘调度与赤潮禁运联锁场景，采用 Python 3.11 纯标准库构建的零第三方依赖多模块后端引擎。系统接收海区、品系与水文请求，融合密集向量、稀疏特征与历史成活率三路召回，叠加赤潮毒素及水温禁运优先级仲裁、IPS 曝光去偏与自由能分布外拒识、Hamilton 最大余额整数配额分配，并通过 SQLite WAL 乐观锁与 SHA-256 哈希链台账记录全流程审计凭证。

## 目录结构

- `src/kelp_spore_recall/spore_query_intake/`：牧场请求解析、俗称映射与温盐边界校核
- `src/kelp_spore_recall/kelp_multi_recall/`：三路异构召回与 Z-Score + RRF 尺度不变融合
- `src/kelp_spore_recall/redtide_quarantine_gate/`：赤潮毒素、超温白化与禁运规则优先级仲裁及缓存
- `src/kelp_spore_recall/frond_ips_calibrator/`：曝光位置 IPS 纠偏、平移 Softmax 校准与自由能 OOD 拒识
- `src/kelp_spore_recall/curtain_quota_mixer/`：最大余额整数苗帘配额分配与容量守恒校验
- `src/kelp_spore_recall/redtide_rule_hub/`：SQLite WAL `BEGIN IMMEDIATE` 规则发版/回滚及下游缓存失效广播
- `src/kelp_spore_recall/kelp_dispatch_log/`：SHA-256 防篡改台账与临时文件原子 JSON 导出
- `src/kelp_spore_recall/spore_recall_eval/`：空集与全负分桶安全的离线检索指标评测
- `src/kelp_spore_recall/spore_replay_compare/`：两版召回/禁运规则冻结快照的历史请求影子回放、断点续跑、成活记录撤回扇出停用与分海区可用范围对照
- `src/kelp_spore_recall/quarantine_wal.py`：SQLite WAL 持久层与不可写路径降级保护
- `src/kelp_spore_recall/pipeline.py`、`cli.py`、`server.py`：全链路调度编排、CLI 子命令与 HTTP JSON API

## 快速运行（零第三方依赖）

### 1. 运行全量单元测试

```bash
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v
```

### 2. CLI 子命令体验

```bash
# 运行标准场景 + 赤潮拦截 + OOD 拒识演示
PYTHONPATH=src python3 -m kelp_spore_recall.cli demo

# 运行脏数据与不可写路径降级演示
PYTHONPATH=src python3 -m kelp_spore_recall.cli degraded

# 执行单次海区召回与配额调度
PYTHONPATH=src python3 -m kelp_spore_recall.cli recall --sea-area SGW --cultivar HJ-901 --sst 11.5 --salinity 31.5 --depth 5.0 --quota 37

# 查看/发布/回滚规则版本
PYTHONPATH=src python3 -m kelp_spore_recall.cli rules --action status

# 运行离线评测探针
PYTHONPATH=src python3 -m kelp_spore_recall.cli eval --eval-file sample_data/spore_eval_slices.json --k 3

# 两版规则影子回放同批历史调拨请求（独立回放库，不写正式台账/配额），输出分海区对照
PYTHONPATH=src python3 -m kelp_spore_recall.cli replay --action run \
  --run-id REPLAY-BATCH-01 --replay-db /tmp/kelp_replay/batch01.sqlite \
  --baseline-revision 1 --candidate-policy-file configs/kelp_policy_candidate.json --top-k 3

# 评测中断后续跑（按 run/arm/request 检查点跳过已完成项）
PYTHONPATH=src python3 -m kelp_spore_recall.cli replay --action resume \
  --run-id REPLAY-BATCH-01 --replay-db /tmp/kelp_replay/batch01.sqlite --top-k 3

# 迟到的成活记录撤回：扇出停用所有引用该记录的海区结论，重判报告可用范围
PYTHONPATH=src python3 -m kelp_spore_recall.cli replay --action withdraw \
  --run-id REPLAY-BATCH-01 --replay-db /tmp/kelp_replay/batch01.sqlite \
  --withdrawal-file sample_data/survival_withdrawals.json

# 只读取分海区对照报告
PYTHONPATH=src python3 -m kelp_spore_recall.cli replay --action report \
  --run-id REPLAY-BATCH-01 --replay-db /tmp/kelp_replay/batch01.sqlite
```

### 3. 启动 HTTP 服务与 Docker Compose

```bash
# 本地启动（默认端口 8000）
PYTHONPATH=src python3 -m kelp_spore_recall.server --host 0.0.0.0 --port 8000

# Docker Compose 启动（宿主机端口 20009 -> 容器 8000）
docker compose up -d --build
curl -s http://127.0.0.1:20009/healthz
curl -s http://127.0.0.1:20009/routes
```

## API 路由清单

- `GET /healthz`：服务健康探针与当前生效 `config_hash`
- `GET /routes`：全部 JSON 路由与方法清单
- `GET /api/rules/active`：查询当前生效赤潮与超温规则版本
- `POST /api/rules/publish`：带 `expected_revision` 乐观锁发布新版规则并广播失效缓存
- `POST /api/rules/rollback`：带 `expected_revision` 回滚至指定历史规则版本
- `POST /api/recall/dispatch`：执行请求校核、多路召回、赤潮拦截、IPS 校准与整数配额分配
- `POST /api/quarantine/screen`：独立执行赤潮毒素与超温禁运规则优先级仲裁
- `GET /api/ledger/entries`：查询哈希链调度与拦截台账及完整链条校验结果
- `POST /api/ledger/export`：原子临时文件写入并导出台账 JSON 快照
- `POST /api/eval/metrics`：计算切片级 Recall@k、NDCG@k 与 MRR
- `POST /api/replay/runs`：按冻结的两版策略快照启动/续跑历史请求影子回放，返回分海区对照
- `GET /api/replay/runs`：查询回放报告与系统判定的海区可用范围（`run_id` 必填）
- `POST /api/replay/withdrawals`：登记迟到的成活记录撤回并扇出停用相关海区结论

## 设计与规格文档

- 架构与模块说明见 [docs/DESIGN.md](docs/DESIGN.md)
- 数据契约与数学公式见 [docs/SPEC.md](docs/SPEC.md)
