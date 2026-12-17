# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for response.py CORS configuration."""

from __future__ import annotations

import os
from unittest.mock import patch

import pytest

pytestmark = pytest.mark.unit


class TestCorsConfiguration:
    """Test that CORS headers require explicit ALLOWED_ORIGIN configuration."""

    def test_allowed_origin_env_var_is_used(self):
        """Test that ALLOWED_ORIGIN from environment is used in api_response."""
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": "https://prod.example.com"}, clear=True):
            import importlib

            from coa_common import response

            importlib.reload(response)

            result = response.api_response(200, {"message": "ok"})
            assert result["headers"]["Access-Control-Allow-Origin"] == "https://prod.example.com"

    def test_missing_allowed_origin_raises_on_use(self):
        """Missing ALLOWED_ORIGIN raises RuntimeError when api_response is called, not at import."""
        with patch.dict(os.environ, {}, clear=True):
            import importlib

            from coa_common import response

            # Import succeeds (no crash)
            importlib.reload(response)

            # But calling api_response fails
            with pytest.raises(RuntimeError, match="ALLOWED_ORIGIN environment variable must be set"):
                response.api_response(200, {"message": "ok"})

    def test_api_response_includes_cors_headers(self):
        """Test that api_response function includes configured CORS headers."""
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": "https://test.example.com"}, clear=True):
            import importlib

            from coa_common import response

            importlib.reload(response)

            result = response.api_response(200, {"message": "ok"})

            assert result["statusCode"] == 200
            assert result["headers"]["Access-Control-Allow-Origin"] == "https://test.example.com"
            assert result["headers"]["Access-Control-Allow-Headers"] == "Content-Type,Authorization"
            assert result["headers"]["Access-Control-Allow-Methods"] == "GET,POST,PUT,DELETE,OPTIONS"
            assert result["headers"]["Content-Type"] == "application/json"


class TestModeledErrorType:
    """A modelled error's answer names its shape in X-Amzn-ErrorType, which a browser may read cross-origin."""

    @pytest.fixture(autouse=True)
    def _origin(self):
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": "https://test.example.com"}, clear=True):
            yield

    def test_every_response_exposes_the_error_type_header(self):
        from coa_common import response

        result = response.api_response(200, {"message": "ok"})
        assert result["headers"]["Access-Control-Expose-Headers"] == "x-amzn-ErrorType"

    @pytest.mark.parametrize(
        ("status", "shape"),
        [
            (400, "ValidationError"),
            (403, "AccessDeniedError"),
            (404, "NotFoundError"),
            (409, "ConflictError"),
            (500, "InternalServerError"),
            (503, "ServiceUnavailableError"),
        ],
    )
    def test_a_modelled_status_names_its_shape(self, status, shape):
        from coa_common import response

        answered = response.with_modeled_error_type(response.api_response(status, {"message": "m", "code": "in_use"}))
        assert answered["headers"]["X-Amzn-ErrorType"] == shape
        assert response.modeled_error_headers(status) == {"X-Amzn-ErrorType": shape}

    @pytest.mark.parametrize("status", [200, 201, 204, 405, 413, 502, 504])
    def test_any_other_status_names_none(self, status):
        from coa_common import response

        answered = response.with_modeled_error_type(response.api_response(status, {}))
        assert "X-Amzn-ErrorType" not in answered["headers"]
        assert response.modeled_error_headers(status) == {}

    def test_a_type_already_named_is_kept(self):
        from coa_common import response

        named = response.api_response(404, {"message": "m"}, {"X-Amzn-ErrorType": "NamespaceNotFoundError"})
        assert response.with_modeled_error_type(named)["headers"]["X-Amzn-ErrorType"] == "NamespaceNotFoundError"


SECURITY_HEADERS = {
    "Strict-Transport-Security": "max-age=63072000; includeSubDomains; preload",
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "strict-origin-when-cross-origin",
    "Cache-Control": "no-store",
}


class TestSecurityHeaders:
    """API Gateway sends a Lambda proxy response as the Lambda wrote it: the Lambda writes the security headers."""

    def test_api_response_any_answer_carries_security_headers_with_cors(self) -> None:
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": "https://test.example.com"}, clear=True):
            from coa_common import response

            headers = response.api_response(404, {"message": "Not found"})["headers"]

        assert {k: headers[k] for k in SECURITY_HEADERS} == SECURITY_HEADERS
        assert headers["Content-Type"] == "application/json"
        assert headers["Access-Control-Allow-Origin"] == "https://test.example.com"

    def test_api_response_extra_header_overrides_security_header(self) -> None:
        with patch.dict(os.environ, {"ALLOWED_ORIGIN": "https://test.example.com"}, clear=True):
            from coa_common import response

            headers = response.api_response(200, {}, extra_headers={"Cache-Control": "max-age=60"})["headers"]

        assert headers["Cache-Control"] == "max-age=60"
        assert headers["Strict-Transport-Security"] == SECURITY_HEADERS["Strict-Transport-Security"]

    def test_security_headers_mutating_result_leaves_next_call_unchanged(self) -> None:
        from coa_common import response

        response.security_headers()["X-Frame-Options"] = "SAMEORIGIN"
        assert response.security_headers() == SECURITY_HEADERS
