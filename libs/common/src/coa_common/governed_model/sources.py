# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""A registered data source: the authority a dataset binds to, and what it can answer.

A source declares its capabilities. Discovery shows exactly that declaration, and the
call gate checks it, so a call that needs an undeclared capability is refused before
anything is compiled or executed. A source that declares nothing gets its
language's conservative default.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass, replace
from typing import Any

from coa_common.governed_model.languages import SOURCE_MAPPING, Capabilities, language
from coa_common.governed_model.refusals import (
    CORRUPT_RECORD,
    INVALID_TYPE,
    UNDECLARED_FIELD,
    UNSUPPORTED_KIND,
    ModelError,
)

__all__ = [
    "DEFAULT_MAX_ROWS",
    "MAX_ROWS",
    "Capabilities",
    "Source",
    "admit_source",
    "encode_capabilities",
    "source_from_record",
]

DEFAULT_MAX_ROWS = 1000
"""A source that declares no ``maxRows`` bounds a members read at 1000 members."""
MAX_ROWS = 100000


@dataclass(frozen=True)
class Source:
    """A source registered in a namespace, with its query language and dialect or version."""

    data_source_id: str
    language: str
    dialect: str
    declared: Capabilities | None = None
    max_rows: int = DEFAULT_MAX_ROWS
    """The trusted bound of a members read on this source, from its registration only."""

    @property
    def capabilities(self) -> Capabilities:
        """The declared capabilities (or the language default), naming this source's language."""
        spec = language(self.language)
        if spec is None:
            raise ModelError(UNSUPPORTED_KIND, f"source language {self.language!r} is not implemented")
        base = self.declared or spec.capabilities
        return replace(base, languages=((self.language, self.dialect),))


def encode_capabilities(capabilities: Capabilities) -> dict[str, Any]:
    """The discovery form of a capability declaration."""
    return {
        "languages": [{"language": lang, "dialect": dialect} for lang, dialect in capabilities.languages],
        "reads": list(capabilities.reads),
        "aggregates": list(capabilities.aggregates),
        "groupBy": capabilities.group_by,
        "timeGrains": list(capabilities.time_grains),
        "maxRows": capabilities.max_rows,
    }


def admit_source(source: Source) -> Source:
    """Refuse a language the server does not implement; never guess one."""
    spec = language(source.language)
    if spec is None:
        raise ModelError(UNSUPPORTED_KIND, f"source language {source.language!r} is not implemented")
    if source.dialect not in spec.dialects:
        raise ModelError(
            UNSUPPORTED_KIND, f"{source.language} dialect or version {source.dialect!r} is not implemented"
        )
    return source


_HINTS = ("dialect", "language")


def _configuration(item: Mapping[str, Any]) -> dict[str, Any]:
    try:
        configuration = json.loads(item.get("configuration") or "{}")
    except (TypeError, ValueError) as exc:
        raise ModelError(
            CORRUPT_RECORD, f"data source {item.get('sourceId')!r} has an unreadable configuration"
        ) from exc
    if not isinstance(configuration, dict):
        raise ModelError(CORRUPT_RECORD, f"data source {item.get('sourceId')!r} has an unreadable configuration")
    return configuration


def _query_engine(item: Mapping[str, Any], sub_type: str) -> str | None:
    """The engine serve executes on: the item's ``queryEngine``; without one, serve uses Athena.

    Serve never re-derives it (``composite_executor._fetch_jdbc_source`` goes direct only on JDBC or REDSHIFT).
    """
    if sub_type == "RDF_SPARQL":
        return None
    return "ATHENA" if item.get("queryEngine") is None else str(item["queryEngine"]).upper()


def source_from_record(item: Mapping[str, Any]) -> Source:
    """The Source of a data source as main registers it (mapping v2).

    Its language and dialect follow ``sourceSubType``, the ``queryEngine`` main executes on and, for
    direct JDBC, the configuration ``engine``. The engine is upper-cased and a missing one is legacy
    PostgreSQL, as main reads it. Language and dialect are never read from a metric definition or an
    import file, so an item that carries them is refused; an unmapped subtype, query engine or engine
    is ``unsupported_kind``.
    """
    hinted = sorted(k for k in _HINTS if k in item)
    if hinted:
        raise ModelError(UNDECLARED_FIELD, f"a data-source item does not declare {hinted}")
    source_id, sub_type = item.get("sourceId"), item.get("sourceSubType")
    if not isinstance(source_id, str) or not source_id or not isinstance(sub_type, str):
        raise ModelError(UNSUPPORTED_KIND, "a data-source item needs sourceId and sourceSubType")
    configuration = _configuration(item)
    engine = str(configuration.get("engine") or "POSTGRESQL").upper()
    query_engine = _query_engine(item, sub_type)
    mapped = SOURCE_MAPPING.get((sub_type, query_engine, engine if query_engine == "JDBC" else None))
    if mapped is None:
        raise ModelError(UNSUPPORTED_KIND, f"no query language is mapped for {sub_type} on {query_engine}/{engine}")
    return admit_source(Source(source_id, *mapped, max_rows=_max_rows(configuration, source_id)))


def _max_rows(configuration: Mapping[str, Any], source_id: str) -> int:
    """The registration's ``maxRows``: an integer from 1 to MAX_ROWS, or absent for the default."""
    if "maxRows" not in configuration:
        return DEFAULT_MAX_ROWS
    rows: object = configuration["maxRows"]
    if isinstance(rows, bool) or not isinstance(rows, int) or not 1 <= rows <= MAX_ROWS:
        raise ModelError(INVALID_TYPE, f"data source {source_id!r} maxRows must be an integer from 1 to {MAX_ROWS}")
    return rows
