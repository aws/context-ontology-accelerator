# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for what proposals persist to S3, and the /datasources/induced endpoint.

schema.sql and the VKG ontology, the constraints artifact a review saves, and the single writer of the SHACL
runtime artifacts.
"""

from unittest.mock import patch

import pytest
from coa_ontology.inducer.services.data_catalog import CatalogColumn, CatalogConstraint, CatalogTable

pytestmark = pytest.mark.unit


class TestGenerateSchemaSql:
    """proposals._generate_schema_sql: the three outcomes stay distinct —
    ``None`` for the empty states (no datasources / no tables) and a raised
    ``SchemaSqlGenerationError`` for a genuine failure.
    """

    @patch("coa_ontology.proposals.dynamo_store")
    def test_returns_none_when_no_datasources(self, mock_dynamo):
        from coa_ontology.proposals import _generate_schema_sql

        # Accepted proposals exist but none carry datasource_ids (e.g. an
        # unstructured ontology). Nothing to describe — legitimate None.
        mock_dynamo.list_proposals.return_value = [{"metadata": {}}, {"metadata": {"datasource_ids": []}}]
        assert _generate_schema_sql("ns", "http://x.org/o#") is None

    @patch("coa_ontology.induce_catalog._catalog_to_tables")
    @patch("coa_ontology.induce_catalog._fetch_catalog")
    @patch("coa_ontology.proposals.dynamo_store")
    def test_returns_none_when_datasources_yield_no_tables(self, mock_dynamo, mock_fetch, mock_to_tables):
        from coa_ontology.proposals import _generate_schema_sql

        mock_dynamo.list_proposals.return_value = [{"metadata": {"datasource_ids": ["ds-a"]}}]
        mock_fetch.return_value = {"tables": []}
        mock_to_tables.return_value = []  # datasource resolved but exposed no tables
        assert _generate_schema_sql("ns", "http://x.org/o#") is None

    @patch("coa_ontology.induce_catalog._fetch_catalog")
    @patch("coa_ontology.proposals.dynamo_store")
    def test_raises_on_catalog_fetch_failure(self, mock_dynamo, mock_fetch):
        # A catalog-fetch error must raise, not look like the None empty state.
        from coa_ontology.proposals import SchemaSqlGenerationError, _generate_schema_sql

        mock_dynamo.list_proposals.return_value = [{"metadata": {"datasource_ids": ["ds-a"]}}]
        mock_fetch.side_effect = RuntimeError("catalog endpoint 503")
        with pytest.raises(SchemaSqlGenerationError, match="RuntimeError: catalog endpoint 503"):
            _generate_schema_sql("ns", "http://x.org/o#")


class TestListInducedDatasources:
    """Tests for GET /induce/datasources/induced."""

    @patch("coa_ontology.induce_catalog.dynamo_store")
    def test_returns_distinct_datasources(self, mock_dynamo):
        from coa_ontology.induce_catalog import list_induced_datasources

        mock_dynamo.list_proposals.return_value = [
            {
                "proposal_id": "p1",
                "ontology_id": "http://x.org/o1#",
                "metadata": {
                    "datasource_ids": ["ds-a", "ds-b"],
                    "label": "Test",
                    "tables_processed": 5,
                    "columns_processed": 20,
                    "novel_classes_created": 10,
                },
            },
            {
                "proposal_id": "p2",
                "ontology_id": "http://x.org/o2#",
                "metadata": {
                    "datasource_ids": ["ds-a"],
                    "label": "Test2",
                    "tables_processed": 3,
                    "columns_processed": 10,
                    "novel_classes_created": 5,
                },
            },
        ]

        result = list_induced_datasources(namespace="test-ns", max_results=1000, next_token=None)["datasources"]

        mock_dynamo.list_proposals.assert_called_once_with(namespace="test-ns", status="accepted", limit=None)
        assert len(result) == 2
        ids = {r["datasourceId"] for r in result}
        assert ids == {"ds-a", "ds-b"}

    @patch("coa_ontology.induce_catalog.dynamo_store")
    def test_empty_when_no_proposals(self, mock_dynamo):
        from coa_ontology.induce_catalog import list_induced_datasources

        mock_dynamo.list_proposals.return_value = []
        result = list_induced_datasources(namespace="empty-ns", max_results=1000, next_token=None)
        assert result == {"datasources": []}


class TestCleanOntologyForVkg:
    """Tests for proposals._clean_ontology_for_vkg."""

    def test_strips_rdf_property_and_haskey(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix rdf: <http://www.w3.org/1999/02/22-rdf-syntax-ns#> .
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://ex.org/Claim> a owl:Class .
<http://ex.org/id> a rdf:Property , owl:DatatypeProperty .
<http://ex.org/Claim> owl:hasKey ( <http://ex.org/id> ) .
<http://ex.org/id> <https://ontology-workbench.local/vocab#definedBy> <http://ex.org/> .
"""
        result = _clean_ontology_for_vkg(turtle)
        assert "a rdf:Property" not in result
        assert "hasKey" not in result
        assert "ontology-workbench" not in result
        assert "owl:Class" in result
        assert "DatatypeProperty" in result

    def test_strips_owl_imports(self):
        """A grounded ontology declares owl:imports pointing at the foundational
        ontology it grounds against. Ontop/OWLAPI tries to network-resolve each
        import and throws UnloadableImportException (UnknownHostException) on a
        non-dereferenceable URI, failing every query. The VKG copy must drop it
        — the grounding relationship is carried by the subClassOf axioms."""
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<https://hcp360.example.org/onto#> a owl:Ontology ;
    owl:imports <https://parallax.aws/commercial/ontology> .
<https://hcp360.example.org/onto#Hcp> a owl:Class ;
    rdfs:subClassOf <https://parallax.aws/commercial/ontology/HealthcareProfessional> .
"""
        result = _clean_ontology_for_vkg(turtle)
        assert "owl:imports" not in result
        # No owl:imports triple in any prefix form (e.g. a re-serialized full URI).
        assert "/owl#imports" not in result
        # The grounding relationship (subClassOf) must survive — only the
        # network-fetchable import declaration is removed.
        assert "subClassOf" in result
        assert "owl:Class" in result

    def test_returns_original_on_parse_error(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        bad = ":X a owl:Class ."
        assert _clean_ontology_for_vkg(bad) == bad

    def test_resolves_dual_typed_property_to_object_property(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/fk_col> a owl:DatatypeProperty , owl:ObjectProperty ;
    rdfs:range xsd:long , <http://ex.org/Target> .
"""
        result = _clean_ontology_for_vkg(turtle)
        assert "ObjectProperty" in result
        assert "DatatypeProperty" not in result
        assert "xsd:long" not in result and "integer" not in result.lower()
        assert "Target" in result

    def test_leaves_pure_datatype_property_unchanged(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/name> a owl:DatatypeProperty ;
    rdfs:range xsd:string .
"""
        result = _clean_ontology_for_vkg(turtle)
        assert "DatatypeProperty" in result
        assert "string" in result

    def test_aligns_range_with_r2rml_datatype(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        ontology = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/amount> a owl:DatatypeProperty ;
    rdfs:range xsd:string .
<http://ex.org/name> a owl:DatatypeProperty ;
    rdfs:range xsd:string .
"""
        r2rml = """
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/POM_Amount> rr:predicate <http://ex.org/amount> ;
    rr:objectMap <http://ex.org/POM_Amount/OM> .
<http://ex.org/POM_Amount/OM> rr:column "amount" ;
    rr:datatype xsd:decimal .
<http://ex.org/POM_Name> rr:predicate <http://ex.org/name> ;
    rr:objectMap <http://ex.org/POM_Name/OM> .
<http://ex.org/POM_Name/OM> rr:column "name" ;
    rr:datatype xsd:string .
"""
        result = _clean_ontology_for_vkg(ontology, r2rml_turtle=r2rml)
        # amount should be changed from xsd:string to xsd:decimal
        assert "decimal" in result
        # name should remain xsd:string (already matches)
        assert "string" in result

    @pytest.mark.parametrize(
        "literal_range",
        [
            "http://www.w3.org/1999/02/22-rdf-syntax-ns#langString",
            "http://www.w3.org/1999/02/22-rdf-syntax-ns#PlainLiteral",
            "http://www.w3.org/2000/01/rdf-schema#Literal",
        ],
    )
    def test_aligns_a_non_xsd_literal_range_with_r2rml_datatype(self, literal_range):
        """Ontop's copy must carry the column's datatype whatever literal range the ontology gives the property."""
        from coa_ontology.proposals import _clean_ontology_for_vkg
        from rdflib import Graph, URIRef
        from rdflib.namespace import RDFS, XSD

        ontology = f"""
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
<http://ex.org/amount> a owl:DatatypeProperty ;
    rdfs:range <{literal_range}> .
<http://ex.org/Target> a owl:Class .
<http://ex.org/buyer> a owl:ObjectProperty ;
    rdfs:range <http://ex.org/Target> .
"""
        r2rml = """
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/POM_Amount> rr:predicate <http://ex.org/amount> ;
    rr:objectMap <http://ex.org/POM_Amount/OM> .
<http://ex.org/POM_Amount/OM> rr:column "amount" ;
    rr:datatype xsd:decimal .
"""
        g = Graph().parse(data=_clean_ontology_for_vkg(ontology, r2rml_turtle=r2rml), format="turtle")
        assert set(g.objects(URIRef("http://ex.org/amount"), RDFS.range)) == {XSD.decimal}
        # A class range is not a literal range: it is never replaced.
        assert set(g.objects(URIRef("http://ex.org/buyer"), RDFS.range)) == {URIRef("http://ex.org/Target")}

    def test_r2rml_alignment_no_op_when_no_r2rml(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        ontology = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/amount> a owl:DatatypeProperty ;
    rdfs:range xsd:string .
"""
        result = _clean_ontology_for_vkg(ontology, r2rml_turtle=None)
        assert "string" in result

    def test_strips_suggestion_triples(self):
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix coa: <http://coa.amazon.com/vocab/coa#> .
<http://ex.org/Child> a owl:Class ;
    rdfs:label "child" ;
    coa:suggestedSubClassOf <http://ex.org/Parent> ;
    coa:suggestionReason "PK_SHARING_SINGLE_CHILD" .
<http://ex.org/Parent> a owl:Class ;
    rdfs:label "parent" .
"""
        result = _clean_ontology_for_vkg(turtle)
        assert "suggestedSubClassOf" not in result
        assert "suggestionReason" not in result
        assert "PK_SHARING_SINGLE_CHILD" not in result
        assert "child" in result  # class itself kept
        assert "parent" in result

    def test_canonicalizes_malformed_datatype_token(self):
        """_clean_ontology_for_vkg canonicalizes a mis-cased datatype token on the VKG copy.

        Probed via a typed literal: date/time ranges are folded to xsd:string, literals are not.
        """
        from coa_ontology.proposals import _clean_ontology_for_vkg

        turtle = """
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/s> <http://ex.org/p> "2020-01-01T00:00:00"^^xsd:datetime .
"""
        result = _clean_ontology_for_vkg(turtle)
        # lowercase-t xsd:datetime → correctly-cased xsd:dateTime on the VKG copy
        assert "dateTime" in result
        assert "datetime" not in result.replace("dateTime", "")

    def test_aligns_range_with_canonicalized_malformed_r2rml_datatype(self):
        """Range alignment in _clean_ontology_for_vkg canonicalizes a malformed
        rr:datatype before copying it into the ontology range."""
        from coa_ontology.proposals import _clean_ontology_for_vkg
        from rdflib import RDFS, Graph, URIRef
        from rdflib.namespace import XSD

        ontology = """
@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/ts> a owl:DatatypeProperty ;
    rdfs:range xsd:string .
"""
        r2rml = """
@prefix rr: <http://www.w3.org/ns/r2rml#> .
@prefix xsd: <http://www.w3.org/2001/XMLSchema#> .
<http://ex.org/POM_ts> rr:predicate <http://ex.org/ts> ;
    rr:objectMap <http://ex.org/POM_ts/OM> .
<http://ex.org/POM_ts/OM> rr:column "ts" ;
    rr:datatype xsd:datetime .
"""
        result = _clean_ontology_for_vkg(ontology, r2rml_turtle=r2rml)
        g = Graph()
        g.parse(data=result, format="turtle")
        prop = URIRef("http://ex.org/ts")
        assert (prop, RDFS.range, XSD.dateTime) in g
        assert (prop, RDFS.range, URIRef("http://www.w3.org/2001/XMLSchema#datetime")) not in g


class TestSqlIdent:
    """Tests for sql_ident — SQL-delimited identifier formatting.

    Identifiers are preserved verbatim and wrapped in double quotes; nothing is
    stripped, lowercased, or otherwise mangled, so the emitted SQL matches the
    source datasource exactly.
    """

    def test_normal_columns_quoted_verbatim(self):
        from coa_common import sql_ident

        assert sql_ident("account_id") == '"account_id"'
        assert sql_ident("claim_status_code") == '"claim_status_code"'

    def test_special_characters_preserved(self):
        from coa_common import sql_ident

        assert sql_ident("free_meal_count_(k-12)") == '"free_meal_count_(k-12)"'
        assert sql_ident("percent_(%)_eligible") == '"percent_(%)_eligible"'
        assert sql_ident("aCL IgG") == '"aCL IgG"'

    def test_digit_leading_names_preserved(self):
        from coa_common import sql_ident

        assert (
            sql_ident("2013-14 CALPADS Fall 1 Certification Status") == '"2013-14 CALPADS Fall 1 Certification Status"'
        )
        assert sql_ident("1st_column") == '"1st_column"'

    def test_mixed_case_and_spaces_preserved(self):
        from coa_common import sql_ident

        assert sql_ident("Column With Spaces") == '"Column With Spaces"'
        assert sql_ident("Examination Date") == '"Examination Date"'

    def test_embedded_double_quote_escaped(self):
        from coa_common import sql_ident

        # SQL-standard escaping: " → ""
        assert sql_ident('weird"name') == '"weird""name"'

    def test_empty_returns_empty_quoted(self):
        from coa_common import sql_ident

        assert sql_ident("") == '""'


class TestTablesToH2Ddl:
    """Tests for proposals._tables_to_h2_ddl."""

    def test_generates_ddl_with_types_and_pk(self):
        from coa_ontology.proposals import _tables_to_h2_ddl

        tables = [
            CatalogTable(
                id="t1",
                name="Claim",
                fullyQualifiedName="db.Claim",
                columns=[
                    CatalogColumn(name="Claim_Id", dataType="INT"),
                    CatalogColumn(name="Amount", dataType="DECIMAL"),
                    CatalogColumn(name="Filed_Date", dataType="DATETIME"),
                ],
                tableConstraints=[CatalogConstraint(constraintType="PRIMARY_KEY", columns=["Claim_Id"])],
            )
        ]
        ddl = _tables_to_h2_ddl(tables)
        assert "CREATE TABLE" in ddl
        # Names preserved verbatim (original case), delimited
        assert '"Claim_Id" INTEGER NOT NULL' in ddl
        assert '"Amount" DECIMAL' in ddl
        # Temporal columns keep their real H2 type so date filters work in Ontop.
        assert '"Filed_Date" TIMESTAMP' in ddl
        assert 'PRIMARY KEY ("Claim_Id")' in ddl
        assert '"Claim"' in ddl

    def test_preserves_special_characters_in_columns(self):
        from coa_ontology.proposals import _tables_to_h2_ddl

        tables = [
            CatalogTable(
                id="t1",
                name="test_table",
                fullyQualifiedName="db.test_table",
                columns=[
                    CatalogColumn(name="free_meal_count_(k-12)", dataType="DOUBLE"),
                    CatalogColumn(name="percent_(%)_eligible", dataType="DOUBLE"),
                    CatalogColumn(name="2013-14 CALPADS Status", dataType="INT"),
                    CatalogColumn(name="cross", dataType="VARCHAR"),
                ],
            )
        ]
        ddl = _tables_to_h2_ddl(tables)
        # Original names preserved verbatim inside double quotes — no mangling
        assert '"free_meal_count_(k-12)" DOUBLE' in ddl
        assert '"percent_(%)_eligible" DOUBLE' in ddl
        assert '"2013-14 CALPADS Status" INTEGER' in ddl
        # "cross" is a reserved word — quoting makes it safe
        assert '"cross"' in ddl
        # Table name preserved verbatim, delimited
        assert '"test_table"' in ddl

    def test_qualifies_same_named_tables_across_schemas(self):
        """Two same-named tables from different schemas must both
        survive with distinct schema-qualified names (no silent IF NOT EXISTS
        drop), and a CREATE SCHEMA is emitted for each."""
        from coa_ontology.proposals import _tables_to_h2_ddl

        tables = [
            CatalogTable(
                id="t1",
                name="events_daily",
                fullyQualifiedName="sales.events_daily",
                sourceSchema="sales",
                columns=[CatalogColumn(name="sale_id", dataType="INT")],
            ),
            CatalogTable(
                id="t2",
                name="events_daily",
                fullyQualifiedName="ops.events_daily",
                sourceSchema="ops",
                columns=[CatalogColumn(name="op_id", dataType="INT")],
            ),
        ]
        ddl = _tables_to_h2_ddl(tables)
        # Both schemas declared
        assert 'CREATE SCHEMA IF NOT EXISTS "sales";' in ddl
        assert 'CREATE SCHEMA IF NOT EXISTS "ops";' in ddl
        # Both tables survive as distinct qualified names
        assert 'CREATE TABLE IF NOT EXISTS "sales"."events_daily"' in ddl
        assert 'CREATE TABLE IF NOT EXISTS "ops"."events_daily"' in ddl
        # Each keeps its OWN columns (the bug was the loser's columns vanishing)
        assert '"sale_id"' in ddl
        assert '"op_id"' in ddl
        # Exactly two CREATE TABLE statements — neither was dropped
        assert ddl.count("CREATE TABLE IF NOT EXISTS") == 2

    def test_unqualified_when_no_source_schema(self):
        """Back-compat: a table without sourceSchema emits a bare quoted name
        and no CREATE SCHEMA."""
        from coa_ontology.proposals import _tables_to_h2_ddl

        tables = [
            CatalogTable(
                id="t1",
                name="orders",
                fullyQualifiedName="orders",
                columns=[CatalogColumn(name="id", dataType="INT")],
            )
        ]
        ddl = _tables_to_h2_ddl(tables)
        assert "CREATE SCHEMA" not in ddl
        assert 'CREATE TABLE IF NOT EXISTS "orders"' in ddl
        # NOT qualified with a dotted prefix
        assert '"."orders"' not in ddl

    def test_catalog_to_tables_populates_source_schema_end_to_end(self):
        """The schema.sql path must qualify same-named tables when fed a raw
        catalog (catalog dict -> _catalog_to_tables -> sourceSchema -> qualified DDL),
        not only when a caller pre-sets ``sourceSchema``.
        """
        from coa_ontology.induce_catalog import _catalog_to_tables
        from coa_ontology.proposals import _tables_to_h2_ddl

        # Two schemas, SAME table name, as a raw catalog.
        catalog = {
            "databases": [
                {
                    "name": "schema_a",
                    "tables": [
                        {
                            "name": "claims",
                            "columns": [{"name": "id", "type": "INT"}],
                        }
                    ],
                },
                {
                    "name": "schema_b",
                    "tables": [
                        {
                            "name": "claims",
                            "columns": [{"name": "id", "type": "INT"}],
                        }
                    ],
                },
            ]
        }

        tbl_dicts = _catalog_to_tables(catalog)
        # CONTRACT 1: _catalog_to_tables must carry the schema through.
        assert {d["sourceSchema"] for d in tbl_dicts} == {"schema_a", "schema_b"}

        tables = [CatalogTable(**d) for d in tbl_dicts]
        ddl = _tables_to_h2_ddl(tables)
        # CONTRACT 2: the DDL the emitter produces from those tables is qualified,
        # so neither same-named table is silently dropped by IF NOT EXISTS.
        assert 'CREATE SCHEMA IF NOT EXISTS "schema_a";' in ddl
        assert 'CREATE SCHEMA IF NOT EXISTS "schema_b";' in ddl
        assert 'CREATE TABLE IF NOT EXISTS "schema_a"."claims"' in ddl
        assert 'CREATE TABLE IF NOT EXISTS "schema_b"."claims"' in ddl
        assert ddl.count("CREATE TABLE IF NOT EXISTS") == 2

    def test_catalog_to_tables_no_schema_prefix_stays_unqualified(self):
        """NEGATIVE CONTROL: a catalog whose database name is empty must NOT
        invent a schema — sourceSchema stays falsy and the DDL is bare. This
        proves CONTRACT 1 above can actually fail (a check that cannot fail
        proves nothing), so the qualification is data-driven, not hard-coded.
        """
        from coa_ontology.induce_catalog import _catalog_to_tables
        from coa_ontology.proposals import _tables_to_h2_ddl

        catalog = {
            "databases": [
                {
                    "name": "",
                    "tables": [{"name": "orders", "columns": [{"name": "id", "type": "INT"}]}],
                }
            ]
        }
        tbl_dicts = _catalog_to_tables(catalog)
        assert tbl_dicts[0]["sourceSchema"] is None
        ddl = _tables_to_h2_ddl([CatalogTable(**d) for d in tbl_dicts])
        assert "CREATE SCHEMA" not in ddl
        assert 'CREATE TABLE IF NOT EXISTS "orders"' in ddl
        assert '"."orders"' not in ddl


class TestAcceptDoesNotPublishShacl:
    """Neither an accept nor a deployment writes the SHACL runtime artifacts.

    ``rules_store.publish`` is the ONLY writer of ``latest/{constraints,rules}_shacl.ttl``. An
    accept-time SHACL writer (``_compile_and_persist_shacl``) raced it for the same two S3 keys (each
    writer's full overwrite erased the other's checks) and enforced induced constraints that never
    entered the Rules store, bypassing steward review. An accept publishes an ontology version and
    writes nothing to ``latest/``; a deployment copies the version's VKG files there
    (``versions.storage.VKG_FILES``) and leaves every other ``latest/`` file, so a store-published
    artifact survives both.
    """

    def test_a_deployment_writes_no_shacl_artifacts(self, versions_aws):
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES
        from coa_ontology.versions import storage

        shacl = (ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES)
        assert not set(shacl) & set(storage.VKG_FILES.values())
        for name in shacl:
            versions_aws.s3.put_object(
                Bucket=versions_aws.bucket, Key=storage.latest_key("ns-1", name), Body=b"published"
            )
        files = {"vkg/ontology.ttl": "<a> <b> <c> .\n", "mappings.r2rml": "<m> <n> <o> .\n"}
        storage.write_snapshot("ns-1", 1, files, '{"files": {"vkg/ontology.ttl": {}, "mappings.r2rml": {}}}')

        storage.publish_to_latest("ns-1", 1)
        # The VKG payload is written...
        assert storage.read_latest("ns-1", "ontology.ttl") == files["vkg/ontology.ttl"]
        # ...and undeploying clears it, but neither touches the SHACL artifacts.
        storage.clear_latest("ns-1")
        assert [storage.read_latest("ns-1", name) for name in shacl] == ["published", "published"]

    def test_compile_and_persist_shacl_removed(self):
        """The accept-time SHACL writer is gone (regression guard: single publisher)."""
        from coa_ontology import proposals

        assert not hasattr(proposals, "_compile_and_persist_shacl"), (
            "accept-time SHACL writer must stay removed; latest/*_shacl.ttl is written only by rules_store.publish"
        )


class TestConstraintsArtifactFollowsTheEditWrite:
    """``update_proposal`` writes a reviewed constraint config only once the conditional edit write took the edit.

    The ``constraints`` artifact has one key, not one under ``revisions/``: written first, an edit the write
    refuses (an accept or a designer open landed after the route's read) would still change what an accept
    publishes.
    """

    @staticmethod
    def _stub(monkeypatch, rows, update_row):
        from coa_ontology import proposals

        writes: list[str] = []
        monkeypatch.setattr(
            proposals.dynamo_store,
            "get_proposal_by_id",
            lambda pid, namespace="default", **_: {"proposal_id": pid, "metadata": {}, "status": next(rows)},
        )
        monkeypatch.setattr(proposals.dynamo_store, "put_proposal_constraints", lambda *_: writes.append("constraints"))
        monkeypatch.setattr(proposals.dynamo_store, "update_proposal", lambda *_, **__: update_row(writes))
        return proposals, writes

    def test_the_artifact_is_written_after_the_row(self, monkeypatch):
        proposals, writes = self._stub(monkeypatch, iter(["pending"]), lambda writes: writes.append("row"))
        body = proposals.UpdateProposalRequest(proposal_id="p1", constraint_config={"classes": []})
        assert proposals.update_proposal(body, namespace="ns") == {"proposal_id": "p1", "status": "updated"}
        assert writes == ["row", "constraints"]

    def test_an_edit_the_write_refuses_leaves_the_artifact_alone(self, monkeypatch):
        from botocore.exceptions import ClientError
        from fastapi import HTTPException

        def refuse(_writes):
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException", "Message": "x"}}, "UpdateItem")

        # The route reads the proposal in review; the row read again after the lost write is being accepted.
        proposals, writes = self._stub(monkeypatch, iter(["pending", "accepting"]), refuse)
        body = proposals.UpdateProposalRequest(proposal_id="p1", constraint_config={"classes": []})
        with pytest.raises(HTTPException) as exc:
            proposals.update_proposal(body, namespace="ns")
        assert exc.value.status_code == 409
        assert writes == []
