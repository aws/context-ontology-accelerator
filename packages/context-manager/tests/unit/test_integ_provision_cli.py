# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the integ provisioning CLI (no AWS, no deployment).

The CLI provisions the cross-tier data once per CI pipeline. A key that provisioning
sets but the CLI does not export makes the consumer job silently re-provision it, and a
value containing a newline corrupts every variable after it in the dotenv artifact.
"""

from __future__ import annotations

import base64
import importlib.util
import json
import re
import sys
from pathlib import Path
from types import ModuleType

import pytest

pytestmark = pytest.mark.unit

_REPO_ROOT = Path(__file__).resolve().parents[4]
_CLI_PATH = _REPO_ROOT / "packages" / "context-manager" / "tests" / "integ" / "provision_cli.py"
_CONFTEST_PATH = _REPO_ROOT / "packages" / "context-manager" / "tests" / "integ" / "conftest.py"

if not _CLI_PATH.exists() or not _CONFTEST_PATH.exists():
    pytest.skip("tests/integ/ is absent or incomplete in this checkout (public mirror)", allow_module_level=True)


def _load_cli() -> ModuleType:
    spec = importlib.util.spec_from_file_location("provision_cli_under_test", _CLI_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


_cli = _load_cli()
_conftest = _cli._load_conftest()


def _read_env(path: Path) -> dict[str, str]:
    """A written integ.env as the consumer jobs see it, packed values unpacked."""
    entries = dict(line.split("=", 1) for line in path.read_text().splitlines())
    packed = entries.pop(_conftest._PACKED_ENV_KEY, "")
    return {**entries, **(json.loads(base64.b64decode(packed)) if packed else {})}


def _clear_env(monkeypatch, *keys: str) -> None:
    """Unset ``keys`` for this test only.

    ``monkeypatch.delenv`` records nothing for a variable that isn't set, so a value the
    code under test writes afterwards would outlive the test. Setting it first records it.
    """
    for key in keys:
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)


class _BaseFakeConftest:
    """A conftest whose provisioners all succeed without doing anything; tests override what they exercise."""

    _PROVISIONED_NAMESPACES: list[str] = []
    _PROVISIONED_GLUE_DATABASES: list[str] = []
    _PROVISIONED_ATHENA_CATALOGS: list[str] = []
    _INTEG_GLUE_REGION = "us-east-1"
    _pack_provisioned_env = staticmethod(_conftest._pack_provisioned_env)

    @staticmethod
    def _http_headers_for_provisioning():
        return "https://api.example.com", {"Authorization": "Bearer x"}

    @staticmethod
    def _reap_orphaned_namespaces(endpoint, headers):
        return None

    @staticmethod
    def _provision_shared(endpoint, headers):
        return None

    @staticmethod
    def _provision_cross_source_ns(endpoint, headers):
        return None

    @staticmethod
    def _provision_same_name_ns(endpoint, headers):
        return None

    @staticmethod
    def _provision_same_name_partial_ns(endpoint, headers):
        return None

    @staticmethod
    def _provision_cross_catalog_ns(endpoint, headers):
        return None

    @staticmethod
    def _provision_shacl_ns(endpoint, headers):
        return None

    @staticmethod
    def _provision_doc_mixed_ns(endpoint, headers):
        return None


def test_exports_every_integ_var_the_conftest_sets() -> None:
    """Every INTEG_* var provisioning writes must be exported to the dotenv.

    Read from the conftest source rather than by importing it: importing pulls in
    boto3/requests and the shared fixtures module, which a unit test should not need.
    """
    source = _CONFTEST_PATH.read_text()
    assigned = set(re.findall(r'os\.environ(?:\.setdefault\(|\[)"(INTEG_[A-Z0-9_]+)"', source))
    # Set by the shared _provision_user fixture, not by the conftest's own provisioning.
    assigned.add("INTEG_SECRET_ARN")

    missing = assigned - set(_cli.EXPORTED_ENV_KEYS)
    assert not missing, (
        f"provision_cli.EXPORTED_ENV_KEYS is missing {sorted(missing)}. A consumer job "
        f"would re-provision that slice in-process instead of inheriting it — slow, and "
        f"silent. Add the key (or drop it from the conftest)."
    )


def test_env_file_is_written_in_gitlab_dotenv_format(tmp_path: Path) -> None:
    path = tmp_path / "integ.env"
    _cli._write_env_file(path, {"B_KEY": "two", "A_KEY": "one"})

    lines = path.read_text().splitlines()
    assert lines == ["A_KEY=one", "B_KEY=two"], "expected sorted KEY=value lines"
    assert path.read_text().endswith("\n")


def test_env_file_rejects_a_value_with_a_newline(tmp_path: Path) -> None:
    """A newline would corrupt every variable after it in the artifact."""
    with pytest.raises(ValueError, match="newline"):
        _cli._write_env_file(tmp_path / "integ.env", {"BAD": "line1\nline2"})


def test_teardown_is_a_noop_when_nothing_was_provisioned(tmp_path: Path, monkeypatch) -> None:
    """No recorded namespaces must not touch AWS — and must not fail the pipeline."""
    monkeypatch.delenv("INTEG_PROVISIONED_NAMESPACES", raising=False)

    def _explode() -> None:  # pragma: no cover - must never run
        raise AssertionError("teardown loaded the conftest despite having nothing to do")

    monkeypatch.setattr(_cli, "_load_conftest", _explode)
    assert _cli._teardown(tmp_path / "absent.env") == 0


def test_teardown_reads_namespaces_from_the_env_file(tmp_path: Path, monkeypatch) -> None:
    """The dotenv artifact is the fallback when the variable is not in the environment."""
    env_file = tmp_path / "integ.env"
    env_file.write_text("INTEG_METRIC_NAMESPACE=ns-a\nINTEG_PROVISIONED_NAMESPACES=ns-a,ns-b\n")
    monkeypatch.delenv("INTEG_PROVISIONED_NAMESPACES", raising=False)

    cleaned: list[str] = []

    class _FakeConftest(_BaseFakeConftest):
        @staticmethod
        def _http_headers_for_provisioning():
            return "https://api.example.com", {"Authorization": "Bearer x"}

        @staticmethod
        def _cleanup_namespace(endpoint, headers, namespace_id):
            cleaned.append(namespace_id)

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._teardown(env_file) == 0
    assert cleaned == ["ns-a", "ns-b"]


def test_teardown_survives_unresolvable_credentials(tmp_path: Path, monkeypatch) -> None:
    """A credential blip must leave the namespaces to the reaper, not fail the job."""
    monkeypatch.setenv("INTEG_PROVISIONED_NAMESPACES", "ns-a")

    class _FakeConftest(_BaseFakeConftest):
        @staticmethod
        def _http_headers_for_provisioning():
            return None

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._teardown(tmp_path / "integ.env") == 0


def test_failed_provisioning_records_partial_namespaces_for_teardown(tmp_path: Path, monkeypatch) -> None:
    """A half-provisioned namespace must still reach the teardown job.

    Otherwise a failed provision leaks a namespace + source + ontology + per-namespace
    VKG until the 2h orphan reaper catches it.
    """
    env_file = tmp_path / "integ.env"

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_NAMESPACES = ["ns-partial"]

        @staticmethod
        def _http_headers_for_provisioning():
            return "https://api.example.com", {"Authorization": "Bearer x"}

        @staticmethod
        def _reap_orphaned_namespaces(endpoint, headers):
            return None

        @staticmethod
        def _provision_doc_mixed_ns(endpoint, headers):
            return None

        @staticmethod
        def _provision_shared(endpoint, headers):
            raise RuntimeError("scan never reached a terminal state")

        @staticmethod
        def _provision_shacl_ns(endpoint, headers):
            return None

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    with pytest.raises(RuntimeError, match="scan never reached"):
        _cli._provision(env_file)

    assert env_file.read_text().strip() == "INTEG_PROVISIONED_NAMESPACES=ns-partial"


def test_skip_from_a_provisioning_helper_is_fatal(tmp_path: Path, monkeypatch) -> None:
    """pytest.skip() outside a test session must fail the job, not read as success."""

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_NAMESPACES: list[str] = []

        @staticmethod
        def _http_headers_for_provisioning():
            return "https://api.example.com", {"Authorization": "Bearer x"}

        @staticmethod
        def _reap_orphaned_namespaces(endpoint, headers):
            return None

        @staticmethod
        def _provision_doc_mixed_ns(endpoint, headers):
            return None

        @staticmethod
        def _provision_shared(endpoint, headers):
            pytest.skip("test databases not deployed")

        @staticmethod
        def _provision_shacl_ns(endpoint, headers):
            return None

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    with pytest.raises(SystemExit) as excinfo:
        _cli._provision(tmp_path / "integ.env")
    assert excinfo.value.code == 1


def test_provisions_the_shacl_namespace_alongside_the_shared_one(tmp_path: Path, monkeypatch) -> None:
    """The SHACL suite's namespace is provisioned by the same job and exported.

    Without it every test in test_shacl_validation_integ.py skips and the module's
    all-skipped guard fails integ-test-context-manager.
    """
    env_file = tmp_path / "integ.env"
    monkeypatch.delenv("INTEG_SHACL_NAMESPACE_ID", raising=False)
    monkeypatch.delenv("INTEG_SHACL_QUERY", raising=False)
    monkeypatch.setenv("INTEG_DOC_NAMESPACE", "")
    monkeypatch.setenv("INTEG_MIXED_NAMESPACE", "caller-ns")
    called: list[str] = []

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_NAMESPACES: list[str] = []

        @staticmethod
        def _http_headers_for_provisioning():
            return "https://api.example.com", {"Authorization": "Bearer x"}

        @staticmethod
        def _reap_orphaned_namespaces(endpoint, headers):
            return None

        @staticmethod
        def _provision_doc_mixed_ns(endpoint, headers):
            called.append("doc")
            monkeypatch.setenv("INTEG_DOC_NAMESPACE", "fixture-ns")

        @staticmethod
        def _provision_shared(endpoint, headers):
            called.append("shared")

        @staticmethod
        def _provision_shacl_ns(endpoint, headers):
            called.append("shacl")
            monkeypatch.setenv("INTEG_SHACL_NAMESPACE_ID", "ns-shacl")
            monkeypatch.setenv("INTEG_SHACL_QUERY", "list every order")

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._provision(env_file) == 0
    assert sorted(called) == ["doc", "shacl", "shared"]
    values = _read_env(env_file)
    assert values["INTEG_SHACL_NAMESPACE_ID"] == "ns-shacl"
    assert values["INTEG_SHACL_QUERY"] == "list every order"
    assert values["INTEG_DOC_NAMESPACE"] == "fixture-ns"
    assert values["INTEG_MIXED_NAMESPACE"] == "caller-ns"


def test_caller_supplied_shacl_namespace_is_not_reprovisioned(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("INTEG_DOC_NAMESPACE", "caller-doc")
    monkeypatch.setenv("INTEG_MIXED_NAMESPACE", "caller-mixed")
    monkeypatch.setenv("INTEG_SHACL_NAMESPACE_ID", "ns-preset")

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_NAMESPACES: list[str] = []

        @staticmethod
        def _http_headers_for_provisioning():
            return "https://api.example.com", {"Authorization": "Bearer x"}

        @staticmethod
        def _reap_orphaned_namespaces(endpoint, headers):
            return None

        @staticmethod
        def _provision_doc_mixed_ns(endpoint, headers):
            raise AssertionError("caller-supplied namespaces must be preserved")

        @staticmethod
        def _provision_shared(endpoint, headers):
            return None

        @staticmethod
        def _provision_shacl_ns(endpoint, headers):  # pragma: no cover - must never run
            raise AssertionError("re-provisioned a caller-supplied SHACL namespace")

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._provision(tmp_path / "integ.env") == 0


def test_doc_mixed_requires_both_sources_before_export(monkeypatch) -> None:
    from unittest.mock import Mock

    config = _cli._load_conftest()
    monkeypatch.setenv("INTEG_DOC_NAMESPACE", "")
    monkeypatch.setenv("INTEG_MIXED_NAMESPACE", "caller-mixed")
    monkeypatch.setattr(config, "_find_or_create_namespace", Mock(return_value="new-ns"))
    monkeypatch.setattr(config, "_upload_insurance_documents", Mock(return_value="documents"))
    monkeypatch.setattr(config, "_resolve_catalog_id", Mock(return_value="catalog"))
    monkeypatch.setattr(config, "_provision_approved_source", Mock(return_value="structured"))
    monkeypatch.setattr(config, "_induce_and_accept_ontology", Mock())
    monkeypatch.setattr(config, "_wait_for_document_ingest", Mock())
    monkeypatch.setattr(config, "_wait_for_tier_resolvable", Mock())
    config._provision_doc_mixed_ns("api", {})
    config._wait_for_document_ingest.assert_called_once_with("api", {}, "new-ns", "documents")
    config._induce_and_accept_ontology.assert_called_once_with(
        "api", {}, "new-ns", source_id="structured", uri_suffix="docmix"
    )
    assert config.os.environ["INTEG_DOC_NAMESPACE"] == "new-ns"
    assert config.os.environ["INTEG_MIXED_NAMESPACE"] == "caller-mixed"
    assert config._PROVISIONED_NAMESPACES == ["new-ns"]


def _recording_conftest(calls: list[str], **overrides):
    """A fake conftest whose provisioners record their own names."""

    def _record(name):
        return staticmethod(lambda endpoint, headers: calls.append(name))

    names = [n for n in vars(_BaseFakeConftest) if n.startswith("_provision_")]
    attrs = {name: _record(name) for name in names}
    attrs.update(overrides)
    return type("_RecordingConftest", (_BaseFakeConftest,), attrs)


def test_provisions_every_slice_pytest_configure_gates_on(tmp_path: Path, monkeypatch) -> None:
    """A slice the CLI skips is re-provisioned, minutes long, at the start of every consumer job."""
    source = _CONFTEST_PATH.read_text()
    configure = source[source.index("def pytest_configure") : source.index("def pytest_unconfigure")]
    gated = set(re.findall(r"(_provision_\w+)\(api_endpoint, api_headers\)", configure))
    assert gated, "pytest_configure no longer calls its provisioners as expected; update this test"
    for key in ("INTEG_SHACL_NAMESPACE_ID", "INTEG_DOC_NAMESPACE", "INTEG_MIXED_NAMESPACE"):
        monkeypatch.delenv(key, raising=False)
    calls: list[str] = []

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _recording_conftest(calls))
    assert _cli._provision(tmp_path / "integ.env") == 0
    assert gated <= set(calls), f"provision_cli does not run {sorted(gated - set(calls))}"


def _skip_unavailable() -> None:
    pytest.skip("athena:CreateDataCatalog denied")


def _raise_access_denied() -> None:
    raise RuntimeError("AccessDenied: athena:CreateDataCatalog")


@pytest.mark.parametrize("failure", [_skip_unavailable, _raise_access_denied], ids=["skip", "exception"])
def test_cross_catalog_failure_skips_that_suite_instead_of_failing(tmp_path: Path, monkeypatch, failure) -> None:
    """Same rule as pytest_configure: no second Athena catalog means that suite skips."""
    calls: list[str] = []

    def _unavailable(endpoint, headers):
        failure()

    fake = _recording_conftest(calls, _provision_cross_catalog_ns=staticmethod(_unavailable))
    monkeypatch.setattr(_cli, "_load_conftest", lambda: fake)
    assert _cli._provision(tmp_path / "integ.env") == 0
    assert "_provision_cross_source_ns" in calls


def test_records_glue_databases_and_catalogs_for_teardown(tmp_path: Path, monkeypatch) -> None:
    """They live outside the namespaces, so the teardown job has to be told about them."""
    env_file = tmp_path / "integ.env"

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_NAMESPACES = ["ns-a"]
        _PROVISIONED_GLUE_DATABASES = ["db-a", "db-b"]
        _PROVISIONED_ATHENA_CATALOGS = ["cat-a"]

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._provision(env_file) == 0
    lines = env_file.read_text().splitlines()
    assert "INTEG_PROVISIONED_NAMESPACES=ns-a" in lines
    assert "INTEG_PROVISIONED_GLUE_DATABASES=db-a,db-b" in lines
    assert "INTEG_PROVISIONED_ATHENA_CATALOGS=cat-a" in lines


def test_failed_provisioning_records_partial_glue_databases(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "integ.env"

    class _FakeConftest(_BaseFakeConftest):
        _PROVISIONED_GLUE_DATABASES = ["db-a"]

        @staticmethod
        def _provision_same_name_ns(endpoint, headers):
            raise RuntimeError("induction timed out")

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    with pytest.raises(RuntimeError, match="induction timed out"):
        _cli._provision(env_file)
    assert env_file.read_text().strip() == "INTEG_PROVISIONED_GLUE_DATABASES=db-a"


def test_teardown_deletes_glue_databases_and_catalogs_after_the_namespaces(tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / "integ.env"
    env_file.write_text(
        "INTEG_PROVISIONED_NAMESPACES=ns-a\n"
        "INTEG_PROVISIONED_GLUE_DATABASES=db-a,db-b\n"
        "INTEG_PROVISIONED_ATHENA_CATALOGS=cat-a\n"
    )
    for key in (
        "INTEG_PROVISIONED_NAMESPACES",
        "INTEG_PROVISIONED_GLUE_DATABASES",
        "INTEG_PROVISIONED_ATHENA_CATALOGS",
    ):
        monkeypatch.delenv(key, raising=False)
    order: list[str] = []

    class _FakeConftest(_BaseFakeConftest):
        @staticmethod
        def _cleanup_namespace(endpoint, headers, namespace_id):
            order.append(f"ns:{namespace_id}")

        @staticmethod
        def _delete_glue_database(region, db_name):
            order.append(f"glue:{db_name}")

        @staticmethod
        def _delete_athena_glue_catalog(region, catalog_name):
            order.append(f"catalog:{catalog_name}")

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._teardown(env_file) == 0
    assert order == ["ns:ns-a", "glue:db-a", "glue:db-b", "catalog:cat-a"]


def test_teardown_deletes_glue_databases_without_api_credentials(tmp_path: Path, monkeypatch) -> None:
    """Glue and Athena are called with the job's AWS role, not the API token."""
    monkeypatch.setenv("INTEG_PROVISIONED_NAMESPACES", "ns-a")
    monkeypatch.setenv("INTEG_PROVISIONED_GLUE_DATABASES", "db-a")
    monkeypatch.delenv("INTEG_PROVISIONED_ATHENA_CATALOGS", raising=False)
    deleted: list[str] = []

    class _FakeConftest(_BaseFakeConftest):
        @staticmethod
        def _http_headers_for_provisioning():
            return None

        @staticmethod
        def _delete_glue_database(region, db_name):
            deleted.append(db_name)

    monkeypatch.setattr(_cli, "_load_conftest", lambda: _FakeConftest)
    assert _cli._teardown(tmp_path / "integ.env") == 0
    assert deleted == ["db-a"]


def test_same_name_slices_export_their_own_databases(monkeypatch) -> None:
    """Concurrent provisioners interleave in _PROVISIONED_GLUE_DATABASES; the tail is not theirs."""
    from unittest.mock import Mock

    config = _cli._load_conftest()
    _clear_env(
        monkeypatch,
        "INTEG_SAMENAME_NAMESPACE",
        "INTEG_SAMENAME_QUERY",
        "INTEG_SAMENAME_DATABASES",
        "INTEG_SAMENAME_PARTIAL_NAMESPACE",
        "INTEG_SAMENAME_PARTIAL_DATABASES",
    )
    config._PROVISIONED_GLUE_DATABASES.extend(["someone-elses-1", "someone-elses-2"])
    monkeypatch.setattr(
        config,
        "_provision_two_glue_source_namespace",
        Mock(side_effect=[("ns-1", "db-1a", "db-1b"), ("ns-2", "db-2a", "db-2b")]),
    )
    warm = Mock()
    monkeypatch.setattr(config, "_wait_for_tier_resolvable", warm)

    config._provision_same_name_ns("api", {})
    config._provision_same_name_partial_ns("api", {})

    assert config.os.environ["INTEG_SAMENAME_DATABASES"] == "db-1a,db-1b"
    assert config.os.environ["INTEG_SAMENAME_PARTIAL_DATABASES"] == "db-2a,db-2b"
    assert "db-2a" in warm.call_args.args[1], "the partial slice must warm on the database it induced"


def test_warm_ups_use_one_runtime_session_per_namespace(monkeypatch) -> None:
    from unittest.mock import Mock

    config = _cli._load_conftest()
    invoke = Mock(return_value={"result": {"tier": 2}})
    monkeypatch.setattr(config, "_invoke_sse", invoke)
    config._wait_for_tier_resolvable("ns-a", "q", tier=2, options={})
    config._wait_for_tier_resolvable("ns-a", "q2", tier=2, options={})
    config._wait_for_tier_resolvable("ns-b", "q", tier=2, options={})

    sessions = [c.kwargs["session_id"] for c in invoke.call_args_list]
    assert sessions[0] == sessions[1] != sessions[2]
    assert all(len(s) >= 33 for s in sessions), "AgentCore rejects session ids shorter than 33 characters"


class _FakeAws:
    """Glue, Athena and STS clients for the orphan reaper, from canned listings."""

    def __init__(
        self, databases: list[dict], db_tags: dict[str, dict | Exception], catalogs: list[str], catalog_tags: dict
    ):
        self.databases, self.db_tags, self.catalogs, self.catalog_tags = databases, db_tags, catalogs, catalog_tags

    def client(self, service: str, region_name: str | None = None):
        return self

    def get_caller_identity(self):
        return {"Account": "123456789012"}

    def get_paginator(self, operation: str):
        pages = (
            [{"DatabaseList": self.databases}]
            if operation == "get_databases"
            else [{"DataCatalogsSummary": [{"CatalogName": c} for c in self.catalogs]}]
        )
        return type("_Paginator", (), {"paginate": lambda _self: pages})()

    def get_tags(self, ResourceArn: str):  # noqa: N803 — boto3's parameter name
        tags = self.db_tags.get(ResourceArn.rsplit("/", 1)[1], {})
        if isinstance(tags, Exception):
            raise tags
        return {"Tags": tags}

    def list_tags_for_resource(self, ResourceARN: str):  # noqa: N803
        tags = self.catalog_tags.get(ResourceARN.rsplit("/", 1)[1], {})
        if isinstance(tags, Exception):
            raise tags
        return {"Tags": [{"Key": k, "Value": v} for k, v in tags.items()]}


def test_reaper_deletes_only_old_glue_databases_and_catalogs_it_owns(monkeypatch) -> None:
    from datetime import UTC, datetime, timedelta
    from unittest.mock import Mock

    config = _cli._load_conftest()
    max_age = timedelta(seconds=config._GLUE_ORPHAN_MAX_AGE_SECONDS)
    old = datetime.now(UTC) - max_age - timedelta(hours=1)
    young = datetime.now(UTC) - max_age + timedelta(hours=1)
    owned = {config._OWNER_TAG_KEY: config._OWNER_TAG_VALUE}
    prefix = config._fixtures_mod.THROWAWAY_GLUE_DB_PREFIX
    xcat = config._INTEG_XCAT_CATALOG_PREFIX
    aws = _FakeAws(
        databases=[
            {"Name": f"{prefix}denied", "CreateTime": old},
            {"Name": f"{prefix}old", "CreateTime": old},
            {"Name": f"{prefix}young", "CreateTime": young},
            {"Name": f"{prefix}other_suite", "CreateTime": old},
            {"Name": "a_real_database", "CreateTime": old},
        ],
        db_tags={
            # One unreadable database must not stop the rest of the pass.
            f"{prefix}denied": RuntimeError("AccessDeniedException: Insufficient Lake Formation permission(s)"),
            f"{prefix}old": owned,
            f"{prefix}young": owned,
            f"{prefix}other_suite": {},
        },
        catalogs=[f"{xcat}_denied", f"{xcat}_old", f"{xcat}_young", f"{xcat}_untagged", "AwsDataCatalog"],
        catalog_tags={
            # As with databases, one unreadable catalog must not stop the rest of the pass.
            f"{xcat}_denied": RuntimeError("AccessDeniedException: not authorized to list tags"),
            f"{xcat}_old": {**owned, config._CREATED_AT_TAG_KEY: str(int(old.timestamp()))},
            # A running pipeline's catalog.
            f"{xcat}_young": {**owned, config._CREATED_AT_TAG_KEY: str(int(young.timestamp()))},
        },
    )
    monkeypatch.setattr(config.boto3, "client", aws.client)
    delete_db, delete_catalog = Mock(), Mock()
    monkeypatch.setattr(config, "_delete_glue_database", delete_db)
    monkeypatch.setattr(config, "_delete_athena_glue_catalog", delete_catalog)

    config._reap_orphaned_glue_resources("us-east-1")

    assert [c.args[1] for c in delete_db.call_args_list] == [f"{prefix}old"]
    assert [c.args[1] for c in delete_catalog.call_args_list] == [f"{xcat}_old"]


def test_reaper_failure_never_raises(monkeypatch) -> None:
    config = _cli._load_conftest()

    def _no_credentials(*args, **kwargs):
        raise RuntimeError("no credentials")

    monkeypatch.setattr(config.boto3, "client", _no_credentials)
    config._reap_orphaned_glue_resources("us-east-1")


def test_namespace_reaper_also_reaps_glue_resources(monkeypatch) -> None:
    """The Glue/Athena sweep has no caller of its own; dropping this call would stop it silently."""
    from unittest.mock import Mock

    config = _cli._load_conftest()
    glue_reap = Mock()
    monkeypatch.setattr(config, "_reap_orphaned_glue_resources", glue_reap)
    monkeypatch.setattr(config, "_list_all_namespaces", Mock(return_value=[]))

    config._reap_orphaned_namespaces("api", {})

    glue_reap.assert_called_once_with(config._INTEG_GLUE_REGION)


def test_provisioners_tag_what_they_create_as_owned(monkeypatch) -> None:
    """The reaper deletes only tagged resources; an untagged one would never be cleaned up."""
    from unittest.mock import Mock

    config = _cli._load_conftest()
    _clear_env(monkeypatch, "INTEG_CROSS_CATALOG_NAMESPACE", "INTEG_CROSS_CATALOG_QUERY")
    create_db = Mock(side_effect=lambda region, *, suffix, tables, extra_tags: f"db-{suffix}")
    register_catalog = Mock(side_effect=lambda region, name, tags: name)
    for name, value in {
        "_provision_throwaway_glue_database": create_db,
        "_register_athena_glue_catalog": register_catalog,
        "_find_or_create_namespace": Mock(return_value="ns"),
        "_resolve_catalog_id": Mock(return_value="catalog"),
        "_provision_approved_source": Mock(return_value="source"),
        "_induce_and_accept_ontology": Mock(),
        "_set_source_ownership_marker": Mock(),
        "_wait_for_tier_resolvable": Mock(),
    }.items():
        monkeypatch.setattr(config, name, value)

    config._provision_two_glue_source_namespace(
        "api", {}, label="x", db_a_tables=["orders"], db_b_tables=["customers"], source_a_name="a", source_b_name="b"
    )
    config._provision_cross_catalog_ns("api", {})

    tag_sets = [c.kwargs["extra_tags"] for c in create_db.call_args_list] + [
        c.kwargs["tags"] for c in register_catalog.call_args_list
    ]
    assert len(tag_sets) == 5, "expected 4 Glue databases and 1 Athena catalog"
    for tags in tag_sets:
        assert tags[config._OWNER_TAG_KEY] == config._OWNER_TAG_VALUE
        assert tags[config._CREATED_AT_TAG_KEY].isdigit()


def test_glue_and_athena_helpers_apply_the_tags(monkeypatch) -> None:
    from unittest.mock import MagicMock

    fixtures = _cli._load_conftest()._fixtures_mod
    client = MagicMock()
    client.get_caller_identity.return_value = {"Account": "123456789012"}
    monkeypatch.setattr(fixtures.boto3, "client", lambda *args, **kwargs: client)
    monkeypatch.setattr(
        fixtures, "_mirror_fixture_csvs_to_readable_bucket", lambda region, tables: ("bucket", {"orders": "p"})
    )
    tags = {"coa-integ:owner": "context-manager-integ"}

    fixtures.provision_throwaway_glue_database("us-east-1", suffix="s", tables=["orders"], extra_tags=tags)
    fixtures.register_athena_glue_catalog("us-east-1", "cat", tags=tags)

    assert client.tag_resource.call_args.kwargs["TagsToAdd"]["coa-integ:owner"] == "context-manager-integ"
    assert {"Key": "coa-integ:owner", "Value": "context-manager-integ"} in client.create_data_catalog.call_args.kwargs[
        "Tags"
    ]


def test_env_file_stays_within_gitlab_dotenv_limits(tmp_path: Path) -> None:
    """GitLab refuses a dotenv report over 20 variables or 5120 bytes, failing the job after it provisioned.

    Every exported key is set, with values about the length of a real run's, and the
    teardown lists as long as a full run's.
    """
    values = {key: "v" * 60 for key in _cli.EXPORTED_ENV_KEYS}
    values[_cli._TEARDOWN_KEY] = ",".join(["0c458829-9c03-4046-8115-e332e9640ab1"] * 7)
    values[_cli._GLUE_TEARDOWN_KEY] = ",".join(["scl_integ_xsrc_f9059ec7xa"] * 8)
    values[_cli._CATALOG_TEARDOWN_KEY] = "scltf_integ_xcat_ba4eb97e"
    path = tmp_path / "integ.env"

    _cli._write_env_file(path, _conftest._pack_provisioned_env(values, _cli._UNPACKED_KEYS))

    assert len(path.read_text().splitlines()) <= _cli._DOTENV_MAX_VARIABLES
    assert len(path.read_bytes()) <= _cli._DOTENV_MAX_BYTES
    assert _read_env(path) == values


def test_env_file_refuses_more_than_gitlab_accepts(tmp_path: Path) -> None:
    too_many = {f"KEY_{i}": "v" for i in range(_cli._DOTENV_MAX_VARIABLES + 1)}
    with pytest.raises(ValueError, match="dotenv limit"):
        _cli._write_env_file(tmp_path / "integ.env", too_many)
    with pytest.raises(ValueError, match="dotenv limit"):
        _cli._write_env_file(tmp_path / "integ.env", {"BIG": "v" * _cli._DOTENV_MAX_BYTES})


def test_teardown_keys_stay_readable_by_the_teardown_job(tmp_path: Path) -> None:
    """The teardown job reads its lists from integ.env without loading the conftest."""
    values = {"INTEG_KNOWLEDGE_NAMESPACE": "ns-k", _cli._TEARDOWN_KEY: "ns-a", _cli._GLUE_TEARDOWN_KEY: "db-a"}
    path = tmp_path / "integ.env"
    _cli._write_env_file(path, _conftest._pack_provisioned_env(values, _cli._UNPACKED_KEYS))

    lines = path.read_text().splitlines()
    assert "INTEG_PROVISIONED_NAMESPACES=ns-a" in lines
    assert "INTEG_PROVISIONED_GLUE_DATABASES=db-a" in lines
    assert not any(line.startswith("INTEG_KNOWLEDGE_NAMESPACE=") for line in lines)


def test_conftest_unpacks_the_values_when_it_loads(monkeypatch) -> None:
    """Test modules read INTEG_* variables at import, so they must be set by the time the conftest has loaded."""
    _clear_env(monkeypatch, "INTEG_KNOWLEDGE_NAMESPACE", "INTEG_SAMENAME_QUERY", "INTEG_DOC_NAMESPACE")
    monkeypatch.setenv("INTEG_DOC_NAMESPACE", "project-ci-variable")
    packed = _conftest._pack_provisioned_env(
        {
            "INTEG_KNOWLEDGE_NAMESPACE": "ns-k",
            "INTEG_SAMENAME_QUERY": "how many customers",
            "INTEG_DOC_NAMESPACE": "ns-d",
        },
        (),
    )
    monkeypatch.setenv(_conftest._PACKED_ENV_KEY, packed[_conftest._PACKED_ENV_KEY])

    config = _cli._load_conftest()

    assert config.os.environ["INTEG_KNOWLEDGE_NAMESPACE"] == "ns-k"
    assert config.os.environ["INTEG_SAMENAME_QUERY"] == "how many customers"
    assert config.os.environ["INTEG_DOC_NAMESPACE"] == "project-ci-variable", "a value already set must win"
