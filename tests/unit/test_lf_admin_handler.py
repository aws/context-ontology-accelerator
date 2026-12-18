# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for tests/cdk/lambda/lf-admin/index.py (integ-test stack's LF exec-role admin).

The rules that matter: register the role if absent, keep every other admin and setting, and never
remove it on delete (other stacks in the account run as the same exec role and still need it).
"""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

_HANDLER = Path(__file__).parents[1] / "cdk" / "lambda" / "lf-admin" / "index.py"
if not _HANDLER.exists():
    pytest.skip("tests/cdk/ is absent from this checkout (public mirror)", allow_module_level=True)
ACCOUNT = "123456789012"
EXEC = f"arn:aws:iam::{ACCOUNT}:role/cdk-hnb659fds-cfn-exec-role-{ACCOUNT}-us-east-1"
OTHER = f"arn:aws:iam::{ACCOUNT}:role/coa-dev-sources-FederationProvisioner"


@pytest.fixture(autouse=True)
def _role_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROLE_ARN", EXEC)


class _FakeLf:
    def __init__(self, admins: list[str]) -> None:
        self.settings: dict[str, Any] = {
            "DataLakeAdmins": [{"DataLakePrincipalIdentifier": a} for a in admins],
            "Parameters": {"CROSS_ACCOUNT_VERSION": "4"},
        }
        self.puts = 0

    def get_data_lake_settings(self) -> dict:
        return {"DataLakeSettings": {**self.settings, "DataLakeAdmins": list(self.settings["DataLakeAdmins"])}}

    def put_data_lake_settings(self, DataLakeSettings: dict) -> None:  # noqa: N803 — boto3 kwarg
        self.settings = DataLakeSettings
        self.puts += 1

    def admins(self) -> list[str]:
        return [a["DataLakePrincipalIdentifier"] for a in self.settings["DataLakeAdmins"]]


def _load(lf: _FakeLf):
    sts = mock.Mock()
    sts.get_caller_identity.return_value = {"Account": ACCOUNT}
    with mock.patch("boto3.client", side_effect=lambda name, **_: {"lakeformation": lf, "sts": sts}[name]):
        spec = importlib.util.spec_from_file_location("lf_admin_handler", _HANDLER)
        assert spec and spec.loader
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
    return mod


def _event(request: str, physical_id: str = "", role: str = EXEC) -> dict:
    return {"RequestType": request, "PhysicalResourceId": physical_id, "ResourceProperties": {"RoleArn": role}}


@pytest.mark.unit
def test_create_adds_role_and_keeps_existing_admins_and_settings() -> None:
    lf = _FakeLf([OTHER])
    out = _load(lf).handler(_event("Create"))
    assert lf.admins() == [OTHER, EXEC]
    assert lf.settings["Parameters"] == {"CROSS_ACCOUNT_VERSION": "4"}
    assert out["PhysicalResourceId"] == f"lf-admin-{EXEC}"


@pytest.mark.unit
def test_preexisting_admin_is_left_as_is() -> None:
    lf = _FakeLf([OTHER, EXEC])
    _load(lf).handler(_event("Create"))
    assert lf.puts == 0
    assert lf.admins() == [OTHER, EXEC]


@pytest.mark.unit
def test_update_request_keeps_the_id_and_re_adds_a_missing_role() -> None:
    # CloudFormation sends Update only when RoleArn changes; a plain redeploy doesn't run the handler.
    lf = _FakeLf([OTHER])
    h = _load(lf)
    pid = h.handler(_event("Create"))["PhysicalResourceId"]
    lf.settings["DataLakeAdmins"] = [{"DataLakePrincipalIdentifier": OTHER}]  # removed by hand
    assert h.handler(_event("Update", pid))["PhysicalResourceId"] == pid
    assert lf.admins() == [OTHER, EXEC]


@pytest.mark.unit
@pytest.mark.parametrize("physical_id", [f"lf-admin-{EXEC}", ""])
def test_delete_never_touches_lake_formation(physical_id: str) -> None:
    lf = _FakeLf([OTHER, EXEC])
    lf.get_data_lake_settings = mock.Mock(side_effect=AssertionError("Delete must not read settings"))  # type: ignore[method-assign]
    lf.put_data_lake_settings = mock.Mock(side_effect=AssertionError("Delete must not write settings"))  # type: ignore[method-assign]
    out = _load(lf).handler(_event("Delete", physical_id))
    assert out["PhysicalResourceId"] == (physical_id or "lf-admin")


@pytest.mark.unit
def test_cross_account_role_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROLE_ARN", "arn:aws:iam::999999999999:role/x")
    lf = _FakeLf([OTHER])
    with pytest.raises(ValueError, match="cross-account"):
        _load(lf).handler(_event("Create"))
    assert lf.puts == 0


@pytest.mark.unit
@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_event_role_arn_is_ignored(request_type: str) -> None:
    lf = _FakeLf([])
    out = _load(lf).handler(_event(request_type, role=OTHER))
    assert lf.admins() == [EXEC]
    assert out["PhysicalResourceId"] == f"lf-admin-{EXEC}"


@pytest.mark.unit
@pytest.mark.parametrize(
    "arn",
    [
        f"arn:aws:iam::{ACCOUNT}:user/x",
        f"arn:aws:iam::{ACCOUNT}:role/x\narn:aws:iam::999999999999:role/y",
        f"arn:aws:iam::{ACCOUNT}:role/x arn:aws:iam::999999999999:role/y",
        f"arn:aws:iam::{ACCOUNT}:role/",
        "",
    ],
)
def test_malformed_role_arn_is_refused(monkeypatch: pytest.MonkeyPatch, arn: str) -> None:
    monkeypatch.setenv("ROLE_ARN", arn)
    lf = _FakeLf([OTHER])
    with pytest.raises(ValueError, match="not an IAM role ARN"):
        _load(lf).handler(_event("Create"))
    assert lf.puts == 0


@pytest.mark.unit
def test_role_under_a_path_is_accepted(monkeypatch: pytest.MonkeyPatch) -> None:
    role = f"arn:aws:iam::{ACCOUNT}:role/service-role/cdk.exec+role=a,b@c-d"
    monkeypatch.setenv("ROLE_ARN", role)
    lf = _FakeLf([])
    _load(lf).handler(_event("Create"))
    assert lf.admins() == [role]
