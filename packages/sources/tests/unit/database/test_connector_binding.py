# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the shared custom-connector → namespace binding rule.

``check_connector_namespace_binding`` is the one implementation of the rule,
used by the registration front door and by the scan-pipeline re-checks. These
tests cover the verdicts; the API status-code mapping is covered in
tests/unit/api/test_custom_connector_binding.py.
"""

from __future__ import annotations

import os

import pytest
from botocore.exceptions import BotoCoreError, ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import coa_sources.database.connector_binding as _cb
from coa_common.constants import namespace_tag_key

_TAG = namespace_tag_key()
_NS = "550e8400-e29b-41d4-a716-446655440000"
_OTHER_NS = "660e8400-e29b-41d4-a716-446655440001"
_THIRD_NS = "770e8400-e29b-41d4-a716-446655440002"
_ACCOUNT = "111122223333"
_CROSS_ACCOUNT = "999988887777"
_ARN = f"arn:aws:lambda:us-east-1:{_ACCOUNT}:function:acme-connector"
_CROSS_ARN = f"arn:aws:lambda:us-east-1:{_CROSS_ACCOUNT}:function:acme-connector"


def _tags(monkeypatch, tags: dict[str, str]) -> list[tuple[str, str]]:
    """Patch the tag lookup, returning a list the caller can assert calls against."""
    calls: list[tuple[str, str]] = []

    def _list(function_arn: str, region: str) -> dict[str, str]:
        calls.append((function_arn, region))
        return tags

    monkeypatch.setattr(_cb, "list_function_tags", _list)
    return calls


def test_tag_listing_only_this_namespace_is_bound(monkeypatch):
    _tags(monkeypatch, {_TAG: _NS})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert verdict.ok and verdict.reason == "bound"


@pytest.mark.parametrize(
    "value",
    [f"{_NS} {_OTHER_NS}", f"{_OTHER_NS} {_NS}", f"{_OTHER_NS} {_NS} {_THIRD_NS}"],
    ids=["first", "last", "middle"],
)
def test_tag_listing_several_namespaces_binds_each_entry(monkeypatch, value):
    """A connector shared by several namespaces is supported; position must not matter."""
    _tags(monkeypatch, {_TAG: value})
    assert _cb.check_connector_namespace_binding(_ARN, _NS).ok


def test_substring_of_another_entry_does_not_bind(monkeypatch):
    """`<other><id>` with no space must NOT match — entry, not substring."""
    _tags(monkeypatch, {_TAG: f"{_OTHER_NS}{_NS}"})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "malformed-tag"


def test_tag_listing_only_another_namespace_is_refused(monkeypatch):
    _tags(monkeypatch, {_TAG: _OTHER_NS})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "not-listed"


def test_untagged_connector_is_refused(monkeypatch):
    _tags(monkeypatch, {"env": "prod"})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "tag-absent"


@pytest.mark.parametrize(
    "value",
    [f" {_NS}", f"{_NS} ", f"{_NS}  {_OTHER_NS}", f"{_NS},{_OTHER_NS}", "not-a-uuid", ""],
    ids=["leading-space", "trailing-space", "double-space", "comma", "not-uuid", "empty"],
)
def test_non_canonical_or_unparsable_tag_is_refused(monkeypatch, value):
    _tags(monkeypatch, {_TAG: value})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "malformed-tag"


def test_tag_is_read_in_the_functions_region(monkeypatch):
    calls = _tags(monkeypatch, {_TAG: _NS})
    arn = f"arn:aws:lambda:eu-west-1:{_ACCOUNT}:function:acme-connector"
    assert _cb.check_connector_namespace_binding(arn, _NS).ok
    assert calls == [(arn, "eu-west-1")]


@pytest.mark.parametrize("qualifier", [":1", ":PROD", ":$LATEST"], ids=["version", "alias", "latest"])
def test_qualifier_is_stripped_before_listtags(monkeypatch, qualifier):
    """Lambda tags apply to the function, not a version/alias, so ListTags must be
    called on the UNQUALIFIED ARN regardless of what the request named."""
    calls = _tags(monkeypatch, {_TAG: _NS})
    assert _cb.check_connector_namespace_binding(_ARN + qualifier, _NS).ok
    assert calls == [(_ARN, "us-east-1")]


def test_unreadable_tag_fails_closed(monkeypatch):
    def _raise(function_arn: str, region: str) -> dict[str, str]:
        raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListTags")

    monkeypatch.setattr(_cb, "list_function_tags", _raise)
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "unreadable"


def test_not_found_fails_closed(monkeypatch):
    def _raise(function_arn: str, region: str) -> dict[str, str]:
        raise ClientError({"Error": {"Code": "ResourceNotFoundException", "Message": "no"}}, "ListTags")

    monkeypatch.setattr(_cb, "list_function_tags", _raise)
    assert not _cb.check_connector_namespace_binding(_ARN, _NS).ok


def test_botocore_error_fails_closed(monkeypatch):
    def _raise(function_arn: str, region: str) -> dict[str, str]:
        raise BotoCoreError()

    monkeypatch.setattr(_cb, "list_function_tags", _raise)
    assert not _cb.check_connector_namespace_binding(_ARN, _NS).ok


def test_a_cross_account_connector_is_still_checked(monkeypatch):
    """Unlike a credential secret, a cross-account connector is NOT exempt: the
    tag is read regardless of account (its owner grants lambda:ListTags to the
    sources roles in the function's resource policy)."""
    calls = _tags(monkeypatch, {_TAG: _NS})
    verdict = _cb.check_connector_namespace_binding(_CROSS_ARN, _NS)
    assert verdict.ok and verdict.reason == "bound"
    assert calls == [(_CROSS_ARN, "us-east-1")]


def test_a_cross_account_connector_bound_to_another_namespace_is_refused(monkeypatch):
    _tags(monkeypatch, {_TAG: _OTHER_NS})
    verdict = _cb.check_connector_namespace_binding(_CROSS_ARN, _NS)
    assert not verdict.ok and verdict.reason == "not-listed"


@pytest.mark.parametrize("arn", ["", "not-an-arn", "arn:aws:lambda:::"], ids=["empty", "garbage", "no-region"])
def test_malformed_arn_is_refused_without_a_lookup(monkeypatch, arn):
    calls = _tags(monkeypatch, {_TAG: _NS})
    verdict = _cb.check_connector_namespace_binding(arn, _NS)
    assert not verdict.ok and verdict.reason == "malformed-arn"
    assert calls == []


def test_refusal_message_names_the_tag_and_namespace_not_the_account(monkeypatch):
    _tags(monkeypatch, {_TAG: _OTHER_NS})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert _TAG in verdict.message and _NS in verdict.message
    assert _ACCOUNT not in verdict.message


def test_require_raises_on_refusal(monkeypatch):
    _tags(monkeypatch, {_TAG: _OTHER_NS})
    with pytest.raises(_cb.ConnectorBindingError):
        _cb.require_connector_namespace_binding(_ARN, _NS, "DS#abc")


def test_require_error_is_client_safe_and_names_no_account(monkeypatch):
    from coa_sources.client_errors import client_safe_error, is_client_safe

    _tags(monkeypatch, {_TAG: _OTHER_NS})
    try:
        _cb.require_connector_namespace_binding(_ARN, _NS, "DS#abc")
    except _cb.ConnectorBindingError as exc:
        assert is_client_safe(exc)
        # Returned verbatim (ClientSafeError), and names the tag, not the account.
        assert client_safe_error(exc) == str(exc)
        assert _ACCOUNT not in str(exc)
    else:
        pytest.fail("expected a refusal")


def test_require_is_silent_when_bound(monkeypatch):
    _tags(monkeypatch, {_TAG: _NS})
    assert _cb.require_connector_namespace_binding(_ARN, _NS, "DS#abc") is None


def test_unqualified_function_arn_helper():
    assert _cb.unqualified_function_arn(_ARN) == _ARN
    assert _cb.unqualified_function_arn(_ARN + ":7") == _ARN
    assert _cb.unqualified_function_arn(_ARN + ":PROD") == _ARN
    # Not a full function ARN: returned unchanged (the caller's ARN check refuses it).
    assert _cb.unqualified_function_arn("not-an-arn") == "not-an-arn"


def test_not_listed_hint_advises_appending_not_overwriting(monkeypatch):
    """The fix-it command must not tell the owner to replace a shared connector's tag,
    which would unbind the other namespaces already on it."""
    _tags(monkeypatch, {_TAG: _OTHER_NS})
    verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok and verdict.reason == "not-listed"
    assert "append" in verdict.message.lower()
    assert "<existing ids>" in verdict.message


def test_require_logs_the_refusal_once_with_namespace_and_function_context(monkeypatch, caplog):
    import logging

    _tags(monkeypatch, {_TAG: _OTHER_NS})
    with (
        caplog.at_level(logging.WARNING, logger="coa_sources.database.connector_binding"),
        pytest.raises(_cb.ConnectorBindingError),
    ):
        _cb.require_connector_namespace_binding(_ARN, _NS, "DS#abc")

    refusals = [r for r in caplog.records if "connector_binding_refused" in r.getMessage()]
    assert len(refusals) == 1
    record = refusals[0]
    # Context to tie the line to a source, with the function named by region, never account.
    assert record.namespace_id == _NS
    assert record.datasource_id == "DS#abc"
    assert record.function_name == "acme-connector"
    assert record.region == "us-east-1"
    assert _ACCOUNT not in record.getMessage()


def test_checker_itself_does_not_log(monkeypatch, caplog):
    """The reason-specific log lives in the caller now, so one refusal is one log line."""
    import logging

    _tags(monkeypatch, {_TAG: _OTHER_NS})
    with caplog.at_level(logging.WARNING, logger="coa_sources.database.connector_binding"):
        verdict = _cb.check_connector_namespace_binding(_ARN, _NS)
    assert not verdict.ok
    assert caplog.records == []
