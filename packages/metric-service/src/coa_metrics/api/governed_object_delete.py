# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""DeleteSegment's delete of one governed object by id (a metric is deleted by name, through DeleteMetric).

``DELETE .../segments/{id}`` -> 204 | 400 | 403 | 404 | 409 | 503, in this order:
- 400 for an id outside GovernedObjectId (not echoed);
- the caller's allowedMetrics grant: 403 without an identity, 503 on a failed or malformed read;
- the namespace's catalog, its sources registered first (as the exports register them) so every object reads as it
  is and a hidden and a missing object take the same path: an unknown namespace is 404, the registry or the store
  unavailable 503;
- 404 for a missing id, and for one the grant names by neither name nor id;
- 409 ``{code, message}`` with a fixed generic message for an ``in_use`` refusal: something depends on this
  object, with no dependent identities or counts; nothing deleted;
- 503 when the store fails the write, nothing deleted.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import structlog
from coa_common.governed_model.catalog import Catalog
from coa_common.governed_model.refusals import ModelError
from coa_common.response import api_response

from coa_metrics import metric_grant, readable_catalog
from coa_metrics.api import governed_deletes
from coa_metrics.api.contract import check_governed_id
from coa_metrics.api.evaluate_metrics import with_namespace_catalog

logger = structlog.get_logger(__name__)

# (catalog, namespace, id) -> the object's name; raises ModelError when there is no such readable object.
NameOf = Callable[[Catalog, str, str], str]
# (namespace, name, grant) -> a 409 body when this route must not delete the object, else None.
Guard = Callable[[str, str, metric_grant.MetricGrant], dict[str, Any] | None]


def delete_governed_object(
    event: dict[str, Any],
    namespace: str,
    key: str,
    *,
    kind: str,
    label: str,
    surface: str,
    name_of: NameOf,
    guard: Guard | None = None,
) -> dict[str, Any]:
    """Delete the governed ``kind`` with id ``key`` (the path's ``label``) in ``namespace``, under the rules above."""
    id_error = check_governed_id(key, label)
    if id_error:
        return api_response(400, {"message": id_error})
    try:
        grant = metric_grant.for_caller(event, namespace, surface)
    except metric_grant.GrantRefusedError as refused:
        return refused.response
    missing = 404, {"message": f"{kind} {key!r} was not found"}

    def delete(catalog: Catalog) -> tuple[int, dict[str, Any]]:
        try:
            governed_deletes.register_sources(catalog, namespace)
        except governed_deletes.GovernedDeleteRefusedError as refused:  # the registry failed or did not answer
            return refused.response["statusCode"], json.loads(refused.response["body"])
        try:
            name = name_of(catalog, namespace, key)
        except ModelError:
            return missing
        if not grant.permits_object(name, key, kind=kind):
            return missing
        conflict = guard(namespace, name, grant) if guard else None
        if conflict:
            return 409, conflict
        try:
            catalog.delete(namespace, kind, key, tolerate_existing=True)
        except ModelError as err:
            return 409, readable_catalog.redacted(err, readable_catalog.outside_grant(catalog, namespace, grant))
        except Exception:
            logger.exception("governed_object_delete_failed", namespace=namespace, kind=kind)
            return 503, governed_deletes.UNAVAILABLE
        return 204, {}

    return with_namespace_catalog(namespace, delete)
