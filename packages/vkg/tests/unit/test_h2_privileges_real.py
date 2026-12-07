# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Real-H2 privilege check for Ontop's connection (it must never be the H2 admin ``sa``).

``test_load_schema_privileges.py`` runs ``load-schema.sh`` with a STUB ``java``
and asserts which SQL reaches which H2 user. That proves the generated grants but
not that H2 *enforces* them: no H2 jar is vendored in the repo. This test runs the
SAME bootstrap against a REAL H2 jar via
``tests/container/check_h2_privileges.sh`` and asserts H2 itself refuses the
admin-only sinks on the connection ``ontop.properties`` names, while a ``SELECT``
on a loaded table works.

It runs only when an H2 jar is given in ``H2_JAR`` (and ``java`` is on ``PATH``)
and skips otherwise. The ``vkg-h2-privileges`` CI job runs in the image's Corretto
base, downloads the same SHA-pinned H2 jar the Dockerfile uses, and runs the
script with ``H2_JAR`` set, so the real check runs there even though the unit
suite image has no Java.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

import pytest

_PACKAGE = Path(__file__).resolve().parents[2]
_SCRIPT = _PACKAGE / "tests" / "container" / "check_h2_privileges.sh"

if not _SCRIPT.exists():
    # tests/container/ is stripped from the public mirror (only tests/unit/ ships),
    # so this module cannot run its script there. Skip at collection rather than
    # leave a path that resolves to nothing.
    pytest.skip(
        "tests/container/check_h2_privileges.sh is not shipped to the public mirror",
        allow_module_level=True,
    )

_H2_JAR = os.environ.get("H2_JAR")
if not _H2_JAR:
    _skip_reason: str | None = (
        "H2_JAR is not set (no H2 jar is vendored); run the vkg-h2-privileges CI job or set H2_JAR locally"
    )
elif not Path(_H2_JAR).is_file():
    _skip_reason = f"H2_JAR does not point at a file: {_H2_JAR}"
elif shutil.which("java") is None:
    _skip_reason = "java is not on PATH"
else:
    _skip_reason = None

pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(_skip_reason is not None, reason=_skip_reason or ""),
]


def _run(force_user: str | None = None, entrypoint: str | None = None) -> subprocess.CompletedProcess[str]:
    """Run the container privilege-check script with the real H2 jar."""
    env = dict(os.environ)
    assert _H2_JAR is not None  # guarded by the module skipif
    env["H2_JAR"] = _H2_JAR
    if force_user is not None:
        env["VKG_H2_TEST_FORCE_USER"] = force_user
        env["VKG_H2_TEST_FORCE_PASSWORD"] = ""
    if entrypoint is not None:
        env["ENTRYPOINT"] = entrypoint
    return subprocess.run(
        ["bash", str(_SCRIPT)],
        env=env,
        capture_output=True,
        text=True,
    )


# Labels check_h2_privileges.sh prints for each statement it expects H2 to refuse
# on Ontop's connection; keep in sync with its assert_refused calls. The last
# entry is the write/read split on a loaded table, not an admin-only sink.
_EXPECTED_REFUSED = (
    "CREATE ALIAS",
    "RUNSCRIPT",
    "CALL FILE_READ",
    "CALL FILE_WRITE",
    "CREATE USER",
    "write to a loaded table",
)

# The admin-only sinks alone (every label above except the loaded-table write,
# which `sa`, as admin, may perform). Used to prove each refusal check depends on
# the connecting user.
_ADMIN_ONLY_REFUSED = tuple(label for label in _EXPECTED_REFUSED if label != "write to a loaded table")


def test_ontop_connection_refuses_admin_statements_and_allows_select() -> None:
    """The shipped non-admin config: SELECT works, every admin-only sink is refused."""
    result = _run()
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode == 0, combined
    assert "PASS properties: ontop.properties names VKG_ONTOP, not sa" in result.stdout
    assert "PASS source: entrypoint.sh does not name sa as Ontop's jdbc.user" in result.stdout
    assert "PASS allowed: SELECT on a loaded table" in result.stdout
    for label in _EXPECTED_REFUSED:
        assert f"PASS refused: {label}" in result.stdout, combined
    assert "OK: ontop.properties names a non-admin user" in result.stdout


def test_check_fails_against_the_pre_fix_admin_user() -> None:
    """Pointed at the H2 admin ``sa``, the admin-only sinks are no longer refused,
    so the check must FAIL — proving it genuinely gates the non-admin connection
    rather than passing unconditionally.

    Assert each admin-only sink is reported as run, not refused, as ``sa``
    (``FAIL not refused (rc=0): <label>``), so no single refusal check can pass
    unconditionally — e.g. on a needle mismatch — while the others carry the test.
    """
    result = _run(force_user="sa")
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode != 0, combined
    assert "FAILED:" in result.stdout
    for label in _ADMIN_ONLY_REFUSED:
        assert f"FAIL not refused (rc=0): {label}" in result.stdout, combined


@pytest.mark.parametrize(
    "entrypoint_body",
    [
        # jdbc.user indirects through ONTOP_DB_USER, which names the admin user.
        'ONTOP_DB_USER="sa"\njdbc.user=${ONTOP_DB_USER}\n',
        # jdbc.user names the admin user directly.
        'ONTOP_DB_USER="VKG_ONTOP"\njdbc.user=sa\n',
    ],
    ids=["via-ONTOP_DB_USER", "direct-jdbc.user"],
)
def test_check_fails_when_entrypoint_configures_the_admin_user(tmp_path: Path, entrypoint_body: str) -> None:
    """Reverting entrypoint.sh to connect Ontop as ``sa`` must fail the source check.

    The check reads the effective jdbc.user out of entrypoint.sh (following one
    ${VAR} level), not a user it picks itself, so the regression is caught whether
    ``sa`` is named directly or reached through ONTOP_DB_USER. Without it, the
    real-H2 run below keeps using the script's own non-admin user and the change
    would pass unseen.
    """
    entrypoint = tmp_path / "entrypoint.sh"
    entrypoint.write_text("#!/usr/bin/env bash\n" + entrypoint_body)
    result = _run(entrypoint=str(entrypoint))
    combined = result.stdout + "\n" + result.stderr
    assert result.returncode != 0, combined
    assert "FAIL source: entrypoint.sh configures Ontop to connect as the admin user 'sa'" in result.stdout, combined
