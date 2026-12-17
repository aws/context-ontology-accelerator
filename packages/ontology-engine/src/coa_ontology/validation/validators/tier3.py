# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tier 3 — Semi-automated, flag for review.

Checks:
  - OoPS! pitfall detection (via remote API)
  - Missing labels/comments
  - Competency question evaluation (stub — future LLM integration)
"""

import codecs
import json
import logging
import math
import os
import time

import httpx
from defusedxml.ElementTree import fromstring as safe_fromstring
from rdflib import OWL, RDF, RDFS, XSD, Graph, Literal, URIRef
from rdflib.namespace import SKOS

from coa_ontology.validation.schemas import Severity, ValidationFinding, ValidationTier
from coa_ontology.validation.validators import OntologyValidator

_log = logging.getLogger(__name__)

# The OoPS! call holds its validation job's thread for up to this long. Operators
# can tune it with OOPS_TIMEOUT_SECONDS; values outside the bounds fall back to
# the default so a typo can neither disable the timeout nor make it unbounded.
DEFAULT_OOPS_TIMEOUT_SECONDS = 120.0
_MIN_OOPS_TIMEOUT_SECONDS = 1.0
_MAX_OOPS_TIMEOUT_SECONDS = 300.0

# The response comes from a third party, so it is streamed and abandoned past
# this size instead of being read in full into the ontology-engine task.
MAX_OOPS_RESPONSE_BYTES = 2 * 1024 * 1024


class _ResponseTooLarge(Exception):
    """The OoPS! response exceeded ``MAX_OOPS_RESPONSE_BYTES`` and was abandoned."""


def _oops_timeout_seconds() -> float:
    """Read ``OOPS_TIMEOUT_SECONDS`` at call time, falling back to the default.

    Returns:
        The configured timeout when it is a finite number of seconds within
        bounds, otherwise ``DEFAULT_OOPS_TIMEOUT_SECONDS``. A rejected value is
        logged, never raised: a timeout typo must not stop validation.
    """
    raw = os.getenv("OOPS_TIMEOUT_SECONDS", "").strip()
    if not raw:
        return DEFAULT_OOPS_TIMEOUT_SECONDS
    try:
        value = float(raw)
    except ValueError:
        value = math.nan
    if not (math.isfinite(value) and _MIN_OOPS_TIMEOUT_SECONDS <= value <= _MAX_OOPS_TIMEOUT_SECONDS):
        _log.warning(
            "oops_timeout_rejected value=%r allowed=%g..%g using=%g",
            raw,
            _MIN_OOPS_TIMEOUT_SECONDS,
            _MAX_OOPS_TIMEOUT_SECONDS,
            DEFAULT_OOPS_TIMEOUT_SECONDS,
        )
        return DEFAULT_OOPS_TIMEOUT_SECONDS
    return value


def _read_capped(response: httpx.Response, limit: int, deadline: float) -> str:
    """Stream a response body, abandoning it past ``limit`` bytes or ``deadline``.

    The client timeout applies per network operation, so a server that sends a
    small chunk just inside every read timeout could otherwise hold the job's
    thread for as long as the byte cap lasts. ``deadline`` is set before the
    request is sent, so connecting and waiting for the headers spend the same
    budget as the body.

    The cap counts the bytes as received (``iter_raw``), not as decompressed.
    The request asks for ``identity``, and the caller refuses a response that
    declares another ``Content-Encoding`` before reading it.

    The deadline is checked when the headers have arrived and after each body
    chunk. Before the headers only the per-operation timeouts apply, and httpx
    restarts the read timeout on every socket read, so a server that sends its
    headers slowly is not bounded here. shortcut: the endpoint is set by the
    operator; enforce a wall clock (an async client under a timeout) if it ever
    points at a service the operator does not run.

    Args:
        response: An open streaming response.
        limit: Maximum number of body bytes to buffer.
        deadline: ``time.monotonic()`` value after which reading stops.

    Returns:
        The decoded body.

    Raises:
        _ResponseTooLarge: As soon as the body passes ``limit``. The enclosing
            ``with`` block closes the connection, so the rest is never read.
        httpx.ReadTimeout: When the body is still arriving after ``deadline``.
    """
    chunks: list[bytes] = []
    total = 0
    if time.monotonic() > deadline:
        raise httpx.ReadTimeout("OoPS! response headers arrived after the time budget")
    for chunk in response.iter_raw():
        total += len(chunk)
        if total > limit:
            raise _ResponseTooLarge(limit)
        if time.monotonic() > deadline:
            raise httpx.ReadTimeout("OoPS! response body exceeded its time budget")
        chunks.append(chunk)
    # Decode as resp.text and resp.json() did: response.encoding falls back to UTF-8
    # for a charset Python does not know, and a UTF-8 byte order mark is dropped.
    encoding = response.encoding or "utf-8"
    if codecs.lookup(encoding).name == "utf-8":
        encoding = "utf-8-sig"
    return b"".join(chunks).decode(encoding, errors="replace")


class OoPSValidator(OntologyValidator):
    """Check ontology against OoPS! (OntOlogy Pitfall Scanner).

    Opt-in: the scan sends the serialised ontology (class and property names,
    labels, comments and other literals) to the configured endpoint, so it runs
    only when ``OOPS_ENDPOINT`` is set. There is deliberately no built-in default
    endpoint — a deployment must never transmit its schema to a third party
    without the operator choosing to.
    """

    def validate(self, graph: Graph, **kwargs) -> list[ValidationFinding]:
        """Submit the ontology to the OoPS! pitfall scanner and map pitfalls to findings.

        Strips ``owl:imports`` and posts the RDF/XML serialization to the OoPS!
        REST endpoint named by ``OOPS_ENDPOINT``, parsing either the XML or JSON
        response shape. With no endpoint configured, makes no request. The call
        uses the ``OOPS_TIMEOUT_SECONDS`` timeout (default 120 s), and the response
        is streamed under ``MAX_OOPS_RESPONSE_BYTES``.

        Args:
            graph: The ontology graph to scan.
            **kwargs: Unused; accepted for interface compatibility.

        Returns:
            A finding per detected pitfall (warning for IMPORTANT/CRITICAL, else
            info), or a single info finding when no endpoint is configured, the
            response is too large, or the service is unavailable or errors.
        """
        endpoint = os.getenv("OOPS_ENDPOINT", "").strip()
        if not endpoint:
            return [
                ValidationFinding(
                    validator="oops",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="OOPS_NOT_CONFIGURED",
                    message=(
                        "OoPS! pitfall scan is off — no endpoint is configured, so the ontology was not sent "
                        "anywhere. Set OOPS_ENDPOINT (deploy context oops_endpoint) to an OoPS! REST endpoint "
                        "to enable it."
                    ),
                )
            ]

        findings = []
        # Strip owl:imports to prevent OoPS from trying to fetch remote ontologies.
        clean = Graph()
        for t in graph:
            if t[1] != OWL.imports:
                clean.add(t)
        rdfxml = clean.serialize(format="xml")

        try:
            xml_payload = (
                '<?xml version="1.0" encoding="UTF-8"?>\n'
                "<OOPSRequest>\n"
                "<OntologyUrl></OntologyUrl>\n"
                f"<OntologyContent><![CDATA[{rdfxml}]]></OntologyContent>\n"
                "<Pitfalls></Pitfalls>\n"
                "<OutputFormat></OutputFormat>\n"
                "</OOPSRequest>"
            )
            timeout_seconds = _oops_timeout_seconds()
            # One budget for the whole call, started before the request is sent.
            deadline = time.monotonic() + timeout_seconds
            with (
                httpx.Client(timeout=timeout_seconds) as client,
                client.stream(
                    "POST",
                    endpoint,
                    content=xml_payload,
                    headers={"Content-Type": "application/xml", "Accept-Encoding": "identity"},
                ) as resp,
            ):
                resp.raise_for_status()
                encoding = resp.headers.get("content-encoding", "").strip().lower()
                if encoding not in ("", "identity"):
                    # The cap counts bytes as received, so a compressed body is
                    # refused here rather than expanded or misparsed.
                    raise ValueError(f"the response is {encoding}-encoded, but identity was requested")
                text = _read_capped(resp, MAX_OOPS_RESPONSE_BYTES, deadline).strip()

            # OoPS may return XML despite requesting JSON
            if text.startswith("<"):
                root = safe_fromstring(text)
                for pf_group in root.findall(".//pitfalls"):
                    for pf_el in pf_group:
                        code = pf_el.tag
                        info = pf_el.find("info")
                        title = info.findtext("title", "Unknown pitfall") if info else "Unknown pitfall"
                        importance = info.findtext("importance", "MINOR") if info else "MINOR"
                        resources = [r.text for r in pf_el.findall(".//uri") if r.text]
                        sev = Severity.warning if importance in ("IMPORTANT", "CRITICAL") else Severity.info
                        affected = ", ".join(f"<{u}>" for u in resources[:5])
                        if len(resources) > 5:
                            affected += f" (+{len(resources) - 5} more)"
                        msg = f"{code}: {title}"
                        if affected:
                            msg += f" — {affected}"
                        findings.append(
                            ValidationFinding(
                                validator="oops",
                                tier=ValidationTier.tier3_review,
                                severity=sev,
                                code=f"OOPS_{code}",
                                message=msg,
                                subject=resources[0] if resources else None,
                            )
                        )
            else:
                # json.loads over the capped body rather than resp.json(), so the
                # size cap applies to the JSON shape too.
                data = json.loads(text)
                pitfalls = data.get("pitfalls", {})
                for code, instances in pitfalls.items():
                    for pf in instances:
                        info = pf.get("info", {})
                        importance = info.get("importance", "MINOR")
                        title = info.get("title", "Unknown pitfall")
                        resources = [r.get("uri", "") for r in pf.get("resources", []) if r.get("uri")]
                        sev = Severity.warning if importance in ("IMPORTANT", "CRITICAL") else Severity.info
                        affected_str = ", ".join(f"<{u}>" for u in resources[:5])
                        if len(resources) > 5:
                            affected_str += f" (+{len(resources) - 5} more)"
                        msg = f"{code}: {title}"
                        if affected_str:
                            msg += f" — {affected_str}"
                        findings.append(
                            ValidationFinding(
                                validator="oops",
                                tier=ValidationTier.tier3_review,
                                severity=sev,
                                code=f"OOPS_{code}",
                                message=msg,
                                subject=resources[0] if resources else None,
                            )
                        )

        except _ResponseTooLarge:
            _log.warning("oops_response_too_large limit_bytes=%d", MAX_OOPS_RESPONSE_BYTES)
            return [
                ValidationFinding(
                    validator="oops",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="OOPS_RESPONSE_TOO_LARGE",
                    message=(
                        f"OoPS! response exceeded {MAX_OOPS_RESPONSE_BYTES} bytes and was discarded "
                        "— skipping pitfall scan"
                    ),
                    details={"limit_bytes": MAX_OOPS_RESPONSE_BYTES},
                )
            ]
        except httpx.HTTPError:
            findings.append(
                ValidationFinding(
                    validator="oops",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="OOPS_UNAVAILABLE",
                    message="OoPS! service unavailable — skipping pitfall scan",
                )
            )
        except Exception as e:
            findings.append(
                ValidationFinding(
                    validator="oops",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="OOPS_ERROR",
                    message=f"OoPS! check failed: {e}",
                )
            )
        return findings


class LabelCompletenessValidator(OntologyValidator):
    """Flag classes and properties missing rdfs:label or rdfs:comment."""

    def validate(self, graph: Graph, **kwargs) -> list[ValidationFinding]:
        """Report classes and properties lacking an ``rdfs:label`` or ``rdfs:comment``.

        Args:
            graph: The ontology graph to inspect for documentation completeness.
            **kwargs: Unused; accepted for interface compatibility.

        Returns:
            An info finding per entity missing a label and per entity missing a
            comment; empty when every class and property is documented.
        """
        findings = []
        for entity_type, type_name in [
            (OWL.Class, "Class"),
            (OWL.ObjectProperty, "ObjectProperty"),
            (OWL.DatatypeProperty, "DatatypeProperty"),
        ]:
            for s in graph.subjects(RDF.type, entity_type):
                if not isinstance(s, URIRef):
                    continue
                labels = list(graph.objects(s, RDFS.label))
                comments = list(graph.objects(s, RDFS.comment))
                if not labels:
                    findings.append(
                        ValidationFinding(
                            validator="label_completeness",
                            tier=ValidationTier.tier3_review,
                            severity=Severity.info,
                            code="MISSING_LABEL",
                            message=f"{type_name} <{s}> is missing rdfs:label",
                            subject=str(s),
                        )
                    )
                if not comments:
                    findings.append(
                        ValidationFinding(
                            validator="label_completeness",
                            tier=ValidationTier.tier3_review,
                            severity=Severity.info,
                            code="MISSING_COMMENT",
                            message=f"{type_name} <{s}> is missing rdfs:comment",
                            subject=str(s),
                        )
                    )
        return findings


class CompetencyQuestionValidator(OntologyValidator):
    """Evaluate whether the ontology can answer a set of competency questions.

    Stub for MVP — future: use LLM to decompose questions into SPARQL,
    check if the ontology's TBox can support each query pattern.
    """

    def validate(self, graph: Graph, **kwargs) -> list[ValidationFinding]:
        """Emit a not-yet-evaluable finding per supplied competency question (MVP stub).

        Args:
            graph: The ontology graph (unused by the current stub).
            **kwargs: Expects ``competency_questions`` (list); returns no findings
                when it is absent or empty.

        Returns:
            An info ``CQ_NOT_EVALUATED`` finding for each competency question.
        """
        questions = kwargs.get("competency_questions", [])
        if not questions:
            return []

        findings = []
        for q in questions:
            findings.append(
                ValidationFinding(
                    validator="competency_questions",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="CQ_NOT_EVALUATED",
                    message=f"Competency question not yet evaluable: {q}",
                    details={"question": q},
                )
            )
        return findings


class AmbiguousMatchValidator(OntologyValidator):
    """Flag concepts with skos:relatedMatch — ambiguous alignments needing human review."""

    def validate(self, graph: Graph, **kwargs) -> list[ValidationFinding]:
        """Report each ``skos:relatedMatch`` alignment as an ambiguous match for review.

        Reads any attached float-typed confidence annotation to include in the
        finding message.

        Args:
            graph: The ontology graph to scan for ambiguous alignments.
            **kwargs: Unused; accepted for interface compatibility.

        Returns:
            An info finding per ``skos:relatedMatch`` edge; empty when none exist.
        """
        findings = []
        for s, _, o in graph.triples((None, SKOS.relatedMatch, None)):
            if not isinstance(s, URIRef):
                continue
            # Try to read the confidence annotation
            conf = None
            for _, _, v in graph.triples((s, None, None)):
                if isinstance(v, Literal) and v.datatype == XSD.float:
                    conf = float(v)
                    break
            msg = f"Ambiguous match to <{o}>"
            if conf is not None:
                msg += f" (confidence: {conf:.3f})"
            findings.append(
                ValidationFinding(
                    validator="ambiguous_match",
                    tier=ValidationTier.tier3_review,
                    severity=Severity.info,
                    code="AMBIGUOUS_MATCH",
                    message=msg,
                    subject=str(s),
                    details={"candidate": str(o), "confidence": conf},
                )
            )
        return findings
