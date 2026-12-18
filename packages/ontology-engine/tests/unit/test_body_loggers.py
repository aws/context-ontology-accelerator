# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The SDK loggers that log whole request and response bodies stay at INFO whatever ``LOG_LEVEL`` is."""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest
from coa_ontology import main

pytestmark = pytest.mark.unit


@pytest.fixture
def levels() -> Iterator[None]:
    loggers = [logging.getLogger(), *(logging.getLogger(name) for name in main.BODY_LOGGERS)]
    saved = [logger.level for logger in loggers]
    yield
    for logger, level in zip(loggers, saved, strict=True):
        logger.setLevel(level)


def test_the_body_loggers_stay_at_info_when_the_service_logs_debug(levels: None) -> None:
    """At DEBUG, Strands logged each model request whole, botocore and boto3 each AWS call's payload and answer and
    the OpenSearch client each search and its hits: the designer's draft, chat, documents and metrics, which the
    namespace's grants protect and its log group does not."""
    assert set(main.BODY_LOGGERS) == {"strands", "botocore", "boto3", "opensearch"}
    # Importing main set them; nothing else in the engine sets a level on these loggers.
    assert all(logging.getLogger(name).level >= logging.INFO for name in main.BODY_LOGGERS)
    logging.getLogger().setLevel(logging.DEBUG)
    main.keep_body_loggers_quiet()
    assert logging.getLogger("strands.models.bedrock").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("botocore.endpoint").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("boto3.resources.action").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("opensearch").getEffectiveLevel() == logging.INFO
    assert logging.getLogger("coa_ontology.studio").getEffectiveLevel() == logging.DEBUG
    # A quieter service level holds for them too.
    logging.getLogger().setLevel(logging.WARNING)
    main.keep_body_loggers_quiet()
    assert logging.getLogger("strands").getEffectiveLevel() == logging.WARNING
