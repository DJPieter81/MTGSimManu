# CLAUDE.md — MTG Game Simulator

## ABSTRACTION CONTRACT (read before any engine/AI code change)

**Workflow: invoke the `abstract-first` skill (`.claude/skills/abstract-first/SKILL.md`) before any `engine/` or `ai/` change.** It turns a card-level symptom into a sized, typed, single-owner mechanic fix; size the class first with `python tools/class_census.py "<oracle regex>" [--field <typed field>]`.

The slogan "no patches, solve holistically" does not bind. These rules do. They apply to every change in `engine/` and `ai/`. Before writing the diff, answer all four:

1. **Class size** — how many of Modern's 20k+ cards could legitimately hit this code path? If fewer than 10, you are patching. Stop. Find the mechanic.
2. **Subsystem** — which single module owns this rule? If the change spans 2+ modules, the boundary is wrong; fix the boundary first.
3. **Failing test, rule-phrased** — write the test before the fix. The test name describes the *mechanic*, not the card. "equipment instance_id stacks correctly" — yes. "Cranial Plating works" — no. If you can't phrase the rule without naming a card, you don't understand the bug yet.
4. **Knowledge location** — card-specific knowledge lives in oracle text, MTGJSON, or `decks/gameplans/*.json`. NEVER in `.py` source. The engine is mechanic-driven; the AI scoring layer reads card-specific weights from gameplan JSON via a documented hook.

### Hard prohibitions (CI-enforceable)

- **No new `card.name == "X"` or `name in {…}` in `engine/` or `ai/`.** Pre-commit ratchet (`tools/check_abstraction.py`) blocks any commit that *increases* the count from `tools/abstraction_baseline.json`. Reducing the count requires explicitly lowering the baseline in the same commit. True exceptions (enum checks, supertypes) get `# abstraction-allow: <reason>` on the line.
- **No new hardcoded deck-name conditionals in `engine/` or `ai/`.** Pre-commit ratchet (`tools/check_abstraction.py`'s deck-gate detector) blocks any commit that increases the count from `tools/abstraction_baseline.json`'s `deck_gate_count`. If the gate controls a *mechanic* (combo-land priority, fast-mana priority, color-fix preference), use a tag/oracle predicate or per-archetype config in `decks/gameplans/*.json` / `ai/strategy_profile.py` instead. True exceptions get `# abstraction-allow: <reason>` on the line. Class D from `docs/design/2026-05-04_modern_combo_audit_methodology.md`.
- **No new bare numeric literal in `ai/*.py` outside the excluded infra modules.** CI ratchet (`tools/check_magic_numbers.py`) blocks any commit that increases a file's count from `tools/magic_numbers_baseline.json`. Replace with a named constant in `ai/scoring_constants.py` (with inline justification comment) or derive from a primitive (`ai/clock.py`, `ai/bhi.py`, oracle predicates). True rules-constants get `# magic-allow: <reason>` on the line. The script is the single source of truth: `python tools/check_magic_numbers.py [--list]`.
- **No new card-name-keyed registry entry.** CI ratchet
  (`tools/check_card_name_registry.py`) pins the count of
  `EFFECT_REGISTRY.register("Card Name", …)` entries — the surface
  `check_abstraction.py`'s regex cannot see. It may only SHRINK: growth fails
  CI (build the mechanic class instead — parse the shape once into a typed
  `CardTemplate` field and dispatch off it, or refuse the variant outright),
  and a reduction must lower the baseline in the same commit so the ceiling
  cannot be silently re-filled. Precedent: the X-creature-tutor consolidation
  deleted `green_suns_zenith_resolve`, taking the count 97 → 96.
- **No new numeric threshold without a test that names the rule it encodes.** A literal `0.7` with no comment, no constant name, and no test is a magic number; it gets reverted on review.
- **No fix without a failing test in the same diff.** Test goes red first, then the fix lands and turns it green. Both in the same commit.
- **One code path owns each rule.** CI ratchet (`tools/check_single_owner.py`)
  pins — may only fall — the count of second paths that re-implement a
  rule's check: target picks outside `engine/target_solver`
  (`can_be_targeted` / `card_effects.legal_targets`), damage or life
  writes outside `engine/damage.py`, counter writes outside
  `CardInstance.add_plus_counters`. The 2026-09 rules defects (an ETB
  handler exiling a hexproof creature, a handler placing X counters the
  engine had already placed) lived in exactly such paths. True exceptions
  get `# single-owner-allow: <reason>` on the line.
- **A rules gap found in a replay lands with three things in one commit:
  the failing test, the fix, and its rules-audit invariant.** The auditor
  (`engine/rules_audit.py`, opt-in via `run_meta.py --rules-audit`,
  ranked by `tools/rules_audit_report.py`) records CR-phrased violations
  across whole matrix runs; units after it are chosen from that ranking
  and from the generated coverage census (`tools/keyword_coverage.py` →
  `docs/design/rules_coverage.md`), not from the next replay a reader
  happens to open. Replays remain the tool for naming a subsystem once
  the census points at a cell.
- **No second diagnostic phase on an outlier without a Bo3 replay-based root cause first.** Documentation is not progress.
- **No plan-file proliferation at root.** Root-level `.md` is restricted to: `README.md`, `CLAUDE.md`, `PROJECT_STATUS.md`, `MODERN_PROPOSAL.md`, `CROSS_PROJECT_SYNC.md`. New design/plan docs go in `docs/design/` or `docs/proposals/` with frontmatter (`status`/`priority`/`summary`). Single-shot task files (`OVERNIGHT_*.md`, `*_FIX_PLAN.md`) belong in `docs/history/plans/` once finished.
- **No `_V2`/`_V3` filename versioning anywhere.** Supersession is recorded via frontmatter `superseded_by` on the original doc, never by spawning a sibling. `tools/check_doc_hygiene.py` enforces both this and the root allowlist.

### Loop-break (session protocol)

If three consecutive commits target the same outlier deck without moving the win rate toward its expected band: **halt**. Run `run_meta.py --bo3` against the worst matchup, identify the exact turn where EV diverges from correct play, name the responsible subsystem in writing in `docs/` (with frontmatter `status: active`, `priority: primary`). No further code until that document exists. This is the cure for the diagnostic-loop trap recorded in PROJECT_STATUS.md (three documentation-only phases, zero WR movement).

### Enforcement (in firing order)

1. **GitHub Actions CI** — `.github/workflows/abstraction-contract.yml` runs on every push to `main` and every PR. This is the binding mechanism; it cannot be bypassed regardless of how the commit was made (Claude session, web UI, github.dev, local clone). A failed check blocks the merge.
2. **pytest** — `tests/test_abstraction_contract.py` wraps the ratchet so the existing `python -m pytest tests/ -q` rule catches contract violations before push. Run this after engine/AI changes (already in the standard workflow).
3. **Pre-commit hook (optional, local only)** — `.git-hooks/pre-commit` calls the same script. Activated per-clone via `bash tools/install_hooks.sh`. Useful for fast feedback in local Claude Code sessions; redundant in fresh containers and irrelevant for github.dev / web UI commits.

The script `tools/check_abstraction.py` is the single source of truth — runnable standalone (`python tools/check_abstraction.py [--list]`) and called by all three layers above.

## ROOT-CAUSE ANALYSIS (standing, from 2026-11-15) — fix the blind spot, not only the bug

The simulator is mature: the defects that remain are the ones our checks
cannot see. From 2026-11-08 to 2026-11-15, **every defect found had passed
every existing check**: tests, ratchets, 0 rules-auditor violations in every
field run, and green CI. Independent adversarial review and outlier-driven
field diagnosis found them. So a fix is not finished when the bug is gone.
It is finished when we know **why our process missed it** and the miss is
closed for the whole class.

Full analysis and ledger: `docs/design/2026-11-15_root_cause_blindspot_analysis.md`.

**For every defect, record five things in its tracker section before the unit closes:**

1. **Symptom:** card level, with the log line.
2. **Root cause:** the mechanism, with no card name.
3. **Blind-spot class**, and "why did every existing check pass?":
   - **B1 a proxy for an owned question:** a second path answers what an
     owner already answers, with a cheaper proxy. Castability → `GameState.can_cast`;
     payability → `CastManager.mana_payable`; targetability →
     `target_solver.can_be_targeted`; tap colours →
     `ManaPayment.land_mana_units`; entering → `_handle_permanent_etb`; zone
     changes → the zone funnel. Typical proxies: a creature count for "has a
     target", a colour set for pips, a mana total for colours,
     `produces_mana` for tap colours, `trigger_etb` for entering.
   - **B2 a partial implementation:** a name-keyed or legacy handler does
     what its author wrote, not what the card says; clauses it never mentions
     are silently dropped (a delayed trigger, a restriction, an activation
     made an enter effect).
   - **B3 the wrong chooser or layer:** the engine makes a strategic pick, or
     the chooser the rules name gets the wrong role.
   - **B4 a valuation not in one currency:** type keys or hand-set weights in
     place of position value or turns to win.
   - **B5 data validity:** a list or gameplan that cannot do what it declares
     (spells its own mana base cannot cast).
   - **B6 a measurement blind spot:** the check only sees what it was told to
     look for.
   - **B7 a baseline that freezes findings:** a ratchet pins a COUNT of
     known disagreements, so each finding in it becomes anonymous debt and
     the check stays green. Registered-deck findings are named, never
     counted (`tools/check_frozen_findings.py`). Precedent: horizon lands
     tapped for free for weeks while the equivalence check had flagged them.
   - **B8 a rules unit without its AI consumer:** the engine now performs an
     effect correctly, but the AI neither plans for it nor values it (units GZ
     and OC changed no `ai/` file; the AI cycled where casting two creatures
     returned two Vengevines for lethal). Every rules unit that changes what a
     card does names its AI consumer and lands a decision test for it, or
     records why none is needed.
   - Or a **new class**, defined in the analysis doc.
4. **Generic detector** for the class (ratchet, census or invariant), or the
   recorded reason none can exist.
5. **Sweep:** run the detector over the whole codebase. Fix every sibling, or
   list it with its reason. A root cause found once usually has siblings: in
   this stretch, 6 defects shared B1.

**Three standing steps (B6 is closed by doing them, not by intending to):**

- **Adversarial review of every plan, before it is executed** (user directive,
  2026-11-15: "always have an adversarial review of plans"). An independent
  reviewer gets the plan and the code it touches, never the author's reasoning,
  and is told to refute it: a wrong owner or layer, a class sized by the wrong
  regex, a measurement that cannot see the effect, a sequencing trap (a
  measurement invalidated by pending work), a cheaper or more general route.
  Each objection is answered in the plan file (adopted, or rejected with the
  reason) before the first step runs.
- **Every plan carries a root-cause and blind-spot reflection** (user directive,
  2026-11-15). For each step: the root cause it addresses (mechanism, no card
  name), its blind-spot class, why every existing check passed, and the
  detector that closes the class. A plan that only lists fixes is incomplete.

- **Adversarial review per rules or AI unit:** two independent reviewers, a
  comprehensive-rules lens and a strategy lens. Each gets the diff and tests,
  never the author's conclusions, and is told to refute (default "refuted"
  when uncertain). A refutation becomes a failing test and a fix, a revert, or
  a recorded correction. Round 2 (2026-11-13) refuted all three units it
  reviewed, at least in part, and one was reverted.
- **Outlier-driven diagnosis per field run:** the most out-of-band decks, in
  both directions, get an independent replay diagnosis. It must cite seed,
  game, turn and log line, classify each cause as a RULES or DECISION error,
  and say what it ruled out. Its causes enter the ledger like any other.

**Do not** keep tuning a deck's number with point fixes once field runs stop
moving it (each of the last six units moved the field under 1.5pp). Diagnose
the field as a whole, and close blind-spot classes.

## Sequencing rules (standing) — plan the run, not just the step

Long measurements here cost 20 minutes to 4 hours. Three failures recur when
a step is launched without planning the sequence around it. Check all three
BEFORE starting any sim run:

0. **Set `MTG_LLM_DECISION_SCORER_OFFLINE=1` on every local sim run.** Without
   it, `ai/llm_decision_scorer.weight` makes a LIVE LLM call inside the
   decision loop: ~4x slower AND non-deterministic, so the run is neither
   reproducible nor comparable to CI (which sets the flag). The trap is that
   the cost is invisible when `pydantic_ai` is absent — `_get_agent()` returns
   None and the path is free — so installing that package silently turns live
   scoring on. Precedent: a 4x slowdown was measured, blamed on an engine fix,
   and written up before profiling showed the real cause
   (docs/diagnostics/2026-08-30_post_cage_fix_perf_and_provisional_wr.md).
1. **Will pending work invalidate this measurement?** If a fix is merging (or
   in review) that changes the code path being measured, the numbers are
   stale on arrival. Merge first, then measure. Precedent: four field sweeps
   were launched, the phantom-Cage fix merged mid-flight, and the results
   described an engine that no longer existed.
2. **Is the machine quiet, and does this tool tolerate load?** Anything that
   runs games is wall-clock sensitive because `GAME_TIMEOUT_SECONDS`
   truncates mid-game. Under contention that silently corrupts results —
   Affinity once moved 13.8pp from this alone. Tools that WRITE fixtures must
   neutralise the deadline (`tools/refresh_wr_baseline.py` and
   `tests/test_wr_baseline_anchor.py` both do; they share the constant so
   they cannot diverge). Verify with `cat /proc/loadavg` first.
3. **Can independent work run in parallel?** Disjoint test chunks, sweeps of
   different decks, and worktree agents are independent. Running them
   serially on an idle 4-core box wastes wall-clock for nothing.

**And do not theorise ahead of cheap evidence.** When a suite fails, run the
other half before proposing a cause: chunk halves are ~12 min each and name
the test outright. A hypothesis stated from partial data has to be retracted
when the cheap command finally runs, which costs more than the command did.

## Workflow rules (standing)

- **Open a PR after pushing a feature-branch commit.** The default
  Claude Code rule is "no PR unless asked"; on this project the user
  has standing approval to open a PR whenever work is pushed to a
  `claude/*` branch. Title the PR from the top-level commit and use
  the standard `## Summary` / `## Test plan` body template. Don't wait
  to be asked each session.

## Project Overview

Magic: The Gathering Modern-format game simulator with EV-based AI decision-making. Simulates full games between 16 competitive decks with strategic AI (mulligans, spell casting, combat, targeting, counterspells, evoke, storm chains, reanimation, cascade, blink).

**Python 3.11** — runtime depends on `pydantic>=2.0` (typed
schemas for the decision kernel, see `ai/schemas.py`).  All other
dependencies are stdlib.  Sims remain deterministic and offline.

## Required Data File

**`ModernAtomic.json`** must be in the project root. If missing, reassemble from parts:

```bash
python3 merge_db.py
```

**Never hand-roll the merge.** `merge_db.py` is the single source of truth:
it globs *all* `ModernAtomic_part*.json` files, merges them in numeric order
(part10 after part9 — lexicographic order would let stale parts win), and
handles both part shapes (`{"meta","data"}` wrapper and bare card dict).
Every part file must carry MTGJSON provenance (`meta.version`) — enforced by
`tests/test_db_part_provenance.py`. Two incidents inform these rules: a
hand-rolled parts-1-8 recipe ran sessions on silently stale DBs (2026-07-05
CI failures on PRs #451/#454), and an unprovenanced ninth part shipped 30
fabricated card texts on 2026-05-10, removed 2026-07-05 (root cause of the
Storm-vs-Dimir canonical-DB outlier — see
`docs/diagnostics/2026-07-05_storm_dimir_canonical_gap.md`). New card data
enters via `update_modern_atomic.py` from a real MTGJSON export, never by
hand-authoring a part file.

## Quick Reference — run_meta.py

```bash
python run_meta.py --list                              # all 16 decks
python run_meta.py --deck storm                        # deck profile + gameplan
python run_meta.py --matchup storm dimir -n 50         # win rate (N games)
python run_meta.py --field storm -n 30                 # one deck vs all
python run_meta.py --matrix -n 20                      # full 16x16 matrix
python run_meta.py --matrix --decks 8 -n 50            # top 8 only
python run_meta.py --verbose zoo omnath -s 42000        # game log
python run_meta.py --trace zoo omnath -s 42000          # full AI reasoning
```

| Tool | Command |
|------|---------|
| **List decks** | `python run_meta.py --list` |
| **Deck profile** | `python run_meta.py --deck storm` |
| **Head-to-head** | `python run_meta.py --matchup storm dimir -n 50` |
| **Field sweep** | `python run_meta.py --field storm -n 30` |
| **Meta matrix** | `python run_meta.py --matrix --decks 8 -n 30` |
| **Bo3 play-by-play** | `python run_meta.py --bo3 storm dimir -s 55555` |
| **Single-game (diagnostic)** | `python run_meta.py --matchup storm dimir -n 10 --bo1` |
| **Deck audit** | `python run_meta.py --audit affinity -n 60` |
| **Game log** | `python run_meta.py --verbose storm dimir -s 42000` |
| **AI reasoning** | `python run_meta.py --trace storm dimir -s 42000` |
| **HTML Bo3** | `python run_meta.py --bo3 "D1" "D2" -s SEED > replays/log.txt && python build_replay.py replays/log.txt out.html SEED` |
| **Import deck** | `python import_deck.py "Deck Name" decklist.txt` |
| **Save results** | `python run_meta.py --matrix -n 50 --save` |
| **Load results** | `python run_meta.py --results` |
| **Run tests** | `python -m pytest tests/ -q` |

**Detailed game analysis:** When asked for a detailed game log, play-by-play, Bo3 match log, game simulation, or match audit, use:
```bash
python run_meta.py --bo3 storm affinity -s 55555
```
Synonyms: `--bo3`, `--match`, `--play-by-play`, `--pbp`, `--detailed`, `--game-log`, `--simulate`

This produces a comprehensive log with: die roll, mulligan decisions, opening hands, turn-by-turn board states (creatures, permanents, life totals, hand sizes, lands), all spells cast, stack resolution, combat, and game result. Best-of-3 format with proper alternation.

**Aliases work:** storm, zoo, dimir, omnath, 4c, 5c, energy, boros, jeskai, blink, tron, amulet, goryos, prowess, affinity, cascade

**Python API:**
```python
from run_meta import run_meta_matrix, run_matchup, run_field, inspect_deck
from run_meta import run_verbose_game, run_trace_game, run_bo3, audit_deck
from run_meta import print_matrix, print_matchup, print_field
```

**Standard seeds:** matchups start at 50000 (step 500), matrix at 40000 (step 500).

**Before registering any new deck or updating meta shares — check DB freshness:**
```bash
# Check when the card DB was last updated
python3 -c "
import json, glob, os
parts = sorted(glob.glob('ModernAtomic_part*.json'))
if parts:
    age_days = (os.path.getmtime(parts[0]))
    import time
    age = (time.time() - age_days) / 86400
    print(f'ModernAtomic parts last modified: {age:.0f} days ago')
    if age > 14:
        print('WARNING: DB may be stale — new sets may be missing. Run update_modern_atomic.py')
    else:
        print('DB is recent — OK to proceed')
else:
    print('No ModernAtomic parts found — run update_modern_atomic.py')
"
# If stale or new sets released since last update:
python3 update_modern_atomic.py
git add ModernAtomic_part*.json
git commit -m "chore: refresh ModernAtomic for new sets"
git push origin main
```

**New Modern-legal sets to watch (2026):** Lorwyn Eclipsed (Jan 2026), TMNT (Feb 2026), Secrets of Strixhaven (Apr 24 2026), Marvel Super Heroes (Jun 26 2026), The Hobbit (Aug 14 2026), Reality Fracture (Oct 2 2026) — all in the DB as of the MTGJSON 5.3.0+20261031 refresh (2026-11-01; mtgjson.com is reachable from the session again). Next: Star Trek (Nov 13 2026).

**Import a new deck:**
```bash
python import_deck.py "Deck Name" decklist.txt
python import_deck.py "Deck Name" --archetype control < decklist.txt
```
Auto-detects archetype, generates gameplan, prints code to paste into modern_meta.py.

## Available Decks (16)

Boros Energy, Jeskai Blink, Ruby Storm, Affinity, Pinnacle Affinity, Eldrazi Tron, Amulet Titan, Goryo's Vengeance, Domain Zoo, Living End, Izzet Prowess, Dimir Midrange, 4c Omnath, 4/5c Control, Azorius Control, Azorius Control (WST)

**Known DB gaps:** ~~`The Legend of Roku` and `Sink into Stupor`~~ — both now resolved after ModernAtomic refresh (Apr 2026). All 16 decks sim correctly.

## Match format: Bo3 by default (canonical)

`python run_meta.py --matrix`, `python run_meta.py --matchup`, and `python run_meta.py --field` all default to **Bo3 with sideboarding**. This reflects real-world Modern. The Python API mirrors the CLI: `run_meta_matrix`, `run_matchup`, `run_field`, and `run_sigma` all default to `bo3=True`.

**Why Bo3 is canonical (2026-05-04 directive):**
> "Many people sideboard against artifacts. So we should rely on g1 stats, should always be bo3. We should note this throughout."

Bo1 evaluation systematically over-rewards decks whose worst matchups are answered by **sideboard hate** that opponents lack in their mainboard. The canonical case is **Affinity** — opponents carry 2-3 artifact destroyers in their SB, near-zero in MB, so Bo1 sees an unrealistic pre-board world that inflates Affinity by ~15-25pp on the matrix. The same effect distorts evaluations of any hate-sensitive archetype (graveyard combo, Storm, Stax).

**Use `--bo1` to force a single-game run for diagnostic purposes only.** Never use Bo1 numbers as the basis for tournament-relevant WR claims; they describe a world without sideboards, which is not the world Modern players play in.

**Wall-clock impact:** Bo3 matches average ~3× the time of a Bo1 game (1 game guaranteed + ~50% chance of 2nd + ~25% chance of 3rd ≈ 1.75 games per match in practice, plus sideboard logic overhead). Matrix runs at `n=20` Bo3 take roughly the wall time of `n=60` Bo1.

**Treat WR numbers from Bo1 matrix runs as a Bo1-distorted reference**, not as the canonical evaluation. Diagnostic docs that cite Bo1-derived numbers are annotated with `notes: "WR numbers in this doc are from Bo1 matrix runs and are systematically biased"`.

**Standard seeds (unchanged):** matchups start at 50000 (step 500), matrix at 40000 (step 500). Only the format changed; reproducibility is preserved.

## Architecture (summary)

The simulator has three layers — engine (Magic rules), AI (EV-based decisions), deck config (gameplans/lists). The AI's decision flow on each main phase is:

```
EVSnapshot → GoalEngine.current_goal → enumerate legal plays
  → score (heuristic EV + clock Δ + combo mod)
  → discount by P(countered)/P(removed)  (BHI)
  → TurnPlanner: 5 orderings → execute best → log
```

Full reference (modules, signatures, scoring flow, counterspell targeting, storm mechanics): **`docs/ARCHITECTURE.md`**.

A re-stated version of the AI flow with module attributions appears later in this file under "AI Decision Architecture (summary)" — that one is the cheat-sheet for in-session work; `docs/ARCHITECTURE.md` is the deep reference.

## Testing

```bash
python -m pytest tests/ -q          # 1975 tests as of 2026-05-16
```

Tests include: deck loading, gameplan loading, matchup balance, card effects, game completion.

### CI guardrail — what runs (verified 2026-08-25)

`.github/workflows/abstraction-contract.yml` runs on every PR:

1. **Ratchets** — `check_abstraction.py`, `check_magic_numbers.py`,
   `check_doc_hygiene.py`, `check_zone_mutation.py`, `check_oracle_runtime_parse.py`
2. **Narrow ratchet pytest** — the ratchet-related test files at `--timeout=60`
3. **The FULL suite** — `python -m pytest tests/ -q --timeout=120` with exactly
   two deselects:
   - `tests/test_etb_graveyard_return.py`
   - `tests/test_card_features.py::test_extraction_performance`
   - `tests/test_parallel_matrix.py` — spawns `mp.Pool` workers that each load
     the full card DB; on a 2-core runner that is enough memory pressure to get
     the whole job killed. Runs locally.

**Observed run:** 3549 passed, 20 skipped, 5 deselected, 2 xfailed, ~10.7 min.

**This section previously described a "curated 14-file subset" with a ~30s
budget, and listed files as excluded. That is stale and was corrected after
verifying the workflow file and a real CI run.** Specifically:

- There is no curated subset any more; `tests/` runs in full.
- `tests/test_wr_baseline_anchor.py` and `tests/test_x_cost_board_wipe_gate.py`
  were listed as "excluded because of pre-existing failures on main". Both run
  in CI today and both pass. Do not spend time "re-adding" them.
- The three files listed as excluded for slow DB load
  (`test_ability_override_discard_derived_from_oracle.py`,
  `test_discard_tag_generic_derivation.py`,
  `test_tag_overrides_pruned_to_novel_only.py`) are not deselected either, so
  they run.

**Per-test timeout.** The suite runs under `--timeout=120`, which exists to
catch HANGS, not to bound legitimate long work. A test that genuinely needs
longer carries an explicit `@pytest.mark.timeout(N)` with its measurement
recorded in a comment — see `tests/test_parallel_matrix.py`. Do NOT shrink a
test's workload to duck under the cap; that weakens a correctness test to
satisfy a guard aimed at something else.

**Adding a new test file:** nothing to register — `tests/` runs in full. Keep
new files fast (<10s) so the suite stays inside the job's wall budget.


If you write a test file that pins a mechanism (chain projection, combo
evaluator, sim v3 behaviour, WR anchor outcome, abstraction contract),
add its path to the `Run regression-surface test suite` step in
`.github/workflows/abstraction-contract.yml`. Verify the file completes
in <10s locally (or it'll blow up the CI wall budget).

### Followup G1.1 — make full suite CI-feasible

Pre-condition: add a session-scoped `CardDatabase` pytest fixture so all
1975 tests reuse one DB load instead of 1975 reloads. Once that lands,
full `pytest tests/` should fit in ~5 min and replace the curated subset
in the workflow.

### Sister-PR regressions surface here too

The curated subset is the FIRST CI step that exercises real behaviour
outside ratchets. PRs from parallel sessions (#408 archetype branch
sweep, etc.) have shipped to main with unit-test failures that this
guardrail catches but earlier CI didn't. Expect to author small fix PRs
(like #416 for the `_compute_combo_value` stale callers) whenever the
guardrail surfaces a new break.

## Debugging

```bash
# Full AI reasoning trace
python run_meta.py --trace storm dimir -s 42000

# Game actions log
python run_meta.py --verbose zoo omnath -s 42000

# BO3 match → HTML replay (correct pipeline)
python run_meta.py --bo3 "Ruby Storm" "Domain Zoo" -s 55555 > replays/log.txt
python build_replay.py replays/log.txt replay.html 55555
```

## Important Conventions

- **Engine layer enforces rules; AI layer makes choices.** Never add strategic decisions to engine code.
- **Card effects use EFFECT_REGISTRY decorator pattern.** Register with `@EFFECT_REGISTRY.register("Card Name", EffectTiming.ETB)`.
- **Strategy profiles are pure data.** All AI weights live in `ai/strategy_profile.py`. Per-deck tuning goes in `decks/gameplans/*.json`.
- **Seeds for reproducibility.** Standard: matchups=50000, matrix=40000, step=500.
- **Sideboards must be passed** to `run_game()` for Wish/tutor effects to find sideboard cards.
- **Keyword detection uses word boundaries** — "flash" won't match "flashback".
- **Color solver uses re-sorting greedy** — handles 4-color WURG correctly.
- **No arbitrary scores or magic numbers in AI scoring.** Every numeric value used in `ai/ev_evaluator.py`, `ai/ev_player.py`, `ai/turn_planner.py`, `ai/response.py` must either:
  1. Be **derived from a principled subsystem** — `ai/clock.py` (turns-to-lethal, life-as-resource), `ai/bhi.py` (Bayesian opponent model), `ai/combo_calc.py` / `ai/combo_chain.py` (resource math), `ai/gameplan.py` (deck-declared roles), or `ai/strategy_profile.py` (per-archetype tuning weights).
  2. Or be a **rules constant** with an inline comment justifying it (e.g. `NO_CLOCK = 99.0  # sentinel: no creatures means no combat clock`).

  Anti-patterns to reject in PRs:
  - `score += 8.0  # card draw is good` → derive from `expected_card_ev × cards_drawn`.
  - `if probability < 0.15: ...` → query BHI, not a literal.
  - `if 'Lightning Bolt' in card.name: score += 5` → use oracle text and tags, not card names.
  - Per-card EV tables in code or JSON → extend oracle-driven detection in `creature_threat_value()` instead.

  **Engine layer never scores.** `engine/*.py` enforces rules only. Any threat valuation, EV computation, or strategic ranking belongs in `ai/*.py`. If you find scoring code in the engine layer, lift it to AI rather than extending it in place.

  When in doubt: the formula should still make sense if applied to a card the deck has never seen before.

- **Generalization-first fixes.** When fixing a deck-specific
  underperformance, the fix must be principled enough to lift
  every other deck that shares the same archetype mechanism.
  Workflow:
  1. Diagnose in deck-specific terms ("Storm doesn't cast Wish to
     access SB Grapeshot").
  2. Lift the diagnosis to a generic mechanism ("tutor-tagged card
     scores as a finisher-access path when SB ∪ library contains a
     payoff").
  3. Implement on the generic mechanism — never hardcode card names,
     deck names, or sideboard contents in scoring code.
  4. Before merging, name at least one OTHER deck that should
     benefit from the same fix and verify the matrix delta on it
     (or explain in the PR why it doesn't apply).
  5. Always pair the principled fix with at least one Storm-side
     test case — Storm exposes the most edge cases for combo
     scoring, so a fix that holds for Storm is a strong robustness
     signal for other combo decks.

  A fix that only helps one deck is a smell — most likely you're
  treating the symptom, not the cause.  Per-card overrides in
  scoring code are the hardcoding anti-pattern flagged above; this
  rule extends it to deck-name and SB-contents overrides too.

## Known Issues — LLM-Judge Strategy Audit

The 2026-04-11 6-expert panel report (~168 games, overall grade D+) lives at **`docs/history/audits/2026-04-11_LLM_judge.md`**. Most of its P0/P1 items have been addressed; current bug status is in `PROJECT_STATUS.md` §7. Do not treat that audit as a current to-do list.

## Dashboard — modern_meta_matrix_full.html

The dashboard and the showcase are built together by ONE pipeline, `tools/meta_site/`, from ONE typed data file, `data/meta_site.json` (schema: `tools/meta_site/schema.py`). Standalone vanilla-JS pages; the data is embedded as a single `<script type="application/json" id="site-data">` block, so no deck or card name can break a script.

**Inputs** (`tools/meta_site/build_data.py`): `metagame_results.json` (cells, draws, aborts, provenance), `card_data.json` (card-level detail from `extract_card_data.py`), `decks/gameplans/*.json` (each deck's archetype), `decks/modern_meta.py` (meta shares), `tools/calibration_bands.json` (bands and verdicts), `replays/*.html`, and the hand-written narrative in `tools/meta_site/content/*.json` (timeline, architecture, roadmap, project). Every derived figure (flat and weighted WR, tier, band verdict) is computed there, once. Edit narrative as JSON, never in the generated HTML.

**Outputs** (`tools/meta_site/render.py`, templates in `tools/meta_site/templates/`): `modern_meta_matrix_full.html`, `templates/reference_showcase.html`, `mtgsimmanu_showcase.html`, and `metagame_data.jsx` (the legacy D object, still read by `build_guide.py` and `meta_audit.py`). Every path is inside the repository the tool runs from.

**Build command (each session):**
```bash
# After a new matrix run (run_meta.py --matrix --save calls this itself):
python3 build_dashboard.py --merge

# Re-render the pages from the committed data/meta_site.json:
python3 build_dashboard.py
```
`--merge` refuses a partial run (`--decks N`) that would drop decks already on the site. Pinned by `tests/test_meta_site_pipeline.py`.

**Dashboard features:**
- Slide-in detail panel (CSS `translateX` transition, 420px)
- T1/T2/T3/T4 tier chips above matrix (clickable, weighted or flat toggle)
- HSL heatmap color scale: red (0%) → amber (50%) → green (100%)
- Hover tooltip: WR%, archetype labels, reverse WR, symmetry check
- Sticky row headers + sticky avg WR column
- Sort (weighted/flat/A-Z), archetype filter, highlight-deck, weighted toggle
- Opacity dimming of non-selected rows/columns
- Deck profile: tier badge, flat/weighted WR + delta pp, MVP cards, finishers, matchups by opponent tier
- Matchup detail: large WR, insight narrative, stats grid, key cards per side, sideboard guide
- Fonts: Outfit (UI) + JetBrains Mono (numbers/cards)

**Adding a new deck:**
1. **Check DB freshness first** — run the freshness check above. If any new sets have been released since last update, run `python3 update_modern_atomic.py` before proceeding.
2. Run `run_meta.py --field "New Deck" -n 100 --save` to get win data
3. Add wins row/col and basic `matchup_cards` entries to `metagame_data.jsx` D object
4. Run verbose matchups for card-level detail: `run_meta.py --verbose "New Deck" opp -s SEED`
5. Rebuild HTML: `python3 build_dashboard.py metagame_data.jsx`

## Replay Viewer — Pipeline

Canonical pipeline:
```bash
# 1. Run verbose Bo3 and save log
python run_meta.py --bo3 "Ruby Storm" "Affinity" -s 55555 > replays/ruby_storm_vs_affinity_s55555.txt

# 2. Build HTML replay
python build_replay.py replays/ruby_storm_vs_affinity_s55555.txt /mnt/user-data/outputs/replay.html 55555
```
Always save logs to `replays/` and commit. `build_replay.py` is in the repo with the full parser — use it, never rewrite from scratch.

**Parser rules (critical):**
- Store board state keyed by **player name** (`boards['Boros Energy']`), never by `active`/`opp` — the active player swaps every turn, causing columns to flip if you use relative keys
- Display end-of-turn board using **next turn's header** (turn N's header = state before N's plays; turn N+1's header = state after)
- `╔══ TURN N ══╗` header sections are labelled `║ PlayerName board:` — match exactly

**Design:** Light theme (white `#ffffff` bg, GitHub light palette), collapsible turn cards, 15 category badges, `.active` for keyboard nav, `boards` keyed by player name. P1 = `#0969da` (blue), P2 = `#d1242f` (red). Reference: `templates/reference_replay.html`.

**build_replay.py features (current):**
- **Scryfall thumbnails** — every card pill and creature badge has a hover image (`api.scryfall.com/cards/named?exact=NAME&version=small`). Card names URL-encoded with `urllib.parse.quote`.
- **Equipment tags** — `⚔Cranial Plating` badge on creature when equipped, tracked from `Equip X to Y` / `falls off` log lines into `equip_map` per turn.
- **Lethal callout** — `☠ LETHAL — N damage → life X → -Y` red banner when combat damage kills a player.
- **Per-attacker damage** — `BREAKDOWN:` lines show each unblocked attacker's P/T + individual damage contribution.
- **Block reasoning** — `🛡 BLOCK:` (normal) and `🚨 BLOCK-EMRG:` (emergency) lines with blocker/attacker P/T and reason (chump/trade/favorable trade).
- **Other permanents row** — equipment, mana rocks, enchantments shown between creatures and lands in board state.
- **Dot-click reasoning** — `·` expands AI goal reasoning per play (unique IDs: `r{game}t{turn}p{pidx}s{step}`).

## Planning Reference — PROJECT_STATUS.md

**Read `PROJECT_STATUS.md` before any session.** It is the single-source-of-truth for Claude Code planning mode. Contains: architecture diagram with line counts, AI decision flow, Python API signatures with return shapes, runtime benchmarks, all bugs with fix status + commit hashes, deck status table (working vs underperforming), generic engine patterns (oracle-driven, no hardcoding), "never do / always do" rules, and post-action verification scripts.

**Current grade: C** (session 3: blocking+attack+mulligan fixes validated; full 16×16 N=50 re-run; Affinity 93% and Living End 5% are new P0s)

Related docs: `MODERN_PROPOSAL.md` (6 infra proposals from Legacy), `docs/history/audits/2026-04-11_LLM_judge.md` (original D+ audit), `CROSS_PROJECT_SYNC.md` (Modern↔Legacy adoption status).

## Sister Project — MTGSimClaude (Legacy)

Repository: `github.com/DJPieter81/MTGSimClaude` (38 decks, 2.5ms/game, G1-only matrix).

Both projects share the same Claude skills (`/mtg-meta-matrix`, `/mtg-deck-guide`, `/mtg-bo3-replayer-v2`, `/mtg-dashboard-refresh`) and cross-pollinate architecture ideas. Cross-project proposals + adoption status: `MODERN_PROPOSAL.md` and `CROSS_PROJECT_SYNC.md`.

Key differences: Legacy has per-deck strategy functions (deeper knowledge), Modern has EV scoring + BHI + combat sim (better architecture). Neither is strictly better.

## AI Decision Architecture (summary)

```
EVSnapshot ← snapshot_from_game()          # ev_evaluator.py
    ↓
GoalEngine.current_goal                    # gameplan.py (JSON-driven)
    ↓
Enumerate legal plays → Play objects       # ev_player.py
    ↓
Score: heuristic EV + clock Δ + combo mod  # ev_player.py + clock.py + combo_calc.py
    ↓
Discount by P(countered), P(removed)       # bhi.py (Bayesian hand inference)
    ↓
TurnPlanner: 5 orderings evaluated         # turn_planner.py
    ↓
Execute best → log reasoning               # strategic_logger.py
```

**Known weakness:** Generic `_score_spell()` has no per-card overrides → planeswalkers score ~0 (P0), storm rituals penalised mid-chain (P1). Fix: `card_ev_overrides` in gameplan JSON + combo chain EV bypass.

## Deck Guide Minimum Spec

Guides must match the Legacy Burn guide (`guide_burn.html`) feature-for-feature:

1. **Hero** — 4-col: format, sim WR (flat + weighted), rank/tier, best/worst
2. **Decklist** — Mainboard with role badges + card notes + Scryfall hover popups, SB with "vs" targets
3. **Deck construction findings** — ±pp values derived from sim data
4. **Game plan** — 3-phase timeline with colored dots and turn-by-turn descriptions
5. **Kill turn distribution** — Bar chart from sim data
6. **Hand archetype WR** — Horizontal bars with baseline marker
7. **Real sim hands** — 2-3 keep + 1 mull, each with turn-by-turn play sequence and strategic commentary
8. **Metagame strategy** — Archetype WR bars + matchup triptych (prey/competitive/danger)
9. **Matchup spread** — All opponents tiered T1/T2/Field, with archetype type + meta% columns
10. **Provenance footer** — Date, deck count, games/pair, engine version, attribution

Scryfall hovers: `<span class="card-tip" data-card="Card Name">Card Name</span>` + JS popup using `api.scryfall.com/cards/named?fuzzy=NAME&format=image&version=normal`.

## Post-Action Verification

Run after every major operation:

```bash
# After dashboard rebuild
python3 -c "
import re
with open('metagame_data.jsx') as f: c=f.read()
n = re.search(r'const N = (\d+)', c)
d = re.findall(r'\"decks\":\[(.+?)\]', c)
print(f'N={n.group(1) if n else \"MISSING\"}, decks={len(d[0].split(\",\")) if d else \"MISSING\"}')"

# After deck import
python3 -c "
from decks.modern_meta import MODERN_DECKS, METAGAME_SHARES
print(f'Decks: {len(MODERN_DECKS)}, Shares: {len(METAGAME_SHARES)}')
assert len(MODERN_DECKS) == len(METAGAME_SHARES), 'MISMATCH'"

# Smoke test (both orderings should sum to ~100%)
python run_meta.py --matchup NEW_DECK dimir -n 10
python run_meta.py --matchup dimir NEW_DECK -n 10
```

## Project Showcase — Skill

Skill: `/mtg-project-showcase` — generates interactive marketing/portfolio HTML pages for the project.

**Triggers:** "showcase", "marketing page", "show off", "visualize the project", "share with friends"

**Pipeline:** git pull → read docs → run benchmarks → extract JSX stats → generate 3 artifacts (dashboard, replay, deck guide) → build showcase HTML → present files

**Output:** 4 cross-linked HTML files in same directory:
- `mtgsimmanu_showcase.html` — main page (70K, 10 interactive sections)
- `modern_meta_matrix.html` — dashboard artifact (132K)
- `boros_energy_guide.html` — deck guide artifact (32K)
- `replay_*.html` — Bo3 replay artifact (143K)

**Re-run after:** new matrix sim, P0/P1 fixes, new decks, proposal acceptance changes.

**Design:** Light cream theme, Playfair Display + DM Sans + JetBrains Mono, Chart.js for graphs, 6 layer color codes, scroll-triggered animations, IntersectionObserver reveals.

### Deck Guide Strategic Insights — Pro-Level Methodology

Guides target pro tour players. The metagame strategy section requires 6+ non-obvious findings mined from `matchup_cards` data. Each finding must be data-backed, counterintuitive, and actionable.

**Required findings template:**
1. **Damage-to-kill efficiency paradox** — compare `mvp_damage` vs `finishers` kill counts, calculate dmg/kill ratio
2. **Closer changes per matchup** — group `d1_finishers[0]` by `avg_turns`, show counterintuitive patterns
3. **G1 → Match WR swing** — calculate `match_wr - g1_wr`, identify whether YOUR or OPPONENT's SB caused the swing
4. **Structural removal blind spots** — cross-reference `d2_top_damage` in losing matchups against your removal suite
5. **Hidden damage sources** — find tokens/unexpected cards in `mvp_damage`, derive boarding rules
6. **Weighted WR gap** — compare `weighted_wr - win_rate` across all decks for meta positioning insight

**Quality bar:** If a finding would be obvious to someone who's played 10 matches with the deck, it's not good enough. Target findings that require 700+ simulated games to discover.

## Templates — Reference Outputs

```
templates/
├── reference_deck_guide.html    — Boros Energy guide (canonical, 348 lines)
└── reference_showcase.html      — Project showcase page (canonical, ~800 lines)
```

**Usage:** When generating a new deck guide or showcase, read the reference template first to match structure, design, and insight depth. Do NOT regenerate from scratch — use the template's CSS, JS (Scryfall hovers), and section order, then swap data.

**Deck guide template features:**
- Stars of the Sim (4 card thumbnails from Scryfall: 2 MVPs + 2 overperformers)
- Card-level sim stats in decklist notes (casts, dmg, finisher count from `deck_cards`)
- SB "vs" targets citing actual `matchup_cards.d1_sb` cast counts
- 6 non-obvious strategic findings mined from `matchup_cards` (see methodology above)
- Matchup spread tiered T1/T2/Field with archetype type + meta%
- Provenance footer tracing to exact JSX keys

**Showcase template features:**
- 10+ interactive sections (architecture, AI pipeline, heatmap, validation, roadmap)
- Product cards linking to artifacts via relative URLs (same directory)
- Cross-project comparison with acceptance status
- Chart.js charts (WR bars, resolution doughnut, AI radar, game length)

**When to update templates:** After major design changes, new section types, or insight methodology upgrades. Always commit updated templates alongside the code that generated them.

## Deck Guide Builder — build_guide.py

```bash
# Single deck
python build_guide.py "Boros Energy" /mnt/user-data/outputs/guide_boros_energy.html

# All T1/T2 decks (meta ≥ 3%)
python build_guide.py --all /mnt/user-data/outputs/
```

Reads `metagame_data.jsx` D object. Generates: hero stats, Stars of Sim (Scryfall thumbnails), G1→match swing table, danger cards (removal blind spots), tiered matchup spread, provenance footer. All data traced to JSX keys.

**Note:** `build_guide.py` produces the data-driven skeleton. The hand-crafted Boros guide in `templates/reference_deck_guide.html` has additional depth: real sim hands, game plan phases, hand archetype WR bars, and 6 pro-level findings. For tournament-grade guides, use the template as the reference and augment `build_guide.py` output.

## Post-Sim Replay Generation — Triggered Pipeline

After every matrix sim or matchup run, automatically generate Bo3 replay logs for investigation. This replaces manual "save a replay" decisions.

### Trigger: after `run_meta.py --matrix` or `build_dashboard.py --merge`

```bash
# Step 1: Identify replay-worthy matchups from JSX data
python3 << 'PY'
import json
with open('metagame_data.jsx') as f: jsx = f.read()
D = json.loads(jsx[jsx.index('const D = ')+10 : jsx.index(';\nconst N')])

EXPECTED = {  # (low, high) — update when meta shifts
    'Boros Energy': (50,70), 'Affinity': (50,65), 'Eldrazi Tron': (50,65),
    'Jeskai Blink': (45,60), 'Ruby Storm': (40,55), 'Domain Zoo': (50,65),
    'Izzet Prowess': (50,65), 'Dimir Midrange': (45,60),
    'Amulet Titan': (45,60), 'Instant Reanimator': (45,60),
}

targets = set()
for o in D['overall']:
    d = o['deck']
    wr = o['win_rate']
    lo, hi = EXPECTED.get(d, (30, 70))
    if wr < lo or wr > hi:
        # Outlier deck: replay its worst and best matchup
        idx = o['idx']
        wins = D['wins'][idx]
        worst_i = min(range(len(wins)), key=lambda i: wins[i] if i != idx else 999)
        best_i = max(range(len(wins)), key=lambda i: wins[i] if i != idx else -1)
        targets.add((d, D['decks'][worst_i]))
        targets.add((d, D['decks'][best_i]))

    # G1 → match swing > 20pp
    for i in range(len(D['decks'])):
        key = f"{o['idx']},{i}"
        mc = D['matchup_cards'].get(key, {})
        if mc.get('g1_wins'):
            g1 = mc['g1_wins'][0]
            match_wr = round(D['wins'][o['idx']][i] / D['matches_per_pair'] * 100)
            if abs(match_wr - g1) >= 20:
                targets.add((d, D['decks'][i]))

for d1, d2 in sorted(targets):
    print(f"{d1} vs {d2}")
PY

# Step 2: Generate Bo3 logs + HTML for each target
SEED=60100
for pair in $(python3 -c "...targets output..."); do
    d1=$(echo $pair | cut -d'|' -f1)
    d2=$(echo $pair | cut -d'|' -f2)
    slug="${d1// /_}_vs_${d2// /_}_s${SEED}"
    python3 run_meta.py --bo3 "$d1" "$d2" -s $SEED > "replays/${slug,,}.txt"
    python3 build_replay.py "replays/${slug,,}.txt" "/mnt/user-data/outputs/replay_${slug,,}.html" $SEED
    SEED=$((SEED+1))
done

# Step 3: Commit logs
git add replays/*.txt
git commit -m "data: auto-generated replay logs for outlier/swing matchups"
```

### Replay triggers (when to auto-generate)
1. **Outlier decks**: WR outside expected range → replay worst + best matchup
2. **G1→match swing ≥ 20pp**: sideboard is transformational → replay to see the transformation
3. **0 comebacks in 10+ matches**: unwinnable when behind → replay to diagnose
4. **New deck added**: replay vs T1 field (Boros, Jeskai, Affinity)

### Files produced per replay
- `replays/{d1}_vs_{d2}_s{SEED}.txt` — raw Bo3 log (committed to repo)
- `/mnt/user-data/outputs/replay_{...}.html` — interactive HTML viewer (output to user)

## GitHub Pages — Link Rules

Base URL: `https://djpieter81.github.io/MTGSimManu/`

All links in `templates/reference_showcase.html` MUST be absolute GitHub Pages URLs — not relative. The showcase lives in `templates/`, so relative links resolve to `templates/filename.html` which 404s.

Current product links:
- Matrix: `https://djpieter81.github.io/MTGSimManu/modern_meta_matrix_full.html`
- Deck Guide: `https://djpieter81.github.io/MTGSimManu/templates/reference_deck_guide.html`
- Replay: `https://djpieter81.github.io/MTGSimManu/replays/replay_boros_vs_zoo.html`
- Legacy: `https://djpieter81.github.io/MTGSimClaude/results/mtgsimclaude_showcase.html`

**Any new HTML intended for live viewing must be committed to the repo** — `/mnt/user-data/outputs/` is local only.

## Cross-Project Sync

Read `CROSS_PROJECT_SYNC.md` before any cross-project work. It tracks:
- Legacy → Modern adoption (parallel.py, hypothesis_testing.py, deck_registry.py)
- Modern → Legacy adoption (proInsights(), G1/G3/sweep stats, SB guide)
- Shared modules (clock.py, bhi.py, strategic_logger.py, gameplan.py)
- Common standards (file naming, GitHub Pages URLs, skill format)

Same file exists in both repos — keep them in sync.

## Session Priorities (discovery protocol)

**Session recovery (crashed / interrupted sessions):** work may exist
on a LOCAL `claude/*` branch that was never pushed.  Before starting
new work: check `docs/handoff/` for the newest
`YYYY-MM-DD_*_session_handoff.md` (frontmatter `status: active`) —
it lists the exact commits, files, validation state, and next steps.
If the handoff mentions an `apply_session_*.sh` artifact, the user
holds it as a download; applying it from a clean `main` clone
recreates the branch (`bash apply_session_*.sh`).  Mark the handoff
`status: archived` once its branch is merged.

Every doc under `docs/` has YAML frontmatter declaring: `title`, `status`, `priority`, `session`, `supersedes`/`superseded_by`, `depends_on`, `tags`, `summary`. The frontmatter IS the registry — no separate index file to drift.

**At session start, discover current work:**

```bash
# Primary targets — active design docs driving the session
grep -rEl '^status: active' docs/ --include='*.md' | xargs grep -l '^priority: primary'

# Secondary — active diagnostics / parallel tracks
grep -rEl '^status: active' docs/ --include='*.md' | xargs grep -l '^priority: secondary'

# Falsified hypotheses — DO NOT RE-RUN. Read before any similar experiment.
grep -rEl '^status: falsified' docs/ --include='*.md'

# Full listing with titles and summaries
for f in $(find docs -name '*.md'); do
  awk '/^---$/{c++} c==1 && /^(title|status|priority|summary):/' "$f" | head -4
  echo "  file: $f"; echo
done
```

**Reading order:**
1. Docs with `status: active` AND `priority: primary` — primary work targets
2. Their `depends_on` docs — required context
3. Docs with `status: falsified` matching the domain — hypotheses already tested, do not retry
4. Docs with `status: active` AND `priority: secondary` — parallel tracks, independent of primary

**When finishing a unit of work:**
- Update the relevant doc's frontmatter (`status: superseded` / `status: archived` / append to `superseded_by`)
- Or add a new doc with fresh frontmatter. Keep fields consistent with the existing convention.
- No need to edit this CLAUDE.md section — the frontmatter IS the truth.

**Frontmatter field semantics:**

| Field | Values | Meaning |
|---|---|---|
| `status` | `active` | currently-relevant, read-and-act |
| | `superseded` | replaced by another doc; kept for history |
| | `falsified` | hypothesis was tested and failed; do not retry |
| | `archived` | historical only, no action |
| `priority` | `primary` | drives the session |
| | `secondary` | parallel track, independent |
| | `diagnostic` | investigative, may feed primary |
| | `historical` | context only |

**Protocol:** All engine fixes follow Option C — failing test first, then fix, green suite, commit test + fix together. Zero magic numbers, derive from existing clock/BHI/oracle primitives. No hardcoded card names. Before any experiment, grep for `status: falsified` in the domain.

**Known-good baseline anchor** — update when it drifts:
- Latest stable commit: run `git log --oneline -1`
- Test suite: `python -m pytest tests/ -q` — record N/M passing
- Primary matchup WR: Boros vs Affinity N=20 @ seed 50000 (record current WR when changed)
- Current Boros list: `grep -A1 "# rarakkyo\|# Rashek\|# RandomOctopus" decks/modern_meta.py | head -3`

## Parallel Agent Merge Patterns

When parallel agents touch overlapping files, sequential rebasing produces merge conflicts that are error-prone to resolve manually (orphan conflict markers, dropped lines). Two patterns eliminate this.

### Pattern A — Schema/Consumer split (best for oracle migration and typed-field batches)

Files like `oracle_parser.py`, `engine/cards.py`, `engine/card_database.py` are "schema" files touched by every batch. Consumer files (`land_manager.py`, `board_eval.py`, `permanent_effects.py`, etc.) are each touched by at most one batch.

**Step 1 — one sequential commit on main:**
Add ALL new parse functions, CardTemplate fields, and card_database.py population calls for the entire fan-out in a single commit. Update the ratchet baseline once.

**Step 2 — parallel agents, each touching only their consumer file:**
Each agent writes only the consumer-side change (replacing runtime oracle checks with typed-field reads). Consumer files are disjoint, so merges are conflict-free.

Use this whenever a batch of work shares "schema" files but has independent "consumer" files.

### Pattern B — Workflow pipeline with synthesis phase (for heterogeneous parallel work)

When work cannot be cleanly partitioned by file, use the `Workflow` tool:

```javascript
// Phase 1: fan out agents, each in their own worktree
const patches = await parallel(BATCHES.map(b => () =>
  agent(b.prompt, {isolation: "worktree", schema: PATCH_SCHEMA})
))
// Phase 2: one synthesis agent applies all patches in sequence,
// with full context of every other agent's changes — far better
// at conflict resolution than a human doing sequential rebases.
await agent(`Apply these patches cleanly in order: ${JSON.stringify(patches)}`)
```

Use this when the fan-out agents touch overlapping files and cannot be partitioned, or when the merge logic itself is non-trivial (e.g. a baseline.json must reflect the sum of all changes).

### Decision rule

- Work splits cleanly by consumer file → **Pattern A** (simpler, no Workflow overhead)
- Work overlaps on shared files unavoidably → **Pattern B** (synthesis agent handles the merge)
- Never: launch N parallel agents that all independently modify the same schema files and merge by hand — that's how orphaned conflict markers end up committed to a branch.
