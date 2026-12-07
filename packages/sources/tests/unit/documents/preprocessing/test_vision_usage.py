# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the per-document vision usage metrics."""

from __future__ import annotations

import logging
import threading
from unittest.mock import MagicMock

import pytest
from botocore.exceptions import ClientError
from coa_sources.documents.preprocessing.vision_usage import VisionUsage, publish_vision_usage

pytestmark = pytest.mark.unit

_LOG_EXTRA = {"namespace_id": "ns1", "doc_source_id": "ds1", "doc_filename": "manual.pdf", "model_id": "m1"}


def _usage(invocations: int, input_tokens: int, output_tokens: int) -> VisionUsage:
    usage = VisionUsage()
    usage.invocations = invocations
    usage.input_tokens = input_tokens
    usage.output_tokens = output_tokens
    return usage


class TestVisionUsage:
    def test_starts_at_zero(self):
        usage = VisionUsage()

        assert (usage.invocations, usage.input_tokens, usage.output_tokens) == (0, 0, 0)

    def test_sums_the_usage_of_each_response(self):
        usage = VisionUsage()

        usage.record({"usage": {"inputTokens": 6_700, "outputTokens": 1_200}})
        usage.record({"usage": {"inputTokens": 6_500, "outputTokens": 16_384}})

        assert (usage.invocations, usage.input_tokens, usage.output_tokens) == (2, 13_200, 17_584)

    @pytest.mark.parametrize("response", [None, {}, {"usage": None}, {"usage": {}}])
    def test_a_call_without_usage_counts_as_an_invocation_with_no_tokens(self, response):
        usage = VisionUsage()

        usage.record(response)

        assert (usage.invocations, usage.input_tokens, usage.output_tokens) == (1, 0, 0)

    def test_concurrent_records_are_not_lost(self):
        usage = VisionUsage()

        def _record_many():
            for _ in range(500):
                usage.record({"usage": {"inputTokens": 2, "outputTokens": 1}})

        threads = [threading.Thread(target=_record_many) for _ in range(8)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert (usage.invocations, usage.input_tokens, usage.output_tokens) == (4_000, 8_000, 4_000)


class TestPublishVisionUsage:
    def test_publishes_one_datum_per_metric_with_both_dimensions(self):
        cloudwatch = MagicMock()

        publish_vision_usage(
            _usage(3, 20_000, 37_284),
            cloudwatch,
            namespace_id="ns1",
            source_id="ds1",
            log_extra=_LOG_EXTRA,
        )

        cloudwatch.put_metric_data.assert_called_once()
        kwargs = cloudwatch.put_metric_data.call_args.kwargs
        assert kwargs["Namespace"] == "COA/Sources"
        dimensions = [{"Name": "NamespaceId", "Value": "ns1"}, {"Name": "SourceId", "Value": "ds1"}]
        assert kwargs["MetricData"] == [
            {"MetricName": "VisionInputTokens", "Unit": "Count", "Dimensions": dimensions, "Value": 20_000.0},
            {"MetricName": "VisionOutputTokens", "Unit": "Count", "Dimensions": dimensions, "Value": 37_284.0},
            {"MetricName": "VisionInvocations", "Unit": "Count", "Dimensions": dimensions, "Value": 3.0},
        ]

    def test_a_document_with_no_calls_still_publishes_zeros(self):
        cloudwatch = MagicMock()

        publish_vision_usage(VisionUsage(), cloudwatch, namespace_id="ns1", source_id="ds1", log_extra=_LOG_EXTRA)

        values = [d["Value"] for d in cloudwatch.put_metric_data.call_args.kwargs["MetricData"]]
        assert values == [0.0, 0.0, 0.0]

    def test_logs_one_line_with_the_same_numbers(self, caplog):
        with caplog.at_level(logging.INFO):
            publish_vision_usage(
                _usage(3, 20_000, 37_284),
                MagicMock(),
                namespace_id="ns1",
                source_id="ds1",
                log_extra=_LOG_EXTRA,
            )

        lines = [r for r in caplog.records if r.getMessage() == "Vision model usage"]
        assert len(lines) == 1
        line = lines[0]
        assert (line.vision_invocations, line.vision_input_tokens, line.vision_output_tokens) == (3, 20_000, 37_284)
        assert (line.namespace_id, line.doc_source_id, line.doc_filename, line.model_id) == (
            "ns1",
            "ds1",
            "manual.pdf",
            "m1",
        )

    @pytest.mark.parametrize(
        "error",
        [
            ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutMetricData"),
            RuntimeError("endpoint unreachable"),
        ],
    )
    def test_a_publish_failure_is_logged_and_not_raised(self, caplog, error):
        cloudwatch = MagicMock()
        cloudwatch.put_metric_data.side_effect = error

        with caplog.at_level(logging.WARNING):
            publish_vision_usage(
                _usage(1, 10, 5), cloudwatch, namespace_id="ns1", source_id="ds1", log_extra=_LOG_EXTRA
            )

        warnings = [r for r in caplog.records if r.getMessage() == "Could not publish vision usage metrics"]
        assert len(warnings) == 1
        assert warnings[0].error == type(error).__name__
        assert warnings[0].doc_filename == "manual.pdf"
