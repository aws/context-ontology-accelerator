# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The tools the Ontology designer agent reads the draft with and proposes change sets through.

Each tool reads the draft's current revision when it is called, and
returns its result as JSON wrapped by :func:`wrap`: the draft's labels and descriptions, document text
and instance values are written by other people, and the system prompt tells the model they are data.
A bad input or a refused request comes back as ``{"error": ...}``, so the model can correct itself.
Any other failure is logged and comes back as a fixed error, so no raw AWS error text reaches the
chat or the model. ``last_summary`` is a one-line account of the latest call, for the chat's step events.

What holds text other people wrote passes through the turn's content filter first (:func:`screen`): the
results of the reading tools (``get_overview``, ``find_terms``, ``get_term``, ``run_checks`` and
``run_query``) and of ``propose_changes``, whose summary lines and warnings name terms by their labels, and
the error of any tool, since a refusal can name terms by their labels too. What it blocks is withheld, and
the model gets :data:`WITHHELD` instead; a result too large to screen is withheld too, and the model is told to
ask for less (:data:`TOO_LARGE`).

The tools never change the draft: ``propose_changes`` stores a pending change set for the steward.
``run_query`` reads, ``check_question`` stores a competency question's verdict, and ``suggest_questions``
shows the steward competency questions to add, saving none.
"""

from __future__ import annotations

import json
import logging
import os
import time
import unicodedata
from collections.abc import Callable
from typing import Any

import boto3
from botocore.exceptions import ClientError
from coa_common.config import resolve_region
from coa_common.guardrail_metrics import DECISION_ERROR, emit_guardrail_decision
from coa_common.guardrail_screener import GuardrailScreener
from pydantic import ValidationError

from coa_ontology import governed_visibility
from coa_ontology.catalog.ingest import schema_subjects
from coa_ontology.studio import changes, changesets, checks, graph_view, iris, queries, questions
from coa_ontology.studio import draft as store
from coa_ontology.studio.iris import check_iri
from coa_ontology.studio.ops import (
    CLASS,
    DATATYPE_PROPERTY,
    KIND_WORDS,
    MAX_COMMENT,
    OBJECT_PROPERTY,
    kind_of,
    label_of,
    mentioned,
    named_parents,
)
from coa_ontology.studio.query_safety import QueryRefused, tenant_labels

_log = logging.getLogger("studio.agent_tools")
TOOL_FAILED = "The tool failed on the server; try again later."
MAX_TOP_CLASSES = 50
# get_overview lists the newest pending change sets and counts them all: a list of up to changesets.MAX_RECENT
# would make the overview too large to screen.
MAX_OVERVIEW_CHANGE_SETS = 10
MAX_TERM_PROPERTIES = 100
MAX_TERM_MAPPINGS = 20
# get_term lists at most MAX_TERM_REFS of a term's labels, parents, children, matches, domains and ranges, and
# cuts its description to what a designer op may write: listed whole, the children of a class with hundreds of
# subclasses made a result too large to screen, which no narrower call could get.
MAX_TERM_REFS = 50
MAX_TERM_COMMENT = MAX_COMMENT
_TERM_REFS = ("labels", "altLabels", "parents", "children", "matches", "domain", "range")
RECENT_HISTORY = 5
MAX_SUMMARY = 300
MAX_TOOL_ROWS = 20
MAX_TOOL_FINDINGS = 50
# What run_checks tells the model of a turn that hides the governed metrics, for which it lists none of them. It
# states a fact and asks nothing: the result goes through the content filter, whose prompt-attack filter can block
# instruction-like text.
HIDDEN_METRICS_NOTE = "Some governed metrics would break; the user may not see which or how many."
MAX_EXPLANATION = 1000
# suggest_questions takes at most this many questions, once a turn.
MAX_SUGGESTIONS = 5
TERM_KINDS = (CLASS, OBJECT_PROPERTY, DATATYPE_PROPERTY)
# The content filter reads a text in windows of SCREEN_WINDOW characters, neighbours sharing SCREEN_OVERLAP,
# as KG build screens documents: a span up to SCREEN_OVERLAP long lies whole in one window.
SCREEN_WINDOW = 10_000
SCREEN_OVERLAP = 1_000
# Each window is one ApplyGuardrail call and one PutMetricData call on the turn's thread, so a text of more
# windows (more than 91,000 characters) is withheld without being screened.
MAX_SCREEN_WINDOWS = 10
WITHHELD = "The content filter withheld this result. Go on without it, and tell the user that a result was withheld."
WITHHELD_SUMMARY = "withheld by the content filter"
# What the model gets of a result too large to screen, which, unlike a blocked one, a narrower call can get.
TOO_LARGE = (
    "This result is too large for the content filter to screen ({size:,} characters), so it is withheld. "
    "Ask for less, such as fewer rows or columns, or a narrower query."
)
TOO_LARGE_SUMMARY = "withheld: too large to screen"
# The tools name a term's kind as the console does (``ops.KIND_WORDS``), and take that word or the kind itself.
_KINDS = {**{k: k for k in TERM_KINDS}, **{word: k for k, word in KIND_WORDS.items()}}
_KIND_ERROR = f"kind must be one of {', '.join(KIND_WORDS[k] for k in TERM_KINDS)}"


# The tools count attributes and relationships under the console's words; the API keeps the kinds.
_COUNT_WORDS = {"objectProperties": "relationships", "datatypeProperties": "attributes"}


def _counted(counts: dict[str, Any] | None) -> dict[str, Any] | None:
    """``counts`` keyed by the console's words (``_COUNT_WORDS``)."""
    return None if counts is None else {_COUNT_WORDS.get(k, k): v for k, v in counts.items()}


def _worded(term: dict[str, Any]) -> dict[str, Any]:
    """``term`` with its ``kind`` in the console's word."""
    return {**term, "kind": KIND_WORDS[term["kind"]]}


def wrap(payload: Any) -> str:
    r"""``payload`` as JSON between ``<data>`` and ``</data>``.

    Every ``<`` in the JSON (only ever inside a string) is written as ``<``, so no text in the
    payload can close the wrapper or open another one.
    """
    text = json.dumps(payload, ensure_ascii=False, default=str).replace("<", "\\u003c")
    return f"<data>\n{text}\n</data>"


def passes_all(text: str) -> bool:
    """The screen of a deployment without a content filter: every text passes."""
    return True


def screening_windows(length: int) -> list[tuple[int, int]]:
    """The ``(start, end)`` slices a text of ``length`` characters is screened in; the last ends at ``length``."""
    starts = range(0, max(1, length - SCREEN_OVERLAP), SCREEN_WINDOW - SCREEN_OVERLAP)
    return [(start, min(start + SCREEN_WINDOW, length)) for start in starts]


def too_large_to_screen(text: str) -> bool:
    """Whether ``text`` needs more than ``MAX_SCREEN_WINDOWS`` windows: :func:`screen` withholds it unscreened."""
    return len(screening_windows(len(text))) > MAX_SCREEN_WINDOWS


def screen(component: str) -> Callable[[str], bool]:
    """Whether a text passes the deployment's retrieval guardrail; its decisions count as ``component``.

    The guardrail is ``RETRIEVAL_GUARDRAIL_ID`` at ``RETRIEVAL_GUARDRAIL_VERSION`` (``DRAFT`` when unset),
    called in ``BEDROCK_REGION`` (else ``LLM_REGION``), where the task's grant on it is. Without the id,
    as in a deployment without Bedrock, every text passes and nothing is called. A text fails at the first
    window the guardrail blocks, and a text too large to screen fails without a call. When the guardrail
    cannot be called, the text passes, as serve's chunk screener and KG build do: a warning is logged, and
    the failure counts as a :data:`DECISION_ERROR` decision.
    """
    guardrail_id = os.getenv("RETRIEVAL_GUARDRAIL_ID", "")
    if not guardrail_id:
        return passes_all
    region = os.getenv("BEDROCK_REGION") or os.getenv("LLM_REGION") or resolve_region()
    screener = GuardrailScreener(
        guardrail_id=guardrail_id,
        guardrail_version=os.getenv("RETRIEVAL_GUARDRAIL_VERSION") or "DRAFT",
        region=region,
        component=component,
        metrics_transport="put",
        # A session of its own, as each console query gets: turns run on threads of their own.
        session_factory=boto3.Session,
    )

    def passes(text: str) -> bool:
        if too_large_to_screen(text):
            # The size only: the log never holds the text.
            _log.warning(
                "studio: the %s content filter withheld a text of %d characters without screening it: "
                "it needs more than %d windows",
                component,
                len(text),
                MAX_SCREEN_WINDOWS,
            )
            return False
        for start, end in screening_windows(len(text)):
            began = time.monotonic()
            try:
                passed = screener.screen_texts([text[start:end]])[0].passed
            except Exception as e:  # GuardrailScreenerError once its retries are spent, or any other failure
                cause = e.__cause__ or e
                code = type(cause).__name__
                if isinstance(cause, ClientError):
                    code = cause.response.get("Error", {}).get("Code") or code
                # The error code only: the log never holds the text.
                _log.warning(
                    "studio: the %s content filter failed (%s); the text goes to the model unscreened", component, code
                )
                emit_guardrail_decision(
                    component=component,
                    blocked=False,
                    latency_ms=(time.monotonic() - began) * 1000,
                    decision=DECISION_ERROR,
                    transport="put",
                    region=region,
                )
                return True
            if not passed:
                return False
        return True

    return passes


def _plural(n: int, word: str) -> str:
    return f"{n} {word}" if n == 1 else f"{n} {word}s"


def _error(e: Exception) -> dict[str, Any]:
    """The error result for an expected failure; a malformed op names its index, as the route does."""
    if isinstance(e, ValidationError):
        first = e.errors(include_url=False, include_context=False, include_input=False)[0]
        loc = first["loc"]
        payload: dict[str, Any] = {"error": f"{'.'.join(str(p) for p in loc)}: {first['msg']}"}
        if loc and isinstance(loc[0], int):
            payload["opIndex"] = loc[0]
        return payload
    if isinstance(e, store.StudioError):
        return {"error": e.message, **{k: v for k, v in e.extra.items() if k == "opIndex"}}
    if isinstance(e, KeyError):
        return {"error": f"{e.args[0]} is not a class or property of the draft"}
    return {"error": str(e)}


def _withheld(payload: dict[str, Any], size: int | None = None) -> dict[str, Any]:
    """What the model gets of a result it may not read, and an op's index.

    :data:`WITHHELD` when the content filter blocked it, :data:`TOO_LARGE` when it was ``size`` characters, too
    large to screen.
    """
    error = WITHHELD if size is None else TOO_LARGE.format(size=size)
    return {"error": error, **{k: v for k, v in payload.items() if k == "opIndex"}}


def question_key(text: str) -> str:
    """A competency question's text as repeats compare: width (NFKC), case, spacing and a closing ``?`` aside."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split()).rstrip("? ")


def _suggestion(index: int, item: Any) -> dict[str, str]:
    """One suggested question as ``{text, expectation?}``, within a saved question's limits; ValueError otherwise."""
    if not isinstance(item, dict) or not isinstance(item.get("text"), str):
        raise ValueError(f'Question {index + 1} is not of the form {{"text": ..., "expectation"?: ...}}.')
    expectation = item.get("expectation")
    if expectation is not None and not isinstance(expectation, str):
        raise ValueError(f"Question {index + 1}: its expectation is not text.")
    try:
        text, expectation = questions._clean(item["text"], expectation)
    except questions.InvalidQuestion as e:
        raise ValueError(f"Question {index + 1}: {e.message}") from None
    return {"text": text} if expectation is None else {"text": text, "expectation": expectation}


def _withheld_change_set(payload: dict[str, Any], size: int | None = None) -> dict[str, Any]:
    """A stored change set's result the model may not read: :data:`WITHHELD` replaces its lines, and its warnings go.

    They name the terms the ops touch by their labels. Its id, status, counts and note stay, so the model
    knows that the change set is stored and does not take the result for a refusal to fix and propose again.
    A result too large to screen gets :data:`WITHHELD` too, not :data:`TOO_LARGE`: asked for less, the model
    would propose the stored change set again.
    """
    return {**{k: payload[k] for k in ("changeSetId", "status", "diffCounts", "note")}, "summary": WITHHELD}


class TurnTools:
    """The tools of one agent turn on one proposal's draft."""

    def __init__(
        self,
        namespace: str,
        proposal_id: str,
        *,
        turn_id: str,
        author: str,
        on_change_set: Callable[[dict[str, Any]], None],
        on_query: Callable[[dict[str, Any]], None] = lambda q: None,
        on_suggestions: Callable[[list[dict[str, str]]], None] = lambda s: None,
        question: dict[str, Any] | None = None,
        screen: Callable[[str], bool] = passes_all,
    ) -> None:
        """Tools for ``turn_id``; ``on_change_set`` gets each change set it stores, ``on_query`` each query it runs.

        ``on_suggestions`` gets the competency questions ``suggest_questions`` shows the steward. ``screen`` tells
        whether a result that holds text other people wrote, as JSON, may reach the model (:func:`screen`).
        """
        self.namespace = namespace
        self.proposal_id = proposal_id
        self.turn_id = turn_id
        self.author = author
        self.on_change_set = on_change_set
        self.on_query = on_query
        self.on_suggestions = on_suggestions
        # The question a question-check turn is about, as the turn saw it.
        self.question = question
        self.screen = screen
        # The verdict check_question stored: a question-check turn must end with one.
        self.checked_status: str | None = None
        # The question that verdict is on and when it was stored, and the change sets this turn proposed: a
        # not_expressible verdict keeps the latest one as the change set it suggests, in whichever order they come.
        self.checked_question: tuple[str, str] | None = None
        self.proposed_ids: list[str] = []
        # The questions suggest_questions showed: a suggestion turn must end with some, unless the namespace is full.
        self.suggested: list[dict[str, str]] = []
        self.full = False
        self.last_summary = ""
        # Whether the content filter withheld the latest call's result.
        self.last_withheld = False

    @property
    def checked(self) -> bool:
        """Whether check_question stored a verdict in this turn."""
        return self.checked_status is not None

    def _current(self) -> tuple[store.StudioState, store.Revision]:
        state = store.require_state(store.get_proposal(self.namespace, self.proposal_id), editable=False)
        return state, store.load_revision(self.namespace, self.proposal_id, state.revision)

    def _link_change_set(self, change_set_id: str) -> None:
        """Keep ``change_set_id`` on the question this turn found not expressible, as the change set it suggests."""
        if self.checked_question is None:
            return
        question_id, checked_at = self.checked_question
        try:
            questions.link_change_set(
                self.namespace,
                question_id,
                proposal_id=self.proposal_id,
                checked_at=checked_at,
                change_set_id=change_set_id,
            )
        except ClientError:
            # The change set is stored and in the chat; only the question's way to it is missing.
            _log.warning(
                "studio[%s/%s]: change set %s was not linked to question %s",
                self.namespace,
                self.proposal_id,
                change_set_id,
                question_id,
                exc_info=True,
            )

    def _run(
        self,
        call: Callable[[], tuple[str, Any]],
        *,
        screened: bool = False,
        withheld: Callable[[dict[str, Any], int | None], dict[str, Any]] = _withheld,
    ) -> str:
        """Run one tool call; return its result for the model and set ``last_summary``.

        A ``screened`` result (one that holds labels, descriptions or document text) goes through ``screen``
        first, and so does the error of every expected failure, since a refusal can name terms by their
        labels. What the screen blocks reaches the model as ``withheld(payload, None)``, an error as
        ``_withheld``, and a text too large to screen as ``withheld(payload, size)``.
        """
        self.last_withheld = False
        try:
            summary, payload = call()
        except (store.StudioError, ValueError, KeyError) as e:  # ValidationError and IriError are ValueErrors
            payload, screened, withheld = _error(e), True, _withheld
            summary = f"error: {payload['error']}"
        except Exception:
            # Its text may be an AWS error's, which neither the chat nor the model should see.
            _log.exception("studio[%s/%s]: an agent tool failed", self.namespace, self.proposal_id)
            payload, screened = {"error": TOOL_FAILED}, False  # the app's own text
            summary = f"error: {TOOL_FAILED}"
        if screened:
            text = json.dumps(payload, ensure_ascii=False, default=str)
            if not self.screen(text):
                large = too_large_to_screen(text)
                payload, self.last_withheld = withheld(payload, len(text) if large else None), True
                summary = TOO_LARGE_SUMMARY if large else WITHHELD_SUMMARY
        self.last_summary = summary[:MAX_SUMMARY]
        return wrap(payload)

    def get_overview(self) -> str:
        """Counts, the IRI space, the top-level classes, the newest changes and the newest pending change sets."""

        def run() -> tuple[str, Any]:
            state, rev = self._current()
            g = rev.draft.tbox
            scheme = store.scheme(self.namespace, state)
            own = sorted((c for c in schema_subjects(g)[0] if scheme.in_space(str(c))), key=str)
            top = [
                c
                for c in own
                if not any(scheme.in_space(str(p)) and kind_of(g, p) == CLASS for p in named_parents(g, c))
            ]
            history = changes.history(self.namespace, self.proposal_id, RECENT_HISTORY)["entries"]
            pending = changesets.recent_change_sets(self.namespace, self.proposal_id, changesets.PENDING)
            payload: dict[str, Any] = {
                "revision": state.revision,
                "baseVersion": state.base_version,
                "counts": _counted(state.counts),
                "iriSpace": {
                    "namespace": scheme.namespace_space,
                    "ontology": scheme.ontology_prefix,
                    "style": scheme.style,
                },
                "topClasses": [{"iri": str(c), "label": label_of(g, c)} for c in top[:MAX_TOP_CLASSES]],
                "topClassCount": len(top),
                "recentChanges": [
                    {"revision": e["revision"], "kind": e["kind"], "source": e["source"], "summary": e["summary"]}
                    for e in history
                ],
                "pendingChangeSets": [
                    {"changeSetId": c["changeSetId"], "summary": c["summary"], "rationale": c["rationale"]}
                    for c in pending[-MAX_OVERVIEW_CHANGE_SETS:]
                ],
                "pendingChangeSetCount": len(pending),
            }
            if governed_visibility.hidden():
                # A change's lines and a change set's rationale may come from a turn that showed the governed
                # metrics, which the content filter cannot tell: a turn that hides them learns which there are.
                payload["recentChanges"] = [{k: e[k] for k in ("revision", "kind", "source")} for e in history]
                payload["pendingChangeSets"] = [
                    {"changeSetId": c["changeSetId"]} for c in pending[-MAX_OVERVIEW_CHANGE_SETS:]
                ]
            try:
                payload["lexicalLabels"] = sorted(tenant_labels(queries._tenant(self.namespace)))
            except QueryRefused:
                payload["lexicalLabels"] = []
            classes = int(state.counts.get("classes", 0))
            return f"{classes} classes, {_plural(len(pending), 'pending change set')}", payload

        return self._run(run, screened=True)

    def find_terms(self, query: str, kind: str | None = None, limit: int = 20) -> str:
        """Terms whose label or IRI contains ``query``."""

        def run() -> tuple[str, Any]:
            if kind is not None and kind not in _KINDS:
                raise ValueError(_KIND_ERROR)
            _, rev = self._current()
            wanted = _KINDS[kind] if kind is not None else None
            terms = graph_view.search_terms(rev.draft, query, wanted, min(int(limit), graph_view.MAX_SEARCH))
            return f"{_plural(len(terms), 'term')} for {query!r}", {"terms": [_worded(t) for t in terms]}

        return self._run(run, screened=True)

    def get_term(self, iri: str) -> str:
        """One class or property: labels, description, parents, children, properties and mappings, each capped."""

        def run() -> tuple[str, Any]:
            check_iri(iri, "iri")
            state, rev = self._current()
            term = _worded(graph_view.term_view(rev.draft, store.scheme(self.namespace, state), iri))
            caps = {
                **dict.fromkeys(_TERM_REFS, MAX_TERM_REFS),
                "comment": MAX_TERM_COMMENT,
                "properties": MAX_TERM_PROPERTIES,
                "mappings": MAX_TERM_MAPPINGS,
            }
            caps = {key: cap for key, cap in caps.items() if key in term}
            term["truncated"] = {key: len(term[key]) > cap for key, cap in caps.items()}
            for key, cap in caps.items():
                term[key] = term[key][:cap]
            if "properties" in term:
                term["properties"] = [_worded(p) for p in term["properties"]]
            return f"{term['label']} ({term['kind']})", term

        return self._run(run, screened=True)

    def suggest_iri(self, kind: str, label: str, domain: str | None = None) -> str:
        """The IRI an add op would mint for ``label`` now (a property needs its ``domain``)."""

        def run() -> tuple[str, Any]:
            state, rev = self._current()
            scheme = store.scheme(self.namespace, state)
            text = " ".join(label.split())

            def taken(candidate: str) -> bool:
                return mentioned(rev.draft, candidate)

            term_kind = _KINDS.get(kind)
            if term_kind == CLASS:
                iri = iris.mint_class_iri(scheme, text, taken)
            elif term_kind in (OBJECT_PROPERTY, DATATYPE_PROPERTY):
                if not domain:
                    raise ValueError("A property's IRI is minted from its domain; give the domain class IRI")
                check_iri(domain, "domain")
                rdf_kind = "ObjectProperty" if term_kind == OBJECT_PROPERTY else "DatatypeProperty"
                iri = iris.mint_property_iri(scheme, text, rdf_kind, domain, taken)
            else:
                raise ValueError(_KIND_ERROR)
            return iri, {"iri": iri}

        return self._run(run)

    def propose_changes(self, ops: list[dict[str, Any]], rationale: str) -> str:
        """Dry-run ``ops`` and store them as a pending change set for the steward to review."""

        def run() -> tuple[str, Any]:
            cs = changesets.propose(
                self.namespace, self.proposal_id, ops, rationale, turn_id=self.turn_id, author=self.author
            )
            self.on_change_set(cs)
            self.proposed_ids.append(cs["changeSetId"])
            self._link_change_set(cs["changeSetId"])
            payload = {
                "changeSetId": cs["changeSetId"],
                "status": cs["status"],
                "summary": cs["summary"],
                "warnings": cs["warnings"],
                "diffCounts": _counted(cs["diffCounts"]),
                "note": "Stored for the user to review. It is not applied; the user applies all, some or none of it.",
            }
            return f"proposed a change set of {_plural(len(cs['ops']), 'op')}", payload

        # Its lines and warnings name the terms the ops touch by their labels, which other people may have written.
        return self._run(run, screened=True, withheld=_withheld_change_set)

    def run_checks(self) -> str:
        """The structural findings of the current revision, its comparison with the data and with the Active rules."""

        def run() -> tuple[str, Any]:
            result = checks.checks(self.namespace, self.proposal_id)
            counts = checks.line_counts(result)  # before the lists below are cut
            instant = result["instant"]
            findings = instant["findings"]
            instant["findings"] = findings[:MAX_TOOL_FINDINGS]
            instant["truncated"] = instant["truncated"] or len(findings) > MAX_TOOL_FINDINGS
            for group in result["structured"].values():
                if isinstance(group, dict):
                    group["terms"] = group["terms"][:MAX_TOOL_FINDINGS]  # ``count`` still counts them all
            for group in (result.get("rules") or {}).values():
                if isinstance(group, dict):
                    group["rules"] = group["rules"][:MAX_TOOL_FINDINGS]
            # A data section lists each missing table and column and each breaking metric; ``truncated`` says
            # whether one of its lists was cut.
            for section in result["data"].values():
                lists = [key for key in ("missing", "missingColumns", "breaking") if key in section]
                if lists:
                    section["truncated"] = any(len(section[key]) > MAX_TOOL_FINDINGS for key in lists)
                    for key in lists:
                        section[key] = section[key][:MAX_TOOL_FINDINGS]
                if section.get("hidden"):
                    section["note"] = HIDDEN_METRICS_NOTE
            errors, warnings = _plural(counts["error"], "error"), _plural(counts["warning"], "warning")
            summary = f"{errors}, {warnings}, {counts['info']} info"
            return summary, result

        return self._run(run, screened=True)

    def _query(self, language: str, target: str, query: str) -> dict[str, Any]:
        result = queries.run_query(self.namespace, self.proposal_id, language, target, query)
        self.on_query({"language": language, "target": target, "query": query, "rowCount": result["rowCount"]})
        return result

    def run_query(self, language: str, target: str, query: str) -> str:
        """Run a read-only query: SPARQL on the draft, or Cypher on the lexical graph."""

        def run() -> tuple[str, Any]:
            result = self._query(language, target, query)
            payload = {
                **result,
                "rows": result["rows"][:MAX_TOOL_ROWS],
                "rowsShown": min(len(result["rows"]), MAX_TOOL_ROWS),
            }
            more = "+" if result["truncated"] else ""
            return f"{_plural(result['rowCount'], 'row')}{more}", payload

        return self._run(run, screened=True)

    def check_question(self, question_id: str, status: str, query: str | None, explanation: str) -> str:
        """Record the verdict on a competency question, after running its query on the draft again."""

        def run() -> tuple[str, Any]:
            # The question's text is data written by people; it may not steer the turn to another question.
            if self.question is not None and question_id != self.question.get("questionId"):
                raise ValueError(
                    f"This turn checks question {self.question.get('questionId')} only; give the verdict on it"
                )
            if status not in questions.STATUSES:
                raise ValueError(f"status must be one of {', '.join(questions.STATUSES)}")
            current = questions.get_question(self.namespace, question_id)
            seen = self.question or current
            text = (query or "").strip() or None
            truncated = False
            if status == "not_expressible":
                state, _ = self._current()
                revision, rows, row_count, stored, text = state.revision, [], 0, status, None
            elif text is None:
                raise ValueError(
                    "An answerable or expressible verdict needs the SPARQL query that answers the question"
                )
            else:
                result = self._query("sparql", "draft", text)
                revision, rows, row_count = result["revision"], result["rows"], result["rowCount"]
                # More rows than a query returns: the row count is the cap, and the check says so.
                truncated = bool(result.get("truncated"))
                if result["form"] == "ASK":  # one row either way: the answer is its value
                    row_count = int(rows[0][0]["value"] == "true")
                # The data decides between the two: rows answer the question, none do not yet.
                stored = "answerable" if row_count else "expressible"
            # A change set this turn proposed already is the one the verdict suggests; one it proposes later
            # replaces it (propose_changes).
            suggests = stored == "not_expressible"
            checked = questions.record_check(
                self.namespace,
                question_id,
                proposal_id=self.proposal_id,
                revision=revision,
                status=stored,
                query=text,
                row_count=row_count,
                rows=rows,
                explanation=explanation.strip()[:MAX_EXPLANATION] or None,
                truncated=truncated,
                change_set_id=self.proposed_ids[-1] if suggests and self.proposed_ids else None,
                checked_text=str(seen["text"]),
            )
            self.checked_status = stored
            self.checked_question = (question_id, checked["lastCheck"]["checkedAt"]) if suggests else None
            payload: dict[str, Any] = {"questionId": question_id, "stored": stored, "rowCount": row_count}
            if stored != status:
                rows_seen = "returned rows" if row_count else "returned no rows"
                payload["note"] = f"The query {rows_seen}, so the verdict is stored as {stored}."
            return f"{question_id}: {stored}", payload

        return self._run(run)

    def suggest_questions(self, suggested: list[Any]) -> str:
        """Show the steward competency questions to add, once a turn; it saves none of them.

        A question the namespace already has (by :func:`question_key`), or one given twice, is left out, and so
        is any past the room the namespace has left. A namespace that has no room left sets ``full``. The
        refusals state facts and ask nothing: they go through the content filter, whose prompt-attack filter can
        block instruction-like text.
        """

        def run() -> tuple[str, Any]:
            if self.suggested:
                raise ValueError("The questions of this message were suggested already.")
            if not isinstance(suggested, list) or not 1 <= len(suggested) <= MAX_SUGGESTIONS:
                raise ValueError(f"suggest_questions takes 1 to {MAX_SUGGESTIONS} questions.")
            cleaned = [_suggestion(i, item) for i, item in enumerate(suggested)]
            held = questions.list_questions(self.namespace, limit=questions.MAX_QUESTIONS)["questions"]
            room = questions.MAX_QUESTIONS - len(held)
            if room <= 0:
                self.full = True
                raise ValueError(
                    f"The namespace holds {questions.MAX_QUESTIONS} questions, the most it can, so none can be added."
                )
            seen = {question_key(q["text"]) for q in held}
            kept: list[dict[str, str]] = []
            repeated: list[str] = []
            for item in cleaned:
                key = question_key(item["text"])
                if key in seen:
                    repeated.append(item["text"])
                else:
                    seen.add(key)
                    kept.append(item)
            if not kept:
                raise ValueError("Each of these questions is one the namespace has already.")
            shown = kept[:room]
            # Recorded once the event is written: a failed write leaves the call to be made again.
            self.on_suggestions(shown)
            self.suggested = shown
            payload: dict[str, Any] = {
                "suggested": len(self.suggested),
                "note": "Shown to the user, who adds the ones they want; none is saved until they do.",
            }
            if repeated:
                payload["leftOut"] = {"repeats": repeated}
            if len(kept) > room:
                payload["leftOut"] = {**payload.get("leftOut", {}), "noRoom": len(kept) - room}
            return f"suggested {_plural(len(self.suggested), 'question')}", payload

        return self._run(run)
