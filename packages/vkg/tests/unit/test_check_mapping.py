# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for check-mapping.py — the container's own pre-start mapping check.

The entrypoint runs this before Ontop so the file Ontop loads is a graph that was
screened for an ``rr:sqlQuery`` view and for ``rr:tableName`` literals that are
not SQL identifier paths. It is a
standalone script (the container installs only ``requirements.txt``, not
``coa-common``), so its identifier screen is a copy of
``coa_common.constants.normalize_sql_ident_path`` — the parity test below pins
the two together so they cannot drift.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PACKAGE = Path(__file__).resolve().parents[2]
_CHECKER = _PACKAGE / "check-mapping.py"


def _load_checker():
    spec = importlib.util.spec_from_file_location("vkg_check_mapping", _CHECKER)
    mod = importlib.util.module_from_spec(spec)
    assert spec and spec.loader
    spec.loader.exec_module(mod)
    return mod


_cm = _load_checker()

_RR = "@prefix rr: <http://www.w3.org/ns/r2rml#> .\n"
_GOOD = _RR + '<#g> rr:logicalTable [ rr:tableName "orders" ] .\n'
_VIEW = _RR + '<#v> rr:logicalTable [ rr:sqlQuery """SELECT FILE_READ(\'/etc/hostname\')""" ] .\n'
_BAD_TABLE = _RR + '<#b> rr:logicalTable [ rr:tableName "x; CREATE ALIAS a AS $$ y $$; --" ] .\n'


def _run_cli(tmp_path: Path, mapping: str | None, *, raw: str | None = None) -> subprocess.CompletedProcess:
    src = tmp_path / "mappings.r2rml"
    src.write_text(raw if raw is not None else (mapping or ""))
    out = tmp_path / "checked.ttl"
    return subprocess.run(
        [sys.executable, str(_CHECKER), str(src), str(out)],
        capture_output=True,
        text=True,
    )


class TestCliExitCodes:
    def test_good_mapping_passes_and_writes_output(self, tmp_path: Path):
        result = _run_cli(tmp_path, _GOOD)
        assert result.returncode == _cm.EXIT_OK, result.stderr
        out = (tmp_path / "checked.ttl").read_text()
        assert "orders" in out
        # The written file is a parseable, self-contained graph.
        from rdflib import Graph

        Graph().parse(data=out, format="turtle")

    def test_sqlquery_view_is_refused(self, tmp_path: Path):
        result = _run_cli(tmp_path, _VIEW)
        assert result.returncode == _cm.EXIT_SQLQUERY_VIEW
        assert "rr:sqlQuery" in result.stderr
        assert not (tmp_path / "checked.ttl").exists()

    def test_bad_tablename_is_refused(self, tmp_path: Path):
        result = _run_cli(tmp_path, _BAD_TABLE)
        assert result.returncode == _cm.EXIT_BAD_TABLENAME
        assert "not SQL identifier paths" in result.stderr
        assert "CREATE ALIAS" in result.stderr  # names the offending literal
        assert not (tmp_path / "checked.ttl").exists()

    def test_unparseable_is_refused(self, tmp_path: Path):
        result = _run_cli(tmp_path, None, raw="this is not turtle @@@")
        assert result.returncode == _cm.EXIT_UNPARSEABLE
        assert not (tmp_path / "checked.ttl").exists()

    def test_usage_error_without_two_args(self, tmp_path: Path):
        result = subprocess.run([sys.executable, str(_CHECKER)], capture_output=True, text=True)
        assert result.returncode == _cm.EXIT_USAGE


class TestVersionSnapshotNTriples:
    """A deployment copies a version's ``mappings.r2rml`` to ``latest/`` as canonical
    N-Triples (full IRIs, ``_:h`` blank node labels), which is a subset of Turtle, so
    the checker must read that form as well as hand-written Turtle."""

    _NT = (
        "<https://e/m#OrdersMap> <http://www.w3.org/ns/r2rml#logicalTable> _:h1 .\n"
        '_:h1 <http://www.w3.org/ns/r2rml#tableName> "\\"public\\".\\"orders\\"" .\n'
    )
    _NT_VIEW = (
        "<https://e/m#ViewMap> <http://www.w3.org/ns/r2rml#logicalTable> _:h2 .\n"
        "_:h2 <http://www.w3.org/ns/r2rml#sqlQuery> \"SELECT FILE_READ('/etc/hostname')\" .\n"
    )

    def test_passes_and_writes_the_same_graph(self, tmp_path: Path):
        from rdflib import Graph
        from rdflib.compare import isomorphic

        result = _run_cli(tmp_path, self._NT)
        assert result.returncode == _cm.EXIT_OK, result.stderr
        checked = Graph().parse(data=(tmp_path / "checked.ttl").read_text(), format="turtle")
        assert isomorphic(checked, Graph().parse(data=self._NT, format="nt"))

    def test_view_is_refused(self, tmp_path: Path):
        result = _run_cli(tmp_path, self._NT_VIEW)
        assert result.returncode == _cm.EXIT_SQLQUERY_VIEW
        assert not (tmp_path / "checked.ttl").exists()


class TestCheckGraph:
    def _g(self, turtle: str):
        from rdflib import Graph

        g = Graph()
        g.parse(data=turtle, format="turtle")
        return g

    def test_good_returns_ok(self):
        code, _ = _cm.check_graph(self._g(_GOOD))
        assert code == _cm.EXIT_OK

    def test_view_returns_sqlquery_code(self):
        code, _ = _cm.check_graph(self._g(_VIEW))
        assert code == _cm.EXIT_SQLQUERY_VIEW

    def test_bad_tablename_returns_tablename_code(self):
        code, _ = _cm.check_graph(self._g(_BAD_TABLE))
        assert code == _cm.EXIT_BAD_TABLENAME


class TestIdentifierScreenParity:
    """The container's copy of the screen must agree with the library, so a
    mapping the ontology engine accepts is one the container accepts."""

    _LITERALS = [
        "orders",
        '"orders"',
        '"public"."customers"',
        "db.orders",
        '"q1.results"',
        '"we""ird"',
        "x; CREATE ALIAS a AS $$ y $$; --",
        '"a""; CREATE ALIAS X AS $$ y $$; --"',
        "a; DROP TABLE t; --",
        "orders\n",
        '"unterminated',
        "",
        "has space",
        "1leading",
    ]

    @pytest.mark.parametrize("literal", _LITERALS)
    def test_matches_coa_common(self, literal: str):
        from coa_common.constants import normalize_sql_ident_path as lib

        assert _cm.normalize_sql_ident_path(literal) == lib(literal), literal
