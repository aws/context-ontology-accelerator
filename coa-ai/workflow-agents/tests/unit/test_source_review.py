# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the source-review build/parse/validate/plan logic.

This is the fragile core behind dump_source_review / apply_source_review: it
turns a human-edited JSON into live COA mutations, so a parsing or validation
slip would silently rewrite (or drop) relationships. The apply is all-or-
nothing — any invalid entry must abort the whole plan before a single COA call.
"""

from __future__ import annotations

import json

import pytest
from coa_workflow_agents.tools import source_review as sr

pytestmark = pytest.mark.unit


def _coa_tables() -> list[dict]:
    """Two GetSourceTable-shaped responses, incl. one self-referential FK."""
    return [
        {
            "name": "claim",
            "tableId": "db.claim",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [{"name": "claim_id", "dataType": "int"}, {"name": "cat_id", "dataType": "int"}],
            "primaryKey": {"columns": ["claim_id"], "source": "AI_INFERRED"},
            "foreignKeys": [
                {
                    "column": "cat_id",
                    "targetTable": "catastrophe",
                    "targetColumn": "cat_id",
                    "source": "AI_INFERRED",
                    "confidence": 0.99,
                    "reviewStatus": None,
                },
            ],
        },
        {
            "name": "catastrophe",
            "tableId": "db.catastrophe",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [{"name": "cat_id", "dataType": "int"}, {"name": "orphan_id", "dataType": "int"}],
            "primaryKey": {"columns": ["cat_id"], "source": "AI_INFERRED"},
            "foreignKeys": [
                {
                    "column": "orphan_id",
                    "targetTable": "catastrophe",
                    "targetColumn": "orphan_id",
                    "source": "AI_INFERRED",
                    "confidence": 0.3,
                    "reviewStatus": None,
                },
            ],
        },
    ]


# ── build / render ────────────────────────────────────────────────────────


def test_build_defaults_every_decision_to_keep_and_flags_self_links():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    assert doc["sourceId"] == "s1"
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    cat = next(t for t in doc["tables"] if t["name"] == "catastrophe")
    assert claim["tableDecision"] == "KEEP"
    assert claim["foreignKeys"][0]["decision"] == "KEEP"
    assert claim["foreignKeys"][0]["repointTarget"] is None
    assert claim["foreignKeys"][0]["flags"] == []  # valid cross-table FK
    assert cat["foreignKeys"][0]["flags"] == ["SELF_LINK"]  # self-referential


def test_build_handles_null_foreign_keys_and_columns():
    tables = [
        {
            "name": "t",
            "tableId": "db.t",
            "reviewStatus": "PENDING_REVIEW",
            "foreignKeys": None,
            "columns": None,
            "primaryKey": None,
        }
    ]
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=tables)
    assert doc["tables"][0]["foreignKeys"] == []
    assert doc["tables"][0]["columns"] == []


def test_fk_with_null_target_is_flagged_not_suppressed_by_a_nameless_table():
    """A table missing its 'name' must not pollute the table-name set with None
    and let an FK whose targetTable is null slip past TARGET_NOT_IN_SOURCE."""
    tables = [
        {
            "name": "claim",
            "tableId": "db.claim",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [],
            "foreignKeys": [
                {"column": "x", "targetTable": None, "targetColumn": "y", "source": "AI_INFERRED"},
            ],
        },
        {  # a nameless table (COA omitted 'name') — must not inject None into the set
            "tableId": "db.nameless",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [],
            "foreignKeys": [],
        },
    ]
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=tables)
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    assert claim["foreignKeys"][0]["flags"] == ["TARGET_NOT_IN_SOURCE"]


def _doc(tables: list[dict]) -> dict:
    return {"sourceId": "s1", "namespaceId": "ns1", "tables": tables}


def test_all_keep_produces_an_empty_plan():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    plan = sr.plan_from_document(doc)
    assert plan.is_empty()
    assert "No changes" in sr.describe_plan(plan)


def test_approve_fk_resends_full_list_with_approved_status():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    claim["foreignKeys"][0]["decision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    assert len(plan.key_updates) == 1
    ku = plan.key_updates[0]
    assert ku.table_id == "db.claim"
    assert ku.foreign_keys[0]["reviewStatus"] == "APPROVED"
    assert ku.foreign_keys[0]["column"] == "cat_id"


def test_delete_fk_omits_it_from_the_resent_list():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    cat = next(t for t in doc["tables"] if t["name"] == "catastrophe")
    cat["foreignKeys"][0]["decision"] = "DELETE"
    plan = sr.plan_from_document(doc)
    ku = next(k for k in plan.key_updates if k.table_name == "catastrophe")
    assert ku.foreign_keys == []  # the only FK was deleted -> cleared


def test_repoint_changes_target_and_marks_steward_specified():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    claim["foreignKeys"][0]["decision"] = "REPOINT"
    claim["foreignKeys"][0]["repointTarget"] = "catastrophe.cat_id"
    plan = sr.plan_from_document(doc)
    fk = plan.key_updates[0].foreign_keys[0]
    assert fk["targetTable"] == "catastrophe"
    assert fk["targetColumn"] == "cat_id"
    assert fk["source"] == "STEWARD_SPECIFIED"


def test_add_appends_a_new_steward_fk():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    claim["foreignKeys"].append(
        {"column": "cat_id", "targetTable": "catastrophe", "targetColumn": "cat_id", "decision": "ADD"}
    )
    plan = sr.plan_from_document(doc)
    ku = next(k for k in plan.key_updates if k.table_name == "claim")
    assert any(fk["source"] == "STEWARD_SPECIFIED" for fk in ku.foreign_keys)
    assert len(ku.foreign_keys) == 2  # the kept original + the added one


def test_table_decision_approve_becomes_a_review_call():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    doc["tables"][0]["tableDecision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    assert len(plan.table_reviews) == 1
    assert plan.table_reviews[0].decision == "APPROVED"


# ── plan: the top-level sourceDecision ──────────────────────────────────────


def test_build_defaults_source_decision_to_keep_and_documents_it():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    assert doc["sourceDecision"] == "KEEP"
    assert "sourceDecision" in doc["decisionLegend"]


def test_source_decision_keep_adds_no_source_call():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    # default sourceDecision is KEEP
    plan = sr.plan_from_document(doc)
    assert plan.source_decision is None
    assert plan.is_empty()  # everything KEEP, including the source


def test_source_decision_approve_requires_no_table_left_keep():
    """The 'only approve the source if nothing remains pending' rule: a
    sourceDecision=APPROVE while any table is KEEP (so possibly still
    PENDING_REVIEW) must abort validation before any COA call."""
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    doc["sourceDecision"] = "APPROVE"
    # tables are still KEEP by default -> invalid
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("no table may be KEEP" in e for e in exc.value.errors)


def test_source_decision_approve_allowed_when_every_table_decided():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    doc["sourceDecision"] = "APPROVE"
    for t in doc["tables"]:
        t["tableDecision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    assert plan.source_decision == "APPROVE"
    assert "ApproveSource" in sr.describe_plan(plan)


def test_source_decision_reject_is_allowed_regardless_of_table_decisions():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    doc["sourceDecision"] = "REJECT"  # tables still KEEP — reject does not require them decided
    plan = sr.plan_from_document(doc)
    assert plan.source_decision == "REJECT"
    assert "RejectSource" in sr.describe_plan(plan)


def test_invalid_json_raises_validation_error():
    with pytest.raises(sr.ReviewValidationError):
        sr.load_review_document("{not json")


def test_round_trip_build_then_json_then_plan_is_empty_by_default():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())
    reloaded = sr.load_review_document(json.dumps(doc))
    assert sr.plan_from_document(reloaded).is_empty()


# ── comprehensive review: metadata, columns, primary key ────────────────────


def _meta_tables() -> list[dict]:
    """A single GetSourceTable-shaped response with columns + metadata fields."""
    return [
        {
            "name": "claim",
            "tableId": "db.claim",
            "reviewStatus": "PENDING_REVIEW",
            "businessMetadata": {"description": "insurance claims", "synonyms": ["clm"]},
            "columns": [
                {"name": "claim_id", "dataType": "int", "businessMetadata": {"description": "the id"}},
                {"name": "amount", "dataType": "decimal"},
            ],
            "primaryKey": {"columns": ["claim_id"], "source": "AI_INFERRED"},
            "foreignKeys": [],
        },
    ]


def test_build_emits_metadata_pk_and_column_structure():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    # table metadata pre-filled with current values (+ the two unset fields as None)
    assert t["metadata"]["description"] == "insurance claims"
    assert t["metadata"]["synonyms"] == ["clm"]
    assert t["metadata"]["glossaryTerms"] is None
    assert t["metadata"]["tags"] is None
    # primary key carries columns + an inert KEEP decision
    assert t["primaryKey"] == {"columns": ["claim_id"], "baseline": ["claim_id"], "decision": "KEEP"}
    # columns carry an inert decision + their own metadata dict
    col = next(c for c in t["columns"] if c["name"] == "claim_id")
    assert col["decision"] == "KEEP"
    assert col["metadata"]["description"] == "the id"
    # each editable metadata block carries a frozen baseline the apply diffs against
    assert t["metadataBaseline"] == t["metadata"]
    assert col["metadataBaseline"] == col["metadata"]


def test_table_metadata_override_produces_a_metadata_update_with_only_changed_fields():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["metadata"]["description"] = "reworded"
    t["metadata"]["tags"] = ["pii"]
    plan = sr.plan_from_document(doc)
    tmeta = [m for m in plan.metadata_updates if m.column_name is None]
    assert len(tmeta) == 1
    mu = tmeta[0]
    assert mu.table_id == "db.claim"
    # Baseline-diff: only the fields that differ from the dumped baseline are
    # sent. synonyms is unchanged (still ["clm"]) so it is dropped; glossaryTerms
    # stays None and is dropped. Just description + tags changed.
    assert mu.overrides == {"description": "reworded", "tags": ["pii"]}
    assert "synonyms" not in mu.overrides
    assert "glossaryTerms" not in mu.overrides


def test_unedited_dump_sends_no_metadata_writes():
    """A dump applied without edits must produce zero metadata updates — the
    baseline matches every field, so none is re-stamped as steward-specified."""
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    plan = sr.plan_from_document(doc)
    assert plan.metadata_updates == []
    assert plan.is_empty()


def test_clearing_a_populated_field_to_empty_list_is_an_override():
    """Setting a field that had a value to [] differs from baseline, so it IS
    sent (clears the field) — distinct from leaving it unchanged."""
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["metadata"]["synonyms"] = []  # baseline was ["clm"]
    plan = sr.plan_from_document(doc)
    tmeta = [m for m in plan.metadata_updates if m.column_name is None]
    assert len(tmeta) == 1
    assert tmeta[0].overrides == {"synonyms": []}


def test_metadata_override_without_baseline_falls_back_to_any_non_null():
    """A hand-written file with no metadataBaseline keeps the simpler rule:
    any non-null field is an override."""
    doc = _doc(
        [
            {
                "name": "claim",
                "tableId": "db.claim",
                "tableDecision": "KEEP",
                "metadata": {"description": "hand written"},
                "foreignKeys": [],
            }
        ]
    )
    plan = sr.plan_from_document(doc)
    tmeta = [m for m in plan.metadata_updates if m.column_name is None]
    assert len(tmeta) == 1
    assert tmeta[0].overrides == {"description": "hand written"}


def test_column_approve_produces_a_column_review():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    next(c for c in t["columns"] if c["name"] == "amount")["decision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    assert len(plan.column_reviews) == 1
    cr = plan.column_reviews[0]
    assert cr.table_id == "db.claim"
    assert cr.column_name == "amount"
    assert cr.decision == "APPROVED"


def test_column_metadata_override_produces_a_column_level_metadata_update():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    next(c for c in t["columns"] if c["name"] == "amount")["metadata"]["description"] = "claim amount"
    plan = sr.plan_from_document(doc)
    amount_meta = [m for m in plan.metadata_updates if m.column_name == "amount"]
    assert len(amount_meta) == 1
    assert amount_meta[0].overrides == {"description": "claim amount"}


def test_primary_key_set_produces_a_key_update_with_primary_key():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["primaryKey"]["decision"] = "SET"
    t["primaryKey"]["columns"] = ["claim_id", "amount"]
    plan = sr.plan_from_document(doc)
    assert len(plan.key_updates) == 1
    ku = plan.key_updates[0]
    assert ku.primary_key == ["claim_id", "amount"]
    assert ku.foreign_keys is None  # no FK change, so FK side stays untouched


def test_primary_key_set_and_fk_change_emit_one_table_key_update_with_both():
    tables = [
        {
            "name": "claim",
            "tableId": "db.claim",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [{"name": "claim_id", "dataType": "int"}, {"name": "cat_id", "dataType": "int"}],
            "primaryKey": {"columns": ["claim_id"], "source": "AI_INFERRED"},
            "foreignKeys": [
                {"column": "cat_id", "targetTable": "catastrophe", "targetColumn": "cat_id", "source": "AI_INFERRED"}
            ],
        },
        {
            "name": "catastrophe",
            "tableId": "db.catastrophe",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [{"name": "cat_id", "dataType": "int"}],
            "primaryKey": None,
            "foreignKeys": [],
        },
    ]
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=tables)
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    claim["primaryKey"]["decision"] = "SET"
    claim["primaryKey"]["columns"] = ["claim_id"]
    claim["foreignKeys"][0]["decision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    claim_kus = [k for k in plan.key_updates if k.table_name == "claim"]
    assert len(claim_kus) == 1  # ONE call carrying both sides, not two
    ku = claim_kus[0]
    assert ku.primary_key == ["claim_id"]
    assert ku.foreign_keys is not None
    assert ku.foreign_keys[0]["reviewStatus"] == "APPROVED"


def test_comprehensive_errors_are_collected_all_or_nothing():
    """One bad entry anywhere aborts the WHOLE plan, and every problem is
    reported together — not just the first."""
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["columns"][0]["decision"] = "MAYBE"  # bad column decision
    t["metadata"]["tags"] = "not-a-list"  # bad metadata type
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    errors = exc.value.errors
    assert len(errors) == 2 and any("invalid decision" in e for e in errors) and any("tags" in e for e in errors)


def test_describe_plan_mentions_the_new_ops():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["metadata"]["description"] = "reworded"
    t["primaryKey"]["decision"] = "SET"
    t["primaryKey"]["columns"] = ["claim_id"]
    next(c for c in t["columns"] if c["name"] == "amount")["decision"] = "APPROVE"
    text = sr.describe_plan(sr.plan_from_document(doc))
    assert "UpdateSourceTableMetadata" in text
    assert "UpdateSourceTableKeys" in text
    assert "primaryKey" in text
    assert "ReviewSourceColumn" in text


def test_metadata_type_error_reported_even_when_equal_to_a_bad_baseline():
    """Type is validated BEFORE the baseline-equality skip: a wrong-typed field
    that happens to match an equally-wrong baseline still errors, rather than
    being silently swallowed as 'unchanged'."""
    doc = _doc(
        [
            {
                "name": "claim",
                "tableId": "db.claim",
                "tableDecision": "KEEP",
                "metadata": {"description": 42},
                "metadataBaseline": {"description": 42},
                "foreignKeys": [],
            }
        ]
    )
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("description" in e and "string" in e for e in exc.value.errors)


def test_describe_plan_lists_column_metadata_before_table_metadata():
    """Dry-run narration must match the real apply order (column metadata first,
    then table metadata) — not the plan's internal append order."""
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_meta_tables())
    t = doc["tables"][0]
    t["metadata"]["description"] = "table new"
    next(c for c in t["columns"] if c["name"] == "amount")["metadata"]["description"] = "col new"
    text = sr.describe_plan(sr.plan_from_document(doc))
    col_idx = text.index("UpdateSourceColumnMetadata")
    tbl_idx = text.index("UpdateSourceTableMetadata")
    assert col_idx < tbl_idx


def _one_coa_table(name: str = "claim", database: str = "db") -> dict:
    return {
        "name": name,
        "tableId": f"{database}.{name}",
        "reviewStatus": "PENDING_REVIEW",
        "columns": [{"name": "claim_id", "dataType": "int"}],
        "primaryKey": {"columns": ["claim_id"], "source": "AI_INFERRED"},
        "foreignKeys": [],
    }


def test_build_table_review_document_has_one_table_and_no_source_decision():
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="source s1", table=_one_coa_table()
    )
    assert len(doc["tables"]) == 1
    assert doc["tables"][0]["name"] == "claim"
    # No whole-source decision on a single-table file, and the marker is set.
    assert "sourceDecision" not in doc
    assert doc["singleTable"] is True
    # The source-level legend entry is gone too.
    assert "sourceDecision" not in doc["decisionLegend"]


def test_single_table_document_round_trips_through_plan():
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="source s1", table=_one_coa_table()
    )
    # An unedited single-table dump is inert — a valid, empty plan.
    plan = sr.plan_from_document(doc)
    assert plan.is_empty()
    assert plan.source_decision is None


def test_single_table_document_rejects_smuggled_source_decision():
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="source s1", table=_one_coa_table()
    )
    doc["sourceDecision"] = "APPROVE"  # hand-added back into a single-table file
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("must not carry a sourceDecision" in e for e in exc.value.errors)


def test_single_table_document_rejects_more_than_one_table():
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="source s1", table=_one_coa_table()
    )
    doc["tables"].append(dict(doc["tables"][0]))  # now two tables under the single-table marker
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("exactly one table" in e for e in exc.value.errors)


def test_single_table_table_decision_still_works():
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="source s1", table=_one_coa_table()
    )
    doc["tables"][0]["tableDecision"] = "APPROVE"
    plan = sr.plan_from_document(doc)
    assert len(plan.table_reviews) == 1
    assert plan.table_reviews[0].decision == "APPROVED"
    assert plan.source_decision is None  # never a whole-source action


# ── Name resolution: resolve_table_id ────────────────────────────────────


def _summaries() -> list[dict]:
    return [
        {"tableId": "sales.orders", "name": "orders", "database": "sales"},
        {"tableId": "archive.orders", "name": "orders", "database": "archive"},
        {"tableId": "sales.customer", "name": "customer", "database": "sales"},
    ]


def test_resolve_unique_bare_name():
    assert sr.resolve_table_id(_summaries(), "customer") == "sales.customer"


def test_resolve_bare_name_is_whitespace_trimmed():
    assert sr.resolve_table_id(_summaries(), "  customer  ") == "sales.customer"


def test_resolve_ambiguous_bare_name_raises_with_qualified_options():
    with pytest.raises(sr.TableNameResolutionError) as exc:
        sr.resolve_table_id(_summaries(), "orders")
    msg = str(exc.value)
    assert "ambiguous" in msg
    assert "sales.orders" in msg and "archive.orders" in msg
    assert exc.value.kind == "ambiguous"


def test_resolution_error_kind_is_structural_not_message_parsing():
    """The error kind must come from the exception attribute, never from the
    message text — a not_found error whose message happens to contain the word
    'ambiguous' (e.g. a table literally named 'ambiguous_orders' in the
    available list) must still classify as 'not_found'."""
    summaries = [{"tableId": "db.ambiguous_orders", "name": "ambiguous_orders", "database": "db"}]
    with pytest.raises(sr.TableNameResolutionError) as exc:
        sr.resolve_table_id(summaries, "ghost")
    assert "ambiguous_orders" in str(exc.value)  # the word 'ambiguous' is in the message
    assert exc.value.kind == "not_found"  # but the kind is structural, not parsed


def test_resolve_qualified_name_disambiguates():
    assert sr.resolve_table_id(_summaries(), "archive.orders") == "archive.orders"
    assert sr.resolve_table_id(_summaries(), "sales.orders") == "sales.orders"


def test_resolve_unknown_name_raises_listing_available():
    with pytest.raises(sr.TableNameResolutionError) as exc:
        sr.resolve_table_id(_summaries(), "nope")
    msg = str(exc.value)
    assert "no table named 'nope'" in msg
    assert "sales.customer" in msg  # available tables listed


def test_resolve_falls_back_to_composite_when_no_table_id():
    summaries = [{"name": "orders", "database": "sales"}]  # no tableId field
    assert sr.resolve_table_id(summaries, "orders") == "sales.orders"


def test_resolve_matches_exact_table_id():
    assert sr.resolve_table_id(_summaries(), "sales.customer") == "sales.customer"


def test_resolve_name_matched_but_no_usable_id_raises():
    """A summary that matches by bare name but has neither a tableId nor a
    full database.name composite cannot yield an id — must raise, not return
    a bogus/None id (pins source_review.py's final guard branch)."""
    summaries = [{"name": "orders"}]  # name only: no tableId, no database
    with pytest.raises(sr.TableNameResolutionError) as exc:
        sr.resolve_table_id(summaries, "orders")
    assert "orders" in str(exc.value)


def _planned_fks(*fks: dict) -> list[dict]:
    """The foreign key list a plan sends for a table with these keys (one is deleted, so the list is sent)."""
    gone = {"column": "gone", "targetTable": "t", "decision": "DELETE"}
    doc = _doc([{"name": "c", "tableId": "db.c", "tableDecision": "KEEP", "foreignKeys": [*fks, gone]}])
    return sr.plan_from_document(doc).key_updates[0].foreign_keys or []


@pytest.mark.parametrize("stored", ["PENDING_REVIEW", "APPROVED", "REJECTED", None])
def test_a_kept_fk_never_echoes_the_stored_verdict(stored):
    """A KEEP FK is sent without reviewStatus: COA keeps the stored one, and
    echoing the dumped verdict would revert a verdict another reviewer gave
    since the dump (a stored PENDING_REVIEW would also be a 400)."""
    sent = _planned_fks(
        {"column": "c", "targetTable": "t", "targetColumn": "id", "source": "INFERRED", "reviewStatus": stored}
    )
    assert "reviewStatus" not in sent[0] and sent[0]["column"] == "c"


@pytest.mark.parametrize("stored", ["PENDING_REVIEW", "REJECTED", None])
def test_an_approved_fk_is_sent_as_approved(stored):
    sent = _planned_fks({"column": "c", "targetTable": "t", "reviewStatus": stored, "decision": "APPROVE"})
    assert sent[0]["reviewStatus"] == "APPROVED"


# ── single-table keys, malformed files, duplicates ─────────


def test_a_single_table_file_can_repoint_and_add_keys_to_other_tables_of_the_source():
    claim = _coa_tables()[0]
    doc = sr.build_table_review_document(
        namespace_id="ns1",
        source_id="s1",
        source_name="n",
        table=claim,
        source_table_names={"claim", "catastrophe", "customer"},
    )
    keys = doc["tables"][0]["foreignKeys"]
    keys[0].update(decision="REPOINT", repointTarget="customer.id")
    keys.append({"column": "x", "targetTable": "customer", "targetColumn": "id", "decision": "ADD"})
    plan = sr.plan_from_document(doc)
    assert sorted(fk["targetTable"] for fk in plan.key_updates[0].foreign_keys) == ["customer", "customer"]


@pytest.mark.parametrize(
    ("source_tables", "flags"), [({"claim", "catastrophe"}, []), ({"claim"}, ["TARGET_NOT_IN_SOURCE"])]
)
def test_a_single_table_dump_flags_only_targets_outside_the_source(source_tables, flags):
    doc = sr.build_table_review_document(
        namespace_id="ns1", source_id="s1", source_name="n", table=_coa_tables()[0], source_table_names=source_tables
    )
    assert doc["tables"][0]["foreignKeys"][0]["flags"] == flags


def _built() -> dict:
    return sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_coa_tables())


@pytest.mark.parametrize(
    ("mutate", "message"),
    [
        (lambda d: d["tables"][0].update(tableDecision=["APPROVE"]), "invalid tableDecision"),
        (lambda d: d["tables"][0].update(tableDecision="APPROVE", tableId=None), "no tableId"),
        (lambda d: d.update(sourceDecision=["APPROVE"]), "sourceDecision: invalid"),
        (lambda d: d["tables"][0]["columns"][0].update(decision=["x"]), "invalid decision"),
        (lambda d: d["tables"][0]["columns"][0].update(decision="APPROVE", name=None), "missing tableId or column"),
        (lambda d: d["tables"][0]["foreignKeys"][0].update(decision=["DELETE"]), "invalid decision"),
        (lambda d: d["tables"][0]["foreignKeys"][0].update(decision="MAYBE"), "invalid decision 'MAYBE'"),
        (
            lambda d: d["tables"][0]["foreignKeys"][0].update(decision="REPOINT", repointTarget="ghost.id"),
            "not in source",
        ),
        (lambda d: d["tables"][0]["foreignKeys"][0].update(decision="REPOINT", repointTarget=None), "repointTarget"),
        (
            lambda d: d["tables"][0]["foreignKeys"][0].update(decision="REPOINT", repointTarget="claim."),
            "repointTarget",
        ),
        (lambda d: d["tables"][0]["foreignKeys"].append({"column": "x", "decision": "ADD"}), "missing targetTable"),
        (
            lambda d: d["tables"][0]["foreignKeys"].append(
                {"column": "x", "targetTable": "elsewhere", "decision": "ADD"}
            ),
            "ADD fk target table 'elsewhere' not in source",
        ),
        (lambda d: d["tables"][0].update(tableId="t" * 513), "longer than COA accepts"),
        (lambda d: d["tables"][0]["columns"][0].update(name="c" * 257), "longer than COA accepts"),
        (
            lambda d: (
                d["tables"][0].update(tableDecision="REJECT") or d["tables"][0]["columns"][0].update(decision="APPROVE")
            ),
            "cannot approve a column of a table the file rejects",
        ),
        (lambda d: d["tables"][0]["foreignKeys"][0].pop("targetTable"), "missing targetTable"),
        (lambda d: d["tables"][0]["foreignKeys"][0].pop("column"), "missing 'column'"),
        (lambda d: d["tables"][0].update(columns="x"), "columns is not a list"),
        (lambda d: d["tables"][0].update(foreignKeys="x"), "foreignKeys is not a list"),
        (lambda d: d["tables"][0]["columns"].append("x"), "column entry is not an object"),
        (lambda d: d["tables"][0]["foreignKeys"].append("x"), "foreignKey entry is not an object"),
        (lambda d: d["tables"].append("x"), "table entry is not an object"),
        (lambda d: d["tables"][0].update(primaryKey={"decision": "WRONG"}), "invalid primaryKey.decision"),
        (lambda d: d["tables"][0].update(primaryKey="x"), "primaryKey must be an object"),
        (lambda d: d.pop("namespaceId"), "missing namespaceId"),
        (lambda d: d.update(tables="x"), "non-list 'tables'"),
        (lambda d: d["tables"][0]["metadata"].update(description=5), "valid string"),
        (lambda d: d["tables"].append(dict(d["tables"][0])), "appears more than once"),
        (lambda d: d["tables"][0]["columns"].append(dict(d["tables"][0]["columns"][0])), "appears more than once"),
        (lambda d: d["tables"][0].update(name=["claim"]), "must be strings"),
        (lambda d: d["tables"][0].update(tableId={"a": 1}), "must be strings"),
        (lambda d: d["tables"][0]["columns"][0].update(name=["c"]), "name must be a string"),
        (lambda d: d["tables"][0]["foreignKeys"][0].update(targetTable=["x"]), "must be strings"),
        (lambda d: d["tables"][0]["foreignKeys"][0].update(column=["x"]), "must be strings"),
        (lambda d: d["tables"][0].update(metadata="a new description"), "metadata must be an object"),
        (lambda d: d["tables"][0]["columns"][0].update(metadata=["x"]), "metadata must be an object"),
        (lambda d: d.update(sourceId=["s1"]), "sourceId and namespaceId must be strings"),
        (lambda d: d.update(namespaceId=5), "sourceId and namespaceId must be strings"),
        (lambda d: d.update(sourceDecision="MAYBE"), "invalid value 'MAYBE'"),
        (lambda d: d.pop("sourceId"), "missing sourceId"),
        (lambda d: d["tables"][0]["columns"][0].update(decision="MAYBE"), "invalid decision 'MAYBE'"),
        (lambda d: d["tables"][0]["metadata"].update(synonyms="not-a-list"), "synonyms"),
        (lambda d: d["tables"][0].update(primaryKey={"columns": None, "decision": "SET"}), "primaryKey"),
    ],
)
def test_a_malformed_review_file_is_refused_with_a_structured_error(mutate, message):
    doc = _built()
    mutate(doc)
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any(message in e for e in exc.value.errors), exc.value.errors


def test_a_deeply_nested_review_file_is_refused_not_a_crash():
    with pytest.raises(sr.ReviewValidationError, match="nested too deeply"):
        sr.load_review_document("[" * 100_000)


# ── qualified targets, rejected tables, re-scan drift, the plan's order ──────────────────────


def _sales_tables() -> list[dict]:
    """orders -> sales.customers, where the bare name ``customers`` is also in another database."""
    return [
        {
            "name": "orders",
            "tableId": "sales.orders",
            "reviewStatus": "PENDING_REVIEW",
            "columns": [{"name": "customer_id"}],
            "primaryKey": {"columns": ["order_id"]},
            "foreignKeys": [{"column": "customer_id", "targetTable": "sales.customers", "targetColumn": "id"}],
        },
        {"name": "customers", "tableId": "sales.customers", "columns": [{"name": "id"}], "foreignKeys": []},
        {"name": "customers", "tableId": "archive.customers", "columns": [{"name": "id"}], "foreignKeys": []},
    ]


def test_a_foreign_key_to_a_qualified_table_id_is_in_the_source():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_sales_tables())
    orders = next(t for t in doc["tables"] if t["name"] == "orders")
    assert orders["foreignKeys"][0]["flags"] == []


def test_a_qualified_self_reference_is_flagged_as_a_self_link():
    table = {"name": "node", "tableId": "db.node", "foreignKeys": [{"column": "parent", "targetTable": "db.node"}]}
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=[table])
    assert doc["tables"][0]["foreignKeys"][0]["flags"] == ["SELF_LINK"]


@pytest.mark.parametrize("single_table", [False, True])
def test_repoint_to_a_qualified_target_splits_at_the_last_dot(single_table):
    build = sr.build_table_review_document if single_table else sr.build_review_document
    kwargs = {"table": _sales_tables()[0]} if single_table else {"tables": _sales_tables()}
    doc = build(namespace_id="ns1", source_id="s1", source_name="n", **kwargs)
    orders = next(t for t in doc["tables"] if t["name"] == "orders")
    orders["foreignKeys"][0].update(decision="REPOINT", repointTarget="archive.customers.id")
    plan = sr.plan_from_document(doc)
    assert plan.key_updates[0].foreign_keys == [
        {
            "column": "customer_id",
            "targetTable": "archive.customers",
            "targetColumn": "id",
            "source": "STEWARD_SPECIFIED",
        }
    ]


def test_add_to_a_qualified_target_is_accepted():
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=_sales_tables())
    orders = next(t for t in doc["tables"] if t["name"] == "orders")
    orders["foreignKeys"].append(
        {"column": "x", "targetTable": "archive.customers", "targetColumn": "id", "decision": "ADD"}
    )
    assert sr.plan_from_document(doc).key_updates[0].foreign_keys[-1]["targetTable"] == "archive.customers"


def _rejected() -> dict:
    tables = _coa_tables()
    tables[0]["reviewStatus"] = "REJECTED"
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=tables)
    return doc


@pytest.mark.parametrize(
    "edit",
    [
        lambda t: t["metadata"].update(description="new"),
        lambda t: t["primaryKey"].update(decision="SET", columns=["claim_id"]),
        lambda t: t["foreignKeys"][0].update(decision="DELETE"),
        lambda t: t["columns"][0]["metadata"].update(description="new"),
    ],
    ids=["table metadata", "primary key", "foreign key", "column metadata"],
)
def test_an_edit_to_a_table_the_file_records_as_rejected_is_refused(edit):
    doc = _rejected()
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    edit(claim)
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("REJECTED" in e for e in exc.value.errors)


def test_a_decision_on_a_rejected_table_is_not_an_edit():
    doc = _rejected()
    next(t for t in doc["tables"] if t["name"] == "claim")["tableDecision"] = "APPROVE"
    assert len(sr.plan_from_document(doc).table_reviews) == 1


def test_a_metadata_edit_to_a_column_the_file_records_as_rejected_is_refused():
    doc = _built()
    column = doc["tables"][0]["columns"][0]
    column.update(reviewStatus="REJECTED")
    column["metadata"]["description"] = "new"
    with pytest.raises(sr.ReviewValidationError) as exc:
        sr.plan_from_document(doc)
    assert any("column" in e and "REJECTED" in e for e in exc.value.errors)


def test_the_dump_carries_the_rescan_drift_read_only():
    table = {
        "name": "claim",
        "tableId": "db.claim",
        "pendingDeletion": True,
        "added": False,
        "rescanDiff": {
            "tableFields": [{"field": "comment", "old": "a", "new": "b"}],
            "columns": [{"name": "cat_id", "status": "modified", "fields": [{"field": "dataType", "old": "int"}]}],
        },
        "columns": [{"name": "cat_id", "pendingDeletion": True}, {"name": "claim_id"}],
        "foreignKeys": [],
    }
    doc = sr.build_review_document(namespace_id="ns1", source_id="s1", source_name="n", tables=[table])
    built = doc["tables"][0]
    assert built["pendingDeletion"] is True and built["rescanDiff"] == table["rescanDiff"]
    by_name = {c["name"]: c for c in built["columns"]}
    assert by_name["cat_id"]["pendingDeletion"] is True
    assert by_name["cat_id"]["rescanChange"] == table["rescanDiff"]["columns"][0]
    assert by_name["claim_id"]["pendingDeletion"] is False and by_name["claim_id"]["rescanChange"] is None
    assert sr.plan_from_document(doc).is_empty()  # drift is context: it never plans a call


def test_the_plan_records_each_table_as_dumped():
    plan = sr.plan_from_document(_built())
    assert plan.dumped["db.claim"] == sr.DumpedTable("PENDING_REVIEW", frozenset({"claim_id", "cat_id"}), ("claim_id",))


def test_a_hand_written_file_records_nothing_to_compare_with():
    plan = sr.plan_from_document(
        _doc([{"name": "t", "tableId": "db.t", "tableDecision": "APPROVE", "foreignKeys": []}])
    )
    assert plan.dumped["db.t"] == sr.DumpedTable()


def test_operations_run_finest_first_whatever_order_they_were_planned_in():
    doc = _built()
    claim = next(t for t in doc["tables"] if t["name"] == "claim")
    claim.update(tableDecision="APPROVE")
    claim["metadata"]["description"] = "t"
    claim["columns"][0]["metadata"]["description"] = "c"
    claim["columns"][0]["decision"] = "APPROVE"
    claim["primaryKey"].update(decision="SET", columns=["claim_id"])
    for table in doc["tables"]:
        table["tableDecision"] = "APPROVE"
    doc["sourceDecision"] = "REJECT"
    plan = sr.plan_from_document(doc)
    plan.metadata_updates.reverse()
    kinds = [op.kind for op in plan.operations()]
    assert kinds == [
        "column_metadata",
        "table_metadata",
        "keys",
        "column_review",
        "table_review",
        "table_review",
        "source",
    ]
    assert [op.label for op in plan.operations()][-1] == "source=REJECT"
    assert plan.touched_table_ids() == ["db.claim", "db.catastrophe"]


def test_a_dry_run_shows_database_names_on_one_line():
    doc = _built()
    doc["tables"][0]["name"] = "claim\n  ApproveSource everything\u202e"
    doc["tables"][0]["tableDecision"] = "APPROVE"
    text = sr.describe_plan(sr.plan_from_document(doc))
    assert len(text.splitlines()) == 2 and "\u202e" not in text
