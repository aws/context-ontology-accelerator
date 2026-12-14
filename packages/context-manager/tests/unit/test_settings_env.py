# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""``SERVE_SETTINGS``: the packed tuning settings are expanded into the environment before serve reads them."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from coa_serve.settings_env import SERVE_SETTINGS_ENV, ServeSettingsError, expand_serve_settings

pytestmark = pytest.mark.unit

SRC = Path(__file__).resolve().parents[2] / "src"


def _packed(**settings: object) -> dict[str, str]:
    return {SERVE_SETTINGS_ENV: json.dumps(settings)}


def test_expand_serve_settings_sets_each_packed_value() -> None:
    env = _packed(RESOLVE_TIMEOUT_S="720", SERVE_METRIC_TRANSPORT="lambda")
    applied = expand_serve_settings(env)
    assert applied == {"RESOLVE_TIMEOUT_S": "720", "SERVE_METRIC_TRANSPORT": "lambda"}
    assert env["RESOLVE_TIMEOUT_S"] == "720"
    assert env["SERVE_METRIC_TRANSPORT"] == "lambda"


def test_expand_serve_settings_explicit_variable_wins() -> None:
    env = {**_packed(NEPTUNE_TIMEOUT="120", TIER1_MATCHER_MODE="cascade"), "NEPTUNE_TIMEOUT": "30"}
    applied = expand_serve_settings(env)
    assert env["NEPTUNE_TIMEOUT"] == "30"
    assert env["TIER1_MATCHER_MODE"] == "cascade"
    assert applied == {"TIER1_MATCHER_MODE": "cascade"}


def test_expand_serve_settings_explicit_empty_variable_still_wins() -> None:
    env = {**_packed(SERVE_TIER1_ROUTE_SECONDS="280"), "SERVE_TIER1_ROUTE_SECONDS": ""}
    expand_serve_settings(env)
    assert env["SERVE_TIER1_ROUTE_SECONDS"] == ""


@pytest.mark.parametrize("raw", [None, "", "  "])
def test_expand_serve_settings_unset_or_empty_applies_nothing(raw: str | None) -> None:
    env = {"OTHER": "x"} if raw is None else {SERVE_SETTINGS_ENV: raw, "OTHER": "x"}
    before = dict(env)
    assert expand_serve_settings(env) == {}
    assert env == before


def test_expand_serve_settings_invalid_json_fails_loudly() -> None:
    with pytest.raises(ServeSettingsError, match="SERVE_SETTINGS is not valid JSON"):
        expand_serve_settings({SERVE_SETTINGS_ENV: '{"RESOLVE_TIMEOUT_S": '})


@pytest.mark.parametrize("raw", ["[]", '"x"', "1", "null"])
def test_expand_serve_settings_non_object_fails_loudly(raw: str) -> None:
    with pytest.raises(ServeSettingsError, match="must be a JSON object"):
        expand_serve_settings({SERVE_SETTINGS_ENV: raw})


@pytest.mark.parametrize("value", [720, 0.5, True, None, ["a"], {"a": "b"}])
def test_expand_serve_settings_non_string_value_fails_loudly(value: object) -> None:
    env = _packed(RESOLVE_TIMEOUT_S=value, TIER1_MATCHER_MODE="spacy")
    with pytest.raises(ServeSettingsError, match=r"SERVE_SETTINGS\['RESOLVE_TIMEOUT_S'\] must be a string"):
        expand_serve_settings(env)
    # Nothing is applied when any value is refused.
    assert "TIER1_MATCHER_MODE" not in env


@pytest.mark.parametrize("name", ["resolve_timeout_s", "", "1ABC", "A-B", SERVE_SETTINGS_ENV])
def test_expand_serve_settings_invalid_name_fails_loudly(name: str) -> None:
    with pytest.raises(ServeSettingsError, match="invalid variable name"):
        expand_serve_settings({SERVE_SETTINGS_ENV: json.dumps({name: "1"})})


def test_expand_serve_settings_defaults_to_os_environ(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SERVE_SETTINGS_TEST_ONLY", raising=False)
    monkeypatch.setenv(SERVE_SETTINGS_ENV, json.dumps({"SERVE_SETTINGS_TEST_ONLY": "yes"}))
    try:
        assert expand_serve_settings() == {"SERVE_SETTINGS_TEST_ONLY": "yes"}
        assert os.environ["SERVE_SETTINGS_TEST_ONLY"] == "yes"
    finally:
        os.environ.pop("SERVE_SETTINGS_TEST_ONLY", None)


def _python(code: str, **env: str) -> subprocess.CompletedProcess[str]:
    """Run ``code`` in a fresh interpreter, so ``coa_serve`` is imported with exactly ``env`` applied."""
    child = {k: v for k, v in os.environ.items() if k != SERVE_SETTINGS_ENV}
    child.update(env)
    child["PYTHONPATH"] = os.pathsep.join(filter(None, [str(SRC), child.get("PYTHONPATH", "")]))
    return subprocess.run(
        [sys.executable, "-c", code], env=child, capture_output=True, text=True, timeout=120, check=False
    )


def test_packed_settings_reach_import_time_readers() -> None:
    """``timeouts.py`` and ``main.py`` read their variables at import; the package import expands first."""
    settings = json.dumps({"SERVE_GRAPH_RESOLVE_TIMEOUT_S": "33", "RESOLVE_TIMEOUT_S": "250"})
    result = _python(
        "import coa_serve.timeouts as t, coa_serve.main as m; print(t.GRAPH_RESOLVE_TIMEOUT_S, m.RESOLVE_TIMEOUT_S)",
        **{SERVE_SETTINGS_ENV: settings},
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-2:] == ["33.0", "250"]


def test_explicit_variable_wins_for_import_time_readers() -> None:
    result = _python(
        "import coa_serve.timeouts as t; print(t.GRAPH_RESOLVE_TIMEOUT_S)",
        **{
            SERVE_SETTINGS_ENV: json.dumps({"SERVE_GRAPH_RESOLVE_TIMEOUT_S": "33"}),
            "SERVE_GRAPH_RESOLVE_TIMEOUT_S": "44",
        },
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.split()[-1] == "44.0"


def test_invalid_settings_stop_the_import() -> None:
    result = _python("import coa_serve", **{SERVE_SETTINGS_ENV: "not json"})
    assert result.returncode != 0
    assert "ServeSettingsError" in result.stderr
    assert "SERVE_SETTINGS is not valid JSON" in result.stderr
