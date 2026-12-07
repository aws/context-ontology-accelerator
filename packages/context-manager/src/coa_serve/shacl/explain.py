# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""SHACL denial-explanation layer (follow-on).

This module is an INDEPENDENT, opt-in enrichment step that sits *after* runtime
SHACL validation. It never runs unless a request sets ``options.explainViolations``
AND there is at least one violation to explain. It has NO coupling to the
validation flow itself: it takes the already-produced conformance warnings plus a
small amount of row context and turns them into a human-readable, customer-facing
denial explanation via the existing Bedrock ``LLMClient.converse`` interface.

Design (kept deliberately separate from ``runtime_validator`` / ``orchestrator``
validation logic):
  * ``build_explanation_prompt`` — pure function, warnings + rows -> prompt string.
  * ``parse_explanation``        — pure function, raw LLM text -> structured dict.
  * ``explain_violations``       — async orchestration: gate -> prompt -> converse
                                   -> parse. Fail-open: any error returns ``None``
                                   so a query is NEVER broken by the explainer.

Modelled on the aws-samples KGC workshop ``explain_denial.py`` prompt (SHACL
violation messages -> Bedrock -> plain-language "why"), adapted to COA's flat
Tier-2 rows. The context is the flat result row + the violation messages, NOT the
workshop's multi-hop RDF coverage history — so the explanation is faithful to what
COA validated, without implying full graph-walk parity.
"""

from __future__ import annotations

import json
import re
from typing import TYPE_CHECKING, Any

import structlog

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..clients.base import LLMClient

logger = structlog.get_logger(__name__)

# Bound the number of violation messages / rows folded into the prompt so a
# pathological result set cannot balloon the LLM input (cost + latency + token cap).
MAX_EXPLAINED_VIOLATIONS = 20
# Short, focused response — the workshop targets a 3-5 sentence explanation.
EXPLANATION_MAX_TOKENS = 900
# 0: the same findings give the same explanation on every run.
EXPLANATION_TEMPERATURE = 0.0

_SYSTEM_PROMPT = (
    "You are a records-correspondence specialist. You explain, in plain and "
    "respectful language, why an automated rule "
    "evaluation flagged a record. You never invent facts beyond the findings you "
    "are given, you never reference specific field values (you are not given "
    "them), and you never use technical or legal jargon."
)


# Instruction for the internal one-line summary. Kept as a named constant so the
# vocabulary guidance (value rule vs cross-field rule vs derived conclusion)
# matches the product's terms and does not blow the line-length budget inside
# the prompt f-string.
_SUMMARY_INSTRUCTION = (
    "A one-sentence internal technical summary naming the specific rule(s) that "
    "triggered the finding. Call a single-field rule (allowed values, ranges, "
    "required fields) a 'value rule' and a rule spanning several fields an "
    "'eligibility' or 'cross-field rule'; distinguish both from a system-inferred "
    "(derived) conclusion. Do not use the words 'check' or 'constraint'."
)


def build_explanation_prompt(
    warnings: list[dict[str, Any]],
    rows: list[dict[str, Any]],  # noqa: ARG001 - kept for signature stability; values are NOT sent (privacy)
    *,
    namespace: str,
    language: str | None = None,
) -> str:
    """Build the LLM prompt from SHACL conformance warnings only.

    ``warnings`` are the per-row ``{row, shape, message, component?}`` dicts already
    produced by validation. ``rows`` is accepted for call-site stability but its
    VALUES are deliberately not folded into the prompt (privacy — see the SCOPE
    block below and the explain.py:102 review thread); only the flagged-record
    COUNT is derived from the warnings. Pure function: no I/O, deterministic, safe
    to unit-test directly.
    """
    capped = warnings[:MAX_EXPLAINED_VIOLATIONS]

    findings_lines = []
    any_derived = False
    for w in capped:
        msg = str(w.get("message", "")).strip() or "constraint violated"
        shape = str(w.get("shape", "")).split("#")[-1].split(":")[-1]
        # A ``derived`` warning is one a SHACL-AF ``sh:rule`` inferred at query time
        # (e.g. an INELIGIBLE verdict computed from other rule failures) rather than a
        # value read from the source row. Flag it so the model can explain that the
        # system *concluded* something, not just that a raw value was out of range.
        if w.get("derived"):
            any_derived = True
            findings_lines.append(f"  - [{shape}] (system-inferred conclusion) {msg}")
        else:
            findings_lines.append(f"  - [{shape}] {msg}")
    findings_text = "\n".join(findings_lines) if findings_lines else "  - (none)"

    # PRIVACY: the prompt carries
    # ONLY sanitized findings — constraint identity (shape/path) + the synthesized
    # constraint message — and NEVER the flagged rows' cell values. The prior
    # implementation folded whole rows (json.dumps of every column) into the
    # prompt and instructed the model to "reference the concrete values", which
    # sent source data (potentially the very sensitive column that was
    # constrained) to Bedrock and risked echoing it into a customer-facing string.
    # We report WHICH checks fired and how many records, not the offending values.
    # The count and positions come from EVERY warning, not the capped findings, so
    # the explanation never calls a batch "one record".
    flagged = flagged_positions(warnings)
    flagged_row_count = len(flagged)
    if flagged_row_count:
        shown = ", ".join(str(p) for p in flagged[:MAX_LISTED_POSITIONS])
        more = (
            f" and {flagged_row_count - MAX_LISTED_POSITIONS} more" if flagged_row_count > MAX_LISTED_POSITIONS else ""
        )
        record_scope = (
            f"exactly {flagged_row_count} record(s) flagged (result rows {shown}{more}). "
            f"Say {flagged_row_count} record(s); never say one record unless the number is 1"
        )
    else:
        record_scope = "one or more records flagged"
    language_line = (
        f'\n- Write both values in the language with tag "{language}" (the dataset\'s language).' if language else ""
    )

    # When a SHACL-AF ``sh:rule`` inferred a conclusion (marked "system-inferred
    # conclusion" above), tell the model to reflect that the system *reasoned* to an
    # overall determination — in plain language, no jargon — so the customer sees WHY
    # the record ended up flagged, not only the individual value that was out of range.
    derived_guideline = (
        "\n- One or more findings are a system-inferred conclusion (the automated "
        "evaluation combined the rule result(s) to reach an overall determination, "
        "e.g. that the record is not eligible as submitted). Reflect that conclusion "
        "in plain, everyday language — say what the system concluded and why — WITHOUT "
        "naming rules, shapes, or any internal mechanism."
        if any_derived
        else ""
    )

    return f"""Records in dataset "{namespace}" were flagged by automated policy-rule evaluation.
Explain, for the affected party, what the finding means in plain language.

SCOPE: {record_scope}. (The specific field values are intentionally not
included — explain the nature of the finding, not the underlying data.)

ELIGIBILITY FINDINGS (from automated policy rule evaluation):
{findings_text}

WRITING GUIDELINES:
- Explain the specific reason(s) using plain, everyday language, based ONLY on the
  findings above. Do NOT invent, guess, or reference any specific field values —
  you have not been given them.
- Do NOT fabricate any detail beyond what the eligibility findings state.
- Do NOT use technical jargon, internal system terminology, or legal language.
- Keep the explanation to 3-5 sentences: concise but complete.{derived_guideline}{language_line}

Respond with a JSON object in EXACTLY this format:
{{
  "explanation": "The plain-language explanation as described above.",
  "violation_summary": "{_SUMMARY_INSTRUCTION}"
}}"""


# How many flagged row positions the prompt lists by number.
MAX_LISTED_POSITIONS = 20


def flagged_positions(warnings: list[dict[str, Any]]) -> list[int]:
    """The 1-based result-row positions the warnings flag, sorted and distinct."""
    rows = {w.get("row") for w in warnings}
    return sorted(int(r) + 1 for r in rows if isinstance(r, int))


_COUNT_RE = re.compile(r"(\d+)\s*(?:records?|rows?|entries|件|行(?!目))", re.IGNORECASE)
_SINGULAR_RE = re.compile(r"\b(?:one|a single)\s+record\b", re.IGNORECASE)


def count_matches(text: str, flagged: int) -> bool:
    """Whether ``text`` states no record count other than ``flagged``."""
    if any(int(n) != flagged for n in _COUNT_RE.findall(text or "")):
        return False
    return not (flagged > 1 and _SINGULAR_RE.search(text or ""))


def _strip_fences(content: str) -> str:
    """Strip a leading ```json ... ``` or ``` ... ``` markdown fence if present."""
    content = content.strip()
    if "```json" in content:
        return content.split("```json", 1)[1].split("```", 1)[0].strip()
    if "```" in content:
        return content.split("```", 1)[1].split("```", 1)[0].strip()
    return content


# A value that is itself a JSON object carrying an ``explanation`` key — the model
# occasionally double-encodes its answer (returns a JSON string whose
# ``explanation`` field is ANOTHER ``{"explanation": ...}`` blob, sometimes
# truncated at the token cap). We detect and unwrap that so the customer never
# sees raw JSON. The regex is truncation-tolerant: it grabs the inner explanation
# string literal even when the surrounding object is cut off mid-value.
_NESTED_JSON_RE = re.compile(r'^\s*\{\s*"explanation"\s*:', re.DOTALL)
_INNER_EXPLANATION_RE = re.compile(r'"explanation"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)
_INNER_SUMMARY_RE = re.compile(r'"violation_summary"\s*:\s*"((?:[^"\\]|\\.)*)"', re.DOTALL)
# Truncation fallback: the inner blob was cut off at the token cap so the
# ``explanation`` value never closes its quote. Capture from the opening quote to
# the end of the string (greedy), then trim a trailing partial escape. Used ONLY
# when the strict (closed-quote) regex above finds nothing.
_INNER_EXPLANATION_OPEN_RE = re.compile(r'"explanation"\s*:\s*"((?:[^"\\]|\\.)*)$', re.DOTALL)


def _decode_json_string_body(body: str) -> str:
    """Decode the escapes inside a JSON string literal body (no surrounding quotes).

    Tolerates a dangling backslash from a mid-escape truncation by dropping it
    before handing the body to ``json.loads``.
    """
    trimmed = body
    if trimmed.endswith("\\") and not trimmed.endswith("\\\\"):
        trimmed = trimmed[:-1]
    try:
        return str(json.loads(f'"{trimmed}"'))
    except (ValueError, TypeError):
        # Last resort: unescape the common sequences by hand.
        return trimmed.replace('\\"', '"').replace("\\n", "\n").replace("\\t", "\t").replace("\\\\", "\\")


def _unwrap_nested(explanation: str, summary: str) -> tuple[str, str]:
    """Unwrap an ``explanation`` whose value is itself a JSON ``{explanation,...}``.

    Bounded to a few passes to defend against pathological nesting. Tolerates a
    truncated inner blob (model hit the token cap mid-object) by regex-extracting
    the inner string literals when a strict ``json.loads`` fails. Returns the
    deepest plain-text ``(explanation, violation_summary)``.
    """
    for _ in range(3):
        candidate = _strip_fences(explanation)
        if not _NESTED_JSON_RE.match(candidate):
            break
        # Prefer a clean parse; fall back to a truncation-tolerant regex grab.
        try:
            obj = json.loads(candidate)
            if isinstance(obj, dict) and "explanation" in obj:
                explanation = str(obj.get("explanation", "")).strip()
                summary = str(obj.get("violation_summary", "")).strip() or summary
                continue
        except (ValueError, TypeError):
            pass
        m = _INNER_EXPLANATION_RE.search(candidate)
        if m:
            explanation = _decode_json_string_body(m.group(1))
        else:
            # Truncated inner blob: no closing quote. Capture to end-of-string.
            m_open = _INNER_EXPLANATION_OPEN_RE.search(candidate)
            if not m_open:
                break
            explanation = _decode_json_string_body(m_open.group(1))
        sm = _INNER_SUMMARY_RE.search(candidate)
        if sm and not summary:
            summary = _decode_json_string_body(sm.group(1))
    return explanation.strip(), summary.strip()


def parse_explanation(text: str) -> dict[str, str]:
    """Parse the LLM response text into ``{explanation, violation_summary}``.

    Tolerates markdown code fences, non-JSON responses (falls back to using the
    raw text as the explanation), and DOUBLE-ENCODED responses where the model
    nested another ``{"explanation": ...}`` object inside the explanation value
    (unwrapped so the customer never sees raw JSON). Pure function; never raises.
    """
    content = (text or "").strip()
    if not content:
        return {"explanation": "", "violation_summary": ""}
    content = _strip_fences(content)
    try:
        obj = json.loads(content)
        if isinstance(obj, dict) and "explanation" in obj:
            explanation = str(obj.get("explanation", "")).strip()
            summary = str(obj.get("violation_summary", "")).strip()
            explanation, summary = _unwrap_nested(explanation, summary)
            return {"explanation": explanation, "violation_summary": summary}
    except (ValueError, TypeError):
        pass
    # Not JSON — but the model may have emitted a bare nested blob; unwrap that too.
    explanation, summary = _unwrap_nested((text or "").strip(), "")
    return {"explanation": explanation, "violation_summary": summary}


async def explain_violations(
    llm_client: LLMClient | None,
    warnings: list[dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    namespace: str,
    model_id: str | None = None,
    guardrail_id: str | None = None,
    language: str | None = None,
) -> dict[str, str] | None:
    """Produce a plain-language denial explanation for SHACL violations.

    Returns ``{explanation, violation_summary}`` on success, or ``None`` when the
    step is a no-op (no client, no violations) or on ANY error. This is a
    fail-open enrichment: it must NEVER raise into the request path.

    When ``guardrail_id`` is set the customer-facing generation is routed through
    that Bedrock guardrail (the whole prompt is guard-evaluated — the input is
    system-produced validation text, not user free-text, so there is no separate
    ``guard_content`` segment to scope).

    FAIL-CLOSED: when no
    ``guardrail_id`` is configured the explainer does NOT fall back to an
    unguarded generation — it returns ``None`` (no explanation) rather than emit a
    customer-facing string that never passed a content guardrail. Configuring a
    guardrail is a prerequisite for the feature to produce output.
    """
    if llm_client is None or not warnings:
        return None
    if not guardrail_id:
        # No guardrail => fail closed: never generate an unguarded customer-facing
        # explanation. Silent no-op (feature is opt-in and additive).
        logger.info("shacl_explain_skipped_no_guardrail", namespace=namespace)
        return None
    try:
        prompt = build_explanation_prompt(warnings, rows, namespace=namespace, language=language)
        flagged = len(flagged_positions(warnings))
        # One retry when the text states the wrong number of records; a second
        # miss gives no explanation rather than a wrong one.
        for attempt in range(2):
            result = await llm_client.converse(
                prompt
                if attempt == 0
                else f"{prompt}\n\nYour previous answer stated a different number of records. "
                f"State exactly {flagged} record(s), and no other count.",
                system=_SYSTEM_PROMPT,
                max_tokens=EXPLANATION_MAX_TOKENS,
                temperature=EXPLANATION_TEMPERATURE,
                model_id=model_id,
                guardrail_id=guardrail_id,
            )
            parsed = parse_explanation(getattr(result, "text", "") or "")
            if not parsed.get("explanation"):
                return None
            if not flagged or count_matches(parsed["explanation"], flagged):
                return parsed
            logger.info("shacl_explain_count_mismatch", namespace=namespace, flagged=flagged)
        return None
    except Exception as e:  # service boundary: enrichment never breaks a query
        # Log TYPE only — an LLM error over row-derived text could embed a literal.
        logger.warning("shacl_explain_failed", error=type(e).__name__)
        return None
