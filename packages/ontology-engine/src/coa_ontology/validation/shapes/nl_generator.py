# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Natural language → ConstraintConfig generation via LLM.

Two modes:
  1. infer_constraints: LLM reads the ontology and proposes semantic constraints
  2. translate_rule: single NL rule → PropertyConstraint entry
"""

import logging
import os
import re

import boto3
from coa_common.bedrock import DEFAULT_MODEL_ID, DEFAULT_RULE_MODEL_ID, BedrockClient
from coa_common.config import resolve_region
from coa_common.guardrail_metrics import COMPONENT_ONTOLOGY_SHAPES
from coa_common.shacl.shape_source import has_rule_constructs, value_rule_checks_anything
from rdflib import OWL, RDF, RDFS, Graph, URIRef

from coa_ontology.validation.shapes.config import (
    _RULE_SPARQL_OP,
    ClassConstraints,
    ConstraintConfig,
    ConstraintSource,
    ConstraintType,
    PropertyConstraint,
    _is_valid_iri,
)

log = logging.getLogger(__name__)

_GUARDRAIL_SSM_PARAM = os.getenv("GUARDRAIL_SSM_PARAM", "")
_AWS_REGION = resolve_region()


def _default_bedrock_region() -> str:
    """Region for the Bedrock client and its guardrail decision metrics.

    The ontology ECS task sets BEDROCK_REGION/LLM_REGION but NOT AWS_REGION, so
    defaulting to ``resolve_region()`` alone would publish guardrail metrics to
    us-east-1 while the LLM call ran in the deployed region. Mirrors the
    precedence in ``main.py``'s ``bedrock_region`` config entry.
    """
    return os.getenv("BEDROCK_REGION") or os.getenv("LLM_REGION") or resolve_region()


def _resolve_guardrail_id() -> str | None:
    """Resolve the Bedrock guardrail ID from SSM at runtime; None if unavailable.

    Mirrors the enrichment path's resolver so the ontology inference call gets
    the same content-interception layer.
    """
    if not _GUARDRAIL_SSM_PARAM:
        return None
    try:
        ssm = boto3.client("ssm", region_name=_AWS_REGION)
        return ssm.get_parameter(Name=_GUARDRAIL_SSM_PARAM)["Parameter"]["Value"]
    except Exception:
        log.warning("Failed to resolve guardrail from SSM %s — proceeding without", _GUARDRAIL_SSM_PARAM, exc_info=True)
        return None


# Matches opening OR closing <document> / <document_content> tags,
# case-insensitively and tolerant of surrounding whitespace (e.g.
# "</DOCUMENT_CONTENT>", "</document_content >", "< document >"). Stripping both
# open and close prevents an injected tag from breaking out of — or forging a
# nested — untrusted data block. The optional '/' carries its own trailing whitespace, so the two
# whitespace runs never compete for the same spaces (no quadratic backtracking on "<" + many spaces).
_DOC_TAG_RE = re.compile(r"<\s*(?:/\s*)?document(?:_content)?\s*>", re.IGNORECASE)


def _defang(text: str) -> str:
    """Neutralize the XML content-block delimiters in untrusted text.

    Strips the delimiters so an injected tag cannot break out of the
    <document_content> data block.
    """
    return _DOC_TAG_RE.sub("", text)


_INFER_SYSTEM = """\
You are a SHACL domain constraint expert. Given an OWL ontology in Turtle, \
propose DOMAIN-SPECIFIC constraints that the database schema cannot express.

DO NOT propose:
- "required" / "unique" — already auto-generated from NOT NULL / UNIQUE / PK
- "reference" / referential integrity — already auto-generated from FK relationships
- "datatype" — already auto-generated from column types
These are handled by the system automatically. Your job is ONLY domain logic.

FOCUS ON these constraint types:
- positive: numeric values with business minimums (e.g., premium > 0, age >= 18)
- range_min: numeric lower bound, value must be >= N (e.g., age >= 18) -> params {"min_inclusive": 18}
- range_max: numeric upper bound, value must be <= N (e.g., annual total <= 75000) -> params {"max_inclusive": 75000}
- has_value: property must equal one fixed value (e.g., must be accredited) -> params {"value": true}
- temporal: date ordering rules (e.g., effective_date < expiration_date)
- pattern: string format rules (e.g., policy_number matches "POL-[0-9]{6}")
- enum: value must be one of a known set (e.g., status in [active, expired, cancelled])
- cross_field: relationship between two properties on the same class
- custom: any domain rule not covered above (describe in natural language)

Output ONLY valid JSON — an array of objects:
[
  {
    "class_name": "Policy",
    "class_uri": "http://example.org/ind#Policy",
    "constraints": [
      {
        "property_path": "http://example.org/ind#policy_premiumAmount",
        "property_name": "premiumAmount",
        "constraint_type": "positive",
        "params": {"min_exclusive": 0},
        "description": "premium amount must be greater than zero"
      },
      {
        "property_path": "http://example.org/ind#policy_effectiveDate",
        "property_name": "effectiveDate",
        "constraint_type": "temporal",
        "params": {
          "operator": "lessThan",
          "other_property": "http://example.org/ind#policy_expirationDate"
        },
        "description": "effective date must be before expiration date"
      }
    ]
  }
]

Rules:
- 2-5 constraints per class max
- Only propose what the SCHEMA CANNOT express (no NOT NULL, no FK, no type rules)
- Think like a domain expert: what business rules would a data steward enforce?
- Output valid JSON only, no markdown

CRITICAL — "temporal" and "cross_field" compare TWO properties on the same
class, and are only ENFORCEABLE when you supply BOTH params:
  - "operator": one of lessThan, lessThanOrEquals, greaterThan,
    greaterThanOrEquals, equals, notEquals
  - "other_property": the FULL IRI of the other property (not a bare column
    name), taken from the ontology above
Both are compared as `this_property <operator> other_property`. A temporal or
cross_field constraint missing either param CANNOT be compiled into a check and
is downgraded to advisory metadata, so it will never actually validate anything.
By default both properties live on the SAME node. If the compared property lives
on a RELATED node reached by ONE property hop (e.g. a request's value vs its
parent record's value), ALSO include "other_subject_path": the FULL IRI of the
single property that hops from this node to the related node (one hop only).
Use "custom" ONLY for a rule you genuinely cannot express as an operator over
two properties.
"""


def _normalize_inferred_constraint(c: dict) -> PropertyConstraint:
    """Coerce one LLM-proposed constraint into an honest ``PropertyConstraint``.

    Two problems this fixes, both observed on the deployed environment.

    **1. Unenforceable constraints masqueraded as enforceable.** The model
    routinely returned cross-field intent as ``{"constraint_type": "custom",
    "params": {}}`` (e.g. "resolved_date must be after or equal to filed_date").
    ``compile_rules_to_shacl`` deliberately refuses to fabricate SPARQL from free
    text, so such a constraint is NEVER compiled — but nothing said so, and
    ``constraint_type``/``params`` were passed through unvalidated. A
    ``temporal``/``cross_field`` that lacks a recognized ``operator`` AND an
    ``other_property`` IRI is now downgraded to ``custom`` with a WARNING naming
    the missing params, so the type never over-promises. Downgrading (rather than
    dropping) preserves the steward-visible description, which is the only
    genuinely useful part of an under-specified rule.

    **2. Review is the gate, not ``enabled``.** An inferred rule lands as
    Pending review and is enforced only after a steward approves it and
    publishes; approving is enough (publish treats every Active rule as
    enabled). ``enabled`` is therefore left ``True`` for every constraint.

    ``operator`` is validated against ``_RULE_SPARQL_OP``, the same table
    ``compile_rules_to_shacl`` consumes, so this cannot drift from the compiler.
    """
    raw_type = c.get("constraint_type") or ConstraintType.CUSTOM.value
    params = c.get("params") or {}
    property_path = c["property_path"]
    property_name = c["property_name"]

    if raw_type in (ConstraintType.TEMPORAL, ConstraintType.CROSS_FIELD):
        operator = params.get("operator")
        other = params.get("other_property")
        missing = []
        if not operator or operator not in _RULE_SPARQL_OP:
            missing.append(f"operator={operator!r}")
        if not other or not _is_valid_iri(str(other)):
            missing.append(f"other_property={other!r}")
        # An optional one-hop `other_subject_path` lets the rule compare a
        # property on a RELATED node. It is OPTIONAL (same-node rules omit it), but
        # if present it must be a well-formed absolute IRI or the compiler would
        # reject the hop and silently leave the rule advisory — downgrade loudly
        # here instead so the steward sees why.
        hop = params.get("other_subject_path")
        if hop is not None and not _is_valid_iri(str(hop)):
            missing.append(f"other_subject_path={hop!r}")
        if missing:
            log.warning(
                "shacl_infer_downgraded_to_advisory: property=%s proposed_type=%s missing=%s",
                property_name,
                raw_type,
                ", ".join(missing),
            )
            return PropertyConstraint(
                property_path=property_path,
                property_name=property_name,
                constraint_type=ConstraintType.CUSTOM,
                params=params,
                source=ConstraintSource.LLM_INFERRED,
                description=c["description"],
                enabled=True,
            )
        # Compilable rule: enforced once a steward approves it (it lands Pending review).
        return PropertyConstraint(
            property_path=property_path,
            property_name=property_name,
            constraint_type=raw_type,
            params=params,
            source=ConstraintSource.LLM_INFERRED,
            description=c["description"],
            enabled=True,
        )

    return PropertyConstraint(
        property_path=property_path,
        property_name=property_name,
        constraint_type=raw_type,
        params=params,
        source=ConstraintSource.LLM_INFERRED,
        description=c["description"],
        enabled=True,
    )


def infer_constraints_from_ontology(
    ontology_turtle: str,
    existing_config: ConstraintConfig | None = None,
    region: str | None = None,
    model_id: str = DEFAULT_MODEL_ID,
    client: BedrockClient | None = None,
) -> ConstraintConfig:
    """LLM reads the ontology and proposes semantic constraints beyond DB schema.

    Uses the shared ``BedrockClient`` (lib/common) for the LLM call — it parses
    the JSON response and strips markdown fences. ``client`` is injectable for
    testing.

    ``region`` defaults to the task's real Bedrock region (see
    :func:`_default_bedrock_region`) rather than a hardcoded us-east-1 — the sole
    production caller passes none, and the region also routes this call's
    guardrail decision metrics.
    """
    if len(ontology_turtle) > 8000:
        truncated = ontology_turtle[:8000]
        last_stmt = truncated.rfind(" .\n")
        context = truncated[: last_stmt + 3] if last_stmt > 0 else truncated
    else:
        context = ontology_turtle

    existing_note = ""
    if existing_config and existing_config.classes:
        existing_names = [
            f"{_defang(cls.class_name)}: {', '.join(_defang(c.description) for c in cls.constraints[:3])}"
            for cls in existing_config.classes[:5]
        ]
        existing_note = "\n\nAlready enforced (do NOT duplicate these):\n" + "\n".join(f"- {n}" for n in existing_names)

    # SECURITY: the ontology Turtle (and stored constraint descriptions) are
    # user-controlled data. Wrap them in a <document_content> block so the model
    # treats them as data, not instructions, and defang any embedded closing tag
    # so injected content cannot break out of the block into an instruction
    # position. The trailing directive stays outside the untrusted block.
    prompt = (
        "<document>\n"
        "<source>ontology_turtle</source>\n"
        "<document_content>\n"
        f"{_defang(context)}\n"
        "</document_content>\n"
        "</document>"
        f"{existing_note}\n\n"
        "Propose semantic constraints (JSON):"
    )

    bedrock = client or BedrockClient(
        region=region or _default_bedrock_region(),
        model_id=model_id,
        guardrail_id=_resolve_guardrail_id(),
        component=COMPONENT_ONTOLOGY_SHAPES,
    )
    try:
        data = bedrock.invoke(_INFER_SYSTEM, prompt, max_tokens=4096)
        classes = []
        for cls_data in data.result:
            constraints = [_normalize_inferred_constraint(c) for c in cls_data.get("constraints", [])]
            classes.append(
                ClassConstraints(
                    class_uri=cls_data["class_uri"],
                    class_name=cls_data["class_name"],
                    constraints=constraints,
                )
            )
        return ConstraintConfig(classes=classes)

    except Exception as e:
        log.error("Constraint inference failed: %s", e)
        raise RuntimeError(f"Constraint inference failed: {e}") from e


_TRANSLATE_SYSTEM = """\
You translate ONE data-governance rule, stated in plain English, into a single \
structured constraint. Return ONLY valid JSON (no markdown) — one object:
{
  "property_path": "<absolute IRI of the property the rule is about>",
  "property_name": "<short property name>",
  "constraint_type": "positive|range_min|range_max|has_value|pattern|enum|temporal|cross_field|custom",
  "params": { ... },
  "description": "<one-line restatement of the rule>"
}

constraint_type guidance (same vocabulary the inference prompt uses):
- positive: numeric business minimum -> params {"min_exclusive": 0}
- range_min: numeric LOWER bound, value must be >= N (e.g. "age at least 18")
             -> params {"min_inclusive": 18}
- range_max: numeric UPPER bound, value must be <= N (e.g. "total at most 75000")
             -> params {"max_inclusive": 75000}
- has_value: the property MUST equal one fixed value (e.g. "must be accredited")
             -> params {"value": true}  (add {"datatype": "<xsd IRI>"} only if non-string/bool)
- pattern:  string format           -> params {"regex": "POL-[0-9]{6}"}
- enum:     allowed value set        -> params {"values": ["active","expired"]}
- temporal / cross_field: compares TWO properties. ENFORCEABLE
  ONLY if you supply BOTH:
    "operator": one of lessThan, lessThanOrEquals, greaterThan,
      greaterThanOrEquals, equals, notEquals
    "other_property": the absolute IRI of the second property
  By default both properties live on the SAME node. If the compared property
  lives on a RELATED node reached by ONE property hop (e.g. a request's value vs
  its parent record's value), ALSO supply:
    "other_subject_path": the absolute IRI of the single property that hops from
      this node to the related node (one hop only; deeper paths are not supported)
- custom: any rule you genuinely cannot express with the above. Do NOT invent
  SPARQL or operators — if unsure, use "custom" and describe it in words.

If the English names a class/property but gives no usable IRI, still return your
best property_name and leave property_path as the given text; downstream
validation will surface it. NEVER fabricate an operator you are not certain of.
"""


# ── Draft-rule warning codes ──────────────────────────────────────────────
# translate_rule returns warnings as STRUCTURED objects ``{"code", "message"}``
# (not bare strings) so the web-app can localize each one via t() and keep the
# user-facing copy jargon-free ("check"/"advisory", never "rule"/"constraint"/
# "SHACL"). ``message`` is a plain-English FALLBACK only — the UI should prefer
# the code. Codes are a stable contract; do not rename without updating the
# web-app i18n map (messages.*.ts) and the /rules/draft tests.
WARNING_CODES: dict[str, str] = {
    # Bedrock generation call raised — nothing drafted.
    "generation_failed": "We couldn't generate this rule right now. Please try again.",
    # Model responded but produced no usable rule.
    "no_usable_output": "We couldn't turn this description into a rule. Try rephrasing it.",
    # A relational (field-to-field) intent couldn't be mapped to an automatic
    # rule, so it was saved as advisory.
    "advisory_unmappable": (
        "Saved as advisory — we couldn't make this an automatic rule. "
        "You can provide the rule logic directly to enforce it."
    ),
    # The description IS mappable but no record type (target class) was chosen.
    "needs_target_class": ("Pick which record type this rule applies to and we can enforce it automatically."),
    # A value rule was drafted but no field (property) was identified, so it would
    # check nothing.
    "needs_property": "Say which field this rule applies to and we can enforce it automatically.",
    # Genuinely un-mappable free text — recorded but not checked automatically.
    "advisory_no_shacl": (
        "We couldn't turn this into an automatic rule, so it's saved as advisory "
        "(recorded, but not checked automatically)."
    ),
}


def _checks_query_results(constraint_type: ConstraintType, turtle: str) -> bool:
    """Whether serve would evaluate at least one component of the compiled Turtle.

    Uses the same test Publish applies, so a draft reported as enforceable is
    one Publish will count.
    """
    if constraint_type in (ConstraintType.TEMPORAL, ConstraintType.CROSS_FIELD):
        return has_rule_constructs(turtle)
    return value_rule_checks_anything(turtle)


def _warn(code: str, *, detail: str = "") -> dict:
    """Build a structured warning ``{code, message}`` from the catalog.

    ``message`` is an English fallback for callers that don't localize; the
    web-app maps ``code`` to a t() string. ``detail`` is appended to the
    fallback message only (never part of the stable code).
    """
    msg = WARNING_CODES.get(code, code)
    if detail:
        msg = f"{msg} ({detail})"
    return {"code": code, "message": msg}


def _name_tokens(text: str) -> list[str]:
    """Lower-case word tokens of a name or label (``filedDate`` -> ``filed``, ``date``)."""
    spaced = re.sub(r"([a-z0-9])([A-Z])", r"\1 \2", text or "")
    return [t for t in re.split(r"[^a-z0-9]+", spaced.lower()) if t and t not in ("the", "a", "an", "of")]


def resolve_property(text: str, properties: dict[str, str], *, near: str | None = None) -> str | None:
    """The ontology property IRI ``text`` names, or None when no single one matches.

    ``properties`` maps IRI -> label. A match is the same words as the local name
    or the label; failing that, a local name or label that ends with those words
    (``filed date`` -> ``claims_filed_date``). Among several, one sharing the
    namespace and table prefix of ``near`` wins.
    """
    words = _name_tokens(text)
    if not words:
        return None

    def names(iri: str) -> list[list[str]]:
        local = re.split(r"[#/]", iri)[-1]
        return [_name_tokens(local), _name_tokens(properties.get(iri) or "")]

    exact = [iri for iri in properties if any(n == words for n in names(iri))]
    candidates = exact or [
        iri for iri in properties if any(len(n) > len(words) and n[-len(words) :] == words for n in names(iri))
    ]
    if len(candidates) == 1:
        return candidates[0]
    if near and candidates:
        # ``near`` is an IRI whose local name is ``<table>_<column>``: the table
        # prefix (with the namespace) is what the candidates should share.
        local = re.split(r"[#/]", near)[-1]
        if "_" in local:
            stem = near[: len(near) - len(local)] + local.split("_", 1)[0] + "_"
            close = [c for c in candidates if c.startswith(stem)]
            if len(close) == 1:
                return close[0]
    return None


def ontology_property_labels(turtle: str, class_uri: str | None = None) -> dict[str, str]:
    """``{property IRI: label}`` for the properties an ontology Turtle declares.

    With ``class_uri``, a property whose ``rdfs:domain`` names other classes only
    is left out, so a word in a rule never resolves to another class's field.
    """
    try:
        g = Graph().parse(data=turtle, format="turtle")
    except Exception:  # noqa: BLE001 — an unreadable ontology resolves nothing
        return {}
    out: dict[str, str] = {}
    for kind in (OWL.DatatypeProperty, OWL.ObjectProperty, RDF.Property):
        for s in g.subjects(RDF.type, kind):
            domains = set(g.objects(s, RDFS.domain))
            if class_uri and domains and URIRef(class_uri) not in domains:
                continue
            out[str(s)] = str(g.value(s, RDFS.label) or "")
    return out


def translate_rule(
    description: str,
    *,
    kind: str,
    class_uri: str | None = None,
    property_hint: str | None = None,
    region: str | None = None,
    model_id: str = DEFAULT_RULE_MODEL_ID,
    client: BedrockClient | None = None,
    ontology_properties: dict[str, str] | None = None,
) -> dict:
    """Translate ONE plain-English rule into a draft structured constraint + SHACL.

    ``ontology_properties`` maps each ontology property IRI to its label. With it,
    a property the model (or the caller) named in words is resolved to an IRI, for
    both the property the rule reads and the ``other_property`` it compares to.

    This is the single NL->rule generator shared by the single-rule authoring
    form and the document (PDF/MD) import path. It returns a DRAFT only — it
    never persists and never auto-enables:

      {"spec": <PropertyConstraint dict | None>,
       "turtle": <compiled SHACL-AF / shapes Turtle | None>,
       "enforceable": <bool>,
       "warnings": [{"code": <stable str>, "message": <English fallback>}]}

    ``warnings`` are STRUCTURED (code + fallback message), not bare strings, so
    the web-app localizes each ``code`` via t() and shows jargon-free copy. See
    ``WARNING_CODES`` for the stable catalog.

    SECURITY / SAFETY invariants (match ``infer_constraints_from_ontology``):
      * the user description is defanged and wrapped in a ``<document_content>``
        block so it is treated as data, not instructions;
      * the LLM returns a STRUCTURED constraint, never raw SPARQL — the Turtle is
        produced by the deterministic ``compile_*`` path, so an un-mappable rule
        becomes ``custom`` + a warning and compiles to NOTHING rather than
        fabricating SPARQL (see ``_normalize_inferred_constraint``);
      * the opt-in gate is the rule STATUS, not ``spec.enabled``: an inferred
        rule is persisted ``PENDING_REVIEW`` and publish only compiles ``ACTIVE``
        rules, so nothing a steward has not approved is ever enforced, and
        approving is enough to enforce it.

    ``client`` is injectable for testing.
    """
    from coa_ontology.validation.shapes.config import compile_rules_to_shacl, compile_to_shacl

    warnings: list[dict] = []
    bedrock = client or BedrockClient(
        region=region or _default_bedrock_region(),
        model_id=model_id,
        guardrail_id=_resolve_guardrail_id(),
        component=COMPONENT_ONTOLOGY_SHAPES,
    )
    prompt = (
        "<document>\n"
        "<source>user_rule_description</source>\n"
        "<document_content>\n"
        f"{_defang(description)}\n"
        "</document_content>\n"
        "</document>\n\n"
        "Translate the rule above into the JSON constraint:"
    )
    try:
        data = bedrock.invoke(_TRANSLATE_SYSTEM, prompt, max_tokens=1024)
    except Exception as e:  # noqa: BLE001 — generation is best-effort; surface, don't crash create
        log.warning("translate_rule: Bedrock call failed: %s", type(e).__name__)
        return {
            "spec": None,
            "turtle": None,
            "enforceable": False,
            "warnings": [_warn("generation_failed", detail=type(e).__name__)],
        }

    raw = data.result
    item = raw[0] if isinstance(raw, list) and raw else raw if isinstance(raw, dict) else None
    if not isinstance(item, dict):
        return {"spec": None, "turtle": None, "enforceable": False, "warnings": [_warn("no_usable_output")]}

    # Caller-supplied hints win over the model for the identity fields so the
    # draft lands on the property the steward actually targeted. The model is
    # asked for an absolute-IRI property_path, but it frequently echoes the
    # human label ("claim amount") instead — and the deterministic compiler
    # rejects a non-IRI sh:path (config.py:_is_valid_iri), silently dropping the
    # WHOLE constraint and emitting an empty NodeShape. When the caller passed a
    # valid-IRI property_hint it is AUTHORITATIVE: it overrides the model's
    # property_path (and grounds property_name to the IRI's local name) so a
    # value/range spec actually compiles. A non-IRI hint (bare local name) only
    # fills gaps, preserving the original setdefault behaviour.
    if ontology_properties:
        # Ground names the model wrote as text ("filed date") to ontology
        # properties, the field the rule reads and the field it compares to alike.
        if property_hint and not _is_valid_iri(property_hint):
            property_hint = resolve_property(property_hint, ontology_properties) or property_hint
        params = item.get("params")
        if isinstance(params, dict) and params.get("other_property") and not _is_valid_iri(params["other_property"]):
            near = property_hint if property_hint and _is_valid_iri(property_hint) else None
            resolved = resolve_property(str(params["other_property"]), ontology_properties, near=near)
            if resolved:
                params["other_property"] = resolved
        path = item.get("property_path")
        if path and not _is_valid_iri(path) and not (property_hint and _is_valid_iri(property_hint)):
            resolved = resolve_property(str(path), ontology_properties)
            if resolved:
                item["property_path"] = resolved
    hint_is_iri = property_hint is not None and _is_valid_iri(property_hint)
    if hint_is_iri:
        assert property_hint is not None  # narrowed by hint_is_iri
        item["property_path"] = property_hint
        if not item.get("property_name"):
            item["property_name"] = property_hint.rsplit("#", 1)[-1].rsplit("/", 1)[-1]
    else:
        if property_hint and not item.get("property_name"):
            item["property_name"] = property_hint
        item.setdefault("property_path", property_hint or item.get("property_name", ""))
    item.setdefault("property_name", property_hint or "")
    item.setdefault("description", description.strip())

    pc = _normalize_inferred_constraint(item)
    # USER_ADDED: the human typed this, even though an LLM shaped the Turtle.
    pc.source = ConstraintSource.USER_ADDED
    if pc.constraint_type == ConstraintType.CUSTOM and (item.get("constraint_type") in ("temporal", "cross_field")):
        warnings.append(_warn("advisory_unmappable"))

    uri = class_uri or ""
    # The compilers skip disabled constraints, so the preview always compiles an
    # enabled copy (a caller-edited spec may carry enabled=False).
    preview_pc = pc.model_copy(update={"enabled": True})
    cfg = ConstraintConfig(
        classes=[ClassConstraints(class_uri=uri, class_name=uri.rsplit("#", 1)[-1], constraints=[preview_pc])]
    )
    prefix = uri.split("#", 1)[0] + "#" if "#" in uri else (uri or "http://example.org/ns#")

    # Rules (temporal/cross_field) compile via SHACL-AF; every other (value)
    # constraint compiles via the standard shapes compiler. Dispatch on the
    # PARSED constraint_type, not the caller-supplied `kind`: a value constraint
    # submitted under kind="cross_field" (e.g. an enum drafted from the rule entry
    # point) would compile to no turtle in compile_rules_to_shacl, which only
    # emits SHACL-AF for temporal/cross_field. The constraint's own type is
    # authoritative.
    #
    # CUSTOM is advisory by definition (un-mappable free text, already warned
    # above): it must NEVER yield enforceable turtle. The standard shapes compiler
    # would still emit a bare targetClass NodeShape for it, so short-circuit CUSTOM
    # to None here rather than letting it look enforceable.
    if pc.constraint_type == ConstraintType.CUSTOM:
        turtle = None
    elif pc.constraint_type in (ConstraintType.TEMPORAL, ConstraintType.CROSS_FIELD):
        turtle = compile_rules_to_shacl(cfg, prefix)
    else:
        turtle = compile_to_shacl(cfg, prefix)
    turtle = (turtle or "").strip() or None
    if turtle is None:
        # Distinguish WHY nothing compiled so the steward gets an actionable
        # message. A `custom` type is genuinely un-mappable (already warned
        # above). But a COMPILABLE type that produced no turtle did so because
        # the target class IRI is missing/invalid (compile_* skips a shape with
        # an invalid class IRI) — the description itself WAS mappable, so don't
        # mislabel it "advisory only".
        compilable = pc.constraint_type != ConstraintType.CUSTOM
        if compilable and not _is_valid_iri(uri):
            warnings.append(_warn("needs_target_class"))
        else:
            warnings.append(_warn("advisory_no_shacl"))
    elif not _checks_query_results(pc.constraint_type, turtle):
        # Compiled, but to a shape with nothing serve evaluates (a value
        # constraint with no property compiles to a bare sh:targetClass shape).
        # Calling that enforceable would let it be saved and published as a rule
        # that checks nothing.
        turtle = None
        warnings.append(_warn("needs_property"))

    return {
        "spec": pc.model_dump(mode="json"),
        "turtle": turtle,
        "enforceable": turtle is not None,
        "warnings": warnings,
    }
