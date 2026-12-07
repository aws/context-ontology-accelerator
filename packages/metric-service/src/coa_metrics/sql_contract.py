# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""CreateMetric's SQL contract for a sqlStatement metric that an import writes.

CreateMetric and OSI import refuse a statement that modifies data, is not one SELECT, cannot run as Tier 1 runs it
(Trino), or is longer than the OSI bound. The governed decoder checks only the measure's shape, so every import that
writes a sqlStatement metric checks it here first; a refusal is ``unsupported_syntax`` naming the metric.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from coa_common.governed_model.refusals import UNSUPPORTED_SYNTAX, ModelError

from coa_metrics.osi_parser import MAX_SQL_EXPRESSION_LENGTH
from coa_metrics.validator import check_data_modifying, check_select_shape, check_tier1_execution_shape


def statement_error(dialects: Mapping[str, Any]) -> str | None:
    """Why a statement's dialect texts break the contract, or None. A text that is not a string is the decoder's."""
    texts = [(str(dialect).upper(), sql) for dialect, sql in dialects.items() if isinstance(sql, str)]
    for dialect, sql in texts:
        if len(sql) > MAX_SQL_EXPRESSION_LENGTH:
            return f"SQL expression must be at most {MAX_SQL_EXPRESSION_LENGTH} characters"
        error = check_data_modifying(sql, dialect) or check_select_shape(sql, dialect)
        if error:
            return error
    if not texts:
        return None
    return check_tier1_execution_shape([{"dialect": dialect, "expression": sql} for dialect, sql in texts])


def require_statement(name: Any, measure: Any) -> None:
    """Refuse a metric whose ``measure`` is a sqlStatement outside the contract."""
    statement = measure.get("sqlStatement") if isinstance(measure, Mapping) else None
    dialects = statement.get("dialects") if isinstance(statement, Mapping) else None
    error = statement_error(dialects) if isinstance(dialects, Mapping) else None
    if error:
        raise ModelError(UNSUPPORTED_SYNTAX, f"metric {name!r}: {error}")


def require_statements(documents: Iterable[Any]) -> None:
    """Refuse the first metric document (``{kind, key, document}``) whose sqlStatement breaks the contract."""
    for item in documents:
        document = item.get("document") if isinstance(item, Mapping) and item.get("kind") == "metric" else None
        if isinstance(document, Mapping):
            require_statement(document.get("name"), document.get("measure"))
