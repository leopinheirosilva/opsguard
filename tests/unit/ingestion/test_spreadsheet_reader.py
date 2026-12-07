"""Unit tests for paginated CSV and XLSX spreadsheet ingestion."""

from __future__ import annotations

import io
from datetime import date
from decimal import Decimal
from pathlib import Path

import openpyxl
import pytest

from src.config.logging import configure_logging
from src.config.settings import Settings
from src.domain.exceptions import ValidationDomainError
from src.ingestion.spreadsheet_reader import SpreadsheetReader


def test_reads_csv_in_paginated_batches_with_traceability(tmp_path: Path) -> None:
    csv_path = tmp_path / "requests.csv"
    csv_path.write_text(
        "\n".join(
            [
                "external_id,cpf,email,tipo_solicitacao,descricao,valor,data_ocorrencia,canal",
                "EXT-1,529.982.247-25,ana@empresa.com,REEMBOLSO,Exame médico,250.00,2026-05-01,web",
                "EXT-2,01928374600,bob@empresa.com,SINISTRO,Colisão,1200.50,2026-05-02,app",
                ",,,,,,,,",
                "EXT-3,11222333000181,,AJUSTE_CADASTRAL,Troca de endereço,,2026-05-03,email",
                "EXT-4,52998224725,carla@empresa.com,REEMBOLSO,Consulta,180.00,2026-05-04,web",
                "EXT-5,52998224725,daniel@empresa.com,CANCELAMENTO,Cancelamento,99.90,2026-05-05,app",
            ]
        ),
        encoding="utf-8",
    )

    reader = SpreadsheetReader(batch_size=2)
    batches = list(reader.read_batches(csv_path))

    # 6 physical data lines (including 1 blank line) split in chunks of 2 -> 3 chunks
    assert len(batches) == 3
    assert [b.batch_number for b in batches] == [1, 2, 3]
    assert batches[0].success_count == 1
    assert batches[0].error_count == 1  # 01928374600 is invalid CPF check digit

    first_valid = batches[0].valid_records[0]
    assert first_valid.source_file == str(csv_path)
    assert first_valid.row_number == 2
    assert first_valid.document == "52998224725"
    assert first_valid.amount == Decimal("250.00")
    assert first_valid.metadata == {"canal": "web"}

    failed_row = batches[0].errors[0]
    assert failed_row.row_number == 3
    assert failed_row.source_file == str(csv_path)
    assert "01928374600" not in failed_row.error_message

    assert batches[1].valid_records[0].row_number == 5
    assert batches[1].valid_records[0].document_type == "CNPJ"
    assert batches[2].valid_records[0].row_number == 6
    assert batches[2].valid_records[1].row_number == 7


def test_isolates_corrupted_rows_without_leaking_pii_in_logs(tmp_path: Path) -> None:
    stream = io.StringIO()
    settings = Settings(_env_file=None, app_env="production", log_format="json", log_level="DEBUG")
    configure_logging(settings, stream=stream)

    csv_path = tmp_path / "mixed.csv"
    csv_path.write_text(
        "\n".join(
            [
                "document,description,amount,occurrence_date,requester_email",
                "12345678909,CPF inválido,-50.00,10/05/2026,vaza@sigilo.com",
                "529.982.247-25,Linha válida,320.00,2026-05-11,ok@empresa.com",
            ]
        ),
        encoding="utf-8",
    )

    reader = SpreadsheetReader(batch_size=10)
    batches = list(reader.read_batches(csv_path))

    assert len(batches) == 1
    batch = batches[0]
    assert batch.success_count == 1
    assert batch.error_count == 1
    assert batch.errors[0].row_number == 2
    assert batch.valid_records[0].row_number == 3
    assert batch.valid_records[0].amount == Decimal("320.00")

    log_output = stream.getvalue()
    assert "12345678909" not in log_output
    assert "vaza@sigilo.com" not in log_output
    assert "52998224725" not in log_output
    assert "ok@empresa.com" not in log_output


def test_reads_xlsx_in_paginated_batches(tmp_path: Path) -> None:
    xlsx_path = tmp_path / "requests.xlsx"
    workbook = openpyxl.Workbook()
    sheet = workbook.active
    assert sheet is not None
    sheet.title = "Solicitacoes"
    sheet.append(["external_id", "document", "description", "amount", "occurrence_date"])
    sheet.append(["X-1", "529.982.247-25", "Reembolso hotel", 450.75, date(2026, 4, 1)])
    sheet.append(["X-2", "111.111.111-11", "CPF inválido", 100.00, date(2026, 4, 2)])
    sheet.append(["X-3", "11.222.333/0001-81", "Sinistro frota", "2.500,00", "2026-04-03"])
    workbook.save(xlsx_path)
    workbook.close()

    reader = SpreadsheetReader(batch_size=2)
    batches = list(reader.read_batches(xlsx_path, sheet_name="Solicitacoes"))

    assert len(batches) == 2
    assert batches[0].success_count == 1
    assert batches[0].error_count == 1
    assert batches[0].valid_records[0].row_number == 2
    assert batches[0].valid_records[0].amount == Decimal("450.75")
    assert batches[0].errors[0].row_number == 3

    assert batches[1].success_count == 1
    assert batches[1].valid_records[0].row_number == 4
    assert batches[1].valid_records[0].document_type == "CNPJ"
    assert batches[1].valid_records[0].amount == Decimal("2500.00")


def test_spreadsheet_reader_structural_errors(tmp_path: Path) -> None:
    reader = SpreadsheetReader(batch_size=10)

    with pytest.raises(ValidationDomainError) as missing_exc:
        list(reader.read_batches(tmp_path / "nope.csv"))
    assert missing_exc.value.code == "SPREADSHEET_NOT_FOUND"

    txt_file = tmp_path / "notes.txt"
    txt_file.write_text("hello", encoding="utf-8")
    with pytest.raises(ValidationDomainError) as fmt_exc:
        list(reader.read_batches(txt_file))
    assert fmt_exc.value.code == "UNSUPPORTED_SPREADSHEET_FORMAT"

    empty_csv = tmp_path / "empty.csv"
    empty_csv.write_text("", encoding="utf-8")
    with pytest.raises(ValidationDomainError) as empty_exc:
        list(reader.read_batches(empty_csv))
    assert empty_exc.value.code == "EMPTY_SPREADSHEET"
