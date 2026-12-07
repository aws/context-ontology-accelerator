# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Publisher/consumer filename contract for the published ontology artifacts.

REGRESSION (found on the deployed coa-dev env, 2026-08-26): the serve-side
reverse-map reader resolved ``ONTOLOGY_ARTIFACT_R2RML`` to ``"r2rml.ttl"`` while
the ontology-engine ACCEPT path writes ``latest/mappings.r2rml``. Nothing
crashed. The S3 GET 404'd, ``R2rmlRowToRdf`` cached an EMPTY reverse map,
``build_graph`` emitted zero triples, and every runtime SHACL validation
returned ``skip_reason="pruned"`` — shapes loaded fine, zero rows checked, and
the trace reported success. Both sides had green unit tests; neither asserted
the filename the OTHER side used.

These tests bind the two halves to the same constant, so a rename on either
side fails here instead of silently disabling validation in production.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from coa_common.constants import (
    ONTOLOGY_ARTIFACT_R2RML,
    ONTOLOGY_ARTIFACT_SHACL,
    ONTOLOGY_ARTIFACT_SHACL_RULES,
)

pytestmark = pytest.mark.unit

_RULES_STORE = Path(__file__).resolve().parents[2] / "src" / "coa_ontology" / "rules_store.py"


def test_r2rml_constant_matches_the_published_filename() -> None:
    """The reverse-map reader must ask for the file ACCEPT actually writes.

    ACCEPT publishes an ontology version, and deploying it copies the version's VKG files into
    ``latest/`` under the names in ``versions.storage.VKG_FILES`` (``publish_to_latest``).
    """
    from coa_ontology.versions.storage import VKG_FILES

    published = set(VKG_FILES.values())
    assert ONTOLOGY_ARTIFACT_R2RML in published, (
        f"serve reads {ONTOLOGY_ARTIFACT_R2RML!r} but ACCEPT publishes "
        f"{sorted(published)!r} — the S3 GET will 404 and runtime SHACL will "
        f"silently degrade to skip_reason='pruned'"
    )


def test_r2rml_constant_is_not_the_never_written_legacy_name() -> None:
    """Pin the specific regression: 'r2rml.ttl' is written by no publisher."""
    assert ONTOLOGY_ARTIFACT_R2RML != "r2rml.ttl", (
        "ONTOLOGY_ARTIFACT_R2RML was reset to the legacy 'r2rml.ttl', which no "
        "publisher writes; the reverse map will come back empty"
    )
    assert ONTOLOGY_ARTIFACT_R2RML == "mappings.r2rml"


def test_shacl_artifact_constants_are_referenced_by_the_publisher() -> None:
    """The SHACL artifacts never drifted because the PUBLISHER interpolates the CONSTANT.

    ``Key=f"{latest_key}/{ONTOLOGY_ARTIFACT_SHACL}"`` cannot disagree with the
    reader by construction — that is the pattern r2rml should have used, and the
    reason only r2rml broke. Assert the publisher keeps referencing the shared
    constants rather than re-hardcoding a literal filename.

    The SHACL runtime artifacts are published by ``rules_store.publish``
    (the single, store-driven publisher), NOT by the proposal ACCEPT path — the
    accept-time writer was removed. So the SHACL half of this contract now binds
    against ``rules_store.py``. (The R2RML half above binds ``versions.storage``,
    whose deploy step writes ``latest/mappings.r2rml`` for VKG.)
    """
    src = _RULES_STORE.read_text(encoding="utf-8")
    for name in ("ONTOLOGY_ARTIFACT_SHACL", "ONTOLOGY_ARTIFACT_SHACL_RULES"):
        assert f"({name}," in src, f"{name} is no longer what rules_store.py publishes under"
    for literal in ("constraints_shacl.ttl", "rules_shacl.ttl"):
        assert f'"{literal}"' not in src and f"/{literal}" not in src, (
            f"rules_store.py hardcodes {literal!r}; a literal can silently drift from the serve-side reader"
        )
    # and the constants still carry the expected values the reader resolves
    assert ONTOLOGY_ARTIFACT_SHACL == "constraints_shacl.ttl"
    assert ONTOLOGY_ARTIFACT_SHACL_RULES == "rules_shacl.ttl"
