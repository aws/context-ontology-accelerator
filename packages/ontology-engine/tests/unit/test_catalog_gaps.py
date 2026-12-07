# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""What a mapping reads that the approved source catalog does not have: tables, and columns of the tables it has.

The UAT dropped a mapped column from a source after deploy: Checks said every mapped table was in
the catalog, and a publish wrote a ``vkg/schema.sql`` without the column, which Ontop validates the
mapping against.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from coa_common.constants import VOCAB_URI
from coa_ontology import proposals
from coa_ontology.inducer.services.data_catalog import CatalogColumn, CatalogTable
from coa_ontology.proposals import (
    SchemaSqlCoverageError,
    _mapping_columns,
    _tables_to_h2_ddl,
    _template_columns,
)
from coa_ontology.versions import catalog_gaps, publish, storage
from rdflib import Graph

pytestmark = pytest.mark.unit

NS = "ns-1"
ONTO = "https://example.com/onto"
EX = f"{ONTO}#"
MEMBER, CLUB = f"{EX}Member", f"{EX}Club"
HOME_STATE, NAME, OF_CLUB = f"{EX}member_homeState", f"{EX}member_name", f"{EX}member_club"

TTL = f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<{ONTO}> a owl:Ontology .
<{MEMBER}> a owl:Class ; rdfs:label "Member" .
<{CLUB}> a owl:Class ; rdfs:label "Club" .
<{HOME_STATE}> a owl:DatatypeProperty ; rdfs:label "home state" ; rdfs:domain <{MEMBER}> .
<{NAME}> a owl:DatatypeProperty ; rdfs:label "name" ; rdfs:domain <{MEMBER}> .
<{OF_CLUB}> a owl:ObjectProperty ; rdfs:label "club" ; rdfs:domain <{MEMBER}> ; rdfs:range <{CLUB}> .
"""
# As the inducer writes it: quoted names, a template subject, a join to another map.
MAPPING = f"""@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix coa: <{VOCAB_URI}> .
<{EX}MemberMap> a rr:TriplesMap ; coa:datasourceId "ds-1" ;
    rr:logicalTable [ rr:tableName "\\"member\\"" ] ;
    rr:subjectMap [ rr:class <{MEMBER}> ; rr:template "{EX}member/{{\\"member_id\\"}}" ] ;
    rr:predicateObjectMap [ rr:predicate <{HOME_STATE}> ; rr:objectMap [ rr:column "\\"home_state\\"" ] ] ,
        [ rr:predicate <{NAME}> ; rr:objectMap [ rr:column "\\"name\\"" ] ] ,
        [ rr:predicate <{OF_CLUB}> ; rr:objectMap [ rr:parentTriplesMap <{EX}ClubMap> ;
            rr:joinCondition [ rr:child "\\"club_id\\"" ; rr:parent "\\"id\\"" ] ] ] .
<{EX}ClubMap> a rr:TriplesMap ; coa:datasourceId "DS#ds-1" ;
    rr:logicalTable [ rr:tableName "\\"club\\"" ] ;
    rr:subjectMap [ rr:class <{CLUB}> ; rr:template "{EX}club/{{\\"id\\"}}" ] .
"""
HOME_STATE_GAP = {"table": "member", "column": "home_state", "iris": [HOME_STATE]}


def _table(name: str, *columns: str) -> CatalogTable:
    return CatalogTable(
        id=f"db.{name}",
        name=name,
        fullyQualifiedName=f"db.{name}",
        columns=[CatalogColumn(name=c, dataType="STRING") for c in columns],
    )


@pytest.fixture
def catalog() -> Iterator[SimpleNamespace]:
    """The approved catalog the fake reader serves for every datasource, as ``table -> columns``; tests edit it."""
    tables = {"member": ["member_id", "name", "club_id", "home_state"], "club": ["id"]}
    fetched: list[str] = []

    def fetch(config, datasource_id, *, namespace):
        fetched.append(datasource_id)
        columns = {t: [{"name": c, "type": "STRING"} for c in cols] for t, cols in tables.items()}
        return {"databases": [{"name": "db", "tables": [{"name": t, "columns": c} for t, c in columns.items()]}]}

    with patch("coa_ontology.induce_catalog.fetch_datasource_catalog", side_effect=fetch):
        yield SimpleNamespace(tables=tables, fetched=fetched)


def catalog_reads_ended() -> None:
    """Return once no catalog read of the version detail runs: a read frees its thread after it kept its answer."""
    taken = [catalog_gaps._FREE_THREADS.acquire(timeout=5) for _ in range(catalog_gaps.CATALOG_READ_THREADS)]
    for _ in range(sum(taken)):
        catalog_gaps._FREE_THREADS.release()
    assert all(taken), "a catalog read did not end"


@pytest.fixture(autouse=True)
def _fresh_check(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Each test reads the catalog afresh, and no read of one test outlives it to answer for the next."""
    monkeypatch.setattr(catalog_gaps, "_CACHE", {})
    yield
    catalog_reads_ended()


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> SimpleNamespace:
    """The clock that ages the version detail's answers; a test moves ``now`` on."""
    clock = SimpleNamespace(now=1_000.0)
    monkeypatch.setattr(catalog_gaps, "_clock", lambda: clock.now)
    return clock


# ── Which columns a mapping reads ───────────────────────────────────────────


@pytest.mark.parametrize(
    ("template", "columns"),
    [
        ('m/{"member_id"}', ['"member_id"']),
        ("m/{a}/{b}", ["a", "b"]),
        (r"m/\{literal\}/{id}", ["id"]),  # escaped braces open no placeholder
        (r"m/{odd\}name}", ["odd}name"]),  # an escaped brace inside one belongs to the name
        ("no placeholder", []),
    ],
)
def test_template_placeholders_are_the_columns_a_template_reads(template, columns):
    assert _template_columns(template) == columns


def test_the_columns_of_each_table_come_with_the_terms_that_read_them():
    assert _mapping_columns(Graph().parse(data=MAPPING, format="turtle")) == {
        '"member"': {
            "member_id": {MEMBER},
            "home_state": {HOME_STATE},
            "name": {NAME},
            "club_id": {OF_CLUB},  # the join's child column, from the referencing map's table
        },
        '"club"': {"id": {CLUB, OF_CLUB}},  # the join's parent column, from the parent map's table
    }


def test_predicate_and_graph_maps_and_qualified_tables_are_read_too():
    mapping = f"""@prefix rr: <http://www.w3.org/ns/r2rml#> .
<{EX}M> rr:logicalTable [ rr:tableName "\\"crm\\".\\"member\\"" ] ;
    rr:subjectMap [ rr:class <{MEMBER}> ; rr:column "\\"iri\\"" ; rr:graphMap [ rr:template "g/{{tenant}}" ] ] ;
    rr:predicateObjectMap [ rr:predicateMap [ rr:constant <{NAME}> ] ; rr:objectMap [ rr:column "nick" ] ;
        rr:graphMap [ rr:column "\\"source\\"" ] ] .
"""
    assert _mapping_columns(Graph().parse(data=mapping, format="turtle")) == {
        '"crm"."member"': {"iri": {MEMBER}, "tenant": {MEMBER}, "nick": {NAME}, "source": {NAME}}
    }


# ── The schema.sql coverage rule ────────────────────────────────────────────


def _ddl(tables: list[CatalogTable], mapping: str = MAPPING) -> str:
    graph = Graph().parse(data=mapping, format="turtle")
    return _tables_to_h2_ddl(tables, proposals._table_names_of(graph), mapping_columns=_mapping_columns(graph))


def test_a_mapped_column_the_catalog_table_lacks_is_a_coverage_error():
    with pytest.raises(SchemaSqlCoverageError, match="member.home_state") as exc:
        _ddl([_table("member", "member_id", "name", "club_id"), _table("club", "id")])
    assert exc.value.missing == [] and exc.value.missing_columns == [HOME_STATE_GAP]


def test_every_mapped_column_declared_is_no_error():
    ddl = _ddl([_table("member", "member_id", "name", "club_id", "home_state"), _table("club", "id")])
    assert 'CREATE TABLE IF NOT EXISTS "member" (' in ddl


def test_columns_compare_without_quotes_case_or_surrounding_spaces():
    """Never stricter than the VKG: a column the mapping writes in another case is not refused."""
    _ddl([_table("member", "Member_ID", "NAME ", "club_id", "Home_State"), _table("club", "ID")])


def test_a_literal_declared_through_the_bare_name_fallback_is_checked_against_that_tables_columns():
    mapping = f"""@prefix rr: <http://www.w3.org/ns/r2rml#> .
<{EX}A> rr:logicalTable [ rr:tableName "\\"a\\".\\"member\\"" ] ; rr:subjectMap [ rr:template "a/{{name}}" ] .
<{EX}B> rr:logicalTable [ rr:tableName "\\"b\\".\\"member\\"" ] ;
    rr:predicateObjectMap [ rr:predicate <{HOME_STATE}> ; rr:objectMap [ rr:column "home_state" ] ] .
"""
    with pytest.raises(SchemaSqlCoverageError) as exc:
        _ddl([_table("member", "name")], mapping)
    assert exc.value.missing_columns == [{"table": "b.member", "column": "home_state", "iris": [HOME_STATE]}]


def test_a_missing_table_is_named_once_and_its_columns_are_not_listed():
    with pytest.raises(SchemaSqlCoverageError) as exc:
        _ddl([_table("member", "member_id", "name", "club_id")])
    assert exc.value.missing == ['"club"'] and exc.value.missing_columns == [HOME_STATE_GAP]


def test_what_induction_maps_from_a_catalog_passes_against_that_catalog():
    """No false refusal of what induction writes: key templates, joins on composite keys, every attribute."""
    from coa_ontology.induce_catalog import _catalog_to_tables
    from coa_ontology.inducer.strategies.table_to_ontology import TableToOntologyStrategy

    fixture = Path(__file__).parents[1] / "fixtures" / "data-catalog" / "sample_data" / "pc_insurance.json"
    (source,) = json.loads(fixture.read_text())["sources"]  # the insurance catalog a mock datasource reads
    tables = [CatalogTable(**{**row, "datasourceId": source["datasourceId"]}) for row in _catalog_to_tables(source)]
    mapping = TableToOntologyStrategy().build_r2rml(f"{EX}", tables, {t.name for t in tables}, Graph())
    columns = _mapping_columns(mapping)
    assert len(columns) == len(tables) == 13
    assert any(len(cs) > 5 for cs in columns.values())
    assert _tables_to_h2_ddl(tables, proposals._table_names_of(mapping), mapping_columns=columns)


def test_without_the_mapped_columns_only_tables_are_checked():
    assert _tables_to_h2_ddl([_table("member", "member_id")], {'"member"'})


def test_schema_sql_generation_reads_the_columns_from_the_mapping_it_is_given(catalog):
    catalog.tables["member"].remove("home_state")
    with pytest.raises(SchemaSqlCoverageError) as exc:
        proposals._generate_schema_sql(NS, ONTO, MAPPING, extra_datasource_ids=["ds-1"], scan_accepted=False)
    assert exc.value.missing_columns == [HOME_STATE_GAP]


# ── catalog_gaps: the shared rule ───────────────────────────────────────────


def test_catalog_gaps_lists_the_missing_tables_and_columns(catalog):
    assert catalog_gaps.catalog_gaps(NS, ONTO, MAPPING, {"ds-1"}) == catalog_gaps.CatalogGaps()
    catalog.tables["member"].remove("home_state")
    del catalog.tables["club"]
    gaps = catalog_gaps.catalog_gaps(NS, ONTO, MAPPING, {"ds-1"})
    assert gaps == catalog_gaps.CatalogGaps(tables=['"club"'], columns=[HOME_STATE_GAP])


def test_catalog_gaps_raises_when_the_catalog_cannot_be_read():
    with (
        patch("coa_ontology.induce_catalog.fetch_datasource_catalog", side_effect=RuntimeError("DataZone down")),
        pytest.raises(proposals.SchemaSqlGenerationError),
    ):
        catalog_gaps.catalog_gaps(NS, ONTO, MAPPING, {"ds-1"})


# ── The version detail's catalogGaps ───────────────────────────────────────


def _publish(mapping: str = MAPPING) -> int:
    return publish.publish_version(
        publish.PublishRequest(
            namespace=NS,
            ontology_id=ONTO,
            ontology_turtle=TTL,
            r2rml_turtle=mapping,
            source_proposal_id="p-1",
            created_by="alice",
        )
    )


def test_a_version_published_before_a_column_was_dropped_reports_it(versions_aws, catalog, clock):
    version = _publish()
    manifest = storage.read_manifest(NS, version)
    assert catalog_gaps.version_catalog_gaps(NS, version, manifest) == {"missingTables": [], "missingColumns": []}
    catalog.tables["member"].remove("home_state")
    catalog.fetched.clear()
    clock.now += 5  # a check reads the catalog again once the last read's answer is five seconds old
    assert catalog_gaps.version_catalog_gaps(NS, version, manifest) == {
        "missingTables": [],
        "missingColumns": [HOME_STATE_GAP],
    }
    # The version's own mapping, and the datasources its maps name (once each, without their prefix).
    assert catalog.fetched == ["ds-1"]


def test_a_version_without_a_mapping_has_no_catalog_gaps(versions_aws, catalog):
    version = _publish(mapping="")
    assert catalog_gaps.version_catalog_gaps(NS, version, storage.read_manifest(NS, version)) is None
    assert catalog.fetched == []


def test_a_version_whose_mapping_maps_no_table_has_no_catalog_gaps(versions_aws, catalog):
    version = _publish(mapping=f'<{EX}x> <{EX}y> "z" .\n')
    assert catalog_gaps.version_catalog_gaps(NS, version, storage.read_manifest(NS, version)) is None
    assert catalog.fetched == []


_UNCHECKED = {
    "missingTables": [],
    "missingColumns": [],
    "error": "The source catalog could not be checked.",
    "errorCode": "CATALOG_UNREADABLE",
}


def test_a_catalog_that_cannot_be_read_is_reported_with_a_fixed_message(versions_aws, catalog, caplog):
    version = _publish()
    with (
        patch("coa_ontology.induce_catalog.fetch_datasource_catalog", side_effect=RuntimeError("DataZone at dz-1")),
        caplog.at_level(logging.WARNING, logger="versions.catalog_gaps"),
    ):
        gaps = catalog_gaps.version_catalog_gaps(NS, version, storage.read_manifest(NS, version))
    assert gaps == _UNCHECKED
    assert "could not be checked" in caplog.text and "dz-1" not in str(gaps)


def test_a_catalog_read_that_runs_over_the_cap_is_reported_unchecked(monkeypatch, caplog):
    release, done = threading.Event(), threading.Event()

    def slow(*args):
        release.wait(5)
        done.set()
        return catalog_gaps.CatalogGaps()

    monkeypatch.setattr(catalog_gaps, "CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(catalog_gaps, "_of_version", slow)
    manifest = {"ontologyId": ONTO, "files": {"mappings.r2rml": {"sha256": "x", "bytes": 1}}}
    try:
        with caplog.at_level(logging.WARNING, logger="versions.catalog_gaps"):
            gaps = catalog_gaps.version_catalog_gaps(NS, 1, manifest)
    finally:
        release.set()
    assert gaps == _UNCHECKED
    assert "was not checked within 0.05s" in caplog.text
    assert done.wait(5)


def test_the_cap_is_eight_seconds():
    assert catalog_gaps.CHECK_TIMEOUT_SECONDS == 8.0


# ── What one caller's checks cost the engine ───────────────────────────────

_MANIFEST = {"ontologyId": ONTO, "files": {"mappings.r2rml": {"sha256": "x", "bytes": 1}}}
_NO_GAPS = {"missingTables": [], "missingColumns": []}


def _counted_reads(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, int]]:
    """Each read the checks start, as (namespace, version); a read finds one missing table named after both."""
    reads: list[tuple[str, int]] = []

    def read(namespace: str, version: int, ontology_id: str) -> catalog_gaps.CatalogGaps:
        reads.append((namespace, version))
        return catalog_gaps.CatalogGaps(tables=[f'"{namespace}_v{version}"'])

    monkeypatch.setattr(catalog_gaps, "_of_version", read)
    return reads


def test_a_check_while_every_catalog_read_thread_is_busy_answers_at_once(monkeypatch, caplog):
    """A check queued behind 4 reads that ran long waited out the whole cap on a request thread, which every
    engine route shares, and then failed even though its own read was fast."""
    release, running, started = threading.Event(), threading.Semaphore(0), []

    def read(namespace: str, version: int, ontology_id: str) -> catalog_gaps.CatalogGaps:
        started.append(version)
        if version < 5:  # a wide source, read until the test releases it
            running.release()
            release.wait(5)
        return catalog_gaps.CatalogGaps()

    monkeypatch.setattr(catalog_gaps, "CHECK_TIMEOUT_SECONDS", 2.0)
    monkeypatch.setattr(catalog_gaps, "_of_version", read)
    answers: dict[int, Any] = {}

    def check(version: int) -> None:
        answers[version] = catalog_gaps.version_catalog_gaps(NS, version, _MANIFEST)

    checks = [threading.Thread(target=check, args=(version,)) for version in range(1, 5)]
    for thread in checks:
        thread.start()
    try:
        assert all(running.acquire(timeout=5) for _ in checks)
        began = time.monotonic()
        with caplog.at_level(logging.WARNING, logger="versions.catalog_gaps"):
            busy = catalog_gaps.version_catalog_gaps(NS, 5, _MANIFEST)
        waited = time.monotonic() - began
    finally:
        release.set()
        for thread in checks:
            thread.join(5)
    assert busy == _UNCHECKED and waited < 0.5 and 5 not in started
    assert "v5 was not checked: the 4 catalog read threads are busy" in caplog.text
    assert answers == {version: _NO_GAPS for version in range(1, 5)}
    assert catalog_gaps.version_catalog_gaps(NS, 5, _MANIFEST) == _NO_GAPS  # its answer was not kept


@pytest.mark.parametrize(
    ("first", "then"),
    [
        # A re-scan dropped a mapped table after the version page's check, and the deploy dialog, the only warning
        # before a deploy, opened half a minute later showed no gap: it got that check's answer, kept for a minute.
        ([], ['"member"']),
        # One GetAsset that failed made its table read as missing, and every check of the next minute got that
        # gap, so each deploy dialog asked for an acknowledgement although the catalog had the table.
        (['"member"'], []),
    ],
)
def test_a_version_checked_a_few_seconds_ago_is_answered_without_a_read(monkeypatch, clock, first, then):
    """Every open of the Versions tab, an active version's page or the deploy dialog read the whole catalog again:
    one DataZone search per 50 assets and one read per table. Their checks of a few seconds share a read."""
    catalog, reads = {"missing": first}, []

    def read(namespace: str, version: int, ontology_id: str) -> catalog_gaps.CatalogGaps:
        reads.append(version)
        return catalog_gaps.CatalogGaps(tables=list(catalog["missing"]))

    monkeypatch.setattr(catalog_gaps, "_of_version", read)
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == {"missingTables": first, "missingColumns": []}
    catalog["missing"] = then
    clock.now += 4
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST)["missingTables"] == first and reads == [1]
    clock.now += 1  # five seconds after the read
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST)["missingTables"] == then and reads == [1, 1]


def test_a_kept_answer_is_never_one_of_another_namespace_version_or_mapping(monkeypatch):
    reads = _counted_reads(monkeypatch)
    other_mapping = {**_MANIFEST, "files": {"mappings.r2rml": {"sha256": "y", "bytes": 1}}}
    asked = [("ns-1", 1, _MANIFEST), ("ns-2", 1, _MANIFEST), ("ns-1", 2, _MANIFEST), ("ns-1", 1, other_mapping)]
    answers = [catalog_gaps.version_catalog_gaps(ns, version, manifest) for ns, version, manifest in asked]
    assert [a["missingTables"] for a in answers] == [['"ns-1_v1"'], ['"ns-2_v1"'], ['"ns-1_v2"'], ['"ns-1_v1"']]
    assert reads == [("ns-1", 1), ("ns-2", 1), ("ns-1", 2), ("ns-1", 1)]
    assert catalog_gaps.version_catalog_gaps("ns-2", 1, _MANIFEST)["missingTables"] == ['"ns-2_v1"']
    assert len(reads) == 4


def test_an_unreadable_catalog_is_answered_again_for_a_few_seconds_only(monkeypatch, clock):
    reads: list[int] = []

    def read(namespace: str, version: int, ontology_id: str) -> catalog_gaps.CatalogGaps:
        reads.append(version)
        raise RuntimeError("DataZone down")

    monkeypatch.setattr(catalog_gaps, "_of_version", read)
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == _UNCHECKED
    clock.now += 4
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == _UNCHECKED and reads == [1]
    clock.now += 1  # five seconds after the failed read
    monkeypatch.setattr(catalog_gaps, "_of_version", lambda *args: catalog_gaps.CatalogGaps())
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == _NO_GAPS


def test_a_read_that_ran_over_the_cap_answers_the_next_check(monkeypatch):
    """A wide source's read outlives the check that started it: its answer serves the next check, which reads none."""
    release, reads = threading.Event(), []

    def slow(namespace: str, version: int, ontology_id: str) -> catalog_gaps.CatalogGaps:
        reads.append(version)
        release.wait(5)
        return catalog_gaps.CatalogGaps(tables=['"club"'])

    monkeypatch.setattr(catalog_gaps, "CHECK_TIMEOUT_SECONDS", 0.05)
    monkeypatch.setattr(catalog_gaps, "_of_version", slow)
    try:
        assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == _UNCHECKED
    finally:
        release.set()
    catalog_reads_ended()
    assert catalog_gaps.version_catalog_gaps(NS, 1, _MANIFEST) == {"missingTables": ['"club"'], "missingColumns": []}
    assert reads == [1]
