# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
WEB_MAIN = (ROOT / "terraform/web/main.tf").read_text()
PROVIDERS = (ROOT / "terraform/web/providers.tf").read_text()
FIXTURE = (ROOT / "terraform/test-fixtures/cloudfront-routing/main.tf").read_text()


def test_terraform_uses_shared_origin_request_handler() -> None:
    assert "../../infra/lambda/spa-origin-request" in WEB_MAIN
    assert 'event_type = "origin-request"' in WEB_MAIN
    assert "aws_lambda_function.spa_origin_request.qualified_arn" in WEB_MAIN


def test_terraform_has_no_blanket_spa_error_mapping() -> None:
    assert 'dynamic "custom_error_response"' not in WEB_MAIN
    assert "response_page_path" not in WEB_MAIN


def test_origin_rewriter_is_not_on_ordered_behaviors() -> None:
    ordered = WEB_MAIN.split('dynamic "ordered_cache_behavior"', 1)[1]
    ordered = ordered.split("logging_config", 1)[0]
    assert 'event_type = "origin-request"' not in ordered


def test_archive_provider_is_declared() -> None:
    assert 'source  = "hashicorp/archive"' in PROVIDERS


def test_fixture_rate_limit_counts_only_waf_proof_requests() -> None:
    assert 'search_string         = "/waf-proof/"' in FIXTURE
    assert "scope_down_statement" in FIXTURE
    assert "uri_path {}" in FIXTURE
