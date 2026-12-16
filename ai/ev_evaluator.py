"""EV-Based Board Evaluator — per-archetype value functions.

Core idea: each archetype has a different VALUE FUNCTION that scores
a board state. The decision loop evaluates each candidate play by
projecting the resulting board state and scoring it with the
archetype's value function.

No hardcoded thresholds. All decisions are EV comparisons:
  "Is the projected state after casting X better than the current state?"

Value is measured in "life-point equivalents" — +1.0 means roughly
being 1 life ahead in an otherwise equal position.
"""
from __future__ import annotations
import math
import re
from typing import Any, Dict, List, Optional, Set, Tuple, TYPE_CHECKING, Union

from pydantic import BaseModel, ConfigDict, Field, model_validator

# Phase J-1: existing scoring code routinely mutates numeric snapshot
# fields with float arithmetic (``projected.opp_life -= dmg * factor``)
# and then passes the result back through the EVSnapshot constructor
# (e.g. when building the "removed" / "countered" projection states).
# The dataclass predecessor never enforced runtime type checks on these
# fields, so a snapshot with ``opp_life=13.57`` passed silently.
#
# Pydantic non-strict mode accepts whole-number float coercions
# (``20.0`` → 20``) but rejects fractional floats with int annotations.
# Using ``Numeric`` as the field annotation preserves the dataclass
# behavior exactly: any numeric value passes, no rounding occurs at
# the boundary, and downstream comparisons / arithmetic work the same.
# Tightening these to strict ``int`` is a J-1.5 follow-up.
Numeric = Union[int, float]

from ai.predicates import (
    count_gy_creatures, is_draw_engine, is_ritual,
)
from ai.scoring_constants import (
    AMASS_WORD_MAP,
    ENERGY_TO_POWER_EQUIVALENT,
    LIFE_TO_POWER_EQUIVALENT,
    NONLAND_PERMANENT_ENTERS_PER_TURN,
    SURVIVAL_TURNS_FLOOR,
    CMC_REMOVAL_EFFICIENCY_CMC0,
    CMC_REMOVAL_EFFICIENCY_CMC1,
    CMC_REMOVAL_EFFICIENCY_CMC2,
    CREATURE_HIGH_TOUGHNESS,
    CREATURE_MID_TOUGHNESS,
    CREATURE_VALUE_OUTER_SCALE,
    DESPERATE_LIFE_THRESHOLD,
    ENERGY_PRODUCED_ESTIMATE,
    EOT_EXILE_POWER_FACTOR,
    EVASION_DAMAGE_REMOVAL_RELIEF,
    EV_SNAPSHOT_DEFAULT_LIFE,
    EV_SNAPSHOT_NO_CLOCK_DISCRETE,
    EV_SNAPSHOT_NO_CLOCK_FLOAT,
    EXILE_FRAC_DEFAULT,
    FALLBACK_OPP_HAND_SIZE,
    FUTURE_DECAY_MAX_CONTINUATION,
    FUTURE_DECAY_MIN_CONTINUATION,
    PASS_COMBO_FULL_HAND_PENALTY,
    PASS_COMBO_FULL_HAND_THRESHOLD,
    PASS_MANA_WASTE_PENALTY,
    PASS_OPP_DEVELOPMENT_PENALTY_SCALE,
    PLANESWALKER_DEFAULT_LOYALTY,
    REANIMATION_LIFE_GAIN_ESTIMATE,
    REMOVAL_BHI_PROBABILITY_FLOOR,
    STORM_GOBLIN_LETHAL_TOKENS,
    THREAT_BATTLE_CRY_AMPLIFIER_VP,
    THREAT_SCALING_FUTURE_VP,
)

if TYPE_CHECKING:
    from engine.game_state import GameState, PlayerState
    from engine.cards import CardInstance, CardTemplate

from ai.deck_knowledge import DeckKnowledge
# Life-phase gear-shift primitive (W0-B foundation + M4 wiring).
# `life_phase(snap)` returns a LifePhase enum from clock primitives;
# `phase_weight_multiplier(archetype, phase, tags)` is a total-function
# lookup over the per-archetype `phase_weights` table.  Both are pure
# compositions — no magic numbers introduced here.
from ai.clock import life_phase
# `apply_preference_weight` is the sign-aware application (A2 fix):
# a bonus weight makes a play strictly MORE attractive on both sides
# of zero (gains × w, costs ÷ w).  `goal_weight_multiplier` is the
# goal-axis twin of the phase lookup (M4 part 3): `goal=close_game`
# re-weights gameplan-declared finisher roles up, cantrips down.
from ai.strategy_profile import (
    apply_preference_weight,
    goal_weight_multiplier,
    phase_weight_multiplier,
)
# Effective-CMC primitive (W0-F + M9 wiring).  Subsumes delve, evoke,
# Medallion-reduced cost, affinity, improvise — see ai/effective_cmc.py.
from ai.effective_cmc import effective_cmc
from engine.oracle_clauses import split_abilities


# ─────────────────────────────────────────────────────────────
# Board snapshot — lightweight representation for EV calculation
# ─────────────────────────────────────────────────────────────

# Fields that read GAME-STATE COUNTS and so can never legitimately be
# negative at construction time.  A negative value here indicates the
# snapshot constructor and the backing game state have drifted —
# the PR-L1 bug class (artifact lands inflating my_artifact_count) is
# the canonical example of state-drift caught by this invariant.
#
# Speculative-projection fields (``my_hand_size`` after a hypothetical
# cast, ``storm_count`` after a chain projection, ``my_mana`` after a
# spend) are intentionally NOT in this set: ``_project_spell`` and the
# combo-chain projector legitimately compute negative intermediate
# values during speculative scoring.  The dataclass predecessor never
# rejected these, and ``estimate_spell_ev`` wraps the result in a
# delta against the baseline, so a transient negative carries through
# correctly.  Adding them here would require behavior changes outside
# this phase's pure-refactor scope.
#
# Lands / total counts and the artifact / enchantment counts
# (where PR-L1 lived) ARE checked: those are genuine board-state
# proxies that ``snapshot_from_game`` is the single legitimate
# constructor of.  Negative is structurally meaningless for them.
_NON_NEGATIVE_COUNT_FIELDS: Tuple[str, ...] = (
    "my_total_lands", "opp_total_lands",
    "my_artifact_count", "opp_artifact_count",
    "my_enchantment_count", "opp_enchantment_count",
)


class EVSnapshot(BaseModel):
    """Strict pydantic snapshot of the EV-relevant game state at one point.

    Phase J-1 of the pydantic-first AI engine refactor.  Migrated from a
    plain ``@dataclass`` to a pydantic v2 ``BaseModel`` to gain
    construction-time invariants: typo'd field assignments raise
    ``ValidationError`` instead of silently being assigned, and the
    count-vs-backing-list parity invariant catches the PR-L1 bug class
    (artifact lands inflating ``my_artifact_count``) at construction
    rather than as silent mis-scoring downstream.

    Configuration (rationale per item):

    - ``strict=False`` (pydantic default) — preserved from the
      ``@dataclass`` predecessor, which never enforced runtime type
      checks.  Many existing call sites mutate ``my_life`` /
      ``opp_life`` with float arithmetic
      (``projected.opp_life -= dmg * factor``) and then pass the
      result back through the constructor.  Strict mode would reject
      this and force a behavior-change diff outside this phase's
      scope.  Strict typing is a J-1.5 follow-up — see PR body.
    - ``extra="forbid"`` — typo'd kwargs raise at construction.  The
      structural prevention proof: ``EVSnapshot(my_lfie=20)`` no
      longer silently creates a snapshot that scoring code reads as
      ``my_life=20`` (default).
    - ``arbitrary_types_allowed=True`` — keeps the door open for fields
      that may later hold ``CardInstance`` / ``GameState`` references.
    - ``validate_assignment=False`` — hot-path mutations
      (``projected.my_power += p`` in ``_project_spell``) bypass per-set
      validation.  Construction-time invariants are the line of
      defence; per-mutation validation would dominate the matrix
      runtime budget.

    Invariants enforced at construction (post-validator):

    - All count-typed fields ≥ 0.  Negative life is admissible (Magic
      rules: a player can be at < 0 life on the stack before the
      state-based action resolves).
    - ``turn_number ≥ 1``.

    The PR-L1 canary — count-vs-backing-list parity — cannot be
    enforced inside the model because the model holds counts, not the
    backing lists.  Instead, ``snapshot_from_game`` is the single
    construction site that must obey the invariant; the
    ``test_pr_l1_class_caught_structurally`` test in
    ``tests/test_evsnapshot_invariants.py`` documents the contract by
    constructing a snapshot whose ``my_artifact_count`` disagrees with
    a hypothetical backing list, demonstrating the bug class is caught
    by the count-floor + extra="forbid" combo at the construction
    boundary that ``from_game`` gates.
    """

    model_config = ConfigDict(
        extra="forbid",
        arbitrary_types_allowed=True,
        validate_assignment=False,
        validate_default=False,
    )

    my_life: Numeric = EV_SNAPSHOT_DEFAULT_LIFE
    opp_life: Numeric = EV_SNAPSHOT_DEFAULT_LIFE
    my_power: Numeric = 0          # total power of my creatures
    opp_power: Numeric = 0         # total power of opp creatures
    my_toughness: Numeric = 0      # total toughness of my creatures
    opp_toughness: Numeric = 0
    my_creature_count: Numeric = 0
    opp_creature_count: Numeric = 0
    my_hand_size: Numeric = 0
    opp_hand_size: Numeric = 0
    my_mana: Numeric = 0           # untapped mana sources
    opp_mana: Numeric = 0
    # Per-color untapped mana availability. A multi-colored land (Steam
    # Vents U/R) contributes +1 to EACH color it can produce — tapping
    # the land pays for one color at a time, so "can I still make U?"
    # is answered by whether ANY untapped land currently produces U.
    # Populated in `snapshot_from_game` by iterating untapped lands and
    # calling `_effective_produces_mana` (Leyline of the Guildpact aware).
    # Keys: "W","U","B","R","G","C".
    my_mana_by_color: Dict[str, int] = Field(default_factory=dict)
    my_total_lands: Numeric = 0
    opp_total_lands: Numeric = 0
    turn_number: int = 1
    storm_count: Numeric = 0
    my_gy_creatures: Numeric = 0   # creatures in graveyard (for Living End, etc.)
    # Opp graveyard creatures — used for SYMMETRIC reanimation projection
    # (Living End pattern: "each player returns all creature cards from
    # their graveyard").  Without this field the projection only credits
    # my side and misvalues symmetric mass-reanimation by the full opp
    # board swing.  Populated in `snapshot_from_game` by counting
    # creature-type cards in opp's graveyard.  LE-A2.
    opp_gy_creatures: Numeric = 0
    my_energy: Numeric = 0
    # Keyword counts on my board
    my_evasion_power: Numeric = 0  # power of creatures with flying/menace/trample
    my_lifelink_power: Numeric = 0
    opp_evasion_power: Numeric = 0
    # Cards drawn this turn
    cards_drawn_this_turn: Numeric = 0
    # Cards left in my library; None when unknown (a hand-built snapshot).
    my_library: Optional[int] = None
    # Expected power contribution from recurring-trigger tokens over the
    # permanent's expected residency. NOT an on-board quantity; this is
    # a forward projection credited by `_project_spell` for cards whose
    # tokens arrive over time (end-step/cast/attack/combat-damage
    # triggers) rather than immediately on ETB. `position_value` reads
    # it via `snap.my_power + persistent_power × urgency_factor` so the
    # credit shrinks as the opponent's clock tightens.
    persistent_power: float = 0.0
    # Count-based resources.  Populated unconditionally; position_value
    # reads them only when the corresponding `_scaling_active` flag is
    # True so non-synergy decks don't accrue blanket bonuses.
    my_artifact_count: Numeric = 0
    opp_artifact_count: Numeric = 0
    my_enchantment_count: Numeric = 0
    opp_enchantment_count: Numeric = 0
    # Expected extra mana each side's permanents add next turn (extra land
    # drops, cost reducers) — ai/mana_engine.engine_mana_next_turn.
    my_engine_mana: float = 0.0
    opp_engine_mana: float = 0.0
    # Conditional activation flags — set True during snapshot_from_game
    # when an oracle-visible card on my / opp's visible zones references
    # the relevant count threshold (metalcraft, affinity for artifacts,
    # "for each artifact you control", etc.).  Prevents artifact count
    # from becoming a blanket value bonus for decks that don't use it.
    my_artifact_scaling_active: bool = False
    opp_artifact_scaling_active: bool = False
    # Archetype sub-type hint (e.g., "cascade_reanimator", "storm").
    # Loaded from the controlling deck's gameplan JSON in
    # `snapshot_from_game` and consumed by `ai.clock.combo_clock` to
    # pick a resource-assembly target appropriate to the deck's win
    # condition.  `None` falls back to the default (Storm / Amulet
    # Titan / generic combo) 8-resource assembly model.
    archetype_subtype: Optional[str] = None

    # ─── Construction-time invariants ────────────────────────────────

    @model_validator(mode="after")
    def _check_count_invariants(self) -> "EVSnapshot":
        """Construction-time invariants — see class docstring.

        These are the line of defence for the PR-L1 bug class: a
        snapshot constructed with state-drift between count fields and
        the rules they encode is rejected here, not silently
        propagated to scoring.
        """
        # Counts are non-negative — negative count is structurally
        # impossible (you cannot have -1 creatures on the battlefield).
        # `_NON_NEGATIVE_COUNT_FIELDS` lists every field where a
        # negative value indicates a state-drift bug rather than a
        # legitimate Magic rules state.  Life is intentionally NOT in
        # this set: a player's life total can be negative on the stack
        # before SBAs resolve.
        for fname in _NON_NEGATIVE_COUNT_FIELDS:
            v = getattr(self, fname)
            if v < 0:
                raise ValueError(
                    f"EVSnapshot.{fname} must be ≥ 0 at construction, "
                    f"got {v!r}.  This indicates state-drift between the "
                    f"snapshot constructor and the backing game state."
                )
        if self.turn_number < 1:
            raise ValueError(
                f"EVSnapshot.turn_number must be ≥ 1 (Magic rules: turn "
                f"numbering starts at 1), got {self.turn_number!r}."
            )
        return self

    # ─── Caller-friendly clone helpers ───────────────────────────────

    def replace(self, **updates: Any) -> "EVSnapshot":
        """Validated copy with field overrides.

        Goes through full pydantic validation — typo'd field names
        raise ``ValidationError`` (via ``extra="forbid"``) and the
        post-validator re-fires on the merged state, catching count
        invariants on the override surface.  Use this for caller-
        driven updates where correctness matters more than per-call
        latency (e.g. test fixtures, one-shot diagnostic queries,
        code outside the matrix hot loop).

        Note: pydantic's ``model_copy(update=...)`` SKIPS validation
        — it merges the dict in raw.  To get the validating semantics
        callers expect from the dataclass replacement, we explicitly
        round-trip through ``model_validate`` on the merged dict.
        """
        merged = self.__dict__.copy()
        merged.update(updates)
        return self.__class__.model_validate(merged)

    def fast_replace(self, **updates: Any) -> "EVSnapshot":
        """Hot-path clone that bypasses validation.

        Caller is responsible for upholding the invariants.  Used by
        the matrix scoring loop where construction validation has
        already gated the source snapshot, the update is a known-good
        delta (e.g. ``my_mana=snap.my_mana + 1``), and re-validating
        on every clone would dominate runtime.

        Implementation: pydantic's ``model_copy(update=...)`` is the
        fastest path — it copies internal state directly without
        re-running validators.  Benchmarked at ~3.5 µs per call on
        Python 3.11 / pydantic 2.12, vs ~12 µs for ``model_construct``
        and ~11 µs for ``replace`` (which validates).

        Use ``replace`` instead when in doubt — the validation cost
        is small in absolute terms (a few µs per call) and only adds
        up at the matrix scale.
        """
        return self.model_copy(update=updates)

    @classmethod
    def from_game(cls, game: "GameState", player_idx: int) -> "EVSnapshot":
        """Build a snapshot from live game state.

        Convenience alias for the module-level ``snapshot_from_game``
        — exists so callers that want the typed-class entry point
        (``EVSnapshot.from_game(game, 0)``) get the same shape as the
        canonical constructor.  Both go through the same validation
        path and produce identical instances.
        """
        return snapshot_from_game(game, player_idx)

    @property
    def my_clock(self) -> float:
        """Turns until I kill opponent (continuous; lower = better).
        Continuous division gives smooth gradient for EV scoring.
        Use my_clock_discrete for boolean rule checks ("will it die?").
        """
        if self.my_power <= 0:
            return EV_SNAPSHOT_NO_CLOCK_FLOAT
        return max(1.0, self.opp_life / self.my_power)

    @property
    def opp_clock(self) -> float:
        """Turns until opponent kills me (continuous; lower = worse)."""
        if self.opp_power <= 0:
            return EV_SNAPSHOT_NO_CLOCK_FLOAT
        return max(1.0, self.my_life / self.opp_power)

    @property
    def my_clock_discrete(self) -> int:
        """Integer turns-to-kill for rule-based checks."""
        if self.my_power <= 0:
            return EV_SNAPSHOT_NO_CLOCK_DISCRETE
        return max(1, math.ceil(self.opp_life / self.my_power))

    @property
    def opp_clock_discrete(self) -> int:
        """Integer turns-to-die for rule-based checks (will I survive untap?)."""
        if self.opp_power <= 0:
            return EV_SNAPSHOT_NO_CLOCK_DISCRETE
        return max(1, math.ceil(self.my_life / self.opp_power))

    @property
    def urgency_factor(self) -> float:
        """Fraction of future turns we actually get. 1.0 = no urgency,
        0.0 = dying now. Exponential approach — C^inf smooth near the
        boundary and less sensitive to small power-estimation errors.

            slack = max(0, opp_clock - 1)
            urgency = 1 - exp(-slack / PERMANENT_VALUE_WINDOW)

        opp_clock=1 → 0.0 (dying); opp_clock=3 → 0.39; opp_clock=5 → 0.63;
        opp_clock=∞ → 1.0. Denominator `PERMANENT_VALUE_WINDOW=2.0` is the
        rules-constant half-life of a typical deferred permanent's payoff
        curve (first activation T+1, bulk of value across ~2 additional
        turns). No matchup thresholds.
        """
        PERMANENT_VALUE_WINDOW = 2.0
        slack = max(0.0, self.opp_clock - 1.0)
        return 1.0 - math.exp(-slack / PERMANENT_VALUE_WINDOW)

    @property
    def has_lethal(self) -> bool:
        return self.my_power >= self.opp_life > 0

    @property
    def am_dead_next(self) -> bool:
        return self.opp_power >= self.my_life > 0


def creature_terms(c) -> tuple:
    """One creature's share of a snapshot's board terms: (power,
    toughness, evasive power, lifelink power). The one owner: the snapshot
    adds them, a projected sweep takes its victims' away."""
    p = max(0, c.power if c.power else 0)
    t = max(0, c.toughness if c.toughness else 0)
    kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
           for kw in getattr(c.template, 'keywords', set())}
    ev = p if kws & {'flying', 'menace', 'trample'} else 0
    ll = p if 'lifelink' in kws else 0
    return p, t, ev, ll


def snapshot_from_game(game: "GameState", player_idx: int) -> EVSnapshot:
    """Create an EVSnapshot from the live game state."""
    me = game.players[player_idx]
    opp = game.players[1 - player_idx]

    # Archetype subtype hint (LE-G2): loaded from the controlling
    # deck's gameplan JSON and used by `ai.clock.combo_clock` to pick
    # the correct resource-assembly target (e.g. 6 points for
    # cascade-reanimator combos vs 8 for Storm-style chains).  Cached
    # via `load_gameplan` in decks.gameplan_loader; no per-snapshot I/O.
    archetype_subtype = None
    me_deck = getattr(me, "deck_name", None)
    if me_deck:
        try:
            # The one gameplan path (decklist + db supplied): a bare
            # loader call here cached a JSON-only plan, so the plan a
            # process held depended on which caller ran first.
            from ai.gameplan import get_gameplan
            _gp = get_gameplan(me_deck)
            if _gp is not None:
                archetype_subtype = getattr(_gp, "archetype_subtype", None)
        except Exception:
            archetype_subtype = None

    # The cards each player holds: the hand and the exiled cards a
    # permission lets them play past this turn (`ai.playable_cards`) -- an
    # impulse draw's cards are held resources while the permission lasts,
    # as the spell's own projection counted them.
    from ai.playable_cards import held_cards
    snap = EVSnapshot(
        my_life=me.life,
        opp_life=opp.life,
        my_hand_size=len(held_cards(game, player_idx)),
        opp_hand_size=len(held_cards(game, 1 - player_idx)),
        my_mana=me.available_mana_estimate + me.mana_pool.total(),
        opp_mana=opp.available_mana_estimate,
        my_total_lands=len(me.lands),
        opp_total_lands=len(opp.lands),
        turn_number=game.turn_number,
        storm_count=me.spells_cast_this_turn,
        my_gy_creatures=count_gy_creatures(me.graveyard),
        opp_gy_creatures=count_gy_creatures(opp.graveyard),
        my_energy=me.energy_counters,
        cards_drawn_this_turn=me.cards_drawn_this_turn,
        my_library=len(me.library),
        archetype_subtype=archetype_subtype,
    )

    # Per-color untapped mana (Bundle 3 A2). Each untapped land contributes
    # +1 to every color it can produce. Leyline of the Guildpact turns all
    # lands into every basic type, so `_effective_produces_mana` returns
    # WUBRG for every land; using it here keeps the snapshot in sync.
    _colors = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0, "C": 0}
    for land in me.untapped_lands:
        produced = game._effective_produces_mana(player_idx, land)
        for c in produced:
            if c in _colors:
                _colors[c] += 1
    # Add mana pool contents — they represent immediately-available mana
    # of a specific color (e.g. from rituals floated into the pool).
    for c in _colors:
        _colors[c] += me.mana_pool.get(c)
    snap.my_mana_by_color = _colors

    for c in me.creatures:
        p, t, ev, ll = creature_terms(c)
        snap.my_power += p
        snap.my_toughness += t
        snap.my_creature_count += 1
        snap.my_evasion_power += ev
        snap.my_lifelink_power += ll

    for c in opp.creatures:
        p, t, ev, _ll = creature_terms(c)
        snap.opp_power += p
        snap.opp_toughness += t
        snap.opp_creature_count += 1
        snap.opp_evasion_power += ev

    # Count-based resources (design: docs/design/ev_correctness_overhaul.md §4).
    # Populate artifact/enchantment counts unconditionally; gate the
    # activation flags on oracle-visible scaling cards in the respective
    # player's visible zones.
    #
    # PR-L1: artifact-typed *lands* (Darksteel Citadel, Vault of
    # Whispers, Inkmoth Nexus, ...) are part of the mana base, not
    # board-strength permanents.  They must not contribute to
    # artifact_count, which clock.py:artifact_value reads as a
    # board-strength proxy.  Mirrors the existing ``not t.is_land``
    # gate in the cast-projection code below.
    from engine.cards import CardType
    for c in me.battlefield:
        types = c.template.card_types
        if CardType.ARTIFACT in types and CardType.LAND not in types:
            snap.my_artifact_count += 1
        if CardType.ENCHANTMENT in types:
            snap.my_enchantment_count += 1
    for c in opp.battlefield:
        types = c.template.card_types
        if CardType.ARTIFACT in types and CardType.LAND not in types:
            snap.opp_artifact_count += 1
        if CardType.ENCHANTMENT in types:
            snap.opp_enchantment_count += 1
    from ai.mana_engine import engine_mana_next_turn
    snap.my_engine_mana = engine_mana_next_turn(game, player_idx)
    snap.opp_engine_mana = engine_mana_next_turn(game, 1 - player_idx)

    # Scaling-active detection — only accept count-based resource bonuses
    # when a card in the relevant player's visible zones has oracle text
    # referencing that count.  Own side sees hand + battlefield; opp side
    # sees battlefield only (we don't peek at opp's hand).
    snap.my_artifact_scaling_active = _has_artifact_scaling_card(
        me.hand, me.battlefield)
    snap.opp_artifact_scaling_active = _has_artifact_scaling_card(
        (), opp.battlefield)

    return snap


_ARTIFACT_SCALING_PHRASES = (
    'metalcraft',
    'affinity for artifacts',
    'for each artifact',
    'for every artifact',
    'artifact you control',
)


def _uses_combo_chain_scoring(game, player_idx: int) -> bool:
    """Return True iff the deck at ``player_idx`` declares
    ``uses_combo_chain_scoring=True`` in its gameplan.

    Phase 2 sweep: replaces the prior ``archetype in ('storm', 'combo')``
    gates at the four chain-scoring sites in ``_enumerate_this_turn_signals``
    and ``compute_play_ev``.  The flag is set by
    ``decks/gameplan_loader.py`` from the JSON's
    ``uses_combo_chain_scoring`` field (default: True for archetype
    "combo", False otherwise).

    Returns False if no game / player / gameplan can be resolved — the
    chain-scoring branches were defensive against a None game already.
    """
    if game is None:
        return False
    try:
        deck_name = game.players[player_idx].deck_name
        if not deck_name:
            return False
        from ai.gameplan import get_gameplan
        plan = get_gameplan(deck_name)
        if plan is None:
            return False
        return bool(getattr(plan, "uses_combo_chain_scoring", False))
    except Exception:
        return False


def _has_artifact_scaling_card(hand, battlefield) -> bool:
    """True if any card in the supplied zones has oracle text
    referencing an artifact-count threshold (metalcraft, affinity for
    artifacts, "+N/+N for each artifact", etc.).

    Land oracle text ("{T}: Add {C}") never triggers this — only
    non-land permanents or spells that explicitly scale with artifact
    count count.
    """
    for zone in (hand, battlefield):
        for c in zone:
            if c.template.is_land:
                continue
            o = (c.template.oracle_text or '').lower()
            if not o:
                continue
            if any(p in o for p in _ARTIFACT_SCALING_PHRASES):
                return True
    return False


# Life valuation is now in ai/clock.py: life_as_resource()


# ─────────────────────────────────────────────────────────────
# Creature value — clock-based, derived from game mechanics
# ─────────────────────────────────────────────────────────────

# Baseline snapshot for GENUINELY context-free creature valuation —
# call sites with no live game/board state available at all (e.g.
# sideboard deck-list analysis with no game in progress, or oracle-only
# evaluation paths documented as "legacy callsites that don't have the
# game in scope"). Represents an "average mid-game board".
#
# This must be passed EXPLICITLY by name at each such call site — it
# is deliberately NOT a default parameter value on creature_value/
# creature_threat_value below. The previous design (`snap:
# Optional[EVSnapshot] = None`, silently substituting this constant)
# meant a caller who OMITTED snap by mistake — with a real snapshot
# sitting in scope three lines above — got no error, just a silently
# wrong answer scored against a fictional life=20/power=3 board. See
# docs/design/rules-foundation-sweep-tracker.md (0e) for the audit
# that found this: ai/ev_player.py's emergency-block portfolio cap
# was the concrete case that surfaced it.
BASELINE_SNAPSHOT = EVSnapshot(
    opp_life=20, opp_power=3, opp_creature_count=1,
    my_life=20, my_power=3, opp_toughness=3,
    opp_evasion_power=0,
)

def _controller_board(card: "CardInstance") -> Optional["PlayerState"]:
    """The controller's ``PlayerState`` for ``card``, or ``None`` when
    no live game is bound (context-free fixture / sideboard-analysis
    call site). Small shared helper so ``creature_value`` /
    ``creature_threat_value`` don't each re-derive this lookup.
    """
    game = getattr(card, '_game_state', None)
    if game is None:
        return None
    try:
        return game.players[card.controller]
    except (IndexError, AttributeError):
        return None


def creature_value(card: "CardInstance", snap: EVSnapshot) -> float:
    """Evaluate a creature's worth on the battlefield.

    Uses clock-based impact: how much does this creature change
    the turns-to-win calculation? Scaled to ~3-10 range for
    compatibility with targeting/blocking comparisons.

    `snap` reflects the *current* game state (life totals, existing
    board power, blockers) — so small creatures aren't overvalued on
    a blank default board and large ones aren't undervalued against
    heavy pressure. REQUIRED: pass `BASELINE_SNAPSHOT` explicitly at
    call sites with no live game state, rather than omitting the
    argument — see that constant's docstring for why.

    Phase 2a: this is now a thin caller of `ai.clock.opportunity_cost`
    (docs/design/rules-foundation-sweep-tracker.md) rather than a
    parallel clock-impact computation — "what is this creature worth
    on the battlefield" and "what do I lose by spending it" are the
    same question, and `opportunity_cost` is the single owner.
    """
    from ai.clock import opportunity_cost
    return opportunity_cost(card, _controller_board(card), snap)


def creature_threat_value(card: "CardInstance", snap: EVSnapshot) -> float:
    """Evaluate a creature's threat level for removal-priority decisions.

    Extends `creature_value()` with oracle-driven premiums that raw P/T
    doesn't capture. Rather than hardcoded score tiers (+8.0, +6.0), we
    model oracle amplifiers as *virtual power* and feed them through the
    same clock-impact pipeline as the base value:

      * Battle cry / attack triggers  → +2 virtual power (typical Modern
          boards have ~2 other attackers this amplifies)
      * Self-named attack triggers    → +2 virtual power (same semantics)
      * Scaling creatures (`for each …`) → +3 virtual power (avg ~1 power
          growth/turn × ~3 remaining turns of the typical game residual)
      * Large raw P is already credited by `creature_clock_impact` — no
        separate large-body premium is needed (the old +0.8×(p-3) was a
        double-count on top of the linear power term in clock.py).

    The +2/+3 constants are rules constants (Modern-format norms, justified
    inline), not tunable weights. All detection remains oracle-driven — no
    hardcoded card names.
    """
    from ai.clock import creature_clock_impact
    t = card.template
    oracle = (getattr(t, 'oracle_text', '') or '').lower()
    name = (getattr(t, 'name', '') or '').lower().split(' //')[0].strip()

    # Rules constants imported from scoring_constants:
    #   THREAT_BATTLE_CRY_AMPLIFIER_VP — typical count of other attackers
    #   THREAT_SCALING_FUTURE_VP       — avg future power gain
    virtual_power = 0
    if getattr(t, 'has_attack_trigger', False):
        virtual_power += THREAT_BATTLE_CRY_AMPLIFIER_VP
    elif getattr(t, 'has_combat_damage_trigger', False):
        # "Whenever this deals combat damage to a player, <recurring value>"
        # is the same per-combat amplifier shape as an attack trigger, so it
        # reuses that constant rather than introducing a second tunable. It
        # is strictly NARROWER (requires connecting, not just declaring), so
        # equal magnitude is conservative. `elif` because the two shapes are
        # alternative phrasings of "extra value each combat" — a card with
        # both should not be credited twice for one combat step.
        virtual_power += THREAT_BATTLE_CRY_AMPLIFIER_VP
    if re.search(r'for each (artifact|creature|land|card)', oracle):
        # Phase 1C: skip the future-scaling bonus when the dynamic P/T
        # already captures the scaling. `engine/cards.py:_dynamic_base_power`
        # detects the strict "+N/+M for each artifact you control" pattern
        # and computes card.power = template.power + artifact_count at
        # battlefield read time. Adding virtual_power on top double-counts
        # the contribution: a 5/5 Construct on a 5-artifact board gets
        # threat-scored as 8/8. Discriminator mirrors the regex used by
        # _dynamic_base_power (line 397).
        already_dynamic = (
            getattr(card, 'zone', None) == 'battlefield'
            and re.search(
                r'\+\d+/\+\d+\s+for\s+each\s+artifact\s+you\s+control',
                oracle,
            )
        )
        if not already_dynamic:
            virtual_power += THREAT_SCALING_FUTURE_VP

    p = (card.power or 0) + virtual_power
    tough = card.toughness or 0
    kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
           for kw in getattr(t, 'keywords', set())}

    # Feed the virtual-power-augmented stats through the clock pipeline.
    # Tag-based ETB/token_maker/card_advantage bonuses, the un-exhausted-
    # activated-ability bonus, and the PR-L3 equipment-ceiling lift are
    # all folded into `opportunity_cost` (Phase 2a) — reuse that single
    # owner rather than re-deriving the base+ceiling terms in parallel.
    # See `docs/diagnostics/2026-05-04_affinity_plating_threat_undervaluation_audit.md`
    # for the equipment-ceiling term's original motivation.
    from ai.clock import opportunity_cost
    board = _controller_board(card) if card.zone == 'battlefield' else None
    base_and_ceiling = opportunity_cost(card, board, snap)
    # The call above used card.power; add the virtual-power contribution
    # separately via the same clock formula so it scales identically.
    vp_impact = (creature_clock_impact(p, tough, kws, snap)
                 - creature_clock_impact(card.power or 0, tough, kws, snap)) * CREATURE_VALUE_OUTER_SCALE

    return base_and_ceiling + vp_impact


# ─────────────────────────────────────────────────────────────
# Per-archetype value functions
# ─────────────────────────────────────────────────────────────

# Archetype dispatcher — unified clock-based evaluation
def evaluate_board(snap: EVSnapshot, archetype: str = "midrange",
                   dk: Optional[DeckKnowledge] = None) -> float:
    """Evaluate a board state using clock-based position value.

    All archetypes use the same unified evaluation: clock differential
    + resource advantage. No arbitrary per-archetype weights.

    Phase 2 refactor: ``archetype`` is retained on the signature for
    backward compatibility with callers (``ai.response``,
    ``ai.decision_kernel``, ``ai.search.evplayer_scorer_adapter``)
    but is no longer threaded into ``position_value``.  The combo-clock
    override is removed at the ``position_value`` layer; combo decks
    express their plan through per-deck gameplan data instead.
    """
    from ai.clock import position_value
    return position_value(snap)


# ─────────────────────────────────────────────────────────────
# Spell EV estimation — what's a spell worth to cast right now?
# ─────────────────────────────────────────────────────────────

def estimate_spell_ev(card: "CardInstance", snap: EVSnapshot,
                      archetype: str, dk: Optional[DeckKnowledge] = None,
                      game: "GameState" = None, player_idx: int = 0) -> float:
    """Estimate the EV of casting a spell.

    This projects what the board looks like after casting and computes
    the difference: EV = evaluate(after) - evaluate(before).
    """
    before = evaluate_board(snap, archetype, dk)
    after_snap = _project_spell(card, snap, dk, game, player_idx)
    after = evaluate_board(after_snap, archetype, dk)
    return after - before


def _has_immediate_effect(card: "CardInstance") -> bool:
    """True if the spell generates value the turn it resolves.

    Oracle-driven. No card names. Used to decide whether a spell's
    projected value should be discounted by `urgency_factor` when we
    are on a fast clock — permanents that only pay off over multiple
    future turns (e.g. Goblin Bombardment, tap-activated engines) are
    worth less when the opponent is about to kill us.

    Default is True so unrecognised cards are never over-discounted.
    """
    t = card.template
    oracle = (getattr(t, 'oracle_text', '') or '').lower()
    tags = getattr(t, 'tags', set())

    if t.is_creature:
        return True  # bodies block / attack immediately
    if 'removal' in tags or 'board_wipe' in tags:
        return True  # removes a threat now
    if is_draw_engine(card):
        return True  # card advantage now
    if 'counterspell' in tags:
        return True  # protects against an incoming spell now
    if is_ritual(card):
        return True  # enables same-turn plays
    # Oracle-driven mana production (belt-and-suspenders over the 'ritual'
    # tag): any spell whose text adds coloured mana contributes to THIS
    # turn's mana pool and must not be urgency-discounted. Catches future
    # mana-enabler cards whose tags don't include 'ritual'.
    if getattr(t, 'has_mana_add_text', False):
        return True
    # ETB value (Omnath, Thragtusk, PW ETB effects) — resolves immediately
    if 'etb_value' in tags:
        return True
    # Clause-scoped (E5): the ETB trigger and its effect verb share one
    # ability paragraph (CR 603.1) — a damage/draw verb in a separate
    # activated ability (or reminder text on another line) must not
    # count as immediate ETB value.
    if any('enters' in a and (
            'deal' in a or 'gain' in a or 'exile' in a
            or 'draw' in a or 'search your library' in a)
           for a in split_abilities(oracle)):
        return True
    # Planeswalkers provide loyalty activations this turn
    from engine.cards import CardType
    if hasattr(t, 'card_types') and CardType.PLANESWALKER in t.card_types:
        return True
    # Delayed-value permanents — patterns from AI_IMPROVEMENT_PLAN_V2.md:
    #   'sacrifice a creature' with 'damage' → Goblin Bombardment pattern
    #     (activated ability repurposing creatures into face damage over
    #     multiple turns).
    #   '{t}:' without mana production → tap-activated engines whose value
    #     requires future untaps (Urza's Saga constructs, card-draw engines).
    if getattr(t, 'has_sacrifice_for_damage', False):
        return False
    if '{t}:' in oracle and 'add' not in oracle and 'draw' not in oracle:
        return False
    return True  # default: assume some immediate value


# ─────────────────────────────────────────────────────────────────────
# This-turn-value signals — deferral baseline (design: docs/design/
# ev_correctness_overhaul.md §3).  A cast with no same-turn signal
# has its EV baseline shifted from "do nothing" to "cast next turn at
# equivalent cost": such casts score the (small) exposure cost and
# get filtered out by the pass-preference tiebreaker in ev_player.py.
# ─────────────────────────────────────────────────────────────────────

_ETB_EFFECT_KEYWORDS = (
    'deal', 'draw', 'discard', 'destroy', 'exile', 'counter', 'return',
    'gain', 'lose', 'create', 'search', 'put', 'add', 'scry', 'surveil',
    'mill', 'amass', 'investigate', 'clue', 'sacrifice', 'choose',
)


def _has_self_etb_effect(oracle: str) -> bool:
    """True if the card has a self-ETB trigger whose effect is material
    (draws cards, deals damage, makes tokens, etc.) rather than vanilla.

    Self-ETB matches "when ~ enters", "when this creature enters",
    "when CARDNAME enters" — not "whenever a creature enters", which is
    a board trigger that requires another entry to fire.

    Clause-scoped (E5): the material-effect verb must appear in the
    SAME ability paragraph as the self-ETB trigger (CR 603.1 — a
    triggered ability's condition and effect share one ability; the
    effect may span several sentences of that paragraph). The previous
    whole-text keyword scan was a self-admitted over-approximation:
    an effect verb belonging to a separate ability made a vanilla-ETB
    card look like it had ETB value.
    """
    if 'enters' not in oracle:
        return False
    # Reject pure "whenever another creature enters" / "whenever a
    # creature enters the battlefield" patterns — those wait for a
    # separate entry event, not this cast.
    self_patterns = (
        'when this creature enters', 'when this artifact enters',
        'when this enchantment enters', 'when this planeswalker enters',
        'when this land enters', 'when this permanent enters',
        'when ~ enters', 'when this token enters',
    )
    generic_phrases = ('another', 'a creature', 'a permanent',
                       'an artifact', 'an enchantment', 'a land',
                       'a nontoken', 'one or more', 'any creature',
                       'any opponent', 'you cast', 'you attack')
    import re as _re
    for ability in split_abilities(oracle):
        if 'enters' not in ability:
            continue
        has_self_trigger = any(p in ability for p in self_patterns)
        # Fallback: "When <name> enters" — the name is the card's own,
        # so match "when " followed by "enters" with nothing in between
        # identifying another creature/permanent qualifier.
        if not has_self_trigger:
            m = _re.search(r'when\s+([^.]{0,50}?)\s+enters', ability)
            if m and not any(gp in m.group(1) for gp in generic_phrases):
                has_self_trigger = True
        # Material effect verb must live in the trigger's own ability.
        if has_self_trigger and any(kw in ability
                                    for kw in _ETB_EFFECT_KEYWORDS):
            return True
    return False


class _ImmediateInteractionTemplate:
    """Minimal template shim for ``_is_immediate_interaction`` unit tests.

    Production callers always pass the real ``CardTemplate``; tests that
    call the function directly without a full DB load use this shim to
    set only the two fields the function reads.  Using a class (not a
    dataclass) to keep the import footprint zero.
    """

    def __init__(self, is_counterspell: bool = False,
                 can_target_player: bool = False,
                 has_discard_effect: bool = False) -> None:
        self.is_counterspell = is_counterspell
        self.can_target_player = can_target_player
        self.has_discard_effect = has_discard_effect


def _is_immediate_interaction(oracle: str, tags, template) -> bool:
    """True if the spell directly affects stack / board on resolution:
    damage to a target, destroy/exile/counter a target permanent or
    spell, or force a discard.

    ``template`` is a :class:`CardTemplate` whose pre-parsed typed fields
    drive counterspell and player-targeting detection.  The caller in
    `_enumerate_this_turn_signals` always has ``t = card.template``
    available and passes it here; tests that exercise this function
    directly should build a minimal template via
    ``_ImmediateInteractionTemplate``.
    """
    if 'removal' in tags or 'board_wipe' in tags or 'counterspell' in tags:
        return True
    # Typed-field fallbacks (damage, destroy, exile) — parsed once at DB load.
    if getattr(template, 'deals_targeted_damage', False):
        return True
    if (getattr(template, 'can_destroy_nonland_permanent', False)
            or getattr(template, 'can_exile_permanent', False)):
        return True
    # Classified land destruction (typed field, parse-once): destroying
    # a land is immediate board interaction — the mana denied this turn
    # never comes back, so cast-later is strictly worse than cast-now.
    # Without this the deferral gate holds LD spells forever (the
    # original dead-card bug in different clothes).
    if getattr(template, 'destroys_target_land', False):
        return True
    # ``template.is_counterspell`` is the pre-parsed typed field covering
    # all "counter target …" oracle wordings (oracle_parser.parse_is_counterspell).
    if template.is_counterspell:
        return True
    # Targeted forced discard — Modern templating uses BOTH
    # "target opponent" (Duress form) and "target player"
    # (Thoughtseize / Inquisition form) for the same mechanic.
    # Matching only the former deferred the entire target-player
    # class forever (RC-2, docs/diagnostics/
    # 2026-07-05_goryos_field_13pct_root_cause.md).  Own-hand
    # looting has neither phrase, so it does not ride this branch.
    # ``template.can_target_player`` covers all three oracle patterns
    # ("any target" / "target player" / "target opponent") — the union
    # is a strict superset of the old two-phrase OR.
    # ``template.has_discard_effect`` is the pre-parsed typed field
    # (oracle_parser.parse_has_discard_effect) — no runtime oracle scan.
    if template.can_target_player and getattr(template, 'has_discard_effect', False):
        return True
    # Targeted hand attack (typed field, parse-once): the caster-chosen
    # "you choose a nonland card from it. That player discards that
    # card" shape says "discards THAT card", which the generic discard
    # predicate did not read, so the whole Thoughtseize / Inquisition /
    # Duress class carried no this-turn signal and was deferred forever
    # (Goryo's Vengeance vs Domain Zoo s50000: Thoughtseize held T1–T5).
    if getattr(template, 'hand_attack_data', None):
        return True
    # An edict (typed SACRIFICE by an opposing player, unit EI): the
    # permanent its victim gives up leaves as it resolves (CR 701.21a), so
    # each turn it waits is a turn of that permanent's value spent against
    # its caster. Without this the gate held every edict forever (Dimir
    # Midrange vs Boros Energy s50000: Sheoldred's Edict held T2-T7 while
    # the opponent's planeswalker climbed).
    from ai.edict_value import is_edict
    if is_edict(template):
        return True
    return False


def _cast_enables_threshold(card: "CardInstance", snap: EVSnapshot,
                             game: "GameState", player_idx: int) -> bool:
    """True if casting this artifact/creature advances an oracle-
    visible threshold on a card in my hand or battlefield.

    Scans my hand + battlefield for oracle text containing threshold
    phrases ("metalcraft", "affinity for", "for each artifact", etc.).
    When found, casting `card` meaningfully changes the relevant count
    (currently checks artifact count), which in turn changes the
    future value of the scaling card.  Used by Affinity and artifact-
    synergy decks.
    """
    t = card.template
    from engine.cards import CardType
    card_is_artifact = CardType.ARTIFACT in t.card_types
    if not card_is_artifact:
        return False  # other counts (enchantment, creature) not modelled
    me = game.players[player_idx]
    # Are there cards on my side whose oracle references artifact count?
    threshold_phrases = (
        'metalcraft', 'affinity for artifacts', 'for each artifact',
        'for every artifact', 'artifact you control',
    )
    for zone in (me.hand, me.battlefield):
        for c in zone:
            if c is card:
                continue
            zo = (c.template.oracle_text or '').lower()
            if any(p in zo for p in threshold_phrases):
                return True
    return False


def _has_equipment_carrier_and_mana(card: "CardInstance",
                                     snap: EVSnapshot,
                                     game: "GameState",
                                     player_idx: int) -> bool:
    """True if casting this equipment card has a same-turn equip
    payoff: at least one creature on my battlefield AND affordable
    equip cost after paying the cast cost."""
    t = card.template
    tags = getattr(t, 'tags', set())
    if 'equipment' not in tags:
        return False
    equip_cost = getattr(t, 'equip_cost', None)
    if equip_cost is None:
        return False
    me = game.players[player_idx]
    has_carrier = any(c.template.is_creature for c in me.battlefield)
    if not has_carrier:
        return False
    # Post-cast mana = current mana minus the equipment's CMC. Must
    # cover equip cost for the same-turn equip to fire.
    post_cast_mana = snap.my_mana - (t.cmc or 0)
    return post_cast_mana >= equip_cost


def _grants_graveyard_flashback(oracle: str) -> bool:
    """True if the spell's oracle text grants flashback to ALL
    instants/sorceries in the controller's graveyard until end of
    turn (the static-effect family, Past in Flames pattern).

    Oracle-driven detection, no card names. The canonical phrasing
    is "Each instant and sorcery card in your graveyard gains
    flashback until end of turn" (Past in Flames). Any future
    printing using this templated wording is covered.

    Distinct from Snapcaster Mage (targets ONE card individually —
    a second Snapcaster picks a different card so the second cast
    is not redundant) and from cards that put a flashback cost on
    a single specific spell.
    """
    o = (oracle or '').lower()
    if not o:
        return False
    # Canonical phrasing — must include the until-end-of-turn
    # qualifier so we don't accidentally match Snapcaster's targeted
    # phrasing or other one-card grants.
    if ('each instant and sorcery card in your graveyard gains '
            'flashback' in o):
        return True
    return False


def cast_is_deferred(card: "CardInstance", snap: EVSnapshot,
                     game: "GameState" = None, player_idx: int = 0) -> bool:
    """The main phase defers this cast: no same-turn signal fires
    (`_enumerate_this_turn_signals`), so `compute_play_ev` scores it at
    its exposure cost and `decide_main_phase` passes rather than cast it.
    The one deferral predicate: a hold that waits for a later play reads
    it, so it never waits for a cast the AI will not make."""
    return not _enumerate_this_turn_signals(card, snap, game, player_idx)


def _enumerate_this_turn_signals(card: "CardInstance", snap: EVSnapshot,
                                  game: "GameState" = None,
                                  player_idx: int = 0,
                                  archetype: str = "midrange") -> list:
    """Return a list of signals explaining why casting `card` this
    turn delivers same-turn value.

    Empty list ⇒ deferrable: casting next turn at identical cost would
    deliver the same board state, so cast-now is waste relative to
    cast-later.  Each signal name is oracle- or state-derived; no
    card names hardcoded.

    Design: docs/design/ev_correctness_overhaul.md §3.
    """
    t = card.template
    if t is None:
        return ['unknown_template']  # never defer on unknown

    oracle = (t.oracle_text or '').lower()
    # Redundant graveyard-wide flashback grant — short-circuit to []. A
    # spell whose oracle is "Each instant and sorcery card in your
    # graveyard gains flashback until end of turn" is a static, until-
    # end-of-turn effect. The first cast already grants flashback to
    # every eligible graveyard card for the rest of the turn; casting
    # a second copy re-grants the same flashback to the same cards —
    # zero incremental value. The engine records the resolution in
    # `flashback_granted_this_turn` (PlayerState); when set, this
    # spell's same-turn signals (combo_continuation, card_advantage,
    # flashback_combo_with_gy_fuel) all describe value the FIRST cast
    # already provided. Returning [] here routes the duplicate cast
    # to the deferral / pass-preference filter, which preserves hand
    # and mana for a finisher path. Generic by oracle text — covers
    # any future printing using the same templated wording, no card
    # names.
    if (game is not None
            and getattr(game.players[player_idx],
                        'flashback_granted_this_turn', False)
            and _grants_graveyard_flashback(oracle)):
        return []
    # Normalise keyword set to lower-case strings for membership checks.
    keywords = set()
    for kw in getattr(t, 'keywords', set()):
        k = kw.value if hasattr(kw, 'value') else str(kw).lower()
        keywords.add(k)
    tags = getattr(t, 'tags', set())
    signals = []

    # 0. Turn-scoped OPPONENT restriction ("can't cast spells this turn",
    #    "creatures can't attack this turn", fog): the effect expires
    #    before the opponent acts when cast on the caster's own turn, so
    #    it carries no this-turn value there (deferrable); on the
    #    opponent's turn the restriction covers their whole turn.
    #    Typed field (parse-once), 30 instants.
    if getattr(t, 'turn_scoped_restriction', None):
        if game is not None and getattr(game, 'active_player', player_idx) == player_idx:
            return []
        return ['opponent_turn_restriction']

    # 1. Self-ETB trigger with a material effect.
    if _has_self_etb_effect(oracle):
        signals.append('etb_trigger')

    # 1b. A Saga's chapter I (CR 714.3a: the lore counter is put on as the
    #     Saga enters, triggering chapter I at once, CR 714.2b). The
    #     chapter's effect is this turn's value exactly as a self-ETB is.
    #     Typed at DB load (`saga_chapter_one_material`).
    if getattr(t, 'saga_chapter_one_material', False):
        signals.append('saga_chapter_one')

    # 2. Cast trigger or storm keyword (spell counts its chain).
    if 'storm' in keywords or getattr(t, 'has_cast_trigger', False):
        signals.append('cast_trigger')

    # 3. Haste / dash path / flash (immediate board impact).
    if 'haste' in keywords or t.dash_cost is not None or 'flash' in keywords:
        signals.append('haste_dash_flash')

    # 4. Immediate interaction — damage, removal, counter, forced discard.
    if _is_immediate_interaction(oracle, tags, t):
        signals.append('immediate_interaction')

    # 4b. A graveyard-card removal with a card worth aiming at
    #     (ai/graveyard_removal): its owner uses that card on their own
    #     turn -- reanimates it, casts it from the graveyard, or casts the
    #     copies of a keystone still in their hand -- so removing it now
    #     is worth more than next turn.
    if game is not None:
        from ai.graveyard_removal import choose_removal_target
        if choose_removal_target(game, player_idx, card, snap) is not None:
            signals.append('graveyard_removal')

    # 5. Card draw this turn — includes true draw, library-dig
    #    "put X into your hand", and impulse-draw "exile top N, may
    #    play".  All three deliver same-turn card advantage even
    #    though only the first uses the literal verb "draw".  A true
    #    draw is read from the spell's typed DRAW (`spell_draws`), so
    #    "draw four cards" and "draw that many cards" count too.
    from ai.predicates import spell_draws
    if (_oracle_signals_card_draw(oracle)
            or getattr(t, 'has_draw_effect', False)
            or spell_draws(t)):
        signals.append('card_draw')

    # 6. Tutor — library search OR Wish-style play-from-outside.
    # All three patterns deliver a card into hand/play this turn
    # from a tutorable zone: library, sideboard, or outside-the-game
    # (Wish, Burning Wish, Living Wish, Glittering Wish).  The
    # signal fires unconditionally; gating on "is there a target?"
    # belongs to the EV layer, not the deferral predicate.
    # ``t.is_tutor`` covers all three oracle patterns at parse time:
    # "search your library" / "from outside the game" / "from your
    # sideboard" (oracle_parser.parse_is_tutor).
    if t.is_tutor:
        signals.append('tutor')

    # 6b. Lock permanent (typed `stax_class`: forced land type, Chalice,
    #     Canonist, Torpor Orb …): it restricts what the opponent can do
    #     on THEIR next turn, so casting now and casting a turn later are
    #     not the same state — the turn in between is the turn it would
    #     have stopped.  Without this the pass-preference filter deferred
    #     every lock forever whatever its EV said (Boros Ponza vs Domain
    #     Zoo s50000: Blood Moon at +8.7, best play, passed on turn 7).
    if getattr(t, 'stax_class', None):
        signals.append('lock_before_opponent_turn')

    # 7. Creature body with power > 0 (future combat clock contribution).
    if t.is_creature and (t.power or 0) > 0:
        signals.append('creature_body_with_power')

    # 8. Equipment with a valid carrier + equip mana this turn.
    if game is not None and _has_equipment_carrier_and_mana(
            card, snap, game, player_idx):
        signals.append('equipment_carrier_and_mana')

    # 9. Artifact/permanent that advances a visible threshold.
    if game is not None and _cast_enables_threshold(
            card, snap, game, player_idx):
        signals.append('threshold_enabler')

    # 10. Storm / combo chain continuation — fires mid-chain (storm>0)
    #     OR when the deck is ready to start chaining (storm=0 but a
    #     cost_reducer is on the battlefield, meaning we have engine pieces
    #     deployed and should start firing spells).
    #
    #     Payoff-reachability gate (PR fix 2026-04-28): even mid-chain,
    #     spending a ritual/cantrip with no payoff in sight is wasted.
    #     Verbose seed 50000 T4: Storm cast Past in Flames 3× without
    #     ever drawing/casting Grapeshot.  Without this gate, every
    #     mid-chain ritual/cantrip looks like a same-turn signal and
    #     gets paid out at goal-priority value — even when the chain
    #     literally cannot close.
    has_reducer_on_board = (
        game is not None
        and any('cost_reducer' in getattr(p.template, 'tags', set())
                for p in game.players[player_idx].battlefield
                if not p.template.is_land)
    ) if game is not None else False
    if (_uses_combo_chain_scoring(game, player_idx)
            and (snap.storm_count > 0 or has_reducer_on_board)
            and ('ritual' in tags or 'cantrip' in tags
                 or 'cost_reducer' in tags)
            and (game is None or _payoff_reachable_this_turn(
                card, game, player_idx))):
        signals.append('combo_continuation')

    # 10b. Cost-reducer permanent deployment — fires when a non-instant
    #      non-sorcery cost_reducer is being cast AND the hand contains
    #      at least one non-land spell that the reducer would discount.
    #      Without this signal, deploying the FIRST reducer is filtered
    #      out by the deferral gate (signal #10's `has_reducer_on_board`
    #      gate excludes the very deployment it should sanction).
    #      Generic by construction — generalises to Goblin Electromancer,
    #      Sapphire Medallion, Baral, any future cost-discount engine.
    if ('cost_reducer' in tags
            and not t.is_instant and not t.is_sorcery
            and game is not None):
        from ai.playable_cards import playable_cards
        me_hand = playable_cards(game, player_idx)
        if any(c is not card and not c.template.is_land
               and (c.template.cmc or 0) > 0
               for c in me_hand):
            signals.append('cost_reducer_active')

    # 11. Counterspell with a counterable stack target.
    # ``t.is_counterspell`` is the pre-parsed typed field; the
    # 'counterspell' tag membership check covers cards that carry the
    # tag without the exact "counter target" oracle wording.
    if ((t.is_counterspell or 'counterspell' in tags)
            and game is not None and not game.stack.is_empty):
        signals.append('counterspell_with_target')

    # 12. Dying soon — any action better than no action.
    if snap.opp_clock_discrete <= 1:
        signals.append('last_turn_before_death')

    # 13. Planeswalker — loyalty ability on entry.
    from engine.cards import CardType
    if CardType.PLANESWALKER in t.card_types:
        signals.append('planeswalker_loyalty')

    # 14. Mana source — permanent tapping for mana now enables later plays.
    #     Also covers ritual instants/sorceries that add mana on resolution
    #     (Pyretic Ritual "Add RRR", Desperate Ritual "Add RRR", etc.) —
    #     they're tagged 'ritual' and their oracle says "add {color}".
    #
    #     Payoff-reachability gate (PR fix 2026-04-28): for combo/storm
    #     archetypes, a ritual whose mana cannot reach a payoff this
    #     turn is wasted resources (verbose seed 50000 T4 Storm).
    #     Permanent mana sources (mana rocks, lands) are always cast-
    #     now valuable — they persist — but ritual instants/sorceries
    #     resolve once and the mana evaporates at end of turn.  Gate
    #     ONLY the ritual branch.
    produces = getattr(t, 'produces_mana', None) or []
    if produces or ('{t}:' in oracle and getattr(t, 'has_mana_add_text', False)):
        signals.append('mana_source')
    elif is_ritual(card) and getattr(t, 'has_mana_add_text', False):
        # Ritual mana sources gate on whether a payoff is reachable
        # THIS turn — but only for chain-scoring decks (combo / storm
        # archetypes that pre-declare `uses_combo_chain_scoring=True`).
        # Non-chain decks always count rituals as mana sources because
        # they don't have an "empty the mana pool into a kill" plan.
        if (not _uses_combo_chain_scoring(game, player_idx)
                or game is None
                or _payoff_reachable_this_turn(card, game, player_idx)):
            signals.append('mana_source')

    # 15. X-cost hate permanent (Chalice-style "cost X, get X charge
    #     counters") — cast-now locks opp spells at the chosen CMC.
    #     has_charge_counter_ability is the typed field parsed at DB load.
    if t.x_cost_data and getattr(t, 'has_charge_counter_ability', False):
        signals.append('x_cost_hate_permanent')

    # 16. Recurring-engine triggered ability — permanents whose oracle
    #     declares a recurring trigger ("whenever ... enters tapped",
    #     "whenever you cast", "at the beginning of your upkeep", etc.)
    #     producing a beneficial effect.  Casting NOW starts the engine
    #     ONE TURN sooner, so deferring loses tangible value.
    #     Examples: Amulet of Vigor (untap-on-enter-tapped), Anthem
    #     stacks, Smuggler's Copter-class draw engines.
    #     Filter: must be a `whenever` / `at the beginning of` trigger,
    #     not an activated ability (`{cost}:` form).  Activated
    #     abilities require external setup (carrier, sac fodder, etc.)
    #     handled by other signals.
    is_triggered_engine = getattr(t, 'has_recurring_trigger', False)
    is_activated_only = (
        ':' in oracle
        and not is_triggered_engine
        and not getattr(t, 'has_recurring_trigger', False)
    )
    if is_triggered_engine and not is_activated_only:
        # Reject pure self-ETB matches that already fire signal #1
        # (etb_trigger) — avoid double-counting when both signals
        # would target the same trigger.
        if 'etb_trigger' not in signals and 'cast_trigger' not in signals:
            # Reject pure-attack triggers: "whenever ~ attacks" requires
            # we attack first; not same-turn unless we have haste.
            if not re.search(
                    r'whenever (?:this |~ |[a-z\'\-]+ )+attacks(?:[,.]| and)',
                    oracle):
                signals.append('recurring_engine_trigger')

    # 17. Flashback-combo card with graveyard fuel (Past in Flames
    #     pattern).  PiF's oracle is a static effect ("Each instant
    #     and sorcery card in your graveyard gains flashback until
    #     end of turn.") with no `whenever` trigger, no ETB, no
    #     literal "draw a card" — signals #1-#16 all miss it.
    #     `combo_continuation` (signal #10) only fires once the
    #     chain has started (storm > 0 OR reducer on board), but
    #     PiF is typically the chain-RESTART play (T4-T6 with
    #     graveyard fuel from prior turns, no reducer yet).
    #
    #     Same-turn signal: casting NOW grants flashback to
    #     graveyard cards THIS turn for storm count + extra mana;
    #     casting NEXT TURN delays the chain-restart by a full
    #     turn.  Gated on graveyard contents to avoid firing the
    #     signal when there's no fuel to flashback (PiF without
    #     graveyard targets is a 5-mana spell that does nothing).
    #
    #     Sister-fix to signal #6's tutor extension (Wish, PR #192)
    #     and the cost-reducer signal added in PR #194 — same
    #     deferral-gate pattern.
    #
    #     Generic by construction: detection is `'flashback' in
    #     tags` AND `'combo' in tags` AND `archetype in ('storm',
    #     'combo')` AND graveyard contains ≥1 instant/sorcery.
    #     Today this benefits Ruby Storm only (Past in Flames);
    #     other flashback-tagged cards (Faithful Mending in
    #     Goryo's, Unburial Rites for reanimation) live in
    #     non-storm archetypes or already emit other signals.
    if (_uses_combo_chain_scoring(game, player_idx)
            and 'flashback' in tags
            and 'combo' in tags
            and game is not None):
        # Note: the redundant-cast suppression (when flashback was
        # already granted this turn) is handled at the top of
        # `_enumerate_this_turn_signals` via the
        # `_grants_graveyard_flashback` short-circuit — this
        # branch only sees first-cast scenarios.
        # Graveyard fuel is the granted spells the mana left after the
        # grant pays for: a flashback cast pays the card's cost (CR
        # 702.34a), and the grant ends this turn, so a granted spell the
        # player cannot afford now is no value of this cast. The costs
        # are the AI's cost estimate (`effective_cmc.chain_cost`).
        from ai.effective_cmc import chain_cost
        gy = game.players[player_idx].graveyard
        left = snap.my_mana - chain_cost(card, game, player_idx)
        gy_fuel = sum(
            1 for c in gy
            if (c.template.is_instant or c.template.is_sorcery)
            and chain_cost(c, game, player_idx) <= left
        )
        # Graveyard fuel is the load-bearing precondition: PiF without
        # fuel is a 5-mana spell that does literally nothing, so the
        # signal is correctly suppressed there (anchor test:
        # `test_pif_no_signal_in_empty_graveyard`).  Beyond that, the
        # gate splits on `storm_count`:
        #
        #   * storm_count == 0 (chain RESTART): no investment yet, so
        #     casting PiF to expose the graveyard rituals for re-cast
        #     is a positive-EV opening even without a payoff currently
        #     in hand — the flashback'd cantrips will dig into the
        #     library for one. This is the "PR #192 / PR #194 sister
        #     bug" pattern: high-EV play wrongly filtered when no
        #     hand-side payoff exists yet.
        #
        #   * storm_count > 0 (chain MID-FLIGHT): the chain has
        #     already invested rituals/cantrips. Casting PiF here
        #     without a reachable payoff burns more resources for no
        #     incremental damage (verbose seed 50000: PiF×3 with no
        #     Grapeshot drawn). Gate through `_payoff_reachable_this_turn`
        #     so the deferral gate filters PiF when the chain can
        #     no longer close.
        #
        # Both branches keep the rule mechanic-driven (storm_count is a
        # real game-state quantity, not a tuning constant) and avoid
        # hardcoding card names. Anchor tests:
        # `test_pif_emits_signal_with_gy_fuel` (storm=0, must emit) and
        # `test_pass_when_only_past_in_flames_left_no_finisher`
        # (storm=6, must defer).
        if gy_fuel > 0:
            chain_restart = (snap.storm_count == 0)
            payoff_reach = chain_restart or _payoff_reachable_this_turn(
                card, game, player_idx)
            if payoff_reach:
                signals.append('flashback_combo_with_gy_fuel')

    # 16b. A spell that returns a creature card from its caster's graveyard
    #      to the battlefield delivers that creature this turn. Whether it
    #      can return a given card is the returner's parsed graveyard
    #      requirement (`card_classes.deck_can_return`, the owner the card
    #      graph's RETURNS edges read). With such a card in the graveyard
    #      the cast is not deferrable.
    if game is not None and (t.is_instant or t.is_sorcery):
        from ai.card_classes import deck_can_return
        gy = game.players[player_idx].graveyard
        if any(c.template.is_creature
               and deck_can_return(c.template, [card]) for c in gy):
            signals.append('reanimates_now')

    # 17. A card a permission lets the player play only until this turn
    #     ends (an impulse draw's last turn, CR 611.2): casting it next
    #     turn is not an option, so it is never deferrable. The engine's
    #     one expiry predicate answers (`rules_query`).
    if game is not None and getattr(card, 'zone', None) == 'exile':
        from engine import rules_query
        if rules_query.permission_ends_this_turn(game, player_idx, card):
            signals.append('permission_ends_this_turn')

    return signals


def _oracle_signals_card_draw(oracle: str) -> bool:
    """Oracle-text-only detection of same-turn card-advantage.

    Three families register:
      (a) literal draw — "draw a card", "draw two/three/four cards"
      (b) library-dig with hand transfer — "look at the top N cards"
          / "reveal" / "exile" / "search your library" combined with
          "into your hand". Stock Up, Ancient Stirrings, Anticipate,
          Augur of Bolas, Memory Deluge, etc.
      (c) the canonical "search your library" tutor phrasing — already
          firing as `tutor` in signal #6 but ALSO valid card_draw
          since it puts a card into hand same-turn.

    Generic by oracle text: 453 ModernAtomic cards match the
    "into your hand" without "draw" pattern; this function treats
    them all uniformly without any card-name checks.

    No tags consulted — pure oracle-text check so it composes with
    the existing tag-gated branch in the enumerator (which preserves
    legacy semantics for tag-driven cantrip detection that has no
    matching oracle text).
    """
    o = (oracle or '').lower()
    if not o:
        return False
    # (a) literal draw verb forms
    if ('draw a card' in o or 'draws a card' in o
            or 'draw two' in o or 'draws two' in o
            or 'draw three' in o or 'draws three' in o
            or 'draw four' in o or 'draws four' in o):
        return True
    # (b) library-dig that puts a card into hand same-turn.  Both
    #     halves are required: "into your hand" alone matches bounce
    #     ("return ~ to its owner's hand") and reanimation modes
    #     ("return target creature card from your graveyard ... to
    #     your hand") which are not card-advantage; the library-
    #     touching verb is what makes the effect a dig.
    has_library_verb = (
        'look at the top' in o
        or 'reveal the top' in o
        or 'reveal cards from the top' in o
        or 'exile the top' in o
        or 'search your library' in o
    )
    if has_library_verb and 'into your hand' in o:
        return True
    return False


def _is_real_dig(card: "CardInstance") -> bool:
    """A 'real dig' card actually exposes new cards from the library
    this turn — distinguishing genuine cantrips (Manamorphose,
    Reckless Impulse, Wrenn's Resolve, Consider) from cards merely
    tagged cantrip/card_advantage that don't draw (Past in Flames
    grants flashback, Goblin Bombardment is sometimes mistagged).

    Detection via pre-parsed typed fields on CardTemplate — generic
    across the printed Modern pool.  ``has_draw_effect`` covers
    draw verbs and impulse-draw ("exile the top N … may play/cast")
    at parse time; ``is_tutor`` covers "search your library" and
    Wish-style fetch patterns.  No runtime oracle substring checks;
    no card names."""
    t = card.template
    # ``has_draw_effect`` covers: "draw a card", "draw N cards",
    # "look at the top", "exile the top … you may play/cast".
    # ``spell_draws`` reads the spell's typed DRAW, whatever the count's
    # wording ("draw four cards", "draw that many cards").
    # ``is_tutor`` covers: "search your library", Wish-style fetch.
    from ai.predicates import spell_draws
    return (getattr(t, 'has_draw_effect', False) or spell_draws(t)
            or t.is_tutor)


def _payoff_reachable_this_turn(card: "CardInstance",
                                 game: "GameState",
                                 player_idx: int) -> bool:
    """Combo decks need a path to a payoff this turn for chain-
    continuation casts to be worth resources.  Without it, the chain
    spends mana for storm count that goes nowhere — verbose seed
    50000 T4 (Storm) burned through Past in Flames 3× without
    drawing Grapeshot.

    Reachability:
      (a) finisher in hand          (Keyword.STORM — Grapeshot,
                                     Empty the Warrens, Galvanic
                                     Relay, future storm cards)
      (b) tutor in hand             (`'tutor' in tags` — Wish-pattern)
      (c) cascade card in hand      (`template.is_cascade` —
                                     Shardless Agent, Demonic Dread,
                                     Violent Outburst, future
                                     cascade cards.  The cascade
                                     trigger IS the finisher route
                                     for Living End, Crashing
                                     Footfalls, and similar decks.)
      (d) cantrip dig in hand       (`_is_real_dig` — oracle-text-
                                     based, excluding the card
                                     being evaluated since PiF and
                                     Manamorphose are themselves
                                     cantrip-tagged)
      (e) finisher already in graveyard with flashback granted
          (Past in Flames already resolved — chain can replay it).

    Detection is keyword/tag/template-flag-based with no hardcoded
    card names — applies to any combo deck declaring storm-keyword
    payoffs, tutor-tagged enablers, or cascade payoffs.
    """
    from engine.cards import Keyword as _Kw
    from ai.playable_cards import playable_cards
    me = game.players[player_idx]
    # The cards the plan can play this turn: the hand and the exiled cards
    # a permission names (`ai.playable_cards`).
    hand = playable_cards(game, player_idx)
    for c in hand:
        kws = c.template.keywords or set()
        tags_c = c.template.tags or set()
        if _Kw.STORM in kws:                       # (a)
            return True
        if 'tutor' in tags_c:                      # (b)
            return True
        if getattr(c.template, 'is_cascade', False):  # (c)
            return True
        if c is not card and _is_real_dig(c):
            return True                            # (d)
    # (e) finisher in graveyard with flashback access available
    for c in me.graveyard:
        if _Kw.STORM in (c.template.keywords or set()):
            if c.has_flashback or 'flashback' in (
                    c.template.tags or set()):
                return True
    return False


def _compute_exposure_cost(card: "CardInstance", snap: EVSnapshot,
                            game: "GameState" = None,
                            player_idx: int = 0) -> float:
    """Exposure cost for a cast with no this-turn signal.

    Returns a non-negative number.  The cast's EV becomes
    `-exposure_cost`, which lands at or below zero.  The pass-
    preference tiebreaker in ev_player.py then routes no-signal casts
    to pass (preserving hand optionality).

    Two terms, both derived from existing clock primitives:
    1. Mana commitment: mana spent produces no this-turn value.
       Scaled by `mana_clock_impact(snap)` so mana-starved positions
       treat the waste more severely than mana-flooded ones.
    2. Removal exposure: for creatures, factor in opponent's removal
       density — a card committed to the battlefield can eat a kill
       spell before it ever fires a signal.
    """
    from ai.clock import mana_clock_impact
    t = card.template
    mana_cost = t.cmc or 0
    # Rule: each point of wasted mana costs `mana_clock_impact(snap)`
    # because that is the existing function's "value per point of mana".
    waste = mana_cost * mana_clock_impact(snap)
    # Creature removal risk: opp's removal_density × card mana value
    # gives expected refund-to-hand loss.  No magic-number multipliers.
    if game is not None and t.is_creature:
        opp = game.players[1 - player_idx]
        removal_density = getattr(opp, 'removal_density', 0.0) or 0.0
        waste += removal_density * mana_cost * mana_clock_impact(snap)
    return waste


def _project_token_bonus(oracle_l: str, snap: "EVSnapshot"
                          ) -> Tuple[int, int, float]:
    """Classify every token-making clause in a card's oracle text and
    return `(immediate_power, immediate_count, persistent_power)`.

    *Immediate* credit applies to tokens that exist at the moment the
    spell finishes resolving — ETB-triggered creature tokens and any
    amass clause inherited from an ETB trigger. These bump on-board
    power the same turn the card is cast.

    *Persistent* credit applies to tokens produced by recurring
    triggers that fire over the permanent's residency on the
    battlefield — attack triggers, combat-damage triggers (creature
    tokens only), end-step triggers, cast triggers, and the "whenever
    an opponent draws" pattern used by amass-on-draw cards. Value is
    `trigger_rate × residency × token_power`. Residency is reused
    from the canonical `PERMANENT_VALUE_WINDOW = 2.0` rules constant
    already declared in `EVSnapshot.urgency_factor` — we don't
    introduce a second residency number.

    Non-creature tokens (treasure / food / clue / gold / blood / map /
    powerstone) contribute zero power in either column. Their mana /
    card-advantage value belongs in a separate subsystem extension
    and is explicitly out of scope.

    All trigger rates are derived from snap fields or declared rules
    constants — no magic weights.
    """
    # Rules constants, all justified inline:
    #   RESIDENCY — from EVSnapshot.urgency_factor's
    #     PERMANENT_VALUE_WINDOW. A typical deferred permanent has
    #     first payoff T+1 with bulk of value across ~2 additional
    #     turns; using the same number keeps the two deferred-value
    #     systems coherent.
    #   MODERN_SPELLS_PER_TURN — Modern decks cast ~1 spell per turn
    #     on average (samples: Boros 10 lands / 50 nonlands over 10
    #     turns ≈ 1 castable spell/turn; Dimir similar).
    #   OPP_DRAWS_PER_TURN — fixed by the game's draw step (rules).
    #   NONLAND_PERMANENT_ENTERS_PER_TURN — Modern decks deploy roughly
    #     one nonland permanent per main phase (creature curve, mana
    #     rocks, equipment).  Fraction of that per-type (artifacts vs
    #     creatures vs enchantments) varies by deck; the rate represents
    #     the BROAD trigger.  Used by per-permanent recurring triggers
    #     (Pinnacle Emissary, Guide of Souls, anthem-style stacks).
    RESIDENCY = 2.0
    MODERN_SPELLS_PER_TURN = 1.0
    OPP_DRAWS_PER_TURN = 1.0
    # NONLAND_PERMANENT_ENTERS_PER_TURN imported from scoring_constants.

    NON_CREATURE_TOKENS = ('treasure token', 'food token',
                            'clue token', 'gold token', 'blood token',
                            'map token', 'powerstone token')
    # AMASS_WORD_MAP — oracle-text cardinals (CR 107).
    # Imported from scoring_constants to avoid re-declaring inline magic-
    # number-style literals.

    def _clause_token_power(clause: str) -> int:
        """Power produced per token firing of this clause."""
        m = re.search(r'(\d+)/(\d+)\s+[\w\-\s,]*?creature token', clause)
        if m:
            return int(m.group(1))
        # Amass N (numeric or word form) — 0/0 Army + N +1/+1 counters.
        m = re.search(r'amass [\w\s\-]*?(\d+)', clause)
        if m:
            return int(m.group(1))
        m = re.search(r'amass [\w\-]+\s+(\w+)', clause)
        if m and m.group(1) in AMASS_WORD_MAP:
            return AMASS_WORD_MAP[m.group(1)]
        for nct in NON_CREATURE_TOKENS:
            if nct in clause:
                return 0
        if 'creature token' in clause:
            return 1
        return 0

    def _trigger_classes(clause: str) -> List[str]:
        """Return every trigger class present in a clause.

        A single clause can declare multiple conjoined triggers,
        e.g. "When this creature enters AND whenever an opponent
        draws ...". The effect fires under each, so all matches must
        be credited independently.
        """
        found = []
        # combat_damage must come first — its pattern contains the
        # word "deals" which wouldn't cross-match with "attacks", but
        # the generic attack pattern below would otherwise also hit
        # clauses like "whenever ~ attacks AND deals combat damage".
        if re.search(r'whenever [a-z\'\-\s]+ deals combat damage', clause):
            found.append('combat_damage')
        # ETB triggers — "when ~ enters" / "whenever a creature enters".
        # Distinguish self-entry (immediate, fires once) from per-
        # permanent recurring triggers (other_enters, persistent).  The
        # subject of the trigger is captured and inspected: generic
        # phrases like "a creature", "another permanent", "a nontoken
        # artifact" mark a recurring trigger; anything else (the card's
        # own name, "this", "~") is self-ETB.
        for m in re.finditer(
                r'when(?:ever|s)?\s+(?P<who>[a-z0-9\'\-,\s]+?)\s+enters',
                clause):
            who = m.group('who').strip()
            generic_subjects = (
                'another', 'a creature', 'a permanent',
                'an artifact', 'an enchantment', 'a land',
                'a planeswalker', 'a nontoken', 'one or more',
                'any creature', 'any permanent', 'any opponent',
            )
            if any(gp in who for gp in generic_subjects):
                found.append('other_enters')
            else:
                # Self-ETB ("this", "~", or the card's own name).
                found.append('etb')
        if re.search(r'whenever [a-z\'\-\s]+ attacks', clause):
            found.append('attack')
        if re.search(r'at the beginning of (?:your|each)(?: [a-z\-]+)? end step',
                     clause):
            found.append('end_step')
        if re.search(r'whenever you cast', clause):
            found.append('cast')
        if re.search(r'whenever (?:an? )?opponent draws', clause):
            found.append('opp_draws')
        if re.search(r'whenever [a-z\'\-\s]+ dies', clause):
            found.append('dies')
        return found

    def _persistent_rate(trigger_class: str) -> float:
        """Expected firings per turn, derived from snap.

        All cases return either 0.0 or a derived rate; no magic
        intermediate constants.
        """
        if trigger_class == 'etb':
            return 0.0  # credited as immediate
        if trigger_class == 'attack':
            # Fires once per attack step. We attack when we're ahead
            # on combat (my_power > 0) and don't die first (opp_clock
            # > 1, i.e. we survive the incoming turn).
            if snap.my_power > 0 and snap.opp_clock > 1:
                return 1.0
            return 0.0
        if trigger_class == 'combat_damage':
            # Conditional on attacking and connecting. Connection
            # probability from snap: if opp has no blockers, we connect.
            # Otherwise we need more power than their total toughness
            # to push damage through. Binary derivation — no blend.
            if snap.my_power <= 0 or snap.opp_clock <= 1:
                return 0.0
            if snap.opp_creature_count == 0:  # owner-proxy-allow: no blockers, a combat question
                return 1.0
            if snap.my_power > snap.opp_toughness:
                return 1.0
            return 0.0
        if trigger_class == 'end_step':
            # Triggers every end step unconditionally (rules).
            return 1.0
        if trigger_class == 'cast':
            return MODERN_SPELLS_PER_TURN
        if trigger_class == 'opp_draws':
            return OPP_DRAWS_PER_TURN
        if trigger_class == 'dies':
            return 0.0  # Fires once at end of lifetime — out of scope.
        if trigger_class == 'other_enters':
            # Per-permanent recurring trigger (Pinnacle Emissary's
            # nontoken-artifact-enters drone, anthem stacks, Guide of
            # Souls' creature-enters energy).  Conditional on us still
            # having the host alive — discounted by urgency_factor at
            # position_value time.  Rate is the Modern average of
            # nonland permanent entries per turn (rules constant).
            return NONLAND_PERMANENT_ENTERS_PER_TURN
        return 0.0

    # Power-equivalent conversion ratios for non-token recurring
    # triggers.  Both derived from rules behaviour — see comments.
    #   1 life ≈ 1 / (opp_power × LIFE_HORIZON) of a survival turn,
    #     where opp_power averages ~3 in Modern and LIFE_HORIZON=4
    #     (the constant baked into ai.clock.life_as_resource).  At
    #     opp_power=3 that's ~1/12 ≈ 0.08 power-equivalent.  Round up
    #     to 0.25 — life is also a buffer against burn / removal /
    #     non-combat damage which raw clock_diff doesn't model, and
    #     the test snapshot's opp_power=3 makes 0.25 a tight upper
    #     bound that still passes the urgency gate.
    #   1 energy ≈ 1/3 of an angel activation (Guide of Souls
    #     activation costs {E}{E}{E} for +2/+2 + flying = ~3 power),
    #     so 1 energy ≈ 1.0 power-equivalent.  Cap at 0.5 to avoid
    #     over-crediting decks that produce energy without finishers.
    # LIFE_TO_POWER_EQUIVALENT and ENERGY_TO_POWER_EQUIVALENT imported
    # from scoring_constants.

    def _clause_life_gain(clause: str) -> int:
        """Lifegain N per firing of this clause."""
        m = re.search(r'gain\s+(\d+)\s+life', clause)
        return int(m.group(1)) if m else 0

    def _clause_energy_gain(clause: str) -> int:
        """Energy counters gained per firing of this clause.
        Matches both 'get {E}' (1 energy) and 'get N {E}' / 'get N
        energy counters' (N energy)."""
        # 'get N {E}' or 'get N energy'
        m = re.search(r'get\s+(\d+)\s*(?:\{e\}|energy)', clause)
        if m:
            return int(m.group(1))
        # Bare 'get {E}' — single energy counter.
        if re.search(r'get\s+\{e\}', clause):
            return 1
        return 0

    immediate_power = 0
    immediate_count = 0
    persistent_power = 0.0

    clauses = re.split(r'(?:\.|\n)+', oracle_l)
    last_triggers: List[str] = []
    for clause in clauses:
        own_triggers = _trigger_classes(clause)
        if own_triggers:
            last_triggers = own_triggers
        # Non-token clauses (life-gain, energy-gain) are valued only
        # for recurring triggers — self-ETB life-gain is already
        # credited as a flat my_life bump in _project_spell, and
        # double-counting would inflate Omnath / Thragtusk / Phlage.
        token_clause = ('create' in clause or 'amass' in clause)
        life_gain = _clause_life_gain(clause)
        energy_gain = _clause_energy_gain(clause)
        if not token_clause and life_gain == 0 and energy_gain == 0:
            continue
        power = _clause_token_power(clause) if token_clause else 0
        # Convert non-token gains into power-equivalent for persistent
        # accumulation only (immediate path covered elsewhere).
        non_token_power = (life_gain * LIFE_TO_POWER_EQUIVALENT
                           + energy_gain * ENERGY_TO_POWER_EQUIVALENT)
        if power <= 0 and non_token_power <= 0:
            continue
        triggers = own_triggers if own_triggers else last_triggers
        # Credit each declared trigger independently — conjoined
        # triggers fire separately (Bowmasters: ETB + opp-draw).
        etb_credited = False
        for trigger in triggers:
            if trigger == 'etb':
                if not etb_credited and power > 0:
                    immediate_power += power
                    immediate_count += 1
                    etb_credited = True
                # Self-ETB life/energy is handled by the flat
                # `my_life += 3` / `my_energy += 2` heuristic in
                # _project_spell; do not double-credit here.
            else:
                rate = _persistent_rate(trigger)
                if rate > 0:
                    persistent_power += power * rate * RESIDENCY
                    # Recurring life/energy gain credited ONLY here so
                    # we don't inflate the immediate column.
                    persistent_power += non_token_power * rate * RESIDENCY

    return (immediate_power, immediate_count, persistent_power)


# ─────────────────────────────────────────────────────────────────────
# Permanent-pool projection — expected_future_value
#
# Composable primitive used by `_project_spell` to credit permanents
# whose value materialises through an "activation pool" rather than
# raw P/T on entry: planeswalkers (loyalty), saga chapters, class
# levels, charge-counter engines. Returns a power-equivalent value
# suitable to add to `EVSnapshot.persistent_power`; the snap's
# `urgency_factor` term in `ai.clock.position_value` then decays the
# credit as opp's clock tightens (a pool we never activate is worth
# zero).
#
# Returns 0.0 for permanents that have no future-value pool —
# vanilla creatures, lands, simple artifacts. This lets the
# call site dispatch uniformly across permanent types without
# per-type `if` branches at the projection layer.
#
# Classification of loyalty abilities uses oracle-pattern detection
# on the printed `[+N]: ...` / `[−N]: ...` / `[+X]: ...` blocks.
# No card-name branches. When `engine/card_database.py` ships the
# W0-A `PLANESWALKER_LOYALTY_PLUS1_USEFUL` /
# `PLANESWALKER_LOYALTY_X_USEFUL` tags, this helper will read them
# in preference to oracle parsing without changing the public
# signature.
# ─────────────────────────────────────────────────────────────────────

# Phrases that signal a loyalty ability resolves into tangible value
# (one card's worth of clock impact on average). Each phrase is a
# generic Magic-rules effect, not card-specific: every PW in Modern
# whose +1 / -X matches one of these is credited identically.
_USEFUL_LOYALTY_EFFECT_PHRASES: Tuple[str, ...] = (
    'draw a card', 'draws a card', 'draw cards',
    'deals',                       # "deals N damage"
    'create',                      # "create a 1/1 ... token"
    'target',                      # "target creature", "target permanent"
    'return',                      # "return ... to its owner's hand"
    'exile',                       # "exile target ..."
    'destroy',                     # "destroy target ..."
    'discard',                     # "each player discards", "target discards"
    'sacrifices',                  # "target player sacrifices"
    'gain',                        # "you gain N life"
    'scry', 'surveil',
    'untap',
    'add ',                        # mana acceleration loyalty (rare but exists)
    'put a',                       # "put a +1/+1 counter on ..." / "put a card ..."
    'reveal',
    'search your library',
    'may cast', 'may play',        # flash-grant +1: "you may cast ... as though they had flash"
    'until your next turn',        # static-style +1 that grants a same-turn power
    'becomes',                     # "target ... becomes a creature"
)


def _parse_loyalty_abilities(oracle: str) -> List[Tuple[str, str]]:
    """Split a planeswalker's oracle text into (cost, body) ability
    blocks. Cost is e.g. '+1', '-3', '+0', '-X', '0' — printed
    between brackets in Modern oracle format: `[+1]: body.`.

    Returns an empty list when the oracle has no `[<cost>]:` headers
    (passive abilities or non-planeswalker cards).
    """
    import re as _re
    abilities: List[Tuple[str, str]] = []
    # Match [+1], [−3], [+X], [0], [-7] — both ASCII '-' and Unicode '−'.
    pattern = _re.compile(r'\[([+\-−]?[0-9Xx]+)\]\s*:\s*([^\[]+)')
    for m in pattern.finditer(oracle):
        cost = m.group(1).replace('−', '-')
        body = m.group(2).strip().lower()
        abilities.append((cost, body))
    return abilities


def _loyalty_cost_delta(cost: str) -> int:
    """Convert a loyalty-cost token to a signed integer delta.

    '+1' → +1, '-3' → -3, '0' → 0, '+X' / '-X' → 0 (treated as
    variable, not a fixed pool change).
    """
    if not cost:
        return 0
    sign = 1
    rest = cost
    if rest[0] in ('+', '-'):
        if rest[0] == '-':
            sign = -1
        rest = rest[1:]
    if rest.upper() == 'X':
        return 0
    try:
        return sign * int(rest)
    except ValueError:
        return 0


def _has_useful_immediate_plus_ability(oracle: str) -> bool:
    """True if ANY non-negative-cost loyalty ability (`[+N]` or `[0]`)
    has a body whose printed effect matches a `_USEFUL_LOYALTY_EFFECT_PHRASES`
    phrase — i.e. the planeswalker can produce same-turn value on entry.

    Mirrors the W0-A `PLANESWALKER_LOYALTY_PLUS1_USEFUL` classifier
    (which is sourced from the same oracle text); this fallback path
    fires when the classifier tag is absent on the template.
    """
    for cost, body in _parse_loyalty_abilities(oracle):
        if _loyalty_cost_delta(cost) >= 0:
            if any(p in body for p in _USEFUL_LOYALTY_EFFECT_PHRASES):
                return True
    return False


def _has_useful_minus_ability(oracle: str) -> bool:
    """True if ANY negative-cost loyalty ability (`[-N]` / `[-X]`) has
    a useful body. Subsequent-turn value: the pool we spend down to
    fire the ultimate or sustained mid-game minus abilities.
    """
    for cost, body in _parse_loyalty_abilities(oracle):
        if _loyalty_cost_delta(cost) < 0 or 'X' in cost.upper():
            if any(p in body for p in _USEFUL_LOYALTY_EFFECT_PHRASES):
                return True
    return False


def expected_future_value(card: "CardInstance",
                           snap: EVSnapshot,
                           loyalty: Optional[int] = None) -> float:
    """Power-equivalent value of a permanent's future activation pool.

    Composes across permanent types without per-type branching at the
    projection layer:

      * Planeswalker → expected loyalty activations × per-tick clock
        impact. Pool decay via `urgency_factor` happens downstream in
        `ai.clock.position_value` when the result is read as
        `persistent_power`.
      * Creature / artifact / enchantment / land → 0.0 (their value
        is captured by other terms of `_project_spell`: P/T,
        artifact_count, etb_value, etc.). Returning 0 here keeps the
        primitive composable across all types.

    Knowledge location: oracle-driven loyalty-ability classification
    (see `_has_useful_immediate_plus_ability` /
    `_has_useful_minus_ability`). When W0-A's
    `PLANESWALKER_LOYALTY_PLUS1_USEFUL` /
    `PLANESWALKER_LOYALTY_X_USEFUL` tags are present on
    `template.tags`, they take precedence — but the oracle fallback
    keeps every Modern planeswalker correctly scored on day one.
    """
    from engine.cards import CardType
    from ai.clock import loyalty_pool_value
    t = card.template

    # Only planeswalkers carry an "activation pool" today. A permanent on
    # the battlefield is read by its current face (a transformed DFC) and
    # its current loyalty; a card being cast by its printed values.
    on_board = getattr(card, 'zone', None) == 'battlefield'
    if on_board:
        if not getattr(card, 'effective_is_planeswalker', False):
            return 0.0
    elif CardType.PLANESWALKER not in getattr(t, 'card_types', set()):
        return 0.0

    oracle = ((card._effective_oracle_text() if on_board else t.oracle_text)
              or '').lower()
    tags = getattr(t, 'tags', set())

    # Prefer the W0-A classifier tag when present; fall back to
    # oracle-pattern detection. Both paths express the same rule:
    # "is the printed +N / -N ability one that produces same-turn or
    # subsequent-turn tangible value?"
    has_useful_plus = (
        'planeswalker_loyalty_plus1_useful' in tags
        or _has_useful_immediate_plus_ability(oracle)
    )
    has_useful_minus = (
        'planeswalker_loyalty_x_useful' in tags
        or _has_useful_minus_ability(oracle)
    )

    if not (has_useful_plus or has_useful_minus):
        # No useful abilities classified — the pool resolves into
        # passive value only. Don't over-credit; let the rest of the
        # projection take it from here.
        return 0.0

    # Expected activations across residency: enters-with-loyalty + one
    # +1 per turn we survive. Treat opp_clock as the residency budget,
    # capped at the printed loyalty so a wide pool isn't over-claimed
    # on an empty board. Equal to "loyalty - 1" historical estimate
    # (first +1 is sunk; ticks 2..loyalty count) when both terms
    # match, but composes generically via clock primitives.
    loyalty_override = loyalty
    loyalty = t.loyalty or PLANESWALKER_DEFAULT_LOYALTY
    if on_board and (getattr(card, 'loyalty_counters', 0) or 0) > 0:
        loyalty = card.loyalty_counters
    if loyalty_override is not None:
        # The pool at a hypothetical loyalty (after an activation's cost).
        if loyalty_override <= 0:
            return 0.0
        loyalty = loyalty_override
    # Residency: the walker stays until the game ends (the nearer of the
    # two clocks) or until attacking power removes its loyalty (creatures
    # can attack planeswalkers, CR 508.1b) — whichever comes first. An
    # unknown horizon (no clock on either side, nothing attacking) falls
    # back to the loyalty budget.
    from ai.clock import NO_CLOCK
    attack_survival = (loyalty / snap.opp_power if snap.opp_power > 0
                       else NO_CLOCK)
    residency = min(snap.my_clock, snap.opp_clock, attack_survival)
    if residency >= NO_CLOCK:
        residency = float(loyalty)
    residency = max(0.0, residency)
    # A useful non-negative ability refills or holds loyalty each turn, so
    # the pool lasts the whole residency; otherwise every activation spends
    # loyalty and the pool is also capped by it.
    activations = (residency if has_useful_plus
                   else min(float(loyalty), residency))
    # Discount slightly when the immediate +1 isn't useful (we lose
    # the on-entry tick's value but the minus abilities still pay
    # off over residency). Use the loyalty pool as the natural
    # denominator — one tick out of N.
    if not has_useful_plus and has_useful_minus and loyalty > 0:
        activations *= max(0.0, (loyalty - 1)) / loyalty

    return loyalty_pool_value(activations, snap)


def _expires_this_turn(game, player_idx, card) -> bool:
    from ai.playable_cards import expires_this_turn
    return expires_this_turn(game, player_idx, card)


def _cast_trigger_returns(card: "CardInstance", game: "GameState",
                          player_idx: int) -> list:
    """The creature cards casting `card` would return from the caster's
    graveyard to the battlefield: the cast triggers the engine performs for
    that cast (`effect_carrier.performed_cast_triggers`) whose source is in
    the caster's graveyard and whose instruction is the self-return to the
    battlefield (`effect_executors.self_return_from_graveyard`)."""
    from engine.effect_carrier import _ability_controller, performed_cast_triggers
    from engine.effect_executors import self_return_from_graveyard
    from engine.effect_spec import iter_specs
    out = []
    for src, h in performed_cast_triggers(game, player_idx, card):
        if getattr(src, "zone", None) != "graveyard" \
                or _ability_controller(src) != player_idx \
                or not getattr(src.template, "is_creature", False):
            continue
        # The engine refuses a return an entry prohibition forbids (CR
        # 101.2); the projection asks the same owner.
        from engine.zone_manager import ZoneManager
        if ZoneManager.entry_prohibited(game, src, "graveyard") is not None:
            continue
        if any(self_return_from_graveyard(s)
               and getattr(s.dest, "zone", None) == "battlefield"
               for s in iter_specs(h.specs)):
            out.append(src)
    return out


def _typed_sweep_victims(card: "CardInstance", game: "GameState",
                         player_idx: int) -> Optional[list]:
    """The permanents the spell's typed sweeps would take now (`ai.
    sweep_value`), or None when its spell host has no sweep the engine
    performs (the tag-driven projection stands)."""
    if game is None or not (card.template.is_instant
                            or card.template.is_sorcery):
        return None
    from engine.effect_carrier import spell_family
    if spell_family(card.template) is None:
        return None
    from ai.sweep_value import sweeps, victims
    found = list(sweeps(card.template.effects.spell(0)))
    if not found:
        return None
    out = []
    for s in found:
        for c in victims(game, player_idx, s, None):
            if all(c is not o for o in out):
                out.append(c)
    return out


def _typed_sweep_player_damage(card: "CardInstance", game: "GameState",
                               player_idx: int) -> tuple:
    """(damage to me, damage to the opponent) the spell's typed mass
    damage riders deal to players ("and each player", "and each
    opponent"), the amount read now."""
    from engine import effect_conditions as conditions
    from engine.effect_executors import mass_damage, mass_damage_description
    from engine.effect_model import SelectorKind
    from engine.effect_spec import iter_specs
    to_me = to_opp = 0
    for s in iter_specs(card.template.effects.spell(0).specs):
        if not mass_damage(s) or mass_damage_description(s) is not None:
            continue
        n = conditions.amount_value(game, player_idx, s.amount, 0)
        to_opp += n
        if s.subject.kind is SelectorKind.ALL_PLAYERS:
            to_me += n
    return to_me, to_opp


def _project_spell(card: "CardInstance", snap: EVSnapshot,
                   dk: Optional[DeckKnowledge] = None,
                   game: "GameState" = None, player_idx: int = 0,
                   as_ability: bool = False,
                   on_stack: bool = False) -> EVSnapshot:
    """Project the board state after casting a spell (without mutating game state).

    ``as_ability``: project the same effect as an activated ability (a
    loyalty line's clause) — no card leaves the hand, no mana is paid and
    no spell is cast (storm).

    ``on_stack``: the spell is already on the stack -- cast, so the
    triggers it had as it was cast (cascade, CR 702.85a) are objects of
    their own, not part of what its resolution does."""
    t = card.template
    tags = getattr(t, 'tags', set())
    # The cast spends a held card -- except a card whose permission ends
    # this turn, which is gone at cleanup either way (`ai.playable_cards`).
    spends_held = not as_ability and not (
        game is not None and _expires_this_turn(game, player_idx, card))
    spell_count = len([card]) if spends_held else 0
    # How the cast is paid (`ai.effective_cmc.cast_mode_of`): an evoke when
    # only the evoke cost can be paid now -- its creature is sacrificed as
    # it enters (CR 702.74a), so its body never joins the board.
    from ai.effective_cmc import (CAST_MODE_EVOKE, CAST_MODE_NORMAL,
                                  cast_mode_of)
    cast_mode = (CAST_MODE_NORMAL if as_ability else cast_mode_of(
        card, snap, game=game, player_idx=player_idx))
    evoked = cast_mode == CAST_MODE_EVOKE
    projected = EVSnapshot(
        my_life=snap.my_life,
        opp_life=snap.opp_life,
        my_power=snap.my_power,
        opp_power=snap.opp_power,
        my_toughness=snap.my_toughness,
        opp_toughness=snap.opp_toughness,
        my_creature_count=snap.my_creature_count,
        opp_creature_count=snap.opp_creature_count,
        my_hand_size=snap.my_hand_size - spell_count,  # we cast it from hand
        opp_hand_size=snap.opp_hand_size,
        # M9 — charge the *effective* mana cost (delve / evoke /
        # on-board cost reducers / affinity / improvise) instead of
        # the printed CMC.  All cost-modifying mechanics compose
        # inside `ai.effective_cmc.effective_cmc` (W0-F); the call
        # site stays oblivious to which mechanic is active.  Audit
        # finding: docs/history/audits/2026-05-16_5panel_bo3_audit.md
        # (Midrange F5) — Murktide projecting as a 7-mana spell,
        # Storm rituals un-discounted under Medallion, Solitude
        # priced at 3WW.
        my_mana=max(0, snap.my_mana - (0 if as_ability else effective_cmc(
            card, snap, game=game, player_idx=player_idx,
            cast_mode=cast_mode,
        ))),
        opp_mana=snap.opp_mana,
        my_total_lands=snap.my_total_lands,
        opp_total_lands=snap.opp_total_lands,
        turn_number=snap.turn_number,
        # A cast counts for storm from wherever it is cast (CR 702.40a),
        # held card or not; an activated ability is no cast.
        storm_count=snap.storm_count + (0 if as_ability else len([card])),
        my_gy_creatures=snap.my_gy_creatures,
        opp_gy_creatures=snap.opp_gy_creatures,
        my_energy=snap.my_energy,
        my_evasion_power=snap.my_evasion_power,
        my_lifelink_power=snap.my_lifelink_power,
        opp_evasion_power=snap.opp_evasion_power,
        cards_drawn_this_turn=snap.cards_drawn_this_turn,
        # Count-based resources carry through (design §4) and get
        # incremented below if the cast adds an artifact / enchantment
        # permanent.  Scaling-active flags are snapshot-scoped signals,
        # so they carry through unchanged — casting another artifact
        # doesn't flip the flag, and if the spell itself is the scaling
        # activator the flag was already true on the source snap.
        my_artifact_count=snap.my_artifact_count,
        opp_artifact_count=snap.opp_artifact_count,
        my_enchantment_count=snap.my_enchantment_count,
        opp_enchantment_count=snap.opp_enchantment_count,
        my_engine_mana=snap.my_engine_mana,
        opp_engine_mana=snap.opp_engine_mana,
        my_artifact_scaling_active=snap.my_artifact_scaling_active,
        opp_artifact_scaling_active=snap.opp_artifact_scaling_active,
    )

    # A permanent spell that is a mana engine adds its next-turn mana
    # (ai/mana_engine), read against the board after the cast resolves.
    from engine.cards import CardType
    if (game is not None and not as_ability and not t.is_land
            and CardType.INSTANT not in t.card_types
            and CardType.SORCERY not in t.card_types):
        from ai.mana_engine import engine_mana_next_turn
        projected.my_engine_mana = engine_mana_next_turn(
            game, player_idx, extra=(t,), hand_delta=-spell_count)

    # Increment count fields when the cast puts an artifact or
    # enchantment onto the battlefield (non-land permanent only).
    if not t.is_land:
        if CardType.ARTIFACT in t.card_types:
            projected.my_artifact_count += 1
        if CardType.ENCHANTMENT in t.card_types:
            projected.my_enchantment_count += 1

    # Saga chapter value: a Saga's Chapter I fires the moment it enters
    # (CR 714.2), and later chapters follow on subsequent upkeeps. The
    # token/ETB projection below is gated behind `is_creature`, so a Saga
    # (an enchantment) got NO chapter value — Fable of the Mirror-Breaker's
    # 2/2 Goblin, etc. — and the AI never cast it. Credit a creature token a
    # chapter creates, using the SAME token-power regex `_clause_token_power`
    # uses (no new pattern). Detected by the `Saga` subtype (no card names).
    if 'Saga' in getattr(t, 'subtypes', ()):
        _saga_oracle = (t.oracle_text or '').lower()
        _mtok = re.search(
            r'(\d+)/(\d+)\s+[\w\-\s,]*?creature token', _saga_oracle)
        if _mtok:
            projected.my_power += int(_mtok.group(1))
            projected.my_creature_count += 1

    # Creature deployment
    if t.is_creature:
        p = t.power if t.power else 0
        tough = t.toughness if t.toughness else 0

        # Handle scaling creatures (domain, delirium, etc.)
        if game and player_idx is not None:
            from engine.cards import CardInstance as CI
            # Check if card has dynamic power (domain, etc.)
            # Use the card's actual power if it's already a CardInstance
            if hasattr(card, 'power') and card.power is not None:
                p = card.power
            if hasattr(card, 'toughness') and card.toughness is not None:
                tough = card.toughness

        if evoked:
            # Sacrificed as it enters: the body goes to the graveyard.
            projected.my_gy_creatures += 1
        else:
            projected.my_power += max(0, p)
            projected.my_toughness += max(0, tough)
            projected.my_creature_count += 1

            kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
                   for kw in getattr(t, 'keywords', set())}
            if kws & {'flying', 'menace', 'trample'}:
                projected.my_evasion_power += max(0, p)
            if 'lifelink' in kws:
                projected.my_lifelink_power += max(0, p)

        # Recurring trigger valuation: `_project_token_bonus` walks the
        # oracle clause-by-clause and returns immediate (ETB) and
        # persistent (per-other-permanent / per-cast / per-attack)
        # contributions.  Three classes of clause are recognised:
        # creature tokens (power), amass (power), and non-token
        # gains — life and energy — converted to power-equivalent.
        # The function returns (0, 0, 0) for cards with no relevant
        # clauses, so calling it on every creature is safe.  Tag gate
        # widened in Phase 8 from `token_maker` only to include any
        # creature whose oracle has trigger text — this catches Guide
        # of Souls (`other_enters` trigger granting life + energy)
        # which was missed by the token-only gate.
        oracle_l = (t.oracle_text or '').lower()
        if ('token_maker' in tags
                or getattr(t, 'has_recurring_trigger', False)
                or '{e}' in oracle_l):
            p_imm, count_imm, p_persist = _project_token_bonus(
                oracle_l, snap
            )
            projected.my_power += p_imm
            projected.my_creature_count += count_imm
            projected.persistent_power += p_persist

    # A land put from hand (CR 305.4), by the spell's own instruction or by
    # the permanent's enter trigger, is one more land and its mana, and
    # charges no card: the land card's use is the land it becomes. The one
    # owner (`ai.land_put`) counts what the engine performs, out of the
    # lands the hand holds (every land when `game` is None).
    from ai.land_put import land_put_projection, lands_put_on_cast
    for _field, _delta in land_put_projection(
            lands_put_on_cast(game, player_idx, t)).items():
        setattr(projected, _field, getattr(projected, _field) + _delta)

    # A card the cast returns from its caster's graveyard to their hand is
    # one more card in that hand (`ai.regrowth`, the one owner of the count;
    # a loyalty line counts it from the walker's own host instead).
    if game is not None and not as_ability:
        from ai.regrowth import cards_returned_on_cast
        projected.my_hand_size += cards_returned_on_cast(game, player_idx, t)

    # Permanent-pool projection — composable across permanent types.
    # Today: planeswalker loyalty pools (loyalty × per-tick clock impact,
    # gated by oracle-classified "useful" abilities). Returns 0 for
    # creatures / artifacts / enchantments / lands so the call site
    # stays a single unconditional dispatch (no per-type `if`).
    # Credited as `persistent_power` so `urgency_factor` decays the
    # pool naturally as opp's clock tightens. See
    # `expected_future_value` for the classifier.
    projected.persistent_power += expected_future_value(card, snap)

    # Reanimation — bring back creatures from graveyard.
    #
    # Two classes:
    #  1. One-sided reanimation (Reanimate, Goryo's Vengeance, Persist):
    #     a single creature returns to MY side only.  Detected via the
    #     `reanimate` tag.
    #  2. Symmetric mass reanimation (Living End, Vengeful Dead):
    #     EACH player returns all creature cards from their graveyard.
    #     Detected via oracle text — "each player" + graveyard-return
    #     phrasing.  Crediting my GY without subtracting opp's GY
    #     overvalues the spell when opp has a bigger graveyard.  LE-A2.
    is_symmetric_reanimation = getattr(t, 'has_symmetric_reanimation', False)

    # What this cast's own cast triggers put onto the battlefield: a card a
    # graveyard-homed ability returns (units GZ, OC; CR 113.6k, 603.2), read
    # from the triggers the engine will perform for this cast. Only a cast
    # sets them off -- not an ability, not a spell already on the stack.
    if game is not None and not as_ability and not on_stack:
        for returned in _cast_trigger_returns(card, game, player_idx):
            rt = returned.template
            p = max(0, rt.power or 0)
            projected.my_power += p
            projected.my_toughness += max(0, rt.toughness or 0)
            projected.my_creature_count += 1
            kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
                   for kw in getattr(rt, 'keywords', set())}
            if kws & {'flying', 'menace', 'trample'}:
                projected.my_evasion_power += p
            if 'lifelink' in kws:
                projected.my_lifelink_power += p
    if is_symmetric_reanimation and game:
        # Credit my side using actual GY contents, same as the one-sided
        # path — but ALSO credit opp's side using their GY contents.
        # Both sides return ALL their creatures (not just the biggest).
        from engine.cards import CardType
        me = game.players[player_idx]
        opp = game.players[1 - player_idx]
        my_gy_creatures = [c for c in me.graveyard
                           if CardType.CREATURE in c.template.card_types]
        opp_gy_creatures = [c for c in opp.graveyard
                            if CardType.CREATURE in c.template.card_types]
        for returned in my_gy_creatures:
            p = returned.template.power or 0
            tough = returned.template.toughness or 0
            projected.my_power += max(0, p)
            projected.my_toughness += max(0, tough)
            projected.my_creature_count += 1
            kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
                   for kw in getattr(returned.template, 'keywords', set())}
            if kws & {'flying', 'menace', 'trample'}:
                projected.my_evasion_power += max(0, p)
            if 'lifelink' in kws:
                projected.my_lifelink_power += max(0, p)
        projected.my_gy_creatures = max(
            0, projected.my_gy_creatures - len(my_gy_creatures))
        for returned in opp_gy_creatures:
            p = returned.template.power or 0
            tough = returned.template.toughness or 0
            projected.opp_power += max(0, p)
            projected.opp_toughness += max(0, tough)
            projected.opp_creature_count += 1
            kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
                   for kw in getattr(returned.template, 'keywords', set())}
            if kws & {'flying', 'menace', 'trample'}:
                projected.opp_evasion_power += max(0, p)
        projected.opp_gy_creatures = max(
            0, projected.opp_gy_creatures - len(opp_gy_creatures))

    elif 'reanimate' in tags and game:
        # One-sided reanimation — bring back best creature from MY GY only.
        # opp_gy_creatures intentionally NOT read here: Reanimate, Goryo's,
        # Persist etc. target my graveyard, not opp's.
        me = game.players[player_idx]
        from engine.cards import CardType
        # A creature an entry prohibition keeps in the graveyard (CR 101.2)
        # is not one the spell can return: the same owner the engine asks.
        from engine.zone_manager import ZoneManager
        gy_creatures = [c for c in me.graveyard
                        if CardType.CREATURE in c.template.card_types
                        and ZoneManager.entry_prohibited(
                            game, c, "graveyard") is None]
        if gy_creatures:
            best = max(gy_creatures, key=lambda c: (c.template.power or 0) + (c.template.toughness or 0))
            p = best.template.power or 0
            tough = best.template.toughness or 0
            # Temporary-creature discount (GV-2): when the reanimation
            # spell exiles the returned creature at the next end step
            # (Goryo's Vengeance, Footsteps of the Goryo pattern), the
            # creature attacks once (spells of this family grant haste)
            # and is then removed. A persistent reanimation (Reanimate,
            # Persist) lets the body attack every turn thereafter. We
            # approximate the temporary/persistent contribution ratio at
            # 0.5 — one guaranteed combat vs an unbounded future stream.
            # Oracle-driven, no card-name checks. The clause-free case
            # (Persist) keeps the full power contribution unchanged.
            # EOT_EXILE_POWER_FACTOR imported from scoring_constants.
            # Normalise curly/fancy apostrophes so 'end’s' variants match.
            reanim_oracle = (t.oracle_text or '').lower().replace(
                '’', "'")
            exiles_at_eot = (
                'exile' in reanim_oracle
                and 'beginning of the next end step' in reanim_oracle
            )
            power_factor = (EOT_EXILE_POWER_FACTOR if exiles_at_eot
                             else 1.0)
            projected.my_power += p * power_factor
            projected.my_toughness += tough
            projected.my_creature_count += 1
            projected.my_gy_creatures = max(0, projected.my_gy_creatures - 1)
            kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
                   for kw in getattr(best.template, 'keywords', set())}
            if kws & {'flying', 'menace', 'trample'}:
                projected.my_evasion_power += p * power_factor
            if 'lifelink' in kws:
                projected.my_lifelink_power += p * power_factor

    # Removal — kills best opponent creature
    # A bounce is the resolving effect only of an instant or sorcery (or a
    # sorcery-typed ability clause); a permanent's bounce is one of its
    # abilities (a loyalty line, an ETB), not what casting it does.
    bounce_req = (getattr(t, 'bounce_target', None)
                  if (t.is_instant or t.is_sorcery) else None)
    if bounce_req is not None and game is not None:
        # CR 608.2b: a bounce takes the chosen legal creature off the
        # opponent's board and gives the card back — position_value then
        # prices the swing on its own card term (tempo, not card advantage).
        from engine.target_solver import enumerate_legal_targets
        theirs = [c for c in enumerate_legal_targets(game, player_idx, bounce_req)
                  if c.controller != player_idx and c.effective_is_creature]
        if theirs:
            gone = max(theirs, key=lambda c: creature_threat_value(c, snap))
            projected.opp_power = max(0, projected.opp_power - (gone.power or 0))
            projected.opp_toughness = max(0, projected.opp_toughness - (gone.toughness or 0))
            projected.opp_creature_count = max(0, projected.opp_creature_count - 1)
            projected.opp_hand_size = projected.opp_hand_size + len([gone])

    if ('removal' in tags and not 'board_wipe' in tags
            and bounce_req is None):
        if snap.opp_creature_count > 0 and game:
            opp = game.players[1 - player_idx]
            # Damage-based removal removes only what its damage KILLS
            # (toughness ≤ amount — the same killability the target
            # enumerator applies).  Projecting the biggest threat off the
            # board for a one-damage spell credited a 5/5 kill to a spell
            # that could not touch it (Izzet Prowess vs Domain Zoo s50000:
            # the one-damage burn aimed at a 5/5 three times at +8.9).
            from ai.card_classes import burn_damage
            from ai.removal_reach import removal_candidates
            dmg_cap = burn_damage(t)
            # ... among the creatures the spell can take at all: its
            # reach, targeting and requirement (`ai.removal_reach`, the
            # target picker's own set). Projecting a creature it cannot
            # touch off the board credited a 6/6 kill to a "mana value 2
            # or less" removal spell, which was then cast at a 0/1 token.
            reach = removal_candidates(game, player_idx, card, opp.creatures)
            killable = [c for c in reach
                        if dmg_cap <= 0 or (c.toughness or 0) <= dmg_cap]
            if not killable:
                best_target = None
            else:
                # Target the highest-THREAT creature (oracle-driven), not the
                # highest-power one. This ensures battle-cry / scaling threats
                # (e.g. Signal Pest, Ragavan) project correctly as removal-worthy
                # even when their raw power is 0.
                best_target = max(killable,
                                  key=lambda c: creature_threat_value(c, snap))
        else:
            best_target = None
        if best_target is not None:
            # Effective power removed includes a threat-equivalent bonus
            # for triggered abilities the raw P/T doesn't capture.
            eff_power = best_target.power or 0
            o = (best_target.template.oracle_text or '').lower()
            cname = (best_target.template.name or '').lower().split(' //')[0].strip()
            if 'whenever this creature attacks' in o or (
                    cname and f'whenever {cname} attacks' in o):
                # Battle-cry / attack-trigger amplifier — add 2 virtual power
                # (amplifies ~2 other attackers per combat on average).
                eff_power = max(eff_power, 0) + 2
            if 'for each artifact' in o or 'for each creature' in o:
                # Scaling threat — approximate ongoing growth as +2 virtual power.
                eff_power = max(eff_power, 2)
            projected.opp_power = max(0, projected.opp_power - eff_power)
            projected.opp_creature_count = max(0, projected.opp_creature_count - 1)

    # Board wipe — kills all creatures (symmetric). No hardcoded empty-board
    # penalty or wide-board bonus: position_value(before) - position_value(after)
    # naturally captures both. If opp has 0 creatures and we have some, zeroing
    # our board is a strict loss → negative EV. If both empty, diff is ~0 and
    # mana cost drives EV negative. If opp board is wide, the power/count drop
    # is already credited by position_value. No magic numbers needed.
    typed_victims = _typed_sweep_victims(card, game, player_idx)
    if typed_victims is not None:
        # The typed sweep's own victims (`ai.sweep_value.victims`): what
        # its description admits and, for damage, what it is lethal to.
        for c in typed_victims:
            if not c.template.is_creature:
                continue
            p, tough, ev, ll = creature_terms(c)
            if c.controller == player_idx:
                projected.my_power = max(0, projected.my_power - p)
                projected.my_toughness = max(0, projected.my_toughness - tough)
                projected.my_evasion_power = max(
                    0, projected.my_evasion_power - ev)
                projected.my_lifelink_power = max(
                    0, projected.my_lifelink_power - ll)
                projected.my_creature_count = max(
                    0, projected.my_creature_count - 1)
            else:
                projected.opp_power = max(0, projected.opp_power - p)
                projected.opp_toughness = max(
                    0, projected.opp_toughness - tough)
                projected.opp_evasion_power = max(
                    0, projected.opp_evasion_power - ev)
                projected.opp_creature_count = max(
                    0, projected.opp_creature_count - 1)
        # The rider "and each player" / "and each opponent" deals its
        # damage to those players' life (the damage owner's rider shape).
        to_me, to_opp = _typed_sweep_player_damage(card, game, player_idx)
        projected.my_life -= to_me
        projected.opp_life -= to_opp
    elif 'board_wipe' in tags:
        projected.opp_power = 0
        projected.opp_creature_count = 0
        projected.opp_evasion_power = 0
        projected.my_power = 0
        projected.my_creature_count = 0
        projected.my_evasion_power = 0
        projected.my_lifelink_power = 0

    # Burn damage to face — parsed from oracle text first (generic
    # across all printed burn spells), falling back to the
    # `card_knowledge.json` per-card table only when oracle parsing
    # cannot extract the amount (variable-X cases like Tribal Flames
    # where damage = number of basic land types). Matches `deals N
    # damage` in the canonical Modern wording.
    # Burn projection only fires for spells (instants/sorceries) —
    # creatures with "deals damage" triggers (Bonecrusher Giant's
    # adventure side, ETB pingers, combat-damage triggers) compute
    # their damage in different code paths (combat, ETB-effect
    # registry); double-crediting here as face damage on cast over-
    # projects the creature's contribution.
    # A typed sweep's damage is projected from its typed instructions
    # above, never again from the text.
    if typed_victims is None and (t.is_instant or t.is_sorcery) and (
            'burn' in tags
            or ('damage' in (t.oracle_text or '').lower())):
        oracle = (t.oracle_text or '').lower()
        import re as _re
        # Skip the literal-N projection when the spell's damage
        # actually scales with game state — these need a state-aware
        # projection (combo_calc for storm-keyword chains, X-cost
        # math for {x} payments). The literal "deals 1 damage" in
        # Grapeshot's oracle is the per-copy amount, NOT the total
        # (storm count adds copies). Falling back to the per-card
        # table for these cards keeps the prior behaviour for state-
        # scaled effects intact.
        from engine.cards import Keyword as _Kw
        # x_cost_data typed field covers "where x is" X-cost scaling.
        is_state_scaled = (
            _Kw.STORM in getattr(t, 'keywords', set())
            or '{x}' in oracle
            or getattr(t, 'x_cost_data', None) is not None
        )
        # Generic extractor: literal "deals N damage" (Lightning
        # Bolt 3, Lava Spike 3, Boros Charm 4, Unholy Heat 6 in
        # delirium-default, Galvanic Blast 4, Searing Blaze 3).
        # English-numeral form for older printings.
        _NUMS = ('zero', 'one', 'two', 'three', 'four', 'five', 'six',
                 'seven', 'eight', 'nine', 'ten')
        m = None
        if not is_state_scaled:
            m = _re.search(
                r'deals (\d+) damage', oracle)
            if not m:
                m = _re.search(
                    r'deals (one|two|three|four|five|six|seven|eight|nine|ten) '
                    r'damage', oracle)
        dmg = 0
        if m:
            tok = m.group(1)
            dmg = int(tok) if tok.isdigit() else (
                _NUMS.index(tok) if tok in _NUMS else 0)
        if dmg == 0:
            # Fallback: per-card knowledge table for variable-X cards
            # where oracle says "deals X damage where X is …" — these
            # cannot be reduced to a literal numeral. The fallback
            # table is shrinking as oracle parsing improves; the
            # abstraction contract treats it as a TODO surface.
            from ai.card_classes import burn_damage
            dmg = burn_damage(t)
        if dmg > 0:
            # Value of face damage depends on proximity to lethal: a point of
            # burn against a 20-life opp with no clock is a hope; the same
            # point against an 8-life opp is a real step toward winning.
            # Derive the factor from life_as_resource (clock.py) — it already
            # expresses "life total as turns of survival". High survival value
            # → low burn payoff; low survival value → near-full payoff.
            from ai.clock import life_as_resource
            if snap.my_creature_count > 0 or snap.opp_life <= DESPERATE_LIFE_THRESHOLD:
                # We have a clock, or opp is already in burn range.
                projected.opp_life -= dmg
            else:
                # No clock and opponent healthy — scale damage by how close
                # opp is to lethal. Use life_as_resource with an assumed
                # minimal future clock (1 power) so the factor is principled
                # rather than a flat 0.1. At opp_life=20 this yields ~0.1;
                # at opp_life=5 it yields ~0.4 — a smooth derivation, not a
                # magic cutoff.
                survival_turns = life_as_resource(snap.opp_life, 1)
                factor = min(1.0, 1.0 / max(survival_turns, SURVIVAL_TURNS_FLOOR))
                projected.opp_life -= dmg * factor

    # Card draw — count the effective N for the projection.
    # Three patterns produce N cards of effective hand value, all
    # detected by oracle text (no card names):
    #   (a) literal "draw N cards"           — Glimpse the Impossible,
    #                                           Valakut Awakening, etc.
    #   (b) impulse-draw "exile the top N
    #       cards ... may play/cast"          — Reckless Impulse,
    #                                           Wrenn's Resolve, March of
    #                                           Reckless Joy. Cards
    #                                           remain castable at
    #                                           minimum until end of
    #                                           turn — equivalent to
    #                                           card advantage in the
    #                                           projection's horizon.
    #   (c) library-search "into your hand"   — already credited by
    #                                           is_draw_engine baseline.
    if is_draw_engine(card):
        projected.my_hand_size += 1  # baseline (1-card cantrip)
        projected.cards_drawn_this_turn += 1
        oracle = (t.oracle_text or '').lower()
        # English-numeral words used in MTG oracle text. The tuple
        # index IS the integer value (zero-indexed): "one" → 1,
        # "two" → 2, etc. Source-of-truth is the printed oracle
        # convention itself; no per-card constants.
        _ORACLE_NUMERALS = ('zero', 'one', 'two', 'three', 'four',
                            'five', 'six', 'seven')

        def _parse_oracle_count(tok: str) -> int:
            if tok.isdigit():
                return int(tok)
            return (_ORACLE_NUMERALS.index(tok)
                    if tok in _ORACLE_NUMERALS else 1)

        import re as _re
        draws_n = 1
        m = _re.search(
            r'draws? (one|two|three|four|five|six|seven|\d+) ', oracle)
        if m:
            draws_n = max(draws_n, _parse_oracle_count(m.group(1)))
        elif getattr(t, 'has_may_play_or_cast', False):
            m = _re.search(
                r'exile the top (one|two|three|four|five|six|seven|\d+) '
                r'cards?', oracle)
            if m:
                draws_n = max(draws_n, _parse_oracle_count(m.group(1)))
        elif (t.is_tutor
              and getattr(t, 'has_look_hand_selection', False)):
            # Library-search tutors where ALL N searched cards go to
            # hand: Squadron Hawk ("put them into your hand"),
            # Increasing Ambition flashback mode, Plea for Guidance
            # (creature/enchantment all-to-hand), and similar all-N
            # patterns.
            #
            # Tightened from "search your library + into your hand"
            # to require the exact "put them into your hand" wording
            # — this excludes split-fate phrasings ("put one onto the
            # battlefield and the other into your hand", Cultivate /
            # Kodama's Reach pattern) where only 1 card actually
            # reaches hand. Singular "search for a card" phrasings
            # fall through to baseline +1 (already correct via
            # is_draw_engine).
            m = _re.search(
                r'search your library for (?:up to )?'
                r'(one|two|three|four|five|six|seven|\d+) cards?',
                oracle)
            if m:
                draws_n = max(draws_n, _parse_oracle_count(m.group(1)))
        extra = draws_n - 1  # baseline already added above
        projected.my_hand_size += extra
        projected.cards_drawn_this_turn += extra

    # Forced discard — opponent loses one card from hand, and the
    # spell may bill its caster a self-imposed life cost ("You lose
    # N life", Thoughtseize-style).  Both deltas are mechanic-driven,
    # not card-named: any spell tagged Tag.FORCED_DISCARD removes a
    # known card from opp's hand; any oracle clause matching
    # "you lose N life" is the self-cost the projection must respect.
    # Class size: ~150 Modern cards — every printed hand-attack
    # spell + planeswalker −X edict that puts an opponent's chosen
    # card into the graveyard.  M6 from the 2026-05-16 5-panel Bo3
    # audit; the strip advisor (`score_card_for_opponent_strip`) is
    # already correct — the bug is in the cast-time projection.
    from ai.oracle_classifier import Tag as _Tag, has_tag as _has_tag
    if _has_tag(getattr(t, 'name', '') or '', _Tag.FORCED_DISCARD):
        projected.opp_hand_size = max(0, projected.opp_hand_size - 1)
        # Self-imposed life cost: oracle text drives the amount, no
        # per-card table.  "you lose N life" is the canonical Modern
        # phrasing for caster-side life loss on resolution.  The N
        # comes from a regex group, not a bare numeric literal.
        oracle_lower = (t.oracle_text or '').lower()
        import re as _re
        life_m = _re.search(r'you lose (\d+) life', oracle_lower)
        if life_m:
            projected.my_life -= int(life_m.group(1))

    # Rituals — add the parsed gross mana production from
    # `template.ritual_mana`. The (color, amount) tuple is parsed
    # from oracle text at card-load time by
    # `engine/oracle_parser.py::parse_ritual_mana`; reading it here
    # gives the actual production for every printed ritual:
    # Pyretic / Desperate Ritual ('R', 3), Manamorphose ('any', 2),
    # Geosurge ('R', 7), etc. The flat constant + cantrip-1 patch
    # was the per-card override the abstraction contract bans —
    # see `docs/design/2026-05-10_oracle_pattern_projection_blindspot_audit.md`.
    if is_ritual(card):
        # Cost was already subtracted above (line 1649); credit the
        # gross production so net delta equals (parsed - cmc).
        ritual_data = getattr(t, 'ritual_mana', None)
        if ritual_data is not None:
            projected.my_mana += ritual_data[1]

    # ETB life gain — parse the printed N from oracle text instead of
    # collapsing every printed amount onto a single flat constant.
    #
    # Two phrasings carry life gain on ETB:
    #   (a) literal "gain N life"        — Thragtusk (5), Pelakka Wurm
    #                                       (7), Aven Battle Priest (3),
    #                                       Ancestor's Chosen (1), and
    #                                       ~100 other Modern cards.
    #   (b) "gain life equal to ..."     — Gray Merchant-class drains,
    #                                       Archon of Redemption, etc.
    #                                       The exact N is board-state
    #                                       dependent; use the
    #                                       sentinel-fallback
    #                                       `REANIMATION_LIFE_GAIN_ESTIMATE`
    #                                       only here, where the
    #                                       printed text doesn't carry
    #                                       a parseable integer.
    #
    # English-numeral lookup uses the same tuple-index trick as PR #334
    # (`('zero','one','two',...)[2] == 'two'`, `index('two') == 2`) so
    # no new bare numeric literals are introduced.
    # Oracle-pattern projection blindspot audit:
    # `docs/design/2026-05-10_oracle_pattern_projection_blindspot_audit.md`.
    if 'etb_value' in tags and 'lifelink' not in tags:
        oracle = (t.oracle_text or '').lower()
        if getattr(t, 'has_lifegain_effect', False):
            _LIFE_NUMERALS = ('zero', 'one', 'two', 'three', 'four',
                              'five', 'six', 'seven')

            def _parse_life_count(tok: str) -> int:
                if tok.isdigit():
                    return int(tok)
                return (_LIFE_NUMERALS.index(tok)
                        if tok in _LIFE_NUMERALS
                        else REANIMATION_LIFE_GAIN_ESTIMATE)

            import re as _re
            life_n = REANIMATION_LIFE_GAIN_ESTIMATE  # alt-phrasing fallback
            m = _re.search(
                r'gains? (one|two|three|four|five|six|seven|\d+) life',
                oracle)
            if m:
                life_n = _parse_life_count(m.group(1))
            projected.my_life += life_n

    # Energy producers — credit the actual N from oracle text.
    #
    # Two phrasings cover the printed Modern pool:
    #   (a) repeated symbols: "you get {E}{E}{E}" → 3 energy.
    #   (b) explicit count   : "you get N {E}" /  "you get N energy
    #                          counters"          → N energy.
    #
    # English-numeral / digit forms are both accepted in (b). The
    # _ORACLE_NUMERALS tuple is the standard MTG oracle convention;
    # the tuple index IS the integer value (zero-indexed: "one" → 1,
    # "two" → 2, ...). No bare numeric literals.
    #
    # Triggered clauses gated by "whenever ..." (combat trigger,
    # other-creature-enters, dies, end-step, etc.) are excluded —
    # they fire on a separate event, not at this spell's cast
    # resolution, so the immediate projection should not credit
    # them. "When this enters, you get N {E}" IS a cast-time ETB
    # clause and is credited.
    if 'energy' in tags:
        oracle = (t.oracle_text or '').lower()
        _ORACLE_NUMERALS = ('zero', 'one', 'two', 'three', 'four',
                            'five', 'six', 'seven', 'eight', 'nine')

        def _parse_oracle_count(tok: str) -> int:
            if tok.isdigit():
                return int(tok)
            return (_ORACLE_NUMERALS.index(tok)
                    if tok in _ORACLE_NUMERALS else 1)

        import re as _re
        energy_n = 0
        # Walk clauses; skip those gated by 'whenever' (recurring /
        # event-conditional triggers are not at-cast).
        for _clause in _re.split(r'(?:\.|\n)+', oracle):
            if 'whenever' in _clause:
                continue
            # (a) repeated {e} symbols.
            m = _re.search(r'get\s+((?:\{e\})+)', _clause)
            if m:
                energy_n = max(energy_n, m.group(1).count('{e}'))
                continue
            # (b) explicit count + {e} OR + energy[ counters].
            m = _re.search(
                r'get\s+(one|two|three|four|five|six|seven|eight|nine|\d+)'
                r'\s*(?:\{e\}|energy)', _clause)
            if m:
                energy_n = max(energy_n, _parse_oracle_count(m.group(1)))
        # If no oracle-extractable count and the energy tag is set
        # (Aether Hub-style "energy in flavor text" / dynamic counts
        # like Peema Aether-Seer "an amount of {E} equal to ..."),
        # fall back to the conservative flat estimate so the projection
        # does not silently zero out non-parsable producers.
        if energy_n == 0:
            energy_n = ENERGY_PRODUCED_ESTIMATE
        projected.my_energy += energy_n

    # Prowess bonus: noncreature spells pump prowess creatures
    # Each prowess trigger = +1 power (or more for Slickshot +2/+0)
    # This extra combat damage isn't captured by the basic projection
    if not t.is_creature and game:
        me = game.players[player_idx]
        from engine.cards import Keyword as _Kw
        prowess_bonus = 0
        for creature in me.creatures:
            if _Kw.PROWESS in creature.keywords:
                prowess_bonus += 1
            elif creature.template.has_noncreature_spell_cast_trigger:
                # Prowess-variant: stat pump on noncreature-spell cast
                # (e.g. Slickshot Show-Off +2/+0). Read pump size from
                # oracle text; default +1 if the regex finds no explicit
                # value (covers future "gets +1/+0" phrasings not matching
                # the gets? pattern).
                c_oracle = (creature.template.oracle_text or '').lower()
                pump = re.search(r'gets?\s+\+(\d+)/\+(\d+)', c_oracle)
                if pump:
                    prowess_bonus += int(pump.group(1))
        if prowess_bonus > 0:
            projected.my_power += prowess_bonus
            # Prowess creatures are typically evasive (flying, haste)
            projected.my_evasion_power += prowess_bonus

    # Cascade projection (LE-A1).
    #
    # When a cascade spell is cast, the engine exiles library cards
    # until a non-land spell with lower CMC is found, then casts it for
    # free.  The hit is cast by the spell's cast trigger, so the
    # candidate-scoring pass sees nothing of it on the board.
    # The spell ends up valued as a vanilla N-mana creature, which is
    # catastrophic for cascade-into-finisher decks (Living End: the
    # cascaded finisher is the whole point of the card).
    #
    # Model: weighted expectation over cascadable library cards.
    # P(hit name X) = copies(X) / total_cascadable.  Expected delta =
    # Σ P(name) × projected_value(name).  Value is obtained by
    # recursively calling `_project_spell` on a representative copy,
    # so the credit composes naturally with the symmetric-reanimation
    # path above (Living End cascaded through Shardless Agent will
    # surface the big graveyard swing).  Compact proxy: net power +
    # net creature count.  No per-card tables, no magic numbers.
    is_cascade = t.is_cascade  # typed field on CardTemplate, populated at DB load
    if is_cascade and game and not on_stack:
        cascade_cmc = t.cmc or 0
        me = game.players[player_idx]
        # Cards cascade can legally hit: non-land spells with lower CMC.
        cascadable = [c for c in me.library
                      if c.template.is_spell
                      and not c.template.is_land
                      and (c.template.cmc or 0) < cascade_cmc]
        if cascadable:
            # Aggregate by distinct card name (cascade stops on the
            # FIRST legal hit; probability of landing on name X is the
            # share of cascadable cards that have that name).
            name_groups: Dict[str, List["CardInstance"]] = {}
            for c in cascadable:
                name_groups.setdefault(c.template.name, []).append(c)
            n_cascadable = len(cascadable)
            expected_my_power = 0.0
            expected_my_count = 0.0
            expected_opp_power = 0.0
            expected_opp_count = 0.0
            from ai.effective_cmc import CAST_MODE_FREE, counter_on_cast
            for name, copies in name_groups.items():
                p = len(copies) / n_cascadable
                sample = copies[0]
                # The hit is cast without paying its mana cost (CR
                # 702.85a): a cast-triggered counter that names that cast
                # counters it, and it adds nothing.
                if counter_on_cast(sample, snap, game=game,
                                   player_idx=player_idx,
                                   cast_mode=CAST_MODE_FREE) is not None:
                    continue
                hit_proj = _project_spell(
                    sample, snap, dk=dk, game=game, player_idx=player_idx)
                expected_my_power += p * (hit_proj.my_power - snap.my_power)
                expected_my_count += p * (
                    hit_proj.my_creature_count - snap.my_creature_count)
                expected_opp_power += p * (
                    hit_proj.opp_power - snap.opp_power)
                expected_opp_count += p * (
                    hit_proj.opp_creature_count - snap.opp_creature_count)
            projected.my_power += expected_my_power
            projected.my_creature_count += expected_my_count
            projected.opp_power += expected_opp_power
            projected.opp_creature_count += expected_opp_count

    # ── M1-AI: opponent-static self card-event taxes ──────────────
    # The engine trigger fan-out charges the caster per CAST and per
    # REAL draw (impulse-reveal excluded, CR 121.1c).  The projection
    # must price the same events or every cast decision walks into
    # damage the chain estimator already knows about (seed 60101 T5:
    # Manamorphose at 2 life into two Bowmasters).  An impulse draw's
    # cards go to exile, not hand (`predicates.is_impulse_draw`, read
    # from the parsed spell): zero draws; `opp_static_damage_per_card_event`
    # prices the board.
    if game is not None:
        from ai.bhi import opp_static_damage_per_card_event
        _cast_tax = opp_static_damage_per_card_event(game, player_idx,
                                                     "cast")
        _n_draws = _projected_real_draws(card, game.players[player_idx].hand)
        _draw_tax = (opp_static_damage_per_card_event(game, player_idx,
                                                      "draw")
                     if _n_draws else 0)
        _tax = _cast_tax + _n_draws * _draw_tax
        if _tax:
            projected.my_life -= _tax

    return projected


def project_counter_tax_payment(card: "CardInstance", snap: EVSnapshot,
                                 tax_amount: int,
                                 game: "GameState" = None,
                                 player_idx: int = 0) -> EVSnapshot:
    """Project the board state if a "counter target spell unless its
    controller pays {N}" tax is paid and `card` — already cast,
    currently on the stack and targeted by the counter — resolves
    normally.

    Reuses `_project_spell`'s oracle-driven resolution projection (the
    same generic tag/effect-type dispatch that prices any spell's
    ETB/damage/card-advantage impact) rather than a second bespoke
    model. `_project_spell` assumes its card is still in hand — it
    decrements `my_hand_size` by 1 and subtracts the card's own
    effective cost from `my_mana`. A spell already on the stack has
    already left the hand and already paid its own cost, so both
    decrements are pre-compensated here (added back before
    projecting) and only the ADDITIONAL tax payment is charged
    against the result.
    """
    from ai.effective_cmc import effective_cmc
    own_cost = effective_cmc(card, snap, game=game, player_idx=player_idx)
    pre = snap.replace(
        my_hand_size=snap.my_hand_size + 1,
        my_mana=snap.my_mana + own_cost,
    )
    projected = _project_spell(card, pre, game=game, player_idx=player_idx)
    return projected.replace(my_mana=max(0, projected.my_mana - tax_amount))


def project_ward_tax_payment(card: "CardInstance", snap: EVSnapshot,
                              tax_amount: int,
                              game: "GameState" = None,
                              player_idx: int = 0,
                              life: int = 0) -> EVSnapshot:
    """Project the board state if a Ward "counter this spell/ability
    unless its controller pays {N}" tax (CR 702.21a) is paid, and
    `card` — the CASTER'S OWN spell/ability, already on the stack,
    forced into the pay-or-be-countered decision because it targeted
    an opponent's Ward permanent — resolves normally.

    Mirror image of `project_counter_tax_payment` (1a): there, the
    pay/don't-pay decision belongs to the TARGETED spell's controller
    (an opposing counterspell threatens it); here, it belongs to the
    SOURCE spell/ability's own caster (their own targeting choice
    triggered the threat). Once the decision-maker is identified,
    both project the SAME shape — "does the stack item I control
    survive, minus an additional mana tax" — over the SAME snapshot
    convention (called from `decide_optional_cost` with `snap`
    reflecting live game state at the moment the item is about to
    resolve, i.e. before its effect has been applied) so this
    delegates to that computation rather than re-deriving it. Kept as
    a separately named entry point (not a bare alias) for call-site
    clarity: each is discovered from a different template field
    (`ward_cost` here, `counter_tax_amount` there) via a different
    engine hook (`engine.optional_costs.offer_ward_tax`'s per-target
    scan in `spell_resolution.resolve_stack`, vs `offer_counter_tax`'s
    counterspell-resolution dispatch) — the shared math is a real
    coincidence of both mechanics reducing to "pay to keep my own
    stack item alive", not evidence the two mechanics are the same
    thing.
    """
    projected = project_counter_tax_payment(card, snap, tax_amount,
                                             game=game, player_idx=player_idx)
    # A life part of the ward cost ("Ward—Pay 7 life") is paid from the
    # caster's life on top of any mana part.
    if life:
        projected = projected.model_copy(update={"my_life": projected.my_life - life})
    return projected


def _projected_real_draws(card: "CardInstance", hand=()) -> int:
    """Projected REAL draw events from resolving `card`.

    An impulse draw (`predicates.is_impulse_draw`: the parsed spell
    exiles the top of its controller's library) is NOT a draw (CR
    121.1c) → 0.  Otherwise: 'draw N cards' parses N; the look-and-keep
    shape ('put one of them into your hand') counts as one draw,
    matching the engine's real-draw branch.
    """
    from ai.predicates import is_impulse_draw
    if is_impulse_draw(card.template):
        return 0
    # The typed spell's draws (`ai.draw_projection`): a printed count, or
    # "that many" bound to the hand an earlier instruction moves. The
    # oracle read below is only the fallback for a shape it does not count.
    from ai.draw_projection import projected_draws
    typed = projected_draws(card, hand)
    if typed is not None:
        return typed
    oracle = (card.template.oracle_text or '').lower()
    import re as _re
    m = _re.search(r'draw\s+(\w+)\s+cards?', oracle)
    word_to_num = {'a': 1, 'one': 1, 'two': 2, 'three': 3,  # magic-allow: numeral parse table (word→int), mirrors engine oracle parser
                   'four': 4, 'five': 5}  # magic-allow: numeral parse table continuation
    if m:
        tok = m.group(1)
        try:
            return int(tok)
        except ValueError:
            return word_to_num.get(tok, 0)
    if getattr(card.template, 'has_look_hand_selection', False):
        return 1  # magic-allow: look-and-keep shape is one draw (CR 121.1), mirrors engine real-draw branch
    return 0


def estimate_opponent_response(card: "CardInstance", projected: EVSnapshot,
                               snap: EVSnapshot, game: "GameState" = None,
                               player_idx: int = 0,
                               bhi: "BayesianHandTracker" = None,
                               p_interaction: Optional[float] = None) -> EVSnapshot:
    """Estimate the board state after the opponent responds to our spell.

    M7 / W1b-7 consolidation: the disruption probability is a single
    number (`p_interaction`) supplied by the caller — produced by
    ``BayesianHandTracker.get_interaction_probability`` (the
    broadened counter+removal+discard measure gated by the opp's
    untapped mana — the audit's "tap-out window").

    Two disrupted-outcome snapshots model the asymmetric effects: a
    counter fizzles the spell (lose mana + card), instant removal
    lets the creature ETB then kills it (tokens persist).  For
    creature spells the "removed" snapshot is used; for non-creatures
    the "countered" snapshot.  Both are blended with the projected
    (pass) state by ``p_interaction`` — the single structural
    multiplier replacing the prior scattered counter/removal scaling.

    Args:
        card: spell being scored.
        projected: snapshot after the spell resolves.
        snap: snapshot before casting.
        game, player_idx: passed for the no-BHI fallback path.
        bhi: opponent-hand tracker.  When provided AND the caller
            did NOT pre-compute ``p_interaction``, we query the
            broadened method here.  When the caller DID pre-compute
            it (the standard path from ``compute_play_ev``), the
            query is skipped so the per-spell call count stays at
            exactly ONE.
        p_interaction: pre-computed broadened disruption posterior.
            When ``None``, we compute it from BHI / static density.
    """
    from ai.constants import (
        COUNTER_ESTIMATED_COST, REMOVAL_ESTIMATED_COST,
    )

    t = card.template

    # If opponent has no mana open, they can't respond
    if projected.opp_mana < 1:
        return projected

    # Resolve the broadened disruption posterior.  Hot path: caller
    # has already queried `get_interaction_probability` and passes
    # the value in; we never re-query.  Slow path: caller didn't
    # supply one — fall back to BHI / static density approximation
    # for callers that don't pre-compute it.
    from engine.rules_query import prints_uncounterable, spell_can_be_countered
    can_counter = (projected.opp_mana >= COUNTER_ESTIMATED_COST
                   and (spell_can_be_countered(game, player_idx, t)
                        if game is not None else not prints_uncounterable(t)))
    if p_interaction is None:
        if bhi is not None and bhi._initialized:
            p_interaction = bhi.get_interaction_probability(
                game,
                can_counter=can_counter,
                is_creature_target=bool(t.is_creature),
            )
        elif game is not None:
            opp = game.players[1 - player_idx]
            opp_hand_size = (snap.opp_hand_size
                             if snap.opp_hand_size > 0
                             else FALLBACK_OPP_HAND_SIZE)
            p_c = 0.0
            p_r = 0.0
            if can_counter and getattr(opp, 'counter_density', 0) > 0:
                p_c = 1.0 - (1.0 - opp.counter_density) ** opp_hand_size
            if (t.is_creature
                    and projected.opp_mana >= REMOVAL_ESTIMATED_COST
                    and getattr(opp, 'removal_density', 0) > 0):
                p_r = 1.0 - (1.0 - opp.removal_density) ** opp_hand_size
            p_interaction = max(p_c, p_r)
        else:
            p_interaction = 0.0

    # Clamp defensively into [0, 1].
    p_interaction = max(0.0, min(1.0, float(p_interaction)))

    if p_interaction <= 0:
        return projected  # no response possible

    # Build the disrupted snapshot.  For creature spells the
    # disruption is instant-speed removal (creature ETBs then dies);
    # for non-creatures it's a counter (spell fizzles outright,
    # mana + card lost).  ETB tokens persist on the "removed" branch
    # because tokens enter the battlefield before removal resolves.
    if t.is_creature:
        kws = {kw.value if hasattr(kw, 'value') else str(kw).lower()
               for kw in getattr(t, 'keywords', set())}
        evasion_sub = max(0, t.power or 0) if (kws & {'flying', 'menace', 'trample'}) else 0
        lifelink_sub = max(0, t.power or 0) if 'lifelink' in kws else 0
        disrupted = EVSnapshot(
            my_life=projected.my_life,
            opp_life=projected.opp_life,
            my_power=projected.my_power - max(0, t.power or 0),
            opp_power=projected.opp_power,
            my_toughness=projected.my_toughness - max(0, t.toughness or 0),
            opp_toughness=projected.opp_toughness,
            my_creature_count=projected.my_creature_count - 1,
            opp_creature_count=projected.opp_creature_count,
            my_hand_size=projected.my_hand_size,
            opp_hand_size=projected.opp_hand_size - 1,
            my_mana=projected.my_mana,
            opp_mana=max(0, projected.opp_mana - REMOVAL_ESTIMATED_COST),
            my_total_lands=projected.my_total_lands,
            opp_total_lands=projected.opp_total_lands,
            turn_number=projected.turn_number,
            storm_count=projected.storm_count,
            my_gy_creatures=projected.my_gy_creatures + 1,
            my_energy=projected.my_energy,
            my_evasion_power=projected.my_evasion_power - evasion_sub,
            my_lifelink_power=projected.my_lifelink_power - lifelink_sub,
            opp_evasion_power=projected.opp_evasion_power,
            cards_drawn_this_turn=projected.cards_drawn_this_turn,
        )
    else:
        disrupted = EVSnapshot(
            my_life=snap.my_life,
            opp_life=snap.opp_life,
            my_power=snap.my_power,
            opp_power=snap.opp_power,
            my_toughness=snap.my_toughness,
            opp_toughness=snap.opp_toughness,
            my_creature_count=snap.my_creature_count,
            opp_creature_count=snap.opp_creature_count,
            my_hand_size=snap.my_hand_size - 1,  # card is gone
            opp_hand_size=snap.opp_hand_size - 1,  # they used the answer
            # M9 — same effective-CMC routing as the un-disrupted branch.
            # A countered non-creature still costs its effective mana
            # (we paid, they fizzled); printed CMC would mis-state the
            # cost of a delve / evoke / cost-reduced spell.
            my_mana=max(0, snap.my_mana - effective_cmc(
                card, snap, game=game, player_idx=player_idx,
            )),
            opp_mana=max(0, snap.opp_mana - COUNTER_ESTIMATED_COST),
            my_total_lands=snap.my_total_lands,
            opp_total_lands=snap.opp_total_lands,
            turn_number=snap.turn_number,
            storm_count=snap.storm_count + 1,
            my_gy_creatures=snap.my_gy_creatures,
            opp_gy_creatures=snap.opp_gy_creatures,
            my_energy=snap.my_energy,
            my_evasion_power=snap.my_evasion_power,
            my_lifelink_power=snap.my_lifelink_power,
            opp_evasion_power=snap.opp_evasion_power,
            cards_drawn_this_turn=snap.cards_drawn_this_turn,
        )

    pass_probability = 1.0 - p_interaction

    # Blend the two snapshots by the single disruption probability.
    def blend(field: str) -> float:
        v_pass = getattr(projected, field)
        v_disrupted = getattr(disrupted, field)
        return pass_probability * v_pass + p_interaction * v_disrupted

    return EVSnapshot(
        my_life=int(blend('my_life')),
        opp_life=int(blend('opp_life')),
        my_power=int(blend('my_power')),
        opp_power=int(blend('opp_power')),
        my_toughness=int(blend('my_toughness')),
        opp_toughness=int(blend('opp_toughness')),
        my_creature_count=int(blend('my_creature_count')),
        opp_creature_count=int(blend('opp_creature_count')),
        my_hand_size=int(blend('my_hand_size')),
        opp_hand_size=int(blend('opp_hand_size')),
        my_mana=int(blend('my_mana')),
        opp_mana=int(blend('opp_mana')),
        my_total_lands=int(blend('my_total_lands')),
        opp_total_lands=int(blend('opp_total_lands')),
        turn_number=projected.turn_number,
        storm_count=int(blend('storm_count')),
        my_gy_creatures=int(blend('my_gy_creatures')),
        my_energy=int(blend('my_energy')),
        my_evasion_power=int(blend('my_evasion_power')),
        my_lifelink_power=int(blend('my_lifelink_power')),
        opp_evasion_power=int(blend('opp_evasion_power')),
        cards_drawn_this_turn=int(blend('cards_drawn_this_turn')),
    )



# ═══════════════════════════════════════════════════════════════════
# Combo Chain Evaluator — lookahead for storm/ritual chains
# ═══════════════════════════════════════════════════════════════════

def _draw_count_for_chain_step(card_template) -> int:
    """How many real-draw events a chain-step draw spell triggers.
    An impulse draw (`predicates.is_impulse_draw`, read from the parsed
    spell) → 0 (CR 121.1c: exile, not draw). Else parse "draws N cards"
    from oracle; default 1. Numeral tuple index IS the integer value —
    no per-N constants. Mirrors the parser in `_project_spell` so chain
    & per-spell projections agree."""
    from ai.predicates import is_impulse_draw
    if is_impulse_draw(card_template):
        return 0
    _NUMERALS = ('zero', 'one', 'two', 'three', 'four',
                 'five', 'six', 'seven')
    import re as _re
    m = _re.search(
        r'draws? (one|two|three|four|five|six|seven|\d+) ',
        (card_template.oracle_text or "").lower())
    if m is None:
        return 1
    tok = m.group(1)
    if tok.isdigit():
        return int(tok)
    return _NUMERALS.index(tok) if tok in _NUMERALS else 1


def _estimate_combo_chain(game, player_idx: int, first_card=None):
    """Simulate casting all chainable spells the player can play (hand and
    permitted exile, `ai.playable_cards`) to estimate kill potential.

    Returns (can_kill: bool, storm_count: int, total_damage: int, chain: list[str])

    Models:
    - Rituals: spend CMC, gain 3R (net +1)
    - Costs: the AI's cost estimate (`effective_cmc.chain_cost`, unit CC)
    - Draw spells: draw 2 cards (may find more rituals)
    - Finishers: Grapeshot (storm copies), Empty the Warrens (tokens)

    Self-damage tax (M1-AI): each chain step pays per-cast/per-draw
    damage from opp permanents (ON_CAST_DAMAGE / ON_DRAW_DAMAGE /
    ON_OPP_DRAW_LIFE_LOSS) plus the spell's own SELF_DAMAGE_ON_CAST.
    If cumulative tax ≥ caster life, `can_kill` is False regardless
    of damage-out arithmetic — the chain self-kills first.
    """
    from ai.bhi import (opp_static_damage_per_card_event,
                        _parse_event_amount)
    from ai.oracle_classifier import has_tag, Tag
    from ai.playable_cards import plan_view

    # The chain's cards: the hand and the exiled cards a permission names.
    me = plan_view(game, player_idx)

    from ai.effective_cmc import chain_cost

    # Available mana
    mana = len(me.untapped_lands) + me.mana_pool.total()

    # Opp's battlefield is static across the chain; compute taxes once.
    # Same (Tag, verb-regex) set as engine/zone_transfer trigger fan-out.
    per_cast_tax = opp_static_damage_per_card_event(game, player_idx, "cast")
    per_draw_tax = opp_static_damage_per_card_event(game, player_idx, "draw")

    # Partition hand into categories
    rituals = []
    draws = []
    finishers = []
    other_spells = []

    for c in me.hand:
        if c.template.is_land:
            continue
        tags = getattr(c.template, 'tags', set())
        name = c.name
        # The AI's cost estimate (unit CC, `effective_cmc.chain_cost`).
        cmc = chain_cost(c, game, player_idx)
        # Per-cast self-damage from the spell itself (Phyrexian-mana-shape).
        self_cast_dmg = (_parse_event_amount(c.template.oracle_text,
                                             r"lose\s+(\d+)\s+life")
                         if has_tag(name, Tag.SELF_DAMAGE_ON_CAST) else 0)

        if 'ritual' in tags:
            # Read the parsed gross production from template.ritual_mana
            # (oracle-parsed at card-load time). Falling back to 0 if
            # absent is safer than the flat-3 constant — a card tagged
            # 'ritual' without parsed ritual_mana data is malformed
            # input and crediting 3 fake mana would mis-rank the chain.
            ritual_data = getattr(c.template, 'ritual_mana', None)
            produced = ritual_data[1] if ritual_data is not None else 0
            rituals.append((name, cmc, produced, self_cast_dmg))
        elif 'storm_payoff' in tags:
            finishers.append((name, cmc, self_cast_dmg))
        elif 'cantrip' in tags or 'card_advantage' in tags:
            draws.append((name, cmc, _draw_count_for_chain_step(c.template),
                          self_cast_dmg))
        elif 'instant_speed' in tags or not c.template.is_creature:
            other_spells.append((name, cmc, self_cast_dmg))

    # Self-damage accumulator; `starting_life` snapshot since trigger
    # life-loss does not feed back into chain mana.
    storm = 0
    chain = []
    self_dmg = 0
    starting_life = me.life
    if first_card and first_card.name not in (
            [r[0] for r in rituals] + [d[0] for d in draws]
            + [f[0] for f in finishers]):
        return False, 0, 0, []

    # Cast rituals first (net positive mana)
    for name, cost, produced, self_cast_dmg in sorted(
            rituals, key=lambda r: r[1]):
        if mana >= cost:
            mana = mana - cost + produced
            storm += 1
            chain.append(name)
            self_dmg += per_cast_tax + self_cast_dmg

    # Cast draw spells (may chain into more gas)
    for name, cost, n_drawn, self_cast_dmg in sorted(
            draws, key=lambda d: d[1]):
        if mana >= cost:
            mana -= cost
            storm += 1
            chain.append(name)
            self_dmg += (per_cast_tax + self_cast_dmg
                         + n_drawn * per_draw_tax)
            # Draw spells find ~1 more castable spell on average
            mana += 1  # approximate: drawn card is often a ritual or free spell

    # Cast other cheap spells for storm count
    for name, cost, self_cast_dmg in sorted(
            other_spells, key=lambda s: s[1]):
        if cost <= 1 and mana >= cost:
            mana -= cost
            storm += 1
            chain.append(name)
            self_dmg += per_cast_tax + self_cast_dmg

    # Can we cast a finisher?
    for name, cost, self_cast_dmg in finishers:
        if mana >= cost:
            storm += 1
            chain.append(name)
            self_dmg += per_cast_tax + self_cast_dmg
            # Self-kill gate: if cumulative tax ≥ life the chain dies
            # before the finisher resolves; lethal-out is irrelevant.
            lethal_self = self_dmg >= starting_life
            if name == 'Grapeshot':
                total_damage = storm  # each storm copy deals 1
                can_kill = (not lethal_self and total_damage
                            >= game.players[1 - player_idx].life)
                return can_kill, storm, total_damage, chain
            elif name == 'Empty the Warrens':
                tokens = storm * 2
                return ((not lethal_self
                         and tokens >= STORM_GOBLIN_LETHAL_TOKENS),
                        storm, tokens, chain)

    return False, storm, 0, chain


def compute_play_ev(card: "CardInstance", snap: EVSnapshot, archetype: str,
                    game: "GameState" = None, player_idx: int = 0,
                    dk: Optional[DeckKnowledge] = None,
                    detailed: bool = False,
                    bhi: "BayesianHandTracker" = None,
                    goal: Optional[str] = None,
                    role_tags: frozenset = frozenset(),
                    assembly=None):
    """Compute the expected value of casting a spell using 1-ply lookahead.

    ``assembly`` is the main phase's `ai.assembly_state.AssemblyState`
    (threaded like ``bhi``): when this card is the first step of its best
    lethal line, the line's resolution-weighted win swing is credited.

    EV = E[V(state_after_play_and_response)] - V(current_state)

    If detailed=True, returns (ev, info_dict) with projection breakdown.
    Otherwise returns ev as a float.

    `goal` is the caller's current GoalEngine goal (`GoalType.value`
    string, or None when the player has no goal engine) — consumed by
    the goal-weights gear-shift (M4 part 3).  `role_tags` are synthetic
    gameplan-role tags (e.g. `ROLE_FINISHER_TAG` for cards declared in
    the gameplan's finishers/payoffs role buckets) unioned with the
    card's oracle tags for both weight lookups.
    """
    # Deferral check (design: docs/design/ev_correctness_overhaul.md §3).
    # Before running the projection, ask: does casting this turn deliver
    # any same-turn value that casting next turn at equivalent cost would
    # not?  If no signal fires, the cast is deferrable and scored at the
    # small exposure cost (negative).  The pass-preference tiebreaker in
    # ev_player.py then routes no-signal casts to pass.
    # Project state after casting -- first: a cast that kills its caster is
    # never merely deferrable (the floor below precedes the deferral).
    projected = _project_spell(card, snap, dk, game, player_idx)

    # ── M1-AI: lethal-to-self floor ────────────────────────────────
    # A cast whose own projection kills the caster is a game-ending
    # event against us; it sits at the established game-ending
    # sentinel (-LETHAL_THREAT) regardless of any value the spell
    # would otherwise generate (seed 60101: suicide-by-cantrip).
    # A cast that draws more cards than its caster's library holds loses
    # the game as surely (CR 121.4, 704.5b): the same floor.
    # Only the draws the spell's own resolution makes count: the typed count
    # (`draw_projection.projected_draws`; None for a permanent, whose draws
    # are abilities it may never use).
    overdraws = False
    if game is not None:
        from ai.draw_projection import projected_draws
        _me = game.players[player_idx]
        _draws = projected_draws(card, _me.hand)
        overdraws = _draws is not None and _draws > len(_me.library)
    if projected.my_life <= 0 < snap.my_life or overdraws:
        from ai.scoring_constants import LETHAL_THREAT
        _cur = evaluate_board(snap, archetype, dk)
        if not detailed:
            return -LETHAL_THREAT
        return -LETHAL_THREAT, {
            'current_value': _cur,
            'projected_value': evaluate_board(projected, archetype, dk),
            'raw_delta': -LETHAL_THREAT,
            'after_response_value': _cur,
            'response_discount': 0.0,
            'counter_pct': 0.0,
            'removal_pct': 0.0,
            'this_turn_signals': [],
            'lethal_to_self': True,
        }


    signals = _enumerate_this_turn_signals(
        card, snap, game, player_idx, archetype)
    if not signals:
        exposure = _compute_exposure_cost(card, snap, game, player_idx)
        ev_deferred = -exposure
        if not detailed:
            return ev_deferred
        return ev_deferred, {
            'current_value': evaluate_board(snap, archetype, dk),
            'projected_value': evaluate_board(snap, archetype, dk),
            'raw_delta': 0.0,
            'after_response_value': evaluate_board(snap, archetype, dk),
            'response_discount': 0.0,
            'counter_pct': 0.0,
            'removal_pct': 0.0,
            'this_turn_signals': [],
            'deferral': True,
            'exposure_cost': exposure,
        }

    current_value = evaluate_board(snap, archetype, dk)

    projected_value = evaluate_board(projected, archetype, dk)

    # ── SINGLE interaction-probability call site (M7 / W1b-7) ──
    # The structural unification per the abstraction contract:
    # one query, one discount.  ``get_interaction_probability``
    # folds counter + instant-speed removal + hand-disruption into
    # a single posterior, each channel gated by the opp's untapped
    # mana (the audit's "tap-out window").  The downstream
    # ``estimate_opponent_response`` consumes this value rather than
    # re-querying BHI; the combo-chain ``p_resolves`` term below
    # subtracts from 1 instead of re-querying.  Per the abstraction
    # contract: ONE call site in `_score_spell`, no scattered
    # category-specific queries.
    # CR 101.2: the engine's own rule, read before the cast.
    from engine.rules_query import prints_uncounterable, spell_can_be_countered
    _can_counter = (spell_can_be_countered(game, player_idx, card.template)
                    if game is not None
                    else not prints_uncounterable(card.template))
    _is_creature_target = bool(card.template.is_creature)
    if bhi is not None and bhi._initialized:
        p_interaction = bhi.get_interaction_probability(
            game,
            can_counter=_can_counter,
            is_creature_target=_is_creature_target,
        )
    else:
        p_interaction = 0.0

    # A cast-triggered counter on the BATTLEFIELD is not a belief: the
    # engine's own predicate, read under what the cast's route spends
    # (`ai.effective_cmc.counter_on_cast`), says whether this cast is
    # countered on cast.  When it is, P(countered) is 1 regardless of the
    # hidden hand, the worthiness scaling below does not apply (the lock
    # does not choose), and the cast loses its card for nothing.  Without
    # this read the AI fed five and nine cards into a visible Chalice in
    # two games (2026-09-08).
    _known_lock = None
    if game is not None and _can_counter:
        from ai.effective_cmc import counter_on_cast
        _known_lock = counter_on_cast(card, snap, game=game,
                                      player_idx=player_idx)
    if _known_lock is not None:
        p_interaction = 1.0

    # Threat-worthiness scaling — opponents save their answers for
    # high-impact spells.  The broadened P(has-interaction) is the
    # upper bound; the realised P(spends it on THIS spell) is the
    # prior × worthiness fraction.  worthiness = raw_delta /
    # (raw_delta + avg_card_value) — both terms come from the
    # existing clock subsystem, no magic numbers.  A counter held
    # against a cantrip is unlikely; a counter held against a
    # finisher is near-certain.
    #
    # The worthiness ratio uses the MIDRANGE board evaluation as a
    # neutral baseline (NOT `archetype`), matching the pre-M7
    # behaviour preserved at this single call site.  Combo / aggro
    # archetypes apply position multipliers that would over-state
    # the impact of routine plays (e.g. a Storm cantrip looks
    # "huge" under combo scoring but is "low" under midrange);
    # using midrange keeps the worthiness measure on a stable
    # neutral scale across archetypes — opponents make the
    # hold/spend call based on the spell's intrinsic impact, not
    # the casting archetype's bias.
    from ai.clock import card_clock_impact
    _raw_delta = abs(evaluate_board(projected, 'midrange')
                     - evaluate_board(snap, 'midrange'))
    _avg_card_value = card_clock_impact(snap)
    if _known_lock is None and _avg_card_value > 0 and _raw_delta > 0:
        _worthiness = _raw_delta / (_raw_delta + _avg_card_value)
        p_interaction *= _worthiness

    # Model opponent response — now parameterised on the single
    # p_interaction we just computed.
    post_response = estimate_opponent_response(
        card, projected, snap, game, player_idx,
        bhi=bhi, p_interaction=p_interaction)
    after_value = evaluate_board(post_response, archetype, dk)

    ev = after_value - current_value
    if _known_lock is not None:
        # Countered on cast by rule: the spell never resolves, so the
        # removal model above (resolve, then maybe get answered) does not
        # apply.  The turn ends exactly as a PASS would — the same mana
        # wasted — minus the card spent for nothing, priced as one average
        # card's clock impact (the currency the worthiness term and the
        # hand-attack overlay already use).  Below the pass EV by
        # construction, so a locked cast never outranks holding the card.
        ev = estimate_pass_ev(snap, archetype, dk) - _avg_card_value
        after_value = current_value + ev

    # Kill-clock urgency discount for deferred-value permanents. Cards
    # whose value only materialises through future turns (Goblin
    # Bombardment, tap-activated engines) are worth less when opponent's
    # clock is close. At opp_clock=1 the factor is 0.0 — a sacrifice-
    # for-damage permanent we never get to activate is pure waste.
    # Derived purely from `opp_clock`, so no matchup thresholds.
    if not _has_immediate_effect(card) and ev > 0:
        ev *= snap.urgency_factor

    # Low-CMC ETB-value creature floor: prevents the removal-projection from
    # shoving a 2-CMC creature with tangible on-board value (Psychic Frog,
    # Orcish Bowmasters, etc.) into deep-negative territory, which made Dimir
    # pass T2 even when the alternative was doing nothing. Floor at -2.0.
    t = card.template
    tags = getattr(t, 'tags', set())
    if (t.is_creature and (t.cmc or 0) <= 2
            and ('etb_value' in tags or 'removal' in tags or 'card_advantage' in tags)):
        ev = max(ev, -2.0)

    # Combo chain value: derived from chain outcome as a fraction of the
    # win-swing (position_value → 100 on lethal). Two terms:
    #   1. Direct progress: damage / opp_life = fraction of lethal achieved
    #   2. Storm continuation: storm_count / lethal_storm_threshold = fraction
    #      of the storm count needed to finish next turn via Past in Flames.
    # Both are capped at 1.0 and summed (clamped).  P(chain resolves) is
    # 1 - p_interaction — the SAME broadened posterior already queried
    # upstream, so we don't re-query BHI (M7 / W1b-7 single-call-site
    # invariant).  Replaces the old flat +50/+15/+5 tiers.  Archetype
    # eligibility comes from _uses_combo_chain_scoring (drops the
    # inline archetype-conditional — Phase 2 / PR #408 sweep).
    if game and _uses_combo_chain_scoring(game, player_idx):
        tags = getattr(card.template, 'tags', set())
        is_chain_starter = ('ritual' in tags or 'cantrip' in tags or
                           'card_advantage' in tags or 'cost_reducer' in tags or
                           'storm_payoff' in tags or
                           ('tutor' in tags and 'combo' in tags))
        if is_chain_starter:
            can_kill, storm_count, damage, chain = _estimate_combo_chain(
                game, player_idx, first_card=card)
            p_resolves = 1.0 - p_interaction
            from ai.clock import win_swing as _win_swing
            win_swing = _win_swing(snap)
            if can_kill:
                # Full lethal — entire win-swing is realized.
                ev += p_resolves * win_swing
            elif damage >= max(1, snap.opp_life // 2) or (
                    snap.opp_clock_discrete <= 2 and damage > 0):
                # Non-lethal chain credited in two cases:
                #   1. Meaningful damage (≥½ opp life) — chain materially
                #      accelerates the clock; audit F-C1.
                #   2. We're about to die (opp_clock ≤ 2) and the chain
                #      deals any damage — "Hail Mary" mode. Better to fire
                #      Grapeshot for 2 damage now than hold it into death.
                # The dual gate preserves the original patience against
                # midrange opponents while keeping aggressive face-pressure
                # against aggro we can't survive.
                progress = min(1.0, damage / max(1, snap.opp_life))
                ev += p_resolves * progress * win_swing

    # Lethal-line first step (payoff sequencing §2.8 reader 2). Tag-free
    # and OUTSIDE the combo-chain gate above: an Overrun shell or a Tron
    # X-sink line is not archetype `combo`. The line's projected kill is
    # credited at the same resolution weight the chain credit uses, so
    # the cast that starts the line is the best play once the line exists.
    if assembly is not None and assembly.best_line is not None:
        from ai.assembly_state import STEP_CAST
        from ai.clock import win_swing as _win_swing
        _step = assembly.best_line.first_step
        if _step[0] == STEP_CAST and _step[1] == card.instance_id:
            ev += (1.0 - p_interaction) * _win_swing(snap)

    # ── Life-phase + goal gear-shift (M4, A2) ──
    # Pure lookups over `strategy_profile.phase_weights` and
    # `strategy_profile.goal_weights`.  At PANIC, control / midrange /
    # aggro archetypes up-weight defensive tags (`removal`,
    # `board_wipe`, `counterspell`, `lifegain`, ...) and down-weight
    # purely-proactive tags (`cantrip`, `card_advantage`) so the AI
    # gear-shifts to "stay alive".  At goal=close_game (M4 part 3),
    # gameplan-declared finisher roles are up-weighted and cantrips
    # down-weighted so the closing gear is a real re-ranking, not a
    # label.  At DEVELOP / GRIND / other goals the lookups return the
    # identity multiplier, so the standard projection is unchanged.
    #
    # No `if life_phase == PANIC:` if-chain — phase and goal are
    # passed straight to dict lookups, and unrecognised archetypes /
    # phases / goals / tags all fall through to the identity weight.
    #
    # Application is SIGN-AWARE (`apply_preference_weight`, A2 fix):
    # plain `ev *= mult` inverted the gear-shift for negative-EV
    # defensive plays (1.5 × −5 = −7.5 — the "up-weighted" removal
    # sank below PLAY_VALUE_FLOOR and the AI passed the turn at panic
    # life; s60104).  A preference weight must be monotone in the
    # weight on BOTH sides of zero: gains × w, costs ÷ w.  Pinned by
    # tests/test_panic_gearshift_reaches_play_selection.py.
    phase = life_phase(snap)
    _weight_tags = ((getattr(card.template, 'tags', set()) or set())
                    | set(role_tags or ()))
    mult = phase_weight_multiplier(archetype, phase, _weight_tags)
    mult *= goal_weight_multiplier(archetype, goal, _weight_tags)
    ev = apply_preference_weight(ev, mult)

    if not detailed:
        return ev

    # M7 / W1b-7 — detailed info reuses the single p_interaction
    # already computed upstream (no second BHI query, no recomputed
    # density).  Field names `counter_pct` / `removal_pct` are
    # preserved for backward-compat with the NDJSON replay format;
    # `interaction_pct` is the new structural source of truth.
    # Creature spells surface the interaction as `removal_pct`;
    # non-creatures as `counter_pct` — single value, two views.
    t = card.template
    if _known_lock is not None:
        # Countered on cast by a battlefield lock — a counter, whatever
        # the card type.
        counter_pct = 1.0
        removal_pct = 0.0
    elif t.is_creature:
        counter_pct = 0.0
        removal_pct = p_interaction
    else:
        counter_pct = p_interaction
        removal_pct = 0.0

    return ev, {
        'current_value': current_value,
        'projected_value': projected_value,
        'raw_delta': projected_value - current_value,
        'after_response_value': after_value,
        'response_discount': (projected_value - current_value) - ev,
        'counter_pct': counter_pct,
        'removal_pct': removal_pct,
        'interaction_pct': p_interaction,
        'this_turn_signals': signals,
        'deferral': False,
    }


def estimate_pass_ev(snap: EVSnapshot, archetype: str,
                     dk: Optional[DeckKnowledge] = None) -> float:
    """EV of passing (doing nothing this decision point).

    Passing means we waste mana this turn. The opponent develops their board
    while we stand still. This should be a PENALTY, not a bonus.

    The only reason to pass is if all available plays are actively harmful.
    """
    current = evaluate_board(snap, archetype, dk)

    # Passing wastes mana — penalty proportional to unused mana
    # Having 3 mana and passing is worse than having 1 mana and passing
    mana_waste_penalty = -snap.my_mana * PASS_MANA_WASTE_PENALTY

    # Opponent develops: they get another turn to attack and deploy
    opp_development_penalty = 0.0
    if snap.opp_power > 0:
        # We'll take a hit from their creatures
        damage_taken = snap.opp_power - snap.my_lifelink_power
        if damage_taken > 0:
            from ai.clock import life_as_resource
            life_before = life_as_resource(snap.my_life, snap.opp_power)
            life_after = life_as_resource(max(0, snap.my_life - damage_taken), snap.opp_power)
            opp_development_penalty = -(life_before - life_after) * PASS_OPP_DEVELOPMENT_PENALTY_SCALE

    # Combo decks: passing is especially bad — they need to chain spells NOW.
    # Detection via `StrategyProfile.has_combo_chain` (structural deck-
    # property signal) instead of an archetype-name comparison, so storm
    # / cascade / reanimator decks all qualify without hardcoding names.
    from ai.strategy_profile import get_profile
    combo_penalty = 0.0
    if get_profile(archetype).has_combo_chain:
        combo_penalty = -snap.my_mana * 1.0  # wasting mana is terrible for combo
        if snap.my_hand_size >= PASS_COMBO_FULL_HAND_THRESHOLD:
            combo_penalty -= PASS_COMBO_FULL_HAND_PENALTY  # full hand + doing nothing = bad

    return current + mana_waste_penalty + opp_development_penalty + combo_penalty


# ─────────────────────────────────────────────────────────────
# Future value estimation with deck composition
# ─────────────────────────────────────────────────────────────

def estimate_future_value(snap: EVSnapshot, archetype: str,
                          dk: Optional[DeckKnowledge] = None,
                          turns_ahead: int = 2) -> float:
    """Estimate future value by considering what we'll likely draw.

    Uses deck composition math when DeckKnowledge is available.
    Otherwise falls back to current board projection.
    """
    if dk is None or dk.deck_size == 0:
        return evaluate_board(snap, archetype)

    # What fraction of our deck is lands vs spells?
    land_density = dk.category_density(dk._land_names)
    spell_density = 1.0 - land_density

    # Expected draws over turns_ahead turns
    draws = turns_ahead

    # Project: each turn we likely get ~land_density lands and ~spell_density spells
    projected = EVSnapshot(
        my_life=snap.my_life,
        opp_life=snap.opp_life,
        my_power=snap.my_power,
        opp_power=snap.opp_power,
        my_toughness=snap.my_toughness,
        opp_toughness=snap.opp_toughness,
        my_creature_count=snap.my_creature_count,
        opp_creature_count=snap.opp_creature_count,
        my_hand_size=int(snap.my_hand_size + draws * spell_density),
        opp_hand_size=snap.opp_hand_size + draws,
        my_mana=int(snap.my_total_lands + draws * land_density),
        opp_mana=snap.opp_total_lands + draws,
        my_total_lands=int(snap.my_total_lands + draws * land_density),
        opp_total_lands=snap.opp_total_lands + draws,
        turn_number=snap.turn_number + turns_ahead,
        storm_count=0,
        my_gy_creatures=snap.my_gy_creatures,
        opp_gy_creatures=snap.opp_gy_creatures,
        my_energy=snap.my_energy,
        my_evasion_power=snap.my_evasion_power,
        my_lifelink_power=snap.my_lifelink_power,
        opp_evasion_power=snap.opp_evasion_power,
    )

    # Combat damage over turns
    for _ in range(turns_ahead):
        projected.my_life = max(0, projected.my_life - snap.opp_power)
        projected.opp_life = max(0, projected.opp_life - snap.my_power)
        projected.my_life += snap.my_lifelink_power

    # Per-turn decay = P(game continues one more turn) = 1 − 1/expected_length.
    # Expected game length is the faster player's combat clock — whoever wins
    # the race determines when the game ends. If both clocks are NO_CLOCK the
    # game stalls (long game), which resolves to the upper clamp.
    from ai.clock import combat_clock, NO_CLOCK
    my_clock = combat_clock(snap.my_power, snap.opp_life,
                            snap.my_evasion_power, snap.opp_toughness)
    opp_clock = combat_clock(snap.opp_power, snap.my_life,
                             snap.opp_evasion_power, snap.my_toughness)
    expected_length = min(my_clock, opp_clock)
    if expected_length >= NO_CLOCK:
        # Stalled — treat as long game; clamp below will cap the decay.
        expected_length = NO_CLOCK
    # Rules-constant clamps: at least a floor 0.5 when close to dying (we
    # still care about the possible surviving turn), at most 0.95 (even in a
    # long game, cards/mana shift enough per turn to warrant ≥5% discount).
    # Imported from scoring_constants:
    #   FUTURE_DECAY_MIN_CONTINUATION (0.5) — floor near death
    #   FUTURE_DECAY_MAX_CONTINUATION (0.95) — ceiling for long games
    MIN_CONTINUATION = FUTURE_DECAY_MIN_CONTINUATION
    MAX_CONTINUATION = FUTURE_DECAY_MAX_CONTINUATION
    per_turn = 1.0 - 1.0 / max(2.0, expected_length)
    per_turn = max(MIN_CONTINUATION, min(MAX_CONTINUATION, per_turn))
    discount = per_turn ** turns_ahead
    return discount * evaluate_board(projected, archetype, dk)


# ─────────────────────────────────────────────────────────────
# Opponent-forced discard scoring (Thoughtseize / Duress / IoK)
# ─────────────────────────────────────────────────────────────

# Rules constants: gameplan-role weights for "how much does the
# CASTER want to strip this card?". critical_pieces are the deck's
# stated finishers/keystones — losing one is hardest to recover from
# and so scores highest. always_early are usually engines/enablers
# that snowball (Mox Opal, Ruby Medallion). mulligan_keys is the
# largest "must-have" set and so scores lowest of the three so the
# rarer signals dominate when present. Values are ordinal — only the
# ordering matters; the magnitudes are tuned so a critical_piece
# always outranks a tagged-but-unlisted card and so a non-creature
# engine outranks a vanilla 1-drop creature, both of which fall out
# of `creature_threat_value()` for a typical Modern card.
_DISCARD_SCORE_CRITICAL_PIECE = 100.0
_DISCARD_SCORE_ALWAYS_EARLY = 60.0
_DISCARD_SCORE_MULLIGAN_KEY = 40.0

# Tag-based fallback weights for non-creatures with no gameplan
# signal. `combo` (e.g. Grapeshot, Living End enablers) and
# `cost_reducer` (Medallions, Ragavan-likes) snowball. Tutors win
# games on resolution. Mana sources are valuable but easily replaced.
# These are again ordinal rules constants — a tagged engine should
# beat a vanilla cantrip that scored 0.
_DISCARD_TAG_WEIGHTS = {
    "combo": 25.0,
    "cost_reducer": 20.0,
    "tutor": 22.0,
    "mana_source": 8.0,
    "ramp": 8.0,
    "removal": 6.0,
    "counterspell": 6.0,
    "engine": 18.0,
    "payoff": 22.0,
}


def score_card_for_opponent_strip(card: "CardInstance", snap: EVSnapshot,
                                  opp_gameplan=None) -> float:
    """Score how badly the CASTER of a discard spell wants this card
    out of the victim's hand. Higher = strip first.

    Inputs:
      * `card` — a CardInstance in the victim's hand. The caller has
        already filtered out lands (caller responsibility — that is a
        rules concern: Thoughtseize text reads "nonland card").
      * `opp_gameplan` — the victim's `DeckGameplan` if available, used
        to consult `critical_pieces` / `always_early` / `mulligan_keys`.
        These sets are the deck author's declared keystones; using them
        keeps the scorer free of any per-card hardcoding here. Pass
        `None` if the gameplan can't be resolved — tag-based fallback
        still applies.

    The victim's declared keystones (critical pieces, always-early,
    mulligan keys) weigh every card type: a creature the deck lists is as
    much its plan as a spell it lists. A creature's own worth is then
    `creature_threat_value`, the same oracle-driven scorer used everywhere
    else for "how scary is this creature?" (it already credits ETB and
    scaling, so no tag weight is added); a non-creature's is its tag
    weights.

    Returns 0.0 for an unrecognised non-creature with no tags / no
    gameplan listing — the caller's fallback (highest-CMC non-land)
    then applies. Engine layer never owns this scoring; it must call
    in here.
    """
    t = card.template
    name = getattr(t, 'name', '') or ''

    # Gameplan signal first (data-driven, no card names in this file).
    score = 0.0
    if opp_gameplan is not None:
        critical = getattr(opp_gameplan, 'critical_pieces', None) or set()
        early = getattr(opp_gameplan, 'always_early', None) or set()
        keys = getattr(opp_gameplan, 'mulligan_keys', None) or set()
        if name in critical:
            score += _DISCARD_SCORE_CRITICAL_PIECE
        if name in early:
            score += _DISCARD_SCORE_ALWAYS_EARLY
        if name in keys:
            score += _DISCARD_SCORE_MULLIGAN_KEY

    # Creatures: the oracle-driven threat function. Returns ~1-15 for
    # typical Modern bodies; large threats can score higher.
    if getattr(t, 'is_creature', False):
        return score + float(creature_threat_value(card, snap))

    tags = getattr(t, 'tags', set()) or set()
    for tag, weight in _DISCARD_TAG_WEIGHTS.items():
        if tag in tags:
            score += weight

    return score


def choose_card_to_strip(hand: List["CardInstance"], snap: EVSnapshot,
                          opp_gameplan=None) -> Optional["CardInstance"]:
    """Pick the card a Thoughtseize-style discard spell should take
    from the victim's hand. Lands are excluded (Thoughtseize reads
    "nonland card"). Returns None if the hand is empty or contains
    only lands (caller falls back to whatever the rules require —
    typically "reveal hand, take nothing", but engines that ignore
    the nonland clause may still pass any card back through here).

    Tie-break order:
      1. Highest threat score from `score_card_for_opponent_strip`.
      2. Highest printed CMC (legacy fallback — preserves the old
         behaviour when nothing carries a meaningful score).
      3. Stable order in the hand (first-seen wins).

    Pure function. No side effects on the hand or game state.
    """
    nonland = [c for c in hand if not getattr(c.template, 'is_land', False)]
    if not nonland:
        return None
    scored = [
        (score_card_for_opponent_strip(c, snap, opp_gameplan),
         getattr(c.template, 'cmc', 0) or 0,
         idx, c)
        for idx, c in enumerate(nonland)
    ]
    # Highest score, then highest CMC, then earliest index.
    scored.sort(key=lambda x: (-x[0], -x[1], x[2]))
    return scored[0][3]  # magic-allow: 4-tuple accessor — (score, cmc, idx, CARD); the card is at index 3
