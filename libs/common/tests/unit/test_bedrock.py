# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the common BedrockClient."""

from __future__ import annotations

from contextlib import suppress
from unittest.mock import MagicMock, patch

import pytest
from coa_common.bedrock import (
    DEFAULT_MODEL_ID,
    DEFAULT_RULE_MODEL_ID,
    FALLBACK_CHAT_MODEL_ID,
    FALLBACK_RULE_MODEL_ID,
    BedrockClient,
    BedrockInvocationResult,
    BedrockTruncationError,
    GuardrailBlockedError,
    InputTooLargeError,
    PromptSegment,
    extract_text_blocks,
    make_bedrock_runtime_client,
    resolve_chat_model_id,
    resolve_rule_model_id,
)
from coa_common.embeddings import BedrockEmbedder

pytestmark = pytest.mark.unit


class TestDefaultModelIdResolution:
    """The chat model default is resolved from the environment.

    Tests target ``resolve_chat_model_id`` rather than reloading the module,
    which would swap the module object out from under the rest of this file's patches.
    """

    def test_env_var_wins(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "jp.anthropic.claude-haiku-4-5-20251001-v1:0")
        assert resolve_chat_model_id() == "jp.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_accepts_a_bare_in_region_model_id(self, monkeypatch):
        # Some models publish geo profiles for only a subset of regions, so a
        # bare in-region id must be usable too.
        monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "anthropic.claude-haiku-4-5")
        assert resolve_chat_model_id() == "anthropic.claude-haiku-4-5"

    def test_falls_back_to_the_shared_default(self, monkeypatch):
        monkeypatch.delenv("BEDROCK_CHAT_MODEL_ID", raising=False)
        assert resolve_chat_model_id() == FALLBACK_CHAT_MODEL_ID
        assert FALLBACK_CHAT_MODEL_ID == "us.anthropic.claude-haiku-4-5-20251001-v1:0"

    def test_empty_env_var_falls_back(self, monkeypatch):
        # An empty value is a misconfiguration, not a request for an empty model
        # id — fall back rather than sending "" to Bedrock.
        monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "")
        assert resolve_chat_model_id() == FALLBACK_CHAT_MODEL_ID

    def test_module_default_uses_the_resolver(self):
        # DEFAULT_MODEL_ID is what the BedrockClient constructor defaults to.
        assert resolve_chat_model_id() == DEFAULT_MODEL_ID


class TestResolveRuleModelId:
    """NL -> rule drafting model resolution (translate_rule / draft-rule route).

    Distinct from the chat model: defaults to Opus 5.5 and reads its OWN env var
    so rule authoring can be upgraded without perturbing the cheaper paths.
    """

    def test_env_var_wins(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_RULE_MODEL_ID", "us.anthropic.claude-sonnet-5")
        assert resolve_rule_model_id() == "us.anthropic.claude-sonnet-5"

    def test_falls_back_to_opus_5_5(self, monkeypatch):
        monkeypatch.delenv("BEDROCK_RULE_MODEL_ID", raising=False)
        assert resolve_rule_model_id() == FALLBACK_RULE_MODEL_ID
        assert FALLBACK_RULE_MODEL_ID == "us.anthropic.claude-opus-5-5"

    def test_empty_env_var_falls_back(self, monkeypatch):
        monkeypatch.setenv("BEDROCK_RULE_MODEL_ID", "")
        assert resolve_rule_model_id() == FALLBACK_RULE_MODEL_ID

    def test_does_not_reuse_the_chat_env_var(self, monkeypatch):
        # Setting the CHAT var must NOT change the rule model (separate knobs).
        monkeypatch.setenv("BEDROCK_CHAT_MODEL_ID", "us.anthropic.claude-haiku-4-5-20251001-v1:0")
        monkeypatch.delenv("BEDROCK_RULE_MODEL_ID", raising=False)
        assert resolve_rule_model_id() == FALLBACK_RULE_MODEL_ID

    def test_module_default_uses_the_resolver(self):
        assert resolve_rule_model_id() == DEFAULT_RULE_MODEL_ID


class TestExtractTextBlocks:
    """Select the answer by block type, not position (reasoning-model safe)."""

    def test_single_text_block(self):
        assert extract_text_blocks([{"text": "hello"}]) == "hello"

    def test_skips_reasoning_content_block(self):
        # A reasoning model emits reasoningContent (no "text" key) BEFORE the
        # answer's text block — the exact shape that made content[0]["text"] raise.
        blocks = [
            {"reasoningContent": {"reasoningText": {"text": "let me think", "signature": "sig"}}},
            {"text": '{"choice": "Claim"}'},
        ]
        assert extract_text_blocks(blocks) == '{"choice": "Claim"}'

    def test_joins_multiple_text_blocks(self):
        assert extract_text_blocks([{"text": "a"}, {"text": "b"}]) == "a\nb"

    def test_raises_when_no_text_block(self):
        # Only reasoning / non-text content → no answer. Must raise, never "".
        with pytest.raises(ValueError, match="no text content block"):
            extract_text_blocks([{"reasoningContent": {"reasoningText": {"text": "x", "signature": "s"}}}])

    def test_raises_on_empty_list(self):
        with pytest.raises(ValueError, match="no text content block"):
            extract_text_blocks([])


class TestBedrockClient:
    @patch("coa_common.bedrock.boto3")
    def test_invoke_parses_json_response(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"key": "value"}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        result = client.invoke("system", "user")

        assert isinstance(result, BedrockInvocationResult)
        assert result.result == {"key": "value"}
        assert result.input_tokens == 10
        assert result.output_tokens == 5
        assert result.latency_ms > 0
        mock_client.converse.assert_called_once_with(
            modelId="us.anthropic.claude-haiku-4-5-20251001-v1:0",
            messages=[{"role": "user", "content": [{"text": "user"}]}],
            system=[{"text": "system"}],
            inferenceConfig={"maxTokens": 4096},
        )

    @patch("coa_common.bedrock.boto3")
    def test_invoke_parses_reasoning_model_response(self, mock_boto3):
        # A reasoning model returns reasoningContent at content[0] and the answer
        # at content[1]. The old content[0]["text"] indexing raised KeyError here;
        # invoke() must skip the reasoning block and parse the answer.
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {
                "message": {
                    "content": [
                        {"reasoningContent": {"reasoningText": {"text": "deliberating", "signature": "sig"}}},
                        {"text": '{"key": "value"}'},
                    ]
                }
            },
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        result = client.invoke("system", "user")

        assert result.result == {"key": "value"}

    @patch("coa_common.bedrock.boto3")
    def test_invoke_strips_markdown_fences(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '```json\n{"key": "value"}\n```'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        result = client.invoke("system", "user")

        assert result.result == {"key": "value"}

    @patch("coa_common.bedrock.boto3")
    def test_invoke_raises_on_invalid_json(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "not json"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        with pytest.raises(ValueError, match="Invalid Bedrock response format"):
            client.invoke("system", "user")

    @patch("coa_common.bedrock.boto3")
    def test_invoke_reports_max_tokens_as_truncation_before_json_parsing(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"tables": [{"name": "orders"'}]}},
            "stopReason": "max_tokens",
            "usage": {"inputTokens": 100, "outputTokens": 512},
        }

        client = BedrockClient(region="us-east-1", model_id="test-model")
        with pytest.raises(BedrockTruncationError) as raised:
            client.invoke("system", "user", max_tokens=512)

        exc = raised.value
        assert exc.model_id == "test-model"
        assert exc.stop_reason == "max_tokens"
        assert exc.output_tokens == 512
        assert exc.max_tokens == 512
        assert "Invalid Bedrock response format" not in str(exc)
        assert "requested_max_tokens=512" in str(exc)

    @patch("coa_common.bedrock.boto3")
    def test_invoke_reports_max_tokens_even_when_output_envelope_is_incomplete(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = {
            "stopReason": "max_tokens",
            "usage": {"inputTokens": 100, "outputTokens": 512},
        }

        client = BedrockClient(region="us-east-1", model_id="test-model")
        with pytest.raises(BedrockTruncationError, match="stop_reason=max_tokens"):
            client.invoke("system", "user", max_tokens=512)

    @patch("coa_common.bedrock.boto3")
    def test_invoke_raises_on_empty_content(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "   "}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        with pytest.raises(ValueError, match="Bedrock returned empty response"):
            client.invoke("system", "user")

    @patch("coa_common.bedrock.boto3")
    def test_invoke_raises_on_client_error(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        error_response = {"Error": {"Code": "ThrottlingException", "Message": "Rate exceeded"}}
        mock_client.exceptions.ClientError = type("ClientError", (Exception,), {})
        mock_client.converse.side_effect = mock_client.exceptions.ClientError(error_response, "Converse")

        client = BedrockClient(region="us-east-1")
        with pytest.raises(mock_client.exceptions.ClientError):
            client.invoke("system", "user")

    @patch("coa_common.bedrock.boto3")
    def test_custom_model_id(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-west-2", model_id="custom-model")
        client.invoke("sys", "usr")

        call_kwargs = mock_client.converse.call_args[1]
        assert call_kwargs["modelId"] == "custom-model"

    @patch("coa_common.bedrock.boto3")
    def test_custom_max_tokens(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"result": "ok"}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        client.invoke("sys", "usr", max_tokens=8192)

        call_kwargs = mock_client.converse.call_args[1]
        assert call_kwargs["inferenceConfig"] == {"maxTokens": 8192}

    @patch("coa_common.bedrock.boto3")
    def test_invoke_passes_temperature_when_given(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }

        client = BedrockClient(region="us-east-1", model_id="m")
        client.invoke("sys", "user", max_tokens=10, temperature=0.0)

        assert mock_client.converse.call_args.kwargs["inferenceConfig"] == {"maxTokens": 10, "temperature": 0.0}

    @patch("coa_common.bedrock.boto3")
    def test_invoke_omits_temperature_by_default(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "{}"}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 1, "outputTokens": 1},
        }

        client = BedrockClient(region="us-east-1", model_id="m")
        client.invoke("sys", "user", max_tokens=10)

        assert mock_client.converse.call_args.kwargs["inferenceConfig"] == {"maxTokens": 10}

    @patch("coa_common.bedrock.boto3")
    def test_invoke_rejects_oversized_input(self, mock_boto3):
        """Prompts exceeding max_input_chars are rejected before any Bedrock call."""
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        client = BedrockClient(region="us-east-1", max_input_chars=100)
        with pytest.raises(InputTooLargeError):
            client.invoke("system", "x" * 200)

        mock_client.converse.assert_not_called()


class TestGuardrailIntegration:
    @patch("coa_common.bedrock.boto3")
    def test_guardrail_config_passed_when_id_set(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        client.invoke("sys", "usr")

        call_kwargs = mock_client.converse.call_args[1]
        assert call_kwargs["guardrailConfig"] == {
            "guardrailIdentifier": "gr-123",
            "guardrailVersion": "DRAFT",
            "trace": "enabled",
        }

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_config_not_passed_when_id_absent(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1")
        client.invoke("sys", "usr")

        call_kwargs = mock_client.converse.call_args[1]
        assert "guardrailConfig" not in call_kwargs

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_blocked_raises_error(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "I cannot help with that."}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": {
                "guardrail": {
                    "outputAssessments": {
                        "gr-123": [
                            {"contentPolicy": {"filters": [{"action": "BLOCKED", "type": "VIOLENCE"}]}},
                        ]
                    }
                }
            },
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with pytest.raises(GuardrailBlockedError, match="gr-123"):
            client.invoke("sys", "usr")

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_blocked_when_no_trace(self, mock_boto3):
        """Conservatively treat as blocked when trace is absent."""
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "blocked"}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with pytest.raises(GuardrailBlockedError):
            client.invoke("sys", "usr")

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_anonymize_does_not_raise(self, mock_boto3):
        """PII ANONYMIZE is not a block — response is usable with masked values."""
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"description": "Contact {EMAIL} for info"}'}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": {
                "guardrail": {
                    "outputAssessments": {
                        "gr-123": [
                            {
                                "sensitiveInformationPolicy": {
                                    "piiEntities": [{"action": "ANONYMIZED", "type": "EMAIL"}]
                                }
                            },
                        ]
                    }
                }
            },
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        result = client.invoke("sys", "usr")
        assert result.result == {"description": "Contact {EMAIL} for info"}

    @patch("coa_common.bedrock.logger")
    @patch("coa_common.bedrock.boto3")
    def test_guardrail_intervened_without_block_logs_masking_warning(self, mock_boto3, mock_logger):
        """A masking (ANONYMIZE) intervention must leave an observable log line."""
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"description": "Contact {EMAIL}"}'}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": {
                "guardrail": {
                    "outputAssessments": {
                        "gr-123": [
                            {
                                "sensitiveInformationPolicy": {
                                    "piiEntities": [{"action": "ANONYMIZED", "type": "EMAIL"}]
                                }
                            },
                        ]
                    }
                }
            },
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        client.invoke("sys", "usr")

        masking_logs = [
            c for c in mock_logger.warning.call_args_list if "intervened without blocking" in str(c.args[0])
        ]
        assert len(masking_logs) == 1, "masking intervention must log exactly one warning"

    @patch("coa_common.bedrock.logger")
    @patch("coa_common.bedrock.boto3")
    def test_guardrail_blocked_does_not_log_masking_warning(self, mock_boto3, mock_logger):
        """A BLOCK raises and must not ALSO emit the masking-intervention warning
        (the two branches are mutually exclusive: blocked raises before intervened)."""
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "I cannot help with that."}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": {
                "guardrail": {
                    "outputAssessments": {
                        "gr-123": [
                            {"contentPolicy": {"filters": [{"action": "BLOCKED", "type": "VIOLENCE"}]}},
                        ]
                    }
                }
            },
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with pytest.raises(GuardrailBlockedError):
            client.invoke("sys", "usr")

        masking_logs = [
            c for c in mock_logger.warning.call_args_list if "intervened without blocking" in str(c.args[0])
        ]
        assert masking_logs == [], "a blocked response must not log the masking-intervention warning"

    # A guardrail trace echoes the text each policy matched. These values must stay out of the logs.
    _MATCHED_VALUES = ("Jane Doe", "123-45-6789", "codename-falcon", "darn")

    def _intervention_trace(self, pii_action: str) -> dict:
        return {
            "guardrail": {
                "outputAssessments": {
                    "gr-123": [
                        {
                            "topicPolicy": {"topics": [{"name": "legal-advice", "type": "DENY", "action": pii_action}]},
                            "sensitiveInformationPolicy": {
                                "piiEntities": [{"type": "NAME", "match": "Jane Doe", "action": pii_action}],
                                "regexes": [
                                    {
                                        "name": "ssn",
                                        "regex": "\\d{3}-\\d{2}-\\d{4}",
                                        "match": "123-45-6789",
                                        "action": pii_action,
                                    }
                                ],
                            },
                            "wordPolicy": {
                                "customWords": [{"match": "codename-falcon", "action": pii_action}],
                                "managedWordLists": [{"match": "darn", "type": "PROFANITY", "action": pii_action}],
                            },
                        }
                    ]
                }
            }
        }

    def _logged_text(self, caplog) -> str:
        return "\n".join(r.getMessage() for r in caplog.records)

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_block_log_names_policies_but_not_matched_values(self, mock_boto3, caplog):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": "blocked"}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": self._intervention_trace("BLOCKED"),
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with caplog.at_level("DEBUG"), pytest.raises(GuardrailBlockedError):
            client.invoke("sys", "usr")

        logged = self._logged_text(caplog)
        assert "Guardrail blocked response" in logged
        for value in self._MATCHED_VALUES:
            assert value not in logged
        for action in (
            "sensitiveInformationPolicy:NAME=BLOCKED",
            "sensitiveInformationPolicy:ssn=BLOCKED",
            "wordPolicy:-=BLOCKED",
            "wordPolicy:PROFANITY=BLOCKED",
            "topicPolicy:legal-advice=BLOCKED",
        ):
            assert action in logged

    @patch("coa_common.bedrock.boto3")
    def test_guardrail_masking_log_names_policies_but_not_matched_values(self, mock_boto3, caplog):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"description": "Contact {NAME}"}'}]}},
            "stopReason": "guardrail_intervened",
            "usage": {"inputTokens": 10, "outputTokens": 5},
            "trace": self._intervention_trace("ANONYMIZED"),
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with caplog.at_level("DEBUG"):
            client.invoke("sys", "usr")

        logged = self._logged_text(caplog)
        assert "intervened without blocking" in logged
        assert "sensitiveInformationPolicy:NAME=ANONYMIZED" in logged
        for value in self._MATCHED_VALUES:
            assert value not in logged

    @patch("coa_common.bedrock.boto3")
    def test_custom_guardrail_version(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client

        mock_client.converse.return_value = {
            "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
            "stopReason": "end_turn",
            "usage": {"inputTokens": 10, "outputTokens": 5},
        }

        client = BedrockClient(region="us-east-1", guardrail_id="gr-456", guardrail_version="3")
        client.invoke("sys", "usr")

        call_kwargs = mock_client.converse.call_args[1]
        assert call_kwargs["guardrailConfig"]["guardrailVersion"] == "3"


class TestPromptSegments:
    """A segmented user message screens only the guarded segments with the guardrail."""

    _OK = {
        "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 1, "outputTokens": 1},
    }
    _SEGMENTS = [
        PromptSegment("Table: ", guarded=False),
        PromptSegment("sales.orders"),
        PromptSegment("\n\nColumns:\n", guarded=False),
        PromptSegment("  - id (bigint)"),
        PromptSegment(""),
        PromptSegment("\n\nREQUIRED: generate a description.", guarded=False),
    ]

    def _content(self, mock_boto3, user_prompt, **client_kwargs):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        mock_client.converse.return_value = self._OK
        BedrockClient(region="us-east-1", **client_kwargs).invoke("sys", user_prompt)
        return mock_client.converse.call_args[1]["messages"][0]["content"]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_maps_static_to_text_and_data_to_guard_content(self, mock_boto3):
        content = self._content(mock_boto3, self._SEGMENTS, guardrail_id="gr-1")
        assert content == [
            {"text": "Table: "},
            {"guardContent": {"text": {"text": "sales.orders"}}},
            {"text": "\n\nColumns:\n"},
            # The empty guarded segment is dropped, so the two static segments merge.
            {"guardContent": {"text": {"text": "  - id (bigint)"}}},
            {"text": "\n\nREQUIRED: generate a description."},
        ]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_merge_adjacent_same_kind(self, mock_boto3):
        segments = [PromptSegment("a"), PromptSegment("b"), PromptSegment("c", guarded=False)]
        content = self._content(mock_boto3, segments, guardrail_id="gr-1")
        assert content == [{"guardContent": {"text": {"text": "ab"}}}, {"text": "c"}]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_without_guarded_data_screens_everything(self, mock_boto3):
        # No guarded text at all: fall back to one plain block, which the guardrail
        # screens in full (no empty guardContent block is ever sent).
        segments = [PromptSegment("a", guarded=False), PromptSegment(""), PromptSegment("b", guarded=False)]
        assert self._content(mock_boto3, segments, guardrail_id="gr-1") == [{"text": "ab"}]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_all_empty_raises_before_calling_bedrock(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        client = BedrockClient(region="us-east-1", guardrail_id="gr-1")
        with pytest.raises(ValueError, match="no non-empty segments"):
            client.invoke("sys", [PromptSegment(""), PromptSegment("", guarded=False)])
        mock_client.converse.assert_not_called()

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_without_guardrail_sends_one_text_block(self, mock_boto3):
        content = self._content(mock_boto3, self._SEGMENTS)
        assert content == [{"text": "".join(s.text for s in self._SEGMENTS)}]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_plain_string_with_guardrail_is_unchanged(self, mock_boto3):
        assert self._content(mock_boto3, "usr", guardrail_id="gr-1") == [{"text": "usr"}]

    @patch("coa_common.bedrock.boto3")
    def test_invoke_segments_input_limit_counts_every_segment(self, mock_boto3):
        mock_client = MagicMock()
        mock_boto3.client.return_value = mock_client
        client = BedrockClient(region="us-east-1", guardrail_id="gr-1", max_input_chars=100)
        # Each segment alone is under the limit; together with the system prompt they exceed it.
        segments = [PromptSegment("x" * 40, guarded=False), PromptSegment("y" * 40)]
        with pytest.raises(InputTooLargeError):
            client.invoke("s" * 30, segments)
        mock_client.converse.assert_not_called()


class TestGuardrailDecisionMetrics:
    """Converse guardrail decisions are counted and logged."""

    _ALLOW_RESPONSE = {
        "output": {"message": {"content": [{"text": '{"ok": true}'}]}},
        "stopReason": "end_turn",
        "usage": {"inputTokens": 10, "outputTokens": 5},
    }
    _BLOCK_RESPONSE = {
        "output": {"message": {"content": [{"text": "I cannot help."}]}},
        "stopReason": "guardrail_intervened",
        "usage": {"inputTokens": 10, "outputTokens": 5},
        "trace": {
            "guardrail": {
                "outputAssessments": {
                    "gr-123": [{"contentPolicy": {"filters": [{"action": "BLOCKED", "type": "VIOLENCE"}]}}]
                }
            }
        },
    }

    @staticmethod
    def _invoke(mock_boto3, response, **client_kwargs):
        """Invoke with a canned Converse response, returning the CloudWatch mock."""
        mock_client = MagicMock()
        mock_client.converse.return_value = response
        mock_boto3.client.return_value = mock_client
        cw = MagicMock()
        client = BedrockClient(region="us-east-1", **client_kwargs)
        with (
            patch("coa_common.guardrail_metrics._cloudwatch_client", return_value=cw),
            suppress(GuardrailBlockedError),
        ):
            client.invoke("sys", "usr")
        return cw

    @staticmethod
    def _metrics(cw):
        return {m["MetricName"]: m for m in cw.put_metric_data.call_args.kwargs["MetricData"]}

    @patch("coa_common.bedrock.boto3")
    def test_block_emits_invocations_blocked_and_latency(self, mock_boto3):
        cw = self._invoke(mock_boto3, self._BLOCK_RESPONSE, guardrail_id="gr-123")
        metrics = self._metrics(cw)
        assert set(metrics) == {"GuardrailInvocations", "GuardrailBlocked", "GuardrailLatency"}
        assert {"Name": "Decision", "Value": "BLOCK"} in metrics["GuardrailInvocations"]["Dimensions"]

    @patch("coa_common.bedrock.boto3")
    def test_allow_emits_invocations_without_blocked(self, mock_boto3):
        cw = self._invoke(mock_boto3, self._ALLOW_RESPONSE, guardrail_id="gr-123")
        metrics = self._metrics(cw)
        assert "GuardrailBlocked" not in metrics
        assert {"Name": "Decision", "Value": "ALLOW"} in metrics["GuardrailInvocations"]["Dimensions"]

    @patch("coa_common.bedrock.boto3")
    def test_no_metrics_when_unguarded(self, mock_boto3):
        """Counting unguarded calls as ALLOW would make the block rate meaningless."""
        cw = self._invoke(mock_boto3, self._ALLOW_RESPONSE)
        cw.put_metric_data.assert_not_called()

    @patch("coa_common.bedrock.boto3")
    def test_component_dimension_defaults_to_enrichment(self, mock_boto3):
        cw = self._invoke(mock_boto3, self._ALLOW_RESPONSE, guardrail_id="gr-123")
        for metric in self._metrics(cw).values():
            assert {"Name": "Component", "Value": "enrichment"} in metric["Dimensions"]

    @patch("coa_common.bedrock.boto3")
    def test_component_dimension_is_overridable(self, mock_boto3):
        cw = self._invoke(mock_boto3, self._ALLOW_RESPONSE, guardrail_id="gr-123", component="ontology-shapes")
        assert {"Name": "Component", "Value": "ontology-shapes"} in self._metrics(cw)["GuardrailInvocations"][
            "Dimensions"
        ]

    @patch("coa_common.bedrock.boto3")
    def test_decision_log_line_has_required_keys(self, mock_boto3):
        mock_client = MagicMock()
        mock_client.converse.return_value = self._BLOCK_RESPONSE
        mock_boto3.client.return_value = mock_client

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with (
            patch("coa_common.guardrail_metrics.logger") as mock_logger,
            pytest.raises(GuardrailBlockedError),
        ):
            client.invoke("sys", "usr")

        assert mock_logger.info.call_args[0][0] == "guardrail_decision"
        kwargs = mock_logger.info.call_args.kwargs
        assert kwargs["component"] == "enrichment"
        assert kwargs["decision"] == "BLOCK"
        assert kwargs["filter_type"] == "CONTENT"
        assert kwargs["latency_ms"] >= 0

    @patch("coa_common.bedrock.boto3")
    def test_metric_failure_still_raises_on_block(self, mock_boto3):
        """A broken emitter must not let blocked content through."""
        mock_client = MagicMock()
        mock_client.converse.return_value = self._BLOCK_RESPONSE
        mock_boto3.client.return_value = mock_client
        cw = MagicMock()
        cw.put_metric_data.side_effect = RuntimeError("cloudwatch down")

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with (
            patch("coa_common.guardrail_metrics._cloudwatch_client", return_value=cw),
            pytest.raises(GuardrailBlockedError),
        ):
            client.invoke("sys", "usr")

    @patch("coa_common.bedrock.boto3")
    def test_telemetry_double_fault_still_raises_on_block(self, mock_boto3):
        """The block must survive BOTH the metric put and the fallback log failing.

        The emit sits between the block-determination and the raise, so a
        telemetry exception escaping it would return blocked content to the
        caller as if the guardrail had allowed it.
        """
        mock_client = MagicMock()
        mock_client.converse.return_value = self._BLOCK_RESPONSE
        mock_boto3.client.return_value = mock_client
        cw = MagicMock()
        cw.put_metric_data.side_effect = RuntimeError("cloudwatch down")

        client = BedrockClient(region="us-east-1", guardrail_id="gr-123")
        with (
            patch("coa_common.guardrail_metrics._cloudwatch_client", return_value=cw),
            patch("coa_common.guardrail_metrics.logger") as mock_logger,
            pytest.raises(GuardrailBlockedError),
        ):
            mock_logger.info.side_effect = RuntimeError("stdout closed")
            mock_logger.warning.side_effect = RuntimeError("stdout closed")
            client.invoke("sys", "usr")


class TestMakeBedrockRuntimeClient:
    """One factory builds every bedrock-runtime client; each caller keeps its own settings.

    Contract: the client targets ``bedrock-runtime`` in ``region`` (else
    ``resolve_region()``), retries in adaptive mode with ``max_attempts``, reads
    with ``read_timeout``, and pools ``max(pool_size, 10)`` connections.
    """

    @pytest.mark.parametrize(("pool_size", "expected"), [(1, 10), (9, 10), (10, 10), (11, 11), (60, 60)])
    def test_pool_is_the_callers_size_floored_at_the_botocore_default(self, pool_size, expected):
        client = make_bedrock_runtime_client(region="us-east-1", pool_size=pool_size, read_timeout=60, max_attempts=5)

        assert client.meta.config.max_pool_connections == expected

    def test_default_pool_is_the_botocore_default(self):
        client = make_bedrock_runtime_client(region="us-east-1", read_timeout=60, max_attempts=5)

        assert client.meta.config.max_pool_connections == 10

    def test_service_timeout_and_retries(self):
        client = make_bedrock_runtime_client(region="eu-west-1", read_timeout=300, max_attempts=5)

        assert client.meta.service_model.service_name == "bedrock-runtime"
        assert client.meta.region_name == "eu-west-1"
        assert client.meta.config.read_timeout == 300
        assert client.meta.config.retries["mode"] == "adaptive"
        # botocore stores max_attempts as retries after the first call.
        assert client.meta.config.retries["total_max_attempts"] == 6

    def test_region_falls_back_to_resolve_region(self, monkeypatch):
        monkeypatch.setenv("AWS_REGION", "ap-northeast-1")

        client = make_bedrock_runtime_client(read_timeout=60, max_attempts=3)

        assert client.meta.region_name == "ap-northeast-1"

    def test_bedrock_client_keeps_three_attempts_and_its_timeout(self):
        inner = BedrockClient(region="us-west-2", read_timeout=45)._client

        assert inner.meta.region_name == "us-west-2"
        assert inner.meta.config.read_timeout == 45
        assert inner.meta.config.retries == {"mode": "adaptive", "total_max_attempts": 4}
        assert inner.meta.config.max_pool_connections == 10

    def test_embedder_pools_its_worker_count(self):
        embedder = BedrockEmbedder(
            model_id="us.cohere.embed-v4:0", region="us-east-1", max_workers=32, read_timeout=120
        )

        config = embedder.client.meta.config
        assert config.max_pool_connections == 32
        assert config.read_timeout == 120
        assert config.retries == {"mode": "adaptive", "total_max_attempts": 6}
