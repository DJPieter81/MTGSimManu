"""
Player state — extracted from engine/game_state.py.

Contains:
- class PlayerState (dataclass; per-player zones, life, mana, counters,
  per-turn tracking).
- TOKEN_DEFS (token archetype table consumed by create_token).

Re-exported from engine/game_state.py so existing importers of
`engine.game_state.PlayerState` etc. continue to work unchanged.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Dict, List

from .cards import CardInstance, CardType, Keyword
from .constants import STARTING_LIFE
from .mana import ManaPool


@dataclass
class PlayerState:
    """Complete state for one player."""
    player_idx: int
    life: int = STARTING_LIFE
    mana_pool: ManaPool = field(default_factory=ManaPool)
    lands_played_this_turn: int = 0
    extra_land_drops: int = 0  # from Azusa, Dryad, etc.
    # Zones
    library: List[CardInstance] = field(default_factory=list)
    hand: List[CardInstance] = field(default_factory=list)
    battlefield: List[CardInstance] = field(default_factory=list)
    graveyard: List[CardInstance] = field(default_factory=list)
    exile: List[CardInstance] = field(default_factory=list)
    sideboard: List[CardInstance] = field(default_factory=list)
    # Counters
    energy_counters: int = 0
    poison_counters: int = 0
    # CR 704.5b: attempted to draw from an empty library since state-based
    # actions were last checked (the check performs the loss, CR 104.3c).
    drew_from_empty_library: bool = False
    # Tracking
    spells_cast_this_turn: int = 0
    # What each spell cast this turn was as it was cast (CR 601.2): its card
    # types and subtypes, lowercased, in cast order. A turn-scoped cast cap
    # (CR 101.2) counts the ones its filter names (rules_query).
    spells_cast_this_turn_kinds: List[tuple] = field(default_factory=list)
    creatures_died_this_turn: int = 0
    # CR 702.139 revolt: "a permanent left the battlefield under your control
    # this turn". Broader than creatures_died_this_turn — a fetchland crack,
    # a sacrifice, a bounce, an exile, a blink, or a creature death all
    # satisfy it. Incremented exactly once at the zone funnel
    # (ZoneManager.move_card) whenever a permanent leaves its controller's
    # battlefield to any zone, so no caller counts per card.
    permanents_left_battlefield_this_turn: int = 0
    life_gained_this_turn: int = 0
    life_lost_this_turn: int = 0   # CR 702.131 spectacle condition tracker
    damage_dealt_this_turn: int = 0
    cards_drawn_this_turn: int = 0
    # Cards this player has drawn in their own draw step this turn: the
    # first is the one "except the first one they draw in each of
    # their draw steps" excepts (CR 504.1, 603.2). Counted by the draw
    # owner, GameState.draw_cards.
    cards_drawn_in_draw_step: int = 0
    # Cards this player has discarded or cycled this turn (cycling IS a
    # discard, CR 702.29a).  Incremented once at the zone funnel
    # (ZoneManager.move_card, hand -> graveyard) so every discard route
    # — forced, voluntary, hand-size, cycling — is counted exactly once.
    # Unit for the self-scaling cost reduction "for each card you've
    # cycled or discarded this turn".
    cards_discarded_or_cycled_this_turn: int = 0
    # Diminishing-return budget for `_eval_evoke`: each successful
    # removal-class evoke this turn ramps the cost of the next one.
    # See `ai/board_eval.py::_eval_evoke` for consumption.
    removal_evokes_resolved_this_turn: int = 0
    # Turn-scoped fact: a static effect that grants flashback to
    # ALL instants/sorceries in this player's graveyard until end
    # of turn has already resolved this turn (Past in Flames
    # pattern). Set by the resolution path of any spell whose
    # oracle matches the canonical "each instant and sorcery card
    # in your graveyard gains flashback" pattern; reset in
    # `reset_turn_tracking`. The AI consults this flag to suppress
    # the same-turn signal for redundant copies — the second cast
    # re-grants the same flashback to the same cards (zero
    # incremental value).
    flashback_granted_this_turn: bool = False
    # Storm count is spells_cast_this_turn (both players contribute)
    # Energy tracking
    energy_produced_this_game: int = 0
    energy_spent_this_game: int = 0
    library_searches_this_game: int = 0
    # Cast prohibitions / permissions are Effects in the one registry
    # (engine/effect_model.py, read via engine/rules_query.py); the
    # `silenced_this_turn` / `spell_types_prohibited_this_turn` /
    # `flash_permission_types` attributes below are views over it.
    silenced_next_turn: bool = False  # Orim's Chant + Scepter lock
    # Combat prevention (CR 509.4 / 615) is Effects in the same registry;
    # `cannot_attack_this_turn` / `cannot_be_attacked_this_turn` /
    # `combat_damage_prevented_this_turn` are views over it.
    # "Until your next turn" player effects (CR 611.2b), cleared by
    # reset_turn_tracking at this player's own untap: cost-reduction rules
    # (parse_cost_reduction shape, counted by count_cost_reducers) and the
    # spell types this player may cast as though they had flash.
    deck_name: str = ""
    # Effective CMC overrides from gameplan (e.g. domain cost reduction)
    effective_cmc_overrides: Dict[str, int] = field(default_factory=dict)
    # Deck composition densities (set at game start for lookahead)
    counter_density: float = 0.0    # fraction of deck that is counterspells
    removal_density: float = 0.0    # fraction of deck that is single-target removal
    exile_density: float = 0.0      # fraction that exiles (ignores toughness)
    # Transient combat-aggression windows the AI opens after its own mass
    # board-reset spell resolves (ai/ev_player.py reads `resolved_spells`).
    # Decremented after combat (combat_manager).
    aggression_boost_turns: int = 0
    post_combo_push_turns: int = 0  # sustained PUSH_DAMAGE window after mass reanimate
    # Every instant or sorcery this player controlled that resolved (CR
    # 608.2), in order: a fact, not a choice; the decision layer reads it.
    resolved_spells: List = field(default_factory=list)

    @property
    def is_alive(self) -> bool:
        return self.life > 0

    def take_damage(self, amount: int, source) -> None:
        """Receive `amount` damage from `source` (CR 119.3).

        Implements the `DamageTarget` protocol consumed by
        `engine/damage.py:deal_damage`. Player-side handling is
        the simple case: decrement `life` by exactly the damage
        amount. Lifegain (lifelink), loss-of-life-replacement
        (Platinum Emperion-style effects), and player-loss SBA
        (704.5a) all live elsewhere: the primitive layer that
        called us applies replacements before we are reached, and
        the SBA loop checks `life <= 0` after the priority window.

        `source` is accepted for symmetry with the protocol but
        is unused here — lifelink redirects fire from the
        primitive's hook, not from inside this method. Keeping
        the parameter means future damage-source-aware reactions
        (e.g. damage attribution tracking for stat dashboards)
        can read it without changing the call signature.
        """
        self.life -= amount
        self.life_lost_this_turn += amount  # CR 702.131: spectacle condition

    @property
    def creatures(self) -> List[CardInstance]:
        # Animated lands ("this land becomes an N/M creature until end
        # of turn") belong to the combat class while the animation
        # lasts — Track H. `effective_is_creature` resolves front vs
        # back face for transformed DFCs — the single owner of "what
        # type is this permanent right now" (engine/cards.py), fixing
        # the prior hardcoded "transformed ⇒ became a planeswalker"
        # assumption that excluded creature-backed transforms (e.g.
        # Reflection of Kiki-Jiki) from combat entirely.
        return [c for c in self.battlefield
                if c.effective_is_creature or getattr(c, 'is_animated', False)]

    @property
    def lands(self) -> List[CardInstance]:
        return [c for c in self.battlefield if c.template.is_land]

    @property
    def planeswalkers(self) -> List[CardInstance]:
        return [c for c in self.battlefield if c.effective_is_planeswalker]

    @property
    def untapped_lands(self) -> List[CardInstance]:
        return [c for c in self.lands if not c.tapped]

    @property
    def untapped_mana_sources(self) -> List[CardInstance]:
        """Untapped permanents that can tap for mana (CR 605): lands plus
        non-land mana sources — mana rocks (Talisman, Mind Stone) and mana
        creatures (Birds, Llanowar, Devoted Druid). Creature mana abilities
        carry the tap symbol, so summoning sickness gates them (CR 302.6).
        Used by the cast-feasibility solver and mana-capacity estimate so
        rocks/dorks count exactly like lands."""
        from .cards import CardType
        out = [c for c in self.lands if not c.tapped]
        game = None
        for c in self.battlefield:
            if c.tapped or c.template.is_land:
                continue
            if not (c.template.mana_units or c.template.produces_mana):
                # A mana ability the payment evaluates when it taps (a
                # metalcraft gate, CR 702.98) prints no static fields: ask
                # the payment owner, so this list and the payment agree.
                game = game or next(
                    (getattr(b, '_game_state', None) for b in self.battlefield
                     if getattr(b, '_game_state', None) is not None), None)
                if game is None:
                    continue
                from .mana_payment import ManaPayment
                if not ManaPayment.effective_produces_mana(
                        game, self.player_idx, c):
                    continue
            if (CardType.CREATURE in c.template.card_types
                    and c.has_summoning_sickness):
                continue
            out.append(c)
        return out

    @property
    def available_mana_estimate(self) -> int:
        """Available mana from every untapped source the engine can spend.

        This is the AI-facing number: it feeds `EVSnapshot.my_mana` (and thus
        the clock / combo / mana-waste layer) and `GoalEngine`'s resource gate.
        It previously counted `len(untapped_lands)` — LANDS ONLY, one mana
        each — while the CASTING path checked `untapped_mana_capacity()`, the
        real per-source unit sum. A board with mana rocks, a land tapping for
        two, or an Aura-enchanted land therefore reported less mana to the AI
        than the engine would actually let it spend, so a deck's own goal gate
        refused to advance to "deploy the payoff" for several turns after the
        payoff was genuinely castable.

        Delegating to the same capacity the payment path uses makes the two
        agree by construction. The Tron-style conditional bonus stays a
        separate additive term, exactly as before.
        """
        return self.untapped_mana_capacity() + self._conditional_mana_bonus()

    def _conditional_mana_bonus(self) -> int:
        """Calculate bonus mana from lands with conditional mana production.
        Uses the conditional_mana field parsed from oracle text on each land template.
        For example, Urza's Tron lands produce bonus mana when all required
        companion lands are on the battlefield.
        Returns total bonus mana from untapped conditional-mana lands."""
        # Build a set of all land names on battlefield (for condition checking)
        all_land_names = {c.name for c in self.lands}
        # Also build a set of all land subtypes for subtype-based conditions
        all_land_subtypes = set()
        for c in self.lands:
            all_land_subtypes.update(c.template.subtypes)

        bonus = 0
        for land in self.untapped_lands:
            cm = land.template.conditional_mana
            if cm is None:
                continue
            # Check if the condition is met
            requires = cm.get("requires", set())
            if not requires:
                continue
            # Check: each required name must match a land name OR a land subtype combo
            condition_met = True
            for req in requires:
                # Match against land names (e.g., "Urza's Tower")
                # Also match against subtype combos (e.g., subtypes ["Urza's", "Tower"])
                found = req in all_land_names
                if not found:
                    # Try matching as subtype pattern ("Urza's Power-Plant" -> subtypes)
                    req_parts = req.split()
                    if all(p in all_land_subtypes for p in req_parts):
                        found = True
                if not found:
                    condition_met = False
                    break
            if condition_met:
                bonus += cm.get("bonus", 0)
        return bonus

    # Backward-compatible alias
    def _tron_mana_bonus(self) -> int:
        return self._conditional_mana_bonus()

    def _compute_conditional_bonus_per_land(self) -> dict:
        """Compute per-land conditional mana bonus.
        Returns a dict mapping land object id -> bonus mana amount.
        Uses the conditional_mana field parsed from oracle text."""
        all_land_names = {c.name for c in self.lands}
        all_land_subtypes = set()
        for c in self.lands:
            all_land_subtypes.update(c.template.subtypes)

        result = {}
        for land in self.lands:
            cm = land.template.conditional_mana
            if cm is None:
                continue
            requires = cm.get("requires", set())
            if not requires:
                continue
            condition_met = True
            for req in requires:
                found = req in all_land_names
                if not found:
                    req_parts = req.split()
                    if all(p in all_land_subtypes for p in req_parts):
                        found = True
                if not found:
                    condition_met = False
                    break
            if condition_met:
                result[id(land)] = cm.get("bonus", 0)
        return result

    def untapped_mana_capacity(self, sacrifice: bool = True) -> int:
        """Units of mana the player's untapped lands can produce (E1).

        Replaces `len(untapped_lands)` in total-mana estimates: a
        multi-unit land ('Add {G}{U}') counts for each unit it
        produces, a colorless utility land with no plain tap ability
        still counts 0.  The Tron-style conditional bonus stays a
        separate additive term (`_conditional_mana_bonus`) at the
        call sites that already carry it.

        With `sacrifice`, the units of every source the payment path may
        sacrifice for mana right now count too (a Treasure, an Eldrazi
        Spawn: `ManaPayment.sacrifice_mana_sources`, CR 605.3a), so an
        estimate and the payment agree; the payment path's own
        repeatable-sources-first shortfalls pass False.
        """
        # Route through `ManaPayment.land_mana_units` — the single per-source
        # unit resolver the PAYMENT path uses — rather than reading
        # `template.mana_count` directly. Reading the template misses every
        # dynamic contribution (notably Aura-granted units, CR 303.4), which
        # made this estimate disagree with what the engine could actually pay.
        sources = self.untapped_mana_sources
        # PlayerState holds no game back-reference, but every CardInstance
        # does — derive it from the battlefield (a tapped-out board with an
        # unbounded engine still has a game to ask).
        game = next((getattr(s, '_game_state', None) for s in self.battlefield
                     if getattr(s, '_game_state', None) is not None), None)
        if game is not None:
            from .mana_payment import ManaPayment
            from .activation import ActivationManager
            from .constants import LOOP_SHORTCUT_MANA
            idx = self.battlefield[0].controller
            total = sum(len(ManaPayment.land_mana_units(game, idx, src))
                        for src in sources)
            # An unbounded mana engine (free self-untapping mana source) is
            # credited the finite CR 726.4 shortcut allowance the payment
            # path will actually execute, so estimate and payment agree.
            total += LOOP_SHORTCUT_MANA * len(
                ActivationManager.unbounded_mana_engines(game, idx))
            if sacrifice:
                total += sum(len(units) for _perm, units in
                             ManaPayment.sacrifice_mana_sources(game, idx))
            return total
        return sum(src.template.mana_count for src in sources)

    def available_mana_colors(self) -> Dict[str, int]:
        """Get available mana by color from untapped lands."""
        colors: Dict[str, int] = {"W": 0, "U": 0, "B": 0, "R": 0, "G": 0, "C": 0}
        from .constants import BASIC_LAND_TYPE_COLORS
        for land in self.untapped_lands:
            # A land under either layer-4 family (a SET type, or ADDed
            # types) produces its CURRENT basic types' colours — the same
            # rule the payment path reads (CR 305.6 / 305.7).
            if (getattr(land, 'cem_land_type_set', None)
                    or getattr(land, 'cem_land_types_added', None)):
                produced = sorted({BASIC_LAND_TYPE_COLORS[t.lower()]
                                   for t in land.current_basic_land_types})
            else:
                produced = land.template.produces_mana
            for color in produced:
                colors[color] += 1
        return colors

    def add_energy(self, amount: int):
        """Add energy counters."""
        self.energy_counters += amount
        self.energy_produced_this_game += amount

    def spend_energy(self, amount: int) -> bool:
        """Spend energy counters. Returns True if successful."""
        if self.energy_counters >= amount:
            self.energy_counters -= amount
            self.energy_spent_this_game += amount
            return True
        return False

    def add_poison(self, amount: int):
        """Add poison counters (CR 122.1f; ten or more lose, CR 704.5c)."""
        self.poison_counters += amount

    # ── Views over the effect registry (fixtures and legacy readers) ──

    def _registry(self):
        game = getattr(self, "_game", None)
        return game.continuous_effects if game is not None else None

    def _cast_effects(self, action):
        game = getattr(self, "_game", None)
        if game is None:
            return []
        from .effect_conditions import rule_condition_holds
        from .effect_model import ModKind
        kind = ModKind.PROHIBIT if action == "cast" else ModKind.PERMIT
        # The effects covering this player now: a printed condition ("during
        # your turn") holds, as the read path evaluates it (CR 611.3a).
        return [e for e in game.continuous_effects.rule_effects(game)
                if e.modification.kind is kind and e.modification.action == action
                and e.selector.covers_player(self.player_idx)
                and rule_condition_holds(game, e.controller, e.condition)]

    @property
    def silenced_this_turn(self) -> bool:
        return any(e.modification.get("filter") == "all"
                   for e in self._cast_effects("cast"))

    @silenced_this_turn.setter
    def silenced_this_turn(self, value: bool) -> None:
        reg = self._registry()
        if reg is None:
            return
        from .effect_model import THIS_TURN, DurationKind, ModKind, prohibit_cast
        if value:
            reg.register_effect(prohibit_cast(self.player_idx, "all", THIS_TURN))
        else:
            reg.drop_rule_effects(
                lambda e: e.modification.kind is ModKind.PROHIBIT
                and e.modification.action == "cast"
                and e.duration.kind is DurationKind.THIS_TURN
                and e.selector.covers_player(self.player_idx))

    @property
    def spell_types_prohibited_this_turn(self) -> frozenset:
        return frozenset(e.modification.get("filter") for e in self._cast_effects("cast")
                         if e.modification.get("filter") != "all")

    @property
    def temp_cost_rules(self) -> list:
        """Resolved (not static) cost-reduction rules covering this player."""
        game = getattr(self, "_game", None)
        if game is None:
            return []
        from .effect_model import ModKind, OriginKind
        return [dict(e.modification.data)
                for e in game.continuous_effects._rule_effects
                if e.modification.kind is ModKind.COST_DELTA
                and e.origin is OriginKind.RESOLVED
                and e.selector.covers_player(self.player_idx)]

    @property
    def flash_permission_types(self) -> frozenset:
        return frozenset(t for e in self._cast_effects("cast_as_flash")
                         for t in (e.modification.get("types") or ()))

    def _rule_view(self, kind, action) -> list:
        game = getattr(self, "_game", None)
        if game is None:
            return []
        return [e for e in game.continuous_effects.rule_effects(game)
                if e.modification.kind is kind and e.modification.action == action
                and e.selector.covers_player(self.player_idx)]

    def _set_rule_view(self, value, kind, action, make) -> None:
        reg = self._registry()
        if reg is None:
            return
        from .effect_model import THIS_TURN, DurationKind
        if value:
            reg.register_effect(make(THIS_TURN))
        else:
            reg.drop_rule_effects(
                lambda e: e.modification.kind is kind and e.modification.action == action
                and e.duration.kind is DurationKind.THIS_TURN
                and e.selector.covers_player(self.player_idx))

    @property
    def cannot_attack_this_turn(self) -> bool:
        from .effect_model import ModKind
        return bool(self._rule_view(ModKind.PROHIBIT, "attack"))

    @cannot_attack_this_turn.setter
    def cannot_attack_this_turn(self, value: bool) -> None:
        from .effect_model import ModKind, prohibit_attack
        self._set_rule_view(value, ModKind.PROHIBIT, "attack",
                            lambda d: prohibit_attack(self.player_idx, d))

    @property
    def cannot_be_attacked_this_turn(self) -> bool:
        from .effect_model import ModKind
        return bool(self._rule_view(ModKind.PROHIBIT, "be_attacked"))

    @cannot_be_attacked_this_turn.setter
    def cannot_be_attacked_this_turn(self, value: bool) -> None:
        from .effect_model import ModKind, prohibit_be_attacked
        self._set_rule_view(value, ModKind.PROHIBIT, "be_attacked",
                            lambda d: prohibit_be_attacked(self.player_idx, d))

    @property
    def combat_damage_prevented_this_turn(self) -> bool:
        from .effect_model import ModKind
        return bool(self._rule_view(ModKind.PREVENT_DAMAGE, "combat"))

    @combat_damage_prevented_this_turn.setter
    def combat_damage_prevented_this_turn(self, value: bool) -> None:
        from .effect_model import ModKind, prevent_combat_damage
        self._set_rule_view(value, ModKind.PREVENT_DAMAGE, "combat",
                            lambda d: prevent_combat_damage(d, self.player_idx))

    def reset_turn_tracking(self):
        self.lands_played_this_turn = 0
        self.extra_land_drops = 0
        self.spells_cast_this_turn = 0
        self.spells_cast_this_turn_kinds = []
        self.creatures_died_this_turn = 0
        self.permanents_left_battlefield_this_turn = 0
        self.life_gained_this_turn = 0
        self.life_lost_this_turn = 0
        self.damage_dealt_this_turn = 0
        self.cards_drawn_this_turn = 0
        self.cards_drawn_in_draw_step = 0
        self.cards_discarded_or_cycled_this_turn = 0
        self.removal_evokes_resolved_this_turn = 0
        self.flashback_granted_this_turn = False
        self.silenced_this_turn = False
        # Consume a pending silence from Orim's Chant cast on the previous
        # opponent turn (Isochron Scepter lock pattern).
        if getattr(self, 'silenced_next_turn', False):
            self.silenced_this_turn = True
            self.silenced_next_turn = False
        self._landfall_count_this_turn = 0

    def reset_cross_turn_event_counters(self):
        """Reset only the "this turn" EVENT tallies — the counters that
        record what happened during the current game turn and are read
        at instant speed on the opponent's turn (revolt/morbid's
        "a permanent left the battlefield this turn", spectacle's
        "an opponent lost life this turn", "you gained/drew/dealt ...
        this turn").

        These share a single game-turn clock across both players, so they
        must clear for the NON-active player at each turn boundary too —
        otherwise a value from the player's own prior turn leaks through
        the opponent's whole turn (e.g. a turn-old fetchland crack still
        granting Revolt). This is deliberately a subset of
        ``reset_turn_tracking``: it excludes the active-player resource
        fields (land drops, cost reduction) and the special cross-turn
        lifecycle state (the Orim's Chant silence hand-off,
        ``flashback_granted_this_turn``), which belong solely to the
        player whose turn is actually beginning.
        """
        self.creatures_died_this_turn = 0
        self.life_gained_this_turn = 0
        self.life_lost_this_turn = 0
        self.damage_dealt_this_turn = 0
        self.cards_drawn_this_turn = 0
        self.cards_drawn_in_draw_step = 0
        self.spells_cast_this_turn = 0
        self.spells_cast_this_turn_kinds = []
        self.removal_evokes_resolved_this_turn = 0
        self._landfall_count_this_turn = 0


# Token definitions: (name, types, power, toughness, keywords)
TOKEN_DEFS = {
    "goblin": ("Goblin", [CardType.CREATURE], 1, 1, set()),
    "soldier": ("Soldier", [CardType.CREATURE], 1, 1, set()),
    "spirit": ("Spirit", [CardType.CREATURE], 1, 1, {Keyword.FLYING}),
    # Construct (Saga Ch II) and Germ (Nettlecyst) are *artifact creature*
    # tokens per oracle text — must be both Artifact and Creature so they
    # count toward metalcraft, Affinity discount, Plating scaling, and
    # the token's own "+1/+1 for each artifact you control" self-reference.
    "construct": ("Construct", [CardType.ARTIFACT, CardType.CREATURE], 0, 0, set()),
    "germ": ("Germ", [CardType.ARTIFACT, CardType.CREATURE], 0, 0, set()),
    # Wurm (Wurmcoil Engine et al.) and Drone (Pinnacle Emissary et al.)
    # are *artifact creature* tokens per oracle text. Same rule shape as
    # Construct/Germ above: Artifact + Creature so they count toward
    # metalcraft, Affinity discount on artifact spells, Cranial Plating's
    # per-artifact scaling, and are valid artifact-removal targets.
    # parse_token_spec is the primary path when source_oracle is supplied;
    # this entry is the TOKEN_DEFS fallback for callers that omit it.
    # Surfaced by tools/oracle_bug_detector.py --target token_artifact_typing.
    "wurm": ("Wurm", [CardType.ARTIFACT, CardType.CREATURE], 3, 3, set()),
    "drone": ("Drone", [CardType.ARTIFACT, CardType.CREATURE], 1, 1, set()),
    "cat": ("Cat", [CardType.CREATURE], 1, 1, set()),
    "elemental": ("Elemental", [CardType.CREATURE], 1, 1, set()),
    # Treasure, Food and Clue are predefined tokens (CR 111.10): the token
    # owner builds them from their rules (`permanent_effects.predefined_token`).
}
