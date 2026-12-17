# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The aggregate table: each Trino aggregate as one row of properties (``aggregates.tsv``).

A layer reads an aggregate's properties, never its name: what it takes (``input``; ``fact`` counts the facts
themselves and reads no field), what it returns (``result``), whether its answer is exact (``exact``: no only for an
approximation algorithm such as the approx_* sketches; a ``double`` result is an exact computation in floating point,
decoded like AVG over doubles), how partial answers combine (``combine``: additive, ratio, extreme, distinct or
holistic, never pre-aggregated), its graph measure name (``graph``, "-" when the graph has none) and whether the
governed model serves it today (``served``). Columns:
name, trino (its spelling), args, input, result, exact, combine, graph, served.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

TABLE_PATH = Path(__file__).with_name("aggregates.tsv")
COLUMNS = ("name", "trino", "args", "input", "result", "exact", "combine", "graph", "served")
INPUTS = frozenset({"fact", "any", "key", "numeric", "ordered", "boolean", "integer"})
RESULTS = frozenset({"input", "integer", "decimal", "double", "boolean", "binary", "array", "string", "map"})
COMBINES = frozenset({"additive", "ratio", "extreme", "distinct", "holistic"})
GRAPH_NAMES = frozenset({"COUNT_FACTS", "COUNT_DISTINCT", "SUM", "AVG", "MIN", "MAX"})
FLAGS = {"yes": True, "no": False}
SCALAR_RESULTS = frozenset({"input", "integer", "decimal", "double", "boolean"})


class AggregateTableError(ValueError):
    """A row of the aggregate table is malformed; the message names its line."""


@dataclass(frozen=True)
class Aggregate:
    """One aggregate's properties."""

    name: str
    trino: str
    args: int
    input: str
    result: str
    exact: bool
    combine: str
    graph: str | None
    served: bool

    @property
    def counts_facts(self) -> bool:
        """It counts the facts themselves and reads no field."""
        return self.input == "fact"

    @property
    def arithmetic(self) -> bool:
        """It does arithmetic on its values, so an inexact input type makes an inexact answer."""
        return self.input == "numeric"

    @property
    def distinct(self) -> bool:
        """It counts distinct values."""
        return self.combine == "distinct"

    @property
    def ratio(self) -> bool:
        """It is divided from an exact sum and count."""
        return self.combine == "ratio"

    @property
    def summed(self) -> bool:
        """Its partial answers add up, a ratio's sum and count included."""
        return self.combine in {"additive", "ratio"}

    @property
    def one_column(self) -> bool:
        """It reads one numeric or boolean column exactly into one scalar value, as a fragment measure declares."""
        return self.args == 1 and self.exact and self.input in {"numeric", "boolean"} and self.result in SCALAR_RESULTS

    @property
    def served_everywhere(self) -> bool:
        """Both engines serve it: SQL, and the graph under its graph name."""
        return self.served and self.graph is not None


def _one_of(line: int, column: str, value: str, allowed: frozenset[str]) -> str:
    if value not in allowed:
        raise AggregateTableError(f"line {line}: {column} {value!r} is not one of {sorted(allowed)}")
    return value


def _flag(line: int, column: str, value: str) -> bool:
    return FLAGS[_one_of(line, column, value, frozenset(FLAGS))]


def _row(line: int, cells: list[str]) -> Aggregate:
    if len(cells) != len(COLUMNS):
        raise AggregateTableError(f"line {line}: {len(cells)} columns, expected {len(COLUMNS)}")
    if empty := next((c for c, v in zip(COLUMNS, cells, strict=True) if not v), None):
        raise AggregateTableError(f"line {line}: empty {empty}")
    name, trino, args, given, result, exact, combine, graph, served = cells
    if not args.isdigit() or int(args) < 1:
        raise AggregateTableError(f"line {line}: args {args!r} is not a positive whole number")
    return Aggregate(
        name=name,
        trino=trino,
        args=int(args),
        input=_one_of(line, "input", given, INPUTS),
        result=_one_of(line, "result", result, RESULTS),
        exact=_flag(line, "exact", exact),
        combine=_one_of(line, "combine", combine, COMBINES),
        graph=None if graph == "-" else _one_of(line, "graph", graph, GRAPH_NAMES),
        served=_flag(line, "served", served),
    )


def load_table(path: Path = TABLE_PATH) -> dict[str, Aggregate]:
    """Every row of ``path`` by name; a malformed row raises ``AggregateTableError`` naming its line."""
    if not (rows := path.read_text(encoding="utf-8").splitlines()):
        raise AggregateTableError(f"{path.name}: the table is empty")
    header, *lines = rows
    if tuple(header.split("\t")) != COLUMNS:
        raise AggregateTableError(f"line 1: header must be {'/'.join(COLUMNS)}")
    table: dict[str, Aggregate] = {}
    for line, text in enumerate(lines, start=2):
        row = _row(line, text.split("\t"))
        if row.name in table:
            raise AggregateTableError(f"line {line}: {row.name} is listed twice")
        table[row.name] = row
    if sum(1 for row in table.values() if row.served and row.distinct) != 1:
        raise AggregateTableError(f"{path.name}: exactly one served row must count distinct values")
    return table


TABLE = load_table()


def served() -> frozenset[str]:
    """The aggregates the governed model serves."""
    return frozenset(name for name, row in TABLE.items() if row.served)
