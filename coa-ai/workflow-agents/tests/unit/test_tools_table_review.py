# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The table-review tools against a scripted client: the reads, the direct writes (bodies on the
wire), and the review-file round trip (dump, edit, dry run, apply) with its guards."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path
from typing import Any

import pytest
import requests
import structlog
from coa_control_plane_server.models.review_decision import ReviewDecision
from coa_workflow_agents.auth.caller import CallerTokenExpiredError
from coa_workflow_agents.clients.coa_api_client import CoaApiError
from coa_workflow_agents.tools import table_review
from coa_workflow_agents.tools.onboarding import build_onboarding_tools
from coa_workflow_agents.tools.table_review import MUTATING_TOOL_NAMES, build_table_review_tools
from structlog.testing import capture_logs

from tests.unit.conftest import FakeCoaClient

pytestmark = pytest.mark.unit


def _tool(client, name, **kwargs):
    return next(t for t in build_table_review_tools(client, "ns1", **kwargs) if t.tool_name == name)


def _detail(
    name: str, database: str = "db", *, fks: list[dict[str, Any]] | None = None, **extra: Any
) -> dict[str, Any]:
    return {
        "tableId": f"{database}.{name}",
        "name": name,
        "database": database,
        "reviewStatus": "PENDING_REVIEW",
        "columns": [{"name": f"{name}_id", "dataType": "int", "reviewStatus": "PENDING_REVIEW"}],
        "primaryKey": {"columns": [f"{name}_id"], "source": "AI_INFERRED"},
        "foreignKeys": fks or [],
        **extra,
    }


def _source(*details: dict[str, Any], **kwargs: Any) -> FakeCoaClient:
    """A client whose one-page table list and details are ``details``."""
    summaries = [{"tableId": d["tableId"], "name": d["name"], "database": d["database"]} for d in details]
    return FakeCoaClient(pages=[{"items": summaries}], tables={d["tableId"]: d for d in details}, **kwargs)


_FK = {"column": "policy_id", "targetTable": "policy", "targetColumn": "policy_id", "source": "AI_INFERRED"}


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text())


def _edit(path: Path, change) -> None:
    doc = _read(path)
    change(doc)
    path.write_text(json.dumps(doc))


def _calls(client: FakeCoaClient, *names: str) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    return [c for c in client.calls if c[0] in names]


# The tools run in a temp working directory, where the default review directory is ``coa-reviews``.
_SRC = Path("coa-reviews/src1.json")
_TBL = Path("coa-reviews/src1--db.claim.json")


def _dump(client: FakeCoaClient) -> Path:
    _tool(client, "dump_source_review")(source_id="src1")
    client.calls.clear()
    return _SRC


def _dump_table(client: FakeCoaClient) -> Path:
    _tool(client, "dump_table_review")(source_id="src1", table_name="claim")
    client.calls.clear()
    return _TBL


def _writes(client: FakeCoaClient) -> list[tuple[str, tuple[Any, ...], dict[str, Any]]]:
    """The calls that change COA: everything but the table reads the pre-write check makes."""
    return [c for c in client.calls if c[0] != "get_source_table"]


def _put(data: bytes) -> None:
    """Plant a review file the tools did not write."""
    _SRC.parent.mkdir(exist_ok=True)
    _SRC.write_bytes(data)


@pytest.fixture
def cwd(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    return tmp_path


# --- the reads ------------------------------------------------------------------


def test_list_source_tables_follows_every_page_and_forwards_the_filter():
    client = FakeCoaClient(
        pages=[
            {"items": [{"tableId": "db.a"}], "nextToken": "t2"},
            {"items": [], "nextToken": "t3", "skippedAssets": 2},
            {"items": [{"tableId": "db.b"}], "skippedAssets": 1},
        ]
    )
    out = _tool(client, "list_source_tables")(source_id="src1", review_status="PENDING_REVIEW")
    assert out == {"tables": [{"tableId": "db.a"}, {"tableId": "db.b"}], "count": 2, "skippedAssets": 3}
    assert [(c["next_token"], c["review_status"]) for c in client.list_calls] == [
        (None, "PENDING_REVIEW"),
        ("t2", "PENDING_REVIEW"),
        ("t3", "PENDING_REVIEW"),
    ]


def test_list_source_tables_omits_skipped_assets_on_a_complete_listing():
    out = _tool(FakeCoaClient(pages=[{"items": [{"tableId": "db.a"}]}]), "list_source_tables")(source_id="src1")
    assert out == {"tables": [{"tableId": "db.a"}], "count": 1}


@pytest.mark.parametrize(("requested", "sent"), [(0, 1), (500, 50), (20, 20)])
def test_list_source_tables_clamps_the_page_size_to_coas_range(requested, sent):
    client = FakeCoaClient()
    _tool(client, "list_source_tables")(source_id="src1", max_results=requested)
    assert client.list_calls[0]["max_results"] == sent


def test_get_source_table_passes_the_detail_through():
    client = _source(_detail("claim"))
    assert _tool(client, "get_source_table")(source_id="src1", table_id="db.claim")["name"] == "claim"


def test_the_review_status_filter_and_decisions_match_the_generated_enums():
    spec = _tool(FakeCoaClient(), "review_table").tool_spec["inputSchema"]["json"]["properties"]["decision"]
    assert all(d.value in json.dumps(spec) for d in ReviewDecision)


# --- the direct writes ----------------------------------------------------------


def test_review_table_and_review_column_send_the_decision():
    client = FakeCoaClient()
    _tool(client, "review_table")(source_id="src1", table_id="db.claim", decision="REJECTED")
    _tool(client, "review_column")(source_id="src1", table_id="db.claim", column_name="c1", decision="APPROVED")
    assert client.calls == [
        ("review_source_table", ("ns1", "src1", "db.claim"), {"body": {"decision": "REJECTED"}}),
        ("review_source_column", ("ns1", "src1", "db.claim", "c1"), {"body": {"decision": "APPROVED"}}),
    ]


@pytest.mark.parametrize("decision", ["MAYBE", "approved", "", None])
def test_review_table_refuses_a_decision_that_is_not_a_review_decision(decision):
    client = FakeCoaClient()
    with pytest.raises(ValueError, match="invalid review_table"):
        _tool(client, "review_table")(source_id="src1", table_id="db.claim", decision=decision)
    assert client.calls == []


def test_update_table_keys_sends_only_the_sides_given():
    client = FakeCoaClient()
    keys = _tool(client, "update_table_keys")
    keys(source_id="src1", table_id="db.claim", primary_key=["a", "b"])
    keys(source_id="src1", table_id="db.claim", foreign_keys=[{"column": "p", "targetTable": "policy"}])
    assert [c[2]["body"] for c in client.calls] == [
        {"primaryKey": {"columns": ["a", "b"]}},
        {"foreignKeys": [{"column": "p", "targetTable": "policy"}]},
    ]


def test_update_table_keys_an_empty_list_clears_and_none_omits():
    client = FakeCoaClient()
    _tool(client, "update_table_keys")(source_id="src1", table_id="db.claim", primary_key=[], foreign_keys=[])
    assert client.calls[0][2]["body"] == {"primaryKey": {"columns": []}, "foreignKeys": []}


def test_update_table_keys_with_nothing_to_set_is_refused_before_any_call():
    client = FakeCoaClient()
    with pytest.raises(ValueError, match="pass primary_key, foreign_keys or both"):
        _tool(client, "update_table_keys")(source_id="src1", table_id="db.claim")
    assert client.calls == []


@pytest.mark.parametrize(
    ("foreign_keys", "message"),
    [
        ([{"column": "p"}], "targetTable"),
        ([{"targetTable": "policy"}], "column"),
        ([{"column": "p", "targetTable": "policy", "targetTables": "x"}], "no field"),
        ([{"column": "p", "targetTable": ""}], "targetTable"),
    ],
)
def test_update_table_keys_refuses_a_malformed_foreign_key_before_any_call(foreign_keys, message):
    client = FakeCoaClient()
    with pytest.raises(ValueError, match=message):
        _tool(client, "update_table_keys")(source_id="src1", table_id="db.claim", foreign_keys=foreign_keys)
    assert client.calls == []


def test_update_table_keys_keeps_the_review_verdict_and_target_fields_of_a_key():
    client = FakeCoaClient()
    fk = {
        "column": "p",
        "targetTable": "policy",
        "targetColumn": "id",
        "source": "AI_INFERRED",
        "reviewStatus": "APPROVED",
        "targetDatasourceId": "ds2",
        "provenance": "note",
    }
    _tool(client, "update_table_keys")(source_id="src1", table_id="db.claim", foreign_keys=[fk])
    assert client.calls[0][2]["body"] == {"foreignKeys": [fk]}


def test_update_table_and_column_metadata_send_only_the_given_overrides():
    client = FakeCoaClient()
    _tool(client, "update_table_metadata")(source_id="src1", table_id="db.claim", overrides={"description": "d"})
    _tool(client, "update_column_metadata")(
        source_id="src1", table_id="db.claim", column_name="c1", overrides={"tags": [], "synonyms": ["x"]}
    )
    assert client.calls == [
        ("update_source_table_metadata", ("ns1", "src1", "db.claim"), {"body": {"overrides": {"description": "d"}}}),
        (
            "update_source_column_metadata",
            ("ns1", "src1", "db.claim", "c1"),
            {"body": {"overrides": {"synonyms": ["x"], "tags": []}}},
        ),
    ]


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({}, "non-empty object"),
        ("x", "non-empty object"),
        ({"descriptions": "d"}, "no field"),
        ({"description": 5}, "description"),
        ({"synonyms": "a,b"}, "synonyms"),
        ({"tags": ["ok", 3]}, "tags"),
        ({"glossaryTerms": "t"}, "glossaryTerms"),
    ],
)
def test_the_metadata_tools_refuse_bad_overrides_before_any_call(overrides, message):
    client = FakeCoaClient()
    with pytest.raises(ValueError, match=message):
        _tool(client, "update_table_metadata")(source_id="src1", table_id="db.claim", overrides=overrides)
    assert client.calls == []


@pytest.mark.parametrize("column", ["", "   ", None])
def test_update_column_metadata_refuses_a_blank_column(column):
    client = FakeCoaClient()
    with pytest.raises(ValueError, match="column_name must not be blank"):
        _tool(client, "update_column_metadata")(
            source_id="src1", table_id="db.claim", column_name=column, overrides={"description": "d"}
        )
    assert client.calls == []


# --- dump_source_review ---------------------------------------------------------

_DUMPS = [
    pytest.param("dump_source_review", {}, id="source"),
    pytest.param("dump_table_review", {"table_name": "claim"}, id="table"),
]


def test_dump_source_review_writes_one_json_file_in_the_review_directory(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"))
    out = _tool(client, "dump_source_review")(source_id="src1")
    assert out == {"sourceId": "src1", "reviewFile": "coa-reviews/src1.json", "tableCount": 2, "foreignKeyCount": 1}
    doc = _read(_SRC)
    assert (doc["sourceId"], doc["namespaceId"]) == ("src1", "ns1")
    assert {t["tableDecision"] for t in doc["tables"]} == {"KEEP"}
    assert [p.name for p in _SRC.parent.iterdir()] == ["src1.json"]
    assert _SRC.parent.stat().st_mode & 0o777 == 0o700


def test_the_review_directory_is_configurable(cwd):
    out = _tool(_source(_detail("claim")), "dump_source_review", review_dir=str(cwd / "elsewhere"))(source_id="src1")
    assert out["reviewFile"] == str(cwd / "elsewhere" / "src1.json")
    assert (cwd / "elsewhere" / "src1.json").exists() and not _SRC.parent.exists()


def test_a_dump_replaces_the_file_it_wrote_before_and_leaves_no_temporary(cwd):
    client = _source(_detail("claim"))
    _tool(client, "dump_source_review")(source_id="src1")
    _edit(_SRC, lambda d: d["tables"][0].update(tableDecision="APPROVE"))
    _tool(client, "dump_source_review")(source_id="src1")
    assert _read(_SRC)["tables"][0]["tableDecision"] == "KEEP"
    assert [p.name for p in _SRC.parent.iterdir()] == ["src1.json"]


def test_a_dump_replaces_a_symlink_at_its_path_and_leaves_the_target_alone(cwd, tmp_path_factory):
    outside = tmp_path_factory.mktemp("outside") / "secret.txt"
    outside.write_text("keep")
    _SRC.parent.mkdir()
    _SRC.symlink_to(outside)
    _tool(_source(_detail("claim")), "dump_source_review")(source_id="src1")
    assert outside.read_text() == "keep" and not _SRC.is_symlink() and _read(_SRC)["sourceId"] == "src1"


def test_a_dump_that_fails_to_replace_keeps_the_earlier_file_whole(cwd, monkeypatch):
    client = _source(_detail("claim"))
    _tool(client, "dump_source_review")(source_id="src1")
    _edit(_SRC, lambda d: d["tables"][0].update(tableDecision="APPROVE"))

    def deny(*_args):
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(os, "replace", deny)
    out = _tool(client, "dump_source_review")(source_id="src1")
    assert out == {"error": "invalid", "errors": ["could not write the review file: No space left on device"]}
    assert _read(_SRC)["tables"][0]["tableDecision"] == "APPROVE"
    assert [p.name for p in _SRC.parent.iterdir()] == ["src1.json"]


def test_a_dump_into_a_review_directory_that_is_a_file_is_refused_without_the_server_path(cwd):
    (cwd / "blocked").write_text("x")
    tool = _tool(_source(_detail("claim")), "dump_source_review", review_dir=str(cwd / "blocked"))
    out = tool(source_id="src1")
    assert out["error"] == "invalid" and str(cwd) not in " ".join(out["errors"])


@pytest.mark.parametrize(("tool_name", "extra"), _DUMPS)
def test_a_dump_too_large_for_apply_to_read_is_refused_and_writes_nothing(cwd, monkeypatch, tool_name, extra):
    monkeypatch.setattr(table_review, "_MAX_REVIEW_FILE_BYTES", 200)
    out = _tool(_source(_detail("claim")), tool_name)(source_id="src1", **extra)
    assert out["error"] == "invalid" and "apply will not read" in out["errors"][0]
    assert not _SRC.parent.exists()


@pytest.mark.parametrize(
    ("tool_name", "kwargs"),
    [
        ("dump_source_review", {"source_id": ".."}),
        ("dump_table_review", {"source_id": "..", "table_name": "claim"}),
        ("apply_source_review", {"source_id": ".."}),
        ("apply_table_review", {"source_id": "src1", "table_id": ".."}),
    ],
)
def test_the_file_tools_refuse_an_id_that_cannot_be_a_path_segment(cwd, tool_name, kwargs):
    out = _tool(_source(_detail("claim")), tool_name)(**kwargs)
    assert out["error"] == "invalid" and "'..'" in out["errors"][0]
    assert not _SRC.parent.exists()


def test_an_id_is_quoted_and_a_long_one_hashed_into_the_file_name_and_found_again(cwd):
    names = set()
    for source_id in ("my source", "s" * 400, "s" * 399 + "t"):
        client = _source(_detail("claim"))
        name = Path(_tool(client, "dump_source_review")(source_id=source_id)["reviewFile"]).name
        names.add(name)
        assert len(name) <= 205 and name.endswith(".json")
        assert _tool(client, "apply_source_review")(source_id=source_id)["dryRun"] is True
    assert "my%20source.json" in names and len(names) == 3


def test_the_table_fetches_keep_the_runs_context_in_their_threads():
    """The client logs from these threads; a run_id missing there cannot be correlated to the run."""
    seen: list[dict[str, Any]] = []

    class _Client:
        def get_source_table(self, namespace_id, source_id, table_id):
            seen.append(structlog.contextvars.get_contextvars())
            return {"tableId": table_id}

    with structlog.contextvars.bound_contextvars(run_id="r-1"):
        tables = table_review._fetch_tables_concurrently(_Client(), "ns", "src", ["a", "b", "c"])  # type: ignore[arg-type]
    assert [t["tableId"] for t in tables] == ["a", "b", "c"]
    assert seen == [{"run_id": "r-1"}] * 3


def test_a_dump_reports_a_listing_that_stopped_on_a_repeated_page_token(cwd):
    client = FakeCoaClient(
        pages=[{"items": [{"tableId": "db.t", "name": "t", "database": "db"}], "nextToken": "STUCK"}],
        tables={"db.t": _detail("t")},
    )
    out = _tool(client, "dump_source_review")(source_id="src1")
    assert len(client.list_calls) == 2 and out["truncated"] is True


def test_dump_source_review_keeps_every_table_in_a_wide_source_and_reports_skipped_assets(cwd):
    names = [f"t{i}" for i in range(12)]
    client = FakeCoaClient(
        pages=[
            {"items": [{"tableId": f"db.{n}", "name": n, "database": "db"} for n in names], "skippedAssets": 3},
        ],
        tables={f"db.{n}": _detail(n) for n in names},
    )
    out = _tool(client, "dump_source_review")(source_id="src1")
    assert out["tableCount"] == 12 and out["skippedAssets"] == 3 and "truncated" not in out
    assert sorted(t["name"] for t in _read(_SRC)["tables"]) == sorted(names)
    assert len(_calls(client, "get_source_table")) == 12


def test_dump_source_review_writes_nothing_when_a_table_fetch_fails(cwd):
    client = _source(_detail("ok"), _detail("bad"))
    client.tables["db.bad"] = CoaApiError("GET", "/t", 500, "boom on db.bad")
    with pytest.raises(CoaApiError, match="boom on db.bad"):
        _tool(client, "dump_source_review")(source_id="src1")
    assert not _SRC.exists()


@pytest.mark.parametrize("failing", ["db.t0", "db.t3"])
def test_a_table_fetch_failure_stops_the_remaining_fetches_whichever_table_fails(cwd, monkeypatch, failing):
    names = [f"t{i}" for i in range(60)]
    client = _source(*(_detail(n) for n in names))
    client.tables[failing] = CoaApiError("GET", "/t", 500, f"boom on {failing}")
    fetch = client.get_source_table
    failed = threading.Event()

    def paced(namespace_id, source_id, table_id):
        if table_id == "db.t0" and failing != "db.t0":
            failed.wait(5)  # the first table in input order stays busy until another one has failed
        time.sleep(0.02)
        try:
            return fetch(namespace_id, source_id, table_id)
        except CoaApiError:
            failed.set()
            raise

    monkeypatch.setattr(client, "get_source_table", paced)
    with pytest.raises(CoaApiError, match=f"boom on {failing}"):
        _tool(client, "dump_source_review")(source_id="src1")
    assert len(_calls(client, "get_source_table")) < len(names)


def test_dump_source_review_refuses_a_summary_with_no_usable_table_id(cwd):
    client = FakeCoaClient(pages=[{"items": [{"name": "t"}]}])
    with pytest.raises(ValueError, match="lacks a tableId"):
        _tool(client, "dump_source_review")(source_id="src1")


def test_dump_source_review_builds_a_table_id_from_database_and_name(cwd):
    client = FakeCoaClient(pages=[{"items": [{"name": "t", "database": "db"}]}], tables={"db.t": _detail("t")})
    assert _tool(client, "dump_source_review")(source_id="src1")["tableCount"] == 1


# --- dump_table_review ----------------------------------------------------------


def test_dump_table_review_resolves_a_bare_name_and_writes_one_table(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"))
    out = _tool(client, "dump_table_review")(source_id="src1", table_name="claim")
    assert out == {
        "sourceId": "src1",
        "tableName": "claim",
        "tableId": "db.claim",
        "reviewFile": "coa-reviews/src1--db.claim.json",
        "foreignKeyCount": 1,
    }
    doc = _read(_TBL)
    assert [t["name"] for t in doc["tables"]] == ["claim"] and "sourceDecision" not in doc
    assert doc["tables"][0]["foreignKeys"][0]["flags"] == []


def test_dump_table_review_writes_nothing_when_the_table_fetch_fails(cwd):
    client = _source(_detail("claim"))
    client.tables["db.claim"] = CoaApiError("GET", "/t", 500, "boom on db.claim")
    with pytest.raises(CoaApiError, match="boom on db.claim"):
        _tool(client, "dump_table_review")(source_id="src1", table_name="claim")
    assert not _TBL.exists()


def test_dump_table_review_does_not_call_a_table_missing_when_the_listing_is_partial(cwd):
    client = FakeCoaClient(
        pages=[{"items": [{"tableId": "db.claim", "name": "claim", "database": "db"}], "skippedAssets": 2}],
        tables={"db.claim": _detail("claim")},
    )
    out = _tool(client, "dump_table_review")(source_id="src1", table_name="policy")
    assert out["error"] == "incomplete" and "2 of this source's tables" in out["errors"][0]
    assert not _TBL.exists()
    found = _tool(client, "dump_table_review")(source_id="src1", table_name="claim")
    assert found["skippedAssets"] == 2 and "error" not in found


def test_dump_table_review_lists_the_qualified_names_of_an_ambiguous_name(cwd):
    client = _source(_detail("orders", "sales"), _detail("orders", "web"))
    out = _tool(client, "dump_table_review")(source_id="src1", table_name="orders")
    assert out["error"] == "ambiguous" and "sales.orders" in out["errors"][0] and "web.orders" in out["errors"][0]
    assert not _SRC.parent.exists()
    ok = _tool(client, "dump_table_review")(source_id="src1", table_name="web.orders")
    assert ok["tableId"] == "web.orders" and (_SRC.parent / "src1--web.orders.json").exists()


def test_dump_table_review_reports_an_unknown_name(cwd):
    out = _tool(_source(_detail("claim")), "dump_table_review")(source_id="src1", table_name="nope")
    assert out["error"] == "not_found"


# --- reading the review file ----------------------------------------------------


def test_apply_without_a_dump_is_not_found(cwd):
    client = FakeCoaClient()
    assert _tool(client, "apply_source_review")(source_id="src1")["error"] == "not_found"
    assert _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim")["error"] == "not_found"
    assert client.calls == []


def test_apply_refuses_a_review_file_over_the_size_cap_before_parsing_it(cwd, monkeypatch):
    monkeypatch.setattr(table_review, "_MAX_REVIEW_FILE_BYTES", 50)
    _put(json.dumps({"padding": "x" * 100}).encode())
    out = _tool(FakeCoaClient(), "apply_source_review")(source_id="src1")
    assert out["error"] == "invalid" and "1 byte to 50 bytes" in out["errors"][0]


@pytest.mark.parametrize("content", [b"{not json", b"\xff\xfe\x00", b""])
def test_apply_reports_a_file_that_is_not_json_or_not_utf8_as_invalid(cwd, content):
    _put(content)
    assert _tool(FakeCoaClient(), "apply_source_review")(source_id="src1")["error"] == "invalid"


def test_apply_refuses_a_directory_or_a_fifo_at_the_path_without_hanging(cwd):
    _SRC.mkdir(parents=True)
    os.mkfifo(_TBL)
    client = FakeCoaClient()
    assert _tool(client, "apply_source_review")(source_id="src1")["error"] == "invalid"
    assert _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim")["error"] == "invalid"
    assert client.calls == []


def test_apply_refuses_a_symlink_at_the_path_without_the_server_path(cwd):
    _SRC.parent.mkdir()
    (cwd / "elsewhere.json").write_text("{}")
    _SRC.symlink_to(cwd / "elsewhere.json")
    out = _tool(FakeCoaClient(), "apply_source_review")(source_id="src1")
    assert out["error"] == "invalid" and "could not read" in out["errors"][0] and str(cwd) not in out["errors"][0]


def test_apply_accepts_a_review_file_saved_with_a_byte_order_mark(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    path.write_bytes(b"\xef\xbb\xbf" + path.read_bytes())
    assert _tool(client, "apply_source_review")(source_id="src1")["dryRun"] is True


def test_apply_clips_each_validation_error_to_a_bounded_length(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0].update(tableDecision="x" * 100_000))
    errors = _tool(client, "apply_source_review")(source_id="src1")["errors"]
    assert len(errors) == 1 and len(errors[0]) < 400


def test_apply_reports_a_bounded_number_of_validation_errors(cwd):
    client = _source(*(_detail(f"t{i}") for i in range(40)))
    path = _dump(client)
    _edit(path, lambda d: [t.update(tableDecision="keep") for t in d["tables"]])
    out = _tool(client, "apply_source_review")(source_id="src1")
    assert out["error"] == "invalid" and len(out["errors"]) == 26 and out["errors"][-1] == "and 15 more"


# --- apply_source_review --------------------------------------------------------


def test_apply_source_review_dry_run_writes_nothing_and_describes_the_plan(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0].update(tableDecision="APPROVE"))
    out = _tool(client, "apply_source_review")(source_id="src1")
    assert out["dryRun"] is True and out["tableReviews"] == 1 and out["sourceDecision"] == "KEEP"
    assert _writes(client) == []


def test_apply_source_review_applies_each_edit_finest_first(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"))
    path = _dump(client)

    def change(doc):
        claim = next(t for t in doc["tables"] if t["name"] == "claim")
        claim["tableDecision"] = "APPROVE"
        claim["columns"][0]["decision"] = "APPROVE"
        claim["metadata"]["description"] = "Insurance claims"
        claim["columns"][0]["metadata"]["tags"] = ["id"]
        claim["foreignKeys"][0]["decision"] = "APPROVE"

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["dryRun"] is False and "partial" not in out
    assert [c[0] for c in client.calls] == [
        "get_source_table",
        "update_source_column_metadata",
        "update_source_table_metadata",
        "update_source_table_keys",
        "review_source_column",
        "review_source_table",
    ]
    assert out["applied"] == [
        "meta:col=claim.claim_id",
        "meta:table=claim",
        "keys:claim",
        "review:col=claim.claim_id=APPROVED",
        "review:claim=APPROVED",
    ]
    keys = _calls(client, "update_source_table_keys")[0]
    assert keys[1] == ("ns1", "src1", "db.claim")
    assert keys[2]["body"]["foreignKeys"] == [
        {
            "column": "policy_id",
            "targetTable": "policy",
            "targetColumn": "policy_id",
            "source": "AI_INFERRED",
            "reviewStatus": "APPROVED",
        }
    ]


def test_apply_source_review_resends_the_kept_keys_when_one_is_deleted(cwd):
    keep = {"column": "keep_me", "targetTable": "policy", "targetColumn": "id"}
    drop = {"column": "drop_me", "targetTable": "claim", "targetColumn": "claim_id"}
    client = _source(_detail("claim", fks=[keep, drop]))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0]["foreignKeys"][1].update(decision="DELETE"))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["applied"] == ["keys:claim"]
    assert [fk["column"] for fk in _calls(client, "update_source_table_keys")[0][2]["body"]["foreignKeys"]] == [
        "keep_me"
    ]


def test_apply_source_review_repoints_and_adds_a_key_as_steward_specified(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"), _detail("other"))
    path = _dump(client)

    def change(doc):
        claim = next(t for t in doc["tables"] if t["name"] == "claim")
        claim["foreignKeys"][0].update(decision="REPOINT", repointTarget="other.other_id")
        claim["foreignKeys"].append({"decision": "ADD", "column": "x", "targetTable": "policy", "targetColumn": "p"})

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out.get("error") is None, out
    sent = _calls(client, "update_source_table_keys")[0][2]["body"]["foreignKeys"]
    assert {fk["source"] for fk in sent} == {"STEWARD_SPECIFIED"}
    assert sorted(fk["column"] for fk in sent) == ["policy_id", "x"]


@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize(
    "current",
    [
        [_FK, {"column": "new", "targetTable": "x"}],  # COA gained a key since the dump
        [{"column": "other", "targetTable": "x"}],  # COA holds a different key now
        CoaApiError("GET", "/t", 404, "gone"),  # the table was removed
    ],
    ids=["gained", "swapped", "removed"],
)
def test_apply_refuses_a_table_whose_foreign_keys_changed_since_the_dump(cwd, apply, current):
    client = _source(_detail("claim", fks=[_FK]))
    _dump_table(client)
    _edit(_TBL, lambda d: d["tables"][0]["foreignKeys"][0].update(decision="DELETE"))
    client.calls.clear()
    client.tables["db.claim"] = current if isinstance(current, Exception) else _detail("claim", fks=current)
    out = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=apply)
    assert out["error"] == "stale" and "claim" in out["errors"][0]
    assert [c[0] for c in client.calls] == ["get_source_table"]


def test_apply_a_table_read_failure_other_than_404_propagates(cwd):
    client = _source(_detail("claim", fks=[_FK]))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0]["foreignKeys"][0].update(decision="DELETE"))
    client.tables["db.claim"] = CoaApiError("GET", "/t", 500, "boom")
    with pytest.raises(CoaApiError, match="boom"):
        _tool(client, "apply_source_review")(source_id="src1", apply=True)


def test_apply_reports_partial_progress_when_a_later_write_fails(cwd):
    client = _source(
        _detail("first", fks=[{"column": "a", "targetTable": "first"}]),
        _detail("second", fks=[{"column": "b", "targetTable": "second"}]),
    )
    client.update_keys_error["db.second"] = CoaApiError("PATCH", "/keys", 500, "COA 500 on second table")
    path = _dump(client)

    def change(doc):
        for t in doc["tables"]:
            t["foreignKeys"][0]["decision"] = "DELETE"

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["dryRun"] is False and out["partial"] is True
    assert out["applied"] == ["keys:first"] and "COA 500 on second table" in out["error"]


_PLAN_STAGES = [
    ("update_source_column_metadata", "meta:col=claim.claim_id"),
    ("update_source_table_metadata", "meta:table=claim"),
    ("update_source_table_keys", "keys:claim"),
    ("review_source_column", "review:col=claim.claim_id=APPROVED"),
    ("review_source_table", "review:claim=APPROVED"),
    ("approve_source", "source=APPROVE"),
]


@pytest.mark.parametrize(
    "failure",
    [
        CoaApiError("PUT", "/x", 500, "COA down"),
        requests.ConnectionError("reset"),
        CallerTokenExpiredError("the caller's token is about to expire"),
    ],
)
@pytest.mark.parametrize("stage", range(len(_PLAN_STAGES)), ids=[m for m, _ in _PLAN_STAGES])
def test_apply_reports_exactly_the_edits_that_landed_when_any_stage_fails(cwd, stage, failure):
    """Every kind of write, in the documented order, and both an API error and a transport error."""
    client = _source(_detail("claim"), errors={_PLAN_STAGES[stage][0]: failure})
    path = _dump(client)

    def everything(doc):
        doc["sourceDecision"] = "APPROVE"
        table = doc["tables"][0]
        table["tableDecision"] = "APPROVE"
        table["metadata"]["description"] = "t"
        table["primaryKey"].update(decision="SET", columns=["claim_id"])
        table["columns"][0].update(decision="APPROVE")
        table["columns"][0]["metadata"]["description"] = "c"

    _edit(path, everything)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["partial"] is True
    assert out["applied"] == [name for _, name in _PLAN_STAGES[:stage]]
    assert isinstance(out["error"], str) and out["error"]


def test_apply_lets_a_programming_error_propagate_instead_of_calling_it_partial(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0].update(tableDecision="APPROVE"))

    def boom(*_a, **_k):
        raise KeyError("bug")

    client.review_source_table = boom  # type: ignore[method-assign]
    with pytest.raises(KeyError):
        _tool(client, "apply_source_review")(source_id="src1", apply=True)


def test_apply_source_review_approves_or_rejects_the_source_last(cwd):
    client = _source(_detail("a"), _detail("b"))
    path = _dump(client)

    def approve(doc):
        doc["sourceDecision"] = "APPROVE"
        for t in doc["tables"]:
            t["tableDecision"] = "APPROVE"

    _edit(path, approve)
    dry = _tool(client, "apply_source_review")(source_id="src1")
    assert dry["dryRun"] is True and "ApproveSource" in dry["plan"] and _writes(client) == []
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert [c[0] for c in _writes(client)] == ["review_source_table", "review_source_table", "approve_source"]
    assert out["applied"][-1] == "source=APPROVE" and out["sourceDecision"] == "APPROVE"

    client.calls.clear()
    _edit(path, lambda d: d.update(sourceDecision="REJECT"))
    _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert [c[0] for c in _writes(client)][-1] == "reject_source"


def test_apply_source_review_refuses_to_approve_the_source_while_a_table_is_kept(cwd):
    client = _source(_detail("a"), _detail("b"))
    path = _dump(client)

    def change(doc):
        doc["sourceDecision"] = "APPROVE"
        doc["tables"][0]["tableDecision"] = "APPROVE"

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and any("no table may be KEEP" in e for e in out["errors"])
    assert client.calls == []


def test_apply_refuses_an_invalid_file_without_calling_coa(cwd):
    client = _source(_detail("claim", fks=[_FK]))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0]["foreignKeys"][0].update(decision="BOGUS"))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and any("BOGUS" in e for e in out["errors"])
    assert client.calls == []


def test_apply_refuses_metadata_the_generated_model_would_refuse_before_any_write(cwd):
    client = _source(_detail("claim"), _detail("policy"))
    path = _dump(client)

    def change(doc):
        doc["tables"][0]["tableDecision"] = "APPROVE"
        doc["tables"][1]["metadata"]["synonyms"] = ["x" * 2000]  # a synonym is at most 1024 characters

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "synonyms" in out["errors"][0]
    assert client.calls == []


def test_apply_refuses_a_file_for_another_namespace(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d.update(namespaceId="OTHER"))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "mismatch" and client.calls == []


def test_apply_table_review_round_trips_one_table(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"))
    _dump_table(client)
    client.calls.clear()
    _edit(_TBL, lambda d: d["tables"][0].update(tableDecision="REJECT"))
    out = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert out["applied"] == ["review:claim=REJECTED"] and "sourceDecision" not in out
    assert [c[0] for c in _writes(client)] == ["review_source_table"]


def test_apply_table_review_refuses_a_source_wide_decision_or_a_second_table(cwd):
    client = _source(_detail("claim"), _detail("policy"))
    _dump_table(client)
    client.calls.clear()
    _edit(_TBL, lambda d: d.update(sourceDecision="APPROVE"))
    bad_decision = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert bad_decision["error"] == "invalid"

    _dump_table(client)
    _edit(_TBL, lambda d: d["tables"].append(dict(d["tables"][0])))
    client.calls.clear()
    two_tables = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert two_tables["error"] == "invalid" and "exactly one table" in two_tables["errors"][0]
    assert client.calls == []


def test_apply_source_review_refuses_a_one_table_file(cwd):
    client = _source(_detail("claim"))
    _dump_table(client)
    _put(_TBL.read_bytes())  # the one-table file, under the name of the source file
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "apply it with apply_table_review" in out["errors"][0]
    assert client.calls == []


def test_apply_table_review_refuses_a_whole_source_file_so_it_cannot_approve_the_source(cwd):
    """Confirming apply_table_review must not let a source-wide file approve the whole source."""
    client = _source(_detail("claim"))
    path = _dump(client)

    def approve(doc):
        doc["sourceDecision"] = "APPROVE"
        doc["tables"][0]["tableDecision"] = "APPROVE"

    _edit(path, approve)
    _TBL.write_bytes(path.read_bytes())  # the whole-source file, under the name of a table file
    out = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert out["error"] == "invalid" and "not a single-table review file" in out["errors"][0]
    assert _tool(client, "apply_source_review")(source_id="src1")["dryRun"] is True
    assert _writes(client) == []


def test_apply_table_review_refuses_a_file_that_describes_another_table(cwd):
    """The confirmed call names a table; the write must go to that table, whatever the file holds."""
    client = _source(_detail("claim"), _detail("policy"))
    _dump_table(client)
    policy = Path(_tool(client, "dump_table_review")(source_id="src1", table_name="policy")["reviewFile"])
    _edit(policy, lambda d: d["tables"][0].update(tableDecision="REJECT"))
    _TBL.write_bytes(policy.read_bytes())  # the policy file under the name of the claim file
    client.calls.clear()
    out = _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert out["error"] == "mismatch" and "db.policy" in out["errors"][0] and "db.claim" in out["errors"][0]
    assert client.calls == []


# --- the gate and the agent -----------------------------------------------------


def test_the_writes_are_gated_and_the_reads_and_dumps_are_not():
    names = {t.tool_name for t in build_table_review_tools(FakeCoaClient(), "ns1")}
    reads = {"list_source_tables", "get_source_table", "dump_source_review", "dump_table_review"}
    assert names - reads == MUTATING_TOOL_NAMES
    assert {t.tool_name for t in build_onboarding_tools(FakeCoaClient(), "ns1")} > MUTATING_TOOL_NAMES


# --- a whole-source approve, stale-key edge cases, plan checks, the apply event ----------


def _approve_everything(doc: dict[str, Any]) -> None:
    doc["sourceDecision"] = "APPROVE"
    for table in doc["tables"]:
        table["tableDecision"] = "APPROVE"


def test_a_source_approve_refuses_a_file_that_leaves_out_a_table_of_the_source(cwd):
    client = _source(_detail("claim"), _detail("policy"))
    path = _dump(client)

    def drop_policy(doc):
        _approve_everything(doc)
        doc["tables"] = [t for t in doc["tables"] if t["name"] == "claim"]

    _edit(path, drop_policy)
    for apply in (False, True):
        out = _tool(client, "apply_source_review")(source_id="src1", apply=apply)
        assert out["error"] == "incomplete" and "db.policy" in out["errors"][0]
    assert not _calls(client, "approve_source", "review_source_table")


def test_a_source_approve_refuses_a_file_with_no_tables(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d.update(tables=[], sourceDecision="APPROVE"))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "incomplete" and not _calls(client, "approve_source")


def test_a_source_approve_refuses_when_coa_could_not_list_every_table(cwd):
    client = FakeCoaClient(
        pages=[{"items": [{"tableId": "db.claim", "name": "claim", "database": "db"}], "skippedAssets": 2}],
        tables={"db.claim": _detail("claim")},
    )
    path = _dump(client)
    _edit(path, _approve_everything)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "incomplete" and "2 of this source's tables" in out["errors"][0]
    assert not _calls(client, "approve_source")


def test_a_source_approve_refuses_when_a_listed_table_has_no_usable_id(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, _approve_everything)
    client.pages = [{"items": [{"tableId": "db.claim", "name": "claim", "database": "db"}, {"name": "orphan"}]}]
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "incomplete" and "1 table(s) are not decided" in out["errors"][0]
    assert not _calls(client, "approve_source")


def test_a_source_reject_needs_no_table_listing(cwd):
    client = _source(_detail("claim"), _detail("policy"))
    path = _dump(client)
    listed = len(client.list_calls)
    _edit(path, lambda d: d.update(sourceDecision="REJECT", tables=d["tables"][:1]))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["applied"] == ["source=REJECT"] and len(client.list_calls) == listed


def _drift(edit, now: dict[str, Any], *, dumped: dict[str, Any] | None = None, apply: bool = False):
    """Dump ``dumped`` (default: a bare claim table), edit the file, change COA to ``now``, then apply."""
    client = _source(dumped or _detail("claim"))
    path = _dump(client)
    _edit(path, edit)
    client.tables["db.claim"] = now
    return _tool(client, "apply_source_review")(source_id="src1", apply=apply)


_KEEP = {"column": "keep_me", "targetTable": "policy", "targetColumn": "id"}
_DROP = {"column": "drop_me", "targetTable": "claim", "targetColumn": "claim_id"}


def _fks(*keys: dict[str, Any]) -> dict[str, Any]:
    return _detail("claim", fks=list(keys))


def test_a_primary_key_only_edit_is_not_stale_when_the_foreign_keys_changed_in_coa(cwd):
    def set_pk(doc):
        doc["tables"][0]["primaryKey"].update(decision="SET", columns=["claim_id"])

    out = _drift(set_pk, _fks(_KEEP, _DROP), dumped=_fks(_KEEP))
    assert out.get("error") is None and out["dryRun"] is True


def test_a_rerun_after_the_planned_keys_landed_is_not_stale(cwd):
    delete = lambda doc: doc["tables"][0]["foreignKeys"][1].update(decision="DELETE")  # noqa: E731
    out = _drift(delete, _fks(_KEEP), dumped=_fks(_KEEP, _DROP))
    assert out.get("error") is None and out["dryRun"] is True


def test_foreign_keys_in_another_order_in_coa_are_not_stale(cwd):
    approve = lambda doc: doc["tables"][0]["foreignKeys"][0].update(decision="APPROVE")  # noqa: E731
    out = _drift(approve, _fks(_DROP, _KEEP), dumped=_fks(_KEEP, _DROP))
    assert out.get("error") is None and out["dryRun"] is True


def test_apply_refuses_a_file_for_another_source(cwd):
    """Writes go to the source in the file, so the file must be the source the call named."""
    client = _source(_detail("claim", fks=[_KEEP]))
    path = _dump(client)
    _edit(path, lambda d: d.update(sourceId="other"))
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "mismatch" and "other" in out["errors"][0] and client.calls == []


def test_apply_refuses_a_key_body_the_model_would_refuse_before_any_write(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)

    def bad(doc):
        table = doc["tables"][0]
        table["metadata"]["description"] = "a new description"
        table["primaryKey"].update(decision="SET", columns=[""])

    _edit(path, bad)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and not _calls(client, "update_source_table_metadata")


def _dotdot_table_id(table):
    table["tableId"] = ".."


def _dotdot_column_name(table):
    table["columns"][0]["name"] = ".."


def _edit_table_metadata(table):
    table["metadata"].update(description="a new description")


def _edit_primary_key(table):
    table["primaryKey"].update(decision="SET", columns=["claim_id"])


def _edit_table_decision(table):
    table.update(tableDecision="APPROVE")


def _edit_column_decision(table):
    table["columns"][0].update(decision="APPROVE")


def _edit_column_metadata(table):
    table["columns"][0]["metadata"].update(description="a new description")


@pytest.mark.parametrize(
    ("break_id", "edit"),
    [
        (_dotdot_table_id, _edit_table_metadata),
        (_dotdot_table_id, _edit_primary_key),
        (_dotdot_table_id, _edit_table_decision),
        (_dotdot_table_id, _edit_column_decision),
        (_dotdot_table_id, _edit_column_metadata),
        (_dotdot_column_name, _edit_column_decision),
        (_dotdot_column_name, _edit_column_metadata),
    ],
)
def test_apply_refuses_an_id_that_cannot_be_a_path_segment_before_any_write(cwd, break_id, edit):
    client = _source(_detail("claim"))
    path = _dump(client)

    def bad(doc):
        table = doc["tables"][0]
        edit(table)
        break_id(table)

    _edit(path, bad)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "'..'" in " ".join(out["errors"])
    assert not _calls(client, "update_source_table_metadata", "update_source_table_keys", "review_source_table")


def test_an_apply_logs_one_event_with_counts_only_and_a_dry_run_logs_none(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, lambda d: d["tables"][0].update(tableDecision="APPROVE"))
    with capture_logs() as logs:
        _tool(client, "apply_source_review")(source_id="src1")
    assert [e for e in logs if e["event"] == "review_apply_finished"] == []
    with capture_logs() as logs:
        _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert [e for e in logs if e["event"] == "review_apply_finished"] == [
        {
            "event": "review_apply_finished",
            "tool": "apply_source_review",
            "applied_count": 1,
            "namespace_id": "ns1",
            "source_id": "src1",
            "log_level": "info",
        }
    ]


def test_a_partial_apply_of_a_table_file_logs_the_tool_and_that_it_was_partial(cwd):
    client = _source(_detail("claim", fks=[_FK]))
    client.update_keys_error["db.claim"] = CoaApiError("PATCH", "/keys", 500, "boom")
    _dump_table(client)
    _edit(_TBL, lambda d: d["tables"][0]["foreignKeys"][0].update(decision="DELETE"))
    with capture_logs() as logs:
        _tool(client, "apply_table_review")(source_id="src1", table_id="db.claim", apply=True)
    assert [e for e in logs if e["event"] == "review_apply_finished"] == []
    events = [e for e in logs if e["event"] == "review_apply_partial"]
    assert [(e["tool"], e["applied_count"], e["source_id"], e["log_level"]) for e in events] == [
        ("apply_table_review", 0, "src1", "warning")
    ]


def test_a_listing_failure_during_a_whole_source_approve_writes_nothing(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, _approve_everything)
    client.pages = [CoaApiError("GET", "/tables", 500, "listing down")]
    with pytest.raises(CoaApiError, match="listing down"):
        _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert not _calls(client, "review_source_table", "approve_source")


# --- what changed in COA since the dump, and the checks COA would refuse ------------


def _describe(doc):
    doc["tables"][0]["metadata"]["description"] = "a new description"


def _set_pk(doc):
    doc["tables"][0]["primaryKey"].update(decision="SET", columns=["other"])


def _drifted_columns(*names: str) -> dict[str, Any]:
    return _detail("claim", columns=[{"name": n, "dataType": "int", "reviewStatus": "PENDING_REVIEW"} for n in names])


@pytest.mark.parametrize(
    ("edit", "now", "why"),
    [
        (_describe, _drifted_columns("claim_id", "added"), "columns changed"),
        (_describe, _drifted_columns(), "columns changed"),
        (_describe, _detail("claim", reviewStatus="APPROVED"), "review status is now APPROVED"),
        (_describe, _detail("claim", reviewStatus="REJECTED"), "REJECTED in COA"),
        (_set_pk, _detail("claim", primaryKey={"columns": ["moved"]}), "primary key changed"),
        (_set_pk, _detail("claim", foreignKeys=[{"column": "a", "targetTable": "b"}], primaryKey=None), "primary key"),
    ],
    ids=["column-added", "column-removed", "status-changed", "rejected-since", "pk-changed", "pk-removed"],
)
def test_apply_refuses_a_table_that_drifted_in_coa_since_the_dump(cwd, edit, now, why):
    out = _drift(edit, now, apply=True)
    assert out["error"] == "stale" and why in out["errors"][0] and "claim" in out["errors"][0]


def test_apply_refuses_a_primary_key_that_appeared_in_coa_since_a_dump_of_a_keyless_table(cwd):
    out = _drift(_set_pk, _detail("claim", primaryKey={"columns": ["added"]}), dumped=_detail("claim", primaryKey=None))
    assert out["error"] == "stale" and "primary key changed" in out["errors"][0]


@pytest.mark.parametrize(
    ("edit", "now"),
    [
        (_set_pk, _detail("claim", primaryKey={"columns": ["other"]})),  # the planned key already landed
        (lambda d: d["tables"][0].update(tableDecision="APPROVE"), _detail("claim", reviewStatus="APPROVED")),
        (lambda d: d["tables"][0].update(tableDecision="REJECT"), _detail("claim", reviewStatus="REJECTED")),
    ],
    ids=["pk-landed", "approved-landed", "rejected-landed"],
)
def test_a_rerun_after_the_planned_edit_landed_is_not_stale(cwd, edit, now):
    out = _drift(edit, now)
    assert out.get("error") is None and out["dryRun"] is True


def test_apply_repoints_to_a_qualified_table_name(cwd):
    client = _source(_detail("claim", fks=[_FK]), _detail("policy"), _detail("other"))
    path = _dump(client)

    def change(doc):
        claim = next(t for t in doc["tables"] if t["name"] == "claim")
        claim["foreignKeys"][0].update(decision="REPOINT", repointTarget="db.other.other_id")

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out.get("error") is None, out
    sent = _calls(client, "update_source_table_keys")[0][2]["body"]["foreignKeys"]
    assert [(fk["targetTable"], fk["targetColumn"]) for fk in sent] == [("db.other", "other_id")]


@pytest.mark.parametrize("what", ["table", "column"])
def test_apply_refuses_edits_to_a_table_or_column_the_file_records_as_rejected(cwd, what):
    rejected = {"name": "claim_id", "dataType": "int", "reviewStatus": "REJECTED"}
    client = _source(_detail("claim", **({"reviewStatus": "REJECTED"} if what == "table" else {"columns": [rejected]})))
    path = _dump(client)

    def edit(doc):
        table = doc["tables"][0]
        (table if what == "table" else table["columns"][0])["metadata"]["description"] = "a new description"

    _edit(path, edit)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "REJECTED" in out["errors"][0]
    assert client.calls == []


def test_apply_refuses_to_approve_a_column_of_a_table_the_file_rejects(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)

    def change(doc):
        doc["tables"][0]["tableDecision"] = "REJECT"
        doc["tables"][0]["columns"][0]["decision"] = "APPROVE"

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "cannot approve a column" in out["errors"][0]
    assert client.calls == []


def test_apply_refuses_ids_longer_than_coa_accepts(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)

    def change(doc):
        doc["tables"][0]["tableId"] = "t" * 600
        doc["tables"][0]["columns"][0]["name"] = "c" * 300

    _edit(path, change)
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "invalid" and "longer than COA accepts" in " ".join(out["errors"])
    assert client.calls == []


def test_a_source_approve_refuses_when_the_listing_never_finished(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, _approve_everything)
    client.pages = [{"items": [{"tableId": "db.claim", "name": "claim", "database": "db"}], "nextToken": "STUCK"}]
    client.list_calls.clear()
    out = _tool(client, "apply_source_review")(source_id="src1", apply=True)
    assert out["error"] == "incomplete" and "did not finish" in out["errors"][0]
    assert not _calls(client, "approve_source")


def test_a_refused_apply_logs_the_reason_and_the_ids_only(cwd):
    client = _source(_detail("claim"))
    path = _dump(client)
    _edit(path, _describe)
    client.tables["db.claim"] = _detail("claim", reviewStatus="APPROVED")
    with capture_logs() as logs:
        _tool(client, "apply_source_review")(source_id="src1")
        _tool(client, "apply_source_review")(source_id="nope")
        _tool(client, "apply_source_review")(source_id="..")
        _tool(client, "apply_table_review")(source_id="src1", table_id="..")
    refused = [e for e in logs if e["event"] == "review_apply_refused"]
    assert [(e["tool"], e["reason"], e["namespace_id"], e["source_id"], e["log_level"]) for e in refused] == [
        ("apply_source_review", "stale", "ns1", "src1", "info"),
        ("apply_source_review", "not_found", "ns1", "nope", "info"),
        ("apply_source_review", "invalid", "ns1", "..", "info"),
        ("apply_table_review", "invalid", "ns1", "src1", "info"),
    ]


def test_update_table_keys_says_it_replaces_the_whole_foreign_key_list():
    assert "REPLACES" in _tool(FakeCoaClient(), "update_table_keys").tool_spec["description"]
