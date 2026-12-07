# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The standard RDF vocabulary terms the graph Tier-2 path relies on, and what each is used for.

These are W3C terms (RDF, RDFS, OWL, SKOS, XSD), taken from rdflib's own definitions rather than spelled out here. Their
IRIs are permanent: new versions of these vocabularies add terms but never change existing ones. A term missing from a
set below only means the check that uses it skips that term (the query runs as written); it never rejects a query.
"""

from __future__ import annotations

from rdflib.namespace import OWL, RDF, RDFS, SKOS, XSD

# ── Schema navigation ─────────────────────────────────────────────────────────
# Predicates that describe the ontology rather than the data. The ontology lives in COA's catalog, not in a source's
# data graph, so a generated query that navigates it (``?p rdfs:subPropertyOf* ind:hasInterest``) normally matches
# nothing and returns an empty answer that looks valid. The no-inference check (``stored_terms``) asks the source
# whether it holds such triples, and has the query rewritten when it does not; a taxonomy stored as data still runs.
SCHEMA_PREDICATES: frozenset[str] = frozenset(
    map(
        str,
        (
            RDFS.subClassOf,
            RDFS.subPropertyOf,
            RDFS.domain,
            RDFS.range,
            OWL.equivalentClass,
            OWL.equivalentProperty,
            OWL.inverseOf,
        ),
    )
)

# ── Labels ────────────────────────────────────────────────────────────────────
# The generic label properties. The stored-label check (``stored_labels``) treats these, the properties declared as
# their sub-properties, and a string-valued property named like a label (LABEL_SUFFIXES) as holding names.
LABEL_PROPERTIES: tuple[str, ...] = (str(RDFS.label), str(SKOS.prefLabel))

# SKOS's other lexical labels of a resource (SKOS Reference §5): alternative names (abbreviations, synonyms) and
# hidden ones (misspellings, for search). The stored-label check also looks a name up in these, beside the property
# the query tests, so a resource is found by any of its names.
ALT_LABEL_PROPERTIES: tuple[str, ...] = (str(SKOS.altLabel), str(SKOS.hiddenLabel))
HIDDEN_LABEL = str(SKOS.hiddenLabel)  # SKOS §5.4: for search, not for display: never quoted back

# Local-name endings of a datatype property that holds a name when the ontology declares no label hierarchy
# (genreLabel, networkName, title). Lower-case; compared case-insensitively.
LABEL_SUFFIXES: tuple[str, ...] = ("label", "name", "title")

# Ranges a label property may declare: plain or language-tagged strings ("" = no range declared).
STRING_RANGES: frozenset[str] = frozenset({"", str(XSD.string), str(RDF.langString), str(RDFS.Literal)})
