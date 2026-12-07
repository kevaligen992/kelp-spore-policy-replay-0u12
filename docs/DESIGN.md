# 深海海带育苗孢子帘多路召回与赤潮禁运联动引擎 设计文档

## 1. 工程定位与应用场景
- 所属方向：AI/ML - 搜索与推荐（多路召回与履约禁售联动）
- 服务角色：面向海洋牧场育苗调度员与水产检疫审核员，针对深海海带（*Saccharina japonica*）孢子帘下海排期场景，执行请求规范化、三路异构召回融合、赤潮毒素与表层水温超温禁运拦截、IPS 位置纠偏与自由能 OOD 拒识、育苗场整数配额分配及可验真台账记录。
- 交付形态：纯 Python 3.11 标准库后端引擎（CLI 子命令 + `ThreadingHTTPServer` JSON API + SQLite WAL 状态库）。

## 2. 子包架构与依赖拓扑

系统按单向无环图（DAG）拆分为 8 个职责独立子包（均位于 `src/kelp_spore_recall/` 下，跨模块仅经 `__init__.py`、`contracts.py`、`service.py` 公开契约调用）：

| 子包名称 | 核心职责 | 公开服务入口 | 对应测试 |
|---|---|---|---|
| `spore_query_intake` | 牧场海区/品系解析、温度单位换算与温盐深边界校验 | `SporeQueryIntakeService.normalize` | `tests/test_spore_query_intake.py` |
| `kelp_multi_recall` | 密集向量余弦、稀疏 BM25 关键词、历史成活率三路 RRF + Z-Score 融合 | `KelpMultiRecallService.recall` | `tests/test_kelp_multi_recall.py` |
| `redtide_quarantine_gate` | 赤潮藻密度/PST 毒素/超温禁运优先级仲裁与 `config_hash` 缓存 | `RedtideQuarantineGateService.screen` | `tests/test_redtide_quarantine_gate.py` |
| `frond_ips_calibrator` | 曝光位置 IPS 纠偏、±500 平移 LogSumExp/Softmax 校准、Helmholtz OOD 拒识 | `FrondIpsCalibratorService.calibrate` | `tests/test_frond_ips_calibrator.py` |
| `curtain_quota_mixer` | 最大余额法（Hamilton）整数苗帘配额分配与容量上限守恒 | `CurtainQuotaMixerService.allocate` | `tests/test_curtain_quota_mixer.py` |
| `redtide_rule_hub` | SQLite WAL `BEGIN IMMEDIATE` 规则发版/回滚乐观锁与下游缓存失效广播 | `RedtideRuleHubService.publish` | `tests/test_redtide_rule_hub.py` |
| `kelp_dispatch_log` | SHA-256 哈希链调拨/拦截台账、全链篡改核验与原子 JSON 导出 | `KelpDispatchLogService.record` | `tests/test_kelp_dispatch_log.py` |
| `spore_recall_eval` | 离线 Recall@k、NDCG@k、MRR 评测及空集/全负分桶保护 | `SporeRecallEvalService.evaluate` | `tests/test_spore_recall_eval.py` |

顶层编排与运行时入口：
- `quarantine_wal.py`：SQLite WAL 持久化、乐观锁版本指针与不可写路径内存降级层。
- `pipeline.py`：串联 8 个子包的完整调度流水线与脏样本降级演练入口。
- `cli.py`：`demo` / `degraded` / `recall` / `rules` / `eval` 五类子命令入口。
- `server.py`：多线程标准库 HTTP JSON 服务（端口默认 `8000`，容器映射 `20009:8000`）。

## 3. 核心风控与算法稳健性设计
1. **尺度不变多路融合**：三路召回先按独立通道执行带零方差保护的 Z-Score 归一化，再与倒排秩融合（RRF）加权组合，防止单一通道百倍放缩吞噬其余通道高相关苗帘。
2. **规则顺序无关仲裁**：无论赤潮、毒素、超温或禁运规则以何种数组顺序传入，仲裁器按 `(priority_tier, severity_score, effective_from_utc, rule_id)` 全序排列并校验 UTC 半开生效区间 `[effective_from, effective_until)`。
3. **数值溢出与分布外防护**：IPS 纠偏与温度缩放校准在指数前统一减去局部最大值 `max(logit / T)`，并与 50 位精度 `Decimal` 参考结果对齐；通过 Helmholtz 自由能阈值拦截未知热带海藻等分布外查询。
4. **配额整数守恒**：采用带容量封顶与保底约束的最大余额分配，确保总下发苗帘数严格等于可执行需求总额。
5. **版本广播与不可变台账**：规则发版或回滚在 `BEGIN IMMEDIATE` 事务中核对 `expected_revision`，更新 `config_hash` 后立即失效 `redtide_quarantine_gate`、`frond_ips_calibrator` 与 `kelp_dispatch_log` 缓存；所有调度/禁运决策写入 SHA-256 哈希链。
