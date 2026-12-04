# 跨境税则商品归类索引技术契约规范（SPEC）

## 1. 模块依赖 DAG 契约

7 个独立业务子包严格遵循单向有向无环依赖，跨模块只允许导入公开 `contracts` / `service` 接口，禁止循环依赖：

```
M1 tariff_entry_ingest
  └──► M2 hs_revision_vault (+ tariff_db)
         └──► M3 shadow_index_pub
                ├──► M4 ruling_revoke_mgr
                └──► M5 chapter_bm25_engine
                       └──► M6 duty_conflict_check
                              └──► M7 customs_replay_audit (+ tariff_db)
```

## 2. 核心数据契约与边界规则

### 2.1 HS 编码前导零保形
- 所有 `hs_code` 必须为 6、8 或 10 位纯数字字符串（如 `"01012100"`、`"03021400"`）。
- 禁止以 `int` 或 `float` 传入或存储，系统同时记录 `leading_zero_count` 供关务核对。

### 2.2 字符级 Offset 对齐契约
- 对含全角字母、数字、组合变音符、中英混排和 Emoji 的商品品名，`tokenize_with_offsets` 为每个 `TokenSpan` 记录 `[char_start, char_end)`。
- 恒等式要求：`raw_text[span.char_start:span.char_end] == span.raw_slice`。

### 2.3 重复业务键冲突归因与生效窗重叠判定
- 同一批次出现相同 `ruling_id` 时，按优先级降序、生效日更晚、先到保留三条规则仲裁，被取代行进入 `ConflictRecord` 并保留差异字段与完整快照。
- 税则生效时间窗显式声明 `interval_mode`（默认 `half_open` 即 `[effective_from, effective_to)`，可选 `closed` 即 `[effective_from, effective_to]`）。同 `hs_code` 重叠区间写入 `OverlapAlert` 并默认阻断放行。

### 2.4 防未来穿越 IDF 与缓存失效契约
- 索引构建与 BM25 平滑 IDF：
  `IDF(t) = ln(1 + (N_eff - df_eff(t) + 0.5) / (df_eff(t) + 0.5))`
  其中 `N_eff` 与 `df_eff(t)` 仅统计满足 `effective_from <= as_of_date` 且未作废的裁定。修改或新增未来生效裁定对历史 `as_of_date` 的 IDF 影响严格为 `0`。
- 快照缓存键固定为 `gen:<generation_id>|fp:<config_fingerprint>|date:<as_of_date>`；权重变更、新世代发布或撤单回滚时立即失效并重建。

### 2.5 异构分数校准、IPS 纠偏与空命中语义
- BM25 分数与字符 n-gram 余弦相似度通过 Z-Score 标准化或 RRF（`1 / (rrf_k + rank)`）融合，满足正比例缩放不变性。
- 曝光位置纠偏采用逆倾向权重 `propensity = max(0.15, (1 / pos) ** ips_decay)`。
- 无命中查询返回 `status_code="EMPTY_MATCH"` 且候选列表为空；离线评估在空正样本与全负场景下返回约定状态码（`ALL_EMPTY_POSITIVE` / `PARTIAL_EMPTY_POSITIVE`），零除零异常。

### 2.6 撤单回滚世代单调性
- 每次撤单回滚后，新签发的 `generation_id` 必须严格大于回滚前当前正式世代号，并在 `ruling_revocations` 中保留工单号、操作员、撤单原因与作废裁定列表。

### 2.7 撤单工单幂等与作废墓碑（TRAP-56/57）
- `ruling_revocations.ticket_id` 建唯一索引：同一工单号的超时重试必须返回首次 `RevocationRecord`（相同 `revocation_id`、`new_generation`、`created_at`），响应带 `idempotent_replay=true`，且不得新增撤单记录或签发新世代。
- 作废裁定写入 `revoked_ruling_tombstones` 持久墓碑（`ruling_id` 主键）。增量包即使原样重传已作废 `ruling_id`（含 `supersede_previous=true`），提交时也必须强制 `status='revoked'`、计入 `BatchCommitResult.suppressed_revoked_ids`、跳过重叠仲裁与同税号取代副作用；发布器与快照加载在任何路径下都按墓碑集合硬过滤，作废裁定永不进入候选排序，跨重启依然有效。

### 2.8 范围感知缺口合并，禁止全量恢复旧版（TRAP-58）
- 撤单后的新正式世代由 `ruling_revoke_mgr.scope_reconcile` 计算 `ScopeMergePlan`：
  - `retained_ids`：撤单前当前正式世代中的有效裁定（含在旧版之后发布的“后续有效裁定”）全部保留，不得被回滚挤出；
  - `gap_fill_ids`：仅从 `rollback_to_generation` 旧世代中挑选与本工单被撤裁定同 HS（或品名二元组谱系强对齐）、在对账日仍有效、且未与保留后来裁定构成近重复同 scope 换版的旧裁定恢复为 `active`；
  - `withheld_ids` / `out_of_revocation_scope`：与后来裁定近重复的旧裁定不恢复；属于其他撤单未打开的谱系（如另一税号的后续换版链）不触碰；
  - 同 HS 大类但品名各有侧重的“部分覆盖”关系允许新旧裁定共存，由 M5 融合排序按查询品名精确路由，后来裁定专属品名不得落到旧税率。
- 每条裁定的动作、原因码、关联裁定与相似度写入 `ScopeDecision` 并随 `ruling_revocations.scope_merge_json` 原子留痕。

### 2.9 撤单/发布/归类并发的同版依据（TRAP-59）
- `TariffSqliteGateway.version_lock`（可重入进程锁）串行化撤单全序列、世代发布与“归类依据捕获 + 检索 + 回执落盘”。
- 归类在锁内一次性读取当前角色世代元数据与最新撤单版本号，并以 `generation_id` 固定该世代检索；审计回执的 `active_generation` 等于检索响应 `generation_id`，`revocation_version` 与采样点一致。
- `index_generations.revocation_version` 记录世代创建时的最新撤单版本；撤单事务在插入撤单记录后把新世代戳回写为该 `revocation_id`，`verify_receipt_version_basis` 据此核验回执与归类结果同版。
