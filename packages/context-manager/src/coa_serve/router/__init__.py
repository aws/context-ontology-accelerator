# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Query router: look first, then pick one plan.

Serve used to try Tier 1, 2 and 3 in turn and stop at the first that answered;
that cascade now runs only for a pinned path, a router error, or an orchestrator
without a router. The router gathers what the namespace has for the question,
classifies it, and picks one plan:

    Gather -> Classify -> Decide -> Prune

    Gather    metrics (metric matcher), the concept search ``find_concepts`` and
              the document search ``find_documents``
    Classify  ``IntentClassifier``: one model call reads the question and what was
              gathered
    Decide    ``decide()``: four questions, in order
                ASK     unclear?          -> CLARIFY
                SPLIT   several things?   -> COMPOUND | TASK
                THINK   hard?             -> AGENTIC
                ANSWER  otherwise         -> SINGLE_TIER | NO_SOURCE
    Prune     ``reconcile()``: drop tiers the per-tier preflight skipped; if the
              needed tier is gone, THINK when anything can run, else NO_SOURCE

Nested sub-questions skip ASK and SPLIT.

When the classifier splits a question, each part gets its own searches
(``find_part_matches``) and ``check_relation`` looks for a shared subject; its
evidence goes to ``decide()``, so related parts are never split. A compound plan
runs its parts with ``run_parallel`` and ``join_parts`` writes one answer from
them, with no LLM call. A task plan is planned, run layer by layer and composed
by ``router.task`` (``TaskPlanner``, ``run_task``, ``compose_task``). The
orchestrator's ``resolve()`` calls ``Router.route`` for every unpinned request and
executes the plan it returns.

``router.route`` (``Router``) assembles this whole pipeline behind one call:
``Router.route`` takes a request's query, namespace, profile, options, history,
source composition and trace, and returns a ``RouteOutcome`` — the
``ExecutionPlan``, the searches (with the document hits for reuse), the clarify
policy, the query to run and the ``RouteLog``, plus ``fast_path`` /
``router_error`` flags. The metric matcher sits behind the ``MetricMatcher``
protocol (``MetricResolverMatcher`` over today's ``MetricResolver``), so a richer
matcher can replace it without touching ``route()``.

Around the router
-----------------

Before Gather, ``preflight.SystemPreflight`` rejects an unreadable question or an
unknown namespace, and the per-tier preflight (``Tier1Preflight`` /
``Tier2Preflight`` / ``Tier3Preflight``) returns RUN, SKIP or ABSTAIN per tier
from the source composition and cheap checks; Prune reads those results.
``Tier2Preflight`` wraps ``tier2.skip`` (top classes all unmapped). Tier 3 is
never skipped as a tier; ``Tier3Preflight.vector_search()`` separately switches
off only its vector-search sub-step. After Prune, the orchestrator executes the
``ExecutionPlan``.

Clarification
-------------

``clarify`` owns the contract around an ambiguous question. ``clarify_policy``
reads ``allowClarification`` and ``answersClarification`` from the request. Pass
``policy.no_clarify`` (a reply *or* an opt-out) to
``decide(answering_clarification=...)``, and ``policy.is_reply`` and
``policy.reply_text`` to the classifier's ``answering_clarification`` and
``reply_text``: an opted-out first question is not a reply, and the classifier
must not be told it answers a follow-up. ``clarification_result`` builds the
response. ``most_likely_meaning`` gives the query to route instead of the
question (the meaning a typed follow-up answer gives, or the first meaning of a
question that may not be clarified), and ``interpretation_note`` says which
meaning the answer used.

Who owns what: ``preflight`` owns the deterministic gates; ``mode`` owns the
execution-mode policy (``Mode``, ``ResolutionPlan``, inert today); ``router`` owns
the plan choice. On the routed path the router chooses the plan; the cascade and
its gating (``TierGating``, ``_should_run_tier1/2/3``, ``_resolve_source_gating``)
still run for a pinned path, a router error, or an orchestrator built without a
router.

The source-composition rule still has three copies (``TierGating.from_composition``,
the per-tier preflight and the router's ``_allowed_tiers``), ``mode.ResolutionPlan``
is unused by the routed path, and ``tier2.skip`` stays under the per-tier preflight.
Folding these together is a cross-cutting refactor tracked separately.
"""

from __future__ import annotations

from .clarify import (
    ClarificationReply,
    ClarifyPolicy,
    clarification_prose,
    clarification_result,
    clarify_policy,
    interpretation_note,
    most_likely_meaning,
    new_clarification_id,
)
from .classifier import BedrockIntentClassifier, Grounding, IntentClassifier, build_prompt, parse_verdict
from .concepts import find_concepts
from .decide import decide, reconcile
from .documents import find_documents
from .executor import Leg, LegOutcome, LegStatus, run_parallel
from .join import (
    CitedDocument,
    JoinedAnswer,
    PartResult,
    SqlSource,
    SqlSourceKind,
    StructuredRow,
    SubAnswer,
    join_parts,
    note,
)
from .relation import PartMatches, check_relation, find_part_matches
from .route import (
    MetricMatcher,
    MetricMatchResult,
    MetricResolverMatcher,
    PartLog,
    RouteLog,
    RouteOutcome,
    Router,
)
from .task import (
    TASK_MAX_DEPTH,
    TASK_MAX_SUB_QUESTIONS,
    TASK_TIME_BUDGET_S,
    TASK_TIMEOUT,
    BedrockTaskComposer,
    BedrockTaskPlanner,
    InvalidTaskPlanError,
    SubQuestion,
    TaskAnswer,
    TaskComposer,
    TaskPlan,
    TaskPlanner,
    TaskRun,
    bind,
    compose_task,
    plan_layers,
    run_task,
)
from .types import (
    Clarification,
    ClarificationOption,
    Concept,
    ConceptMatches,
    DocumentMatches,
    ExecutionPlan,
    Operation,
    PlanKind,
    QueryIntent,
    QuestionPart,
    Relation,
    RelationEvidence,
    RelationRule,
    RouteDecision,
    RouterFlags,
    Tier,
)

__all__ = [
    "TASK_MAX_DEPTH",
    "TASK_MAX_SUB_QUESTIONS",
    "TASK_TIMEOUT",
    "TASK_TIME_BUDGET_S",
    "BedrockIntentClassifier",
    "BedrockTaskComposer",
    "BedrockTaskPlanner",
    "InvalidTaskPlanError",
    "SubQuestion",
    "TaskAnswer",
    "TaskComposer",
    "TaskPlan",
    "TaskPlanner",
    "TaskRun",
    "bind",
    "compose_task",
    "plan_layers",
    "run_task",
    "CitedDocument",
    "Clarification",
    "ClarificationOption",
    "ClarificationReply",
    "ClarifyPolicy",
    "Concept",
    "ConceptMatches",
    "DocumentMatches",
    "ExecutionPlan",
    "Grounding",
    "IntentClassifier",
    "JoinedAnswer",
    "Leg",
    "LegOutcome",
    "LegStatus",
    "MetricMatcher",
    "MetricMatchResult",
    "MetricResolverMatcher",
    "Operation",
    "PartLog",
    "PartMatches",
    "PartResult",
    "PlanKind",
    "QueryIntent",
    "QuestionPart",
    "Relation",
    "RelationEvidence",
    "RelationRule",
    "RouteDecision",
    "RouteLog",
    "RouteOutcome",
    "Router",
    "RouterFlags",
    "SqlSource",
    "SqlSourceKind",
    "StructuredRow",
    "SubAnswer",
    "Tier",
    "build_prompt",
    "check_relation",
    "clarification_prose",
    "clarification_result",
    "clarify_policy",
    "decide",
    "find_concepts",
    "find_documents",
    "find_part_matches",
    "interpretation_note",
    "join_parts",
    "most_likely_meaning",
    "new_clarification_id",
    "note",
    "parse_verdict",
    "reconcile",
    "run_parallel",
]
