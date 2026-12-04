"""M1 税则子目解析服务：前导零保形、原文 Offset 对齐与重复键冲突归因。"""

from __future__ import annotations

import json
import re
import unicodedata
from datetime import date
from pathlib import Path
from typing import Any, Iterable

from customs_hs_bulletin.tariff_entry_ingest.contracts import (
    ConflictRecord,
    IngestReport,
    RejectedRow,
    TariffEntryRecord,
    TokenSpan,
)

DATE_PATTERN = re.compile(r"^\d{4}-\d{2}-\d{2}$")
ASCII_HS_DIGIT_PATTERN = re.compile(r"^\d+$")


def _is_cjk_char(ch: str) -> bool:
    code = ord(ch)
    return (
        0x4E00 <= code <= 0x9FFF
        or 0x3400 <= code <= 0x4DBF
        or 0xF900 <= code <= 0xFAFF
    )


def _normalize_char_piece(ch: str) -> str:
    """将单个原字符按 NFKC 归一为小写检索文本（不跨字符改变原始索引）。"""
    normalized = unicodedata.normalize("NFKC", ch).lower()
    return normalized


def tokenize_with_offsets(text: str, field_name: str = "goods_name") -> tuple[TokenSpan, ...]:
    """对中英混排、全角符号、组合字符与 Emoji 文本做分词并精确保留原文字符区间。

    每个产出的 TokenSpan 均保证 raw_slice == text[char_start:char_end]，
    防止因 NFKC 展开长度变化或 Emoji/组合音标导致实体切片错位。
    """
    if not text:
        return ()

    spans: list[TokenSpan] = []
    idx = 0
    total = len(text)

    while idx < total:
        ch = text[idx]
        cat = unicodedata.category(ch)
        if ch.isspace() or cat.startswith("C"):
            idx += 1
            continue

        # 拉丁字母/数字序列（含全角字母数字与紧随的组合音标 Mn）
        norm_ch = _normalize_char_piece(ch)
        if norm_ch and norm_ch[0].isalnum() and not _is_cjk_char(norm_ch[0]):
            start = idx
            pieces: list[str] = []
            while idx < total:
                cur = text[idx]
                cur_cat = unicodedata.category(cur)
                if cur_cat == "Mn":
                    # 组合变音符号归属于前一个字符，保持原始跨度完整
                    idx += 1
                    continue
                cur_norm = _normalize_char_piece(cur)
                if cur_norm and all(c.isalnum() for c in cur_norm) and not _is_cjk_char(cur_norm[0]):
                    pieces.append(cur_norm)
                    idx += 1
                else:
                    break
            token_val = "".join(pieces)
            if token_val:
                spans.append(
                    TokenSpan(
                        token=token_val,
                        raw_slice=text[start:idx],
                        char_start=start,
                        char_end=idx,
                        field_name=field_name,
                    )
                )
            continue

        # 中文连续块：生成单字与双字重叠切分，均保留精确原文 Offset
        if _is_cjk_char(ch):
            run_start = idx
            while idx < total and _is_cjk_char(text[idx]):
                idx += 1
            run_end = idx
            for pos in range(run_start, run_end):
                spans.append(
                    TokenSpan(
                        token=text[pos],
                        raw_slice=text[pos : pos + 1],
                        char_start=pos,
                        char_end=pos + 1,
                        field_name=field_name,
                    )
                )
                if pos + 1 < run_end:
                    spans.append(
                        TokenSpan(
                            token=text[pos : pos + 2],
                            raw_slice=text[pos : pos + 2],
                            char_start=pos,
                            char_end=pos + 2,
                            field_name=field_name,
                        )
                    )
            continue

        # 跳过标点、Emoji 与其他符号（单字符步进确保不破坏后续字符索引）
        idx += 1

    return tuple(spans)


def validate_hs_code(
    raw_code: Any,
    allowed_lengths: tuple[int, ...] = (6, 8, 10),
) -> tuple[str, int]:
    """严格以字符串保形校验 HS 编码，禁止整数化导致前导零丢失。"""
    if isinstance(raw_code, bool) or isinstance(raw_code, (int, float)):
        raise ValueError("HS_CODE_MUST_BE_STRING_PRESERVING_LEADING_ZEROS")
    if raw_code is None:
        raise ValueError("HS_CODE_EMPTY")
    cleaned = unicodedata.normalize("NFKC", str(raw_code)).strip().replace(".", "").replace(" ", "")
    if not ASCII_HS_DIGIT_PATTERN.fullmatch(cleaned):
        raise ValueError(f"HS_CODE_NON_DIGIT:{cleaned}")
    if len(cleaned) not in allowed_lengths:
        raise ValueError(f"HS_CODE_INVALID_LENGTH:{len(cleaned)}")
    leading_zeros = len(cleaned) - len(cleaned.lstrip("0"))
    return cleaned, leading_zeros


def _parse_iso_date(raw_date: Any, field_name: str) -> str:
    text = str(raw_date or "").strip()
    if not DATE_PATTERN.fullmatch(text):
        raise ValueError(f"{field_name}_INVALID_FORMAT:{text}")
    date.fromisoformat(text)
    return text


def _compare_entry_fields(left: TariffEntryRecord, right: TariffEntryRecord) -> tuple[str, ...]:
    diffs: list[str] = []
    for attr in ("hs_code", "chapter", "goods_name", "spec_notes", "mfn_rate", "effective_from", "effective_to", "priority"):
        if getattr(left, attr) != getattr(right, attr):
            diffs.append(attr)
    return tuple(diffs)


class TariffEntryIngestService:
    """税则子目解析、前导零保形、Offset 对齐与重复键冲突仲裁服务。"""

    def __init__(self, allowed_hs_lengths: tuple[int, ...] = (6, 8, 10)) -> None:
        self.allowed_hs_lengths = allowed_hs_lengths

    def load_jsonl(self, path: str | Path) -> list[dict[str, Any]]:
        """读取 JSONL 格式税则增量包，跳过空行。"""
        rows: list[dict[str, Any]] = []
        with Path(path).open("r", encoding="utf-8") as handle:
            for line_no, raw_line in enumerate(handle, 1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                parsed = json.loads(stripped)
                if not isinstance(parsed, dict):
                    raise ValueError(f"Line {line_no} is not a JSON object")
                rows.append(parsed)
        return rows

    def ingest_rows(self, raw_rows: Iterable[dict[str, Any]]) -> IngestReport:
        """批量解析税则原始行：隔离非法行、归因重复键冲突、输出保形标准条目。"""
        by_ruling_id: dict[str, TariffEntryRecord] = {}
        conflicts: list[ConflictRecord] = []
        rejected: list[RejectedRow] = []

        for idx, row in enumerate(raw_rows):
            ruling_id = str(row.get("ruling_id") or "").strip()
            if not ruling_id:
                rejected.append(
                    RejectedRow(
                        row_index=idx,
                        ruling_id="",
                        reason_code="MISSING_RULING_ID",
                        detail="裁定编号 ruling_id 不能为空",
                        raw_row=dict(row),
                    )
                )
                continue

            try:
                hs_code, leading_zeros = validate_hs_code(
                    row.get("hs_code"),
                    allowed_lengths=self.allowed_hs_lengths,
                )
                chapter = str(row.get("chapter") or hs_code[:2]).strip().zfill(2)
                if chapter != hs_code[:2]:
                    raise ValueError(f"CHAPTER_MISMATCH:{chapter}!={hs_code[:2]}")
                goods_name = str(row.get("goods_name") or "").strip()
                if not goods_name:
                    raise ValueError("GOODS_NAME_EMPTY")
                spec_notes = str(row.get("spec_notes") or "").strip()
                mfn_rate = float(row.get("mfn_rate", 0.0))
                if mfn_rate < 0.0 or mfn_rate > 250.0:
                    raise ValueError(f"MFN_RATE_OUT_OF_RANGE:{mfn_rate}")
                effective_from = _parse_iso_date(row.get("effective_from"), "effective_from")
                effective_to = _parse_iso_date(row.get("effective_to"), "effective_to")
                if effective_from >= effective_to:
                    raise ValueError(f"INVALID_DATE_SPAN:{effective_from}>={effective_to}")
                interval_mode = str(row.get("interval_mode") or "half_open").strip()
                if interval_mode not in {"half_open", "closed"}:
                    raise ValueError(f"UNSUPPORTED_INTERVAL_MODE:{interval_mode}")
                priority = int(row.get("priority", 10))
            except Exception as exc:
                rejected.append(
                    RejectedRow(
                        row_index=idx,
                        ruling_id=ruling_id,
                        reason_code="VALIDATION_FAILED",
                        detail=str(exc),
                        raw_row=dict(row),
                    )
                )
                continue

            spans = tokenize_with_offsets(goods_name, "goods_name") + tokenize_with_offsets(
                spec_notes, "spec_notes"
            )
            candidate = TariffEntryRecord(
                ruling_id=ruling_id,
                hs_code=hs_code,
                leading_zero_count=leading_zeros,
                chapter=chapter,
                goods_name=goods_name,
                spec_notes=spec_notes,
                mfn_rate=round(mfn_rate, 4),
                effective_from=effective_from,
                effective_to=effective_to,
                interval_mode=interval_mode,
                priority=priority,
                token_spans=spans,
            )

            existing = by_ruling_id.get(ruling_id)
            if existing is None:
                by_ruling_id[ruling_id] = candidate
                continue

            diff_fields = _compare_entry_fields(existing, candidate)
            if candidate.priority > existing.priority:
                winner, loser = candidate, existing
                reason = f"保留高优先级记录(priority={candidate.priority}>{existing.priority})"
            elif candidate.priority < existing.priority:
                winner, loser = existing, candidate
                reason = f"维持原高优先级记录(priority={existing.priority}>{candidate.priority})"
            elif candidate.effective_from > existing.effective_from:
                winner, loser = candidate, existing
                reason = f"同优先级下保留更晚生效版本({candidate.effective_from}>{existing.effective_from})"
            else:
                winner, loser = existing, candidate
                reason = "同优先级且生效日不更新，保留首条入池记录并归档冲突行"

            by_ruling_id[ruling_id] = winner
            conflicts.append(
                ConflictRecord(
                    ruling_id=ruling_id,
                    winner_hs_code=winner.hs_code,
                    loser_hs_code=loser.hs_code,
                    winner_priority=winner.priority,
                    loser_priority=loser.priority,
                    diff_fields=diff_fields,
                    resolution_reason=reason,
                    loser_snapshot=loser.to_dict(),
                )
            )

        accepted = tuple(sorted(by_ruling_id.values(), key=lambda item: (item.hs_code, item.ruling_id)))
        return IngestReport(
            accepted=accepted,
            conflicts=tuple(conflicts),
            rejected=tuple(rejected),
        )
