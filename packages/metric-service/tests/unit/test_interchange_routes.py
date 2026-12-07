# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The Ossie 0.2 and COA-native interchange routes, one file per type.

GET  .../export-metrics?documentFormat=ossie        the SQL definitions as an Ossie 0.2 document; graph objects are
`graph_source` losses
GET  .../export-metrics?documentFormat=coa-native   the graph definitions as a COA-native document
POST .../import-metrics, body documentFormat=ossie        an Ossie 0.2 document, all or nothing
POST .../import-metrics, body documentFormat=coa-native   a COA-native document, all or nothing

ExportOsi and ImportOsi (OSI 1.0) are unchanged. The routes run the existing codecs (``coa_metrics.ossie``,
``coa_metrics.coa_native``) over the governed store EvaluateMetrics reads.
"""

from __future__ import annotations

import copy
import json
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_control_plane_server.models.coa_native_import_report import (  # type: ignore[import-untyped]
    CoaNativeImportReport,
)
from coa_control_plane_server.models.export_metrics_response_content import (  # type: ignore[import-untyped]
    ExportMetricsResponseContent,
)
from coa_control_plane_server.models.import_metrics_request_content import (  # type: ignore[import-untyped]
    ImportMetricsRequestContent,
)
from coa_control_plane_server.models.ossie_import_report import (  # type: ignore[import-untyped]
    OssieImportReport,
)
from coa_metrics import coa_native, governed_sides, metric_grant, ossie
from coa_metrics.api import export_osi, interchange
from coa_metrics.api.import_s3_key import IMPORT_S3_KEY_SCOPE_ERROR, upload_key

from .governed_fixtures import (
    EXPORT_NATIVE,
    FIXTURES,
    SQL_DOCUMENTS,
    _graph_only,
    _mixed,
    _send,
)
from .test_governed_store import neptune  # noqa: F401  (the local SPARQL engine fixture)

pytestmark = [pytest.mark.unit, pytest.mark.usefixtures("neptune")]

EXPORT_OSSIE = "/namespaces/{namespaceId}/export-metrics?documentFormat=ossie"
IMPORT_OSSIE = "/namespaces/{namespaceId}/import-metrics?documentFormat=ossie"
UPLOAD_1 = upload_key("N3", "demo-admin", "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11", "tv.yaml")
UPLOAD_2 = upload_key("N3", "demo-admin", "1c7b5baf-3f1f-4b6a-8e8d-3c2f5f1e8b22", "tv.yaml")
IMPORT_NATIVE = "/namespaces/{namespaceId}/import-metrics?documentFormat=coa-native"


def _catalog_view(namespace: str) -> Any:
    status, body = _send("GET", "/namespaces/{namespaceId}/evaluate-metrics/catalog", namespace)
    assert status == 200, body
    return {
        "segments": sorted(json.dumps({k: v for k, v in s.items() if k != "segmentId"}, sort_keys=True)
                           for s in body["segments"]),
        "metrics": sorted(json.dumps({k: v for k, v in m.items() if k != "metricId"}, sort_keys=True)
                          for m in body["metrics"]),
        "entities": sorted(e["name"] for e in body["entities"]),
    }  # fmt: skip


def test_a_mixed_namespace_exports_its_sql_definitions_as_valid_ossie() -> None:
    _mixed()
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert status == 200, body
    ExportMetricsResponseContent.model_validate({"documentFormat": "ossie", **(body)})
    doc = ossie.load(body["content"])
    ossie.validate(doc)
    assert doc["version"] == ossie.VERSION
    assert [m["name"] for m in doc["metrics"]] == ["revenue"]
    assert [d["name"] for d in doc["datasets"]] == ["orders"]
    assert "affinity" not in body["content"]  # no graph object, not even in the COA extension


def test_each_graph_object_is_a_graph_source_loss_of_the_ossie_export() -> None:
    _mixed()
    _, body = _send("GET", EXPORT_OSSIE, "N1")
    graph_losses = {loss["object"] for loss in body["losses"] if loss["reason"] == "graph_source"}
    assert "dataset:households" in graph_losses
    assert {f"segment:{name}" for name in ("appAffinity", "brandAffinity")} <= graph_losses, graph_losses


def test_a_mixed_namespace_exports_its_graph_definitions_as_coa_native() -> None:
    _mixed()
    status, body = _send("GET", EXPORT_NATIVE, "N1")
    assert status == 200, body
    ExportMetricsResponseContent.model_validate({"documentFormat": "coa-native", **(body)})
    doc = json.loads(body["content"])
    assert (doc["format"], doc["schema"], doc["formatVersion"]) == (coa_native.FORMAT, coa_native.SCHEMA_ID, 1)
    exported = sorted((d["kind"], d["key"]) for d in doc["documents"])
    assert ("dataset", "orders") not in exported and "revenue" not in body["content"]
    assert sorted(k for k, _ in exported if k == "segment") == ["segment"] * 4


def test_a_graph_only_namespace_refuses_ossie_and_names_the_coa_native_export() -> None:
    _graph_only()
    status, body = _send("GET", EXPORT_OSSIE, "N1")
    assert (status, body["code"]) == (400, "graph_only_namespace"), body
    assert coa_native.FORMAT in body["message"]
    assert _send("GET", EXPORT_NATIVE, "N1")[0] == 200


def test_an_unknown_namespace_is_a_404_on_every_interchange_route() -> None:
    assert _send("GET", EXPORT_OSSIE, "N2")[0] == 404
    assert _send("GET", EXPORT_NATIVE, "N2")[0] == 404
    assert _send("POST", IMPORT_OSSIE, "N2", {"content": "{}"})[0] == 404
    assert _send("POST", IMPORT_NATIVE, "N2", {"content": "{}"})[0] == 404


def test_both_files_round_trip_a_mixed_namespace_into_an_empty_one() -> None:
    _mixed("N1")
    ossie_text = _send("GET", EXPORT_OSSIE, "N1")[1]["content"]
    native_text = _send("GET", EXPORT_NATIVE, "N1")[1]["content"]
    status, report = _send("POST", IMPORT_NATIVE, "N3", {"content": native_text})
    assert status == 200, report
    CoaNativeImportReport.model_validate(report)
    status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": ossie_text})
    assert status == 200, report
    OssieImportReport.model_validate(report)
    assert _catalog_view("N3") == _catalog_view("N1")
    assert _send("GET", EXPORT_NATIVE, "N3")[1]["content"] == native_text.replace('"N1"', '"N3"')


def test_report_formatting_failure_rolls_back_ossie_before_commit() -> None:
    _mixed("N1")
    ossie_text = _send("GET", EXPORT_OSSIE, "N1")[1]["content"]
    with patch.object(interchange, "_ossie_report", side_effect=KeyError("vendor_name")):
        status, report = _send("POST", IMPORT_OSSIE, "N3", {"content": ossie_text})
    assert status == 503 and "retry" in report["message"]
    assert _catalog_view("N3")["metrics"] == []


def test_each_import_refuses_the_other_format_and_writes_nothing() -> None:
    _mixed("N1")
    ossie_text = _send("GET", EXPORT_OSSIE, "N1")[1]["content"]
    native_text = _send("GET", EXPORT_NATIVE, "N1")[1]["content"]
    status, body = _send("POST", IMPORT_OSSIE, "N3", {"content": native_text})
    assert (status, body["code"]) == (400, "unsupported_version"), body
    status, body = _send("POST", IMPORT_NATIVE, "N3", {"content": ossie_text})
    assert (status, body["code"]) == (400, "unsupported_version"), body
    assert _catalog_view("N3") == {"segments": [], "metrics": [], "entities": []}


def test_a_coa_native_import_needs_its_sources_registered() -> None:
    _graph_only("N1")
    doc = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
    for item in doc["documents"]:
        if item["kind"] == "dataset":
            item["document"]["source"]["dataSourceId"] = "nope"
    status, body = _send("POST", IMPORT_NATIVE, "N3", {"content": json.dumps(doc)})
    assert status == 404 and "nope" in body["message"], body
    assert _catalog_view("N3")["segments"] == []


def test_a_foreign_ossie_dataset_imports_against_the_named_source() -> None:
    _mixed("N1")
    doc = ossie.load(_send("GET", EXPORT_OSSIE, "N1")[1]["content"])
    foreign = copy.deepcopy(doc)
    foreign.pop("custom_extensions", None)
    foreign.pop("metrics", None)
    for d in foreign["datasets"]:
        d.pop("custom_extensions", None)
        for f in d.get("fields", []):
            f.pop("custom_extensions", None)
    text = ossie.dump(foreign)
    status, body = _send("POST", IMPORT_OSSIE, "N3", {"content": text})
    assert (status, body["code"]) == (400, "schema_validation"), body  # a foreign dataset needs a target source
    status, body = _send("POST", IMPORT_OSSIE, "N3", {"content": text, "dataSourceId": "orders_db"})
    assert status == 200, body
    assert any(c["reason"] == "foreign_defaults" for c in body["conversions"]), body


@pytest.mark.parametrize("route", [IMPORT_OSSIE, IMPORT_NATIVE])
@pytest.mark.parametrize(
    "body", [None, [], {}, {"content": 7}, {"content": "{}", "dataSourceId": 7}, {"s3Key": 7}, {"s3Key": ""}]
)
def test_a_malformed_import_body_is_a_400(route: str, body: object) -> None:
    assert _send("POST", route, "N1", body)[0] == 400


def test_the_import_calls_are_the_smithy_shapes() -> None:
    ImportMetricsRequestContent.model_validate(
        {"documentFormat": "ossie", **({"content": "{}", "dataSourceId": "orders_db"})}
    )
    ImportMetricsRequestContent.model_validate({"documentFormat": "ossie", **({"content": "{}"})})
    ImportMetricsRequestContent.model_validate({"documentFormat": "coa-native", **({"content": "{}"})})


def test_an_import_reads_an_uploaded_file_by_its_s3_key() -> None:
    """The console uploads through GetOsiUploadUrl, since the API's WAF refuses request bodies over 8 KB."""
    _mixed("N1")
    native_text = _send("GET", EXPORT_NATIVE, "N1")[1]["content"]
    ossie_text = _send("GET", EXPORT_OSSIE, "N1")[1]["content"]
    uploads = {UPLOAD_1: native_text, UPLOAD_2: ossie_text}
    with patch.object(interchange, "_read_from_s3", side_effect=uploads.__getitem__):
        assert _send("POST", IMPORT_NATIVE, "N3", {"s3Key": UPLOAD_1})[0] == 200
        assert _send("POST", IMPORT_OSSIE, "N3", {"s3Key": UPLOAD_2})[0] == 200
    assert _catalog_view("N3") == _catalog_view("N1")


@pytest.mark.parametrize("route", [IMPORT_OSSIE, IMPORT_NATIVE])
def test_an_s3_key_outside_the_namespace_import_prefix_is_refused(route: str) -> None:
    with patch.object(interchange, "_read_from_s3") as read:
        status, body = _send("POST", route, "N3", {"s3Key": "N1/imports/u1/tv.yaml"})
    assert (status, body["message"]) == (400, IMPORT_S3_KEY_SCOPE_ERROR)
    read.assert_not_called()


@pytest.mark.parametrize("route", [IMPORT_OSSIE, IMPORT_NATIVE])
def test_content_and_s3_key_are_mutually_exclusive(route: str) -> None:
    status, body = _send("POST", route, "N3", {"content": "{}", "s3Key": "N3/imports/u1/tv.yaml"})
    assert (status, body["message"]) == (400, "supply exactly one of content, s3Key or governed documents")


@pytest.mark.parametrize("route", [IMPORT_OSSIE, IMPORT_NATIVE])
def test_a_missing_upload_is_a_404(route: str) -> None:
    missing = ClientError({"Error": {"Code": "NoSuchKey", "Message": "gone"}}, "GetObject")
    with patch.object(interchange, "_read_from_s3", side_effect=missing):
        status, _ = _send("POST", route, "N3", {"s3Key": UPLOAD_1})
    assert status == 404


@pytest.mark.parametrize("route", [IMPORT_OSSIE, IMPORT_NATIVE])
def test_an_upload_s3_cannot_reach_is_a_503(route: str) -> None:
    unreachable = EndpointConnectionError(endpoint_url="https://s3.us-west-2.amazonaws.com")
    with patch.object(interchange, "_read_from_s3", side_effect=unreachable):
        status, body = _send("POST", route, "N3", {"s3Key": UPLOAD_1})
    assert (status, body["message"]) == (503, "the upload could not be read; retry later")


def test_the_s3_key_import_calls_are_the_smithy_shapes() -> None:
    ImportMetricsRequestContent.model_validate(
        {"documentFormat": "ossie", **({"s3Key": "N3/imports/u1/tv.yaml", "dataSourceId": "orders_db"})}
    )
    ImportMetricsRequestContent.model_validate({"documentFormat": "coa-native", **({"s3Key": "N3/imports/u1/tv.yaml"})})


class _Bucket:
    """Stands in for the OSI bucket's S3 client: keeps what is put and presigns a fake GET URL."""

    def __init__(self, fail: bool = False) -> None:
        self.objects: dict[str, bytes] = {}
        self.fail = fail

    def put_object(self, Bucket: str, Key: str, Body: bytes, ContentType: str) -> None:  # noqa: N803
        if self.fail:
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "PutObject")
        self.objects[Key] = Body

    def generate_presigned_url(self, operation: str, Params: dict[str, str], ExpiresIn: int) -> str:  # noqa: N803
        return f"https://osi-bucket.example.test/{Params['Key']}?expires={ExpiresIn}"


def _export_to_bucket(route: str, bucket: _Bucket) -> tuple[int, Any]:
    with (
        patch.object(export_osi, "_get_s3_client", return_value=bucket),
        patch.dict("os.environ", {"OSI_BUCKET_NAME": "osi-bucket"}),
    ):
        return _send("GET", route, "N1", query={"format": "s3"})


@pytest.mark.parametrize(("route", "suffix"), [(EXPORT_OSSIE, ".ossie.json"), (EXPORT_NATIVE, ".coa-native.json")])
def test_an_export_can_be_written_to_s3_like_export_osi(route: str, suffix: str) -> None:
    """F2R-1: a namespace over the Lambda response limit exports through the OSI bucket, as ExportOsi does."""
    _mixed()
    inline = _send("GET", route, "N1")[1]
    bucket = _Bucket()
    status, body = _export_to_bucket(route, bucket)
    assert status == 200, body
    (key,) = bucket.objects
    assert key.startswith("N1/exports/") and key.endswith(f"/N1{suffix}")
    assert bucket.objects[key].decode("utf-8") == inline["content"]
    assert body["downloadUrl"].startswith(f"https://osi-bucket.example.test/{key}") and body["expiresIn"] > 0
    assert "content" not in body
    ExportMetricsResponseContent.model_validate(
        {"documentFormat": "ossie" if route == EXPORT_OSSIE else "coa-native", **body}
    )


def test_an_ossie_export_to_s3_keeps_its_loss_report() -> None:
    _mixed()
    status, body = _export_to_bucket(EXPORT_OSSIE, _Bucket())
    assert status == 200 and "downloadUrl" in body, body
    assert any(loss["reason"] == "graph_source" for loss in body["losses"]), body


@pytest.mark.parametrize("route", [EXPORT_OSSIE, EXPORT_NATIVE])
def test_an_export_that_cannot_be_written_to_s3_is_a_500(route: str) -> None:
    _mixed()
    status, body = _export_to_bucket(route, _Bucket(fail=True))
    assert (status, body["message"]) == (500, "Failed to write export to S3")


@pytest.mark.parametrize("route", [EXPORT_OSSIE, EXPORT_NATIVE])
def test_an_unknown_export_format_is_a_400(route: str) -> None:
    _mixed()
    status, _ = _send("GET", route, "N1", query={"format": "zip"})
    assert status == 400


@pytest.mark.parametrize("route", [EXPORT_OSSIE, EXPORT_NATIVE])
def test_format_inline_is_the_default(route: str) -> None:
    _mixed()
    assert _send("GET", route, "N1", query={"format": "inline"}) == _send("GET", route, "N1")


NATIVE_UNSET_GOLDEN = FIXTURES / "coa_native_export_unset.json"
_HEAD = ("format", "schema", "formatVersion", "name")


def _one(full: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    """The one-object file ``full``'s export implies for ``document``: the head, the document, the sources it names."""
    referenced = governed_sides.document_source_id(document["kind"], document["document"])
    sources = [s for s in full.get("sources", []) if s.get("dataSourceId") == referenced]
    return {
        **{k: full[k] for k in _HEAD},
        "documents": [document],
        "loss": [],
        **({"sources": sources} if sources else {}),
    }


class TestOneObjectAndYaml:
    """native ExportMetrics's optional ``kind`` and ``key`` (one object) and ``as`` (json or yaml) query parameters."""

    def test_unset_the_answer_is_byte_identical_to_before(self) -> None:
        _mixed()
        status, body = _send("GET", EXPORT_NATIVE, "N1")
        before = json.loads(NATIVE_UNSET_GOLDEN.read_text(encoding="utf-8"))
        assert status == 200 and {k: body[k] for k in before} == before  # as before, plus losses and withheld
        assert set(body) - set(before) == {"losses", "withheld"}

    @pytest.mark.parametrize("kind", ["segment", "entity", "dataset"])
    def test_a_kind_and_key_limit_the_file_to_that_object(self, kind: str) -> None:
        _mixed()
        full = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
        document = next(d for d in full["documents"] if d["kind"] == kind)
        status, body = _send("GET", EXPORT_NATIVE, "N1", query={"kind": kind, "key": document["key"]})
        assert status == 200, body
        assert json.loads(body["content"]) == _one(full, document)

    def test_a_hidden_object_answers_exactly_as_a_missing_one(self) -> None:
        _mixed()
        full = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
        segment = next(d for d in full["documents"] if d["kind"] == "segment")
        query = {"kind": "segment", "key": segment["key"]}
        nothing = metric_grant.MetricGrant("Export", "N1", frozenset({"no_such_metric"}), True)
        with patch.object(metric_grant, "for_caller", return_value=nothing):
            hidden = _send("GET", EXPORT_NATIVE, "N1", query=query)
        missing = _send("GET", EXPORT_NATIVE, "N1", query={**query, "key": segment["key"] + "x"})
        assert hidden[0] == 404 and hidden[1] == missing[1]

    def test_yaml_is_the_same_document_and_imports(self) -> None:
        _mixed()
        as_json = _send("GET", EXPORT_NATIVE, "N1")[1]
        status, as_yaml = _send("GET", EXPORT_NATIVE, "N1", query={"as": "yaml"})
        assert status == 200
        assert yaml.safe_load(as_yaml["content"]) == json.loads(as_json["content"])
        assert not as_yaml["content"].lstrip().startswith("{")
        status, report = _send("POST", IMPORT_NATIVE, "N3", {"content": as_yaml["content"]})
        assert status == 200, report

    @pytest.mark.parametrize(
        "query",
        [
            {"as": "xml"},
            {"kind": "table", "key": "k"},
            {"kind": "segment"},
            {"key": "k"},
            {"kind": "segment", "key": ""},
        ],
    )
    def test_an_unknown_value_or_half_a_selector_is_400(self, query: dict[str, str]) -> None:
        _mixed()
        assert _send("GET", EXPORT_NATIVE, "N1", query=query)[0] == 400

    def test_a_yaml_file_delivered_by_s3_is_named_yaml(self) -> None:
        _mixed()
        with patch.object(export_osi, "_write_to_s3", return_value={"downloadUrl": "u", "expiresIn": 1}) as write:
            status, _ = _send("GET", EXPORT_NATIVE, "N1", query={"as": "yaml", "format": "s3"})
        assert status == 200
        kwargs = write.call_args.kwargs
        assert (kwargs["filename"], kwargs["content_type"]) == ("N1.coa-native.yaml", "application/yaml")


def _native_with_sql(namespace: str = "N1") -> dict[str, Any]:
    """The graph demo's COA-native export with the SQL workspace's documents (and their source) added to it."""
    _graph_only(namespace)
    doc = json.loads(_send("GET", EXPORT_NATIVE, namespace)[1]["content"])
    doc["documents"] += copy.deepcopy(SQL_DOCUMENTS)
    doc["sources"] = [
        *doc.get("sources", []),
        {"dataSourceId": "orders_db", "name": "orders_db", "sourceSubType": "GLUE_DATABASE"},
    ]
    return doc


class TestSqlInCoaNative:
    """A COA-native file holding SQL records refuses the entire atomic import."""

    def test_sql_records_refuse_without_writing_any_graph_or_sql_object(self) -> None:
        status, report = _send("POST", IMPORT_NATIVE, "N3", {"content": json.dumps(_native_with_sql())})
        assert status == 400 and report["code"] == "sql_in_coa_native", report
        assert "documentFormat=ossie" in report["message"]
        assert _catalog_view("N3") == {"segments": [], "metrics": [], "entities": []}

    def test_graph_segments_without_a_key_answer_no_warning(self) -> None:
        """A new graph segment gets its key on import: it is still a graph object, not an SQL record."""
        _graph_only("N1")
        doc = json.loads(_send("GET", EXPORT_NATIVE, "N1")[1]["content"])
        segments = [item for item in doc["documents"] if item["kind"] == "segment"]
        assert segments
        for item in segments:
            item["key"] = None
        status, report = _send("POST", IMPORT_NATIVE, "N3", {"content": json.dumps(doc)})
        assert status == 200, report
        assert report["warnings"] == []

    def test_a_graph_only_file_answers_no_warning(self) -> None:
        _graph_only("N1")
        status, report = _send(
            "POST", IMPORT_NATIVE, "N3", {"content": _send("GET", EXPORT_NATIVE, "N1")[1]["content"]}
        )
        assert status == 200, report
        assert report["warnings"] == []
