"""
MTG Game Runner - v2
Orchestrates complete games and best-of-3 matches between two AI players.
Includes proper turn structure, priority passing, stack resolution,
sideboarding between games, planeswalker activation, and combo support.
"""
from __future__ import annotations
import random
from typing import Dict, List, Optional, Tuple
from dataclasses import dataclass, field

from .game_state import GameState, Phase, PHASE_ORDER, PlayerState
from .cards import CardTemplate, CardInstance, Keyword, CardType, Supertype
from .card_database import CardDatabase
from .stack import StackItem, StackItemType
from .turn_manager import TurnManager, TurnStep

from .combat_manager import CombatManager
from .callbacks import GameCallbacks
from . import game_budget

# MTG rule: "Urza's Tron" — three specific lands that produce 7 colorless
# when all three are in play. Analogous to basic land type → color mapping.
URZA_TRON_LANDS = {"Urza's Tower", "Urza's Mine", "Urza's Power Plant"}

from ai.ev_player import EVPlayer as AIPlayer
from ai.board_eval import evaluate_action, Action, ActionType
from ai.mana_planner import analyze_mana_needs, choose_fetch_target


def _saga_iii_eligible_targets(
    game: "GameState", player_idx: int
) -> List["CardInstance"]:
    """Narrow the controller's library to legal Saga Ch.III targets.

    Saga Ch.III oracle: "Search your library for an artifact card with
    mana cost {0} or {1}, put it onto the battlefield, then shuffle."

    Engine-side rule enforcement only — the AI callback then chooses
    among the legal targets via
    `game.callbacks.choose_artifact_tutor_target`.

    Excludes legendary artifacts that would collide (legend rule)
    with one already on the controller's battlefield.

    "With mana cost {0} or {1}" requires a PRINTED mana cost (CR
    202.2): an artifact land has mana value 0 but no mana cost, so it
    never satisfies the condition (`CardTemplate.has_mana_cost`).
    """
    player = game.players[player_idx]
    owned_legend_names = {
        bc.name for bc in player.battlefield
        if Supertype.LEGENDARY in bc.template.supertypes
    }
    eligible = []
    for c in player.library:
        if (CardType.ARTIFACT in c.template.card_types
                and c.template.has_mana_cost
                and (c.template.cmc or 0) <= 1):
            if (Supertype.LEGENDARY in c.template.supertypes
                    and c.name in owned_legend_names):
                continue
            eligible.append(c)
    return eligible


class AICallbacks(GameCallbacks):
    """Wires engine callbacks to AI decision functions.

    Decision channels are uniform per *kind*, not per mechanic.  All
    "pay X to gain Y" optional payments flow through
    `decide_optional_cost`, which delegates to the unified
    `ai.decision_kernel.best_choice` primitive.
    """

    def _archetype(self, game, player_idx: int) -> str:
        """Look up the archetype string for `evaluate_board`."""
        from ai.strategy_profile import DECK_ARCHETYPES
        deck_name = game.players[player_idx].deck_name
        arch_enum = DECK_ARCHETYPES.get(deck_name)
        return arch_enum.value if arch_enum else "midrange"

    def _get_gameplan_for(self, game, player_idx: int):
        """Return the loaded gameplan for the player's deck (or None
        if the deck has no gameplan registered). Used by the
        multicolor-urgency shock-payment override and any other
        runner-side logic that needs to consult `strategy_tags`."""
        from ai.gameplan import create_goal_engine
        deck_name = game.players[player_idx].deck_name
        if not deck_name:
            return None
        engine = create_goal_engine(deck_name)
        return engine.gameplan if engine is not None else None

    def decide_optional_cost(self, game, player_idx, opt) -> bool:
        """Single AI seam for every optional payment.

        Builds a [pay, skip] Choice list and delegates to
        `best_choice`.  No mechanic-specific logic lives here — the
        snapshot deltas come from the OptionalCost descriptor
        (produced by `engine.optional_costs.parse_optional_costs`),
        and the EV scoring comes from `evaluate_board`.

        Multi-shock sequencing (the fetch-shock stagger gate) is
        handled here as an oracle-driven veto: when a second shock-
        style ETB is being offered in the same window, we skip the
        payment regardless of EV to avoid stacking shock damage.
        """
        from ai.decision_kernel import best_choice
        from ai.schemas import Choice
        from ai.mana_planner import should_stagger_shock

        archetype = self._archetype(game, player_idx)

        # Oracle-driven veto: identify "ETB-untapped for life" costs
        # and consult the multi-shock stagger gate.  This is generic
        # — any future "pay life for ETB-untapped" mechanic
        # (painlands when they're the second-into-tap) routes through
        # the same gate without per-mechanic code.
        if (opt.cost.kind == "life"
                and opt.effect.kind == "etb_untapped"):
            # The "card" the OptionalCost was built from isn't part
            # of the schema, so we resolve it from the controller's
            # most recent ETB candidate — the staggering helper
            # operates on game state, not the descriptor.
            for c in game.players[player_idx].battlefield:
                if (getattr(c.template, 'untap_life_cost', 0)
                        == opt.cost.amount and c.tapped):
                    if should_stagger_shock(game, player_idx, c, archetype):
                        return False
                    break

            # Multicolor-urgency override: 3+ color decks (4c Omnath,
            # 4/5c Control) need T1-T3 untapped color access enough
            # that paying 2 life is strictly correct even when
            # `evaluate_board` doesn't yet credit the colour-fix
            # value. Without this, midrange-archetype evaluator at
            # full life with no clock scores skip == pay (or skip
            # higher), and the AI defers life payment indefinitely
            # → multi-color spells get stranded uncast.
            #
            # Detection: gameplan declares `strategy_tags` containing
            # `multicolor_urgency`. Generic; no deck names. Any deck
            # that runs cards with 3+ unique mana symbols can opt in
            # by adding the tag.
            # ``turn_number`` may be absent on minimal test stubs;
            # treat that as turn 0 (the urgency override applies on
            # T1–T3, so a missing attribute defaults to "in window").
            if getattr(game, 'turn_number', 0) <= 3:
                gameplan = self._get_gameplan_for(game, player_idx)
                tags = (getattr(gameplan, 'strategy_tags', set())
                        if gameplan is not None else set())
                if 'multicolor_urgency' in tags:
                    return True

        pay = Choice(
            name=opt.name, apply=opt.apply_to_snap,
            source="optional_cost",
        )
        if opt.skip_to_snap is not None:
            # Declining an "unless" cost is no "do nothing": the instruction
            # it would stop happens (CR 118.12). Pay exactly when paying is
            # worth more than that.
            from ai.ev_evaluator import snapshot_from_game
            now = snapshot_from_game(game, player_idx)
            declined = opt.skip_to_snap(now.fast_replace())
            return best_choice(game, player_idx, archetype, [pay],
                               baseline=declined, snap_now=now) is pay

        def _skip(s):
            return s

        skip = Choice(
            name=f"skip:{opt.name}", apply=_skip,
            source="optional_cost",
        )
        choices = [pay, skip]
        # What an ETB-untapped payment BUYS is the spell it enables THIS
        # turn. The bare snapshot delta (life down, one more untapped mana)
        # cannot see that: `position_value`'s mana term is a surplus over
        # the opponent's, not "can I cast my two-drop now", so once life is
        # priced honestly the payment always looked like a loss and a
        # turn-two sweeper went uncast behind a tapped shock. Offer one
        # extra pay-variant per spell in hand that is castable only with
        # the extra mana of this land's colours — the mana planner's own
        # `spells_enabled_by_one_more` — projected through the same spell
        # projection every cast is scored with. Generic: any "pay to enter
        # untapped" land, any deck.
        player = game.players[player_idx]
        # Minimal test stubs carry no hand; the enablement branch needs a
        # real player (same tolerance the stagger gate shows for
        # `turn_number` above).
        if (opt.cost.kind == "life" and opt.effect.kind == "etb_untapped"
                and hasattr(player, "hand")
                and hasattr(player, "effective_cmc_overrides")):
            from ai.mana_planner import analyze_mana_needs
            from ai.ev_evaluator import _project_spell
            needs = analyze_mana_needs(
                game, player_idx, player.effective_cmc_overrides)
            land_colors = set(opt.effect.colors or ())
            reachable = needs.existing_colors | land_colors
            # The MARGINAL spell: what fits this turn with one more mana
            # that did not fit without it. Cheapest-first packing over the
            # hand's castable-colour spells — two one-drops on three mana
            # are both castable, but the payment is what lets a third one
            # be cast, so "castable without paying" is a property of the
            # turn's budget, not of a single spell's cost.
            candidates = sorted(
                ((cmc, spell, spell_colors) for spell, spell_colors, _i, cmc
                 in needs.spells_enabled_by_one_more),
                key=lambda t: t[0])

            def _fits(budget, colours):
                out, spent = [], 0
                for cmc, spell, spell_colors in candidates:
                    if spell_colors <= colours and spent + cmc <= budget:
                        out.append(spell)
                        spent += cmc
                return out

            # Without the payment: this turn's untapped colours only.
            without = {id(sp) for sp in _fits(needs.total_mana,
                                              needs.existing_colors)}
            # The packing keeps one combination; spells of equal cost
            # compete for the same slot, so each spell the payment alone
            # makes castable is priced too -- otherwise the one the packing
            # dropped is never weighed.
            packed = _fits(needs.total_mana + 1, reachable)
            alone = [sp for cmc, sp, colours in candidates
                     if colours <= reachable and cmc <= needs.total_mana + 1
                     and not (colours <= needs.existing_colors
                              and cmc <= needs.total_mana)]
            offered = list({id(sp): sp for sp in packed + alone}.values())
            # The colour sets above are a budget, not a castability test
            # (two pips of one colour, hybrid and Phyrexian pips, a
            # creature's mana): every offered spell must be one the one
            # castability owner, `GameState.can_cast`, accepts with the
            # paying land untapped -- and a spell it accepts without the
            # payment is the packing's marginal case only.
            land = (game.get_card_by_id(opt.source_id)
                    if opt.source_id is not None else None)

            def _castable(spell, untapped):
                if land is None:
                    return True
                was = land.tapped
                land.tapped = not untapped
                try:
                    return game.can_cast(player_idx, spell)
                finally:
                    land.tapped = was
            offered = [sp for sp in offered if _castable(sp, True)
                       and (id(sp) in {id(p) for p in packed}
                            or not _castable(sp, False))]
            for spell in offered:
                if id(spell) in without:
                    continue

                def _pay_then_cast(s, _spell=spell, _apply=opt.apply_to_snap):
                    s = _apply(s)
                    return _project_spell(_spell, s, None, game, player_idx)

                choices.append(Choice(
                    name=f"{opt.name} -> cast {spell.name}",
                    apply=_pay_then_cast, source="optional_cost"))
        best = best_choice(game, player_idx, archetype, choices)
        return best is not None and best is not skip

    def choose_fetch_target(self, game, player_idx, fetch_card, library, fetch_colors):
        player = game.players[player_idx]
        needs = analyze_mana_needs(game, player_idx, player.effective_cmc_overrides)
        return choose_fetch_target(
            library, fetch_colors, needs, turn=game.turn_number
        )

    def should_evoke(self, game, player_idx, card):
        return evaluate_action(
            game, player_idx, Action(ActionType.EVOKE, {'card': card})
        ) > 0

    def choose_exile_from_hand(self, game, player_idx, spell, candidates):
        from ai.discard_advisor import choose_card_to_exile_from_hand
        return choose_card_to_exile_from_hand(game, player_idx, candidates)

    def should_exile_instead_of_paying(self, game, player_idx, card,
                                       can_pay_mana):
        from ai.discard_advisor import exile_instead_of_paying
        return exile_instead_of_paying(game, player_idx, card, can_pay_mana)

    def should_kick(self, game, player_idx, card):
        # CR 702.33: how many times to kick. v1 policy in ai/board_eval
        # (_eval_kick) returns the kick count (0 unless the kicked payoff
        # is worth its mana); multikicker may return > 1.
        return int(evaluate_action(
            game, player_idx, Action(ActionType.KICK, {'card': card})
        ))

    def should_dash(self, game, player_idx, card, can_normal, can_dash):
        return evaluate_action(
            game, player_idx,
            Action(ActionType.DASH, {'card': card, 'can_normal': can_normal, 'can_dash': can_dash})
        ) > 0

    def choose_x(self, game, player_idx, card, max_x):
        # CR 107.3, 702.44a: a sunburst sweep's X buys the colours of its
        # counters -- the mana value it will sweep (ai.sweep_value).
        from ai.sweep_value import sunburst_sweep_x
        return sunburst_sweep_x(game, player_idx, card.template, max_x)

    def choose_discard(self, game, player_idx, hand, self_discard):
        from ai.discard_advisor import choose_discard as _choose
        return _choose(game, player_idx, hand, self_discard)

    def decide_offered_cast(self, game, player_idx, card) -> bool:
        """Castability-driven: the engine only offers a cast it has
        verified as legal and payable, and the card is otherwise lost
        (madness → graveyard), so an affordable offer is always taken.
        Plan-aware refinement (e.g. a reanimation plan preferring the
        creature in the graveyard) is a scoring concern for a later
        EV projection through `best_choice`, not for this seam."""
        return True

    def choose_sacrifice(self, game, player_idx, legal):
        from ai.activation_ev import choose_sacrifice_victim
        return choose_sacrifice_victim(game, player_idx, legal)

    def choose_cost_exile(self, game, player_idx, source, pool, n):
        from ai.resolution_choices import pick_cost_exile
        return pick_cost_exile(game, player_idx, source, pool, n)

    def choose_tutor_target(self, game, player_idx, source, eligible):
        from ai.activation_ev import choose_tutor_delivery
        return choose_tutor_delivery(game, player_idx, eligible, source=source)

    def choose_trigger_targets(self, game, player_idx, source, spec, req,
                               players, permanents, x_value=0):
        from ai.resolution_choices import pick_trigger_targets
        return pick_trigger_targets(game, player_idx, source, spec, req,
                                    players, permanents, x_value=x_value)

    def choose_trigger_modes(self, game, player_idx, source, host, legal,
                             choose):
        from ai.modal import select_trigger_modes
        return select_trigger_modes(game, player_idx, source, host, legal,
                                    choose)

    def choose_harmonize_tapper(self, game, player_idx, card, tappers):
        """The engine's default (`default_harmonize_tapper`): the most power
        reduces the cost the most, and a bigger reduction is a bigger X."""
        from .callbacks import default_harmonize_tapper
        return default_harmonize_tapper(tappers)

    def bind_players(self, ais) -> None:
        """The players' AIs, by seat: a cast's targets are announced by its
        caster's own picker (`choose_cast_targets`)."""
        self._players = {ai.player_idx: ai for ai in ais}

    def player_ai(self, idx):
        """The AI bound to this seat, or None (CR 117.3: who holds priority
        is asked through it)."""
        return getattr(self, "_players", {}).get(idx)

    def choose_cast_targets(self, game, player_idx, card, requirements,
                            x_value=0):
        """The caster's own target picker -- the one its main phase reads
        (`EVPlayer._choose_targets`) -- for a cast that left a target the
        spell requires unchosen (CR 601.2c). With no AI bound to the seat,
        the engine's printed-data default."""
        ai = getattr(self, "_players", {}).get(player_idx)
        if ai is None:
            from .callbacks import default_cast_targets
            return default_cast_targets(game, player_idx, card,
                                        requirements, x_value)
        return ai._choose_targets(game, card)

    # Resolution-time choices (A35): the dispatcher's "you may" and its
    # executors' card picks, answered by the AI (ai/resolution_choices).
    def choose_optional_effect(self, ctx, spec) -> bool:
        from ai.resolution_choices import perform_optional_effect
        return perform_optional_effect(ctx.game, ctx, spec)

    def choose_cards(self, ctx, spec, pool, n):
        from ai.resolution_choices import pick_cards
        return pick_cards(ctx.game, ctx, spec, pool, n)

    def choose_copy_targets(self, game, player_idx, item, copies):
        """The copies' targets from the AI's one aim for where N damage
        goes, planned over all of them together
        (`ai.damage_targets.copy_targets`)."""
        from ai.damage_targets import copy_targets
        return copy_targets(game, player_idx, item, copies)

    def choose_mana_color(self, game, player_idx, source, options):
        """Pick an entry-choice colour from the deck's actual mana needs.

        `analyze_mana_needs` is the existing primitive for "which colour is
        this deck short of": `missing_colors` are the colours a held spell's
        pips are not yet covered by a source, and `needed_colors` weights them
        by how many pips demand each. Preferring an uncovered colour, then the
        most-demanded one, is the same ranking `choose_fetch_target` uses — no
        new weights, no card names.
        """
        if not options:
            return ""
        from ai.mana_planner import analyze_mana_needs
        player = game.players[player_idx]
        needs = analyze_mana_needs(game, player_idx,
                                   player.effective_cmc_overrides)
        uncovered = [c for c in options if c in needs.missing_colors]
        pool = uncovered or options
        ranked = max(pool, key=lambda c: (needs.needed_colors.get(c, 0),
                                          -options.index(c)))
        return ranked

    def choose_artifact_tutor_target(self, game, player_idx, eligible):
        """State-aware ranking on top of the default heuristic.

        Phase 1D: demote redundant copies of permanents already in
        play (e.g. tutoring a second Cranial Plating when one is
        already deployed = diminishing returns). Otherwise inherit
        the DefaultCallbacks heuristic (mana acceleration > artifact
        scaling > highest CMC).
        """
        if not eligible:
            return None
        from .callbacks import DefaultCallbacks
        # Names of artifacts already controlled — used to demote
        # tutoring a duplicate (legend rule + diminishing returns).
        owned_artifact_names = {
            c.name for c in game.players[player_idx].battlefield
            if CardType.ARTIFACT in c.template.card_types
        }
        # Filter out already-controlled names; if anything remains,
        # rank that filtered list. Otherwise fall back to the full
        # eligible list (better to tutor a duplicate than nothing).
        non_redundant = [
            c for c in eligible if c.name not in owned_artifact_names
        ]
        candidates = non_redundant if non_redundant else eligible
        return DefaultCallbacks.choose_artifact_tutor_target(
            self, game, player_idx, candidates,
        )


def adjudicate_capped_game(life):
    """Who wins a game that hit `MAX_TURNS`? Nobody (CR 104.4).

    `MAX_TURNS` is a wall-clock safety valve so a pathological game cannot
    run forever. It is NOT a tiebreak, and an unfinished game is a draw.

    This used to compare LIFE TOTALS, which is not a neutral tiebreak: an
    aggro deck spends the game reducing its opponent's total and typically
    takes little back, so it wins that comparison close to automatically,
    while a control deck that stabilised low but assembled an unbeatable
    board loses it. Measured, the bias was large and archetype-shaped —
    32% of Domain Zoo vs Azorius Control games were decided this way
    (6% across a mixed field), and lifting the cap moved the CONTROL decks
    (4/5c Control 34.4 -> 50.0, into band) while aggro decks stayed flat.
    See docs/diagnostics/2026-08-30_turn_cap_deflates_control.md.

    Takes the life totals purely so the signature documents what is being
    deliberately IGNORED; returns None (no winner) regardless.
    """
    return None


@dataclass
class GameResult:
    """Result of a single game simulation."""
    winner: Optional[int]  # 0 or 1, None for draw
    winner_deck: str
    loser_deck: str
    turns: int
    winner_life: int
    loser_life: int
    # "damage", "mill", "combo", "concede" — a winner; "timeout" — turn-cap
    # draw (CR 104.4); "draw" — simultaneous loss; "aborted" — the CPU safety
    # budget fired (engine.game_budget), NOT a game result: count it, never
    # credit it.
    win_condition: str
    deck1_name: str = ""
    deck2_name: str = ""
    deck1_lands_played: int = 0
    deck2_lands_played: int = 0
    deck1_spells_cast: int = 0
    deck2_spells_cast: int = 0
    deck1_creatures_played: int = 0
    deck2_creatures_played: int = 0
    deck1_damage_dealt: int = 0
    deck2_damage_dealt: int = 0
    on_play_won: bool = False
    mulligan_count: List[int] = field(default_factory=lambda: [0, 0])
    game_log: List[str] = field(default_factory=list)
    game_number: int = 1  # 1, 2, or 3 in a match
    # Rules-audit findings drained at the end of this game (engine/rules_audit);
    # empty unless MTG_RULES_AUDIT was set for the run.
    audit_findings: List[dict] = field(default_factory=list)


@dataclass
class MatchResult:
    """Result of a best-of-3 match."""
    winner: Optional[int]
    winner_deck: str
    loser_deck: str
    games: List[GameResult]
    match_score: Tuple[int, int]  # (p1_wins, p2_wins)
    deck1_name: str = ""
    deck2_name: str = ""

    @property
    def aborted_games(self) -> int:
        """Games in this match cut off by the CPU safety budget."""
        return sum(1 for g in self.games if g.win_condition == "aborted")

    @property
    def drawn_games(self) -> int:
        """Games in this match that ended without a winner for a RULES
        reason (turn cap or simultaneous loss) — aborts excluded."""
        return sum(1 for g in self.games
                   if g.winner is None and g.win_condition != "aborted")


class GameRunner:
    """Runs complete MTG games and matches between two AI players."""

    def __init__(self, card_db: CardDatabase, rng: random.Random = None):
        self.card_db = card_db
        self.rng = rng or random.Random()
        # The pool this runner plays from is the process's pool: lazy
        # consumers (sideboard solver, gameplan derivation) resolve
        # `CardDatabase.shared()` instead of loading a second copy.
        CardDatabase.register_shared(card_db)

    def build_deck(self, deck_list: Dict[str, int]) -> List[CardTemplate]:
        """Convert a deck list (name -> count) to a list of CardTemplates."""
        deck = []
        missing = []
        for card_name, count in deck_list.items():
            template = self.card_db.get_card(card_name)
            if template:
                for _ in range(count):
                    deck.append(template)
            else:
                missing.append(card_name)
                placeholder = self._create_placeholder(card_name)
                for _ in range(count):
                    deck.append(placeholder)
        if missing:
            print(f"WARNING: {len(missing)} cards not in database (using placeholders): {missing}")
            if len(missing) > len(deck_list) * 0.5:
                print(f"CRITICAL: Over 50% of deck is placeholders! Is ModernAtomic.json loaded? DB has {len(self.card_db.cards)} cards.")
        return deck

    def _create_placeholder(self, name: str) -> CardTemplate:
        """Create a placeholder card for cards not in the database."""
        from .mana import ManaCost
        return CardTemplate(
            name=name,
            card_types=[CardType.CREATURE],
            mana_cost=ManaCost(generic=2),
            power=2,
            toughness=2,
            tags={"creature", "placeholder"},
        )

    # ─── MATCH (BEST OF 3) ──────────────────────────────────────

    def run_match(self, deck1_name: str, deck1_data: dict,
                   deck2_name: str, deck2_data: dict,
                   verbose: bool = False) -> MatchResult:
        """Run a best-of-3 match with sideboarding between games."""
        games = []
        score = [0, 0]

        # Current mainboards (may change after sideboarding)
        d1_main = dict(deck1_data.get("mainboard", {}))
        d1_side = dict(deck1_data.get("sideboard", {}))
        d2_main = dict(deck2_data.get("mainboard", {}))
        d2_side = dict(deck2_data.get("sideboard", {}))

        for game_num in range(1, 4):
            # CR 103.2: after game 1 the loser of the previous game chooses
            # who plays first. Default = loser plays (on-play is ~54% WR).
            forced = None
            if game_num > 1 and games[-1].winner is not None:
                forced = 1 - games[-1].winner

            result = self.run_game(
                deck1_name, d1_main,
                deck2_name, d2_main,
                deck1_sideboard=d1_side,
                deck2_sideboard=d2_side,
                verbose=verbose,
                forced_first_player=forced,
            )
            result.game_number = game_num
            games.append(result)

            if result.winner is not None:
                score[result.winner] += 1

            # Check if match is decided
            if score[0] >= 2 or score[1] >= 2:
                break

            # Sideboard for next game
            if game_num < 3:
                d1_main, d1_side = self._sideboard(
                    d1_main, d1_side, deck1_name, deck2_name)
                d2_main, d2_side = self._sideboard(
                    d2_main, d2_side, deck2_name, deck1_name)

        match_winner = 0 if score[0] > score[1] else (1 if score[1] > score[0] else None)
        deck_names = [deck1_name, deck2_name]

        return MatchResult(
            winner=match_winner,
            winner_deck=deck_names[match_winner] if match_winner is not None else "draw",
            loser_deck=deck_names[1-match_winner] if match_winner is not None else "draw",
            games=games,
            match_score=tuple(score),
            deck1_name=deck1_name,
            deck2_name=deck2_name,
        )

    def _sideboard(self, mainboard: dict, sideboard_cards: dict,
                    my_deck: str, opponent_deck: str) -> Tuple[dict, dict]:
        """Delegate to sideboard_manager module."""
        from .sideboard_manager import sideboard
        return sideboard(mainboard, sideboard_cards, my_deck, opponent_deck)

    # ─── SINGLE GAME ─────────────────────────────────────────────

    def run_game(self, deck1_name: str, deck1_list: Dict[str, int],
                  deck2_name: str, deck2_list: Dict[str, int],
                  verbose: bool = False,
                  deck1_sideboard: Dict[str, int] = None,
                  deck2_sideboard: Dict[str, int] = None,
                  forced_first_player: Optional[int] = None,
                  replay_log=None,
                  game_number: int = 1,
                  start_hook=None) -> GameResult:
        """Run a complete game and return the result.

        forced_first_player: see GameState.setup_game. Bo3 match orchestration
        passes this for games 2-3 so the loser of the previous game plays first.

        replay_log: optional engine.replay_log.ReplayLog instance.  When
        provided, structured events are emitted alongside the text log
        (game.log).  No effect on game outcome; this is purely a parallel
        recording channel for the new HTML replayer.

        game_number: 1/2/3 within a Bo3 — used as the GAME_START id.
        start_hook: optional ``start_hook(game, ais)`` called once after the
        mulligans, before the first turn: the decision-rollout tool
        (`tools/decision_rollout.py`) lays out a golden position there and
        plays it forward. None (every game the simulator plays) changes
        nothing.
        """
        deck1 = self.build_deck(deck1_list)
        deck2 = self.build_deck(deck2_list)

        game = GameState(rng=self.rng, callbacks=AICallbacks())
        game.verbose = verbose
        game.setup_game(deck1, deck2, forced_first_player=forced_first_player)
        game.players[0].deck_name = deck1_name
        game.players[1].deck_name = deck2_name

        # Load sideboards for Wish effects
        if deck1_sideboard:
            for template in self.build_deck(deck1_sideboard):
                card = CardInstance(
                    template=template, owner=0, controller=0,
                    instance_id=game.next_instance_id(), zone="sideboard",
                )
                card._game_state = game
                game.players[0].sideboard.append(card)
        if deck2_sideboard:
            for template in self.build_deck(deck2_sideboard):
                card = CardInstance(
                    template=template, owner=1, controller=1,
                    instance_id=game.next_instance_id(), zone="sideboard",
                )
                card._game_state = game
                game.players[1].sideboard.append(card)

        ai1 = AIPlayer(0, deck1_name, self.rng)
        ai2 = AIPlayer(1, deck2_name, self.rng)
        ais = [ai1, ai2]
        game.callbacks.bind_players(ais)
        # Wire structured replay log into the AIs so each main-phase
        # decision emits a DECISION event with the candidate list.
        if replay_log is not None:
            ai1.replay_log = replay_log
            ai2.replay_log = replay_log

        # Copy effective CMC overrides from gameplan to PlayerState
        # so mana decisions (shock/fetch) use domain cost reduction etc.
        for p_idx, ai in enumerate(ais):
            if ai.goal_engine and ai.goal_engine.gameplan.mulligan_effective_cmc:
                game.players[p_idx].effective_cmc_overrides = dict(
                    ai.goal_engine.gameplan.mulligan_effective_cmc)

        # Compute deck composition densities for lookahead opponent modeling.
        # These let the AI estimate P(opponent holds counter/removal) from
        # the actual deck, not archetype heuristics.
        for p_idx in range(2):
            p = game.players[p_idx]
            total = len(p.library) + len(p.hand)
            if total > 0:
                all_cards = p.library + p.hand
                counters = sum(1 for c in all_cards
                               if 'counterspell' in getattr(c.template, 'tags', set()))
                removal = sum(1 for c in all_cards
                              if 'removal' in getattr(c.template, 'tags', set())
                              and 'board_wipe' not in getattr(c.template, 'tags', set()))
                # Exile-based removal ignores toughness (Leyline Binding, Prismatic
                # Ending, March, Static Prison, Solitude). Detected from oracle text.
                exile = sum(1 for c in all_cards
                            if 'removal' in getattr(c.template, 'tags', set())
                            and 'exile' in (c.template.oracle_text or '').lower())
                p.counter_density = counters / total
                p.removal_density = removal / total
                p.exile_density = exile / total

        # Log die roll
        on_play = game.active_player
        on_draw = 1 - on_play
        game.log.append(f'╔══ PRE-GAME ══════════════════════════════════════════════')
        game.log.append(f'║ Die Roll: {game.players[on_play].deck_name} wins → chooses to play first')
        game.log.append(f'║ P1 (on play): {game.players[on_play].deck_name}')
        game.log.append(f'║ P2 (on draw): {game.players[on_draw].deck_name}')
        game.log.append(f'╚{"═" * 55}')

        # Structured GAME_START.  Note `_emit` is a tiny closure: when
        # `replay_log is None`, we still want the call sites below to
        # read cleanly (no `if log:` everywhere), so this becomes a
        # no-op without changing the surrounding control flow.
        def _emit(kind, **fields):
            if replay_log is not None:
                replay_log.emit(kind, **fields)

        from engine.replay_log import (
            KIND_GAME_START, KIND_MULLIGAN, KIND_TURN_START, KIND_PHASE,
            KIND_PLAY, KIND_TRIGGER, KIND_COMBAT, KIND_LIFE, KIND_NOTE,
            KIND_GAME_END, snapshot_state, snapshot_board,
        )
        _emit(
            KIND_GAME_START, game=game_number,
            deck1=deck1_name, deck2=deck2_name,
            on_play=game.players[on_play].deck_name,
            on_play_idx=on_play,
        )

        # Mulligan phase
        mulligan_counts = [0, 0]
        for p_idx in range(2):
            hand_size = 7
            player = game.players[p_idx]
            opening = [c.name for c in player.hand]
            lands = sum(1 for c in player.hand if c.template.is_land)
            spells = hand_size - lands
            game.log.append(f'')
            game.log.append(f'P{p_idx+1} ({player.deck_name}) opening hand ({lands} lands, {spells} spells):')
            for c in player.hand:
                cmc = c.template.cmc or 0
                card_type = 'Land' if c.template.is_land else ('Creature' if c.template.is_creature else 'Spell')
                game.log.append(f'  • {c.name} [{card_type}, CMC {cmc}]')
            while hand_size >= 5:
                ai = ais[p_idx]
                keep = ai.decide_mulligan(player.hand, hand_size)
                reason = getattr(ai, 'mulligan_reason', '')
                if keep:
                    if mulligan_counts[p_idx] > 0:
                        to_bottom = ai.choose_cards_to_bottom(
                            player.hand, mulligan_counts[p_idx])
                        bottom_names = [c.name for c in to_bottom]
                        for card in to_bottom:
                            player.hand.remove(card)
                            card.zone = "library"
                            player.library.append(card)
                        kept = [c.name for c in player.hand]
                        game.log.append(
                            f"→ P{p_idx+1} mulligans to {hand_size}, "
                            f"bottoms: {bottom_names}")
                        game.log.append(f"  Keeps: {kept}")
                        _emit(KIND_MULLIGAN, pidx=p_idx,
                              actor=player.deck_name,
                              keep=True, hand_size=hand_size,
                              kept=kept, bottomed=bottom_names,
                              reason=reason)
                    else:
                        game.log.append(f"→ P{p_idx+1} KEEPS {hand_size} — {reason}")
                        _emit(KIND_MULLIGAN, pidx=p_idx,
                              actor=player.deck_name,
                              keep=True, hand_size=hand_size,
                              kept=[c.name for c in player.hand],
                              bottomed=[], reason=reason)
                    break
                else:
                    mulligan_counts[p_idx] += 1
                    game.log.append(f"→ P{p_idx+1} MULLIGANS ({reason})")
                    _emit(KIND_MULLIGAN, pidx=p_idx,
                          actor=player.deck_name,
                          keep=False, hand_size=hand_size,
                          kept=[c.name for c in player.hand],
                          bottomed=[], reason=reason)
                    for card in player.hand[:]:
                        player.hand.remove(card)
                        card.zone = "library"
                        player.library.append(card)
                    self.rng.shuffle(player.library)
                    game.draw_cards(p_idx, 7)
                    # Show new hand
                    lands = sum(1 for c in player.hand if c.template.is_land)
                    spells = 7 - lands
                    game.log.append(f'  New hand ({lands} lands, {spells} spells): {[c.name for c in player.hand]}')
                    hand_size -= 1
        game.log.append('')

        # Leyline mechanic: cards with "begin the game with it on the
        # battlefield" start in play if they're in the opening hand.
        for p_idx in range(2):
            player = game.players[p_idx]
            leylines = [c for c in player.hand
                        if c.template.oracle_text
                        and "begin the game with it on the battlefield"
                        in (c.template.oracle_text or "").lower()]
            for card in leylines:
                player.hand.remove(card)
                card.zone = "battlefield"
                card.tapped = False
                card.summoning_sick = False
                player.battlefield.append(card)
                # Trigger ETB effects (Leyline of the Guildpact domain setup, etc.)
                game.trigger_etb(card, p_idx)  # owner-proxy-allow: begins the game on the battlefield (CR 103.6), no enter
                game.log.append(
                    f"T0 P{p_idx+1}: {card.name} begins the game on the "
                    f"battlefield (leyline)")

        stats = {
            "lands_played": [0, 0],
            "spells_cast": [0, 0],
            "creatures_played": [0, 0],
            "damage_dealt": [0, 0],
        }

        if start_hook is not None:
            start_hook(game, ais)

        first_player = game.active_player
        turn_mgr = game.turn_mgr
        turn_mgr.first_player = first_player

        # Game loop — driven by TurnManager. The safety valve is a CPU
        # budget owned by engine.game_budget (see that module for why it
        # is not a wall-clock deadline).
        game_budget.arm(game)
        while not game.game_over and game.turn_number < game.max_turns:
            if game_budget.expired(game):
                break
            active = game.active_player
            ai = ais[active]
            opponent_idx = 1 - active
            opponent_ai = ais[opponent_idx]

            combat_mgr = CombatManager()

            # ── Verbose helpers (defined once per turn) ──
            def _vlog(msg):
                if getattr(game, 'verbose', False):
                    game.log.append(msg)

            for step in turn_mgr.iterate_turn(game):
                if game.game_over:
                    break
                if game_budget.expired(game):
                    break
                # CR 723.1d: after "end the turn" every remaining step is
                # skipped except cleanup.
                if game.end_turn_requested and step != TurnStep.CLEANUP:
                    continue

                def _board_summary():
                    """Emit full board state summary."""
                    p = game.players[active]
                    o = game.players[1 - active]
                    p_name = p.deck_name or f'P{active+1}'
                    o_name = o.deck_name or f'P{1-active+1}'
                    _vlog('')
                    _vlog(f'╔══ TURN {game.display_turn} — {p_name} (P{active+1}) ══════════════════════════')
                    _vlog(f'║ Life: {p_name} {p.life}  |  {o_name} {o.life}')
                    _vlog(f'║ Hand: {len(p.hand)} cards  |  Opp hand: {len(o.hand)} cards')
                    _vlog(f'║ Lands: {len(p.lands)}  |  Opp lands: {len(o.lands)}')
                    _vlog(f'║ Library: {len(p.library)}  |  Graveyard: {len(p.graveyard)}')
                    # Board creatures
                    from engine.face_down import shown_name
                    for pidx, pobj, label in [(active, p, p_name), (1-active, o, o_name)]:
                        creatures = [f'{shown_name(c)} ({c.power}/{c.toughness})'
                                     + (' [tapped]' if c.tapped else '')
                                     for c in pobj.creatures]
                        nonc = [c.name for c in pobj.battlefield
                                if not c.template.is_land and not c.template.is_creature]
                        lands = [c.name + (' [T]' if c.tapped else '')
                                 for c in pobj.lands]
                        _vlog(f'║ {label} board:')
                        _vlog(f'║   Creatures: {", ".join(creatures) if creatures else "(empty)"}')
                        if nonc:
                            _vlog(f'║   Other: {", ".join(nonc)}')
                        _vlog(f'║   Lands: {", ".join(lands) if lands else "(none)"}')
                    _vlog(f'╚{"═" * 55}')

                if step == TurnStep.UNTAP:
                    game.current_phase = Phase.UNTAP
                    game.untap_step(active)
                    _board_summary()
                    # Structured TURN_START — carries per-player board
                    # snapshot so the HTML can render the start-of-turn
                    # state without regex-parsing the ╔══ TURN ══╗ box.
                    if replay_log is not None:
                        # display_turn is a str property — coerce to
                        # int so consumers (build_replay.py sort) can
                        # rely on a numeric turn field.
                        try:
                            _t = int(game.display_turn)
                        except (TypeError, ValueError):
                            _t = game.turn_number
                        replay_log.emit(
                            KIND_TURN_START,
                            turn=_t,
                            actor=game.players[active].deck_name,
                            pidx=active,
                            board=[snapshot_board(game, 0),
                                   snapshot_board(game, 1)],
                            state=snapshot_state(game),
                        )
                    _vlog(f'  [Untap] P{active+1} untaps all permanents')
                    _emit(KIND_PHASE, phase="Untap", pidx=active)
                    # Reset planeswalker activation tracking for this turn
                    ai._pw_activated_this_turn.clear()

                elif step == TurnStep.UPKEEP:
                    game.current_phase = Phase.UPKEEP
                    _vlog(f'  [Upkeep]')
                    _emit(KIND_PHASE, phase="Upkeep", pidx=active)
                    # CR 603.7 — delayed triggers that named this step
                    # ("at the beginning of the next turn's upkeep",
                    # "at the beginning of your next upkeep"). Drained
                    # FIRST, before rebound/saga/upkeep activations, so a
                    # delayed draw is in hand for every decision this turn.
                    from engine.turn_clock import Clock, ClockEvent, emit
                    emit(game, ClockEvent(Clock.UPKEEP, active))
                    self._step_begins(game, active, Phase.UPKEEP)
                    if game.game_over:
                        break
                    # Rebound (CR 702.88b): offer the free recast
                    self._process_rebound_recasts(game, active, ai)
                    # Activated abilities fired on our upkeep (Isochron Scepter, etc.)
                    self._process_upkeep_activations(game, active)
                    # The NON-active player's imprinted turn-scoped
                    # restrictions (silence / fog) fire now, in the active
                    # player's upkeep — the only window where "this turn"
                    # covers the opponent's whole turn.
                    self._process_imprint_copy_activations(
                        game, 1 - active, timing="opp_upkeep")
                    if game.game_over:
                        break
                    # LE-E2: decrement suspend time counters on active
                    # player's suspended cards; cast free when the last
                    # counter is removed. See
                    # docs/diagnostics/2026-04-24_living_end_consolidated_findings.md.
                    game.tick_suspend_upkeep(
                        active, after_cast=self._resolve_stack_loop)
                    if game.game_over:
                        break
                    game.process_triggers()
                    self._resolve_stack_loop(game)

                elif step == TurnStep.DRAW:
                    game.current_phase = Phase.DRAW
                    _emit(KIND_PHASE, phase="Draw", pidx=active)
                    if not turn_mgr.should_skip_draw(game):
                        drawn = game.draw_cards(active, 1)
                        if drawn and getattr(game, 'verbose', False):
                            card_name = drawn[0].name if drawn else '?'
                            _vlog(f'  [Draw] P{active+1} draws: {card_name}')
                            _emit("DRAW", pidx=active,
                                  actor=game.players[active].deck_name,
                                  card=card_name)
                        # CR 504.1-504.2: the draw-step triggers trigger
                        # after the turn's draw; a skipped draw step (CR
                        # 103.8a) triggers nothing.
                        self._step_begins(game, active, Phase.DRAW)
                        if game.game_over:
                            break
                    else:
                        _vlog(f'  [Draw] Skipped (first turn on play)')

                elif step == TurnStep.MAIN1:
                    game.current_phase = Phase.MAIN1
                    _vlog(f'  [Main 1]')
                    _emit(KIND_PHASE, phase="Main1", pidx=active)
                    # CR 714.2b: lore counters are added as the precombat
                    # main phase begins (after the draw step), and the
                    # chapter that number reaches triggers now.
                    self._process_saga_chapters(game, active)
                    if game.game_over:
                        break
                    self._step_begins(game, active, Phase.MAIN1)
                    if game.game_over:
                        break
                    prev_lands = len(game.players[active].lands)
                    self._execute_main_phase(game, ai, opponent_ai)
                    if game.game_over:
                        break
                    new_lands = len(game.players[active].lands) - prev_lands
                    stats["lands_played"][active] += max(0, new_lands)
                    if game.end_turn_requested:
                        continue
                    self._activate_planeswalkers(game, ai)
                    if game.game_over:
                        break
                    self._activate_tap_abilities(game, active)
                    if game.game_over:
                        break
                    self._activate_griselbrand(game, active)
                    if game.game_over:
                        break
                    self._activate_sacrifice_abilities(game, active)

                elif step == TurnStep.BEGIN_COMBAT:
                    game.current_phase = Phase.BEGIN_COMBAT
                    _vlog(f'  [Begin Combat]')
                    _emit(KIND_PHASE, phase="BeginCombat", pidx=active)
                    for p in game.players:
                        p.mana_pool.empty()
                    self._step_begins(game, active, Phase.BEGIN_COMBAT)
                    if game.game_over:
                        break
                    self._opponent_instant_window(game, opponent_ai, ai)

                elif step == TurnStep.DECLARE_ATTACKERS:
                    game.current_phase = Phase.DECLARE_ATTACKERS
                    attackers = ai.decide_attackers(game)
                    if attackers:
                        from engine.face_down import shown_name
                        atk_names = [shown_name(a) for a in attackers]
                        _vlog(f'  [Declare Attackers] P{active+1} attacks with: {", ".join(atk_names)}')
                        atk_details = [
                            {"name": shown_name(a),
                             "p": a.power if a.power is not None else 0,
                             "t": a.toughness if a.toughness is not None else 0}
                            for a in attackers
                        ]
                        _emit(KIND_COMBAT, sub="declare_attackers",
                              pidx=active,
                              actor=game.players[active].deck_name,
                              attackers=atk_details)
                        # CR 508.1b: the attacking player (AI) chooses each
                        # attacker's defender — the player or a planeswalker.
                        _choose = getattr(ai, 'decide_attack_targets', None)
                        attack_targets = _choose(game, attackers) if _choose else {}
                        for _aid, _pw in attack_targets.items():
                            _vlog(f'  [Attack Target] {game.get_card_by_id(_aid).name}'
                                  f' attacks {_pw.name}')
                        combat_mgr.declare_attackers(game, attackers, active,
                                                     attack_targets)
                    else:
                        _vlog(f'  [Declare Attackers] P{active+1} does not attack')
                        _emit(KIND_COMBAT, sub="no_attack",
                              pidx=active,
                              actor=game.players[active].deck_name)

                elif step == TurnStep.AFTER_ATTACKERS_DECLARED:
                    if combat_mgr.attackers:
                        # Priority window after attackers declared
                        game.process_triggers()
                        self._resolve_stack_loop(game)

                elif step == TurnStep.DECLARE_BLOCKERS:
                    if combat_mgr.attackers:
                        game.current_phase = Phase.DECLARE_BLOCKERS
                        blocks = opponent_ai.decide_blockers(game, combat_mgr.attackers)
                        if blocks:
                            _vlog(f'  [Declare Blockers] P{1-active+1} blocks: (see BLOCK lines below)')
                            # Capture block assignments for the HTML.
                            block_summary = []
                            for atk, blockers in blocks.items():
                                atk_name = getattr(atk, "name", str(atk))
                                blk_names = [getattr(b, "name", str(b))
                                             for b in (blockers or [])]
                                block_summary.append({
                                    "attacker": atk_name,
                                    "blockers": blk_names,
                                })
                            _emit(KIND_COMBAT, sub="declare_blockers",
                                  pidx=opponent_idx,
                                  actor=game.players[opponent_idx].deck_name,
                                  blocks=block_summary)
                        else:
                            _vlog(f'  [Declare Blockers] P{1-active+1} does not block')
                            _emit(KIND_COMBAT, sub="no_block",
                                  pidx=opponent_idx,
                                  actor=game.players[opponent_idx].deck_name)
                        combat_mgr.declare_blockers(game, blocks)

                elif step == TurnStep.AFTER_BLOCKERS_DECLARED:
                    # CR 509.4: priority after blockers are declared —
                    # the active player's combat-trick window.
                    if combat_mgr.attackers:
                        self._combat_trick_window(game, ai, opponent_ai,
                                                  combat_mgr)
                        if game.game_over:
                            break
                        self._combat_pump_window(game, ai, opponent_ai,
                                                 combat_mgr)
                        if game.game_over:
                            break

                elif step == TurnStep.FIRST_STRIKE_DAMAGE:
                    pass  # First-strike and regular damage are both
                          # handled inside combat_mgr.resolve_combat_damage()
                          # at the COMBAT_DAMAGE step below.

                elif step == TurnStep.COMBAT_DAMAGE:
                    if combat_mgr.attackers:
                        game.current_phase = Phase.COMBAT_DAMAGE
                        pre_life = game.players[opponent_idx].life
                        combat_mgr.resolve_combat_damage(game)
                        damage = pre_life - game.players[opponent_idx].life
                        stats["damage_dealt"][active] += max(0, damage)
                        if damage > 0:
                            _vlog(f'  [Combat Damage] {damage} damage dealt → '
                                  f'P{opponent_idx+1} life: {pre_life} → {game.players[opponent_idx].life}')
                            _emit(KIND_COMBAT, sub="damage", pidx=active,
                                  actor=game.players[active].deck_name,
                                  damage=damage,
                                  defender=game.players[opponent_idx].deck_name,
                                  defender_life_before=pre_life,
                                  defender_life_after=game.players[opponent_idx].life,
                                  lethal=(game.players[opponent_idx].life <= 0))
                        if game.game_over:
                            break
                        # CR 510.3: players receive priority once combat
                        # damage is dealt, so what it put on the stack (a
                        # madness card discarded to a combat-damage
                        # trigger, CR 702.35b) resolves in this step.
                        if not game.stack.is_empty:
                            self._resolve_stack_loop(game)

                elif step == TurnStep.END_COMBAT:
                    game.current_phase = Phase.END_COMBAT
                    combat_mgr.end_combat(game)
                    _vlog(f'  [End Combat]')

                elif step == TurnStep.MAIN2:
                    game.current_phase = Phase.MAIN2
                    _vlog(f'  [Main 2]')
                    _emit(KIND_PHASE, phase="Main2", pidx=active)
                    for p in game.players:
                        p.mana_pool.empty()
                    self._execute_main_phase(game, ai, opponent_ai)
                    if game.game_over:
                        break
                    if game.end_turn_requested:
                        continue
                    self._activate_planeswalkers(game, ai)
                    if game.game_over:
                        break
                    self._activate_tap_abilities(game, active)
                    if game.game_over:
                        break
                    # Griselbrand activation in MAIN2 (in case reanimated during MAIN2)
                    self._activate_griselbrand(game, active)
                    if game.game_over:
                        break
                    stats["spells_cast"][active] += game.players[active].spells_cast_this_turn

                elif step == TurnStep.END_STEP:
                    game.current_phase = Phase.END_STEP
                    _vlog(f'  [End Step]')
                    _emit(KIND_PHASE, phase="EndStep", pidx=active)
                    self._step_begins(game, active, Phase.END_STEP)
                    if game.game_over:
                        break
                    # Sacrifice outlets convert creatures into lethal damage.
                    self._activate_lethal_damage_outlets(game, active)
                    if game.game_over:
                        break
                    # Activated artifacts: Expedition Map, Ratchet Bomb
                    self._activate_utility_artifacts(game, active)
                    # Delayed "return at the next end step" blink triggers
                    # (Phelia-style): resolve this player's scheduled returns.
                    self._process_end_step_returns(game, active)
                    # End-step instant window: opponent can cast instants/flash
                    self._end_step_instant_window(game, opponent_ai, ai)
                    if game.game_over:
                        break
                    game.end_of_turn_cleanup()
                    game.process_triggers()
                    self._resolve_stack_loop(game)

                elif step == TurnStep.CLEANUP:
                    game.current_phase = Phase.CLEANUP
                    if game.end_turn_requested:
                        # The end step (which runs the "until end of turn"
                        # expiry) was skipped by CR 723; cleanup does it.
                        game.end_of_turn_cleanup()
                        game.end_turn_requested = False
                    self._cleanup_step(game)
                    # Discard to hand size
                    p = game.players[active]
                    if len(p.hand) > 7 and getattr(game, 'verbose', False):
                        _vlog(f'  [Cleanup] P{active+1} discards to hand size 7')

            if game.game_over:
                break

            # Switch active player
            game.switch_active_player()

        # Determine result
        if game.game_over and game.winner is not None:
            winner = game.winner
            loser = 1 - winner
            win_condition = "damage"
            if game.players[loser].life > 0:
                if not game.players[loser].library:
                    win_condition = "mill"
                else:
                    win_condition = "combo"
        elif game_budget.exhausted(game):
            # The CPU safety valve fired (engine.game_budget). This is not a
            # game result at all — the game was cut off mid-play — so it is
            # labelled distinctly from a CR 104.4 draw and aggregators count
            # it instead of crediting it to either deck.
            winner = None
            loser = None
            win_condition = "aborted"
        elif game.turn_number >= game.max_turns:
            # CR 104.4 — a game that does not end with a winner is a DRAW.
            # `MAX_TURNS` is a wall-clock safety valve, not a tiebreak, so
            # hitting it decides nothing about who was winning. See
            # `adjudicate_capped_game` for why life total must not break it.
            winner = loser = adjudicate_capped_game(
                [game.players[0].life, game.players[1].life])
            win_condition = "timeout"
        else:
            winner = None
            loser = None
            win_condition = "draw"

        deck_names = [deck1_name, deck2_name]

        result = GameResult(
            winner=winner,
            winner_deck=deck_names[winner] if winner is not None else "draw",
            loser_deck=deck_names[loser] if loser is not None else "draw",
            turns=int(game.display_turn),
            winner_life=game.players[winner].life if winner is not None else 0,
            loser_life=game.players[loser].life if loser is not None else 0,
            win_condition=win_condition,
            deck1_name=deck1_name,
            deck2_name=deck2_name,
            deck1_lands_played=stats["lands_played"][0],
            deck2_lands_played=stats["lands_played"][1],
            deck1_spells_cast=stats["spells_cast"][0],
            deck2_spells_cast=stats["spells_cast"][1],
            deck1_damage_dealt=stats["damage_dealt"][0],
            deck2_damage_dealt=stats["damage_dealt"][1],
            on_play_won=(winner == first_player) if winner is not None else False,
            mulligan_count=mulligan_counts,
            game_log=game.log if verbose else [],
        )
        # Rules audit: this game's findings ride on its result (empty
        # unless MTG_RULES_AUDIT is set; the census of the two decks'
        # unmodelled keywords is recorded once per process).
        from .rules_audit import enabled as _audit_on, drain as _audit_drain
        if _audit_on():
            from .rules_audit_census import (census_template_keywords,
                                             census_unhandled_effects)
            for p in game.players:
                for zone in (p.library, p.hand, p.battlefield, p.graveyard, p.exile):
                    for c in zone:
                        census_template_keywords(c.template, game=game)
            census_unhandled_effects(game=game)
            result.audit_findings = _audit_drain()

        # Structured GAME_END — terminator for the replayer's
        # event consumer.  Includes final state so the HTML can render
        # a closing summary without tail-scanning the events list.
        _emit(
            KIND_GAME_END, game=game_number,
            winner=result.winner_deck if winner is not None else None,
            winner_idx=winner,
            turns=result.turns,
            win_condition=result.win_condition,
            life=[game.players[0].life, game.players[1].life],
        )

        return result

    def _emit_response_decision_event(
        self, opponent_ai, game: GameState, top, response
    ) -> None:
        """Emit a RESPONSE_DECISION onto the structured replay log (W0-H).

        Pure-recording hook called after every ``decide_response``.  The
        ResponseDecider records its decision context on
        ``last_decision``; we read it back and emit the event.  No-op
        when the replay log is None or the decider didn't populate
        last_decision (older/exotic code paths).

        Why the engine owns the emission (not the decider):
          • The engine already owns all other event emissions
            (game_runner._emit closure).  Centralising keeps the
            decision-emission contract in one file.
          • The decider is reused by ismcts / lookahead simulations
            that must NOT emit events into the production replay log.
        """
        log = getattr(opponent_ai, "replay_log", None)
        if log is None:
            return
        decider = getattr(opponent_ai, "_response_decider", None)
        ld = getattr(decider, "last_decision", None) if decider else None
        if ld is None:
            return
        from engine.replay_log import snapshot_state
        actor = game.players[opponent_ai.player_idx].deck_name
        log.emit_response_decision(
            actor=actor,
            pidx=opponent_ai.player_idx,
            chosen=ld.get("chosen") or {},
            alternatives=ld.get("alternatives") or [],
            stack_item=ld.get("stack_item"),
            held_counter_floor_ev=ld.get("held_counter_floor_ev"),
            state=snapshot_state(game),
            candidates_n=ld.get("candidates_n"),
        )
        # Clear so a subsequent stack item without a fresh
        # decide_response call doesn't re-emit a stale event.
        decider.last_decision = None

    def _resolve_stack_loop(self, game: GameState):
        """Resolve the stack; each resolution ends with its state-based-
        action check (`ResolutionManager.resolve_stack`, CR 704.3).

        CR 117.3b-c, 117.4: after a spell is cast and after any object
        resolves, players receive priority again; the top object resolves
        only once every player has passed. So before a spell resolves, the
        player who doesn't control it is offered a response while it is
        the top object (`_offer_priority_over_top`) -- a spell put on the
        stack while another object resolved, a response, a spell left on
        top beneath a resolved ability alike. A response is a new top
        object and is offered in turn.
        """
        from .constants import MAX_STACK_RESOLVES
        resolves = windows = 0
        while not game.stack.is_empty and resolves < MAX_STACK_RESOLVES:
            if game_budget.expired(game):
                game.stack.items.clear()
                return
            if windows < MAX_STACK_RESOLVES and \
                    self._offer_priority_over_top(game):
                windows += 1
                continue
            game.resolve_stack()
            resolves += 1
            if game.game_over:
                return

    def _cleanup_step(self, game: GameState) -> None:
        """CR 514: the cleanup step. A discard to hand size that puts
        anything on the stack (a madness trigger) gives players priority;
        once the stack is empty another cleanup step begins (CR 514.3a).
        The stack resolves through the one drain (CR 117.3b, 117.4)."""
        from .constants import MAX_STACK_RESOLVES
        for _ in range(MAX_STACK_RESOLVES):
            if game.cleanup_step() or game.game_over:
                return
            self._resolve_stack_loop(game)
            if game.game_over:
                return

    def _offer_priority_over_top(self, game: GameState) -> bool:
        """Offer the player who doesn't control the top spell a response
        while it is the top object (CR 117.3b-c), once per spell. False --
        and nothing asked -- when the top object is not a spell, its offer
        has been made, or a seat has no AI to ask."""
        top = game.stack.top
        if top is None or top.item_type is not StackItemType.SPELL \
                or top.priority_offered:
            return False
        player_ai = getattr(game.callbacks, "player_ai", None)
        caster = player_ai(top.controller) if player_ai else None
        responder = player_ai(1 - top.controller) if player_ai else None
        if caster is None or responder is None:
            return False
        self._offer_response_window(game, caster_ai=caster,
                                    responder_ai=responder)
        return True

    def _offer_response_window(self, game: GameState, caster_ai: AIPlayer,
                               responder_ai: AIPlayer) -> None:
        """Offer the responder priority over the spell on top of the stack
        (CR 117.3d) and cast whatever their `decide_response` returns.

        One owner for every cast path — the main phase and the instant
        windows (`_cast_instant_removal`) alike.  The instant windows used
        to resolve their spells without this offer, so nothing cast at
        begin-combat or end-step could ever be countered, however many
        counters the active player held with mana open (2026-09-08).

        A responder a rule effect restricts to sorcery timing (CR 101.2,
        307.1; `rules_query.sorcery_speed_only`) has no window here.
        """
        if game.stack.is_empty:
            return
        top = game.stack.top
        if not top:
            return
        # CR 117.3b-c: the responder holds priority over this object now,
        # whether or not a rule lets it cast anything.
        top.priority_offered = True
        # The one read path: a responder restricted to sorcery timing has
        # no window while a spell is on the stack.
        from . import rules_query
        if rules_query.sorcery_speed_only(game, responder_ai.player_idx):
            return
        response = responder_ai.decide_response(game, top)
        # Emit RESPONSE_DECISION onto the structured replay log (W0-H).
        # The decider stores its decision context on `last_decision`; we
        # read it here and emit so the engine remains the single owner
        # of replay-event emission.
        self._emit_response_decision_event(responder_ai, game, top, response)
        if response:
            resp_card, resp_targets = response
            if getattr(game, 'verbose', False):
                game.log.append(f'    [Priority] P{responder_ai.player_idx+1} responds with {resp_card.name}')
            game.cast_spell(responder_ai.player_idx, resp_card, resp_targets)
            if hasattr(caster_ai, 'bhi'):
                caster_ai.bhi.observe_spell_cast(
                    game, getattr(resp_card.template, 'tags', set()))
        else:
            if getattr(game, 'verbose', False):
                game.log.append(f'    [Priority] P{responder_ai.player_idx+1} passes (no response)')
            if hasattr(caster_ai, 'bhi'):
                responder = game.players[responder_ai.player_idx]
                responder_mana = len(responder.untapped_lands) + responder.mana_pool.total()
                spell_template = top.source.template if top.source else None
                caster_ai.bhi.observe_priority_pass(
                    game,
                    spell_on_stack=True,
                    spell_is_creature=spell_template.is_creature if spell_template else False,
                    opp_mana_available=responder_mana)

    @staticmethod
    def _step_begins(game: GameState, active: int, step: Phase) -> None:
        """CR 603.2: as a step of `active`'s turn begins, the printed "at
        the beginning of <step>" abilities trigger (the clock's STEP_BEGINS
        subscribers; the step carrier, unit BT)."""
        from engine.turn_clock import Clock, ClockEvent, emit
        emit(game, ClockEvent(Clock.STEP_BEGINS, active, step=step.value))
        # CR 704.3: then the active player would receive priority, so
        # state-based actions are checked -- the step's turn-based actions
        # (the draw step's draw and its triggers) and its triggers included.
        game.check_state_based_actions()

    def _combat_trick_window(self, game: GameState, active_ai: AIPlayer,
                             opponent_ai: AIPlayer, combat_mgr,
                             max_tricks: int = 3) -> None:
        """CR 509.4: after blockers are declared the active player receives
        priority.  Offer their `decide_combat_trick` the declared
        assignments and cast what it returns; the defending player is
        offered a response to each cast (CR 117.3d) and the stack resolves
        before combat damage.

        This step was `pass` — no player ever held priority after blocks,
        so a pump could only be cast in a main phase, where it is worth
        nothing (2026-09-08, Prowess replays).

        An active player a rule effect restricts to sorcery timing (CR
        101.2, 307.1) casts nothing in combat.
        """
        if game.game_over or not combat_mgr.attackers:
            return
        from . import rules_query
        if rules_query.sorcery_speed_only(game, active_ai.player_idx):
            return
        decide = getattr(active_ai, 'decide_combat_trick', None)
        if decide is None:
            return
        for _ in range(max_tricks):
            decision = decide(game, combat_mgr)
            if not decision:
                break
            card, targets = decision
            if getattr(game, 'verbose', False):
                game.log.append(
                    f'  [After Blockers] P{active_ai.player_idx+1} casts '
                    f'{card.name}')
            if not game.cast_spell(active_ai.player_idx, card, targets):
                break
            if hasattr(opponent_ai, 'bhi'):
                opponent_ai.bhi.observe_spell_cast(
                    game, getattr(card.template, 'tags', set()))
            self._offer_response_window(game, caster_ai=active_ai,
                                        responder_ai=opponent_ai)
            self._resolve_stack_loop(game)
            if game.game_over:
                return

    def _combat_pump_window(self, game: GameState, active_ai: AIPlayer,
                            defending_ai: AIPlayer, combat_mgr) -> None:
        """CR 509.4, 602.2: after blockers are declared, the active player
        and then the defending player hold priority before combat damage,
        and either may activate abilities. A player holding priority is
        asked for one of its creatures' own pumps (`decide_combat_pump`),
        activated through the activation owner and resolved before damage.
        After it resolves the active player receives priority again (CR
        117.3b), and the step ends when both pass in succession (CR
        117.4). The defending player had no window at all: a blocker's own
        pump was never activated (docs/diagnostics/
        2026-10-14_dimir_midrange_root_cause.md, subsystem 2).

        The offer is recorded on the game for the combat-damage audit
        (`509.4/priority_after_blockers`). A player a rule effect restricts
        to sorcery timing (CR 101.2, 307.1) activates nothing here."""
        from .constants import MAX_STACK_RESOLVES
        if game.game_over or not combat_mgr.attackers:
            return
        players = (active_ai, defending_ai)
        for player_ai in players:
            game.after_blockers_offered.add(player_ai.player_idx)
        holder, passed = 0, 0
        # Each activation pays its cost; the bound is the stack-loop safety
        # bound, never reached by a paying player.
        for _ in range(MAX_STACK_RESOLVES):
            if passed == len(players):
                return
            if self._activate_combat_pump(game, players[holder], combat_mgr):
                if game.game_over:
                    return
                holder, passed = 0, 0               # CR 117.3b
            else:
                holder, passed = (holder + 1) % len(players), passed + 1

    def _activate_combat_pump(self, game: GameState, player_ai: AIPlayer,
                              combat_mgr) -> bool:
        """One pump the player holding priority chooses, activated and
        resolved; False when it passes."""
        from . import rules_query
        from .activation import ActivationManager
        idx = player_ai.player_idx
        decide = getattr(player_ai, 'decide_combat_pump', None)
        if decide is None or rules_query.sorcery_speed_only(game, idx):
            return False
        decision = decide(game, combat_mgr)
        if not decision:
            return False
        perm, ability = decision
        if not ActivationManager.can_activate(game, idx, perm, ability) \
                or not ActivationManager.activate(game, idx, perm, ability):
            return False
        self._resolve_stack_loop(game)
        return True

    def _opponent_instant_window(self, game: GameState, opponent_ai: AIPlayer,
                                   active_ai: AIPlayer):
        """Give the opponent a window to cast instant-speed spells before combat.
        
        Pre-combat is the best time to remove creatures with haste or
        high-value attackers before they deal damage.
        """
        self._cast_instant_removal(game, opponent_ai, active_ai,
                                   context="pre_combat", max_instants=3)

    def _end_step_instant_window(self, game: GameState, opponent_ai: AIPlayer,
                                  active_ai: AIPlayer):
        """Give the opponent a window to cast instant-speed spells at end of turn.
        
        End step is ideal for:
        - Removal that we held up mana for during the turn
        - Flash creatures (Endurance, Solitude evoke, etc.)
        - Using mana efficiently before it empties
        """
        self._cast_instant_removal(game, opponent_ai, active_ai,
                                   context="end_step", max_instants=3)

    def _cast_instant_removal(self, game: GameState, opponent_ai: AIPlayer,
                               active_ai: AIPlayer, context: str = "pre_combat",
                               max_instants: int = 3):
        """Unified instant-speed interaction window.

        Uses threat assessment to decide which creatures to remove and
        whether to spend resources now or hold them.

        v2: Fixed bug where active_player.creatures was checked instead of
        the active player's board. Now properly evaluates the active player's
        creatures as threats to remove. Lowered thresholds so removal fires
        more aggressively against value engines and early threats.

        A player a rule effect restricts to sorcery timing (CR 101.2,
        307.1) casts nothing in this window; every other restriction is
        `can_cast`'s, through the same read path (`rules_query`).
        """
        from ai.evaluator import _permanent_value

        opponent_idx = opponent_ai.player_idx
        opponent = game.players[opponent_idx]  # the player holding removal
        active_player = game.players[active_ai.player_idx]  # the player whose turn it is
        from . import rules_query
        if rules_query.sorcery_speed_only(game, opponent_idx):
            return

        cast_count = 0

        # Sort hand by removal priority: prioritize cheap efficient removal
        instant_removal = []
        flash_creatures = []
        evoke_creatures = []
        from ai.effective_cmc import counter_on_cast
        for card in list(opponent.hand):
            if not game.can_cast(opponent_idx, card):
                continue
            # A spell a cast-triggered counter counters on cast (the
            # engine's own predicate, under what the cast's route spends:
            # an evoke that exiles a card spends no mana) is not worth
            # casting here either.
            if counter_on_cast(card, game=game,
                               player_idx=opponent_idx) is not None:
                continue
            if card.template.is_instant or card.template.has_flash:
                if "removal" in card.template.tags:
                    instant_removal.append(card)
                    # Flash creatures with removal (e.g. Bowmasters) are also
                    # valuable as bodies — add to flash_creatures as fallback
                    # in case removal targeting fails
                    if card.template.is_creature and card.template.has_flash:
                        flash_creatures.append(card)
                elif card.template.is_creature and card.template.has_flash:
                    flash_creatures.append(card)
            # Evoke grants no flash (CR 702.74a): an evoke creature that
            # prints Flash is listed above, one that does not is no
            # instant-speed play.

        # Assess threat level of the ACTIVE player's board (the one we want to remove)
        if active_player.creatures:
            threat_values = [
                (c, _permanent_value(c, active_player, game, active_ai.player_idx))
                for c in active_player.creatures
            ]
            threat_values.sort(key=lambda tv: tv[1], reverse=True)
            max_threat = threat_values[0][1]
            total_threat = sum(tv[1] for tv in threat_values)
        else:
            max_threat = 0
            total_threat = 0

        # Threat thresholds — much more aggressive than v1
        # Pre-combat: remove creatures that are about to attack (lower threshold)
        # End-step: use remaining mana on value engines
        if context == "pre_combat":
            threat_threshold = 2.0  # was 3.0 — now catches 2-power creatures with keywords
        else:
            threat_threshold = 2.5  # was 4.0 — now catches value engines at end step

        # Additional urgency: if total board threat is high, lower threshold further
        if total_threat >= 15.0:
            threat_threshold = max(1.0, threat_threshold - 1.0)

        # Cast removal on high-threat targets
        if max_threat >= threat_threshold and instant_removal:
            # Sort removal: prefer cheap removal for expensive threats (tempo)
            instant_removal.sort(key=lambda c: c.template.cmc or 0)

            for card in instant_removal:
                if cast_count >= max_instants:
                    break
                if not active_player.creatures:
                    break
                if not game.can_cast(opponent_idx, card):
                    continue

                # Choose the highest-threat target
                targets = opponent_ai._choose_targets(game, card)
                if targets:
                    success = game.cast_spell(opponent_idx, card, targets)
                    if success:
                        # The active player gets priority over it
                        # (CR 117.3d) — this window is not exempt.
                        self._offer_response_window(
                            game, caster_ai=opponent_ai, responder_ai=active_ai)
                        self._resolve_stack_loop(game)
                        if game.game_over:
                            return
                        cast_count += 1

        # End-step only: flash creatures — WHICH one (if any) is the AI's
        # decision (`decide_flash_deploy`: legend rule, positive EV). The
        # engine used to cast every castable one, a second copy of a
        # legendary creature into its own legend rule included.
        decide = getattr(opponent_ai, 'decide_flash_deploy', None)
        if (context == "end_step" and flash_creatures and cast_count < max_instants
                and decide is not None):
            while cast_count < max_instants:
                candidates = [c for c in flash_creatures
                              if c.zone == "hand" and game.can_cast(opponent_idx, c)]
                if not candidates:
                    break
                card = decide(game, candidates)
                if card is None or card not in candidates:
                    break
                success = game.cast_spell(opponent_idx, card, [])
                if not success:
                    break
                if success:
                    self._offer_response_window(
                        game, caster_ai=opponent_ai, responder_ai=active_ai)
                    self._resolve_stack_loop(game)
                    if game.game_over:
                        return
                    cast_count += 1

    def _execute_main_phase(self, game: GameState, ai: AIPlayer,
                             opponent_ai: AIPlayer):
        """Execute a main phase with priority-based stack interaction.
        """
        if game_budget.expired(game):
            return
        # Per CR 117.3a: Active player receives priority at the beginning
        # of the main phase. They can play lands, cast spells, or pass.
        # After each spell, opponent gets a response window (CR 117.3d).
        # Both must pass for the stack to resolve (CR 117.4).
        # Auto-fire imprint-copy artifacts at sorcery speed (moved out
        # of the pre-draw upkeep — see
        # _process_imprint_copy_activations for the CR rationale).
        self._process_imprint_copy_activations(game, ai.player_idx)
        if game.game_over:
            return
        # Combo decks (Storm, Living End) need to chain many spells in one turn.
        # Storm: 10+ rituals + cantrips + finisher = 15-25 actions
        # Living End: cycling + cascade = 5-10 actions
        # Combo decks may chain many spells per turn (storm, cascade).
        from ai.constants import MAX_ACTIONS_COMBO, MAX_ACTIONS_NORMAL
        from ai.strategy_profile import DECK_ARCHETYPES, ArchetypeStrategy
        deck_name = game.players[ai.player_idx].deck_name
        arch = DECK_ARCHETYPES.get(deck_name)
        is_combo = arch == ArchetypeStrategy.COMBO if arch else False
        max_actions = MAX_ACTIONS_COMBO if is_combo else MAX_ACTIONS_NORMAL
        actions = 0
        # Cards whose cast_spell REFUSED after can_cast green-lit them
        # (evoke pitch-value veto, flashback/reanimation gate, color/X
        # mismatch). Excluding them and re-planning — instead of retrying the
        # same top pick and ending the phase — is what lets a deck keep
        # developing when its best play is momentarily un-executable.
        _excluded: set = set()
        _excluded_activations: set = set()

        while actions < max_actions and not game.game_over:
            if game_budget.expired(game):
                return
            if game.end_turn_requested:
                return  # CR 723: the turn has ended
            decision = ai.decide_main_phase(
                game, excluded_cards=_excluded,
                excluded_activations=_excluded_activations)
            if decision is None:
                break

            action, card, targets = decision

            # Structured PLAY event — fired BEFORE the engine applies
            # the play so the consumer sees `chosen.card` in the
            # preceding DECISION event resolve to a concrete PLAY in
            # the next event (no off-by-one when a cast_spell fails).
            rlog = getattr(ai, "replay_log", None)
            if rlog is not None:
                from engine.replay_log import KIND_PLAY as _KIND_PLAY
                tgt_names = []
                for t in (targets or []):
                    n = getattr(t, "name", None)
                    tgt_names.append(n if n else f"id:{t}")
                rlog.emit(
                    _KIND_PLAY,
                    pidx=ai.player_idx,
                    actor=game.players[ai.player_idx].deck_name,
                    action=action,
                    card=getattr(card, "name", None),
                    targets=tgt_names,
                )

            if action == "play_land":
                played_from = card.zone
                game.play_land(ai.player_idx, card)
                if card.zone == played_from:
                    # The land play was refused (no land play left, or the
                    # permission to play it from exile is gone): exclude it
                    # and re-plan, as a refused cast is.
                    _excluded.add(card.instance_id)
                    actions += 1
                    continue
            elif action == "cycle":
                # Cycling is an activated ability (CR 702.29a, 602.2): it
                # and any trigger its cost set off (a cycled madness card,
                # CR 702.35b) resolve before the next decision, as the
                # activate arm's do (CR 117.3b, 117.4).
                if game.activate_cycling(ai.player_idx, card):
                    self._resolve_stack_loop(game)
            elif action == "suspend":
                game.suspend_card(ai.player_idx, card)
            elif action == "plot":
                game.plot_card(ai.player_idx, card)
            elif action == "cast_plotted":
                # A plotted card's cast is a cast (CR 702.170d): the
                # opponent is offered it and the stack resolves before the
                # next decision, exactly as in the cast arm (CR 117.3c-d,
                # 117.4).
                if game.cast_plotted(ai.player_idx, card, targets):
                    self._offer_response_window(game, caster_ai=ai,
                                                responder_ai=opponent_ai)
                    self._resolve_stack_loop(game)
            elif action == "equip":
                # targets[0] = creature instance_id to equip to
                if targets:
                    creature = game.get_card_by_id(targets[0])
                    if creature:
                        game.equip_creature(ai.player_idx, card, creature)
            elif action == "activate":
                # Generic activated ability (CR 602). The AI chose it; the
                # engine validates, pays, and stacks it.
                from .activation import ActivationManager
                _idx = getattr(ai, "_last_activation_ability_index", None)
                _abilities = getattr(card.template, "activated_abilities",
                                     None) or []
                _ab = (_abilities[_idx]
                       if _idx is not None and _idx < len(_abilities) else None)
                _ok = False
                if _ab is not None and ActivationManager.can_activate(
                        game, ai.player_idx, card, _ab):
                    _ok = ActivationManager.activate(
                        game, ai.player_idx, card, _ab, targets)
                if not _ok:
                    # Exclude and re-plan rather than ending the phase. A
                    # missing index excludes every ability on the permanent.
                    if _idx is None:
                        for _i in range(len(_abilities)):
                            _excluded_activations.add((card.instance_id, _i))
                    else:
                        _excluded_activations.add((card.instance_id, _idx))
                    actions += 1
                    continue
                # Drain the stack before the next decision, exactly as the
                # cast arm does. Without this the ability sits on the stack
                # unresolved and the next decision is made against a board
                # that has not yet changed.
                self._resolve_stack_loop(game)
            elif action == "activate_ability":
                # Activated win-condition line (land animation) — the
                # AI chose it in the ACTIVATION region; the engine only
                # validates and executes (Track H). A rejected
                # activation ends the phase rather than re-looping on
                # the same play.
                if not game.animate_land(ai.player_idx, card):
                    break
            elif action == "cast_spell":
                # Tag with current goal and card role for detailed logging
                if getattr(game, 'verbose', False) and hasattr(ai, 'goal_engine') and ai.goal_engine:
                    ge = ai.goal_engine
                    gp = ge.gameplan
                    goal_name = gp.goals[ge.current_goal_idx].goal_type.value if gp and gp.goals and ge.current_goal_idx < len(gp.goals) else '?'
                    card_role = None
                    if gp and gp.goals and ge.current_goal_idx < len(gp.goals):
                        for role, names in gp.goals[ge.current_goal_idx].card_roles.items():
                            if card.name in names:
                                card_role = role
                                break
                    role_str = f' [{card_role}]' if card_role else ''
                    game.log.append(f'    → Goal: {goal_name}{role_str}')
                # Log target reasoning if available
                if getattr(game, 'verbose', False):
                    _tgt = getattr(ai, '_last_played_target_reason', '')
                    if _tgt:
                        game.log.append(f'    [Target] {_tgt}')
                        ai._last_played_target_reason = ''
                success = game.cast_spell(ai.player_idx, card, targets)
                if not success:
                    # can_cast green-lit a play that cast_spell refused.
                    # Exclude it and re-plan within this phase rather than
                    # ending development. `decide_main_phase(excluded_cards)`
                    # returns None once no non-excluded play remains, so the
                    # loop terminates; `actions` bounds it regardless.
                    _excluded.add(card.instance_id)
                    actions += 1
                    continue
                if success:
                    # Opponent gets priority to respond (CR 117.3d).
                    self._offer_response_window(game, caster_ai=ai,
                                                responder_ai=opponent_ai)

                    # Both passed — resolve stack (CR 117.4)
                    self._resolve_stack_loop(game)

            actions += 1
            game.check_state_based_actions()
            if game.game_over:
                return

    def _activate_planeswalkers(self, game: GameState, ai: AIPlayer):
        """Activate planeswalker loyalty abilities for the active player."""
        active = ai.player_idx
        player = game.players[active]
        opponent = 1 - active

        # CR 606.3: every permanent with a loyalty ability, whatever its
        # types are now.
        from .planeswalker_manager import PlaneswalkerManager as _PWM
        for pw in _PWM.loyalty_permanents(player):
            if pw.entered_battlefield_this_turn and pw.loyalty_counters <= 0:
                continue

            # Planeswalkers can only activate ONE loyalty ability per turn
            if pw.instance_id in ai._pw_activated_this_turn:
                continue

            pw_name = pw.template.name
            # Engine legality first, AI choice second: an ability whose
            # printed effect the resolver cannot execute is refused
            # before any loyalty is paid, so it must not be OFFERED
            # either — otherwise the AI spends the walker's one
            # activation per turn on a line that will be refused. The
            # lines are the typed ones of the face currently up.
            from .planeswalker_manager import PlaneswalkerManager
            resolvable = PlaneswalkerManager.resolvable_ability_slots(pw, game)
            pw_data = {k: v for k, v in PlaneswalkerManager.loyalty_abilities(pw).items()
                       if k in resolvable}
            if not pw_data:
                continue  # nothing this engine can execute
            opp = game.players[opponent]

            ability_type = self._choose_pw_ability(pw, pw_name, pw_data, player, opp, game)

            # CR 606.3 — activation is optional. The AI declines (holds the
            # walker) rather than spend loyalty on a whiff by returning the
            # PW_DECLINE sentinel; it is never a resolvable slot, so the guard
            # below also catches it, but check it explicitly for clarity.
            from ai.pw_ability import PW_DECLINE
            if ability_type == PW_DECLINE:
                continue

            # The chooser falls back to a fixed slot name when nothing it
            # was offered is currently AFFORDABLE (a minus below its
            # loyalty cost). Validate its answer against the resolvable
            # set rather than trusting it: an unexecutable line must
            # never reach activation, and burning the walker's one
            # activation per turn on a refusal is the same defect one
            # step later.
            if ability_type not in resolvable:
                continue

            game.activate_planeswalker(active, pw, ability_type)
            ai._pw_activated_this_turn.add(pw.instance_id)
            game.check_state_based_actions()
            if game.game_over:
                return

    def _choose_pw_ability(self, pw, pw_name, pw_data, player, opp, game):
        """Choose the best planeswalker ability to activate.

        E3 layering fix (2026-07-05 probe): the ranking is a strategic
        decision and lives in the AI layer — `ai/pw_ability.py::
        choose_pw_ability`.  The engine only delegates here and then
        enforces loyalty legality in `game.activate_planeswalker`.
        `pw_name` is retained in the signature for call-site
        compatibility; the chooser values the typed lines and does not
        consume it.
        """
        from ai.pw_ability import choose_pw_ability
        player_idx = game.players.index(player)
        return choose_pw_ability(pw, pw_data, player, opp, game,
                                 player_idx=player_idx)

    def _activate_pay_life_draw(self, game: GameState, active: int):
        """Activate pay-life-draw abilities on creatures (e.g., Griselbrand).
        Detected from the 'pay_life_draw' and 'pay_life_cost_N' tags parsed
        from oracle text. Draws aggressively since these creatures are often
        temporary (e.g., Goryo's Vengeance exiles at end of turn)."""
        player = game.players[active]
        for creature in player.creatures:
            if "pay_life_draw" not in creature.template.tags:
                continue
            # CRITICAL FIX: Street Wraith and other cycling creatures have
            # pay_life_draw tagged from their cycling cost, but cycling only
            # works from hand, NOT from the battlefield. Skip creatures whose
            # pay-life-draw comes from cycling (they have the 'cycling' tag).
            if "cycling" in creature.template.tags:
                continue
            # Extract life cost from tags (e.g., 'pay_life_cost_7' -> 7)
            life_cost = 7  # default
            for tag in creature.template.tags:
                if tag.startswith("pay_life_cost_"):
                    try:
                        life_cost = int(tag.split("_")[-1])
                    except ValueError:
                        pass
                    break
            # Extract draw count from tags (e.g., 'pay_life_draw_count_7' -> 7)
            draw_count = 1  # default: most pay-life-draw abilities draw 1
            for tag in creature.template.tags:
                if tag.startswith("pay_life_draw_count_"):
                    try:
                        draw_count = int(tag.split("_")[-1])
                    except ValueError:
                        pass
                    break
            # Smart draw: consider opponent's board when deciding how aggressively to draw.
            # Griselbrand is often temporary (Goryo's exiles at EOT), so we want to draw
            # enough cards to find protection/combo pieces, but not suicide.
            # Survival threshold: what the opponent deals NEXT turn
            # (their board untaps + one average deployment) — the
            # M4-spec clock primitive.  Probe s60110: the old
            # current-power+buffer guard allowed 20→6 into a
            # developing aggro board that hit for 8; the guard also
            # checked life BEFORE paying, so it could end far below
            # its own threshold.  The loop below tests POST-payment
            # life instead.
            from ai.clock import opp_one_turn_damage
            opp_threat = opp_one_turn_damage(game, active)
            # GV2-6: Lifelink on the source creature offsets the pay-life cost
            # when the creature will attack this turn. Detect lifelink from the
            # canonical keyword set (template|temp — respects Humility etc).
            # If the creature will attack (untapped AND no summoning sickness),
            # the lifelink combat damage will restore `creature_power` life.
            # Drop the safety threshold by `creature_power`, but only if the
            # controller has enough life to survive the payment itself
            # (life > life_cost) — the creature must actually connect.
            from engine.cards import Keyword as _Keyword
            creature_power = creature.power or 0
            has_lifelink = _Keyword.LIFELINK in creature.keywords
            will_attack = (
                (not creature.tapped)
                and (not creature.has_summoning_sickness)
            )
            lifelink_offset = 0
            if (has_lifelink and will_attack
                    and creature_power > 0
                    and player.life > life_cost):
                # Lifelink restores `creature_power` life post-combat:
                # the survival test uses the PROJECTED post-combat
                # life (life - cost + power) rather than lowering the
                # threshold — same GV2-6 semantics, unified into one
                # formula.
                lifelink_offset = creature_power
            max_activations = 3  # Griselbrand typically activates 1-2 times
            activations = 0
            # CR 514.1 hand-cap gate: activating while the hand is
            # already at MAX_HAND_SIZE pays life for cards that are
            # discarded at cleanup — pure life loss.  The prior bound
            # (14) allowed a second draw-7 into a full hand; see RC-4
            # in docs/diagnostics/2026-07-05_goryos_field_13pct_root_cause.md
            # and tests/test_pay_life_draw_respects_hand_cap.py.
            from engine.constants import MAX_HAND_SIZE
            # Pay-life guard (PR #459): draw only while the POST-payment
            # life (minus cost, plus lifelink combat offset) still clears
            # the opponent's one-turn clock — the M4-spec primitive
            # `opp_one_turn_damage` — and the payment itself is survivable.
            # The two guards are orthogonal: the clock test bounds life,
            # the MAX_HAND_SIZE test (RC-4, superseding the old `< 14`)
            # bounds cleanup-discard waste.
            while ((player.life - life_cost + lifelink_offset) > opp_threat
                   and player.life > life_cost
                   and len(player.hand) < MAX_HAND_SIZE
                   and activations < max_activations):
                player.life -= life_cost
                game.draw_cards(active, draw_count)
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"{creature.name}: pay {life_cost} life, draw {draw_count}")
                activations += 1
                if game.game_over:
                    return
            break  # only activate one such creature per call

    def _process_rebound_recasts(self, game: GameState, active: int, ai):
        """Offer each pending rebound recast at its controller's upkeep.

        CR 702.88b: "at the beginning of your next upkeep, you MAY cast
        that card from exile without paying its mana cost." Three gates,
        in rules order:

          1. *Legality* (engine): a spell whose only legal targets do
             not exist is not cast — a blink with no creature to return,
             a targeted removal spell with nothing to remove.
          2. *Choice* (AI): `EVPlayer.decide_optional_recast` answers the
             "may" — the engine never decides a strategic option.
          3. *Opportunity* (engine): the window is the beginning of THIS
             upkeep only. Whether taken, refused, or targetless, the
             card leaves the pending queue and stays in exile; it is not
             re-offered on later upkeeps.

        Extracted from the inline upkeep block so the decision seam is
        testable and so declining leaves the card in exile instead of
        dropping it out of every zone.
        """
        pending = getattr(game, '_rebound_cards', None)
        if not pending:
            return
        player = game.players[active]
        opponent = game.players[1 - active]
        for rc in [c for c in pending
                   if getattr(c, '_rebound_controller', -1) == active]:
            pending.remove(rc)
            tags = getattr(rc.template, 'tags', set())
            if ('blink' in tags and not player.creatures) or (
                    'removal' in tags and 'board_wipe' not in tags
                    and not opponent.creatures):
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"Rebound {rc.name} skipped (no valid target)")
                continue
            if ai is not None and hasattr(ai, 'decide_optional_recast'):
                if not ai.decide_optional_recast(game, rc):
                    game.log.append(
                        f"T{game.display_turn} P{active+1}: "
                        f"Rebound {rc.name} declined (CR 702.88b)")
                    continue
            from .cast_manager import CastManager
            if not CastManager.free_cast_allowed(game, active, rc.template):
                # CR 702.88a: a rebound card not cast stays exiled.
                game.log.append(
                    f"T{game.display_turn} P{active+1}: Rebound {rc.name} "
                    f"cannot be cast now; it stays exiled")
                continue
            if rc in player.exile:
                player.exile.remove(rc)
            rc._free_cast_opportunity = True  # rebound: free cast
            game.cast_spell(active, rc, free_cast=True)
            game.log.append(f"T{game.display_turn} P{active+1}: "
                            f"Rebound {rc.name}")
            # Each rebound card's trigger casts it, and that spell resolves
            # before the next card's trigger does (CR 603.3b, 117.4).
            self._resolve_stack_loop(game)
            if game.game_over:
                return

    def _process_saga_chapters(self, game: GameState, active: int):
        """Add this turn's lore counters and fire the chapters they reach.

        CR 714.2: the first counter (and chapter I) come with the entry
        itself (`engine/saga.py::saga_enters`, reached from the ETB
        fan-out); each later counter is added as the controller's
        precombat main phase begins — the runner calls this at the start
        of MAIN1.  Chapter shapes (see engine/oracle_parser.py):

        * Ability grants ('This Saga gains "<cost>: <effect>"') attach
          the quoted activated ability to the permanent — the effect is
          NOT auto-executed; `_activate_tap_abilities` fires it when the
          controller pays the printed cost.
        * Plain one-shot chapter effects auto-execute as before
          (final-chapter artifact tutor, loot, transform patterns).
        """
        from engine.oracle_parser import (
            parse_saga_chapters, extract_granted_ability)
        from engine.saga import LORE_COUNTER, is_saga, saga_enters
        player = game.players[active]
        sagas_to_sacrifice = []
        sagas_to_transform = []
        for card in list(player.battlefield):
            if not is_saga(card):
                continue
            if not hasattr(card, 'other_counters') or card.other_counters is None:
                card.other_counters = {}
            chapters = parse_saga_chapters(card.template.oracle_text or '')
            final_chapter = max(chapters) if chapters else 3
            lore = card.other_counters.get(LORE_COUNTER, 0)
            if lore == 0:
                # Reached the battlefield outside the ETB fan-out (a
                # fixture append): give it the entry counter + chapter I
                # now and let the next main phase advance it.
                saga_enters(game, card, active)
                continue
            lore += 1
            card.other_counters[LORE_COUNTER] = lore

            if lore >= final_chapter and card.granted_abilities:
                # CR 603.3 / 714.4: the final chapter's ability is on the
                # stack and the Saga is still on the battlefield; its
                # controller holds priority and may activate what the
                # earlier chapters granted before the sacrifice.
                self._activate_granted_token_ability(game, active, card)

            card_oracle = (card.template.oracle_text or '').lower()

            # --- Ability-grant chapters (generic, any saga) ---
            # The chapter grants a quoted activated ability instead of
            # doing something now. Attach it; do NOT execute the effect.
            chapter_text = chapters.get(lore) if lore <= final_chapter else None
            granted = extract_granted_ability(chapter_text)
            if granted is not None:
                card.granted_abilities.append(granted)
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"{card.name} Ch.{lore}: gains \"{granted}\"")
                if lore >= final_chapter:
                    # CR 714.4: sacrifice after the final chapter resolves.
                    sagas_to_sacrifice.append(card)
                continue

            # --- Final-chapter artifact tutor (Urza's Saga Ch.III shape) ---
            if 'search your library for an artifact card' in card_oracle:
                if lore >= final_chapter:
                    # Engine narrows the library to rule-legal targets;
                    # callback picks the best one for the current state.
                    eligible = _saga_iii_eligible_targets(game, active)
                    best = game.callbacks.choose_artifact_tutor_target(
                        game, active, eligible=eligible,
                    )
                    if best:
                        # Through the zone funnel (CR 400.7: a new object),
                        # then the one enter owner (CR 603.6a: its enter
                        # abilities trigger), as every other entry does.
                        if not game.zone_mgr.move_card(
                                game, best, "library", "battlefield",
                                controller_override=active):
                            sagas_to_sacrifice.append(card)
                            continue
                        best._game_state = game
                        game.log.append(f"T{game.display_turn} P{active+1}: "
                                        f"{card.name} tutors {best.name}")
                        game._handle_permanent_etb(best, active)
                        from .card_effects import audit_enter_ran
                        audit_enter_ran(game, best)
                    sagas_to_sacrifice.append(card)

            # --- Fable of the Mirror-Breaker (loot + transform) ---
            # Detected by Ch.II discard/draw-that-many clause; distinct
            # from the Roku transform pattern.
            elif ('discard' in card_oracle and 'draw that many' in card_oracle):
                if lore == 2:
                    # Ch.II: discard up to 2, draw that many
                    hand_size = len(player.hand)
                    to_discard = min(2, hand_size)
                    if to_discard > 0:
                        game._force_discard(active, to_discard, self_discard=True)
                        drawn = game.draw_cards(active, to_discard)
                        names = ", ".join(c.name for c in drawn) if drawn else "0 drawn"
                        game.log.append(f"T{game.display_turn} P{active+1}: "
                                        f"{card.name} Ch.II: loot {to_discard} "
                                        f"(drew: {names})")
                elif lore >= 3:
                    # Ch.III: exile Saga, return transformed (Reflection of
                    # Kiki-Jiki — copy ability handled by activated-ability
                    # dispatch in Phase E when applicable).
                    game.log.append(f"T{game.display_turn} P{active+1}: "
                                    f"{card.name} Ch.III: transforming into "
                                    f"Reflection of Kiki-Jiki")
                    from engine.oracle_resolver import _transform_permanent
                    _transform_permanent(game, card, active,
                                         returns_as_new_object=True)

            # --- Transform sagas (Legend of Roku pattern) ---
            elif 'transform' in card_oracle or 'return it to the battlefield transformed' in card_oracle:
                if lore == 2:
                    # Chapter II: add one mana (create Treasure as proxy)
                    game.create_token(active, "treasure", count=1)
                    game.log.append(f"T{game.display_turn} P{active+1}: "
                                    f"{card.name} Ch.II: adds mana (Treasure)")
                elif lore >= 3:
                    # Chapter III: exile saga, return transformed as creature
                    # Parse back face P/T from oracle (firebending N → N/N)
                    sagas_to_transform.append(card)

        for saga in sagas_to_sacrifice:
            if saga in player.battlefield:
                saga.granted_abilities.clear()  # grants end with the permanent
                game.zone_mgr.move_card(game, saga, "battlefield",
                                        "graveyard")
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"Sacrifice {saga.name} (final chapter)")

        for saga in sagas_to_transform:
            if saga in player.battlefield:
                # CR 714.2b, 712, 400.7: "exile this Saga, then return it to
                # the battlefield transformed" -- through the zone funnel, a
                # new object with its back face up (the one owner of the
                # shape, as the reflection branch above uses).
                from engine.oracle_resolver import _transform_permanent
                saga.granted_abilities.clear()  # grants end with the permanent
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"{saga.name} Ch.III: exiled and returned "
                                f"transformed")
                _transform_permanent(game, saga, active,
                                     returns_as_new_object=True)

    # Backward-compatible alias
    def _activate_griselbrand(self, game: GameState, active: int):
        return self._activate_pay_life_draw(game, active)

    def _process_upkeep_activations(self, game: GameState, active: int):
        """Pre-draw upkeep pass for generic auto-fired activated
        abilities.

        Imprint-copy artifacts (Isochron Scepter pattern) moved to
        `_process_imprint_copy_activations`, fired from the main
        phase: a pre-draw upkeep cast was both bad timing and, for
        target-requiring imprints, an illegal cast into an empty
        stack (CR 601.2c). Nothing else currently fires here; the
        hook stays so future genuinely-upkeep abilities have a home.
        """
        return

    def _process_imprint_copy_activations(self, game: GameState,
                                          active: int,
                                          timing: str = "own_main"):
        """Fire 'imprint + you may copy' artifacts at a main phase.

        Generic mechanic (oracle-driven, no card names):
        - The activation casts a COPY of the imprinted card; the
          imprinted card stays in exile with its link intact, so the
          lock is reusable (CR 707.10a).
        - The copy is never cast without a legal target for every
          non-optional requirement (CR 601.2c) — a counter-pattern
          imprint simply does not auto-fire into an empty stack.
        - The {2} cost goes through the real payment solver.
        - The cast copy is a spell on the stack like any other: it
          resolves through the one drain, which offers it to the other
          player first (CR 117.3c, 117.4).
        - The resolved copy ceases to exist (handled in
          spell_resolution via `_is_spell_copy`), it never enters
          the graveyard.
        """
        from .mana import ManaCost
        from .target_solver import parse as _parse_targets
        from .target_solver import has_legal_target_for_spell

        player = game.players[active]
        for card in list(player.battlefield):
            oracle = (card.template.oracle_text or '').lower()
            if 'imprint' not in oracle or 'you may copy' not in oracle:
                continue
            if getattr(card, 'tapped', False):
                continue
            imp = next((t.replace("imprint:", "")
                        for t in getattr(card, 'instance_tags', set())
                        if isinstance(t, str) and t.startswith("imprint:")),
                       None)
            if not imp:
                continue
            imp_inst = next(
                (c for c in player.exile
                 if c.template.name == imp
                 and "on_scepter" in getattr(c, 'instance_tags', set())),
                None)
            if imp_inst is None:
                continue

            template = imp_inst.template
            # Timing: a copy whose effect restricts the OPPONENT for "this
            # turn" (typed `turn_scoped_restriction`: silence / no-attacks
            # / fog) expires before the opponent acts if fired in its
            # controller's main phase; it is fired in the opponent's
            # upkeep instead (timing="opp_upkeep", `active` = the holder).
            # Every other copy keeps the sorcery-speed main-phase firing.
            wants_opp_turn = bool(getattr(template, 'turn_scoped_restriction', None))
            if wants_opp_turn != (timing == "opp_upkeep"):
                continue
            # CR 601.2c — every non-optional target requirement of the
            # copy must have a legal candidate NOW, or the ability is
            # not activated at all (no fizzle-casting).
            requirements = _parse_targets(template.oracle_text or "")
            if requirements and not has_legal_target_for_spell(
                    game, active, requirements):
                continue

            # A copy its controller may not cast now (a cast prohibition or a
            # printed timing restriction, CR 101.2) is not paid for.
            from .cast_manager import CastManager
            if not CastManager.free_cast_allowed(game, active, template):
                continue

            # Pay {2} through the real solver — no blind land taps.
            if not game.tap_lands_for_mana(
                    active, ManaCost(generic=2),
                    card_name=card.template.name):
                continue
            card.tapped = True

            # Cast a true COPY; the imprinted card never leaves exile.
            copy = CardInstance(
                template=template,
                owner=active,
                controller=active,
                instance_id=game.next_instance_id(),
                zone="stack",
            )
            copy._game_state = game
            copy._is_spell_copy = True
            game.cast_spell(active, copy, free_cast=True)
            game.log.append(f"T{game.display_turn} P{active+1}: "
                            f"{card.template.name} copies {imp}")
            self._resolve_stack_loop(game)
            if game.game_over:
                return

    def _activate_lethal_damage_outlets(self, game: GameState, active: int):
        """End step: when the sacrifice-outlet damage abilities this player
        controls can, between them, deal the opponent lethal damage, the AI
        activates them at the opponent (`lethal_damage_outlet_plan`), one at
        a time through the activation owner -- costs paid through the zone
        funnel (dies triggers fire), damage dealt through the damage owner,
        the game ended by state-based actions (CR 704.5a). The plan is made
        again before every activation, so nothing more is sacrificed once
        lethal is out of reach; each activation spends a victim, which
        bounds the loop."""
        from ai.activation_ev import lethal_damage_outlet_plan
        from .activation import ActivationManager
        from .constants import PLAYER_TARGET_OPPONENT
        plan = lethal_damage_outlet_plan(game, active)
        for _ in range(len(plan)):
            if game.game_over or not plan:
                return
            perm, ability = plan[0]
            if not ActivationManager.activate(game, active, perm, ability,
                                              [PLAYER_TARGET_OPPONENT]):
                return
            self._resolve_stack_loop(game)
            plan = lethal_damage_outlet_plan(game, active)

    def _activate_utility_artifacts(self, game: GameState, active: int):
        # single-owner-allow: not a target pick — library searches and the controller's own lands
        """Activate utility artifacts: Expedition Map (find Tron piece).

        A charge-counter sweep (CR 701.8a) is no longer popped here: it was
        given a counter it had no ability to put, popped without its cost
        and aimed at one player. It is an activated ability like any other,
        activated through the activation owner when its controller chooses
        (`ai.activation_ev`)."""
        player = game.players[active]

        for perm in list(player.battlefield):
            oracle = (perm.template.oracle_text or '').lower()

            # Artifact with "sacrifice, search for a land" (Expedition Map, etc.)
            if (getattr(perm.template, 'has_sacrifice_search_land', False)
                    and not getattr(perm, 'tapped', False)
                    and not perm.template.is_creature):
                # Need 2 mana to activate
                untapped_count = player.untapped_mana_capacity()
                if untapped_count >= 2:
                    # Find missing Tron piece
                    tron_pieces = URZA_TRON_LANDS
                    on_board = {l.name for l in player.lands}
                    missing = tron_pieces - on_board
                    # Search priority: missing Tron piece > any non-basic not on board
                    target_name = None
                    if missing:
                        # Deterministic pick: `next(iter(set))` depends on
                        # PYTHONHASHSEED, which flips downstream game state
                        # (which piece is fetched changes the post-fetch
                        # library/draw). Use a stable order. When >1 piece
                        # is missing the choice doesn't change this turn's
                        # mana (Urza lands tap for 1 until all three are
                        # assembled), so a fixed order is strategically
                        # neutral and removes the nondeterminism.
                        target_name = min(missing)
                    else:
                        # Find a useful land in library not already on board
                        for c in player.library:
                            if (c.template.is_land and c.name not in on_board
                                    and len(c.template.produces_mana) >= 1):
                                target_name = c.name
                                break
                    if target_name:
                        # Pay {2} through the one payer (CR 601.2g-h,
                        # 605.3a), never tapping the source for its own
                        # ability.
                        from engine.cast_manager import CastManager
                        from engine.mana import ManaCost as _MapCost
                        _cost = _MapCost(generic=2)
                        if not (CastManager.mana_payable(
                                    game, active, _cost,
                                    exclude_instance_id=perm.instance_id)
                                and game.tap_lands_for_mana(
                                    active, _cost, card_name=perm.name,
                                    exclude_instance_id=perm.instance_id)):
                            continue
                        # Sacrifice Map
                        game.zone_mgr.move_card(game, perm, "battlefield",
                                                "graveyard")
                        # Find the land in library
                        target = None
                        for c in player.library:
                            if c.name == target_name:
                                target = c
                                break
                        if target:
                            player.library.remove(target)
                            target.zone = "hand"
                            player.hand.append(target)
                            game.log.append(
                                f"T{game.display_turn} P{active+1}: "
                                f"{perm.name} finds {target_name}")


    def _activate_granted_token_ability(self, game: GameState, active: int,
                                        perm: CardInstance) -> bool:
        """Activate one granted "[{N},] {T}: Create ... token" ability on
        `perm` if its printed cost is payable (pool first, then untapped
        lands other than the source).  Instance-level: the grant lives on
        `perm.granted_abilities`, not the template.  Returns True when an
        activation fired (the tap state enforces one per turn).

        Called from the main-phase dispatch and, per CR 714.4 / 603.3, in
        response to the permanent's own final-chapter trigger — the Saga
        is still on the battlefield while that ability is on the stack,
        so its controller may activate before the sacrifice."""
        import re
        from engine.cards import CardType
        from engine.mana import ManaCost as _ManaCost
        if perm.tapped:
            return False
        player = game.players[active]
        for granted in list(getattr(perm, 'granted_abilities', None) or ()):
            g = granted.lower()
            m_grant = re.match(
                r'(?:\{(\d+)\}\s*,\s*)?\{t\}\s*:\s*create\b', g)
            if not m_grant or 'token' not in g:
                continue
            cost_n = int(m_grant.group(1) or 0)
            # {N} is paid by the one payer (pool, lands, rocks, dorks; each
            # source's own tap cost charged), never by the source itself,
            # whose {T} is the rest of the cost (CR 601.2g-h, 605.3a).
            from engine.cast_manager import CastManager
            _cost = _ManaCost(generic=cost_n)
            if cost_n and not (
                    CastManager.mana_payable(
                        game, active, _cost,
                        exclude_instance_id=perm.instance_id)
                    and game.tap_lands_for_mana(
                        active, _cost, card_name=perm.name,
                        exclude_instance_id=perm.instance_id)):
                continue
            perm.tapped = True
            tokens = game.create_token(
                active, "construct" if "construct" in g else "creature",
                count=1, source_oracle=granted,
            )
            for t in tokens:
                if 'artifact' in g and CardType.ARTIFACT not in t.template.card_types:
                    t.template.card_types.append(CardType.ARTIFACT)
                if 'artifact' in g:
                    t.template.tags.add("artifact")
            game.log.append(
                f"T{game.display_turn} P{active+1}: "
                f"{perm.name} activates \"{granted[:40]}...\" "
                f"(pays {{{cost_n}}}, {{T}})")
            return True  # one activation per permanent per turn (tap-enforced)
        return False

    def _activate_tap_abilities(self, game: GameState, active: int):
        # single-owner-allow: not a target pick among the opponent's permanents — its own permanents' {T} abilities and a card in its own graveyard
        """Generic {T}: ability dispatch for non-planeswalker permanents.

        Oracle-driven — no card names. Covers patterns like {C}{C}{T}: draw
        and Emry's {T}: cast-artifact-from-GY. A "{T}: deals N damage to
        any target" ability is not fired here: it is a parsed activated
        ability the AI activates through `ActivationManager`, aimed by
        `ai.damage_targets`. Skips tapped or summoning-sick creatures. One
        activation per permanent per turn (the tap state itself enforces
        this)."""
        from engine.cards import CardType
        player = game.players[active]

        for perm in list(player.battlefield):
            if perm.tapped:
                continue
            # Creatures need haste or to have entered before this turn
            if perm.template.is_creature and getattr(perm, 'summoning_sick', False):
                continue

            # ── Granted activated abilities (saga chapters etc.) ──
            if self._activate_granted_token_ability(game, active, perm):
                continue

            oracle = (perm.template.oracle_text or '').lower()
            if '{t}' not in oracle:
                continue

            # ── {C}{C}, {T}: Draw a card. ──
            # Generic colourless-only card-draw activation. Gated on hand
            # size or losing-on-clock so we don't burn mana fixing for nothing.
            if getattr(perm.template, 'has_cc_tap_draw', False):
                from engine.cast_manager import CastManager
                from engine.mana import ManaCost as _CCCost
                _cost = _CCCost(colorless=2)
                if not CastManager.mana_payable(
                        game, active, _cost,
                        exclude_instance_id=perm.instance_id):
                    continue
                from ai.ev_evaluator import snapshot_from_game
                snap = snapshot_from_game(game, active)
                want_draw = (
                    len(player.hand) <= 3
                    or snap.my_clock_discrete > snap.opp_clock_discrete
                )
                if not want_draw:
                    continue
                # {C}{C} is paid by the one payer: colourless mana, from
                # every source but this one (CR 106.1b, 605.3a).
                if not game.tap_lands_for_mana(
                        active, _cost, card_name=perm.name,
                        exclude_instance_id=perm.instance_id):
                    continue
                perm.tapped = True
                drawn = game.draw_cards(active, 1)
                drawn_name = drawn[0].name if drawn else '?'
                game.log.append(
                    f"T{game.display_turn} P{active+1}: "
                    f"{perm.name} {{C}}{{C}}, {{T}} → draw {drawn_name}")
                continue

            # ── {T}: Choose target artifact card in your graveyard.
            #        You may cast that card this turn. (Emry pattern) ──
            if getattr(perm.template, 'has_emry_graveyard_cast', False):
                artifacts = [
                    c for c in player.graveyard
                    if CardType.ARTIFACT in c.template.card_types
                    and not c.template.is_land  # artifact lands aren't "cast"
                    and (c.template.cmc or 0) <= player.untapped_mana_capacity()
                ]
                if not artifacts:
                    continue
                # Prefer the highest-CMC affordable artifact (max value per
                # activation); ties broken by oracle length (richer effects).
                target_card = max(
                    artifacts,
                    key=lambda c: (
                        c.template.cmc or 0,
                        len(c.template.oracle_text or ''),
                    ))
                # Move GY → hand temporarily so can_cast accepts it as a
                # normal cast (Emry "you still pay its costs").
                player.graveyard.remove(target_card)
                target_card.zone = 'hand'
                player.hand.append(target_card)
                if not game.can_cast(active, target_card):
                    # Revert
                    player.hand.remove(target_card)
                    target_card.zone = 'graveyard'
                    player.graveyard.append(target_card)  # graveyard-revert: undoes the provisional move above; the card never left
                    continue
                perm.tapped = True
                game.log.append(
                    f"T{game.display_turn} P{active+1}: "
                    f"{perm.name} {{T}} → cast {target_card.name} from GY")
                game.cast_spell(active, target_card)
                continue

    def _activate_sacrifice_abilities(self, game: GameState, active: int):
        """Generic sacrifice ability activation. Parses oracle text for
        'Sacrifice this: [effect]' patterns and activates when strategically sound.
        No card names — all logic derived from oracle text."""
        import re
        from .activation import ActivationManager as _AM
        player = game.players[active]
        opponent_idx = 1 - active
        opponent = game.players[opponent_idx]

        from .land_manager import LandManager
        for perm in list(player.battlefield):
            oracle = (perm.template.oracle_text or '').lower()
            if 'sacrifice' not in oracle:
                continue
            # CR 305.7: a land whose type is SET to a basic type has no
            # activated ability but its mana ability — the same predicate
            # the fetch path asks; this heuristic used to read the printed
            # oracle text and sacrifice-search a Moon-locked fetchland.
            if LandManager.land_type_is_set(game, perm):
                continue
            # A parsed self-sacrifice ability the activation path can run
            # is the AI's decision (`ai/activation_ev`), with its cost
            # charged there (CR 602.2b). This residual heuristic keeps only
            # the shapes that path cannot execute yet — it used to fire
            # the parsed ones too, on its own thresholds and for free.
            sac_abilities = [a for a in (perm.template.activated_abilities or [])
                             if getattr(a.cost, 'sacrifice_self', False)]
            if any(a.effect_kind in _AM.RESOLVABLE_EFFECT_KINDS
                   for a in sac_abilities):
                continue
            # Must be "sacrifice this/~" pattern (self-sacrifice, not "sacrifice a creature")
            sac_match = re.search(
                r'sacrifice (?:this|' + re.escape(perm.template.name.split(' //')[0].lower()) + r')[^:]*:\s*(.+?)(?:\.|$)',
                oracle)
            if not sac_match:
                continue
            effect_text = sac_match.group(1).strip()

            should_activate = False

            # Draw a card: activate late game or low hand
            if 'draw a card' in effect_text:
                if len(player.hand) <= 2 or game.turn_number >= 8:
                    should_activate = True

            # Destroy by MV (EE, Blast Zone)
            elif 'destroy' in effect_text and 'mana value' in effect_text:
                charge = perm.other_counters.get("charge", 0)
                # Don't pop at charge=0 (kills own tokens/0-cost artifacts)
                if charge >= 1:
                    hits = sum(1 for c in opponent.battlefield
                               if not c.template.is_land and (c.template.cmc or 0) == charge)
                    if hits >= 1:
                        should_activate = True

            # Exile graveyard
            elif 'exile' in effect_text and 'graveyard' in effect_text:
                if len(opponent.graveyard) >= 5:
                    should_activate = True

            # Search for land
            elif 'search' in effect_text and 'land' in effect_text:
                expensive = any((c.template.cmc or 0) > len(player.lands)
                                for c in player.hand if not c.template.is_land)
                if expensive and game.turn_number >= 3:
                    should_activate = True

            # Exile artifact/enchantment
            elif 'exile' in effect_text and ('artifact' in effect_text or 'enchantment' in effect_text):
                targets = [c for c in opponent.battlefield
                           if not c.template.is_creature and not c.template.is_land]
                if targets:
                    should_activate = True

            # Deal damage
            elif re.search(r'(\d+) damage', effect_text):
                dmg = int(re.search(r'(\d+) damage', effect_text).group(1))
                if dmg >= opponent.life:
                    should_activate = True

            # Return lands from GY
            elif 'return' in effect_text and 'land' in effect_text:
                gy_lands = sum(1 for c in player.graveyard if c.template.is_land)
                if gy_lands >= 2:
                    should_activate = True

            if should_activate and perm in player.battlefield:
                # CR 602.2b / 601.2h: the parsed cost is paid first, or the
                # ability is not activated at all.
                if not self._pay_sacrifice_ability_cost(game, active, perm,
                                                        sac_abilities):
                    continue
                # CR 608.2h: the effect reads the sacrificed permanent's
                # counters as last-known information — captured before
                # it leaves the battlefield (leaving clears them).
                charge = perm.other_counters.get("charge", 0)
                game.zone_mgr.move_card_to_graveyard(game, perm, cause="sacrifice")
                game.log.append(f"T{game.display_turn} P{active+1}: "
                                f"Activate {perm.name} (sacrifice)")
                # CR 704.3, 704.4: the ability resolves, then a player
                # would receive priority and state-based actions are
                # checked.
                from .sba_manager import resolving
                with resolving(game):
                    self._resolve_sac_effect(game, active, perm, effect_text,
                                             charge=charge)
                game.check_state_based_actions()
                if game.game_over:
                    return

    @staticmethod
    def _pay_sacrifice_ability_cost(game: GameState, active: int, perm,
                                    sac_abilities) -> bool:
        """Charge the mana, tap and life items of a self-sacrifice
        ability's parsed cost (the sacrifice itself is paid by the caller).
        A cost the parser could not read, or one carrying an item this
        path cannot charge, is not paid — and an unpaid cost means no
        activation (CR 601.2h), the same rule the activation path applies."""
        ability = sac_abilities[0] if sac_abilities else None
        if ability is None or ability.cost.unpayable:
            return False
        cost = ability.cost
        if cost.sacrifice_type is not None or cost.discard_cards > 0 \
                or cost.exile_from_graveyard_cards > 0:
            return False
        if cost.tap_self and perm.tapped:
            return False
        if cost.mana.cmc > 0 and not game.tap_lands_for_mana(
                active, cost.mana, None, exclude_instance_id=perm.instance_id):
            return False
        if cost.life > 0:
            game.players[active].life -= cost.life
        if cost.tap_self:
            perm.tap()
        return True

    def _process_end_step_returns(self, game: GameState, active: int):
        """Resolve delayed "return at the next end step" blink triggers
        (Phelia-style) scheduled during ``active``'s turn.

        The scheduled-returns queue (``game._phelia_returns``) is the
        authoritative record of the delayed triggered ability, so this
        drains it directly — no oracle-text scan for a matching
        permanent (which previously demanded the literal word "exiled"
        and so never fired for "return that card" wording, and was lost
        entirely if the source left the battlefield first)."""
        if not getattr(game, '_phelia_returns', None):
            return
        from engine.card_effects import phelia_end_step
        phelia_end_step(game, None, active)

    def _resolve_sac_effect(self, game: GameState, controller: int, sacrificed,
                            effect_text: str, charge: Optional[int] = None):
        # single-owner-allow: not a target pick — destroys EACH permanent of a mana value; searches the own library
        """Execute sacrifice ability effect, parsed from oracle text.
        `charge` is the sacrificed permanent's charge count as last-known
        information (CR 608.2h); when omitted it is read off the card."""
        import re
        player = game.players[controller]
        opp_idx = 1 - controller
        opp = game.players[opp_idx]

        if 'draw a card' in effect_text:
            game.draw_cards(controller, 1)
        elif 'destroy' in effect_text and 'mana value' in effect_text:
            if charge is None:
                charge = sacrificed.other_counters.get("charge", 0)
            # Only destroy OPPONENT's permanents (Blast Zone/EE target opponents)
            from engine.cards import Keyword
            for c in list(opp.battlefield):
                if not c.template.is_land and (c.template.cmc or 0) == charge:
                    if Keyword.INDESTRUCTIBLE not in c.keywords:
                        if c.template.is_creature:
                            game._creature_dies(c)
                        else:
                            game._permanent_destroyed(c)
                        game.log.append(f"T{game.display_turn} P{controller+1}: "
                                        f"  destroys {c.name} (MV={charge})")
        elif 'exile' in effect_text and 'graveyard' in effect_text:
            for c in list(opp.graveyard):
                opp.graveyard.remove(c)
                c.zone = "exile"
                opp.exile.append(c)
        elif 'search' in effect_text and 'land' in effect_text:
            # Smart land search: find missing Tron piece first, then any land
            tron_pieces = URZA_TRON_LANDS
            on_board = {l.name for l in player.lands}
            in_hand = {c.name for c in player.hand if c.template.is_land}
            missing_tron = tron_pieces - on_board - in_hand
            target = None
            for c in player.library:
                if c.template.is_land and c.name in missing_tron:
                    target = c
                    break
            if not target:
                # Fallback: find Eldrazi Temple or any useful land
                for c in player.library:
                    if c.template.is_land and c.name not in on_board:
                        target = c
                        break
            if not target:
                lands = [c for c in player.library if c.template.is_land]
                if lands:
                    target = lands[0]
            if target:
                player.library.remove(target)
                target.zone = "hand"
                player.hand.append(target)
                game.log.append(f"T{game.display_turn} P{controller+1}: "
                                f"  finds {target.name}")
                game.rng.shuffle(player.library)
        elif 'exile' in effect_text and ('artifact' in effect_text or 'enchantment' in effect_text):
            targets = [c for c in opp.battlefield
                       if not c.template.is_creature and not c.template.is_land]
            if targets:
                t = max(targets, key=lambda c: c.template.cmc or 0)
                # Through the zone funnel, the one owner of a permanent
                # leaving the battlefield (CR 400.7: it keeps nothing an
                # effect gave the permanent; CR 702.139: it left).
                game.zone_mgr.move_card(game, t, "battlefield", "exile",
                                        cause=f"{sacrificed.name} exile")
        elif re.search(r'(\d+) damage', effect_text):
            dmg = int(re.search(r'(\d+) damage', effect_text).group(1))
            opp.life -= dmg
        elif 'return' in effect_text and 'land' in effect_text:
            # No land-return effect in the current pool deals damage
            # as part of returning the lands (Aftermath Analyst: "Return
            # all land cards from your graveyard to the battlefield
            # tapped." — no damage clause). A prior version of this
            # branch fabricated 1 damage per land returned with no
            # basis in any card's oracle text; see
            # tests/test_sac_effect_land_return_no_damage.py.
            for c in list(player.graveyard):
                if c.template.is_land:
                    player.graveyard.remove(c)
                    c.zone = "battlefield"
                    c.tapped = True
                    player.battlefield.append(c)
                    game.log.append(
                        f"T{game.display_turn} P{controller+1}: "
                        f"Returned {c.name} to battlefield"
                    )
