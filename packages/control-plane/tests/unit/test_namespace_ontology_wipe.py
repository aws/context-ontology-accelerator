# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The namespace deletion pipeline wipes a namespace's ontology data on the engine directly.

The public proxy now refuses a DELETE /namespaces/{ns}/ontologies that names no ontology; this internal wipe never
went through the proxy and still calls the engine's DELETE /ontologies/ with only the namespace.
"""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
from coa_control_plane.namespace import cleanup

pytestmark = pytest.mark.unit

NAMESPACE = "3f2b8c1e-4d5a-4b6c-8d7e-9f0a1b2c3d4e"


def test_the_namespace_wipe_still_reaches_the_engine_directly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://ontology-engine.ns:8001")
    response = MagicMock()
    response.read.return_value = b'{"graphsDropped": 3, "indexDeleted": true, "dynamoItemsDeleted": 9}'
    response.__enter__ = MagicMock(return_value=response)
    response.__exit__ = MagicMock(return_value=False)
    with patch.object(cleanup.urllib_request, "urlopen", return_value=response) as urlopen:
        cleanup.delete_all_ontologies(NAMESPACE)
    (request,), _ = urlopen.call_args
    assert (request.get_method(), request.full_url) == (
        "DELETE",
        f"http://ontology-engine.ns:8001/ontologies/?namespace={NAMESPACE}",
    )
