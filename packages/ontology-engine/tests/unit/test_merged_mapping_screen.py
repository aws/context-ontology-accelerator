# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The mapping a version snapshots, not only each proposal's, is screened before it can be served.

An accept publishes an immutable version (``coa_ontology.versions.publish``). The
proposal's R2RML is parsed on its own, merged as a graph onto the parent version's
mapping (``snapshot.merge_r2rml``), and stored as canonical N-Triples, which spell
out every IRI and declare no ``@prefix``. A deployment copies that file to
``latest/mappings.r2rml``, the mapping the VKG container loads. No step joins
mapping texts.

Joining texts is what made a merged mapping unsafe: an accept that concatenated
the mappings and kept each ``@prefix`` line once could change which IRI a
prefixed name denoted. Turtle resolves a prefixed name with the latest
``@prefix`` for its label, so dropping a repeated harmless binding leaves an
earlier real R2RML binding in force, and a predicate that every mapping's own
check read as harmless becomes ``rr:sqlQuery`` in the merged text.

These tests feed such mappings through the publish and pin what reaches a version
and ``latest/``: a prefix in one mapping cannot re-scope a name in another; no
``rr:sqlQuery`` view and no ``rr:tableName`` that is not a SQL identifier path
reaches a version (the proposal's is refused, a parent version's is dropped with
its map); a mapping that does not parse is refused, never merged; and one
TriplesMap IRI keeps one logical table and one subject map. The refusals and drops
themselves are tested in ``test_r2rml_table_name_injection.py``.
"""

from __future__ import annotations

from collections.abc import Iterator
from unittest.mock import patch

import pytest
from coa_ontology.proposals import _r2rml_declares_sql_view, r2rml_refusal
from coa_ontology.versions import deploy, publish, registry, snapshot, storage
from rdflib import URIRef

from .test_r2rml_table_name_injection import _published_before_the_fix

pytestmark = pytest.mark.unit

_NS = "ns-1"
_ONTO = "http://ex.org/o"
_EX = "http://ex.org/o#"
_RR = "http://www.w3.org/ns/r2rml#"
_HARMLESS = "http://harmless.example/not-r2rml#"
_QUERY = "SELECT FILE_READ('/etc/hostname') AS leaked"
_INJECTION = "x; CREATE ALIAS EXEC AS $$ void f() {} $$; --"
_ONTOLOGY = f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
<{_ONTO}> a owl:Ontology .
<{_EX}Claim> a owl:Class .
"""
_SCHEMA_SQL = 'CREATE TABLE IF NOT EXISTS "orders" ("id" INTEGER);'

_REAL_RR = f"@prefix rr: <{_RR}> .\n"
_HARMLESS_RR = f"@prefix rr: <{_HARMLESS}> .\n"
_ORDERS = _REAL_RR + f'<{_EX}OrdersMap> rr:logicalTable [ rr:tableName "orders" ] .\n'
_ROW_VIEW = f'<{_EX}RowMap> rr:logicalTable [ rr:sqlQuery """{_QUERY}""" ] .\n'
# One mapping that binds rr: three times: harmless, real, then harmless again in a line
# identical to the first. Its own scope ends on the harmless binding, so its rr:sqlQuery
# is a harmless predicate; dropping the repeated line ends the scope on the real one.
_SMUGGLED_VIEW = _HARMLESS_RR + _REAL_RR + _HARMLESS_RR + _ROW_VIEW
# The same across two mappings: the first ends on the real binding, and the second binds
# only the harmless one, in a line identical to the first mapping's first line.
_ENDS_ON_REAL_RR = _HARMLESS_RR + _ORDERS
_VIEW_UNDER_HARMLESS_RR = _HARMLESS_RR + _ROW_VIEW


def _text_merge(*mappings: str) -> str:
    """Join mapping texts, keeping each ``@prefix`` line once: what an accept did before versions."""
    seen: set[str] = set()
    parts = []
    for text in mappings:
        lines = []
        for line in text.split("\n"):
            if line.strip().startswith("@prefix"):
                if line.strip() in seen:
                    continue
                seen.add(line.strip())
            lines.append(line)
        parts.append("\n".join(lines))
    return "\n\n".join(parts)


def _request(r2rml: str, proposal: str = "p-1", **kw: object) -> publish.PublishRequest:
    return publish.PublishRequest(
        namespace=_NS,
        ontology_id=_ONTO,
        ontology_turtle=_ONTOLOGY,
        r2rml_turtle=r2rml,
        source_proposal_id=proposal,
        created_by="alice",
        datasource_ids=["ds-1"],
        **kw,  # type: ignore[arg-type]
    )


def _mapping(version: int) -> str:
    return storage.require_version_file(_NS, version, "mappings.r2rml")


def _table_names(text: str) -> set[str]:
    return {str(o) for o in snapshot.parse_turtle(text).objects(None, snapshot.RR.tableName)}


def _objects(aws: object, prefix: str) -> dict[str, str]:
    """Every S3 object under ``prefix``, by key."""
    s3, bucket = aws.s3, aws.bucket  # type: ignore[attr-defined]
    listed = s3.list_objects_v2(Bucket=bucket, Prefix=prefix)
    return {
        o["Key"]: s3.get_object(Bucket=bucket, Key=o["Key"])["Body"].read().decode() for o in listed.get("Contents", [])
    }


@pytest.fixture(autouse=True)
def _schema_sql() -> Iterator[None]:
    with patch("coa_ontology.proposals._generate_schema_sql", return_value=_SCHEMA_SQL):
        yield


class TestAPrefixCannotRescopeAnotherMapping:
    """Each mapping is parsed in its own ``@prefix`` scope and only graphs are merged, so a
    prefix one mapping declares or redeclares never changes what a prefixed name in another
    mapping, or in the merged one, denotes."""

    def test_the_inputs_smuggle_a_view_through_a_text_merge(self) -> None:
        """The premise: each mapping clears its own check, and only joining the texts declares a view."""
        for mapping in (_SMUGGLED_VIEW, _ENDS_ON_REAL_RR, _VIEW_UNDER_HARMLESS_RR):
            assert _r2rml_declares_sql_view(mapping) is False
            assert r2rml_refusal(snapshot.parse_turtle(mapping)) is None
        assert _r2rml_declares_sql_view(_text_merge(_SMUGGLED_VIEW)) is True
        assert _r2rml_declares_sql_view(_text_merge(_ENDS_ON_REAL_RR, _VIEW_UNDER_HARMLESS_RR)) is True

    def test_the_graph_merge_of_the_two_mappings_declares_no_view(self) -> None:
        merged = snapshot.merge_r2rml(
            snapshot.parse_turtle(_ENDS_ON_REAL_RR), snapshot.parse_turtle(_VIEW_UNDER_HARMLESS_RR)
        )

        assert (None, snapshot.RR.sqlQuery, None) not in merged
        assert r2rml_refusal(merged) is None
        assert {str(o) for o in merged.objects(None, snapshot.RR.tableName)} == {"orders"}
        assert (None, URIRef(_HARMLESS + "sqlQuery"), None) in merged  # as the second mapping's own scope read it

    @pytest.mark.parametrize(
        ("parent", "proposal"),
        [(_ENDS_ON_REAL_RR, _VIEW_UNDER_HARMLESS_RR), (_ORDERS, _SMUGGLED_VIEW)],
        ids=["across-two-mappings", "within-one-mapping"],
    )
    def test_no_version_file_and_no_latest_file_declares_a_view(
        self, versions_aws: object, parent: str, proposal: str
    ) -> None:
        assert publish.publish_version(_request(parent)) == 1
        assert publish.publish_version(_request(proposal, "p-2")) == 2
        storage.publish_to_latest(_NS, 2)  # the deployment's ``latest`` step

        written = {
            key: body
            for key, body in _objects(versions_aws, f"ontologies/{_NS}/").items()
            if key.endswith((".ttl", ".r2rml"))
        }
        assert f"ontologies/{_NS}/latest/mappings.r2rml" in written
        for key, body in written.items():
            assert _RR + "sqlQuery" not in body, key
            assert (None, snapshot.RR.sqlQuery, None) not in snapshot.parse_turtle(body), key
        # A version's mapping binds no prefix, so nothing in it can re-scope the next proposal.
        assert "@prefix" not in _mapping(1) and "@prefix" not in _mapping(2)
        assert deploy._load_target(_NS, 2).mapping_refusal is None

    def test_a_rebound_prefix_keeps_its_own_meaning(self, versions_aws: object) -> None:
        """A proposal that binds rr: to another namespace maps nothing in R2RML, and the parent's maps keep theirs."""
        rebound = _HARMLESS_RR + f'<{_EX}CustomersMap> rr:logicalTable [ rr:tableName "customers" ] .\n'
        publish.publish_version(_request(_ORDERS))
        publish.publish_version(_request(rebound, "p-2"))

        assert _table_names(_mapping(2)) == {"orders"}
        assert f"<{_HARMLESS}tableName> " in _mapping(2)


class TestOneTriplesMapIri:
    """Two versions that define the same TriplesMap IRI: the incoming map replaces the parent's whole."""

    _MAP_X = f"<{_EX}TriplesMap_X> a rr:TriplesMap ; rr:logicalTable "
    _GOOD = _REAL_RR + _MAP_X + '[ rr:tableName "\\"claim\\"" ] .\n'
    _BAD = _REAL_RR + _MAP_X + '[ rr:tableName "x; DROP TABLE t; --" ] .\n'

    def test_a_valid_map_is_kept_when_a_proposal_redefines_it_with_a_bad_name(self, versions_aws: object) -> None:
        # The proposal is refused, so the newest version still holds the valid map.
        publish.publish_version(_request(self._GOOD))
        with pytest.raises(snapshot.SnapshotValidationError, match="rr:tableName must be a SQL identifier path"):
            publish.publish_version(_request(self._BAD, "p-2"))
        assert registry.head_version(_NS)["version"] == 1  # type: ignore[index]
        assert _table_names(_mapping(1)) == {'"claim"'}

    def test_a_valid_map_replaces_a_bad_one_a_version_holds(self, versions_aws: object) -> None:
        with _published_before_the_fix():
            publish.publish_version(_request(self._BAD))

        assert publish.publish_version(_request(self._GOOD, "p-2")) == 2
        assert _table_names(_mapping(2)) == {'"claim"'}
        assert "DROP TABLE" not in _mapping(2)

    def test_one_logical_table_and_one_subject_map_per_triples_map(self, versions_aws: object) -> None:
        """Each parse gives the map fresh blank nodes; R2RML allows one logical table and one subject map."""
        claim = _REAL_RR + (
            f"<{_EX}TriplesMap_Claim> a rr:TriplesMap ;\n"
            '    rr:logicalTable [ rr:tableName "claim" ] ;\n'
            '    rr:subjectMap [ rr:template "http://ex.org/claim/{id}" ] ;\n'
            f'    rr:predicateObjectMap [ rr:predicate <{_EX}amount> ; rr:objectMap [ rr:column "amount" ] ] .\n'
        )
        publish.publish_version(_request(claim))
        publish.publish_version(_request(claim, "p-2"))

        g = snapshot.parse_turtle(_mapping(2))
        tmaps = set(g.subjects(None, snapshot.RR.TriplesMap))
        assert tmaps == {URIRef(f"{_EX}TriplesMap_Claim")}
        for pred in (snapshot.RR.logicalTable, snapshot.RR.subjectMap, snapshot.RR.predicateObjectMap):
            assert len(list(g.objects(next(iter(tmaps)), pred))) == 1, pred
        assert "http://ex.org/claim/{id}" in _mapping(2)


class TestAVersionWithoutAMapping:
    def test_a_parent_whose_only_map_cannot_be_served_leaves_none_and_latest_loses_its_copy(
        self, versions_aws: object
    ) -> None:
        """Deploying the next version removes the mapping a pre-check deployment left in ``latest/``."""
        bad = _REAL_RR + f'<{_EX}BadMap> rr:logicalTable [ rr:tableName """{_INJECTION}""" ] .\n'
        with _published_before_the_fix():
            publish.publish_version(_request(bad))
        storage.publish_to_latest(_NS, 1)  # deployed before the check, so latest/ serves it
        assert "CREATE ALIAS" in (storage.read_latest(_NS, "mappings.r2rml") or "")

        assert publish.publish_version(_request("", "p-2")) == 2
        files = storage.read_manifest(_NS, 2)["files"]  # type: ignore[index]
        assert "mappings.r2rml" not in files and "vkg/schema.sql" not in files
        storage.publish_to_latest(_NS, 2)

        assert storage.read_latest(_NS, "mappings.r2rml") is None
        assert storage.read_latest(_NS, "schema.sql") is None
        assert storage.read_latest(_NS, "ontology.ttl")


class TestAMappingThatDoesNotParse:
    @pytest.mark.parametrize("mode", [publish.UNION, publish.REPLACE])
    def test_the_proposals_mapping_is_refused_before_anything_is_written(self, versions_aws: object, mode: str) -> None:
        with pytest.raises(snapshot.SnapshotValidationError, match="Invalid R2RML"):
            publish.publish_version(_request("this is not turtle @@@", mode=mode))

        assert registry.list_versions(_NS) == []
        assert _objects(versions_aws, f"ontologies/{_NS}/") == {}

    def test_a_parent_mapping_that_does_not_parse_is_an_operator_error(self, versions_aws: object) -> None:
        publish.publish_version(_request(_ORDERS))
        versions_aws.s3.put_object(  # type: ignore[attr-defined]
            Bucket=versions_aws.bucket,  # type: ignore[attr-defined]
            Key=storage.version_key(_NS, 1, "mappings.r2rml"),
            Body=b"not turtle <<<",
        )

        with pytest.raises(publish.PublishStateError, match="mappings.r2rml does not parse"):
            publish.publish_version(_request(_ORDERS, "p-2"))


class TestTheDropsOnAnAssembledGraph:
    """The two screens a publish applies to the parent version's mapping, on a graph built directly."""

    def test_the_view_and_the_injected_name_go_and_the_plain_map_stays(self) -> None:
        g = snapshot.parse_turtle(
            _ORDERS
            + f'<{_EX}ViewMap> rr:logicalTable [ rr:sqlQuery """SELECT 1""" ] .\n'
            + f'<{_EX}InjectedMap> rr:logicalTable [ rr:tableName "a; DROP TABLE t; --" ] .\n'
        )

        assert snapshot.drop_sql_views(g) == [f"{_EX}ViewMap"]
        assert snapshot.drop_unemittable_table_names(g) == [f"{_EX}InjectedMap"]
        assert (None, snapshot.RR.sqlQuery, None) not in g
        assert {str(o) for o in g.objects(None, snapshot.RR.tableName)} == {"orders"}
        assert r2rml_refusal(g) is None

    def test_a_servable_mapping_is_left_as_it_is(self) -> None:
        g = snapshot.parse_turtle(_ORDERS)
        before = snapshot.canonical_nt(g)

        assert snapshot.drop_sql_views(g) == []
        assert snapshot.drop_unemittable_table_names(g) == []
        assert snapshot.canonical_nt(g) == before
