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
| `spore_replay_compare` | 两版召回/禁运策略冻结快照下的历史请求影子回放、断点续跑、撤回扇出停用与分海区对照 | `SporeReplayCompareService.start_or_resume_run` | `tests/test_spore_replay_compare.py` |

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

## 4. 两版规则离线回放对照与撤回扇出 (`spore_replay_compare`)

1. **开跑即冻结**：启动回放时把基线臂（`BASELINE`）与候选臂（`CANDIDATE`）的策略载荷与 `config_hash` 整体复制到独立回放库 `ReplayWalStore`。两臂随后只引用各自快照，即使线上规则发版或回滚，回放结果仍沿用开跑时的版本（快照不可变，回放服务持有私有 gate/calibrator，不接收线上缓存失效广播）。
2. **影子执行零写入**：复用 intake、多路召回、禁运仲裁、IPS 校准与配额混算的纯计算路径，但绝不调用 `KelpDispatchLogService.record_dispatch`，也不修改任何 `SporeCurtainLot.available_curtains`；回放库与生产 `QuarantineWalStore` 物理分离，正式哈希链台账与正式配额不受回放影响。
3. **断点续跑**：每条 `(run_id, arm, request_id)` 结果以 `INSERT OR IGNORE` 幂等落盘；中断后重跑先查检查点跳过已完成请求，进程重启后从同一回放库恢复，不产生重复行。入口校验失败的脏请求记为 `INTAKE_REJECTED` 检查点而非抛异常中断整批。
4. **撤回扇出与可用范围**：每条成活证据 `SURV-<curtain_id>` 可同时支撑多个海区、两臂的结论。撤回消息（允许晚到）按证据 ID 反查全部引用结论并置 `SUSPENDED`，撤回登记幂等。系统按海区汇总三态范围：无撤回 `FULLY_USABLE`、部分海区停用 `PARTIALLY_USABLE`、全部停用 `UNUSABLE`，苗场当天仅可使用仍为 `ACTIVE` 的海区结论。
5. **分海区对照复用评测入口**：以基线臂放行序列为真值、候选臂放行序列为预测，复用 `SporeRecallEvalService` 输出对齐 Recall@k/NDCG@k/MRR，并附两臂配额、拦截、OOD 计数及差值。
