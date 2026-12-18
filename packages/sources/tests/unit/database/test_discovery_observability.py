# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Discovery observability: a scan killed at the 900 s Lambda timeout must still show
which phase used the time and how far each phase got.

Pins two things:
  * the handler lifts the ``coa_sources`` package logger to INFO, so the connector,
    sampler and writer INFO lines reach CloudWatch (they were dropped at the Lambda
    root logger's WARNING);
  * each long phase (Glue listing, enum sampling, DataZone write) logs progress every
    500 items with the invocation's remaining time, and a done line.
"""

from __future__ import annotations

import importlib
import logging
import os
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("SOURCES_TABLE", "test-sources")
os.environ.setdefault("SOURCE_SCAN_JOBS_TABLE", "test-scan-jobs")
os.environ.setdefault("SMUS_DOMAIN_ID", "test-domain-id")

from coa_sources.database import progress  # noqa: E402
from coa_sources.database.connectors.athena_sampler import AthenaSampler  # noqa: E402
from coa_sources.database.connectors.glue_catalog import GlueCatalogConnector  # noqa: E402


@pytest.fixture(autouse=True)
def _no_remaining_source():
    progress.set_remaining_time_source(None)
    yield
    progress.set_remaining_time_source(None)


@pytest.mark.unit
class TestPackageLogLevel:
    def test_handler_import_lifts_package_loggers_to_info(self, monkeypatch):
        monkeypatch.delenv("LOG_LEVEL", raising=False)
        import coa_sources.database.pipeline.discovery_handler  # noqa: F401

        writer_logger = logging.getLogger("coa_sources.database.metadata_writer")
        assert writer_logger.getEffectiveLevel() == logging.INFO

        # The Lambda Python runtime: root logger at WARNING with a level-less handler.
        seen: list[str] = []

        class _Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                seen.append(record.getMessage())

        root = logging.getLogger()
        handler, old_level = _Collect(), root.level
        root.addHandler(handler)
        root.setLevel(logging.WARNING)
        try:
            writer_logger.info("DataZone write starting: probe")
            logging.getLogger("botocore.probe").info("third-party info stays dropped")
        finally:
            root.removeHandler(handler)
            root.setLevel(old_level)
        assert seen == ["DataZone write starting: probe"]

    @pytest.mark.parametrize(("lambda_level", "expected"), [("WARN", logging.WARNING), ("TRACE", logging.DEBUG)])
    def test_lambda_log_level_wins_over_log_level(self, monkeypatch, lambda_level, expected):
        import coa_sources.database.pipeline.discovery_handler as mod

        monkeypatch.setenv("LOG_LEVEL", "INFO")
        monkeypatch.setenv("AWS_LAMBDA_LOG_LEVEL", lambda_level)
        try:
            importlib.reload(mod)
            assert logging.getLogger("coa_sources").level == expected
            assert mod.logger.level == expected
        finally:
            monkeypatch.delenv("AWS_LAMBDA_LOG_LEVEL")
            importlib.reload(mod)

    def test_third_party_loggers_keep_the_root_level(self):
        import coa_sources.database.pipeline.discovery_handler  # noqa: F401

        assert logging.getLogger("botocore").level == logging.NOTSET
        assert logging.getLogger("urllib3").level == logging.NOTSET


@pytest.mark.unit
class TestPhaseProgress:
    def test_logs_every_500_with_remaining_time(self, caplog):
        progress.set_remaining_time_source(lambda: 123_400)
        log = logging.getLogger("coa_sources.test_progress")
        with caplog.at_level(logging.INFO, logger="coa_sources.test_progress"):
            p = progress.PhaseProgress(log, "DataZone write", 1200)
            for _ in range(1200):
                p.advance()
        lines = [r.getMessage() for r in caplog.records]
        assert lines[0] == "DataZone write starting: total=1200 remaining_s=123.4"
        prog = [m for m in lines if "progress" in m]
        assert [m.split("done=")[1].split()[0] for m in prog] == ["500", "1000"]
        assert all("remaining_s=123.4" in m for m in prog)

    def test_remaining_time_omitted_outside_lambda_and_never_raises(self, caplog):
        log = logging.getLogger("coa_sources.test_progress")
        with caplog.at_level(logging.INFO, logger="coa_sources.test_progress"):
            progress.PhaseProgress(log, "Enum sampling", 3)
        assert "remaining_s=None" in caplog.text

        def _boom() -> int:
            raise RuntimeError("context gone")

        progress.set_remaining_time_source(_boom)
        assert progress.remaining_s() is None


@pytest.mark.unit
class TestDataZoneWriteProgress:
    def _table(self, i: int) -> MagicMock:
        t = MagicMock()
        t.table_id = f"db.t{i}"
        t.name = f"t{i}"
        t.business_metadata.description = "d"
        return t

    def test_logs_search_time_and_progress(self, caplog):
        from coa_sources.database.metadata_writer import write_to_datazone

        client = MagicMock()
        client.search_assets.return_value = MagicMock(items=[], next_token=None)
        meta = MagicMock(tables=[self._table(i) for i in range(1200)])
        with (
            patch("coa_sources.database.metadata_writer.SMUSClient", return_value=client),
            patch("coa_sources.database.metadata_writer.build_forms_input", return_value=[]),
            patch("coa_sources.database.metadata_writer.emit_metric"),
            caplog.at_level(logging.INFO, logger="coa_sources.database.metadata_writer"),
        ):
            result = write_to_datazone(domain_id="d", project_id="p", metadata=meta, data_source_id="DS#1")

        assert result == {"assets_created": 1200, "assets_revised": 0}
        assert "DataZone search starting: datasource=DS#1 remaining_s=" in caplog.text
        assert "DataZone search done: existing_assets=0 datasource=DS#1 search_s=" in caplog.text
        assert "DataZone write starting: total=1200 remaining_s=" in caplog.text
        assert "DataZone write progress: done=500 total=1200" in caplog.text
        assert "DataZone write progress: done=1000 total=1200" in caplog.text
        assert "DataZone write: created=1200 revised=0 failures=0 for datasource=DS#1 elapsed_s=" in caplog.text

    def test_logs_the_search_start_before_a_search_that_raises(self, caplog):
        from coa_sources.database.metadata_writer import write_to_datazone

        client = MagicMock()
        client.search_assets.side_effect = TimeoutError("search hung")
        meta = MagicMock(tables=[self._table(0)])
        with (
            patch("coa_sources.database.metadata_writer.SMUSClient", return_value=client),
            patch("coa_sources.database.metadata_writer.emit_metric"),
            caplog.at_level(logging.INFO, logger="coa_sources.database.metadata_writer"),
            pytest.raises(TimeoutError),
        ):
            write_to_datazone(domain_id="d", project_id="p", metadata=meta, data_source_id="DS#1")

        assert "DataZone search starting: datasource=DS#1" in caplog.text
        assert "DataZone search done" not in caplog.text


@pytest.mark.unit
class TestEnumSamplingProgress:
    def test_logs_progress_and_a_done_line(self, caplog):
        sampler = AthenaSampler(region="us-east-1", workgroup="wg-test", output_location="s3://spill/enum/")

        def fake_sample_one(database, table, col, max_distinct):
            return ["a", "b"] if col.endswith("0") else []

        tables = [("t", [(f"c{i}", "string") for i in range(600)] + [("n", "bigint")])]
        with (
            patch.object(sampler, "_sample_one", side_effect=fake_sample_one),
            caplog.at_level(logging.INFO, logger="coa_sources.database.connectors.athena_sampler"),
        ):
            sampler.sample_all("db", tables)
        lines = [r.getMessage() for r in caplog.records]
        assert "Enum sampling starting: total=600 remaining_s=None" in lines
        assert [m for m in lines if m.startswith("Enum sampling progress")][0].startswith(
            "Enum sampling progress: done=500 total=600"
        )
        assert any(m.startswith("Enum sampling done: columns=600 sampled=60 ") for m in lines)


@pytest.mark.unit
class TestGlueListingProgress:
    @patch("coa_sources.database.connectors.glue_catalog.boto3")
    def test_logs_once_per_500_tables_crossed_and_when_done(self, mock_boto3, caplog):
        def _page(start: int) -> dict:
            cols = {"StorageDescriptor": {"Columns": [{"Name": "id", "Type": "bigint"}]}}
            return {"TableList": [{"Name": f"t{i}", **cols} for i in range(start, start + 300)]}

        client = MagicMock()
        client.get_paginator.return_value.paginate.return_value = [_page(0), _page(300)]
        mock_boto3.client.return_value = client
        with (
            patch.object(GlueCatalogConnector, "_sample_enum_values"),
            caplog.at_level(logging.INFO, logger="coa_sources.database.connectors.glue_catalog"),
        ):
            GlueCatalogConnector().discover_metadata(
                {"database_name": "db", "data_source_id": "DS#1", "namespace_id": "ns", "region": "us-east-1"}
            )
        lines = [r.getMessage() for r in caplog.records]
        progress_lines = [m for m in lines if m.startswith("Glue listing progress")]
        assert len(progress_lines) == 1 and progress_lines[0].startswith("Glue listing progress: listed=600 kept=600 ")
        assert any(m.startswith("Glue listing done: listed=600 kept=600 elapsed_s=") for m in lines)


@pytest.mark.unit
class TestHandlerRegistersRemainingTime:
    def test_handler_registers_context_remaining_time(self):
        from coa_sources.database.pipeline import discovery_handler as dh

        ctx = MagicMock()
        ctx.get_remaining_time_in_millis.return_value = 840_000
        dao = MagicMock()
        dao.get.return_value = None  # stop right after registration: "Data source not found"
        with (
            patch.object(dh, "_get_ds_dao", return_value=dao),
            patch.object(dh, "_get_scan_dao", return_value=MagicMock()),
            pytest.raises(Exception),  # noqa: B017 - only the registration side effect matters here
        ):
            dh.handler({"datasourceId": "DS#x", "scanJobId": "SCAN#y", "namespaceId": "ns"}, ctx)
        assert progress.remaining_s() == 840.0
