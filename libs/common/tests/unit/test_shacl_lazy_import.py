# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The coa_common.shacl package must not force pyshacl/RE2 on importers that only
need the lightweight SPARQL-text helpers in coa_common.sparql.

coa_serve.query_utils (on the metric EvaluateMetrics path) imports
coa_common.sparql. A Lambda bundle that runs metric evaluation but never
SHACL validation does not ship pyshacl or google-re2 (RE2). When the package
__init__ eagerly imported the validator core, importing the SPARQL helpers pulled those
wheels and raised ModuleNotFoundError on the bundle, surfacing as an API Gateway
5xx on every route that reached query_utils. The import of the helpers must
therefore work with pyshacl and RE2 absent, and must not drag them in when they
are present.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap

import coa_common.shacl as shacl
import pytest

pytestmark = pytest.mark.unit


def _run_in_fresh_interpreter(body: str) -> subprocess.CompletedProcess[str]:
    """Run ``body`` in a new interpreter so import state is produced by the code under
    test, not by other tests in this process that already imported the validator core."""
    return subprocess.run(
        [sys.executable, "-c", textwrap.dedent(body)],
        capture_output=True,
        text=True,
        check=False,
    )


def _run_with_shacl_runtime_blocked(body: str) -> subprocess.CompletedProcess[str]:
    """Run ``body`` in a fresh interpreter where pyshacl and re2 cannot be imported,
    reproducing the metric-service bundle where those wheels are absent."""
    preamble = textwrap.dedent(
        """
        import importlib
        import importlib.abc
        import sys

        _BLOCKED = {"pyshacl", "re2"}

        class _Blocker(importlib.abc.MetaPathFinder):
            def find_spec(self, name, path, target=None):
                if name.split(".")[0] in _BLOCKED:
                    raise ModuleNotFoundError(f"blocked for test: {name}")
                return None

        sys.meta_path.insert(0, _Blocker())
        """
    )
    return subprocess.run(
        [sys.executable, "-c", preamble + textwrap.dedent(body)],
        capture_output=True,
        text=True,
        check=False,
    )


def test_sparql_helpers_import_without_pyshacl_or_re2():
    """The exact import coa_serve.query_utils does must succeed when the SHACL runtime
    deps are not installed -- the metric-service bundle scenario that caused the 5xx."""
    body = """
        from coa_common.sparql import (
            SPARQL_PREFIXES,
            graph_scoped_body,
            named_graphs_sparql,
            safe_graph_iris,
        )
        print("OK")
    """
    result = _run_with_shacl_runtime_blocked(body)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "OK" in result.stdout


def test_importing_sparql_helpers_does_not_pull_in_shacl_runtime():
    """With the wheels present, importing the package and the SPARQL-text helpers must
    not eagerly import pyshacl or re2. This assertion can fail on its own if an eager
    import creeps back into the package __init__ or _sparql, which the blocked-import
    test above cannot catch (a blocked import raises before reaching sys.modules)."""
    body = """
        import sys
        import coa_common.shacl            # package __init__ must stay lazy
        import coa_common.sparql            # the helper module query_utils imports
        leaked = [m for m in ("pyshacl", "re2") if m in sys.modules]
        assert not leaked, f"eagerly imported: {leaked}"
        print("OK")
    """
    result = _run_in_fresh_interpreter(body)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "OK" in result.stdout


@pytest.mark.parametrize(
    "import_stmt",
    [
        "import coa_common.shacl.runtime_validator",
        "import coa_common.shacl.plugins",
        "import coa_common.shacl.shape_source",
        "import coa_common.shacl; coa_common.shacl.RuntimeShaclValidator",
    ],
)
def test_importing_validator_core_installs_engine_guards(import_stmt):
    """Each core entry point must install the engine guards on import. Run in a fresh
    interpreter: run together in-process the guards are already up from another test, so
    an in-process check would pass even if the import no longer installs them."""
    body = f"""
        {import_stmt}
        from coa_common.shacl.safety import engine_guards_active
        assert engine_guards_active(), "guards not installed by {import_stmt!r}"
        print("OK")
    """
    result = _run_in_fresh_interpreter(body)
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    assert "OK" in result.stdout


def test_all_matches_lazy_exports():
    """__all__ is derived from _LAZY_EXPORTS, so the two can never drift; this guards a
    revert to a hand-written __all__ that would desync import * / dir() from the map."""
    assert set(shacl.__all__) == set(shacl._LAZY_EXPORTS)


@pytest.mark.parametrize("name", sorted(shacl.__all__))
def test_every_public_name_resolves(name):
    """Every name in the export map resolves lazily -- catches a typo or a later rename
    in a submodule (e.g. parse_constraint_shapes -> _parse_and_index) that would
    otherwise only fail at first runtime access rather than at import."""
    assert getattr(shacl, name) is not None


def test_unknown_attribute_raises_attributeerror():
    """An unknown name must raise AttributeError, which hasattr() and mock patching rely on."""
    with pytest.raises(AttributeError):
        shacl.does_not_exist  # noqa: B018
