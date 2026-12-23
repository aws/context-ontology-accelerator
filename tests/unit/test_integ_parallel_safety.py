# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Guard the two-phase split that makes the context-manager integ suite `-n`-safe.

`pytest -n 8 --dist loadfile` keeps one file's tests on one worker but still runs
DIFFERENT files concurrently. A test that mutates state ambient to the whole suite
— the integ user's grants — therefore sits inside other files' query windows:
`test_email_keyed_grant_enforcement_integ.py` holds a deny-all grant on the shared
knowledge namespace, and in job 9539493 it passed on gw5 while
`test_tier2_strategies.py` failed on gw4 with `AccessDeniedError` two seconds later.

The fix is a marker plus a serial second phase in CI. Both halves are load-bearing
and neither is self-evident from reading either file alone, so they are pinned here.
The failure this most guards against is not a red pipeline but a GREEN one: get the
two `-m` expressions wrong and the excluded tests simply never run.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CI_FILE = _REPO_ROOT / "ci" / "mainline.yml"
_INTEG_DIR = _REPO_ROOT / "packages" / "context-manager" / "tests" / "integ"
_MARKER = "mutates_ambient_authz"

# `ci/` is not published to the public mirror (see the allowlist in .npmignore).
if not _CI_FILE.exists():
    pytest.skip("ci/ is absent from this checkout (public mirror)", allow_module_level=True)


def _job_script(job: str) -> str:
    """The `script:` body of a GitLab job, up to the next top-level key."""
    match = re.search(rf"^{re.escape(job)}:$.*?(?=^\S)", _CI_FILE.read_text(), re.MULTILINE | re.DOTALL)
    assert match, f"job '{job}' not found in {_CI_FILE.name}"
    return match.group(0)


# The fan-out and the serial phase run as two jobs, each with its own runner cap.
_PHASE_JOBS = ("integ-test-context-manager", "integ-test-context-manager-serial")


def _phases(*jobs: str) -> list[str]:
    """The `-m "..."` selection expression of each pytest phase of *jobs*, in order."""
    return [m for job in jobs or _PHASE_JOBS for m in re.findall(r'-m "([^"]+)"', _job_script(job))]


def test_every_excluded_marker_has_a_phase_that_runs_it() -> None:
    """A `-m "... and not X"` phase must be matched by a phase that selects X.

    Otherwise the deselected tests are silently dropped and the job goes green
    having never run them. The nightly job's phase counts: it is where the
    tests too long for the per-commit job run.
    """
    phases = _phases()
    assert phases, "no -m selection found — integ-test-context-manager was restructured"

    excluded = {m for phase in phases for m in re.findall(r"not\s+(\w+)", phase)}
    assert excluded, f"expected the parallel phase to exclude a serial marker, got {phases}"

    runners = phases + _phases("integ-test-context-manager-nightly")
    for marker in sorted(excluded):
        assert any(re.search(rf"\band {marker}\b", p) for p in runners), (
            f"'{marker}' is excluded from a phase but no phase selects it, so those tests never run. Phases: {runners}"
        )


def test_only_the_marker_excluding_phase_runs_in_parallel() -> None:
    """The serial phase must not carry `-n`, or the split achieves nothing."""
    script = "".join(_job_script(job) for job in _PHASE_JOBS)
    # Split into per-invocation chunks so each `-m` is paired with its own flags.
    invocations = [c for c in re.split(r"uv run pytest", script)[1:]]
    assert len(invocations) >= 2, "expected a parallel phase and a serial phase"

    serial_phases = 0
    for chunk in invocations:
        selection = re.search(r'-m "([^"]+)"', chunk)
        assert selection, f"pytest invocation without a -m selection: {chunk[:120]}"
        parallel = re.search(r"-n\s+\d+", chunk) is not None
        serial_phase = re.search(rf"\band {_MARKER}\b", selection.group(1)) is not None
        serial_phases += serial_phase
        assert not (serial_phase and parallel), (
            f"the phase selecting '{selection.group(1)}' runs with -n; it exists "
            "precisely because those tests cannot run concurrently"
        )
    assert serial_phases == 1, f"expected exactly one phase selecting '{_MARKER}', found {serial_phases}"


# Files that write grants only for per-run users on a namespace they create for themselves, so
# no other worker queries it. They run in the fan-out: the direct-JDBC firewall suite (~22 min)
# in the serial phase pushed it past the runners' 1h cap (job 27289059).
_OWN_NAMESPACE_GRANT_FILES = frozenset({"test_direct_jdbc_function_firewall_integ.py"})


def test_own_namespace_grant_files_still_grant_only_on_their_own_namespace() -> None:
    """An exception holds only while the file creates a fresh namespace and grants on nothing else."""
    for name in sorted(_OWN_NAMESPACE_GRANT_FILES):
        source = (_INTEG_DIR / name).read_text()
        assert re.search(r"find_or_create_namespace\([^)]*uuid\.uuid4\(\)", source, re.DOTALL), (
            f"{name} no longer creates a per-run namespace, so its grants are ambient: mark it {_MARKER}"
        )
        assert "knowledge_namespace" not in source and "_KNOWLEDGE_NAMESPACE" not in source, (
            f"{name} now touches the shared knowledge namespace: mark it {_MARKER}"
        )


def _writes_grants(source: str) -> bool:
    return "/grants" in source and ("requests.post" in source or "tableAllowlist" in source)


# The ways the integ tests name the shared integ user: its stored credentials (the secret and
# fixtures' two readers of it) or fixtures' constant for its username. Not the address itself:
# files that only create a namespace pass it as the namespace's owner.
_INTEG_USER_REFS = ("INTEG_SECRET_ARN", "_get_credentials(", "_integ_creds(", "_INTEG_USERNAME")


def _grants_integ_user(source: str) -> bool:
    """Whether a grant-writing file can grant the shared integ user: it names that user."""
    return any(ref in source for ref in _INTEG_USER_REFS)


_UNMARKED_INTEG_USER_GRANT = "unmarked integ-user grant"
_NO_OWN_GRANTEE = "no user of its own to grant"


def _serial_rule_violation(name: str, source: str) -> str | None:
    """Why a test file breaks the rule in the test below, or None."""
    if not _writes_grants(source) or _MARKER in source or name in _OWN_NAMESPACE_GRANT_FILES:
        return None
    if _grants_integ_user(source):
        return _UNMARKED_INTEG_USER_GRANT
    if "_upsert_cognito_user(" not in source:
        return _NO_OWN_GRANTEE
    return None


# The files that grant the shared integ user today. The rule below finds them by how they name
# that user, so this pins that it still does; drop a file here once it grants a user of its own instead.
_INTEG_USER_GRANT_FILES = frozenset(
    {
        "test_deep_reasoning_hidden_metric_integ.py",
        "test_email_keyed_grant_enforcement_integ.py",
        "test_trace_table_allowlist_integ.py",
    }
)


def test_grant_mutating_integ_tests_are_marked_serial() -> None:
    """A file that grants the shared integ user must carry the marker that keeps it out of the fan-out.

    Every fan-out test calls as the integ user, so a grant on it (deny-all, one table, no
    metrics) changes what other workers' queries return. A grant to a user the file creates
    for itself changes only that user's queries, because a grant applies to the caller it
    names, so those files run in the fan-out. Any other grant-writing file must therefore
    be marked, create the users it grants to, or grant only on a namespace of its own.
    """
    found: dict[str, list[str]] = {_UNMARKED_INTEG_USER_GRANT: [], _NO_OWN_GRANTEE: []}
    for path in sorted(_INTEG_DIR.glob("test_*.py")):
        if violation := _serial_rule_violation(path.name, path.read_text()):
            found[violation].append(path.name)
    unmarked, unknown_grantee = found[_UNMARKED_INTEG_USER_GRANT], found[_NO_OWN_GRANTEE]

    assert not unmarked, (
        f"{unmarked} grant the integ user but are not marked `pytest.mark.{_MARKER}`, so they "
        "run inside the parallel fan-out and will deny other workers' queries at random."
    )
    assert not unknown_grantee, (
        f"{unknown_grantee} write grants but create no user to grant them to, so they may grant "
        f"the integ user: grant a user the file creates, or mark it `pytest.mark.{_MARKER}`."
    )


def test_integ_user_grant_files_are_still_recognised() -> None:
    for name in sorted(_INTEG_USER_GRANT_FILES):
        source = (_INTEG_DIR / name).read_text()
        assert _writes_grants(source) and _grants_integ_user(source), (
            f"{name} no longer looks like it grants the integ user, so the rule above can't see such files"
        )
        assert _MARKER in source, f"{name} grants the integ user: it must stay marked `pytest.mark.{_MARKER}`"


_GRANT = 'requests.post(f"{api}/namespaces/{ns}/grants", json={"principalId": user})\n'
_OWN_USER = '_upsert_cognito_user(cognito, pool, user, password, "Users")\n'


@pytest.mark.parametrize(
    ("source", "violation"),
    [
        pytest.param(_GRANT + _OWN_USER, None, id="own-users-only"),
        pytest.param("creds = _integ_creds()\n", None, id="no-grants"),
        pytest.param(_GRANT + "creds = _integ_creds()\n" + f"pytest.mark.{_MARKER}\n", None, id="marked"),
        *(
            pytest.param(_GRANT + _OWN_USER + line, _UNMARKED_INTEG_USER_GRANT, id=f"own-user-plus-{name}")
            for name, line in (
                ("secret-arn", 'arn = os.environ["INTEG_SECRET_ARN"]\n'),
                ("get-credentials", "creds = _shared._get_credentials(arn)\n"),
                ("integ-creds", "creds = _shared._integ_creds()\n"),
                ("integ-username", "user = _shared._INTEG_USERNAME\n"),
            )
        ),
        pytest.param(_GRANT, _NO_OWN_GRANTEE, id="no-user-of-its-own"),
    ],
)
def test_serial_rule_on_made_up_sources(source: str, violation: str | None) -> None:
    assert _serial_rule_violation("test_made_up_integ.py", source) == violation


# ---------------------------------------------------------------------------
# Namespace-bound credential secret copies
# ---------------------------------------------------------------------------


def _fixtures_module():
    """Load tests/integ/fixtures.py by path (it is not an installed package)."""
    path = _REPO_ROOT / "tests" / "integ" / "fixtures.py"
    spec = importlib.util.spec_from_file_location("integ_fixtures_under_test", path)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _bound_secret_name(monkeypatch, worker: str | None) -> str:
    """Name `bind_secret_to_namespace` would give its copy, under *worker*."""
    fx = _fixtures_module()
    if worker is None:
        monkeypatch.delenv("PYTEST_XDIST_WORKER", raising=False)
    else:
        monkeypatch.setenv("PYTEST_XDIST_WORKER", worker)

    sm = MagicMock()
    sm.get_secret_value.return_value = {"SecretString": '{"username": "u", "password": "p"}'}
    sm.create_secret.return_value = {"ARN": "arn:aws:secretsmanager:us-east-1:1:secret:copy-AbCdEf"}
    sm.exceptions = SimpleNamespace(ResourceExistsException=type("E", (Exception,), {}))
    monkeypatch.setattr(fx.boto3, "client", lambda *a, **k: sm)

    fx.bind_secret_to_namespace(
        "arn:aws:secretsmanager:us-east-1:1:secret:integ/db-XyZ123",
        "550e8400-e29b-41d4-a716-446655440000",
    )
    return sm.create_secret.call_args.kwargs["Name"]


def test_bound_secret_copies_are_scoped_per_xdist_worker(monkeypatch) -> None:
    """Two workers must not share one copy of a namespace-bound credential secret.

    Every xdist worker is its own pytest session, so each runs the session-scoped
    `ns_bound_secret` teardown independently. Several workers share the ONE fixed
    sources namespace, so a copy name keyed only on (namespace, source secret)
    hands them all the same secret — and the first worker to finish force-deletes
    it while the others are still scanning. The recreated copy gets a fresh ARN
    suffix, so an already-registered source then fails GetSecretValue as
    AccessDenied (the reader's grant is conditioned on a tag a nonexistent secret
    cannot carry), which is what broke
    test_snowflake_federated_catalog_exposes_databases in job 10838590.
    """
    gw0 = _bound_secret_name(monkeypatch, "gw0")
    gw1 = _bound_secret_name(monkeypatch, "gw1")
    assert gw0 != gw1, f"both workers would own the same secret copy: {gw0}"
    assert "gw0" in gw0 and "gw1" in gw1


def test_bound_secret_name_is_stable_for_one_worker(monkeypatch) -> None:
    """Reuse across runs is the point — the name must not carry per-run entropy.

    A fresh name every run would leave one orphaned credential copy per run in
    the account instead of refreshing the same one.
    """
    assert _bound_secret_name(monkeypatch, "gw3") == _bound_secret_name(monkeypatch, "gw3")


def test_bound_secret_name_is_defined_without_xdist(monkeypatch) -> None:
    """An interactive (non-xdist) run has no worker env var and must still work."""
    name = _bound_secret_name(monkeypatch, None)
    assert name and "None" not in name
