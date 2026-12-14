# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Whether a name the generated query compares with a label matches what is stored, checked before the query runs.

"Housemates with a network affinity to ABC": the model writes ``FILTER(LCASE(STR(?l)) = "abc")`` (nothing matches,
the label is "American Broadcasting Company (ABC)") or ``CONTAINS(..., "abc")`` (also "NABC Sports"). Only the
literals the query itself compares with a label are looked up, through the caller's ``query`` (the strategy confines
it to the source's named graph with the SPARQL firewall and the caller's grant). First by value, which a store serves
from its predicate-object index without a scan (:func:`exact_query`: the name as written, lower, upper and title case,
plain and ``@en`` — a language the query writes is added; no other tag is guessed). And, whether or not the tested
property holds such a label (an exact label does not hide another entity the name abbreviates), in the class's label
catalog (``label_catalog``: read once, matched in memory): equal in any case (tier 0), the same spelling or a
bracketed abbreviation "(NWB)" (tier 1), a whole word "Northwind Family" (tier 2), or a similar spelling for the
model to judge (tier 3). A higher tier hides a lower one. Alternative names (SKOS altLabel, hiddenLabel) are searched
too; a hidden label is never shown.

The query's own test is then evaluated on the stored labels, a term being (lexical form, language tag): ``STR`` drops
the tag, ``LCASE`` / ``UCASE`` change the case and keep it, ``=`` needs the same form and tag.

* An equality (``=``, ``IN``, a literal in a triple pattern, an anchored REGEX) that a stored label satisfies → fine.
  Otherwise, with stored labels found, the query is rewritten once, told how the name is stored and to use the IRI.
  A negation (``!=``, ``NOT IN``) that no stored label satisfies excludes nothing, and is reported the same way.
* A partial match (CONTAINS, STRSTARTS, STRENDS, an unanchored or word-boundary REGEX) that matches only whole-word
  labels is fine (the question may want every such name). When a label equals or abbreviates the name, the hint is
  conditional: use the IRI if the question names that one entity, keep the filter if it asks for every such name. A
  case-sensitive test that no stored label satisfies is reported.
* Only similar spellings → the closest go to the model, which uses one only if it is the same entity.
* No stored label, or more than :data:`MAX_MATCHES` → the query runs as written (none may be the true answer; more is
  ambiguous).

Label properties: ``rdfs:label`` / ``skos:prefLabel``, properties declared under them, and string properties named
like a label (:data:`~.vocabulary.LABEL_SUFFIXES`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from typing import Any

import structlog
from rdflib import RDF, XSD, Literal, URIRef, Variable
from rdflib.plugins.sparql.parserutils import CompValue

from ..sparql_algebra import SAFE_URI_RE, parse
from .label_catalog import similarity
from .query_rules import algebra_nodes
from .stored_terms import descendants
from .vocabulary import ALT_LABEL_PROPERTIES, HIDDEN_LABEL, LABEL_PROPERTIES, LABEL_SUFFIXES, STRING_RANGES
from .xpath_regex import DECISION_TIMEOUT_S, PATTERN, compile_regex, search, spelled_name, time_budget

MAX_LOOKUPS = 5  # literals looked up per query
MAX_MATCHES = 5  # stored entities offered for one name (candidates or matches); more is ambiguous
_MAX_NAME = 100  # a longer literal is no name; a longer stored label is cut when shown back (both are prompt text)

# The SPARQL functions (§17.4) a label test is written with, as rdflib's algebra names them.
_WRAPPERS = ("Builtin_LCASE", "Builtin_UCASE", "Builtin_STR")  # the case and lexical-form functions
_SUBSTRING = {"Builtin_CONTAINS": "contains", "Builtin_STRSTARTS": "starts", "Builtin_STRENDS": "ends"}
_EQUALITY_OPS = {"=": False, "!=": True, "IN": False, "NOT IN": True}  # operator -> negated


@dataclass(frozen=True)
class LabelUse:
    """A literal the query compares with a label, and the test exactly as written."""

    prop: str
    literal: str
    # "equals" | "triple" | "contains" | "starts" | "ends"; a REGEX that spells the name: "regex_exact" (anchored at
    # both ends) or "regex_part"; a REGEX that is a pattern of spellings: "pattern" (``literal`` is the pattern).
    # See xpath_regex.
    how: str
    class_iri: str = ""
    lang: str = ""  # the literal's language tag as written
    label_chain: tuple[str, ...] = ()  # LCASE / UCASE / STR around the label, innermost first
    literal_chain: tuple[str, ...] = ()  # the same around the literal
    pattern: str = ""  # a REGEX's pattern and flags, as written
    flags: str = ""
    negated: bool = False  # != / NOT IN

    @property
    def partial(self) -> bool:
        """Whether the test finds the name inside a longer label (every test but equality and an anchored REGEX)."""
        return self.how not in ("equals", "triple", "regex_exact")

    def case_insensitive(self) -> LabelUse:
        """The same test, ignoring case: both sides lower-cased, a REGEX with the "i" flag."""
        lower = ("Builtin_LCASE",)
        flags = self.flags if "i" in self.flags else self.flags + "i"
        return replace(
            self, label_chain=self.label_chain + lower, literal_chain=self.literal_chain + lower, flags=flags
        )

    def accepts(self, label: str, lang: str) -> bool:
        """Whether the query's own test holds for a stored label (lexical form, language tag)."""
        row = _apply(self.label_chain, label, lang)
        lit = _apply(self.literal_chain, self.literal, self.lang)
        if self.how == "triple":
            return (label, lang.lower()) == (self.literal, self.lang.lower())
        if self.how == "equals":
            return row[0] == lit[0] and row[1].lower() == lit[1].lower()
        if self.how.startswith("regex_") or self.how == "pattern":
            rx = compile_regex(self.pattern, self.flags)  # the query's own REGEX, as fn:matches reads it
            return bool(rx and search(rx, row[0]))
        text, name = row[0], lit[0]
        if self.how == "starts":
            return text.startswith(name)
        if self.how == "ends":
            return text.endswith(name)
        return name in text  # contains


@dataclass(frozen=True)
class LabelMatch:
    """A stored instance, its label and language, and the tier it matched on (0 equal, 1 abbreviation, 2 word)."""

    iri: str
    label: str
    lang: str
    tier: int
    via: str = ""  # the property holding the label: the one the query tests, or an alternative label
    hidden: bool = False  # held by a hidden label (SKOS §5.4): searched, never shown
    cls: str = ""  # the instance's class, for a name found under another class than the one the query tests


@dataclass(frozen=True)
class MislabeledName:
    """A name the query tests in a way the stored labels do not satisfy, with the instances it stands for."""

    use: LabelUse
    matches: tuple[LabelMatch, ...]
    # "stored_otherwise" | "excludes_nothing" | "case" | "conditional" | "pattern" | "similar" | "several" |
    # "other_class" | "unverified"
    reason: str

    def hint(self) -> str:
        """The feedback line for the rewrite; labels are data, so they are escaped and capped."""
        name = _shown(self.use.literal)
        if self.reason == "pattern":
            return (
                f'REGEX "{name}" tests a pattern of spellings, not a name, so no stored name can be checked against '
                "it. Compare the name as the question gives it (whole name, abbreviation or word, as in the Names "
                "rule): names are looked up in the data and corrected."
            )
        if self.reason == "other_class":
            found = ", ".join(
                f"{_term(m)} ({_local(m.cls)} <{m.iri}>, through {_local(m.via)})" for m in self.matches if not m.hidden
            )
            tested = _local(self.use.class_iri) or _local(self.use.prop)
            return (
                f'No {tested} is named "{name}" ({_local(self.use.prop)} holds no such label), but another class '
                f"holds the name exactly: {found}. If the question means that entity, test the name through its "
                f"class and label property instead, or use its IRI in place of the label test (VALUES ?x {{ <iri> }}), "
                f"and join it the way the ontology links that class. If it does mean a {tested}, keep the test."
            )
        # Where the source returns no IRIs (Ontop builds them from table keys), the stored name itself is the
        # identifier: the rewrite compares with it exactly, which the engine pushes down as a plain equality.
        by_label = bool(self.matches) and not any(m.iri for m in self.matches)
        if self.reason == "similar":
            closest = ", ".join(_term(m) + (f" (<{m.iri}>)" if m.iri else "") for m in self.matches)
            if by_label:
                use = (
                    'exclude it by its stored name instead (FILTER(STR(?l) != "<stored name>"))'
                    if self.use.negated
                    else 'compare with its stored name exactly instead (FILTER(STR(?l) = "<stored name>"))'
                )
            else:
                use = (
                    "exclude that entity by its IRI instead (FILTER(?x != <iri>), or FILTER NOT EXISTS on it)"
                    if self.use.negated
                    else "use its IRI in place of the label test, in the same position (VALUES ?x { <iri> })"
                )
            return (
                f'No stored label is "{name}". The closest stored spellings, most similar first: {closest}. If one '
                f"of them is the entity the question means (the same name, spelled differently), {use}. If none is, "
                "keep the test as written: a similar name of another entity is not the one asked for."
            )
        stored = ", ".join(
            _term(m)
            + (" (an alternative name)" if m.via not in ("", self.use.prop) else "")
            + (f" (<{m.iri}>)" if m.iri else "")
            for m in self.matches
        )
        if by_label:
            names = ", ".join(f'"{_shown(m.label)}"' for m in self.matches)
            test = f"STR(?l) = {names}" if len(self.matches) == 1 else f"STR(?l) IN ({names})"
            use_iri = f"compare with the stored name exactly, in the same position (FILTER({test}))"
        else:
            iris = " ".join(f"<{m.iri}>" for m in self.matches)
            use_iri = f"use the IRI in place of the label test, in the same position (VALUES ?x {{ {iris} }})"
        if self.reason == "several":
            return (
                f'"{name}" names more than one stored entity: {stored}. Decide which one the question means and '
                f"{use_iri} with that one."
            )
        if self.reason == "conditional":
            return (
                f'If the question names the entity "{name}" stands for, it is stored as {stored}: {use_iri}. '
                "If it asks for "
                "every name containing the word, keep the filter."
            )
        if self.reason == "case":
            return (
                f'The test on "{name}" is case-sensitive and matches no stored label; it is stored as {stored}. '
                f"Write the name in its stored form, or {use_iri}."
            )
        if self.reason == "unverified":
            return (
                f'The name "{name}" is stored as {stored}, but this source returns a label without its language tag '
                f"or datatype, so an equality on the label itself cannot be confirmed. {use_iri[0].upper()}"
                f"{use_iri[1:]}."
            )
        lead = "This excludes nothing: the name" if self.reason == "excludes_nothing" else "The name"
        if any(m.tier == 0 and m.via in ("", self.use.prop) for m in self.matches):
            # the stored form as the literal (an index lookup), never a case function around the label
            fix = f"Write the name in its stored form as the literal (with its language tag, if any), or {use_iri}"
        else:
            fix = use_iri[0].upper() + use_iri[1:]
        return f'{lead} "{name}" is stored as {stored}; the test does not match it. {fix}.'


@dataclass(frozen=True)
class NameFinding:
    """What a name the answer's query compares with a label stands for in the data, reported with the answer.

    ``found``: a stored label is the name, in some form or through an alternative name. ``matched``: the query's own
    test holds for it (as written, or the IRI a rewrite put in its place). ``stored``: the stored names it was found
    as, or the closest ones when not found. Hidden labels count, but are never named (SKOS §5.4).

    ``status`` says the same in one word: "matched", "unmatched" (found, the test misses it), "absent" (not found,
    the search was complete), or "source_match_not_found": the exact lookup did not find the name and the search was
    not complete, so it may be stored in another form or class. Never "absent" for an incomplete search. Such a
    finding says why: ``catalog_searched`` (False: other spellings were not searched) and ``holders_cut_short``
    (other entities hold the name, more than could be read).
    """

    name: str
    prop: str
    found: bool
    matched: bool
    stored: tuple[str, ...] = ()
    iris: tuple[str, ...] = ()
    status: str = ""
    catalog_searched: bool = True
    holders_cut_short: bool = False

    @classmethod
    def of(cls, use: LabelUse, status: str, matches: Iterable[LabelMatch]) -> NameFinding:
        """The finding for one name the executed query tests: ``status`` and ``matches`` as :func:`decide` gives."""
        matches = list(matches)
        found = status == "fine" or (status in ("mismatch", "ambiguous") and any(m.tier < 3 for m in matches))
        return cls._shown(use, found, status == "fine", matches)

    @classmethod
    def source_match_not_found(cls, use: LabelUse, *, catalog_searched: bool, holders_cut_short: bool) -> NameFinding:
        """A name the exact lookup did not find, the search not complete: not found, but not known to be absent."""
        return replace(
            cls._shown(use, False, False, []),
            status="source_match_not_found",
            catalog_searched=catalog_searched,
            holders_cut_short=holders_cut_short,
        )

    @classmethod
    def resolved(cls, mislabeled: MislabeledName) -> NameFinding:
        """A name a rewrite replaced by what it is stored as: found, and matched by the rewritten query."""
        return cls._shown(mislabeled.use, True, True, list(mislabeled.matches))

    @classmethod
    def _shown(cls, use: LabelUse, found: bool, matched: bool, matches: list[LabelMatch]) -> NameFinding:
        shown = [m for m in matches if not m.hidden]
        labels = tuple(dict.fromkeys(_shown(m.label) for m in shown))[:MAX_MATCHES]
        iris = tuple(dict.fromkeys(m.iri for m in shown if m.iri))[:MAX_MATCHES]
        return cls(_shown(use.literal), use.prop, found, matched, labels, iris)

    def to_dict(self) -> dict[str, Any]:
        """The finding as the response metadata carries it (the assembler drops the schema terms unless asked)."""
        why = (
            {"catalogSearched": self.catalog_searched, "otherHoldersCutShort": self.holders_cut_short}
            if self.status == "source_match_not_found"
            else {}
        )
        return {
            "name": self.name,
            "found": self.found,
            "matched": self.matched,
            "stored": list(self.stored),
            "property": self.prop,
            "iris": list(self.iris),
            "status": self.status or ("matched" if self.matched else "unmatched" if self.found else "absent"),
            **why,
        }


def trace_names(mislabeled: Iterable[MislabeledName]) -> dict[str, dict[str, Any]]:
    """The names a rewrite was asked for, as the trace shows them.

    How each is stored (hidden labels never named), and why it was rewritten ("stored_otherwise", "similar", ...).
    """
    return {
        _shown(m.use.literal): {
            "stored": list(dict.fromkeys(_shown(x.label) for x in m.matches if not x.hidden))[:MAX_MATCHES],
            "reason": m.reason,
        }
        for m in mislabeled
    }


def hidden_label_properties(tbox: Any) -> frozenset[str]:
    """skos:hiddenLabel and the properties the ontology declares as its sub-properties."""
    hierarchy: Mapping[str, Iterable[str]] = getattr(tbox, "hierarchy", None) or {}
    return frozenset((HIDDEN_LABEL, *descendants(HIDDEN_LABEL, hierarchy)))


def alt_label_properties(tbox: Any) -> tuple[str, ...]:
    """SKOS's alternative and hidden labels, and the properties the ontology declares as their sub-properties."""
    hierarchy: Mapping[str, Iterable[str]] = getattr(tbox, "hierarchy", None) or {}
    declared = [d for p in ALT_LABEL_PROPERTIES for d in descendants(p, hierarchy)]
    return tuple(dict.fromkeys((*ALT_LABEL_PROPERTIES, *declared)))


def label_properties(tbox: Any) -> frozenset[str]:
    """The T-Box's label properties (see the module docstring)."""
    if tbox is None:
        return frozenset(LABEL_PROPERTIES)
    hierarchy: Mapping[str, Iterable[str]] = getattr(tbox, "hierarchy", None) or {}
    declared = {d for p in LABEL_PROPERTIES for d in descendants(p, hierarchy)}
    named = {
        str(p["uri"])
        for p in tbox.properties
        if p.get("uri")
        and re.split(r"[#/]", str(p["uri"]))[-1].lower().endswith(LABEL_SUFFIXES)
        and str(p.get("range") or "") in STRING_RANGES
    }
    return frozenset(LABEL_PROPERTIES) | declared | named


def label_uses(sparql: str, props: Iterable[str]) -> list[LabelUse]:
    """The literals ``sparql`` compares with a label, at most :data:`MAX_LOOKUPS`; none if it does not parse."""
    return label_tests(sparql, props)[0]


def label_tests(sparql: str, props: Iterable[str]) -> tuple[list[LabelUse], int]:
    """(the literals ``sparql`` compares with a label, at most :data:`MAX_LOOKUPS`; how many more it tests).

    The second number counts the tests of a name that cannot be looked up: those past the cap, a literal too long to
    be a name or not a plain string (a typed literal), unless the test excludes (``!=``, ``NOT IN``), which cannot
    empty an answer. (0 and none when it does not parse.)
    """
    try:
        algebra = parse(sparql).algebra
    except Exception:
        return [], 0
    props = set(props)
    nodes = list(algebra_nodes(algebra))
    triples = [t for n in nodes if n.name == "BGP" for t in n.triples]
    types: dict[Variable, set[str]] = {}
    for s, p, o in triples:
        if p == RDF.type and isinstance(o, URIRef) and SAFE_URI_RE.match(str(o)):
            types.setdefault(s, set()).add(str(o))

    def cls(subject: object) -> str:
        found = types.get(subject, set())
        return next(iter(found)) if len(found) == 1 else ""

    labelled: dict[Variable, tuple[str, str]] = {}
    uses = []
    rejected = 0  # tests of a literal that is no name
    for s, p, o in triples:
        if isinstance(p, URIRef) and str(p) in props:
            if isinstance(o, Variable):
                labelled.setdefault(o, (str(p), cls(s)))
            elif _name(o):
                uses.append(LabelUse(str(p), str(o), "triple", cls(s), o.language or ""))
            elif isinstance(o, Literal):
                rejected += 1
    for node in nodes:  # names a VALUES block binds to a label variable: each is a literal the triple compares
        if node.name == "values":
            for row in node.res or []:
                for var, term in row.items():
                    if var in labelled and _name(term):
                        prop, owner = labelled[var]
                        uses.append(LabelUse(prop, str(term), "triple", owner, term.language or ""))
                    elif var in labelled and isinstance(term, Literal):
                        rejected += 1
    for node in nodes:
        for term, use in _comparisons(node):
            if isinstance(term, Variable) and term in labelled:
                if use is None:
                    rejected += 1
                    continue
                prop, owner = labelled[term]
                uses.append(LabelUse(prop, class_iri=owner, **use))
    distinct = list(dict.fromkeys(uses))
    beyond = [u for u in distinct[MAX_LOOKUPS:] if not u.negated]
    return distinct[:MAX_LOOKUPS], rejected + len(beyond)


def _comparisons(node: CompValue) -> list[tuple[object, dict[str, Any] | None]]:
    """(the compared term, the test) for each label-like test of a term with a string literal in ``node``.

    The test is None for an equality or substring test whose literal is no name (too long, typed) and that does not
    exclude: it is not looked up, but the answer depends on it.
    """
    out: list[tuple[object, dict[str, Any] | None]] = []
    if node.name == "RelationalExpression" and node.op in _EQUALITY_OPS:
        negated = _EQUALITY_OPS[node.op]
        others = node.other if node.op in ("IN", "NOT IN") else [node.other]
        sides = [(node.expr, o) for o in others] + ([(node.other, node.expr)] if node.op in ("=", "!=") else [])
        for term, value in sides:
            literal, literal_chain = _chain(value)
            if _name(literal):
                base, chain = _chain(term)
                out.append(
                    (base, dict(literal=str(literal), how="equals", lang=literal.language or "", label_chain=chain,
                                literal_chain=literal_chain, negated=negated))
                )  # fmt: skip
            elif isinstance(literal, Literal) and not negated:
                out.append((_chain(term)[0], None))
    elif (
        node.name == "Builtin_REGEX" and _name(node.pattern) and (node.flags is None or isinstance(node.flags, Literal))
    ):
        pattern, flags = str(node.pattern), str(node.flags or "")
        if compile_regex(pattern, flags) is not None:  # an error in SPARQL (or unreadable here): left as written
            spelled = spelled_name(pattern, flags)
            base, chain = _chain(node.text)
            if spelled == PATTERN:
                test = dict(literal=pattern, how="pattern")
            elif isinstance(spelled, tuple):
                test = dict(literal=spelled[0], how="regex_exact" if spelled[1] else "regex_part")
            else:
                return out
            out.append((base, dict(**test, label_chain=chain, pattern=pattern, flags=flags)))
    elif node.name == "Builtin_REGEX" and isinstance(node.pattern, Literal):
        out.append((_chain(node.text)[0], None))  # a pattern too long to be a name: not looked up
    elif node.name in _SUBSTRING:
        literal, literal_chain = _chain(node.arg2)
        if _name(literal):
            base, chain = _chain(node.arg1)
            out.append(
                (base, dict(literal=str(literal), how=_SUBSTRING[node.name], lang=literal.language or "",
                            label_chain=chain, literal_chain=literal_chain))
            )  # fmt: skip
        elif isinstance(literal, Literal):
            out.append((_chain(node.arg1)[0], None))
    return out


def _chain(term: object) -> tuple[object, tuple[str, ...]]:
    """The term under LCASE / UCASE / STR wrappers, and the wrappers innermost first."""
    chain: list[str] = []
    while isinstance(term, CompValue) and term.name in _WRAPPERS:
        chain.append(term.name)
        term = term.arg
    return term, tuple(reversed(chain))


def _apply(chain: Iterable[str], lexical: str, lang: str) -> tuple[str, str]:
    for wrapper in chain:
        if wrapper == "Builtin_STR":
            lang = ""
        elif wrapper == "Builtin_LCASE":
            lexical = lexical.lower()
        else:
            lexical = lexical.upper()
    return lexical, lang


def _name(term: object) -> bool:
    """A string literal that can be a name: plain or language-tagged, printable, not too long."""
    return (
        isinstance(term, Literal)
        and term.datatype in (None, XSD.string)
        and 0 < len(str(term).strip()) <= _MAX_NAME
        and str(term).isprintable()
    )


# Rows read per name looked up under other classes. A read that returns all of them may have stopped short of other
# holders (of a class the model cannot query, or of one it can), so it never counts as a complete search.
ELSEWHERE_ROWS = 50


def exact_label_query(use: LabelUse) -> str:
    """The stored labels of the tested property equal to the name in its usual cases: for a source without IRIs."""
    name = use.literal.strip()
    forms = dict.fromkeys((name, name.lower(), name.upper(), name.title()))
    values = " ".join(_string(f) for f in forms)
    typed = f" ?s a <{use.class_iri}> ." if use.class_iri else ""
    return (
        f"SELECT DISTINCT ?l WHERE {{ VALUES ?l {{ {values} }} ?s <{use.prop}> ?l .{typed} }} LIMIT {MAX_MATCHES + 1}"
    )


def elsewhere_query(use: LabelUse, props: Iterable[str]) -> str:
    """The instances whose label on one of ``props`` (other label properties) is the name: an index lookup.

    Any class: the query tested the name on one class's label, and the name may be another class's. Its usual
    cases and language tags, as :func:`exact_query`. The instances' types are read separately
    (:func:`elsewhere_types_query`): a type pattern here could be where the store starts, reading every typed
    subject of a large graph.
    """
    return (
        f"SELECT ?s (STR(?l) AS ?label) (LANG(?l) AS ?lang) ?p WHERE {{ {_name_lookup(props, name_forms(use))} }} "
        f"LIMIT {ELSEWHERE_ROWS}"
    )


def elsewhere_types_query(iris: Iterable[str], classes: Iterable[str] = ()) -> str | None:
    """The queryable ``classes`` the instances :func:`elsewhere_query` found are typed with: point lookups by IRI.

    Only those classes are asked for, so an instance typed many times (supertypes, owl:NamedIndividual) cannot use
    up the row limit; None when there is no IRI or no class to ask about.
    """
    safe = [i for i in dict.fromkeys(iris) if SAFE_URI_RE.match(i)]
    kinds = [c for c in dict.fromkeys(classes) if SAFE_URI_RE.match(c)]
    if not safe or not kinds:
        return None
    values = " ".join(f"<{i}>" for i in safe)
    types = " ".join(f"<{c}>" for c in kinds)
    return (
        f"SELECT ?s ?type WHERE {{ VALUES ?s {{ {values} }} VALUES ?type {{ {types} }} ?s a ?type . }} "
        f"LIMIT {len(safe) * len(kinds)}"
    )


def with_types(rows: Iterable[Mapping[str, Any]], types: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """The name rows of :func:`elsewhere_query`, one per (instance, type) from :func:`elsewhere_types_query`."""
    by_iri: dict[str, list[str]] = {}
    for t in types:
        by_iri.setdefault(str(t.get("s") or ""), []).append(str(t.get("type") or ""))
    return [{**r, "type": typ} for r in rows for typ in by_iri.get(str(r.get("s") or ""), [])]


def elsewhere_matches(
    rows: Iterable[Mapping[str, Any]], classes: Iterable[str], most: int | None = MAX_MATCHES
) -> tuple[LabelMatch, ...]:
    """The instances an :func:`elsewhere_query` found, typed with a class of ``classes`` (the queryable ones).

    An instance typed with several of them is named once, with the most specific listed class it was found as
    (the first in ``classes`` order, which lists subclasses with their parents), by class and IRI, at most ``most``
    of them (all when None: the caller then knows whether there are more than it names).
    """
    order = {c: i for i, c in enumerate(dict.fromkeys(classes))}
    best: dict[str, tuple[int, LabelMatch]] = {}
    for row in rows:
        iri, cls = str(row.get("s") or ""), str(row.get("type") or "")
        if cls not in order or not SAFE_URI_RE.match(iri):
            continue
        m = LabelMatch(iri, str(row.get("label") or ""), str(row.get("lang") or ""), 0, str(row.get("p") or ""),
                       cls=cls)  # fmt: skip
        if iri not in best or order[cls] < best[iri][0]:
            best[iri] = (order[cls], m)
    return tuple(m for _, m in sorted(best.values(), key=lambda x: (x[1].cls, x[1].iri)))[:most]


def exact_query(use: LabelUse, alternatives: Iterable[str] = ALT_LABEL_PROPERTIES) -> str:
    """The instances whose label is the name as written or in another case, plain or tagged: an index lookup.

    The label is the property the query tests or one of the ``alternatives`` (by default SKOS's alternative and
    hidden labels): a resource is found by any of its names.
    """
    lookup = _name_lookup((use.prop, *alternatives), name_forms(use), use.class_iri)
    return f"SELECT ?s (STR(?l) AS ?label) (LANG(?l) AS ?lang) ?p WHERE {{ {lookup} }} LIMIT {MAX_MATCHES + 1}"


def name_forms(use: LabelUse) -> list[str]:
    """The name as written, lower, upper and title case, plain and tagged (English and the test's own tag)."""
    name = use.literal.strip()
    forms = dict.fromkeys((name, name.lower(), name.upper(), name.title()))
    tags = dict.fromkeys(("", "en", use.lang.lower()))
    return [_string(f) + (f"@{t}" if t else "") for f in forms for t in tags]


def _name_lookup(props: Iterable[str], literals: Iterable[str], class_iri: str = "") -> str:
    """``?s`` holding one of ``literals`` through one of ``props``: one branch per (property, literal).

    Each branch is the literal written in the triple pattern, the shape the store answers from its predicate-object
    index, found or not, in milliseconds. A ``VALUES`` block joined in instead can be planned as a scan of the
    property, which on a large graph runs to the timeout when the name is not stored.
    """
    typed = f" ?s a <{class_iri}> ." if class_iri else ""
    literals = list(literals)
    return " UNION ".join(
        f"{{ ?s <{p}> {lit} .{typed} FILTER(isIRI(?s)) BIND({lit} AS ?l) BIND(<{p}> AS ?p) }}"
        for p in dict.fromkeys(props)
        for lit in literals
    )


def decide(
    use: LabelUse,
    exact_rows: Iterable[Mapping[str, Any]],
    scan_rows: Iterable[Mapping[str, Any]] = (),
    hidden: Iterable[str] = (HIDDEN_LABEL,),
) -> tuple[str, tuple[LabelMatch, ...], str]:
    """Classify a label test; a REGEX that runs out of its time budget leaves the query as written.

    Status "unknown" with reason ``regex_timeout`` then: nothing is claimed about the name, the query is not rewritten.
    """
    try:
        with time_budget(DECISION_TIMEOUT_S):
            return _decide(use, exact_rows, scan_rows, frozenset(hidden))
    except TimeoutError:
        logger.info("sparql_label_regex_timeout", pattern_length=len(use.pattern), flags=use.flags)
        return "unknown", (), "regex_timeout"


def _decide(
    use: LabelUse,
    exact_rows: Iterable[Mapping[str, Any]],
    scan_rows: Iterable[Mapping[str, Any]],
    hidden: frozenset[str],  # the hidden labels: searched, never shown
) -> tuple[str, tuple[LabelMatch, ...], str]:
    """(status, the matches to name, reason): status "fine" | "none" | "ambiguous" | "mismatch".

    ``exact_rows`` answer :func:`exact_query`, ``scan_rows`` the class's catalog (``label_catalog``, read whether or
    not an exact row is the tested property's: an exact label may not hide another entity the name stands for);
    ``hidden`` are the hidden-label properties (:func:`hidden_label_properties`).

    Reason ``"unverified"``: the source returned no IRIs and an exact stored name equals the name as the query writes
    it, but the query compares the label term itself, whose language tag and datatype such a source does not return,
    so the test is neither known to match nor to miss. It drives a rewrite to the lexical form (``STR``) and is never
    reported as a mismatch.
    """
    found = [_match(r, 0, hidden) for r in exact_rows] + [_match(r, None, hidden) for r in scan_rows]
    best_of: dict[tuple[str, str, str, str], LabelMatch] = {}
    for m in found:
        if m is not None and ((k := (m.iri, m.label, m.lang, m.via)) not in best_of or m.tier < best_of[k].tier):
            best_of[k] = m
    matches = list(best_of.values())
    if not matches:
        return "none", (), ""
    best = min(m.tier for m in matches)
    # The name itself (tier 0) and the same name otherwise written or abbreviated (tier 1) all stand for it: an
    # exact label does not hide another entity the name abbreviates ("ABC" and "American Broadcasting Company (ABC)").
    chosen = tuple(m for m in matches if m.tier <= 1) if best <= 1 else tuple(m for m in matches if m.tier == best)
    # The query's test only sees the property it names: a name found through an alternative label fails it.
    accepted = [m for m in matches if m.via in ("", use.prop) and _holds(use, m)]
    if best == 3:
        if accepted and not use.negated:
            return "fine", (), ""  # the query's own test finds labels already
        # Only similar spellings: the closest, for the model to judge (never "ambiguous": they are ranked candidates).
        return (
            "mismatch",
            tuple(sorted(chosen, key=lambda m: -similarity(use.literal, m.label)))[:MAX_MATCHES],
            "similar",
        )
    if use.partial:
        if not accepted:
            # "case" only when the query's own test, made case-insensitive, would find a label it tests
            blind = use.case_insensitive()
            same_but_case = any(m.via in ("", use.prop) and blind.accepts(m.label, m.lang) for m in matches)
            reason = "case" if same_but_case else "stored_otherwise"
        elif best <= 1:
            reason = "conditional"  # it also matches the entity the name may stand for, and maybe others
        else:
            return "fine", (), ""
    elif any(m.tier == 0 for m in accepted):
        # entities by IRI, or by stored name where the source has no IRIs; hidden labels never cause a rewrite
        named = {_entity(m) for m in chosen if not m.hidden}
        if use.negated or len(named) <= 1 or {_entity(m) for m in accepted if m.tier == 0} >= named:
            return "fine", (), ""  # the test already finds every entity the name stands for
        reason = "several"
    elif any(m.tier == 0 and _unconfirmed(use, m) for m in matches):
        reason = "unverified"
    else:
        reason = "excludes_nothing" if use.negated else "stored_otherwise"
    if len(chosen) > MAX_MATCHES:
        return "ambiguous", chosen, reason
    return "mismatch", chosen, reason


def _entity(m: LabelMatch) -> str:
    return m.iri or m.label.casefold()


def _term_unknown(use: LabelUse, m: LabelMatch) -> bool:
    """Whether the stored term is not known well enough for the query's equality on it.

    A match read without its IRI (a source that maps labels from table columns) is read without its language tag
    or datatype either: an equality on the term itself is then not known to hold, only one on its lexical form
    (``STR``), or a string function, which reads the lexical form anyway.
    """
    return not m.iri and use.how in ("equals", "triple") and "Builtin_STR" not in use.label_chain


def _holds(use: LabelUse, m: LabelMatch) -> bool:
    """Whether the query's own test holds for a stored label (never claimed where the stored term is not known)."""
    return not _term_unknown(use, m) and use.accepts(m.label, m.lang)


def _unconfirmed(use: LabelUse, m: LabelMatch) -> bool:
    """Whether the query's test would hold on the stored label's lexical form, which the source cannot confirm."""
    return _term_unknown(use, m) and use.accepts(m.label, m.lang)


def _match(row: Mapping[str, Any], tier: int | None, hidden: frozenset[str] = frozenset()) -> LabelMatch | None:
    iri, found = str(row.get("s") or ""), str(row.get("tier", "")) if tier is None else str(tier)
    by_label = row.get("by") == "label"  # a source without IRIs: the stored name identifies the match
    if not ((by_label and not iri) or SAFE_URI_RE.match(iri)) or not found.isdigit():
        return None
    via = str(row.get("p") or "")
    return LabelMatch(iri, str(row.get("label") or ""), str(row.get("lang") or ""), int(found), via, via in hidden)


def _local(iri: str) -> str:
    """The local name of an IRI, for a hint (escaped as data)."""
    return _shown(re.split(r"[#/]", iri)[-1]) if iri else ""


def _term(m: LabelMatch) -> str:
    if m.hidden:
        return "(found by a hidden label)"
    return f'"{_shown(m.label)}"' + (f"@{m.lang}" if m.lang and re.fullmatch(r"[A-Za-z0-9-]{1,20}", m.lang) else "")


def _string(text: str) -> str:
    """A SPARQL string literal for ``text``."""
    return '"' + text.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "\\r") + '"'


def _shown(text: str) -> str:
    text = "".join(c if c.isprintable() else " " for c in text).replace("\\", "\\\\").replace('"', '\\"')
    return text[:_MAX_NAME] + ("..." if len(text) > _MAX_NAME else "")


logger = structlog.get_logger(__name__)


def prompt_text(text: str) -> str:
    """``text`` for inside a quoted prompt value: unprintable characters as spaces, backslash and quote escaped."""
    return "".join(c if c.isprintable() else " " for c in text).replace("\\", "\\\\").replace('"', '\\"')
