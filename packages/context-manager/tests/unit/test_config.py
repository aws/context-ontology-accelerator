# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for configuration loading."""

from unittest.mock import MagicMock, patch

import pytest
import structlog.testing
from botocore.exceptions import ClientError
from coa_serve.config import ServiceConfig, load_config


@pytest.mark.unit
class TestLoadConfig:
    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        monkeypatch.delenv("SERVE_GUARDRAILS_DISABLED", raising=False)

    @patch("coa_serve.config.boto3")
    def test_loads_config_with_ssm(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-12345"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()

        assert isinstance(config, ServiceConfig)
        assert config.guardrail_id == "gr-12345"
        assert config.retrieval_guardrail_id == "gr-12345"
        assert config.explain_guardrail_id == "gr-12345"
        mock_ssm.get_parameter.assert_any_call(Name="/coa/bedrock/guardrail-id")
        mock_ssm.get_parameter.assert_any_call(Name="/coa/bedrock/retrieval-guardrail-id")
        mock_ssm.get_parameter.assert_any_call(Name="/coa/bedrock/retrieval-guardrail-version")
        mock_ssm.get_parameter.assert_any_call(Name="/coa/bedrock/explain-guardrail-id")

    @patch("coa_serve.config.boto3")
    def test_missing_ssm_parameter_returns_empty_in_local(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.side_effect = ClientError(
            {"Error": {"Code": "ParameterNotFound", "Message": "not found"}},
            "GetParameter",
        )
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.guardrail_id == ""

    @pytest.mark.parametrize(
        ("code", "message"),
        [
            # Guardrail SSM param missing is not fatal — enforcement is at Synthesizer level.
            pytest.param("ParameterNotFound", "not found", id="missing_ssm_parameter_returns_empty_guardrail"),
            # SSM access errors are non-fatal for guardrail (enforcement at Synthesizer).
            pytest.param("AccessDeniedException", "denied", id="ssm_access_denied_returns_empty_guardrail"),
        ],
    )
    @patch.dict("os.environ", {"ENVIRONMENT": "production"})
    @patch("coa_serve.config.boto3")
    def test_returns_empty_guardrail(self, mock_boto3, code, message):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.side_effect = ClientError(
            {"Error": {"Code": code, "Message": message}},
            "GetParameter",
        )
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.guardrail_id == ""

    @patch("coa_serve.config.boto3")
    def test_the_disable_switch_clears_both_guardrails(self, mock_boto3):
        """Both, not one: "was the guardrail on for this request?" needs one answer.

        The primary guardrail masks PII in the question and the retrieval one screens
        chunks, so a benchmark that turned off only the first would still be measuring
        a screened corpus on any Tier-3 arm.
        """
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-12345"}}
        mock_boto3.client.return_value = mock_ssm

        with patch.dict("os.environ", {"SERVE_GUARDRAILS_DISABLED": "true"}):
            config = load_config()

        assert config.guardrail_id == ""
        assert config.retrieval_guardrail_id == ""

    @patch("coa_serve.config.boto3")
    def test_disabling_guardrails_is_reported_at_error(self, mock_boto3):
        # The only trace a stack leaves that it is serving unguarded traffic, so it
        # has to be loud enough to alarm on rather than filed under info.

        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-12345"}}
        mock_boto3.client.return_value = mock_ssm

        with (
            patch.dict("os.environ", {"SERVE_GUARDRAILS_DISABLED": "1"}),
            structlog.testing.capture_logs() as logs,
        ):
            load_config()

        disabled = [log for log in logs if log["event"] == "guardrails_disabled_by_configuration"]
        assert len(disabled) == 1
        assert disabled[0]["log_level"] == "error"
        assert disabled[0]["guardrail_id_ignored"] is True

    @patch("coa_serve.config.boto3")
    def test_guardrails_stay_on_unless_explicitly_disabled(self, mock_boto3):
        # Absent, empty and unrecognised all leave the guardrail ON: this switch may
        # only ever be turned on deliberately, so anything short of a recognised
        # truthy value is not a request to serve unguarded traffic.
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-12345"}}
        mock_boto3.client.return_value = mock_ssm

        for value in ("", "false", "no", "0", "off", "maybe", "TRUE-ish"):
            with patch.dict("os.environ", {"SERVE_GUARDRAILS_DISABLED": value}):
                assert load_config().guardrail_id == "gr-12345", value
        with patch.dict("os.environ", {}, clear=True):
            assert load_config().guardrail_id == "gr-12345"

    @patch.dict(
        "os.environ",
        {
            "VKG_ENDPOINT": "http://custom-vkg:9090",
            "NEPTUNE_ENDPOINT": "neptune.cluster.us-east-1.neptune.amazonaws.com",
            "OPENSEARCH_ENDPOINT": "search.us-east-1.es.amazonaws.com",
            "BEDROCK_MODEL_ID": "us.anthropic.claude-opus-4-6-v1",
            "BEDROCK_REGION": "us-west-2",
            "DATA_SOURCES_TABLE": "my-ds-table",
            "METRIC_DEFINITIONS_TABLE": "my-metrics-table",
        },
    )
    @patch("coa_serve.config.boto3")
    def test_loads_env_vars(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()

        assert config.vkg_endpoint == "http://custom-vkg:9090"
        assert config.neptune_endpoint == "neptune.cluster.us-east-1.neptune.amazonaws.com"
        assert config.opensearch_endpoint == "search.us-east-1.es.amazonaws.com"
        assert config.bedrock_model_id == "us.anthropic.claude-opus-4-6-v1"
        assert config.bedrock_region == "us-west-2"
        assert config.data_sources_table == "my-ds-table"
        assert config.metric_definitions_table == "my-metrics-table"

    @patch("coa_serve.config.boto3")
    def test_config_is_frozen(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()

        from dataclasses import FrozenInstanceError

        with pytest.raises(FrozenInstanceError):
            config.guardrail_id = "new-value"

    @patch("coa_serve.config.boto3")
    def test_tier1_metric_timeout_defaults_to_35_seconds(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().tier1_metric_timeout_s == 35

    @patch.dict("os.environ", {"TIER1_METRIC_TIMEOUT_S": "75"})
    @patch("coa_serve.config.boto3")
    def test_tier1_metric_timeout_env_override(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().tier1_metric_timeout_s == 75

    @patch.dict("os.environ", {"TIER1_METRIC_TIMEOUT_S": "999"})
    @patch("coa_serve.config.boto3")
    def test_tier1_metric_timeout_out_of_range_falls_back(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().tier1_metric_timeout_s == 35


@pytest.mark.unit
class TestShaclBlockOnSkipConfig:
    """Fail-closed-on-skip policy (shacl_block_on_skip) defaults ON and
    is env-overridable."""

    @patch("coa_serve.config.boto3")
    def test_block_on_skip_defaults_true(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_block_on_skip is True

    @patch.dict("os.environ", {"SHACL_BLOCK_ON_SKIP": "false"})
    @patch("coa_serve.config.boto3")
    def test_block_on_skip_env_override_false(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_block_on_skip is False


@pytest.mark.unit
class TestDeepReasoningBudgetConfig:
    """Deep-reasoning Tier-3 budget knobs, including the synthesis reserve."""

    @patch("coa_serve.config.boto3")
    def test_deep_reasoning_budget_defaults(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()

        assert config.deep_reasoning_time_budget_s == 30
        assert config.deep_reasoning_max_steps == 5
        assert config.deep_reasoning_per_tool_timeout_s == 30
        assert config.deep_reasoning_max_fanout == 5
        assert config.deep_reasoning_synthesis_reserve_s == 8

    @patch.dict("os.environ", {"DEEP_REASONING_SYNTHESIS_RESERVE_S": "12"})
    @patch("coa_serve.config.boto3")
    def test_synthesis_reserve_env_override(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_synthesis_reserve_s == 12

    @patch.dict("os.environ", {"DEEP_REASONING_SYNTHESIS_RESERVE_S": "9999"})
    @patch("coa_serve.config.boto3")
    def test_synthesis_reserve_out_of_range_falls_back(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_synthesis_reserve_s == 8

    @patch.dict("os.environ", {"AGENTIC_SYNTHESIS_RESERVE_S": "12"})
    @patch("coa_serve.config.boto3")
    def test_deprecated_agentic_env_var_still_honored(self, mock_boto3):
        """A deployment on the pre-rename env var name keeps its tuned value.

        Fails if the ``AGENTIC_*`` fallback is dropped: the value would silently
        revert to the 8s default rather than erroring, quietly changing the budget
        a tuned deployment depends on.
        """
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_synthesis_reserve_s == 12

    @patch.dict(
        "os.environ",
        {"DEEP_REASONING_SYNTHESIS_RESERVE_S": "20", "AGENTIC_SYNTHESIS_RESERVE_S": "12"},
    )
    @patch("coa_serve.config.boto3")
    def test_new_env_var_wins_over_deprecated(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_synthesis_reserve_s == 20

    @pytest.mark.parametrize(
        ("env", "guarded"),
        [({}, False), ({"TIER1_MATCHER_GUARDRAIL": "off"}, False), ({"TIER1_MATCHER_GUARDRAIL": "on"}, True)],
    )
    @patch("coa_serve.config.boto3")
    def test_tier1_matcher_guardrail_is_off_unless_turned_on(self, mock_boto3, env, guarded):
        mock_boto3.client.return_value.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        with patch.dict("os.environ", env) as environ:
            if "TIER1_MATCHER_GUARDRAIL" not in env:
                environ.pop("TIER1_MATCHER_GUARDRAIL", None)
            assert load_config().tier1_matcher_guardrail is guarded

    @pytest.mark.parametrize(
        "env,mode",
        [
            ({}, "cascade"),
            ({"TIER1_MATCHER_MODE": "spacy"}, "spacy"),
            ({"TIER1_MATCHER_MODE": "llm"}, "llm"),
            ({"TIER1_MATCHER_MODE": "cascade"}, "cascade"),
            ({"TIER1_MATCHER_MODE": "gpt"}, "cascade"),
        ],
    )
    @patch("coa_serve.config.boto3")
    def test_tier1_matcher_mode(self, mock_boto3, env, mode):
        """The one Tier 1 LLM switch: on ("cascade") by default, "spacy" selects spaCy only; an unknown value falls
        back to the default rather than disabling Tier 1. "llm" is internal, not a deployment choice."""
        mock_boto3.client.return_value.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        with patch.dict("os.environ", env) as environ:
            if "TIER1_MATCHER_MODE" not in env:
                environ.pop("TIER1_MATCHER_MODE", None)  # the runner's own switch must not decide the default
            assert load_config().tier1_matcher_mode == mode

    @pytest.mark.parametrize(
        "env,model",
        [
            ({}, "us.anthropic.claude-sonnet-5"),
            ({"TIER1_MATCHER_MODEL_ID": "us.anthropic.claude-sonnet-5-5"}, "us.anthropic.claude-sonnet-5-5"),
            # Unset, it follows the deployment's (region-valid) query model rather than a us. profile.
            ({"BEDROCK_MODEL_ID": "jp.anthropic.claude-sonnet-5"}, "jp.anthropic.claude-sonnet-5"),
            (
                {"BEDROCK_MODEL_ID": "jp.anthropic.claude-sonnet-5", "TIER1_MATCHER_MODEL_ID": ""},
                "jp.anthropic.claude-sonnet-5",
            ),
        ],
    )
    @patch("coa_serve.config.boto3")
    def test_tier1_matcher_model_defaults_to_sonnet(self, mock_boto3, env, model):
        mock_boto3.client.return_value.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        with patch.dict("os.environ", env) as environ:
            for name in ("TIER1_MATCHER_MODEL_ID", "BEDROCK_MODEL_ID"):
                if name not in env:
                    environ.pop(name, None)
            assert load_config().tier1_matcher_model_id == model

    @patch.dict("os.environ", {"TIER3_STRATEGY": "agentic"})
    @patch("coa_serve.config.boto3")
    def test_deprecated_tier3_strategy_value_normalizes(self, mock_boto3):
        """``TIER3_STRATEGY=agentic`` must still select the reasoning loop.

        Without the alias it falls into the invalid-value branch and reverts to
        lexical-baseline, silently turning a deep-reasoning deployment single-shot.
        """
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.tier3_strategy == "deep-reasoning"

    @patch("coa_serve.config.boto3")
    def test_ontology_edge_mode_defaults_to_soft_prior(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_edge_mode == "soft_prior"

    @patch.dict("os.environ", {"DEEP_REASONING_ONTOLOGY_EDGE_MODE": "strict"})
    @patch("coa_serve.config.boto3")
    def test_ontology_edge_mode_strict_honored(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_edge_mode == "strict"

    @patch.dict("os.environ", {"DEEP_REASONING_ONTOLOGY_EDGE_MODE": "bogus"})
    @patch("coa_serve.config.boto3")
    def test_ontology_edge_mode_invalid_falls_back(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_edge_mode == "soft_prior"

    @patch("coa_serve.config.boto3")
    def test_ontology_source_defaults_to_graph(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_source == "graph"

    @patch.dict("os.environ", {"DEEP_REASONING_ONTOLOGY_SOURCE": "file"})
    @patch("coa_serve.config.boto3")
    def test_ontology_source_file_without_path_falls_back_to_graph(self, mock_boto3):
        """A 'file' source with no DEEP_REASONING_ONTOLOGY_FILE is a misconfig (rdflib would
        parse the CWD → IsADirectoryError). load_config falls back to 'graph'."""
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_source == "graph"

    @patch.dict(
        "os.environ",
        {"DEEP_REASONING_ONTOLOGY_SOURCE": "file", "DEEP_REASONING_ONTOLOGY_FILE": "/nonexistent/onto.ttl"},
    )
    @patch("coa_serve.config.boto3")
    def test_ontology_source_file_with_missing_path_falls_back_to_graph(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_ontology_source == "graph"

    @patch("coa_serve.config.boto3")
    def test_max_no_progress_steps_default(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_max_no_progress_steps == 2

    @patch.dict("os.environ", {"DEEP_REASONING_MAX_NO_PROGRESS_STEPS": "5"})
    @patch("coa_serve.config.boto3")
    def test_max_no_progress_steps_env_override(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.deep_reasoning_max_no_progress_steps == 5


_STOP_SIGNAL_ENV = (
    "DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE",
    "DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD",
    "DEEP_REASONING_STABILITY_STEPS",
    "DEEP_REASONING_STOP_TELEMETRY",
)


@pytest.mark.unit
class TestDeepReasoningStopSignalConfig:
    """Early-stop knobs: validated once at load_config(), bad values fall back with a warning."""

    @pytest.fixture(autouse=True)
    def _clean_env(self, monkeypatch):
        for name in _STOP_SIGNAL_ENV:
            monkeypatch.delenv(name, raising=False)
            monkeypatch.delenv(name.replace("DEEP_REASONING", "AGENTIC", 1), raising=False)

    @staticmethod
    def _load(monkeypatch, **env: str):
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        with patch("coa_serve.config.boto3") as mock_boto3, structlog.testing.capture_logs() as logs:
            mock_ssm = MagicMock()
            mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
            mock_boto3.client.return_value = mock_ssm
            config = load_config()
        return config, [entry for entry in logs if entry.get("log_level") == "warning"]

    def test_defaults_are_off(self, monkeypatch):
        config, _ = self._load(monkeypatch)
        assert config.deep_reasoning_sufficiency_min_confidence == 0.0
        assert config.deep_reasoning_progress_similarity_threshold == 0.0
        assert config.deep_reasoning_stability_steps == 2
        assert config.deep_reasoning_stop_telemetry is False

    def test_valid_values_are_honored(self, monkeypatch):
        config, warnings = self._load(
            monkeypatch,
            DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE="0.7",
            DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD="1",
            DEEP_REASONING_STABILITY_STEPS="3",
            DEEP_REASONING_STOP_TELEMETRY="true",
        )
        assert config.deep_reasoning_sufficiency_min_confidence == 0.7
        assert config.deep_reasoning_progress_similarity_threshold == 1.0
        assert config.deep_reasoning_stability_steps == 3
        assert config.deep_reasoning_stop_telemetry is True
        assert warnings == []

    @pytest.mark.parametrize("raw", ["true", "85", "-1", "abc"])
    @pytest.mark.parametrize(
        "name, field",
        [
            ("DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", "deep_reasoning_sufficiency_min_confidence"),
            ("DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD", "deep_reasoning_progress_similarity_threshold"),
        ],
    )
    def test_invalid_threshold_falls_back_with_warning(self, monkeypatch, name, field, raw):
        config, warnings = self._load(monkeypatch, **{name: raw})
        assert getattr(config, field) == 0.0
        assert [w["name"] for w in warnings] == [name]

    @pytest.mark.parametrize(
        "name, field",
        [
            ("DEEP_REASONING_SUFFICIENCY_MIN_CONFIDENCE", "deep_reasoning_sufficiency_min_confidence"),
            ("DEEP_REASONING_PROGRESS_SIMILARITY_THRESHOLD", "deep_reasoning_progress_similarity_threshold"),
            ("DEEP_REASONING_STABILITY_STEPS", "deep_reasoning_stability_steps"),
            ("DEEP_REASONING_STOP_TELEMETRY", "deep_reasoning_stop_telemetry"),
        ],
    )
    def test_empty_value_is_the_default_without_warning(self, monkeypatch, name, field):
        config, warnings = self._load(monkeypatch, **{name: ""})
        assert getattr(config, field) == getattr(ServiceConfig, field)
        assert warnings == []

    @pytest.mark.parametrize("raw", ["true", "85", "-1", "abc", "0", "21"])
    def test_invalid_stability_steps_falls_back_with_warning(self, monkeypatch, raw):
        config, warnings = self._load(monkeypatch, DEEP_REASONING_STABILITY_STEPS=raw)
        assert config.deep_reasoning_stability_steps == 2
        assert [w["name"] for w in warnings] == ["DEEP_REASONING_STABILITY_STEPS"]

    @pytest.mark.parametrize("raw", ["true", "TRUE", "1", "yes", "On"])
    def test_telemetry_true_spellings(self, monkeypatch, raw):
        config, warnings = self._load(monkeypatch, DEEP_REASONING_STOP_TELEMETRY=raw)
        assert config.deep_reasoning_stop_telemetry is True
        assert warnings == []

    @pytest.mark.parametrize("raw", ["false", "False", "0", "no", "OFF"])
    def test_telemetry_false_spellings(self, monkeypatch, raw):
        config, warnings = self._load(monkeypatch, DEEP_REASONING_STOP_TELEMETRY=raw)
        assert config.deep_reasoning_stop_telemetry is False
        assert warnings == []

    @pytest.mark.parametrize("raw", ["85", "-1", "abc", "enabled"])
    def test_invalid_telemetry_falls_back_with_warning(self, monkeypatch, raw):
        config, warnings = self._load(monkeypatch, DEEP_REASONING_STOP_TELEMETRY=raw)
        assert config.deep_reasoning_stop_telemetry is False
        assert [w["name"] for w in warnings] == ["DEEP_REASONING_STOP_TELEMETRY"]

    def test_agentic_names_are_not_read(self, monkeypatch):
        """The knobs postdate the AGENTIC_* -> DEEP_REASONING_* rename: no legacy alias."""
        config, warnings = self._load(
            monkeypatch,
            AGENTIC_SUFFICIENCY_MIN_CONFIDENCE="0.5",
            AGENTIC_PROGRESS_SIMILARITY_THRESHOLD="0.9",
            AGENTIC_STABILITY_STEPS="4",
            AGENTIC_STOP_TELEMETRY="1",
        )
        assert config.deep_reasoning_sufficiency_min_confidence == 0.0
        assert config.deep_reasoning_progress_similarity_threshold == 0.0
        assert config.deep_reasoning_stability_steps == 2
        assert config.deep_reasoning_stop_telemetry is False
        assert not [w for w in warnings if w.get("event") == "deprecated_env_var"]

    def test_existing_knobs_keep_their_agentic_alias(self, monkeypatch):
        monkeypatch.delenv("DEEP_REASONING_MAX_NO_PROGRESS_STEPS", raising=False)
        config, _ = self._load(monkeypatch, AGENTIC_MAX_NO_PROGRESS_STEPS="4")
        assert config.deep_reasoning_max_no_progress_steps == 4


@pytest.mark.unit
class TestLexicalRetrieverStrategyConfig:
    """LEXICAL_RETRIEVER_STRATEGY parsing and fallback."""

    @patch("coa_serve.config.boto3")
    def test_absent_var_yields_default(self, mock_boto3):
        """No env var → topic_beam, the default single-shot strategy; guards against a silent revert."""
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.lexical_retriever_strategy == "topic_beam"

    @patch("coa_serve.config.boto3")
    def test_absent_var_yields_lexical_baseline_tier3_strategy(self, mock_boto3):
        """No env var → lexical-baseline, so standard mode actually runs topic_beam.

        Both halves are load-bearing: under "hand-rolled", main.py passes
        lexical_retriever_strategy=None to the Orchestrator and Tier 3 runs the
        hand-rolled VectorRetriever + GraphTraverser path regardless of what
        LEXICAL_RETRIEVER_STRATEGY says.
        """
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.tier3_strategy == "lexical-baseline"

    @patch.dict("os.environ", {"LEXICAL_RETRIEVER_STRATEGY": "traversal"})
    @patch("coa_serve.config.boto3")
    def test_valid_value_is_honored(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.lexical_retriever_strategy == "traversal"

    @patch.dict("os.environ", {"LEXICAL_RETRIEVER_STRATEGY": "entity_based"})
    @patch("coa_serve.config.boto3")
    def test_other_valid_value_is_honored(self, mock_boto3):
        """All registered strategy values are accepted (sourced from the enum)."""
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        config = load_config()
        assert config.lexical_retriever_strategy == "entity_based"

    @patch.dict("os.environ", {"LEXICAL_RETRIEVER_STRATEGY": "not-a-real-strategy"})
    @patch("coa_serve.config.boto3")
    def test_invalid_value_warns_and_falls_back(self, mock_boto3):

        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        with structlog.testing.capture_logs() as logs:
            config = load_config()

        # Falls back to chunk_based_semantic, NOT the topic_beam default: the guard
        # also fires when the registry itself is unloadable (valid set collapses to
        # {"chunk_based_semantic"}), so recovering to topic_beam could "recover" to a
        # value that is not resolvable. See config.load_config.
        assert config.lexical_retriever_strategy == "chunk_based_semantic"
        warn_entries = [entry for entry in logs if entry.get("event") == "invalid_lexical_retriever_strategy"]
        assert warn_entries, "expected an invalid_lexical_retriever_strategy warning"
        assert warn_entries[0]["log_level"] == "warning"
        assert warn_entries[0]["value"] == "not-a-real-strategy"
        assert warn_entries[0]["fallback"] == "chunk_based_semantic"

    def test_load_config_does_not_import_graphrag_toolkit(self):
        """load_config must not pull in graphrag_toolkit (botocore sync-only invariant).

        Run in a fresh subprocess so a graphrag_toolkit already imported by a
        sibling test in the same process cannot mask a regression. Asserts that
        after calling load_config, no graphrag module is present in sys.modules.
        """
        import subprocess
        import sys

        code = (
            "import sys; "
            "from unittest.mock import MagicMock, patch; "
            "import coa_serve.config as cfg; "
            "p = patch.object(cfg, 'boto3'); m = p.start(); "
            "ssm = MagicMock(); "
            "ssm.get_parameter.return_value = {'Parameter': {'Value': 'gr-test'}}; "
            "m.client.return_value = ssm; "
            "c = cfg.load_config(); "
            "assert c.lexical_retriever_strategy == 'topic_beam', c.lexical_retriever_strategy; "
            "leaked = sorted(mod for mod in sys.modules if 'graphrag' in mod); "
            "assert not leaked, leaked; "
            "print('OK')"
        )
        result = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, (
            f"load_config import-leak check failed.\nstdout={result.stdout}\nstderr={result.stderr}"
        )
        assert "OK" in result.stdout


@pytest.mark.unit
class TestValidLexicalRetrieverStrategiesFallback:
    """`_valid_lexical_retriever_strategies` defensive paths.

    The loader imports `lexical/strategies.py` by path so config-load doesn't
    trigger the graphrag/botocore import chain.
    """

    def test_missing_strategies_file_warns_and_falls_back(self):
        from pathlib import Path

        from coa_serve.config import _valid_lexical_retriever_strategies

        with patch.object(Path, "exists", return_value=False), structlog.testing.capture_logs() as logs:
            strategies = _valid_lexical_retriever_strategies()

        assert strategies == {"chunk_based_semantic"}
        warn_entries = [entry for entry in logs if entry.get("event") == "lexical_strategies_module_missing"]
        assert warn_entries, "expected a lexical_strategies_module_missing warning"
        assert warn_entries[0]["log_level"] == "warning"

    def test_none_spec_warns_and_falls_back(self):
        from coa_serve.config import _valid_lexical_retriever_strategies

        with (
            patch(
                "coa_serve.config.importlib.util.spec_from_file_location",
                return_value=None,
            ),
            structlog.testing.capture_logs() as logs,
        ):
            strategies = _valid_lexical_retriever_strategies()

        assert strategies == {"chunk_based_semantic"}
        warn_entries = [entry for entry in logs if entry.get("event") == "lexical_strategies_spec_unavailable"]
        assert warn_entries, "expected a lexical_strategies_spec_unavailable warning"
        assert warn_entries[0]["log_level"] == "warning"

    def test_exec_module_exception_warns_and_falls_back(self):
        import sys

        from coa_serve.config import _valid_lexical_retriever_strategies

        real_spec_from_file_location = __import__(
            "importlib.util", fromlist=["spec_from_file_location"]
        ).spec_from_file_location

        def fake_spec_from_file_location(name, location):
            spec = real_spec_from_file_location(name, location)
            spec.loader.exec_module = MagicMock(side_effect=SyntaxError("simulated"))
            return spec

        with (
            patch(
                "coa_serve.config.importlib.util.spec_from_file_location",
                side_effect=fake_spec_from_file_location,
            ),
            structlog.testing.capture_logs() as logs,
        ):
            strategies = _valid_lexical_retriever_strategies()

        assert strategies == {"chunk_based_semantic"}
        warn_entries = [entry for entry in logs if entry.get("event") == "lexical_strategies_load_failed"]
        assert warn_entries, "expected a lexical_strategies_load_failed warning"
        assert warn_entries[0]["log_level"] == "warning"
        assert warn_entries[0]["error_type"] == "SyntaxError"
        # The half-built module was popped from sys.modules in the finally block.
        assert "_lexical_strategies_for_config" not in sys.modules

    @patch("coa_serve.config.boto3")
    def test_load_config_still_succeeds_when_registry_load_fails(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        with patch(
            "coa_serve.config._valid_lexical_retriever_strategies",
            return_value={"chunk_based_semantic"},
        ):
            config = load_config()

        assert config.lexical_retriever_strategy == "chunk_based_semantic"


@pytest.mark.unit
class TestShaclGraphValidationFlag:
    """Namespace-graph check switch: SHACL_GRAPH_VALIDATION_ENABLED, default ON."""

    @patch("coa_serve.config.boto3")
    def test_defaults_on(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_graph_validation_enabled is True

    @patch.dict("os.environ", {"SHACL_GRAPH_VALIDATION_ENABLED": "true"})
    @patch("coa_serve.config.boto3")
    def test_env_true_enables(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_graph_validation_enabled is True

    @patch.dict("os.environ", {"SHACL_GRAPH_VALIDATION_ENABLED": "FALSE"})
    @patch("coa_serve.config.boto3")
    def test_env_false_disables(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_graph_validation_enabled is False

    @patch.dict("os.environ", {"SHACL_GRAPH_VALIDATION_ENABLED": "garbage"})
    @patch("coa_serve.config.boto3")
    def test_env_unrecognized_stays_on(self, mock_boto3):
        # Default-on, flip-to-false semantics: only 0/false/no disable, so an
        # unset/typo'd deploy context leaves the graph check ENABLED.
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_graph_validation_enabled is True


@pytest.mark.unit
class TestShaclDrValidationFlag:
    """Deep-Reasoning row check switch: SHACL_DR_VALIDATION_ENABLED, default ON.

    Same default-on/flip-to-false parsing as the global SHACL_VALIDATION_ENABLED.
    """

    @patch("coa_serve.config.boto3")
    def test_defaults_on_when_unset(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_dr_validation_enabled is True

    @patch.dict("os.environ", {"SHACL_DR_VALIDATION_ENABLED": "false"})
    @patch("coa_serve.config.boto3")
    def test_env_false_disables(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_dr_validation_enabled is False

    @patch.dict("os.environ", {"SHACL_DR_VALIDATION_ENABLED": "NO"})
    @patch("coa_serve.config.boto3")
    def test_env_no_disables_case_insensitive(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_dr_validation_enabled is False

    @patch.dict("os.environ", {"SHACL_DR_VALIDATION_ENABLED": "garbage"})
    @patch("coa_serve.config.boto3")
    def test_env_unrecognized_stays_on(self, mock_boto3):
        # Default-on lever: anything other than 0/false/no leaves validation ON, so
        # a typo can never silently DISABLE the DR row check (fail-safe toward validating).
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_dr_validation_enabled is True


@pytest.mark.unit
class TestShaclMaxValidationWork:
    """Cumulative-work breaker budget: SHACL_MAX_VALIDATION_WORK, default 40,000."""

    @patch("coa_serve.config.boto3")
    def test_default(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_max_validation_work == 40_000

    @patch.dict("os.environ", {"SHACL_MAX_VALIDATION_WORK": "500000"})
    @patch("coa_serve.config.boto3")
    def test_env_override(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_max_validation_work == 500_000

    @patch.dict("os.environ", {"SHACL_MAX_VALIDATION_WORK": "0"})
    @patch("coa_serve.config.boto3")
    def test_env_zero_disables_breaker(self, mock_boto3):
        # 0 is in range [0, 1e9] and disables the breaker (the row cap still applies).
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_max_validation_work == 0

    @patch.dict("os.environ", {"SHACL_MAX_VALIDATION_WORK": "garbage"})
    @patch("coa_serve.config.boto3")
    def test_env_invalid_falls_back_to_default(self, mock_boto3):
        mock_ssm = MagicMock()
        mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
        mock_boto3.client.return_value = mock_ssm

        assert load_config().shacl_max_validation_work == 40_000


@pytest.mark.unit
class TestRouterEnabledConfig:
    """ROUTER_ENABLED is the routing rollback switch: on unless set false."""

    @staticmethod
    def _load(monkeypatch, value: str | None):
        if value is None:
            monkeypatch.delenv("ROUTER_ENABLED", raising=False)
        else:
            monkeypatch.setenv("ROUTER_ENABLED", value)
        with patch("coa_serve.config.boto3") as mock_boto3:
            mock_ssm = MagicMock()
            mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
            mock_boto3.client.return_value = mock_ssm
            return load_config()

    @pytest.mark.parametrize(("value", "expected"), [(None, True), ("true", True), ("false", False), ("0", False)])
    def test_router_enabled(self, monkeypatch, value, expected):
        assert self._load(monkeypatch, value).router_enabled is expected


@pytest.mark.unit
class TestRoutingSwitchConfig:
    """The routed-serve switches are validated at startup; a bad value keeps the default."""

    @staticmethod
    def _load(monkeypatch, **env: str):
        for name in (
            "ROUTED_SQL_MODE",
            "ROUTED_SQL_AGENT_BELOW",
            "SPECULATIVE_DEEP_REASONING",
            "EXHAUSTIVE_SINGLE_TIER",
            "ROUTED_EXHAUSTIVE_DEEP",
            "TIER3_EXHAUSTIVE_TOP_K",
        ):
            monkeypatch.delenv(name, raising=False)
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        with patch("coa_serve.config.boto3") as mock_boto3:
            mock_ssm = MagicMock()
            mock_ssm.get_parameter.return_value = {"Parameter": {"Value": "gr-test"}}
            mock_boto3.client.return_value = mock_ssm
            return load_config()

    def test_defaults(self, monkeypatch):
        config = self._load(monkeypatch)
        assert config.routed_sql_mode == "writer_first"
        assert config.routed_sql_agent_below == 0.6
        assert config.speculative_deep_reasoning is True
        assert config.exhaustive_single_tier is True
        assert config.routed_exhaustive_deep is False
        assert config.tier3_exhaustive_top_k == 50

    def test_valid_values_are_read(self, monkeypatch):
        config = self._load(
            monkeypatch,
            ROUTED_SQL_MODE="Agent",
            ROUTED_SQL_AGENT_BELOW="0.4",
            SPECULATIVE_DEEP_REASONING="off",
            EXHAUSTIVE_SINGLE_TIER="false",
            ROUTED_EXHAUSTIVE_DEEP="on",
            TIER3_EXHAUSTIVE_TOP_K="100",
        )
        assert config.routed_sql_mode == "agent"
        assert config.routed_sql_agent_below == 0.4
        assert config.speculative_deep_reasoning is False
        assert config.exhaustive_single_tier is False
        assert config.routed_exhaustive_deep is True
        assert config.tier3_exhaustive_top_k == 100

    @pytest.mark.parametrize(
        ("name", "value", "field", "default"),
        [
            ("ROUTED_SQL_MODE", "writer-first", "routed_sql_mode", "writer_first"),
            ("ROUTED_SQL_AGENT_BELOW", "abc", "routed_sql_agent_below", 0.6),
            ("ROUTED_SQL_AGENT_BELOW", "1.5", "routed_sql_agent_below", 0.6),
            ("SPECULATIVE_DEEP_REASONING", "maybe", "speculative_deep_reasoning", True),
            ("EXHAUSTIVE_SINGLE_TIER", "of", "exhaustive_single_tier", True),
            ("ROUTED_EXHAUSTIVE_DEEP", "2", "routed_exhaustive_deep", False),
            ("TIER3_EXHAUSTIVE_TOP_K", "0", "tier3_exhaustive_top_k", 50),
            ("TIER3_EXHAUSTIVE_TOP_K", "500", "tier3_exhaustive_top_k", 50),
            ("TIER3_EXHAUSTIVE_TOP_K", "fifty", "tier3_exhaustive_top_k", 50),
        ],
    )
    def test_a_bad_value_logs_and_keeps_the_default(self, monkeypatch, name, value, field, default):
        with structlog.testing.capture_logs() as logs:
            config = self._load(monkeypatch, **{name: value})
        assert getattr(config, field) == default
        assert any(entry.get("name") == name for entry in logs)
