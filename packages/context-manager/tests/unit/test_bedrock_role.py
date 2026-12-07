# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Serve calls models and memory only with the dedicated role's assumed credentials.

``COA_BEDROCK_ROLE_ARN`` names coa-dev-serve-bedrock. Serve assumes it (RoleSessionName ``coa-serve-<boot id>``,
1 h, refreshed by botocore before expiry) and never falls back to the runtime role's own credentials: an unset
role, or an assume that fails, refuses the call. No test here reaches AWS: STS is a fake.
"""

from __future__ import annotations

import datetime
import re
from unittest.mock import MagicMock, patch

import botocore.credentials
import botocore.exceptions
import pytest
from coa_serve import main
from coa_serve.clients import bedrock_role
from coa_serve.clients.bedrock import BedrockLLMClient, role_screener
from coa_serve.clients.bedrock_role import ROLE_ENV, BedrockRoleUnavailable, bedrock_session
from coa_serve.session import SessionManager

pytestmark = pytest.mark.unit

ROLE = "arn:aws:iam::111122223333:role/coa-dev-serve-bedrock"


class FakeSts:
    """Stands in for the STS client; records every AssumeRole call."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls: list[dict] = []
        self.fail = fail

    def assume_role(self, **kwargs):
        self.calls.append(kwargs)
        if self.fail:
            raise botocore.exceptions.ClientError(
                {"Error": {"Code": "AccessDenied", "Message": "not authorized"}}, "AssumeRole"
            )
        expires = datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
        return {
            "Credentials": {
                "AccessKeyId": "ASIAASSUMEDBEDROCK",
                "SecretAccessKey": "assumed-secret",
                "SessionToken": "assumed-token",
                "Expiration": expires,
            }
        }


@pytest.fixture(autouse=True)
def _fresh_cache(monkeypatch):
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "AKIAAMBIENTRUNTIME")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "ambient-secret")
    bedrock_role.reset_cache()
    yield
    bedrock_role.reset_cache()


def test_an_unset_role_refuses_instead_of_using_the_runtime_role(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    with pytest.raises(BedrockRoleUnavailable, match=ROLE_ENV):
        bedrock_session("us-west-2")


def test_the_session_carries_the_assumed_role_credentials(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    sts = FakeSts()
    session = bedrock_session("us-west-2", sts_client=lambda: sts)
    frozen = session.get_credentials().get_frozen_credentials()
    assert frozen.access_key == "ASIAASSUMEDBEDROCK"
    assert frozen.token == "assumed-token"
    assert session.region_name == "us-west-2"
    [call] = sts.calls
    assert call["RoleArn"] == ROLE
    assert call["DurationSeconds"] == 3600
    assert re.fullmatch(r"coa-serve-[0-9a-f]{12}", call["RoleSessionName"])


def test_a_failed_assume_refuses_and_never_falls_back_to_the_ambient_keys(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    session = bedrock_session("us-west-2", sts_client=lambda: FakeSts(fail=True))
    with pytest.raises(botocore.exceptions.ClientError, match="AccessDenied"):
        session.get_credentials().get_frozen_credentials()


def test_one_session_per_region_and_role(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    sts = FakeSts()
    first = bedrock_session("us-west-2", sts_client=lambda: sts)
    assert bedrock_session("us-west-2", sts_client=lambda: sts) is first
    assert bedrock_session("us-east-1", sts_client=lambda: sts) is not first


def test_the_llm_client_refuses_a_model_call_without_the_assumed_credentials(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    with patch("boto3.client") as ambient_client, patch("boto3.Session") as ambient_session:
        client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
        with pytest.raises(BedrockRoleUnavailable):
            client._get_client()
    ambient_client.assert_not_called()
    ambient_session.assert_not_called()


def test_the_llm_client_builds_bedrock_runtime_from_the_role_session(monkeypatch):
    session = MagicMock()
    with (
        patch("coa_serve.clients.bedrock.bedrock_session", return_value=session) as role,
        patch("boto3.client") as ambient_client,
    ):
        client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
        assert client._get_client() is session.client.return_value
    role.assert_called_once_with("us-west-2")
    assert session.client.call_args.args == ("bedrock-runtime",)
    ambient_client.assert_not_called()


def test_the_memory_session_manager_uses_the_role_session():
    session = MagicMock()
    with (
        patch("coa_serve.session.bedrock_session", return_value=session) as role,
        patch("coa_serve.session.MemorySessionManager") as manager,
    ):
        SessionManager(memory_id="mem-1", region="us-west-2")
    role.assert_called_once_with("us-west-2")
    assert manager.call_args.kwargs["boto3_session"] is session
    assert manager.call_args.kwargs["memory_id"] == "mem-1"


def test_the_memory_session_manager_refuses_without_the_role(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    with patch("coa_serve.session.MemorySessionManager") as manager, pytest.raises(BedrockRoleUnavailable):
        SessionManager(memory_id="mem-1", region="us-west-2")
    manager.assert_not_called()


def test_the_query_embedding_uses_the_role_session():
    session = MagicMock()
    with (
        patch("coa_serve.clients.bedrock.bedrock_session", return_value=session) as role,
        patch("boto3.client") as ambient_client,
    ):
        client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
        assert client._embedder.client is session.client.return_value
    role.assert_called_once_with("us-west-2")
    ambient_client.assert_not_called()


def test_the_query_embedding_refuses_without_the_role(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    with patch("boto3.client") as ambient_client:
        client = BedrockLLMClient(model_id="us.anthropic.claude-sonnet-5", region="us-west-2")
        with pytest.raises(BedrockRoleUnavailable):
            _ = client._embedder.client
    ambient_client.assert_not_called()


def test_the_retrieval_chunk_screener_uses_the_role_session():
    session = MagicMock()
    with (
        patch("coa_serve.clients.bedrock.bedrock_session", return_value=session) as role,
        patch("boto3.client") as ambient_client,
    ):
        screener = role_screener(guardrail_id="gr-1", guardrail_version="1", region="us-west-2")
        assert screener._get_client() is session.client.return_value
    role.assert_called_once_with("us-west-2")
    ambient_client.assert_not_called()


def test_the_retrieval_chunk_screener_refuses_without_the_role(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    with patch("boto3.client") as ambient_client:
        screener = role_screener(guardrail_id="gr-1", guardrail_version="1", region="us-west-2")
        with pytest.raises(BedrockRoleUnavailable):
            screener._get_client()
    ambient_client.assert_not_called()


# The assumed credentials refresh before they expire (a one-shot Credentials would not).
def test_the_role_credentials_refresh_before_they_expire(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    issued = []

    class RotatingSts(FakeSts):
        def assume_role(self, **kwargs):
            reply = super().assume_role(**kwargs)
            issued.append(len(issued) + 1)
            reply["Credentials"]["AccessKeyId"] = f"ASIAROTATION{len(issued)}"
            return reply

    sts = RotatingSts()
    session = bedrock_session("us-west-2", sts_client=lambda: sts)
    creds = session.get_credentials()
    assert creds.get_frozen_credentials().access_key == "ASIAROTATION1"
    later = datetime.datetime.now(datetime.UTC) + datetime.timedelta(minutes=50)
    # 50 min later the 1 h credentials are inside botocore's 15 min windows: the next use refreshes. Both clocks move:
    # the credentials' own (bound as a default at definition, so set on the object) and the fetcher's cache check.
    creds._time_fetcher = lambda: later
    monkeypatch.setattr(botocore.credentials, "_local_now", lambda: later)
    assert creds.get_frozen_credentials().access_key == "ASIAROTATION2"
    assert len(sts.calls) == 2


# Without the role, conversation memory is off, but serve still starts (Tier 1 needs no model).
def test_without_the_role_memory_is_off_and_serve_still_initializes(monkeypatch):
    monkeypatch.delenv(ROLE_ENV, raising=False)
    config = MagicMock(memory_id="mem-1", bedrock_region="us-west-2")
    with patch("coa_serve.session.MemorySessionManager") as manager:
        assert main._build_session_manager(config) is None
    manager.assert_not_called()


def test_with_the_role_memory_is_on(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    config = MagicMock(memory_id="mem-1", bedrock_region="us-west-2")
    with (
        patch("coa_serve.session.bedrock_session", return_value=MagicMock()),
        patch("coa_serve.session.MemorySessionManager"),
    ):
        assert isinstance(main._build_session_manager(config), SessionManager)


def test_without_memory_id_no_session_manager_is_built(monkeypatch):
    monkeypatch.setenv(ROLE_ENV, ROLE)
    assert main._build_session_manager(MagicMock(memory_id="")) is None
