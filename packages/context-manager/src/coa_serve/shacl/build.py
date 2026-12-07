# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Assembly helper: build the pluggable runtime validator from service config.

Wires the S3 turtle-artifact reader -> per-kind ShapeSource + RowToRdf -> a
``CompositeValidator`` composed of the SHACL validation plugins:

  * ``shacl_constraints`` — property-VALUE SHACL constraints.
  * ``shacl_rules``       — SHACL-AF rules (``sh:rule``/``sh:sparql``), pyshacl
                            advanced mode. No-ops (skips) until a
                            ``rules_shacl.ttl`` artifact is published.

Both kinds are always registered; each self-skips when its artifact is absent, so
there is no need for a per-kind enable flag. A NEW kind is added by writing one
``ValidationPlugin`` and appending it below. Returns ``None`` when no
ontology-artifacts bucket is configured, so the orchestrator's
``shacl_validator=None`` path stays a clean no-op.
"""

from __future__ import annotations

import structlog
from coa_common.shacl import (
    ColumnMapping,
    CompositeValidator,
    R2rmlRowToRdf,
    RuntimeShaclValidator,
    S3ConstraintsTtlSource,
    ValidationPlugin,
    parse_rule_shapes,
)

from ..clients.ttl_cache import TtlLruCache
from .artifact_reader import S3TurtleArtifactReader

logger = structlog.get_logger(__name__)

# Match the shape cache TTL (shape_source._SHAPES_TTL_S): both artifacts are
# resolved under the "latest" namespace-live pointer, so a short TTL bounds how
# long a re-published artifact is stale on the warm path.
_R2RML_CACHE_TTL_S = 120.0
_R2RML_CACHE_MAX = 256


def build_shacl_validator(
    bucket: str | None = None,
    region: str | None = None,
    *,
    max_validation_work: int = 0,
) -> CompositeValidator | None:
    """Construct the composite runtime validator, or ``None`` when unconfigured.

    Args:
        bucket: ontology-artifacts bucket; when empty the feature no-ops (``None``).
        region: AWS region for the S3 client.
        max_validation_work: cumulative-work budget (see
            ``coa_common.shacl.runtime_validator.validation_work``) passed to
            each plugin; 0 disables the breaker.

    Returns:
        A ``CompositeValidator`` over the SHACL constraints + rules plugins, or
        ``None`` when the bucket is unset.
    """
    reader = S3TurtleArtifactReader(bucket=bucket, region=region)
    if not reader.available:
        logger.info("shacl_validator_disabled_no_bucket")
        return None

    # Shared row->RDF mapper (one r2rml cache) reused by every SHACL-family plugin.
    r2rml_cache: TtlLruCache[tuple[str, str], dict[str, ColumnMapping]] = TtlLruCache(
        ttl_s=_R2RML_CACHE_TTL_S, max_size=_R2RML_CACHE_MAX
    )
    row_to_rdf = R2rmlRowToRdf(reader.r2rml_reader(), r2rml_cache)

    # Both kinds always register; each skips cleanly when its artifact is absent.
    plugins: list[ValidationPlugin] = [
        RuntimeShaclValidator(
            S3ConstraintsTtlSource(reader.shacl_reader()),
            row_to_rdf,
            name="shacl_constraints",
            advanced=False,
            max_validation_work=max_validation_work,
        ),
        RuntimeShaclValidator(
            S3ConstraintsTtlSource(reader.rules_reader(), parser=parse_rule_shapes),
            row_to_rdf,
            name="shacl_rules",
            advanced=True,
            max_validation_work=max_validation_work,
        ),
    ]

    validator = CompositeValidator(plugins)
    logger.info("shacl_validator_built", bucket=reader.bucket, plugins=validator.plugin_names)
    return validator
