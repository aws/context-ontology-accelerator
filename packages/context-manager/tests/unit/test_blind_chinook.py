# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Regression gate: silent failures from the blind Spider 2.0 chinook batch.

An independent agent wrote questions from the chinook schema and values alone; a second
agent graded the matcher's SQL. These four answered a different question than was asked
(see ``tier1-matcher-languages.md``); each must now decline or answer exactly.
"""

from __future__ import annotations

import pytest
from coa_serve.tier1.composer.sql.composer import compose
from coa_serve.tier1.matcher import MatchDecline
from coa_serve.tier1.matcher.spacy.matcher import MetricRegistry, match
from coa_serve.tier1.metric_types import (
    ComposeOk,
    Filter,
    FragmentMetric,
    Join,
    JoinOn,
    MemberSpace,
    MetricParameter,
    Op,
    ParamType,
    Relationship,
    ResolvedCall,
)
from coa_serve.tier1.values import MappingValueResolver

pytestmark = pytest.mark.unit

_INV = Join("invoices", "i", (JoinOn("i.CustomerId", "c.CustomerId"),), Relationship.ONE_TO_MANY)
_ITEM = Join("invoice_items", "ii", (JoinOn("ii.InvoiceId", "i.InvoiceId"),), Relationship.ONE_TO_MANY)
_TRK = Join("tracks", "t", (JoinOn("t.TrackId", "ii.TrackId"),), Relationship.MANY_TO_ONE)
_GEN = Join("genres", "g", (JoinOn("g.GenreId", "t.GenreId"),), Relationship.MANY_TO_ONE)
_ALB = Join("albums", "al", (JoinOn("al.AlbumId", "t.AlbumId"),), Relationship.MANY_TO_ONE)
_ART = Join("artists", "ar", (JoinOn("ar.ArtistId", "al.ArtistId"),), Relationship.MANY_TO_ONE)
_MED = Join("media_types", "mt", (JoinOn("mt.MediaTypeId", "t.MediaTypeId"),), Relationship.MANY_TO_ONE)


def _registry() -> MetricRegistry:
    space = MemberSpace(
        source_table="customers", member_key="c.CustomerId", dimensions={"country": "c.Country"}, subject=("customers",)
    )
    genre = FragmentMetric(
        name="bought_genre",
        joins=(_INV, _ITEM, _TRK, _GEN),
        filters=(Filter("g.Name", Op.EQ, param="genre"),),
        parameters={"genre": MetricParameter("genre", ParamType.ENTITY, entity_class="genre")},
    )
    media = FragmentMetric(
        name="bought_media_type",
        joins=(_INV, _ITEM, _TRK, _MED),
        filters=(Filter("mt.Name", Op.EQ, param="media_type"),),
        parameters={"media_type": MetricParameter("media_type", ParamType.ENTITY, entity_class="media_type")},
    )
    artist = FragmentMetric(
        name="bought_artist",
        joins=(_INV, _ITEM, _TRK, _ALB, _ART),
        filters=(Filter("ar.Name", Op.EQ, param="artist"),),
        parameters={"artist": MetricParameter("artist", ParamType.ENTITY, entity_class="artist")},
    )
    values = {
        **dict.fromkeys(("amy winehouse", "iron maiden"), "artist"),
        "r&b/soul": "genre",
        **dict.fromkeys(("rock", "latin", "jazz", "alternative", "alternative & punk"), "genre"),
        **dict.fromkeys(("aac audio file", "purchased aac audio file", "mpeg audio file"), "media_type"),
        **dict.fromkeys(("brazil", "canada"), "country"),
    }
    reg = MetricRegistry(space, MappingValueResolver(values, {"punk": "alternative & punk"}))
    reg.add(genre, triggers=("bought", "purchased"))
    reg.add(media, triggers=("bought", "purchased"))
    reg.add(artist, triggers=("bought from",))
    return reg


@pytest.mark.parametrize(
    "question,reason",
    [
        # "most" and the genre value sat in front of the fact noun and were skipped as modifiers.
        ("Which customer bought the most Latin tracks?", "most"),
        # "only ever" was dropped as an adverb: exclusivity needs more than one EXISTS.
        ("customers who only ever bought MPEG audio file tracks", "only"),
        # counted customers who bought rock instead of rock tracks.
        ("how many tracks are in the Rock genre", "asks for 'tracks'"),
        # final batch: asks for albums, not customers.
        ("Which albums does Rock have?", "asks for 'albums'"),
        # double negation ("only Iron Maiden") must not collapse to one NOT EXISTS.
        ("Which customers have not bought anything that wasn't from Iron Maiden?", "double negation"),
        # held-out batch: "nothing but" (exclusivity) was dropped as filler.
        ("Customers who bought nothing but Rock", "nothing"),
        # batch 3: "billed in Canada" is the invoice's country, not the customer's.
        ("How many customers were billed in Canada?", "billed"),
        # "R&B/Soul tracks from Amy Winehouse": the SAME track must be both; two independent
        # conditions could be met by different tracks.
        ("customers who bought R&B/Soul tracks from Amy Winehouse", "qualifies the previous fact"),
    ],
)
def test_blind_silent_failure_now_declines(question: str, reason: str) -> None:
    r = match(question, _registry())
    assert isinstance(r, MatchDecline)
    assert reason in r.reason


def test_trigger_word_inside_a_value_does_not_shorten_the_value() -> None:
    # "Purchased AAC audio file" is a media type; "purchased" must not fire as the trigger
    # and leave 'aac audio file' (a DIFFERENT media type) as the value.
    r = match("customers who bought Purchased AAC audio file tracks", _registry())
    if isinstance(r, ResolvedCall):
        assert [c.params for c in r.conditions] == [{"media_type": "purchased aac audio file"}]
    else:
        assert isinstance(r, MatchDecline)


@pytest.mark.parametrize(
    "question,expected",
    [
        ("how many customers bought jazz", "g_0.Name = 'jazz'"),
        ("customers in brazil who bought rock", "'rock'"),
        ("customers who bought MPEG audio file tracks", "mt_0.Name = 'mpeg audio file'"),
        ("customers who live in Canada", "c_k0.Country = 'canada'"),
        ("Which customers are from Brazil?", "c_k0.Country = 'brazil'"),
        ("which customers are not from the Brazil", "NOT EXISTS"),
        ("customers who never bought anything from Iron Maiden", "ar_0.Name = 'iron maiden'"),
    ],
)
def test_plain_questions_still_answer(question: str, expected: str) -> None:
    r = match(question, _registry())
    assert isinstance(r, ResolvedCall), r
    composed = compose(r)
    assert isinstance(composed, ComposeOk)
    assert expected in composed.sql


def test_value_with_a_symbol_resolves_as_one_value() -> None:
    # held-out batch: "Alternative & Punk" lost its "&", and its pieces resolved on their own —
    # "alternative" (another genre) and "punk" (a synonym) — adding a condition nobody asked for.
    r = match("customers who bought Alternative & Punk but not Alternative", _registry())
    assert isinstance(r, ResolvedCall), r
    got = [(c.polarity.value, c.params) for c in r.conditions]
    assert got == [("include", {"genre": "alternative & punk"}), ("exclude", {"genre": "alternative"})]
