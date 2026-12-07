# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""One parser for on/off configuration flags (COA_ALLOW_EXCLUSION has one reading).

The words are a closed list. An unknown word is off whatever the default (a mistyped off never leaves a feature on),
and it is logged.
"""

from __future__ import annotations

import pytest
from coa_common.flags import flag_on

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("value", ["off", "OFF", " off", "false", "False ", "0", "no", "NO"])
def test_off_spellings(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_TEST_FLAG", value)
    assert flag_on("COA_TEST_FLAG", default=True) is False


@pytest.mark.parametrize("value", ["1", "on", "true", "yes", " ON ", "True", "YES"])
def test_on_spellings(value: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("COA_TEST_FLAG", value)
    assert flag_on("COA_TEST_FLAG", default=False) is True


@pytest.mark.parametrize("value", ["disabled", "n", "anything", "enabled", "y", "2"])
@pytest.mark.parametrize("default", [True, False])
def test_an_unknown_word_is_off_and_logged(
    value: str, default: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv("COA_TEST_FLAG", value)
    assert flag_on("COA_TEST_FLAG", default=default) is False
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.name == "coa_common.flags"
    assert record.getMessage() == "flag_value_unknown"
    assert record.__dict__["flag"] == "COA_TEST_FLAG"
    assert record.__dict__["value"] == value


@pytest.mark.parametrize("default", [True, False])
def test_unset_or_blank_is_the_default(default: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("COA_TEST_FLAG", raising=False)
    assert flag_on("COA_TEST_FLAG", default=default) is default
    monkeypatch.setenv("COA_TEST_FLAG", "  ")
    assert flag_on("COA_TEST_FLAG", default=default) is default
