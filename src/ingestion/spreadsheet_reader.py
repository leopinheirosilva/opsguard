"""Paginated CSV and XLSX spreadsheet ingestion with per-row error isolation."""

from __future__ import annotations

import math
from collections.abc import Iterator, Mapping
from itertools import islice
from pathlib import Path

import openpyxl  # pyright: ignore[reportMissingModuleSource]
import pandas as pd  # pyright: ignore[reportMissingImports]
from openpyxl.utils.exceptions import InvalidFileException
from pandas.errors import EmptyDataError, ParserError
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from src.config.logging import get_logger, redact_free_text
from src.domain.exceptions import ValidationDomainError
from src.domain.schemas import NormalizedRequestSchema, RawRequestSchema

logger = get_logger(__name__)

_DEFAULT_COLUMN_ALIASES: dict[str, str] = {
    "source_system": "source_system",
    "sistema_origem": "source_system",
    "external_id": "external_id",
    "id_externo": "external_id",
    "protocolo": "external_id",
    "document": "document",
    "documento": "document",
    "cpf": "document",
    "cnpj": "document",
    "cpf_cnpj": "document",
    "requester_name": "requester_name",
    "nome": "requester_name",
    "nome_solicitante": "requester_name",
    "solicitante": "requester_name",
    "requester_email": "requester_email",
    "email": "requester_email",
    "e_mail": "requester_email",
    "email_solicitante": "requester_email",
    "request_type": "request_type",
    "tipo": "request_type",
    "tipo_solicitacao": "request_type",
    "categoria": "request_type",
    "description": "description",
    "descricao": "description",
    "detalhes": "description",
    "observacao": "description",
    "amount": "amount",
    "valor": "amount",
    "valor_solicitado": "amount",
    "currency": "currency",
    "moeda": "currency",
    "occurrence_date": "occurrence_date",
    "data_ocorrencia": "occurrence_date",
    "data": "occurrence_date",
}


class RowValidationError(BaseModel):
    """Isolated validation error recorded for a single spreadsheet row."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    source_file: str
    row_number: int = Field(ge=1)
    error_code: str
    error_message: str
    field_errors: tuple[str, ...] = ()


class IngestionBatch(BaseModel):
    """Single paginated chunk produced by SpreadsheetReader."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    batch_number: int = Field(ge=1)
    source_file: str
    valid_records: list[NormalizedRequestSchema] = Field(default_factory=list)
    errors: list[RowValidationError] = Field(default_factory=list)

    @property
    def success_count(self) -> int:
        """Return count of valid normalized records in this batch."""
        return len(self.valid_records)

    @property
    def error_count(self) -> int:
        """Return count of failed rows in this batch."""
        return len(self.errors)

    @property
    def total_processed(self) -> int:
        """Return total non-empty rows processed in this batch."""
        return self.success_count + self.error_count


def _normalize_header(raw_header: object) -> str:
    if raw_header is None:
        return ""
    return str(raw_header).strip().lower().replace("-", "_").replace(" ", "_")


def _is_empty_cell(value: object) -> bool:
    if value is None:
        return True
    if isinstance(value, float) and math.isnan(value):
        return True
    if isinstance(value, str):
        return not value.strip()
    return False


def _sanitize_validation_error(exc: ValidationError) -> tuple[str, tuple[str, ...]]:
    messages: list[str] = []
    for err in exc.errors(include_url=False):
        loc = ".".join(str(part) for part in err.get("loc", ())) or "row"
        msg = redact_free_text(str(err.get("msg", "Validation error")))
        messages.append(f"{loc}: {msg}")
    summary = f"Row validation failed ({len(messages)} error(s))."
    return summary, tuple(messages)


class SpreadsheetReader:
    """Paginated reader for CSV and XLSX files with per-row error isolation."""

    def __init__(
        self,
        *,
        batch_size: int = 100,
        default_source_system: str = "spreadsheet",
        column_aliases: Mapping[str, str] | None = None,
    ) -> None:
        if batch_size < 1:
            raise ValueError("batch_size must be at least 1.")
        self.batch_size = batch_size
        self.default_source_system = default_source_system
        aliases = dict(_DEFAULT_COLUMN_ALIASES)
        if column_aliases is not None:
            for key, target in column_aliases.items():
                aliases[_normalize_header(key)] = target
        self._aliases = aliases

    def read_batches(
        self,
        file_path: Path | str,
        *,
        sheet_name: str | None = None,
    ) -> Iterator[IngestionBatch]:
        """Stream normalized request batches from a CSV or XLSX file."""
        path = Path(file_path)
        if not path.exists() or not path.is_file():
            raise ValidationDomainError(
                f"Spreadsheet file not found at '{path}'.",
                code="SPREADSHEET_NOT_FOUND",
                details={"source_file": str(path)},
            )

        suffix = path.suffix.lower()
        if suffix == ".csv":
            yield from self._read_csv_batches(path)
        elif suffix in {".xlsx", ".xlsm"}:
            yield from self._read_xlsx_batches(path, sheet_name=sheet_name)
        else:
            raise ValidationDomainError(
                f"Unsupported spreadsheet format: '{suffix}'.",
                code="UNSUPPORTED_SPREADSHEET_FORMAT",
                details={"source_file": str(path), "suffix": suffix},
            )

    def _read_csv_batches(self, path: Path) -> Iterator[IngestionBatch]:
        source_file = str(path)
        try:
            reader = pd.read_csv(
                path,
                chunksize=self.batch_size,
                dtype=str,
                keep_default_na=False,
            )
            current_row_number = 2
            batch_number = 0
            for chunk_df in reader:
                batch_number += 1
                raw_rows: list[tuple[int, dict[str, object]]] = []
                headers = [_normalize_header(col) for col in chunk_df.columns]
                for row_values in chunk_df.itertuples(index=False, name=None):
                    row_dict = dict(zip(headers, row_values, strict=True))
                    raw_rows.append((current_row_number, row_dict))
                    current_row_number += 1
                yield self._process_chunk(
                    batch_number=batch_number,
                    source_file=source_file,
                    rows=raw_rows,
                )
        except EmptyDataError as exc:
            raise ValidationDomainError(
                f"CSV file '{path}' is empty or has no header row.",
                code="EMPTY_SPREADSHEET",
                details={"source_file": source_file},
            ) from exc
        except (ParserError, UnicodeDecodeError, OSError) as exc:
            raise ValidationDomainError(
                f"Failed to read CSV file '{path}'.",
                code="SPREADSHEET_READ_ERROR",
                details={"source_file": source_file, "error": str(exc)},
            ) from exc

    def _read_xlsx_batches(
        self,
        path: Path,
        *,
        sheet_name: str | None,
    ) -> Iterator[IngestionBatch]:
        source_file = str(path)
        workbook: openpyxl.Workbook | None = None
        try:
            workbook = openpyxl.load_workbook(path, read_only=True, data_only=True)
            if sheet_name is not None:
                if sheet_name not in workbook.sheetnames:
                    raise ValidationDomainError(
                        f"Worksheet '{sheet_name}' not found in '{path}'.",
                        code="WORKSHEET_NOT_FOUND",
                        details={"source_file": source_file, "sheet_name": sheet_name},
                    )
                worksheet = workbook[sheet_name]
            else:
                worksheet = workbook.active

            row_iter = worksheet.iter_rows(values_only=True)
            header_row = next(row_iter, None)
            if header_row is None:
                raise ValidationDomainError(
                    f"XLSX file '{path}' is empty or has no header row.",
                    code="EMPTY_SPREADSHEET",
                    details={"source_file": source_file},
                )
            headers = [_normalize_header(col) for col in header_row]

            current_row_number = 2
            batch_number = 0
            while True:
                slice_rows = list(islice(row_iter, self.batch_size))
                if not slice_rows:
                    break
                batch_number += 1
                raw_rows: list[tuple[int, dict[str, object]]] = []
                for values in slice_rows:
                    padded = list(values) + [None] * max(0, len(headers) - len(values))
                    row_dict = dict(zip(headers, padded[: len(headers)], strict=True))
                    raw_rows.append((current_row_number, row_dict))
                    current_row_number += 1
                yield self._process_chunk(
                    batch_number=batch_number,
                    source_file=source_file,
                    rows=raw_rows,
                )
        except ValidationDomainError:
            raise
        except (InvalidFileException, KeyError, OSError, ValueError) as exc:
            raise ValidationDomainError(
                f"Failed to read XLSX file '{path}'.",
                code="SPREADSHEET_READ_ERROR",
                details={"source_file": source_file, "error": str(exc)},
            ) from exc
        finally:
            if workbook is not None:
                workbook.close()

    def _process_chunk(
        self,
        *,
        batch_number: int,
        source_file: str,
        rows: list[tuple[int, dict[str, object]]],
    ) -> IngestionBatch:
        valid_records: list[NormalizedRequestSchema] = []
        errors: list[RowValidationError] = []

        for row_number, raw_mapping in rows:
            if all(_is_empty_cell(val) for val in raw_mapping.values()):
                continue

            outcome = self._validate_row(
                source_file=source_file,
                row_number=row_number,
                raw_mapping=raw_mapping,
            )
            if isinstance(outcome, NormalizedRequestSchema):
                valid_records.append(outcome)
            else:
                errors.append(outcome)

        logger.info(
            "spreadsheet_batch_processed",
            stage="ingestion",
            source_file=source_file,
            batch_number=batch_number,
            valid_count=len(valid_records),
            error_count=len(errors),
        )
        return IngestionBatch(
            batch_number=batch_number,
            source_file=source_file,
            valid_records=valid_records,
            errors=errors,
        )

    def _validate_row(
        self,
        *,
        source_file: str,
        row_number: int,
        raw_mapping: dict[str, object],
    ) -> NormalizedRequestSchema | RowValidationError:
        mapped: dict[str, object] = {
            "source_file": source_file,
            "row_number": row_number,
            "source_system": self.default_source_system,
        }
        metadata: dict[str, object] = {}

        for key, value in raw_mapping.items():
            if not key:
                continue
            canonical = self._aliases.get(key)
            cleaned_val = None if _is_empty_cell(value) else value
            if canonical is not None:
                if canonical == "source_system" and cleaned_val is None:
                    continue
                mapped[canonical] = cleaned_val
            elif cleaned_val is not None:
                metadata[key] = cleaned_val

        mapped["metadata"] = metadata

        try:
            raw_schema = RawRequestSchema.model_validate(mapped)
            return NormalizedRequestSchema.from_raw(raw_schema)
        except ValidationError as exc:
            summary, field_errors = _sanitize_validation_error(exc)
            row_error = RowValidationError(
                source_file=source_file,
                row_number=row_number,
                error_code="ROW_VALIDATION_ERROR",
                error_message=summary,
                field_errors=field_errors,
            )
            logger.warning(
                "spreadsheet_row_validation_failed",
                stage="ingestion",
                source_file=source_file,
                row_number=row_number,
                error_code=row_error.error_code,
                field_errors=list(row_error.field_errors),
            )
            return row_error
        except ValueError as exc:
            sanitized_msg = redact_free_text(str(exc))
            row_error = RowValidationError(
                source_file=source_file,
                row_number=row_number,
                error_code="ROW_VALIDATION_ERROR",
                error_message=sanitized_msg,
                field_errors=(sanitized_msg,),
            )
            logger.warning(
                "spreadsheet_row_validation_failed",
                stage="ingestion",
                source_file=source_file,
                row_number=row_number,
                error_code=row_error.error_code,
                field_errors=list(row_error.field_errors),
            )
            return row_error
