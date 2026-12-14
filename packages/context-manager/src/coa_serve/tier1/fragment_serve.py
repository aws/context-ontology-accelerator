# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve-side glue that turns a question into composed fragment SQL (ADR step 8).

The matcher and composer are pure; this is the thin seam the orchestrator calls to run the
fragment path for a namespace. It runs a matcher mode (``matcher/``) over the namespace's
loaded fragment metrics plus a :class:`ValueResolver` (the A-Box lookup), then a composer mode
(``composer/``) over the resulting ``ResolvedCall`` — returning ``None`` whenever either
declines, so the orchestrator can fall back to the legacy single-metric match or Tier 2.

Nothing here executes SQL or talks to a store: it takes the already-loaded definitions and
an injected resolver, so it is unit-testable with an in-memory resolver and no deploy.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import structlog

from coa_serve.tier1 import lexicon
from coa_serve.tier1.caller_dimensions import with_dimensions
from coa_serve.tier1.composer import Composer, get_composer
from coa_serve.tier1.matcher import Matcher, get_matcher
from coa_serve.tier1.matcher.base import MatchDecline, as_asked
from coa_serve.tier1.metric_types import ComposeOk, MetricDefinition, Op, Read
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class FragmentResolution:
    """A question the fragment path resolved: the composed SQL and where to run it."""

    sql: str
    data_source_id: str
    metric_names: tuple[str, ...]
    # The governed metric definitions the composed query uses — what the caller's
    # allowedMetrics grant is checked against. Member-attribute filters ("in the US",
    # "under 25") come from the member space, not a governed metric, so they add none.
    touched: tuple[MetricDefinition, ...] = ()
    matched_by: str = ""  # the matcher mode that shaped the call ("spacy", "llm")
    # Value classes whose stored values were read only up to a cap; omitted from diagnostic representations.
    capped: tuple[str, ...] = field(default=(), repr=False)
    # The spoken member page ("show 5 examples of ..."), when the question asked for one.
    examples: lexicon.MemberExamples | None = None


@dataclass(frozen=True)
class FragmentDecline:
    """A question the fragment path declined, with the governed metrics it recognised.

    Not an answer: the orchestrator forwards ``recognised`` to Tier 2 as context, so Tier 2
    builds on the authored definitions instead of reinventing them.
    """

    reason: str
    data_source_id: str
    recognised: tuple[MetricDefinition, ...] = ()
    # The matcher refused the question on purpose (``MatchDecline.final``): no Tier 1 plugin may try it.
    final: bool = False
    capped: tuple[str, ...] = field(default=(), repr=False)


_SQL_OPS = {Op.EQ: "=", Op.NE: "<>", Op.GT: ">", Op.LT: "<", Op.GTE: ">=", Op.LTE: "<="}


def describe_definition(definition: MetricDefinition) -> str:
    """A fragment metric as readable SQL: its member, its EXISTS shape, parameters and presets."""
    fragment, space = definition.fragment, definition.member_space
    if fragment is None or space is None:
        return ""
    alias = space.member_key.split(".", 1)[0]

    def predicate(f) -> str:
        rhs = f":{f.param}" if f.param else repr(f.value)
        return f"{f.column} {_SQL_OPS[f.op]} {rhs}"

    if fragment.joins:
        first, *rest = fragment.joins
        tables = " ".join(
            [f"{first.table} {first.alias}"]
            + [f"JOIN {j.table} {j.alias} ON " + " AND ".join(f"{o.left} = {o.right}" for o in j.on) for j in rest]
        )
        where = [f"{o.left} = {o.right}" for o in first.on] + [predicate(f) for f in fragment.filters]
        body = f"EXISTS (SELECT 1 FROM {tables} WHERE {' AND '.join(where)})"
    else:
        body = " AND ".join(predicate(f) for f in fragment.filters)
    lines = [f"{fragment.name}: members of {space.source_table} {alias} (key {space.member_key}) where {body}"]
    for p in fragment.parameters.values():
        detail = [p.type.value]
        if p.entity_class:
            detail.append(f"class {p.entity_class}")
        if p.default is not None:
            detail.append(f"default {p.default}")
        if p.minimum is not None or p.maximum is not None:
            detail.append(f"range [{p.minimum}, {p.maximum}]")
        lines.append(f"  :{p.name} ({', '.join(detail)})")
    if fragment.presets:
        presets = "; ".join(f"{n!r} -> {b}" for n, b in list(fragment.presets.items())[:12])
        lines.append(f"  presets: {presets}")
    return "\n".join(lines)


def _named_groups(groups: list[list[MetricDefinition]], question: str) -> list[list[MetricDefinition]]:
    words = lexicon.member_words(question)
    subjects: dict[str, set[int]] = {}
    tables: dict[str, set[int]] = {}
    for i, group in enumerate(groups):
        for definition in group:
            space = definition.member_space
            assert space is not None
            for subject in space.subject:
                subjects.setdefault(subject.casefold(), set()).add(i)
            tables.setdefault(space.source_table.rsplit(".", 1)[-1].casefold(), set()).add(i)
    candidates = set(range(len(groups)))
    for phrase, group_ids in (tables | subjects).items():
        if lexicon.names_phrase(words, (phrase,)):
            candidates.intersection_update(group_ids)
    return [group for i, group in enumerate(groups) if i in candidates]


def group_definitions(definitions: list[MetricDefinition], question: str = "") -> list[list[MetricDefinition]]:
    """Split a namespace's fragment metrics into groups that can be composed together.

    One composed query has one FROM (the member table) and runs on one data source, so
    only metrics over the same member space AND the same data source can combine. Each
    group gets its own registry; a question is answered only if exactly one group shapes
    it (see the orchestrator), never silently run against another metric's table/source.
    """
    groups: dict[tuple[str, str, str], list[MetricDefinition]] = {}
    for d in definitions:
        if d.fragment is None or d.member_space is None:
            continue
        key = (d.member_space.source_table, d.member_space.member_key, d.data_source_id)
        groups.setdefault(key, []).append(d)
    return _named_groups(list(groups.values()), question) if question else list(groups.values())


async def resolve(
    query: str,
    definitions: list[MetricDefinition],
    resolver: ValueResolver,
    language: str = lexicon.DEFAULT_LANGUAGE,
    *,
    matcher: Matcher | None = None,
    composer: Composer | None = None,
    dimensions: object = None,
) -> FragmentResolution | None:
    """Resolve a question to a composed query via the fragment path, or None to decline.

    ``matcher`` / ``composer`` are the modes to use (default: spaCy matcher, SQL composer);
    the orchestrator injects the configured ones. See :func:`resolve_or_decline` for the
    decline's reason and recognised metrics.
    """
    result = await resolve_or_decline(
        query, definitions, resolver, language, matcher=matcher, composer=composer, dimensions=dimensions
    )
    return result if isinstance(result, FragmentResolution) else None


async def resolve_or_decline(
    query: str,
    definitions: list[MetricDefinition],
    resolver: ValueResolver,
    language: str = lexicon.DEFAULT_LANGUAGE,
    *,
    matcher: Matcher | None = None,
    composer: Composer | None = None,
    dimensions: object = None,
) -> FragmentResolution | FragmentDecline:
    """The composed query, or a :class:`FragmentDecline` (with what was recognised) to hand back.

    A decline (not an exception) is the "hand back to the caller" signal — the matcher couldn't
    shape the sentence (including a language it has no resources for), or the composer refused.

    The caller's ``dimensions`` are member filters of the composed query; ones the call cannot take (not a member
    dimension, or at odds with the question) decline it rather than answer without them.
    """
    matcher = matcher or get_matcher()
    composer = composer or get_composer()
    data_source_id = definitions[0].data_source_id if definitions else ""  # one group = one data source
    capped = tuple(sorted(getattr(resolver, "capped", ())))
    examples = lexicon.member_examples(query, language)
    if examples and (not examples.valid or getattr(matcher, "name", None) != "spacy"):
        return FragmentDecline(
            "examples need a positive quantity and a deterministic member phrase", data_source_id, final=True
        )
    shaped = as_asked(await matcher.match(examples.cohort if examples else query, definitions, resolver, language))
    if isinstance(shaped, MatchDecline):
        # The reason quotes the question: the caller gets it, the log does not.
        logger.debug(
            "fragment_match_declined",
            matcher=type(matcher).__name__,
            language=language,
            final=shaped.final,
            metrics=len(shaped.metrics),
        )
        named = set(shaped.metrics)
        recognised = tuple(d for d in definitions if d.fragment is not None and d.fragment.name in named)
        return FragmentDecline(shaped.reason, data_source_id, recognised, final=shaped.final, capped=capped)
    if examples and (
        shaped.matched_by != "spacy" or shaped.read is not Read.MEMBERS or shaped.group_by or shaped.measure
    ):
        return FragmentDecline("examples require a deterministic members read", data_source_id, final=True)
    filtered = with_dimensions(shaped, dimensions)
    if isinstance(filtered, str):
        return FragmentDecline(f"caller dimensions: {filtered}", data_source_id)
    shaped = filtered
    composed = composer.compose(shaped)
    if not isinstance(composed, ComposeOk):
        reason = getattr(composed, "reason", "")
        logger.debug("fragment_compose_refused", composer=type(composer).__name__, reason=reason)
        # The core shaped the question and its own bound refused it: final, so no Tier 1 plugin answers it instead.
        return FragmentDecline(f"composer refused: {reason}", data_source_id, final=True, capped=capped)
    names = tuple(c.metric.name for c in shaped.every_condition())
    # An existence condition is named "<metric>:any"; it still uses that governed metric.
    used = {n.split(":", 1)[0] for n in names}
    touched = tuple(d for d in definitions if d.fragment is not None and d.fragment.name in used)
    return FragmentResolution(
        sql=composed.sql + "\nORDER BY 1" if examples else composed.sql,
        data_source_id=data_source_id,
        metric_names=names,
        touched=touched,
        examples=examples,
        matched_by=shaped.matched_by,
        capped=capped,
    )
