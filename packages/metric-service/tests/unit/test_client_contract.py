# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""The bodies the served clients actually send are answered correctly.

The demo panel's bodies (the presentation spec's steps 2-7, built by demo-ui's own code) are replayed byte for byte
through the local API on the affinity demo, and each must answer what plain Python computes from ``data.json``.
The plain-language front end's bodies (``resolve`` on dev and hand prompts) must answer the same oracle whenever
every segment they name is one the demo declares; otherwise they may be refused for that, but never for their
wire shape. The fixtures record their client heads; ``fixtures/client_contract/check_fresh.sh`` rebuilds them from
the clients' current heads and fails on drift, run here and by the gate. See its PROVENANCE.md.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import urllib.error
import urllib.request
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest

from .client_contract_repos import client_repos
from .test_local_api import AFFINITY, AFFINITY_NS, ORIGIN, tv_and_affinity  # noqa: F401  (the served demos)

pytestmark = [
    pytest.mark.unit,
]

CONTRACT = Path(__file__).resolve().parent / "fixtures" / "client_contract"
PANEL: dict[str, str] = json.loads((CONTRACT / "demo_ui.json").read_text())["bodies"]
FRONT_END: dict[str, dict[str, Any]] = json.loads((CONTRACT / "nl_frontend.json").read_text())["bodies"]
DECLARED = {s["segmentId"] for s in json.loads((CONTRACT / "panel_catalog.json").read_text())["segments"]}
DATA: dict[str, Any] = json.loads((AFFINITY / "data.json").read_text())
WIRE_SHAPE_CODES = {"not_in_enum", "invalid_type", "undeclared_field", "invalid_shape"}

CLIENT_REPOS = client_repos(os.environ)  # DEMO_UI_REPO, NL_FRONTEND_REPO: the checkouts check_fresh.sh reads


@pytest.mark.skipif(
    shutil.which("node") is None or CLIENT_REPOS is None or not all((r / ".git").exists() for r in CLIENT_REPOS),
    reason="set DEMO_UI_REPO and NL_FRONTEND_REPO to the client checkouts (and have node) to check freshness",
)
def test_the_fixtures_are_what_the_client_heads_build() -> None:
    """Drift between the frozen bodies and the clients' heads fails the suite itself."""
    run = subprocess.run(["bash", str(CONTRACT / "check_fresh.sh"), str(CONTRACT)], capture_output=True, text=True)
    assert run.returncode == 0, run.stdout + run.stderr


def _post(base: str, raw: str) -> tuple[int, Any]:
    url = f"{base}/namespaces/{AFFINITY_NS}/evaluate-metrics"
    request = urllib.request.Request(
        url, data=raw.encode(), method="POST", headers={"Origin": ORIGIN, "Content-Type": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, json.loads(response.read().decode())
    except urllib.error.HTTPError as err:
        return err.code, json.loads(err.read().decode() or "null")


def _selected(row: dict[str, Any], segment: dict[str, Any]) -> bool:
    kind = segment["segment"].removesuffix("Affinity")
    target = str(next(v for k, v in segment["params"].items() if k != "minScore")).rsplit("/", 1)[-1]
    score = row["scores"].get(kind, {}).get(target)
    hit = score is not None and Decimal(score) > Decimal(str(segment["params"]["minScore"]))
    return hit is not (segment.get("polarity") == "exclude")


def _members(body: dict[str, Any]) -> list[str]:
    combine = any if body.get("segmentLogic") == "OR" else all
    picked = [h for h, row in DATA.items() if combine(_selected(row, s) for s in body["segments"])]
    return sorted(f"https://example.test/affinity/id/hh/{h}" for h in picked)


def _expected(body: dict[str, Any], dma: str | None = None) -> dict[str, Any]:
    members = [m for m in _members(body) if dma is None or DATA[m.rsplit("/", 1)[-1]]["dma"] == dma]
    if body.get("read") == "members":
        return {"status": "ok", "members": members}
    if body.get("groupBy"):
        dma = {f"https://example.test/affinity/id/hh/{h}": row["dma"] for h, row in DATA.items()}
        counts: dict[str, int] = {}
        for m in members:
            counts[dma[m]] = counts.get(dma[m], 0) + 1
        return {"status": "ok", "groups": counts}
    return {"status": "ok", "value": len(members)}


def _observed(answer: dict[str, Any], expected: dict[str, Any]) -> dict[str, Any]:
    observed = {k: answer.get(k) for k in expected}
    if "members" in expected and isinstance(answer.get("members"), list):
        observed["members"] = sorted(m["value"] for m in answer["members"])
    if "groups" in expected and isinstance(answer.get("groups"), list):
        observed["groups"] = {
            g["key"]["housemates.dma"] if isinstance(g["key"], dict) else g["key"]: g["value"] for g in answer["groups"]
        }
    return observed


@pytest.mark.parametrize("step", sorted(PANEL))
def test_every_panel_body_is_answered_as_data_json_says(tv_and_affinity: str, step: str) -> None:  # noqa: F811
    status, answer = _post(tv_and_affinity, PANEL[step])
    expected = _expected(json.loads(PANEL[step]))
    assert (status, _observed(answer, expected)) == (200, expected), answer


@pytest.mark.parametrize("prompt_id", sorted(FRONT_END))
def test_every_front_end_body_is_answered_as_data_json_says(tv_and_affinity: str, prompt_id: str) -> None:  # noqa: F811
    """Answers are checked whenever the demo declares every segment named."""
    body = FRONT_END[prompt_id]["body"]
    status, answer = _post(tv_and_affinity, json.dumps(body))
    if {s["segment"] for s in body["segments"]} <= DECLARED:
        expected = _expected(body)
        assert (status, _observed(answer, expected)) == (200, expected), (FRONT_END[prompt_id]["prompt"], answer)
    else:
        assert status == 200 and answer.get("code") not in WIRE_SHAPE_CODES, answer


def test_the_front_end_fixture_answers_some_bodies() -> None:
    """At least the hand prompts name only declared segments, so the oracle check is never vacuous."""
    assert sum({s["segment"] for s in v["body"]["segments"]} <= DECLARED for v in FRONT_END.values()) >= 4


@pytest.mark.parametrize("logic", [["OR"], {"logic": "OR"}, [], "or"], ids=["list", "object", "empty-list", "lower"])
def test_an_unreadable_segment_logic_is_a_typed_answer_over_http(tv_and_affinity: str, logic: object) -> None:  # noqa: F811
    """A list or object segmentLogic is invalid_type and never drops the connection."""
    body = json.loads(PANEL["3_three_and"]) | {"segmentLogic": logic}
    status, answer = _post(tv_and_affinity, json.dumps(body))
    code = "not_in_enum" if isinstance(logic, str) else "invalid_type"
    assert (status, answer["status"], answer["code"], answer["answerExecutions"]) == (200, "refused", code, 0)


LAKESIDE = {"field": "housemates.dma", "op": "eq", "value": "Lakeside"}


@pytest.mark.parametrize(
    "read", [{"metrics": ["member_count"]}, {"read": "members", "maxMembers": 40}], ids=["count", "members"]
)
def test_the_new_filter_form_answers_as_the_legacy_form_over_http(tv_and_affinity: str, read: dict[str, Any]) -> None:  # noqa: F811
    """The filter contract: {dimension, operator, values} with one value answers exactly as {field, op, value}."""
    base = {k: v for k, v in json.loads(PANEL["2_one_condition"]).items() if k not in ("read", "maxMembers", "metrics")}
    new = {"dimension": "housemates.dma", "operator": "equals", "values": ["Lakeside"]}
    legacy_status, legacy = _post(tv_and_affinity, json.dumps({**base, **read, "filters": [LAKESIDE]}))
    new_status, answer = _post(tv_and_affinity, json.dumps({**base, **read, "filters": [new]}))
    legacy.pop("query", None), answer.pop("query", None)
    assert (new_status, answer) == (legacy_status, legacy) and answer.get("code") not in WIRE_SHAPE_CODES, answer


@pytest.mark.xfail(
    strict=True, raises=AssertionError, reason="graph serves no filter on a member count yet (graph slices A-C)"
)
def test_the_new_filter_form_answers_like_the_legacy_form_over_http(tv_and_affinity: str) -> None:  # noqa: F811
    """m-1: both forms of one filter must give the same ANSWER, not only the same refusal."""
    base = {k: v for k, v in json.loads(PANEL["2_one_condition"]).items() if k not in ("read", "maxMembers")}
    new = {"dimension": "housemates.dma", "operator": "equals", "values": ["Lakeside"]}
    _, legacy = _post(tv_and_affinity, json.dumps({**base, "metrics": ["member_count"], "filters": [LAKESIDE]}))
    _, answer = _post(tv_and_affinity, json.dumps({**base, "metrics": ["member_count"], "filters": [new]}))
    expected = _expected({**base, "metrics": ["member_count"]}, dma="Lakeside")
    assert answer == legacy and answer.get("value") == expected["value"], (legacy, answer, expected)


@pytest.mark.parametrize(
    ("filters", "segments", "code"),
    [
        ([{"dimension": "housemates.dma", "operator": "equals", "values": []}], True, "invalid_shape"),
        ([{"dimension": "housemates.dma", "operator": "EQUALS", "values": ["Lakeside"]}], True, "not_in_enum"),
        ([{"dimension": "scores.score", "operator": "gt", "values": [0.5]}], False, "undeclared_filter"),
    ],
    ids=["empty", "upper-case", "unknown-field-check-order-step-2"],
)
def test_the_new_filter_forms_refuse_typed_over_http(
    tv_and_affinity: str,  # noqa: F811
    filters: list[dict[str, Any]],
    segments: bool,
    code: str,
) -> None:
    body = {k: v for k, v in json.loads(PANEL["2_one_condition"]).items() if k not in ("read", "maxMembers")}
    body = {**body, "metrics": ["member_count"], "filters": filters} | ({} if segments else {"segments": []})
    status, answer = _post(tv_and_affinity, json.dumps(body))
    assert (status, answer["status"], answer["code"], answer["answerExecutions"]) == (200, "refused", code, 0), answer


def test_the_exclusion_step_answers_three() -> None:
    """The demo's step 5 (YouTube above 0.8, not YouTube TV above 0.5) is 3 housemates in data.json."""
    assert _expected(json.loads(PANEL["5_exclusion"])) == {"status": "ok", "value": 3}
