# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve-side glue: a matcher then a composer mode turn a question into fragment SQL or a decline; nothing runs SQL."""

from __future__ import annotations

import re
from dataclasses import dataclass, field

import structlog

from coa_serve.tier1 import lexicon
from coa_serve.tier1.composer import Composer, get_composer
from coa_serve.tier1.matcher import Matcher, get_matcher
from coa_serve.tier1.matcher.base import MatchDecline
from coa_serve.tier1.metric_types import ComposeOk, Filter, Join, MetricDefinition, Op, Read
from coa_serve.tier1.values import ValueResolver

logger = structlog.get_logger(__name__)


@dataclass(frozen=True)
class FragmentResolution:
    """A question the fragment path resolved: the composed SQL and where to run it."""

    sql: str
    data_source_id: str
    metric_names: tuple[str, ...]
    # Governed metrics the query uses: checked against the caller's allowedMetrics (member attributes add none).
    touched: tuple[MetricDefinition, ...] = ()
    matched_by: str = ""  # the matcher mode that shaped the call ("spacy", "llm")
    # Value classes whose stored values were read only up to a cap; omitted from diagnostic representations.
    capped: tuple[str, ...] = field(default=(), repr=False)
    examples: lexicon.MemberExamples | None = None


@dataclass(frozen=True)
class FragmentDecline:
    """A declined question, with the governed metrics it recognised (sent to Tier 2 as context, not an answer)."""

    reason: str
    data_source_id: str
    recognised: tuple[MetricDefinition, ...] = ()
    # The matcher refused the question on purpose (``MatchDecline.final``): no Tier 1 plugin may try it.
    final: bool = False
    capped: tuple[str, ...] = field(default=(), repr=False)


_SQL_OPS = {Op.EQ: "=", Op.NE: "<>", Op.GT: ">", Op.LT: "<", Op.GTE: ">=", Op.LTE: "<="}


def _predicate(condition: Filter) -> str:
    rhs = f":{condition.param}" if condition.param else repr(condition.value)
    return f"{condition.column} {_SQL_OPS[condition.op]} {rhs}"


def _join_clause(join: Join) -> str:
    equalities = " AND ".join(f"{on.left} = {on.right}" for on in join.on)
    return f"JOIN {join.table} {join.alias} ON {equalities}"


def describe_definition(definition: MetricDefinition) -> str:
    """A fragment metric as readable SQL: its member, its EXISTS shape, parameters and presets."""
    fragment, space = definition.fragment, definition.member_space
    if fragment is None or space is None:
        return ""
    alias = space.member_key.split(".", 1)[0]

    if fragment.joins:
        first, *rest = fragment.joins
        tables = f"{first.table} {first.alias}"
        for join in rest:
            tables += " " + _join_clause(join)
        where = [f"{o.left} = {o.right}" for o in first.on] + [_predicate(f) for f in fragment.filters]
        body = f"EXISTS (SELECT 1 FROM {tables} WHERE {' AND '.join(where)})"
    else:
        body = " AND ".join(_predicate(f) for f in fragment.filters)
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


def _subject_matches(words: list[str], names: dict[str, set[int]]) -> list[set[int]]:
    """A longer member noun owns its inner words; independent mentions still constrain the group."""
    spans: dict[tuple[int, int], set[int]] = {}
    for phrase, groups in names.items():
        parts = phrase.split()
        if not parts:
            continue
        for start in range(len(words) - len(parts) + 1):
            end = start + len(parts)
            if words[start : end - 1] == parts[:-1] and lexicon.same_word(words[end - 1], parts[-1]):
                spans.setdefault((start, end), set()).update(groups)
    return _longest_subjects(spans)


def _longest_subjects(spans: dict[tuple[int, int], set[int]]) -> list[set[int]]:
    """Keep all equally long alternatives within an overlap and each disjoint mention separately."""
    # Only a retained longer phrase can suppress another mention. A discarded phrase may bridge two subjects.
    retained: list[tuple[int, int]] = []
    for start, end in sorted(spans, key=lambda span: span[1] - span[0], reverse=True):
        if not any(left < end and start < right and right - left > end - start for left, right in retained):
            retained.append((start, end))
    selected: list[set[int]] = []
    covered_end = 0
    for start, end in sorted(retained):
        if start >= covered_end:
            selected.append(set())
        selected[-1].update(spans[start, end])
        covered_end = max(covered_end, end)
    return selected


def _named_groups(groups: list[list[MetricDefinition]], question: str) -> list[list[MetricDefinition]]:
    words = [w.casefold().removesuffix("'s").rstrip("'") for w in re.findall(r"\w+(?:[-']\w+)*'?", question)]
    names: dict[str, set[int]] = {}
    for i, group in enumerate(groups):
        for definition in group:
            space = definition.member_space
            if space is None:
                continue
            table = space.source_table.rsplit(".", 1)[-1]
            for name in (table, *space.subject):
                names.setdefault(name.casefold(), set()).add(i)
    candidates = set(range(len(groups)))
    for group_ids in _subject_matches(words, names):
        candidates.intersection_update(group_ids)
    return [group for i, group in enumerate(groups) if i in candidates]


def group_definitions(definitions: list[MetricDefinition], question: str = "") -> list[list[MetricDefinition]]:
    """Split a namespace's fragment metrics into composable groups: same member space AND data source.

    A question is answered only if exactly one group shapes it, never run on another metric's table or source.
    """
    groups: dict[tuple[str, str, str], list[MetricDefinition]] = {}
    for d in definitions:
        if d.fragment is None or d.member_space is None:
            continue
        key = (d.member_space.source_table, d.member_space.member_key, d.data_source_id)
        groups.setdefault(key, []).append(d)
    return _named_groups(list(groups.values()), question) if question else list(groups.values())


async def resolve_or_decline(
    query: str,
    definitions: list[MetricDefinition],
    resolver: ValueResolver,
    language: str = lexicon.DEFAULT_LANGUAGE,
    *,
    matcher: Matcher | None = None,
    composer: Composer | None = None,
) -> FragmentResolution | FragmentDecline:
    """The composed query, or a :class:`FragmentDecline` with what was recognised.

    Unexpected matcher or composer errors propagate to the caller.
    """
    matcher = matcher or get_matcher()
    composer = composer or get_composer()
    data_source_id = definitions[0].data_source_id if definitions else ""  # one group = one data source
    capped = tuple(sorted(getattr(resolver, "capped", ())))
    examples = lexicon.member_examples(query, language)
    if examples and (not examples.valid or getattr(matcher, "name", None) != "spacy"):
        return FragmentDecline(
            "examples need a positive quantity and a deterministic cohort", data_source_id, final=True
        )
    shaped = await matcher.match(examples.cohort if examples else query, definitions, resolver, language)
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
