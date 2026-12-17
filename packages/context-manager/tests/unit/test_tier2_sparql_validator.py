# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for Tier 2 SPARQL validator."""

from __future__ import annotations

from unittest.mock import AsyncMock

import pytest
from coa_serve.tier2.ontop.sparql_validator import SPARQLValidator


def _make_graph_client(query_result=None):
    """Create a mock GraphClient."""
    client = AsyncMock()
    client.query.return_value = query_result or []
    return client


def _scripted(client: AsyncMock, *responses: list) -> None:
    """Answer the validator's queries in turn.

    The validator also reads the namespace's unmapped properties, once a minute; that read finds none and takes
    no turn.
    """
    pending = list(responses)

    async def query(sparql: str, **_kwargs: object) -> list:
        return [] if "SELECT DISTINCT ?s WHERE" in sparql else pending.pop(0)

    client.query.side_effect = query


@pytest.mark.unit
class TestSPARQLValidatorSyntax:
    """Test syntax validation stage."""

    async def test_valid_select_query(self):
        client = _make_graph_client([{"found": "1"}])
        validator = SPARQLValidator(client)

        result = await validator.validate(
            "SELECT ?s ?p ?o WHERE { ?s ?p ?o } LIMIT 10",
            "demo",
        )
        assert result.valid is True

    async def test_valid_prefixed_query(self):
        client = _make_graph_client([{"found": "0"}])
        validator = SPARQLValidator(client)

        sparql = """
        PREFIX ex: <http://example.org/>
        SELECT ?name WHERE { ?s ex:hasName ?name }
        """
        result = await validator.validate(sparql, "demo")
        # Syntax is valid even if URIs don't exist
        assert result.error is None or result.error == "URI not found in ontology"

    async def test_invalid_syntax_returns_error(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        result = await validator.validate("SELECTT ?s WHERE { }", "demo")
        assert result.valid is False
        assert result.error.startswith("SPARQL syntax error: ")
        assert "SELECTT" in result.error or "char" in result.error  # the parser's position, for the retry

    async def test_empty_sparql_returns_error(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        result = await validator.validate("", "demo")
        assert result.valid is False
        assert result.error == "Empty SPARQL"

    async def test_whitespace_only_sparql(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        result = await validator.validate(" ", "demo")
        assert result.valid is False
        assert result.error == "Empty SPARQL"


@pytest.mark.unit
class TestSPARQLValidatorURIs:
    """Test URI existence validation stage."""

    async def test_all_uris_found_returns_valid(self):
        client = _make_graph_client([{"found": "2"}])
        validator = SPARQLValidator(client)

        sparql = """
        SELECT ?o WHERE {
            <http://example.org/Class1> <http://example.org/prop1> ?o
        }
        """
        result = await validator.validate(sparql, "demo")
        assert result.valid is True

    async def test_missing_uri_returns_invalid(self):
        client = _make_graph_client([{"found": "1"}])  # Only 1 of 2 found
        validator = SPARQLValidator(client)

        sparql = """
        SELECT ?o WHERE {
            ?s a <http://example.org/Class1> ; <http://example.org/prop1> ?o
        }
        """
        result = await validator.validate(sparql, "demo")
        assert result.valid is False
        assert result.error == "URI not found in ontology"

    async def test_no_uris_in_query_passes(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        # Only variables, no explicit URIs
        result = await validator.validate(
            "SELECT ?s ?p ?o WHERE { ?s ?p ?o } LIMIT 5",
            "demo",
        )
        assert result.valid is True
        # Query should not be called (no URIs to check)
        client.query.assert_not_called()

    async def test_governed_metric_for_predicate_is_valid(self):
        # `coa:governedMetricFor` must validate as a legitimate
        # predicate. It is a urn: (not http) IRI without a `:metric:` segment,
        # so it is exempt from both the http existence check and the
        # GovernedMetric-URN shape check — locked here so a future tightening
        # of URI validation cannot silently false-reject it.
        client = _make_graph_client([{"found": "1"}])
        validator = SPARQLValidator(client)

        sparql = """
        SELECT ?m WHERE {
            ?m <urn:coa:vocab#governedMetricFor> <http://example.org/Class1>
        }
        """
        result = await validator.validate(sparql, "demo")
        assert result.valid is True

    async def test_prov_was_derived_from_predicate_is_valid(self):
        # `prov:wasDerivedFrom` (a W3C standard-vocab predicate) must
        # validate — standard w3.org prefixes are exempt from the
        # ontology-existence check by design.
        client = _make_graph_client([{"found": "1"}])
        validator = SPARQLValidator(client)

        sparql = """
        SELECT ?d WHERE {
            <http://example.org/Class1> <http://www.w3.org/ns/prov#wasDerivedFrom> ?d
        }
        """
        result = await validator.validate(sparql, "demo")
        assert result.valid is True

    async def test_invalid_uri_characters_rejected(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        # URI with spaces (invalid)
        sparql = "SELECT ?o WHERE { <http://example.org/bad uri> ?p ?o }"
        result = await validator.validate(sparql, "demo")
        # rdflib may catch this in syntax, or our URI check will
        assert result.valid is False

    async def test_neptune_error_returns_invalid(self):
        client = AsyncMock()
        client.query.side_effect = RuntimeError("Neptune unreachable")
        validator = SPARQLValidator(client)

        sparql = "SELECT ?o WHERE { ?s <http://example.org/prop1> ?o }"
        result = await validator.validate(sparql, "demo")
        assert result.valid is False
        assert result.error == "URI validation failed"

    async def test_invalid_namespace_raises(self):
        client = _make_graph_client()
        validator = SPARQLValidator(client)

        with pytest.raises(ValueError, match="Invalid namespace"):
            await validator.validate(
                "SELECT ?s WHERE { ?s ?p ?o }",
                "invalid namespace!",
            )


_EX = "http://example.org/ontology#"
_P = f"PREFIX ex: <{_EX}>\n"


@pytest.mark.unit
class TestVocabularyCheck:
    """C2: the vocabulary of the parsed query is checked, and a rejection names what is missing."""

    async def test_a_misspelt_prefixed_predicate_is_rejected_by_name(self):
        client = _make_graph_client([{"found": "1", "iris": _EX + "Housemate"}])
        sparql = _P + "SELECT ?h WHERE { ?h a ex:Housemate ; ex:hasGenreAfinity ?a }"
        result = await SPARQLValidator(client).validate(sparql, "demo")
        assert result.valid is False
        assert f"<{_EX}hasGenreAfinity>" in result.error and f"<{_EX}Housemate>" not in result.error

    async def test_without_the_found_iris_the_rejection_stays_generic(self):
        client = _make_graph_client([{"found": "1"}])
        sparql = _P + "SELECT ?h WHERE { ?h a ex:Housemate ; ex:hasGenreAfinity ?a }"
        result = await SPARQLValidator(client).validate(sparql, "demo")
        assert result.error == "URI not found in ontology"

    async def test_one_batched_query_asks_for_the_vocabulary_only(self):
        client = _make_graph_client([{"found": "2"}])
        sparql = _P + "SELECT ?a WHERE { <http://example.org/housemate/1> ex:hasGenreAffinity ?a . ?a ex:forGenre ?g }"
        assert (await SPARQLValidator(client).validate(sparql, "demo")).valid
        (call,) = [c for c in client.query.await_args_list if "SELECT DISTINCT ?s WHERE" not in c.args[0]]
        query = call.args[0]
        assert f"<{_EX}hasGenreAffinity>" in query and f"<{_EX}forGenre>" in query
        assert "housemate/1" not in query  # an instance is data, not ontology

    async def test_past_the_cap_the_rest_is_logged_not_checked(self, monkeypatch):
        from coa_serve.tier2.ontop import sparql_validator as module

        monkeypatch.setattr(module, "_MAX_TERMS_CHECKED", 2)
        logged = []
        monkeypatch.setattr(module.logger, "info", lambda event, **kw: logged.append((event, kw)))
        client = _make_graph_client([{"found": "2"}])
        sparql = _P + "SELECT ?g WHERE { ?h ex:p1 ?a . ?a ex:p2 ?b . ?b ex:p3 ?g }"
        assert (await SPARQLValidator(client).validate(sparql, "demo")).valid
        assert (
            "uri_check_capped",
            {"namespace": "demo", "total": 3, "checked": 2, "unchecked": [_EX + "p3"]},
        ) in logged


@pytest.mark.unit
class TestTypedPropertyUses:
    """C3: every (subject class, predicate) pair of the parsed query, with types applied only where in scope."""

    def _pairs(self, body: str) -> set[tuple[str, str]]:
        return set(SPARQLValidator(AsyncMock())._extract_typed_property_uses(_P + f"SELECT * WHERE {{ {body} }}"))

    def test_predicates_after_semicolon_and_comma_are_paired(self):
        pairs = self._pairs("?h a ex:Housemate ; ex:hasGenreAffinity ?a , ?b ; ex:hhSize ?n")
        assert pairs == {(_EX + "Housemate", _EX + "hasGenreAffinity"), (_EX + "Housemate", _EX + "hhSize")}

    def test_a_type_applies_inside_optional_and_exists_but_not_out_of_them(self):
        pairs = self._pairs(
            "?h a ex:Housemate OPTIONAL { ?h ex:hhSize ?n } FILTER EXISTS { ?h ex:hasGenreAffinity ?a } "
            "OPTIONAL { ?a a ex:GenreAffinity } ?a ex:forGenre ?g"
        )
        assert pairs == {(_EX + "Housemate", _EX + "hhSize"), (_EX + "Housemate", _EX + "hasGenreAffinity")}

    @pytest.mark.parametrize(
        "negation",
        [
            "FILTER NOT EXISTS { ?h ex:networkLabel ?l }",
            "FILTER(!EXISTS { ?h ex:networkLabel ?l })",
            "MINUS { ?h ex:networkLabel ?l }",
        ],
    )
    def test_a_negated_pattern_is_not_checked(self, negation):
        # "Housemates that are not labelled as a network": the use the query excludes is no mismatch.
        assert self._pairs(f"?h a ex:Housemate {negation}") == set()

    def test_a_type_in_one_union_branch_does_not_type_the_other(self):
        assert self._pairs("{ ?x a ex:Genre } UNION { ?x ex:networkLabel ?l }") == set()

    def test_a_variable_with_two_classes_is_skipped(self):
        assert self._pairs("?x a ex:Genre , ex:Concept ; ex:genreLabel ?l") == set()

    def test_a_subquery_has_its_own_variables(self):
        assert self._pairs("?x a ex:Genre . { SELECT ?y WHERE { ?x ex:networkLabel ?y } }") == set()

    async def test_a_mismatch_after_a_semicolon_is_rejected_and_waivable(self):
        client = AsyncMock()
        _scripted(
            client,
            [{"found": "2"}],  # both terms exist
            [{"p": _EX + "networkLabel", "d": _EX + "Network"}],  # declared domains
            [{"c": _EX + "Genre", "sup": _EX + "Genre"}, {"c": _EX + "Genre", "sup": _EX + "Concept"}],
            [],  # Concept has no superclass in any graph
        )
        sparql = _P + "SELECT ?l WHERE { ?g a ex:Genre ; ex:networkLabel ?l }"
        result = await SPARQLValidator(client).validate(sparql, "demo")
        assert result.valid is False and "domain mismatch" in result.error and result.waivable
        assert f"<{_EX}networkLabel>" in result.error and f"<{_EX}Genre>" in result.error


@pytest.mark.unit
class TestBatchedDomainCheck:
    """C3: two round trips for every pair, decided locally."""

    _PAIRS = [(_EX + "Genre", _EX + "genreLabel"), (_EX + "Genre", _EX + "networkLabel"), (_EX + "Genre", _EX + "x")]

    async def test_verdicts_follow_the_declared_domains_and_superclasses(self):
        client = AsyncMock()
        client.query.side_effect = [
            [
                {"p": _EX + "genreLabel", "d": _EX + "Concept"},
                {"p": _EX + "networkLabel", "d": _EX + "Network"},
            ],
            [{"c": _EX + "Genre", "sup": _EX + "Concept"}],
            [],
        ]
        verdicts = await SPARQLValidator(client)._domain_verdicts(self._PAIRS, "demo", None)
        assert list(verdicts.values()) == [True, False, None]  # superclass domain, other domain, none declared
        domains, supers, more = (c.args[0] for c in client.query.await_args_list)
        assert "VALUES ?p" in domains and all(f"<{p}>" in domains for _, p in self._PAIRS)
        assert "VALUES ?c" in supers and "subClassOf>*" in supers
        assert f"<{_EX}Concept>" in more  # the closure continues from what it reached (another module's graph)

    async def test_no_declared_domain_skips_the_superclass_query(self):
        client = _make_graph_client([])
        verdicts = await SPARQLValidator(client)._domain_verdicts(self._PAIRS, "demo", None)
        assert set(verdicts.values()) == {None} and client.query.await_count == 1


@pytest.mark.unit
class TestNativeWaivesSchemaMismatch:
    """A domain/range mismatch is waived on the native path's last attempt; Ontop stays fail-closed."""

    async def _translate(self, translator_cls):
        from unittest.mock import MagicMock

        from coa_serve.clients.base import ConverseResult
        from coa_serve.tier2.ontop.sparql_validator import ValidationResult
        from coa_serve.tier2.ontop.tbox_context import TBoxContext

        llm = AsyncMock()
        query = _P + "SELECT ?l WHERE { ?g a ex:Genre ; ex:networkLabel ?l }"
        llm.converse.return_value = ConverseResult(text=f"```sparql\n{query}\n```\nConfidence: 0.8\n")
        translator = translator_cls(AsyncMock(), llm)
        mismatch = ValidationResult(valid=False, error="(domain mismatch)", waivable=True)
        translator._validator = MagicMock(validate=AsyncMock(return_value=mismatch))
        translator._tbox_builder = MagicMock(format_for_prompt=MagicMock(return_value="schema"))
        tbox = TBoxContext(classes=[{"uri": _EX + "Genre", "label": "genre"}], properties=[])
        return await translator.translate("q", "ns", tbox_context=tbox), llm

    async def test_native_runs_it_on_the_last_attempt_at_a_penalty(self):
        from coa_serve.tier2.sparql.nl_to_sparql import NativeNLtoSPARQL

        result, llm = await self._translate(NativeNLtoSPARQL)
        assert result.valid and llm.converse.await_count == 3 and result.confidence < 0.8

    async def test_ontop_keeps_it_fail_closed(self):
        from coa_serve.tier2.ontop.nl_to_sparql import NLtoSPARQL

        result, _ = await self._translate(NLtoSPARQL)
        assert not result.valid
