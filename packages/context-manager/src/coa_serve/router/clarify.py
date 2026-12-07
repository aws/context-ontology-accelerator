# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The clarification contract: asking a follow-up, reading the reply, and the opt-out.

When the intent classifier finds a question ambiguous, the response carries a
``clarification`` (a question and two to five options, each the original question
reworded to one meaning) and the same text as prose in ``synthesizedAnswer``, so a
client that ignores the field still shows a readable follow-up.

The client replies with the chosen option's ``query`` and
``answersClarification: {id}``, or with the original question and
``{id, text}`` when the user typed their own answer. A reply is never clarified
again, and neither is a request with ``allowClarification: false``: such a
question is answered on its most likely meaning (the first option, which the
classifier is told to list first), and the answer says which meaning it used.
A typed answer always changes the question the tiers get: the classifier
rewords the question to the meaning the answer gives (``resolved_query``),
whether or not it still finds the question ambiguous; when it returns none,
the answer is appended to the question instead.

Serve keeps no state: the id only lets the client match a reply to its question,
and it is not checked against anything.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from coa_common.constants import MAX_QUERY_CODEPOINTS

from ..models import ClarificationModel, ClarificationOptionModel, ConfidenceScore, QueryResult, TraceStep
from .types import Clarification, ClarificationOption, QueryIntent

# Markdown that can link, embed or format, escaped in the prose so a label renders as written.
_MARKDOWN_ACTIVE = re.compile(r"([\\`*_\[\]()!<>#|~])")
# GFM autolink literals (``https://``, ``www.``, ``name@host``) contain no character
# above and ignore backslash escapes, so a zero-width space inside each start breaks
# the literal. Invisible when rendered; a copied label carries it.
_AUTOLINK = re.compile(r"(?i)(?<=[a-z])(?=://)|(?<=\bwww)(?=\.)|(?=@)")
_ZERO_WIDTH_SPACE = "\u200b"
# A typed answer shown in the "answered as" note is cut to this many characters.
_MAX_NOTE_LABEL = 200

# Fixed text in the answer, by the answer language's primary subtag; English when unknown.
_NOTES: dict[str, dict[str, str]] = {
    "en": {"answered_as": "Answered as: {label}"},
    "ja": {"answered_as": "「{label}」として回答しました"},
}


@dataclass(frozen=True)
class ClarificationReply:
    """``answersClarification``: the clarification being answered, and the user's own text if they typed one."""

    id: str
    text: str | None = None


@dataclass(frozen=True)
class ClarifyPolicy:
    """Whether this request may be answered with a clarification, read from its options."""

    reply: ClarificationReply | None = None
    allowed: bool = True

    @property
    def no_clarify(self) -> bool:
        """A reply, or a caller that opted out, is answered on the most likely meaning instead."""
        return self.reply is not None or not self.allowed

    @property
    def is_reply(self) -> bool:
        """The request answers an earlier clarification (the classifier's ``answering_clarification``).

        Not the same as :attr:`no_clarify`: an opted-out first question is not a reply.
        """
        return self.reply is not None

    @property
    def reply_text(self) -> str | None:
        """The user's own answer, passed to the classifier next to the question."""
        return self.reply.text if self.reply is not None else None


def clarify_policy(options: Mapping[str, Any]) -> ClarifyPolicy:
    """Read ``allowClarification`` and ``answersClarification`` from request options.

    The options are already validated by ``InvokeRequest`` (types and lengths), so
    this only reads them. An absent ``allowClarification`` means ``true``.
    """
    answer = options.get("answersClarification")
    reply = ClarificationReply(id=answer["id"], text=answer.get("text")) if isinstance(answer, Mapping) else None
    return ClarifyPolicy(reply=reply, allowed=options.get("allowClarification") is not False)


def new_clarification_id() -> str:
    """An opaque id for one clarification; the client echoes it back in its reply."""
    return f"clr_{secrets.token_urlsafe(9)}"


def clarification_prose(clarification: Clarification) -> str:
    """The follow-up as plain text: the question, then the options numbered by their ids.

    The question and each label are put on one line, so a newline in them cannot
    start a heading (``===`` / ``---`` under a line) or split an option in two.
    """
    lines = [_escape(clarification.question), ""]
    lines.extend(f"{option.id}. {_escape(option.label)}" for option in clarification.options)
    return "\n".join(lines)


def clarification_result(
    clarification: Clarification,
    *,
    trace: list[TraceStep] | None = None,
    clarification_id: str | None = None,
) -> QueryResult:
    """The response for a question that needs a follow-up: the ``clarification`` field and its prose.

    No tier answered, so ``tier`` is 0 and the confidence is 0. The clarification
    must have two to five options, as ``parse_verdict`` guarantees; otherwise this
    raises ``ValueError`` (pydantic's ``ValidationError``). Pass ``clarification_id``
    to log the id before the response is built.
    """
    model = ClarificationModel(
        clarification_id=clarification_id or new_clarification_id(),
        question=clarification.question,
        options=[ClarificationOptionModel(id=o.id, label=o.label, query=o.query) for o in clarification.options],
    )
    return QueryResult(
        tier=0,
        confidence=ConfidenceScore(score=0.0, rationale="The question has more than one meaning."),
        synthesized_answer=clarification_prose(clarification),
        trace=trace or [],
        clarification=model,
    )


def most_likely_meaning(intent: QueryIntent, policy: ClarifyPolicy, query: str) -> ClarificationOption | None:
    """The meaning to answer instead of ``query``, or ``None`` to route ``query`` as it is.

    A typed follow-up answer always gives a meaning, ambiguous or not, so the
    user's answer reaches the tiers: the classifier's ``resolved_query`` when it
    returned one, else the question with the answer appended. Its label is that
    query (cut for the note), so the note shows how the answer was read.

    Otherwise, when the question is ambiguous but may not be clarified (a chosen
    option, or ``allowClarification: false``), the meaning is the first option,
    which the classifier lists first. ``None`` when the request may be clarified,
    the question is not ambiguous, or there are no options to choose from.
    """
    if policy.reply_text:
        resolved = intent.resolved_query or _with_answer(query, policy.reply_text)
        label = resolved if len(resolved) <= _MAX_NOTE_LABEL else resolved[: _MAX_NOTE_LABEL - 1] + "…"
        return ClarificationOption(id="reply", label=label, query=resolved)
    if not policy.no_clarify or not intent.flags.ambiguous or intent.clarification is None:
        return None
    return intent.clarification.options[0] if intent.clarification.options else None


def follow_up_meaning(intent: QueryIntent, query: str) -> ClarificationOption | None:
    """The stand-alone question for a follow-up the classifier rewrote, or ``None``.

    Used only when the request carries conversation history. The answer then says
    how the follow-up was read, as for a clarification reply.
    """
    resolved = (intent.resolved_query or "").strip()
    if not resolved or " ".join(resolved.split()) == " ".join(query.split()):
        return None
    label = resolved if len(resolved) <= _MAX_NOTE_LABEL else resolved[: _MAX_NOTE_LABEL - 1] + "…"
    return ClarificationOption(id="follow_up", label=label, query=resolved)


def _with_answer(query: str, answer: str) -> str:
    """``query (answer)`` within the query limit; the question is cut, never the user's answer."""
    suffix = f" ({' '.join(answer.split())})"
    if len(suffix) >= MAX_QUERY_CODEPOINTS:
        return suffix.strip()[:MAX_QUERY_CODEPOINTS]
    return query[: MAX_QUERY_CODEPOINTS - len(suffix)] + suffix


def interpretation_note(option: ClarificationOption, language: str | None = None) -> str:
    """The line that tells the user which meaning the answer used, in the answer language."""
    # BCP 47 uses "-"; POSIX locales such as "ja_JP" use "_".
    primary = re.split(r"[-_]", (language or "en").strip(), maxsplit=1)[0].casefold()
    template = _NOTES.get(primary, _NOTES["en"])["answered_as"]
    return template.format(label=_escape(option.label))


def _escape(text: str) -> str:
    """Classifier text for a CommonMark/GFM renderer, so it forms no Markdown structure.

    The text is put on one line (no setext heading, no split list item),
    Markdown-active characters (including ``<`` and ``>``, which would otherwise
    open inline HTML) are backslash-escaped, and a zero-width space goes inside
    each GFM autolink start (``https://``, ``www.``, ``@``), so it forms no link,
    image, HTML tag, heading or citation tag. Character entities such as
    ``&amp;`` still decode to their character. This is for Markdown only: it is
    not HTML entity encoding, and a plain-text client shows the backslashes.
    """
    escaped = _MARKDOWN_ACTIVE.sub(r"\\\1", " ".join(text.split()))
    return _AUTOLINK.sub(_ZERO_WIDTH_SPACE, escaped)
