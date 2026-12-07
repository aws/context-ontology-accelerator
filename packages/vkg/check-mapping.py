#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Screen an R2RML mapping before Ontop loads it, and re-emit the checked graph.

The VKG container starts Ontop on whatever mapping sits under the namespace's S3
prefix. Ontop reads an ``rr:sqlQuery`` logical table's SQL and runs part of it
against H2 while it loads the mapping, and an ``rr:tableName`` literal is spliced
into the generated ``schema.sql`` H2 executes — so a mapping is untrusted input
to those H2 sinks. The ontology engine screens the mapping it publishes, but the
container must not depend on that: it is handed a file, not a promise. This is
the container's own check.

Usage::

    check-mapping.py INPUT_R2RML OUTPUT_R2RML

Parses ``INPUT_R2RML`` as Turtle and refuses it (non-zero exit, reason on
stderr) when it:

* cannot be parsed (a mapping whose SQL cannot be read cannot be cleared),
* declares a logical table as an ``rr:sqlQuery`` view, or
* carries an ``rr:tableName`` literal that is not a SQL identifier path.

On success it writes the PARSED graph to ``OUTPUT_R2RML`` as canonical Turtle
(rdflib emits each namespace once, so there is no repeated ``@prefix`` left to
re-scope) and exits 0 — so the file Ontop loads is the graph that was just
checked, not the original text whose ``@prefix`` scoping could differ.

The identifier screen is a self-contained copy of
``coa_common.constants.normalize_sql_ident_path`` (the container installs only
``requirements.txt``, which does not include ``coa-common``). A unit test pins
it to the library's behaviour so the two cannot drift.
"""

from __future__ import annotations

import re
import sys

from rdflib import Graph, Namespace

RR = Namespace("http://www.w3.org/ns/r2rml#")

# Exit codes (distinct so the entrypoint log says which rule failed).
EXIT_OK = 0
EXIT_USAGE = 2
EXIT_UNPARSEABLE = 3
EXIT_SQLQUERY_VIEW = 4
EXIT_BAD_TABLENAME = 5
EXIT_WRITE_FAILED = 6

_BARE_SQL_IDENT = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


def _split_sql_ident_path_raw(literal: str) -> list[str]:
    """Split a SQL name on its UNQUOTED dots, keeping each segment's quotes.

    Mirror of ``coa_common.constants.split_sql_ident_path_raw``.
    """
    parts: list[str] = []
    buf: list[str] = []
    in_quotes = False
    i = 0
    while i < len(literal):
        char = literal[i]
        if char == '"':
            if in_quotes and literal[i + 1 : i + 2] == '"':
                buf.append('""')
                i += 2
                continue
            in_quotes = not in_quotes
            buf.append(char)
        elif char == "." and not in_quotes:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(char)
        i += 1
    parts.append("".join(buf))
    return parts


def normalize_sql_ident_path(literal: str) -> list[str] | None:
    """Return each segment of a SQL name, or ``None`` if it is not a valid path.

    Mirror of ``coa_common.constants.normalize_sql_ident_path`` — kept identical
    so a literal the ontology engine accepted is one this container accepts, and
    vice versa. A line break or NUL is refused because ``load-schema.sh`` matches
    ``schema.sql`` line by line.
    """
    segments: list[str] = []
    for raw in _split_sql_ident_path_raw(literal):
        if raw.startswith('"'):
            inner = raw[1:-1]
            if (
                len(raw) < 3
                or not raw.endswith('"')
                or '"' in inner.replace('""', "")
                or any(c in inner for c in "\n\r\0")
            ):
                return None
            segments.append(raw)
        elif _BARE_SQL_IDENT.fullmatch(raw):
            segments.append(raw)
        else:
            return None
    return segments


def check_graph(graph: Graph) -> tuple[int, str]:
    """Return ``(exit_code, reason)`` for a parsed mapping graph."""
    if set(graph.objects(None, RR.sqlQuery)):
        return (
            EXIT_SQLQUERY_VIEW,
            "mapping declares an rr:sqlQuery logical table (raw SQL Ontop would run against H2); refused",
        )
    bad = sorted({str(o) for o in graph.objects(None, RR.tableName) if normalize_sql_ident_path(str(o)) is None})
    if bad:
        return (
            EXIT_BAD_TABLENAME,
            "mapping declares rr:tableName literal(s) that are not SQL identifier paths: " + "; ".join(bad),
        )
    return (EXIT_OK, "")


def main(argv: list[str]) -> int:
    """CLI: screen ``argv[1]`` and, if it passes, write the checked graph to ``argv[2]``."""
    if len(argv) != 3:
        sys.stderr.write("usage: check-mapping.py INPUT_R2RML OUTPUT_R2RML\n")
        return EXIT_USAGE
    input_path, output_path = argv[1], argv[2]

    graph = Graph()
    try:
        graph.parse(location=input_path, format="turtle")
    except Exception as exc:  # noqa: BLE001 - any parse failure is a refusal
        sys.stderr.write(f"check-mapping: cannot parse {input_path} as Turtle R2RML: {type(exc).__name__}: {exc}\n")
        return EXIT_UNPARSEABLE

    code, reason = check_graph(graph)
    if code != EXIT_OK:
        sys.stderr.write(f"check-mapping: {reason}\n")
        return code

    try:
        # Re-serialise the PARSED graph as canonical Turtle: rdflib emits each
        # namespace binding once, so the written file has no repeated @prefix to
        # re-scope. The file Ontop loads is therefore the graph that was checked,
        # not the original text.
        graph.serialize(destination=output_path, format="turtle")
    except Exception as exc:  # noqa: BLE001
        sys.stderr.write(f"check-mapping: could not write {output_path}: {type(exc).__name__}: {exc}\n")
        return EXIT_WRITE_FAILED
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main(sys.argv))
