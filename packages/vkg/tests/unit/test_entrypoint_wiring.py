# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Static wiring assertions for entrypoint.sh (and the Dockerfile).

Fast checks that the entrypoint is wired the way the finding
requires, independent of the behavioural flow test:

* step 3 — artifacts are fetched by EXACT KEY, not by copying the whole prefix
  and picking a mapping by extension;
* step 4 — the mapping is screened by check-mapping.py before Ontop starts;
* step 5 — Ontop's H2 connection names the read-only user, never ``sa``, and
  pins ``ontop.allowRetrievingBlackBoxViewMetadataFromDB=false``.
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PACKAGE = Path(__file__).resolve().parents[2]
_ENTRYPOINT = (_PACKAGE / "entrypoint.sh").read_text()
_DOCKERFILE = (_PACKAGE / "Dockerfile").read_text()

# The executable lines only (drop comment lines), so a forbidden token in an
# explanatory comment does not trip an assertion about what the script DOES.
_ENTRYPOINT_CODE = "\n".join(line for line in _ENTRYPOINT.splitlines() if not line.lstrip().startswith("#"))


class TestStep3ExactKeyFetch:
    def test_no_recursive_prefix_copy(self):
        assert "--recursive" not in _ENTRYPOINT_CODE

    def test_fetches_the_three_artifacts_by_exact_key(self):
        assert 'fetch_key "ontology.ttl"' in _ENTRYPOINT
        assert 'fetch_key "mappings.r2rml"' in _ENTRYPOINT
        assert 'fetch_key "schema.sql"' in _ENTRYPOINT

    def test_no_extension_glob_for_mappings(self):
        assert '-name "*.obda"' not in _ENTRYPOINT
        assert '-name "*.r2rml"' not in _ENTRYPOINT

    def test_obda_is_opt_in_and_off_by_default(self):
        assert 'ALLOW_OBDA="${VKG_ALLOW_OBDA:-false}"' in _ENTRYPOINT
        # .obda is only ever fetched inside the explicit opt-in branch.
        assert 'fetch_key "mappings.obda"' in _ENTRYPOINT


class TestStep4MappingCheck:
    def test_check_mapping_runs_before_ontop(self):
        check_idx = _ENTRYPOINT.index("check-mapping.py")
        ontop_idx = _ENTRYPOINT.index("/opt/ontop/ontop endpoint")
        assert check_idx < ontop_idx

    def test_ontop_loads_the_checked_file(self):
        # The variable Ontop is started with is reassigned to the checked output.
        assert 'MAPPINGS_FILE="${CHECKED_MAPPINGS}"' in _ENTRYPOINT
        assert '--mapping="${MAPPINGS_FILE}"' in _ENTRYPOINT

    def test_dockerfile_ships_the_checker(self):
        assert "COPY --chown=ontop:ontop check-mapping.py /app/check-mapping.py" in _DOCKERFILE


class TestStep5NonAdminConnection:
    def test_ontop_properties_names_the_read_only_user_not_sa(self):
        # The generated ontop.properties block must use the read-only user.
        assert "jdbc.user=${ONTOP_DB_USER}" in _ENTRYPOINT
        assert "jdbc.user=sa" not in _ENTRYPOINT

    def test_blackbox_view_metadata_is_pinned_off(self):
        assert "ontop.allowRetrievingBlackBoxViewMetadataFromDB=false" in _ENTRYPOINT

    def test_ontop_url_has_no_db_close_delay(self):
        assert "DB_CLOSE_DELAY" not in _ENTRYPOINT_CODE

    def test_h2_is_initialised_every_start_via_load_schema(self):
        # load-schema.sh is invoked unconditionally (not only when schema.sql
        # exists), so sa creates the DB file and Ontop never does.
        assert "/app/load-schema.sh" in _ENTRYPOINT
        assert "org.h2.tools.RunScript" not in _ENTRYPOINT
