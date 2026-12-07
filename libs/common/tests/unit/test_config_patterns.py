# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Each configuration pattern accepts its forms and refuses near misses a simpler pattern would let through."""

from __future__ import annotations

import pytest
from coa_common.governed_model.governance import decode_governance
from coa_common.governed_model.refusals import ModelError
from coa_common.sparql_config import SparqlConfigurationError, parse_sparql_configuration

pytestmark = pytest.mark.unit

_HOST = "db.cluster-abc.us-east-1.neptune.amazonaws.com"
_ARN_RULE = "credentialSecretArn must be a Secrets Manager secret ARN"


@pytest.mark.parametrize("freshness", ["P1D", "PT6H", "P2W", "P1Y2M3DT4H5M6S", "PT30M", "P1M", "PT1S"])
def test_an_iso_8601_duration_is_a_freshness(freshness: str) -> None:
    assert decode_governance({"sla": {"freshness": freshness}}, "governance").freshness == freshness


@pytest.mark.parametrize("freshness", ["P", "PT", "P1DT", "P1H", "PT1D", "P1.5D", "P-1D", "1D", "p1d", "P1D ", "P1D\n"])
def test_a_near_miss_is_not_a_freshness(freshness: str) -> None:
    with pytest.raises(ModelError):
        decode_governance({"sla": {"freshness": freshness}}, "governance")


def _arn_refusal(arn: str) -> str:
    """The refusal of a Neptune config carrying ``arn``: Neptune takes no secret, so a well-formed ARN still fails."""
    with pytest.raises(SparqlConfigurationError) as refused:
        parse_sparql_configuration({"dataEndpoint": _HOST, "region": "us-east-1", "credentialSecretArn": arn})
    return str(refused.value)


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:coa-x-AbC123",
        "arn:aws-us-gov:secretsmanager:us-gov-west-1:123456789012:secret:x",
    ],
)
def test_a_secrets_manager_arn_passes_its_own_check(arn: str) -> None:
    assert _ARN_RULE not in _arn_refusal(arn)


@pytest.mark.parametrize(
    "arn",
    [
        "arn:aws:s3:::bucket",
        "arn:aws:secretsmanager:us-east-1:12345:secret:x",
        "arn:aws:secretsmanager:us-east-1:123456789012:parameter:x",
        "arn:aws:secretsmanager:us-east-1:123456789012:secret:",
        "arn:aws-cn:secretsmanager:cn-north-1:123456789012:secret:x",
        "arn:aws:secretsmanager:US-EAST-1:123456789012:secret:x",
        "arn:aws:kms:us-east-1:123456789012:key/x",
    ],
)
def test_a_near_miss_is_not_a_secrets_manager_arn(arn: str) -> None:
    assert _ARN_RULE in _arn_refusal(arn)
