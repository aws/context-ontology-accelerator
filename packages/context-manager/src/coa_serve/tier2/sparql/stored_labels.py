# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Check labels against the authorized source. Hidden labels can match but must stay out of feedback."""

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

logger = structlog.get_logger(__name__)

MAX_LOOKUPS = 5  # literals looked up per query
MAX_MATCHES = 5  # stored entities offered for one name (candidates or matches); more is ambiguous
_MAX_NAME = 100  # a longer literal is no name; a longer stored label is cut when shown back (both are prompt text)

_WRAPPERS = ("Builtin_LCASE", "Builtin_UCASE", "Builtin_STR")  # the case and lexical-form functions
_SUBSTRING = {"Builtin_CONTAINS": "contains", "Builtin_STRSTARTS": "starts", "Builtin_STRENDS": "ends"}
_EQUALITY_OPS = {"=": False, "!=": True, "IN": False, "NOT IN": True}  # operator -> negated


@dataclass(frozen=True)
class LabelUse:
    """A literal the query compares with a label, and the test exactly as written."""

    prop: str
    literal: str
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
        """Apply the query's comparison to the stored lexical form and language tag. A REGEX match can time out."""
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
        if self.reason == "similar":
            closest = ", ".join(f"{_term(m)} (<{m.iri}>)" for m in self.matches)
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
            _term(m) + (" (an alternative name)" if m.via not in ("", self.use.prop) else "") + f" (<{m.iri}>)"
            for m in self.matches
        )
        iris = [f"<{m.iri}>" for m in self.matches]
        if self.use.negated:
            use_iri = f"exclude the matching entities by IRI (FILTER(?x NOT IN ({', '.join(iris)})))"
        else:
            use_iri = f"use the IRI in place of the label test, in the same position (VALUES ?x {{ {' '.join(iris)} }})"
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
        lead = "This excludes nothing: the name" if self.reason == "excludes_nothing" else "The name"
        if any(m.tier == 0 and m.via in ("", self.use.prop) for m in self.matches):
            fix = f"Write the name in its stored form as the literal (with its language tag, if any), or {use_iri}"
        else:
            fix = use_iri[0].upper() + use_iri[1:]
        return f'{lead} "{name}" is stored as {stored}; the test does not match it. {fix}.'


@dataclass(frozen=True)
class NameFinding:
    """Describe whether the source contains the name (``found``) and the query selects it (``matched``).

    ``stored`` contains matching or suggested public labels. Never disclose hidden labels (SKOS §5.4).
    """

    name: str
    prop: str
    found: bool
    matched: bool
    stored: tuple[str, ...] = ()
    iris: tuple[str, ...] = ()

    @classmethod
    def of(cls, use: LabelUse, status: str, matches: Iterable[LabelMatch]) -> NameFinding:
        """The finding for one name the executed query tests: ``status`` and ``matches`` as :func:`decide` gives."""
        matches = list(matches)
        found = status == "fine" or (status in ("mismatch", "ambiguous") and any(m.tier < 3 for m in matches))
        return cls._shown(use, found, status == "fine", matches)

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
        return {
            "name": self.name,
            "found": self.found,
            "matched": self.matched,
            "stored": list(self.stored),
            "property": self.prop,
            "iris": list(self.iris),
        }


def trace_names(mislabeled: Iterable[MislabeledName]) -> dict[str, dict[str, Any]]:
    """The names a rewrite was asked for, as the trace shows them: how each is stored, and why it was rewritten."""
    return {
        _shown(m.use.literal): {
            "stored": list(dict.fromkeys(_shown(x.label) for x in m.matches if not x.hidden))[:MAX_MATCHES],
            "reason": m.reason,
        }
        for m in mislabeled
    }


def _label_hierarchy(tbox: Any, roots: tuple[str, ...]) -> tuple[str, ...]:
    hierarchy = getattr(tbox, "hierarchy", None) or {}
    children = (child for root in roots for child in descendants(root, hierarchy))
    return tuple(dict.fromkeys((*roots, *children)))


def hidden_label_properties(tbox: Any) -> frozenset[str]:
    """skos:hiddenLabel and the properties the ontology declares as its sub-properties."""
    return frozenset(_label_hierarchy(tbox, (HIDDEN_LABEL,)))


def alt_label_properties(tbox: Any) -> tuple[str, ...]:
    """SKOS's alternative and hidden labels, and the properties the ontology declares as their sub-properties."""
    return _label_hierarchy(tbox, ALT_LABEL_PROPERTIES)


def label_properties(tbox: Any) -> frozenset[str]:
    """The T-Box's label properties (see the module docstring)."""
    declared = _label_hierarchy(tbox, LABEL_PROPERTIES)
    named = {
        str(p["uri"])
        for p in (tbox.properties if tbox is not None else ())
        if p.get("uri")
        and re.split(r"[#/]", str(p["uri"]))[-1].lower().endswith(LABEL_SUFFIXES)
        and str(p.get("range") or "") in STRING_RANGES
    }
    return frozenset(declared) | named


def label_uses(sparql: str, props: Iterable[str]) -> list[LabelUse]:
    """The literals ``sparql`` compares with a label, at most :data:`MAX_LOOKUPS`; none if it does not parse."""
    try:
        algebra = parse(sparql).algebra
    except Exception as e:  # rdflib raises a bare Exception for an unknown prefix, a ParseException for syntax
        logger.info("sparql_label_uses_unparsed", error_type=type(e).__name__)
        return []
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
    for s, p, o in triples:
        if isinstance(p, URIRef) and str(p) in props:
            if isinstance(o, Variable):
                labelled.setdefault(o, (str(p), cls(s)))
            elif _name(o):
                uses.append(LabelUse(str(p), str(o), "triple", cls(s), o.language or ""))
    for node in nodes:  # names a VALUES block binds to a label variable: each is a literal the triple compares
        if node.name == "values":
            for row in node.res or []:
                for var, term in row.items():
                    if var in labelled and _name(term):
                        prop, owner = labelled[var]
                        uses.append(LabelUse(prop, str(term), "triple", owner, term.language or ""))
    for node in nodes:
        for term, use in _comparisons(node):
            if isinstance(term, Variable) and term in labelled:
                prop, owner = labelled[term]
                uses.append(LabelUse(prop, class_iri=owner, **use))
    return list(dict.fromkeys(uses))[:MAX_LOOKUPS]


def _comparisons(node: CompValue) -> list[tuple[object, dict[str, Any]]]:
    """(the compared term, the test) for each label-like test of a term with a string literal in ``node``."""
    out: list[tuple[object, dict[str, Any]]] = []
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
    elif (
        node.name == "Builtin_REGEX" and _name(node.pattern) and (node.flags is None or isinstance(node.flags, Literal))
    ):
        pattern, flags = str(node.pattern), str(node.flags or "")
        spelled = spelled_name(pattern, flags)
        if spelled == PATTERN:
            name, how = pattern, "pattern"
        elif isinstance(spelled, tuple):
            name, exact = spelled
            how = "regex_exact" if exact else "regex_part"
        else:
            return out
        base, chain = _chain(node.text)
        out.append((base, dict(literal=name, how=how, label_chain=chain, pattern=pattern, flags=flags)))
    elif node.name in _SUBSTRING:
        literal, literal_chain = _chain(node.arg2)
        if _name(literal):
            base, chain = _chain(node.arg1)
            out.append(
                (base, dict(literal=str(literal), how=_SUBSTRING[node.name], lang=literal.language or "",
                            label_chain=chain, literal_chain=literal_chain))
            )  # fmt: skip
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


# Rows read per name looked up under other classes: an instance is one row per type it carries.
_ELSEWHERE_ROWS = 50


def elsewhere_query(use: LabelUse, props: Iterable[str]) -> str:
    """Look up the name across other label properties by value. Read types separately to avoid a full class scan."""
    return (
        f"SELECT ?s (STR(?l) AS ?label) (LANG(?l) AS ?lang) ?p WHERE {{ {_name_lookup(props, name_forms(use))} }} "
        f"LIMIT {_ELSEWHERE_ROWS}"
    )


def elsewhere_types_query(iris: Iterable[str], classes: Iterable[str] = ()) -> str | None:
    """Look up only queryable types for the matched IRIs so unrelated types cannot consume the row limit."""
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


def elsewhere_matches(rows: Iterable[Mapping[str, Any]], classes: Iterable[str]) -> tuple[LabelMatch, ...]:
    """Return each matched instance once, using the first queryable class in specificity order."""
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
    return tuple(m for _, m in sorted(best.values(), key=lambda x: (x[1].cls, x[1].iri)))[:MAX_MATCHES]


def exact_query(use: LabelUse, alternatives: Iterable[str] = ALT_LABEL_PROPERTIES) -> str:
    """Look up the label and its case and language variants on the tested property and its alternatives."""
    lookup = _name_lookup((use.prop, *alternatives), name_forms(use), use.class_iri)
    return f"SELECT ?s (STR(?l) AS ?label) (LANG(?l) AS ?lang) ?p WHERE {{ {lookup} }} LIMIT {MAX_MATCHES + 1}"


def name_forms(use: LabelUse) -> list[str]:
    """The name as written, lower, upper and title case, plain and tagged (English and the test's own tag)."""
    name = use.literal.strip()
    forms = dict.fromkeys((name, name.lower(), name.upper(), name.title()))
    tags = dict.fromkeys(("", "en", use.lang.lower()))
    return [_string(f) + (f"@{t}" if t else "") for f in forms for t in tags]


def _name_lookup(props: Iterable[str], literals: Iterable[str], class_iri: str = "") -> str:
    """Use one predicate-object index lookup per (property, literal). A joined VALUES block can cause a full scan."""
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
    """Classify a label test. A regex timeout leaves the query unchanged, and hidden labels stay out of feedback."""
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
    chosen = tuple(m for m in matches if m.tier <= max(1, best))
    # The query's test only sees the property it names: a name found through an alternative label fails it.
    accepted = [m for m in matches if m.via in ("", use.prop) and use.accepts(m.label, m.lang)]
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
        # Hidden labels never cause a rewrite.
        named = {m.iri for m in chosen if not m.hidden}
        if use.negated or len(named) <= 1 or {m.iri for m in accepted if m.tier == 0} >= named:
            return "fine", (), ""  # the test already finds every entity the name stands for
        reason = "several"
    else:
        reason = "excludes_nothing" if use.negated else "stored_otherwise"
    if len(chosen) > MAX_MATCHES:
        return "ambiguous", chosen, reason
    return "mismatch", chosen, reason


def _match(row: Mapping[str, Any], tier: int | None, hidden: frozenset[str] = frozenset()) -> LabelMatch | None:
    iri, found = str(row.get("s") or ""), str(row.get("tier", "")) if tier is None else str(tier)
    if not SAFE_URI_RE.match(iri) or not found.isdigit():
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


def prompt_text(text: str) -> str:
    """``text`` for inside a quoted prompt value: unprintable characters as spaces, backslash and quote escaped."""
    return "".join(c if c.isprintable() else " " for c in text).replace("\\", "\\\\").replace('"', '\\"')


def _shown(text: str) -> str:
    text = prompt_text(text)
    return text[:_MAX_NAME] + ("..." if len(text) > _MAX_NAME else "")
