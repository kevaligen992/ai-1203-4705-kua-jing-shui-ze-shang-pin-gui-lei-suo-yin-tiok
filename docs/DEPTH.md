# 深度设计与验证登记（DEPTH）

- 领域与标准子方向：`AI/ML - 搜索与推荐`
- 核心场景：跨境税则商品归类索引（税则修订增量包接入、双版本影子比对、作废裁定撤单回滚与可重放审计）
- 运行基线：Python 3.11 纯标准库（SQLite WAL + 原子临时文件快照 + ThreadingHTTPServer）

## 功能模块

| 模块 | 使用者动作 | 入口 | 核心文件 | 测试 |
|---|---|---|---|---|
| M1 税则子目解析与冲突归因 | 解析税则增量包、保留前导零 HS 编码、对齐字符 Offset 并归因重复键冲突 | `POST /api/v1/ingest` | `src/customs_hs_bulletin/tariff_entry_ingest/contracts.py` `src/customs_hs_bulletin/tariff_entry_ingest/service.py` | `tests/test_tariff_entry_ingest.py` |
| M2 税则修订库与重叠检测 | 将修订包持久化至 SQLite WAL 并检测同税号生效区间重叠 | `POST /api/v1/ingest` | `src/customs_hs_bulletin/hs_revision_vault/contracts.py` `src/customs_hs_bulletin/hs_revision_vault/service.py` | `tests/test_hs_revision_vault.py` |
| M3 双版本影子索引发布 | 按截止日期仅用历史生效裁定计算 IDF 并维护配置指纹缓存失效 | `POST /api/v1/shadow/publish` | `src/customs_hs_bulletin/shadow_index_pub/contracts.py` `src/customs_hs_bulletin/shadow_index_pub/service.py` | `tests/test_shadow_index_pub.py` |
| M4 作废裁定撤单回滚 | 撤回作废裁定、范围感知缺口合并并回滚至安全基线，同时令新世代号严格单调递增 | `POST /api/v1/rulings/revoke` | `src/customs_hs_bulletin/ruling_revoke_mgr/contracts.py` `src/customs_hs_bulletin/ruling_revoke_mgr/service.py` `src/customs_hs_bulletin/ruling_revoke_mgr/scope_reconcile.py` | `tests/test_ruling_revoke_mgr.py` `tests/test_revocation_hardening.py` |
| M5 章目 BM25 多路检索 | 校准融合章目 BM25 与品名语义余弦分数，支持 IPS 纠偏与空命中保护 | `POST /api/v1/classify` | `src/customs_hs_bulletin/chapter_bm25_engine/contracts.py` `src/customs_hs_bulletin/chapter_bm25_engine/service.py` | `tests/test_chapter_bm25_engine.py` |
| M6 双版本归类差异校验 | 对照正式与影子世代归类结果，识别 HS 切换与税率跳变并给出放行裁决 | `POST /api/v1/shadow/compare` | `src/customs_hs_bulletin/duty_conflict_check/contracts.py` `src/customs_hs_bulletin/duty_conflict_check/service.py` | `tests/test_duty_conflict_check.py` |
| M7 归类审计回执与重放 | 持久化绑定世代与撤单版本的审计回执，原子导出 JSON 快照并支持重放核验 | `GET /api/v1/audit` | `src/customs_hs_bulletin/customs_replay_audit/contracts.py` `src/customs_hs_bulletin/customs_replay_audit/service.py` | `tests/test_customs_replay_audit.py` |

## 陷阱登记（TRAP）

| 编号 | 领域风险 | 正确处理 | 处理位置 | 验证测试 |
|---|---|---|---|---|
| TRAP-42 | 未来生效税则裁定渗入历史 IDF 统计导致时间穿越 | 索引构建按 `as_of_date` 过滤掉 `effective_from > as_of_date` 的未来裁定后再统计 DF/IDF | `src/customs_hs_bulletin/shadow_index_pub/service.py:106` | `tests/test_shadow_index_pub.py::TestShadowIndexPub::test_trap42_future_ruling_does_not_leak_idf` |
| TRAP-43 | 无命中查询或空正样本评估桶导致 NDCG/F1/PR-AUC 除零崩溃 | 查询无命中返回 `EMPTY_MATCH`，评测显式统计空正样本数与约定状态码 | `src/customs_hs_bulletin/chapter_bm25_engine/service.py:124` | `tests/test_chapter_bm25_engine.py::TestChapterBm25Engine::test_trap43_empty_positive_and_no_hit_safety` |
| TRAP-45 | 全角字符、中英混排与 Emoji 归一切词导致原文字符 Offset 错位 | 逐原字符步进追踪 `[char_start, char_end)` 并保留 `raw_slice` 原文切片 | `src/customs_hs_bulletin/tariff_entry_ingest/service.py:39` | `tests/test_tariff_entry_ingest.py::TestTariffEntryIngest::test_trap45_mixed_script_emoji_offset_alignment` |
| TRAP-50 | BM25 与语义余弦分数尺度悬殊直接相加及曝光位置偏置 | 采用 Z-Score/RRF 校准融合保证尺度不变，并引入 IPS 逆倾向加权纠偏 | `src/customs_hs_bulletin/chapter_bm25_engine/service.py:42` | `tests/test_chapter_bm25_engine.py::TestChapterBm25Engine::test_trap50_heterogeneous_scale_invariance_and_ips` |
| TRAP-54 | 配置变更或撤单回滚后仍复用陈旧索引缓存及阶段环依赖 | 缓存键绑定 `(generation_id, config_fingerprint, as_of_date)` 并前置 DAG 环检测 | `src/customs_hs_bulletin/shadow_index_pub/service.py:181` | `tests/test_shadow_index_pub.py::TestShadowIndexPub::test_trap54_config_change_and_cycle_cache_invalidation` |
| TRAP-08 | 带前导零 HS 编码被转成整数丢失前导零导致对账错码 | 强制字符串输入校验，拒绝数值类型并原样保留前导零与计数 | `src/customs_hs_bulletin/tariff_entry_ingest/service.py:114` | `tests/test_tariff_entry_ingest.py::TestTariffEntryIngest::test_trap08_leading_zero_hs_code_preserved` |
| TRAP-14 | 重复裁定编号取值冲突时静默覆盖或整批丢弃 | 按优先级与生效日仲裁胜出记录，被取代记录与字段差异写入冲突归因表 | `src/customs_hs_bulletin/tariff_entry_ingest/service.py:216` | `tests/test_tariff_entry_ingest.py::TestTariffEntryIngest::test_trap14_duplicate_ruling_key_conflict_attribution` |
| TRAP-25 | 同 HS 编码多版本生效时间重叠导致线上取到不确定版本 | 显式声明半开/闭区间并逐对检测重叠窗口，生成 `OverlapAlert` 并阻断放行 | `src/customs_hs_bulletin/hs_revision_vault/service.py:25` | `tests/test_hs_revision_vault.py::TestHsRevisionVault::test_trap25_effective_window_overlap_detection` |
| TRAP-56 | 已作废裁定随增量包重传（尤其带 supersede）被 `INSERT OR REPLACE` 重置为 active 并重回候选排序 | `revoked_ruling_tombstones` 持久墓碑为最终权威；提交时强制 `revoked`、跳过重叠/取代副作用，发布与快照加载按墓碑硬过滤，跨重启生效 | `src/customs_hs_bulletin/hs_revision_vault/service.py:150` `src/customs_hs_bulletin/shadow_index_pub/service.py:104` | `tests/test_revocation_hardening.py::RevocationHardeningTestCase::test_04_retransmitted_revoked_ruling_never_ranks` |
| TRAP-57 | 同一撤单工单超时重试被当成新工单，重复插入撤单记录并重复换版 | `ticket_id` 唯一索引 + 锁内查重；命中即重建首次 `RevocationOutcome`（`idempotent_replay=true`），不发布新世代；唯一索引兜底跨进程竞争 | `src/customs_hs_bulletin/ruling_revoke_mgr/service.py:71` | `tests/test_revocation_hardening.py::TicketIdempotencyHttpTestCase` |
| TRAP-58 | 撤单后全量恢复回滚目标旧版，把后来有效裁定（仅部分覆盖待撤 scope）整批挤出，仍适用品名按旧税率归类 | `ScopeMergePlan` 保留当前正式世代全部后来裁定，仅按 HS/品名谱系把有效旧裁定作为缺口补回；近重复换版旧裁定扣留，部分覆盖共存交由排序路由，裁决随 `scope_merge_json` 留痕 | `src/customs_hs_bulletin/ruling_revoke_mgr/scope_reconcile.py` | `tests/test_revocation_hardening.py::RevocationHardeningTestCase::test_02_partial_later_scope_is_preserved_and_old_gap_filled` `...::test_06_shipped_sample_partial_flow_keeps_all_later_lineages` |
| TRAP-59 | 撤单与新版发布并发时，归类读到的世代与事后采样的撤单版本分属不同一致点，回执依据错版 | 网关 `version_lock` 串行化撤单/发布/归类依据捕获+检索+回执；归类固定到捕获世代；世代回写 `revocation_version` 戳，回执版本与戳一致才可重放核验 | `src/customs_hs_bulletin/bulletin_pipeline.py:190` `src/customs_hs_bulletin/tariff_db.py:125` | `tests/test_revocation_hardening.py::ConcurrentVersionBasisTestCase` |
