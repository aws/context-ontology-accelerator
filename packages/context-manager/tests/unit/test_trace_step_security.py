# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Security tests for TraceStep serialization: CWE-209 detail truncation."""

from __future__ import annotations

import pytest
from coa_serve.models import TraceStep

pytestmark = pytest.mark.unit


class TestTraceStepDetailTruncation:
    """CWE-209: TraceStep detail must be truncated on serialization to prevent leaks."""

    def test_long_error_message_truncated_to_500_chars(self):
        """TraceStep with a long exception message (e.g. boto3 ClientError with ARN)
        must be truncated to 500 chars when serialized via model_dump()."""
        long_error_message = (
            "User: arn:aws:iam::123456789012:assumed-role/OrchestratorRole/session "
            "is not authorized to perform: bedrock:InvokeModel on resource: "
            "arn:aws:bedrock:us-east-1::foundation-model/amazon.titan-embed-text-v2:0. "
            "Additional context: " + ("x" * 600)
        )

        step = TraceStep(
            step="query.embed",
            status="error",
            durationMs=120,
            detail={"error": "ClientError", "message": long_error_message},
            toolUsed="bedrock",
        )

        assert len(step.detail["message"]) > 500

        serialized = step.model_dump(by_alias=True, exclude_none=True)

        assert len(serialized["detail"]["message"]) <= 503  # 500 + "..."
        assert serialized["detail"]["message"].endswith("...")
        assert long_error_message not in str(serialized)

    def test_string_detail_truncated(self):
        """Plain string detail (not dict) is also truncated."""
        long_detail = (
            "Error: connection to https://neptune-cluster-abc123.us-east-1.neptune.amazonaws.com:8182 failed. "
            + ("x" * 600)
        )
        step = TraceStep(
            step="t3.vector_search",
            status="error",
            durationMs=200,
            detail=long_detail,
        )

        serialized = step.model_dump(by_alias=True, exclude_none=True)

        assert len(serialized["detail"]) <= 503
        assert serialized["detail"].endswith("...")
        assert "abc123" not in serialized["detail"][500:]

    def test_short_detail_unchanged(self):
        """Detail under 500 chars passes through unmodified."""
        short_detail = "Query timed out after 30s"
        step = TraceStep(step="t2.sql", status="error", durationMs=30000, detail=short_detail)

        serialized = step.model_dump(by_alias=True, exclude_none=True)

        assert serialized["detail"] == short_detail

    def test_none_detail_excluded(self):
        """None detail is excluded from serialized output."""
        step = TraceStep(step="t1.resolve", status="done", durationMs=5)

        serialized = step.model_dump(by_alias=True, exclude_none=True)

        assert "detail" not in serialized


class TestClientErrorDetail:
    """CWE-209: the client-facing detail for a caught exception carries its type only."""

    def test_omits_exception_message(self):
        from coa_serve.trace import client_error_detail

        exc = RuntimeError("User: arn:aws:iam::123456789012:assumed-role/X is not authorized")
        assert client_error_detail(exc) == {"error": "RuntimeError"}

    def test_merges_extra_fields(self):
        from coa_serve.trace import client_error_detail

        assert client_error_detail(TimeoutError("db-host:5432"), timeoutSeconds=30) == {
            "error": "TimeoutError",
            "timeoutSeconds": 30,
        }


class TestConformanceWarningIriScrub:
    """``conformanceWarnings`` must not leak internal namespace IRIs.

    The constrained-property IRI (``shape``) and the Tier-3 instance IRI
    (``focusNode``) are reduced to local names on serialization, on EVERY path
    (field serializer), while value-free fields pass through untouched.
    """

    def _step(self, warnings: list[dict]) -> TraceStep:
        return TraceStep(step="shacl_validate", status="done", durationMs=12, conformanceWarnings=warnings)

    def test_shape_iri_reduced_to_local_name(self):
        step = self._step([{"row": 0, "shape": "https://example.org/ind#premium", "message": "premium: must be > 0"}])
        out = step.model_dump(by_alias=True, exclude_none=True)
        w = out["conformanceWarnings"][0]
        assert w["shape"] == "premium"
        assert "example.org" not in str(out)

    def test_tier3_focus_node_iri_reduced(self):
        step = self._step(
            [{"row": 0, "shape": "p", "message": "m", "focusNode": "https://internal.ns/ind#req-TR-1002-bad"}]
        )
        w = step.model_dump(by_alias=True, exclude_none=True)["conformanceWarnings"][0]
        assert w["focusNode"] == "req-TR-1002-bad"
        assert "internal.ns" not in str(w)

    def test_slash_delimited_iri_reduced(self):
        step = self._step([{"row": 1, "shape": "http://ex/path/status", "message": "m"}])
        w = step.model_dump(by_alias=True, exclude_none=True)["conformanceWarnings"][0]
        assert w["shape"] == "status"

    def test_already_local_identifier_unchanged(self):
        # A warning already carrying a local name (row path) must pass through.
        step = self._step([{"row": 2, "shape": "amount", "message": "amount: below minimum", "component": "MinCount"}])
        w = step.model_dump(by_alias=True, exclude_none=True)["conformanceWarnings"][0]
        assert w["shape"] == "amount"
        assert w["message"] == "amount: below minimum"
        assert w["component"] == "MinCount"

    def test_non_iri_fields_preserved(self):
        step = self._step([{"row": 3, "shape": "http://ex#s", "message": "m", "derived": True}])
        w = step.model_dump(by_alias=True, exclude_none=True)["conformanceWarnings"][0]
        assert w["row"] == 3
        assert w["derived"] is True

    def test_none_warnings_excluded(self):
        step = TraceStep(step="t1.resolve", status="done", durationMs=5)
        assert "conformanceWarnings" not in step.model_dump(by_alias=True, exclude_none=True)
