from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import pytest

from orbittoll.agent import OrbitTollAgent

from .conftest import Harness

pytestmark = pytest.mark.anyio


async def run_scenario(h: Harness, scenario: str) -> list[dict[str, Any]]:
    response = await h.client.get(f"/api/demo/run?scenario={scenario}")
    assert response.status_code == 200
    return [
        json.loads(line.removeprefix("data: "))
        for line in response.text.splitlines()
        if line.startswith("data: ")
    ]


async def test_fault_500_log_explains_the_502(make_harness: Callable[..., Harness]) -> None:
    h = make_harness()
    events = await run_scenario(h, "500")
    retry = next(e for e in events if e["step"] == "retry_paid_call")
    assert retry["message"] == (
        "upstream returned 500 -> paywall answered 502 (upstream_5xx), payment not settled"
    )
    assert events[-1]["outcome"] == "refunded"


async def test_reset_clears_a_tripped_breaker_so_happy_path_settles(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    agent: OrbitTollAgent = h.app.state.agent
    for scenario in ("500", "corrupt_schema", "timeout"):
        assert (await run_scenario(h, scenario))[-1]["outcome"] == "refunded"
    assert h.payee.address in agent.guard.denylist
    assert (await run_scenario(h, "happy"))[-1]["outcome"] == "denied"
    assert len((await h.client.get("/api/escrows")).json()["rows"]) == 3

    response = await h.client.post("/api/reset")
    assert response.status_code == 200
    assert response.json()["budget"] == {
        "spent": 0,
        "reserved": 0,
        "budget": agent.guard.policy.session_budget,
        "openLocks": 0,
        "strikes": {},
        "strikeLimit": 3,
        "denylist": [],
    }
    assert (await h.client.get("/api/escrows")).json()["rows"] == []
    proof = (await h.client.get("/api/proof")).json()
    assert proof["happyPathReceipt"]["receiptHash"].startswith("68b52c74")

    assert (await run_scenario(h, "happy"))[-1]["outcome"] == "settled_verified"
    rows = (await h.client.get("/api/escrows")).json()["rows"]
    assert [r["status"] for r in rows] == ["Settled"]


async def test_index_html_has_populated_hero_and_no_empty_pills(
    make_harness: Callable[..., Harness],
) -> None:
    h = make_harness()
    response = await h.client.get("/")
    assert response.status_code == 200
    html = response.text
    assert "Agents pay only for answers that check out." in html
    assert "검증된 답에만 돈을 내요." in html
    assert "CBYOCC3HFKWSVLVQ5J7P2YYJYOKOET66Y7ICGCZ44YLYDEMECN7HFS37" in html
    assert "Settled. The answer checked out." in html
    assert "VERIFIED · ledger #6179690" in html
    assert "API failed. Refunded in full." in html
    assert "Fake answer caught. Not paid." in html
    assert "0.0%" in html
    assert "100.0%" in html
    assert "4/4" in html
    assert "15/15" in html
    assert "bench/results.json" in html
    assert "94844fce3bb103df6fb0dceaa9972428ff69ab55b5e209b854c8c169fe334f47" in html
    assert "68b52c74d01d4e30fc6afa2c5c316dade363f55a3cc77618fb84e4d9f1fd1fff" in html
    assert ">VERIFIED<" in html
    assert 'role="switch"' in html
    assert "data:image/svg+xml" in html
    assert 'id="headline"></p>' not in html
    assert 'id="tag"></span>' not in html
    assert 'id="badge"></div>' not in html
    assert "cdn.tailwindcss.com" not in html
    assert "Material+Symbols" not in html
    assert "esc_9f4a" not in html
    assert "e3b0c4" not in html
    assert "1,420 tx/min" not in html
    assert "NODE LATENCY" not in html
    assert "GB7X...K9M2" not in html
    assert "\u2014" not in html
