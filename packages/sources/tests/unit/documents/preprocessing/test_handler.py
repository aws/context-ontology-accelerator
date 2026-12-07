# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tests for the preprocessing task handler."""

import os
from unittest.mock import MagicMock, call, patch

import pytest
from botocore.exceptions import ClientError

# Set required env vars before importing handler (module-level validation runs at import)
os.environ.setdefault("BUCKET_NAME", "test-bucket")
os.environ.setdefault("DOC_SOURCES_TABLE", "test-table")

from coa_common.constants import PdfTextExtraction, bucket_namespace_tag_key  # noqa: E402
from coa_control_plane_server.models.source_status import SourceStatus  # noqa: E402

# Common env vars required by handler
_ENV = {"BUCKET_NAME": "test-bucket", "DOC_SOURCES_TABLE": "test-table"}

# Ingestion run the workflow passes to preprocessing.
_RUN_ID = "4a7c45c7-a837-4d4d-85c9-e2edc4c52f03"
_OTHER_RUN_ID = "9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41"
_GENERATION = 3
# The run identity the workflow passes on: run ID and generation.
_RUN = {"run_id": _RUN_ID, "ingestion_generation": _GENERATION}
_OTHER_RUN = {"run_id": _OTHER_RUN_ID, "ingestion_generation": _GENERATION}


# ---------------------------------------------------------------------------
# Validation error responses (400)
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHandlerValidation:
    @patch.dict(os.environ, _ENV)
    def test_invalid_namespace_returns_400(self):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "../bad", "doc_source_id": "ok"}, None)
        assert result["status"] == "SCAN_FAILED"
        assert len(result["issues_preview"]) > 0

    @patch.dict(os.environ, _ENV)
    def test_empty_ids_returns_400(self):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "", "doc_source_id": ""}, None)
        assert result["status"] == "SCAN_FAILED"

    @patch.dict(os.environ, _ENV)
    def test_invalid_doc_source_returns_400(self):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ok", "doc_source_id": "bad/id"}, None)
        assert result["status"] == "SCAN_FAILED"
        assert result["issues_preview"][0]["reason"]


# ---------------------------------------------------------------------------
# Response shape
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestHandlerResponseShape:
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_empty_listing_has_all_keys(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "s3_prefixes": ["ns1/raw/ds1/"]},
            None,
        )
        assert result["status"] == "SCAN_FAILED"
        expected_keys = {
            "status",
            "staging_prefix",
            "files_total",
            "files_preprocessed",
            "files_skipped",
            "files_errored",
            "issues_preview",
            "issues_truncated",
            "issues_s3_key",
            "elapsed_seconds",
        }
        assert expected_keys.issubset(result.keys())
        assert isinstance(result["elapsed_seconds"], float)
        assert result["files_total"] == 0
        assert result["files_errored"] == 1
        assert "No source files were found" in result["issues_preview"][0]["reason"]


@pytest.mark.unit
class TestStagingPublication:
    @patch.dict(os.environ, _ENV)
    @patch(
        "coa_sources.documents.preprocessing.handler.get_object_metadata_and_tags",
        return_value=({}, {}),
    )
    @patch(
        "coa_sources.documents.preprocessing.handler.upload_metadata",
        side_effect=RuntimeError("sidecar write failed"),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch(
        "coa_sources.documents.preprocessing.handler.read_file_bytes",
        return_value=b"real content",
    )
    @patch(
        "coa_sources.documents.preprocessing.handler.list_objects",
        return_value=[{"Key": "doc.txt", "Size": 12}],
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_text_is_not_published_when_its_sidecar_fails(
        self,
        mock_client,
        mock_list,
        mock_read,
        mock_upload,
        mock_metadata,
        mock_source_metadata,
    ):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        mock_upload.assert_not_called()
        assert result["files_preprocessed"] == 0
        assert result["files_errored"] == 1
        assert result["status"] == "SCAN_FAILED"


@pytest.mark.unit
class TestStagingCleanup:
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_previous_run_is_cleared_after_source_listing_succeeds(
        self,
        mock_client,
        mock_list,
    ):
        source_s3 = MagicMock()
        dest_s3 = MagicMock()
        mock_client.side_effect = [source_s3, dest_s3]
        mock_list.return_value = []
        paginator = dest_s3.get_paginator.return_value
        paginator.paginate.return_value = [
            {
                "Contents": [
                    {"Key": "ns1/staging/ds1/removed.md"},
                    {"Key": "ns1/staging/ds1/removed.metadata.json"},
                ]
            }
        ]
        dest_s3.delete_objects.return_value = {
            "Deleted": [
                {"Key": "ns1/staging/ds1/removed.md"},
                {"Key": "ns1/staging/ds1/removed.metadata.json"},
            ]
        }

        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        dest_s3.delete_objects.assert_called_once()
        assert dest_s3.delete_objects.call_args.kwargs["Bucket"] == "test-bucket"

    @patch.dict(os.environ, _ENV)
    @patch(
        "coa_sources.documents.preprocessing.handler.list_objects",
        side_effect=RuntimeError("listing unavailable"),
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_listing_failure_preserves_previous_staging(
        self,
        mock_client,
        mock_list,
    ):
        source_s3 = MagicMock()
        dest_s3 = MagicMock()
        mock_client.side_effect = [source_s3, dest_s3]

        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1"}, None)

        dest_s3.delete_objects.assert_not_called()
        assert result["status"] == "SCAN_FAILED"

    def test_a_failed_delete_reports_count_and_code_without_the_s3_message(self):
        """The text becomes the source's errorMessage; S3's message names ARNs."""
        from coa_sources.documents.preprocessing.handler import _clear_staging_prefix

        s3 = MagicMock()
        s3.get_paginator.return_value.paginate.return_value = [{"Contents": [{"Key": "ns1/staging/ds1/a.md"}]}]
        s3.delete_objects.return_value = {
            "Errors": [
                {
                    "Key": "ns1/staging/ds1/a.md",
                    "Code": "AccessDenied",
                    "Message": "User: arn:aws:sts::123456789012:assumed-role/coa-task/abc is not authorized",
                }
            ]
        }

        with pytest.raises(RuntimeError) as exc:
            _clear_staging_prefix(s3, "test-bucket", "ns1/staging/ds1/")

        assert "1 object(s) failed deletion" in str(exc.value)
        assert "AccessDenied" in str(exc.value)
        assert "arn:aws" not in str(exc.value)
        assert "123456789012" not in str(exc.value)


# ---------------------------------------------------------------------------
# s3_prefixes — whole bucket and multi-prefix behaviour
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestS3PrefixBehaviour:
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_empty_prefixes_list_the_selected_bucket_root(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        mock_list.assert_called_once()
        assert mock_list.call_args.args[2] == ""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_single_prefix_used(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "s3_prefixes": ["ns1/custom/path/"]},
            None,
        )
        args = mock_list.call_args[0]
        assert args[2] == "ns1/custom/path/"

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_multiple_prefixes_calls_list_objects_per_prefix(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "s3_prefixes": ["ns1/reports/2024/", "ns1/reports/2025/"],
            },
            None,
        )
        assert mock_list.call_count == 2
        prefixes_called = [c[0][2] for c in mock_list.call_args_list]
        assert "ns1/reports/2024/" in prefixes_called
        assert "ns1/reports/2025/" in prefixes_called

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_staging_prefix_always_derived(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "myns", "doc_source_id": "myds", **_RUN}, None)
        # One staging prefix per run, so a later run never reads an earlier
        # run's text.
        assert result["staging_prefix"] == f"myns/staging/myds/{_RUN_ID}/"

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_two_runs_of_one_source_stage_apart(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        first = handler({"namespace_id": "myns", "doc_source_id": "myds", **_RUN}, None)
        second = handler({"namespace_id": "myns", "doc_source_id": "myds", **_OTHER_RUN}, None)
        assert first["staging_prefix"] != second["staging_prefix"]
        assert not second["staging_prefix"].startswith(first["staging_prefix"])

    @pytest.mark.parametrize("run_id", ["", "../other-run", "run/1", None])
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_missing_or_unsafe_run_id_fails_before_listing(self, mock_client, mock_list, run_id):
        from coa_sources.documents.preprocessing.handler import handler

        event = {"namespace_id": "myns", "doc_source_id": "myds", "run_id": run_id}
        if run_id is None:
            del event["run_id"]
        result = handler(event, None)
        assert result["status"] == "SCAN_FAILED"
        assert result["staging_prefix"] == ""
        mock_list.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"ok")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_deduplicates_overlapping_prefixes(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        """If two prefixes return the same key, it should only be processed once."""
        mock_list.return_value = [{"Key": "reports/doc.txt", "Size": 2}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "s3_prefixes": ["ns1/reports/", "ns1/reports/"],
            },
            None,
        )
        assert result["files_preprocessed"] == 1
        assert mock_upload.call_count == 1


# ---------------------------------------------------------------------------
# Run tags in the metadata sidecar
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestSidecarRunTags:
    """Every staged document's sidecar names the source and the run that staged it."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"hello world")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_sidecar_carries_source_run_and_generation(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        mock_list.return_value = [{"Key": "reports/a.txt", "Size": 11}, {"Key": "b.md", "Size": 11}]
        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", "run_id": _RUN_ID, "ingestion_generation": 7}, None)

        sidecars = [c.args[3] for c in mock_meta.call_args_list]
        assert len(sidecars) == 2
        for sidecar in sidecars:
            assert sidecar["doc_source_id"] == "ds1"
            assert sidecar["coa_run_id"] == _RUN_ID
            assert sidecar["coa_generation"] == 7
            assert type(sidecar["coa_generation"]) is int
        assert {s["source_s3_key"] for s in sidecars} == {"reports/a.txt", "b.md"}

    @pytest.mark.parametrize("generation", ["absent", None, 0, -1, "3", 2.0, True])
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_run_without_a_positive_integer_generation_stages_nothing(self, mock_client, mock_list, generation):
        from coa_sources.documents.preprocessing.handler import handler

        event = {"namespace_id": "ns1", "doc_source_id": "ds1", "run_id": _RUN_ID}
        if generation != "absent":
            event["ingestion_generation"] = generation
        result = handler(event, None)

        assert result["status"] == "SCAN_FAILED"
        assert "ingestion_generation" in result["issues_preview"][0]["reason"]
        mock_list.assert_not_called()


# ---------------------------------------------------------------------------
# Upload-prefix namespace-scoping guard
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestUploadPrefixNamespaceGuard:
    """Upload-type jobs read from the shared platform bucket, so a prefix that
    is not scoped to the job's namespace must be refused before any listing —
    defense-in-depth behind the server-side prefix derivation in create."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_upload_foreign_namespace_prefix_refused(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "s3_prefixes": ["ns2/raw/upload1/"]},
            None,
        )
        assert result["status"] == "SCAN_FAILED"
        # Nothing in the other namespace may be listed.
        mock_list.assert_not_called()
        # The offending prefix must not be echoed back to the caller.
        assert "ns2" not in str(result["issues_preview"])

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch(
        "coa_sources.documents.preprocessing.handler.parse_bucket_from_arn",
        return_value="cust-bucket",
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    @patch(
        "coa_sources.documents.preprocessing.handler.get_bucket_tags",
        return_value={bucket_namespace_tag_key(): "ns1"},
    )
    def test_s3_type_prefix_not_namespace_scoped_is_allowed(self, mock_tags, mock_client, mock_parse, mock_list):
        """S3-type prefixes point into the customer's own bucket, so the guard
        does not apply — an arbitrary prefix is listed as-is."""
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "source_bucket_arn": "arn:aws:s3:::cust-bucket",
                "s3_prefixes": ["anything/"],
            },
            None,
        )
        mock_list.assert_called_once()
        assert mock_list.call_args[0][2] == "anything/"


@pytest.mark.unit
class TestHandlerErrorResponses:
    """Error paths must return a structured SCAN_FAILED, not crash, and must not
    leak internal detail in the user-facing reason."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="ext-bucket")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_bad_role_name_returns_scan_failed(self, mock_client, mock_parse, mock_list):
        """A role ARN that violates the naming convention returns SCAN_FAILED
        rather than raising uncaught and failing the Lambda."""
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "source_bucket_arn": "arn:aws:s3:::ext-bucket",
                "role_arn": "arn:aws:iam::123456789012:role/evil-role",
            },
            None,
        )
        assert result["status"] == "SCAN_FAILED"
        mock_list.assert_not_called()
        # The reason names the required prefix only, not the caller's role name.
        assert "evil-role" not in str(result["issues_preview"])

    @patch.dict(os.environ, _ENV)
    @patch(
        "coa_sources.documents.preprocessing.handler.list_objects",
        side_effect=RuntimeError("AccessDenied: arn:aws:s3:::secret-bucket internal detail"),
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_listing_failure_reason_is_generic(self, mock_client, mock_list):
        """A listing failure surfaces a generic reason; the exception detail is
        logged for operators, not echoed to the caller via GetSource."""
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "s3_prefixes": ["ns1/raw/ds1/"]},
            None,
        )
        assert result["status"] == "SCAN_FAILED"
        reason = result["issues_preview"][0]["reason"]
        assert reason == "Failed to list source files"
        assert "secret-bucket" not in reason
        assert "AccessDenied" not in reason


# ---------------------------------------------------------------------------
# Cross-account S3 access
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestCrossAccountAccess:
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch(
        "coa_sources.documents.preprocessing.handler.parse_bucket_from_arn",
        return_value="external-bucket",
    )
    @patch(
        "coa_sources.documents.preprocessing.handler.get_bucket_tags",
        return_value={bucket_namespace_tag_key(): "ns1"},
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_source_bucket_arn_uses_external_bucket(self, mock_client, mock_tags, mock_parse, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "source_bucket_arn": "arn:aws:s3:::external-bucket",
                "role_arn": "arn:aws:iam::123456789012:role/coa-cross-account-reader",
            },
            None,
        )
        mock_parse.assert_called_once_with("arn:aws:s3:::external-bucket")
        # One ambient client for the tag read, then the role-scoped source client.
        assert call(role_arn="arn:aws:iam::123456789012:role/coa-cross-account-reader") in mock_client.call_args_list
        list_call_args = mock_list.call_args[0]
        assert list_call_args[1] == "external-bucket"

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="ext-bucket")
    @patch(
        "coa_sources.documents.preprocessing.handler.get_bucket_tags",
        return_value={bucket_namespace_tag_key(): "ns1"},
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_without_role_arn_an_authorized_bucket_is_read_with_the_ambient_client(
        self, mock_client, mock_tags, mock_parse, mock_list
    ):
        """roleArn stays optional — the bucket tag is what authorizes the read, so a
        same-account bucket the owner has tagged needs no role."""
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "source_bucket_arn": "arn:aws:s3:::ext-bucket",
            },
            None,
        )
        assert call(role_arn=None) in mock_client.call_args_list

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_no_source_bucket_uses_our_bucket(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)
        assert mock_client.call_count == 2
        assert mock_client.call_args_list[0] == call()
        list_call_args = mock_list.call_args[0]
        assert list_call_args[1] == "test-bucket"


@pytest.mark.unit
class TestPerFileErrorReason:
    """A library failure on one file keeps its (redacted) reason for the Reason column."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.7")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=3)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_library_error_reason_is_kept(
        self, mock_client, mock_list, mock_pdf, mock_pages, mock_read, mock_upload, mock_meta
    ):
        class PdfReadError(Exception):
            pass

        mock_pdf.side_effect = PdfReadError("EOF marker not found")
        mock_list.return_value = [{"Key": "raw/broken.pdf", "Size": 5000}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", "run_id": _RUN_ID, "ingestion_generation": 1}, None
        )

        assert result["files_errored"] == 1
        issue = result["issues_preview"][0]
        assert issue["type"] == "error"
        assert issue["reason"] == "PdfReadError: EOF marker not found"


@pytest.mark.unit
class TestEmptyExtractionIsReported:
    """A processor can return "" without raising; an empty extraction is skipped, not staged."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_empty_text_is_skipped_not_staged(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        mock_list.return_value = [{"Key": "drawing.txt", "Size": 10}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["files_preprocessed"] == 0
        assert result["files_skipped"] == 1
        assert result["files_errored"] == 0, "empty is skipped, not an error"
        assert mock_upload.call_count == 0, "no 0-byte object may reach staging"
        assert mock_meta.call_count == 0
        assert len(result["issues_preview"]) == 1
        issue = result["issues_preview"][0]
        assert issue["filename"] == "drawing.txt"
        assert issue["type"] == "skipped"
        assert "No text extracted" in issue["reason"]

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.7")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("| a | b |", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_enable_table_extraction_flag_reaches_process_pdf(
        self, mock_client, mock_list, mock_pdf, mock_pages, mock_read, mock_upload, mock_meta
    ):
        """The flag arrives on the state-machine input as a string in
        extraction_config and must be forwarded as a bool kwarg."""
        mock_list.return_value = [{"Key": "policy.pdf", "Size": 5000}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "extraction_config": {"enable_table_extraction": "true"},
            },
            None,
        )
        assert result["files_preprocessed"] == 1
        _, kwargs = mock_pdf.call_args
        assert kwargs.get("enable_table_extraction") is True
        # Metadata records which processing method ran, so operators can grep.
        uploaded_metadata = mock_meta.call_args.args[3]
        assert uploaded_metadata["processing_method"] == "textract_analyze_document_tables"

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.7")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("prose", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_enable_table_extraction_defaults_to_false(
        self, mock_client, mock_list, mock_pdf, mock_pages, mock_read, mock_upload, mock_meta
    ):
        """Missing extraction_config → flag is False (backward compatible)."""
        mock_list.return_value = [{"Key": "prose.pdf", "Size": 5000}]
        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)
        _, kwargs = mock_pdf.call_args
        assert kwargs.get("enable_table_extraction") is False

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"   \n\n  ")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_whitespace_only_text_is_skipped(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        mock_list.return_value = [{"Key": "blank.txt", "Size": 7}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["files_skipped"] == 1
        mock_upload.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_a_non_pdf_is_not_told_to_use_vision(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        mock_list.return_value = [{"Key": "specs/drawing.txt", "Size": 10}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        issue = next(i for i in result["issues_preview"] if i["filename"] == "specs/drawing.txt")
        assert issue["type"] == "skipped"
        assert "No text extracted" in issue["reason"]
        assert "pdfTextExtraction" not in issue["reason"]

    @pytest.mark.parametrize(("mode", "hinted"), [("embedded_text", True), ("vision_llm", False)])
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler._make_bedrock_client")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.7")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_only_a_text_layer_pdf_is_told_to_try_vision(
        self,
        mock_client,
        mock_list,
        mock_pdf,
        mock_pages,
        mock_read,
        mock_upload,
        mock_meta,
        mock_bedrock,
        mock_boto3,
        mode,
        hinted,
    ):
        """A vision_llm PDF that read as nothing must not be told to switch to vision_llm."""
        mock_list.return_value = [{"Key": "specs/drawing.pdf", "Size": 5000}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "extraction_config": {"pdf_text_extraction": mode}},
            None,
        )

        [issue] = result["issues_preview"]
        assert issue["type"] == "skipped"
        assert "No text extracted" in issue["reason"]
        assert ("pdfTextExtraction" in issue["reason"]) is hinted

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.4 garbage")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_an_unopenable_pdf_read_from_its_text_layer_is_an_error(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_boto3
    ):
        mock_list.return_value = [{"Key": "bad.pdf", "Size": 16}]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        [issue] = result["issues_preview"]
        assert issue["type"] == "error"
        assert "could not be opened" in issue["reason"]
        assert result["files_skipped"] == 0
        mock_boto3.client.return_value.detect_document_text.assert_not_called()
        mock_upload.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_empty_files_do_not_hide_the_ones_that_worked(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta
    ):
        """Mixed batch: the counts have to add up to files_total."""
        mock_list.return_value = [
            {"Key": "good.txt", "Size": 10},
            {"Key": "empty.txt", "Size": 10},
            {"Key": "good2.txt", "Size": 10},
        ]
        mock_read.side_effect = [b"real content", b"", b"more content"]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["files_total"] == 3
        assert result["files_preprocessed"] == 2
        assert result["files_skipped"] == 1
        assert mock_upload.call_count == 2

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_every_file_empty_is_a_scan_failure(self, mock_client, mock_list, mock_read, mock_upload, mock_meta):
        """Nothing extracted from anything is SCAN_FAILED, not a completed scan."""
        mock_list.return_value = [{"Key": "a.txt", "Size": 1}, {"Key": "b.txt", "Size": 1}]
        mock_read.side_effect = [b"", b"   "]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["status"] == "SCAN_FAILED"
        assert result["files_skipped"] == 2
        assert result["files_preprocessed"] == 0


# ---------------------------------------------------------------------------
# pdfTextExtraction option plumbing
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPdfTextExtractionOption:
    _PDF = [{"Key": "drawing.pdf", "Size": 100}]

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_absent_config_uses_embedded_text_and_no_bedrock_client(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """Behaviour is unchanged for sources created before the option existed."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        with patch("coa_sources.documents.preprocessing.handler._make_bedrock_client") as mock_factory:
            handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        kwargs = mock_pdf.call_args.kwargs
        assert kwargs["mode"] == "embedded_text"
        assert kwargs["bedrock_client"] is None
        # No Bedrock client is built, so the default adds no new client or IAM surface.
        mock_factory.assert_not_called()
        assert call("bedrock-runtime") not in mock_boto3.client.call_args_list

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_vision_llm_builds_bedrock_client_and_passes_model_id(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        with (
            patch.dict(os.environ, {"VISION_MODEL_ID": "model-x"}),
            patch("coa_sources.documents.preprocessing.handler._make_bedrock_client") as mock_factory,
        ):
            handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    **_RUN,
                    "extraction_config": {"pdf_text_extraction": "vision_llm"},
                },
                None,
            )

        kwargs = mock_pdf.call_args.kwargs
        assert kwargs["mode"] == "vision_llm"
        # Read from the environment, not the event: deployment config.
        assert kwargs["vision_model_id"] == "model-x"
        # Built through _make_bedrock_client, whose pool, retries and timeout
        # TestBedrockClientConfig checks.
        mock_factory.assert_called_once_with()
        assert kwargs["bedrock_client"] is mock_factory.return_value

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.MAX_VISION_PAGES_PER_SOURCE", 5)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch(
        "coa_sources.documents.preprocessing.handler.get_page_count",
        side_effect=[3, 3],
    )
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("text", ".md", []),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch(
        "coa_sources.documents.preprocessing.handler.read_file_bytes",
        return_value=b"%PDF",
    )
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_vision_page_budget_is_per_source_not_per_file(
        self,
        mock_client,
        mock_list,
        mock_read,
        mock_upload,
        mock_meta,
        mock_pdf,
        mock_pages,
        mock_boto3,
    ):
        mock_list.return_value = [
            {"Key": "first.pdf", "Size": 100},
            {"Key": "second.pdf", "Size": 100},
        ]
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "extraction_config": {"pdf_text_extraction": "vision_llm"},
            },
            None,
        )

        assert mock_pdf.call_count == 1
        assert result["files_preprocessed"] == 1
        assert result["files_errored"] == 1
        assert "source page limit exceeded" in result["issues_preview"][0]["reason"]

    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_a_caller_supplied_model_id_is_ignored(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """The model id is deployment config, so the event must not be able to set it.

        A caller-supplied value would bypass the deployment owner's approved model
        configuration. Every other model id in the system (BEDROCK_MODEL_ID,
        BEDROCK_EMBED_MODEL_ID, LLM_MODEL_ID) is stack-level for the same reason,
        so an event key here must be inert, not honoured.
        """
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        with patch.dict(os.environ, {**_ENV, "VISION_MODEL_ID": "deployment-model"}):
            handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    **_RUN,
                    "extraction_config": {
                        "pdf_text_extraction": "vision_llm",
                        # Stale payload from a client built against the older API.
                        "vision_model_id": "caller-supplied-model",
                    },
                },
                None,
            )

        assert mock_pdf.call_args.kwargs["vision_model_id"] == "deployment-model"

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_malformed_mode_fails_the_source_instead_of_reading_the_text_layer(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """A value the API would have rejected must not quietly become embedded_text."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        with patch("coa_sources.documents.preprocessing.handler._make_bedrock_client") as mock_factory:
            result = handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    "extraction_config": {"pdf_text_extraction": "hybrid"},
                },
                None,
            )

        assert result["status"] == "SCAN_FAILED"
        assert result["files_preprocessed"] == 0
        assert result["issues_preview"] == [
            {
                "filename": "",
                "type": "error",
                "reason": "pdf_text_extraction must be one of: embedded_text, vision_llm",
            }
        ]
        mock_list.assert_not_called()
        mock_pdf.assert_not_called()
        mock_factory.assert_not_called()

    @pytest.mark.parametrize(
        ("raw", "expected"),
        [
            ("embedded_text", PdfTextExtraction.EMBEDDED_TEXT),
            ("vision_llm", PdfTextExtraction.VISION_LLM),
            ("", PdfTextExtraction.EMBEDDED_TEXT),
            (None, PdfTextExtraction.EMBEDDED_TEXT),
        ],
    )
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_valid_mode_reaches_process_pdf_as_the_enum(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3, raw, expected
    ):
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing import handler as handler_module

        result = handler_module.handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN, "extraction_config": {"pdf_text_extraction": raw}},
            None,
        )

        assert result["status"] == "SCANNING"
        mode = mock_pdf.call_args.kwargs["mode"]
        # Compare against the class the handler imported: test_sources_handler.py
        # drops coa_common from sys.modules, so this module's PdfTextExtraction can
        # be an older copy of the same enum.
        assert mode is handler_module.PdfTextExtraction(expected.value)

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=1)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("vision text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_vision_llm_recorded_in_metadata_processing_method(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """Provenance has to say how the text was produced, not just that it exists."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "extraction_config": {"pdf_text_extraction": "vision_llm"},
            },
            None,
        )

        metadata = mock_meta.call_args[0][3]
        assert metadata["processing_method"] == "vision_llm"


# ---------------------------------------------------------------------------
# ECS entry point
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestEcsMain:
    """main() replaces what the SavePreprocessingResults state used to do.

    An ECS task has no return value for Step Functions to copy, so the summary is
    written to DynamoDB here. If that write is wrong or missing, the source sits
    in SCANNING forever with no explanation — the same class of dead end as a
    stuck DELETING record.
    """

    _ENV_TASK = {
        **_ENV,
        "DOC_SOURCE_ID": "ds1",
        "NAMESPACE_ID": "ns1",
        "S3_PREFIXES": "docs/,reports/",
        "PDF_TEXT_EXTRACTION": "vision_llm",
        "VISION_MODEL_ID": "model-x",
        "RUN_ID": _RUN_ID,
        "INGESTION_GENERATION": str(_GENERATION),
    }

    def _run(self, handler_result, env=None):
        """Run main() with handler patched, returning (dao, exit_exc)."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        exc = None
        with (
            patch.dict(os.environ, env or self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", return_value=handler_result) as mock_handler,
        ):
            try:
                H.main()
            except SystemExit as e:  # noqa: PT011 - the exit code is the assertion
                exc = e
        return dao, exc, mock_handler

    @staticmethod
    def _result(**over):
        base = {
            "status": "SCANNING",
            "doc_source_id": "ds1",
            "namespace_id": "ns1",
            "staging_prefix": f"ns1/staging/ds1/{_RUN_ID}/",
            "files_total": 3,
            "files_preprocessed": 2,
            "files_skipped": 1,
            "files_errored": 0,
            "issues_preview": [{"filename": "a.pdf", "type": "skipped", "reason": "No text extracted"}],
            "issues_truncated": False,
            "issues_s3_key": "",
            "elapsed_seconds": 1.0,
        }
        return {**base, **over}

    def test_builds_the_event_from_the_environment(self):
        _dao, exc, mock_handler = self._run(self._result())

        assert exc is None
        event = mock_handler.call_args[0][0]
        assert event["namespace_id"] == "ns1"
        assert event["doc_source_id"] == "ds1"
        # Comma-joined by the trigger Lambda because container env values are strings.
        assert event["s3_prefixes"] == ["docs/", "reports/"]
        assert event["extraction_config"]["pdf_text_extraction"] == "vision_llm"
        # The model id is NOT threaded through the event — handler() reads
        # VISION_MODEL_ID from the environment, because it is deployment config.
        assert "vision_model_id" not in event["extraction_config"]

    def test_empty_upload_prefix_is_rejected(self):
        """The platform bucket is shared across namespaces; whole-bucket is unsafe."""
        env = {**self._ENV_TASK, "S3_PREFIXES": ""}
        dao, exc, mock_handler = self._run(self._result(), env=env)

        assert exc is not None and exc.code == 1
        mock_handler.assert_not_called()
        written = dao.update.call_args[0][1]
        assert written["status"] == "SCAN_FAILED"
        assert "namespace-scoped" in written["errorMessage"]

    def test_malformed_pdf_text_extraction_env_fails_the_task(self):
        """The real handler runs here: a bad mode must reach SCAN_FAILED, not the text layer."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        with (
            patch.dict(os.environ, {**self._ENV_TASK, "S3_PREFIXES": "ns1/raw/", "PDF_TEXT_EXTRACTION": "vision"}),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "list_objects") as mock_list,
            patch.object(H, "process_pdf") as mock_pdf,
            pytest.raises(SystemExit) as exc,
        ):
            H.main()

        assert exc.value.code == 1
        mock_list.assert_not_called()
        mock_pdf.assert_not_called()
        written = dao.update.call_args[0][1]
        assert written["status"] == "SCAN_FAILED"
        assert "pdf_text_extraction must be one of" in written["preprocessingIssues"]

    def test_empty_customer_bucket_prefix_is_allowed(self):
        env = {
            **self._ENV_TASK,
            "S3_PREFIXES": "",
            "SOURCE_BUCKET_ARN": "arn:aws:s3:::customer-bucket",
        }
        _dao, exc, mock_handler = self._run(self._result(), env=env)

        assert exc is None
        assert mock_handler.call_args[0][0]["s3_prefixes"] == []

    def test_writes_every_field_the_state_used_to_write(self):
        dao, exc, _ = self._run(self._result())

        assert exc is None
        written = dao.update.call_args[0][1]
        assert written["status"] == "SCANNING"
        assert written["filesTotal"] == 3
        assert written["filesPreprocessed"] == 2
        assert written["filesSkipped"] == 1
        assert written["filesErrored"] == 0
        # Stored as JSON text, matching the States.JsonToString the state used.
        # The list is the BOUNDED preview plus its flags (issue 104) — the same
        # three fields the SavePreprocessingResults state wrote.
        assert "No text extracted" in written["preprocessingIssues"]
        assert written["preprocessingIssuesTruncated"] is False
        assert written["preprocessingIssuesS3Key"] == ""
        assert written["updatedAt"]

    def test_writes_to_the_right_key(self):
        dao, _exc, _ = self._run(self._result())

        key = dao.update.call_args[0][0]
        assert key == {"PK": "NS#ns1", "SK": "SRC#ds1"}

    def test_exits_non_zero_when_every_file_failed(self):
        """The state machine's catch is the only failure signal now that the
        Choice state on preprocessResult.status is gone."""
        dao, exc, _ = self._run(self._result(status="SCAN_FAILED", files_preprocessed=0))

        assert exc is not None and exc.code == 1
        # The counts are still recorded before exiting, so the UI can show why.
        assert dao.update.call_args[0][1]["status"] == "SCAN_FAILED"

    def test_records_an_unhandled_failure_before_exiting(self):
        """Without this the source would sit in SCANNING with nothing to explain it."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        with (
            patch.dict(os.environ, self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", side_effect=RuntimeError("boom")),
            pytest.raises(SystemExit) as ei,
        ):
            H.main()

        assert ei.value.code == 1
        written = dao.update.call_args[0][1]
        assert written["status"] == "SCAN_FAILED"
        assert "boom" in written["errorMessage"]

    @pytest.mark.parametrize(
        "raised",
        [
            ClientError(
                {
                    "Error": {
                        "Code": "AccessDenied",
                        "Message": "User: arn:aws:sts::123456789012:assumed-role/coa-x/task is not authorized",
                    }
                },
                "DeleteObjects",
            ),
            RuntimeError("could not read arn:aws:s3:::bucket-123456789012/key in account 123456789012"),
        ],
    )
    def test_the_recorded_failure_names_no_arn_or_account(self, raised):
        """errorMessage is returned by GetSource, so it must carry no ARN or account id."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        with (
            patch.dict(os.environ, self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", side_effect=raised),
            pytest.raises(SystemExit),
        ):
            H.main()

        message = dao.update.call_args[0][1]["errorMessage"]
        assert message.startswith("SCAN_FAILED_PREPROCESS: ")
        assert "arn:aws" not in message
        assert "123456789012" not in message

    def test_hands_the_run_identity_to_the_handler(self):
        _dao, exc, mock_handler = self._run(self._result())

        assert exc is None
        event = mock_handler.call_args[0][0]
        assert (event["run_id"], event["ingestion_generation"]) == (_RUN_ID, _GENERATION)

    @pytest.mark.parametrize("result_status", ["SCANNING", "SCAN_FAILED"])
    def test_every_source_write_is_run_fenced(self, result_status):
        dao, _exc, _ = self._run(self._result(status=result_status))

        kwargs = dao.update.call_args.kwargs
        assert kwargs["condition"] == "#run = :run AND #generation = :generation AND #cancel = :none"
        assert kwargs["condition_names"] == {
            "#run": "currentRunId",
            "#generation": "ingestionGeneration",
            "#cancel": "cancellationState",
        }
        assert kwargs["condition_values"] == {":run": _RUN_ID, ":generation": _GENERATION, ":none": "NONE"}

    def test_a_failure_write_is_run_fenced(self):
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        with (
            patch.dict(os.environ, self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", side_effect=RuntimeError("boom")),
            pytest.raises(SystemExit),
        ):
            H.main()

        assert dao.update.call_args.kwargs["condition_values"][":run"] == _RUN_ID

    def test_a_run_that_lost_the_source_exits_before_kg_build(self):
        """A stopped or superseded run's summary is refused, and the task must not succeed."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        dao.update.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "fenced"}}, "UpdateItem"
        )
        with (
            patch.dict(os.environ, self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", return_value=self._result()),
            pytest.raises(SystemExit) as exc,
        ):
            H.main()

        assert exc.value.code == 1

    @pytest.mark.parametrize("missing", ["RUN_ID", "INGESTION_GENERATION"])
    def test_without_a_run_identity_nothing_is_written(self, missing):
        """It cannot prove it owns the source; the workflow's fenced failure state records it."""
        from coa_sources.documents.preprocessing import handler as H

        env = {k: v for k, v in self._ENV_TASK.items() if k != missing}
        dao = MagicMock()
        with (
            patch.dict(os.environ, env, clear=True),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "list_objects") as mock_list,
            pytest.raises(SystemExit) as exc,
        ):
            H.main()

        assert exc.value.code == 1
        mock_list.assert_not_called()
        dao.update.assert_not_called()

    def test_missing_required_env_raises(self):
        from coa_sources.documents.preprocessing import handler as H

        env = {k: v for k, v in self._ENV_TASK.items() if k != "DOC_SOURCE_ID"}
        with patch.dict(os.environ, env, clear=True), pytest.raises(RuntimeError, match="DOC_SOURCE_ID"):
            H.main()

    def test_final_result_write_failure_exits_non_zero(self):
        """KG build must not start while the source still says SCANNING."""
        from coa_sources.documents.preprocessing import handler as H

        dao = MagicMock()
        dao.update.side_effect = RuntimeError("ddb unavailable")
        with (
            patch.dict(os.environ, self._ENV_TASK),
            patch.object(H, "DynamoDBDAO", return_value=dao),
            patch.object(H, "handler", return_value=self._result()),
            pytest.raises(SystemExit) as exc,
        ):
            H.main()

        assert exc.value.code == 1


@pytest.mark.unit
class TestBedrockClientConfig:
    """boto3's defaults silently cap this workload; the config must override them.

    Both defaults fail quietly rather than erroring, which is why they are
    asserted rather than left to a code comment.
    """

    @patch.dict(os.environ, {**_ENV, "VISION_CONCURRENCY": "20"})
    def test_pool_matches_the_vision_fan_out(self):
        """A pool of 10 against 20 threads means threads 11-20 block: the effective
        concurrency is 10 and raising VISION_CONCURRENCY changes nothing."""
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client

        client = _make_bedrock_client()
        assert client.meta.config.max_pool_connections == 20

    @patch.dict(os.environ, {**_ENV, "VISION_CONCURRENCY": "4"})
    def test_pool_never_drops_below_the_boto_default(self):
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client

        assert _make_bedrock_client().meta.config.max_pool_connections == 10

    @patch.dict(os.environ, {**_ENV, "VISION_CONCURRENCY": "12"})
    def test_pool_and_thread_pool_read_the_same_fan_out(self):
        """The two used to carry separate defaults (6 threads, 20 connections).

        They agreed only because the task definition sets the env var, so a local
        or test run silently used a different fan-out than the pool was built for.
        """
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client
        from coa_sources.documents.preprocessing.processors import vision_concurrency

        assert vision_concurrency() == 12
        assert _make_bedrock_client().meta.config.max_pool_connections == 12

    @pytest.mark.parametrize("raw", ["0", "-1", "257", "many", "4.5"])
    def test_invalid_vision_concurrency_fails_explicitly(self, raw):
        from coa_sources.documents.preprocessing.processors import vision_concurrency

        with (
            patch.dict(os.environ, {**_ENV, "VISION_CONCURRENCY": raw}),
            pytest.raises(ValueError, match="VISION_CONCURRENCY"),
        ):
            vision_concurrency()

    @pytest.mark.parametrize("raw", ["0", "-1", "128001", "many", "4.5"])
    def test_invalid_vision_max_tokens_fails_explicitly(self, raw):
        from coa_sources.documents.preprocessing.processors import _bounded_positive_int_env

        with (
            patch.dict(os.environ, {**_ENV, "VISION_MAX_TOKENS": raw}),
            pytest.raises(ValueError, match="VISION_MAX_TOKENS"),
        ):
            _bounded_positive_int_env("VISION_MAX_TOKENS", 128000, maximum=128000)

    @patch.dict(os.environ, _ENV, clear=True)
    def test_unset_fan_out_sizes_the_pool_from_the_same_default(self):
        """The env var is unset here, which is what the diverging defaults got wrong.

        Asserting the pool *equals* the fan-out (floored at boto's default) rather
        than merely covering it: the old code defaulted the pool to 20 against 6
        threads, which satisfies "pool >= threads" while still being two unrelated
        numbers that only happened not to deadlock.
        """
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client
        from coa_sources.documents.preprocessing.processors import vision_concurrency

        assert "VISION_CONCURRENCY" not in os.environ
        pool = _make_bedrock_client().meta.config.max_pool_connections
        assert pool == max(vision_concurrency(), 10)

    @patch.dict(os.environ, _ENV)
    def test_throttling_is_retried(self):
        """Legacy mode does not retry ThrottlingException. An unretried throttle
        becomes a hole in the extracted document that reads as a success."""
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client

        retries = _make_bedrock_client().meta.config.retries
        assert retries["mode"] == "adaptive"
        # max_attempts=5 retries after the first call.
        assert retries["total_max_attempts"] == 6

    @patch.dict(os.environ, _ENV)
    def test_read_timeout_allows_a_dense_page(self):
        """60s (the default) turns a slow page into a spurious timeout."""
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client

        assert _make_bedrock_client().meta.config.read_timeout == 300


@pytest.mark.unit
class TestVisionPartialFailureIsReported:
    """A page the model could not read leaves an HTML comment in the output.

    That marker is non-empty, so it passes the emptiness guard and the file counts
    as preprocessed — the document has a hole but reports as a clean success. That
    is the same shape as the silent empty-file loss this pipeline already
    suffered, so the gap has to be attributable.
    """

    _PDF = [{"Key": "manual.pdf", "Size": 100}]

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=200)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("<!-- coa-page: 1 -->\ncontent", ".md", [7, 42]),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_failed_pages_are_named_in_issues(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        issue = next(i for i in result["issues_preview"] if i["filename"] == "manual.pdf")
        # "error", not a lesser severity: files_errored counts only this type, so a
        # softer one changed no verdict and triggered nothing downstream.
        assert issue["type"] == "error"
        assert "2 of 200 pages" in issue["reason"]
        # The page numbers matter: without them the gap cannot be investigated.
        assert "7" in issue["reason"] and "42" in issue["reason"]

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=200)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("content", ".txt", [7]),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_the_reason_names_the_reader_that_actually_ran(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """Both paths report unread pages, so the reason must not always say "vision".

        The default mode is EMBEDDED_TEXT, where unread pages come from Textract.
        Blaming the vision model there points whoever reads the issue at a setting
        that was never in play.
        """
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        reason = next(i for i in result["issues_preview"] if i["filename"] == "manual.pdf")["reason"]
        assert "OCR" in reason
        assert "vision model" not in reason

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=200)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("content", ".md", [7]),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_the_vision_reason_is_kept_for_the_vision_mode(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "extraction_config": {"pdf_text_extraction": "vision_llm"},
            },
            None,
        )

        reason = next(i for i in result["issues_preview"] if i["filename"] == "manual.pdf")["reason"]
        assert "vision model" in reason

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=200)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("<!-- coa-page: 1 -->\ncontent", ".md", [7, 42]),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_the_file_is_still_staged_and_counted(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """Reported as an error, but not a skip: 198 of 200 pages are usable, so
        discarding the file would lose more than it protects. The error says content
        is missing; it does not mean the file was thrown away."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["files_preprocessed"] == 1
        assert result["files_skipped"] == 0
        # Counted as errored as well as preprocessed — the two are not exclusive.
        # This is the point of the severity: the tally now reflects missing content.
        assert result["files_errored"] == 1
        mock_upload.assert_called_once()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=2)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=(
            "<!-- page 1: vision extraction failed (ThrottlingException) -->\n\n"
            "<!-- page 2: vision extraction failed (ThrottlingException) -->",
            ".md",
            [1, 2],
        ),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_marker_only_pdf_fails_before_staging(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        """Every page failed, so comments alone must not count as usable output."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["status"] == SourceStatus.SCAN_FAILED
        assert result["files_preprocessed"] == 0
        assert result["files_errored"] == 1
        assert result["files_skipped"] == 0
        mock_meta.assert_not_called()
        mock_upload.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=5)
    @patch(
        "coa_sources.documents.preprocessing.handler.process_pdf",
        return_value=("<!-- coa-page: 1 -->\ncontent", ".md", []),
    )
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_no_warning_when_every_page_read(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert result["issues_preview"] == []

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler._make_bedrock_client")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF-1.4 garbage")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_an_unopenable_pdf_is_an_error_not_a_skip(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_bedrock, mock_boto3
    ):
        """Under vision_llm a skip would advise switching to vision_llm, the mode already in use."""
        mock_list.return_value = self._PDF
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                "extraction_config": {"pdf_text_extraction": "vision_llm"},
                **_RUN,
            },
            None,
        )

        [issue] = result["issues_preview"]
        assert issue["type"] == "error"
        assert "could not be opened" in issue["reason"]
        assert result["files_skipped"] == 0
        mock_bedrock.return_value.converse.assert_not_called()
        mock_upload.assert_not_called()


@pytest.mark.unit
class TestVisionUsageMetrics:
    """Each vision-read PDF publishes its own usage, and telemetry never fails a file."""

    _PDFS = [{"Key": "ns1/raw/a.pdf", "Size": 100}, {"Key": "ns1/raw/b.pdf", "Size": 100}]
    _EVENT = {
        "namespace_id": "ns1",
        "doc_source_id": "ds1",
        **_RUN,
        "s3_prefixes": ["ns1/raw/"],
        "extraction_config": {"pdf_text_extraction": "vision_llm"},
    }

    @staticmethod
    def _boto3_with(mock_boto3, cloudwatch):
        mock_boto3.client.side_effect = lambda service, **_kw: cloudwatch if service == "cloudwatch" else MagicMock()

    @staticmethod
    def _reads(*per_document):
        """process_pdf stand-in that records the given (calls, in, out) for each document."""
        remaining = list(per_document)

        def _process_pdf(*_args, vision_usage=None, **_kwargs):
            calls, input_tokens, output_tokens = remaining.pop(0)
            for _ in range(calls):
                vision_usage.record(
                    {"usage": {"inputTokens": input_tokens // calls, "outputTokens": output_tokens // calls}}
                )
            return "text", ".md", []

        return _process_pdf

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler._make_bedrock_client")
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=2)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_one_datum_per_metric_per_document(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3, _factory
    ):
        mock_list.return_value = self._PDFS
        mock_pdf.side_effect = self._reads((2, 13_400, 2_000), (3, 19_500, 600))
        cloudwatch = MagicMock()
        self._boto3_with(mock_boto3, cloudwatch)
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(self._EVENT, None)

        assert result["files_preprocessed"] == 2
        published = [c.kwargs for c in cloudwatch.put_metric_data.call_args_list]
        assert [p["Namespace"] for p in published] == ["COA/Sources", "COA/Sources"]
        values = [{d["MetricName"]: d["Value"] for d in p["MetricData"]} for p in published]
        assert values == [
            {"VisionInputTokens": 13_400.0, "VisionOutputTokens": 2_000.0, "VisionInvocations": 2.0},
            {"VisionInputTokens": 19_500.0, "VisionOutputTokens": 600.0, "VisionInvocations": 3.0},
        ]
        for p in published:
            for datum in p["MetricData"]:
                assert datum["Dimensions"] == [
                    {"Name": "NamespaceId", "Value": "ns1"},
                    {"Name": "SourceId", "Value": "ds1"},
                ]

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler._make_bedrock_client")
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=2)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_a_publish_failure_does_not_fail_the_document(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3, _factory
    ):
        mock_list.return_value = self._PDFS[:1]
        mock_pdf.side_effect = self._reads((1, 6_700, 900))
        cloudwatch = MagicMock()
        cloudwatch.put_metric_data.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutMetricData"
        )
        self._boto3_with(mock_boto3, cloudwatch)
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(self._EVENT, None)

        assert result["status"] == "SCANNING"
        assert result["files_preprocessed"] == 1
        assert result["files_errored"] == 0
        mock_upload.assert_called_once()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler._make_bedrock_client")
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=2)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf")
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_calls_made_before_a_failure_are_still_published(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3, _factory
    ):
        mock_list.return_value = self._PDFS[:1]

        def _spend_then_fail(*_args, vision_usage=None, **_kwargs):
            vision_usage.record({"usage": {"inputTokens": 6_700, "outputTokens": 400}})
            raise MemoryError("render buffer")

        mock_pdf.side_effect = _spend_then_fail
        cloudwatch = MagicMock()
        self._boto3_with(mock_boto3, cloudwatch)
        from coa_sources.documents.preprocessing.handler import handler

        result = handler(self._EVENT, None)

        assert result["files_errored"] == 1
        datums = cloudwatch.put_metric_data.call_args.kwargs["MetricData"]
        assert {d["MetricName"]: d["Value"] for d in datums}["VisionInvocations"] == 1.0

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.boto3")
    @patch("coa_sources.documents.preprocessing.handler.get_page_count", return_value=2)
    @patch("coa_sources.documents.preprocessing.handler.process_pdf", return_value=("text", ".md", []))
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"%PDF")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_embedded_text_publishes_nothing(
        self, mock_client, mock_list, mock_read, mock_upload, mock_meta, mock_pdf, mock_pages, mock_boto3
    ):
        mock_list.return_value = self._PDFS
        from coa_sources.documents.preprocessing.handler import handler

        handler({**self._EVENT, "extraction_config": {}}, None)

        assert [c for c in mock_boto3.client.call_args_list if c.args[:1] == ("cloudwatch",)] == []
        assert mock_pdf.call_args.kwargs["vision_usage"] is None


@pytest.mark.unit
class TestRegionResolution:
    """Lambda injected AWS_REGION; ECS does not.

    boto3 raises NoRegionError at client construction when the region is unset,
    which under ECS would fail every task at startup. Caught by running the
    container without AWS_REGION set.
    """

    def test_falls_back_to_a_default_when_unset(self):
        from coa_sources.documents.preprocessing import handler as H

        assert H._AWS_REGION

    @patch.dict(os.environ, _ENV)
    def test_bedrock_client_is_given_an_explicit_region(self):
        from coa_sources.documents.preprocessing.handler import _make_bedrock_client

        assert _make_bedrock_client().meta.region_name


@pytest.mark.unit
class TestJsonFormatter:
    """The formatter used to carry an allowlist of keys and drop the rest.

    A dropped diagnostic field is worse than a missing one: the line still parses,
    so its absence reads as "the code never recorded it".
    """

    def _emit(self, **extra) -> dict:
        import json
        import logging

        from coa_sources.documents.preprocessing.handler import _JsonFormatter

        record = logging.LogRecord(
            name="t", level=logging.WARNING, pathname="p", lineno=1, msg="hello", args=None, exc_info=None
        )
        for k, v in extra.items():
            setattr(record, k, v)
        return json.loads(_JsonFormatter().format(record))

    def test_emits_the_standard_envelope(self):
        out = self._emit()
        assert out["message"] == "hello"
        assert out["level"] == "WARNING"
        assert out["logger"] == "t"
        assert "timestamp" in out

    def test_emits_an_extra_field_that_no_allowlist_knows_about(self):
        """The regression: these two keys were added at a call site and silently
        dropped here, so a truncated page logged no token counts."""
        out = self._emit(max_tokens=32768, output_tokens=32768)
        assert out["max_tokens"] == 32768
        assert out["output_tokens"] == 32768

    def test_still_emits_the_previously_allowlisted_fields(self):
        out = self._emit(doc_filename="a.pdf", page=13, page_count=200)
        assert out["doc_filename"] == "a.pdf"
        assert out["page"] == 13
        assert out["page_count"] == 200

    def test_does_not_leak_logrecord_internals(self):
        """Emitting everything must not mean emitting LogRecord's own attributes."""
        out = self._emit(doc_filename="a.pdf")
        for builtin in ("pathname", "lineno", "args", "levelno", "msg", "exc_info", "stack_info"):
            assert builtin not in out

    def test_omits_none_valued_extras(self):
        out = self._emit(output_tokens=None, page=3)
        assert "output_tokens" not in out
        assert out["page"] == 3


class TestBucketNamespaceAuthorization:
    """A caller-named bucket is read only when its own tag authorizes the job's
    namespace. Holding manageSource on a namespace is not evidence that the caller
    may read the bucket it names, so the bucket owner's tag is the authorization.
    """

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="other-bucket")
    @patch("coa_sources.documents.preprocessing.handler.get_bucket_tags", return_value={})
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_untagged_bucket_is_refused(self, mock_client, mock_tags, mock_parse, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        with pytest.raises(ValueError, match="does not authorize namespace"):
            handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    **_RUN,
                    "source_bucket_arn": "arn:aws:s3:::other-bucket",
                },
                None,
            )
        mock_list.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="other-bucket")
    @patch(
        "coa_sources.documents.preprocessing.handler.get_bucket_tags",
        return_value={bucket_namespace_tag_key(): "ns-other"},
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_bucket_tagged_for_another_namespace_is_refused(self, mock_client, mock_tags, mock_parse, mock_list):
        """The cross-namespace case: a bucket another namespace was granted."""
        from coa_sources.documents.preprocessing.handler import handler

        with pytest.raises(ValueError, match="does not authorize namespace"):
            handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    **_RUN,
                    "source_bucket_arn": "arn:aws:s3:::other-bucket",
                },
                None,
            )
        mock_list.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="shared-bucket")
    @patch(
        "coa_sources.documents.preprocessing.handler.get_bucket_tags",
        return_value={bucket_namespace_tag_key(): "ns-other ns1 ns-third"},
    )
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_bucket_shared_across_namespaces_is_allowed(self, mock_client, mock_tags, mock_parse, mock_list):
        """One bucket may serve several namespaces — that is why the tag is a list."""
        from coa_sources.documents.preprocessing.handler import handler

        handler(
            {
                "namespace_id": "ns1",
                "doc_source_id": "ds1",
                **_RUN,
                "source_bucket_arn": "arn:aws:s3:::shared-bucket",
            },
            None,
        )
        mock_list.assert_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.get_bucket_tags")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_upload_sources_are_not_tag_checked(self, mock_client, mock_tags, mock_list):
        """Upload sources read the platform's own bucket, which no customer tags."""
        from coa_sources.documents.preprocessing.handler import handler

        handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)
        mock_tags.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects", return_value=[])
    @patch("coa_sources.documents.preprocessing.handler.parse_bucket_from_arn", return_value="b")
    @patch("coa_sources.documents.preprocessing.handler.get_bucket_tags")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_a_tag_read_fault_is_not_swallowed(self, mock_client, mock_tags, mock_parse, mock_list):
        """An AccessDenied reading tags must not degrade into "unauthorized" silently."""
        from botocore.exceptions import ClientError
        from coa_sources.documents.preprocessing.handler import handler

        mock_tags.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetBucketTagging"
        )
        with pytest.raises(ClientError):
            handler(
                {
                    "namespace_id": "ns1",
                    "doc_source_id": "ds1",
                    **_RUN,
                    "source_bucket_arn": "arn:aws:s3:::b",
                },
                None,
            )
        mock_list.assert_not_called()


# ---------------------------------------------------------------------------
# The issues array must not exceed the SFN 256 KB payload limit
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestIssuesPayloadBounding:
    """A source full of unprocessable objects generates one issue per file. That
    list is unbounded and used to be returned whole, pushing the Lambda result
    past the Step Functions 256 KB limit and failing the whole execution. The
    result must stay bounded: a capped preview inline, a truncated flag, and an
    S3 pointer to the complete report."""

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_many_issues_are_bounded_and_full_report_persisted(self, mock_client, mock_list):
        import json as _json

        from coa_sources.documents.preprocessing.handler import _ISSUES_PREVIEW_MAX, handler

        # 500 unsupported objects with long keys — the raw issues list would be
        # hundreds of KB (each entry carries the full key + a verbose reason).
        long_key = "raw/" + "d" * 300
        mock_list.return_value = [{"Key": f"{long_key}/file_{i}.bin", "Size": 10} for i in range(500)]

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        # Bounded shape, no raw `issues` array.
        assert "issues" not in result
        assert len(result["issues_preview"]) == _ISSUES_PREVIEW_MAX
        assert result["issues_truncated"] is True
        assert result["issues_s3_key"].startswith("ns1/scan-results/ds1/")
        assert result["files_skipped"] == 500

        # The returned payload — what Step Functions size-checks — is well under 256 KB.
        assert len(_json.dumps(result).encode("utf-8")) < 256 * 1024

        # The complete 500-entry report was persisted to the platform bucket.
        put_calls = [c for c in mock_client.return_value.put_object.call_args_list]
        assert len(put_calls) == 1
        kwargs = put_calls[0].kwargs
        assert kwargs["Bucket"] == "test-bucket"
        assert kwargs["Key"] == result["issues_s3_key"]
        assert len(_json.loads(kwargs["Body"])) == 500

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_few_issues_stay_inline_with_no_s3_write(self, mock_client, mock_list):
        from coa_sources.documents.preprocessing.handler import handler

        mock_list.return_value = [{"Key": f"raw/file_{i}.bin", "Size": 10} for i in range(3)]

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        assert len(result["issues_preview"]) == 3
        assert result["issues_truncated"] is False
        assert result["issues_s3_key"] == ""
        mock_client.return_value.put_object.assert_not_called()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_s3_persist_failure_is_best_effort_job_still_succeeds(self, mock_client, mock_list):
        # Best-effort persistence: a put_object failure must NOT fail the job.
        # The payload stays bounded (preview only), truncated stays True, and the
        # s3 key is empty so consumers know the full report is unavailable.
        from botocore.exceptions import ClientError
        from coa_sources.documents.preprocessing.handler import _ISSUES_PREVIEW_MAX, handler

        mock_client.return_value.put_object.side_effect = ClientError(
            {"Error": {"Code": "AccessDenied", "Message": "denied"}}, "PutObject"
        )
        mock_list.return_value = [{"Key": f"raw/file_{i}.bin", "Size": 10} for i in range(60)]

        result = handler({"namespace_id": "ns1", "doc_source_id": "ds1", **_RUN}, None)

        # Job did not raise; bounded result returned with no usable S3 pointer.
        assert result["status"] == "SCAN_FAILED"  # all skipped → no success
        assert len(result["issues_preview"]) == _ISSUES_PREVIEW_MAX
        assert result["issues_truncated"] is True
        assert result["issues_s3_key"] == ""
        mock_client.return_value.put_object.assert_called_once()

    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_preview_is_byte_bounded_even_with_huge_reasons(self, mock_client):
        # Entry-count cap alone is not enough: an error entry's reason is
        # str(exc) (unbounded) and filename is the full S3 key. 20 entries with
        # multi-KB reasons would still cross 256 KB. The preview must cap both
        # fields; the full text stays in the S3 report.
        import json as _json

        from coa_sources.documents.preprocessing.handler import (
            _ISSUES_PREVIEW_MAX,
            _PREVIEW_FILENAME_MAX,
            _PREVIEW_REASON_MAX,
            _bounded_issues,
        )

        huge = "\u00e9" * 100_000  # 100 KB of non-ASCII (escapes to \uXXXX in JSON)
        issues = [{"filename": "raw/" + "k" * 2000 + f"_{i}.bin", "type": "error", "reason": huge} for i in range(25)]

        result = _bounded_issues(issues, namespace_id="ns1", doc_source_id="ds1")

        assert len(result["issues_preview"]) == _ISSUES_PREVIEW_MAX
        for entry in result["issues_preview"]:
            assert len(entry["filename"]) <= _PREVIEW_FILENAME_MAX
            assert len(entry["reason"]) <= _PREVIEW_REASON_MAX
        # The state payload (preview + flags) is provably under the SFN limit.
        assert len(_json.dumps(result).encode("utf-8")) < 256 * 1024
        # The full untruncated report still went to S3 with all 25 entries.
        body = mock_client.return_value.put_object.call_args.kwargs["Body"]
        full = _json.loads(body)
        assert len(full) == 25
        assert len(full[0]["reason"]) == 100_000


# ---------------------------------------------------------------------------
# Per-file logs carry run identity
# ---------------------------------------------------------------------------


@pytest.mark.unit
class TestPerFileLogsCarryRunIdentity:
    @patch.dict(os.environ, _ENV)
    @patch("coa_sources.documents.preprocessing.handler.upload_metadata")
    @patch("coa_sources.documents.preprocessing.handler.upload_file")
    @patch("coa_sources.documents.preprocessing.handler.read_file_bytes", return_value=b"ok")
    @patch("coa_sources.documents.preprocessing.handler.list_objects")
    @patch("coa_sources.documents.preprocessing.handler.get_s3_client")
    def test_every_per_file_line_names_the_run(self, _client, mock_list, _read, _upload, _meta, caplog):
        import logging

        from coa_sources.documents.preprocessing.handler import _JsonFormatter, handler

        mock_list.return_value = [{"Key": "ns1/raw/a.txt", "Size": 2}, {"Key": "ns1/raw/b.unsupported", "Size": 2}]
        caplog.set_level(logging.INFO)

        handler(
            {"namespace_id": "ns1", "doc_source_id": "ds1", "run_id": _RUN_ID, "ingestion_generation": 3},
            None,
        )

        per_file = [r for r in caplog.records if getattr(r, "doc_filename", None)]
        assert {r.getMessage() for r in per_file} >= {
            "Read file",
            "File processed successfully",
            "Unsupported extension, skipping",
        }
        for record in per_file:
            assert (record.run_id, record.generation) == (_RUN_ID, 3)
            # The JSON formatter emits both keys.
            line = _JsonFormatter().format(record)
            assert f'"run_id": "{_RUN_ID}"' in line
            assert '"generation": 3' in line
