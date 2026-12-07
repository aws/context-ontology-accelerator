# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Deletion Pipeline Stage 1: cleanup_handler.py."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

pytestmark = pytest.mark.unit


_NAMESPACE_ID = "550e8400-e29b-41d4-a716-446655440000"
_DOC_SOURCE_ID = "01AAAAAAAAAAAAAAAAAAAAAA01"
_BUCKET = "test-bucket"
_TENANT_ID = "550e8400e29b41d4a71644665"

_BASE_EVENT = {
    "namespace_id": _NAMESPACE_ID,
    "doc_source_id": _DOC_SOURCE_ID,
    "tenant_id": _TENANT_ID,
    "bucket_name": _BUCKET,
    "source_type": "upload",
    "s3_prefixes": [f"{_NAMESPACE_ID}/raw/upload-id/"],
}


def _make_page(*keys: str, delete_markers: tuple[str, ...] = ()) -> dict:
    """A ListObjectVersions page: one version per key, plus any delete markers."""
    return {
        "Versions": [{"Key": k, "VersionId": "v1"} for k in keys],
        "DeleteMarkers": [{"Key": k, "VersionId": "dm1"} for k in delete_markers],
    }


def _mock_s3(pages_by_prefix: dict[str, list[dict]]):
    """Build a mock S3 client where list_object_versions returns given pages per prefix."""
    s3 = MagicMock()
    paginator = MagicMock()

    def paginate_side_effect(Bucket, Prefix):
        return iter(pages_by_prefix.get(Prefix, [{}]))

    paginator.paginate.side_effect = paginate_side_effect
    s3.get_paginator.return_value = paginator
    s3.delete_objects.return_value = {"Deleted": [], "Errors": []}
    return s3


class TestDeleteS3Prefix:
    def test_deletes_all_object_versions_in_prefix(self):
        from coa_sources.documents.deletion import cleanup_handler

        s3 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [_make_page("a/1.txt", "a/2.txt")]
        s3.get_paginator.return_value = paginator
        s3.delete_objects.return_value = {
            "Deleted": [{"Key": "a/1.txt", "VersionId": "v1"}, {"Key": "a/2.txt", "VersionId": "v1"}],
            "Errors": [],
        }

        with patch.object(cleanup_handler, "_s3", s3):
            count = cleanup_handler._delete_s3_prefix(_BUCKET, "a/")

        assert count == 2
        s3.get_paginator.assert_called_once_with("list_object_versions")
        s3.delete_objects.assert_called_once_with(
            Bucket=_BUCKET,
            Delete={"Objects": [{"Key": "a/1.txt", "VersionId": "v1"}, {"Key": "a/2.txt", "VersionId": "v1"}]},
        )

    def test_deletes_delete_markers_too(self):
        """A prefix left with only a delete marker still has it removed."""
        from coa_sources.documents.deletion import cleanup_handler

        s3 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [_make_page(delete_markers=("a/1.txt",))]
        s3.get_paginator.return_value = paginator
        s3.delete_objects.return_value = {
            "Deleted": [{"Key": "a/1.txt", "VersionId": "dm1"}],
            "Errors": [],
        }

        with patch.object(cleanup_handler, "_s3", s3):
            count = cleanup_handler._delete_s3_prefix(_BUCKET, "a/")

        assert count == 1
        s3.delete_objects.assert_called_once_with(
            Bucket=_BUCKET,
            Delete={"Objects": [{"Key": "a/1.txt", "VersionId": "dm1"}]},
        )

    def test_empty_prefix_returns_zero(self):
        from coa_sources.documents.deletion import cleanup_handler

        s3 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [{}]  # no Versions/DeleteMarkers keys
        s3.get_paginator.return_value = paginator

        with patch.object(cleanup_handler, "_s3", s3):
            count = cleanup_handler._delete_s3_prefix(_BUCKET, "empty/")

        assert count == 0
        s3.delete_objects.assert_not_called()

    def test_paginated_deletion(self):
        from coa_sources.documents.deletion import cleanup_handler

        s3 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [
            _make_page("a/1.txt", "a/2.txt"),
            _make_page("a/3.txt"),
        ]
        s3.get_paginator.return_value = paginator
        s3.delete_objects.side_effect = [
            {"Deleted": [{"Key": "a/1.txt", "VersionId": "v1"}, {"Key": "a/2.txt", "VersionId": "v1"}], "Errors": []},
            {"Deleted": [{"Key": "a/3.txt", "VersionId": "v1"}], "Errors": []},
        ]

        with patch.object(cleanup_handler, "_s3", s3):
            count = cleanup_handler._delete_s3_prefix(_BUCKET, "a/")

        assert count == 3
        assert s3.delete_objects.call_count == 2

    def test_partial_delete_failure_raises(self):
        """delete_objects returning Errors → RuntimeError raised."""
        from coa_sources.documents.deletion import cleanup_handler

        s3 = MagicMock()
        paginator = MagicMock()
        paginator.paginate.return_value = [_make_page("a/1.txt")]
        s3.get_paginator.return_value = paginator
        s3.delete_objects.return_value = {
            "Deleted": [],
            "Errors": [{"Key": "a/1.txt", "Code": "AccessDenied", "Message": "denied"}],
        }

        with patch.object(cleanup_handler, "_s3", s3), pytest.raises(RuntimeError, match="partial failure"):
            cleanup_handler._delete_s3_prefix(_BUCKET, "a/")


class TestHandlerUploadType:
    def test_upload_deletes_raw_and_staging(self):
        from coa_sources.documents.deletion import cleanup_handler

        raw_prefix = f"{_NAMESPACE_ID}/raw/upload-id/"
        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"

        s3 = _mock_s3(
            {
                raw_prefix: [_make_page(f"{raw_prefix}doc.pdf")],
                staging_prefix: [_make_page(f"{staging_prefix}doc.md")],
            }
        )
        s3.delete_objects.side_effect = [
            {"Deleted": [{"Key": f"{raw_prefix}doc.pdf", "VersionId": "v1"}], "Errors": []},
            {"Deleted": [{"Key": f"{staging_prefix}doc.md", "VersionId": "v1"}], "Errors": []},
        ]

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler({**_BASE_EVENT, "s3_prefixes": [raw_prefix]}, None)

        assert result["raw_objects_deleted"] == 1
        assert result["staging_objects_deleted"] == 1
        assert result["namespace_id"] == _NAMESPACE_ID
        assert result["doc_source_id"] == _DOC_SOURCE_ID
        assert result["tenant_id"] == _TENANT_ID

    def test_upload_empty_s3_prefixes_only_deletes_staging(self):
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3({staging_prefix: [_make_page(f"{staging_prefix}doc.md")]})
        s3.delete_objects.return_value = {
            "Deleted": [{"Key": f"{staging_prefix}doc.md", "VersionId": "v1"}],
            "Errors": [],
        }

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler({**_BASE_EVENT, "s3_prefixes": []}, None)

        assert result["raw_objects_deleted"] == 0
        assert result["staging_objects_deleted"] == 1

    def test_source_delete_removes_every_run_staging_and_legacy_keys(self):
        """Per-run staging sits under the source prefix the delete removes.

        Two runs' prefixes and a flat key written before run identity are all
        listed under ``<ns>/staging/<ds>/``; the listing is never scoped to one run.
        """
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        keys = [
            f"{staging_prefix}4a7c45c7-a837-4d4d-85c9-e2edc4c52f03/reports/a.txt",
            f"{staging_prefix}9d1e0c2a-6b1f-4c1e-9a55-2f7d3c0b8e41/reports/a.txt",
            f"{staging_prefix}reports/a.txt",
        ]
        s3 = _mock_s3({staging_prefix: [_make_page(*keys)]})
        s3.delete_objects.return_value = {"Deleted": [{"Key": k} for k in keys], "Errors": []}

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler(
                {**_BASE_EVENT, "s3_prefixes": [], "deletion_run_id": "1b4e28ba-2fa1-4d3b-a3f5-ef19b5a7633b"},
                None,
            )

        listed = [c.kwargs["Prefix"] for c in s3.get_paginator.return_value.paginate.call_args_list]
        assert staging_prefix in listed
        deleted = s3.delete_objects.call_args_list[0].kwargs["Delete"]["Objects"]
        assert sorted(o["Key"] for o in deleted) == sorted(keys)
        assert result["staging_objects_deleted"] == 3

    def test_upload_prefix_wrong_namespace_raises(self):
        """Prefix not scoped to namespace_id → ValueError."""
        from coa_sources.documents.deletion import cleanup_handler

        s3 = _mock_s3({})
        with patch.object(cleanup_handler, "_s3", s3), pytest.raises(ValueError, match="not scoped to namespace"):
            cleanup_handler.handler(
                {**_BASE_EVENT, "s3_prefixes": ["other-namespace/raw/upload/"]},
                None,
            )

    def test_upload_multiple_prefixes_all_validated(self):
        """All prefixes must be namespace-scoped; first bad one raises."""
        from coa_sources.documents.deletion import cleanup_handler

        good = f"{_NAMESPACE_ID}/raw/upload-a/"
        bad = "other-ns/raw/upload-b/"
        s3 = _mock_s3({good: [{}]})
        s3.delete_objects.return_value = {"Deleted": [], "Errors": []}

        with patch.object(cleanup_handler, "_s3", s3), pytest.raises(ValueError, match="not scoped to namespace"):
            cleanup_handler.handler(
                {**_BASE_EVENT, "s3_prefixes": [good, bad]},
                None,
            )


class TestHandlerS3Type:
    def test_s3_type_only_deletes_staging(self):
        """For s3 source type, raw files are in customer bucket — skip them."""
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3({staging_prefix: [_make_page(f"{staging_prefix}doc.md")]})
        s3.delete_objects.return_value = {
            "Deleted": [{"Key": f"{staging_prefix}doc.md", "VersionId": "v1"}],
            "Errors": [],
        }

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler(
                {
                    **_BASE_EVENT,
                    "source_type": "s3",
                    "s3_prefixes": ["customer-bucket/some/prefix/"],
                },
                None,
            )

        assert result["raw_objects_deleted"] == 0
        assert result["staging_objects_deleted"] == 1

    def test_s3_type_skips_prefix_validation(self):
        """s3 type never iterates s3_prefixes, so no namespace check runs."""
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3({staging_prefix: [{}]})

        with patch.object(cleanup_handler, "_s3", s3):
            # Would raise ValueError if prefix validation ran for s3 type
            result = cleanup_handler.handler(
                {
                    **_BASE_EVENT,
                    "source_type": "s3",
                    "s3_prefixes": ["completely-different-namespace/raw/"],
                },
                None,
            )

        assert result["raw_objects_deleted"] == 0


class TestHandlerReturnValue:
    def test_return_value_has_all_required_keys(self):
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3({staging_prefix: [{}]})

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler({**_BASE_EVENT, "s3_prefixes": []}, None)

        assert set(result.keys()) == {
            "namespace_id",
            "doc_source_id",
            "tenant_id",
            "raw_objects_deleted",
            "staging_objects_deleted",
            "scan_results_objects_deleted",
            "batch_inference_objects_deleted",
        }


class TestScanResultsCleanup:
    def test_deletes_scan_results_reports(self):
        """The preprocessing diagnostics reports under {ns}/scan-results/{ds}/ must be
        deleted with the source: they carry the customer's full object keys."""
        from coa_sources.documents.deletion import cleanup_handler

        staging_prefix = f"{_NAMESPACE_ID}/staging/{_DOC_SOURCE_ID}/"
        scan_results_prefix = f"{_NAMESPACE_ID}/scan-results/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3(
            {
                staging_prefix: [_make_page(f"{staging_prefix}doc.md")],
                scan_results_prefix: [_make_page(f"{scan_results_prefix}1-issues.json")],
            }
        )
        s3.delete_objects.side_effect = [
            {"Deleted": [{"Key": f"{staging_prefix}doc.md", "VersionId": "v1"}], "Errors": []},
            {"Deleted": [{"Key": f"{scan_results_prefix}1-issues.json", "VersionId": "v1"}], "Errors": []},
        ]

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler({**_BASE_EVENT, "source_type": "s3", "s3_prefixes": []}, None)

        assert result["scan_results_objects_deleted"] == 1


class TestBatchInferenceCleanup:
    def test_deletes_batch_inference_objects(self):
        """Bedrock batch-inference input/output under {ns}/batch-inference/{ds}/
        are copies of the customer's extracted text and must be deleted with the
        source (DeleteSource "all associated data" contract)."""
        from coa_sources.documents.deletion import cleanup_handler

        batch_prefix = f"{_NAMESPACE_ID}/batch-inference/{_DOC_SOURCE_ID}/"
        s3 = _mock_s3(
            {
                batch_prefix: [_make_page(f"{batch_prefix}input/records.jsonl", f"{batch_prefix}output/out.jsonl.out")],
            }
        )
        s3.delete_objects.return_value = {
            "Deleted": [
                {"Key": f"{batch_prefix}input/records.jsonl", "VersionId": "v1"},
                {"Key": f"{batch_prefix}output/out.jsonl.out", "VersionId": "v1"},
            ],
            "Errors": [],
        }

        with patch.object(cleanup_handler, "_s3", s3):
            result = cleanup_handler.handler({**_BASE_EVENT, "source_type": "s3", "s3_prefixes": []}, None)

        assert result["batch_inference_objects_deleted"] == 2

    def test_only_this_sources_batch_prefix_is_targeted(self):
        """Deletion is scoped to {ns}/batch-inference/{this doc source}/ — a
        neighbouring source's batch objects under a different docSourceId are
        never listed or deleted."""
        from coa_sources.documents.deletion import cleanup_handler

        this_prefix = f"{_NAMESPACE_ID}/batch-inference/{_DOC_SOURCE_ID}/"
        other_doc_source = "01BBBBBBBBBBBBBBBBBBBBBB02"
        other_prefix = f"{_NAMESPACE_ID}/batch-inference/{other_doc_source}/"
        s3 = _mock_s3(
            {
                this_prefix: [_make_page(f"{this_prefix}input/records.jsonl")],
                other_prefix: [_make_page(f"{other_prefix}input/records.jsonl")],
            }
        )

        with patch.object(cleanup_handler, "_s3", s3):
            cleanup_handler.handler({**_BASE_EVENT, "source_type": "s3", "s3_prefixes": []}, None)

        # Every prefix listed is scoped to this doc source; the neighbour's is never touched.
        listed_prefixes = {call.kwargs["Prefix"] for call in s3.get_paginator.return_value.paginate.call_args_list}
        assert this_prefix in listed_prefixes
        assert other_prefix not in listed_prefixes
