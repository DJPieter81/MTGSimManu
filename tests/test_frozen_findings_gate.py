"""A registered-deck finding is named, never frozen in a count (blind-spot
class B7).

`tools/check_frozen_findings.py`: every equivalence disagreement on a card
we play is listed by field and card, and triage is a ratchet on named
entries. The gate's rules are checked on synthetic data, so a change to them
cannot quietly pass every finding, and the committed file is checked against
the live derivation.
"""
from __future__ import annotations

import importlib.util
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def _tool():
    spec = importlib.util.spec_from_file_location(
        "check_frozen_findings", ROOT / "tools" / "check_frozen_findings.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _data(findings, ceiling):
    return {"untriaged_ceiling": ceiling, "findings": findings}


U = {"status": "untriaged", "classes": ["UNEXPLAINED"]}
D = {"status": "declared", "reason": "why", "unit": "MA-1",
     "classes": ["UNEXPLAINED"]}


def test_a_named_finding_passes_and_a_new_one_fails():
    t = _tool()
    data = _data({"f|A": U}, 1)
    assert t.problems(data, {"f|A": ["UNEXPLAINED"]}) == []
    probs = t.problems(data, {"f|A": ["UNEXPLAINED"], "f|B": ["UNEXPLAINED"]})
    assert any("new registered-deck finding f|B" in p for p in probs)


def test_a_fixed_finding_still_listed_fails_as_stale():
    t = _tool()
    probs = t.problems(_data({"f|A": U}, 1), {})
    assert any("stale entry f|A" in p for p in probs)


def test_a_declared_finding_needs_a_reason_and_a_unit():
    t = _tool()
    bare = {"status": "declared", "classes": ["UNEXPLAINED"]}
    probs = t.problems(_data({"f|A": bare}, 0), {"f|A": ["UNEXPLAINED"]})
    assert any("needs a reason and a unit" in p for p in probs)
    assert t.problems(_data({"f|A": D}, 0), {"f|A": ["UNEXPLAINED"]}) == []


def test_the_untriaged_count_is_a_ratchet_both_ways():
    t = _tool()
    found = {"f|A": ["UNEXPLAINED"], "f|B": ["UNEXPLAINED"]}
    over = t.problems(_data({"f|A": U, "f|B": U}, 1), found)
    assert any("rose 1 -> 2" in p for p in over)
    under = t.problems(_data({"f|A": U, "f|B": D}, 2), found)
    assert any("fell 2 -> 1" in p for p in under)


def test_every_registered_deck_finding_is_named_in_the_committed_file():
    assert _tool().main([]) == 0
