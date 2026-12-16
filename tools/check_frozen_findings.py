#!/usr/bin/env python3
"""Frozen findings -- blind-spot class B7
(docs/design/2026-11-15_root_cause_blindspot_analysis.md).

A ratchet that pins a COUNT of known disagreements stops the count from
growing, and in doing so turns every finding inside it into anonymous debt:
the check stays green and nobody triages a card. Precedent: since
2026-10-02 `tools/effect_spec_equivalence.py` reported that the legacy
`mana_units` of horizon lands disagreed with the typed MANA_ABILITY hosts
(a "{T}, Pay 1 life" ability tapping for free); the baseline froze the
count, and the lands tapped for free in four registered decks for weeks.

This gate names every finding a count-ratchet hides for the cards we play.
For each registered-deck card (mainboard and sideboard), every equivalence
disagreement of class UNEXPLAINED or DERIVED_COVERAGE_GROWTH (legacy field
vs the typed derivation, no recorded reason) must appear in
`tools/frozen_findings.json`, keyed by field and card:

  * a finding not in the file fails -- triage it (fix it, or add it);
  * an entry no longer found fails as stale -- it was fixed; remove it;
  * an entry is `untriaged`, or `declared` with a reason and the unit that
    closes it; the number of untriaged entries may only fall
    (`untriaged_ceiling`), so triage is a ratchet too, but on named cards.

    python tools/check_frozen_findings.py            # check (CI + pytest)
    python tools/check_frozen_findings.py --list     # untriaged, by field
    python tools/check_frozen_findings.py --write    # regenerate the file:
        keeps every existing status, adds new findings as untriaged, drops
        stale ones and lowers the ceiling (never raises it)
"""
from __future__ import annotations

import collections
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
for p in (ROOT, ROOT / "tools"):
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
FILE = ROOT / "tools" / "frozen_findings.json"
FINDING_CLASSES = ("UNEXPLAINED", "DERIVED_COVERAGE_GROWTH")


def _key(field: str, card: str) -> str:
    return f"{field}|{card}"


def current_findings() -> dict:
    """{field|card: [classes]} for every registered-deck card."""
    import effect_spec_equivalence as eq
    db = eq.load_db()
    templates = eq.deck_templates(db)
    report = eq.run(templates, eq.parse_effects_of(templates))
    out = collections.defaultdict(set)
    for d in report.diffs:
        if d.cls in FINDING_CLASSES:
            out[_key(d.field, d.card)].add(d.cls)
    return {k: sorted(v) for k, v in out.items()}


def load() -> dict:
    if not FILE.exists():
        return {"findings": {}}           # first write sets the ceiling
    return json.loads(FILE.read_text())


def problems(data: dict, found: dict) -> list:
    known = data.get("findings", {})
    out = []
    for k in sorted(set(found) - set(known)):
        out.append(f"new registered-deck finding {k} {found[k]}: triage it "
                   "(fix it, or add it with --write and declare it)")
    for k in sorted(set(known) - set(found)):
        out.append(f"stale entry {k}: no longer found (fixed?) -- remove it "
                   "(--write)")
    for k, e in sorted(known.items()):
        status = e.get("status")
        if status not in ("untriaged", "declared"):
            out.append(f"{k}: status must be 'untriaged' or 'declared'")
        if status == "declared" and not (e.get("reason") and e.get("unit")):
            out.append(f"{k}: a declared finding needs a reason and a unit")
    untriaged = sum(1 for e in known.values()
                    if e.get("status") == "untriaged")
    ceiling = data.get("untriaged_ceiling", 0)
    if untriaged > ceiling:
        out.append(f"untriaged findings rose {ceiling} -> {untriaged}")
    elif untriaged < ceiling:
        out.append(f"untriaged findings fell {ceiling} -> {untriaged}: lower "
                   "untriaged_ceiling in this commit (--write)")
    return out


def write(data: dict, found: dict) -> dict:
    known = data.get("findings", {})
    findings = {}
    for k in sorted(found):
        e = dict(known.get(k) or {"status": "untriaged"})
        e["classes"] = found[k]
        findings[k] = e
    untriaged = sum(1 for e in findings.values()
                    if e.get("status") == "untriaged")
    ceiling = data.get("untriaged_ceiling")
    out = {
        "_doc": ("Every registered-deck equivalence disagreement (legacy "
                 "field vs typed derivation) by name -- blind-spot class "
                 "B7. Gate: tools/check_frozen_findings.py."),
        # Never raised: a new finding written as untriaged pushes the count
        # over the ceiling, so it must be declared before the gate passes.
        "untriaged_ceiling": untriaged if ceiling is None
        else min(ceiling, untriaged),
        "findings": findings,
    }
    FILE.write_text(json.dumps(out, indent=1, sort_keys=True,
                               ensure_ascii=False) + "\n")
    return out


def main(argv=None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    data = load()
    found = current_findings()
    if "--write" in args:
        out = write(data, found)
        print(f"wrote {FILE.name}: {len(out['findings'])} findings, "
              f"untriaged ceiling {out['untriaged_ceiling']}")
        return 0
    if "--list" in args:
        by = collections.defaultdict(list)
        for k, e in data.get("findings", {}).items():
            if e.get("status") == "untriaged":
                field, card = k.split("|", 1)
                by[field].append(card)
        for field, cards in sorted(by.items(), key=lambda kv: -len(kv[1])):
            print(f"{field} ({len(cards)}): {', '.join(sorted(cards))}")
        return 0
    probs = problems(data, found)
    if probs:
        print("Frozen-findings check FAILED (blind-spot class B7):")
        for p in probs:
            print(f"  {p}")
        return 1
    n = len(data.get("findings", {}))
    u = data.get("untriaged_ceiling", 0)
    print(f"Frozen findings OK -- {n} registered-deck findings named, "
          f"{u} untriaged")
    return 0


if __name__ == "__main__":
    sys.exit(main())
