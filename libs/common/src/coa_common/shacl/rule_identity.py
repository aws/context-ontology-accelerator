# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Tie each published SHACL shape to the Rule a steward wrote.

A published artifact holds shapes, not rules: nothing in it says which rule a
violated shape came from, so the validation trace could only say "cross-field
rule". At publish, :func:`annotate_rule_shapes` marks every shape a rule
contributes with that rule's id and name. At query time the shape sources read the
marks back (:func:`rule_refs_by_shape`) and the validator reports the rule by name.

Only the rule's name is surfaced, never a shape IRI or a message: the name is text a
steward typed for people to read, while ``sh:message`` can template in row values.

This module imports only rdflib, so the publisher can use it without the validator core.
"""

from __future__ import annotations

import unicodedata
from typing import NamedTuple

from rdflib import RDF, BNode, Graph, Literal, Namespace
from rdflib.term import Node

SH = Namespace("http://www.w3.org/ns/shacl#")
COA = Namespace("http://coa.amazon.com/vocab/coa#")

RULE_ID = COA.ruleId
RULE_NAME = COA.ruleName

# Longest rule name carried on a shape and into the trace.
MAX_RULE_NAME_LENGTH = 120
_UNNAMED = "(unnamed rule)"

# Predicates whose object is another shape: a result can name that nested shape as its
# source, so it carries the rule of the shape that holds it.
_NESTED_SHAPE_PREDICATES = (SH.property, SH.node, SH["not"], SH.qualifiedValueShape)
# A result can also name the check itself as its source (``sh:sourceConstraint``).
_HELD_CHECK_PREDICATES = (SH.sparql, SH.rule)


class RuleRef(NamedTuple):
    """The rule behind a shape: its id and its display name."""

    rule_id: str
    name: str


def clean_rule_name(name: object) -> str:
    """A one-line, bounded rule name: control characters dropped, runs of space collapsed."""
    text = "".join(" " if unicodedata.category(c) in ("Zs", "Zl", "Zp", "Cc") else c for c in str(name or ""))
    text = "".join(c for c in text if unicodedata.category(c) not in ("Cf", "Cs", "Co", "Cn"))
    text = " ".join(text.split())
    if not text:
        return _UNNAMED
    return text if len(text) <= MAX_RULE_NAME_LENGTH else text[: MAX_RULE_NAME_LENGTH - 1].rstrip() + "…"


def rule_sort_key(ref: RuleRef) -> tuple[str, str]:
    """Order rules by name, then id."""
    return (ref.name, ref.rule_id)


def _shape_nodes(g: Graph) -> set[Node]:
    """The shapes a result can name as its source: property shapes and the checks themselves.

    A node shape that holds a check is left out: the compiler names the holder after the class
    (several rules share it), so it could carry only one of their names. Each check is its own
    node and a result names it as its source constraint.
    """
    nodes: set[Node] = set()
    for pred in (*_NESTED_SHAPE_PREDICATES, *_HELD_CHECK_PREDICATES):
        nodes.update(g.objects(None, pred))
    return {n for n in nodes if not isinstance(n, Literal)}


def annotate_rule_shapes(g: Graph, rule_id: str, name: str) -> None:
    """Mark every shape in ``g`` as belonging to the rule; replaces any mark already there.

    A rule's own Turtle may carry ``coa:ruleId`` / ``coa:ruleName`` triples; they are
    removed first so a rule can never claim another rule's name.
    """
    g.remove((None, RULE_ID, None))
    g.remove((None, RULE_NAME, None))
    label = Literal(clean_rule_name(name))
    ident = Literal(rule_id)
    for node in _shape_nodes(g):
        g.add((node, RULE_ID, ident))
        g.add((node, RULE_NAME, label))


def rule_refs_by_shape(g: Graph) -> dict[Node, RuleRef]:
    """The rule of each shape in ``g``, including the shapes nested inside a marked one.

    A node carrying marks of more than one rule (two rules name the same shape) belongs to none
    of them: reporting it under either would put a violation under the wrong rule's name.
    """
    claimed = set(g.subjects(RULE_ID, None))
    marked: dict[Node, RuleRef] = {}
    for node in claimed:
        ids = set(g.objects(node, RULE_ID))
        names = set(g.objects(node, RULE_NAME))
        if len(ids) == 1 and len(names) == 1:
            marked[node] = RuleRef(str(next(iter(ids))), clean_rule_name(next(iter(names))))

    out = dict(marked)
    stack = list(marked)
    while stack:
        node = stack.pop()
        ref = out[node]
        for pred in (*_NESTED_SHAPE_PREDICATES, *_HELD_CHECK_PREDICATES):
            for child in g.objects(node, pred):
                if child in out or child in claimed:
                    continue
                if isinstance(child, BNode) or (child, RDF.type, SH.NodeShape) in g:
                    out[child] = ref
                    stack.append(child)
    return out
