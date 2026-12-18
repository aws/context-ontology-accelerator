# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The synthetic affinity graph as Neptune load files (step 4).

From graph.nt (the 1476 triples of graph.trig's one named graph, lexical forms kept), write affinity.nq (N-Quads, for
the Neptune bulk loader) and affinity-insert.rq (one SPARQL 1.1 INSERT DATA into the named graph). Both put every
triple in the catalog's graph <https://example.test/affinity/graph>, the graph the compiled queries read. Standard
library only; lines sorted, so the output is deterministic.

Usage: python3 -I neptune_load.py <graph.nt> <output dir>
"""

import sys
from pathlib import Path

GRAPH = "https://example.test/affinity/graph"


def triples(path: str) -> list[str]:
    """The N-Triples statements of graph.nt, sorted, without their final dot."""
    lines = sorted(line for line in Path(path).read_text(encoding="ascii").splitlines() if line.strip())
    if not all(line.endswith(" .") and line.startswith("<") for line in lines):
        raise SystemExit("graph.nt holds a line that is not one N-Triples statement")
    return [line[: -len(" .")] for line in lines]


def main() -> None:
    """Write affinity.nq and affinity-insert.rq."""
    source, out = sys.argv[1:3]
    statements = triples(source)
    directory = Path(out)
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "affinity.nq").write_text("".join(f"{s} <{GRAPH}> .\n" for s in statements), encoding="ascii")
    body = "".join(f"    {s} .\n" for s in statements)
    insert = f"INSERT DATA {{\n  GRAPH <{GRAPH}> {{\n{body}  }}\n}}\n"
    (directory / "affinity-insert.rq").write_text(insert, encoding="ascii")


if __name__ == "__main__":
    main()
