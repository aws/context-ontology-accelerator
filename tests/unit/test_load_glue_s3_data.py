# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Flow tests for tests/cdk/scripts/load-glue-s3-data.sh against a fake `aws`.

The Lake Formation rules that matter: every database ends up with the IAM_ALLOWED_PRINCIPALS
table default before its tables are re-created (including databases an older run created
without it), only `EntityNotFoundException` leads to create-database, and a refusal stops the
script with the Lake Formation admin message and the real error.
"""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_SCRIPT = Path(__file__).resolve().parents[1] / "cdk" / "scripts" / "load-glue-s3-data.sh"
if not _SCRIPT.exists():
    pytest.skip("tests/cdk/ is absent from this checkout (public mirror)", allow_module_level=True)

SEED = "seed_db"
CRM = f"{SEED}_crm"
LOYALTY = f"{SEED}_loyalty"
IAM_DEFAULT = [{"Principal": {"DataLakePrincipalIdentifier": "IAM_ALLOWED_PRINCIPALS"}, "Permissions": ["ALL"]}]

# Reads its scenario from env: FAKE_SEED (the stack's database), FAKE_DBS (databases that exist)
# and FAKE_DENY ("op:db" pairs it refuses, op one of grant, get, update, tag; "op:db:Code" refuses
# with that error code instead of AccessDeniedException). Logs every call as a JSON argv line to
# FAKE_LOG.
_FAKE_AWS = r"""
import json, os, sys

args = sys.argv[1:]
with open(os.environ["FAKE_LOG"], "a") as f:
    f.write(json.dumps(args) + "\n")
deny = {}
for entry in os.environ.get("FAKE_DENY", "").split():
    op, db, *code = entry.split(":")
    deny[f"{op}:{db}"] = code[0] if code else "AccessDeniedException"
dbs = set(os.environ.get("FAKE_DBS", "").split())


def arg(name):
    return args[args.index(name) + 1] if name in args else ""


def refuse(op, db):
    code = deny.get(f"{op}:{db}")
    if code:
        reason = "Insufficient LF permission(s)" if code == "AccessDeniedException" else "request failed"
        sys.stderr.write(f"An error occurred ({code}) {op} {db}: {reason}\n")
        sys.exit(254)


cmd = " ".join(args[:2])
if cmd == "cloudformation describe-stacks":
    print(json.dumps([
        {"OutputKey": "S3BackedDataBucketName", "OutputValue": "bkt"},
        {"OutputKey": "S3GlueDatabaseName", "OutputValue": os.environ["FAKE_SEED"]},
    ]))
elif cmd == "sts get-caller-identity":
    print("123456789012")
elif cmd == "configure get":
    print("us-east-1")
elif cmd == "s3 cp":
    sys.stdin.read()
elif cmd == "lakeformation grant-permissions":
    refuse("grant", json.loads(arg("--resource"))["Database"]["Name"])
elif cmd == "glue get-database":
    refuse("get", arg("--name"))
    if arg("--name") not in dbs:
        sys.stderr.write("An error occurred (EntityNotFoundException) Database not found\n")
        sys.exit(254)
elif cmd == "glue update-database":
    refuse("update", arg("--name"))
elif cmd == "glue tag-resource":
    refuse("tag", arg("--resource-arn").rsplit("/", 1)[-1])
"""


class _Run:
    def __init__(self, proc: subprocess.CompletedProcess[str], log: Path) -> None:
        self.code = proc.returncode
        self.stdout = proc.stdout
        self.stderr = proc.stderr
        self.calls: list[list[str]] = [json.loads(line) for line in log.read_text().splitlines()]

    def positions(self, cmd: str, **flags: str) -> list[int]:
        """Positions of the calls to `aws <cmd>` whose flags (``database_name`` for --database-name) match."""
        return [i for i, c in enumerate(self.calls) if " ".join(c[:2]) == cmd and _flags_match(c, flags)]

    def database_input(self, cmd: str, db: str) -> dict:
        """The --database-input of the one `aws <cmd>` call for database ``db``."""
        inputs = [json.loads(_flag(self.calls[i], "database-input")) for i in self.positions(cmd)]
        [found] = [d for d in inputs if d["Name"] == db]
        return found


def _flag(call: list[str], name: str) -> str | None:
    flag = f"--{name}"
    return call[call.index(flag) + 1] if flag in call else None


def _flags_match(call: list[str], flags: dict[str, str]) -> bool:
    return all(_flag(call, k.replace("_", "-")) == v for k, v in flags.items())


@pytest.fixture
def run(tmp_path: Path, _jq: None):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake = bin_dir / "aws"
    fake.write_text(f"#!{sys.executable}\n{_FAKE_AWS}")
    fake.chmod(fake.stat().st_mode | stat.S_IXUSR)
    log = tmp_path / "calls.jsonl"

    def _run(
        dbs: tuple[str, ...] = (SEED,), deny: tuple[str, ...] = (), extra_env: dict[str, str] | None = None
    ) -> _Run:
        log.write_text("")
        # The caller's own deployment settings must not leak into the scenario.
        env = {k: v for k, v in os.environ.items() if not k.startswith(("SCL_", "AWS_", "CDK_")) and k != "TAG_PREFIX"}
        env |= {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "FAKE_LOG": str(log),
            "FAKE_DBS": " ".join(dbs),
            "FAKE_DENY": " ".join(deny),
            "FAKE_SEED": SEED,
        } | (extra_env or {})
        proc = subprocess.run(["bash", str(_SCRIPT)], env=env, capture_output=True, text=True, timeout=60, check=False)
        return _Run(proc, log)

    return _run


def test_new_databases_are_created_with_the_iam_table_default(run) -> None:
    r = run()
    assert r.code == 0, r.stderr
    for db in (CRM, LOYALTY):
        assert r.database_input("glue create-database", db)["CreateTableDefaultPermissions"] == IAM_DEFAULT
    assert not r.positions("glue update-database")
    assert "IAM mode is not confirmed" not in r.stderr


def test_database_from_an_older_run_gets_the_default_before_its_tables(run) -> None:
    r = run(dbs=(SEED, CRM, LOYALTY))
    assert r.code == 0, r.stderr
    for db in (CRM, LOYALTY):
        assert r.database_input("glue update-database", db)["CreateTableDefaultPermissions"] == IAM_DEFAULT
        [update] = r.positions("glue update-database", name=db)
        first_table = min(r.positions("glue create-table", database_name=db))
        assert update < first_table, f"{db}: tables created before the default"
    assert not r.positions("glue create-database")


def test_no_table_wildcard_grant_so_an_admin_gets_no_warning(run) -> None:
    r = run()
    assert r.code == 0, r.stderr
    grants = r.positions("lakeformation grant-permissions")
    assert len(grants) == 3  # one per database
    assert not any("TableWildcard" in arg for c in r.calls for arg in c)
    assert f"{SEED}: IAM mode (granted IAM_ALLOWED_PRINCIPALS)" in r.stdout
    assert "WARNING" not in r.stderr


def test_refused_grant_on_a_readable_database_warns_and_seeds(run) -> None:
    r = run(deny=(f"grant:{SEED}",))
    assert r.code == 0, r.stderr
    assert f"WARNING: {SEED}: readable by this caller, but IAM mode is not confirmed" in r.stderr
    assert r.positions("glue create-table", database_name=SEED)


def test_unreadable_existing_database_stops_without_create(run) -> None:
    r = run(dbs=(SEED, CRM), deny=(f"get:{CRM}",))
    assert r.code == 1
    assert f"ERROR: {CRM}: exists but this caller can't read it" in r.stderr
    assert f"get {CRM}: Insufficient" in r.stderr
    assert "Re-run as a Lake Formation data-lake admin" in r.stderr
    assert not r.positions("glue create-database")


def test_refused_update_stops_before_the_tables(run) -> None:
    r = run(dbs=(SEED, CRM), deny=(f"update:{CRM}",))
    assert r.code == 1
    assert f"ERROR: {CRM}: can't set its IAM_ALLOWED_PRINCIPALS table default" in r.stderr
    assert f"update {CRM}: Insufficient" in r.stderr
    assert not r.positions("glue create-table", database_name=CRM)


def test_refused_grant_and_read_reports_both_errors(run) -> None:
    r = run(deny=(f"grant:{SEED}", f"get:{SEED}"))
    assert r.code == 1
    assert f"ERROR: {SEED}: is Lake Formation governed and this caller can't put it in IAM mode" in r.stderr
    assert f"grant {SEED}: Insufficient" in r.stderr
    assert f"get {SEED}: Insufficient" in r.stderr
    assert not r.positions("glue create-table")
    assert not r.positions("s3 cp")


def test_non_permission_error_does_not_advise_a_lake_formation_admin(run) -> None:
    r = run(dbs=(SEED, CRM), deny=(f"get:{CRM}:ExpiredTokenException",))
    assert r.code == 1
    assert f"ERROR: {CRM}: exists but this caller can't read it" in r.stderr
    assert f"(ExpiredTokenException) get {CRM}: request failed" in r.stderr
    assert "Check the AWS credentials and region" in r.stderr
    assert "Lake Formation data-lake admin" not in r.stderr


def _tags(r: _Run) -> dict[str, dict]:
    """The parsed --tags-to-add of each `aws glue tag-resource` call, keyed by database name."""
    calls = [r.calls[i] for i in r.positions("glue tag-resource")]
    return {_flag(c, "resource-arn").rsplit("/", 1)[-1]: json.loads(_flag(c, "tags-to-add")) for c in calls}


def test_every_database_is_tagged_for_all_namespaces(run) -> None:
    r = run()
    assert r.code == 0, r.stderr
    assert _tags(r) == {db: {"coa:namespace": "ALL"} for db in (SEED, CRM, LOYALTY)}


def test_tag_prefix_sets_the_tag_key(run) -> None:
    r = run(extra_env={"TAG_PREFIX": "x"})
    assert r.code == 0, r.stderr
    assert _tags(r) == {db: {"x:namespace": "ALL"} for db in (SEED, CRM, LOYALTY)}


def test_refused_tag_warns_and_continues(run) -> None:
    r = run(deny=(f"tag:{CRM}",))
    assert r.code == 0, r.stderr
    assert f"WARNING: could not tag {CRM}" in r.stderr
    assert f"tag {CRM}: Insufficient" in r.stderr
    assert "WARNING" not in r.stdout
