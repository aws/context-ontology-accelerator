# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Proposed intent → ``ResolvedCall``: every name checked against the catalog, every value grounded.

The model only proposes. A metric, parameter, preset, dimension or measure the catalog does
not declare declines, and an entity or dimension value binds only when the value index
resolves it to a stored value of the expected class — exactly as stored. A number binds only
when the question writes it, with the metric's own comparison (:mod:`reading`); enums are left
to the composer, which already validates them against the parameter. Anything the model reports
as not expressed (``unmapped``) declines: the call would answer a different question.
"""

from __future__ import annotations

from dataclasses import replace

from coa_serve.tier1 import lexicon
from coa_serve.tier1.composer.sql.composer import finite_decimal
from coa_serve.tier1.matcher.base import (
    MatchDecline,
    MatchResult,
    ambiguity_reason,
    class_word_reason,
    is_subject,
    needs_earlier_turn,
)
from coa_serve.tier1.matcher.llm.catalog import CatalogMetric, MetricCatalog
from coa_serve.tier1.matcher.llm.intent import (
    ProposedCondition,
    ProposedFilter,
    ProposedIntent,
    ProposedNumber,
    Scalar,
)
from coa_serve.tier1.matcher.llm.reading import (
    _EDGE_PUNCTUATION,
    names_dimension,
    negation_scope,
    numbers_in,
    phrase_places,
    question_tokens,
    question_words,
    quoted,
    quoted_preset,
    stated_ops,
    unread_symbol,
    unreadable_number,
    void_bound,
)
from coa_serve.tier1.matcher.shared_terms import definition_terms, shared_term_decline
from coa_serve.tier1.metric_types import (
    Condition,
    Filter,
    FragmentMetric,
    Op,
    ParamType,
    Polarity,
    Read,
    ResolvedCall,
)
from coa_serve.tier1.values import ResolvedValue, ValueResolver, identifier_words, numeric_value_binding
from coa_serve.timeouts import env_count

# "not in X" is an excluded equality (NULL-safe in the composer). A model may say "not" with ``op: ne``, with
# ``polarity: exclude``, or with both: each is the one negation, never two that cancel.
_NEGATED = {Op.EQ: Op.EQ, Op.NE: Op.EQ}
_LOWER, _UPPER = {Op.GT, Op.GTE}, {Op.LT, Op.LTE}


def _valueless(metric: FragmentMetric) -> bool:
    """A segment or metric that takes no value (at most a threshold): its name is the condition."""
    return all(p.type is not ParamType.ENTITY for p in metric.parameters.values())


def _compares(metric: FragmentMetric, name: str) -> frozenset[Op]:
    """How ``metric`` compares its parameter ``name`` (empty when it has no such parameter)."""
    return frozenset(f.op for f in metric.filters if f.param == name)


def _nearest(at: tuple[int, int], places: list[list[tuple[int, int]]]) -> int | None:
    """The condition whose words are nearest to the words at ``at``; on a tie the one after; None if still tied."""

    def gap(span: tuple[int, int]) -> tuple[int, int]:
        if span[0] >= at[1]:
            return span[0] - at[1], 0
        if at[0] >= span[1]:
            return at[0] - span[1], 1
        return 0, 0

    ranked = sorted((min(gap(s) for s in spans), k) for k, spans in enumerate(places) if spans)
    if not ranked or (len(ranked) > 1 and ranked[0][0] == ranked[1][0]):
        return None
    return ranked[0][1]


def _empty_range(filters: list[Filter]) -> str | None:
    """Why included bounds on one dimension cannot all hold (or are not one range), or None."""
    lower = [f for f in filters if f.op in _LOWER]
    upper = [f for f in filters if f.op in _UPPER]
    if len(lower) > 1 or len(upper) > 1:
        return "two bounds on one side"
    if not (lower and upper):
        return None
    (lo,), (hi,) = lower, upper
    lo_v, hi_v = _as_number(lo.value), _as_number(hi.value)
    if lo_v is None or hi_v is None:
        return None
    if lo_v > hi_v or (lo_v == hi_v and (lo.op is Op.GT or hi.op is Op.LT)):
        return f"no value is {lo.op.value} {lo_v} and {hi.op.value} {hi_v}"
    return None


def _join_on(metric: FragmentMetric, table: str) -> bool:
    return any(j.table == table for j in metric.joins)


def _with_filter(cond: Condition, table: str, flt: Filter) -> Condition:
    """``cond`` with ``flt`` on its own ``table`` join (the column re-aliased to that join)."""
    alias = next(j.alias for j in cond.metric.joins if j.table == table)
    colocated = replace(flt, column=f"{alias}.{flt.column.split('.', 1)[-1]}")
    return replace(cond, metric=replace(cond.metric, filters=(*cond.metric.filters, colocated)))


def _as_number(value: object) -> int | float | None:
    """``value`` as a number when it is one (a typed number, or a stored numeric string), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        return value
    for kind in (int, float):
        try:
            return kind(str(value))
        except ValueError:
            continue
    return None


def _denied_at_every_level(metric: FragmentMetric, params: dict[str, object]) -> dict[str, object]:
    """Drop a marked cutoff an exclusion sets to its floor: "never used" = not used at ANY level.

    "never use Peacock" reads as NOT (used at least once), i.e. the lowest preset, excluded. For
    a parameter the author marked ``omit_when_negated`` that is the same denial as leaving the
    cutoff out — which is how the composer denies it at every level.
    """
    kept = dict(params)
    for name, value in params.items():
        param = metric.parameters.get(name)
        if param is None or not param.omit_when_negated or param.minimum is None:
            continue
        try:
            at_floor = float(str(value)) <= param.minimum
        except ValueError:
            continue
        if at_floor:
            del kept[name]
    return kept


def _unstated_default(metric: FragmentMetric, params: dict[str, object]) -> str | None:
    """A number parameter an exclusion leaves at its default, unless its author said a denial drops it, or None.

    "Never use Netflix" denies it at every level; the call would deny only above the default ("not above 0.5").
    A catalog that marks the cutoff ``omit_when_negated`` says a bare denial drops it, which is the first reading
    (``_denied_at_every_level``); one that does not leaves the question's level unsaid.
    """
    for name, param in metric.parameters.items():
        unsaid = param.type is ParamType.NUMBER and param.default is not None and name not in params
        if unsaid and not param.omit_when_negated:
            return name
    return None


# Said after a proposed value no span of the question names: a word that only resembles it is no name of it.
_NOT_NAMED = ": no span of the question names it as stored"
_NEVER_CORRECTS = "Tier 1 never corrects spelling"


def _max_value_words() -> int:
    """The longest stored value a question names, in words (``TIER1_GROUNDER_MAX_VALUE_WORDS``)."""
    return env_count("TIER1_GROUNDER_MAX_VALUE_WORDS", 6)


def _spans(question: str) -> list[tuple[int, int, tuple[str, ...]]]:
    """Every run of up to ``_max_value_words()`` words of the question, edge punctuation stripped, with its place."""
    words = question_words(question)
    longest = _max_value_words()
    return [
        (i, j, tuple(words[i:j])) for i in range(len(words)) for j in range(i + 1, min(len(words), i + longest) + 1)
    ]


class IntentGrounder:
    """Validates a proposed intent against one catalog and the namespace's values."""

    def __init__(self, catalog: MetricCatalog, values: ValueResolver, question: str) -> None:
        """Bind the catalog the intent must stay inside, the values it must name, and its question."""
        self._catalog = catalog
        self._values = values
        self._question = question
        # What this reading uses, per the question: every stored value it binds, and the question's
        # own span for each (the anchor an exclusion's negation must precede).
        self._granted: set[tuple[str, str]] = set()
        self._anchors: dict[tuple[str, str], str] = {}
        self._places: dict[tuple[str, str], tuple[int, int]] = {}  # where in the question each anchor is, in words
        self._grammar: frozenset[str] | None = None  # the question's words that are only grammar, tagged lazily
        self._asking: list[tuple[int, int]] = []  # where the model says the question only asks for the answer
        self._phrased: list[tuple[int, int]] = []  # where a used condition's own phrase stands ("JAZZ fans")

    def ground(self, intent: ProposedIntent) -> MatchResult:
        """The ``ResolvedCall`` the intent describes, or the first reason it cannot be one."""
        if intent.decline:
            # The model's words for a decline are free text; a value of two classes is an ambiguity the catalog
            # says, typed the same whichever reading declined for it.
            if (twice := self._value_of_two_classes(intent.decline)) is not None:
                return MatchDecline(twice)
            return MatchDecline(f"model declined: {intent.decline}")
        if intent.unmapped:
            return MatchDecline(f"part of the question is not expressible: {intent.unmapped[0]!r}")
        if (shared := shared_term_decline(self._question, self._catalog.space, self._catalog.phrases())) is not None:
            return shared  # whichever definition the reading picked, nothing in the question picks it
        phrases = [p for m in self._catalog.metrics.values() for p in (*m.synonyms, *m.fragment.presets)]
        symbol = unread_symbol(self._question, phrases)
        if symbol is not None:
            # "50% of users", "$50 on Netflix": an amount in a unit no metric here measures.
            return MatchDecline(f"the question uses {symbol!r}, which no metric here measures")
        if not intent.conditions and not intent.member_filters and intent.group_by is None:
            return MatchDecline("model proposed no condition")
        self._granted, self._anchors, self._places = set(), {}, {}
        self._asking = self._requested(intent)
        conditions: list[Condition] = []
        for proposed in intent.conditions:
            cond = self._metric_condition(proposed)
            if isinstance(cond, MatchDecline):
                return cond
            conditions.append(cond)
        if (twice := self._value_read_twice(conditions)) is not None:
            return MatchDecline(twice)
        if (d := self._named_and_graded(intent.conditions, conditions)) is not None:
            return d
        if self._level_over_a_list(conditions):
            # "love Starlight and the topic events": does "love" cover events too? Either reading is a guess.
            return MatchDecline("an intensity that may or may not cover the next value")
        placed = self._member_conditions(intent.member_filters, conditions)
        if isinstance(placed, MatchDecline):
            return placed
        conditions = placed
        space = self._catalog.space
        if intent.group_by is not None and intent.group_by not in space.dimensions:
            return MatchDecline(f"unknown dimension {intent.group_by!r}")
        if intent.group_by is not None and not names_dimension(self._question, intent.group_by):
            return MatchDecline(f"group-by {intent.group_by!r} is not named in the question")
        if intent.measure is not None and not any(intent.measure in c.metric.measures for c in conditions):
            return MatchDecline(f"unknown measure {intent.measure!r}")
        if (number := self._unused_number(intent)) is not None:
            return MatchDecline(f"the question states {number!r}, which the reading does not use")
        if (ambiguous := self._ambiguous_value()) is not None:
            return MatchDecline(ambiguous)
        if (class_word := self._class_word_as_value()) is not None:
            return MatchDecline(class_word)
        self._phrased = self._used_phrase_spans(conditions)
        if (unused := self._unused_named_value()) is not None:
            return MatchDecline(f"the question names {unused!r}, which the reading does not use")
        if (together := self._side_by_side()) is not None:
            return MatchDecline(f"{together!r} are written side by side: a name and its noun, or two values?")
        read = Read.COUNT if intent.read == "count" or intent.group_by is not None else Read.MEMBERS
        call = ResolvedCall(
            space=space, conditions=tuple(conditions), read=read, measure=intent.measure, group_by=intent.group_by
        )
        named = any(is_subject(w.lower(), space) for w in question_words(self._question))
        return replace(call, elliptical=needs_earlier_turn(call, names_member=named))

    def _metric_condition(self, proposed: ProposedCondition) -> Condition | MatchDecline:
        entry = self._catalog.metrics.get(proposed.metric)
        if entry is None:
            return MatchDecline(f"unknown metric {proposed.metric!r}")
        metric = entry.fragment
        if proposed.any_value and any(p.type is ParamType.ENTITY for p in metric.parameters.values()):
            # "Whatever the value" is a reading of a question that names no value of the metric.
            classes = {p.entity_class for p in metric.parameters.values() if p.type is ParamType.ENTITY}
            named = sorted(v for c, v in self._named_values() if c in classes)
            if named:
                return MatchDecline(f"{proposed.metric!r} with 'any value', but the question names {named[0]!r}")
            if proposed.polarity == "exclude" and (d := self._negation_decline(proposed.metric, None)) is not None:
                return d
            # Only a metric with a value can be asked about "whatever the value"; on a segment
            # ("with kids") there is no value to leave out, so the flag says nothing.
            cond = self._existence(proposed, metric)
        else:
            cond = self._valued(proposed, metric)
        if isinstance(cond, MatchDecline):
            return cond
        return self._on_own_row(proposed, cond)

    def _valued(self, proposed: ProposedCondition, metric: FragmentMetric) -> Condition | MatchDecline:
        """The condition with its preset and grounded parameter values."""
        params: dict[str, object] = {}
        if proposed.preset is not None:
            if proposed.preset not in metric.presets:
                return MatchDecline(f"{proposed.metric!r} has no preset {proposed.preset!r}")
            if not quoted_preset(proposed.preset, self._question):
                return MatchDecline(f"{proposed.metric!r}: the question does not say the preset {proposed.preset!r}")
            params.update(metric.presets[proposed.preset])
        for name, raw in proposed.params.items():
            param = metric.parameters.get(name)
            if param is None:
                return MatchDecline(f"{proposed.metric!r} has no parameter {name!r}")
            if param.type is ParamType.NUMBER:
                if proposed.preset is not None and name in metric.presets[proposed.preset]:
                    # "love reality with a score over 0.3": the level word and the number both set the level.
                    return MatchDecline(
                        f"{proposed.metric!r}: the preset {proposed.preset!r} and a number both set {name!r}"
                    )
                number = self._stated_number(metric, name, raw)
                if isinstance(number, MatchDecline):
                    return number
                params[name] = number
            elif isinstance(raw, ProposedNumber):
                return MatchDecline(f"{proposed.metric!r}: {name!r} is not a number")
            elif param.type is ParamType.ENTITY:
                stored = self._stored_value(raw, param.entity_class)
                if stored is None:
                    return MatchDecline(f"{raw!r} is not a known {param.entity_class or name}{self._not_named()}")
                params[name] = stored
            elif param.type is ParamType.ENUM:
                params[name] = raw  # the allowed values are checked by the composer
            else:
                # No grounding for this type (TIME_WINDOW): never bind unchecked model text.
                return MatchDecline(f"{proposed.metric!r}: {param.type.value} parameters are not supported")
        missing = [n for n, p in metric.parameters.items() if n not in params and p.default is None]
        if missing:
            return MatchDecline(f"{proposed.metric!r} needs a value for {missing[0]!r}")
        polarity = Polarity(proposed.polarity)
        if polarity is Polarity.EXCLUDE:
            if (d := self._negation_decline(proposed.metric, self._exclusion_anchor(params, metric))) is not None:
                return d
            params = _denied_at_every_level(metric, params)
            if (unstated := _unstated_default(metric, params)) is not None:
                return MatchDecline(
                    f"{proposed.metric!r} is excluded at its default {unstated!r}: the question says no level, "
                    "and the call would deny only the default one"
                )
        return Condition(metric, params=params, polarity=polarity)

    def _named_and_graded(
        self, proposed: tuple[ProposedCondition, ...], conditions: list[Condition]
    ) -> MatchDecline | None:
        """A decline unless each valueless segment or metric is named and each preset grades the condition it is beside.

        A segment or metric with no value, at most a threshold ("movie fans", "average visits"), is a condition only
        where the question says its name, a synonym or a trigger, spelled as the catalog spells it (a misspelling
        names nothing: the remedy is a synonym); a level word alone ("love") never names it. A preset modifies the
        condition whose words (its value's, or a named segment's) are nearest to it, the one after it on a tie ("movie
        fans INTERESTED IN travel": travel's level): "love reality" is never a movie-fan condition at the "love" level.
        """
        shared = self._trigger_and_level_places()
        places: list[list[tuple[int, int]]] = []
        for p, cond in zip(proposed, conditions, strict=True):
            entry = self._catalog.metrics[p.metric]
            if _valueless(entry.fragment):
                named = self._name_places(entry)
                if not named:
                    return MatchDecline(f"{p.metric!r} is a condition the question does not name")
                if all(at in shared for at in named):
                    return MatchDecline(f"{p.metric!r}: the words naming it are also another segment's level word")
                places.append(named)
            else:
                if (rival := self._unnamed_rival(entry, cond, p)) is not None:
                    return MatchDecline(f"{p.metric!r} or {rival!r} could take the value; the question names neither")
                places.append(self._value_places(cond))
        words = question_words(self._question)
        levels = self._level_places()
        for k, p in enumerate(proposed):
            if p.preset is None or not places[k]:
                continue
            said = phrase_places(p.preset, self._question)
            if said and all(at in shared for at in said):
                return MatchDecline(f"{p.metric!r}: the preset {p.preset!r} also names another segment")
            if not any(_nearest(at, places) == k and not self._level_between(at, places[k], levels) for at in said):
                where = " ".join(words[said[0][0] : said[0][1]]) if said else p.preset
                return MatchDecline(f"{p.metric!r}: the preset {where!r} modifies another condition of the question")
        return None

    def _value_read_twice(self, conditions: list[Condition]) -> str | None:
        """The decline reason when two conditions read one value of the question in different classes, else None.

        "interested in genre harbor" names one harbor; a genre condition and a topic condition over the same words
        read it twice, as two different things, so at least one of them is a value the question does not name.
        """
        words = question_words(self._question)
        seen: list[tuple[tuple[int, int], str]] = []
        for cond in conditions:
            for name, param in cond.metric.parameters.items():
                if param.type is not ParamType.ENTITY or name not in cond.params:
                    continue
                cls = param.entity_class or name
                at = self._places.get((cls, str(cond.params[name])))
                if at is None:
                    continue
                for other, other_cls in seen:
                    if other_cls != cls and at[0] < other[1] and other[0] < at[1]:
                        return ambiguity_reason(" ".join(words[at[0] : at[1]]), self._takers((other_cls, cls)))
                seen.append((at, cls))
        return None

    def _takers(self, classes: tuple[str, ...]) -> dict[str, list[str]]:
        """Each class, with the catalog metrics whose value parameter takes it (by name)."""
        return {
            cls: sorted(
                m.fragment.name
                for m in self._catalog.metrics.values()
                if any(p.type is ParamType.ENTITY and p.entity_class == cls for p in m.fragment.parameters.values())
            )
            for cls in dict.fromkeys(classes)
        }

    def _ambiguous_value(self) -> str | None:
        """The decline reason when a value the reading binds is, at the same words, a value of another metric's class.

        "interested in harbor", a genre and a topic, read as the genre: the question says a harbor, not which kind,
        and choosing is its intent, which is not guessed. A word beside it naming the kind ("GENRE harbor") says it.
        """
        words = question_words(self._question)
        taken = {p.entity_class for m in self._catalog.metrics.values() for p in m.fragment.parameters.values()}
        for (cls, _value), places in self._named_values().items():
            if (cls, _value) in self._granted or cls not in taken:
                continue
            for place in places:
                for (used_cls, _used), at in self._places.items():
                    if used_cls != cls and at == place and not self._kind_beside(place, used_cls):
                        return ambiguity_reason(" ".join(words[at[0] : at[1]]), self._takers((used_cls, cls)))
        return None

    def _value_of_two_classes(self, declined: str) -> str | None:
        """The decline reason when the question names a value of two classes the catalog takes, and no word says which.

        "interested in pets", a genre and a topic: whichever the reading picks, nothing in the question picks it.
        A word naming the kind beside it ("the genre pets") says it. Only a decline whose own words name the value is
        that ambiguity: "love Harbor last month" declined for "last month" stays a decline, not a question of kind.
        """
        words = question_words(self._question)
        taken = {p.entity_class for m in self._catalog.metrics.values() for p in m.fragment.parameters.values()}
        at: dict[tuple[int, int], set[str]] = {}
        for (cls, _value), places in self._named_values().items():
            if cls in taken:
                for place in places:
                    at.setdefault(place, set()).add(cls)
        for place, classes in sorted(at.items()):
            said = " ".join(words[place[0] : place[1]])
            if (
                len(classes) > 1
                and not any(self._kind_beside(place, c) for c in classes)
                and said.lower() in declined.lower()
            ):
                return ambiguity_reason(said, self._takers(tuple(sorted(classes))))
        return None

    def _level_over_a_list(self, conditions: list[Condition]) -> bool:
        """Whether a value graded by a level is followed, in a list, by a value its reading leaves at the default.

        "love reality and comedy", "love Starlight, the topic events": one level word leads the list, and the next value
        came with none although its segment takes one. Whether the level covers it is the question's intent, so
        neither its default nor the level is read. The deterministic reading declines the same lists: the words
        between the two values are a conjunction or a comma, with at most grammar and words naming the next value's
        kind. A value with its own level ("love reality and love comedy") is never at the default.
        """
        kept = question_tokens(self._question)
        words = [w for w, _ in kept]
        if self._grammar is None:
            self._grammar = lexicon.closed_class_words(self._question)
        joiners = lexicon.active().list_joiners
        placed = sorted((at, cond) for cond in conditions for at in self._value_places(cond))
        for (prev_at, prev), (at, cur) in zip(placed, placed[1:], strict=False):
            graded = {n for n, p in prev.metric.parameters.items() if p.type is not ParamType.ENTITY}
            own = {n for n, p in cur.metric.parameters.items() if p.type is not ParamType.ENTITY}
            if not (graded & set(prev.params)) or not own or own & set(cur.params) or at[0] < prev_at[1]:
                continue
            kinds = [p.entity_class for p in cur.metric.parameters.values() if p.entity_class]
            gap = words[prev_at[1] : at[0]]
            if not all(
                w.lower() in self._grammar or any(self._says_kind(w, c) or self._names_takers_of(w, c) for c in kinds)
                for w in gap
            ):
                continue
            last = kept[prev_at[1] - 1]
            if last[1] != last[0] or any(w.lower() in joiners for w in gap):  # a comma, or "and"
                return True
        return False

    def _class_word_as_value(self) -> str | None:
        """The decline reason when a value the reading binds is one word that names another value class, else None.

        A topic labelled "Genres" is spelled like the genre class's word: "love the genre comedy" names comedy's class
        with it, and "interested in genre" says a class or a topic, not which. Only a word naming the value's own class
        right before or after it ("the topic Genres", "the Genres topic") makes it the value. The deterministic reading
        applies the same rule.
        """
        words = question_words(self._question)
        classes = {p.entity_class for m in self._catalog.metrics.values() for p in m.fragment.parameters.values()}
        for (cls, _value), (start, end) in self._places.items():
            if end - start != 1:
                continue
            word = words[start]
            named = sorted(
                c for c in classes if c and c != cls and (self._says_kind(word, c) or self._names_takers_of(word, c))
            )
            if not named:
                continue
            marked = self._marked()
            before = words[start - 1] if start > 0 and start - 1 not in marked else ""
            after = words[end] if end < len(words) and start not in marked else ""
            if any(w and (self._says_kind(w, cls) or self._names_takers_of(w, cls)) for w in (before, after)):
                continue  # "the topic Genres", "the Genres topic": the value, beside its own class's word
            return class_word_reason(word.lower(), named, [cls])
        return None

    def _unnamed_rival(self, entry: CatalogMetric, cond: Condition, proposed: ProposedCondition) -> str | None:
        """Another metric that could take the reading as stated whom no word of the question tells apart, or None.

        "follow travel" with two topic segments that both declare "follow": the reading picks one, but only a word
        naming it and not the other (its name, a synonym, a trigger of its own) says which. A stated number compared
        the way only one of them compares ("at least 0.8") tells them apart too.
        """
        classes = {
            p.entity_class
            for name, p in cond.metric.parameters.items()
            if p.type is ParamType.ENTITY and name in cond.params and p.entity_class
        }
        if not classes:
            return None
        stated = [n for n, raw in proposed.params.items() if isinstance(raw, ProposedNumber)]
        rivals = [
            m
            for m in self._catalog.metrics.values()
            if m.fragment.name != entry.fragment.name
            and any(p.type is ParamType.ENTITY and p.entity_class in classes for p in m.fragment.parameters.values())
            and all(_compares(m.fragment, n) == _compares(entry.fragment, n) for n in stated)
        ]
        if not rivals:
            return None
        theirs = {at for m in rivals for at in self._name_places(m)}
        if any(at not in theirs for at in self._name_places(entry)):
            return None
        return sorted(m.fragment.name for m in rivals)[0]

    def _unused_number(self, intent: ProposedIntent) -> str | None:
        """A number the question writes that the reading does not use, or None.

        "a score of at least 0.9 for reality" read at the default level drops the 0.9. A number the reading uses is
        in a quote it binds (a threshold, a member filter), in a value it names (a name, a date, an identifier the
        value index read), or in the words of a metric or preset it uses ("earning $200k or more").
        """
        used: set[str] = set()
        filters = (*intent.member_filters, *(f for c in intent.conditions for f in c.filters))
        texts = [f.quote or "" for f in filters] + [str(f.value) for f in filters]
        for c in intent.conditions:
            texts += [raw.quote for raw in c.params.values() if isinstance(raw, ProposedNumber)]
            texts += [str(raw) for raw in c.params.values() if not isinstance(raw, ProposedNumber)]
            entry = self._catalog.metrics.get(c.metric)
            if entry is not None:
                texts += [entry.fragment.name, *entry.synonyms, *entry.triggers]
            if c.preset is not None:
                texts.append(c.preset)
        for text in texts:
            used.update(numbers_in(text))
        inside = {k for start, end in self._places.values() for k in range(start, end)}
        for k, word in enumerate(question_words(self._question)):
            if k not in inside and any(n not in used for n in numbers_in(word)):
                return word
        return None

    def _level_places(self) -> set[tuple[int, int]]:
        """Where the question says any catalog metric's preset."""
        return {
            at
            for m in self._catalog.metrics.values()
            for pr in m.fragment.presets
            for at in phrase_places(pr, self._question)
        }

    @staticmethod
    def _level_between(at: tuple[int, int], own: list[tuple[int, int]], levels: set[tuple[int, int]]) -> bool:
        """Whether another level word stands between the preset at ``at`` and the nearest words of its condition."""
        target = min(own, key=lambda s: abs(s[0] - at[1]) if s[0] >= at[1] else abs(at[0] - s[1]))
        lo, hi = (at[1], target[0]) if target[0] >= at[1] else (target[1], at[0])
        return any(lo <= a and b <= hi and (a, b) != at for a, b in levels)

    def _trigger_and_level_places(self) -> set[tuple[int, int]]:
        """Words that are one metric's name, synonym or trigger and a preset of another metric that takes a value."""
        names: dict[tuple[int, int], set[str]] = {}
        for m in self._catalog.metrics.values():
            for at in self._name_places(m):
                names.setdefault(at, set()).add(m.fragment.name)
        shared: set[tuple[int, int]] = set()
        for m in self._catalog.metrics.values():
            if not any(p.type is ParamType.ENTITY for p in m.fragment.parameters.values()):
                continue
            for preset in m.fragment.presets:
                for at in phrase_places(preset, self._question):
                    if names.get(at, set()) - {m.fragment.name}:
                        shared.add(at)
        return shared

    def _name_places(self, entry: CatalogMetric) -> list[tuple[int, int]]:
        """Where the question says the metric's name, a synonym or a trigger."""
        names = (" ".join(identifier_words(entry.fragment.name)), *entry.synonyms, *entry.triggers)
        return [at for name in names for at in phrase_places(name, self._question)]

    def _value_places(self, cond: Condition) -> list[tuple[int, int]]:
        """Where the question names the condition's value (empty for a condition with none)."""
        out = []
        for name, param in cond.metric.parameters.items():
            if param.type is ParamType.ENTITY and name in cond.params:
                at = self._places.get((param.entity_class or name, str(cond.params[name])))
                if at is not None:
                    out.append(at)
        return out

    def _exclusion_anchor(self, params: dict[str, object], metric: FragmentMetric) -> str | None:
        """The question's words for the value an excluded condition is about (None for a segment)."""
        for name, param in metric.parameters.items():
            if param.type is ParamType.ENTITY and name in params:
                return self._anchors.get((param.entity_class or name, str(params[name])))
        return None

    def _negation_decline(self, what: str, anchor: str | None) -> MatchDecline | None:
        """A decline unless exactly one negation reaches ``anchor`` within its clause."""
        scope = negation_scope(self._question, anchor)
        if scope == "scoped":
            return None
        reason = {
            "none": "no negation in the question scopes it",
            "double": "its negation is stated twice, which Tier 1 cannot read",
            "ambiguous": "a negation over 'X and Y' is ambiguous (neither, or not both?)",
        }[scope]
        return MatchDecline(f"{what!r} is excluded, but {reason}")

    def _stated_number(self, metric: FragmentMetric, name: str, raw: ProposedNumber | Scalar) -> object | MatchDecline:
        """A number the question writes, compared the way the metric compares, inside its range."""
        if not isinstance(raw, ProposedNumber):
            return MatchDecline(f"{name!r}: a number needs the question's own words for it")
        if not quoted(raw.quote, self._question):
            return MatchDecline(f"{name!r}: {raw.quote!r} is not in the question")
        unreadable = unreadable_number(raw.quote, raw.value)
        if unreadable is not None:
            return MatchDecline(f"{name!r}: {unreadable}")
        ops = {f.op for f in metric.filters if f.param == name}
        if ops != {Op(raw.comparator)}:
            # "at least 0.9" on a "more than" metric is a different question: decline, never bend.
            return MatchDecline(
                f"{name!r}: the question compares {raw.comparator}, the metric {sorted(o.value for o in ops)}"
            )
        if Op(raw.comparator) not in stated_ops(raw.quote):
            # The quote's own words must state the comparison ("over 0.9" is gt, "0.9" alone is eq).
            stated = sorted(o.value for o in stated_ops(raw.quote))
            return MatchDecline(f"{name!r}: the question compares {stated}, not {raw.comparator}")
        param = metric.parameters[name]
        void = void_bound(param)
        if void is not None:
            return MatchDecline(f"{name!r}: {void}")
        low, high = (None if b is None else finite_decimal(b) for b in (param.minimum, param.maximum))
        if (low is not None and raw.value < low) or (high is not None and raw.value > high):
            return MatchDecline(f"{name!r}: {raw.value} is outside [{param.minimum}, {param.maximum}]")
        return raw.value

    def _on_own_row(self, proposed: ProposedCondition, cond: Condition) -> Condition | MatchDecline:
        """``cond`` with the proposed details of its own fact row ("yoga IN LONDON")."""
        space = self._catalog.space
        for f in proposed.filters:
            join = space.dimension_joins.get(f.dimension)
            if join is None or not _join_on(cond.metric, join.table):
                return MatchDecline(f"{f.dimension!r} is not on a {proposed.metric!r} row")
            if f.polarity == "exclude":
                return MatchDecline(f"{f.dimension!r}: a row detail is negated with its condition, not alone")
            grounded = self._member_filter(f)
            if isinstance(grounded, MatchDecline):
                return grounded
            flt, polarity = grounded
            if polarity is Polarity.EXCLUDE:  # "ne": "a workout not in London" is not expressible
                return MatchDecline(f"{f.dimension!r}: an excluded value on one row is not supported")
            cond = _with_filter(cond, join.table, flt)
        return cond

    @staticmethod
    def _existence(proposed: ProposedCondition, metric: FragmentMetric) -> Condition | MatchDecline:
        """The fact at all: the metric's joins and fixed filters, no value (named ``<metric>:any``)."""
        entities = {n for n, p in metric.parameters.items() if p.type is ParamType.ENTITY}
        if entities & set(proposed.params):
            return MatchDecline(f"{proposed.metric!r}: a value and 'any value' at once")
        filters = tuple(f for f in metric.filters if f.param is None)
        existence = FragmentMetric(name=f"{metric.name}:any", joins=metric.joins, filters=filters)
        return Condition(existence, params={}, polarity=Polarity(proposed.polarity))

    def _member_conditions(
        self, proposed: tuple[ProposedFilter, ...], facts: list[Condition]
    ) -> list[Condition] | MatchDecline:
        """The fact conditions followed by the member filters as conditions.

        A row dimension here ("has worked out in London") is ANY row of that fact, its own
        condition: same-row details are the intent's per-condition ``filters``, so nothing is
        guessed. Two rules, the same as in the deterministic matcher:

        - "Spanish and Portuguese customers": two values of one member-level dimension cannot
          both hold, so the question is an OR — decline;
        - an excluded range is ONE condition, NOT (lo AND hi); excluded values stay separate,
          so "neither the USA nor Canada" is NOT usa AND NOT canada.
        """
        space = self._catalog.space
        rest: list[Condition] = []
        ranges: dict[str, list[Filter]] = {}
        bounds: dict[str, list[Filter]] = {}  # included orderings per dimension: one consistent range at most
        required: dict[str, object] = {}  # member-level dimension -> the value an included equality pins
        for f in proposed:
            grounded = self._member_filter(f)
            if isinstance(grounded, MatchDecline):
                return grounded
            flt, polarity = grounded
            # A member-level dimension holds one value: two included values are an OR.
            member_level = f.dimension not in space.dimension_joins
            pinned = member_level and polarity is Polarity.INCLUDE and flt.op is Op.EQ
            if pinned and required.setdefault(f.dimension, flt.value) != flt.value:
                return MatchDecline(f"{f.dimension!r} cannot be two values at once (an OR?)")
            if polarity is Polarity.EXCLUDE and flt.op is not Op.EQ:
                ranges.setdefault(f.dimension, []).append(flt)
            else:
                if polarity is Polarity.INCLUDE and flt.op is not Op.EQ:
                    bounds.setdefault(f.dimension, []).append(flt)
                rest.append(self._attribute(f.dimension, (flt,), polarity))
        for dimension, fs in [*bounds.items(), *ranges.items()]:
            empty = _empty_range(fs)
            if empty is not None:
                # "between 6 and 2", "more than 5 and fewer than 3": no member, a confident 0.
                return MatchDecline(f"{dimension!r}: {empty}")
        return [*facts, *rest, *(self._attribute(d, tuple(fs), Polarity.EXCLUDE) for d, fs in ranges.items())]

    def _member_filter(self, f: ProposedFilter) -> tuple[Filter, Polarity] | MatchDecline:
        """One proposed filter as a typed filter on its dimension's column, with its polarity."""
        space = self._catalog.space
        column = space.dimensions.get(f.dimension)
        if column is None:
            return MatchDecline(f"unknown dimension {f.dimension!r}")
        op = Op(f.op)
        exclude = f.polarity == "exclude"
        if f.dimension in space.numeric or op not in _NEGATED:
            # A number binds only as the question writes it ("more than 5", not "1.000"), and with the
            # comparison its words state ("over 5" is gt; a bare "5" is eq).
            if not quoted(f.quote, self._question):
                return MatchDecline(f"{f.dimension!r}: the number is not quoted from the question")
            unreadable = unreadable_number(f.quote or "", f.value) if not isinstance(f.value, bool) else "not a number"
            if unreadable is not None:
                return MatchDecline(f"{f.dimension!r}: {unreadable}")
            stated = stated_ops(f.quote or "")
            if _NEGATED.get(op, op) not in stated:
                return MatchDecline(
                    f"{f.dimension!r}: the question compares {sorted(o.value for o in stated)}, not {op.value}"
                )
        if f.dimension in space.numeric:
            if isinstance(f.value, bool) or not isinstance(f.value, int | float):
                return MatchDecline(f"{f.value!r} is not a number for {f.dimension!r}")
            value: object = f.value
            self._granted.add((f.dimension, str(f.value)))
            if exclude and (d := self._negation_decline(f.dimension, f.quote)) is not None:
                return d
        else:
            stored = self._stored_value(f.value, f.dimension)
            if stored is None:
                return MatchDecline(f"{f.value!r} is not a known {f.dimension}{self._not_named()}")
            if op in _NEGATED:
                exclude = exclude or op is Op.NE
                op = _NEGATED[op]
            else:
                # An ordering needs a number: one of this dimension's stored values ("before 2022").
                number = _as_number(stored)
                if number is None:
                    return MatchDecline(f"{f.dimension!r} is not numeric")
                stored = number
            value = stored
            if exclude and (d := self._negation_decline(f.dimension, self._anchors.get((f.dimension, str(stored))))):
                return d
        return Filter(column, op, value=value), Polarity.EXCLUDE if exclude else Polarity.INCLUDE

    def _attribute(self, dimension: str, filters: tuple[Filter, ...], polarity: Polarity) -> Condition:
        join = self._catalog.space.dimension_joins.get(dimension)
        metric = FragmentMetric(name=f"attr:{dimension}", joins=(join,) if join else (), filters=filters)
        return Condition(metric, params={}, polarity=polarity)

    def _stored_value(self, raw: Scalar, cls: str) -> object | None:
        """The stored value ``raw`` names in class ``cls``, which a span of the question must name too.

        The value index is not the question: a stored value the question does not say is an invented
        filter. So the value must resolve from a span of the question, and that span is recorded as its
        anchor for an exclusion's negation to precede.
        """
        span = [str(raw)]
        hit = self._resolve(span, cls)
        if hit is None or (cls and hit.cls != cls):
            return None
        found = self._span_of(hit.value, hit.cls)
        if found is None:
            return None
        start, end, anchor = found
        self._granted.add((hit.cls, str(hit.value)))
        self._anchors[(hit.cls, str(hit.value))] = anchor
        self._places[(hit.cls, str(hit.value))] = (start, end)
        return hit.value

    def _resolve(self, span: list[str], cls: str | None) -> ResolvedValue | None:
        resolve_as = getattr(self._values, "resolve_as", None)
        hit = resolve_as(span, cls) if resolve_as is not None and cls else self._values.resolve(span)
        return numeric_value_binding(span, hit)  # a bare number never names a stored value spelled with more words

    def _span_of(self, value: object, cls: str) -> tuple[int, int, str] | None:
        """The question's words that name the stored ``value`` of class ``cls``, or None when it names none.

        A span names it the way the deterministic matcher reads values: by the value index (the stored name,
        a synonym or a derived surface), or by a shortened name unique in the class ("Prime Video"). Never by a
        spelling that merely resembles the value: a misspelling names nothing, and the remedy is an alternative
        label on the stored value.
        A word that is only the question's grammar ("it", "us", "one") names no value (``_candidate_spans``).
        """
        short = getattr(self._values, "resolve_short_as", None)
        spans = self._candidate_spans()
        for start, end, words in spans:
            hits = [self._resolve(list(words), cls)]
            if short is not None and cls and len(words) > 1:
                hits.append(short(list(words), cls))
            if any(h is not None and h.cls == cls and str(h.value) == str(value) for h in hits):
                return start, end, " ".join(words)
        return None

    def _not_named(self) -> str:
        """Why a proposed value is not named: no span says it, and the question's own unrecognised words, if any."""
        unknown = self._unrecognised_words()
        if not unknown:
            return f"{_NOT_NAMED} ({_NEVER_CORRECTS})"
        words = ", ".join(repr(w) for w in unknown)
        which, verb = ("word", "names") if len(unknown) == 1 else ("words", "name")
        return f"{_NOT_NAMED}; the question's unrecognised {which} {words} {verb} none ({_NEVER_CORRECTS})"

    def _unrecognised_words(self) -> list[str]:
        """The question's words that are no stored name, no catalog vocabulary and no word of the language.

        Such a word is what a misspelt value or term looks like to a deterministic reading: it names nothing.
        """
        named = {i for places in self._named_values().values() for start, end in places for i in range(start, end)}
        vocabulary = {w for m in self._catalog.metrics.values() for w in self._vocabulary(m)}
        vocabulary |= {w for d in self._catalog.space.dimensions for w in identifier_words(d)}
        grammar = self._grammar if self._grammar is not None else lexicon.closed_class_words(self._question)
        return [
            word
            for i, word in enumerate(question_words(self._question))
            if i not in named
            and not any(lexicon.same_word(word.lower(), v) for v in vocabulary)
            and word.lower() not in grammar
            and not lexicon.is_language_word(word)
        ]

    @staticmethod
    def _vocabulary(entry: CatalogMetric) -> set[str]:
        """The lower-cased words of a metric's name, synonyms, triggers and presets."""
        phrases = (" ".join(identifier_words(entry.fragment.name)), *entry.synonyms, *entry.triggers)
        return {w.lower() for p in (*phrases, *entry.fragment.presets) for w in question_words(p)}

    def _candidate_spans(self) -> list[tuple[int, int, tuple[str, ...]]]:
        """The question's spans that may name a value: none is a word of grammar standing alone.

        A pronoun, determiner, auxiliary, preposition, conjunction, particle or numeral (as the model tags it in
        the question) names no value by itself ("love it", "love us", "love one"), whatever a value or a label
        spells; it binds only inside a longer span that names the value whole.
        """
        if self._grammar is None:
            self._grammar = lexicon.closed_class_words(self._question)
        return [
            span for span in _spans(self._question) if not (len(span[2]) == 1 and span[2][0].lower() in self._grammar)
        ]

    def _classes(self) -> set[str]:
        """Every value class the catalog's metrics and dimensions take."""
        classes = {p.entity_class for m in self._catalog.metrics.values() for p in m.fragment.parameters.values()}
        return {c for c in classes if c} | set(self._catalog.space.dimensions)

    def _named_values(self) -> dict[tuple[str, str], list[tuple[int, int]]]:
        """Every stored value of a catalog class that a span of the question names: (class, value) -> its places."""
        classes = self._classes()
        named: dict[tuple[str, str], list[tuple[int, int]]] = {}
        short = getattr(self._values, "resolve_short_as", None)
        for start, end, words in self._candidate_spans():
            for cls in classes:
                for hit in (
                    self._resolve(list(words), cls),
                    short(list(words), cls) if short and len(words) > 1 else None,
                ):
                    if hit is not None and hit.cls == cls and hit.n_tokens == len(words):
                        named.setdefault((hit.cls, str(hit.value)), []).append((start, end))
        return named

    def _side_by_side(self) -> str | None:
        """Two different used values of one class whose names touch in the question with nothing joining them.

        "Nature documentaries" names two genres, but as a modifier and the noun it modifies, not as two
        conditions; a joiner ("and", a comma) would make them a list. Values of different classes side by
        side ("Kansas Max users") are a modifier of the members, not of each other.
        """
        kept = question_tokens(self._question)
        placed = sorted((place, cls) for (cls, _value), place in self._places.items())
        for ((first_start, first_end), first_cls), ((second_start, second_end), second_cls) in zip(
            placed, placed[1:], strict=False
        ):
            joined = kept[first_end - 1][1] != kept[first_end - 1][0]  # "Netflix, Hulu": punctuation joins them
            if first_end == second_start and first_cls == second_cls and not joined:
                return " ".join(word for word, _ in kept[first_start:second_end])
        return None

    def _unused_named_value(self) -> str | None:
        """A stored value the question names that the reading does not use, or None.

        Two kinds of mention are no second value: a word inside the longer name of a value the reading uses
        ("Plus" in "Netflix Plus"), and the name of a used value's kind next to it ("Texas state").
        """
        named = self._named_values()
        missing = sorted(
            value
            for (cls, value), places in named.items()
            if (cls, value) not in self._granted
            if not all(
                any(a <= place[0] and place[1] <= b for a, b in (*self._asking, *self._phrased))
                or self._belongs_to_used_value(cls, place)
                for place in places
            )
        )
        return missing[0] if missing else None

    def _used_phrase_spans(self, conditions: list[Condition]) -> list[tuple[int, int]]:
        """Where the phrases of the conditions the reading uses stand in the question, as word spans.

        "How many jazz fans are there?" read as the segment jazzFans: "jazz" inside its phrase "jazz fans" is that
        segment's word, not a second value (a genre called Jazz). Only phrases of two or more words count: a
        one-word phrase equal to a value is that value.
        """
        words = [w.lower() for w in question_words(self._question)]
        used = {c.metric.name for c in conditions}
        spans: list[tuple[int, int]] = []
        for name, entry in self._catalog.metrics.items():
            if name not in used:
                continue
            for phrase in definition_terms(name, entry.triggers, entry.synonyms):
                run = [w.lower() for w in question_words(phrase)]
                if len(run) < 2:
                    continue
                spans += [
                    (i, i + len(run))
                    for i in range(len(words) - len(run) + 1)
                    if all(lexicon.same_word(a, b) for a, b in zip(words[i : i + len(run)], run, strict=True))
                ]
        return spans

    def _requested(self, intent: ProposedIntent) -> list[tuple[int, int]]:
        """Where the model's ``request_words`` open the question, as word spans: no value is named there.

        "Show customers that love comedy" asks to see them; a genre called Show is not a second condition. Only the
        words that open the question can only ask for the answer: a span counts when it starts the question or follows
        another that does ("can you", "show me"). A request word the model marks anywhere else ("love Mystery and
        Chess" with "Chess") excuses nothing, so a dropped condition still declines.
        """
        words = [w.lower() for w in question_words(self._question)]
        runs = [[w.lower() for w in question_words(phrase)] for phrase in intent.request_words]
        spans: list[tuple[int, int]] = []
        covered, grew = 0, True
        while grew:
            grew = False
            for run in runs:
                if run and words[covered : covered + len(run)] == run:
                    spans.append((covered, covered + len(run)))
                    covered += len(run)
                    grew = True
        return spans

    def _belongs_to_used_value(self, cls: str, place: tuple[int, int]) -> bool:
        """Whether the words at ``place``, naming a value of ``cls``, are no second mention of a used value.

        They lie strictly inside a used value's name; or they say the used value's kind right beside it; or
        they are the used value's very words, as a value of another class, while the question says that used
        value's kind beside them ("the Plus app": the kind chooses).
        """
        start, end = place
        words = question_words(self._question)[start:end]
        for (used_cls, _value), (a_start, a_end) in self._places.items():
            if a_start <= start and end <= a_end and (end - start) < (a_end - a_start):
                return True
            if (
                (end == a_start or start == a_end)
                and all(self._says_kind(w, used_cls) for w in words)
                and (min(end, a_end) - 1) not in self._marked()  # "Genres, Mystery": a list, not a kind and its value
            ):
                return True
            if used_cls != cls and place == (a_start, a_end) and self._kind_beside(place, used_cls):
                return True
        return False

    def _marked(self) -> set[int]:
        """The indices (in ``question_words``) of the words followed by a mark: "x,", "x , y", "x: y"."""
        out: set[int] = set()
        k = -1
        for token in lexicon.tokens(self._question):
            word = token.strip(_EDGE_PUNCTUATION)
            if not word:
                if k >= 0:
                    out.add(k)
                continue
            if k >= 0 and token[0] != word[0]:
                out.add(k)  # "x (y"
            k += 1
            if token[-1] != word[-1]:
                out.add(k)
        return out

    def _kind_beside(self, place: tuple[int, int], cls: str) -> bool:
        """Whether a word right before or after ``place`` names class ``cls``.

        A word of the class's own name does ("genre" for ``genre``), and so does a word of the name, synonyms or
        triggers of a metric taking ``cls`` that no metric taking another class uses ("genre" of "genre fans";
        never "fans", which every affinity segment's synonyms say).
        """
        words = question_words(self._question)
        start, end = place
        beside = [words[k] for k in (start - 1, end) if 0 <= k < len(words)]
        return any(self._says_kind(w, cls) or self._names_takers_of(w, cls) for w in beside)

    def _names_takers_of(self, word: str, cls: str) -> bool:
        """Whether ``word`` is a name word of a metric taking ``cls`` and of no metric that does not take it."""
        own = [False, False]  # [a metric taking cls says it, a metric not taking it says it]
        for m in self._catalog.metrics.values():
            names = (" ".join(identifier_words(m.fragment.name)), *m.synonyms, *m.triggers)
            if any(lexicon.same_word(word, w) for name in names for w in name.split()):
                takes = any(p.entity_class == cls for p in m.fragment.parameters.values())
                own[0 if takes else 1] = True
        return own[0] and not own[1]

    @staticmethod
    def _says_kind(word: str, cls: str) -> bool:
        """Whether ``word`` is one of the words of the class's own name ("genre" for ``genre_affinity.name``)."""
        return any(lexicon.same_word(word, kind) for kind in identifier_words(cls))
