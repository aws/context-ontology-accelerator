# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the per-language Tier-1 matcher lexicon (tier1/lexicon)."""

from __future__ import annotations

from dataclasses import fields
from importlib import resources

import pytest
from coa_serve.tier1 import lexicon
from coa_serve.tier1.matcher.spacy import binding, matcher
from coa_serve.tier1.metric_types import MemberSpace, Op


@pytest.mark.unit
class TestLoad:
    def test_every_word_list_is_nonempty(self):
        lex = lexicon.load()
        optional = {"negators"}  # empty when the model marks every negator (English)
        for f in fields(lex):
            assert getattr(lex, f.name) or f.name in optional, f"empty lexicon entry: {f.name}"

    def test_every_data_file_is_read(self):
        # A file dropped into lexicon/en/ but never wired into load() is dead data.
        lex = lexicon.load()
        on_disk = {p.name for p in resources.files(lexicon).joinpath("en").iterdir() if p.is_file()}
        read = {
            "model.txt",
            "tokenization.txt",
            "marker_position.txt",
            "range.tsv",
            "comparisons.tsv",
            "member_examples.txt",
        }
        read |= {f"{f.name}.txt" for f in fields(lex) if isinstance(getattr(lex, f.name), frozenset)}
        read |= {f"{f.name}.txt" for f in fields(lex) if isinstance(getattr(lex, f.name), tuple)}
        read |= {f"{f.name}.tsv" for f in fields(lex) if isinstance(getattr(lex, f.name), dict)}
        assert on_disk <= read

    def test_comments_and_blank_lines_are_ignored(self):
        lex = lexicon.load()
        assert not any(w.startswith("#") or not w for w in lex.exclusion | lex.ranking | lex.member_nouns)

    def test_word_entries_are_lower_case(self):
        lex = lexicon.load()
        assert all(w == w.lower() for w in lex.exclusion | lex.group_by | lex.light_verbs)

    def test_model_and_tags_are_kept_verbatim(self):
        lex = lexicon.load()
        assert lex.spacy_model == "en_core_web_sm"
        # Derived from the loaded parser's labels (ClearNLP for en_core_web_sm), not a file.
        assert lexicon.dep_labels("negation") == {"neg"}
        assert lexicon.dep_labels("relative_clause") == {"relcl"}

    def test_comparisons_and_bounds_parse_to_ops(self):
        lex = lexicon.load()
        assert all(isinstance(op, Op) for op in lex.comparisons.values())
        assert all(isinstance(op, Op) for op in lex.range.bounds.values())

    def test_load_is_cached(self):
        assert lexicon.load() is lexicon.load()

    def test_unknown_language_fails_loudly(self):
        with pytest.raises(FileNotFoundError):
            lexicon.load("xx")


@pytest.mark.unit
class TestActiveLanguage:
    def test_default_is_english(self):
        assert lexicon.active() is lexicon.load("en")

    def test_using_switches_and_restores(self):
        with lexicon.using("en"):
            assert lexicon.active().language == "en"
        assert lexicon.active().language == lexicon.DEFAULT_LANGUAGE

    def test_matcher_and_binding_read_the_active_lexicon(self):
        assert matcher._lex() is lexicon.active()
        assert binding.is_subject("members", MemberSpace(source_table="t", member_key="t.id"))

    def test_available_only_for_folders_with_a_model(self):
        assert lexicon.available("en")
        assert not lexicon.available("xx")
        assert not lexicon.available("")

    @pytest.mark.parametrize(
        "tag,lang", [("en", "en"), ("en-US", "en"), ("ja-JP", "ja"), ("NB", "nb"), (None, "en"), ("", "en")]
    )
    def test_language_for_tag_takes_the_primary_subtag(self, tag, lang):
        assert lexicon.language_for_tag(tag) == lang


@pytest.mark.unit
class TestTokens:
    def test_english_splits_on_whitespace_and_keeps_compounds(self):
        assert lexicon.tokens("How many K-Pop fans, 30+") == ("how", "many", "k-pop", "fans,", "30+")

    def test_lexicon_phrases_split_like_sentences(self):
        lex = lexicon.load()
        assert ("how", "many") in lex.count_phrases
        assert ("at", "least") in lex.range.bounds

    def test_unknown_mode_is_rejected(self):
        with pytest.raises(ValueError, match="tokenization"):
            lexicon._splitter("xx", "characters")


@pytest.mark.unit
class TestSameWordByLemma:
    """Inflection comes from the model's lemmatizer, not per-language suffix rules."""

    @pytest.mark.parametrize(
        "a,b", [("members", "member"), ("categories", "category"), ("aged", "age"), ("boxes", "box"), ("ran", "run")]
    )
    def test_inflections_are_the_same_word(self, a, b):
        assert lexicon.same_word(a, b)

    @pytest.mark.parametrize("a,b", [("member", "number"), ("jazz", "rock"), ("age", "page")])
    def test_different_words_are_not(self, a, b):
        assert not lexicon.same_word(a, b)


@pytest.mark.unit
class TestListedByLemma:
    """A lexicon lists base forms; the matcher matches inflections through the model's lemma."""

    @staticmethod
    def _tok(text: str, pos: str, lemma: str) -> matcher._WTok:
        return matcher._WTok(text=text, pos=pos, is_sup=False, is_neg=False, is_or=False, lemma=lemma)

    def test_surface_form_matches(self):
        assert matcher._listed(self._tok("by", "ADP", "by"), frozenset({"by"}))

    def test_inflected_verb_matches_its_listed_lemma(self):
        assert matcher._listed(self._tok("excluded", "VERB", "exclude"), frozenset({"exclude"}))

    def test_noun_does_not_match_by_lemma(self):
        # "shows" the value must not become the presentation verb "show" and be dropped.
        assert not matcher._listed(self._tok("shows", "NOUN", "show"), frozenset({"show"}))

    def test_unlisted_word_does_not_match(self):
        assert not matcher._listed(self._tok("bought", "VERB", "buy"), frozenset({"have"}))


@pytest.mark.unit
class TestPunctuationInAnyScript:
    @pytest.mark.parametrize(
        "raw,word",
        [
            ("jazz?", "jazz"),
            ("¿cuántos", "cuántos"),
            ("「会員」", "会員"),
            ("会員。", "会員"),
            ("«rock»", "rock"),
            ("k-pop", "k-pop"),
        ],
    )
    def test_strip_punct(self, raw, word):
        assert matcher._strip_punct(raw) == word


@pytest.mark.unit
class TestLanguageSettings:
    def test_english_settings(self):
        lex = lexicon.load()
        assert lex.tokenization == "whitespace"
        assert lex.marker_position == "before"
        assert lex.negators == frozenset()  # "not": Polarity=Neg; "never": the parser's neg label

    def test_marker_after_language_declines_scoped_markers(self, monkeypatch):
        # A postpositional language must hand scoped markers to Tier 2, never scope them forward.
        import dataclasses

        after = dataclasses.replace(lexicon.load(), marker_position="after")
        monkeypatch.setattr(lexicon, "active", lambda: after)
        tok = matcher._WTok(text="excluding", pos="VERB", is_sup=False, is_neg=False, is_or=False)
        decline = matcher._unsupported_marker_order([tok], ["excluding"], [matcher.Role.EXCLUDE])
        assert isinstance(decline, matcher.MatchDecline)

    def test_marker_before_language_is_unaffected(self):
        tok = matcher._WTok(text="excluding", pos="VERB", is_sup=False, is_neg=False, is_or=False)
        assert matcher._unsupported_marker_order([tok], ["excluding"], [matcher.Role.EXCLUDE]) is None

    def test_lexicon_matcher_is_off_for_whitespace_languages(self):
        assert matcher._lexicon_matcher() is None
