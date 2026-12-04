"""M1 税则子目解析与冲突归因单元测试（覆盖 TRAP-08, TRAP-14, TRAP-45）。"""

from __future__ import annotations

import unittest
from pathlib import Path

from customs_hs_bulletin.tariff_entry_ingest.service import (
    TariffEntryIngestService,
    tokenize_with_offsets,
    validate_hs_code,
)


class TestTariffEntryIngest(unittest.TestCase):
    def setUp(self) -> None:
        self.service = TariffEntryIngestService()

    def test_trap08_leading_zero_hs_code_preserved(self) -> None:
        """TRAP-08: 带前导零 HS 编码原样字符串保形，拒绝整数化丢零。"""
        code, zeros = validate_hs_code("01012100")
        self.assertEqual(code, "01012100")
        self.assertEqual(zeros, 1)

        code2, zeros2 = validate_hs_code("0003021400")
        self.assertEqual(code2, "0003021400")
        self.assertEqual(zeros2, 3)

        with self.assertRaises(ValueError):
            validate_hs_code(1012100)  # type: ignore[arg-type]

    def test_trap45_mixed_script_emoji_offset_alignment(self) -> None:
        """TRAP-45: 全角字母、组合变音符、中英混排与 Emoji 下字符 Offset 逐字吻合。"""
        raw = "冰鲜Ａ级Café三文鱼🐟（去内脏）"
        spans = tokenize_with_offsets(raw, "goods_name")
        self.assertTrue(len(spans) > 0)
        for span in spans:
            self.assertEqual(raw[span.char_start : span.char_end], span.raw_slice)
        tokens = [s.token for s in spans]
        self.assertIn("a", tokens)
        self.assertIn("cafe", tokens)
        self.assertIn("三文", tokens)
        self.assertIn("内脏", tokens)

    def test_trap14_duplicate_ruling_key_conflict_attribution(self) -> None:
        """TRAP-14: 重复业务键取值冲突不静默覆盖，明确归因胜出理由与差异字段。"""
        rows = [
            {
                "ruling_id": "RUL-DUP-1",
                "hs_code": "03021400",
                "chapter": "03",
                "goods_name": "冰鲜大西洋鲑鱼",
                "spec_notes": "初版税率",
                "mfn_rate": 7.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
                "priority": 10,
            },
            {
                "ruling_id": "RUL-DUP-1",
                "hs_code": "03021400",
                "chapter": "03",
                "goods_name": "冰鲜大西洋鲑鱼修订",
                "spec_notes": "高优先级税率",
                "mfn_rate": 9.5,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
                "priority": 25,
            },
        ]
        report = self.service.ingest_rows(rows)
        self.assertEqual(len(report.accepted), 1)
        self.assertEqual(report.accepted[0].mfn_rate, 9.5)
        self.assertEqual(len(report.conflicts), 1)
        conflict = report.conflicts[0]
        self.assertEqual(conflict.ruling_id, "RUL-DUP-1")
        self.assertIn("mfn_rate", conflict.diff_fields)
        self.assertIn("priority", conflict.diff_fields)
        self.assertEqual(conflict.loser_snapshot["mfn_rate"], 7.0)
        self.assertIn("高优先级", conflict.resolution_reason)

    def test_duplicate_same_priority_prefers_later_effective_date(self) -> None:
        rows = [
            {
                "ruling_id": "RUL-DUP-2",
                "hs_code": "08051000",
                "chapter": "08",
                "goods_name": "鲜橙旧版",
                "spec_notes": "柑橘",
                "mfn_rate": 11.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
                "priority": 15,
            },
            {
                "ruling_id": "RUL-DUP-2",
                "hs_code": "08051000",
                "chapter": "08",
                "goods_name": "鲜橙新版",
                "spec_notes": "柑橘",
                "mfn_rate": 8.0,
                "effective_from": "2026-04-01",
                "effective_to": "2026-12-31",
                "priority": 15,
            },
        ]
        report = self.service.ingest_rows(rows)
        self.assertEqual(report.accepted[0].effective_from, "2026-04-01")
        self.assertEqual(len(report.conflicts), 1)

    def test_invalid_rows_are_quarantined_without_dropping_valid_rows(self) -> None:
        rows = [
            {
                "ruling_id": "RUL-GOOD-1",
                "hs_code": "04021000",
                "chapter": "04",
                "goods_name": "脱脂乳粉",
                "spec_notes": "烘焙原料",
                "mfn_rate": 10.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
            {
                "ruling_id": "RUL-BAD-HS",
                "hs_code": "04AB1000",
                "chapter": "04",
                "goods_name": "非法税号",
                "mfn_rate": 5.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            },
            {
                "ruling_id": "RUL-BAD-DATE",
                "hs_code": "04021000",
                "chapter": "04",
                "goods_name": "倒置日期",
                "mfn_rate": 5.0,
                "effective_from": "2026-12-31",
                "effective_to": "2026-01-01",
            },
        ]
        report = self.service.ingest_rows(rows)
        self.assertEqual(len(report.accepted), 1)
        self.assertEqual(len(report.rejected), 2)
        self.assertEqual(report.accepted[0].hs_code, "04021000")

    def test_chapter_mismatch_is_rejected(self) -> None:
        rows = [
            {
                "ruling_id": "RUL-CH-ERR",
                "hs_code": "01012100",
                "chapter": "08",
                "goods_name": "章目不匹配",
                "mfn_rate": 1.0,
                "effective_from": "2026-01-01",
                "effective_to": "2026-12-31",
            }
        ]
        report = self.service.ingest_rows(rows)
        self.assertEqual(len(report.accepted), 0)
        self.assertEqual(len(report.rejected), 1)
        self.assertIn("CHAPTER_MISMATCH", report.rejected[0].detail)

    def test_load_sample_jsonl_file(self) -> None:
        sample = Path(__file__).resolve().parent.parent / "sample_data" / "hs_bulletin_2026q1.jsonl"
        rows = self.service.load_jsonl(sample)
        report = self.service.ingest_rows(rows)
        self.assertEqual(len(report.accepted), 8)
        self.assertEqual(len(report.rejected), 0)
        hs_codes = {item.hs_code for item in report.accepted}
        self.assertIn("01012100", hs_codes)
        self.assertIn("03021400", hs_codes)


if __name__ == "__main__":
    unittest.main()
