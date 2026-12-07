# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Graph-route file shapes, limits and failure types."""

from __future__ import annotations

import re
from pathlib import Path

DEMO_ENV = "COA_DEMO_GRAPH_CATALOG"


DEMO_FLAG = "COA_LOCAL_DEMO"


NEPTUNE_ENDPOINT_ENV = "COA_GRAPH_NEPTUNE_ENDPOINT"

NEPTUNE_CLUSTERS_ENV = "COA_GRAPH_NEPTUNE_CLUSTERS"

EXECUTOR_FILE = "neptune-executor.json"


PLATFORM_ENDPOINT_ENV = "NEPTUNE_ENDPOINT"  # COA's own store/ontology cluster (metric-service-stack.ts)


CATALOG_GRAPH_BASE = "https://ontology-workbench.local"  # the store's default graph base, refused even if reconfigured


PROFILE = {"profile": "coa.parameterized-metrics", "profileVersion": "0.1.0"}


REGISTERED_MAX_ROWS = 100


ENGINE_HTTP = re.compile(r"\(HTTP (?P<engine_status>[0-9]{3})(?: (?P<engine_code>[A-Za-z][A-Za-z0-9]*))?\)$")


ENGINE_CONNECTION = re.compile(r"\(connection failed \((?P<engine_cause>[A-Za-z][A-Za-z0-9]*)\)\)$")


REGISTERED_TIMEOUT_SECONDS = 30


REGISTERED_MAX_SEGMENTS = 8


MISSING_DECLARATION = "missing_declaration"  # refusal_codes.json


INCOHERENT_METADATA = "incoherent_metadata"  # refusal_codes.json


INCOMPATIBLE_MEMBER = "incompatible_member"  # refusal_codes.json


RENDERABLE_DIRECTION = "OBJECT_TO_SUBJECT"  # ?member <fact> ?f: the member (the one side) is the subject


CATALOG_FILES = ("segments.yaml", "sources.json", "measures.json")


_EXECUTED_STAGES = frozenset({"execution"})


GraphFiles = tuple[Path, Path, Path]


XSD = "http://www.w3.org/2001/XMLSchema#"


_BINDINGS = {
    "number": {"kind": "literal", "datatype": XSD + "decimal"},
    "enum": {"kind": "literal", "datatype": XSD + "string"},
    "entity": {"kind": "iri"},
}


_XSD = "http://www.w3.org/2001/XMLSchema#"


_GRAPH_DATATYPES = {"iri": "iri", **{t: _XSD + t for t in ("string", "boolean", "integer", "decimal", "double")}}


class GraphRouteUnavailable(Exception):
    """The graph route or its explicitly enabled local demo cannot compile or answer (ServiceUnavailableError)."""


class GraphSourceUnusable(Exception):
    """The entity's registered graph source cannot answer here; the message names the source and the fix."""
