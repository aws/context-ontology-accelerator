# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for onboard-demo.sh's federated-connection warm-up (``warm_federated_connection``).

Right after a JDBC source is approved, its Glue managed connection may still be
starting, and every query through the federated catalog fails with
HIVE_METASTORE_ERROR "... wait until connection is ready". The warm-up runs one
metadata query and repeats it while that error persists, so the first demo
question meets a ready connection. It is best effort: anything else only logs.

The functions are extracted from the script and run under the script's own
``set -euo pipefail`` against stubbed ``aws`` and ``api_get`` commands that return
the real response shapes (GetNamespace wraps its body in ``namespace``; GetSource
does not), so no AWS or API call is made.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "onboard-demo.sh"
if not _SCRIPT.exists():
    pytest.skip("scripts/onboard-demo.sh is absent from this checkout", allow_module_level=True)

COLD = (
    "HIVE_METASTORE_ERROR: The connection status for this connection was not found. "
    "Please wait until connection is ready"
)

# The CI unit image has no jq. When it is missing, a stand-in that knows only the two
# filter forms the warm-up uses ("-r .a.b // empty" and "-e .a") goes first on PATH.
_JQ_SHIM = """#!{python}
import json, sys
flag, expr = sys.argv[1], sys.argv[2]
try:
    value = json.load(sys.stdin)
except ValueError:
    sys.exit(5)
for key in expr.split("//")[0].strip().lstrip(".").split("."):
    value = value.get(key) if isinstance(value, dict) else None
if value in (None, "", False):
    sys.exit(1 if flag == "-e" else 0)
print(value if isinstance(value, str) else json.dumps(value))
"""


@pytest.fixture(scope="module")
def path(tmp_path_factory: pytest.TempPathFactory) -> str:
    """A PATH with jq on it: the real one when installed, else the stand-in."""
    base = os.environ.get("PATH", "/usr/bin:/bin")
    if shutil.which("jq"):
        return base
    shim_dir = tmp_path_factory.mktemp("jq")
    shim = shim_dir / "jq"
    shim.write_text(_JQ_SHIM.format(python=sys.executable))
    shim.chmod(0o755)
    return f"{shim_dir}{os.pathsep}{base}"


def _fn(name: str) -> str:
    text = _SCRIPT.read_text(encoding="utf-8")
    match = re.search(rf"^{name}\(\) \{{.*?^\}}", text, re.MULTILINE | re.DOTALL)
    assert match, f"{name}() not found in onboard-demo.sh"
    return match.group(0)


_HARNESS = """
set -euo pipefail
NS=ns-1
WARMUP_ATTEMPTS=4 WARMUP_SLEEP_S=0 WARMUP_POLL_S=0 WARMUP_POLLS=3
CALLS=$(mktemp); STATES=$(mktemp); printf '%s\\n' "$1" > "$STATES"
fake_aws() {
  echo "$*" >> "$CALLS"
  case "$1 $2" in
    # The script calls these in $(...) subshells, so count started queries in the log.
    "athena start-query-execution")
      if [[ -n "${START_FAILS:-}" ]]; then echo "An error occurred (AccessDenied): no start" >&2; return 254; fi
      if [[ -n "${START_PRINTS:-}" ]]; then echo "$START_PRINTS"; return 0; fi
      echo "q$(grep -c start-query-execution "$CALLS")";;
    "athena get-query-execution")
      if [[ -n "${POLL_FAILS:-}" ]]; then echo "An error occurred (AccessDenied): no get" >&2; return 254; fi
      echo "WARNING: a CLI notice on stderr" >&2  # must not be read as the state
      sed -n "$(grep -c start-query-execution "$CALLS")p" "$STATES" | tr '|' '\\t';;
  esac
}
AWS=(fake_aws)
api_get() {
  case "$1" in
    "/namespaces/ns-1/sources/"*) [[ -n "${SOURCE_FAILS:-}" ]] && return 7; printf '%s' "$SOURCE_BODY";;
    "/namespaces/ns-1") printf '%s' "$NAMESPACE_BODY";;
  esac
}
"""


def _run(
    outcomes: list[str],
    *,
    path: str,
    catalog: str = "coadevds_abc123",
    workgroup: str = "coa-dev-ns",
    source_body: str | None = None,
    start_fails: bool = False,
    start_prints: str = "",
    poll_fails: bool = False,
    source_fails: bool = False,
) -> tuple[str, list[str]]:
    """Run the warm-up with each started query ending in the next of ``outcomes``.

    An outcome is ``SUCCEEDED``, ``FAILED|reason`` or empty (still running). Returns
    the script's output and the ``aws athena`` calls it made.
    """
    source = {"sourceId": "src-1", "databaseDetails": {"athenaDataCatalogName": catalog}}
    script = (
        _HARNESS
        + "\n".join(
            _fn(n)
            for n in ("athena_connection_not_ready", "aws_text", "athena_query_outcome", "warm_federated_connection")
        )
        + '\nwarm_federated_connection src-1\necho "---CALLS---"; cat "$CALLS"\n'
    )
    env = {
        **os.environ,
        "PATH": path,
        "SOURCE_BODY": json.dumps(source) if source_body is None else source_body,
        "NAMESPACE_BODY": json.dumps({"namespace": {"athenaWorkgroupName": workgroup}}),
        **({"START_FAILS": "1"} if start_fails else {}),
        **({"START_PRINTS": start_prints} if start_prints else {}),
        **({"POLL_FAILS": "1"} if poll_fails else {}),
        **({"SOURCE_FAILS": "1"} if source_fails else {}),
    }
    proc = subprocess.run(
        ["bash", "-c", script, "bash", "\n".join(outcomes)], capture_output=True, text=True, check=True, env=env
    )
    out, calls = proc.stdout.split("---CALLS---\n")
    return out, [c for c in calls.splitlines() if c]


def _starts(calls: list[str]) -> list[str]:
    return [c for c in calls if c.startswith("athena start-query-execution")]


def test_a_cold_connection_is_queried_again_until_it_is_ready(path):
    out, calls = _run([f"FAILED|{COLD}", f"FAILED|{COLD}", "SUCCEEDED"], path=path)
    assert len(_starts(calls)) == 3
    assert "coadevds_abc123 connection ready" in out
    start = _starts(calls)[0]
    assert "--work-group coa-dev-ns" in start and "Catalog=coadevds_abc123" in start
    assert "SHOW DATABASES IN `coadevds_abc123`" in start


def test_a_ready_connection_needs_one_query(path):
    out, calls = _run(["SUCCEEDED"], path=path)
    assert len(_starts(calls)) == 1 and "connection ready" in out


def test_any_other_failure_stops_the_warm_up_and_onboarding_continues(path):
    out, calls = _run(["FAILED|PERMISSION_DENIED: not authorized"], path=path)
    assert len(_starts(calls)) == 1
    assert "did not succeed" in out


def test_a_connection_that_never_gets_ready_gives_up_after_the_attempts(path):
    out, calls = _run([f"FAILED|{COLD}"] * 6, path=path)
    assert len(_starts(calls)) == 4
    assert "not ready after 4 tries" in out


def test_a_query_that_never_finishes_times_out_and_onboarding_continues(path):
    out, calls = _run([""], path=path)  # still running on every poll
    assert len(_starts(calls)) == 1
    assert "did not succeed (TIMEOUT)" in out


def test_a_start_the_credentials_cannot_make_is_skipped_with_the_aws_error(path):
    out, calls = _run(["SUCCEEDED"], path=path, start_fails=True)
    assert len(_starts(calls)) == 1
    assert "could not start a warm-up query (An error occurred (AccessDenied): no start)" in out


def test_a_poll_the_credentials_cannot_make_ends_at_once_with_the_aws_error(path):
    out, calls = _run(["SUCCEEDED"], path=path, poll_fails=True)
    assert len([c for c in calls if c.startswith("athena get-query-execution")]) == 1  # no minute-long stall
    assert "did not succeed (ERROR:An error occurred (AccessDenied): no get)" in out


@pytest.mark.parametrize("body", ['{"message": "Unauthorized"}', "<html>502 Bad Gateway</html>", ""])
def test_a_failed_source_lookup_is_reported_not_taken_for_not_federated(path, body):
    out, calls = _run(["SUCCEEDED"], path=path, source_body=body)
    assert calls == [] and "could not read source src-1" in out


def test_a_source_lookup_that_cannot_connect_is_reported_and_onboarding_continues(path):
    # curl exits non-zero on a transport error; under set -e that must not end the script.
    out, calls = _run(["SUCCEEDED"], path=path, source_fails=True)
    assert calls == [] and "could not read source src-1" in out


@pytest.mark.parametrize("printed", ["None", " ", "q1 extra"])
def test_a_start_that_returns_no_query_id_is_skipped(path, printed):
    out, calls = _run(["SUCCEEDED"], path=path, start_prints=printed)
    assert len(_starts(calls)) == 1
    assert not [c for c in calls if c.startswith("athena get-query-execution")]
    assert "could not start a warm-up query" in out


def test_a_source_without_a_federated_catalog_is_not_warmed(path):
    out, calls = _run(["SUCCEEDED"], path=path, catalog="")
    assert calls == [] and out == ""


def test_an_unexpected_catalog_name_is_never_sent_to_athena(path):
    out, calls = _run(["SUCCEEDED"], path=path, catalog="x`; DROP")
    assert calls == [] and "unexpected catalog name" in out


def test_a_256_character_catalog_name_is_accepted(path):
    _, calls = _run(["SUCCEEDED"], path=path, catalog="c" * 256)
    assert len(_starts(calls)) == 1


def test_no_workgroup_skips_the_warm_up(path):
    out, calls = _run(["SUCCEEDED"], path=path, workgroup="")
    assert calls == [] and "no Athena workgroup read" in out


def test_an_unexpected_workgroup_name_is_never_sent_to_athena(path):
    out, calls = _run(["SUCCEEDED"], path=path, workgroup="wg --profile x")
    assert calls == [] and "unexpected workgroup name" in out


# The serve retry and the warm-up must agree on which reasons mean "still starting".
_REASONS = [
    COLD,
    "HIVE_METASTORE_ERROR: Please wait until the connection is ready",
    "hive_metastore_error: connection is not ready",
    "  HIVE_METASTORE_ERROR: The connection is not ready",
    "HIVE_METASTORE_ERROR: com.amazonaws.services.glue.model.EntityNotFoundException: "
    "Please wait until connection is ready",
    "HIVE_METASTORE_ERROR: Table 'claims_until the connection is ready' does not exist",
    "HIVE_METASTORE_ERROR: line 1:8: Schema 'wait until connection is ready' does not exist",
    "HIVE_METASTORE_ERROR: Schema 'connection is not ready' does not exist",
    "HIVE_METASTORE_ERROR: Unable to access VPC provided in the connection",
    "INVALID_CAST_ARGUMENT: Cannot cast 'HIVE_METASTORE_ERROR: wait until connection is ready' to INT",
    "INVALID_CAST_ARGUMENT: Cannot cast 'HIVE_METASTORE_ERROR: Please wait until connection is ready' to INT",
    "PERMISSION_DENIED: not authorized",
    "",
]


@pytest.mark.parametrize("reason", _REASONS)
def test_the_warm_up_and_serve_agree_on_a_not_ready_reason(reason):
    """Same verdict from both matchers, with bash run as the script runs it."""
    from coa_serve.clients.athena import _connection_not_ready

    # Under the script's own options and a non-C locale; the bash function is called as a
    # condition, as the script does, and must have run (print yes or no).
    script = (
        "set -euo pipefail\n"
        f"{_fn('athena_connection_not_ready')}\n"
        'if athena_connection_not_ready "$1"; then echo yes; else echo no; fi'
    )
    env = {"PATH": "/usr/bin:/bin", "LC_ALL": "tr_TR.UTF-8", "LANG": "tr_TR.UTF-8"}
    proc = subprocess.run(["bash", "-c", script, "bash", reason], capture_output=True, text=True, env=env, check=True)
    assert proc.stdout.strip() in ("yes", "no"), proc
    assert (proc.stdout.strip() == "yes") == _connection_not_ready(reason)


def test_the_jq_stand_in_reads_the_two_filter_forms(tmp_path_factory):
    """The stand-in used where jq is missing answers like jq for the filters the warm-up uses."""
    shim_dir = tmp_path_factory.mktemp("jqcheck")
    shim = shim_dir / "jq"
    shim.write_text(_JQ_SHIM.format(python=sys.executable))
    shim.chmod(0o755)
    body = json.dumps({"sourceId": "s", "databaseDetails": {"athenaDataCatalogName": "c"}})

    def run(*args: str, stdin: str = body) -> subprocess.CompletedProcess[str]:
        return subprocess.run([str(shim), *args], input=stdin, capture_output=True, text=True)

    assert run("-r", ".databaseDetails.athenaDataCatalogName // empty").stdout == "c\n"
    assert run("-r", ".databaseDetails.missing // empty").stdout == ""
    assert run("-e", ".sourceId").returncode == 0
    assert run("-e", ".sourceId", stdin='{"message": "x"}').returncode == 1
    assert run("-e", ".sourceId", stdin="<html>").returncode != 0


def test_a_phrase_quoted_in_a_name_is_not_the_not_ready_error():
    from coa_serve.clients.athena import _connection_not_ready

    assert not _connection_not_ready("HIVE_METASTORE_ERROR: Schema 'connection is not ready' does not exist")
