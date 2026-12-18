# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One fictional multi-type governed catalog for the Tier 1 resolution matrix.

A reading club. The ``member`` entity has:

- four affinity-style value segments that share ONE preset vocabulary ("love", "like", "interested in", "obsessed
  with") but take values of four different classes: genres (declared, with synonyms), topics (read from the graph),
  publishers (read, some with short labels) and hobbies (read, reached through a second hop, the club's people);
  "Harbor" is both a genre and a topic, "Show" is a genre spelled like a request word, and the function words "It",
  "Us" and "One" are topics;
- fixed-condition segments (weekend readers, night owls: thresholds only), an age-like number segment, a universe;
- member-field segments (a market and a plan, enums with value synonyms);
- a fact segment reached by an incoming edge (the tickets a member raised);
- governed metrics: a count with a numeric filter on a segment, a count with no filter, an average, a sum.

``VARIANTS`` adds to this catalog the shapes where two definitions of one entity say the same term (a shared synonym,
a metric named like a segment, a caller who cannot read one of them): the matcher must decline them and say why.

``ticket`` (a record reached by the incoming edge) and ``person`` (an individual) are entities with their own segments.
``subscriber`` (``views(subscriber=True)`` only) is a second member-like entity whose one genre segment and one hobby
segment take values the member's segments take too, so one question can shape over two entities; its fixed
segment's synonym ("longtime members") and one trigger ("recruited members") hold the member's subject noun, and
one synonym is that noun ("readers").
Nothing here is a real catalog: every name is invented for these tests.
"""

from __future__ import annotations

import dataclasses
from typing import Any

from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.sources import source_from_record
from coa_serve.tier1.matcher_catalog import EntityValues, MatcherView, matcher_view

NS = "N-MATRIX"
S = "https://example.test/club/schema/"
ID = "https://example.test/club/id/"
SOURCE_ID = "club_graph"

# One preset vocabulary, shared by every affinity segment whatever the class of its value.
LEVELS = {"interested in": 0.6, "like": 0.5, "love": 0.8, "obsessed with": 0.95}
LEVEL_WORDS = tuple(LEVELS)


def iri(kind: str, name: str) -> str:
    """A member IRI of a value class."""
    return f"{ID}{kind}/{name}"


# --- the values of each class ----------------------------------------------------------------------------------------

GENRES = ("Mystery", "Romance", "ScienceFiction", "Harbor", "Poetry", "HistoricalFiction", "Show")
GENRE_SYNONYMS = {"sci-fi": "ScienceFiction", "scifi": "ScienceFiction", "love stories": "Romance"}
TOPICS = ("Harbor", "Gardening", "Astronomy", "Cooking", "Sailing", "DeepSeaDiving", "It", "Us", "One")
PUBLISHERS = (
    ("NorthwindPress", "Northwind Press"),
    ("BlueLanternBooks", "Blue Lantern Books"),
    ("QuarryHill", None),
    ("OneilAndSons", "O'Neil & Sons"),
)
PUBLISHER_SHORT = {"BlueLanternBooks": ("BLB",), "NorthwindPress": ("Northwind",)}
# "Chess" is a prefix of "Chess Club"; "Role-Playing" is hyphenated.
HOBBIES = ("Chess", "ChessClub", "Kayaking", "Pottery", "Birdwatching", "RolePlaying")
LABELS = {"RolePlaying": "Role-Playing"}  # a label that is not the local name split at camel case
MARKETS = ("Northland", "Southport", "Eastvale", "Westmere")
MARKET_SYNONYMS = {"the north": "Northland", "south coast": "Southport"}
PLANS = ("Standard", "Premium", "Student")
PLAN_SYNONYMS = {"top tier": "Premium"}
TICKET_TOPICS = ("Billing", "Access", "Feedback")
SEVERITIES = ("Low", "High", "Critical")
ROLES = ("Child", "Teen", "Adult")
ROLE_SYNONYMS = {"kid": "Child", "grown-up": "Adult"}


def _sparql(text: str) -> dict[str, Any]:
    return {"sparql": {"languageVersion": "1.1", "memberVariable": "member", "text": text}}


def _score() -> dict[str, Any]:
    return {"name": "minScore", "type": "number", "minimum": "0", "maximum": "1", "default": "0.5", "operator": ">"}


def _affinity(
    name: str, param: str, cls: str, edge: str, *, triggers: tuple[str, ...] = (), second_hop: bool = False
) -> dict[str, Any]:
    """A value segment: the member's affinity (a node with a target of ``cls`` and a score) over a threshold."""
    path = f"?member <{S}hasPerson> ?p . ?p <{S}{edge}> ?a" if second_hop else f"?member <{S}{edge}> ?a"
    body = f"{path} . ?a <{S}target> ?{param} . ?a <{S}score> ?s . FILTER(?s > ?minScore)"
    segment: dict[str, Any] = {
        "name": name,
        "parameters": [{"name": param, "type": "entity", "entityClass": S + cls}, _score()],
        "absence": "no_row_or_edge",
        "scope": {"entityId": "member"},
        "body": _sparql(body),
        "presets": {p: {"minScore": v} for p, v in LEVELS.items()},
    }
    if triggers:
        segment["matching"] = {"triggers": list(triggers)}
    return segment


def _declared_genres() -> dict[str, Any]:
    segment = _affinity("genreInterest", "genre", "Genre", "genreAffinity")
    segment["parameters"][0] |= {
        "allowedValues": [iri("genre", g) for g in GENRES],
        "valueSynonyms": {alias: iri("genre", g) for alias, g in GENRE_SYNONYMS.items()},
    }
    return segment


def _fixed(
    name: str, param: str, edge: str, default: str, synonyms: list[str], maximum: str = "1000"
) -> dict[str, Any]:
    """A fixed-condition segment: thresholds only, no value; its name is the condition."""
    return {
        "name": name,
        "parameters": [
            {"name": param, "type": "number", "minimum": "0", "maximum": maximum, "default": default, "operator": ">"}
        ],
        "absence": "no_row_or_edge",
        "scope": {"entityId": "member"},
        "body": _sparql(f"?member <{S}{edge}> ?v . FILTER(?v > ?{param})"),
        "matching": {"synonyms": synonyms},
    }


def _fixed_two(name: str, edge: str, synonyms: list[str]) -> dict[str, Any]:
    """A fixed-condition segment with TWO numeric thresholds (visits and loans), each with its own default."""
    params = [
        {"name": n, "type": "number", "minimum": "0", "maximum": "1000", "default": d, "operator": ">"}
        for n, d in (("minVisits", "10"), ("minLoans", "5"))
    ]
    return {
        "name": name,
        "parameters": params,
        "absence": "no_row_or_edge",
        "scope": {"entityId": "member"},
        "body": _sparql(
            f"?member <{S}{edge}> ?v . ?member <{S}loanCount> ?l . FILTER(?v > ?minVisits && ?l > ?minLoans)"
        ),
        "matching": {"synonyms": synonyms},
    }


def _member_field(name: str, field: str, values: tuple[str, ...], synonyms: dict[str, str]) -> dict[str, Any]:
    return {
        "name": name,
        "parameters": [{"name": field, "type": "enum", "allowedValues": list(values), "valueSynonyms": synonyms}],
        "absence": "no_row_or_edge",
        "scope": {"entityId": "member"},
        "body": _sparql(f"?member <{S}{field}> ?{field}"),
    }


def _dataset(name: str, cls: str, key: str, fields: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "name": name,
        "source": {"dataSourceId": SOURCE_ID, "graphClass": S + cls},
        "primaryKey": [key],
        "fields": [{"name": key, "datatype": "iri"}, *fields],
    }


def _field(name: str, datatype: str = "string", *, dimension: bool = False) -> dict[str, Any]:
    out: dict[str, Any] = {"name": name, "datatype": datatype, "expr": {"predicate": S + name}}
    if dimension:
        out["dimension"] = True
    return out


def _subscriber_documents() -> list[tuple[str, dict[str, Any]]]:
    """A second member-like entity: its only genre segment and only hobby segment take the member's values."""
    genres = _declared_genres() | {"name": "subscriberGenre", "scope": {"entityId": "subscriber"}}
    hobbies = _affinity("subscriberHobby", "hobby", "Hobby", "hobbyAffinity") | {"scope": {"entityId": "subscriber"}}
    # Its synonym holds the member entity's subject noun: "longtime members" names this segment, not the member.
    longtime = _fixed("subscriberLongtime", "minYears", "yearsSubscribed", "5", ["longtime members"]) | {
        "scope": {"entityId": "subscriber"}
    }
    return [
        ("dataset", _dataset("subscribers", "Subscriber", "subscriber", [_field("tier", dimension=True)])),
        (
            "entity",
            {
                "name": "subscriber",
                "identity": {"kind": "RDF_IRI", "class": S + "Subscriber", "memberVariable": "member"},
                "dimensions": ["subscribers.tier"],
                "matching": {"subject": ["subscribers"]},
            },
        ),
        ("segment", genres),
        ("segment", hobbies),
        ("segment", longtime),
        # A one-word synonym that is the member's subject noun ("readers"), and a trigger that holds it.
        ("segment", _fans("subscriberReaders", ["readers"], "5") | {"scope": {"entityId": "subscriber"}}),
        (
            "segment",
            _fans("subscriberRecruiters", ["recruiters"], "1", triggers=["recruited members"])
            | {"scope": {"entityId": "subscriber"}},
        ),
    ]


def documents(*, universe: bool = True, subscriber: bool = False) -> list[tuple[str, dict[str, Any]]]:
    """The catalog's governed documents, as (kind, document)."""
    docs: list[tuple[str, dict[str, Any]]] = [
        (
            "dataset",
            _dataset(
                "members",
                "Member",
                "member",
                [
                    _field("market", dimension=True),
                    _field("plan", dimension=True),
                    _field("visits", "integer"),
                    _field("loans", "integer"),
                ],
            ),
        ),
        (
            "dataset",
            _dataset(
                "tickets",
                "Ticket",
                "ticket",
                [_field("topic"), _field("severity", dimension=True), _field("daysOpen", "integer")],
            ),
        ),
        ("dataset", _dataset("persons", "Person", "person", [_field("role", dimension=True)])),
        (
            "entity",
            {
                "name": "member",
                "identity": {"kind": "RDF_IRI", "class": S + "Member", "memberVariable": "member"},
                "dimensions": ["members.market", "members.plan"],
                "matching": {"subject": ["members", "readers", "tenants"]},
            },
        ),
        (
            "entity",
            {
                "name": "ticket",
                "identity": {"kind": "RDF_IRI", "class": S + "Ticket", "memberVariable": "member"},
                "dimensions": ["tickets.severity"],
                "matching": {"subject": ["tickets", "cases"]},
            },
        ),
        (
            "entity",
            {
                "name": "person",
                "identity": {"kind": "RDF_IRI", "class": S + "Person", "memberVariable": "member"},
                "dimensions": ["persons.role"],
                "matching": {"subject": ["people", "individuals"]},
            },
        ),
        (
            "relationship",
            {
                "name": "ticket_of_member",
                "from": "tickets",
                "to": "members",
                "cardinality": "MANY_TO_ONE",
                "graph": {"predicate": S + "raised", "direction": "OBJECT_TO_SUBJECT"},
            },
        ),
        (
            "relationship",
            {
                "name": "person_of_member",
                "from": "persons",
                "to": "members",
                "cardinality": "MANY_TO_ONE",
                "graph": {"predicate": S + "hasPerson", "direction": "OBJECT_TO_SUBJECT"},
            },
        ),
        ("segment", _declared_genres()),
        ("segment", _affinity("topicInterest", "topic", "Topic", "topicAffinity", triggers=("follow", "study"))),
        (
            "segment",
            _affinity("publisherInterest", "publisher", "Publisher", "publisherAffinity", triggers=("buy from",)),
        ),
        (
            "segment",
            _affinity(
                "hobbyInterest", "hobby", "Hobby", "hobbyAffinity", triggers=("follow", "enjoy"), second_hop=True
            ),
        ),
        ("segment", _fixed("weekendReaders", "minVisits", "weekendVisits", "4", ["weekend readers", "weekenders"])),
        ("segment", _fixed("nightOwls", "minLateLoans", "lateLoans", "3", ["night owls"])),
        ("segment", _fixed_two("heavyUsers", "visitCount", ["heavy users"])),
        ("segment", _fixed("ageOver", "minAge", "age", "18", ["aged"], maximum="120")),
        ("segment", _member_field("inMarket", "market", MARKETS, MARKET_SYNONYMS)),
        ("segment", _member_field("onPlan", "plan", PLANS, PLAN_SYNONYMS)),
        (
            "segment",
            {
                "name": "raisedAbout",
                "parameters": [{"name": "topic", "type": "enum", "allowedValues": list(TICKET_TOPICS)}],
                "absence": "no_row_or_edge",
                "scope": {"dataset": "tickets"},
                "body": _sparql(f"?member <{S}raised> ?t . ?t <{S}topic> ?topic"),
                "matching": {"triggers": ["raised", "filed"]},
            },
        ),
        (
            "segment",
            {
                "name": "ticketSeverity",
                "parameters": [{"name": "severity", "type": "enum", "allowedValues": list(SEVERITIES)}],
                "absence": "no_row_or_edge",
                "scope": {"entityId": "ticket"},
                "body": _sparql(f"?member <{S}severity> ?severity"),
            },
        ),
        (
            "segment",
            {
                "name": "staleTickets",
                "parameters": [
                    {
                        "name": "minDaysOpen",
                        "type": "number",
                        "minimum": "0",
                        "maximum": "365",
                        "default": "30",
                        "operator": ">",
                    }
                ],
                "absence": "no_row_or_edge",
                "scope": {"entityId": "ticket"},
                "body": _sparql(f"?member <{S}daysOpen> ?d . FILTER(?d > ?minDaysOpen)"),
                "matching": {"synonyms": ["stale tickets"]},
            },
        ),
        (
            "segment",
            {
                "name": "personRole",
                "parameters": [
                    {"name": "role", "type": "enum", "allowedValues": list(ROLES), "valueSynonyms": ROLE_SYNONYMS}
                ],
                "absence": "no_row_or_edge",
                "scope": {"entityId": "person"},
                "body": _sparql(f"?member <{S}role> ?role"),
            },
        ),
    ]
    if universe:
        docs.append(
            (
                "segment",
                {
                    "name": "everyMember",
                    "absence": "no_row_or_edge",
                    "scope": {"entityId": "member"},
                    "body": _sparql(f"?member <{S}market> ?anyMarket"),
                },
            )
        )
        docs.append(
            (
                "segment",
                {
                    "name": "everyTicket",
                    "absence": "no_row_or_edge",
                    "scope": {"entityId": "ticket"},
                    "body": _sparql(f"?member <{S}topic> ?anyTopic"),
                },
            )
        )
        docs.append(
            (
                "segment",
                {
                    "name": "everyPerson",
                    "absence": "no_row_or_edge",
                    "scope": {"entityId": "person"},
                    "body": _sparql(f"?member <{S}role> ?anyRole"),
                },
            )
        )
    return docs + (_subscriber_documents() if subscriber else [])


# Governed metrics: (document, filter segments by name). A filter's segment is resolved to its id when registered.
METRICS: tuple[dict[str, Any], ...] = (
    {
        "name": "frequent_reader_count",
        "dataset": "members",
        "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"},
        "filters": [{"segment": "weekendReaders", "values": {"minVisits": 8}}],
        "aiContext": {"synonyms": ["frequent readers"]},
    },
    {
        "name": "total_members",
        "dataset": "members",
        "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"},
        "aiContext": {"synonyms": ["membership size"]},
    },
    {
        "name": "average_visits",
        "dataset": "members",
        "measure": {"agg": "AVG", "field": "members.visits"},
        "aiContext": {"synonyms": ["mean visits"]},
    },
    {
        "name": "minimum_visits",
        "dataset": "members",
        "measure": {"agg": "MIN", "field": "members.visits"},
        "aiContext": {"synonyms": ["fewest visits"]},
    },
    {"name": "maximum_loans", "dataset": "members", "measure": {"agg": "MAX", "field": "members.loans"}},
    {
        # A sum over a segment's members: the metric's own filter, applied by the engine.
        "name": "night_owl_loan_total",
        "dataset": "members",
        "measure": {"agg": "SUM", "field": "members.loans"},
        "filters": [{"segment": "nightOwls", "values": {"minLateLoans": 6}}],
    },
    {"name": "late_loan_total", "dataset": "members", "measure": {"agg": "SUM", "field": "members.loans"}},
)


def values_read() -> EntityValues:
    """The member IRIs each graph segment's entity parameter takes, with their labels, as read from the source."""
    topics = [(iri("topic", t), _label(t)) for t in TOPICS]
    publishers: list[tuple[str, str | None]] = []
    for name, label in PUBLISHERS:
        publishers.append((iri("publisher", name), label))
        publishers += [(iri("publisher", name), short) for short in PUBLISHER_SHORT.get(name, ())]
    hobbies = [(iri("hobby", h), _label(h)) for h in HOBBIES]
    return {
        "topicInterest": topics,
        "publisherInterest": publishers,
        "hobbyInterest": hobbies,
        "subscriberHobby": hobbies,
    }


# Values whose label is another class's word: a topic labelled "Genres" and a hobby labelled "Publisher". Before a
# value of its own class the word names that class ("love the genre Mystery"); it is no value of the other class.
CLASS_WORD_VALUES: EntityValues = {
    "topicInterest": [(iri("topic", "Genres"), "Genres")],
    "hobbyInterest": [(iri("hobby", "Publisher"), "Publisher")],
}


def values_with_class_words() -> EntityValues:
    """``values_read`` plus ``CLASS_WORD_VALUES``."""
    base = values_read()
    return {k: [*base.get(k, []), *CLASS_WORD_VALUES.get(k, [])] for k in {*base, *CLASS_WORD_VALUES}}


def _label(local: str) -> str:
    """The label a node carries: its local name split at camel case."""
    if local in LABELS:
        return LABELS[local]
    out = ""
    for i, ch in enumerate(local):
        out += (" " if i and ch.isupper() and not local[i - 1].isupper() else "") + ch
    return out


@dataclasses.dataclass(frozen=True)
class Variant:
    """The matrix catalog plus definitions that say a term another definition says.

    ``docs`` and ``metrics`` are registered after the base catalog (in the opposite order under ``reverse``);
    ``hide`` names segments and metrics the caller cannot read (the catalog read is grant-filtered); ``duplicate`` names
    definitions the catalog lists twice, under two ids, with nothing else different.
    """

    docs: tuple[tuple[str, dict[str, Any]], ...] = ()
    metrics: tuple[dict[str, Any], ...] = ()
    hide: tuple[str, ...] = ()
    duplicate: tuple[str, ...] = ()


def _mystery_count(name: str, visits: int, synonyms: list[str]) -> dict[str, Any]:
    """A governed count of the weekend readers over ``visits``, said ``synonyms``."""
    return {
        "name": name,
        "dataset": "members",
        "measure": {"agg": "COUNT_DISTINCT", "field": "members.member"},
        "filters": [{"segment": "weekendReaders", "values": {"minVisits": visits}}],
        "aiContext": {"synonyms": synonyms},
    }


def _fans(name: str, synonyms: list[str], default: str, *, triggers: list[str] | None = None) -> dict[str, Any]:
    """A fixed-condition segment (no value), said ``synonyms`` and optionally ``triggers``."""
    doc = _fixed(name, f"min{name}", f"{name}Score", default, synonyms)
    if triggers:
        doc["matching"]["triggers"] = triggers
    return doc


def _genre_favourites(level: float) -> dict[str, Any]:
    """A second value segment of the genre class, whose "love" is at ``level``."""
    doc = _affinity("genreFavourites", "genre", "Genre", "genreFavourite")
    doc["presets"] = {**doc["presets"], "love": {"minScore": level}}
    return doc


_MYSTERY_COUNT = ["mystery reader count"]
_FANS = ["mystery fans"]

VARIANTS: dict[str, Variant] = {
    "": Variant(),
    # Three governed counts say "mystery reader count": a genre word the question would otherwise bind as a value.
    "three-metrics-one-synonym": Variant(
        metrics=(
            _mystery_count("core_reader_count", 8, _MYSTERY_COUNT),
            _mystery_count("wide_reader_count", 8, _MYSTERY_COUNT),
            _mystery_count("strict_reader_count", 12, _MYSTERY_COUNT),
        )
    ),
    # Two fixed-condition segments (defaults 0.5 and 0.9) say "mystery fans".
    "two-segments-one-synonym": Variant(
        docs=(("segment", _fans("looseFans", _FANS, "0.5")), ("segment", _fans("tightFans", _FANS, "0.9")))
    ),
    # The same, and the caller can read only one of them.
    "two-segments-one-hidden": Variant(
        docs=(("segment", _fans("looseFans", _FANS, "0.5")), ("segment", _fans("tightFans", _FANS, "0.9"))),
        hide=("tightFans",),
    ),
    # Three metrics say one term and the caller reads one of them.
    "three-metrics-two-hidden": Variant(
        metrics=(
            _mystery_count("core_reader_count", 8, _MYSTERY_COUNT),
            _mystery_count("wide_reader_count", 8, _MYSTERY_COUNT),
            _mystery_count("strict_reader_count", 12, _MYSTERY_COUNT),
        ),
        hide=("wide_reader_count", "strict_reader_count"),
    ),
    # A metric's synonym is a segment's synonym.
    "metric-synonym-is-segment-synonym": Variant(
        metrics=(
            {
                "name": "overdue_loan_total",
                "dataset": "members",
                "measure": {"agg": "SUM", "field": "members.loans"},
                "aiContext": {"synonyms": ["night owls"]},
            },
        )
    ),
    # A metric is named like a segment ("weekend readers"), or like one of its synonyms ("weekenders").
    "metric-named-like-segment": Variant(
        metrics=(
            {"name": "weekend_readers", "dataset": "members", "measure": {"agg": "MAX", "field": "members.loans"}},
        )
    ),
    "metric-named-like-segment-synonym": Variant(
        metrics=({"name": "weekenders", "dataset": "members", "measure": {"agg": "MAX", "field": "members.loans"}},)
    ),
    # A metric says what another metric is named ("average visits").
    "metric-synonym-is-metric-name": Variant(
        metrics=(
            {
                "name": "visit_mean",
                "dataset": "members",
                "measure": {"agg": "AVG", "field": "members.visits"},
                "aiContext": {"synonyms": ["average visits"]},
            },
        )
    ),
    # A segment and a metric say "mystery fans".
    "segment-and-metric-one-synonym": Variant(
        docs=(("segment", _fans("looseFans", _FANS, "0.5")),),
        metrics=(_mystery_count("mystery_fan_total", 8, _FANS),),
    ),
    # Two fixed-condition segments share a trigger.
    "two-segments-one-trigger": Variant(
        docs=(
            ("segment", _fans("bookBorrowers", ["book borrowers"], "5", triggers=["borrow often"])),
            ("segment", _fans("mediaBorrowers", ["media borrowers"], "5", triggers=["borrow often"])),
        )
    ),
    # Two value segments of the genre class share "love" at different levels.
    "same-class-one-preset": Variant(docs=(("segment", _genre_favourites(0.9)),)),
    # Two value segments of the topic class share the trigger "follow" (the hobby segment says it too).
    "same-class-one-trigger": Variant(
        docs=(("segment", _affinity("topicFavourites", "topic", "Topic", "topicFavourite", triggers=("follow",))),)
    ),
    # Two segments share "mystery fans"; a third is named by a longer phrase that holds it.
    "shared-term-inside-a-longer-name": Variant(
        docs=(
            ("segment", _fans("looseFans", _FANS, "0.5")),
            ("segment", _fans("tightFans", _FANS, "0.9")),
            ("segment", _fans("mysteryFansClub", ["mystery fans club"], "0.7")),
        )
    ),
    # Two segments share "mystery fans"; one also has a synonym of its own.
    "shared-term-and-an-own-synonym": Variant(
        docs=(
            ("segment", _fans("looseFans", [*_FANS, "whodunit fans"], "0.5")),
            ("segment", _fans("tightFans", _FANS, "0.9")),
        )
    ),
    # Two segments share "mystery fans"; one also says "strict" (a word that stands against the term in one mention).
    "shared-term-and-an-own-modifier": Variant(
        docs=(
            ("segment", _fans("looseFans", _FANS, "0.5")),
            ("segment", _fans("tightFans", [*_FANS, "strict mystery fans"], "0.9")),
        )
    ),
    # Two segments share "late loans"; "later" and "late" are other words ("later loans" is not the term).
    "shared-term-and-a-near-word": Variant(
        docs=(
            ("segment", _fans("lateBorrowers", ["late loans"], "0.5")),
            ("segment", _fans("lateReturners", ["late loans"], "0.9")),
        )
    ),
    # The catalog lists one metric twice.
    "one-metric-listed-twice": Variant(
        metrics=(_mystery_count("core_reader_count", 8, _MYSTERY_COUNT),), duplicate=("core_reader_count",)
    ),
    "one-segment-listed-twice": Variant(
        docs=(("segment", _fans("looseFans", _FANS, "0.5")),), duplicate=("looseFans",)
    ),
}


class _Visible:
    """The catalog as one caller reads it: without ``hide``, with ``duplicate`` listed twice (ids differ)."""

    def __init__(self, cat: Catalog, variant: Variant) -> None:
        self._cat, self._variant = cat, variant

    def datasets(self, namespace: str) -> list[Any]:
        return self._cat.datasets(namespace)

    def entities(self, namespace: str) -> list[Any]:
        return self._cat.entities(namespace)

    def relationships(self, namespace: str) -> list[Any]:
        return self._cat.relationships(namespace)

    def _read(self, items: list[Any], id_field: str) -> list[Any]:
        out = [i for i in items if i.name not in self._variant.hide]
        copies = [dataclasses.replace(i, **{id_field: getattr(i, id_field) + "-copy"}) for i in out]
        return [*out, *(c for c in copies if c.name in self._variant.duplicate)]

    def segments(self, namespace: str) -> list[Any]:
        return self._read(self._cat.segments(namespace), "segment_id")

    def metrics(self, namespace: str) -> list[Any]:
        return self._read(self._cat.metrics(namespace), "metric_id")


def catalog(
    *, universe: bool = True, metrics: bool = True, variant: str = "", reverse: bool = False, subscriber: bool = False
) -> Catalog:
    """The governed catalog, registered through the real ``Catalog`` (its validation applies).

    The variant's definitions come after the base catalog's; ``reverse`` registers them in the opposite order.
    """
    extra = VARIANTS[variant]
    # A variant stands for a catalog an earlier build stored, its colliding definitions and all: today's save-time
    # check would refuse it, and the matcher must still decline the question that uses the shared term.
    cat = Catalog(refuse_ambiguous_terms=not variant)
    cat.register_source(NS, source_from_record({"sourceId": SOURCE_ID, "sourceSubType": "RDF_SPARQL"}))
    docs = [*documents(universe=universe, subscriber=subscriber), *(reversed(extra.docs) if reverse else extra.docs)]
    for kind, doc in docs:
        if kind == "entity":
            cat.create_entity(NS, doc, entity_id=doc["name"])
        else:
            getattr(cat, f"create_{kind}")(NS, doc)
    if metrics:
        ids = {s.name: s.segment_id for s in cat.segments(NS)}
        for metric in (*METRICS, *(reversed(extra.metrics) if reverse else extra.metrics)):
            filters = [{**f, "segment": ids[f["segment"]]} for f in metric.get("filters", [])]
            cat.create_metric(NS, {**metric, "filters": filters}, "tester")
    return cat


def views(
    *,
    universe: bool = True,
    metrics: bool = True,
    reverse: bool = False,
    variant: str = "",
    subscriber: bool = False,
    values: EntityValues | None = None,
) -> tuple[MatcherView, ...]:
    """One matcher view per entity; ``reverse`` registers segments, metrics and entities in the opposite order.

    ``subscriber`` adds the second member-like entity (see the module docstring); ``values`` replaces the values read
    from the source (``values_read``).

    The matcher is order-sensitive and the view sorts definitions by name, so the reversed order is the opposite of
    the one a catalog is read in: the same catalog, the other end first.
    """
    cat = catalog(universe=universe, metrics=metrics, variant=variant, reverse=reverse, subscriber=subscriber)
    visible = _Visible(cat, VARIANTS[variant])
    out = []
    for entity in sorted(cat.entities(NS), key=lambda e: e.name):
        view = matcher_view(visible, NS, entity.name, values if values is not None else values_read())
        assert view is not None, entity.name
        out.append(dataclasses.replace(view, definitions=tuple(reversed(view.definitions))) if reverse else view)
    return tuple(reversed(out) if reverse else out)
