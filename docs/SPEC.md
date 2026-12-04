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
