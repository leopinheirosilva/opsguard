"""Ingestion layer for CSV/XLSX spreadsheets and resilient HTTP clients."""

from src.ingestion.http_client import (
    CORRELATION_ID_HEADER,
    TRANSIENT_STATUS_CODES,
    AsyncResilientHttpClient,
    ResilientHttpClient,
)
from src.ingestion.spreadsheet_reader import (
    IngestionBatch,
    RowValidationError,
    SpreadsheetReader,
)

__all__ = [
    "CORRELATION_ID_HEADER",
    "TRANSIENT_STATUS_CODES",
    "AsyncResilientHttpClient",
    "IngestionBatch",
    "ResilientHttpClient",
    "RowValidationError",
    "SpreadsheetReader",
]
