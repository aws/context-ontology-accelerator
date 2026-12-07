# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The 400 of a refused metric or segment (fragment) save: message, typed code, JSON pointer and rule."""

from __future__ import annotations

from typing import Any

from coa_common.definition_refusal import DefinitionRefused, pointer
from coa_common.response import api_response
from pydantic import BaseModel, ValidationError

from coa_metrics.api.validation_errors import format_validation_error

_ENUM_ERRORS = frozenset({"enum", "literal_error"})


def refusal_response(exc: ValueError) -> dict[str, Any]:
    """A located refusal answers its first element's code, path and rule beside the message; others the message."""
    body: dict[str, Any] = {"message": str(exc)}
    if isinstance(exc, DefinitionRefused) and exc.refusals:
        first = exc.refusals[0]
        body |= {"code": first.code, "path": first.path, "rule": first.rule}
    return api_response(400, body)


def _in_body(body: Any, loc: tuple[int | str, ...], kind: str) -> tuple[int | str, ...]:
    """The longest prefix of ``loc`` naming a node of ``body`` (a union branch tag such as ``float`` names none).

    A missing member is named too, as the last token, when its parent object is in the body.
    """
    node = body
    for depth, item in enumerate(loc):
        index = isinstance(node, list) and isinstance(item, int) and 0 <= item < len(node)
        if index or (isinstance(node, dict) and item in node):
            node = node[item]
        else:
            missing = kind == "missing" and depth == len(loc) - 1 and isinstance(node, dict)
            return loc[: depth + 1] if missing else loc[:depth]
    return loc


def schema_response(exc: ValidationError, body: Any) -> dict[str, Any]:
    """The generated request model's first error, located: an enum value is not_in_enum, the rest schema_validation."""
    errors = exc.errors()
    kind, loc = (errors[0]["type"], errors[0]["loc"]) if errors else ("", ())
    code = "not_in_enum" if kind in _ENUM_ERRORS else "schema_validation"
    answer = {"message": format_validation_error(exc), "code": code, "path": pointer("", *_in_body(body, loc, kind))}
    return api_response(400, answer | {"rule": "request.schema"})


def validate_request[RequestT: BaseModel](body: Any, model: type[RequestT]) -> RequestT | dict[str, Any]:
    """The body validated as the Smithy-generated request model, or the 400 response."""
    try:
        return model.model_validate(body)
    except ValidationError as exc:
        return schema_response(exc, body)
