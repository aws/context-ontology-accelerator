# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Fix B: the per-report probe reads, screens, and checks one report, failing closed.

``ReportConditionProbe`` is tested over fakes for its LLM client and report reader.
A report that cannot be read, a guardrail block, an unparseable reply, or any
error leaves the candidate ``matched=None`` (unchecked), never a match or a
non-match, and the probe never raises.
"""

from __future__ import annotations

import pytest
from coa_serve.clients.base import ConverseResult
from coa_serve.tier3.hybrid import Candidate
from coa_serve.tier3.hybrid.probe import ReportConditionProbe

pytestmark = pytest.mark.unit


class _Reader:
    def __init__(self, reports: dict[str, str | None], *, raise_on: str | None = None) -> None:
        self._reports = reports
        self._raise_on = raise_on

    async def read(self, record_id: str) -> str | None:
        if record_id == self._raise_on:
            raise RuntimeError("read failed")
        return self._reports.get(record_id)


class _LLM:
    """A minimal LLMClient: returns a fixed reply, records how it was called."""

    def __init__(self, reply: str, *, blocked: bool = False) -> None:
        self._reply = reply
        self._blocked = blocked
        self.calls: list[dict] = []

    async def converse(self, prompt, **kwargs) -> ConverseResult:
        self.calls.append({"prompt": prompt, **kwargs})
        return ConverseResult(text=self._reply, guardrail_blocked=self._blocked)


def _probe(llm: _LLM, reader: _Reader, **kw) -> ReportConditionProbe:
    return ReportConditionProbe(llm=llm, reader=reader, condition="a cause was X", guardrail_id="gr", **kw)


async def test_matched_true_is_a_match():
    probe = _probe(_LLM('{"matched": true}'), _Reader({"a": "report text"}))
    result = await probe.check(Candidate("a"))
    assert result.matched is True
    assert result.citation == "a"


async def test_matched_false_is_a_non_match():
    probe = _probe(_LLM('{"matched": false}'), _Reader({"a": "report text"}))
    assert (await probe.check(Candidate("a"))).matched is False


async def test_report_sent_as_guarded_content_for_screening():
    llm = _LLM('{"matched": true}')
    await _probe(llm, _Reader({"a": "the full narrative"})).check(Candidate("a"))
    assert llm.calls[0]["guard_content"] == "the full narrative"
    assert llm.calls[0]["guardrail_id"] == "gr"


async def test_missing_report_is_unchecked():
    probe = _probe(_LLM('{"matched": true}'), _Reader({"a": None}))
    assert (await probe.check(Candidate("a"))).matched is None


async def test_guardrail_block_is_unchecked():
    probe = _probe(_LLM('{"matched": true}', blocked=True), _Reader({"a": "report"}))
    assert (await probe.check(Candidate("a"))).matched is None


async def test_unparseable_reply_is_unchecked():
    probe = _probe(_LLM("the model refused to answer in JSON"), _Reader({"a": "report"}))
    assert (await probe.check(Candidate("a"))).matched is None


async def test_non_boolean_matched_is_unchecked():
    probe = _probe(_LLM('{"matched": "yes"}'), _Reader({"a": "report"}))
    assert (await probe.check(Candidate("a"))).matched is None


async def test_reader_error_is_unchecked_and_never_raises():
    probe = _probe(_LLM('{"matched": true}'), _Reader({}, raise_on="a"))
    result = await probe.check(Candidate("a"))
    assert result.matched is None


async def test_attribute_extraction_is_kept_only_for_named_fields():
    llm = _LLM('{"matched": true, "fields": {"operator": "Acme Air", "noise": "x", "owner": ""}}')
    probe = _probe(llm, _Reader({"a": "report"}), attributes=("operator", "owner"))
    result = await probe.check(Candidate("a"))
    assert result.matched is True
    assert dict(result.fields) == {"operator": "Acme Air"}  # noise dropped, empty owner dropped


async def test_a_no_on_a_truncated_report_is_unchecked_and_the_prompt_says_excerpt():
    llm = _LLM('{"matched": false}')
    probe = _probe(llm, _Reader({"a": "x" * 50}), max_report_chars=10)
    result = await probe.check(Candidate("a"))
    assert result.matched is None
    assert "EXCERPT" in llm.calls[0]["prompt"]


async def test_a_yes_on_a_truncated_report_is_still_a_match():
    probe = _probe(_LLM('{"matched": true}'), _Reader({"a": "x" * 50}), max_report_chars=10)
    assert (await probe.check(Candidate("a"))).matched is True


async def test_a_no_on_a_report_the_reader_read_in_part_is_unchecked():
    class _Partial(_Reader):
        def is_partial(self, record_id):
            return record_id == "a"

    probe = _probe(_LLM('{"matched": false}'), _Partial({"a": "short excerpt", "b": "whole report"}))
    assert (await probe.check(Candidate("a"))).matched is None
    assert (await probe.check(Candidate("b"))).matched is False


def test_the_probe_reads_as_much_as_the_reader_returns():
    from coa_serve.tier3.hybrid.probe import DEFAULT_MAX_REPORT_CHARS

    assert DEFAULT_MAX_REPORT_CHARS >= 32_000


@pytest.mark.unit
@pytest.mark.parametrize(
    ("reply", "reason"),
    [("no object here", "no_json"), ('{"matched": tru}', "invalid_json"), ('{"matched": "yes"}', "matched_not_bool")],
)
def test_an_unusable_reply_is_unchecked_and_logged_with_its_reason(reply, reason):
    import structlog.testing
    from coa_serve.tier3.hybrid.probe import _parse_verdict

    with structlog.testing.capture_logs() as logs:
        result = _parse_verdict("E1", reply, ())
    assert result.matched is None
    entry = next(e for e in logs if e["event"] == "hybrid_probe_unchecked")
    assert entry["record_id"] == "E1" and entry["reason"] == reason
    assert reply not in str(entry)
