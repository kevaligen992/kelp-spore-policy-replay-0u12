# 契约与数学规格说明 (`kelp_spore_recall`)

## 1. 请求入参规范 (`spore_query_intake`)

| 字段 | 类型 | 物理意义与合法域 | 错误码 |
|---|---|---|---|
| `sea_area` | `str` | 标准牧场海区编码：`SGW`、`ZZD`、`GWU`、`SSA`、`LSH`、`YTA`（支持中文俗称映射） | `UNKNOWN_SEA_AREA` |
| `cultivar` | `str` | 海带品系编码：`HJ-901`、`DF-2`、`RN-1`、`ZK-1`、`B013`（允许 `ANY` 通配） | `UNKNOWN_CULTIVAR` |
| `sst_c` | `float` | 目标海域表层水温（统一折算 `°C`，支持 `°F` / `K` 转换）；合法区间 `[-2.0, 28.0]` | `INVALID_TEMP_BOUND` |
| `salinity_psu` | `float` | 目标海区盐度（`PSU` / `‰`）；合法区间 `[15.0, 40.0]` | `INVALID_SALINITY_BOUND` |
| `raft_depth_m` | `float` | 浮筏吊养水深（`m`）；合法区间 `[1.0, 30.0]` | `INVALID_DEPTH_BOUND` |
| `requested_quota` | `int` | 申请下海孢子帘数量；合法区间 `[1, 5000]` | `INVALID_QUOTA` |
| `observed_at_utc` | `str` | 观测时间，归一化为 ISO-8601 UTC 字符串 | `INVALID_TIMESTAMP` |

## 2. 多路召回融合公式 (`kelp_multi_recall`)

设三路原始分数为：
- 密集匹配通道 $s_{\text{dense}} = \max(0, \cos(\mathbf{v}_q, \mathbf{v}_c))$（品系特征、温盐适应度向量余弦）；
- 稀疏匹配通道 $s_{\text{sparse}}$（品系、基质、标签、水深段 BM25-like 加权得分）；
- 历史成活通道 $s_{\text{hist}}$（历史下海成活率与孢子附着密度先验）。

对每条通道 $m \in \{1, 2, 3\}$ 计算通道均值 $\mu_m$ 与标准差 $\sigma_m$（当 $\sigma_m < 10^{-9}$ 时置零偏置项）：
$$z_{m}(c) = \frac{s_m(c) - \mu_m}{\max(\sigma_m, 10^{-9})}, \qquad \tilde{z}_m(c) = \frac{1}{1 + e^{-z_m(c)}}$$

倒排秩融合得分：
$$\text{RRF}(c) = \sum_{m=1}^{3} \frac{1}{k_{\text{rrf}} + \text{rank}_m(c)}$$

最终融合得分：
$$S_{\text{fused}}(c) = w_{\text{rrf}} \cdot \frac{\text{RRF}(c)}{\max_j \text{RRF}(j)} + w_z \cdot \frac{1}{3}\sum_{m=1}^{3} \tilde{z}_m(c)$$

## 3. 赤潮与超温优先级仲裁 (`redtide_quarantine_gate`)

规则动作优先级严格按以下层级降序排列（与输入列表顺序无关）：
1. `EMBARGO_BAN`（层级 100）：强制禁运封港；
2. `TOXIN_OVERLIMIT`（层级 85）：PST 毒素或赤潮藻密度超红线；
3. `THERMAL_BLEACH_CUTOFF`（层级 70）：水温超过品系白化临界线；
4. `QUARANTINE_HOLD`（层级 55）：临近阈值暂扣复检；
5. `CONDITIONAL_RELEASE`（层级 20）：满足监测条件放行。

所有规则时间窗均按 UTC 半开区间 `[effective_from_utc, effective_until_utc)` 判定。

## 4. IPS 去偏、数值稳定化与 OOD 拒识 (`frond_ips_calibrator`)

- **截断 IPS 权重**：对历史曝光倾向度 $p_c$ 执行截断 $w_c = 1 / \max(p_c, p_{\min})$（默认 $p_{\min}=0.05$），并通过批内平均权重归一化稳定放大倍率。
- **平移稳定化**：对温度 $T > 0$ 与原始 Logits 向量 $\mathbf{x}$，设 $m = \max_i (x_i / T)$：
  $$\text{LogSumExp}_T(\mathbf{x}) = m + \ln \sum_i \exp(x_i / T - m), \qquad \text{Softmax}_T(x_i) = \frac{\exp(x_i / T - m)}{\sum_j \exp(x_j / T - m)}$$
- **Helmholtz 自由能 OOD 判定**：
  $$E(\mathbf{x}) = -T \cdot \text{LogSumExp}_T(\mathbf{x})$$
  当 $E(\mathbf{x}) > \tau_{\text{ood}}$（默认 `-1.15`）或最大对齐度低于下限时，输出 `OOD_REJECTED`。

## 5. Hamilton 最大余额整数配额 (`curtain_quota_mixer`)

给定可分配总额 $Q$ 与各育苗场/海区可用上限 $U_i$、保底量 $L_i$：
1. 计算可分配上限总额 $Q_{\text{eff}} = \min(Q, \sum_i U_i)$；
2. 先分配保底值 $a_i^{(0)} = L_i$，剩余配额 $R = Q_{\text{eff}} - \sum_i L_i$；
3. 按校准确权 $u_i$ 计算连续理想份额 $q_i = R \cdot \frac{u_i}{\sum_j u_j}$，取整得 $a_i = \min(U_i, a_i^{(0)} + \lfloor q_i \rfloor)$；
4. 余量 $R' = Q_{\text{eff}} - \sum_i a_i$ 按余数降序、得分降序、`nursery_id` 升序逐一补齐，严格保证 $\sum_i a_i = Q_{\text{eff}}$。

## 6. 离线评测状态码 (`spore_recall_eval`)

- `OK`：正常计算 `Recall@k`、`NDCG@k` 与 `MRR`。
- `EMPTY_RELEVANT_SET`：真值相关集合为空，跳过宏平均分母并计数，杜绝除零。
- `EMPTY_PREDICTIONS`：预测结果为空且真值非空，记该切片指标为 `0.0` 并单独统计。
- `ALL_NEGATIVE_BUCKET`：预测集合与相关集合全无交集，独立归类为全负分桶以便定位召回盲区。

## 7. 两版规则回放对照与海区可用性 (`spore_replay_compare`)

- **策略快照 `PolicySnapshot`**：开跑时冻结的 `(arm, revision, policy_id, config_hash, payload)`；`arm ∈ {BASELINE, CANDIDATE}`。回放全程按快照内的融合超参、`default_rules` 与校准参数计算，线上版本指针变化不影响回放。
- **单请求回放状态 `ReplayOutcomeStatus`**：`DISPATCH_APPROVED` / `ALL_QUARANTINED` / `OOD_REJECTED` / `INTAKE_REJECTED`。脏请求不抛出，按 `INTAKE_REJECTED` 记录 `error_code` 并继续后续请求。
- **影子安全不变量**：回放不写 `dispatch_chain_entries`、不改 `available_curtains`；回放表（`replay_runs`、`replay_outcomes`、`replay_conclusions`、`replay_conclusion_evidence`、`replay_withdrawals`）仅存在于独立回放库。
- **断点续跑键**：主键 `(run_id, arm, request_id)` 幂等；`processed_requests` 以基线臂已落盘结果计数，`pending_requests = total_requests - processed_requests`。
- **成活证据与撤回**：证据 ID 约定 `SURV-<curtain_id>`；一条证据可被多个 `(sea_area, arm)` 结论引用。撤回 `WithdrawalMessage` 按 `(run_id, survival_record_id)` 幂等登记，引用该证据的结论全部置 `SUSPENDED` 并记录 `withdrawn_evidence_ids`。
- **报告可用范围 `RunUsableScope`**：
  - `FULLY_USABLE`：无任何海区结论被停用；
  - `PARTIALLY_USABLE`：存在停用海区但仍有 `ACTIVE` 海区；
  - `UNUSABLE`：全部海区结论停用或尚无对照结果。
- **分海区对齐指标**：对每个海区，以基线臂 `allowed_ids` 为相关集合、候选臂 `allowed_ids` 为预测集合，复用第 6 节评测器计算 `Recall@k`、`NDCG@k`、`MRR`，并给出两臂 `allocated_total / approved / blocked / ood_rejected` 的差值 `delta`。
