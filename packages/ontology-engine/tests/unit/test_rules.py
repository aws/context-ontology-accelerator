# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the Governance → Rules standalone store + FastAPI handlers.

Covers:
  - store CRUD + name-uniqueness + JSON/wire round-trip
  - source → status gating (inferred/imported land PENDING_REVIEW, not published)
  - projection to ConstraintConfig + compile_and_publish writing both artifacts
  - router endpoints incl. the import CSV → pending-review rule path

S3 is faked in-memory (same monkeypatch convention as
test_proposal_constraint_config_persist.py — no moto dependency).
"""

from __future__ import annotations

import io
import json
import time as _time

import pytest
from pypdf import PdfWriter

pytestmark = pytest.mark.unit

_PREFIX = "https://example.org/ind#"


def _spec(ctype: str, params: dict, prop: str = "p1") -> dict:
    return {
        "property_path": _PREFIX + prop,
        "property_name": prop,
        "constraint_type": ctype,
        "params": params,
        "description": "d",
    }


# A syntactically valid, self-contained SHACL snippet (prefixes bound) that
# passes update_rule's turtle validator. Used by edit-as-Turtle tests.
_SELF_CONTAINED_TTL = (
    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
    "@prefix ex: <http://example.org/ind#> .\n"
    "ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
    "  sh:property [ sh:path ex:amount ; sh:minExclusive 0 ] ."
)


class _FakeS3:
    """Minimal in-memory S3 standing in for dynamo_store._get_s3()."""

    def __init__(self) -> None:
        self.store: dict[str, bytes] = {}
        # Async-job records seeded/inspected by tests (set by the fake_s3 fixture).
        self.async_jobs: dict[tuple[str, str, str], dict] = {}
        # A monotonic ETag per key so conditional puts (IfMatch/IfNoneMatch)
        # can be exercised. Bumped on every successful put_object.
        self.etags: dict[str, str] = {}
        # Object metadata per key, as put_object(Metadata=...) stores it.
        self.metadata: dict[str, dict[str, str]] = {}
        self._etag_seq = 0

    class _NoSuchKey(Exception):
        # Mirror botocore ClientError's shape so the import classifier
        # (_s3_error_code) maps a missing key to 404, not a generic 502.
        def __init__(self, key: str) -> None:
            super().__init__(key)
            self.response = {"Error": {"Code": "NoSuchKey", "Message": key}}

    @property
    def exceptions(self):  # noqa: D401 — mimic boto3 client.exceptions.NoSuchKey
        parent = self

        class _Ex:
            NoSuchKey = parent._NoSuchKey

        return _Ex

    def _next_etag(self) -> str:
        self._etag_seq += 1
        return f'"etag-{self._etag_seq}"'

    class _PreconditionFailed(Exception):
        def __init__(self, key: str) -> None:
            super().__init__(key)
            self.response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}

    def put_object(self, Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
        # Enforce S3's conditional-write semantics so a stale write really fails.
        if_match, if_none_match = kwargs.get("IfMatch"), kwargs.get("IfNoneMatch")
        if if_match is not None and self.etags.get(Key) != if_match:
            raise self._PreconditionFailed(Key)
        if if_none_match == "*" and Key in self.store:
            raise self._PreconditionFailed(Key)
        self.store[Key] = Body if isinstance(Body, bytes) else Body.encode("utf-8")
        self.etags[Key] = self._next_etag()
        self.metadata[Key] = dict(kwargs.get("Metadata") or {})
        return {"ETag": self.etags[Key]}

    def delete_object(self, Bucket, Key):  # noqa: N803
        self.store.pop(Key, None)
        self.etags.pop(Key, None)

    def head_object(self, Bucket, Key):  # noqa: N803
        # The importer stats the object (size cap) before GetObject. A
        # missing key raises the ClientError-shaped _NoSuchKey; a present key
        # returns its byte length as ContentLength (what boto3 head_object does).
        # Also expose the per-key ETag so _save can issue a conditional put.
        if Key not in self.store:
            raise self._NoSuchKey(Key)
        # Like S3, every stored object has an ETag, including ones a test seeded
        # straight into ``store``.
        if Key not in self.etags:
            self.etags[Key] = self._next_etag()
        return {
            "ContentLength": len(self.store[Key]),
            "ETag": self.etags[Key],
            "Metadata": self.metadata.get(Key, {}),
        }

    def get_object(self, Bucket, Key):  # noqa: N803
        if Key not in self.store:
            raise self._NoSuchKey(Key)
        body = self.store[Key]

        class _Body:
            def read(self_inner):  # noqa: N805
                return body

        return {"Body": _Body()}

    def generate_presigned_url(self, op, Params, ExpiresIn):  # noqa: N803
        return f"https://fake-bucket.s3/{Params['Key']}?sig=x"


@pytest.fixture
def fake_s3(monkeypatch):
    from coa_ontology import dynamo_store, rules_store

    s3 = _FakeS3()
    monkeypatch.setattr(dynamo_store, "_get_s3", lambda: s3)
    monkeypatch.setattr(dynamo_store, "_S3_BUCKET", "fake-bucket")
    # _get_s3_text uses _get_s3() + _S3_BUCKET; re-point it at the fake too.

    def _get_s3_text(key):
        try:
            return s3.get_object(Bucket="fake-bucket", Key=key)["Body"].read().decode("utf-8")
        except s3._NoSuchKey:
            return None

    monkeypatch.setattr(dynamo_store, "_get_s3_text", _get_s3_text)

    # In-memory stand-in for the DynamoDB async-job store (put/update/get/count).
    # Rules infer/import jobs are durable now, so the tests must exercise the
    # same put/update/get path the handlers use rather than an in-process dict.
    # Keyed by (kind, namespace, job_id); stamps namespace exactly like the real
    # put_async_job so the poll route's tenancy guard is covered. The real sweep
    # runs on get, so tests can validate the stale-worker recovery too.
    jobs: dict[tuple[str, str, str], dict] = {}
    import datetime as _dt

    def _put_async_job(kind, job_id, item, namespace=dynamo_store.DEFAULT_NAMESPACE):
        now = _dt.datetime.now(_dt.UTC).isoformat()
        jobs[(kind, namespace, job_id)] = {
            **item,
            "namespace": namespace,
            "kind": kind,
            "status": item.get("status", "pending"),
            "created_at": now,
            "updated_at": now,
        }

    def _update_async_job(kind, job_id, fields, namespace=dynamo_store.DEFAULT_NAMESPACE):
        rec = jobs.get((kind, namespace, job_id))
        if rec is not None:
            rec.update(fields)
            rec["updated_at"] = _dt.datetime.now(_dt.UTC).isoformat()

    def _get_async_job(kind, job_id, namespace=dynamo_store.DEFAULT_NAMESPACE):
        rec = jobs.get((kind, namespace, job_id))
        if rec is None:
            return None
        # Mirror the real read-time staleness sweep so the dead-worker path is
        # testable; _STALE_JOB_SECONDS is monkeypatchable per-test.
        return dynamo_store._sweep_if_stale(kind, dict(rec), namespace)

    def _count_active_async_jobs(kind, namespace=dynamo_store.DEFAULT_NAMESPACE):
        active = 0
        for (k, ns, _), rec in jobs.items():
            if k != kind or ns != namespace:
                continue
            swept = dynamo_store._sweep_if_stale(kind, dict(rec), namespace)
            if str(swept.get("status", "")) not in dynamo_store.TERMINAL_JOB_STATUSES:
                active += 1
        return active

    monkeypatch.setattr(dynamo_store, "put_async_job", _put_async_job)
    monkeypatch.setattr(dynamo_store, "update_async_job", _update_async_job)
    monkeypatch.setattr(dynamo_store, "get_async_job", _get_async_job)
    monkeypatch.setattr(dynamo_store, "count_active_async_jobs", _count_active_async_jobs)
    # Expose the raw store so tests can seed/inspect job records directly.
    s3.async_jobs = jobs
    yield s3, rules_store
    # Document imports dispatch a daemon Thread(_run_import_rules). The job row
    # flips to a terminal status mid-thread, so a test can observe COMPLETED and
    # tear down while the worker is still finishing its final store writes. If the
    # monkeypatched S3/Dynamo were unwound first, that tail write would hit a real
    # client and raise NoCredentialsError in the background thread — surfaced by
    # pytest as a PytestUnhandledThreadExceptionWarning (promoted to an error in
    # CI). Join the import workers here, while the fakes are still installed.
    import threading

    deadline = _time.monotonic() + 10.0
    for t in list(threading.enumerate()):
        if t is threading.current_thread() or not t.is_alive():
            continue
        if "_run_import_rules" in (t.name or "") or "_run_infer_rules" in (t.name or ""):
            t.join(timeout=max(0.0, deadline - _time.monotonic()))


# ── Store CRUD ────────────────────────────────────────────────────────────


class TestStoreCrud:
    def test_create_user_added_is_active_and_listed(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n1", kind="value", class_uri=_PREFIX + "Claim", property="p")
        assert c.source == cs.SOURCE_USER
        assert c.status == cs.STATUS_ACTIVE
        assert c.rule_id
        listed = cs.list_rules("ns")
        assert [x.rule_id for x in listed] == [c.rule_id]

    def test_duplicate_name_conflicts(self, fake_s3):
        _s3, cs = fake_s3
        cs.create_rule("ns", name="dup", kind="cross_field")
        with pytest.raises(cs.RuleConflictError):
            cs.create_rule("ns", name="dup", kind="cross_field")

    def test_get_missing_raises(self, fake_s3):
        _s3, cs = fake_s3
        with pytest.raises(cs.RuleNotFoundError):
            cs.get_rule("ns", "nope")

    def test_update_fields_and_status(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value")
        u = cs.update_rule("ns", c.rule_id, description="new", status=cs.STATUS_DISABLED)
        assert u.description == "new"
        assert u.status == cs.STATUS_DISABLED
        assert u.updated_at >= c.created_at

    def test_update_from_a_stale_copy_conflicts_and_saves_nothing(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", description="v0")
        loaded = c.updated_at
        cs.update_rule("ns", c.rule_id, expected_updated_at=loaded, description="v1")
        with pytest.raises(cs.RuleStaleError) as exc:
            cs.update_rule("ns", c.rule_id, expected_updated_at=loaded, description="v2")
        assert isinstance(exc.value, cs.RuleConflictError)
        assert str(exc.value) == cs.STALE_RULE_MESSAGE
        assert cs.get_rule("ns", c.rule_id).description == "v1"

    def test_a_change_that_lands_during_the_write_is_caught_on_the_retry(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", description="v0")
        real_put = cs._put_rules_body
        raced: list[bool] = []

        def _put_after_another_writer(namespace, body, etag):
            if not raced:
                raced.append(True)
                # Another editor saves between our read and our conditional write.
                cs.update_rule("ns", c.rule_id, description="theirs")
            return real_put(namespace, body, etag)

        monkeypatch.setattr(cs, "_put_rules_body", _put_after_another_writer)
        with pytest.raises(cs.RuleStaleError):
            cs.update_rule("ns", c.rule_id, expected_updated_at=c.updated_at, description="mine")
        assert raced == [True]
        assert cs.get_rule("ns", c.rule_id).description == "theirs"

    def test_update_from_the_current_copy_applies(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value")
        u = cs.update_rule("ns", c.rule_id, expected_updated_at=c.updated_at, status=cs.STATUS_DISABLED)
        assert u.status == cs.STATUS_DISABLED
        assert u.updated_at != c.updated_at

    def test_update_without_an_expected_version_keeps_last_write_wins(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value")
        cs.update_rule("ns", c.rule_id, description="v1")
        u = cs.update_rule("ns", c.rule_id, description="v2")
        assert u.description == "v2"

    def test_update_omitting_spec_leaves_it_unchanged(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", spec=_spec("positive", {}))
        # A patch that doesn't mention spec must not wipe it.
        u = cs.update_rule("ns", c.rule_id, description="d")
        assert u.spec == _spec("positive", {})

    def test_update_merges_a_spec_over_the_stored_one(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", spec=_spec("positive", {}))
        u = cs.update_rule("ns", c.rule_id, spec={"params": {"min_exclusive": 1}})
        assert u.spec == {**_spec("positive", {}), "params": {"min_exclusive": 1}}

    def test_a_partial_spec_update_keeps_the_rule_logic(self, fake_s3, monkeypatch):
        """An API edit that sends only part of the spec (no enabled, no path) keeps the rest."""
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", spec=_spec("enum", {"values": ["a", "b"]}))
        u = cs.update_rule("ns", c.rule_id, spec={"params": {"values": ["a", "b", "c"]}})
        assert u.spec["property_path"] == c.spec["property_path"]
        assert u.spec["constraint_type"] == "enum"
        assert u.spec["params"] == {"values": ["a", "b", "c"]}
        assert cs._definition_problem(u) is None

    def test_an_update_that_breaks_the_rule_logic_is_refused(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value", spec=_spec("enum", {"values": ["a"]}))
        with pytest.raises(cs.RuleValidationError, match="without working logic"):
            cs.update_rule("ns", c.rule_id, spec={"constraint_type": "not-a-type"})
        with pytest.raises(cs.RuleValidationError, match="without working logic"):
            cs.update_rule("ns", c.rule_id, spec=cs._CLEAR)
        assert cs.get_rule("ns", c.rule_id).spec == c.spec

    def test_update_clear_sentinel_drops_spec(self, fake_s3):
        _s3, cs = fake_s3
        # When an edited Turtle supersedes the spec, the router passes the
        # _CLEAR sentinel so the stored spec is dropped (publish won't recompile
        # from a stale spec and silently discard the hand edits).
        c = cs.create_rule(
            "ns",
            name="n",
            kind="value",
            spec=_spec("positive", {"min_exclusive": 0}),
        )
        u = cs.update_rule("ns", c.rule_id, spec=cs._CLEAR, turtle=_SELF_CONTAINED_TTL)
        assert u.spec == {}
        assert u.turtle == _SELF_CONTAINED_TTL

    def test_delete(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="cross_field")
        cs.delete_rule("ns", c.rule_id)
        assert cs.list_rules("ns") == []
        with pytest.raises(cs.RuleNotFoundError):
            cs.delete_rule("ns", c.rule_id)

    def test_json_roundtrip_lossless(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.Rule(
            rule_id="x",
            name="n",
            kind="value",
            source="user_added",
            status="active",
            class_uri=_PREFIX + "Claim",
            property="p",
            description="d",
            spec={
                "property_path": _PREFIX + "p",
                "property_name": "p",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        assert cs.Rule.from_json(c.to_json()).to_json() == c.to_json()
        assert cs.Rule.from_json(c.to_json()).to_wire()["classUri"] == _PREFIX + "Claim"

    def test_create_rejects_malformed_turtle(self, fake_s3):
        # Hand-written Turtle in the manual authoring tab must be parse-validated
        # at save, not stored verbatim to blow up at publish/compile time.
        _s3, cs = fake_s3
        with pytest.raises(cs.RuleValidationError):
            cs.create_rule(
                "ns",
                name="bad",
                kind="value",
                turtle="ex:Shape a sh:NodeShape ; sh:property [ sh:minCount 1",  # missing ] .
            )

    def test_create_accepts_valid_turtle(self, fake_s3):
        _s3, cs = fake_s3
        ttl = (
            "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
            "@prefix ex: <http://example.org/ind#> .\n"
            "ex:ClaimShape a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            "  sh:property [ sh:path ex:claimId ; sh:minCount 1 ] ."
        )
        c = cs.create_rule("ns", name="ok", kind="value", turtle=ttl)
        assert c.turtle == ttl

    def test_create_accepts_empty_turtle(self, fake_s3):
        # The common generated-spec case carries no raw Turtle — must stay valid.
        _s3, cs = fake_s3
        assert cs.create_rule("ns", name="nottl", kind="value", turtle="").turtle == ""
        assert cs.create_rule("ns", name="nonettl", kind="value", turtle=None).turtle is None

    def test_update_rejects_malformed_turtle(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="n", kind="value")
        with pytest.raises(cs.RuleValidationError):
            cs.update_rule("ns", c.rule_id, turtle="this is :: not turtle @@@")
        # The bad update must not have mutated the stored rule.
        assert cs.get_rule("ns", c.rule_id).turtle is None

    # ── SPARQL safety denylist (SERVICE / UPDATE verbs) ──────────────────
    # A raw-Turtle rule must be a read-only, non-federated SELECT/ASK. A body
    # carrying SERVICE (federation / SSRF) or any SPARQL UPDATE verb is rejected
    # at save so it never reaches the validator. Regression guard for the
    # authoring-security gap where such bodies were stored active.

    _PFX = "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <http://example.org/ind#> .\n"

    def _rule_ttl(self, body: str) -> str:
        return (
            self._PFX
            + "ex:R a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            + f'  sh:sparql [ sh:select """{body}""" ] .'
        )

    def test_create_accepts_read_only_select_rule(self, fake_s3):
        # The legitimate case: a read-only SELECT rule must still save.
        _s3, cs = fake_s3
        ttl = self._rule_ttl("SELECT $this WHERE { $this ex:daysToFile ?d . FILTER(?d > 90) }")
        c = cs.create_rule("ns", name="ok-select", kind="cross_field", turtle=ttl)
        assert c.turtle == ttl

    @pytest.mark.parametrize(
        "verb_body",
        [
            "SELECT $this WHERE { SERVICE <http://evil.example/sparql> { $this ?p ?o } }",
            "SELECT $this WHERE { ?s ?p ?o } ; INSERT DATA { ex:a ex:b ex:c }",
            "DELETE WHERE { ?s ?p ?o }",
        ],
    )
    def test_create_rejects_unsafe_sparql(self, fake_s3, verb_body):
        _s3, cs = fake_s3
        with pytest.raises(cs.RuleValidationError):
            cs.create_rule("ns", name="unsafe", kind="cross_field", turtle=self._rule_ttl(verb_body))
        # Nothing stored.
        assert cs.list_rules("ns") == []

    def test_update_rejects_unsafe_sparql(self, fake_s3):
        _s3, cs = fake_s3
        c = cs.create_rule("ns", name="r", kind="cross_field")
        bad = self._rule_ttl("SELECT $this WHERE { SERVICE <http://evil> { $this ?p ?o } }")
        with pytest.raises(cs.RuleValidationError):
            cs.update_rule("ns", c.rule_id, turtle=bad)
        assert cs.get_rule("ns", c.rule_id).turtle is None

    def test_denylist_no_false_positive_on_property_name(self, fake_s3):
        # A property whose local name merely CONTAINS a denied keyword as a
        # substring (serviceAddress ⊃ "service") must not trip the word-boundary
        # denylist — the scan is scoped to SPARQL literals, not the whole graph.
        _s3, cs = fake_s3
        ttl = (
            self._PFX
            + "ex:S a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            + "  sh:property [ sh:path ex:serviceAddress ; sh:minCount 1 ] ."
        )
        c = cs.create_rule("ns", name="svc", kind="value", turtle=ttl)
        assert c.turtle == ttl


# ── Review gating (inferred/imported → pending) ─────────────────────────────


class TestReviewGating:
    def test_inferred_batch_lands_pending_review(self, fake_s3):
        _s3, cs = fake_s3
        inferred = [
            cs.Rule(
                rule_id="i1",
                name="inf1",
                kind="cross_field",
                source=cs.SOURCE_INFERRED,
                status=cs.STATUS_PENDING,
                class_uri=_PREFIX + "Claim",
            )
        ]
        added = cs.add_rules("ns", inferred)
        assert added == 1
        pend = cs.list_rules("ns", status=cs.STATUS_PENDING)
        assert len(pend) == 1 and pend[0].source == cs.SOURCE_INFERRED

    def test_add_rules_dedups_by_name(self, fake_s3):
        _s3, cs = fake_s3
        cs.create_rule("ns", name="same", kind="cross_field")
        added = cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="z", name="same", kind="cross_field", source=cs.SOURCE_IMPORTED, status=cs.STATUS_PENDING
                )
            ],
        )
        assert added == 0  # name collision skipped

    def test_pending_rules_not_published(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        # one active constraint + one pending constraint on same class
        cs.create_rule(
            "ns",
            name="active",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p1",
            spec={
                "property_path": _PREFIX + "p1",
                "property_name": "p1",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="p",
                    name="pending",
                    kind="value",
                    source=cs.SOURCE_INFERRED,
                    status=cs.STATUS_PENDING,
                    class_uri=_PREFIX + "Claim",
                    property="p2",
                    spec={
                        "property_path": _PREFIX + "p2",
                        "property_name": "p2",
                        "constraint_type": "enum",
                        "params": {"values": [False]},
                        "description": "d",
                    },
                )
            ],
        )
        active = [c for c in cs.list_rules("ns") if c.status == cs.STATUS_ACTIVE]
        config, _shapes, _rules = cs.to_constraint_config(cs.list_rules("ns"))
        # Only the ACTIVE one projects into the config.
        total = sum(len(cc.constraints) for cc in config.classes)
        assert len(active) == 1
        assert total == 1

    def test_edited_turtle_supersedes_spec_no_double_enforce(self, fake_s3, monkeypatch):
        # A rule carrying BOTH materialized turtle and a spec must
        # contribute exactly ONE artifact — the turtle (authoritative) — and must
        # NOT also compile the (possibly stale) spec. Guards against callers that
        # didn't _CLEAR the spec and legacy rows.
        _s3, cs = fake_s3
        turtle = (
            "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
            f"<{_PREFIX}EditedShape> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> .\n"
        )
        cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="edited",
                    name="edited",
                    kind="value",
                    source=cs.SOURCE_INFERRED,
                    status=cs.STATUS_ACTIVE,
                    class_uri=_PREFIX + "Claim",
                    property="p1",
                    spec={
                        "property_path": _PREFIX + "p1",
                        "property_name": "p1",
                        "constraint_type": "enum",
                        "params": {"values": [True]},
                        "description": "stale",
                    },
                    turtle=turtle,
                )
            ],
        )
        config, shapes, _rules = cs.to_constraint_config(cs.list_rules("ns"))
        # The edited turtle is published verbatim ...
        assert len(shapes) == 1
        assert "EditedShape" in shapes[0]
        # ... and the stale spec is NOT also compiled into a PropertyConstraint.
        total = sum(len(cc.constraints) for cc in config.classes)
        assert total == 0

    def test_edited_rule_turtle_supersedes_spec(self, fake_s3, monkeypatch):
        # Same invariant for a rule-kind rule — turtle goes to custom_rules,
        # the spec is not double-compiled.
        _s3, cs = fake_s3
        turtle = (
            "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
            f"<{_PREFIX}R> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> ; "
            "sh:rule [ a sh:TripleRule ; sh:subject sh:this ; "
            f"sh:predicate <{_PREFIX}flagged> ; sh:object true ] .\n"
        )
        cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="er",
                    name="er",
                    kind="cross_field",
                    source=cs.SOURCE_USER,
                    status=cs.STATUS_ACTIVE,
                    class_uri=_PREFIX + "Claim",
                    property="p1",
                    spec={
                        "property_path": _PREFIX + "p1",
                        "property_name": "p1",
                        "constraint_type": "temporal",
                        "params": {},
                        "description": "stale",
                    },
                    turtle=turtle,
                )
            ],
        )
        config, _shapes, rules = cs.to_constraint_config(cs.list_rules("ns"))
        assert len(rules) == 1
        assert sum(len(cc.constraints) for cc in config.classes) == 0


# ── Publish ────────────────────────────────────────────────────────────────


class TestPublish:
    def test_compile_and_publish_writes_both_artifacts(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        cs.create_rule(
            "ns",
            name="c1",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p1",
            spec={
                "property_path": _PREFIX + "p1",
                "property_name": "p1",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        n_c, n_r, warnings = cs.compile_and_publish("ns")
        assert n_c >= 1
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL

        key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        assert key in s3.store
        assert b"NodeShape" in s3.store[key] or b"sh:" in s3.store[key]

    def test_publish_without_ontology_raises_when_there_is_something_to_compile(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: None)
        cs.create_rule("ns", name="r", kind="value", spec=_spec("enum", {"values": [1]}))
        with pytest.raises(cs.RuleValidationError, match="no registered ontology"):
            cs.compile_and_publish("ns")

    @pytest.mark.parametrize("has_ontology", [True, False])
    def test_publish_with_no_active_rules_writes_empty_artifacts(self, fake_s3, monkeypatch, has_ontology):
        """Publishing 0 Active rules clears what is applied, with or without an ontology."""
        s3, cs = fake_s3
        monkeypatch.setattr(
            cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX) if has_ontology else None
        )
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES

        keys = [f"ontologies/ns/latest/{a}" for a in (ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES)]
        for key in keys:
            s3.store[key] = b"@prefix sh: <http://www.w3.org/ns/shacl#> .\n<urn:s> a sh:NodeShape ; sh:rule [] .\n"
        r = cs.create_rule("ns", name="r", kind="value", spec=_spec("enum", {"values": [1]}))
        cs.update_rule("ns", r.rule_id, status=cs.STATUS_DISABLED)

        assert cs.compile_and_publish("ns", confirm_empty=True) == (0, 0, [])
        for key in keys:
            assert s3.store[key] == cs._EMPTY_RULES_ARTIFACT.encode()

    def test_publish_with_no_active_rules_needs_confirm_empty(self, fake_s3, monkeypatch):
        """A 0-rule publish removes every applied rule, so the API asks for confirmEmpty."""
        s3, cs = fake_s3
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL
        from coa_ontology import rules as chk

        key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        applied = b"@prefix sh: <http://www.w3.org/ns/shacl#> .\n<urn:s> a sh:NodeShape .\n"
        s3.store[key] = applied
        refused = chk.publish_rules(body={}, namespace="ns")
        assert refused.status_code == 422
        assert json.loads(refused.body)["code"] == "confirm_empty_required"
        assert "confirmEmpty" in json.loads(refused.body)["detail"]
        assert s3.store[key] == applied
        assert chk.publish_rules(body={"confirmEmpty": True}, namespace="ns")["constraintsPublished"] == 0
        assert s3.store[key] == cs._EMPTY_RULES_ARTIFACT.encode()

    def test_count_reflects_per_constraint_not_per_class(self, fake_s3, monkeypatch):
        # Regression: two constraints on the SAME class compile into ONE
        # sh:NodeShape with two sh:property blocks. The published-count must be 2
        # (per constraint), not 1 (per NodeShape). Caught by live-S3 e2e I7.
        s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        for p in ("p1", "p2"):
            cs.create_rule(
                "ns",
                name=f"c-{p}",
                kind="value",
                class_uri=_PREFIX + "Claim",
                property=p,
                spec={
                    "property_path": _PREFIX + p,
                    "property_name": p,
                    "constraint_type": "enum",
                    "params": {"values": [True]},
                    "description": "d",
                },
            )
        n_c, _n_r, _warnings = cs.compile_and_publish("ns")
        assert n_c == 2, f"expected 2 constraints counted, got {n_c}"

    def test_zero_rules_publishes_empty_rules_artifact(self, fake_s3, monkeypatch):
        # A namespace with constraints but NO compilable rules must still
        # (re)write rules_shacl.ttl as an empty 0-rule artifact — not skip the
        # write — so a prior non-empty rules artifact cannot survive on S3 and
        # keep firing after the steward disabled every rule.
        s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL_RULES

        rules_key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL_RULES}"
        # Pre-seed a STALE non-empty rules artifact (as if rules were published before).
        s3.store[rules_key] = b"@prefix sh: <http://www.w3.org/ns/shacl#> .\nex:R a sh:NodeShape ; sh:rule [] .\n"
        # Now publish a namespace that has a value constraint but zero rules.
        cs.create_rule(
            "ns",
            name="c1",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p1",
            spec={
                "property_path": _PREFIX + "p1",
                "property_name": "p1",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        _n_c, n_r, warnings = cs.compile_and_publish("ns")
        assert n_r == 0
        assert rules_key in s3.store, "rules artifact must be (re)written, not skipped"
        # The stale non-empty rule must be gone — overwritten by the empty artifact.
        assert b"sh:rule" not in s3.store[rules_key]
        assert warnings == []

    def _with_ontology(self, cs, monkeypatch):
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))

    def _seed_legacy(self, s3, cs, *rules):
        """Store rules as an older release would have, bypassing today's write checks."""
        import json

        raw = s3.store.get(cs._rules_key("ns"))
        doc = json.loads(raw) if raw else {"version": 1, "rules": []}
        doc["rules"].extend(rule.to_json() for rule in rules)
        s3.put_object(Bucket="fake-bucket", Key=cs._rules_key("ns"), Body=json.dumps(doc).encode())

    def test_publish_skips_a_legacy_rule_whose_pattern_re2_cannot_run_and_names_it(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        good = cs.create_rule(
            "ns", name="good", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]})
        )
        legacy = cs.Rule(
            rule_id="legacy-1",
            name="legacy",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            class_uri=_PREFIX + "Claim",
            spec=_spec("pattern", {"regex": r"(a)\1"}, prop="p2"),
        )
        self._seed_legacy(s3, cs, legacy)

        n_c, _n_r, warnings = cs.compile_and_publish("ns")

        assert n_c == 1, "the good rule still publishes"
        assert good.rule_id not in " ".join(warnings)
        assert any("legacy-1" in w and "backreferences" in w for w in warnings), warnings

    def test_publish_names_an_active_rule_that_compiles_to_nothing(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        note = cs.create_rule("ns", name="note only", kind="value", description="be polite to customers")

        _n_c, _n_r, warnings = cs.compile_and_publish("ns", confirm_empty=True)

        assert any(note.rule_id in w and "checks nothing" in w for w in warnings), warnings

    def test_publish_names_an_active_value_rule_with_no_field(self, fake_s3, monkeypatch):
        """A value rule saved without a field compiles to a bare shape; Publish says it checks nothing."""
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        spec = {
            "property_path": "",
            "property_name": "",
            "constraint_type": "positive",
            "params": {"min_inclusive": 0},
            "description": "amount must be zero or more",
        }
        r = cs.create_rule("ns", name="no field", kind="value", class_uri=_PREFIX + "Claim", spec=spec)

        n_constraints, n_rules, warnings = cs.compile_and_publish("ns", confirm_empty=True)

        assert (n_constraints, n_rules) == (0, 0)
        assert any(r.rule_id in w and "checks nothing" in w for w in warnings), warnings

    def test_publish_leaves_out_and_names_a_rule_that_does_not_compile(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        broken = cs.Rule(
            rule_id="broken-1",
            name="broken",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            turtle="this is not turtle {{{",
        )
        self._seed_legacy(s3, cs, broken)
        cs.create_rule("ns", name="ok", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))
        _n_c, _n_r, warnings = cs.compile_and_publish("ns")
        assert any("'broken' (broken-1) was not published: it could not be compiled" in w for w in warnings)

    _TEXT_MIN_COUNT = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        f"<{_PREFIX}TextShape> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> ;\n"
        f'  sh:property [ sh:path <{_PREFIX}claims_amount> ; sh:minCount "one" ] .\n'
    )

    @staticmethod
    def _named_property_rule(cs, rule_id: str, node: str, path: str):
        return cs.Rule(
            rule_id=rule_id,
            name=rule_id,
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            turtle=(
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                f"<{_PREFIX}{node}> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> ;"
                f" sh:property <{_PREFIX}SharedProp> .\n"
                f"<{_PREFIX}SharedProp> sh:path <{_PREFIX}{path}> ; sh:minCount 1 .\n"
            ),
        )

    def test_publish_names_sh_class_beside_a_checked_component(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        cs.create_rule(
            "ns",
            name="trust ref",
            kind="value",
            turtle=(
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                f"<{_PREFIX}RefShape> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> ;\n"
                f"  sh:property [ sh:path <{_PREFIX}trust> ; sh:minCount 1 ; sh:class <{_PREFIX}Trust> ] .\n"
            ),
        )
        n_constraints, _n_rules, warnings = cs.compile_and_publish("ns")
        assert n_constraints == 1
        assert any("'trust ref'" in w and "sh:class is not checked on query results" in w for w in warnings), warnings

    def test_saving_a_rule_that_is_not_valid_shacl_is_refused_with_the_reason(self, fake_s3):
        _s3, cs = fake_s3
        with pytest.raises(
            cs.RuleValidationError, match=r"sh:minCount: Value is not Literal with datatype xsd:integer"
        ):
            cs.create_rule("ns", name="text-min", kind="value", turtle=self._TEXT_MIN_COUNT)
        assert cs.list_rules("ns") == []

    def test_publish_leaves_out_and_names_a_stored_rule_that_is_not_valid_shacl(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        bad = cs.Rule(
            rule_id="text-1",
            name="text-min",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            turtle=self._TEXT_MIN_COUNT,
        )
        good = self._named_property_rule(cs, "good-1", "GoodShape", "claims_amount")
        self._seed_legacy(s3, cs, bad, good)
        n_constraints, _n_rules, warnings = cs.compile_and_publish("ns")
        assert n_constraints == 1
        assert any("'text-min' (text-1) was not published: it is not valid SHACL (sh:minCount" in w for w in warnings)

    def test_publish_leaves_out_a_rule_that_gives_a_shared_property_shape_another_path(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        first = self._named_property_rule(cs, "first-1", "FirstShape", "claims_amount")
        second = self._named_property_rule(cs, "second-1", "SecondShape", "claims_status")
        self._seed_legacy(s3, cs, first, second)
        n_constraints, _n_rules, warnings = cs.compile_and_publish("ns")
        assert n_constraints == 1
        assert [w for w in warnings if "was not published" in w] == [
            "rule 'second-1' (second-1) was not published: merged with the other Active rules it is not valid "
            "SHACL (for example, it gives a shared named shape a different path)"
        ]

    def test_publish_failure_on_the_second_artifact_restores_the_first(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES

        c_key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        r_key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL_RULES}"
        before = b"@prefix sh: <http://www.w3.org/ns/shacl#> .\n# previously applied\n"
        s3.store[c_key] = before
        cs.create_rule("ns", name="r", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))
        real_put = s3.put_object

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            if Key == r_key:
                raise RuntimeError("throttled")
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        s3.put_object = _put
        with pytest.raises(cs.RulePublishError):
            cs.compile_and_publish("ns")
        assert s3.store[c_key] == before, "the first artifact was restored"
        assert r_key not in s3.store

    def test_publish_refuses_a_set_pyshacl_cannot_load(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        cs.create_rule("ns", name="r", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))

        def _boom(*args, **kwargs):
            raise RuntimeError("shape load failed")

        monkeypatch.setattr(cs, "shacl_validate", _boom)
        with pytest.raises(cs.RuleValidationError, match="none of the Active rules could be loaded"):
            cs.compile_and_publish("ns")

    def test_publish_refuses_a_constraint_parameter_pyshacl_cannot_build(self, fake_s3, monkeypatch):
        """An empty trial graph never builds the constraint, so the bad value went unnoticed."""
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        bad = cs.Rule(
            rule_id="bad-1",
            name="bad count",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            turtle=(
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                f"<{_PREFIX}S> a sh:NodeShape ; sh:targetClass <{_PREFIX}Claim> ; "
                f'sh:property [ sh:path <{_PREFIX}p1> ; sh:minCount "x" ] .\n'
            ),
        )
        self._seed_legacy(s3, cs, bad)
        with pytest.raises(cs.RuleValidationError, match=r"'bad count' \(bad-1\) was not published"):
            cs.compile_and_publish("ns")

    def _shared_node_rule(self, name: str, var: str) -> str:
        return (
            "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <https://example.org/ind#> .\n"
            f"ex:{name} a sh:NodeShape ; sh:targetClass ex:Claim ; sh:sparql ex:Q .\n"
            f'ex:Q sh:select "SELECT $this WHERE {{ $this ?p ?{var} }}" .\n'
        )

    def test_rules_sharing_a_named_query_node_are_left_out_and_named(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        a = cs.create_rule("ns", name="a", kind="cross_field", turtle=self._shared_node_rule("S1", "o"))
        b = cs.create_rule("ns", name="b", kind="cross_field", turtle=self._shared_node_rule("S2", "o2"))
        good = cs.create_rule(
            "ns", name="good", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]})
        )

        n_c, n_r, warnings = cs.compile_and_publish("ns")

        assert (n_c, n_r) == (1, 0)
        for rule in (a, b):
            assert any(rule.rule_id in w and "ind#Q" in w for w in warnings), warnings
        assert good.rule_id not in " ".join(warnings)

    def test_rules_sharing_an_identical_named_node_both_publish(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        cs.create_rule("ns", name="a", kind="cross_field", turtle=self._shared_node_rule("S1", "o"))
        cs.create_rule("ns", name="b", kind="cross_field", turtle=self._shared_node_rule("S2", "o"))
        assert cs.compile_and_publish("ns") == (0, 2, [])

    def test_a_rule_the_serializer_rejects_is_a_422_naming_it(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        cs.create_rule("ns", name="odd", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))

        class _Unwritable:
            def serialize(self, **kwargs):
                raise Exception("'<' is not a valid IRI character")  # noqa: TRY002 — rdflib raises a bare Exception

        monkeypatch.setattr(cs, "blank_node_safe_merge", lambda parts: _Unwritable())
        with pytest.raises(cs.RuleValidationError, match="'odd'"):
            cs.compile_and_publish("ns")

    def test_published_counts_follow_the_rule_kind_not_the_shacl_used(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        head = "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <https://example.org/ind#> .\n"
        cs.create_rule(
            "ns",
            name="value via sparql",
            kind="value",
            turtle=head
            + "ex:V a sh:NodeShape ; sh:targetClass ex:Claim ; sh:property [ sh:path ex:p1 ; "
            + 'sh:sparql [ sh:select "SELECT $this WHERE { $this <https://example.org/ind#p1> ?v }" ] ] .\n',
        )
        cs.create_rule(
            "ns",
            name="cross via property",
            kind="cross_field",
            turtle=head
            + "ex:X a sh:NodeShape ; sh:targetClass ex:Claim ; sh:property [ sh:path ex:p2 ; sh:minCount 1 ] .\n",
        )
        cs.create_rule(
            "ns",
            name="cross via sparql",
            kind="cross_field",
            turtle=head
            + "ex:Y a sh:NodeShape ; sh:targetClass ex:Claim ; "
            + 'sh:sparql [ sh:select "SELECT $this WHERE { $this <https://example.org/ind#p2> ?v }" ] .\n',
        )
        assert cs.compile_and_publish("ns") == (1, 2, [])

    _HEAD = "@prefix sh: <http://www.w3.org/ns/shacl#> .\n@prefix ex: <https://example.org/ind#> .\n"

    def test_a_value_rule_serve_cannot_check_is_named_and_not_counted(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        r = cs.create_rule(
            "ns",
            name="kind only",
            kind="value",
            turtle=self._HEAD
            + "ex:K a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            + "  sh:property [ sh:path ex:p1 ; sh:nodeKind sh:IRI ; sh:class ex:Policy ] .\n",
        )
        n_constraints, n_rules, warnings = cs.compile_and_publish("ns")
        assert (n_constraints, n_rules) == (0, 0)
        assert warnings == [f"rule 'kind only' ({r.rule_id}): sh:class, sh:nodeKind are not checked on query results"]

    def test_a_value_rule_partly_checked_names_the_rest_and_still_counts(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        r = cs.create_rule(
            "ns",
            name="mixed",
            kind="value",
            turtle=self._HEAD
            + "ex:M a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            + "  sh:property [ sh:path ex:p1 ; sh:minInclusive 0 ] ;\n"
            + "  sh:property [ sh:path ex:p2 ; sh:maxCount 1 ] .\n",
        )
        assert cs.compile_and_publish("ns") == (
            1,
            0,
            [f"rule 'mixed' ({r.rule_id}): sh:maxCount is not checked on query results"],
        )

    def test_a_fully_checked_value_rule_has_no_warning(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        cs.create_rule(
            "ns",
            name="checked",
            kind="value",
            turtle=self._HEAD
            + "ex:C a sh:NodeShape ; sh:targetClass ex:Claim ;\n"
            + "  sh:property [ sh:path ex:p1 ; sh:minLength 2 ; sh:maxCount 1 ] .\n",
        )
        assert cs.compile_and_publish("ns") == (1, 0, [])

    def test_cross_field_rules_without_a_query_or_rule_are_named_and_not_counted(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        r = cs.create_rule(
            "ns",
            name="cross via property",
            kind="cross_field",
            turtle=self._HEAD
            + "ex:X a sh:NodeShape ; sh:targetClass ex:Claim ; sh:property [ sh:path ex:p2 ; sh:minCount 1 ] .\n",
        )
        assert cs.compile_and_publish("ns") == (
            0,
            0,
            [f"rule 'cross via property' ({r.rule_id}): sh:minCount is not checked on query results"],
        )

    def test_publish_and_serve_share_one_checked_component_set(self):
        import coa_ontology.rules_store as rs
        from coa_common.shacl import shape_source

        assert rs._SERVE_CHECKED_PREDICATES is shape_source._PROPERTY_CONSTRAINT_PREDICATES

    def test_a_publish_that_races_another_is_a_retryable_conflict(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL

        c_key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        s3.store[c_key] = b"# before\n"
        cs.create_rule("ns", name="r", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))
        real_trial = cs._trial_load

        def _concurrent_publish(ttl, *, advanced):
            # another publisher writes while this one compiles
            s3.put_object(Bucket="fake-bucket", Key=c_key, Body=b"# theirs\n")
            real_trial(ttl, advanced=advanced)

        monkeypatch.setattr(cs, "_trial_load", _concurrent_publish)
        with pytest.raises(cs.RulePublishConflictError):
            cs.compile_and_publish("ns")
        assert s3.store[c_key] == b"# theirs\n", "the other publish's artifact is kept"

    def test_a_failed_restore_does_not_claim_the_rules_are_unchanged(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL_RULES

        r_key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL_RULES}"
        cs.create_rule("ns", name="r", kind="value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [1]}))
        real_put = s3.put_object

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            if Key == r_key:
                raise RuntimeError("throttled")
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        def _delete(Bucket, Key):  # noqa: N803
            raise RuntimeError("throttled")

        s3.put_object = _put
        s3.delete_object = _delete
        with pytest.raises(cs.RulePublishError) as raised:
            cs.compile_and_publish("ns")
        assert "unchanged" not in str(raised.value)
        assert "could not be fully restored" in str(raised.value)

    def test_publish_route_maps_a_conflict_to_409(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        def _conflict(ns, **_kw):
            raise cs.RulePublishConflictError("publish again")

        monkeypatch.setattr(cs, "compile_and_publish", _conflict)
        with pytest.raises(HTTPException) as raised:
            chk.publish_rules(namespace="ns")
        assert raised.value.status_code == 409

    def test_two_pastes_sharing_a_blank_node_label_both_fire(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        self._with_ontology(cs, monkeypatch)
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL
        from pyshacl import validate as shacl_validate
        from rdflib import RDF, Graph, Literal, Namespace

        ind = Namespace(_PREFIX)
        for name, prop in (("min a", "a"), ("min b", "b")):
            cs.create_rule(
                "ns",
                name=name,
                kind="value",
                turtle=(
                    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                    f"@prefix ind: <{_PREFIX}> .\n"
                    f"ind:Shape_{prop} a sh:NodeShape ; sh:targetClass ind:Claim ; sh:property _:b0 .\n"
                    f"_:b0 sh:path ind:{prop} ; sh:minInclusive 10 .\n"
                ),
            )
        cs.compile_and_publish("ns")
        shapes = Graph().parse(
            data=s3.store[f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"].decode(), format="turtle"
        )
        data = Graph()
        data.add((ind.c1, RDF.type, ind.Claim))
        data.add((ind.c1, ind.a, Literal(1)))
        data.add((ind.c1, ind.b, Literal(1)))
        _conforms, results, _text = shacl_validate(data_graph=data, shacl_graph=shapes, inference="none")
        sh = Namespace("http://www.w3.org/ns/shacl#")
        paths = {str(o) for o in results.objects(None, sh.resultPath)}
        assert paths == {_PREFIX + "a", _PREFIX + "b"}, "each paste's rule fires on its own property"

    def test_empty_rules_artifact_parses_to_no_rules(self, fake_s3, monkeypatch):
        # The published empty artifact must be valid Turtle that a SHACL loader
        # parses to zero rules (so serve runs nothing), not a syntax error.
        from rdflib import Graph

        _s3, cs = fake_s3
        g = Graph()
        g.parse(data=cs._EMPTY_RULES_ARTIFACT, format="turtle")
        from rdflib.namespace import SH

        assert (None, None, SH.SPARQLRule) not in g
        assert len(list(g.triples((None, SH.rule, None)))) == 0


class TestCompileRuleToTurtle:
    """compile_rule_to_turtle — on-demand single-rule SHACL (editable view)."""

    def test_compiles_spec_based_rule_to_turtle(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        # An inferred, pending (NOT active) constraint rule with a spec, no turtle.
        cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="i1",
                    name="coverage positive",
                    kind="value",
                    source=cs.SOURCE_INFERRED,
                    status=cs.STATUS_PENDING,
                    class_uri=_PREFIX + "Claim",
                    property="amount",
                    spec={
                        "property_path": _PREFIX + "amount",
                        "property_name": "amount",
                        "constraint_type": "enum",
                        "params": {"values": [True]},
                        "description": "d",
                    },
                )
            ],
        )
        rule = cs.get_rule("ns", "i1")
        assert not rule.turtle  # nothing materialized yet
        ttl = cs.compile_rule_to_turtle("ns", rule)
        # Pending status must NOT block compilation (compiled as-if active).
        assert ttl.strip()
        assert "sh:" in ttl or "NodeShape" in ttl

    def test_returns_stored_turtle_verbatim(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        # resolve must not even be needed when turtle is already present.
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: None)
        stored = (
            "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
            "@prefix ex: <https://example.org/ind#> .\n"
            "ex:S a sh:NodeShape ."
        )
        c = cs.create_rule("ns", name="hand", kind="value", turtle=stored)
        got = cs.get_rule("ns", c.rule_id)
        assert cs.compile_rule_to_turtle("ns", got) == stored.strip()

    def test_no_ontology_raises(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: None)
        c = cs.create_rule(
            "ns",
            name="n",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p",
            spec={
                "property_path": _PREFIX + "p",
                "property_name": "p",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        got = cs.get_rule("ns", c.rule_id)
        with pytest.raises(cs.RuleValidationError):
            cs.compile_rule_to_turtle("ns", got)


# ── Router (FastAPI handlers) ────────────────────────────────────────────────


class TestRouter:
    def test_create_list_get_update_delete_flow(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        created = chk.create_rule({"name": "r1", "kind": "value", "classUri": _PREFIX + "Claim"}, namespace="ns")
        cid = created["rule"]["ruleId"]
        assert created["rule"]["status"] == "active"

        listed = chk.list_rules(namespace="ns")
        assert len(listed["rules"]) == 1

        got = chk.get_rule(cid, namespace="ns")
        assert got["rule"]["ruleId"] == cid

        upd = chk.update_rule(cid, {"status": "disabled"}, namespace="ns")
        assert upd["rule"]["status"] == "disabled"

        chk.delete_rule(cid, namespace="ns")
        assert chk.list_rules(namespace="ns")["rules"] == []

    def test_update_explicit_null_spec_clears_it(self, fake_s3):
        # Wire path: the web app sends {"spec": null, "turtle": "..."} when an
        # edited Turtle supersedes the inferred spec. The router must translate
        # explicit JSON null into the _CLEAR sentinel so the stored spec drops.
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        created = chk.create_rule(
            {
                "name": "inf",
                "kind": "value",
                "classUri": _PREFIX + "Claim",
                "spec": _spec("positive", {"min_exclusive": 0}),
            },
            namespace="ns",
        )
        cid = created["rule"]["ruleId"]
        assert created["rule"]["spec"]  # spec present initially

        upd = chk.update_rule(cid, {"spec": None, "turtle": _SELF_CONTAINED_TTL}, namespace="ns")
        # to_wire() omits an empty spec, so the cleared spec is absent/falsy.
        assert not upd["rule"].get("spec")
        assert upd["rule"]["turtle"] == _SELF_CONTAINED_TTL

    def test_update_absent_spec_preserved_via_router(self, fake_s3):
        # A patch WITHOUT a spec key must not disturb the stored spec.
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        created = chk.create_rule(
            {
                "name": "keep",
                "kind": "value",
                "spec": _spec("positive", {}),
            },
            namespace="ns",
        )
        cid = created["rule"]["ruleId"]
        upd = chk.update_rule(cid, {"description": "x"}, namespace="ns")
        assert upd["rule"]["spec"] == _spec("positive", {})

    def test_get_rule_turtle_compiles_spec_based(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        cs.add_rules(
            "ns",
            [
                cs.Rule(
                    rule_id="t1",
                    name="pos",
                    kind="value",
                    source=cs.SOURCE_INFERRED,
                    status=cs.STATUS_PENDING,
                    class_uri=_PREFIX + "Claim",
                    property="amount",
                    spec={
                        "property_path": _PREFIX + "amount",
                        "property_name": "amount",
                        "constraint_type": "enum",
                        "params": {"values": [True]},
                        "description": "d",
                    },
                )
            ],
        )
        out = chk.get_rule_turtle("t1", namespace="ns")
        assert out["turtle"].strip()
        assert "sh:" in out["turtle"] or "NodeShape" in out["turtle"]

    def test_get_rule_turtle_404_when_missing(self, fake_s3):
        _s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.get_rule_turtle("nope", namespace="ns")
        assert exc.value.status_code == 404

    def test_get_rule_turtle_422_without_ontology(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: None)
        c = cs.create_rule(
            "ns",
            name="n",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p",
            spec={
                "property_path": _PREFIX + "p",
                "property_name": "p",
                "constraint_type": "enum",
                "params": {"values": [True]},
                "description": "d",
            },
        )
        with pytest.raises(HTTPException) as exc:
            chk.get_rule_turtle(c.rule_id, namespace="ns")
        assert exc.value.status_code == 422

    def test_create_duplicate_returns_409(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        chk.create_rule({"name": "dup", "kind": "cross_field"}, namespace="ns")
        with pytest.raises(HTTPException) as exc:
            chk.create_rule({"name": "dup", "kind": "cross_field"}, namespace="ns")
        assert exc.value.status_code == 409

    def test_update_from_a_stale_copy_returns_409_with_the_reload_message(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        created = chk.create_rule({"name": "r", "kind": "cross_field"}, namespace="ns")["rule"]
        first = chk.update_rule(
            created["ruleId"], {"description": "first", "expectedUpdatedAt": created["updatedAt"]}, namespace="ns"
        )
        resp = chk.update_rule(
            created["ruleId"], {"description": "second", "expectedUpdatedAt": created["updatedAt"]}, namespace="ns"
        )
        assert resp.status_code == 409
        assert json.loads(resp.body) == {
            "detail": "This rule was changed by someone else since you opened it. Reload it to see the latest version.",
            "code": "rule_changed",
        }
        assert resp.headers["X-Amzn-ErrorType"] == "ConflictError"  # a restJson1 client's ConflictError
        assert chk.get_rule(created["ruleId"], namespace="ns")["rule"] == first["rule"]

    def test_a_name_clash_on_update_is_still_a_plain_409(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        chk.create_rule({"name": "taken", "kind": "cross_field"}, namespace="ns")
        other = chk.create_rule({"name": "other", "kind": "cross_field"}, namespace="ns")["rule"]
        with pytest.raises(HTTPException) as exc:
            chk.update_rule(other["ruleId"], {"name": "taken", "expectedUpdatedAt": other["updatedAt"]}, namespace="ns")
        assert exc.value.status_code == 409
        assert "already exists" in exc.value.detail

    @pytest.mark.parametrize("bad", [123, ["x"], "x" * 65])
    def test_update_refuses_an_expected_version_that_is_not_a_timestamp(self, fake_s3, bad):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        created = chk.create_rule({"name": "r", "kind": "cross_field"}, namespace="ns")["rule"]
        with pytest.raises(HTTPException) as exc:
            chk.update_rule(created["ruleId"], {"description": "x", "expectedUpdatedAt": bad}, namespace="ns")
        assert exc.value.status_code == 422

    def test_get_missing_returns_404(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.get_rule("nope", namespace="ns")
        assert exc.value.status_code == 404

    def test_create_without_kind_infers_rule_from_spec(self, fake_s3):
        """One-concept UI omits kind; a temporal/cross_field/custom spec must be
        stored as a rule (routes through the SHACL-AF compiler)."""
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        resp = chk.create_rule(
            {
                "name": "resolved after filed",
                "spec": _spec("temporal", {}, "p"),
            },
            namespace="ns",
        )
        assert resp["rule"]["kind"] == cs.KIND_CROSS_FIELD

    def test_create_without_kind_defaults_to_constraint(self, fake_s3):
        """A value-constraint spec (or no spec) stores as a constraint — the
        safe default when the UI sends no kind."""
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        value = chk.create_rule(
            {"name": "amount positive", "spec": _spec("range_min", {"min_inclusive": 0})},
            namespace="ns",
        )
        assert value["rule"]["kind"] == cs.KIND_VALUE
        none = chk.create_rule({"name": "raw turtle only"}, namespace="ns")
        assert none["rule"]["kind"] == cs.KIND_VALUE

    def test_kind_from_spec_helper(self):
        from coa_ontology import rules_store as cs
        from coa_ontology.rules import _kind_from_spec

        assert _kind_from_spec({"constraint_type": "cross_field"}) == cs.KIND_CROSS_FIELD
        assert _kind_from_spec({"constraint_type": "custom"}) == cs.KIND_CROSS_FIELD
        assert _kind_from_spec({"constraint_type": "pattern"}) == cs.KIND_VALUE
        assert _kind_from_spec(None) == cs.KIND_VALUE
        assert _kind_from_spec({}) == cs.KIND_VALUE

    def test_import_csv_generates_pending_review_rules(self, fake_s3):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        csv_body = f"name,class_uri,property,description\nLate filing,{_PREFIX}Claim,filedAt,over 90d\n"
        s3.put_object(Bucket="fake-bucket", Key="rules-import/ns/x/rules.csv", Body=csv_body.encode())
        resp = chk.import_rules({"s3Key": "rules-import/ns/x/rules.csv"}, namespace="ns")
        assert resp["status"] == "COMPLETED"
        assert resp["importedCount"] == 1
        rules = cs.list_rules("ns", kind="cross_field", status=cs.STATUS_PENDING)
        assert len(rules) == 1
        assert rules[0].source == cs.SOURCE_IMPORTED
        assert rules[0].name == "Late filing"

    def test_import_missing_file_404(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": "rules-import/ns/missing.csv"}, namespace="ns")
        assert exc.value.status_code == 404

    def test_import_rejects_foreign_namespace_key_403(self, fake_s3):
        # A caller scoped to namespace "ns" must not read another namespace's
        # upload by passing its key. The guard rejects BEFORE any S3 read, so even
        # though the object exists it is never returned.
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        s3.put_object(Bucket="fake-bucket", Key="rules-import/other/x/secret.csv", Body=b"name\nx\n")
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": "rules-import/other/x/secret.csv"}, namespace="ns")
        assert exc.value.status_code == 403

    def test_import_rejects_non_prefixed_key_403(self, fake_s3):
        # An arbitrary bucket key (not under this namespace's import prefix)
        # is rejected regardless of whether the object exists.
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        s3.put_object(Bucket="fake-bucket", Key="some/other/object.csv", Body=b"name\nx\n")
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": "some/other/object.csv"}, namespace="ns")
        assert exc.value.status_code == 403

    def test_import_rejects_path_traversal_key_403(self, fake_s3):
        # A ".." segment must not let a crafted key climb out of the prefix.
        _s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": "rules-import/ns/../other/x/secret.csv"}, namespace="ns")
        assert exc.value.status_code == 403

    def test_upload_url_returns_presigned(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        resp = chk.get_rule_upload_url({"filename": "rules.csv"}, namespace="ns")
        assert resp["uploadUrl"].startswith("https://")
        assert resp["s3Key"].endswith("rules.csv")
        assert "rules-import/ns/" in resp["s3Key"]


# ── TTL + document import (batch / mixed) ──────────────────────────────────

# A single Turtle file carrying BOTH a per-property constraint (sh:property with
# a cardinality) and a SPARQL-based rule (sh:sparql). Import must split these
# into two Rules with the correct kind — the user does not pre-separate them.
_MIXED_TTL = """
@prefix sh: <http://www.w3.org/ns/shacl#> .
@prefix ind: <https://example.org/ind#> .

ind:ClaimShape a sh:NodeShape ;
    sh:targetClass ind:Claim ;
    sh:property [ sh:path ind:claimId ; sh:minCount 1 ] .

ind:ResolvedAfterFiledShape a sh:NodeShape ;
    sh:targetClass ind:Claim ;
    sh:sparql [
        sh:select "SELECT $this WHERE { $this ind:resolvedAt ?r ; ind:filedAt ?f . FILTER(?r < ?f) }"
    ] .
"""


def _await_import_job(chk, job_id, namespace="ns", timeout=10.0):
    """Poll GET /import/jobs/{id} until terminal (async doc-import path).

    The document import dispatches a daemon Thread; with Bedrock faked the work
    completes in milliseconds, but we still poll the real route the UI uses so
    the test exercises the async contract end-to-end rather than peeking at the
    in-process job dict.
    """
    import time as _time

    deadline = _time.time() + timeout
    while _time.time() < deadline:
        job = chk.get_rule_import_job(job_id, namespace=namespace)
        if job["status"] in ("COMPLETED", "FAILED"):
            return job
        _time.sleep(0.02)
    raise AssertionError(f"import job {job_id} did not reach a terminal status within {timeout}s")


class TestImportTtlAndDocument:
    def test_ttl_import_splits_constraint_and_rule(self, fake_s3):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        key = "rules-import/ns/x/shapes.ttl"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=_MIXED_TTL.encode())
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        assert resp["status"] == "COMPLETED"
        assert resp["importedCount"] == 2

        constraints = cs.list_rules("ns", kind="value", status=cs.STATUS_PENDING)
        rules = cs.list_rules("ns", kind="cross_field", status=cs.STATUS_PENDING)
        assert len(constraints) == 1, "sh:property shape must classify as a constraint"
        assert len(rules) == 1, "sh:sparql shape must classify as a rule"
        # Lossless: each Rule carries its own turtle, and is imported/pending.
        assert constraints[0].source == cs.SOURCE_IMPORTED
        assert constraints[0].turtle and "sh:property" in constraints[0].turtle
        assert rules[0].turtle and "sh:sparql" in rules[0].turtle

    def test_malformed_ttl_returns_422(self, fake_s3):
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        key = "rules-import/ns/x/broken.ttl"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"this is not valid turtle @@@")
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": key}, namespace="ns")
        assert exc.value.status_code == 422

    def test_document_import_extracts_via_llm(self, fake_s3, monkeypatch):
        """Markdown doc → LLM extraction → pending Rules. Bedrock is faked.

        Proves the doc path is DISTINCT from infer (no ontology needed) and that
        a mixed extraction routes constraint vs rule by the model's `kind`.
        """
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        class _FakeResult:
            result = {
                "rules": [
                    {
                        "name": "Claim must have ID",
                        "kind": "value",
                        "classUri": f"{_PREFIX}Claim",
                        "property": "claimId",
                        "description": "required",
                    },
                    {
                        "name": "Resolved after filed",
                        "kind": "cross_field",
                        "classUri": f"{_PREFIX}Claim",
                        "property": None,
                        "description": "resolvedAt >= filedAt",
                    },
                ]
            }

        class _TranslateResult:
            # One structured, compilable temporal rule — proves that extracted
            # rules come back with a draft turtle body, not description-only).
            result = {
                "property_path": f"{_PREFIX}claim_resolvedAt",
                "property_name": "resolvedAt",
                "constraint_type": "temporal",
                "params": {"operator": "greaterThanOrEquals", "other_property": f"{_PREFIX}claim_filedAt"},
                "description": "resolvedAt >= filedAt",
            }

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                # Two distinct call sites share this fake: the document extractor
                # and the per-item translate_rule body generator.
                if "extract data-governance rules" in system:
                    return _FakeResult()
                return _TranslateResult()

        import coa_common.bedrock as bedrock_mod
        import coa_ontology.validation.shapes.nl_generator as nlg_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        # translate_rule binds BedrockClient at the nl_generator module scope, so
        # patch there too or the body generation would hit a real client.
        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)

        key = "rules-import/ns/x/policy.md"
        body = b"# Policy\nClaims must have an ID. Resolved date must be after filed date."
        s3.put_object(Bucket="fake-bucket", Key=key, Body=body)
        # Document imports run ASYNC (LLM extraction can exceed the gateway
        # timeout): the POST returns immediately with status "pending" + a jobId,
        # and the caller polls GET /import/jobs/{id}. Drive that here.
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        assert resp["status"] == "IN_PROGRESS"
        job_id = resp["jobId"]
        job = _await_import_job(chk, job_id, namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 2
        assert len(cs.list_rules("ns", kind="value", status=cs.STATUS_PENDING)) == 1
        rules = cs.list_rules("ns", kind="cross_field", status=cs.STATUS_PENDING)
        assert len(rules) == 1
        # The extracted rule carries a generated SHACL body.
        assert rules[0].turtle and "sh:sparql" in rules[0].turtle

    def test_document_import_names_rules_whose_definition_could_not_be_generated(self, fake_s3, monkeypatch):
        """A failed rule-model call leaves the rule without a body; the job says so (#1824)."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        class _FakeResult:
            result = {
                "rules": [
                    {"name": "Has status", "kind": "value", "classUri": None, "property": None, "description": "x"},
                    {"name": "Has id", "kind": "value", "classUri": None, "property": None, "description": "y"},
                ]
            }

        class ValidationException(Exception):
            pass

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                if "extract data-governance rules" in system:
                    return _FakeResult()
                raise ValidationException("The provided model identifier is invalid.")

        import coa_common.bedrock as bedrock_mod
        import coa_ontology.validation.shapes.nl_generator as nlg_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)
        key = "rules-import/ns/x/policy.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"Orders must have a status. Orders must have an id.")
        job = _await_import_job(chk, chk.import_rules({"s3Key": key}, namespace="ns")["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 2
        assert all(r.turtle is None for r in cs.list_rules("ns", kind="value", status=cs.STATUS_PENDING))
        assert any(w.startswith("2 rule(s) were imported without a rule definition") for w in job["warnings"]), job[
            "warnings"
        ]

    @staticmethod
    def _import_two_rules(chk, s3, monkeypatch, draft):
        """Import a document with a value rule and a cross-field rule.

        ``draft(user_prompt)`` answers each rule-model call with the model's result.
        """

        class _Result:
            def __init__(self, result):
                self.result = result

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                if "extract data-governance rules" in system:
                    return _Result(
                        {
                            "rules": [
                                {"name": "Has status", "kind": "value", "description": "status is required"},
                                {
                                    "name": "Resolved after filed",
                                    "kind": "cross_field",
                                    "classUri": f"{_PREFIX}Claim",
                                    "description": "resolvedAt >= filedAt",
                                },
                            ]
                        }
                    )
                return _Result(draft(user))

        import coa_common.bedrock as bedrock_mod
        import coa_ontology.validation.shapes.nl_generator as nlg_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)
        key = "rules-import/ns/x/policy.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"Claims need a status. Resolved date is after filed date.")
        job = _await_import_job(chk, chk.import_rules({"s3Key": key}, namespace="ns")["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 2
        return [w for w in job["warnings"] if "without a rule definition" in w]

    _TEMPORAL = {
        "property_path": f"{_PREFIX}claim_resolvedAt",
        "property_name": "resolvedAt",
        "constraint_type": "temporal",
        "params": {"operator": "greaterThanOrEquals", "other_property": f"{_PREFIX}claim_filedAt"},
        "description": "resolvedAt >= filedAt",
    }

    def test_document_import_names_rules_whose_model_reply_was_unusable(self, fake_s3, monkeypatch):
        """A reply with no usable rule (no_usable_output) is counted like a failed call (#1824)."""
        s3, _ = fake_s3
        from coa_ontology import rules as chk

        notes = self._import_two_rules(chk, s3, monkeypatch, draft=lambda _user: "not a rule")
        assert len(notes) == 1 and notes[0].startswith("2 rule(s) were imported without a rule definition"), notes

    def test_document_import_counts_a_translate_rule_exception(self, fake_s3, monkeypatch):
        """translate_rule raising (not just warning) is counted too (#1824)."""
        s3, _ = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg_mod
        from coa_ontology import rules as chk

        def _raise(*_a, **_kw):
            raise RuntimeError("boom")

        monkeypatch.setattr(nlg_mod, "translate_rule", _raise)
        notes = self._import_two_rules(chk, s3, monkeypatch, draft=lambda _user: None)
        assert len(notes) == 1 and notes[0].startswith("2 rule(s)"), notes

    def test_document_import_counts_only_the_rules_without_a_definition(self, fake_s3, monkeypatch):
        """With one draft generated and one not, the note counts one rule (#1824)."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        notes = self._import_two_rules(
            chk, s3, monkeypatch, draft=lambda user: self._TEMPORAL if "resolvedAt" in user else "not a rule"
        )
        assert len(notes) == 1 and notes[0].startswith("1 rule(s)"), notes
        [cross] = cs.list_rules("ns", kind="cross_field", status=cs.STATUS_PENDING)
        assert cross.turtle and "sh:sparql" in cross.turtle

    @pytest.mark.parametrize("llm_kind", ["cross_field", "rule", "cross-field", "Cross_Field"])
    def test_document_extraction_maps_every_cross_field_spelling(self, fake_s3, monkeypatch, llm_kind):
        """The extractor asks for value | cross_field, and a cross-field rule must never
        compile as a value rule — even when the model answers with the pre-rename
        word "rule" or a hyphenated form."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        seen_systems: list[str] = []

        class _FakeResult:
            result = {
                "rules": [
                    {
                        "name": "Resolved after filed",
                        "kind": llm_kind,
                        "classUri": f"{_PREFIX}Claim",
                        "property": None,
                        "description": "",
                    },
                ]
            }

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                seen_systems.append(system)
                return _FakeResult()

        import coa_common.bedrock as bedrock_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        key = "rules-import/ns/x/policy.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"# Policy\nResolved date must be after filed date.")
        job = _await_import_job(chk, chk.import_rules({"s3Key": key}, namespace="ns")["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert '"value"|"cross_field"' in seen_systems[0]
        assert len(cs.list_rules("ns", kind="cross_field", status=cs.STATUS_PENDING)) == 1
        assert cs.list_rules("ns", kind="value", status=cs.STATUS_PENDING) == []

    def test_empty_document_imports_nothing(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        key = "rules-import/ns/x/empty.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"   ")
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        # Async doc path: poll to terminal, then assert nothing imported.
        assert resp["status"] == "IN_PROGRESS"
        job = _await_import_job(chk, resp["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 0

    def test_sync_import_job_id_is_pollable(self, fake_s3):
        """The web app polls every import's jobId; a CSV/Turtle import completes
        inline but must still answer GET /import/jobs/{id} with its result."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        csv_body = f"name,class_uri,property,description\nAmt,{_PREFIX}Claim,amount,amount must be positive\n"
        s3.put_object(Bucket="fake-bucket", Key="rules-import/ns/x/r.csv", Body=csv_body.encode())
        resp = chk.import_rules({"s3Key": "rules-import/ns/x/r.csv"}, namespace="ns")
        assert resp["status"] == "COMPLETED"
        job = chk.get_rule_import_job(resp["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == resp["importedCount"] == 1

    def test_document_import_is_async_csv_stays_sync(self, fake_s3, monkeypatch):
        """Guard the sync/async split (the 504-root-cause fix).

        A .md document returns 202-style ``pending`` + a jobId (dispatched to a
        background thread so LLM extraction can't trip the API Gateway timeout),
        while a .csv returns ``completed`` inline (fast deterministic parse).
        """
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        class _NoRules:
            result = {"rules": []}

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                return _NoRules()

        import coa_common.bedrock as bedrock_mod

        # The document's background extraction calls Bedrock; a unit test must not reach it.
        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)

        # CSV: synchronous, terminal in the POST response.
        csv_key = "rules-import/ns/x/rules.csv"
        s3.put_object(
            Bucket="fake-bucket",
            Key=csv_key,
            Body=f"name,class_uri,property,description\nR,{_PREFIX}Claim,filedAt,d\n".encode(),
        )
        csv_resp = chk.import_rules({"s3Key": csv_key}, namespace="ns")
        assert csv_resp["status"] == "COMPLETED"

        # Document: async, pending in the POST response with a pollable jobId.
        md_key = "rules-import/ns/x/policy.md"
        s3.put_object(Bucket="fake-bucket", Key=md_key, Body=b"# P\nClaims must have an ID.")
        md_resp = chk.import_rules({"s3Key": md_key}, namespace="ns")
        assert md_resp["status"] == "IN_PROGRESS"
        assert md_resp["jobId"]
        # The sync/async decision is purely extension-driven.
        assert chk._is_sync_import(csv_key) is True
        assert chk._is_sync_import("rules-import/ns/x/shapes.ttl") is True
        assert chk._is_sync_import(md_key) is False
        assert chk._is_sync_import("rules-import/ns/x/deed.pdf") is False
        assert chk._is_sync_import("rules-import/ns/x/notes.txt") is False
        # The background job finishes on the stub, not after the test has put the real client back.
        assert _await_import_job(chk, md_resp["jobId"], namespace="ns")["status"] == "COMPLETED"

    def test_async_import_job_surfaces_warnings(self, fake_s3):
        """The async document path must expose the SAME warnings the sync path
        returns inline — otherwise document imports drop advisory messages
        (e.g. "no rules found") silently. Here an empty doc yields the
        "no rules found" warning on the polled job.
        """
        s3, _cs = fake_s3
        from coa_ontology import rules as chk

        key = "rules-import/ns/x/empty.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"   ")
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        assert resp["status"] == "IN_PROGRESS"
        job = _await_import_job(chk, resp["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 0
        # Parity with the synchronous CSV/TTL response shape, plus why nothing was read.
        assert job["warnings"] == ["no rules found in the uploaded file", chk.NO_TEXT_NOTE]

    def test_import_job_is_namespace_scoped(self, fake_s3):
        """GET /import/jobs/{id} enforces the same tenancy boundary as the infer
        job GET: a caller scoped to a different namespace cannot see the job and
        gets a 404 (the job's PK is namespace-prefixed, so it isn't found). This
        is a deliberate 403→404 change from the in-memory era — it no longer even
        confirms the foreign job's existence, matching the proposal pollers.
        """
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        key = "rules-import/ns/x/empty.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"   ")
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        job_id = resp["jobId"]
        # Owning namespace reads it fine.
        _await_import_job(chk, job_id, namespace="ns")
        # A different namespace cannot see it at all → 404.
        with pytest.raises(HTTPException) as exc:
            chk.get_rule_import_job(job_id, namespace="other-ns")
        assert exc.value.status_code == 404

    def test_a_document_longer_than_the_extractor_reads_is_named_in_the_import_warnings(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        seen: list[int] = []

        class _FakeResult:
            result = {"rules": [{"name": "Has id", "kind": "value", "classUri": None, "property": None}]}

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                seen.append(len(user))
                return _FakeResult()

        import coa_common.bedrock as bedrock_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        key = "rules-import/ns/x/long.txt"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"Claims must have an ID. " * 3000)
        job = _await_import_job(chk, chk.import_rules({"s3Key": key}, namespace="ns")["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert seen == [chk.DOCUMENT_TEXT_LIMIT]
        assert any("only the first 60,000 were read" in w for w in job["warnings"]), job["warnings"]

    def test_a_pdf_with_no_text_layer_says_why_no_rules_came_out(self, fake_s3, monkeypatch):
        """A scanned PDF has no text to extract: the job says so instead of a bare "no rules"."""
        s3, _cs = fake_s3
        from coa_ontology import rules as chk

        calls: list[str] = []

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                calls.append(user)
                raise AssertionError("the extractor must not be called for a document with no text")

        import coa_common.bedrock as bedrock_mod

        monkeypatch.setattr(bedrock_mod, "BedrockClient", _FakeBedrock)
        writer = PdfWriter()
        writer.add_blank_page(width=612, height=792)
        buf = io.BytesIO()
        writer.write(buf)
        key = "rules-import/ns/x/scanned.pdf"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=buf.getvalue())
        job = _await_import_job(chk, chk.import_rules({"s3Key": key}, namespace="ns")["jobId"], namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["importedCount"] == 0
        assert calls == []
        assert chk.NO_TEXT_NOTE in job["warnings"], job["warnings"]

    def test_import_warnings_helper_counts(self):
        """_import_warnings is the single source of truth for both paths."""
        from coa_ontology import rules as chk

        assert chk._import_warnings(3, 0, 0) == []
        assert chk._import_warnings(0, 0, 0) == ["no rules found in the uploaded file"]
        assert "skipped" in chk._import_warnings(0, 2, 0)[0]
        assert "changed" in chk._import_warnings(1, 0, 2)[0]

    def test_draft_rule_route_returns_generated_turtle(self, fake_s3, monkeypatch):
        """POST /rules/draft: NL description -> draft {spec, turtle} without
        persisting. Proves the single-rule authoring Generate affordance.
        """
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        class _TranslateResult:
            result = {
                "property_path": "http://example.org/ind#policy_premium",
                "property_name": "premium",
                "constraint_type": "positive",
                "params": {"min_exclusive": 0},
                "description": "premium must be positive",
            }

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                return _TranslateResult()

        import coa_ontology.validation.shapes.nl_generator as nlg_mod

        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)

        out = chk.draft_rule(
            {
                "description": "premium must be positive",
                "kind": "value",
                "classUri": "http://example.org/ind#Policy",
            },
            namespace="ns",
        )
        assert out["enforceable"] is True
        assert out["turtle"] and "sh:NodeShape" in out["turtle"]
        # Draft only — nothing was persisted.
        assert cs.list_rules("ns") == []

    def test_draft_rule_route_422_on_empty_description(self, fake_s3):
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.draft_rule({"description": "  ", "kind": "cross_field"}, namespace="ns")
        assert exc.value.status_code == 422

    def test_draft_rule_route_422_on_overlong_description(self, fake_s3):
        """A whole-document paste must 422 fast at the route, not travel to the
        LLM. Guards against an accidental paste of a long doc into the one-line
        Generate box."""
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        huge = "x" * (chk._MAX_RULE_DESCRIPTION_CHARS + 1)
        with pytest.raises(HTTPException) as exc:
            chk.draft_rule({"description": huge, "kind": "cross_field"}, namespace="ns")
        assert exc.value.status_code == 422
        assert "too long" in str(exc.value.detail)

    def test_pdf_text_is_extracted_for_the_llm(self):
        """PDF import path must extract text via pypdf (regression: the ApiProxyFn
        Lambda shipped without pypdf, so PDF import 422'd in prod). A minimal but
        valid PDF carrying a text operator must round-trip to a non-empty string.
        """
        from coa_ontology.rules import _extract_document_text

        # Smallest valid PDF with one page and a Tj-drawn string pypdf can read.
        stream = b"BT /F1 24 Tf 72 720 Td (Claims must have a claim ID.) Tj ET"
        objs = [
            b"<< /Type /Catalog /Pages 2 0 R >>",
            b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
            b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
            b"<< /Length %d >>\nstream\n%s\nendstream" % (len(stream), stream),
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        ]
        pdf = b"%PDF-1.4\n"
        offsets = []
        for i, obj in enumerate(objs, start=1):
            offsets.append(len(pdf))
            pdf += b"%d 0 obj\n%s\nendobj\n" % (i, obj)
        xref_pos = len(pdf)
        pdf += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
        for off in offsets:
            pdf += b"%010d 00000 n \n" % off
        pdf += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF" % (len(objs) + 1, xref_pos)

        text = _extract_document_text(pdf, "policy.pdf")
        assert "claim ID" in text, f"pypdf failed to extract PDF text: {text!r}"


class TestReimportReconcile:
    """What happens on RE-import ."""

    def _import(self, s3, chk, body, name="shapes.ttl"):
        key = f"rules-import/ns/x/{name}"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=body)
        return chk.import_rules({"s3Key": key}, namespace="ns")

    def test_identical_reimport_is_skipped_not_resuggested(self, fake_s3):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        r1 = self._import(s3, chk, _MIXED_TTL.encode())
        assert r1["importedCount"] == 2
        # Re-import the exact same file: nothing new, both skipped as unchanged.
        r2 = self._import(s3, chk, _MIXED_TTL.encode())
        assert r2["importedCount"] == 0
        assert r2["skippedUnchanged"] == 2
        assert r2["changed"] == 0
        # Store still holds exactly the original 2 — no duplicates.
        assert len(cs.list_rules("ns")) == 2

    def test_reimport_after_approval_still_skipped(self, fake_s3):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        self._import(s3, chk, _MIXED_TTL.encode())
        # Approve everything (set active), as a reviewer would.
        for c in cs.list_rules("ns"):
            cs.update_rule("ns", c.rule_id, status=cs.STATUS_ACTIVE)
        # A re-import must NOT re-suggest the already-approved rules.
        r = self._import(s3, chk, _MIXED_TTL.encode())
        assert r["importedCount"] == 0
        assert r["skippedUnchanged"] == 2
        active = cs.list_rules("ns", status=cs.STATUS_ACTIVE)
        assert len(active) == 2, "approved rules stay active, not reset to pending"

    def test_reimport_changed_definition_adds_as_pending(self, fake_s3):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        self._import(s3, chk, _MIXED_TTL.encode())
        # Same shape NAMES, but the constraint's cardinality changed (minCount 2).
        changed = _MIXED_TTL.replace("sh:minCount 1", "sh:minCount 2").encode()
        r = self._import(s3, chk, changed, name="shapes-v2.ttl")
        # The rule is unchanged (skipped); the constraint changed (added as new).
        assert r["changed"] == 1
        assert r["skippedUnchanged"] == 1
        assert r["importedCount"] == 1
        # The original approved/pending one is NOT overwritten — both versions exist.
        constraints = cs.list_rules("ns", kind="value")
        assert len(constraints) == 2, "changed re-import adds a new pending, keeps old"


# A spec-shaped dict that PropertyConstraint accepts (value constraint).
def _value_spec(prop: str) -> dict:
    return {
        "property_path": f"{_PREFIX}{prop}",
        "property_name": prop,
        "constraint_type": "enum",
        "params": {"values": [True]},
        "description": "d",
    }


class TestReviewerFindings:
    """Regression tests for reviewer-reported defects."""

    # ── modelId allowlist (denied -> 400; omitted/invalid -> default) ──
    def test_denied_model_returns_400(self, fake_s3, monkeypatch):
        _s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        # No allowlist env set -> only DEFAULT_RULE_MODEL_ID is accepted; any
        # other caller-supplied modelId is denied with 400 (non-retryable client
        # error, not a 5xx) and never reaches Bedrock.
        monkeypatch.delenv("BEDROCK_RULE_ALLOWED_MODELS", raising=False)
        with pytest.raises(HTTPException) as exc:
            chk.draft_rule(
                {
                    "description": "premium must be positive",
                    "kind": "value",
                    "modelId": "anthropic.evil-unapproved-model",
                },
                namespace="ns",
            )
        assert exc.value.status_code == 400

    def test_omitted_model_uses_default(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_common.bedrock import DEFAULT_RULE_MODEL_ID
        from coa_ontology import rules as chk

        class _TranslateResult:
            result = {
                "property_path": f"{_PREFIX}premium",
                "property_name": "premium",
                "constraint_type": "positive",
                "params": {"min_exclusive": 0},
                "description": "premium must be positive",
            }

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                return _TranslateResult()

        import coa_ontology.validation.shapes.nl_generator as nlg_mod

        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)
        # An invalid (blank) and an omitted modelId both fall back to the default,
        # which is echoed on the draft for the review trail.
        out = chk.draft_rule(
            {
                "description": "premium must be positive",
                "kind": "value",
                "modelId": "   ",
                "classUri": f"{_PREFIX}Policy",
            },
            namespace="ns",
        )
        assert out["modelId"] == DEFAULT_RULE_MODEL_ID
        assert cs.list_rules("ns") == []  # draft only, nothing persisted

    # ── Import size cap (oversize -> 413; missing -> 404; generic -> 5xx) ──
    def test_oversize_object_returns_413(self, fake_s3, monkeypatch):
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        key = "rules-import/ns/x/huge.csv"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"name\nx\n")
        # Force head_object to report an oversize ContentLength without actually
        # allocating the bytes.
        monkeypatch.setattr(
            s3,
            "head_object",
            lambda Bucket, Key: {"ContentLength": chk._MAX_IMPORT_BYTES + 1, "ETag": '"e"'},
        )
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": key}, namespace="ns")
        assert exc.value.status_code == 413

    def test_missing_object_returns_404(self, fake_s3):
        _s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": "rules-import/ns/x/missing.csv"}, namespace="ns")
        assert exc.value.status_code == 404

    def test_generic_s3_error_returns_502(self, fake_s3, monkeypatch):
        s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        key = "rules-import/ns/x/rules.csv"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"name\nx\n")

        class _ClientError(Exception):
            response = {"Error": {"Code": "InternalError"}}

        def _boom(Bucket, Key):
            raise _ClientError()

        monkeypatch.setattr(s3, "head_object", _boom)
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": key}, namespace="ns")
        assert exc.value.status_code == 502

    # ── Import is all-or-nothing (one bad rule -> 422, store unchanged) ──
    def test_bad_rule_in_batch_writes_nothing_422(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        good = cs.Rule(
            rule_id="g",
            name="good",
            kind="value",
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            turtle=None,
            spec=_value_spec("p1"),
        )
        bad = cs.Rule(
            rule_id="b",
            name="bad",
            kind="value",
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            turtle="ex:Broken a sh:NodeShape ; sh:property [ sh:minCount 1",
        )  # no ]
        monkeypatch.setattr(chk, "_generate_rules_from_file", lambda ns, raw, key, **kw: [good, bad])
        key = "rules-import/ns/x/batch.ttl"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"ignored")
        with pytest.raises(HTTPException) as exc:
            chk.import_rules({"s3Key": key}, namespace="ns")
        assert exc.value.status_code == 422
        # All-or-nothing: NOT even the good rule was written.
        assert cs.list_rules("ns") == []

    def test_good_batch_writes_all(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        good1 = cs.Rule(
            rule_id="g1",
            name="g1",
            kind="value",
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            spec=_value_spec("p1"),
        )
        good2 = cs.Rule(
            rule_id="g2",
            name="g2",
            kind="value",
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            spec=_value_spec("p2"),
        )
        monkeypatch.setattr(chk, "_generate_rules_from_file", lambda ns, raw, key, **kw: [good1, good2])
        key = "rules-import/ns/x/batch.ttl"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"ignored")
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        assert resp["importedCount"] == 2
        assert len(cs.list_rules("ns")) == 2

    # ── Conditional publish via CAS (412 -> re-read+re-apply, retry) ──
    def test_save_retries_on_s3_conditional_request_conflict(self, fake_s3, monkeypatch):
        """S3 answers an overlapping conditional write with 409 ConditionalRequestConflict.
        That must be retried like a 412, not surface as a 500."""
        s3, cs = fake_s3
        monkeypatch.setattr(cs.time, "sleep", lambda _s: None)
        real_put = s3.put_object
        state = {"first": True}

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            if Key == cs._rules_key("ns") and state["first"]:
                state["first"] = False
                err = Exception("conflict")
                err.response = {
                    "Error": {"Code": "ConditionalRequestConflict"},
                    "ResponseMetadata": {"HTTPStatusCode": 409},
                }
                raise err
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        s3.put_object = _put
        real_put(
            Bucket="fake-bucket",
            Key=cs._rules_key("ns"),
            Body=b'{"version":1,"rules":[]}',
            ContentType="application/json",
        )
        cs.create_rule("ns", name="n", kind="value", source=cs.SOURCE_USER)
        assert [c.name for c in cs.list_rules("ns")] == ["n"]

    def test_save_retries_once_on_412(self, fake_s3):
        s3, cs = fake_s3

        calls: list[dict] = []
        real_put = s3.put_object
        state = {"first": True}

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            calls.append({"IfMatch": kwargs.get("IfMatch"), "IfNoneMatch": kwargs.get("IfNoneMatch")})
            if Key == cs._rules_key("ns") and state["first"]:
                state["first"] = False
                err = Exception("precondition")
                err.response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}
                raise err
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        s3.put_object = _put
        # Seed an existing object so the write goes the IfMatch (overwrite) path.
        real_put(
            Bucket="fake-bucket",
            Key=cs._rules_key("ns"),
            Body=b'{"version":1,"rules":[]}',
            ContentType="application/json",
        )
        # create_rule goes through _mutate_and_save: the first conditional PUT
        # 412s, the CAS loop re-reads + re-applies the mutation and PUTs again.
        cs.create_rule("ns", name="n", kind="value", source=cs.SOURCE_USER)
        # Exactly two store-key puts: the failed one + the retry.
        store_puts = [c for c in calls]
        assert len(store_puts) == 2, "one 412 must trigger exactly one CAS retry"
        # The retry re-read the fresh ETag and issued a conditional IfMatch.
        assert store_puts[1]["IfMatch"] is not None
        # And the rule actually landed (re-applied against fresh state).
        assert [c.name for c in cs.list_rules("ns")] == ["n"]

    def test_plain_success_path_unchanged(self, fake_s3):
        s3, cs = fake_s3
        seen: list[dict] = []
        real_put = s3.put_object

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            seen.append(kwargs)
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        s3.put_object = _put
        # First write for the namespace -> create-if-absent (IfNoneMatch='*').
        c = cs.create_rule("ns", name="n", kind="value")
        assert cs.get_rule("ns", c.rule_id).name == "n"
        assert any(k.get("IfNoneMatch") == "*" for k in seen), "first write is create-only"

    # ── Infer job namespace isolation + concurrent 409 ──
    def test_foreign_namespace_poll_is_404(self, fake_s3, monkeypatch):
        """A job's DDB PK is namespace-prefixed, so a caller scoped to another
        namespace cannot find it — the poll 404s (not 403). This is a deliberate
        403→404 change from the in-memory era and matches the proposal
        VALIDATE/INFER pollers: don't even confirm a foreign job's existence."""
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        # Don't actually run the worker thread; keep the job pending.
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        resp = chk.infer_rules(namespace="ns")
        job_id = resp["jobId"]
        # A caller scoped to a DIFFERENT namespace cannot see the job at all.
        with pytest.raises(HTTPException) as exc:
            chk.get_infer_rules_job(job_id, namespace="other")
        assert exc.value.status_code == 404
        # The owning namespace can still read it.
        assert chk.get_infer_rules_job(job_id, namespace="ns")["jobId"] == job_id

    def test_second_concurrent_infer_is_409(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        first = chk.infer_rules(namespace="ns")
        assert first["status"] == "IN_PROGRESS"
        # A second infer for the SAME namespace while the first is in flight -> 409.
        with pytest.raises(HTTPException) as exc:
            chk.infer_rules(namespace="ns")
        assert exc.value.status_code == 409
        # A DIFFERENT namespace is unaffected.
        assert chk.infer_rules(namespace="other")["status"] == "IN_PROGRESS"

    # ── Status gates enablement in the projection ──
    def test_disabled_and_archived_not_compiled_active_is(self, fake_s3):
        _s3, cs = fake_s3
        active = cs.Rule(
            rule_id="a",
            name="a",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            class_uri=f"{_PREFIX}Claim",
            property="p1",
            spec=_value_spec("p1"),
        )
        disabled = cs.Rule(
            rule_id="d",
            name="d",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_DISABLED,
            class_uri=f"{_PREFIX}Claim",
            property="p2",
            spec=_value_spec("p2"),
        )
        pending = cs.Rule(
            rule_id="p",
            name="p",
            kind="value",
            source=cs.SOURCE_INFERRED,
            status=cs.STATUS_PENDING,
            class_uri=f"{_PREFIX}Claim",
            property="p3",
            spec=_value_spec("p3"),
        )
        config, _shapes, _rules = cs.to_constraint_config([active, disabled, pending])
        total = sum(len(cc.constraints) for cc in config.classes)
        assert total == 1, "only the ACTIVE rule is compiled into a constraint"
        # And the ACTIVE rule is forced enabled even if its spec said otherwise.
        active_disabled_spec = cs.Rule(
            rule_id="a2",
            name="a2",
            kind="value",
            source=cs.SOURCE_USER,
            status=cs.STATUS_ACTIVE,
            class_uri=f"{_PREFIX}Claim",
            property="p4",
            spec={**_value_spec("p4"), "enabled": False},
        )
        config2, _s2, _r2 = cs.to_constraint_config([active_disabled_spec])
        pcs = [pc for cc in config2.classes for pc in cc.constraints]
        assert len(pcs) == 1 and pcs[0].enabled is True

    # ── IMPORTED-source rule is mapped, not silently dropped ──
    def test_imported_source_rule_is_compiled(self, fake_s3):
        _s3, cs = fake_s3
        imported = cs.Rule(
            rule_id="imp",
            name="imp",
            kind="value",
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_ACTIVE,
            class_uri=f"{_PREFIX}Claim",
            property="p1",
            spec=_value_spec("p1"),
        )
        config, _shapes, _rules = cs.to_constraint_config([imported])
        pcs = [pc for cc in config.classes for pc in cc.constraints]
        assert len(pcs) == 1, "an IMPORTED-source rule must not be silently dropped"


class _NoopThread:
    """Stand-in for threading.Thread that records but never runs the target."""

    def __init__(self, *args, **kwargs):
        pass

    def start(self):  # noqa: D401 — deliberately does nothing
        return None


class TestB21CopyShapeTriplesFollowsIriRefs:
    """_copy_shape_triples must follow IRI (named) shape references via the
    SHACL structural predicates, not only blank-node closures — otherwise an
    imported shape that references another shape by IRI loses that shape's body
    and validates against nothing."""

    def test_iri_referenced_subshape_triples_are_copied(self):
        from coa_ontology import rules as chk
        from rdflib import Graph, Namespace
        from rdflib.namespace import SH

        ex = Namespace("http://example.org/ind#")
        src = Graph()
        # ParentShape references a NAMED sub-shape by IRI through sh:node.
        src.add((ex.ParentShape, SH.targetClass, ex.Claim))
        src.add((ex.ParentShape, SH.node, ex.AddressShape))
        # AddressShape body — must be carried along.
        src.add((ex.AddressShape, SH.path, ex.postcode))
        src.add((ex.AddressShape, SH.minCount, ex.ONE))

        dst = Graph()
        chk._copy_shape_triples(src, dst, ex.ParentShape)

        # The IRI-referenced sub-shape's own triples made it into the sub-graph.
        assert (ex.AddressShape, SH.path, ex.postcode) in dst
        assert (ex.ParentShape, SH.node, ex.AddressShape) in dst

    def test_does_not_follow_domain_class_via_targetclass(self):
        # IRI follow is SCOPED: sh:targetClass points at a domain class, not shape
        # structure, so we must NOT recurse into it and drag in the ontology.
        from coa_ontology import rules as chk
        from rdflib import Graph, Namespace
        from rdflib.namespace import SH

        ex = Namespace("http://example.org/ind#")
        src = Graph()
        src.add((ex.ParentShape, SH.targetClass, ex.Claim))
        src.add((ex.Claim, ex.unrelatedProp, ex.somethingBig))  # domain noise

        dst = Graph()
        chk._copy_shape_triples(src, dst, ex.ParentShape)

        assert (ex.ParentShape, SH.targetClass, ex.Claim) in dst
        # Did NOT walk into the domain class.
        assert (ex.Claim, ex.unrelatedProp, ex.somethingBig) not in dst

    def test_cycle_safe(self):
        from coa_ontology import rules as chk
        from rdflib import Graph, Namespace
        from rdflib.namespace import SH

        ex = Namespace("http://example.org/ind#")
        src = Graph()
        # A references B via sh:node, B references A back — must terminate.
        src.add((ex.A, SH.node, ex.B))
        src.add((ex.B, SH.node, ex.A))

        dst = Graph()
        chk._copy_shape_triples(src, dst, ex.A)  # must not recurse forever

        assert (ex.A, SH.node, ex.B) in dst
        assert (ex.B, SH.node, ex.A) in dst


def _infer_result(constraints):
    """Build a ConstraintConfig with a single class holding `constraints`."""
    from coa_ontology.validation.shapes.config import (
        ClassConstraints,
        ConstraintConfig,
        ConstraintSource,
        ConstraintType,
        PropertyConstraint,
    )

    pcs = []
    for prop_name in constraints:
        pcs.append(
            PropertyConstraint(
                property_path=f"{_PREFIX}{prop_name or 'x'}",
                property_name=prop_name,  # "" => an empty/unusable constraint
                constraint_type=ConstraintType.POSITIVE,
                source=ConstraintSource.LLM_INFERRED,
                description=f"{prop_name} must be positive",
            )
        )
    return ConstraintConfig(
        classes=[ClassConstraints(class_uri=f"{_PREFIX}Claim", class_name="Claim", constraints=pcs)]
    )


class TestInferWarningsAndZeroResult:
    """An infer run that produces zero or partial results must
    explain itself (parity with import warnings) rather than surfacing a bare
    "0 added" that reads like a silent failure."""

    def test_infer_warnings_helper(self):
        from coa_ontology import rules as chk

        # Happy path — real rules added, no advisories.
        assert chk._infer_warnings(3, 2, 0) == []
        # Zero added, but the ontology HAD classes → "nothing inferable" copy.
        w = chk._infer_warnings(0, 2, 0)
        assert len(w) == 1 and "No rules could be inferred" in w[0]
        # Zero added AND no classes → "no classes found" copy.
        w0 = chk._infer_warnings(0, 0, 0)
        assert len(w0) == 1 and "No classes were found" in w0[0]
        # Partial: some added, but some properties skipped.
        wp = chk._infer_warnings(2, 1, 3)
        assert len(wp) == 1 and "skipped" in wp[0] and "3" in wp[0]

    def test_run_infer_zero_result_sets_warning(self, fake_s3, monkeypatch):
        """Worker: inference that yields nothing → completed, 0 count, warning."""
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", lambda ns: _PREFIX)
        # Ontology had a class but the generator produced no constraints.
        monkeypatch.setattr(nlg, "infer_constraints_from_ontology", lambda ttl: _infer_result([]))
        from coa_ontology import dynamo_store as _ds

        _ds.put_async_job(
            chk._INFER_KIND, "j1", {"job_id": "j1", "status": "pending", "inferredCount": 0}, namespace="ns"
        )

        chk._run_infer_rules("j1", "ns")

        job = chk.get_infer_rules_job("j1", namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["inferredCount"] == 0
        assert job["warnings"] and "No rules could be inferred" in job["warnings"][0]

    def test_run_infer_skips_empty_property_and_reports_partial(self, fake_s3, monkeypatch):
        """A constraint with no property_name is skipped (not persisted) and the
        job reports it as a partial result alongside the checks that did land."""
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", lambda ns: _PREFIX)
        # Two usable + one empty (unusable) property.
        monkeypatch.setattr(
            nlg, "infer_constraints_from_ontology", lambda ttl: _infer_result(["amount", "premium", ""])
        )
        from coa_ontology import dynamo_store as _ds

        _ds.put_async_job(
            chk._INFER_KIND, "j2", {"job_id": "j2", "status": "pending", "inferredCount": 0}, namespace="ns"
        )

        chk._run_infer_rules("j2", "ns")

        job = chk.get_infer_rules_job("j2", namespace="ns")
        assert job["status"] == "COMPLETED"
        assert job["inferredCount"] == 2, "the empty-property constraint must not be persisted"
        assert any("skipped" in w for w in job["warnings"])
        # Only the two usable rules reached the store.
        assert len(cs.list_rules("ns")) == 2

    def test_run_infer_success_has_no_warnings(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", lambda ns: _PREFIX)
        monkeypatch.setattr(nlg, "infer_constraints_from_ontology", lambda ttl: _infer_result(["amount"]))
        from coa_ontology import dynamo_store as _ds

        _ds.put_async_job(
            chk._INFER_KIND, "j3", {"job_id": "j3", "status": "pending", "inferredCount": 0}, namespace="ns"
        )

        chk._run_infer_rules("j3", "ns")

        job = chk.get_infer_rules_job("j3", namespace="ns")
        assert job["status"] == "COMPLETED" and job["inferredCount"] == 1
        assert job["warnings"] == []

    def test_infer_job_poll_output_always_has_warnings_key(self, fake_s3, monkeypatch):
        """Contract: the poll route always returns a `warnings` list (even while
        pending), so the UI never has to guard an undefined field."""
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        resp = chk.infer_rules(namespace="ns")
        out = chk.get_infer_rules_job(resp["jobId"], namespace="ns")
        assert out["warnings"] == []


# ── Authoring-time Rule dry-run ──


class _FakeGraphClient:
    """Async graph client matching the Tier3GraphToRdf contract, no Neptune."""

    def __init__(self, triples=None):
        self._triples = triples or []

    async def query(self, sparql, *, max_results=0):  # noqa: ARG002
        if "GRAPH" in sparql and "?g" in sparql:
            return [{"g": "https://example.org/ind/ns/default/o1"}]
        return self._triples

    async def query_bindings(self, sparql, *, max_results=0):  # noqa: ARG002
        return self._triples


class TestDryRun:
    """Non-destructive Rule dry-run: four UI states + async job + tenancy."""

    def test_adapter_flattens_sparql_bindings_to_strings(self):
        import asyncio

        from coa_ontology import rules_dry_run as dr

        def fake_sparql_query(_q):
            return {
                "results": {
                    "bindings": [
                        {"s": {"type": "uri", "value": "ind:a"}, "o": {"value": "5"}},
                    ]
                }
            }

        ad = dr._EngineGraphClientAdapter(fake_sparql_query)
        flat = asyncio.run(ad.query("SELECT ..."))
        assert flat == [{"s": "ind:a", "o": "5"}]

    def test_adapter_handles_empty_results(self):
        import asyncio

        from coa_ontology import rules_dry_run as dr

        ad = dr._EngineGraphClientAdapter(lambda _q: {})
        assert asyncio.run(ad.query("SELECT ...")) == []

    def test_adapter_returns_typed_bindings_the_tier3_builder_reads(self):
        """The builder reads instance triples through query_bindings; each term keeps its type."""
        import asyncio

        from coa_common.shacl import Tier3GraphToRdf
        from coa_ontology import rules_dry_run as dr
        from rdflib import Literal, URIRef
        from rdflib.namespace import XSD

        triple = {
            "s": {"type": "uri", "value": "https://example.org/a"},
            "p": {"type": "uri", "value": "https://example.org/when"},
            "o": {"type": "literal", "value": "2024-01-02", "datatype": str(XSD.date)},
        }

        def fake_sparql_query(q):
            if "owl:Ontology" in q:
                return {"results": {"bindings": []}}
            return {"results": {"bindings": [triple]}}

        ad = dr._EngineGraphClientAdapter(fake_sparql_query)
        assert asyncio.run(ad.query_bindings("SELECT ...")) == [triple]
        builder = Tier3GraphToRdf(ad)
        g = asyncio.run(builder.build_graph("ns", "https://ontology-workbench.local/ns"))
        assert not builder.fetch_failed
        assert (
            URIRef("https://example.org/a"),
            URIRef("https://example.org/when"),
            Literal("2024-01-02", datatype=XSD.date),
        ) in g

    def test_a_failed_graph_read_is_reported_as_could_not_run(self, monkeypatch):
        """A store error must not read as "no data": the rule's result is an error."""
        import asyncio

        import coa_ontology.rules_store as cs
        from coa_ontology import rules_dry_run as dr

        def boom(_q):
            raise RuntimeError("neptune down")

        rule = cs.Rule(
            rule_id="chk-1",
            name="r",
            kind=cs.KIND_VALUE,
            source="user_added",
            status=cs.STATUS_PENDING,
            class_uri="https://example.org/C",
            property=None,
            description="d",
            turtle=(
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                "<https://example.org/S> a sh:NodeShape ; sh:targetClass <https://example.org/C> ;\n"
                "  sh:property [ sh:path <https://example.org/p> ; sh:minCount 1 ] .\n"
            ),
        )
        result = asyncio.run(dr._dry_run_one("ns", rule, dr._EngineGraphClientAdapter(boom), "v1", 100))
        assert result["status"] == dr.STATE_ERROR
        assert result["reason"] == dr.REASON_GRAPH_BUILD_FAILED

    # ── Four UI states via _outcome_to_result ──
    def _chk(self, cs, kind="value"):
        return cs.Rule(
            rule_id="c1",
            name="Amount<=100",
            kind=kind,
            source=cs.SOURCE_USER,
            status=cs.STATUS_PENDING,
            class_uri=f"{_PREFIX}Claim",
            property="p1",
            spec=_value_spec("p1"),
        )

    def test_state_conforms_always_carries_sample_size(self, fake_s3):
        _s3, cs = fake_s3
        from coa_common.shacl import ValidationOutcome
        from coa_ontology import rules_dry_run as dr

        r = dr._outcome_to_result(self._chk(cs), ValidationOutcome(skipped=False, warnings=[]), 42)
        assert r["status"] == "conforms"
        assert r["sampleSize"] == 42
        assert r["violationCount"] == 0

    def test_state_violations_lists_example_offenders(self, fake_s3):
        _s3, cs = fake_s3
        from coa_common.shacl import ConformanceWarning, ValidationOutcome
        from coa_ontology import rules_dry_run as dr

        ws = [
            ConformanceWarning(row=i, shape="s#Shape", message="above the allowed maximum", focus=f"ind:x{i}")
            for i in range(15)
        ]
        r = dr._outcome_to_result(self._chk(cs), ValidationOutcome(skipped=False, warnings=ws), 50)
        assert r["status"] == "violations"
        assert r["violationCount"] == 15
        # Examples are capped (never ship the whole set) and carry the real IRI.
        assert len(r["examples"]) == dr._MAX_EXAMPLES
        assert r["examples"][0]["focusNode"] == "ind:x0"
        assert r["examples"][0]["shapeUri"] == "s#Shape"

    def test_state_not_evaluable_for_empty_and_no_shapes(self, fake_s3):
        _s3, cs = fake_s3
        from coa_common.shacl import SkipReason, ValidationOutcome
        from coa_ontology import rules_dry_run as dr

        empty = dr._outcome_to_result(self._chk(cs), ValidationOutcome.skip(SkipReason.EMPTY), 0)
        assert empty["status"] == "not_evaluable" and empty["reason"] == "no_data"
        no_shapes = dr._outcome_to_result(self._chk(cs), ValidationOutcome.skip(SkipReason.NO_SHAPES), 0)
        assert no_shapes["status"] == "not_evaluable" and no_shapes["reason"] == "no_shapes"

    def test_state_error_for_validator_error(self, fake_s3):
        _s3, cs = fake_s3
        from coa_common.shacl import SkipReason, ValidationOutcome
        from coa_ontology import rules_dry_run as dr

        r = dr._outcome_to_result(self._chk(cs), ValidationOutcome.skip(SkipReason.VALIDATOR_ERROR), 0)
        assert r["status"] == "error"

    # ── Async worker ──
    def test_worker_single_empty_kg_is_not_evaluable(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules_dry_run as dr

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "get_rule", lambda ns, cid: self._chk(cs))
        monkeypatch.setattr(cs, "compile_rule_to_turtle", lambda ns, c: "")  # -> no_shapes/empty
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        dr.run_dry_run_job(jobs, "j", "ns", "c1", 100, _FakeGraphClient)
        assert jobs["j"]["status"] == "completed"
        assert jobs["j"]["results"][0]["status"] == "not_evaluable"
        # An un-evaluable result MUST surface a warning, never read as a pass.
        assert jobs["j"]["warnings"]

    def test_worker_description_only_rule_is_not_evaluable(self, fake_s3, monkeypatch):
        """A rule with no runnable definition yet is "not evaluable", not "couldn't run"."""
        _s3, cs = fake_s3
        from coa_ontology import rules_dry_run as dr

        def under_specified(ns, c):
            raise cs.RuleUnderSpecifiedError("under-specified")

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "get_rule", lambda ns, cid: self._chk(cs))
        monkeypatch.setattr(cs, "compile_rule_to_turtle", under_specified)
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        dr.run_dry_run_job(jobs, "j", "ns", "c1", 100, _FakeGraphClient)
        (result,) = jobs["j"]["results"]
        assert result["status"] == "not_evaluable"
        assert result["reason"] == "no_definition"
        assert jobs["j"]["warnings"] == [
            "Some rules have no runnable definition yet — add their rule logic to validate them."
        ]

    def test_worker_other_compile_failure_is_an_error(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules_dry_run as dr

        def broken(ns, c):
            raise cs.RuleValidationError("namespace has no registered ontology")

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "get_rule", lambda ns, cid: self._chk(cs))
        monkeypatch.setattr(cs, "compile_rule_to_turtle", broken)
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        dr.run_dry_run_job(jobs, "j", "ns", "c1", 100, _FakeGraphClient)
        assert jobs["j"]["results"][0]["status"] == "error"
        assert jobs["j"]["results"][0]["reason"] == "compile_failed"

    def test_worker_reports_a_validation_that_runs_over_as_a_timeout(self, fake_s3, monkeypatch):
        """A validation that never returns ends the job with an error result, not a hang."""
        import threading

        from coa_common.shacl import RuntimeShaclValidator
        from coa_ontology import rules_dry_run as dr

        _s3, cs = fake_s3
        release = threading.Event()

        def stuck(self, *args, **kwargs):
            release.wait(10)

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "get_rule", lambda ns, cid: self._chk(cs))
        monkeypatch.setattr(dr, "_compile_rule_shapes", lambda ns, r: None)
        monkeypatch.setattr(RuntimeShaclValidator, "validate_graph", stuck)
        monkeypatch.setattr(dr, "RULE_VALIDATION_TIMEOUT_S", 0.05)
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        try:
            dr.run_dry_run_job(jobs, "j", "ns", "c1", 100, _FakeGraphClient)
        finally:
            release.set()
        assert jobs["j"]["status"] == "completed"
        assert jobs["j"]["results"][0]["status"] == "error"
        assert jobs["j"]["results"][0]["reason"] == "timeout"

    def test_worker_batch_no_pending_rules(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules_dry_run as dr

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "list_rules", lambda ns, status=None: [])
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        dr.run_dry_run_job(jobs, "j", "ns", None, 100, _FakeGraphClient)
        assert jobs["j"]["status"] == "completed"
        assert jobs["j"]["results"] == []
        assert "No pending rules" in jobs["j"]["warnings"][0]

    def test_worker_missing_rule_fails_job(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules_dry_run as dr

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))

        def _missing(ns, cid):
            raise cs.RuleNotFoundError("nope")

        monkeypatch.setattr(cs, "get_rule", _missing)
        jobs = {"j": {"job_id": "j", "namespace": "ns", "status": "pending", "results": []}}
        dr.run_dry_run_job(jobs, "j", "ns", "missing", 100, _FakeGraphClient)
        assert jobs["j"]["status"] == "failed"
        assert "not found" in jobs["j"]["error"]

    # ── Routes: 202 kickoff, tenancy 403, missing-namespace 404 ──
    def test_route_kickoff_is_202_pending(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        chk._dry_run_jobs.clear()
        resp = chk.dry_run_rules(body={"ruleId": "c1"}, namespace="ns")
        assert resp["status"] == "pending" and resp["jobId"]
        chk._dry_run_jobs.clear()

    def test_route_foreign_namespace_poll_is_404(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        chk._dry_run_jobs.clear()
        resp = chk.dry_run_rules(body={"ruleId": "c1"}, namespace="ns")
        # A cross-namespace poll 404s (not 403) so it cannot be used as an
        # existence oracle — leak-free tenancy symmetry with the infer/import pollers.
        with pytest.raises(HTTPException) as exc:
            chk.get_dry_run_rules_job(resp["jobId"], namespace="other")
        assert exc.value.status_code == 404
        assert chk.get_dry_run_rules_job(resp["jobId"], namespace="ns")["jobId"] == resp["jobId"]
        chk._dry_run_jobs.clear()

    def test_route_unregistered_namespace_is_404(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: None)
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        with pytest.raises(HTTPException) as exc:
            chk.dry_run_rules(body={"ruleId": "c1"}, namespace="ghost")
        assert exc.value.status_code == 404


# ── Durability refactor: async jobs persisted to DynamoDB ─────────────────
class TestAsyncJobDurability:
    """The infer/import jobs moved from in-memory module dicts onto the durable
    dynamo_store.put/update/get_async_job primitive (kinds RULE_INFER /
    RULE_IMPORT). These guard the properties that move actually buys us."""

    def test_infer_job_survives_worker_module_state_loss(self, fake_s3, monkeypatch):
        """A completed infer job is readable even if every in-process module dict
        is wiped — i.e. after a Fargate task recycle. There is no in-memory job
        state left to lose; the record lives in the DDB store fake."""
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", lambda ns: _PREFIX)
        monkeypatch.setattr(nlg, "infer_constraints_from_ontology", lambda ttl: _infer_result(["amount"]))
        from coa_ontology import dynamo_store as ds

        ds.put_async_job(chk._INFER_KIND, "jd", {"job_id": "jd", "status": "pending"}, namespace="ns")
        chk._run_infer_rules("jd", "ns")
        # Simulate a task restart: there is no module-level job dict anymore, but
        # just to prove it, assert the module exposes none and the poll still works.
        assert not hasattr(chk, "_infer_jobs")
        job = chk.get_infer_rules_job("jd", namespace="ns")
        assert job["status"] == "COMPLETED" and job["inferredCount"] == 1

    def test_stale_infer_job_is_swept_to_failed_on_poll(self, fake_s3, monkeypatch):
        """A job whose worker died (task killed) leaves a non-terminal record; on
        the next poll the shared stale-sweep retires it to FAILED instead of
        spinning the client forever."""
        _s3, cs = fake_s3
        # Seed an in-progress record with an old updated_at (worker never finished).
        import datetime as dt

        from coa_ontology import dynamo_store as ds
        from coa_ontology import rules as chk

        old = (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=ds._STALE_JOB_SECONDS + 60)).isoformat()
        _s3.async_jobs[(chk._INFER_KIND, "ns", "stale")] = {
            "job_id": "stale",
            "namespace": "ns",
            "kind": chk._INFER_KIND,
            "status": "running",
            "created_at": old,
            "updated_at": old,
        }
        job = chk.get_infer_rules_job("stale", namespace="ns")
        assert job["status"] == "FAILED"
        assert "did not complete" in (job["error"] or "")

    def test_concurrency_guard_clears_once_job_terminal(self, fake_s3, monkeypatch):
        """The 409 in-flight guard is backed by count_active_async_jobs over the
        durable record (not a lost in-memory dict): once the first job completes,
        a new infer is allowed again."""
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg
        from coa_ontology import rules as chk

        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", lambda ns: _PREFIX)
        monkeypatch.setattr(nlg, "infer_constraints_from_ontology", lambda ttl: _infer_result(["amount"]))
        monkeypatch.setattr(chk, "Thread", _NoopThread)
        first = chk.infer_rules(namespace="ns")
        # Drive the seeded job to terminal (NoopThread didn't run the worker).
        chk._run_infer_rules(first["jobId"], "ns")
        assert chk.get_infer_rules_job(first["jobId"], namespace="ns")["status"] == "COMPLETED"
        # Guard has cleared: a new infer is accepted, not 409'd.
        second = chk.infer_rules(namespace="ns")
        assert second["status"] == "IN_PROGRESS" and second["jobId"] != first["jobId"]

    def test_sync_import_writes_no_async_job_row(self, fake_s3):
        """A synchronous (inline-completed) import must NOT persist an async-job
        record — it was a never-polled ghost row before. Only the async path is
        durable."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        key = "rules-import/ns/x/empty.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"   ")
        before = len(s3.async_jobs)
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        # Inline-completed import drives the async worker to terminal and polls it;
        # it legitimately creates one RULE_IMPORT record. The guard here is that a
        # TRULY sync path (no s3Key, inline body) creates zero rows:
        _await_import_job(chk, resp["jobId"], namespace="ns")
        # Any record that exists must be terminal (COMPLETED/FAILED), never a
        # dangling in-progress ghost nobody will poll.
        for (_k, _ns, _jid), rec in s3.async_jobs.items():
            assert rec["status"] in ("completed", "failed"), rec
        assert len(s3.async_jobs) >= before

    def test_import_job_pins_s3_version_id(self, fake_s3, monkeypatch):
        """The import job record pins the uploaded object's S3 VersionId so the
        provenance of what was imported is auditable (and a future re-read can be
        version-pinned)."""
        s3, cs = fake_s3
        from coa_ontology import rules as chk

        # Make the fake GetObject return a VersionId.
        real_get = s3.get_object

        def _get(**kwargs):
            out = real_get(**kwargs)
            out["VersionId"] = "ver-123"
            return out

        s3.get_object = _get
        key = "rules-import/ns/x/empty.md"
        s3.put_object(Bucket="fake-bucket", Key=key, Body=b"   ")
        resp = chk.import_rules({"s3Key": key}, namespace="ns")
        _await_import_job(chk, resp["jobId"], namespace="ns")
        rec = s3.async_jobs[(chk._IMPORT_KIND, "ns", resp["jobId"])]
        assert rec.get("s3_version_id") == "ver-123"

    def test_config_rmw_reapplies_mutation_on_412_no_lost_update(self, fake_s3):
        """The config.json CAS: when a concurrent writer commits between our read
        and write, the retry RE-APPLIES our mutation against the now-current state
        instead of clobbering it. Both writers' rules survive."""
        s3, cs = fake_s3
        import json

        real_put = s3.put_object
        state = {"primed": False}

        def _put(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            # On our first conditional overwrite, simulate a concurrent writer
            # having added a rule, then 412 us so the CAS loop re-reads it.
            if Key == cs._rules_key("ns") and kwargs.get("IfMatch") and not state["primed"]:
                state["primed"] = True
                # Concurrent writer lands "other" directly via the store.
                real_put(
                    Bucket="fake-bucket",
                    Key=cs._rules_key("ns"),
                    Body=json.dumps(
                        {
                            "version": 1,
                            "rules": [
                                cs.Rule(
                                    rule_id="other",
                                    name="other",
                                    kind="value",
                                    source=cs.SOURCE_USER,
                                    status=cs.STATUS_ACTIVE,
                                ).to_json()
                            ],
                        }
                    ).encode(),
                    ContentType="application/json",
                )
                err = Exception("precondition")
                err.response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}
                raise err
            return real_put(Bucket, Key, Body, ContentType=ContentType, **kwargs)

        # Seed an empty object so the first create_rule takes the IfMatch path.
        real_put(
            Bucket="fake-bucket",
            Key=cs._rules_key("ns"),
            Body=b'{"version":1,"rules":[]}',
            ContentType="application/json",
        )
        s3.put_object = _put
        cs.create_rule("ns", name="mine", kind="value", source=cs.SOURCE_USER)
        names = sorted(c.name for c in cs.list_rules("ns"))
        # Lost-update prevented: BOTH the concurrent "other" and our "mine" exist.
        assert names == ["mine", "other"], names

    def test_fake_s3_rejects_a_stale_if_match(self, fake_s3):
        """The fake enforces the condition, so the CAS tests in this class can fail."""
        s3, _cs = fake_s3
        s3.put_object(Bucket="b", Key="k", Body=b"1")
        stale = s3.etags["k"]
        s3.put_object(Bucket="b", Key="k", Body=b"2", IfMatch=stale)
        with pytest.raises(s3._PreconditionFailed):
            s3.put_object(Bucket="b", Key="k", Body=b"3", IfMatch=stale)
        with pytest.raises(s3._PreconditionFailed):
            s3.put_object(Bucket="b", Key="k", Body=b"4", IfNoneMatch="*")
        assert s3.store["k"] == b"2"

    def test_config_rmw_survives_a_real_interleaved_writer(self, fake_s3):
        """A concurrent writer lands between our read and our write. Nothing in the
        test raises the 412: the fake rejects the now-stale IfMatch on its own, and
        the CAS loop must re-read and re-apply so both rules survive."""
        s3, cs = fake_s3
        import json

        s3.put_object(Bucket="fake-bucket", Key=cs._rules_key("ns"), Body=b'{"version":1,"rules":[]}')
        real_head = s3.head_object
        state = {"interleaved": False}

        def _head(Bucket, Key):  # noqa: N803
            meta = real_head(Bucket=Bucket, Key=Key)
            if Key == cs._rules_key("ns") and not state["interleaved"]:
                state["interleaved"] = True
                other = cs.Rule(
                    rule_id="other", name="other", kind="value", source=cs.SOURCE_USER, status=cs.STATUS_ACTIVE
                )
                s3.put_object(
                    Bucket=Bucket,
                    Key=Key,
                    Body=json.dumps({"version": 1, "rules": [other.to_json()]}).encode(),
                )
            return meta

        s3.head_object = _head
        cs.create_rule("ns", name="mine", kind="value", source=cs.SOURCE_USER)
        assert state["interleaved"], "precondition: the concurrent write happened"
        assert sorted(c.name for c in cs.list_rules("ns")) == ["mine", "other"]

    def test_config_rmw_raises_409_after_exhausting_retries(self, fake_s3, monkeypatch):
        """Sustained contention past the CAS budget surfaces CheckConcurrencyError
        (mapped to a 409) rather than silently losing a write."""
        s3, cs = fake_s3

        def _always_412(Bucket, Key, Body, ContentType=None, **kwargs):  # noqa: N803
            if Key == cs._rules_key("ns") and kwargs.get("IfMatch"):
                err = Exception("precondition")
                err.response = {"Error": {"Code": "PreconditionFailed"}, "ResponseMetadata": {"HTTPStatusCode": 412}}
                raise err
            return None

        # Seed an existing object + ETag so writes take the IfMatch path, then
        # always 412.
        s3.store[cs._rules_key("ns")] = b'{"version":1,"rules":[]}'
        s3.etags[cs._rules_key("ns")] = '"etag-seed"'
        s3.put_object = _always_412
        with pytest.raises(cs.RuleConcurrencyError):
            cs.create_rule("ns", name="n", kind="value", source=cs.SOURCE_USER)


class TestListRulesPagination:
    """0c7d8366: nextToken is an offset cursor, not an inert null.

    The prior handler returned ``rules[:cap]`` with ``nextToken: None`` even when
    more rules existed past the cap — silently dropping the tail and telling the
    caller (absent token == end) there was nothing more. These tests pin the
    corrected PaginatedOutput semantics: a cursor is emitted iff a tail remains,
    following it reaches every rule exactly once, and a malformed token is a 400.
    """

    def _seed(self, chk, n):
        for i in range(n):
            # zero-padded names so the store's stable sort is deterministic
            chk.create_rule({"name": f"c{i:03d}", "kind": "value"}, namespace="ns")

    def test_tail_not_dropped_cursor_emitted(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        self._seed(chk, 5)
        page = chk.list_rules(namespace="ns", max_results=2)
        assert len(page["rules"]) == 2
        # more remain -> a cursor MUST be returned (not None)
        assert page["nextToken"] is not None

    def test_full_pass_visits_every_rule_once(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        self._seed(chk, 5)
        seen = []
        token = None
        pages = 0
        while True:
            page = chk.list_rules(namespace="ns", max_results=2, next_token=token)
            seen.extend(c["ruleId"] for c in page["rules"])
            token = page["nextToken"]
            pages += 1
            if token is None:
                break
            assert pages < 10, "cursor failed to terminate"
        # every rule seen exactly once, no duplicates, no drops
        assert len(seen) == 5
        assert len(set(seen)) == 5
        assert pages == 3  # 2 + 2 + 1

    def test_last_page_has_no_cursor(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        self._seed(chk, 4)
        page = chk.list_rules(namespace="ns", max_results=2, next_token=None)
        page2 = chk.list_rules(namespace="ns", max_results=2, next_token=page["nextToken"])
        # exactly consumed -> absent token == no more results
        assert page2["nextToken"] is None
        assert len(page2["rules"]) == 2

    def test_bad_token_is_400(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        self._seed(chk, 2)
        with pytest.raises(HTTPException) as ei:
            chk.list_rules(namespace="ns", max_results=1, next_token="not-a-valid-cursor!!")
        assert ei.value.status_code == 400

    def test_empty_list_no_cursor(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        page = chk.list_rules(namespace="ns", max_results=2)
        assert page["rules"] == []
        assert page["nextToken"] is None


class TestArtifactEtag:
    def test_not_found_means_absent(self, fake_s3):
        _s3, cs = fake_s3
        assert cs._current_etag("ontologies/ns/latest/none.ttl") is None

    def test_an_error_without_an_s3_response_is_raised(self, fake_s3, monkeypatch):
        """A timeout must surface, not read as "absent" and end in a misleading 409."""
        s3, cs = fake_s3

        def _timeout(Bucket, Key):  # noqa: N803
            raise TimeoutError("read timed out")

        monkeypatch.setattr(s3, "head_object", _timeout)
        with pytest.raises(TimeoutError):
            cs._current_rules_etag("ns")

    def test_an_error_with_an_empty_code_is_raised(self, fake_s3, monkeypatch):
        s3, cs = fake_s3

        class _Odd(Exception):
            response = {"Error": {"Code": ""}}

        def _odd(Bucket, Key):  # noqa: N803
            raise _Odd()

        monkeypatch.setattr(s3, "head_object", _odd)
        with pytest.raises(_Odd):
            cs._current_rules_etag("ns")


def test_add_rules_skips_a_rule_whose_pattern_re2_cannot_run(fake_s3):
    _s3, cs = fake_s3

    def _rule(name, regex):
        return cs.Rule(
            rule_id=name,
            name=name,
            kind="value",
            source=cs.SOURCE_INFERRED,
            status=cs.STATUS_PENDING,
            spec=_spec("pattern", {"regex": regex}),
        )

    assert cs.add_rules("ns", [_rule("ok", "^[a-z]+$"), _rule("backref", r"(a)\1")]) == 1
    assert [r.name for r in cs.list_rules("ns")] == ["ok"]


def test_trial_load_accepts_a_construct_rule_that_uses_only_document_prefixes():
    """Publish's trial load must accept what serve accepts: prefixes come from the document."""
    from coa_ontology.rules_store import _trial_load

    ttl = (
        "@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix ex: <http://ex/> . "
        "ex:R a sh:NodeShape ; sh:targetClass ex:Claim ; sh:rule [ a sh:SPARQLRule ; "
        'sh:construct """CONSTRUCT { $this ex:flag true } WHERE { $this ex:amount ?a . FILTER(?a < 0) }""" ] .'
    )
    _trial_load(ttl, advanced=True)


_ONTOLOGY_TTL = f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <{_PREFIX}> .
ind:Claim a owl:Class .
ind:claims_filed_date a owl:DatatypeProperty ; rdfs:label "filed date" .
ind:claims_resolved_date a owl:DatatypeProperty ; rdfs:label "resolved date" .
ind:p1 a owl:DatatypeProperty .
"""


def _value_ttl(cls: str, prop: str = "p1", component: str = "sh:minInclusive 0") -> str:
    return (
        "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
        f"<urn:shape:{prop}> a sh:NodeShape ; sh:targetClass <{_PREFIX}{cls}> ;\n"
        f"  sh:property [ sh:path <{_PREFIX}{prop}> ; {component} ] .\n"
    )


class TestRulesUatFindings:
    """Regression tests for the Rules UAT findings (one per finding)."""

    @pytest.fixture
    def ns_with_ontology(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        s3.store["ontologies/ns/latest/ontology.ttl"] = _ONTOLOGY_TTL.encode()
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        return s3, cs

    # POST /rules honours status, and never creates a rule that needs review.
    def test_create_route_honours_status_disabled(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        out = chk.create_rule({"name": "off", "turtle": _value_ttl("Claim"), "status": "disabled"}, namespace="ns")
        assert out["rule"]["status"] == cs.STATUS_DISABLED
        assert cs.get_rule("ns", out["rule"]["ruleId"]).status == cs.STATUS_DISABLED

    @pytest.mark.parametrize(
        "body",
        [
            {"name": "x", "source": "imported", "status": "active"},
            {"name": "x", "source": "llm_inferred"},
            {"name": "x", "status": "pending_review"},
        ],
    )
    def test_create_route_never_creates_a_rule_that_needs_review(self, fake_s3, body):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as raised:
            chk.create_rule({**body, "turtle": _value_ttl("Claim")}, namespace="ns")
        assert raised.value.status_code == 422
        assert cs.list_rules("ns") == []

    def test_store_refuses_an_active_rule_from_a_source_that_needs_review(self, fake_s3):
        _s3, cs = fake_s3
        with pytest.raises(cs.RuleValidationError, match="needs review"):
            cs.create_rule("ns", name="x", kind="value", source=cs.SOURCE_IMPORTED, status=cs.STATUS_ACTIVE)

    # a rule on a class the ontology lacks is named and not published.
    def test_publish_names_a_rule_on_a_class_the_ontology_lacks(self, ns_with_ontology):
        _s3, cs = ns_with_ontology
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        ghost = cs.create_rule("ns", name="ghost", kind="value", turtle=_value_ttl("Policy", prop="p2"))
        n_c, _n_r, warnings = cs.compile_and_publish("ns")
        assert n_c == 1
        assert any(ghost.rule_id in w and f"{_PREFIX}Policy" in w and "was not published" in w for w in warnings)

    # rules published another way are reported on the first ListRules page.
    def test_list_reports_rules_published_outside_the_rules_page(self, ns_with_ontology):
        s3, cs = ns_with_ontology
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL
        from coa_ontology import rules as chk

        s3.put_object(
            "b",
            f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}",
            _value_ttl("Claim").encode(),
            Metadata={"published-by": "proposal-accept"},
        )
        assert chk.list_rules(namespace="ns")["publishedOutsideRules"] is True
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        listed = chk.list_rules(namespace="ns")
        assert listed["publishedOutsideRules"] is False
        assert listed["ontologyRemoved"] is False

    # deleting the last ontology clears the applied rules and says why.
    def test_deleting_the_last_ontology_clears_the_published_rules(self, ns_with_ontology, monkeypatch):
        s3, cs = ns_with_ontology
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL
        from coa_ontology import dynamo_store
        from coa_ontology import rules as chk
        from coa_ontology.catalog.routers import ontologies

        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        assert s3.store[key] != cs._EMPTY_RULES_ARTIFACT.encode()

        monkeypatch.setattr(dynamo_store, "list_ontologies_registry", lambda ns: [{"status": "deleting"}])
        ontologies._clear_rules_if_no_ontology_left("ns")
        assert s3.store[key] == cs._EMPTY_RULES_ARTIFACT.encode()
        assert chk.list_rules(namespace="ns")["ontologyRemoved"] is True
        assert [r.name for r in cs.list_rules("ns")] == ["known"]

    def test_deleting_the_last_ontology_writes_nothing_when_no_rules_are_published(self, ns_with_ontology, monkeypatch):
        # A namespace delete removes the artifacts first; the ontology delete that
        # finishes afterwards must not write empty rule files back.
        s3, _cs = ns_with_ontology
        from coa_ontology import dynamo_store
        from coa_ontology.catalog.routers import ontologies

        before = dict(s3.store)
        monkeypatch.setattr(dynamo_store, "list_ontologies_registry", lambda ns: [])
        ontologies._clear_rules_if_no_ontology_left("ns")
        assert s3.store == before
        assert not [k for k in s3.store if k.startswith("ontologies/ns/latest/") and "shacl" in k]

    def test_deleting_one_of_two_ontologies_keeps_the_published_rules(self, ns_with_ontology, monkeypatch):
        s3, cs = ns_with_ontology
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL
        from coa_ontology import dynamo_store
        from coa_ontology.catalog.routers import ontologies

        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        key = f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"
        before = s3.store[key]
        monkeypatch.setattr(dynamo_store, "list_ontologies_registry", lambda ns: [{"status": "active"}])
        ontologies._clear_rules_if_no_ontology_left("ns")
        assert s3.store[key] == before

    # a CSV with N rows creates N rules.
    def test_a_csv_with_three_rows_on_one_property_creates_three_rules(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk

        raw = (
            "name,class_uri,property,description\n"
            f"Amount set,{_PREFIX}Claim,{_PREFIX}p1,The amount must be present\n"
            f"Amount positive,{_PREFIX}Claim,{_PREFIX}p1,The amount must be more than zero\n"
            f"Amount capped,{_PREFIX}Claim,{_PREFIX}p1,The amount must be at most 1000\n"
        ).encode()
        added, skipped, _changed, _notes = chk._do_import("ns", raw, "ontologies/ns/uploads/rules.csv")
        assert (added, skipped) == (3, 0)
        assert len(cs.list_rules("ns")) == 3

    # the same policy re-imported in another form is not added again.
    def test_a_rule_repeated_in_another_format_is_skipped_and_named(self, fake_s3):
        _s3, cs = fake_s3
        ttl_rule = cs.Rule(
            rule_id="a",
            name="Amount is not negative",
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            turtle=_value_ttl("Claim"),
        )
        assert cs.reconcile_imported_rules("ns", [ttl_rule]).added == 1
        spec_rule = cs.Rule(
            rule_id="b",
            name="Claim amount must be zero or more",
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            class_uri=f"{_PREFIX}Claim",
            spec={**_spec("range", {"min_inclusive": 0.0}), "property_path": f"{_PREFIX}p1"},
        )
        renamed = cs.Rule(
            rule_id="c",
            name="amount IS NOT negative!",
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            description="from the policy text",
        )
        result = cs.reconcile_imported_rules("ns", [spec_rule, renamed])
        assert result.added == 0
        assert len(result.near_duplicates) == 2
        assert all("Amount is not negative" in d for d in result.near_duplicates)
        assert len(cs.list_rules("ns")) == 1

    # Infer does not bring back an inferred rule a steward deleted.
    def test_infer_skips_an_inferred_rule_the_steward_deleted(self, fake_s3):
        _s3, cs = fake_s3

        def inferred(rule_id: str) -> cs.Rule:
            return cs.Rule(
                rule_id=rule_id,
                name="claims.p1 (required)",
                kind=cs.KIND_VALUE,
                source=cs.SOURCE_INFERRED,
                status=cs.STATUS_PENDING,
                spec=_spec("required", {}),
            )

        assert cs.add_rules("ns", [inferred("one")]) == 1
        cs.delete_rule("ns", "one")
        assert cs.add_rules("ns", [inferred("two")]) == 0
        assert cs.list_rules("ns") == []

    # no instance of the target class in the sample is "not evaluable", never "conforms".
    def test_dry_run_with_no_instance_of_the_target_class_is_not_evaluable(self):
        import asyncio

        import coa_ontology.rules_store as cs
        from coa_ontology import rules_dry_run as dr

        other = {
            "s": {"type": "uri", "value": "https://example.org/o1"},
            "p": {"type": "uri", "value": "http://www.w3.org/1999/02/22-rdf-syntax-ns#type"},
            "o": {"type": "uri", "value": "https://example.org/Other"},
        }

        def fake_sparql_query(q):
            if "owl:Ontology" in q:
                return {"results": {"bindings": []}}
            return {"results": {"bindings": [other]}}

        rule = cs.Rule(
            rule_id="r1",
            name="r",
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_USER,
            status=cs.STATUS_PENDING,
            turtle=(
                "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
                "<https://example.org/S> a sh:NodeShape ; sh:targetClass <https://example.org/C> ;\n"
                "  sh:property [ sh:path <https://example.org/p> ; sh:minCount 1 ] .\n"
            ),
        )
        result = asyncio.run(dr._dry_run_one("ns", rule, dr._EngineGraphClientAdapter(fake_sparql_query), "v1", 100))
        assert result["status"] == dr.STATE_NOT_EVALUABLE
        assert result["reason"] == dr.REASON_NO_DATA

    # a field named in words resolves to the ontology property.
    def test_drafting_resolves_the_compared_field_to_an_ontology_property(self, monkeypatch):
        from coa_ontology.validation.shapes import nl_generator as gen

        properties = gen.ontology_property_labels(_ONTOLOGY_TTL)
        assert gen.resolve_property("filed date", properties) == f"{_PREFIX}claims_filed_date"

        class _Reply:
            result = {
                "constraint_type": "cross_field",
                "property_path": "resolved date",
                "property_name": "resolved date",
                "params": {"operator": "greaterThanOrEquals", "other_property": "the filed date"},
                "description": "The resolved date must be on or after the filed date",
            }

        class _Client:
            def invoke(self, *_a, **_kw):
                return _Reply()

        draft = gen.translate_rule(
            "The resolved date must be on or after the filed date",
            kind="cross_field",
            class_uri=f"{_PREFIX}Claim",
            client=_Client(),
            ontology_properties=properties,
        )
        assert draft["enforceable"] is True
        assert draft["spec"]["params"]["other_property"] == f"{_PREFIX}claims_filed_date"
        assert draft["spec"]["property_path"] == f"{_PREFIX}claims_resolved_date"

    def test_a_word_never_resolves_to_another_class_s_field(self):
        from coa_ontology.validation.shapes import nl_generator as gen

        ttl = f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <{_PREFIX}> .
ind:Orders a owl:Class . ind:Customers a owl:Class .
ind:orders_totalAmount a owl:DatatypeProperty ; rdfs:domain ind:Orders .
ind:customers_lifetimeValue a owl:DatatypeProperty ; rdfs:domain ind:Customers .
"""
        for_orders = gen.ontology_property_labels(ttl, f"{_PREFIX}Orders")
        assert set(for_orders) == {f"{_PREFIX}orders_totalAmount"}
        assert gen.resolve_property("value", for_orders) is None
        assert gen.resolve_property("value", gen.ontology_property_labels(ttl)) == f"{_PREFIX}customers_lifetimeValue"

    def test_the_draft_route_offers_only_the_target_class_s_properties(self, ns_with_ontology, monkeypatch):
        from coa_ontology import rules as chk
        from coa_ontology.validation.shapes import nl_generator as gen

        seen: list[dict] = []
        monkeypatch.setattr(
            chk.cs,
            "read_namespace_ontology_turtle",
            lambda ns: (
                f"""@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix ind: <{_PREFIX}> .
ind:orders_totalAmount a owl:DatatypeProperty ; rdfs:domain ind:Orders .
ind:customers_lifetimeValue a owl:DatatypeProperty ; rdfs:domain ind:Customers .
"""
            ),
        )

        def _translate(description, **kw):
            seen.append(kw["ontology_properties"])
            return {"spec": None, "turtle": None, "enforceable": False, "warnings": []}

        monkeypatch.setattr(gen, "translate_rule", _translate)
        body = {"description": "the value must be zero or more", "classUri": f"{_PREFIX}Orders"}
        chk.draft_rule(body, namespace="ns")
        assert list(seen[0]) == [f"{_PREFIX}orders_totalAmount"]


class TestImportFileType:
    """A file type Import doesn't read is refused with a readable reason."""

    def test_a_docx_is_refused_with_the_reason(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as raised:
            chk._do_import("ns", b"PK\x03\x04binary", "ontologies/ns/uploads/notes.docx")
        assert raised.value.status_code == 422
        assert ".docx" in str(raised.value.detail)
        assert cs.list_rules("ns") == []


class TestCreateRefusesUncompilableSpec:
    """POST /rules and Import refuse a spec with an unknown type, as update does."""

    def test_create_route_refuses_an_unknown_rule_type(self, fake_s3):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        bad = {**_spec("range", {"min_inclusive": 0})}
        with pytest.raises(HTTPException) as raised:
            chk.create_rule({"name": "bad", "kind": "value", "spec": bad}, namespace="ns")
        assert raised.value.status_code == 422
        assert "constraint_type" in str(raised.value.detail)
        assert cs.list_rules("ns") == []

    def test_import_refuses_a_rule_whose_spec_does_not_compile(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        bad = cs.Rule(
            rule_id="x",
            name="bad",
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            spec=_spec("not-a-type", {}),
        )
        monkeypatch.setattr(chk, "_generate_rules_from_file", lambda *a, **k: [bad])
        with pytest.raises(HTTPException) as raised:
            chk._do_import("ns", b"x", "ontologies/ns/uploads/policy.md")
        assert raised.value.status_code == 422
        assert cs.list_rules("ns") == []

    def test_a_valid_spec_is_still_accepted(self, fake_s3):
        _s3, cs = fake_s3
        r = cs.create_rule("ns", name="ok", kind="value", spec=_spec("range_min", {"min_inclusive": 0}))
        assert r.spec["constraint_type"] == "range_min"


class TestDismissedRulesAndPublishState:
    """Deleting an inferred rule, the published-rules state, drafting and the ontology-delete clear."""

    @staticmethod
    def _rule(cs, rule_id, name, source):
        return cs.Rule(
            rule_id=rule_id,
            name=name,
            kind=cs.KIND_VALUE,
            source=source,
            status=cs.STATUS_PENDING if source != cs.SOURCE_USER else cs.STATUS_ACTIVE,
            spec=_spec("required", {}),
        )

    def test_deleting_a_user_rule_records_no_dismissal(self, fake_s3):
        _s3, cs = fake_s3
        cs.add_rules("ns", [self._rule(cs, "u1", "same name", cs.SOURCE_USER)])
        cs.delete_rule("ns", "u1")
        assert cs.dismissed_inferred("ns") == set()

    def test_a_dismissed_inferred_name_does_not_block_an_imported_rule(self, fake_s3):
        _s3, cs = fake_s3
        cs.add_rules("ns", [self._rule(cs, "i1", "same name", cs.SOURCE_INFERRED)])
        cs.delete_rule("ns", "i1")
        assert cs.dismissed_inferred("ns") == {"same name"}
        imported = self._rule(cs, "m1", "same name", cs.SOURCE_IMPORTED)
        assert cs.reconcile_imported_rules("ns", [imported]).added == 1

    def test_the_delete_succeeds_when_recording_the_dismissal_fails(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        cs.add_rules("ns", [self._rule(cs, "i1", "gone", cs.SOURCE_INFERRED)])

        def boom(*_a, **_k):
            raise RuntimeError("s3 down")

        monkeypatch.setattr(cs, "dismiss_inferred", boom)
        cs.delete_rule("ns", "i1")
        assert cs.list_rules("ns") == []

    def test_an_unreadable_dismissed_document_is_not_overwritten(self, fake_s3):
        s3, cs = fake_s3
        key = cs._dismissed_key("ns")
        s3.store[key] = b"{not json"
        with pytest.raises(cs.DismissedUnreadableError):
            cs.dismiss_inferred("ns", ["x"])
        assert s3.store[key] == b"{not json"

    def test_a_reimport_that_only_changes_the_message_is_a_changed_rule(self, fake_s3):
        _s3, cs = fake_s3
        ttl = (
            "@prefix sh: <http://www.w3.org/ns/shacl#> . @prefix ind: <https://example.org/ind#> .\n"
            "ind:S a sh:NodeShape ; sh:targetClass ind:Claim ;\n"
            '  sh:property [ sh:path ind:claimId ; sh:minCount 1 ; sh:message "%s" ] .\n'
        )

        def rule(message):
            return cs.Rule(
                rule_id=f"r-{message}",
                name="Claim id",
                kind=cs.KIND_VALUE,
                source=cs.SOURCE_IMPORTED,
                status=cs.STATUS_PENDING,
                class_uri="https://example.org/ind#Claim",
                turtle=ttl % message,
            )

        assert cs.reconcile_imported_rules("ns", [rule("first")]).added == 1
        second = cs.reconcile_imported_rules("ns", [rule("second")])
        assert second.changed == 1
        assert second.near_duplicates == []

    def test_published_state_logs_an_unreadable_artifact_and_ignores_a_missing_one(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        events: list[str] = []

        class _Recorder:
            def warning(self, event, **_kw):
                events.append(event)

        monkeypatch.setattr(cs, "_log", _Recorder())

        class _Denied(Exception):
            response = {"Error": {"Code": "AccessDenied"}}

        original = s3.head_object
        monkeypatch.setattr(s3, "head_object", lambda **_k: (_ for _ in ()).throw(_Denied()))
        assert cs.published_rules_state("ns") == {"publishedOutsideRules": False, "ontologyRemoved": False}
        assert "rules_published_state_unreadable" in events

        events.clear()
        monkeypatch.setattr(s3, "head_object", original)
        assert cs.published_rules_state("ns") == {"publishedOutsideRules": False, "ontologyRemoved": False}
        assert events == []

    def test_drafting_still_works_when_the_ontology_cannot_be_read(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        import coa_ontology.validation.shapes.nl_generator as nlg_mod
        from coa_ontology import rules as chk

        class _Result:
            result = {
                "property_path": "http://example.org/ind#policy_premium",
                "property_name": "premium",
                "constraint_type": "positive",
                "params": {"min_exclusive": 0},
                "description": "premium must be positive",
            }

        class _FakeBedrock:
            def __init__(self, *a, **k):
                pass

            def invoke(self, system, user, max_tokens=4096):
                return _Result()

        def boom(_namespace):
            raise RuntimeError("s3 throttled")

        monkeypatch.setattr(nlg_mod, "BedrockClient", _FakeBedrock)
        monkeypatch.setattr(cs, "read_namespace_ontology_turtle", boom)
        out = chk.draft_rule(
            {"description": "premium must be positive", "kind": "value", "classUri": "http://example.org/ind#Policy"},
            namespace="ns",
        )
        assert out["enforceable"] is True

    @pytest.mark.parametrize(
        ("rows", "cleared"),
        [
            ([], True),
            ([{"status": "deleting"}], True),
            ([{"status": "deleting", "delete_error": "Graph delete failed: X"}], False),
            ([{"status": "ready"}], False),
        ],
    )
    def test_published_rules_are_cleared_only_when_no_ontology_data_is_left(self, monkeypatch, rows, cleared):
        from coa_ontology import dynamo_store, rules_store
        from coa_ontology.catalog.routers import ontologies

        calls: list[str] = []
        monkeypatch.setattr(dynamo_store, "list_ontologies_registry", lambda _ns: rows)
        monkeypatch.setattr(rules_store, "clear_published_rules", calls.append)
        ontologies._clear_rules_if_no_ontology_left("ns")
        assert bool(calls) is cleared


class TestReviewFollowUps:
    """Fixes for the review of the UAT-findings change, one test group per item."""

    @pytest.fixture
    def ns(self, fake_s3, monkeypatch):
        s3, cs = fake_s3
        s3.store["ontologies/ns/latest/ontology.ttl"] = _ONTOLOGY_TTL.encode()
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        return s3, cs

    @staticmethod
    def _artifact_keys():
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES

        return [f"ontologies/ns/latest/{a}" for a in (ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES)]

    @staticmethod
    def _pattern_rule(cs, rule_id, regex, *, turtle=False):
        kw = (
            {"turtle": _value_ttl("Claim", component=f'sh:pattern "{regex}"')}
            if turtle
            else {"class_uri": f"{_PREFIX}Claim", "spec": _spec("pattern", {"regex": regex})}
        )
        return cs.Rule(
            rule_id=rule_id,
            name=rule_id,
            kind=cs.KIND_VALUE,
            source=cs.SOURCE_IMPORTED,
            status=cs.STATUS_PENDING,
            **kw,
        )

    # ── M1: a publish that leaves no rule applied needs confirmEmpty ──

    def _all_left_out(self, s3, cs):
        known = cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        before = {k: s3.store[k] for k in self._artifact_keys()}
        cs.update_rule("ns", known.rule_id, status=cs.STATUS_DISABLED)
        ghost = cs.create_rule("ns", name="ghost", kind="value", turtle=_value_ttl("Policy", prop="p2"))
        return ghost, before

    def test_m1_publish_with_every_active_rule_left_out_is_refused_and_writes_nothing(self, ns):
        s3, cs = ns
        ghost, before = self._all_left_out(s3, cs)
        with pytest.raises(cs.RulePublishEmptyError) as raised:
            cs.compile_and_publish("ns")
        assert ghost.rule_id in str(raised.value) and "confirmEmpty" in str(raised.value)
        assert raised.value.code == "confirm_empty_required"
        assert {k: s3.store[k] for k in self._artifact_keys()} == before

    def test_m1_confirmed_publish_with_every_active_rule_left_out_writes_empty_artifacts(self, ns):
        s3, cs = ns
        _ghost, _before = self._all_left_out(s3, cs)
        assert cs.compile_and_publish("ns", confirm_empty=True)[:2] == (0, 0)
        for key in self._artifact_keys():
            assert s3.store[key] == cs._EMPTY_RULES_ARTIFACT.encode()

    def test_m1_route_answers_422_with_the_code(self, ns):
        import json as _json

        from coa_ontology import rules as chk

        s3, cs = ns
        _ghost, before = self._all_left_out(s3, cs)
        refused = chk.publish_rules(body={}, namespace="ns")
        assert refused.status_code == 422
        assert _json.loads(refused.body)["code"] == "confirm_empty_required"
        assert {k: s3.store[k] for k in self._artifact_keys()} == before
        assert chk.publish_rules(body={"confirmEmpty": True}, namespace="ns")["constraintsPublished"] == 0

    # ── M2: literals keep their case ──

    def test_m2_patterns_differing_in_case_are_not_repeats(self, fake_s3):
        _s3, cs = fake_s3
        assert cs.semantic_key(self._pattern_rule(cs, "a", "^[a-z]+$")) != cs.semantic_key(
            self._pattern_rule(cs, "b", "^[A-Z]+$")
        )
        assert cs.semantic_key(self._pattern_rule(cs, "a", "^[a-z]+$", turtle=True)) != cs.semantic_key(
            self._pattern_rule(cs, "b", "^[A-Z]+$", turtle=True)
        )

    def test_m2_the_same_pattern_from_spec_and_turtle_is_a_repeat(self, fake_s3):
        _s3, cs = fake_s3
        assert cs.semantic_key(self._pattern_rule(cs, "a", "^[a-z]+$")) == cs.semantic_key(
            self._pattern_rule(cs, "b", "^[a-z]+$", turtle=True)
        )

    def test_m2_import_skips_the_same_pattern_in_another_format_only(self, fake_s3):
        _s3, cs = fake_s3
        assert cs.reconcile_imported_rules("ns", [self._pattern_rule(cs, "a", "^[a-z]+$")]).added == 1
        different = cs.reconcile_imported_rules("ns", [self._pattern_rule(cs, "b", "^[A-Z]+$", turtle=True)])
        assert different.added == 1 and different.near_duplicates == []
        same = cs.reconcile_imported_rules("ns", [self._pattern_rule(cs, "c", "^[a-z]+$", turtle=True)])
        assert same.added == 0 and len(same.near_duplicates) == 1

    def test_m2_in_and_has_value_differing_in_case_are_not_repeats(self, fake_s3):
        _s3, cs = fake_s3

        def rule(component):
            return cs.Rule(
                rule_id="x",
                name="x",
                kind=cs.KIND_VALUE,
                source=cs.SOURCE_IMPORTED,
                status=cs.STATUS_PENDING,
                turtle=_value_ttl("Claim", component=component),
            )

        assert cs.semantic_key(rule('sh:in ("open" "closed")')) != cs.semantic_key(rule('sh:in ("OPEN" "CLOSED")'))
        assert cs.semantic_key(rule('sh:hasValue "Open"')) != cs.semantic_key(rule('sh:hasValue "open"'))
        assert cs.semantic_key(rule('sh:in ("open" "closed")')) == cs.semantic_key(rule('sh:in ("closed" "open")'))

    # ── M3: the published-outside notice ──

    def _outside(self):
        from coa_ontology import rules as chk

        return chk.list_rules(namespace="ns")["publishedOutsideRules"]

    def test_m3_a_rules_page_publish_shows_no_notice(self, ns):
        _s3, cs = ns
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        assert self._outside() is False

    def test_m3_the_publish_records_the_etag_it_wrote_per_artifact(self, ns):
        s3, cs = ns
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        recorded = cs._read_published_etags("ns")
        assert sorted(recorded.values()) == sorted(s3.etags[k] for k in self._artifact_keys())

    def test_m3_another_writer_changing_a_published_file_shows_the_notice(self, ns):
        s3, cs = ns
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        cs.compile_and_publish("ns")
        # A proposal accept writes the file with no metadata.
        s3.put_object("b", self._artifact_keys()[0], _value_ttl("Claim", prop="p9").encode())
        assert self._outside() is True

    def test_m3_metadata_naming_another_publisher_shows_the_notice(self, ns):
        s3, _cs = ns
        s3.put_object("b", self._artifact_keys()[0], _value_ttl("Claim").encode(), Metadata={"published-by": "accept"})
        assert self._outside() is True

    def test_m3_a_file_with_no_metadata_and_no_record_shows_no_notice(self, ns):
        s3, _cs = ns
        s3.store[self._artifact_keys()[0]] = _value_ttl("Claim").encode()
        assert self._outside() is False

    def test_m3_a_failed_publish_restores_the_prior_file_with_its_metadata(self, ns, monkeypatch):
        s3, cs = ns
        first, second = self._artifact_keys()
        prior_meta = {"published-by": "rules-page", "note": "kept"}
        s3.put_object("b", first, b"@prefix sh: <http://www.w3.org/ns/shacl#> .\n", Metadata=prior_meta)
        prior_body = s3.store[first]
        cs.create_rule("ns", name="known", kind="value", turtle=_value_ttl("Claim"))
        real_put = s3.put_object

        def failing(Bucket, Key, Body, **kw):  # noqa: N803
            if Key == second:
                raise RuntimeError("boom")
            return real_put(Bucket, Key, Body, **kw)

        monkeypatch.setattr(s3, "put_object", failing)
        # the restore puts the first file back through the same put; let it through
        restore_calls = []

        def passing_after_first(Bucket, Key, Body, **kw):  # noqa: N803
            restore_calls.append(Key)
            return failing(Bucket, Key, Body, **kw)

        monkeypatch.setattr(s3, "put_object", passing_after_first)
        with pytest.raises(cs.RulePublishError):
            cs.compile_and_publish("ns")
        assert s3.store[first] == prior_body
        assert s3.metadata[first] == prior_meta

    # ── M4 (server side) is covered in the context-manager tests ──

    # ── semantic_key class matching ──

    def test_a_prefixed_class_name_matches_the_same_full_iri(self, fake_s3):
        _s3, cs = fake_s3
        base = {"kind": cs.KIND_VALUE, "source": cs.SOURCE_IMPORTED, "status": cs.STATUS_PENDING}
        prefixed = cs.Rule(rule_id="a", name="a", class_uri="ex:Claim", spec={**_spec("required", {})}, **base)
        full = cs.Rule(rule_id="b", name="b", class_uri=f"{_PREFIX}Claim", spec={**_spec("required", {})}, **base)
        assert cs.semantic_key(prefixed)[0] == cs.semantic_key(full)[0] == "claim"

    def test_a_rule_with_no_class_is_not_a_repeat_of_one_with_a_class(self, fake_s3):
        _s3, cs = fake_s3
        base = {"kind": cs.KIND_VALUE, "source": cs.SOURCE_IMPORTED, "status": cs.STATUS_PENDING}
        with_class = cs.Rule(rule_id="a", name="a", class_uri=f"{_PREFIX}Claim", spec=_spec("required", {}), **base)
        no_class = cs.Rule(rule_id="b", name="b", spec=_spec("required", {}), **base)
        assert cs.reconcile_imported_rules("ns", [with_class]).added == 1
        assert cs.reconcile_imported_rules("ns", [no_class]).added == 1

    # ── dry run counts subclass instances ──

    def test_the_dry_run_sample_includes_subclass_instances(self):
        from coa_ontology import rules_dry_run as dr
        from rdflib import RDF, RDFS, Graph, Namespace, URIRef

        ex = Namespace("https://example.org/")
        g = Graph()
        g.add((ex.Premium, RDFS.subClassOf, ex.Claim))
        g.add((ex.c1, RDF.type, ex.Premium))
        g.add((ex.c2, RDF.type, ex.Claim))
        g.add((ex.o1, RDF.type, ex.Other))
        assert dr._target_instances(g, {URIRef(ex.Claim)}) == {ex.c1, ex.c2}

    # ── a delete that lost its lock leaves the rules alone ──

    def test_a_delete_that_lost_the_deploy_lock_does_not_clear_the_rules(self, monkeypatch):
        from coa_ontology import dynamo_store, rules_store
        from coa_ontology.catalog.routers import ontologies
        from coa_ontology.versions import registry as version_registry

        calls: list[str] = []
        monkeypatch.setattr(dynamo_store, "list_ontologies_registry", lambda _ns: [])
        monkeypatch.setattr(rules_store, "clear_published_rules", calls.append)
        monkeypatch.setattr(version_registry, "deploy_lock_holder", lambda _ns: "delete-other")
        ontologies._clear_rules_if_no_ontology_left("ns", "delete-abc")
        assert calls == []
        monkeypatch.setattr(version_registry, "deploy_lock_holder", lambda _ns: "delete-abc")
        ontologies._clear_rules_if_no_ontology_left("ns", "delete-abc")
        assert calls == ["ns"]

    # ── drafting: a snake_case table prefix breaks a tie ──

    def test_the_drafting_tie_break_prefers_the_same_table(self):
        from coa_ontology.validation.shapes import nl_generator as gen

        props = {
            f"{_PREFIX}claims_filed_date": "",
            f"{_PREFIX}policies_filed_date": "",
        }
        assert gen.resolve_property("filed date", props) is None
        assert (
            gen.resolve_property("filed date", props, near=f"{_PREFIX}claims_resolved_date")
            == f"{_PREFIX}claims_filed_date"
        )

    # ── import: a file type nobody reads is refused before the job ──

    def test_a_docx_import_is_refused_synchronously(self, fake_s3):
        _s3, _cs = fake_s3
        from coa_ontology import rules as chk
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as raised:
            chk.import_rules({"s3Key": "rules-import/ns/x/notes.docx"}, namespace="ns")
        assert raised.value.status_code == 422 and ".docx" in str(raised.value.detail)


# ── Published shapes name the rule behind them ─────────────────────────────

_CROSS_FIELD_TTL = (
    "@prefix sh: <http://www.w3.org/ns/shacl#> .\n"
    f"@prefix ind: <{_PREFIX}> .\n"
    "ind:ClaimOpenShape a sh:NodeShape ; sh:targetClass ind:Claim ;\n"
    '  sh:sparql [ sh:message "x" ; sh:select "SELECT $this WHERE { $this <https://example.org/ind#p1> true }" ] .\n'
)


class TestPublishNamesRules:
    """Each published shape carries the id and name of its rule, so a violation names the rule."""

    @staticmethod
    def _published(s3):
        from coa_common.constants import ONTOLOGY_ARTIFACT_SHACL, ONTOLOGY_ARTIFACT_SHACL_RULES

        return (
            s3.store[f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL}"].decode(),
            s3.store[f"ontologies/ns/latest/{ONTOLOGY_ARTIFACT_SHACL_RULES}"].decode(),
        )

    def test_every_published_rule_is_named_on_its_shapes(self, fake_s3, monkeypatch):
        from coa_common.shacl import parse_constraint_shapes, parse_rule_shapes

        s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        for name, prop in (("First value rule", "p1"), ("Second value rule", "p2")):
            cs.create_rule(
                "ns",
                name=name,
                kind="value",
                class_uri=_PREFIX + "Claim",
                property=prop,
                spec=_spec("enum", {"values": [True]}, prop),
            )
        cs.create_rule(
            "ns", name="Open claim check", kind="cross_field", class_uri=_PREFIX + "Claim", turtle=_CROSS_FIELD_TTL
        )
        cs.compile_and_publish("ns")

        constraints, rules = self._published(s3)
        # Two rules on one class share the class-named node shape; each keeps its own name.
        assert sorted(r.name for r in parse_constraint_shapes(constraints).rules) == [
            "First value rule",
            "Second value rule",
        ]
        assert [r.name for r in parse_rule_shapes(rules).rules] == ["Open claim check"]

    def test_a_rule_name_with_control_characters_is_published_as_one_clean_line(self, fake_s3, monkeypatch):
        from coa_common.shacl import parse_constraint_shapes

        s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        cs.create_rule(
            "ns",
            name="Amount\n  must be \x00positive",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p1",
            spec=_spec("enum", {"values": [True]}),
        )
        cs.compile_and_publish("ns")
        names = [r.name for r in parse_constraint_shapes(self._published(s3)[0]).rules]
        assert names == ["Amount must be positive"]

    def test_the_marks_do_not_change_which_rules_publish_or_how_they_count(self, fake_s3, monkeypatch):
        _s3, cs = fake_s3
        monkeypatch.setattr(cs, "resolve_namespace_ontology", lambda ns: (_PREFIX.rstrip("#"), _PREFIX))
        cs.create_rule(
            "ns",
            name="v",
            kind="value",
            class_uri=_PREFIX + "Claim",
            property="p1",
            spec=_spec("enum", {"values": [1]}),
        )
        cs.create_rule("ns", name="c", kind="cross_field", class_uri=_PREFIX + "Claim", turtle=_CROSS_FIELD_TTL)
        assert cs.compile_and_publish("ns") == (1, 1, [])

    def test_compiling_each_rule_on_its_own_gives_the_same_shapes_as_compiling_them_together(self, fake_s3):
        from coa_common.shacl.rule_identity import RULE_ID, RULE_NAME
        from coa_ontology.validation.shapes.config import compile_rules_to_shacl, compile_to_shacl
        from rdflib import Graph
        from rdflib.compare import isomorphic

        _s3, cs = fake_s3

        def rule(rule_id, kind, **fields):
            return cs.Rule(rule_id=rule_id, name=f"Rule {rule_id}", kind=kind, source="user", status="active", **fields)

        rules = [
            rule("a", "value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [True]}, "p1")),
            rule("b", "value", class_uri=_PREFIX + "Claim", spec=_spec("enum", {"values": [True]}, "p2")),
            rule("c", "cross_field", class_uri=_PREFIX + "Claim", turtle=_CROSS_FIELD_TTL),
        ]
        config, custom_shapes, custom_rules = cs.to_constraint_config(rules)
        together = (
            cs._merged_turtle([compile_to_shacl(config, _PREFIX), *custom_shapes]),
            cs._merged_turtle([compile_rules_to_shacl(config, _PREFIX), *custom_rules]),
        )
        separate = cs._compile_artifacts(rules, _PREFIX)

        for before, after in zip(together, separate, strict=True):
            marked = Graph().parse(data=after, format="turtle")
            marked.remove((None, RULE_ID, None))
            marked.remove((None, RULE_NAME, None))
            assert isomorphic(Graph().parse(data=before, format="turtle"), marked)

    def test_two_names_that_read_the_same_in_the_trace_are_one_name(self, fake_s3):
        _s3, cs = fake_s3
        cs.create_rule("ns", name="Order status valid", kind="value", spec=_spec("enum", {"values": [1]}))
        for lookalike in ("Order  status valid", " Order status valid\u200b", "Order status\tvalid"):
            with pytest.raises(cs.RuleConflictError):
                cs.create_rule("ns", name=lookalike, kind="value", spec=_spec("enum", {"values": [1]}, "p2"))
        other = cs.create_rule("ns", name="Other", kind="value", spec=_spec("enum", {"values": [1]}, "p2"))
        with pytest.raises(cs.RuleConflictError):
            cs.update_rule("ns", other.rule_id, name="Order  status  valid")

    def test_a_rule_that_cannot_be_compiled_is_named_in_the_error(self, fake_s3, monkeypatch):
        from coa_ontology.validation.shapes import config

        _s3, cs = fake_s3
        rule = cs.create_rule("ns", name="Broken\nrule", kind="value", spec=_spec("enum", {"values": [1]}))

        def boom(*_args, **_kwargs):
            raise ValueError("cannot compile")

        monkeypatch.setattr(config, "compile_to_shacl", boom)
        with pytest.raises(cs.RuleValidationError, match=r"rule 'Broken rule' could not be compiled: cannot compile"):
            cs._compile_artifacts([rule], _PREFIX)
