# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""S3 turtle-artifact reader for the SHACL loaders.

Reads namespace-live ontology artifacts (compiled SHACL shapes, R2RML mapping)
from the shared contract location
``s3://{SHACL_ARTIFACTS_BUCKET}/ontologies/{namespace}/{version}/{filename}`` -- the
same layout the few-shot example loader uses
(``coa_common.constants.ontology_artifact_s3_key``). Provides plain
``(namespace, version) -> str | None`` callables to inject into
``S3ConstraintsTtlSource`` / ``R2rmlRowToRdf``.

Graceful by design (the producer pipeline may not have published yet): a missing
bucket, missing object, access error, or read failure returns ``None`` so the
validator early-exits (informational feature never breaks a query).
"""

from __future__ import annotations

import os
from collections.abc import Callable

import boto3
import structlog
from coa_common import resolve_region, sync_boto_config
from coa_common.constants import (
    ONTOLOGY_ARTIFACT_R2RML,
    ONTOLOGY_ARTIFACT_SHACL,
    ONTOLOGY_ARTIFACT_SHACL_RULES,
    ontology_artifact_s3_key,
)

logger = structlog.get_logger(__name__)

# The bucket the published SHACL artifacts are read from. Its own name, so the
# few-shot example loader (which reads ONTOLOGY_BUCKET) stays off on serve.
SHACL_BUCKET_ENV = "SHACL_ARTIFACTS_BUCKET"


class S3TurtleArtifactReader:
    """Fetches turtle artifacts by ``(namespace, version, filename)`` from S3.

    Args:
        bucket: ontology-artifacts bucket. Empty/None -> reader is inert (always
            returns ``None``), so the SHACL feature no-ops with no shapes.
        region: AWS region for the S3 client.
        s3_client: optional injected client (tests pass a stub).
    """

    def __init__(self, bucket: str | None = None, region: str | None = None, s3_client=None) -> None:
        """Resolve the bucket (falling back to ``SHACL_ARTIFACTS_BUCKET``), region, and optional client."""
        self._bucket = bucket or os.environ.get(SHACL_BUCKET_ENV, "")
        self._region = region or resolve_region()
        self._s3 = s3_client

    @property
    def available(self) -> bool:
        """True when a bucket is configured (the reader can actually fetch)."""
        return bool(self._bucket)

    @property
    def bucket(self) -> str:
        """The configured ontology-artifacts bucket (empty when inert)."""
        return self._bucket

    def _client(self):
        if self._s3 is None:
            # Tight timeouts and standard retries: a stalled read must give up
            # well inside the SHACL timeout instead of holding a thread for 60 s.
            self._s3 = boto3.client("s3", region_name=self._region, config=sync_boto_config())
        return self._s3

    def read(self, namespace: str, version: str, filename: str) -> str | None:
        """Return the artifact's text, or ``None`` when it does not exist.

        Only a missing object (``NoSuchKey`` / 404) means "nothing published".
        Any other failure (access denied, throttling, a decode error) raises, so
        the caller reports a validator error that is not cached and alarms,
        instead of treating it as "no rules are published".
        """
        if not self.available:
            return None
        try:
            key = ontology_artifact_s3_key(namespace, version, filename)
        except Exception as exc:
            logger.warning("shacl_artifact_key_invalid", namespace=namespace, error=type(exc).__name__)
            return None
        try:
            obj = self._client().get_object(Bucket=self._bucket, Key=key)
            body = obj["Body"]
            try:
                return body.read().decode("utf-8")
            finally:
                body.close()
        except Exception as exc:
            if _is_missing_object(exc):
                logger.info("shacl_artifact_absent", namespace=namespace, filename=filename)
                return None
            logger.warning(
                "shacl_artifact_read_failed",
                namespace=namespace,
                filename=filename,
                error=type(exc).__name__,
                code=_error_code(exc),
            )
            raise

    def shacl_reader(self) -> Callable[[str, str], str | None]:
        """A ``(namespace, version) -> shapes_ttl | None`` callable for ShapeSource."""
        return lambda namespace, version: self.read(namespace, version, ONTOLOGY_ARTIFACT_SHACL)

    def r2rml_reader(self) -> Callable[[str, str], str | None]:
        """A ``(namespace, version) -> r2rml_ttl | None`` callable for R2rmlRowToRdf."""
        return lambda namespace, version: self.read(namespace, version, ONTOLOGY_ARTIFACT_R2RML)

    def rules_reader(self) -> Callable[[str, str], str | None]:
        """A ``(namespace, version) -> rules_ttl | None`` callable for the rules ShapeSource."""
        return lambda namespace, version: self.read(namespace, version, ONTOLOGY_ARTIFACT_SHACL_RULES)


def _error_code(exc: BaseException) -> str:
    response = getattr(exc, "response", None)
    error = response.get("Error", {}) if isinstance(response, dict) else {}
    return str(error.get("Code", "")) if isinstance(error, dict) else ""


def _is_missing_object(exc: BaseException) -> bool:
    """True only for "the object does not exist" (NoSuchKey / 404)."""
    if _error_code(exc) in ("NoSuchKey", "404", "NotFound"):
        return True
    response = getattr(exc, "response", None)
    meta = response.get("ResponseMetadata", {}) if isinstance(response, dict) else {}
    return isinstance(meta, dict) and meta.get("HTTPStatusCode") == 404
