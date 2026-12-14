# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The names a generated SPARQL query compares with labels, looked up on the source before the query runs.

Shared by the strategies that run SPARQL: the native graph strategy (the query runs on the store) and Ontop (it is
translated to SQL over the mapped tables). The engine is passed in: ``confine`` turns a lookup into the text the
source runs (the graph firewall, or nothing where the engine authorizes itself) and raises when the caller may not run
it; ``run`` executes it. The lookup itself is the same everywhere (see ``stored_labels`` for the tests and verdicts,
``label_catalog`` for the matching):

1. the exact name, by value: an index lookup;
2. the class's label catalog (opt in, ``nameCatalog``): read once an hour, matched in memory, whether or not the
   tested property holds the name exactly (an exact label does not hide another entity the name abbreviates);
3. where the tested property does not hold the name, the other label properties (rdfs:label and skos:prefLabel
   included) of the queryable classes: an instance of another class that holds it exactly.

``scope`` separates the caches: the source and graph, and whatever decides what the caller may read there.

``by_label``: the source returns no IRIs (Ontop builds them from table keys), so only the tested property's labels
are read, and the rewrite names the stored label itself (``FILTER(STR(?l) = "Coca-Cola")``), which the engine pushes
down as a plain equality. Alternative and hidden labels are not searched there.
"""

from __future__ import annotations

import asyncio
import contextlib
import time
from collections.abc import Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any

import structlog

from ...clients.neptune import DEFAULT_MAX_RESULTS
from ...clients.ttl_cache import TtlLruCache
from ...timeouts import env_count, env_seconds
from ..sparql_algebra import SAFE_URI_RE, parse
from .label_catalog import LabelCatalog, catalog_query, label_catalog_query
from .query_rules import algebra_nodes
from .stored_labels import (
    ELSEWHERE_ROWS,
    MAX_MATCHES,
    LabelMatch,
    LabelUse,
    MislabeledName,
    NameFinding,
    alt_label_properties,
    decide,
    elsewhere_matches,
    elsewhere_query,
    elsewhere_types_query,
    exact_label_query,
    exact_query,
    hidden_label_properties,
    label_properties,
    label_tests,
    name_forms,
    with_types,
)
from .vocabulary import LABEL_PROPERTIES

logger = structlog.get_logger(__name__)

Rows = list[Mapping[str, Any]]
# (the text the source runs, the result cap it applies) for a lookup; raises when the caller may not run it.
Confine = Callable[[str], tuple[str, int]]
Run = Callable[[str], Awaitable[Rows]]
_Key = tuple[str, ...]
_Outcome = tuple[LabelUse, str, tuple[LabelMatch, ...], str]  # (use, status, matches, reason), as decide gives
# What a name's lookups found: (exact rows, catalog rows, whether the search was complete, the name's rows under other
# classes, whether those were cut short: more holders than were read, the catalog's part: "off" | "read" | "not_read")
_Rows = tuple[tuple[dict, ...], tuple[dict, ...], bool, tuple[dict, ...], bool, str]
_TRACE_NAME = 80  # a name is cut to this in the trace, as in the logs


@dataclass
class NameTrace:
    """What the name check did with each label test of one query, for the trace (``detail``).

    Filled while the check runs: a name whose lookup had not finished when the check was cut short (the request's
    time) stays ``"exact": "not_finished"``. Holds only what the lookups returned (or the cache held): recording it
    reads nothing more from the source.
    """

    names: list[dict[str, Any]] = field(default_factory=list)
    not_looked_up: int = 0  # label tests past the lookup cap, or of a literal that is no name
    failed: str = ""  # the check itself failed (the error type): no name was looked up
    done: bool = False  # the check ran to the end (False: cut short, e.g. by the request's time)
    skipped: str = ""  # no lookup was made at all, and why (e.g. "execute=false")

    def detail(self, schema_visible: bool = False) -> dict[str, Any]:
        """The trace step detail (``reason`` "sparql_name_check"); the caller adds the strategy and the query.

        The tested property and class, and the candidates' IRIs and classes, are schema terms: shown only to a caller
        who may see the schema (``schema_visible``, the ``includeDebugInfo`` gate ``metadata.names`` uses). The names,
        what each lookup found, the candidates' labels and tiers are always shown.
        """
        names = self.names if schema_visible else [_without_schema(n) for n in self.names]
        detail: dict[str, Any] = {"reason": "sparql_name_check", "names": names}
        if self.not_looked_up:
            detail["notLookedUp"] = self.not_looked_up
        if self.failed:
            detail["failed"] = self.failed
        if self.skipped:
            detail["skipped"] = self.skipped
        elif not self.done and not self.failed:
            detail["timedOut"] = True
        return detail

    def worth_recording(self) -> bool:
        """Whether there is anything to show: a label test, one not looked up, or a check that did not finish."""
        return bool(self.names or self.not_looked_up or self.failed or (not self.done and not self.skipped))


def _trace_name(text: str) -> str:
    """A name as the trace shows it: printable, cut like the logs cut it."""
    text = "".join(c if c.isprintable() else " " for c in text)
    return text[:_TRACE_NAME] + ("..." if len(text) > _TRACE_NAME else "")


_SCHEMA_KEYS = ("property", "class")


def _without_schema(note: Mapping[str, Any]) -> dict[str, Any]:
    """A name's trace entry without schema terms: the tested property and class, the candidates' IRIs and classes."""
    shown = {k: v for k, v in note.items() if k not in _SCHEMA_KEYS}
    if "candidates" in shown:
        shown["candidates"] = [{k: v for k, v in c.items() if k in ("label", "tier")} for c in shown["candidates"]]
    return shown


def _note(use: LabelUse) -> dict[str, Any]:
    """A label test's trace entry before its lookup has run (see :class:`NameTrace`)."""
    return {
        "name": _trace_name(use.literal),
        "property": use.prop,
        "class": use.class_iri,
        "test": use.how,
        "negated": use.negated,
        "exact": "not_finished",
        "catalog": "",
        "status": "unchecked",
    }


def _exact_state(use: LabelUse, exact: Iterable[Mapping[str, Any]]) -> tuple[str, list[str]]:
    """(whether the exact lookup found the name, the stored labels it found on the tested property).

    "found": stored as written (form and language tag); "found_case_variant": in another case; "found_tag_variant":
    the same form under another language tag (or none); "found_other_label": only on another label property;
    "not_found". The lookup by value asks for the name in several cases and tags (see ``name_forms``).
    """
    rows = list(exact)
    primary = [r for r in rows if str(r.get("p") or "") in ("", use.prop)]
    if not primary:
        return ("found_other_label" if rows else "not_found"), []
    stored = list(dict.fromkeys(_trace_name(str(r.get("label") or "")) for r in primary))[:MAX_MATCHES]
    forms = {(str(r.get("label") or ""), str(r.get("lang") or "").lower()) for r in primary}
    if (use.literal, use.lang.lower()) in forms:
        return "found", stored
    if any(label == use.literal for label, _ in forms):
        return "found_tag_variant", stored
    return "found_case_variant", stored


def _candidates(matches: Iterable[LabelMatch]) -> list[dict[str, Any]]:
    """The stored entities named for a name, as the trace shows them (a hidden label is never named)."""
    return [
        {"label": _trace_name(m.label), "iri": m.iri, "tier": m.tier, **({"class": m.cls} if m.cls else {})}
        for m in matches
        if not m.hidden
    ][:MAX_MATCHES]


async def bounded_check(check: Awaitable[Any], deadline: Any, default: Any = None) -> Any:
    """The check within half the request's remaining time, so the answer query keeps the rest; ``default`` past it.

    ``default`` is [] unless given. A catalog read still in flight keeps running (it is shielded) and serves the next
    question.
    """
    remaining = deadline.remaining_s() if deadline is not None else None
    try:
        return await asyncio.wait_for(check, timeout=remaining / 2 if remaining is not None else None)
    except TimeoutError:
        logger.info("sparql_label_check_timed_out", budget_s=remaining)
        return [] if default is None else default


def empty_answer(sparql: str, rows: Iterable[Mapping[str, Any]]) -> bool:
    """Whether an answer found nothing: no rows, or only aggregates (COUNT, SUM, ...) that are all zero.

    Read off the query, not the values: a "0" label or id is an answer, a COUNT of 0 is not one.
    """
    rows = list(rows)
    if not rows:
        return True
    counted = _aggregate_columns(sparql)

    def zero(value: object) -> bool:
        try:
            return float(str(value)) == 0
        except ValueError:
            return False

    return bool(counted) and all(set(row) <= counted and all(zero(v) for v in row.values()) for row in rows)


def _aggregate_columns(sparql: str) -> set[str]:
    """The projected variables bound to an aggregate (not to a group key, which rdflib binds through SAMPLE)."""
    try:
        algebra = parse(sparql).algebra
    except Exception:
        return set()
    aggregates = {
        str(a.res)
        for n in algebra_nodes(algebra)
        if n.name == "AggregateJoin"
        for a in n.A
        if a.name != "Aggregate_Sample"
    }
    return {str(n.var) for n in algebra_nodes(algebra) if n.name == "Extend" and str(n.expr) in aggregates}


@dataclass(frozen=True)
class NameChecks:
    """What a query's names stand for in the data, and how many of the names it tests were not (or not fully) checked.

    ``unchecked``: names the query tests by equality (not an exclusion, which cannot empty an answer) that were not
    fully checked: a pattern, a partial test, a name another class holds, one whose lookup could not be completed or
    was not made, or whose test the source cannot confirm. A name the exact lookup did not find, with the search not
    complete (no catalog, or more holders elsewhere than were read), is one of them, though ``findings`` reports it
    (status "source_match_not_found"). An answer is certainly empty because of its names only when none is left
    unchecked.
    """

    findings: list[NameFinding]
    unchecked: int = 0
    # False for the stand-in of a check that ran out of time: it says nothing, and what a rewrite claimed about the
    # names it replaced is not carried beside it.
    complete: bool = True


def _reported(use: LabelUse, status: str, reason: str) -> bool:
    """Whether a name's outcome is a finding the answer may state (see :meth:`NameLookup.findings`)."""
    return (
        use.how != "pattern"
        and not use.negated
        and not use.partial
        and status not in ("unknown", "unchecked")
        and reason not in ("other_class", "unverified")
    )


def _source_match_not_found(use: LabelUse, status: str) -> bool:
    """Whether a name the answer may name was not found by its exact lookup, and the search was not complete.

    "unknown": the catalog was not searched (off, not read yet), or other entities hold the name, more than could be
    read. Reported as such ("source_match_not_found", with which of the two), never as absent: the name may be stored
    in another form or class. It still counts as unchecked (see :class:`NameChecks`).
    """
    return use.how != "pattern" and not use.negated and not use.partial and status == "unknown"


class NameLookup:
    """Caches and runs name lookups for one strategy."""

    def __init__(self, *, scheduled: bool = False) -> None:
        """Empty caches: rows per name, catalogs per class, failures briefly, the catalog reads in flight.

        ``scheduled``: a question never reads a catalog; it only names the catalogs it would use, and
        :meth:`refresh_catalogs`, run on a schedule, reads them (see the strategy's refresher). Without it a
        question reads a missing catalog itself.
        """
        self._scheduled = scheduled
        # catalogs a question asked for: key -> (query text as the firewall returned it, its cap, by label, the
        # tested property, the class); and when each was last read
        self._wanted: dict[_Key, tuple[str, int, bool, str, str]] = {}
        self._read_at: dict[_Key, float] = {}
        self._failed_at: dict[_Key, float] = {}
        # The rows a name matched (exact, catalog), per scope, properties, class and name: small and short-lived.
        self._rows: TtlLruCache[_Key, _Rows] = TtlLruCache(ttl_s=3600.0, max_size=512)
        # Each class's labels: read once per TTL, matched in memory for every name asked about. A catalog at the
        # 10,000-label cap takes about 13 MB (a taxonomy of 1,000 about 1.3 MB), so at most
        # SERVE_NAME_CATALOG_CACHE_MAX (16) are kept.
        self._max_catalogs = max(1, env_count("SERVE_NAME_CATALOG_CACHE_MAX", 16))
        self._catalogs: TtlLruCache[_Key, LabelCatalog] = TtlLruCache(ttl_s=3600.0, max_size=self._max_catalogs)
        # Classes too large to catalog: no data, so many are kept, and long, since a class seldom shrinks.
        self._too_large: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=3600.0, max_size=1024)
        self._reads: dict[_Key, asyncio.Future[LabelCatalog | None]] = {}
        self._unknown: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=30.0, max_size=1024)  # failed a moment ago
        # Whether the source holds any triple of an alternative label property (see _stored).
        self._holds: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=3600.0, max_size=1024)
        self._held_not: TtlLruCache[_Key, bool] = TtlLruCache(ttl_s=300.0, max_size=1024)
        # The catalog reads for the prompt's stored values in flight at once, across questions (see stored_values).
        self._values_gate = asyncio.Semaphore(max(1, env_count("SERVE_SPARQL_CONTEXT_VALUES_CONCURRENCY", 4)))

    async def mislabeled(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        by_label: bool = False,
        catalogs: bool = True,
        trace: NameTrace | None = None,
    ) -> list[MislabeledName]:
        """The names ``sparql`` matches against labels the way they are not stored; never raises.

        Without ``catalogs`` the names are looked up exactly only (no class catalog: no spelling, abbreviation or
        word matches, and no catalog is read or named for a read). ``trace`` is filled with what each lookup found.
        """
        outcomes, _, _ = await self._outcomes(
            sparql, tbox, denied, scope, confine, run, by_label, catalogs=catalogs, trace=trace
        )
        return [MislabeledName(u, matches, reason) for u, status, matches, reason in outcomes if status == "mismatch"]

    async def findings(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        by_label: bool = False,
        catalogs: bool = True,
    ) -> list[NameFinding]:
        """Whether each name ``sparql`` compares with a label is stored, for the answer: from the cache only.

        A name not looked up before (no cached rows), a pattern, a negated test (which excludes and cannot empty an
        answer) and a partial test (which may match many labels) are not reported, nor one another class holds (the
        class it was tested on may be incompletely searched) or whose stored term the source cannot confirm. A name
        whose search was not complete is reported as "source_match_not_found" (with why), not as absent.
        """
        checks = await self.checked(sparql, tbox, denied, scope, confine, run, by_label=by_label, catalogs=catalogs)
        return checks.findings

    async def checked(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        *,
        by_label: bool = False,
        catalogs: bool = True,
        cached_only: bool = True,
        trace: NameTrace | None = None,
    ) -> NameChecks:
        """:meth:`findings`, with how many of the names the query tests were left unchecked (see :class:`NameChecks`).

        From the cache only unless ``cached_only`` is off, which looks up what was not looked up before (the names of
        a query written after the first checks, such as a rewrite). A name the exact lookup did not find, with the
        search not complete, is reported too ("source_match_not_found", saying whether the catalog was searched and
        whether more holders elsewhere were left unread), and stays unchecked.
        """
        outcomes, untested, notes = await self._outcomes(
            sparql, tbox, denied, scope, confine, run, by_label, cached_only=cached_only, catalogs=catalogs, trace=trace
        )
        findings = []
        for (u, status, matches, reason), note in zip(outcomes, notes, strict=True):
            if _reported(u, status, reason):
                findings.append(NameFinding.of(u, status, matches))
            elif _source_match_not_found(u, status):
                findings.append(
                    NameFinding.source_match_not_found(
                        u,
                        catalog_searched=note.get("catalog") in ("found", "nothing"),
                        holders_cut_short=bool(note.get("otherClassesCutShort")),
                    )
                )
        unchecked = sum(1 for u, status, _, reason in outcomes if not u.negated and not _reported(u, status, reason))
        return NameChecks(findings, unchecked + untested)

    @staticmethod
    def not_looked_up(sparql: str | None, tbox: Any, denied: frozenset[str], why: str) -> NameTrace:
        """The label tests of ``sparql`` with no lookup made (``why``, e.g. "execute=false"): read off the query only.

        Nothing is read from the source or the caches (a cached answer is served only to a lookup the caller may run).
        """
        trace = NameTrace(skipped=why)
        try:
            uses, untested = label_tests(sparql or "", label_properties(tbox) - denied)
        except Exception as e:  # the query's names could not be read off: nothing to list
            logger.info("sparql_label_tests_unreadable", error=type(e).__name__)
            return trace
        for use in uses:
            note = _note(use)
            note.update(exact="skipped", exactReason=why, catalog="not_searched")
            trace.names.append(note)
        trace.not_looked_up = untested
        return trace

    async def _outcomes(
        self,
        sparql: str,
        tbox: Any,
        denied: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        by_label: bool,
        cached_only: bool = False,
        catalogs: bool = True,
        trace: NameTrace | None = None,
    ) -> tuple[list[_Outcome], int, list[dict[str, Any]]]:
        """(an outcome per name the query tests, how many more it tests that cannot be looked up, a note per name).

        Those are the names past the cap or that are no name (see ``label_tests``); 1 when the query's names could
        not be read at all.

        A name not looked up (not cached, refused, failed) has the status "unchecked". ``trace`` gets one entry per
        name (the notes), made before any lookup runs and completed by it.
        """
        notes: list[dict[str, Any]] = []
        try:
            labels = label_properties(tbox) - denied
            uses, untested = label_tests(sparql, labels)
            notes = [_note(u) for u in uses]
            if trace is not None:
                trace.names.extend(notes)
                trace.not_looked_up += untested
            # Alternative names are searched too, unless the caller's grant denies them (then never named back).
            declared = () if by_label else tuple(p for p in alt_label_properties(tbox) if p not in denied)
            # only those the source stores at all: each is one more branch per form of every name looked up (the
            # cached rows stay keyed by the declared ones, so a later answer finds them whatever was searched)
            looked_up = [u for u in uses if u.how != "pattern"]
            alternatives = await self._stored(declared, scope, confine, run, cached_only) if looked_up else declared
            hidden = frozenset() if by_label else hidden_label_properties(tbox)
            # A name not stored on the tested property is looked up on the other label properties too, for the
            # queryable classes (where IRIs are returned: the match is named by its IRI and class).
            classes = () if by_label or tbox is None else tuple(str(c["uri"]) for c in tbox.classes if c.get("uri"))
            others = tuple(sorted(labels)) if classes else ()
            # the class a label property belongs to, for a test whose subject the query does not type
            domains = {str(p["uri"]): str(p.get("domain") or "") for p in getattr(tbox, "properties", None) or []}
            if not cached_only:
                # Each name's exact lookup checked by the firewall now, one after the other: that check is CPU work,
                # and run while another lookup's index read is in flight it would count against that read's timeout.
                for u in looked_up:
                    with contextlib.suppress(Exception):  # refused: reported by the lookup itself
                        confine(exact_label_query(u) if by_label else exact_query(u, alternatives))
                    await asyncio.sleep(0)  # other requests' reads are served between the checks
            found = await asyncio.gather(
                *(
                    self._lookup(
                        u,
                        alternatives,
                        hidden,
                        scope,
                        confine,
                        run,
                        by_label,
                        cached_only,
                        others,
                        classes,
                        domains,
                        declared,
                        catalogs,
                        note,
                    )
                    for u, note in zip(uses, notes, strict=True)
                )
            )
        except Exception as e:  # the check must never break a query that would otherwise run
            logger.warning("sparql_label_check_failed", error=type(e).__name__)
            if trace is not None:
                trace.failed = type(e).__name__
            return [], 1, []
        outcomes = [o if o is not None else (u, "unchecked", (), "") for u, o in zip(uses, found, strict=True)]
        for (use, status, _, reason), note in zip(outcomes, notes, strict=True):
            # what the answer's names would say of it, run as written: a finding, not found exactly (still
            # unchecked), or nothing (and why not)
            if _reported(use, status, reason):
                note["finding"] = "reported"
            elif _source_match_not_found(use, status):
                note["finding"] = "source_match_not_found"
            else:
                note["finding"] = "none"
                note["noFindingBecause"] = (
                    "pattern"
                    if use.how == "pattern"
                    else "negated"
                    if use.negated
                    else "partial"
                    if use.partial
                    else reason or status
                )
        if trace is not None:
            trace.done = True
        return outcomes, untested, notes

    async def _stored(
        self, props: tuple[str, ...], scope: _Key, confine: Confine, run: Run, cached_only: bool
    ) -> tuple[str, ...]:
        """The ``props`` the source holds a triple of (one index read each); kept when unknown.

        A property found is remembered for the hour, one not found for five minutes (the data may still be loading),
        a failed check not at all.
        """

        async def holds(prop: str) -> bool | None:
            key = (*scope, "holds", prop)
            known = True if self._holds.get(key) else (False if self._held_not.get(key) else None)
            if known is not None or cached_only or not SAFE_URI_RE.match(prop):
                return known
            try:
                rows = await asyncio.wait_for(
                    run(confine(f"SELECT ?s WHERE {{ ?s <{prop}> ?o . }} LIMIT 1")[0]),
                    timeout=env_seconds("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", 3.0),
                )
            except Exception as e:  # unknown: searched, as before
                logger.info("sparql_label_property_check_skipped", error=type(e).__name__)
                return None
            if rows:
                self._holds.set(key, True)
                return True
            self._held_not.set(key, True)
            return False

        found = await asyncio.gather(*(holds(p) for p in props))
        return tuple(p for p, held in zip(props, found, strict=True) if held is not False)

    async def _lookup(
        self,
        use: LabelUse,
        alternatives: tuple[str, ...],
        hidden: frozenset[str],
        scope: _Key,
        confine: Confine,
        run: Run,
        by_label: bool,
        cached_only: bool = False,
        others: tuple[str, ...] = (),
        classes: tuple[str, ...] = (),
        domains: Mapping[str, str] | None = None,
        declared: tuple[str, ...] | None = None,
        catalogs: bool = True,
        note: dict[str, Any] | None = None,
    ) -> _Outcome | None:
        """(the use, its status, the matches, the reason), as ``stored_labels.decide``; None when not looked up.

        ``note`` (the name's trace entry, see :class:`NameTrace`) is completed with what was found and why, from the
        lookups made or the cached rows.

        ``alternatives`` are the alternative label properties searched; ``declared`` (all of them, by default those
        searched) key the cached rows.

        A name the tested property does not hold exactly is also looked up on the ``others`` label properties: when
        an instance of another of the ``classes`` holds it, the reason is "other_class" and those are the matches.
        """
        note = note if note is not None else {}
        if use.how == "pattern":  # no name to look up: ask for the name itself (see xpath_regex)
            note.update(exact="skipped", exactReason="pattern", catalog="not_searched", status="mismatch")
            note["reason"] = "pattern"
            logger.info(
                "sparql_label_lookup", literal=use.literal[:80], how=use.how, status="mismatch", reason="pattern"
            )
            return use, "mismatch", (), "pattern"
        props = (use.prop, *alternatives)
        # Confined before any cache is read: a caller the lookup is refused to is never served another caller's
        # answer, nor marks the lookup failed for them.
        try:
            exact_text, _ = confine(exact_label_query(use) if by_label else exact_query(use, alternatives))
        except Exception as e:
            logger.info("sparql_label_lookup_refused", literal=use.literal[:80], error=type(e).__name__)
            note.update(exact="skipped", exactReason="refused", catalog="not_searched")
            return None
        # as written: another case is another lookup by value
        # the other label properties are part of the key: they depend on the caller's grant, and their rows must
        # never be served to a caller who may not read one of them
        key = (
            *scope,
            "label:" + " ".join((use.prop, *(alternatives if declared is None else declared))),
            "others:" + " ".join(others),
            use.class_iri,
            f"{use.literal}@{use.lang.lower()}",
            str(by_label),
            f"catalogs:{catalogs}",  # rows found with a catalog are never served to an exact-only lookup
        )
        cached = self._rows.get(key)
        # the class whose catalog is matched: the one the query tests, else the label property's own (its domain),
        # so an untyped test reads that class's catalog (the one the prompt's stored names use, when the source
        # stores no alternative labels) rather than one of every subject
        catalog_class = use.class_iri or (
            (domains or {}).get(use.prop, "") if (domains or {}).get(use.prop, "") in classes else ""
        )
        catalog: LabelCatalog | None = None
        # whether the catalog had ever been read when this lookup began (taken before it runs: a read finishing
        # meanwhile must not count)
        ckey = catalog_key(props, catalog_class, scope, by_label)
        read_before = ckey in self._read_at
        note["cached"] = cached is not None
        if cached is None:
            if cached_only or self._unknown.get(key):
                # not looked up for this query: only cached rows are read here, or the lookup failed a moment ago
                note.update(exact="skipped", exactReason="not_cached" if cached_only else "failed_recently")
                note["catalog"] = "not_searched"
                return None
            exact_state = ""
            try:
                # an index lookup, found or not, in milliseconds: one that does not answer soon is not waited out
                found_rows = await asyncio.wait_for(
                    run(exact_text), timeout=env_seconds("SERVE_SPARQL_LABEL_EXACT_TIMEOUT_S", 3.0)
                )
                if by_label:  # the lookup by value can only return the name itself, in another case
                    name = use.literal.strip().casefold()
                    exact = tuple(r for r in _labelled(found_rows, use.prop) if r["label"].casefold() == name)
                else:
                    exact = tuple(dict(r) for r in found_rows)
                exact_state = _exact_state(use, exact)[0]
                # the class's catalog too (read once an hour): an exact label may not hide another entity the name
                # stands for (an abbreviation, another spelling)
                primary = any(str(r.get("p") or "") in ("", use.prop) for r in exact)
                catalog = await self._catalog(props, catalog_class, scope, confine, run, by_label) if catalogs else None
                found = catalog.matches(use.literal, MAX_MATCHES + 1) if catalog else []
                # elsewhere: where the tested property does not hold the name, another class's label may
                elsewhere: tuple[dict, ...] | None = ()
                more = False
                if not primary and others:  # whatever the test: the rows are cached for every use of the name
                    rest = tuple(p for p in others if p not in props)
                    if rest:
                        read = await self._elsewhere(use, rest, classes, key, confine, run)
                        elsewhere, more = read if read is not None else (None, False)
                # complete: the tested property holds the name, or a whole catalog was searched, and what the other
                # classes hold was read to the end
                cached = (
                    exact,
                    tuple({**r, "by": "label"} if by_label else r for r in found),
                    (primary or catalog is not None) and not more,
                    elsewhere or (),
                    more,
                    "off" if not catalogs else "read" if catalog is not None else "not_read",
                )
            except Exception as e:  # a name that cannot be looked up is not reported: the query runs as written
                logger.info("sparql_label_lookup_skipped", literal=use.literal[:80], error=type(e).__name__)
                self._unknown.set(key, True)
                failure = "timeout" if isinstance(e, TimeoutError) else type(e).__name__
                if exact_state:  # the exact lookup answered; what came after it failed
                    note.update(exact=exact_state, catalog="failed", catalogReason=failure)
                else:
                    note.update(exact="failed", exactReason=failure, catalog="not_searched")
                return None
            # Kept for the hour unless something is still to come: a failed lookup on other classes is tried again,
            # and a name asked with catalogs before the refresher has read its class's catalog is looked up again
            # (exactly) until it has, so the catalog's suggestions are not held back for the hour.
            # Decided on what this lookup had (no catalog), not on what the refresher has done since: a read that
            # finishes while the name is looked up must not leave the name without its suggestions for the hour.
            awaiting = (
                catalogs
                and self._scheduled
                and catalog is None
                and not read_before  # one read before and evicted since is not waited for (rows kept, as before)
                and ckey in self._wanted
                and ckey not in self._failed_at  # a failing read is retried later: the rows are kept meanwhile
                and not self._too_large.get(ckey)
            )
            if elsewhere is not None and not awaiting:
                self._rows.set(key, cached)
        exact, scanned, complete, elsewhere, more, catalog_part = cached
        status, matches, reason = decide(use, exact, scanned, hidden=hidden)
        # Another class holding the name exactly is offered only when the tested class has no candidate as good: no
        # match at all, or only word and spelling look-alikes (tier 2 and up). A same-class abbreviation, other
        # spelling or alternative name is kept. Not for an exclusion or a partial test, which do not name an entity.
        # More holders than are named (or than were read) is ambiguous: no partial list is offered, the query runs.
        weak = status == "none" or (status in ("mismatch", "ambiguous") and all(m.tier >= 2 for m in matches))
        if weak and not use.negated and not use.partial:
            tested = use.class_iri or (domains or {}).get(use.prop, "")
            holders = elsewhere_matches(elsewhere, classes, None)
            same = tuple(m for m in holders if tested and m.cls == tested)
            other = tuple(m for m in holders if m.cls != tested)
            if same:
                # The tested class itself holds the name, under a label property the query does not test: stored
                # otherwise, named by its IRI (never reported absent). Preferred to another class's instance.
                status = "ambiguous" if more or len(same) > MAX_MATCHES else "mismatch"
                matches, reason = same[:MAX_MATCHES], "stored_otherwise"
            elif other:
                status = "ambiguous" if more or len(other) > MAX_MATCHES else "mismatch"
                matches, reason = other[:MAX_MATCHES], "other_class"
                use = replace(use, class_iri=tested)  # the hint names the class the query tested
        if status == "none" and not complete:
            status = "unknown"  # nothing found, but not everything was searched
        exact_state, stored = _exact_state(use, exact)
        if stored and exact_state != "found" and use.prop not in hidden:
            note["stored"] = stored  # the stored form of a case or tag variant (data, not schema)
        note.update(
            exact=exact_state,
            catalog=("found" if scanned else "nothing") if catalog_part == "read" else catalog_part,
            status=status,
            reason=reason,
        )
        if more:
            note["otherClassesCutShort"] = True
        if matches:
            note["candidates"] = _candidates(matches)
        logger.info(
            "sparql_label_lookup",
            literal=use.literal[:80],
            how=use.how,
            status=status,
            reason=reason,
            count=len(matches),
            iris=[m.iri for m in matches][:MAX_MATCHES],
        )
        return use, status, matches, reason

    async def _elsewhere(
        self,
        use: LabelUse,
        props: tuple[str, ...],
        classes: tuple[str, ...],
        key: _Key,
        confine: Confine,
        run: Run,
    ) -> tuple[tuple[dict, ...], bool] | None:
        """The name on other classes' label properties, with the instances' types, and whether more were not read.

        Two index lookups: by the name, then the queryable types of what it found, within
        ``SERVE_SPARQL_ELSEWHERE_TIMEOUT_S``. The name query is not restricted to the queryable classes (a type
        pattern there can be where the store starts, reading every typed subject of a large graph), so it reads at most
        ``ELSEWHERE_ROWS`` rows: past them there may be holders it did not see, and the search is incomplete.
        Its own failure (or timeout) never discards the exact lookup or the catalog: the name is then checked on the
        tested class only (None), and the step is skipped for a moment (as other failed lookups are) rather than tried
        again on every question.
        """
        failed = (*key, "elsewhere")
        if self._unknown.get(failed):
            return None

        async def read() -> tuple[tuple[dict, ...], bool]:
            # one branch per (property, form of the name): a query is kept within SERVE_SPARQL_LOOKUP_BRANCHES_MAX
            per = max(1, env_count("SERVE_SPARQL_LOOKUP_BRANCHES_MAX", 96) // max(1, len(name_forms(use))))
            parts = [props[i : i + per] for i in range(0, len(props), per)]
            found = await asyncio.gather(*(run(confine(elsewhere_query(use, part))[0]) for part in parts))
            rows = [dict(r) for part in found for r in part]
            more = any(len(part) >= ELSEWHERE_ROWS for part in found)
            types_query = elsewhere_types_query((str(r.get("s") or "") for r in rows), classes)
            if types_query is None:
                return (), more
            return tuple(with_types(rows, await run(confine(types_query)[0]))), more

        try:
            return await asyncio.wait_for(read(), timeout=env_seconds("SERVE_SPARQL_ELSEWHERE_TIMEOUT_S", 5.0))
        except Exception as e:  # TimeoutError included: the step's own budget, not the request's, ran out
            logger.info("sparql_label_elsewhere_skipped", literal=use.literal[:80], error=type(e).__name__)
            self._unknown.set(failed, True)
            return None

    async def stored_values(
        self, tbox: Any, denied: frozenset[str], scope: _Key, confine: Confine, run: Run, most: int
    ) -> dict[tuple[str, str], list[str]]:
        """The labels the source stores on each small label property of ``tbox``, by (property, class): for the prompt.

        Read from the class catalogs (once per TTL, shared with concurrent questions), so the model sees which class
        a name belongs to and how it is written, whatever the ontology. Left out: a property the caller's grant
        denies, a hidden-label property, one with no class (its catalog would hold every name in the source), one
        whose catalog is larger than ``most``, incomplete, unreadable or still being read for another question (it
        is not waited for), one with a label longer than ``SERVE_SPARQL_CONTEXT_VALUE_CHARS`` (not a list of
        names), and, smallest first, any beyond ``SERVE_SPARQL_CONTEXT_VALUES_CHARS`` in all. At most
        ``SERVE_SPARQL_CONTEXT_VALUES_CONCURRENCY`` catalogs are read at once, across questions.
        """
        if tbox is None or most <= 0:
            return {}
        labels = label_properties(tbox) - denied - hidden_label_properties(tbox)
        classes = {str(c.get("uri") or "") for c in tbox.classes} - {""}
        wanted = list(
            dict.fromkeys(
                (str(p["uri"]), str(p.get("domain") or ""))
                for p in tbox.properties
                if str(p.get("uri") or "") in labels and str(p.get("domain") or "") in classes
            )
        )

        async def read(prop: str, cls: str) -> LabelCatalog | None:
            async with self._values_gate:  # shared by every question: the source sees at most that many reads
                return await self._catalog((prop,), cls, scope, confine, run, wait=False)

        catalogs = await asyncio.gather(*(read(p, c) for p, c in wanted))
        longest = env_count("SERVE_SPARQL_CONTEXT_VALUE_CHARS", 80)
        budget = env_count("SERVE_SPARQL_CONTEXT_VALUES_CHARS", 4000)
        listed = []
        for (prop, cls), catalog in zip(wanted, catalogs, strict=True):
            values = catalog.labels(prop) if catalog is not None else []
            if 0 < len(values) <= most and all(len(v) <= longest for v in values):
                listed.append(((prop, cls), values))
        found: dict[tuple[str, str], list[str]] = {}
        for key, values in sorted(listed, key=lambda kv: sum(len(v) + 4 for v in kv[1])):
            cost = sum(len(v) + 4 for v in values)  # quotes, comma and space
            if cost <= budget:
                budget -= cost
                found[key] = values
        return found

    async def _catalog(
        self,
        props: tuple[str, ...],
        class_iri: str,
        scope: _Key,
        confine: Confine,
        run: Run,
        by_label: bool = False,
        *,
        wait: bool = True,
    ) -> LabelCatalog | None:
        """The class's labels, read once per TTL; None when refused, too large, failed a moment ago, or unbounded.

        Without ``wait``, a read another question started is not waited for (None): it caches for the next one.
        """
        if not class_iri and props[0] in LABEL_PROPERTIES:
            return None  # a generic label property with no class: the catalog would hold every name in the source
        try:
            query = (
                label_catalog_query(props[0], class_iri, DEFAULT_MAX_RESULTS)
                if by_label
                else catalog_query(props, class_iri, DEFAULT_MAX_RESULTS)
            )
            text, limit = confine(query)
        except Exception as e:  # confined before the cache is read, as the exact lookup is
            logger.info("sparql_label_catalog_refused", error=type(e).__name__)
            return None
        key = catalog_key(props, class_iri, scope, by_label)
        cached = self._catalogs.get(key)
        if cached is not None:
            if key in self._wanted:  # asked for as lately as the cache has it: dropped in the same order (see below)
                self._wanted[key] = self._wanted.pop(key)
            return cached
        if self._too_large.get(key):
            return None
        if self._unknown.get(key):
            return None  # failed a moment ago: the exact lookup only, without waiting out the failure again
        if self._scheduled:
            # never read on a question: named for the refresher, the exact lookup only until it has read it
            if key in self._wanted:
                self._wanted[key] = self._wanted.pop(key)  # least recently asked for is dropped first
            else:
                # no more named than the memory cache holds, so one read is not evicted by the next
                if len(self._wanted) >= self._max_catalogs:
                    oldest = next(iter(self._wanted))
                    self._wanted.pop(oldest)
                    self._read_at.pop(oldest, None)
                    self._failed_at.pop(oldest, None)
                self._wanted[key] = (text, limit, by_label, props[0], class_iri)
            return None
        # One read per catalog at a time: the names of one query, and concurrent questions, wait for the same read,
        # which caches what it read itself (a waiter that gives up does not lose it).
        pending = self._reads.get(key)
        if pending is not None and not wait:
            return None
        if pending is None:
            pending = asyncio.ensure_future(self._read(key, text, limit, by_label, props[0], class_iri, run))
            self._reads[key] = pending
            pending.add_done_callback(lambda _: self._reads.pop(key, None))
        return await asyncio.shield(pending)

    async def _read(
        self, key: _Key, text: str, limit: int, by_label: bool, prop: str, class_iri: str, run: Run
    ) -> LabelCatalog | None:
        """Read one catalog and cache it (or mark it too large, or failed for a moment)."""
        try:
            rows = await run(text)
            if by_label:
                rows = _labelled(rows, prop)
            # Indexing is CPU work: off the event loop, so other requests are not held up.
            catalog = await asyncio.to_thread(LabelCatalog.from_rows, rows, limit)
        except Exception as e:  # unreadable: retried soon, not held for the catalog TTL
            logger.info("sparql_label_catalog_skipped", class_iri=class_iri, error=type(e).__name__)
            self._unknown.set(key, True)
            self._failed_at[key] = time.monotonic()
            return None
        self._read_at[key] = time.monotonic()
        self._failed_at.pop(key, None)
        # one too large to read whole is kept as incomplete (exact lookup only) for the TTL
        logger.info("sparql_label_catalog", labels=len(catalog), complete=catalog.complete, class_iri=class_iri)
        if not catalog.complete:
            self._too_large.set(key, True)
            return None
        self._catalogs.set(key, catalog)
        return catalog

    async def refresh_catalogs(self, scope: _Key, run: Run, most: int) -> int:
        """Read, one after another, at most ``most`` of the catalogs questions on ``scope`` asked for (scheduled).

        A catalog is read once, then again ``SERVE_SPARQL_CATALOG_REFRESH_S`` after its last read (before the hour
        it is kept for ends, so it does not lapse), or at once when the memory cache no longer holds it (at most
        ``SERVE_NAME_CATALOG_CACHE_MAX`` are named, so what is named can be held). One too large is not read in its
        hour; one whose read failed waits ``SERVE_SPARQL_CATALOG_RETRY_S``. Returns how many were read.
        """
        every = env_seconds("SERVE_SPARQL_CATALOG_REFRESH_S", 3000.0)
        retry = env_seconds("SERVE_SPARQL_CATALOG_RETRY_S", 300.0)
        now = time.monotonic()
        read = 0
        for key, (text, limit, by_label, prop, class_iri) in list(self._wanted.items()):
            if read >= most:
                break
            if key[: len(scope)] != scope or self._too_large.get(key):
                continue
            # a catalog no longer held (pushed out of the cache) is read again, whatever its last read
            if key in self._read_at and now - self._read_at[key] < every and self._catalogs.peek(key) is not None:
                continue
            if key in self._failed_at and now - self._failed_at[key] < retry:
                continue
            await self._read(key, text, limit, by_label, prop, class_iri, run)
            read += 1
        return read

    def forget_catalogs(self, scope: _Key) -> None:
        """Stop refreshing the catalogs named on ``scope`` (a source no longer asked about)."""
        for key in [k for k in self._wanted if k[: len(scope)] == scope]:
            self._wanted.pop(key, None)
            self._read_at.pop(key, None)
            self._failed_at.pop(key, None)


def catalog_key(props: tuple[str, ...], class_iri: str, scope: _Key, by_label: bool) -> _Key:
    """The cache key of a class's catalog: the scope, the properties read and the class."""
    return (*scope, "catalog:" + " ".join(props), class_iri, str(by_label))


def _labelled(rows: Iterable[Mapping[str, Any]], prop: str) -> list[dict[str, str]]:
    """Label-only rows (``?l``) as the label rows elsewhere: no IRI, the stored name identifies the match.

    Only a row that carries ``?l`` by name counts: when the engine could not map the variable to one column (its
    projection fell back to raw columns), a column is not known to be the label, and the row is dropped.
    """
    return [
        {"s": "", "label": str(row["l"]), "lang": "", "p": prop, "by": "label"}
        for row in rows
        if row.get("l") not in (None, "")
    ]
