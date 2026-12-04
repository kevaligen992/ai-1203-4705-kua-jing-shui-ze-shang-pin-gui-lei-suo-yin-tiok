"""M3 双版本影子索引发布服务：防未来穿越 IDF 计算与配置/世代变更缓存失效。"""

from __future__ import annotations

import hashlib
import json
import math
from collections import Counter, defaultdict
from typing import Any, Iterable

from customs_hs_bulletin.hs_revision_vault.contracts import StoredTariffRuling
from customs_hs_bulletin.hs_revision_vault.service import (
    HsRevisionVaultService,
    is_effective_on,
)
from customs_hs_bulletin.shadow_index_pub.contracts import (
    IndexGenerationMeta,
    IndexedTariffDoc,
    ShadowIndexSnapshot,
)
from customs_hs_bulletin.tariff_db import TariffSqliteGateway, utc_now_iso
from customs_hs_bulletin.tariff_entry_ingest.service import tokenize_with_offsets


def compute_config_fingerprint(config: dict[str, Any]) -> str:
    """对排序与索引构建配置计算确定性 SHA-256 摘要，用于缓存失效判定。"""
    canonical = json.dumps(config, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def verify_stage_dag(stage_edges: dict[str, Iterable[str]]) -> list[str]:
    """校验多阶段索引构建依赖图无环并返回拓扑顺序，存在环则立即抛错。"""
    indegree: dict[str, int] = {node: 0 for node in stage_edges}
    adj: dict[str, list[str]] = defaultdict(list)
    for node, deps in stage_edges.items():
        for dep in deps:
            if dep not in indegree:
                indegree[dep] = 0
            adj[dep].append(node)
            indegree[node] += 1

    queue = sorted(node for node, deg in indegree.items() if deg == 0)
    order: list[str] = []
    while queue:
        cur = queue.pop(0)
        order.append(cur)
        for nxt in sorted(adj.get(cur, [])):
            indegree[nxt] -= 1
            if indegree[nxt] == 0:
                queue.append(nxt)
        queue.sort()

    if len(order) != len(indegree):
        cycle_nodes = sorted(node for node, deg in indegree.items() if deg > 0)
        raise ValueError(f"INDEX_STAGE_CYCLE_DETECTED:{','.join(cycle_nodes)}")
    return order


class ShadowIndexPublisher:
    """管理 active/shadow 双版本索引世代、严格历史 IDF 计算与缓存失效。"""

    DEFAULT_STAGE_DAG: dict[str, tuple[str, ...]] = {
        "filter_effective": (),
        "tokenize_corpus": ("filter_effective",),
        "compute_idf": ("tokenize_corpus",),
        "build_postings": ("compute_idf",),
    }

    def __init__(
        self,
        gateway: TariffSqliteGateway,
        vault: HsRevisionVaultService,
    ) -> None:
        self.gateway = gateway
        self.vault = vault
        self._cache: dict[str, ShadowIndexSnapshot] = {}
        self._build_counter = 0

    def _row_to_meta(self, row: dict[str, Any]) -> IndexGenerationMeta:
        keys = row.keys() if hasattr(row, "keys") else []
        return IndexGenerationMeta(
            generation_id=int(row["generation_id"]),
            role=str(row["role"]),
            parent_generation=int(row["parent_generation"]) if row["parent_generation"] is not None else None,
            as_of_date=str(row["as_of_date"]),
            config_fingerprint=str(row["config_fingerprint"]),
            ruling_ids=tuple(json.loads(str(row["ruling_ids_json"]))),
            revoked_ids=tuple(json.loads(str(row["revoked_ids_json"]))),
            status=str(row["status"]),
            note=str(row["note"]),
            created_at=str(row["created_at"]),
            revocation_version=int(row["revocation_version"]) if "revocation_version" in keys else 0,
        )

    def invalidate_cache(self, reason: str = "") -> int:
        """清空内存索引快照缓存，返回清除条目数。"""
        cleared = len(self._cache)
        self._cache.clear()
        return cleared

    @property
    def build_counter(self) -> int:
        """返回真实触发索引重建的次数（用于核验缓存命中与失效行为）。"""
        return self._build_counter

    def publish_generation(
        self,
        as_of_date: str,
        config: dict[str, Any],
        role: str = "active",
        note: str = "",
        explicit_ruling_ids: Iterable[str] | None = None,
        revoked_ids: Iterable[str] = (),
        parent_generation: int | None = None,
        revocation_version: int | None = None,
    ) -> ShadowIndexSnapshot:
        """基于截止日 as_of_date 仅纳入历史已生效裁定，生成新索引世代并落库。

        作废墓碑中的裁定在任何发布路径下都被硬性排除；``revocation_version``
        记录发布时刻最新撤单版本，供归类回执与检索世代做同版核验。
        """
        if role not in {"active", "shadow"}:
            raise ValueError(f"UNSUPPORTED_INDEX_ROLE:{role}")

        # 与撤单编排共享同一进程版本锁（RLock 可重入：撤单流程持锁调用本方法）
        with self.gateway.version_lock:
            return self._publish_generation_locked(
                as_of_date=as_of_date,
                config=config,
                role=role,
                note=note,
                explicit_ruling_ids=explicit_ruling_ids,
                revoked_ids=revoked_ids,
                parent_generation=parent_generation,
                revocation_version=revocation_version,
            )

    def _publish_generation_locked(
        self,
        as_of_date: str,
        config: dict[str, Any],
        role: str,
        note: str,
        explicit_ruling_ids: Iterable[str] | None,
        revoked_ids: Iterable[str],
        parent_generation: int | None,
        revocation_version: int | None,
    ) -> ShadowIndexSnapshot:
        verify_stage_dag(self.DEFAULT_STAGE_DAG)
        config_fp = compute_config_fingerprint(config)
        revoked_set = set(revoked_ids)
        # 持久化墓碑是作废裁定的最终权威：重传增量包也不能让其回到候选集
        tombstone_set = set(self.vault.list_revoked_tombstone_ids())
        excluded_revoked = revoked_set | tombstone_set
        stamped_rev_version = (
            int(revocation_version) if revocation_version is not None else self.gateway.max_revocation_id()
        )

        if explicit_ruling_ids is not None:
            pool = self.vault.list_rulings(ruling_ids=explicit_ruling_ids)
        else:
            pool = self.vault.list_rulings(status="active")

        eligible: list[StoredTariffRuling] = []
        excluded_future: list[str] = []
        for ruling in pool:
            if ruling.ruling_id in excluded_revoked or ruling.status == "revoked":
                continue
            if ruling.effective_from > as_of_date:
                # 严防未来时间特征穿越：未来生效裁定绝不参与历史 IDF 与倒排统计
                excluded_future.append(ruling.ruling_id)
                continue
            if is_effective_on(ruling.effective_from, ruling.effective_to, as_of_date, ruling.interval_mode):
                eligible.append(ruling)

        eligible_ids = tuple(sorted(r.ruling_id for r in eligible))
        revoked_tuple = tuple(sorted(revoked_set))
        now_ts = utc_now_iso()

        with self.gateway.transaction() as conn:
            if role == "active":
                conn.execute("UPDATE index_generations SET status = 'archived' WHERE role = 'active' AND status = 'current'")
            else:
                conn.execute("UPDATE index_generations SET status = 'archived' WHERE role = 'shadow' AND status = 'current'")
            cur = conn.execute(
                """
                INSERT INTO index_generations
                (role, parent_generation, as_of_date, config_fingerprint, ruling_ids_json,
                 revoked_ids_json, revocation_version, status, note, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'current', ?, ?)
                """,
                (
                    role,
                    parent_generation,
                    as_of_date,
                    config_fp,
                    json.dumps(list(eligible_ids), ensure_ascii=False),
                    json.dumps(list(revoked_tuple), ensure_ascii=False),
                    stamped_rev_version,
                    note,
                    now_ts,
                ),
            )
            gen_id = int(cur.lastrowid)

        meta = IndexGenerationMeta(
            generation_id=gen_id,
            role=role,
            parent_generation=parent_generation,
            as_of_date=as_of_date,
            config_fingerprint=config_fp,
            ruling_ids=eligible_ids,
            revoked_ids=revoked_tuple,
            status="current",
            note=note,
            created_at=now_ts,
            revocation_version=stamped_rev_version,
        )
        # 新世代落库后主动清理陈旧缓存
        self.invalidate_cache(reason=f"publish:{role}:{gen_id}")
        return self._materialize_snapshot(meta, eligible, tuple(sorted(excluded_future)), config)

    def promote_shadow_to_active(
        self,
        shadow_generation_id: int,
        config: dict[str, Any],
        note: str = "promote shadow generation",
    ) -> ShadowIndexSnapshot:
        """将已校验通过的影子世代提升为新的正式生效世代（世代号单调递增）。"""
        shadow_meta = self.get_generation_meta(shadow_generation_id)
        if shadow_meta is None:
            raise ValueError(f"GENERATION_NOT_FOUND:{shadow_generation_id}")
        return self.publish_generation(
            as_of_date=shadow_meta.as_of_date,
            config=config,
            role="active",
            note=note,
            explicit_ruling_ids=shadow_meta.ruling_ids,
            revoked_ids=shadow_meta.revoked_ids,
            parent_generation=shadow_meta.generation_id,
        )

    def load_snapshot(
        self,
        config: dict[str, Any],
        role: str = "active",
        generation_id: int | None = None,
    ) -> ShadowIndexSnapshot:
        """读取指定世代或当前角色的索引快照，配置或世代变化时自动失效重建。"""
        with self.gateway.version_lock:
            return self._load_snapshot_locked(config=config, role=role, generation_id=generation_id)

    def _load_snapshot_locked(
        self,
        config: dict[str, Any],
        role: str = "active",
        generation_id: int | None = None,
    ) -> ShadowIndexSnapshot:
        if generation_id is not None:
            meta = self.get_generation_meta(generation_id)
        else:
            meta = self.get_current_meta(role)
        if meta is None:
            raise ValueError(f"NO_PUBLISHED_GENERATION:{role if generation_id is None else generation_id}")

        runtime_fp = compute_config_fingerprint(config)
        cache_key = f"gen:{meta.generation_id}|fp:{runtime_fp}|date:{meta.as_of_date}"
        cached = self._cache.get(cache_key)
        if cached is not None:
            return ShadowIndexSnapshot(
                meta=cached.meta,
                cache_key=cached.cache_key,
                documents=cached.documents,
                postings=cached.postings,
                idf_table=cached.idf_table,
                avg_doc_length=cached.avg_doc_length,
                excluded_future_ids=cached.excluded_future_ids,
                cache_hit=True,
            )

        # 若配置指纹发生变动，清掉同世代旧配置缓存防止陈旧复用
        stale_keys = [k for k in self._cache if k.startswith(f"gen:{meta.generation_id}|") and k != cache_key]
        for stale in stale_keys:
            self._cache.pop(stale, None)

        tombstone_set = set(self.vault.list_revoked_tombstone_ids())
        excluded_ids = set(meta.revoked_ids) | tombstone_set
        rulings = self.vault.list_rulings(ruling_ids=meta.ruling_ids)
        eligible = [
            r
            for r in rulings
            if r.ruling_id not in excluded_ids
            and r.status != "revoked"
            and r.effective_from <= meta.as_of_date
            and is_effective_on(r.effective_from, r.effective_to, meta.as_of_date, r.interval_mode)
        ]
        # 记录同期库内未生效的未来裁定编号，方便审计核对
        all_active = self.vault.list_rulings(status="active")
        excluded_future = tuple(sorted(r.ruling_id for r in all_active if r.effective_from > meta.as_of_date))
        return self._materialize_snapshot(meta, eligible, excluded_future, config)

    def _materialize_snapshot(
        self,
        meta: IndexGenerationMeta,
        rulings: list[StoredTariffRuling],
        excluded_future_ids: tuple[str, ...],
        config: dict[str, Any],
    ) -> ShadowIndexSnapshot:
        runtime_fp = compute_config_fingerprint(config)
        title_boost = float(config.get("title_boost", 2.0))
        title_weight_int = max(1, int(round(title_boost)))
        docs: list[IndexedTariffDoc] = []
        postings_map: dict[str, list[tuple[str, int]]] = defaultdict(list)
        doc_freq: Counter[str] = Counter()
        total_len = 0

        for ruling in sorted(rulings, key=lambda item: (item.hs_code, item.ruling_id)):
            name_spans = tokenize_with_offsets(ruling.goods_name, "goods_name")
            spec_spans = tokenize_with_offsets(ruling.spec_notes, "spec_notes")
            tf: Counter[str] = Counter()
            title_terms = tuple(span.token for span in name_spans)
            for tok in title_terms:
                tf[tok] += title_weight_int
            for span in spec_spans:
                tf[span.token] += 1
            tf[f"hs:{ruling.hs_code}"] += 2
            tf[f"ch:{ruling.chapter}"] += 1

            doc_len = sum(tf.values())
            total_len += doc_len
            docs.append(
                IndexedTariffDoc(
                    ruling_id=ruling.ruling_id,
                    hs_code=ruling.hs_code,
                    chapter=ruling.chapter,
                    goods_name=ruling.goods_name,
                    spec_notes=ruling.spec_notes,
                    mfn_rate=ruling.mfn_rate,
                    effective_from=ruling.effective_from,
                    effective_to=ruling.effective_to,
                    term_freqs=dict(tf),
                    title_terms=title_terms,
                    doc_length=doc_len,
                )
            )
            for term, count in tf.items():
                doc_freq[term] += 1
                postings_map[term].append((ruling.ruling_id, count))

        num_docs = len(docs)
        idf_table: dict[str, float] = {}
        for term, df in sorted(doc_freq.items()):
            # BM25 标准平滑 IDF，仅基于当前历史生效文档集合计算
            idf_table[term] = math.log(1.0 + (num_docs - df + 0.5) / (df + 0.5))

        avg_len = (total_len / num_docs) if num_docs > 0 else 0.0
        frozen_postings = {term: tuple(entries) for term, entries in postings_map.items()}
        cache_key = f"gen:{meta.generation_id}|fp:{runtime_fp}|date:{meta.as_of_date}"
        snapshot = ShadowIndexSnapshot(
            meta=meta,
            cache_key=cache_key,
            documents=tuple(docs),
            postings=frozen_postings,
            idf_table=idf_table,
            avg_doc_length=avg_len,
            excluded_future_ids=excluded_future_ids,
            cache_hit=False,
        )
        self._cache[cache_key] = snapshot
        self._build_counter += 1
        return snapshot

    def get_current_meta(self, role: str = "active") -> IndexGenerationMeta | None:
        row = self.gateway.fetch_one(
            "SELECT * FROM index_generations WHERE role = ? AND status = 'current' ORDER BY generation_id DESC LIMIT 1",
            (role,),
        )
        return self._row_to_meta(row) if row is not None else None

    def get_generation_meta(self, generation_id: int) -> IndexGenerationMeta | None:
        row = self.gateway.fetch_one(
            "SELECT * FROM index_generations WHERE generation_id = ?",
            (generation_id,),
        )
        return self._row_to_meta(row) if row is not None else None

    def list_generations(self) -> list[IndexGenerationMeta]:
        rows = self.gateway.fetch_all("SELECT * FROM index_generations ORDER BY generation_id ASC")
        return [self._row_to_meta(row) for row in rows]
