# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""COA's metric records as a file: metric-record ImportMetrics and metric-record ExportMetrics.

The file is ``{"format": "coa-metric-records", "metrics": [CreateMetric bodies]}`` in JSON or YAML. A1: an import
creates every record or none, and every error names its record and field. A2: an export is a file this import accepts
unchanged. A3: a record the file accepts is one CreateMetric accepts, and the other way round, with the same refusal.
Run over a local SPARQL store behind the real routes.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import yaml
from botocore.exceptions import ClientError, EndpointConnectionError
from coa_common.governed_model.catalog import Catalog
from coa_common.response import api_response
from coa_metrics import metric_grant, neptune_client
from coa_metrics.api import create_metric, export_osi, metric_records, model_admission
from coa_metrics.api.import_s3_key import upload_key
from coa_metrics.source_status import SourceValidationUnavailableError

from .golden_compat import local_store
from .governed_fixtures import FRAGMENT_RECORD, SQL_RECORD
from .interchange_fixtures import dispatch
from .test_governed_store import FakeNeptune

pytestmark = pytest.mark.unit

NAMESPACE = "RECORDS"
IMPORT = "/namespaces/{namespaceId}/import-metrics?documentFormat=metric-records"
UPLOAD = upload_key(NAMESPACE, "importer@example.com", "0b6a4a9e-2f0e-4a59-9d7c-2b1f4f0d7a11", "metrics.yaml")
EXPORT = "/namespaces/{namespaceId}/export-metrics?documentFormat=metric-records"
METRICS = "/namespaces/{namespaceId}/metrics"


@pytest.fixture()
def store() -> Iterator[FakeNeptune]:
    with (
        local_store() as fake,
        patch.object(create_metric, "_neptune", None),
        patch.object(create_metric, "_get_opensearch", return_value=MagicMock()),
        patch.object(create_metric, "_get_eventbridge", return_value=MagicMock()),
    ):
        yield fake


def _send(
    method: str, resource: str, body: object = None, query: dict[str, str] | None = None, name: str | None = None
) -> tuple[int, Any]:
    event = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": {"namespaceId": NAMESPACE, **({"name": name} if name else {})},
        "queryStringParameters": query,
        "body": None if body is None else json.dumps(body),
        "requestContext": {"authorizer": {"principalId": "importer", "email": "importer@example.com"}},
    }
    response = dispatch(event, None)
    return response["statusCode"], json.loads(response["body"])


def _file(*records: dict[str, Any]) -> str:
    return json.dumps({"format": "coa-metric-records", "metrics": list(records)})


def _both_stored() -> None:
    for record in (SQL_RECORD, FRAGMENT_RECORD):
        assert _send("POST", METRICS, record)[0] == 201


_ONLY_SQL = metric_grant.MetricGrant("ExportMetrics", NAMESPACE, frozenset({"order_count"}), True)


def _stored_names() -> list[str]:
    """Every metric's name, raw SQL and fragment alike (view=models)."""
    status, body = _send("GET", METRICS, query={"view": "models"})
    assert status == 200, body
    return sorted(m["name"] for m in body["models"])


class TestImport:
    def test_a_wholly_malformed_file_is_refused_before_catalog_io(self) -> None:
        with patch.object(model_admission, "ImportAttempt") as attempt:
            status, report = _send("POST", IMPORT, {"content": _file({"name": "first"}, {"name": "second"})})
        assert status == 400, report
        assert [row["path"] for row in report["refusals"]] == ["/metrics/0/description", "/metrics/1/description"]
        attempt.assert_not_called()

    def test_a_malformed_first_record_keeps_a_later_conflict_in_the_complete_report(self, store: FakeNeptune) -> None:
        assert _send("POST", METRICS, SQL_RECORD)[0] == 201
        invalid = {
            **SQL_RECORD,
            "name": "bad",
            "expression": {"dialects": [{"dialect": "ORACLE", "expression": "SELECT 1"}]},
        }
        status, report = _send("POST", IMPORT, {"content": _file(invalid, SQL_RECORD)})
        assert status == 400, report
        assert [(row["path"], row["code"]) for row in report["refusals"]] == [
            ("/metrics/0/expression/dialects/0/dialect", "not_in_enum"),
            ("/metrics/1/name", "already_exists"),
        ]
        assert _stored_names() == ["order_count"]

    @pytest.mark.parametrize("dump", [json.dumps, yaml.safe_dump], ids=["json", "yaml"])
    def test_a_file_creates_every_record(self, store: FakeNeptune, dump: Any) -> None:
        text = dump({"format": "coa-metric-records", "metrics": [SQL_RECORD, FRAGMENT_RECORD]})
        status, body = _send("POST", IMPORT, {"content": text})
        assert status == 200, body
        assert body["created"] == ["order_count", "affinity_to"]
        assert _stored_names() == ["affinity_to", "order_count"]

    def test_one_bad_record_imports_nothing_and_every_error_names_its_record_and_field(
        self, store: FakeNeptune
    ) -> None:
        broken = json.loads(json.dumps(FRAGMENT_RECORD))
        broken["fragment"]["filters"][0]["param"] = "undeclared"
        bad_dialect = {
            **SQL_RECORD,
            "name": "spend",
            "expression": {"dialects": [{"dialect": "ORACLE", "expression": "SELECT 1"}]},
        }
        status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD, broken, bad_dialect)})
        assert status == 400, body
        paths = [r["path"] for r in body["refusals"]]
        assert paths[0].startswith("/metrics/1/fragment/filters/0") and paths[1].startswith("/metrics/2/expression")
        assert body["refusals"][0]["message"].startswith("metrics[1].fragment.filters[0]")
        assert body["refusals"][1]["message"].startswith("metrics[2].expression.dialects[0].dialect")
        assert _stored_names() == []

    def test_a_name_twice_in_the_file_is_refused(self, store: FakeNeptune) -> None:
        status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD, SQL_RECORD)})
        assert status == 400
        assert [(r["path"], r["code"]) for r in body["refusals"]] == [("/metrics/1/name", "duplicate_name")]
        assert _stored_names() == []

    def test_a_name_already_stored_is_refused_as_create_refuses_it(self, store: FakeNeptune) -> None:
        assert _send("POST", METRICS, SQL_RECORD)[0] == 201
        status, body = _send("POST", IMPORT, {"content": _file(FRAGMENT_RECORD, SQL_RECORD)})
        assert status == 400
        (refusal,) = body["refusals"]
        assert (refusal["path"], refusal["code"]) == ("/metrics/1/name", "already_exists")
        assert _stored_names() == ["order_count"]

    def test_a_write_that_fails_imports_nothing(self, store: FakeNeptune) -> None:
        """Every record is written in one write: when it fails, none of them is stored."""

        def failing(self: Catalog) -> None:
            if self._depth == 0:
                raise RuntimeError("Neptune unavailable")

        with patch.object(Catalog, "_settle", failing):
            status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD, FRAGMENT_RECORD)})
        assert (status, body) == (503, {"message": "The metrics could not be written; none was imported"})
        assert _stored_names() == []

    @pytest.mark.parametrize(
        ("document", "path"),
        [
            ({"format": "coa-native-governed-model", "metrics": [SQL_RECORD]}, "/format"),
            ({"metrics": [SQL_RECORD]}, "/format"),
            ({"format": "coa-metric-records", "metrics": []}, "/metrics"),
            ({"format": "coa-metric-records", "metrics": [SQL_RECORD], "version": 1}, "/version"),
        ],
    )
    def test_a_file_that_is_not_a_metric_record_file_is_refused(
        self, store: FakeNeptune, document: dict[str, Any], path: str
    ) -> None:
        status, body = _send("POST", IMPORT, {"content": json.dumps(document)})
        assert status == 400
        assert body["refusals"][0]["path"] == path

    @pytest.mark.parametrize(
        "request_body",
        [
            {},
            {"content": _file(SQL_RECORD), "s3Key": "RECORDS/imports/x.json"},
            {"s3Key": "OTHER-NAMESPACE/imports/x.json"},
            {"content": _file(SQL_RECORD), "extra": True},
        ],
    )
    def test_a_malformed_request_is_refused_before_any_read(self, store: FakeNeptune, request_body: Any) -> None:
        assert _send("POST", IMPORT, request_body)[0] == 400
        assert _stored_names() == []


def test_a_large_file_imports_by_its_upload_key(store: FakeNeptune) -> None:
    with patch.object(metric_records, "_read_from_s3", return_value=_file(SQL_RECORD)) as read:
        status, body = _send("POST", IMPORT, {"s3Key": UPLOAD})
    assert status == 200, body
    read.assert_called_once_with(UPLOAD)
    assert _stored_names() == ["order_count"]


def test_a_missing_upload_is_404_and_writes_nothing(store: FakeNeptune) -> None:
    missing = ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
    with patch.object(metric_records, "_read_from_s3", side_effect=missing):
        status, _ = _send("POST", IMPORT, {"s3Key": UPLOAD})
    assert status == 404
    assert _stored_names() == []


def test_an_upload_s3_cannot_reach_is_503_and_writes_nothing(store: FakeNeptune) -> None:
    unreachable = EndpointConnectionError(endpoint_url="https://s3.us-west-2.amazonaws.com")
    with patch.object(metric_records, "_read_from_s3", side_effect=unreachable):
        status, body = _send("POST", IMPORT, {"s3Key": UPLOAD})
    assert (status, body["message"]) == (503, "the upload could not be read; retry later")
    assert _stored_names() == []


@pytest.mark.parametrize(
    "text",
    [
        "format: coa-metric-records\nmetrics:\n- &m {name: order_count, description: d, dataSourceId: ds-1,"
        ' sourceTable: orders, expression: {dialects: [{dialect: TRINO, expression: "SELECT 1 FROM orders"}]}}\n- *m\n',
        "format: coa-metric-records\nformat: coa-metric-records\nmetrics: []\n",
        '{"format": "coa-metric-records", "format": "coa-metric-records", "metrics": []}',
        "format: !!str coa-metric-records\nmetrics: []\n",
    ],
    ids=["yaml-anchor-alias", "yaml-duplicate-key", "json-duplicate-key", "yaml-explicit-tag"],
)
def test_a_file_with_anchors_duplicate_keys_or_tags_is_refused_as_ossie_refuses_it(
    store: FakeNeptune, text: str
) -> None:
    """The record file is read by Ossie's strict rules: one reading of an ambiguous file, never two."""
    status, body = _send("POST", IMPORT, {"content": text})
    assert status == 400, body
    assert body["code"] == "unreadable_file", body
    assert _stored_names() == []


_real_settle = Catalog._settle


def _before_the_write(race: Any) -> Any:
    """Catalog._settle that runs ``race`` (another writer) once, just before the import's one write is sent."""
    ran: list[bool] = []

    def settle_after(self: Catalog) -> None:
        if self._depth == 0 and not ran:
            ran.append(True)
            race()
        _real_settle(self)

    return settle_after


def test_a_name_created_meanwhile_refuses_the_import_and_keeps_the_other_writer_s_metric(store: FakeNeptune) -> None:
    """Another writer stores a metric-store metric of the file's name after the checks: the write is refused for that
    record, stores none of the file, and leaves the other writer's metric as they stored it."""
    other = {**SQL_RECORD, "name": "affinity_to", "description": "the other writer's"}

    def race() -> None:
        create_metric._get_neptune().create_metric(NAMESPACE, metric_records.admit_metric(
            NAMESPACE, other, other, "other@example.com").metric)  # fmt: skip

    with patch.object(Catalog, "_settle", _before_the_write(race)):
        status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD, FRAGMENT_RECORD)})
    assert status == 400, body
    (refusal,) = body["refusals"]
    assert (refusal["path"], refusal["code"]) == ("/metrics/1/name", "already_exists")
    assert _stored_names() == ["affinity_to"]
    assert create_metric._get_neptune().get_metric(NAMESPACE, "affinity_to").description == "the other writer's"


def test_a_governed_write_meanwhile_refuses_the_import_as_a_conflict(store: FakeNeptune) -> None:
    """Another writer creates a governed metric after the checks: the import's write is refused as a whole (the
    catalog changed since it was read), 409, and stores none of the file."""
    other = {**FRAGMENT_RECORD, "description": "the other writer's"}

    def race() -> None:
        with patch.object(Catalog, "_settle", _real_settle):
            assert _send("POST", METRICS, other)[0] == 201

    with patch.object(Catalog, "_settle", _before_the_write(race)):
        status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD, FRAGMENT_RECORD)})
    assert (status, body["code"]) == (409, "revision_conflict"), body
    assert _stored_names() == ["affinity_to"]


class TestExport:
    def test_an_export_imports_unchanged_into_an_empty_namespace(self, store: FakeNeptune) -> None:
        _both_stored()
        status, exported = _send("GET", EXPORT)
        assert status == 200 and exported["withheld"] == 0
        with local_store(), patch.object(create_metric, "_neptune", None):
            status, body = _send("POST", IMPORT, {"content": exported["content"]})
            assert status == 200, body
            assert _send("GET", EXPORT)[1]["content"] == exported["content"]

    def test_an_export_holds_only_readable_metrics_and_reports_no_hidden_count(self, store: FakeNeptune) -> None:
        _both_stored()
        with patch.object(metric_grant, "for_caller", return_value=_ONLY_SQL):
            status, body = _send("GET", EXPORT)
        assert status == 200 and body["withheld"] == 0
        document = json.loads(body["content"])
        assert [m["name"] for m in document["metrics"]] == ["order_count"]
        assert "affinity_to" not in body["content"]

    def test_a_restricted_export_never_reads_or_logs_a_hidden_metric(self, store: FakeNeptune) -> None:
        """Only the permitted names' definitions are read; the hidden one's (here unreadable) is never parsed."""
        _both_stored()
        spec = neptune_client._iri(neptune_client.COA_VOCAB + "fragmentSpec")
        graph = neptune_client._iri(neptune_client._named_graph(NAMESPACE))
        hidden = neptune_client._iri(neptune_client._metric_uri(NAMESPACE, "affinity_to"))
        neptune_client._sparql_update(
            f"DELETE {{ GRAPH {graph} {{ {hidden} {spec} ?o }} }} INSERT {{ GRAPH {graph} {{ {hidden} {spec} "
            f'"not a fragment" }} }} WHERE {{ GRAPH {graph} {{ {hidden} {spec} ?o }} }}'
        )
        client = neptune_client.MetricNeptuneClient
        bulk, listed = client.get_metrics_bulk, client.list_metrics
        read: list[Any] = []

        def bulk_read(self: Any, namespace: str, names: list[str] | None = None) -> Any:
            read.append(("bulk", None if names is None else sorted(names)))
            return bulk(self, namespace, names=names)

        def list_read(self: Any, namespace: str, *args: Any, **kwargs: Any) -> Any:
            read.append(("list", None))
            return listed(self, namespace, *args, **kwargs)

        log = MagicMock()
        with (
            patch.object(metric_grant, "for_caller", return_value=_ONLY_SQL),
            patch.object(client, "get_metrics_bulk", bulk_read),
            patch.object(client, "list_metrics", list_read),
            patch.object(neptune_client, "logger", log),
        ):
            status, body = _send("GET", EXPORT)
        assert status == 200 and body["withheld"] == 0, body
        assert read and all(entry == ("bulk", ["order_count"]) for entry in read), read
        assert "affinity_to" not in repr(log.mock_calls)


UNSET_GOLDEN = Path(__file__).resolve().parent / "fixtures" / "metric_records_export_unset.json"


class TestOneMetricAndYaml:
    """metric-record ExportMetrics' optional ``name`` (one metric) and ``as`` (json or yaml) query parameters."""

    def test_unset_the_answer_is_byte_identical_to_before(self, store: FakeNeptune) -> None:
        _both_stored()
        status, body = _send("GET", EXPORT)
        assert status == 200
        before = json.loads(UNSET_GOLDEN.read_text(encoding="utf-8"))
        assert {k: body[k] for k in before} == before  # every member as before; the loss list is added (B3)
        assert set(body) - set(before) == {"losses"}

    def test_a_name_limits_the_file_to_that_metric(self, store: FakeNeptune) -> None:
        _both_stored()
        status, body = _send("GET", EXPORT, query={"name": "order_count"})
        assert status == 200 and body["withheld"] == 0
        whole = json.loads(_send("GET", EXPORT)[1]["content"])
        assert json.loads(body["content"]) == {
            **whole,
            "metrics": [m for m in whole["metrics"] if m["name"] == "order_count"],
        }
        with local_store(), patch.object(create_metric, "_neptune", None):
            assert _send("POST", IMPORT, {"content": body["content"]})[1]["created"] == ["order_count"]

    def test_a_hidden_metric_answers_exactly_as_a_missing_one(self, store: FakeNeptune) -> None:
        _both_stored()
        with patch.object(metric_grant, "for_caller", return_value=_ONLY_SQL):
            hidden = _send("GET", EXPORT, query={"name": "affinity_to"})
        with local_store(), patch.object(create_metric, "_neptune", None):
            missing = _send("GET", EXPORT, query={"name": "affinity_to"})
        assert hidden == missing
        assert hidden[0] == 404

    def test_yaml_is_the_same_document_and_imports_unchanged(self, store: FakeNeptune) -> None:
        _both_stored()
        as_json = _send("GET", EXPORT)[1]
        status, as_yaml = _send("GET", EXPORT, query={"as": "yaml"})
        assert status == 200 and as_yaml["withheld"] == as_json["withheld"]
        assert yaml.safe_load(as_yaml["content"]) == json.loads(as_json["content"])
        assert not as_yaml["content"].lstrip().startswith("{")
        with local_store(), patch.object(create_metric, "_neptune", None):
            assert _send("POST", IMPORT, {"content": as_yaml["content"]})[0] == 200
            assert _send("GET", EXPORT)[1]["content"] == as_json["content"]

    def test_one_metric_as_yaml(self, store: FakeNeptune) -> None:
        _both_stored()
        status, body = _send("GET", EXPORT, query={"name": "affinity_to", "as": "yaml"})
        assert status == 200
        assert [m["name"] for m in yaml.safe_load(body["content"])["metrics"]] == ["affinity_to"]

    @pytest.mark.parametrize("query", [{"as": "xml"}, {"as": "YAML "}, {"name": ""}, {"name": "m" * 129}])
    def test_an_unknown_serialization_or_a_name_of_the_wrong_length_is_400(
        self, store: FakeNeptune, query: dict[str, str]
    ) -> None:
        """The name is checked as GetMetric checks its path name (length only)."""
        _both_stored()
        assert _send("GET", EXPORT, query=query)[0] == 400

    def test_a_name_no_metric_can_have_is_404_and_is_never_queried(self, store: FakeNeptune) -> None:
        """As GetMetric answers it: the name can't be stored, so it names no metric and never reaches a query."""
        _both_stored()
        read = neptune_client._sparql_query
        with patch.object(neptune_client, "_sparql_query", side_effect=read) as queries:
            status, _ = _send("GET", EXPORT, query={"name": "not a name"})
        assert status == 404
        assert all("not a name" not in str(call) for call in queries.call_args_list)

    def test_a_yaml_file_delivered_by_s3_is_named_yaml(self, store: FakeNeptune) -> None:
        _both_stored()
        with patch.object(export_osi, "_write_to_s3", return_value={"downloadUrl": "u", "expiresIn": 1}) as write:
            status, _ = _send("GET", EXPORT, query={"as": "yaml", "format": "s3"})
        assert status == 200
        (namespace, text, filename, content_type), _ = write.call_args
        assert filename == "metrics.coa-metric-records.yaml" and content_type == "application/yaml"
        assert yaml.safe_load(text)["format"] == "coa-metric-records"


RECORDS = {
    "sql": SQL_RECORD,
    "fragment": FRAGMENT_RECORD,
    "no_name": {k: v for k, v in SQL_RECORD.items() if k != "name"},
    "bad_dialect": {**SQL_RECORD, "expression": {"dialects": [{"dialect": "ORACLE", "expression": "SELECT 1"}]}},
    "dml": {**SQL_RECORD, "expression": {"dialects": [{"dialect": "TRINO", "expression": "DELETE FROM orders"}]}},
    "both": {**FRAGMENT_RECORD, "expression": SQL_RECORD["expression"]},
    "neither": {k: v for k, v in SQL_RECORD.items() if k != "expression"},
    "undeclared_param": {
        **FRAGMENT_RECORD,
        "fragment": {**FRAGMENT_RECORD["fragment"], "filters": [{"column": "a.topic_id", "op": "EQ", "param": "x"}]},
    },
}


@pytest.mark.parametrize("label", sorted(RECORDS))
def test_the_api_and_the_file_accept_exactly_the_same_records(store: FakeNeptune, label: str) -> None:
    record = RECORDS[label]
    created, answer = _send("POST", METRICS, record)
    with local_store(), patch.object(create_metric, "_neptune", None):
        imported, report = _send("POST", IMPORT, {"content": _file(record)})
    assert (created == 201) == (imported == 200), (label, answer, report)
    if created != 201:
        (refusal,) = report["refusals"]
        assert refusal["message"].endswith(answer["message"]), (refusal, answer)
        assert refusal["code"] == answer.get("code", refusal["code"])


def test_a_record_with_a_fragment_and_a_stale_expression_imports_the_fragment(store: FakeNeptune) -> None:
    stale = {"dialects": [{"dialect": "TRINO", "expression": "SELECT COUNT(DISTINCT m.id) FROM members m"}]}
    status, body = _send("POST", IMPORT, {"content": _file({**FRAGMENT_RECORD, "expression": stale})})
    assert status == 200, body
    assert body["created"] == ["affinity_to"]
    assert [w["path"] for w in body["warnings"] if w["object"] == "metric:affinity_to"] == ["expression_ignored"]


_BROKEN = {**SQL_RECORD, "name": "broken", "sourceTable": ""}


@pytest.mark.parametrize(
    "records",
    [(SQL_RECORD, FRAGMENT_RECORD, _BROKEN), (_BROKEN, SQL_RECORD, FRAGMENT_RECORD)],
    ids=["beside-a-refused-record", "after-an-earlier-record-error"],
)
def test_an_unavailable_admission_check_answers_503_for_the_whole_import(
    store: FakeNeptune, records: tuple[dict[str, Any], ...]
) -> None:
    """A record CreateMetric can't check now (its 503) makes the file unjudgeable: 503, not a record error, and
    nothing is written, even beside a record that is refused."""
    unavailable = api_response(503, {"message": "Data source validation is unavailable"})
    real = metric_records.admit_metric

    def second_unavailable(namespace: str, record: Any, exact: Any, caller: str, **controls: Any) -> Any:
        return (
            unavailable if record.get("name") == "affinity_to" else real(namespace, record, exact, caller, **controls)
        )

    with patch.object(metric_records, "admit_metric", side_effect=second_unavailable):
        status, body = _send("POST", IMPORT, {"content": _file(*records)})
    assert (status, body) == (503, {"message": "Data source validation is unavailable"})
    assert _stored_names() == []


def test_a_file_of_more_records_than_one_call_checks_is_refused_before_any_is_checked(store: FakeNeptune) -> None:
    records = [{**SQL_RECORD, "name": f"count_{i}"} for i in range(metric_records.MAX_RECORDS + 1)]
    with patch.object(metric_records, "admit_metric") as admitted:
        status, body = _send("POST", IMPORT, {"content": _file(*records)})
    assert (status, body["code"]) == (400, "too_many_records"), body
    assert f"at most {metric_records.MAX_RECORDS} records" in body["message"]
    assert admitted.call_count == 0 and _stored_names() == []


def _with_minimum(number: str) -> str:
    return f"""format: coa-metric-records
metrics:
  - name: affinity_to
    description: Members with an affinity to a topic
    dataSourceId: ds-1
    sourceTable: members
    fragment:
      memberKey: m.id
      filters: [{{column: m.score, op: GTE, param: minimum}}]
      parameters: [{{name: minimum, type: NUMBER, minimum: {number}}}]
"""


@pytest.mark.parametrize("number", [".inf", "-.inf", ".nan", ".NaN", "+.Inf"])
def test_a_yaml_number_that_is_not_finite_is_an_unreadable_file(store: FakeNeptune, number: str) -> None:
    status, body = _send("POST", IMPORT, {"content": _with_minimum(number)})
    assert status == 400, body
    assert body["code"] == "unreadable_file" and number.lstrip("+-").lower() in body["message"].lower()
    assert _stored_names() == []


def test_the_real_source_check_unavailable_answers_503_after_an_earlier_record_error(store: FakeNeptune) -> None:
    calls: list[str] = []

    def flaky(namespace: str, data_source_id: str) -> None:
        calls.append(data_source_id)
        if len(calls) == 2:
            raise SourceValidationUnavailableError("sources table read failed (Throttling)")

    with patch.object(create_metric, "check_source_approved", side_effect=flaky):
        status, body = _send("POST", IMPORT, {"content": _file(_BROKEN, SQL_RECORD, FRAGMENT_RECORD)})
    assert status == 503, body
    assert _stored_names() == []


def test_a_check_that_raises_answers_503_and_writes_nothing(store: FakeNeptune) -> None:
    real = create_metric._get_neptune()
    with patch.object(real, "get_metric", side_effect=RuntimeError("neptune timeout")):
        status, body = _send("POST", IMPORT, {"content": _file(SQL_RECORD)})
    assert status == 503, body
    assert "none was imported" in body["message"]


def test_a_yaml_base_60_number_is_named_as_no_finite_decimal(store: FakeNeptune) -> None:
    status, body = _send("POST", IMPORT, {"content": _with_minimum("1:30.5")})
    assert (status, body["code"]) == (400, "unreadable_file"), body
    assert "'1:30.5' is not a finite decimal" in body["message"], body


def test_create_metric_that_loses_the_race_answers_409_and_announces_nothing(store: FakeNeptune) -> None:
    """Another writer creates the name between CreateMetric's checks and its insert: the insert writes nothing, so
    CreateMetric answers the conflict, publishes nothing, and the other writer's metric is as they stored it."""
    real = create_metric._get_neptune()
    original_get = real.__class__.get_metric
    raced: list[bool] = []

    def race_after_the_check(namespace: str, name: str) -> Any:
        found = original_get(real, namespace, name)
        if name == "order_count" and not raced:
            raced.append(True)
            assert _send("POST", METRICS, {**SQL_RECORD, "description": "the other's"})[0] == 201
        return found

    with (
        patch.object(real, "get_metric", side_effect=race_after_the_check),
        patch.object(create_metric, "_publish") as published,
    ):
        status, body = _send("POST", METRICS, SQL_RECORD)
    assert status == 409, body
    assert [call.args[1].description for call in published.call_args_list] == ["the other's"]  # theirs alone
    assert original_get(real, NAMESPACE, "order_count").description == "the other's"


def test_a_record_refused_only_once_another_is_refused_is_named_and_the_rest_still_admitted() -> None:
    """Ossie imports admit fragment records again without the refused ones. When the store changes between passes
    and refuses another record, that record is named too; the rest are admitted, never silently dropped."""
    records = [(name, json.dumps({**FRAGMENT_RECORD, "name": name})) for name in ("first", "second", "third")]
    third = create_metric.Admitted(metric=MagicMock(), warnings=[])
    passes = iter(
        [
            [metric_records.Refusal("/metrics/0/fragment", "schema_validation", "/metrics/0/fragment: refused")],
            [metric_records.Refusal("/metrics/0/name", "already_exists", "/metrics/0/name: taken meanwhile")],
            [third],
        ]
    )
    with patch.object(metric_records, "_admit_all", side_effect=lambda *_, **_controls: next(passes)):
        writer = MagicMock(namespace=NAMESPACE)
        admitted, refused = metric_records._admitted_records(writer, records, "importer@example.com")
    assert admitted == [third]
    assert [(name, err.code) for name, err in refused] == [
        ("first", "schema_validation"),
        ("second", "already_exists"),
    ]
