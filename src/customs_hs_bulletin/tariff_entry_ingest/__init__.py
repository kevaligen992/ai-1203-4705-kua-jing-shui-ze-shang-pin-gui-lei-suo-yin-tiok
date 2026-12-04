"""M1 税则子目解析与冲突归因模块。"""

from customs_hs_bulletin.tariff_entry_ingest.contracts import (
    ConflictRecord,
    IngestReport,
    RejectedRow,
    TariffEntryRecord,
    TokenSpan,
)
from customs_hs_bulletin.tariff_entry_ingest.service import (
    TariffEntryIngestService,
    tokenize_with_offsets,
    validate_hs_code,
)

__all__ = [
    "ConflictRecord",
    "IngestReport",
    "RejectedRow",
    "TariffEntryIngestService",
    "TariffEntryRecord",
    "TokenSpan",
    "tokenize_with_offsets",
    "validate_hs_code",
]
