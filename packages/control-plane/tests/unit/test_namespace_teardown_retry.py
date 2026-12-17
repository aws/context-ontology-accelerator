# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the ontology deletion task and its engine client."""

from unittest.mock import MagicMock, patch

import pytest
from coa_control_plane.namespace import cleanup
from coa_control_plane.namespace.deletion_pipeline import delete_ontology


@pytest.mark.unit
def test_ontology_step_retries_after_restoring_endpoint(monkeypatch):
    event = {"namespaceId": "ns-123"}
    monkeypatch.delenv("ONTOLOGY_ENGINE_ENDPOINT", raising=False)
    engine_response = MagicMock()
    engine_response.__enter__.return_value.read.return_value = b"{}"

    with (
        patch.object(cleanup.urllib_request, "urlopen", return_value=engine_response) as engine,
        patch.object(delete_ontology, "delete_ontology_artifacts") as artifacts,
    ):
        with pytest.raises(cleanup.OntologyTeardownNotConfigured, match="ONTOLOGY_ENGINE_ENDPOINT"):
            delete_ontology.handler(event, None)
        engine.assert_not_called()
        artifacts.assert_not_called()

        monkeypatch.setenv("ONTOLOGY_ENGINE_ENDPOINT", "http://engine.internal")
        assert delete_ontology.handler(event, None) == event
        request = engine.call_args.args[0]
        assert request.get_method() == "DELETE"
        assert request.full_url == "http://engine.internal/ontologies/?namespace=ns-123"
        artifacts.assert_called_once_with("ns-123")
