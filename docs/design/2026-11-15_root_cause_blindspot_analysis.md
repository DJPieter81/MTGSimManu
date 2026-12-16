---
title: Root-cause analysis and our blind spots — the defect classes our checks cannot see
status: active
priority: primary
session: 2026-11-15
supersedes: []
superseded_by: []
depends_on:
  - docs/design/rules-foundation-sweep-tracker.md
  - CLAUDE.md
tags:
  - root-cause-analysis
  - blind-spots
  - process
  - ci
summary: |
  Every defect found from 2026-11-08 to 2026-11-15 is classified by WHY our
  checks missed it, not only by what it broke. Six blind-spot classes cover
  all of them. The largest is a second code path answering, with a cheap
  proxy, a question the engine already has one owner for. The second is a
  legacy or name-keyed path that implements part of a card and silently
  drops the rest. Tests, ratchets, the rules auditor and field runs passed
  on every one of these defects. They were found by independent adversarial
  review and by outlier-driven field diagnosis. The protocol: every defect
  gets a root cause AND a blind-spot class AND a generic detector for the
  class (or a recorded reason there is none), and the detector is swept
  over the whole codebase for siblings before the unit closes.
---

# Root-cause analysis and our blind spots

## Why this document

The simulator is mature enough that the remaining defects are not where we look. In this stretch:
- **Every defect passed every existing check:** the unit tests, the abstraction, magic-number, single-owner and zone ratchets, 0 rules-auditor violations in every field run, and green CI.
- **They were found by** two adversarial review rounds (independent agents told to refute a unit) and two outlier-driven field diagnoses (independent agents replaying the most lopsided cells).

So fixing each root cause is not enough. Each one points at a **blind spot**: a class of defect our process cannot see. A blind spot, once named, gets a generic detector, and the detector finds the siblings.

## The defects and their classes (2026-11-08 to 2026-11-15)

| Defect | Found by | Blind-spot class |
|---|---|---|
| Summoner's Pact's name-keyed handler dropped "pay … or lose the game" | goldfish log (the human read it) | B2 partial implementation |
| Five token spells dropped their delayed exile (Feral Lightning …) | host harness, on the grammar change | B2 partial implementation |
| Relic of Progenitus's activated ability registered as an enter effect | field diagnosis (Tron) | B2 partial implementation |
| Eldrazi Temple's mana restriction deliberately unenforced | field diagnosis (Tron) | B2 partial implementation |
| Shock payment: castability judged by colour sets, not pips | adversarial review (PE) | B1 proxy for an owner (`can_cast`) |
| Pay-or-else offer: payability judged by mana total | adversarial review (LG) | B1 proxy for an owner (`mana_payable`) |
| Removal guards counted creatures, not legal targets | field diagnosis (Zoo) | B1 proxy for an owner (`can_be_targeted`) |
| Land colours read from `produces_mana` (Crumbling Vestige) | my own trace while fixing | B1 proxy for an owner (`land_mana_units`) |
| Delayed returns ran `trigger_etb`, not the enter owner | field diagnosis (Zoo) | B1 proxy for an owner (`_handle_permanent_etb`) |
| Urza's Saga wrote zones by hand | sweep while fixing EN | B1 proxy for an owner (the zone funnel) |
| "Each opponent discards": the victim's choice went through the caster's ranking | adversarial review (HA) | B3 choice by the wrong chooser |
| Bounce-land return chosen by the engine (tapped, then fewest mana) | field diagnosis (Tron) | B3 choice in the wrong layer |
| Hand attack ranked by a type key ("counters first") | adversarial review (HA) | B4 valuation not in one currency |
| Shock life priced against board power only, not burn in hand | adversarial review (PE) | B4 valuation not in one currency |
| Hollow One's Vengevine has no green source in its list | field diagnosis (Tron) | B5 data validity |
| Every one of the above passed tests, ratchets, auditor and CI | — | B6 measurement blind spot |

## The six blind-spot classes

### B1. A proxy for an owned question (the largest class)
The engine owns questions in one place each: castability (`GameState.can_cast`), payability (`CastManager.mana_payable`), targetability (`target_solver.can_be_targeted`), the colours a source taps for (`ManaPayment.land_mana_units`), what happens on entering (`_handle_permanent_etb`), and zone changes (the zone funnel). A second path that answers the same question with a cheaper proxy is right on the common board and wrong on the edge, and the edge is where the games are decided:
- a colour set instead of pips;
- a creature count instead of legal targets;
- a mana total instead of colours;
- printed data instead of what a land actually taps for;
- a template queue instead of the enter owner.

**Why we missed it:** `check_single_owner` pins only three owned questions (targets, damage and life, counters). The proxies sit outside its view.

**Generic detector:** name every owned question with its owner and its known proxies, and ratchet the proxies.

| Proxy | Count today | Owner |
|---|---|---|
| a creature count used as "has a target" (`opp_creature_count == 0`, `not opp.creatures`) | 4 | `can_be_targeted` |
| `produces_mana` read in `ai/` | 35 | `land_mana_units` for tap colours |
| `available_mana_estimate` compared against a cost in `engine/` | 2 | `mana_payable` |
| `trigger_etb` called outside the enter owner | 1 (the game-start Leyline, legitimate) | `_handle_permanent_etb` |

### B2. A partial implementation behind a name-keyed or legacy path
A card resolved by a name-keyed handler (69 remain) or a legacy branch does what the handler author wrote, not what the card says. Clauses the handler never mentions are silently dropped: a delayed trigger, a restriction, an activation turned into an enter effect. Nothing compares the handler's behaviour with the card's oracle.

**Why we missed it:** the effect grammar census counts what the grammar refuses, not what a legacy handler omits.

**Generic detector:** a clause-coverage census for registered-deck cards. Every oracle clause of every card in a registered deck is executed by the dispatcher, owned by a typed field, or listed as a known gap with its reason. A clause none of the three accounts for is a finding.

### B3. A choice made by the wrong chooser or in the wrong layer
The rules say who chooses: the caster picks for a hand attack, the discarder picks for "each opponent discards", the controller picks which land a bounce land returns. The engine made a strategic pick itself (bounce land), or passed the right chooser the wrong role (`self_discard=False` for the discarder).

**Why we missed it:** "engine enforces, AI chooses" is a convention with no detector.

**Generic detector:** every `max` / `min` / `sort(key=…)` over candidates in `engine/` (66 today) is either a rules-forced ordering, annotated, or a callback to the chooser the rules name. Ratchet the unannotated count.

### B4. A valuation not in one currency
Lexicographic type keys ("counters first") and hand-set weights (a counter worth 6 against a keystone worth 100) are right on the case that motivated them and wrong on the next. Adversarial review refuted both.

**Generic detector:** none mechanical. The protocol is that every AI comparison is stated in the one currency (position value or turns to win), and a strategy-lens reviewer checks that before the unit closes.

### B5. Data validity
A decklist whose spells its own mana base cannot cast (Hollow One's Vengevine with no green source). A gameplan naming cards the deck does not play (already checked by `check_gameplan_consistency`). Expected bands that may be optimistic.

**Generic detector:** a deck colour-feasibility check. Every nonland spell's coloured pips can be produced by some subset of the deck's lands. Run it in CI next to the gameplan consistency check.

### B6. A measurement blind spot
Our checks only see what they were told to look for:
- the auditor checks the invariants we wrote;
- unit tests encode their author's reading of the rule;
- a field run at n=20 cannot see a 1-point fix;
- a replay read by the person who wrote the fix confirms the fix's hypothesis.

Every defect above passed all four.

**What found them:**
- independent adversarial review: two lenses (comprehensive rules and strategy), given the diff and tests but not the author's conclusions, told to refute;
- outlier-driven field diagnosis: the most lopsided cells, replayed by an independent agent that must cite log lines and say "rules error or decision error".

**Generic detector:** make both standing steps, not occasional ones (see the protocol below).

### B7. A baseline that freezes a detector's findings (added 2026-12-15)
A ratchet pins a **count** of known disagreements. The count stays flat, the check stays green, and every finding in it becomes anonymous debt that nobody triages.

**The case:** from 2026-10-02, `tools/effect_spec_equivalence.py` reported that the legacy `mana_units` of horizon lands disagreed with their typed MANA_ABILITY hosts. A "{T}, Pay 1 life" ability was tapping for free. The baseline (`fields.mana_units`: 215 UNEXPLAINED and 156 DERIVED_COVERAGE_GROWTH pool-wide) froze those counts. Fiery Islet, Sunbaked Canyon, Silent Clearing, Horizon Canopy and Nurturing Peatland went on tapping for free in five registered decks.

**Why we missed it:** the ratchets did exactly what they were built to do, which is stop growth. None of them asked whether a pinned finding touched a card we play.

**Generic detector:** `tools/check_frozen_findings.py`, a hard gate in CI. Every registered-deck equivalence disagreement (UNEXPLAINED or DERIVED_COVERAGE_GROWTH) is named by field and card in `tools/frozen_findings.json`:
- a new finding fails;
- a fixed one still listed fails;
- a declared one needs a reason and the unit that closes it;
- the untriaged count may only fall.

**Extending it:** the other count baselines (census unmodelled spans for deck cards, the effect-parser `f`) are its next inputs.

### B8. A rules unit without its AI consumer (added 2026-12-15)
The engine performs an effect correctly, but the decision layer neither plans for it nor values it.

**The case:** units GZ and OC made Vengevine's graveyard return work, and changed no `ai/` file. The strategy-lens review found three things:
- the AI scored a second creature spell identically with or without graveyard Vengevines, and cycled where casting two creatures was exact lethal;
- the discard ranking protected Vengevine through its `combo` tag and binned castable threats;
- opponents' threat and removal valuations never see a creature that will come back.

**Why we missed it:** the unit's tests, harness and auditor all check the *rule*. Nothing asks whether the decision layer reads the new behaviour, and a field arm cannot tell "the engine does it" from "the AI uses it".

**Generic detector (process, standing):** every rules unit that changes what a card does names its AI consumer and lands a decision test (or a golden decision position) for it, or records why none is needed. This is a field in each tracker section.

## The protocol (standing, from 2026-11-15)

For every defect, before the unit closes, record five things in its tracker section:

1. **Symptom:** card level, with the log line.
2. **Root cause:** the mechanism, with no card name.
3. **Blind-spot class:** B1–B6, or a new class with its definition, and the question "why did every existing check pass?".
4. **Generic detector:** the ratchet, census or invariant that catches the class, or the recorded reason none can.
5. **Sweep:** run the detector over the whole codebase. Fix every sibling, or list it with the reason it is left.

And three standing steps:
- **Adversarial review of every plan** before it runs: an independent reviewer is given the plan and the code, not the author's reasoning, and told to refute it. Each objection is adopted or answered in the plan file first.
- **Adversarial review per unit:** two independent reviewers (rules lens, strategy lens) on every rules or AI unit, told to refute. A refutation becomes a failing test and a fix, or a recorded correction.
- **Outlier-driven diagnosis per field run:** after each field run, the most out-of-band decks (both directions) get an independent replay diagnosis that must cite log lines and classify each cause. A cause found this way enters this ledger like any other.

## Ledger (counts per class; update with each unit)

| Class | Count this stretch | Detector status |
|---|---|---|
| B1 proxy for an owned question | 6, plus 2 siblings found by the sweep | **ratchet built** (`tools/check_owner_proxies.py`, in CI); sweep done for target_count, mana_total_pay and enter_queue; tap_colours (31 reads in ai/) baselined, sweep open |
| B2 partial implementation | 5 (LE-C1: one legacy resolver, written from one card, run for 20 cards by a substring gate -- B1 too) | clause-coverage census to build; next: the claimed-but-unperformed census (a handler claims a card whose typed host has verbs it never performs) |
| B3 wrong chooser or layer | 3 (LE-C1: the engine set the AI's post-combo push windows; moved to `ai/`, the engine records a fact) | engine-pick ratchet to build |
| B4 valuation not in one currency | 2 | strategy-lens review (standing) |
| B5 data validity | 1 | **check built** (`tools/check_colour_feasibility.py`, hard gate in CI); its sweep surfaced two engine gaps (units GZ and MA, below) |
| B6 measurement blind spot | all of the above | adversarial review and outlier diagnosis (standing) |
| B7 a baseline freezes findings | 517 registered-deck findings across 64 fields, hidden in counts | **gate built** (`tools/check_frozen_findings.py`); 22 declared (`mana_units`, with units MA-1/1b/2/3/4), 495 untriaged, ratchet falling |
| B8 rules unit without AI consumer | GZ, OC (Vengevine return unvalued; discard protects it) | process detector: AI consumer + decision test per rules unit; GZ-AI1/2 queued |

**Build order for the detectors:**
1. B1 proxy ratchet (cheap greps over the codebase);
2. B5 colour-feasibility check (cheap; one known finding);
3. B2 clause-coverage census (the largest payoff: 69 name-keyed handlers);
4. B3 engine-pick ratchet.

## Sweep log

**2026-11-15, B1 owner-proxy sweep** (`tools/check_owner_proxies.py --list`):

| Category | What the sweep found | Outcome |
|---|---|---|
| target_count | 4 hits, all legitimate: a blocker count in combat, a board wipe that does not target, "nothing at all to remove" with legal targets gated after it, the HX guard's "no creature at all" | annotated; baseline 0 |
| mana_total_pay | **2 real siblings.** The counter-tax offer (Mana Leak, Spell Pierce …) and the ward-tax offer judged payment by untapped sources only, so a player with floating mana was never asked | routed through `CastManager.mana_payable` (`optional_costs._generic_mana_payable`); test red first; baseline 0 |
| enter_queue | 1 hit, legitimate: a Leyline that begins the game on the battlefield does not enter (CR 103.6) | annotated; baseline 0 |
| tap_colours | 31 reads of `produces_mana` in ai/ | baselined at 31; open sweep (many are colour-identity reads for planning, which are legitimate) |

**2026-11-15, B5 colour-feasibility sweep** (`tools/check_colour_feasibility.py --list`). Five cards across three lists cannot be cast by their own list's mana. None is a plain list error. Two of them are engine gaps the check exposed:

| Deck | Card | Why it is played uncast | Outcome |
|---|---|---|---|
| Goryo's Vengeance | Atraxa, Grand Unifier | reanimation target | declared |
| Goryo's Vengeance | Wear // Tear | the Tear half costs {W}; the template carries one face's cost | declared (checker limit: split faces) |
| Hollow One | Vengevine | returns itself from the graveyard | **engine gap, unit GZ** |
| Hollow One | Faerie Macabre | its "discard ~" ability works from hand | **engine gap, unit GZ** |
| Pinnacle Affinity | Ethersworn Canonist | paid by Spire of Industry's "pay 1 life: any colour" | **engine gap, unit MA** |

- **Unit GZ (B2, partial implementation):** an ability whose cost or effect moves its own card out of a zone functions only from that zone (CR 113.6k). The grammar homes every such host on the battlefield, except channel (hand). The cast, step and activation carriers scan only the battlefield. So graveyard and hand abilities never function: Vengevine never returns, and Faerie Macabre is never activated. Why every check passed: the census counts what the grammar refuses, and these hosts parse cleanly with the wrong home. The rules auditor has no invariant for "an ability functions from the zone it says". Class: 112 pool cards return themselves from a graveyard; hand-homed activations come on top.
- **Unit MA (B2, partial implementation):** a land's mana abilities with an additional cost, an activation condition or a spending restriction are left out of `mana_units` on purpose (`OracleTextParser.detect_land_mana_units`: "not always-available production"). So, for example, Spire of Industry taps for {C} only. Verified: with Spire and an artifact on the battlefield, `GameState.can_cast` refuses a {1}{W} spell. Class: 91 lands whose printed colours exceed their parsed units; 6 are in registered lists (Abstergo Entertainment, Cavern of Souls, Gemstone Caverns, Mystic Gate, Spire of Industry, The Mycosynth Gardens). Why every check passed: the payment owner is internally consistent, and nothing compares a land's units with its printed mana abilities.

**2026-12-15, B7 frozen-findings sweep** (`tools/check_frozen_findings.py --list`):
- 517 registered-deck disagreements across 64 equivalence fields were frozen inside count baselines.
- **The first field triaged is `mana_units`**, with 22 findings. Three different mechanisms are behind them:
  - **Fallback, free:** the horizon lands pay no life.
  - **Costed line dropped, under-producing:** Spire, Gemstone Caverns, the filter lands, Cavern.
  - **Lines merged, parameter dropped:** the Verges' condition; Delighted Halfling's and Eldrazi Temple's restrictions.
- In three of the cases the typed derivation is the wrong side: Shivan Reef, Talisman and Arena of Glory, where it sums alternative abilities.
- Each finding is declared with its unit.
- **The largest untriaged fields:** `has_recurring_trigger` (55), `has_landfall` (45), `requires_creature_target` (41), `has_destroy_or_exile` (22) and `has_draw_effect` (22). Triage goes rules-executed fields first.
