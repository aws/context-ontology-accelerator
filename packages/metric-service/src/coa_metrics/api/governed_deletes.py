# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The governed half of the legacy metric deletes: DELETE /metrics/{name} and BulkDeleteMetrics.

A legacy delete first deletes the governed metrics of the same names, as one change over the namespace's catalog
with its sources registered; only then the legacy subjects. A refusal or a failure there is the request's answer:
the registry's 503, 409 ``{code, message}`` for a governed refusal (``in_use``), and 503 for any other failure. It
leaves both in place, except in an unrestricted deleteAll, which deletes in batches: the batches before a failed one
stay deleted, and repeating the request finishes the delete.
"""

from __future__ import annotations

from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.governed_model.sources import source_from_record
from coa_common.response import api_response

from coa_metrics import governed_sides, governed_store, readable_catalog

logger = structlog.get_logger(__name__)

UNAVAILABLE = {"message": "the metric catalog is unavailable; retry later"}
REGISTRY_UNAVAILABLE = {"message": "the sources registry is unavailable; retry later"}


def register_sources(catalog: Catalog, namespace: str) -> None:
    """Register the namespace's sources on ``catalog`` before a governed delete.

    The registry's ``lookup_source`` tells the two cases apart. One that did not answer (a timeout, an error) is 503
    before anything is deleted, and the client retries. A source it no longer holds is gone: it is left
    unregistered, the objects that name it stay as broken as they already were, and the delete goes on (deleting
    what names a gone source is cleanup).

    Raises:
        GovernedDeleteRefusedError: the registry did not answer. A failure reading the catalog raises as it is.
    """
    from coa_serve.clients.sources_registry import SourceRegistryUnavailableError  # noqa: PLC0415  (governed only)

    from coa_metrics.api import evaluate_metrics  # noqa: PLC0415

    source_ids = governed_sides.named_source_ids(catalog, namespace)
    try:
        items = evaluate_metrics.run_sync(_lookup(namespace, source_ids))
    except SourceRegistryUnavailableError as exc:
        logger.warning("governed_delete_registry_unavailable", namespace=namespace, error=str(exc))
        raise GovernedDeleteRefusedError(api_response(503, REGISTRY_UNAVAILABLE)) from exc
    for source_id, item in items.items():
        if item:
            catalog.register_source(namespace, source_from_record(item))
        else:
            logger.info("governed_delete_source_gone", namespace=namespace, source=source_id)


async def _lookup(namespace: str, source_ids: set[str]) -> dict[str, dict[str, Any]]:
    """Each source's record, {} for one the registry no longer holds; a registry that did not answer raises."""
    from coa_metrics.api import evaluate_metrics  # noqa: PLC0415  the evaluate stack: loaded by governed deletes only

    registry = evaluate_metrics._sources_registry()
    return {source_id: await registry.lookup_source(namespace, source_id) for source_id in sorted(source_ids)}


class GovernedDeleteRefusedError(Exception):
    """The governed delete did not finish; ``response`` is the request's answer.

    Nothing was deleted, except in a batched delete (an unrestricted deleteAll): the batches before the one that
    failed stay deleted, and a retry deletes the rest.
    """

    def __init__(self, response: dict[str, Any]) -> None:
        """``response`` is the API Gateway answer to send."""
        super().__init__(response.get("statusCode"))
        self.response = response


def delete_envelopes(namespace: str, names: set[str], batch: int | None = None) -> set[str]:
    """Delete the governed metrics named in ``names``; the names that had one.

    Raises:
        GovernedDeleteRefusedError: the registry is unavailable, the catalog refuses, or the store fails.
    """
    if not names:
        return set()
    try:
        catalog = Catalog(store=governed_store.NeptuneEnvelopeStore([namespace]), require_segment_semantics=True)
        register_sources(catalog, namespace)
        return governed_store.delete_metric_envelopes(catalog, namespace, names, batch)
    except GovernedDeleteRefusedError:
        raise
    except ModelError as err:
        shown = readable_catalog.redacted(err, readable_catalog.Outside())
        raise GovernedDeleteRefusedError(api_response(409, shown)) from None
    except Exception:
        logger.exception("governed_metric_delete_failed", namespace=namespace, names=sorted(names))
        raise GovernedDeleteRefusedError(api_response(503, UNAVAILABLE)) from None
