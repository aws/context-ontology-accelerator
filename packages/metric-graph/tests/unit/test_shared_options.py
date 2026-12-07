# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The graph reads segment options through the shared shared module.

coa_common.segment_options is imported where coa_common is installed; in the standalone checkout (no boto3, so the
package __init__ cannot run) the checkout's own libs/common/src/coa_common source is loaded, never a copy. Only
coa_common itself being absent selects the checkout; any other import failure is raised. The graph's readings of the
flag and of polarity equal the shared ones.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from coa_metric_graph import measure_catalog, shared_options
from coa_metric_graph.models import AdmissionError

CHECKOUT = Path(__file__).resolve().parents[4]
SHARED = CHECKOUT / "libs" / "common" / "src" / "coa_common"


def test_the_reading_is_the_shared_module() -> None:
    module = shared_options.segment_options
    installed = getattr(sys.modules.get("coa_common"), "__file__", None) is not None
    if installed:  # the installed module itself, not a comparison with itself
        assert module.__name__ == "coa_common.segment_options"
    else:
        assert Path(module.__file__).resolve() == SHARED / "segment_options.py"  # type: ignore[arg-type]


FLAG_VALUES = [None, "", " ", "on", "ON", "yes", "1", "true", "True", "off", "OFF", " off", "off\n", "false",
               "FALSE", "0", " 0 ", "no", "No", "NO", "nope", "2"]  # fmt: skip


@pytest.mark.parametrize("value", FLAG_VALUES)
def test_the_flag_is_the_shared_reading(monkeypatch: pytest.MonkeyPatch, value: str | None) -> None:
    if value is None:
        monkeypatch.delenv("COA_ALLOW_EXCLUSION", raising=False)
    else:
        monkeypatch.setenv("COA_ALLOW_EXCLUSION", value)
    assert measure_catalog.allow_exclusion() is shared_options.segment_options.exclusion_allowed()


@pytest.mark.parametrize("value", [None, "include", "exclude", "INCLUDE", "EXCLUDE", "Exclude", 1, True, [], {}])
def test_polarity_is_the_shared_reading(value: object) -> None:
    options = shared_options.segment_options

    def shared() -> object:  # the Smithy values, include and exclude: the shared wire reading
        try:
            return options.polarity(value, "wire")
        except options.SegmentOptionError as error:
            return error.code

    try:
        graph: object = measure_catalog.polarity_of({"polarity": value} if value is not None else {})
    except AdmissionError as error:
        graph = error.payload.code
    assert graph == shared()


def test_a_missing_shared_source_fails_loudly(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("coa_common", "coa_common.segment_options", "coa_common.flags"):  # not installed, even where it is
        monkeypatch.setitem(sys.modules, name, None)
    with pytest.raises(ImportError):
        shared_options.load(tmp_path)


def test_a_broken_installed_coa_common_is_not_swallowed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    package = tmp_path / "coa_common"
    package.mkdir()
    (package / "__init__.py").write_text("import botocore_is_not_installed_here\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    for name in [name for name in sys.modules if name == "coa_common" or name.startswith("coa_common.")]:
        monkeypatch.delitem(sys.modules, name)
    with pytest.raises(ModuleNotFoundError) as raised:
        shared_options.load(CHECKOUT)
    assert raised.value.name == "botocore_is_not_installed_here"
